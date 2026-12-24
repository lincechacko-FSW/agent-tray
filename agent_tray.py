#!/usr/bin/env python3
"""agent-tray: top-bar indicator for AI coding agents (Claude Code, ChatGPT / Codex): sessions, models, tokens, time."""
__version__ = '0.4.0'
import collections
import ctypes
import glob
import json
import math
import os
import re
import shlex
import shutil
import signal
import sqlite3
import sys
import struct
import subprocess
import threading
import time
import traceback
import wave
from datetime import datetime

if os.path.dirname(os.path.realpath(__file__)) not in sys.path:     # the hook module sits next to this file
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from agent_tray_hook import HOOK_DIR, HOOK_EVENTS, run_hook        # noqa: E402

HOME = os.path.expanduser('~')
CLAUDE_DIR = os.path.join(HOME, '.claude')
SESS_DIR = os.path.join(CLAUDE_DIR, 'sessions')
PROJ_DIR = os.path.join(CLAUDE_DIR, 'projects')
CODEX_DIR = os.path.join(HOME, '.codex')
CACHE_DIR = os.path.join(os.environ.get('XDG_CACHE_HOME') or os.path.join(HOME, '.cache'), 'agent-tray')

POLL_S = 3            # fast tick: live sessions + their transcripts
SLOW_S = 30           # slow tick: rescan all projects for ended / today's files
UI_TICK_S = 30        # re-render elapsed times even when data is unchanged
IDLE_GAP_S = 300      # gaps between messages longer than this aren't "active" time
ENDED_SHOWN = 10      # past sessions in the top-bar menu
HISTORY_MAX = 200     # past sessions per agent in the window's sidebar
CTX_STD, CTX_1M = 200_000, 1_000_000
CODEX_ACTIVE_S = 1800  # a ChatGPT / Codex thread counts as open if used this recently while its app runs
CODEX_STALE_S = 600    # an unfinished Codex turn with no writes for this long is no longer "busy"
CODEX_PROC_S = 10      # how often to rescan /proc for the ChatGPT app / codex CLI
CLAUDE_BUSY_CPU = 0.015  # fallback status: a claude process above this CPU share counts as busy
CLAUDE_STALE_S = 180  # hook says busy but the process was quiet this long: the turn was interrupted (Esc)
CLAUDE_SUBCMDS = {'mcp', 'config', 'update', 'doctor', 'install', 'migrate-installer', 'setup-token', 'plugin'}
CLK_TCK = os.sysconf('SC_CLK_TCK')


def _ts(s):
    try:
        return datetime.fromisoformat(s).timestamp()
    except (TypeError, ValueError):
        return None


class Transcript:
    """A session .jsonl parsed incrementally: each update() reads only bytes appended since the last one."""
    __slots__ = ('path', 'offset', 'tok', 'day', 'model', 'models', 'ctx', 'window', 'cwd', 'cwd_last', 'dirs',
                 'first_ts', 'last_ts', 'active', 'title', 'ai_title', 'cost', 'api_ms',
                 '_mid', '_pu', '_pday')

    def __init__(self, path):
        self.path = path
        self.offset = 0
        self.tok = [0, 0, 0, 0]      # input, output, cache read, cache write
        self.day = {}                # (y, m, d) -> [input+output+cache write, cache read]
        self.model = self.cwd = self.title = self.ai_title = self.cost = self.api_ms = None
        self.cwd_last = None         # folder of the latest message: moves with cd, unlike cwd
        self.dirs = []               # folders added with /add-dir (latest environment snapshot)
        self.models = {}             # insertion-ordered set
        self.ctx = 0
        self.window = CTX_STD
        self.first_ts = self.last_ts = None
        self.active = 0.0
        self._mid = self._pu = self._pday = None

    def update(self):
        try:
            size = os.stat(self.path).st_size
        except OSError:
            return
        if size < self.offset:       # file was rewritten, start over
            self.__init__(self.path)
        if size == self.offset:
            return
        with open(self.path, 'rb') as f:
            f.seek(self.offset)
            for line in f:
                if line[-1:] != b'\n':   # line still being written
                    break
                self.offset += len(line)
                self._feed(line)

    def _feed(self, line):
        # Cheap byte prefilter so most lines (tool output, snapshots) are never JSON-decoded.
        if not (b'"type":"assistant"' in line or b'"type":"user"' in line or b'"identity"' in line
                or b'-title"' in line or b'"cost-state"' in line or b'"environment"' in line):
            return
        try:
            d = json.loads(line)
        except ValueError:
            return
        t = d.get('type')
        if t == 'user' or t == 'assistant':
            ts = _ts(d.get('timestamp'))
            if ts:
                if self.last_ts and 0 < ts - self.last_ts < IDLE_GAP_S:
                    self.active += ts - self.last_ts
                if self.first_ts is None:
                    self.first_ts = ts
                self.last_ts = max(ts, self.last_ts or 0)
            if self.cwd is None:
                self.cwd = d.get('cwd')
            if not d.get('isSidechain'):
                self.cwd_last = d.get('cwd') or self.cwd_last
            if t == 'assistant':
                self._assistant(d, ts)
        elif t == 'attachment':
            a = d.get('attachment') or {}
            ident = a.get('identity')
            if ident:
                self.window = CTX_1M if '[1m]' in (ident.get('modelId') or '') else CTX_STD
            if a.get('type') == 'environment':
                dirs = (a.get('snapshot') or {}).get('additionalWorkingDirectories')
                self.dirs = [x for x in dirs if isinstance(x, str) and x] if isinstance(dirs, list) else []
        elif t == 'custom-title':
            self.title = d.get('customTitle')
        elif t == 'ai-title':
            self.ai_title = d.get('aiTitle')
        elif t == 'cost-state':
            self.cost, self.api_ms = d.get('totalCostUSD'), d.get('totalAPIDuration')

    def _assistant(self, d, ts):
        m = d.get('message') or {}
        side = d.get('isSidechain')
        model = m.get('model')
        if model and model != '<synthetic>':
            self.models[model] = None
            if not side:
                self.model = model
        u = m.get('usage')
        if not u:
            return
        u4 = [u.get('input_tokens') or 0, u.get('output_tokens') or 0,
              u.get('cache_read_input_tokens') or 0, u.get('cache_creation_input_tokens') or 0]
        day = time.localtime(ts)[:3] if ts else None
        mid = m.get('id')
        # One response is streamed across several lines sharing an id; keep only the latest usage.
        if mid and mid == self._mid:
            self._add(self._pu, self._pday, -1)
        self._mid, self._pu, self._pday = mid, u4, day
        self._add(u4, day, 1)
        if not side:
            self.ctx = sum(u4)

    def _add(self, u4, day, sign):
        tok = self.tok
        for i in range(4):
            tok[i] += sign * u4[i]
        if day:
            b = self.day.setdefault(day, [0, 0])
            b[0] += sign * (u4[0] + u4[1] + u4[3])
            b[1] += sign * u4[2]


def _boot_time():
    try:
        with open('/proc/stat') as f:
            return next(int(l.split()[1]) for l in f if l.startswith('btime'))
    except (OSError, StopIteration, ValueError):
        return 0


BOOT_TIME = _boot_time()


def _argv(pid):
    try:
        with open(f'/proc/{pid}/cmdline', 'rb') as f:
            return [a.decode(errors='replace') for a in f.read().split(b'\0') if a]
    except OSError:
        return []


def _argv_session(argv):
    # Session id from `--resume ID`, `-r ID`, `--session-id ID` or the `--flag=ID` forms; None otherwise.
    for i, a in enumerate(argv[1:], 1):
        flag, eq, val = a.partition('=')
        if flag in ('--resume', '-r', '--session-id'):
            if not eq:
                val = argv[i + 1] if i + 1 < len(argv) else ''
            return val if UUID_RE.fullmatch(val) else None      # `--resume "words"` is a picker search
    return None


def _slug(cwd):
    # Claude's project-folder name for a cwd; different paths can share one folder.
    return re.sub(r'[^A-Za-z0-9]', '-', cwd)


UUID_RE = re.compile(r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}')


def _proc_start(pid):
    try:
        with open(f'/proc/{int(pid)}/stat', 'rb') as f:
            return f.read().rsplit(b')', 1)[1].split()[19].decode()
    except (OSError, IndexError, TypeError, ValueError):
        return None


class Monitor:
    """Background scanner; pushes a plain-dict snapshot to on_snapshot whenever something changed."""

    def __init__(self, on_snapshot=None):
        self.on_snapshot = on_snapshot
        self.wake = threading.Event()
        self.force = True
        self.cache = {}          # transcript path -> Transcript
        self.meta = {}           # session json path -> (mtime_ns, dict)
        self.paths = {}          # sessionId -> transcript path
        self.recent = []         # newest transcript paths (ended-session candidates)
        self.today = []          # transcript paths touched today
        self.last_slow = 0
        self._last = None
        self.codex = CodexSource(self)
        self._ptab, self._ptime = {}, 0.0
        self._cpu = {}           # fallback claude pid -> (sampled at, cpu ticks, busy, quiet samples, since)
        self._hook_cache = {}    # hook file -> (mtime_ns, record)
        self._errors = set()     # errors already logged

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def poke(self, force=False):
        self.force = self.force or force
        self.wake.set()

    def _run(self):
        while True:
            try:
                snap = self.scan()
                if snap != self._last:
                    self._last = snap
                    self.on_snapshot(snap)
            except Exception as e:  # keep the tray alive on unexpected data
                self._log_once('scan error', e)
            self.wake.wait(POLL_S)
            self.wake.clear()

    def _log_once(self, what, e):
        # Traceback on first sight of each error (by where it was raised); the scan repeats every poll.
        tb = traceback.extract_tb(e.__traceback__)
        key = (what, type(e), tb[-1][:3] if tb else None)
        if key not in self._errors:
            if len(self._errors) > 200:
                self._errors.clear()
            self._errors.add(key)
            print(f'{what}:', ''.join(traceback.format_exception(e)), file=sys.stderr, flush=True)

    def _safe_row(self, p, subs, s=None):
        # One bad session (row or transcript parse) must not stop the rest of the list from updating.
        try:
            return self._row(self._get(p) if p else None, [self._get(q) for q in subs], s)
        except Exception as e:
            self._log_once('row error', e)
        try:                                  # keep a live session listed (no stats) so it doesn't flash "closed"
            return self._row(None, [], s) if s else None
        except Exception:
            return None

    def _get(self, path, cls=Transcript):
        t = self.cache.get(path)
        if t is None:
            t = self.cache[path] = cls(path)
        t.update()
        return t

    def procs(self, now):
        # One cached /proc pass per tick, shared by the Claude fallback and Codex: pid -> (comm, ppid, ticks, start).
        if now - self._ptime < POLL_S - 0.5:
            return self._ptab
        tab = {}
        for pid in os.listdir('/proc'):
            if not pid.isdigit():
                continue
            try:
                with open(f'/proc/{pid}/stat', 'rb') as f:
                    st = f.read()
            except OSError:
                continue
            lp, rp = st.find(b'('), st.rfind(b')')
            rest = st[rp + 2:].split()
            try:
                tab[int(pid)] = (st[lp + 1:rp].decode(errors='replace'), int(rest[1]),
                                 int(rest[11]) + int(rest[12]), int(rest[19]), int(rest[4]))
            except (IndexError, ValueError):
                continue
        self._ptab, self._ptime = tab, now
        return tab

    def _hooks(self, tab):
        # Hook records for sessions whose claude process is still alive: pid -> record, session id -> record.
        by_pid, by_sid, seen = {}, {}, set()
        try:
            names = os.listdir(HOOK_DIR)
        except OSError:
            return by_pid, by_sid
        for n in names:
            if not n.endswith('.json'):
                continue
            p = os.path.join(HOOK_DIR, n)
            seen.add(p)
            try:
                mt = os.stat(p).st_mtime_ns
            except OSError:
                continue
            c = self._hook_cache.get(p)
            if c is None or c[0] != mt:
                try:
                    with open(p) as f:
                        c = self._hook_cache[p] = (mt, json.load(f))
                except (OSError, ValueError):
                    continue
            rec = c[1]
            if not isinstance(rec, dict) or not rec.get('session_id'):
                continue                             # not one of our records; never let it break the scan
            if rec.get('pid') in tab:
                by_pid[rec['pid']] = rec
                by_sid[rec.get('session_id')] = rec
            elif time.time() - mt / 1e9 > 86400:     # crashed session that never sent SessionEnd
                try:
                    os.remove(p)
                except OSError:
                    pass
        for p in self._hook_cache.keys() - seen:
            del self._hook_cache[p]
        return by_pid, by_sid

    def _fallback(self, live, now):
        """Claude processes without a sessions/<pid>.json: exact status from our hooks,
        otherwise busy/idle estimated from CPU."""
        tab = self.procs(now)
        by_pid, by_sid = self._hooks(tab)
        known = {s.get('pid') for s in live}
        claimed = {s.get('sessionId') for s in live} | by_sid.keys()
        argvs, guessers = {}, collections.Counter()
        for pid in [p for p, v in tab.items() if v[0] == 'claude' and p not in known]:
            argvs[pid] = a = _argv(pid)
            if len(a) > 1 and (a[1] in CLAUDE_SUBCMDS or '--chrome-native-host' in a):
                continue                     # helpers, not sessions: never write a session transcript
            sid = _argv_session(a)
            if sid:
                claimed.add(sid)             # before any guessing, so a guess never takes another process's id
            # Hook-less and no own id (plain, `-p`, or a fork): would guess from the folder.
            if (not sid or '--fork-session' in a) and pid not in by_pid:
                try:
                    guessers[_slug(os.readlink(f'/proc/{pid}/cwd'))] += 1
                except OSError:
                    pass
        # No terminal and no hook record = a helper like `claude --chrome-native-host`, not a session.
        claudes = {pid for pid, v in tab.items()
                   if v[0] == 'claude' and (v[4] or pid in by_pid) and pid not in known}
        # Claude's Bash tool runs `bash -c source …/shell-snapshots/…`, a precise "tool running" signal.
        tools = {v[1] for pid, v in tab.items()
                 if v[1] in claudes and v[0] in ('bash', 'sh', 'zsh') and 'shell-snapshots' in ' '.join(_argv(pid))}
        out = []
        for pid in claudes:
            argv = argvs.get(pid) or _argv(pid)
            if not argv or '-p' in argv or '--print' in argv or (len(argv) > 1 and argv[1] in CLAUDE_SUBCMDS):
                continue
            _comm, _ppid, ticks, start, _tty = tab[pid]
            prev = self._cpu.get(pid)
            rate = (ticks - prev[1]) / max(now - prev[0], .5) / CLK_TCK if prev else 0
            busy, quiet, since = prev[2:] if prev else (False, 0, now)
            if rate >= CLAUDE_BUSY_CPU or pid in tools:
                quiet = 0
                if not busy:
                    busy, since = True, now
            else:
                quiet += 1
                if busy and quiet >= 2:      # two quiet samples in a row before calling it idle
                    busy, since = False, now
            self._cpu[pid] = (now, ticks, busy, quiet, since)
            try:
                cwd = os.readlink(f'/proc/{pid}/cwd')
            except OSError:
                continue
            # A fork writes a new transcript; the id in its argv belongs to the original session.
            sid = None if '--fork-session' in argv else _argv_session(argv)
            rec = by_pid.get(pid) or (sid and by_sid.get(sid))
            if not sid and not rec and guessers[_slug(cwd)] <= 1:   # two guessers in one folder: can't tell apart
                sid = self._guess_sid(cwd, BOOT_TIME + start / CLK_TCK, claimed)
            claimed.add(sid or (rec or {}).get('session_id'))
            if rec:
                status, stale = rec.get('status', 'idle'), False
                # Stop doesn't fire on Esc; a long-quiet "busy" is shown idle, flagged estimated so no popup fires.
                if status == 'busy' and quiet * POLL_S >= CLAUDE_STALE_S and now - rec.get('since', now) >= CLAUDE_STALE_S:
                    status, stale = 'idle', True
                out.append({'pid': pid, 'procStart': str(start), 'sessionId': rec.get('session_id'), 'cwd': rec.get('cwd') or cwd,
                            'startedAt': (BOOT_TIME + start / CLK_TCK) * 1000, 'status': status,
                            'statusUpdatedAt': rec.get('since', now) * 1000, 'turn_start': rec.get('turn_start'),
                            'estimated': stale})
                continue
            out.append({'pid': pid, 'procStart': str(start), 'sessionId': sid, 'cwd': cwd,
                        'startedAt': (BOOT_TIME + start / CLK_TCK) * 1000,
                        'status': 'busy' if busy else 'idle', 'statusUpdatedAt': since * 1000, 'estimated': True})
        for pid in self._cpu.keys() - claudes:
            del self._cpu[pid]
        return out

    @staticmethod
    def _guess_sid(cwd, started, claimed):
        # Hook-less plain `claude` / `claude -c`: newest transcript in its folder written since the process
        # started and not owned by another live session; None before its first message.
        best = None
        for p in glob.glob(os.path.join(PROJ_DIR, _slug(cwd), '*.jsonl')):
            sid = os.path.basename(p)[:-6]
            try:
                mt = os.path.getmtime(p)
            except OSError:
                continue
            # +1 s: BOOT_TIME is whole seconds, so a just-quit session's last write must not count.
            if mt >= started + 1 and sid not in claimed and (best is None or mt > best[0]):
                best = (mt, sid)
        return best and best[1]

    def _live(self):
        live, seen = [], set()
        try:
            names = os.listdir(SESS_DIR)
        except OSError:
            names = []
        for n in names:
            if not n.endswith('.json'):
                continue
            p = os.path.join(SESS_DIR, n)
            seen.add(p)
            try:
                mt = os.stat(p).st_mtime_ns
            except OSError:
                continue
            c = self.meta.get(p)
            if c is None or c[0] != mt:
                try:
                    with open(p) as f:
                        c = self.meta[p] = (mt, json.load(f))
                except (OSError, ValueError):
                    continue
            s = c[1]
            if not isinstance(s, dict):
                continue
            # procStart guards against a stale file whose PID was reused by another process.
            st, want = _proc_start(s.get('pid')), s.get('procStart')
            if st is not None and (want is None or st == str(want)):
                live.append(s)
        for p in self.meta.keys() - seen:
            del self.meta[p]
        return live

    def _path_for(self, s):
        sid = s.get('sessionId') or ''
        p = self.paths.get(sid)
        if p is None:
            p = os.path.join(PROJ_DIR, re.sub(r'[^A-Za-z0-9]', '-', s.get('cwd') or ''), sid + '.jsonl')
            if not os.path.exists(p):
                hits = glob.glob(os.path.join(PROJ_DIR, '*', sid + '.jsonl'))
                if not hits:
                    return None      # no messages yet; retry next tick
                p = hits[0]
            self.paths[sid] = p
        return p

    @staticmethod
    def _subagents(path):
        d = os.path.join(path[:-6], 'subagents')
        try:
            return [os.path.join(d, n) for n in os.listdir(d) if n.endswith('.jsonl')]
        except OSError:
            return []

    def _rescan_history(self):
        midnight = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
        files = []
        for p in glob.glob(os.path.join(PROJ_DIR, '*', '*.jsonl')):
            try:
                files.append((os.stat(p).st_mtime, p))
            except OSError:
                pass
        files.sort(reverse=True)
        # shortcut: every past transcript is parsed before the first snapshot; cap new parses per scan if startup gets slow.
        self.recent = [p for _, p in files[:HISTORY_MAX]]
        today = [p for m, p in files if m >= midnight]
        for p in glob.glob(os.path.join(PROJ_DIR, '*', '*', 'subagents', '*.jsonl')):
            try:
                if os.stat(p).st_mtime >= midnight:
                    today.append(p)
            except OSError:
                pass
        self.today = today

    def _row(self, t, subs, s=None):
        sid = s.get('sessionId') if s else os.path.basename(t.path)[:-6]
        tok, models = [0, 0, 0, 0], {}
        for x in ([t] if t else []) + subs:
            for i in range(4):
                tok[i] += x.tok[i]
            models.update(x.models)
        ctx = t.ctx if t else 0
        window = t.window if t else CTX_STD
        if ctx > window:
            window = CTX_1M
        title = t and (t.title or t.ai_title)
        status = (s.get('status') or 'idle') if s else 'ended'
        s = s or {}
        # No sid yet: a fresh `claude` before its first message has no transcript.
        name = s.get('name') or title or (sid[:8] if sid else os.path.basename(s.get('cwd') or '') or 'claude')
        return {
            'agent': 'claude',
            'key': f'claude:{s.get("pid") or sid}',
            'where': 'a terminal',
            'estimated': bool(s and s.get('estimated')),
            'turn_start': s and s.get('turn_start'),
            'sid': sid,
            'name': name,
            'title': title if title != name else None,
            'cwd': s.get('cwd') or (t and t.cwd) or '',
            'work_cwd': t and t.cwd_last,    # where Claude works now; cwd stays the start folder (--resume needs it)
            'dirs': (t and t.dirs) or [],     # /add-dir folders
            'pid': s.get('pid'),
            'proc_start': s.get('procStart') and str(s['procStart']),
            'status': status,
            'started': (s.get('startedAt') or 0) / 1000 or (t and t.first_ts),
            'since': (s.get('statusUpdatedAt') or 0) / 1000 or None,
            'last': t and t.last_ts,
            'active': t.active if t else 0,
            'model': t and t.model,
            'models': list(models),
            'tok': tok,
            'ctx': ctx,
            'window': window,
            'cost': t and t.cost,
            'api_ms': t and t.api_ms,
            '_first': t and t.first_ts,      # conversation start, for telling same-named sessions apart (popped in scan)
        }

    def scan(self):
        now = time.time()
        live = self._live()
        live = sorted(live + self._fallback(live, now), key=lambda s: s.get('startedAt') or 0)
        slow = self.force or now - self.last_slow >= SLOW_S
        if slow:
            self.force, self.last_slow = False, now
            self._rescan_history()

        keep, rows, live_sids = set(), [], set()
        for s in live:
            live_sids.add(s.get('sessionId'))
            p = self._path_for(s)
            subs = self._subagents(p) if p else []
            keep.update(subs)
            if p:
                keep.add(p)
            r = self._safe_row(p, subs, s)
            if r:
                rows.append(r)

        ended = []
        for p in self.recent:
            if os.path.basename(p)[:-6] in live_sids:
                continue
            subs = self._subagents(p)
            keep.add(p)
            keep.update(subs)
            r = self._safe_row(p, subs)
            if r:
                ended.append(r)
            if len(ended) == HISTORY_MAX:
                break

        tag_same_names(rows + ended)

        c_live, c_ended, c_keep, limits = self.codex.scan(now)
        rows += c_live
        panes, held = tmux_panes(), {}
        for name, pane in panes.items():
            if pane['agent'] == 'codex' and not pane['dead']:
                # The npm codex launcher is a node process that runs the real codex as its child.
                for pid in [pane['pid']] + _children(pane['pid']):
                    for path in CodexSource._open_rollouts(pid):
                        m = UUID_RE.search(os.path.basename(path))
                        if m:
                            held[m.group(0)] = (name, pid, _proc_start(pid))
        match_tmux(rows, panes, held)
        keep |= c_keep
        ended = sorted(ended + c_ended, key=lambda r: r['last'] or 0, reverse=True)   # the menu shows the first ENDED_SHOWN

        if slow:
            for p in self.today:
                try:
                    self._get(p)
                except Exception as e:       # one bad transcript must not drop the snapshot
                    self._log_once('today error', e)
            keep.update(self.today)
            for p in self.cache.keys() - keep:
                del self.cache[p]

        day = time.localtime(now)[:3]
        io = cr = 0
        for t in self.cache.values():
            b = t.day.get(day)
            if b:
                io += b[0]
                cr += b[1]
        return {'live': rows, 'ended': ended, 'today': [io, cr], 'limits': limits, 'tmux': panes, 'time': now}


def fmt_start(ts):
    tm = time.localtime(ts)
    return f'{tm.tm_mday} {time.strftime("%b %H:%M", tm)}'


def tag_same_names(rows):
    """Claude sessions sharing a name (often the same auto title) get their start time, popping '_first'."""
    counts = {}
    for r in rows:
        counts[r['name']] = counts.get(r['name'], 0) + 1
    for r in rows:
        first = r.pop('_first', None)
        if counts[r['name']] > 1 and first:
            r['name'] += ' · ' + fmt_start(first)


class CodexTranscript(Transcript):
    """ChatGPT desktop / Codex CLI rollout: token totals, context, turn state and plan limits, read incrementally."""
    __slots__ = ('originator', 'turn_open', 'turn_ts', 'done_ts', 'limits', 'limits_ts', '_prev')

    def __init__(self, path):
        super().__init__(path)
        self.originator = self.turn_ts = self.done_ts = self.limits = self.limits_ts = self._prev = None
        self.turn_open = False

    def _feed(self, line):
        if not (b'"token_count"' in line or b'"task_' in line or b'"turn_' in line or b'"session_meta"' in line):
            return
        try:
            d = json.loads(line)
        except ValueError:
            return
        t, p = d.get('type'), d.get('payload') or {}
        ts = _ts(d.get('timestamp'))
        if ts:
            if self.last_ts and 0 < ts - self.last_ts < IDLE_GAP_S:
                self.active += ts - self.last_ts
            if self.first_ts is None:
                self.first_ts = ts
            self.last_ts = max(ts, self.last_ts or 0)
        if t == 'session_meta':
            self.cwd, self.originator = p.get('cwd'), p.get('originator')
        elif t == 'turn_context':
            self.cwd = p.get('cwd') or self.cwd
            if p.get('model'):
                self.model = p['model']
                self.models[self.model] = None
        elif t == 'event_msg':
            kind = p.get('type')
            if kind == 'task_started':
                self.turn_open, self.turn_ts = True, ts
                self.window = p.get('model_context_window') or self.window
            elif kind in ('task_complete', 'turn_aborted'):
                self.turn_open, self.done_ts = False, ts
            elif kind == 'token_count':
                self._tokens(p, ts)

    def _tokens(self, p, ts):
        info = p.get('info') or {}
        self.window = info.get('model_context_window') or self.window
        tot, last = info.get('total_token_usage'), info.get('last_token_usage')
        if tot:
            cached = tot.get('cached_input_tokens') or 0
            u4 = [max((tot.get('input_tokens') or 0) - cached, 0), tot.get('output_tokens') or 0,
                  cached, tot.get('cache_write_input_tokens') or 0]
            # Totals are cumulative, so today's share is the growth since the previous event.
            prev, self._prev, self.tok = self._prev or [0, 0, 0, 0], u4, u4
            if ts:
                b = self.day.setdefault(time.localtime(ts)[:3], [0, 0])
                b[0] += (u4[0] - prev[0]) + (u4[1] - prev[1]) + (u4[3] - prev[3])
                b[1] += u4[2] - prev[2]
        if last:
            self.ctx = last.get('total_tokens') or 0
        if p.get('rate_limits') and ts:
            self.limits, self.limits_ts = p['rate_limits'], ts


class CodexSource:
    """Threads from ~/.codex (ChatGPT desktop app and Codex CLI): list from the state DB, details from rollouts."""

    def __init__(self, mon):
        self.mon = mon
        self.threads = []
        self._db_sig = None
        # (checked at, app running, CLI cwds, rollouts held by codex CLI processes, rollouts held by the app daemon)
        self._procs = (0.0, False, frozenset(), frozenset(), frozenset())

    @staticmethod
    def _db_path():
        dbs = glob.glob(os.path.join(CODEX_DIR, 'state_*.sqlite'))
        return max(dbs, key=lambda p: int(re.sub(r'\D', '', os.path.basename(p)) or 0)) if dbs else None

    def _load_threads(self):
        db = self._db_path()
        if not db:
            self.threads = []
            return
        sig = tuple(os.stat(p).st_mtime_ns if os.path.exists(p) else 0 for p in (db, db + '-wal'))
        if sig == self._db_sig:          # reread only when the DB changed
            return
        try:
            con = sqlite3.connect(f'file:{db}?mode=ro', uri=True, timeout=1)
            try:
                con.row_factory = sqlite3.Row
                rows = con.execute(
                    'SELECT id, rollout_path, cwd, title, name, model, originator, '
                    'COALESCE(updated_at_ms, updated_at * 1000) AS updated_ms, '
                    'COALESCE(created_at_ms, created_at * 1000) AS created_ms '
                    'FROM threads WHERE archived = 0 ORDER BY updated_ms DESC LIMIT ?', (HISTORY_MAX,)).fetchall()
            finally:
                con.close()
        except sqlite3.Error as e:
            print('codex db unreadable:', e, file=sys.stderr)
            return
        self.threads, self._db_sig = [dict(r) for r in rows], sig

    def _running(self, now):
        # Cached /proc scan: ChatGPT app running, interactive `codex` folders, and rollouts held open by codex.
        if now - self._procs[0] < CODEX_PROC_S:
            return self._procs[1:]
        app, cwds, held_cli, held_app = False, set(), set(), set()
        for pid, (comm, *_rest) in self.mon.procs(now).items():
            if comm == 'ChatGPT':
                app = True
            elif comm == 'codex':
                try:
                    with open(f'/proc/{pid}/cmdline', 'rb') as f:
                        daemon = b'app-server' in f.read()
                    # The shared app-server daemon also holds files of closed CLI threads, so keep it separate.
                    (held_app if daemon else held_cli).update(self._open_rollouts(pid))
                    if not daemon:
                        cwds.add(os.readlink(f'/proc/{pid}/cwd'))
                except OSError:
                    pass
        self._procs = (now, app, frozenset(cwds), frozenset(held_cli), frozenset(held_app))
        return self._procs[1:]

    @staticmethod
    def _open_rollouts(pid):
        # The codex app-server keeps an open thread's rollout file open, which is an exact "open" signal.
        out = []
        try:
            for fd in os.listdir(f'/proc/{pid}/fd'):
                try:
                    target = os.readlink(f'/proc/{pid}/fd/{fd}')
                except OSError:
                    continue
                if target.endswith('.jsonl') and '/rollout-' in target:
                    out.append(target)
        except OSError:
            pass
        return out

    def scan(self, now):
        self._load_threads()
        app, cli_cwds, held_cli, held_app = self._running(now)
        live, ended, keep, limits = [], [], set(), None
        # When the app keeps a thread file open, that is exactly the open thread; recency is only a fallback.
        app_exact = app and any(th.get('rollout_path') in held_app for th in self.threads)
        for th in self.threads:
            p = th.get('rollout_path')
            if not p:
                continue
            t = self.mon._get(p, CodexTranscript)
            keep.add(p)
            try:
                mtime = os.stat(p).st_mtime
            except OSError:
                mtime = (th.get('updated_ms') or 0) / 1000
            cwd = th.get('cwd') or t.cwd or ''
            in_app = 'desktop' in (th.get('originator') or t.originator or '').lower()
            recent = now - max(mtime, (th.get('updated_ms') or 0) / 1000) < CODEX_ACTIVE_S
            busy = t.turn_open and now - mtime < CODEX_STALE_S
            if in_app:
                is_live = busy or p in held_app or (recent and app and not app_exact)
            else:            # a CLI thread is open only while a `codex` terminal process runs it
                is_live = busy or p in held_cli or (recent and cwd in cli_cwds)
            name = (th.get('name') or th.get('title') or os.path.basename(cwd) or th['id'][:8]).strip()
            name = name if len(name) <= 40 else name[:39] + '…'
            title = (th.get('title') or '').strip()
            hint = (title if title and title.lower() != name.lower() else None,
                    t.first_ts or (th.get('created_ms') or 0) / 1000 or None)
            (live if is_live else ended).append({
                'agent': 'codex', 'key': 'codex:' + th['id'], 'sid': th['id'], 'name': name,
                'title': None, 'cwd': cwd, 'pid': None, 'where': 'ChatGPT app' if in_app else 'Codex CLI', 'estimated': False, 'turn_start': t.turn_ts,
                'status': ('busy' if busy else 'idle') if is_live else 'ended',
                'started': t.first_ts or (th.get('created_ms') or 0) / 1000 or None,
                'since': t.turn_ts if busy else (t.done_ts or t.last_ts),
                'last': t.last_ts or mtime, 'active': t.active,
                'model': t.model or th.get('model'), 'models': list(t.models), 'tok': list(t.tok),
                'ctx': t.ctx, 'window': t.window, 'cost': None, 'api_ms': None, '_hint': hint})
            if t.limits and (limits is None or t.limits_ts > limits[0]):
                limits = (t.limits_ts, t.limits)
        # The app keeps sibling threads with the same name loaded; list one per name+folder as running
        # (busy first, then most recent) and move the rest to the past sessions.
        best = {}
        for r in live:
            k, cur = (r['name'], r['cwd']), best.get((r['name'], r['cwd']))
            if cur is None or (r['status'] == 'busy', r['last'] or 0) > (cur['status'] == 'busy', cur['last'] or 0):
                best[k] = r
        winners = {id(r) for r in best.values()}
        for r in live:
            if id(r) not in winners:
                r['status'] = 'ended'
                ended.append(r)
        live = [r for r in live if id(r) in winners]
        # Same-named past threads get their first message and start time so they can be told apart.
        for rows in (live, ended):
            counts = {}
            for r in rows:
                counts[r['name']] = counts.get(r['name'], 0) + 1
            for r in rows:
                first, started = r.pop('_hint')
                if counts[r['name']] > 1:
                    r['name'] += ''.join((f' · "{first[:20]}"' if first else '',
                                          ' · ' + fmt_start(started) if started else ''))
        return live, ended, keep, limits and limits[1]


# ---------------------------------------------------------------- tmux: sessions opened in the app window

TMUX = shutil.which('tmux')
TMUX_SOCK = 'agent-tray'        # private server (tmux -L), never the user's own tmux
TMUX_CONF = os.path.join(CACHE_DIR, 'tmux.conf')
TMUX_UNIT = 'agent-tray-tmux'
TMUX_CONF_TEXT = """\
# Written by Agent Tray for its own tmux server (tmux -L agent-tray); changes here are overwritten.
# No prefix key, so Ctrl+B and Esc reach Claude Code / Codex. Mouse wheel scrolls the history.
set -g prefix None
unbind-key -a -T prefix
set -g status off
set -g mouse on
set -g escape-time 10
set -g remain-on-exit on
set -g default-terminal tmux-256color
set -g extended-keys on
set -g history-limit 50000
set -g mode-keys emacs
# Selecting: a drag past the edge scrolls, the wheel and arrow keys extend it, and it stays highlighted until
# Agent Tray copies it (Ctrl+Shift+C). source-file can't bring back a default an older version unbound.
bind -n WheelUpPane if -F "#{||:#{alternate_on},#{pane_in_mode},#{mouse_any_flag}}" { send -M } { copy-mode }
bind -T copy-mode WheelDownPane select-pane \\; if -F "#{selection_present}" { send -X -N 5 scroll-down } { send -X -N 5 scroll-down-and-cancel }
unbind -T copy-mode MouseDragEnd1Pane
bind -T copy-mode MouseDown1Pane select-pane \\; send -X clear-selection
bind -n DoubleClick1Pane select-pane -t = \\; if -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" { send -M } { copy-mode -H ; send -X select-word }
bind -n TripleClick1Pane select-pane -t = \\; if -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" { send -M } { copy-mode -H ; send -X select-line }
bind -T copy-mode DoubleClick1Pane select-pane \\; send -X select-word
bind -T copy-mode TripleClick1Pane select-pane \\; send -X select-line
"""
# Each agent gets its own systemd scope (like a terminal tab), so one OOM kill can't take every session;
# systemd-run --scope execs in place, so the pane pid stays the agent's pid.
_USER_SYSTEMD = os.path.join(os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}', 'systemd', 'private')
PANE_EXEC = ('exec systemd-run --user --scope --collect --quiet -- "$0" "$@"'
             if shutil.which('systemd-run') and os.path.exists(_USER_SYSTEMD) else 'exec "$0" "$@"')
TMUX_FMT = '#{session_name}\t#{pane_pid}\t#{pane_dead}\t#{@agent}\t#{@sid}\t#{@order}\t#{pane_start_path}'


def tmux(*args):
    """Runs one command on the app's private tmux server; its stdout, or None if it failed."""
    if not TMUX:
        return None
    env = {k: v for k, v in os.environ.items() if k not in ('TMUX', 'TMUX_PANE')}
    try:
        p = subprocess.run([TMUX, '-L', TMUX_SOCK, '-f', TMUX_CONF, *args], env=env,
                           capture_output=True, text=True, errors='replace', timeout=5)
    except (OSError, subprocess.TimeoutExpired) as e:
        print('tmux', args[0], 'failed:', e, file=sys.stderr)
        return None
    return p.stdout if p.returncode == 0 else None


def tmux_socket():
    return os.path.join(os.environ.get('TMUX_TMPDIR') or '/tmp', f'tmux-{os.getuid()}', TMUX_SOCK)


def tmux_target(name):
    return f'={name}:'           # exact session name; plain "at-1" would also match "at-10"


def tmux_parse(out):
    """list-panes output -> {session: {'pid', 'dead', 'agent', 'sid', 'order', 'cwd'}}."""
    panes = {}
    for line in (out or '').splitlines():
        f = line.split('\t', 6)         # the path is last, so a tab inside it stays in it
        if len(f) == 7 and f[1].isdigit():
            panes[f[0]] = {'pid': int(f[1]), 'dead': f[2] == '1', 'agent': f[3], 'sid': f[4] or None,
                           'order': int(f[5]) if f[5].isdigit() else None, 'cwd': f[6]}
    return panes


def tmux_panes():
    # Checks the socket first, so a scan never runs tmux while its server isn't up.
    if not os.path.exists(tmux_socket()):
        return {}
    return tmux_parse(tmux('list-panes', '-a', '-F', TMUX_FMT))


def tmux_sync_conf():
    """Writes tmux.conf if this version changed it; a server still running from before gets it via source-file."""
    try:
        with open(TMUX_CONF) as f:
            if f.read() == TMUX_CONF_TEXT:
                return
    except OSError:
        pass
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(TMUX_CONF, 'w') as f:
            f.write(TMUX_CONF_TEXT)
    except OSError as e:
        print('could not write tmux.conf:', e, file=sys.stderr)
        return
    if tmux('list-sessions') is not None:
        tmux('source-file', TMUX_CONF)


def tmux_server():
    """Starts the private server as its own systemd user service, so it outlives the app; False if unavailable."""
    if not TMUX:
        return False
    tmux_sync_conf()
    if tmux('list-sessions') is not None:
        return True
    try:
        p = subprocess.run(['systemd-run', '--user', '--quiet', '--collect', f'--unit={TMUX_UNIT}', '--',
                            TMUX, '-L', TMUX_SOCK, '-f', TMUX_CONF, '-D'], timeout=10, capture_output=True, text=True)
        if p.returncode:
            print('systemd-run failed; tmux will start its own server:', p.stderr.strip(), file=sys.stderr)
            return True
    except (OSError, subprocess.TimeoutExpired) as e:
        print('systemd-run failed; tmux will start its own server:', e, file=sys.stderr)
        return True
    for _ in range(40):
        if tmux('list-sessions') is not None:
            return True
        time.sleep(0.05)
    return True                  # new-session starts a server itself if the service didn't come up


def tmux_new(agent, cwd, argv, sid=None):
    """New detached tmux session running argv through a login shell (the user's PATH); its name, or None."""
    if not tmux_server():
        return None
    taken = set((tmux('list-sessions', '-F', '#{session_name}') or '').split())
    n = 1
    while f'at-{n}' in taken:
        n += 1
    name = f'at-{n}'
    cwd = cwd if os.path.isdir(cwd or '') else HOME
    if tmux('new-session', '-d', '-s', name, '-c', cwd, '-x', '160', '-y', '48', '--',
            'bash', '-lc', PANE_EXEC, *argv) is None:
        return None
    tmux('set-option', '-t', tmux_target(name), '@agent', agent)
    if sid:
        tmux('set-option', '-t', tmux_target(name), '@sid', sid)
    return name


def tmux_resume(name, argv):
    # Restarts the agent in the same dead pane. No -k: tmux refuses a live pane, so a stale "ended" never kills one.
    return tmux('respawn-pane', '-t', tmux_target(name), '--', 'bash', '-lc', PANE_EXEC, *argv) is not None


def tmux_dead(name):
    # Asked right before acting, not taken from a snapshot that may be seconds old.
    return (tmux('display-message', '-p', '-t', tmux_target(name), '#{pane_dead}') or '').strip() == '1'


def match_tmux(rows, panes, held):
    """Sets r['tmux'] on rows running in one of the app's tmux sessions: Claude by pane pid (the pane execs
    the agent), Codex by the rollout file its process holds open (held: thread id -> (name, pid, start))."""
    by_pid = {p['pid']: name for name, p in panes.items() if not p['dead']}
    for r in rows:
        if r['agent'] == 'claude':
            r['tmux'] = by_pid.get(r['pid'])
        else:
            r['tmux'], r['tmux_pid'], r['tmux_start'] = held.get(r['sid'], (None, None, None))


def _children(pid):
    try:
        with open(f'/proc/{pid}/task/{pid}/children') as f:
            return [int(x) for x in f.read().split()]
    except (OSError, ValueError):
        return []


# ---------------------------------------------------------------- git: the window's Changes panel (read-only)

GIT = shutil.which('git')
# Same output whatever the user's git config: no colour, external diff tools, fsmonitor hooks or pathspec magic.
GIT_ENV = {'GIT_OPTIONAL_LOCKS': '0', 'GIT_TERMINAL_PROMPT': '0', 'LC_ALL': 'C', 'GIT_LITERAL_PATHSPECS': '1'}
GIT_CFG = ['-c', 'core.fsmonitor=false', '-c', 'color.ui=never', '-c', 'diff.external=']
DIFF = ['diff', '--no-color', '--no-ext-diff', '--no-textconv', '-M']   # no repo-configured textconv programs
CHANGES_MAX = 500       # files listed in the panel
DIFF_MAX_LINES = 4000   # bigger diffs show their size instead


def _change_code(xy, sub=b'N'):
    # One letter per file: the worktree side (Y) unless unchanged, else the index side (X).
    if xy[:1] == b'A':                       # new against HEAD, even if edited again since staging
        return 'A'
    c = chr(xy[1]) if xy[1:2] != b'.' else chr(xy[0])
    return 'M' if sub[:1] == b'S' or c == 'T' else 'A' if c == 'C' else c


def parse_status_v2(data):
    """`git status --porcelain=v2 -z --branch` -> (branch info, [(code, path, orig_path)]); paths are bytes."""
    info = {'oid': None, 'head': None, 'upstream': None, 'ahead': 0, 'behind': 0}
    entries, fields, i = [], data.split(b'\0'), 0
    while i < len(fields):
        f = fields[i]
        i += 1
        if f.startswith(b'# '):
            key, _, val = f[2:].partition(b' ')
            if key == b'branch.ab':
                a, b = val.split()
                info['ahead'], info['behind'] = int(a), -int(b)
            elif key in (b'branch.oid', b'branch.head', b'branch.upstream'):
                info[key.decode()[7:]] = val.decode('utf-8', 'replace')
        elif f[:2] == b'1 ':
            p = f.split(b' ', 8)
            entries.append((_change_code(p[1], p[2]), p[8], None))
        elif f[:2] == b'2 ':
            p = f.split(b' ', 9)
            entries.append(('R' if p[1][:1] == b'R' or p[1][1:2] == b'R' else 'A', p[9], fields[i]))
            i += 1                           # a rename is followed by its original path
        elif f[:2] == b'u ':
            entries.append(('U', f.split(b' ', 10)[10], None))
        elif f[:2] == b'? ':
            entries.append(('?', f[2:], None))
        # '!' (ignored) and anything newer: skipped
    return info, entries


def parse_numstat_z(data):
    """`git diff --numstat -z` -> {path: (added, deleted)}, None for binary files; paths are bytes."""
    out, fields, i = {}, data.split(b'\0'), 0
    while i < len(fields):
        f = fields[i]
        i += 1
        if not f:
            continue
        a, d, path = f.split(b'\t', 2)
        if not path:                         # rename: "a\td\t" NUL old NUL new
            path, i = fields[i + 1], i + 2
        out[path] = None if a == b'-' else (int(a), int(d))
    return out


def merge_changes(entries, numstat):
    """Rows for the panel, in path order: dicts with code, path, orig, add, dele, binary."""
    rows = []
    for code, path, orig in sorted(entries, key=lambda e: e[1]):
        n = numstat.get(path, False)
        rows.append({'code': code, 'path': path, 'orig': orig, 'binary': n is None,
                     'add': n[0] if n else None, 'dele': n[1] if n else None})
    return rows


def diff_line_kind(line):
    if line.startswith(('diff ', 'index ', '--- ', '+++ ', 'new file', 'deleted file', 'similarity', 'rename ',
                        'old mode', 'new mode', 'Binary files')):
        return 'meta'
    return {'@': 'hunk', '+': 'add', '-': 'del'}.get(line[:1], 'ctx')


def show_path(b):
    """A path from git (bytes) as safe label text: invalid UTF-8 and control characters replaced."""
    return ''.join(c if c.isprintable() else '�' for c in b.decode('utf-8', 'replace'))


# ---------------------------------------------------------------- Claude Code hooks (exact status)

CLAUDE_SETTINGS = os.path.join(CLAUDE_DIR, 'settings.json')
HOOK_SCRIPT = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'agent_tray_hook.py')


def _hook_command():
    # --hook marks the command as ours (for _edit_hooks and install.sh); || true: a missing file must never
    # exit 2, which Claude Code treats as "block the prompt". -I -S: fast start, no user site or PYTHON* env.
    return f'{shlex.quote(sys.executable)} -I -S {shlex.quote(HOOK_SCRIPT)} --hook || true'


def _edit_hooks(add):
    # Merge our hook into ~/.claude/settings.json without touching anything else; keeps a backup.
    try:
        with open(CLAUDE_SETTINGS) as f:
            cfg = json.load(f)
    except FileNotFoundError:
        cfg = {}
    except ValueError:
        print(f'{CLAUDE_SETTINGS} is not valid JSON; not changing it.')
        return False
    before = json.dumps(cfg, sort_keys=True)
    hooks = cfg.setdefault('hooks', {})
    for ev in HOOK_EVENTS:
        groups = [g for g in hooks.get(ev, [])
                  if not any('--hook' in h.get('command', '') and ('agent_tray' in h.get('command', '')
                             or 'agent-tray' in h.get('command', '')) for h in g.get('hooks', []))]
        if add:
            groups.append({'hooks': [{'type': 'command', 'command': _hook_command(), 'timeout': 5}]})
        if groups:
            hooks[ev] = groups
        else:
            hooks.pop(ev, None)
    if not hooks:
        cfg.pop('hooks')
    if json.dumps(cfg, sort_keys=True) == before:
        return True
    if os.path.exists(CLAUDE_SETTINGS):
        shutil.copy2(CLAUDE_SETTINGS, f'{CLAUDE_SETTINGS}.agent-tray-backup')
    tmp = CLAUDE_SETTINGS + '.agent-tray.tmp'
    os.makedirs(CLAUDE_DIR, exist_ok=True)   # installing before Claude Code has ever run
    with open(tmp, 'w') as f:
        json.dump(cfg, f, indent=2)
        f.write('\n')
    os.replace(tmp, CLAUDE_SETTINGS)
    return True


# ---------------------------------------------------------------- startup (before GTK is loaded)

APP_ID = 'io.github.lincechacko.AgentTray'   # D-Bus name, Wayland app_id and .desktop file name


def _detach():
    # Started from a terminal: fork into the background so closing the terminal doesn't remove the icon.
    if os.fork():
        os._exit(0)
    os.setsid()
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)


def _log_to_file():
    # Primary instance only: a second launch just hands over to it and must not truncate its log.
    os.makedirs(CACHE_DIR, exist_ok=True)
    log = os.open(os.path.join(CACHE_DIR, 'agent-tray.log'), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    os.dup2(log, 1)
    os.dup2(log, 2)


def favorites_with(favs, app, add):
    # Dock favourites with `app` pinned (appended if missing, else left where the user put it) or removed.
    if add:
        return list(favs) if app in favs else list(favs) + [app]
    return [f for f in favs if f != app]


def _dock_pin(add):
    from gi.repository import Gio
    src = Gio.SettingsSchemaSource.get_default()
    if not src or not src.lookup('org.gnome.shell', True):
        print('No GNOME Shell dock here; skipping the dock pin.')
        return
    s = Gio.Settings.new('org.gnome.shell')
    favs = favorites_with(s.get_strv('favorite-apps'), 'agent-tray.desktop', False)   # old install's entry
    s.set_strv('favorite-apps', favorites_with(favs, APP_ID + '.desktop', add))
    Gio.Settings.sync()


if __name__ == '__main__':
    if '--version' in sys.argv:              # before the fork and GTK: works without a display
        print('agent-tray', __version__)
        sys.exit(0)
    if '--hook' in sys.argv:                 # called by Claude Code: must stay fast, no GTK
        run_hook()
        sys.exit(0)
    if '--install-hooks' in sys.argv or '--remove-hooks' in sys.argv:
        add = '--install-hooks' in sys.argv
        ok = _edit_hooks(add)
        print(('Claude Code hooks ' + ('installed' if add else 'removed')) if ok else 'Hooks unchanged.')
        sys.exit(0 if ok else 1)
    if '--dump' in sys.argv:
        print(json.dumps(Monitor().scan(), indent=1))
        sys.exit(0)
    if '--pin' in sys.argv or '--unpin' in sys.argv:
        _dock_pin('--pin' in sys.argv)
        sys.exit(0)
    # Single instance is Gtk.Application's job (D-Bus): a second launch hands over and exits.
    quick = {'--foreground', '-h', '--help', '--help-all'} & set(sys.argv)     # these must not fork first
    if not quick and sys.stdin and sys.stdin.isatty():
        _detach()
    # Inherited from a terminal tab; gnome-terminal would try to attach new windows to that (maybe closed) tab.
    for _k in ('GNOME_TERMINAL_SCREEN', 'GNOME_TERMINAL_SERVICE'):
        os.environ.pop(_k, None)

import gi  # noqa: E402  (imported after fork so the child owns the display connection)
gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
gi.require_version('Pango', '1.0')
gi.require_version('GdkPixbuf', '2.0')
gi.require_version('AyatanaAppIndicator3', '0.1')
from gi.repository import AyatanaAppIndicator3 as AI, Gdk, GdkPixbuf, Gio, GLib, GObject, Gtk, Pango  # noqa: E402
try:
    gi.require_version('Vte', '2.91')
    from gi.repository import Vte  # noqa: E402
except (ValueError, ImportError):
    Vte = None    # no embedded terminals: sessions open in gnome-terminal as before

NAVY, DUSK = ('#2B4A86', '#0A1026'), ('#3B4150', '#181B22')
SPARK, SPARK_GREY, PLANET_GREEN = '#C9B6FF', '#A3A8B3', ('#7CF2A8', '#1C9A52')
CLAUDE_C, CODEX_C = '#E8835C', '#10A37F'   # per-agent colours used in the menu and window
RING, RING_GREY, SAT_GLOW = '#FFDCC8', '#9CA3AF', '#6FF7E0'
AMBER, RED = ('#FCD34D', '#D97706'), ('#F87171', '#B91C1C')
ANIM_MS = {'spawn': 85, 'done': 120, 'close': 110, 'warn': 110, 'full': 110, 'orbit': 200, 'ignite': 80}
SAT_COLORS = {'claude': '#FF9F6E', 'codex': '#3DDCA8'}   # busy satellite glow per agent
NOTIFY_MIN_S = 10     # only popup for tasks that ran at least this long
# Chimes as [(start s, Hz)], volume: rising "mission complete", falling "heads-up", low "limit" nudge.
CHIMES = {'done': ([(0, 659.25), (0.11, 987.77), (0.22, 1318.5)], .32),
          'warn': ([(0, 783.99), (0.16, 587.33)], .28),
          'limit': ([(0, 523.25), (0.14, 523.25), (0.28, 392.0)], .28)}
LABEL_FLASH_S = 4     # how long an event message stays next to the icon
# Preferences window settings (saved in prefs.json). Context levels are % used; warnings re-arm 10 points
# below the warn level (after /compact or /clear). question_bg: Claude Code's "your message" bar (greys 236/237).
SETTINGS_DEFAULT = {'sound': True, 'ctx_warn': 80, 'ctx_full': 95, 'term_font': 'Monospace 11',
                    'question_bg': '#3B6FB6'}
SETTINGS = dict(SETTINGS_DEFAULT)      # filled from prefs.json by App.__init__
REPO_URL = 'https://github.com/lincechacko-FSW/agent-tray'
END_GRACE_S = 5       # seconds to wait after a polite stop before offering Force stop
LIMIT_WARN = 0.80     # ChatGPT plan window (5-hour / weekly) usage that triggers a popup
WARN_ACTIVE_S = 3600  # context warnings only for sessions with a message in the last hour

STARS = ((5.5, 6, 1.0), (26.5, 5, .8), (4.8, 24.5, .7), (27.5, 26.5, .9), (15.5, 3.2, .6), (21.5, 29.2, .6))
ORBIT_RX, ORBIT_RY = 13, 4.2
ROCKET = ('<path d="M-2.2 1.8 L-4.4 6 L-2 5 Z M2.2 1.8 L4.4 6 L2 5 Z" fill="#E8855A"/>'
          '<path d="M0 -7.5 C3.2 -4.5 3.2 2 2.2 5 L-2.2 5 C-3.2 2 -3.2 -4.5 0 -7.5 Z" fill="#fff"/>'
          '<circle cx="0" cy="-1.8" r="1.4" fill="#5AB0FF"/>')


def _mix(a, b, t):
    pa, pb = (tuple(int(c[i:i + 2], 16) for i in (1, 3, 5)) for c in (a, b))
    return '#%02x%02x%02x' % tuple(round(x + (y - x) * t) for x, y in zip(pa, pb))


def _grad(gid, c, x2=1, y2=1):
    return (f'<linearGradient id="{gid}" x1="0" y1="0" x2="{x2}" y2="{y2}">'
            f'<stop offset="0" stop-color="{c[0]}"/><stop offset="1" stop-color="{c[1]}"/></linearGradient>')


def _stars(twinkle, dim, warp):
    # twinkle=None keeps stars steady; warp stretches them into streaks during a launch.
    out = []
    for i, (x, y, r) in enumerate(STARS):
        a = (.75 if twinkle is None else .3 + .7 * ((i + twinkle) % 3 == 0)) * dim
        if warp:
            out.append(f'<line x1="{x}" y1="{y}" x2="{x}" y2="{y + 5 * warp:.1f}" stroke="#fff" '
                       f'stroke-width="{r:.2f}" stroke-linecap="round" opacity="{a:.2f}"/>')
        else:
            out.append(f'<circle cx="{x}" cy="{y}" r="{r:.2f}" fill="#fff" opacity="{a:.2f}"/>')
    return ''.join(out)


def _satellite(theta, glow=SAT_GLOW):
    # Glowing satellite plus a fading trail, in the orbit's own (untilted) coordinates.
    out = []
    for k, (a, r) in enumerate(((.18, 1.0), (.35, 1.3), (1.0, 1.9))):
        t = theta - (2 - k) * .32
        x, y = ORBIT_RX * math.cos(t), ORBIT_RY * math.sin(t)
        if k == 2:
            out.append(f'<circle cx="{x:.2f}" cy="{y:.2f}" r="3.6" fill="{glow}" opacity=".45"/>')
        out.append(f'<circle cx="{x:.2f}" cy="{y:.2f}" r="{r}" fill="{glow if k < 2 else "#fff"}" '
                   f'opacity="{a:.2f}"/>')
    return ''.join(out)


def _star4(x, y, r, fill):
    k = .2 * r
    return (f'<path d="M{x} {y - r} C{x + k} {y - k} {x + k} {y - k} {x + r} {y} '
            f'C{x + k} {y + k} {x + k} {y + k} {x} {y + r} C{x - k} {y + k} {x - k} {y + k} {x - r} {y} '
            f'C{x - k} {y - k} {x - k} {y - k} {x} {y - r} Z" fill="{fill}"/>')


def _spark(color):
    # Generic "AI" mark: one large four-point star with two small white companions.
    return _star4(-1.6, 1.4, 9.2, color) + _star4(6.4, -6.2, 3.6, '#fff') + _star4(7.2, 5.6, 2.2, '#fff')


def _claude_logo(color=CLAUDE_C, k=1.0):
    rays = ''.join(f'<line x1="0" y1="{-1.6 * k:.2f}" x2="0" y2="{-ln * k:.2f}" transform="rotate({i * 36})"/>'
                   for i, ln in enumerate((7, 5.8) * 5))
    return (f'<g stroke="{color}" stroke-width="{2 * k:.2f}" stroke-linecap="round">{rays}'
            f'<circle r="{1.8 * k:.2f}" fill="{color}" stroke="none"/></g>')


def _codex_logo(color=CODEX_C, k=1.0):
    pts = ' '.join(f'{6.4 * k * math.cos(math.radians(a)):.2f},{6.4 * k * math.sin(math.radians(a)):.2f}'
                   for a in range(30, 390, 60))
    return (f'<polygon points="{pts}" fill="none" stroke="{color}" stroke-width="{2 * k:.2f}" stroke-linejoin="round"/>'
            f'<circle r="{2.4 * k:.2f}" fill="{color}"/>')


def agent_logo_svg(agent):
    """20px agent mark: orange spark for Claude Code, teal hexagon for ChatGPT / Codex."""
    body = _claude_logo() if agent == 'claude' else _codex_logo()
    return f'<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="-10 -10 20 20">{body}</svg>'


def space_svg(bg=NAVY, body=SPARK, ring=RING, scale=1.0, rot=0.0, dy=0.0, fade=1.0, sats=(), check=False,
              rocket=None, flame=1.0, warp=0.0, burst=None, twinkle=None, dim=1.0, shock=None):
    """Starry badge with the AI mark in a faint orbit; extras: satellites [(angle, glow)], rocket, check planet,
    starburst, and shock=(radius, colour, opacity) for the ignition ring."""
    s = ['<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32" viewBox="0 0 32 32"><defs>',
         _grad('bg', bg, 0.4, 1), _grad('p', PLANET_GREEN), '</defs>',
         '<rect x="0" y="0" width="32" height="32" rx="8" fill="url(#bg)"/>', _stars(twinkle, dim, warp)]
    if body:
        orbit = '<g transform="rotate(-20)">'
        back = ''.join(_satellite(a, g) for a, g in sats if math.sin(a) < 0)
        front = ''.join(_satellite(a, g) for a, g in sats if math.sin(a) >= 0)
        s.append(f'<g opacity="{fade:.2f}" transform="translate(16 {16 + dy:.2f}) scale({scale:.3f})">'
                 f'{orbit}<ellipse rx="{ORBIT_RX}" ry="{ORBIT_RY}" fill="none" stroke="{ring}" stroke-width="1.3" '
                 f'opacity=".4"/>{back}</g>')
        if check:
            s.append('<circle r="7.6" fill="url(#p)"/><circle cx="-2.4" cy="-2.6" r="2.3" fill="#fff" opacity=".28"/>'
                     '<path d="M-3.8 0.2 L-1.1 3 L4 -2.6" fill="none" stroke="#fff" stroke-width="2.4" '
                     'stroke-linecap="round" stroke-linejoin="round"/>')
        else:
            s.append(f'<g transform="rotate({rot:.1f})">{_spark(body)}</g>')
        s.append(f'{orbit}{front}</g></g>')
    if shock:
        r, color, a = shock
        s.append(f'<circle cx="16" cy="16" r="{r:.1f}" fill="none" stroke="{color}" stroke-width="2.2" '
                 f'opacity="{a:.2f}"/><circle cx="16" cy="16" r="{r * .6:.1f}" fill="{color}" opacity="{a * .25:.2f}"/>')
    if rocket is not None:
        s.append(f'<g transform="translate(16 {rocket:.1f}) scale(1.3)">'
                 f'<path d="M-1.7 5 Q0 {5 + 6 * flame:.1f} 1.7 5 Z" fill="#FFC04D"/>'
                 f'<path d="M-0.9 5 Q0 {5 + 3.5 * flame:.1f} 0.9 5 Z" fill="#FF6B3D"/>{ROCKET}</g>')
    if burst is not None:
        # four-point stars bursting outward from the centre
        for ang in (45, 135, 225, 315):
            d, z = 9 + 6 * burst, 2.6 * (1 - burst) + .8
            x, y = 16 + d * math.cos(math.radians(ang)), 16 + d * math.sin(math.radians(ang))
            s.append(f'<path d="M{x:.1f} {y - z:.1f} L{x + z * .3:.1f} {y - z * .3:.1f} L{x + z:.1f} {y:.1f} '
                     f'L{x + z * .3:.1f} {y + z * .3:.1f} L{x:.1f} {y + z:.1f} L{x - z * .3:.1f} {y + z * .3:.1f} '
                     f'L{x - z:.1f} {y:.1f} L{x - z * .3:.1f} {y - z * .3:.1f} Z" fill="#FFF3B0" '
                     f'opacity="{1 - burst * .8:.2f}"/>')
    s.append('</svg>')
    return ''.join(s)


def alert_svg(grad, pop=1.0, scale=1.0, flash=0.0):
    """Full amber/red badge with a bold "!" for context warnings."""
    s = ['<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32" viewBox="0 0 32 32"><defs>',
         _grad('g', grad), f'</defs><g transform="translate(16 16) scale({pop:.3f}) translate(-16 -16)">'
         '<rect x="0" y="0" width="32" height="32" rx="8" fill="url(#g)"/>']
    if flash:
        s.append(f'<rect x="0" y="0" width="32" height="32" rx="8" fill="#fff" opacity="{flash:.2f}"/>')
    s.append(f'<g stroke="#fff" stroke-width="4.4" stroke-linecap="round" '
             f'transform="translate(16 16) scale({scale:.3f}) translate(-16 -16)">'
             '<path d="M16 7.5 L16 18"/><path d="M16 24.4 L16 24.5"/></g></g></svg>')
    return ''.join(s)


def gauge_svg(agent, used):
    """16px context gauge for menu items: agent-coloured ring fills with context used, agent mark inside."""
    color = CLAUDE_C if agent == 'claude' else CODEX_C
    mark = _claude_logo(color, .42) if agent == 'claude' else _codex_logo(color, .42)
    c = 2 * math.pi * 6.6
    return ('<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16">'
            '<circle cx="8" cy="8" r="6.6" fill="none" stroke="#9CA3AF" stroke-opacity=".3" stroke-width="2"/>'
            f'<circle cx="8" cy="8" r="6.6" fill="none" stroke="{color}" stroke-width="2" stroke-linecap="round" '
            f'stroke-dasharray="{c * used:.2f} {c:.2f}" transform="rotate(-90 8 8)"/>'
            f'<g transform="translate(8 8)">{mark}</g></svg>')


def _orbiters(kind, theta):
    # 'both' puts the two agents' satellites on opposite sides of the orbit.
    if kind == 'both':
        return ((theta, SAT_COLORS['claude']), (theta + math.pi, SAT_COLORS['codex']))
    return ((theta, SAT_COLORS[kind]),)


def icon_frames():
    pulse = ((.55, .5, 0), (.75, .8, 0), (.95, 1.15, 0), (1, 1.05, 0), (1, 1, 0), (1, 1, .45), (1, 1, 0),
             (1, 1, .45), (1, 1, 0), (1, 1, 0), (1, 1, 0), (1, 1, 0))
    return {
        'none': [space_svg(DUSK, SPARK_GREY, RING_GREY)],
        'idle': [space_svg()],
        # busy: one satellite per busy agent orbits the mark (orange Claude, teal ChatGPT) while stars twinkle
        **{f'busy_{k}': [space_svg(sats=_orbiters(k, .6))] for k in ('claude', 'codex', 'both')},
        **{f'orbit_{k}': [space_svg(sats=_orbiters(k, .6 + 2 * math.pi * i / 12), twinkle=i // 2) for i in range(12)]
           for k in ('claude', 'codex', 'both')},
        # a session starts working: the mark flares and a shock ring in the agent's colour expands
        **{f'ignite_{k}': [space_svg(scale=sc, shock=(r, SAT_COLORS[k], a)) for sc, r, a in
                           ((1.0, 5, .9), (1.12, 8, .85), (1.2, 11, .7), (1.12, 13.5, .5), (1.05, 15, .3), (1, 16, .1))]
           for k in ('claude', 'codex')},
        # new session: rocket launches through streaking stars, then the spark spins in
        'spawn': [space_svg(body=None, rocket=y, flame=f, warp=w) for y, f, w in
                  ((33, 1, .3), (26, .75, .6), (19, 1, .9), (12, .75, 1), (5, 1, 1), (-2, .75, .8), (-9, 1, .5))]
                 + [space_svg(scale=p, rot=r, twinkle=k) for p, r, k in
                    ((.35, -80, 0), (.7, -45, 1), (1.12, -12, 2), (1, 0, 0))],
        # task finished: green "mission complete" planet with a check and a starburst
        'done': [space_svg(check=True, scale=p, burst=t, twinkle=i % 3)
                 for i, (p, t) in enumerate(((.5, None), (.8, None), (1.15, 0), (1.05, .2), (1, .4), (1, .6),
                                             (1, .8), (1, None), (1, 0), (1, .35), (1, .7), (1, None), (1, None)))],
        # session closed: the spark sinks, greys out and fades while the stars dim
        'close': [space_svg(body=_mix(SPARK, SPARK_GREY, t), ring=_mix(RING, RING_GREY, t), dy=6 * t,
                            scale=1 - .45 * t, fade=1 - .7 * t, dim=1 - .6 * t) for t in (0, .15, .3, .45, .6, .75, .9, 1)],
        **{name: [alert_svg(grad, p, s, f) for p, s, f in pulse] for name, grad in (('warn', AMBER), ('full', RED))},
    }


def svg_pixbuf(svg, size):
    ld = GdkPixbuf.PixbufLoader.new_with_type('svg')
    ld.set_size(size, size)
    ld.write(svg.encode())
    ld.close()
    return ld.get_pixbuf()


def chime_wav(notes, vol, path, rate=44100, tail=0.9):
    """Soft bell: sine plus fading overtones, 6 ms attack and exponential decay, peak-normalised to vol."""
    n = int(rate * (max(t for t, _ in notes) + tail))
    buf = [0.0] * n
    for start, f in notes:
        s0, w1, w2, w3 = int(start * rate), 2 * math.pi * f / rate, 4 * math.pi * f / rate, 6.02 * math.pi * f / rate
        for i in range(n - s0):
            t = i / rate
            buf[s0 + i] += min(1, t / .006) * math.exp(-t * 5.5) * (
                math.sin(w1 * i) + .35 * math.sin(w2 * i) * math.exp(-t * 4) + .12 * math.sin(w3 * i) * math.exp(-t * 7))
    k = vol * 32767 / (max(abs(x) for x in buf) or 1)
    with wave.open(path, 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack(f'<{n}h', *(int(x * k) for x in buf)))


def sound_path(kind):
    return os.path.join(CACHE_DIR, f'agent-tray-{kind}-v1.wav')


def write_sounds():
    # Generated once; bump the -v1 suffix after changing CHIMES to regenerate.
    for kind, (notes, vol) in CHIMES.items():
        if not os.path.exists(sound_path(kind)):
            chime_wav(notes, vol, sound_path(kind))


class Notifier:
    """Silent desktop popups over org.freedesktop.Notifications; one replaceable popup per session."""

    def __init__(self, on_action):
        self.on_action = on_action       # called with (row key, sid) or None, and the activation token or None
        self.ids = {}                    # popup key -> notification id
        self.target = {}                 # notification id -> (row key, sid) of its session, or None
        self.token = None                # (notification id, token) from ActivationToken, sent just before a click
        self.proxy = None
        try:
            self.proxy = Gio.DBusProxy.new_for_bus_sync(
                Gio.BusType.SESSION, Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES, None,
                'org.freedesktop.Notifications', '/org/freedesktop/Notifications',
                'org.freedesktop.Notifications', None)
            self.proxy.connect('g-signal', self._signal)
        except GLib.Error as e:
            print('notifications unavailable:', e.message, file=sys.stderr)

    def notify(self, key, title, body, icon, sound=None, row=None):
        if not self.proxy:
            return
        hints = {'desktop-entry': GLib.Variant('s', 'agent-tray')}
        if SETTINGS['sound'] and sound and os.path.exists(sound_path(sound)):
            hints['sound-file'] = GLib.Variant('s', sound_path(sound))
        else:
            hints['suppress-sound'] = GLib.Variant('b', True)
        button = 'Show session' if row else 'Open Agent Tray'
        args = GLib.Variant('(susssasa{sv}i)', ('Agent Tray', self.ids.get(key, 0), icon, title, body,
                                                ['default', button, 'dash', button], hints, -1))
        print(time.strftime('%H:%M:%S'), 'popup:', title, '|', body, file=sys.stderr, flush=True)
        target = (row['key'], row['sid']) if row else None
        self.proxy.call('Notify', args, Gio.DBusCallFlags.NONE, -1, None, self._sent, (key, target))

    def _sent(self, proxy, res, key_target):
        key, target = key_target
        try:
            nid = proxy.call_finish(res)[0]
        except GLib.Error as e:
            print('notify failed:', e.message, file=sys.stderr)
            return
        old = self.ids.get(key)
        if old != nid:                   # a closed popup can't be replaced, so it got a new id: forget the old one
            self.target.pop(old, None)
        self.ids[key], self.target[nid] = nid, target

    def _signal(self, _proxy, _sender, signal, params):
        if signal == 'ActivationToken':
            self.token = params.unpack()
        elif signal == 'ActionInvoked' and params[0] in self.target:
            nid = params[0]
            token = self.token[1] if self.token and self.token[0] == nid else None
            self.token = None
            self.on_action(self.target[nid], token)


def set_activation_token(token):
    """Lets the next present() raise the window on Wayland; GTK3 has no Python API for the token."""
    display = Gdk.Display.get_default()
    if display.__gtype__.name != 'GdkWaylandDisplay':
        return
    try:
        get_ptr = ctypes.pythonapi.PyCapsule_GetPointer
        get_ptr.restype, get_ptr.argtypes = ctypes.c_void_p, [ctypes.py_object, ctypes.c_char_p]
        gdk = ctypes.CDLL('libgdk-3.so.0')
        gdk.gdk_wayland_display_set_startup_notification_id.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        gdk.gdk_wayland_display_set_startup_notification_id(get_ptr(display.__gpointer__, None), token.encode())
    except (OSError, AttributeError, ValueError) as e:
        print('activation token not used:', e, file=sys.stderr)


class Animator:
    """Plays queued icon frame sequences, then returns to the resting icon (or the busy orbit loop)."""

    def __init__(self, ind):
        self.ind = ind
        self.queue = []
        self.timer = None
        self.frames, self.i, self.loop = [], 0, False
        self.rest, self.breathe = 'none', None     # breathe: looping animation name while busy
        self._shown = None

    def _show(self, name):
        if name != self._shown:
            self._shown = name
            self.ind.set_icon_full(f'agent-tray-{name}', 'Agent sessions')

    def set_rest(self, rest, breathe):
        changed = (rest, breathe) != (self.rest, self.breathe)
        self.rest, self.breathe = rest, breathe
        if self.timer is None or (changed and self.loop):
            self._next()

    def play(self, anim):
        if len(self.queue) < 4 and anim not in self.queue:
            self.queue.append(anim)
        if self.timer is None or self.loop:     # interrupt breathing, never a one-shot
            self._next()

    def _next(self):
        if self.timer:
            GLib.source_remove(self.timer)
            self.timer = None
        if self.queue:
            anim, self.loop = self.queue.pop(0), False
        elif self.breathe:
            anim, self.loop = self.breathe, True
        else:
            self._show(f'{self.rest}-0')
            return
        self.frames = [f'{anim}-{i}' for i in range(len(ICON_FRAMES[anim]))]
        self.i = 0
        self._step()
        self.timer = GLib.timeout_add(ANIM_MS[anim.split('_', 1)[0]], self._step)

    def _step(self):
        if self.i >= len(self.frames):
            if self.loop and not self.queue:
                self.i = 0
            else:
                self.timer = None
                self._next()
                return False
        self._show(self.frames[self.i])
        self.i += 1
        return True


ICON_FRAMES = icon_frames()


STATUS = {'busy': ('#4CAF50', '●', '🟢'), 'idle': ('#E0A030', '●', '🟡'), 'waiting': ('#FBBF24', '⏳', '⏳'),
          'ended': ('#888888', '○', '⚪')}
CSS = b"""
window.dash, window.dash viewport, window.dash list { background-color: #000000; color: #F2F2F2; }
window.dash headerbar { background-image: none; background-color: #0A0A0A; color: #F2F2F2;
    border-bottom: 1px solid #1C1C1C; box-shadow: none; }
window.dash headerbar button.titlebutton { color: #D4D4D4; border-radius: 999px; min-width: 24px; min-height: 24px;
    padding: 2px; background-image: none; background-color: #1C1C1C; border: none; box-shadow: none; }
window.dash headerbar button.titlebutton:hover { background-color: #2A2A2A; color: #FFFFFF; }
window.dash headerbar button.titlebutton.close { background-color: #E0784F; color: #FFFFFF; }
window.dash headerbar button.titlebutton.close:hover { background-color: #F08A60; }
.section { font-size: 10.5pt; font-weight: 700; color: #F2F2F2; }
.count { background-color: #2A160E; color: #F0916A; border-radius: 999px; padding: 0 8px;
    font-size: 8.5pt; font-weight: 700; }
.card { background-color: #0F0F0F; border: 1px solid #222222; border-left: 4px solid #3A3A3A;
    border-radius: 12px; padding: 9px 10px; font-size: 9.5pt; }
.card .name { font-size: 10.5pt; }
.card progressbar, .card progressbar trough, .card progressbar progress { min-width: 0; }
.card button.icon { padding: 2px 4px; }
.card.claude { border-left-color: #E8835C; background-color: #140E0B; }
.card.codex { border-left-color: #10A37F; background-color: #09130F; }
.card.ended { border-left-color: #3A3A3A; }
.card.ended.claude { border-left-color: #7A4633; }
.card.ended.codex { border-left-color: #0B5E4A; }
.filter { background-color: #0F0F0F; border: 1px solid #222222; border-radius: 999px; padding: 3px; }
.filter button, .filter radiobutton { background-image: none; background-color: transparent; border: none;
    box-shadow: none; border-radius: 999px; padding: 5px 14px; color: #A3A3A3; font-weight: 700; }
.filter button:hover { background-color: #1A1A1A; color: #FFFFFF; }
.filter button:checked { background-color: #F2F2F2; color: #000000; }
.filter button.claude:checked { background-color: #E8835C; color: #FFFFFF; }
.filter button.codex:checked { background-color: #10A37F; color: #FFFFFF; }
.name { font-size: 12pt; font-weight: 700; color: #F2F2F2; }
.muted { color: #A3A3A3; }
.faint { color: #6E6E6E; font-size: 9pt; }
.pill { border-radius: 999px; padding: 2px 10px; font-size: 8.5pt; font-weight: 700;
    background-color: #1C1C1C; color: #9A9A9A; }
.pill.busy { background-color: #0E2A19; color: #4ADE80; }
.pill.idle { background-color: #2B2210; color: #FBBF24; }
.pill.waiting { background-color: #3A2A08; color: #FFD166; }
.agent { border-radius: 6px; padding: 1px 7px; font-size: 8pt; font-weight: 700; }
.agent.claude { background-color: #2A160E; color: #F0916A; }
.agent.codex { background-color: #0B2A24; color: #34D8B0; }
.chip { background-color: #1A1A1A; color: #D4D4D4; border: 1px solid #2A2A2A; border-radius: 6px;
    padding: 1px 8px; font-size: 8.5pt; font-weight: 600; font-family: monospace; }
.card progressbar trough { min-height: 8px; border-radius: 4px; background-color: #1F1F1F; border: none; }
.card progressbar progress { min-height: 8px; border-radius: 4px; border: none;
    background-image: linear-gradient(to right, #22A35A, #4ADE80); }
.card progressbar.warn progress { background-image: linear-gradient(to right, #D99A12, #FBBF24); }
.card progressbar.crit progress { background-image: linear-gradient(to right, #C8372D, #F87171); }
button.primary { background-image: none; background-color: #E0784F; color: #FFFFFF; border: none;
    border-radius: 999px; padding: 4px 16px; font-weight: 700; box-shadow: 0 2px 10px rgba(224, 120, 79, 0.35); }
button.primary:hover { background-color: #F08A60; }
.card.codex button.primary { background-color: #10A37F; box-shadow: 0 2px 10px rgba(16, 163, 127, 0.35); }
.card.codex button.primary:hover { background-color: #19B98F; }
button.primary label { color: #FFFFFF; }
button.icon { background-image: none; background-color: transparent; border: none; box-shadow: none;
    border-radius: 999px; padding: 4px 6px; color: #A3A3A3; }
button.icon:hover { background-color: #1F1F1F; color: #FFFFFF; }
button.icon.danger:hover { background-color: #3A1414; color: #F87171; }
button.icon.close { color: #F87171; border: 1px solid #F87171; border-radius: 50%;
    padding: 1px; min-width: 16px; min-height: 16px; margin: 4px; }
button.icon.close:hover { background-color: #E5484D; border-color: #E5484D; color: #FFFFFF; }
.empty { background-color: #0A0A0A; border: 1px dashed #2A2A2A; border-radius: 14px; padding: 18px; color: #A3A3A3; }
.side { border-right: 1px solid #1C1C1C; }
window.dash list row { border-radius: 10px; padding: 7px 8px; }
window.dash list row:hover { background-color: #141414; }
.side-name { font-weight: 700; color: #F2F2F2; }
.tabbox { background-color: #0F0F0F; border: 1px solid #222222; border-radius: 9px; padding: 0 2px 0 0; }
button.tab { background-image: none; background-color: transparent; border: none; box-shadow: none;
    padding: 4px 10px; color: #8A8A8A; }
button.tab.shown { color: #F2F2F2; }
button.tab.focused { color: #FFFFFF; font-weight: 700; box-shadow: inset 0 -2px #E0784F; }
.tabbox:hover { background-color: #161616; }
.tabbox.drop-before { box-shadow: inset 3px 0 #E0784F; } .tabbox.drop-after { box-shadow: inset -3px 0 #E0784F; }
.panehead.drop-here { background-color: #2A1A12; }
.panehead { background-color: #0F0F0F; border-bottom: 1px solid #1C1C1C; }
.changes { border-left: 1px solid #1C1C1C; }
.changes list row { border-radius: 8px; padding: 4px 6px; }
.changes textview, .changes textview text { background-color: #0B0B0B; font-size: 9.5pt; }
.chg { font-family: monospace; font-weight: 700; }
.chg-M { color: #F5A524; } .chg-A { color: #4ADE80; } .chg-D { color: #F87171; }
.chg-R { color: #60A5FA; } .chg-U { color: #F87171; } .chg-Q { color: #A3A3A3; }
.chg-name { color: #E6E6E6; font-weight: 600; }
.changes button.pinned { color: #60A5FA; }
.panehead button.tab { padding: 2px 8px; }
window.dash paned > separator { background-color: #1C1C1C; }
button.primary.compact { padding: 2px 12px; }
"""


def fmt_tok(n):
    for div, suf in ((1e9, 'B'), (1e6, 'M'), (1e3, 'k')):
        if n >= div:
            return f'{n / div:.1f}'.rstrip('0').rstrip('.') + suf
    return str(int(n))


def fmt_dur(s):
    s = int(max(s or 0, 0))
    if s < 60:
        return f'{s}s'
    m = s // 60
    h, m = divmod(m, 60)
    d, h = divmod(h, 24)
    return f'{d}d {h}h' if d else f'{h}h {m:02d}m' if h else f'{m}m'


def short_model(m):
    return (m or '?').removeprefix('claude-')


def esc(s):
    return GLib.markup_escape_text(str(s or ''))


CLAUDE_BIN = shutil.which('claude') or os.path.join(HOME, '.local', 'bin', 'claude')
CODEX_BIN = shutil.which('codex') or os.path.join(HOME, '.local', 'bin', 'codex')
CHATGPT_BIN = shutil.which('chatgpt')
AGENTS = {'claude': ('Claude Code', '🟠'), 'codex': ('ChatGPT · Codex', '🟢')}


def agent_label(r):
    if r['agent'] == 'codex':
        return 'Codex CLI' if r['where'] == 'Codex CLI' else 'ChatGPT'
    return AGENTS[r['agent']][0]
TERMINAL = shutil.which('gnome-terminal') or 'x-terminal-emulator'


def resume_argv(r, fork=False):
    if r['agent'] == 'codex':
        return [CODEX_BIN, 'fork' if fork else 'resume', r['sid']]
    return [CLAUDE_BIN, '--resume', r['sid']] + (['--fork-session'] if fork else [])


def resume_cmd(r, fork=False):
    return shlex.join(resume_argv(r, fork))


def open_chatgpt(*_):
    if CHATGPT_BIN:
        try:
            Gio.Subprocess.new([CHATGPT_BIN], Gio.SubprocessFlags.NONE)
        except GLib.Error as e:
            print('could not open ChatGPT:', e.message, file=sys.stderr)


def open_folder(r):
    if os.path.isdir(r['cwd']):
        Gio.AppInfo.launch_default_for_uri(GLib.filename_to_uri(r['cwd']), None)


def copy_resume(r):
    Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(f'cd {shlex.quote(r["cwd"])} && {resume_cmd(r)}', -1)


def _window_name(minutes):
    return {300: '5-hour', 10080: 'weekly'}.get(minutes, f'{minutes // 60}-hour' if minutes else '?')


def limits_text(limits, short=False):
    # "5-hour 3% used (resets 16:29) · weekly 0% used (resets Oct 06)"
    parts = []
    for w in ((limits or {}).get('primary'), (limits or {}).get('secondary')):
        if not w:
            continue
        name = _window_name(w.get('window_minutes'))
        used = f'{w.get("used_percent", 0):.0f}%'
        if short:
            parts.append(f'{name.replace("-hour", "h")} {used}')
            continue
        at = w.get('resets_at')
        fmt = '%H:%M' if at and at - time.time() < 86400 else '%b %d'
        parts.append(f'{name} {used} used' + (f' (resets {time.strftime(fmt, time.localtime(at))})' if at else ''))
    return ' · '.join(parts)


def ctx_bar(left, n=10):
    k = round(left * n)
    return '▰' * k + '▱' * (n - k)


def end_target(r):
    """(pid, start, label) of the process to stop for a session row, or an explanation string if there is none."""
    if r['agent'] == 'claude':
        pid, start = r.get('pid'), r.get('proc_start')
        if not pid or not start:
            return 'This session has no process the tray can identify.'
        if _proc_start(pid) != start or 'claude' not in ' '.join(_argv(pid)).lower():
            return 'This session has already ended.'
        return pid, start, f'the claude process (PID {pid})'
    if r['where'] == 'ChatGPT app':
        return 'Threads inside the ChatGPT app share one process; stop it in the ChatGPT app.'
    pid, start = r.get('tmux_pid'), r.get('tmux_start')   # runs in our tmux: exactly this codex process
    if pid:
        if not start or _proc_start(pid) != start or 'codex' not in ' '.join(_argv(pid)).lower():
            return 'This session has already ended.'
        return pid, start, f'the codex process (PID {pid})'
    pids = []
    for name in os.listdir('/proc'):
        if not name.isdigit():
            continue
        try:
            with open(f'/proc/{name}/comm') as f:
                if f.read().strip() != 'codex':
                    continue
            if 'app-server' in _argv(name) or os.readlink(f'/proc/{name}/cwd') != r['cwd']:
                continue
        except OSError:
            continue
        pids.append(int(name))
    if len(pids) != 1:
        return ('No codex process is running in this folder.' if not pids else
                f'{len(pids)} codex processes run in this folder, so the tray can\'t tell which one to stop.')
    return pids[0], _proc_start(pids[0]), f'the codex process (PID {pids[0]})'


def stop_process(pid, start, sig):
    # Re-check the start time right before signalling: a recycled PID must never be hit.
    if _proc_start(pid) != start:
        return False
    try:
        os.kill(pid, sig)
        return True
    except (ProcessLookupError, PermissionError) as e:
        print('could not stop', pid, e, file=sys.stderr)
        return False


def launch_session(r, fork=False):
    # New terminal in the session's folder running the agent's resume/fork; the shell stays afterwards.
    cwd = r['cwd'] if os.path.isdir(r['cwd']) else HOME
    argv = [TERMINAL, f'--working-directory={cwd}', '--', 'bash', '-lc', f'{resume_cmd(r, fork)}; exec bash']
    try:
        Gio.Subprocess.new(argv, Gio.SubprocessFlags.NONE)
    except GLib.Error as e:
        print('could not open terminal:', e.message, file=sys.stderr)


def apply_theme():
    # Dark Yaru for this process only, so scrollbars and arrows match the black palette in any mode.
    st = Gtk.Settings.get_default()
    st.set_property('gtk-application-prefer-dark-theme', True)
    if os.path.isdir('/usr/share/themes/Yaru-dark'):
        st.set_property('gtk-theme-name', 'Yaru-dark')
    css = Gtk.CssProvider()
    css.load_from_data(CSS)
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css,
                                             Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)


def _lbl(*classes, ellipsize=None, wrap=False, **kw):
    lb = Gtk.Label(xalign=0, **kw)
    lb.set_line_wrap(wrap)
    if ellipsize:
        lb.set_ellipsize(ellipsize)
    _cls(lb, *classes)
    return lb


def _cls(widget, *classes):
    sc = widget.get_style_context()
    for c in classes:
        sc.add_class(c)
    return widget


def _box(*children, vertical=False, spacing=0, **kw):
    b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL,
                spacing=spacing, **kw)
    for c in children:
        b.pack_start(c, False, False, 0)
    return b


def _set(widget, markup):
    if widget.get_label() != markup:     # avoid needless relayout
        widget.set_markup(markup)


def _icon_btn(icon, tip, cb):
    b = _cls(Gtk.Button.new_from_icon_name(icon, Gtk.IconSize.BUTTON), 'icon')
    b.set_focus_on_click(False)          # a click doesn't take keyboard focus from the terminal
    b.set_tooltip_text(tip)
    b.connect('clicked', cb)
    return b


class Card(Gtk.Box):
    def __init__(self, on_end, on_open):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        _cls(self, 'card')
        self.row = self._state = None
        self.on_open = on_open
        E = Pango.EllipsizeMode
        self.name = _lbl('name', ellipsize=E.END)
        self.title = _lbl('muted', ellipsize=E.END, no_show_all=True)
        self.folder = _lbl('faint', ellipsize=E.MIDDLE)
        self.pill = _lbl('pill', valign=Gtk.Align.START)
        names = _box(self.name, self.title, self.folder, vertical=True, spacing=1)
        self.logo = Gtk.Image(valign=Gtk.Align.START, margin_top=2)
        top = Gtk.Box(spacing=8)
        top.pack_start(self.logo, False, False, 0)
        top.pack_start(names, True, True, 0)
        top.pack_end(self.pill, False, False, 0)

        self.agent = _lbl('agent')
        self.chip = _lbl('chip', ellipsize=E.END)
        self.also = _lbl('faint', ellipsize=E.END, no_show_all=True)
        models = Gtk.Box(spacing=6)
        models.pack_start(self.agent, False, False, 0)
        models.pack_start(self.chip, False, True, 0)     # may shrink: long model names end in "…"
        models.pack_start(self.also, False, True, 0)
        self._agent = None

        # Narrow sidebar card: nothing in it may need more width than the sidebar has (see Workspace).
        self.bar = Gtk.ProgressBar(hexpand=True)
        self.pct = _lbl('muted', ellipsize=E.END)
        self.tok = (_lbl('faint', ellipsize=E.END), _lbl('faint', ellipsize=E.END))
        self.time = (_lbl('muted', ellipsize=E.END), _lbl('muted', ellipsize=E.END))
        self.open_btn = _cls(Gtk.Button(label='Resume'), 'primary', 'compact')
        self.open_btn.connect('clicked', self._resume)
        self.gpt_btn = _icon_btn('go-jump-symbolic', 'Open the ChatGPT app', open_chatgpt)
        self.gpt_btn.set_no_show_all(True)
        self.copy_btn = _icon_btn('edit-copy-symbolic', 'Copy resume command', self._copy)
        actions = _box(self.open_btn, self.gpt_btn,
                       _icon_btn('folder-open-symbolic', 'Open project folder', self._open), self.copy_btn, spacing=4)
        # Packed at the far end, away from the other buttons, so it isn't hit by accident.
        self.end_btn = _cls(_icon_btn('process-stop-symbolic', 'End session…',
                                      lambda _b: self.row and on_end and on_end(self.row)), 'danger')
        self.end_btn.set_no_show_all(True)
        actions.pack_end(self.end_btn, False, False, 0)
        for w in (top, models, self.bar, self.pct, *self.tok, *self.time, actions):
            self.pack_start(w, False, False, 0)
        self.show_all()

    def set(self, r, now):
        self.row = r
        st = r['status'] if r['status'] in STATUS else 'idle'
        if st != self._state:
            sc, pc = self.get_style_context(), self.pill.get_style_context()
            if self._state:
                sc.remove_class(self._state)
                pc.remove_class(self._state)
            sc.add_class(st)
            pc.add_class(st)
            self._state = st
        live = r['status'] != 'ended'
        if r['agent'] != self._agent:
            for ctx in (self.agent.get_style_context(), self.get_style_context()):
                if self._agent:
                    ctx.remove_class(self._agent)
                ctx.add_class(r['agent'])
            self._agent = r['agent']
            self.logo.set_from_pixbuf(agent_logo(r['agent']))
            self.gpt_btn.set_visible(r['agent'] == 'codex' and bool(CHATGPT_BIN))
        _set(self.agent, agent_label(r))
        _set(self.name, esc(r['name']))
        _set(self.title, esc(r['title']))
        self.title.set_visible(bool(r['title']))
        _set(self.folder, esc(r['cwd'].replace(HOME, '~', 1)))
        where = ((f'PID {r["pid"]}, ' if r['pid'] else '') + f'open in {"this window" if r.get("tmux") else r["where"]}'
                 + (' · status estimated' if r.get('estimated') else '')) if live else 'ended'
        tip = f'{r["cwd"]}\n{where}'
        if self.folder.get_tooltip_text() != tip:    # the narrow card keeps PID and location in the tooltip
            self.folder.set_tooltip_text(tip)
        _set(self.pill, f'{STATUS[st][1]} {esc(r["status"])}')

        cur = r['model']
        others = [short_model(m) for m in r['models'] if m != cur]
        _set(self.chip, esc(short_model(cur)) + (' · 1M' if r['window'] == CTX_1M else ''))
        _set(self.also, f'also {esc(", ".join(others))}' if others else '')
        self.also.set_visible(bool(others))

        frac = min(r['ctx'] / r['window'], 1.0)
        self.bar.set_fraction(frac)
        bc = self.bar.get_style_context()
        for cls, on in (('warn', 0.7 <= frac < 0.9), ('crit', frac >= 0.9)):
            (bc.add_class if on else bc.remove_class)(cls)
        _set(self.pct, f'<b>{1 - frac:.0%}</b> context left · {fmt_tok(r["ctx"])} of {fmt_tok(r["window"])}')
        i, o, c_r, c_w = (fmt_tok(v) for v in r['tok'])
        _set(self.tok[0], f'Input {i} · Output {o}')
        _set(self.tok[1], f'Cache read {c_r} · write {c_w}')

        # Two fixed lines (ellipsized), so the card's height doesn't change as the numbers grow.
        first = ([f'Running <b>{fmt_dur(now - r["started"]) if r["started"] else "?"}</b>'] if live else []) \
            + [f'Active <b>{fmt_dur(r["active"])}</b>']
        second = [f'{"Last message" if live else "Last used"} {fmt_dur(now - r["last"])} ago'] if r['last'] else []
        if r['api_ms']:
            second.append(f'API {fmt_dur(r["api_ms"] / 1000)}')
        if r['cost']:
            first.append(f'<b>${r["cost"]:.2f}</b>')
        _set(self.time[0], f'<small>{" · ".join(first)}</small>')
        _set(self.time[1], f'<small>{" · ".join(second)}</small>')

        self.end_btn.set_visible(live)
        # Not for a session already on screen here, nor a ChatGPT-app thread (↗ opens the app).
        self.open_btn.set_visible(not r.get('tmux') and not (live and r['where'] == 'ChatGPT app'))
        tip = 'Stop it in the ChatGPT app' if r['where'] == 'ChatGPT app' else 'End session…'
        if self.end_btn.get_tooltip_text() != tip:
            self.end_btn.set_tooltip_text(tip)
        # No session id yet (no transcript): there is nothing to resume.
        can = bool(r['sid'])
        self.open_btn.set_sensitive(can)
        self.copy_btn.set_sensitive(can)
        label = 'Open copy' if live else 'Resume'
        if self.open_btn.get_label() != label:
            self.open_btn.set_label(label)
        none = 'Session id not known yet: nothing to resume'
        for btn, tip in ((self.open_btn, none if not can else
                          'Already running in another terminal: opens a forked copy with the full history in a new tab'
                          if live else 'Resume this session in a new tab'),
                         (self.copy_btn, 'Copy resume command' if can else none)):
            if btn.get_tooltip_text() != tip:        # don't re-set a tooltip that may be showing
                btn.set_tooltip_text(tip)

    def _resume(self, _b):
        if self.row:
            self.on_open(self.row, fork=True)

    def _open(self, _b):
        if self.row:
            open_folder(self.row)

    def _copy(self, _b):
        if self.row:
            copy_resume(self.row)


def git_root(path):
    """The folder holding .git at or above path (a file in worktrees and submodules), else None. No git run."""
    path = os.path.realpath(path) if path else ''     # physical path, as git sees it
    while path:
        if os.path.exists(os.path.join(path, '.git')):
            return path
        parent = os.path.dirname(path)
        path = parent if parent != path else ''
    return None


def session_repos(work, start, dirs=()):
    """A session's repos in a fixed order (start, /add-dir folders, Claude's folder now), and the one to show
    by default: Claude's folder's repo, else the start folder's, else the first; with none, start (panel says why)."""
    added = [git_root(d) for d in dirs if os.path.isabs(d) and os.path.isdir(d)][:6]   # gone: could hit an ancestor repo
    first = [git_root(work) if work else None, git_root(start) if start else None]
    repos = list(dict.fromkeys(r for r in (first[1], *added, first[0]) if r))
    return repos, next((r for r in (*first, *repos) if r), start)


def filter_changes(rows, names, query):
    """The changed files whose shown path (names: lower-cased, same order as rows) contains query."""
    return [r for r, n in zip(rows, names) if query in n] if query else rows


class ChangesPanel(Gtk.Box):
    """Right-hand panel: files changed in the focused session's git repo, and one file's diff. Read-only."""

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin=10)
        _cls(self, 'changes')
        self.cwd = None                  # folder of the session being followed
        self.top = None                  # its repo's top folder (every git call runs there)
        self._tops = {}                  # cwd -> its repo's top folder
        self.gen = 0                     # bumped by each new target, so old results are dropped
        self.cancel = Gio.Cancellable()
        self.running = self.dirty = False
        self.again = False               # a trigger came while running: refresh once more when it ends
        self.stalled = False             # git timed out here: no automatic refreshes until ↻ or another session
        self.last = 0.0                  # when the last refresh started
        self.status = None               # the followed session's status, to spot a finished turn
        self.info = {}
        self.rows, self._sig, self._paths = [], None, []
        self.visible, self._names = [], []   # rows matching the filter box; lower-cased shown paths of self.rows
        self.open = None                 # row shown in the diff view
        self._diff = None
        self.title = _lbl('name', ellipsize=Pango.EllipsizeMode.END, hexpand=True)
        self.key, self.auto, self.repos = None, None, []
        self.pins = {}                   # session key -> repo chosen in the ▾ menu (memory only)
        self._picker_sig = None
        self.picker = Gtk.MenuButton(image=Gtk.Image.new_from_icon_name('pan-down-symbolic', Gtk.IconSize.BUTTON),
                                     relief=Gtk.ReliefStyle.NONE, focus_on_click=False, no_show_all=True)
        _cls(self.picker, 'icon')
        self.picker.get_accessible().set_name('Choose repository')
        head = _box(self.title, self.picker,
                    _icon_btn('view-refresh-symbolic', 'Refresh changes', lambda _b: self.refresh(True)))
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=120)
        self.msg = _lbl('faint', wrap=True, valign=Gtk.Align.START)
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.list.connect('row-activated', self._on_row)
        self.summary = _lbl('faint')
        self.more = _lbl('faint', no_show_all=True)
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        sw.add(_box(self.list, self.more, vertical=True))
        self.stack.add_named(_box(self.msg, vertical=True), 'msg')
        self.filter = Gtk.SearchEntry(placeholder_text='Filter files')
        self.filter.connect('search-changed', lambda *_: self._sig is not None and self._show_list(self.rows))
        self.filter.connect('stop-search', lambda e: e.set_text(''))      # Esc
        page = _box(self.filter, self.summary, vertical=True, spacing=6)
        page.pack_start(sw, True, True, 0)
        self.stack.add_named(page, 'list')
        self.file = _lbl('name', ellipsize=Pango.EllipsizeMode.MIDDLE, hexpand=True)
        self.view = Gtk.TextView(editable=False, cursor_visible=False, monospace=True, wrap_mode=Gtk.WrapMode.NONE)
        buf = self.view.get_buffer()
        for tag, fg, bg in (('add', '#4ADE80', '#0E2316'), ('del', '#F87171', '#2A1212'),
                            ('hunk', '#60A5FA', None), ('meta', '#8A8A8A', None)):
            buf.create_tag(tag, foreground=fg, **({'paragraph_background': bg} if bg else {}))
        self.diff_sw = Gtk.ScrolledWindow(vexpand=True)
        self.diff_sw.add(self.view)
        back = _icon_btn('go-previous-symbolic', 'Back to the file list', lambda _b: self._close_diff())
        page = _box(_box(back, self.file, spacing=4), vertical=True, spacing=6)
        page.pack_start(self.diff_sw, True, True, 0)
        self.stack.add_named(page, 'diff')
        self.pack_start(head, False, False, 0)
        self.pack_start(self.stack, True, True, 0)
        self.show_all()
        self._message('No session selected.')
        self.connect('map', lambda *_: self.refresh_if_stale())

    # ---- what to follow, and when to refresh

    def follow(self, cwd, status, now, key=None, repos=()):
        """Called with the focused session on every snapshot / focus change; refreshes only when it matters.
        cwd is the default choice; a repo picked in the ▾ menu for this session (key) wins while it's in repos."""
        self.key, self.auto, self.repos = key, cwd, list(repos)
        pin = self.pins.get(key)
        if pin in self.repos:
            cwd = pin
        self._update_picker(pin if pin in self.repos else None)
        if cwd != self.cwd:
            self.cwd, self.status = cwd, status
            self.gen += 1
            self.cancel.cancel()             # a new target: the old repo's results are of no use
            self.cancel, self.running = Gio.Cancellable(), False
            self.top, self.info, self.again, self.stalled = None, {}, False, False
            self._message('Loading…')        # never leave another repo's files (or diff) clickable
            self.filter.set_text('')         # another folder: an old filter must not hide its files
            self.refresh(True)
        elif status != self.status:          # e.g. busy -> idle: the agent just finished a turn
            self.status = status
            self.refresh()
        elif status == 'busy' and now - self.last >= 5:   # edits show up while the agent works
            self.refresh()

    def _update_picker(self, pin):
        sig = (self.key, tuple(self.repos), pin)          # the key too: each session's menu pins that session
        if sig == self._picker_sig:
            return
        if self.picker.get_active():
            if self._picker_sig and self._picker_sig[0] == self.key:
                return                   # menu open on this session: rebuild on the next snapshot
            self.picker.set_active(False)        # another session now: close the old session's menu
        self._picker_sig = sig
        self.picker.set_visible(len(self.repos) >= 2)
        ctx = self.picker.get_style_context()
        (ctx.add_class if pin else ctx.remove_class)('pinned')     # pinned: the panel no longer follows Claude
        self.picker.set_tooltip_text('Choose repository' + (f' · pinned to {show_path(os.fsencode(pin))}' if pin else ''))
        names = [os.path.basename(r) for r in self.repos]
        menu, item = Gtk.Menu(), None
        for repo in (None, *self.repos):
            name = os.path.basename(repo or '')
            if names.count(name) > 1:            # two repos called "app": add their parent folders
                name = os.path.join(os.path.basename(os.path.dirname(repo)), name)
            item = Gtk.RadioMenuItem.new_with_label_from_widget(
                item, show_path(os.fsencode(name)) if repo else 'Automatic (follows Claude)')
            item.set_tooltip_text(show_path(os.fsencode(repo)) if repo else 'Show the repo Claude is working in (else the start folder\'s)')
            item.set_active(repo == pin)
            item.connect('toggled', self._on_pick, repo, self.key)     # the session this menu was built for
            menu.append(item)
        menu.show_all()
        self.picker.set_popup(menu)

    def _on_pick(self, item, repo, key):
        if not item.get_active():
            return                       # the item being switched off
        if repo:
            self.pins[key] = repo
        else:
            self.pins.pop(key, None)
        # follow() rebuilds this menu: not from inside its signal. Read the state then (a snapshot may come first).
        GLib.idle_add(lambda: self.follow(self.auto, self.status, time.time(), self.key, self.repos) and False)

    def refresh(self, force=False):
        if self.stalled and not force:
            return                       # git timed out here: wait for ↻ (also on reopening the window)
        if not self.get_mapped():
            self.dirty = True            # hidden: refresh when shown (see __init__'s 'map')
            return
        if not force and self.running:
            self.again = True            # e.g. the turn ended mid-refresh: its last edits still count
            return
        self.dirty, self.again, self.stalled = False, False, False
        if self.running:                 # forced while running: drop the old run
            self.cancel.cancel()
            self.cancel = Gio.Cancellable()
        self.last, self.running = time.time(), True
        gen, cwd = self.gen, self.cwd
        if not cwd:
            return self._done(gen, 'No folder for this session.' if cwd == '' else 'No session selected.')
        if not GIT:
            return self._done(gen, 'git is not installed.')
        if not os.path.isdir(cwd):
            return self._done(gen, 'The session\'s folder no longer exists.')
        top = self._tops.get(cwd)
        if top is None:
            self._git(cwd, ['rev-parse', '--show-toplevel'], lambda out, err: self._got_top(gen, cwd, out, err))
        else:
            self._status(gen, top)

    def refresh_if_stale(self):
        if self.dirty or time.time() - self.last >= 5:
            self.refresh(self.dirty)

    # ---- git runs (async; results for an old target are dropped)

    def _git(self, top, args, cb, ok_codes=(0,)):
        launcher = Gio.SubprocessLauncher.new(Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE)
        for k, v in GIT_ENV.items():
            launcher.setenv(k, v, True)
        for k in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE'):
            launcher.unsetenv(k)
        try:
            proc = launcher.spawnv([GIT, '-C', top, *GIT_CFG, *args])
        except (GLib.Error, TypeError, UnicodeError) as e:
            self.running = False
            return self._message(str(getattr(e, 'message', e)))
        cancel = self.cancel
        # Cancelling only stops the read; force_exit stops git itself.
        hid = GObject.Object.connect(cancel, 'cancelled', lambda *_: proc.force_exit())
        def too_slow():
            timer.clear()
            self.stalled, self.dirty = True, False   # e.g. a huge untracked tree: don't rescan it every few seconds
            proc.force_exit()
            return False
        timer = [GLib.timeout_add_seconds(10, too_slow)]

        def call(out, err):
            try:
                cb(out, err)
            except Exception as e:       # a bug here must not leave the panel stuck "running"
                print('changes panel error:', repr(e), file=sys.stderr)
                self.running = False

        def done(p, res):
            if timer:
                GLib.source_remove(timer.pop())
            GObject.Object.disconnect(cancel, hid)
            try:
                _ok, out, err = p.communicate_finish(res)
            except GLib.Error as e:
                if not e.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED):
                    call(None, e.message)
                return
            if cancel.is_cancelled():
                return
            code = p.get_exit_status() if p.get_if_exited() else -1
            data = out.get_data() if out else b''
            text = (err.get_data() if err else b'').decode('utf-8', 'replace').strip().splitlines()
            if code in ok_codes and not (code and not data and text):   # --no-index exits 1 on errors too
                call(data, None)
            else:
                call(None, 'git took too long and was stopped. Press ↻ to try again.' if code == -1
                     else text[0] if text else f'git exit {code}')
        proc.communicate_async(None, cancel, done)

    def _got_top(self, gen, cwd, out, err):
        if gen != self.gen:
            return
        if out is None:                  # not cached: a later `git init` there is picked up
            return self._done(gen, 'Not a git repository.' if err and 'not a git repository' in err.lower() else err)
        self._tops[cwd] = out.decode('utf-8', 'surrogateescape').strip()
        self._status(gen, self._tops[cwd])

    def _status(self, gen, top):
        self.top = top
        self._git(top, ['status', '--porcelain=v2', '-z', '--branch', '--untracked-files=all'],
                  lambda out, err: self._got_status(gen, out, err))

    def _got_status(self, gen, out, err):
        if gen != self.gen:
            return
        if out is None:
            return self._done(gen, err)
        info, entries = parse_status_v2(out)
        if info['oid'] == '(initial)' or not entries:     # no commit yet: nothing to count against
            return self._got_numstat(gen, info, entries, {}, None)
        self._git(self.top, [*DIFF, 'HEAD', '--numstat', '-z', '--'],
                  lambda o, e: self._got_numstat(gen, info, entries, parse_numstat_z(o) if o is not None else {}, e))

    def _got_numstat(self, gen, info, entries, numstat, _err):
        if gen != self.gen:
            return
        self.info = info
        self._done(gen, None)
        self._show_list(merge_changes(entries, numstat))
        if self.open:                    # keep the open diff current, if its file is still changed
            r = next((x for x in self.rows if x['path'] == self.open['path']), None)
            self.open = r
            self._load_diff(r) if r else self._close_diff()

    def _done(self, gen, message):
        if gen == self.gen:
            self.running = False
            if message:
                self._message(message)
            if self.again:               # a refresh was asked for while this one ran
                GLib.idle_add(lambda: gen == self.gen and self.refresh() and False)

    # ---- list and diff

    def _message(self, text):
        self.rows, self._sig, self.visible = [], None, []
        self.open = self._diff = None
        self.title.set_tooltip_text(show_path(os.fsencode(self.top or self.cwd or '')) or None)
        _set(self.title, esc(show_path(os.fsencode(os.path.basename((self.top or self.cwd or '').rstrip('/'))))
                             or 'Changes'))
        _set(self.msg, esc(text))
        self.stack.set_visible_child_name('msg')

    def _show_list(self, rows):
        i = self.info
        branch = (i.get('head') if i.get('head') not in (None, '(detached)')
                  else f'detached at {(i.get("oid") or "")[:7]}')
        sync = (f' ↑{i["ahead"]}' if i.get('ahead') else '') + (f' ↓{i["behind"]}' if i.get('behind') else '')
        self.title.set_tooltip_text(show_path(os.fsencode(self.top)))
        _set(self.title, f'{esc(show_path(os.fsencode(os.path.basename(self.top.rstrip("/")))))}  <span foreground="#8A8A8A">'
                         f'{esc(branch)}{sync}</span>')
        query = self.filter.get_text().strip().lower()
        files = tuple((r['code'], r['path'], r['orig'], r['add'], r['dele']) for r in rows)
        if files != (self._sig or (None, None))[1]:
            self.rows, self._names = rows, [show_path(r['path']).lower() for r in rows]
        sig = (query, files)
        if sig != self._sig:             # rebuilding resets scrolling; only when the list or filter changed
            self._sig = sig
            self.visible = shown = filter_changes(self.rows, self._names, query)
            for c in self.list.get_children():
                c.destroy()
            for r in shown[:CHANGES_MAX]:
                self.list.add(self._row(r))
            self.list.show_all()
            extra = len(shown) - CHANGES_MAX
            self.more.set_visible(extra > 0)
            _set(self.more, f'and {extra} more')
            add = sum(r['add'] or 0 for r in shown)
            dele = sum(r['dele'] or 0 for r in shown)
            counts = f'  <span foreground="#4ADE80">+{add}</span> <span foreground="#F87171">−{dele}</span>'
            _set(self.summary, 'No changes.' if not rows else 'No files match.' if not shown else
                 f'{len(shown)} of {len(rows)} file{"s" * (len(rows) != 1)}{counts}' if query else
                 f'{len(rows)} file{"s" * (len(rows) != 1)} changed{counts}')
        self.stack.set_visible_child_name('diff' if self.open else 'list')

    def _row(self, r):
        name = show_path(r['path'])
        folder, _, base = name.rstrip('/').rpartition('/')     # "nested/" (an untracked repo) keeps its name
        code = _lbl('chg', f'chg-{"Q" if r["code"] == "?" else r["code"]}', label=r['code'], width_chars=2)
        names = _box(_lbl('chg-name', label=base, ellipsize=Pango.EllipsizeMode.END),
                     _lbl('faint', label=folder, ellipsize=Pango.EllipsizeMode.MIDDLE), vertical=True)
        counts = _lbl('faint', valign=Gtk.Align.CENTER)
        counts.set_markup('bin' if r['binary'] else 'new' if r['code'] == '?' else
                          f'<span foreground="#4ADE80">+{r["add"]}</span> <span foreground="#F87171">−{r["dele"]}</span>'
                          if r['add'] is not None else '')
        box = Gtk.Box(spacing=8)
        box.pack_start(code, False, False, 0)
        box.pack_start(names, True, True, 0)
        box.pack_end(counts, False, False, 0)
        row = Gtk.ListBoxRow(can_focus=False)    # a click mustn't take the keyboard from the terminal
        row.add(box)
        row.set_tooltip_text(name + (f'\n(was {show_path(r["orig"])})' if r['orig'] else ''))
        return row

    def _on_row(self, _lb, row):
        i = row.get_index()
        if 0 <= i < len(self.visible) and self.top:
            self.open, self._diff = self.visible[i], None
            self.diff_sw.get_vadjustment().set_value(0)     # a new file starts at its top
            self.view.get_buffer().set_text('')              # don't show the last file's diff meanwhile
            self._load_diff(self.open)
            self.stack.set_visible_child_name('diff')

    def _close_diff(self):
        self.open = self._diff = None
        self.stack.set_visible_child_name('list' if self._sig is not None else 'msg')

    def _load_diff(self, r):
        _set(self.file, esc(show_path(r['path'])))
        size = (r['add'] or 0) + (r['dele'] or 0)
        if size > DIFF_MAX_LINES:
            return self._set_diff(f'Diff too large to show ({size} lines).'.encode())
        path = os.fsdecode(r['path'])
        if r['path'].endswith(b'/'):     # git lists an untracked repo inside this one as "name/"
            return self._set_diff(b'A separate git repository inside this one (not tracked).')
        if r['code'] == '?':             # no line counts for new files: check the size first (lstat: links not followed)
            try:
                big = os.lstat(os.path.join(self.top, path)).st_size > 1 << 20
            except OSError:
                big = False
            if big:
                return self._set_diff(b'New file too large to show (over 1 MB).')
        if r['code'] == '?' or self.info.get('oid') == '(initial)':
            args, ok = [*DIFF, '--no-index', '--', '/dev/null', path], (0, 1)   # 1 = "there are differences"
        else:
            args, ok = [*DIFF, 'HEAD', '--', *([os.fsdecode(r['orig'])] if r['orig'] else []), path], (0,)
        gen = self.gen
        self._git(self.top, args, lambda out, err: gen == self.gen and self.open is r and
                  self._set_diff(out or (err or 'No diff.').encode()), ok)

    def _set_diff(self, data):
        if data == self._diff:            # same text: keep the scroll position
            return
        self._diff = data
        adj = self.diff_sw.get_vadjustment()
        keep = adj.get_value()
        buf = self.view.get_buffer()
        buf.set_text('')
        lines = data[:1 << 20].decode('utf-8', 'replace').split('\n')
        cut = len(lines) > DIFF_MAX_LINES or len(data) > 1 << 20
        it = buf.get_end_iter()
        for line in lines[:DIFF_MAX_LINES]:
            kind = diff_line_kind(line)
            buf.insert_with_tags_by_name(it, line + '\n', kind) if kind != 'ctx' else buf.insert(it, line + '\n')
        if cut:
            buf.insert_with_tags_by_name(it, '… diff truncated\n', 'meta')
        GLib.idle_add(adj.set_value, keep)


_LOGOS = {}
PREFS = os.path.join(CACHE_DIR, 'prefs.json')


def _load_pref(key, default):
    try:
        with open(PREFS) as f:
            return json.load(f).get(key, default)
    except (OSError, ValueError, AttributeError):
        return default


def load_settings(raw):
    """Preferences from prefs.json values: each bad or out-of-range value falls back to its default alone;
    warn >= full puts both back to the defaults."""
    raw = raw if isinstance(raw, dict) else {}
    out = dict(SETTINGS_DEFAULT)
    if isinstance(raw.get('sound'), bool):
        out['sound'] = raw['sound']
    for key, lo, hi in (('ctx_warn', 50, 98), ('ctx_full', 51, 99)):     # the Preferences spin ranges
        v = raw.get(key)
        if type(v) is int and lo <= v <= hi:
            out[key] = v
    if out['ctx_warn'] >= out['ctx_full']:
        out['ctx_warn'], out['ctx_full'] = SETTINGS_DEFAULT['ctx_warn'], SETTINGS_DEFAULT['ctx_full']
    font = raw.get('term_font')
    if isinstance(font, str) and 0 < Pango.FontDescription.from_string(font).get_size() <= 72 * Pango.SCALE:
        out['term_font'] = font
    colour = raw.get('question_bg')
    if isinstance(colour, str) and re.fullmatch(r'#[0-9A-Fa-f]{6}', colour):
        out['question_bg'] = colour
    return out


def _save_pref(key, value):
    try:
        with open(PREFS) as f:
            prefs = json.load(f)
    except (OSError, ValueError):
        prefs = {}
    if not isinstance(prefs, dict):      # hand-edited into something else: start over
        prefs = {}
    prefs[key] = value
    try:
        with open(PREFS, 'w') as f:
            json.dump(prefs, f)
    except OSError as e:
        print('could not save prefs:', e, file=sys.stderr)


def agent_logo(agent, size=20):
    key = (agent, size)
    if key not in _LOGOS:
        _LOGOS[key] = svg_pixbuf(agent_logo_svg(agent), size)
    return _LOGOS[key]


def _section(title):
    count = _lbl('count', valign=Gtk.Align.CENTER)
    return _box(_lbl('section', label=title), count, spacing=8), count


SIDEBAR_W = 300
HAVE_TERMS = bool(Vte and TMUX)     # embedded terminals need Vte and tmux; otherwise sessions open in gnome-terminal
TERM_FG, TERM_BG = '#E6E6E6', '#0B0B0B'
FONT_STEP, FONT_MIN, FONT_MAX = 1.1, 0.5, 3.0


def zoom_scale(scale, step):
    """Terminal font scale after zooming in (+1), out (-1) or back to 100% (0)."""
    return 1.0 if step == 0 else round(min(FONT_MAX, max(FONT_MIN, scale * FONT_STEP ** step)), 2)


def cycle(items, current, step):
    """The item step places away from current, wrapping; the first (or last) if current isn't in items."""
    if not items:
        return None
    if current not in items:
        return items[0 if step > 0 else -1]
    return items[(items.index(current) + step) % len(items)]


def term_colors(question_bg):
    """Foreground, background and 256-colour palette for the app's terminals."""
    fg, bg = Gdk.RGBA(), Gdk.RGBA()
    fg.parse(TERM_FG)
    bg.parse(TERM_BG)
    return fg, bg, term_palette(question_bg)


def term_palette(question_bg):
    """VTE's default 256 colours (xterm values), with greys 236/237 (Claude Code's message bar) = question_bg."""
    out = []
    for i in range(256):
        if i < 16:                       # bit 1/2/4 = red/green/blue; 8-15 are 0x3F brighter
            rgb = tuple((0xC0 if i & bit else 0) + (0x3F if i > 7 else 0) for bit in (1, 2, 4))
        elif i < 232:
            j = i - 16
            rgb = tuple(v * 40 + 55 if v else 0 for v in (j // 36, j // 6 % 6, j % 6))
        else:
            rgb = (8 + (i - 232) * 10,) * 3
        c = Gdk.RGBA()
        c.parse(question_bg if i in (236, 237) else '#%02X%02X%02X' % rgb)
        out.append(c)
    return out


def place_slot(shown, focused, name):
    """Split slots after showing `name`: unchanged if on screen, else an empty slot, else the focused one."""
    if name in shown:
        return list(shown)
    out = list(shown)
    i = out.index(None) if None in out else out.index(focused) if focused in out else 0
    out[i] = name
    return out


def fit_slots(shown, n, names, focused=None):
    """`n` split slots: shown sessions stay where they are (the focused one is kept first when slots shrink);
    empty slots get open tabs that aren't on screen."""
    live = [x if x in names else None for x in shown]
    if n < len(live):
        live = [x for x in dict.fromkeys([focused] + live) if x in names][:n]
    out = live + [None] * (n - len(live))
    spare = iter([x for x in names if x not in out])
    return [x or next(spare, None) for x in out]


TAB_TARGET = Gtk.TargetEntry.new('agent-tray-session', Gtk.TargetFlags.SAME_APP, 0)   # a dragged tab: its name


def drop_index(centres, x):
    """Where a dragged tab lands among the other tabs (their centres, left to right): before the first one right of x."""
    return sum(c < x for c in centres)


def drop_slot(shown, i, name):
    """Split slots after dropping `name` on slot i: it swaps places if it's already on screen, else replaces slot i."""
    out = list(shown)
    if name in out:
        out[out.index(name)] = out[i]
    out[i] = name
    return out


COPY_NAV = {Gdk.KEY_Up, Gdk.KEY_Down, Gdk.KEY_Left, Gdk.KEY_Right, Gdk.KEY_Page_Up, Gdk.KEY_Page_Down,
            Gdk.KEY_Home, Gdk.KEY_End}


def copy_mode_action(in_mode, selected, mods, key):
    """What a key does while the pane may be in tmux copy mode: 'copy' the selection to the clipboard, send it to
    'tmux' (extend / scroll / Esc), 'cancel' copy mode then pass it to the agent, 'vte' (Ctrl+Shift+C, nothing
    selected in tmux: copy VTE's Shift+drag selection, stay in copy mode), or 'pass' (not in copy mode)."""
    C, S = Gdk.ModifierType.CONTROL_MASK, Gdk.ModifierType.SHIFT_MASK
    if not in_mode:
        return 'pass'
    if key == Gdk.KEY_Escape and not mods:
        return 'tmux'                    # leaves copy mode; never reaches the agent (Esc would interrupt it)
    if selected:
        if key == Gdk.KEY_c and mods in (C, C | S) or key in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and not mods:
            return 'copy'
        if key in COPY_NAV and not mods:
            return 'tmux'
    elif key == Gdk.KEY_c and mods == C | S:
        return 'vte'                     # copy a Shift+drag selection without leaving the scrolled view
    elif key in (Gdk.KEY_Page_Up, Gdk.KEY_Page_Down) and not mods:
        return 'tmux'
    return 'cancel'


COPY_PREFIX = 'agent-tray-copy'        # tmux names our copies agent-tray-copy0, 1, ... (never a user's buffer)


def set_clipboard(text):
    Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(text, -1)


class Term:
    """An open tab: one tmux session shown by one Vte (a tmux client). The Vte moves between split slots."""

    def __init__(self, ws, name, cwd=''):
        self.ws, self.name = ws, name
        self.row = self.sid = None
        self.dead = False
        self.resumed = 0.0               # snapshots older than a Resume still show the pane dead; ignore those
        self.title = os.path.basename(cwd.rstrip('/')) or name
        v = self.vte = Vte.Terminal(hexpand=True, vexpand=True)
        v.set_font(Pango.FontDescription.from_string(SETTINGS['term_font']))
        v.set_font_scale(ws.font_scale)
        v.set_scrollback_lines(0)            # tmux keeps the history; the mouse wheel scrolls it
        v.set_mouse_autohide(True)
        v.set_colors(*ws.term_style)
        v.connect('key-press-event', self._on_key)
        self.maybe_mode = True           # pane may be in tmux copy mode (selecting / scrolled); checked on next key
        v.connect('button-press-event', self._on_mouse)
        v.connect('scroll-event', self._on_scroll)
        v.connect('focus-in-event', lambda *_: setattr(self, 'maybe_mode', True) or ws.focus(self) or False)
        v.connect('child-exited', lambda *_: ws.close_tab(self, kill=False))   # its tmux session is gone
        env = [f'{k}={val}' for k, val in os.environ.items() if k not in ('TMUX', 'TMUX_PANE')]
        v.spawn_async(Vte.PtyFlags.DEFAULT, HOME,
                      [TMUX, '-L', TMUX_SOCK, '-f', TMUX_CONF, 'attach-session', '-t', tmux_target(name)],
                      env, GLib.SpawnFlags.DEFAULT, None, None, -1, None, self._spawned)
        self.bar = Gtk.InfoBar(message_type=Gtk.MessageType.WARNING, no_show_all=True)
        self.bar_text = Gtk.Label(label='This session has ended.', xalign=0)
        self.bar_text.show()
        self.bar.get_content_area().add(self.bar_text)
        self.resume_btn = self.bar.add_button('Resume', 1)
        self.bar.add_button('Close tab', 2)
        self.bar.connect('response', lambda _b, rid: self.resume() if rid == 1 else ws.close_tab(self))
        self.label, self.btn, self.tab = self._title(max_width_chars=24)
        _cls(self.tab, 'tabbox')
        # Split views: the same name and × above the pane itself (shown by Workspace._layout).
        self.hlabel, self.hbtn, self.head = self._title(xalign=0)
        _cls(self.head, 'panehead')
        for b in (self.btn, self.hbtn):           # drag the name: reorder tabs, or move it to another pane
            b.drag_source_set(Gdk.ModifierType.BUTTON1_MASK, [TAB_TARGET], Gdk.DragAction.MOVE)
            b.connect('drag-begin', lambda *_: setattr(ws, 'dragging', name))
            b.connect('drag-end', lambda *_: setattr(ws, 'dragging', None))
            b.connect('drag-data-get', lambda _b, _c, data, *_: data.set(data.get_target(), 8, name.encode()))
        ws.pane_drop_target(self.head, lambda: ws.shown.index(name) if name in ws.shown else None)
        self.box = _box(self.head, self.bar, vertical=True)
        self.box.pack_start(v, True, True, 0)
        self.refresh()

    def _title(self, **label_kw):
        """Name button (shows and focuses this session) and × (asks: end or keep running), in a box."""
        label = Gtk.Label(ellipsize=Pango.EllipsizeMode.END, **label_kw)
        btn = _cls(Gtk.Button(relief=Gtk.ReliefStyle.NONE, focus_on_click=False), 'tab')
        btn.add(label)
        btn.connect('clicked', lambda _b: self.ws.show_session(self.name))
        close = _cls(_icon_btn('window-close-symbolic', 'Close: end the session or keep it running',
                               lambda _b: self.ws.ask_close(self)), 'close')
        close.set_valign(Gtk.Align.CENTER)       # not stretched to the row height, so the ring stays a circle
        for w in (btn, close):                    # middle-click (wheel press) on the name or × closes, like ×
            w.connect('button-release-event', self._on_middle)
        box = Gtk.Box()
        box.pack_start(btn, False, True, 0)       # may shrink (name ellipsizes); × stays right after it
        box.pack_start(close, False, False, 0)
        return label, btn, box

    def _on_middle(self, w, e):
        if e.button != 2 or not (0 <= e.x < e.window.get_width() and 0 <= e.y < e.window.get_height()):
            return False                 # released off the button: cancelled, like a normal click
        self.ws.ask_close(self)
        return True

    def _spawned(self, _v, pid, err, *_):
        if err:
            print('could not attach to', self.name, err, file=sys.stderr)

    def _on_key(self, v, e):
        mods = e.state & Gtk.accelerator_get_default_mod_mask()
        key = Gdk.keyval_to_lower(e.keyval)
        if self.maybe_mode and not e.is_modifier:    # Ctrl / Shift alone must not drop the selection
            target = tmux_target(self.name)
            in_mode, selected = ((tmux('display', '-p', '-t', target, '#{pane_in_mode} #{selection_present}')
                                  or '').split() + ['0', '0'])[:2]
            act = copy_mode_action(in_mode == '1', selected == '1', mods, key)
            if act == 'copy':
                self._copy_selection(target)
                self.maybe_mode = False
                return True
            if act == 'vte':                 # Ctrl+Shift+C, nothing selected in tmux: Shift+drag text, stay scrolled
                return self._on_term_key(v, mods, key)
            if act == 'tmux':
                return False                 # VTE sends it on to tmux copy mode (extend, scroll, Esc)
            if act == 'cancel':
                tmux('send', '-t', target, '-X', 'cancel')
            self.maybe_mode = False          # out of copy mode now: handle the key as usual
        return self._on_term_key(v, mods, key)

    @staticmethod
    def _copy_selection(target):
        """tmux selection -> clipboard. Only a buffer this copy made counts: an empty selection makes none, and
        show-buffer would return an older copy (maybe from another session or client)."""
        def ours():
            out = tmux('list-buffers', '-F', '#{buffer_name}')
            return None if out is None else {n for n in out.splitlines() if n.startswith(COPY_PREFIX)}
        before = ours()
        if before is None:
            return
        tmux('send', '-t', target, '-X', 'copy-selection-and-cancel', COPY_PREFIX)
        new = (ours() or before) - before
        if new:
            name = new.pop()
            text = tmux('show-buffer', '-b', name)
            tmux('delete-buffer', '-b', name)        # don't pile up copies in the shared server
            if text:
                set_clipboard(text)

    def _on_term_key(self, v, mods, key):
        if mods == Gdk.ModifierType.SHIFT_MASK and key in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            v.feed_child(b'\x1b\r')          # Shift+Enter: new line in Claude Code / Codex (same as Alt+Enter)
            return True
        if mods == Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK:
            if key == Gdk.KEY_c:
                if v.get_has_selection():        # nothing selected: keep the clipboard as it is
                    v.copy_clipboard_format(Vte.Format.TEXT)
            elif key == Gdk.KEY_v:
                v.paste_clipboard()
            elif key == Gdk.KEY_w:
                self.ws.ask_close(self)
            else:
                return False
            return True
        return False

    def _on_mouse(self, v, e):
        # Drags go to tmux, whose selection can scroll into the history; Ctrl+Shift+C copies it (_on_key).
        if e.state & Gdk.ModifierType.SHIFT_MASK:
            return False                     # Shift+drag: VTE's own selection (screen only), for full-screen apps
        if e.button == 1:
            v.unselect_all()                 # an old Shift+drag selection must not win over the new tmux one
            self.maybe_mode = True
        elif e.button == 2 and e.type == Gdk.EventType.BUTTON_PRESS:
            e.state |= Gdk.ModifierType.SHIFT_MASK   # VTE pastes PRIMARY (text selected in other apps)
        return False

    def _on_scroll(self, _v, e):
        if not e.state & Gdk.ModifierType.CONTROL_MASK:
            self.maybe_mode = True
            return False                     # plain wheel: tmux scrolls the history
        if e.direction == Gdk.ScrollDirection.SMOOTH:
            dy = e.get_scroll_deltas()[2]
        else:
            dy = {Gdk.ScrollDirection.UP: -1, Gdk.ScrollDirection.DOWN: 1}.get(e.direction, 0)
        self.ws.zoom_wheel(dy)
        return True

    def set_dead(self, dead):
        if dead != self.dead:
            self.dead = dead
            self.bar.set_visible(dead)
        self.resume_btn.set_sensitive(bool(self.sid))
        tip = None if self.sid else 'Session id not known (it ended before its first message): nothing to resume'
        if self.resume_btn.get_tooltip_text() != tip:
            self.resume_btn.set_tooltip_text(tip)

    def resume(self):
        agent = (self.row or {}).get('agent') or self.ws.pane(self.name).get('agent') or 'claude'
        if not self.sid:
            return
        other = self.ws.running(self.sid, self)
        if other and other != 'elsewhere':   # already running in one of our tmux sessions: go there instead
            self.ws._add_tab(other)
            self.ws.show_session(other)
            return
        # Codex's "still open" is partly a guess (recent activity), so ask instead of refusing.
        if other and not self.ws.app._ask(
                'This session may still be running elsewhere',
                'It looks open in another terminal or app. Two copies writing one conversation can mix it up. '
                'Resume it here anyway?', 'Resume here'):
            return
        if tmux_resume(self.name, resume_argv({'agent': agent, 'sid': self.sid})) or not tmux_dead(self.name):
            self.resumed = time.time()       # restarted now, or it was already running again
            self.set_dead(False)
            self.vte.grab_focus()
            self.ws.app.monitor.poke()

    def refresh(self):
        r = self.row
        st = 'ended' if self.dead else r['status'] if r and r['status'] in STATUS else 'idle'
        text = f'<span foreground="{STATUS[st][0]}">●</span>  {esc(r["name"] if r else self.title)}'
        _set(self.label, text)
        _set(self.hlabel, text)


def rgba_hex(c):
    return '#%02X%02X%02X' % tuple(round(x * 255) for x in (c.red, c.green, c.blue))


class Prefs(Gtk.Dialog):
    """Preferences: each change is applied and saved at once (no OK / Cancel). One instance, hidden on close."""

    def __init__(self, app):
        super().__init__(title='Agent Tray Preferences', resizable=False)
        self.app = app
        self.add_button('Close', Gtk.ResponseType.CLOSE)
        self.connect('response', lambda *_: self._close())
        self.connect('delete-event', lambda *_: self._close() or True)
        S = SETTINGS
        sound = Gtk.Switch(active=S['sound'], halign=Gtk.Align.START)
        self.warn = Gtk.SpinButton.new_with_range(50, S['ctx_full'] - 1, 1)
        self.full = Gtk.SpinButton.new_with_range(S['ctx_warn'] + 1, 99, 1)
        self.warn.set_value(S['ctx_warn'])
        self.full.set_value(S['ctx_full'])
        font = Gtk.FontButton(font=S['term_font'], use_font=True)
        font.set_filter_func(lambda family, _face: family.is_monospace())
        rgba = Gdk.RGBA()
        rgba.parse(S['question_bg'])
        colour = Gtk.ColorButton(rgba=rgba)
        help_ = _lbl('muted', label='A popup warns once per session at each level, and again after /compact.\n'
                     'Lowering a level can warn several sessions at once.')
        grid = Gtk.Grid(row_spacing=10, column_spacing=18, margin=18)
        rows = (('Popup chime', sound), ('Warn when context is (% used)', self.warn),
                ('Almost full at (% used)', self.full), (None, help_), ('Terminal font', font),
                ('Your messages (colour)', colour))
        for i, (text, widget) in enumerate(rows):
            label = Gtk.Label(label=text or '', xalign=0)
            grid.attach(label, 0, i, 1, 1)
            grid.attach(widget, 1, i, 1, 1)
            if widget in (font, colour) and not HAVE_TERMS:
                for w in (label, widget):
                    w.set_sensitive(False)
                    w.set_tooltip_text('Needs the embedded terminals (gir1.2-vte-2.91 and tmux)')
        self.get_content_area().add(grid)
        # Connected after the initial values, so opening the window saves nothing.
        sound.connect('notify::active', lambda w, _p: self._set('sound', w.get_active()))
        self.warn.connect('value-changed', self._on_level)
        self.full.connect('value-changed', self._on_level)
        font.connect('font-set', self._on_font)
        colour.connect('color-set', lambda w: self._set('question_bg', rgba_hex(w.get_rgba()), style=True))

    def _set(self, key, value, style=False):
        SETTINGS[key] = value
        _save_pref(key, value)
        if style:
            self.app.win.apply_term_style()

    def _on_font(self, button):
        desc = Pango.FontDescription.from_string(button.get_font())
        size = desc.get_size()
        if not 0 < size <= 72 * Pango.SCALE:     # load_settings' limits: another size would not survive a restart
            desc.set_size(min(size, 72 * Pango.SCALE) if size > 0 else
                          Pango.FontDescription.from_string(SETTINGS_DEFAULT['term_font']).get_size())
            button.set_font(desc.to_string())
        self._set('term_font', desc.to_string(), style=True)

    def _on_level(self, spin):
        key = 'ctx_warn' if spin is self.warn else 'ctx_full'
        self._set(key, spin.get_value_as_int())
        # Keep warn < full; the current values already fit, so set_range never clamps (no handler loop).
        self.warn.set_range(50, SETTINGS['ctx_full'] - 1)
        self.full.set_range(SETTINGS['ctx_warn'] + 1, 99)

    def _close(self):
        self.warn.update()               # keep a number typed but not yet confirmed with Enter
        self.full.update()
        self.hide()


class Workspace(Gtk.Window):
    """Main window: session list on the left, open sessions as tabs, shown one, side by side or 2×2."""

    def __init__(self, app):
        super().__init__(title='Agent Tray')
        self.app = app
        _cls(self, 'dash')
        self.set_default_size(1280, 820)
        self.connect('delete-event', lambda w, _e: w.hide() or True)   # closing only hides; sessions keep running
        self.connect('key-press-event', self._on_key)
        self.terms = {}                  # tmux session name -> Term, in tab order
        self.mode = _load_pref('split', 1)
        self.mode = self.mode if self.mode in (1, 2, 4) else 1
        scale = _load_pref('font_scale', 1.0)
        self.font_scale = scale if isinstance(scale, (int, float)) and FONT_MIN <= scale <= FONT_MAX else 1.0
        self._wheel, self._zoom_save = 0.0, None
        self.term_style = term_colors(SETTINGS['question_bg'])
        self.shown = [None] * self.mode  # split slot -> session name
        self.focused = None              # session of the terminal that last had keyboard focus
        self.preview = None              # key of a session running in another terminal, shown in the card
        self.forks = {}                  # row key -> tmux session of its copy here, so it's forked only once
        self.space = _load_pref('space', 'claude')
        self.space = self.space if self.space in AGENTS else 'claude'
        self.snap, self._side_sig = None, {}
        self._seen = set()               # tmux sessions already given a tab (or closed by the user) in this run
        self._side_keys = {}

        hb = Gtk.HeaderBar(title='Agent Tray', subtitle='Claude Code · Codex sessions', show_close_button=True)
        hb.pack_start(_icon_btn('view-refresh-symbolic', 'Refresh now', lambda *_: app.monitor.poke(force=True)))
        menu = Gtk.Menu()
        for label, cb in (('Preferences', app.show_prefs), ('About Agent Tray', app.show_about)):
            item = Gtk.MenuItem(label=label)
            item.connect('activate', cb)
            menu.append(item)
        menu.show_all()
        hb.pack_end(Gtk.MenuButton(image=Gtk.Image.new_from_icon_name('open-menu-symbolic', Gtk.IconSize.BUTTON),
                                   popup=menu, tooltip_text='Menu', focus_on_click=False))   # first: rightmost
        group = None
        for m, icon, tip in ((4, 'view-grid-symbolic', 'Four sessions in a grid'),
                             (2, 'view-dual-symbolic', 'Two sessions side by side'),
                             (1, 'view-paged-symbolic', 'One session')):
            b = Gtk.RadioButton.new_from_widget(group)
            group = group or b
            b.set_mode(False)
            b.set_image(Gtk.Image.new_from_icon_name(icon, Gtk.IconSize.BUTTON))
            b.set_tooltip_text(tip)
            b.set_active(m == self.mode)
            b.connect('toggled', self._on_mode, m)
            b.set_sensitive(HAVE_TERMS)
            b.set_focus_on_click(False)
            hb.pack_end(b)
        self.details = Gtk.ToggleButton(image=Gtk.Image.new_from_icon_name('dialog-information-symbolic',
                                                                           Gtk.IconSize.BUTTON),
                                        active=_load_pref('details', True), tooltip_text='Show session details',
                                        focus_on_click=False)
        self.details.connect('toggled', lambda b: (_save_pref('details', b.get_active()), self._update_card()))
        hb.pack_end(self.details)
        # Changes panel: on by default only on wide screens (a 2x2 grid next to it needs the room).
        disp = Gdk.Display.get_default()
        mon = disp.get_primary_monitor() or disp.get_monitor(0)
        wide = bool(mon) and mon.get_geometry().width >= 1600
        self.changes_btn = Gtk.ToggleButton(image=Gtk.Image.new_from_icon_name('document-edit-symbolic',
                                                                               Gtk.IconSize.BUTTON),
                                            active=_load_pref('changes', wide), focus_on_click=False,
                                            tooltip_text='Show changed files (git)')
        hb.pack_end(self.changes_btn)
        hb.show_all()
        self.set_titlebar(hb)

        spaces = _cls(Gtk.Box(halign=Gtk.Align.START), 'filter')
        self.space_btns, group = {}, None
        for agent in AGENTS:
            b = Gtk.RadioButton.new_from_widget(group)
            group = group or b
            b.set_mode(False)
            _cls(b, agent)
            b.set_active(agent == self.space)
            b.connect('toggled', self._on_space, agent)
            spaces.pack_start(b, False, False, 0)
            self.space_btns[agent] = b
        self.new_btn = _cls(Gtk.Button(label='+  New session'), 'primary')
        self.new_btn.connect('clicked', self._new_session)
        self.new_btn.set_visible(HAVE_TERMS)
        self.new_btn.set_no_show_all(True)
        live_head, self.live_count = _section('Running')
        ended_head, self.ended_count = _section('Past sessions')
        self.search = Gtk.SearchEntry(placeholder_text='Search sessions  (Ctrl+Shift+F)')
        self.search.connect('search-changed', lambda _e: self._refilter(True))
        self.search.connect('stop-search', lambda e: e.set_text(''))     # Esc clears
        self.lists = {}
        for kind in ('live', 'ended'):
            lb = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            lb.connect('row-activated', self._on_side, kind)
            lb.set_filter_func(self._match)
            self.lists[kind] = lb
        self.empty = _lbl('faint', wrap=True, no_show_all=True)
        self.no_match = _lbl('faint', label='No matching sessions.', no_show_all=True)
        self.side_note = _lbl('faint', wrap=True)
        top = _box(spaces, self.new_btn, self.search, vertical=True, spacing=10, margin=12)
        top.set_margin_bottom(0)
        side = _box(self.no_match, live_head, self.empty, self.lists['live'], ended_head,
                    self.lists['ended'], self.side_note, vertical=True, spacing=10, margin=12)
        side_sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        side_sw.add(side)

        self.tabs = Gtk.Box(spacing=4)
        self.dragging = None             # name of the tab being dragged (for the drop marker)
        self._order_saved = None         # tab order last written to tmux (@order)
        self.tabs.drag_dest_set(Gtk.DestDefaults.ALL, [TAB_TARGET], Gdk.DragAction.MOVE)
        self.tabs.connect('drag-motion', lambda _w, _c, x, _y, _t: self._drop_marker(x) or False)
        self.tabs.connect('drag-leave', lambda *_: self._drop_marker(None))
        self.tabs.connect('drag-data-received',
                          lambda _w, _c, x, _y, data, *_: self._drop_tab(data.get_data().decode('utf-8', 'replace'), x))
        tabs_sw = Gtk.ScrolledWindow(vscrollbar_policy=Gtk.PolicyType.NEVER)
        tabs_sw.add(self.tabs)
        self.card = Card(app._end_from_card, self.open_row)
        self.card.set_no_show_all(True)
        self.card.open_btn.set_focus_on_click(False)
        self.card.set_margin_start(10)
        self.card.set_margin_end(10)
        self.card.set_margin_bottom(10)
        # Fixed width: the card's lines ellipsize, so its contents can never widen the sidebar (and jiggle the terminals).
        sidebar = _cls(Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, width_request=SIDEBAR_W), 'side')
        sidebar.pack_start(top, False, False, 0)
        sidebar.pack_start(side_sw, True, True, 0)
        sidebar.pack_end(self.card, False, False, 0)
        self.area = Gtk.Box()
        main = _box(tabs_sw, vertical=True, spacing=8, margin=10)
        main.pack_start(self.area, True, True, 0)
        self.changes = ChangesPanel()
        self.changes.set_no_show_all(True)
        self.changes.set_visible(self.changes_btn.get_active())
        self.changes_btn.connect('toggled', self._on_changes)
        center = Gtk.Paned(wide_handle=True)
        center.pack1(main, True, False)
        center.pack2(self.changes, False, True)          # may shrink: never forces the window wider

        def place(_p, alloc):                             # panel starts 340 px wide, once laid out
            if alloc.width > 700:
                center.disconnect(hid)
                GLib.idle_add(center.set_position, alloc.width - 340)
        hid = center.connect('size-allocate', place)
        paned = Gtk.Paned()
        paned.pack1(sidebar, False, False)
        paned.pack2(center, True, False)
        self.add(paned)
        paned.show_all()
        self.connect('focus-in-event', lambda *_: self.changes.refresh_if_stale() or False)
        self._layout()

    # ---- sessions and tabs

    def running(self, sid, skip=None):
        # The tab (or 'elsewhere') where this session runs right now, or None.
        if not sid:
            return None
        for t in self.terms.values():
            if t is not skip and t.sid == sid and not t.dead:
                return t.name
        mine = skip.name if skip else None   # a stale snapshot may still show the skipped tab's own agent
        r = next((r for r in (self.snap or {}).get('live', []) if sid and r['sid'] == sid and r.get('tmux') != mine), None)
        return r and (r.get('tmux') or 'elsewhere')

    def pane(self, name):
        return ((self.snap or {}).get('tmux') or {}).get(name) or {}

    def _rows(self):
        return {r['key']: r for r in (self.snap['live'] + self.snap['ended'] if self.snap else [])}

    def open_row(self, r, fork=False):
        """Sidebar click, the card's open button or the tray menu: show this session in a tab."""
        if not HAVE_TERMS:               # no embedded terminals: resume / fork in gnome-terminal, as before
            if r['where'] == 'ChatGPT app' and r['status'] != 'ended':
                open_chatgpt()
            elif r['sid'] and (fork or r['status'] == 'ended'):
                launch_session(r, fork=r['status'] != 'ended')
            elif r['status'] != 'ended':
                self.preview = r['key']
                self._update_card()
            return
        if r.get('tmux') and r['tmux'] in self.terms:
            self.show_session(r['tmux'])
        elif r.get('tmux'):
            self._add_tab(r['tmux'], r['cwd'])
            self.show_session(r['tmux'])
        elif r['status'] == 'ended':
            # A tab already has it (just resumed, or ended): use that tab, never a second agent on one session.
            t = next((t for t in self.terms.values() if t.sid and t.sid == r['sid']), None)
            left = next((n for n, p in ((self.snap or {}).get('tmux') or {}).items()
                         if p['dead'] and r['sid'] and p['sid'] == r['sid']), None)
            if not t and left:           # its ended pane is still in tmux from a closed tab: reuse it
                self._add_tab(left)
                t = self.terms[left]
                t.set_dead(True)             # a new Term starts alive; the snapshot says this pane is dead
            if t:
                self.show_session(t.name)
                if t.dead:
                    t.resume()
            elif r['sid']:
                self._start(r['agent'], r['cwd'], resume_argv(r), r['sid'])
        elif r['where'] == 'ChatGPT app':
            open_chatgpt()
        elif self.forks.get(r['key']) in self.terms:
            self.show_session(self.forks[r['key']])
        elif fork:
            self.preview = r['key']
            self._fork_preview()
        else:                            # running in another terminal: offer a copy here instead of forking at once
            self.preview = r['key']
            self._update_card()

    def _fork_preview(self):
        r = self._rows().get(self.preview)
        self.preview = None
        if r and r['sid']:
            name = self._start(r['agent'], r['cwd'], resume_argv(r, fork=True))
            if name:
                self.forks[r['key']] = name
        self._update_card()

    def _start(self, agent, cwd, argv, sid=None):
        name = tmux_new(agent, cwd, argv, sid)
        if not name:
            self.app._ask('Could not start the session', 'tmux did not start it. Is tmux installed? '
                          'Running bash install.sh installs it.')
            return None
        self._add_tab(name, cwd)
        if sid:
            self.terms[name].sid = sid
        self.show_session(name)
        self.app.monitor.poke()
        return name

    def _new_session(self, _b):
        agent = self.space
        binary = CLAUDE_BIN if agent == 'claude' else CODEX_BIN
        if not os.access(binary, os.X_OK):
            self.app._ask(f'{AGENTS[agent][0]} is not installed', f'{binary} was not found.')
            return
        dlg = Gtk.FileChooserDialog(title=f'Folder for the new {AGENTS[agent][0]} session', transient_for=self,
                                    action=Gtk.FileChooserAction.SELECT_FOLDER)
        dlg.add_buttons('Cancel', Gtk.ResponseType.CANCEL, 'Start', Gtk.ResponseType.OK)
        dlg.set_current_folder(_load_pref('last_cwd', HOME))
        cwd = dlg.get_filename() if dlg.run() == Gtk.ResponseType.OK else None
        dlg.destroy()
        if cwd:
            _save_pref('last_cwd', cwd)
            self._start(agent, cwd, [binary])

    def _add_tab(self, name, cwd=''):
        if name in self.terms:
            return
        self._seen.add(name)
        t = self.terms[name] = Term(self, name, cwd or self.pane(name).get('cwd') or '')
        t.sid = self.pane(name).get('sid')
        self.tabs.pack_start(t.tab, False, False, 0)
        t.tab.show_all()
        self._layout()

    def show_session(self, name):
        self.preview = None
        if name not in self.shown:
            self.shown = place_slot(self.shown, self.focused, name)
            self._layout()
        self.terms[name].vte.grab_focus()    # its focus-in makes it the focused session
        self.focus(self.terms[name])
        self._save_order()                   # every tab the user opens comes through here (startup ones don't)

    def focus(self, t):
        if t.name != self.focused or self.preview:
            self.focused, self.preview = t.name, None
            self._tab_classes()
            self._update_card()

    def ask_close(self, t):
        """Tab ×: an ended session just closes; a running one asks whether to end it or keep it in the background."""
        if not tmux_dead(t.name):
            r = t.row or {}
            dlg = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.QUESTION,
                                    text=f'Close "{r.get("name") or t.title}"?',
                                    secondary_text='End session stops the agent; the conversation is saved and can be '
                                    'resumed later.' + (' It is working right now, so the current reply is cut off.'
                                                        if r.get('status') == 'busy' else '')
                                    + '\nKeep running hides the tab; the session stays in the sidebar and the top-bar menu.')
            dlg.add_button('Cancel', Gtk.ResponseType.CANCEL)
            dlg.add_button('Keep running', 1)
            dlg.add_button('End session', 2).get_style_context().add_class('destructive-action')
            dlg.set_default_response(Gtk.ResponseType.CANCEL)
            choice = dlg.run()
            dlg.destroy()
            if self.terms.get(t.name) is not t:      # closed while the question was open (its tmux session went away)
                return
            if choice == 2:              # like closing a terminal window: tmux hangs up on the agent, which exits
                tmux('kill-session', '-t', tmux_target(t.name))
                self.app.monitor.poke()
                GLib.timeout_add_seconds(2, lambda: self.app.monitor.poke() or False)   # Claude takes ~1.6 s to exit
            elif choice != 1:
                return
        self.close_tab(t)

    def close_tab(self, t, kill=True):
        """Closing a tab detaches from its session, which keeps running; closing an ended one removes it."""
        if self.terms.get(t.name) is not t:      # child-exited after the tab was already closed
            return
        del self.terms[t.name]
        if kill and tmux_dead(t.name):   # only a session whose agent has exited is removed
            tmux('kill-session', '-t', tmux_target(t.name))
        t.tab.destroy()
        t.box.destroy()                  # closes the pty, so its tmux client exits
        if self.focused == t.name:
            self.focused = next((n for n in self.shown if n in self.terms), None)
        self._layout()
        self._update_card()

    def move_tab(self, name, k):
        """Puts tab `name` at position k (clamped); Alt+1..9 and Ctrl+PgUp/PgDn follow list(self.terms)."""
        names = list(self.terms)
        if name not in names:            # closed while it was being dragged
            return
        names.remove(name)
        names.insert(max(0, min(k, len(names))), name)
        if names == list(self.terms):
            return
        self.terms = {n: self.terms[n] for n in names}
        self.tabs.reorder_child(self.terms[name].tab, names.index(name))
        self._save_order()

    def _tab_drop_index(self, name, x):
        centres = []
        for n, t in self.terms.items():
            if n != name:
                tx, _ty = t.tab.translate_coordinates(self.tabs, 0, 0) or (0, 0)
                centres.append(tx + t.tab.get_allocated_width() / 2)
        return drop_index(centres, x)

    def _drop_tab(self, name, x):
        self._drop_marker(None)
        self.move_tab(name, self._tab_drop_index(name, x))

    def _drop_marker(self, x):
        """Accent bar where the dragged tab would land; None (or no change) clears it."""
        for t in self.terms.values():
            for c in ('drop-before', 'drop-after'):
                t.tab.get_style_context().remove_class(c)
        name = self.dragging
        if x is None or name not in self.terms:
            return
        others = [t for n, t in self.terms.items() if n != name]
        k = self._tab_drop_index(name, x)
        if not others or list(self.terms).index(name) == k:
            return                       # it would stay where it is
        t, cls = (others[k], 'drop-before') if k < len(others) else (others[-1], 'drop-after')
        t.tab.get_style_context().add_class(cls)

    def pane_drop_target(self, w, slot):
        """A split pane's title bar or empty slot accepts a dragged tab; slot() gives its index at drop time."""
        w.drag_dest_set(Gtk.DestDefaults.ALL, [TAB_TARGET], Gdk.DragAction.MOVE)
        w.connect('drag-data-received',
                  lambda _w, _c, _x, _y, data, *_: self.drop_on_slot(data.get_data().decode('utf-8', 'replace'), slot()))
        return w

    def drop_on_slot(self, name, i):
        if name not in self.terms or i is None or not 0 <= i < len(self.shown):
            return
        self.shown = drop_slot(self.shown, i, name)
        self._layout()
        self.show_session(name)

    def _save_order(self):
        names = list(self.terms)
        if names != self._order_saved:   # kept on the tmux session, so it outlives the app (not the server)
            for i, n in enumerate(names):
                tmux('set-option', '-t', tmux_target(n), '@order', str(i))
            self._order_saved = names

    def _on_mode(self, btn, m):
        if btn.get_active() and m != self.mode:
            self.mode = m
            _save_pref('split', m)
            self._layout()

    def _layout(self):
        # Every Term's box is detached first, so destroying the old split widgets never destroys a terminal.
        had = self.terms.get(self.focused) if isinstance(self.get_focus(), Vte.Terminal) else None
        self.shown = fit_slots(self.shown, self.mode, list(self.terms), self.focused)
        for t in self.terms.values():
            parent = t.box.get_parent()
            if parent:
                parent.remove(t.box)
        for c in self.area.get_children():
            c.destroy()
        if not self.terms:
            w = _lbl('empty', wrap=True, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER,
                     label='No open sessions. Pick one on the left, or start a new one.' if HAVE_TERMS else
                     'Embedded terminals need tmux and gir1.2-vte-2.91 (bash install.sh installs them). '
                     'Until then, sessions open in a terminal window.')
        else:
            slots = [self.terms[n].box if n else
                     self.pane_drop_target(_lbl('faint', label='Click or drag a tab here', halign=Gtk.Align.CENTER),
                                           lambda i=i: i)
                     for i, n in enumerate(self.shown)]
            w = (slots[0] if self.mode == 1 else self._paned(Gtk.Orientation.HORIZONTAL, *slots) if self.mode == 2 else
                 self._paned(Gtk.Orientation.VERTICAL, self._paned(Gtk.Orientation.HORIZONTAL, *slots[:2]),
                             self._paned(Gtk.Orientation.HORIZONTAL, *slots[2:])))
        self.area.pack_start(w, True, True, 0)
        self.area.show_all()
        for t in self.terms.values():            # title bar with × above each pane, only when several are on screen
            t.head.set_visible(self.mode > 1)
        if self.focused not in self.terms:       # until a terminal is clicked, the card follows the first one shown
            self.focused = next((n for n in self.shown if n), None)
        if had and had.name in self.shown:       # re-parenting drops focus; give it back so typing isn't lost
            had.vte.grab_focus()
        self._tab_classes()

    @staticmethod
    def _paned(orient, a, b):
        p = Gtk.Paned(orientation=orient, wide_handle=True)
        p.pack1(a, True, False)
        p.pack2(b, True, False)

        def halve(_p, alloc):            # fixed 50/50 start, so a bar appearing in one side doesn't move the split
            size = alloc.width if orient == Gtk.Orientation.HORIZONTAL else alloc.height
            if size > 100:               # skip the placeholder sizes before the window is laid out
                p.disconnect(hid)
                GLib.idle_add(p.set_position, size // 2)    # after this layout pass, or GTK drops the relayout
        hid = p.connect('size-allocate', halve)
        return p

    def _tab_classes(self):
        for name, t in self.terms.items():
            for cls, on in (('shown', name in self.shown), ('focused', name == self.focused)):
                for b in (t.btn, t.hbtn):
                    (b.get_style_context().add_class if on else b.get_style_context().remove_class)(cls)

    # ---- snapshot

    def update(self, snap, now):
        self.snap = snap
        if HAVE_TERMS:                   # sessions left running by an earlier run, and any created since
            panes = snap.get('tmux') or {}      # tabs from an earlier run come back in their saved order (@order)
            for name in sorted(panes.keys() - self._seen,
                               key=lambda n: (panes[n].get('order') is None, panes[n].get('order') or 0, len(n), n)):
                self._add_tab(name)
        by_tmux = {r['tmux']: r for r in snap['live'] if r.get('tmux')}
        for name, t in self.terms.items():
            pane, r = self.pane(name), by_tmux.get(name)
            if r:
                t.row = r
                if r['sid'] and r['sid'] != pane.get('sid'):    # kept in tmux, so Resume works after a restart
                    tmux('set-option', '-t', tmux_target(name), '@sid', r['sid'])
                    pane['sid'] = r['sid']
            elif pane.get('dead') and snap.get('time', 0) > t.resumed and t.row and t.row['status'] != 'ended':
                t.row = next((e for e in snap['ended'] if e['sid'] == t.row['sid']),
                             dict(t.row, status='ended', tmux=None))
            t.sid = (r and r['sid']) or t.sid or pane.get('sid')
            t.set_dead(bool(pane.get('dead')) and snap.get('time', 0) > t.resumed)
            t.refresh()
        self._update_side(snap, now)
        self._update_card(now)

    def _on_changes(self, btn):
        _save_pref('changes', btn.get_active())
        self.changes.set_visible(btn.get_active())       # showing it maps it, which refreshes

    def _update_card(self, now=None):
        now = now or time.time()
        rows = self._rows()
        r = rows.get(self.preview)
        if r is None or r.get('tmux') or r['status'] == 'ended':
            self.preview, r = None, None
        preview = r is not None          # the card's "Open copy" forks it into a tab
        t = self.terms.get(self.focused)
        if r is None and t:
            r = t.row
        if r:
            self.card.set(r, now)
        self.card.set_visible(bool(r) and (preview or self.details.get_active()))
        # The Changes panel follows the same session. It gets repo roots, so a cd inside one repo changes nothing;
        # the session's other repos (/add-dir) go in its ▾ menu. A tab without a row yet uses its pane's folder.
        repos, cwd = (session_repos(r.get('work_cwd'), r['cwd'], r.get('dirs') or ()) if r else
                      session_repos(None, self.pane(t.name).get('cwd', '')) if t else ([], None))
        self.changes.follow(cwd, r and r['status'], now, r['key'] if r else t and t.name, repos)

    def _line(self, r, now):
        folder = os.path.basename(r['cwd'].rstrip('/')) or '~'
        if r['status'] == 'ended':
            sub = f'{folder} · {fmt_dur(now - r["last"])} ago' if r['last'] else folder
        else:
            where = ('open here' if r.get('tmux') else 'ChatGPT app' if r['where'] == 'ChatGPT app'
                     else 'other terminal')
            age = now - r['started'] if r['started'] else 0
            sub = f'{folder} · {where}' + (f' · {fmt_dur(age)}' if age >= 60 else '')
        return r['key'], r['status'], r['name'], sub

    def _update_side(self, snap, now):
        for agent, b in self.space_btns.items():
            label = f'{AGENTS[agent][0]}  {sum(r["agent"] == agent for r in snap["live"])}'
            if b.get_label() != label:
                b.set_label(label)
        lines = {kind: [self._line(r, now) for r in snap[kind] if r['agent'] == self.space]
                 for kind in ('live', 'ended')}
        _set(self.empty, f'No running {AGENTS[self.space][0]} sessions.')
        io, cr = snap['today']
        text = limits_text(snap.get('limits')) if self.space == 'codex' else ''
        _set(self.side_note, f'Today {fmt_tok(io)} tokens · {fmt_tok(cr)} cached'
             + (f'\nChatGPT plan: {esc(text)}' if text else ''))
        self.new_btn.set_label(f'+  New {"Claude Code" if self.space == "claude" else "Codex"} session')
        for kind, lb in self.lists.items():
            sig = (self.space, lines[kind])
            if sig != self._side_sig.get(kind):  # rebuild a list only when one of its lines changed (~70 ms at 200 rows)
                self._side_sig[kind] = sig
                self._fill_side(kind, lb, lines[kind])
        self._refilter()

    def _fill_side(self, kind, lb, lines):
        for c in lb.get_children():
            c.destroy()
        self._side_keys[kind] = [key for key, *_ in lines]
        for _key, st, name, sub in lines:
            dot = Gtk.Label(valign=Gtk.Align.START, margin_top=1)
            dot.set_markup(f'<span foreground="{STATUS.get(st, STATUS["idle"])[0]}">●</span>')
            text = _box(_lbl('side-name', label=name, ellipsize=Pango.EllipsizeMode.END),
                        _lbl('faint', label=sub, ellipsize=Pango.EllipsizeMode.END), vertical=True)
            row = Gtk.ListBoxRow()
            row.add(_box(dot, text, spacing=8))
            row.set_tooltip_text(f'{name}\n{sub}')
            lb.add(row)
        lb.show_all()

    def _match(self, row):
        q = self.search.get_text().strip().lower()
        name, _, sub = (row.get_tooltip_text() or '').partition('\n')    # sub = "folder · where · age"
        return not q or q in f'{name}\n{sub.split(" · ")[0]}'.lower()

    def _refilter(self, changed=False):
        """Count what the search box matches; re-filter only when its text changed (new rows filter as added)."""
        q = bool(self.search.get_text().strip())
        seen = 0
        for lb, count in ((self.lists['live'], self.live_count), (self.lists['ended'], self.ended_count)):
            if changed:
                lb.invalidate_filter()
            n = sum(map(self._match, lb.get_children()))
            seen += n
            _set(count, str(n))
        self.no_match.set_visible(q and not seen)
        self.empty.set_visible(not q and not self.lists['live'].get_children())

    def _on_key(self, _w, e):
        """Window shortcuts; runs before the focused terminal, so these keys never reach the agents."""
        mods = e.state & Gtk.accelerator_get_default_mod_mask()
        key = Gdk.keyval_to_lower(e.keyval)
        C, CS = Gdk.ModifierType.CONTROL_MASK, Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK
        if mods == CS and key == Gdk.KEY_f:      # not Ctrl+F: cursor forward in Claude Code and shells
            self.search.grab_focus()
        elif mods == CS and key == Gdk.KEY_a:
            self.next_waiting()
        elif mods == CS and key in (Gdk.KEY_Page_Down, Gdk.KEY_Page_Up) and self.focused in self.terms:
            self.move_tab(self.focused, list(self.terms).index(self.focused) + (1 if key == Gdk.KEY_Page_Down else -1))
        elif mods == C and key in (Gdk.KEY_Page_Down, Gdk.KEY_Page_Up):
            name = cycle(list(self.terms), self.focused, 1 if key == Gdk.KEY_Page_Down else -1)
            if name:
                self.show_session(name)
        elif mods == Gdk.ModifierType.MOD1_MASK and Gdk.KEY_1 <= e.keyval <= Gdk.KEY_9:
            names, n = list(self.terms), e.keyval - Gdk.KEY_1
            if names and (n == 8 or n < len(names)):     # Alt+9: the last tab
                self.show_session(names[-1 if n == 8 else n])
        elif mods in (C, CS) and key in (Gdk.KEY_plus, Gdk.KEY_equal, Gdk.KEY_KP_Add):
            self.zoom(1)
        elif mods == C and key in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract):   # not underscore: Ctrl+_ is undo
            self.zoom(-1)
        elif mods == C and key in (Gdk.KEY_0, Gdk.KEY_KP_0):
            self.zoom(0)
        else:
            return False
        return True

    def next_waiting(self):
        """Ctrl+Shift+A: the first session after the focused one (tray order, both agents) that waits for
        permission; only sessions in this window's tmux, since the others can't be answered here."""
        rows = [r for r in (self.snap or {}).get('live', []) if r.get('tmux')]
        i = next((k for k, r in enumerate(rows) if r['tmux'] == self.focused), -1)
        r = next((r for r in rows[i + 1:] + rows[:i + 1] if r['status'] == 'waiting'), None)
        if r:
            self.open_row(r)

    def zoom(self, step):
        scale = zoom_scale(self.font_scale, step)
        if scale == self.font_scale:
            return
        self.font_scale = scale
        for t in self.terms.values():
            t.vte.set_font_scale(scale)
        if self._zoom_save:
            GLib.source_remove(self._zoom_save)
        self._zoom_save = GLib.timeout_add_seconds(1, self._save_zoom)

    def apply_term_style(self):
        """Preferences' font and message colour on every open terminal; new tabs read them in Term.__init__."""
        self.term_style = term_colors(SETTINGS['question_bg'])
        font = Pango.FontDescription.from_string(SETTINGS['term_font'])
        for t in self.terms.values():
            t.vte.set_font(font)
            t.vte.set_colors(*self.term_style)

    def _save_zoom(self):
        self._zoom_save = None
        _save_pref('font_scale', self.font_scale)
        return False

    def zoom_wheel(self, dy):
        """Ctrl+wheel: one zoom step per wheel notch (smooth scrolling adds up to ±1 first)."""
        if dy * self._wheel < 0:
            self._wheel = 0.0            # direction changed
        self._wheel += dy
        while abs(self._wheel) >= 1:
            step = 1 if self._wheel < 0 else -1      # wheel up zooms in
            self._wheel += step
            self.zoom(step)

    def _on_side(self, _lb, row, kind):
        keys = self._side_keys.get(kind) or []
        i = row.get_index()
        r = self._rows().get(keys[i]) if 0 <= i < len(keys) else None
        if r:
            self.open_row(r)

    def _on_space(self, btn, agent):
        if btn.get_active() and agent != self.space:
            self.space = agent
            _save_pref('space', agent)
            if self.snap:
                self._update_side(self.snap, time.time())


class App:
    def __init__(self, gapp):
        self.gapp = gapp
        self.snap = None
        self._menu_sig = None
        self._prev = None                # pid -> row from the previous snapshot
        self._label_msg = self._label_timer = None
        SETTINGS.update(load_settings({k: _load_pref(k, None) for k in SETTINGS_DEFAULT}))
        if TMUX:
            tmux_sync_conf()             # sessions from before an update reattach with this version's bindings
        self.prefs = self.about = None   # the Preferences and About windows, made on first use
        # Warnings already sent survive restarts, so reopening the app never repeats them.
        warned, sent = _load_pref('ctx_warned', {}), _load_pref('limit_warned', [])
        self._ctx_level = ({k: v for k, v in warned.items() if v in (1, 2)}     # 'agent:sid' -> 1 warn, 2 full
                           if isinstance(warned, dict) else {})
        self._limit_sent = {k for k in sent if isinstance(k, str)} if isinstance(sent, list) else set()
        self._write_icons()
        write_sounds()                   # writes only missing files, so the chime is ready if turned on later
        apply_theme()
        self.ind = AI.Indicator.new('agent-tray', 'agent-tray-none-0',
                                    AI.IndicatorCategory.APPLICATION_STATUS)
        self.ind.set_icon_theme_path(CACHE_DIR)
        self.ind.set_title('Agent sessions')
        self.ind.set_status(AI.IndicatorStatus.ACTIVE)
        self.anim = Animator(self.ind)
        self.notifier = Notifier(self.show_popup)
        self.monitor = Monitor(lambda snap: GLib.idle_add(self.render, snap))
        self.win = Workspace(self)
        gapp.add_window(self.win)        # window app_id = APP_ID, so the dock groups it under our icon
        self._gauges = {}                # (status, used/20) -> menu icon pixbuf
        self._logo = svg_pixbuf(ICON_FRAMES['idle'][0], 16)
        self._build_menu({'live': [], 'ended': [], 'today': [0, 0], 'limits': None, 'tmux': {}}, time.time())
        try:
            os.makedirs(SESS_DIR, exist_ok=True)
            self.fmon = Gio.File.new_for_path(SESS_DIR).monitor_directory(Gio.FileMonitorFlags.NONE, None)
            self.fmon.connect('changed', lambda *_: self.monitor.poke())
        except (OSError, GLib.Error) as e:
            print('file monitor unavailable, polling only:', e, file=sys.stderr)
        self.monitor.start()
        GLib.timeout_add_seconds(UI_TICK_S, self._tick)

    @staticmethod
    def _write_icons():
        for name, frames in ICON_FRAMES.items():
            for i, svg in enumerate(frames):
                p = os.path.join(CACHE_DIR, f'agent-tray-{name}-{i}.svg')
                try:
                    with open(p) as f:
                        if f.read() == svg:
                            continue
                except OSError:
                    pass
                with open(p, 'w') as f:
                    f.write(svg)

    def _tick(self):
        if self.snap:
            self.render(self.snap)
        return True

    def render(self, snap):
        self.snap = snap
        now = time.time()
        live = snap['live']
        busy = {r['agent'] for r in live if r['status'] == 'busy'}
        self._animate(live)
        self._check_limits(snap.get('limits'))
        kind = 'both' if len(busy) > 1 else next(iter(busy), None)
        self.anim.set_rest(f'busy_{kind}' if kind else 'idle' if live else 'none', kind and f'orbit_{kind}')
        self._update_label()
        self._build_menu(snap, now)
        if self.win.get_visible():
            self.win.update(snap, now)
        return False

    def _update_label(self):
        n = len(self.snap['live']) if self.snap else 0
        self.ind.set_label(self._label_msg or (str(n) if n else ''), '99')

    def _flash_label(self, text):
        if self._label_timer:
            GLib.source_remove(self._label_timer)
        self._label_msg = text
        self._label_timer = GLib.timeout_add_seconds(LABEL_FLASH_S, self._clear_label)
        self._update_label()

    def _clear_label(self):
        self._label_msg = self._label_timer = None
        self._update_label()
        return False

    def _animate(self, live):
        # Claude keys on PID (its session id changes on /clear); Codex keys on the thread id.
        cur = {r['key']: r for r in live}
        prev, self._prev = self._prev, cur
        ctx_msg = self._check_context(live, animate=prev is not None)
        if prev is None:                         # no events for what was already open at startup
            return
        msg = None
        for pid in cur.keys() - prev.keys():
            self.anim.play('spawn')
            msg = f'🚀 {cur[pid]["name"]} launched'
        for pid, r in cur.items():
            old = prev.get(pid)
            if not old or r['estimated']:        # CPU estimates drive the display only, never popups
                continue
            was, now_st = old['status'], r['status']
            if was not in ('busy', 'waiting') and now_st == 'busy':
                self.anim.play(f'ignite_{r["agent"]}')
                msg = f'⚡ {r["name"]} working'
            elif was == 'busy' and now_st == 'waiting':
                self.anim.play('warn')
                msg = f'⏳ {r["name"]} needs you'
                self._notify_waiting(r)
            elif was in ('busy', 'waiting') and now_st not in ('busy', 'waiting'):
                self.anim.play('done')
                msg = f'✓ {r["name"]} done'
                self._notify_done(old, r)
        for pid in prev.keys() - cur.keys():
            self.anim.play('close')
            msg = f'✕ {prev[pid]["name"]} closed'
        msg = ' · '.join(m for m in (ctx_msg, msg) if m)
        if msg:
            self._flash_label(msg)

    def _check_context(self, live, animate):
        # Each level fires once per session; dropping 10 points below the warn level (e.g. /compact) re-arms both.
        # Sessions nobody has used for WARN_ACTIVE_S stay quiet until they are used again.
        levels, msg, now = self._ctx_level, None, time.time()
        warn, full = SETTINGS['ctx_warn'], SETTINGS['ctx_full']
        before = dict(levels)
        for r in live:
            key, used = f'{r["agent"]}:{r["sid"]}', min(r['ctx'] / r['window'], 1.0)
            pct = min(r['ctx'] * 100 / r['window'], 100)     # exact for whole percents (used*100 isn't)
            old = levels.get(key, 0)
            if pct < warn - 10:
                levels.pop(key, None)
                continue
            new = max(old, 2 if pct >= full else 1 if pct >= warn else 0)
            if new > old and now - (r['last'] or 0) < WARN_ACTIVE_S:
                levels[key] = new
                self._notify_ctx(r, new, used)
                if animate:
                    self.anim.play('full' if new == 2 else 'warn')
                    msg = f'⚠ {r["name"]} ctx {used:.0%}'
        if levels != before:
            while len(levels) > 200:         # keep the saved list small
                levels.pop(next(iter(levels)))
            _save_pref('ctx_warned', levels)
        return msg

    def _check_limits(self, limits):
        # One popup per plan window per reset period, once usage passes LIMIT_WARN.
        now = time.time()
        for slot in ('primary', 'secondary'):
            w = (limits or {}).get(slot)
            if not w or (w.get('used_percent') or 0) < LIMIT_WARN * 100:
                continue
            key = f'{slot}:{w.get("resets_at")}'
            if key in self._limit_sent:
                continue
            # Forget windows that have already reset, then remember this one.
            self._limit_sent = {k for k in self._limit_sent if (int(k.split(':')[1]) if k.split(':')[1].isdigit() else 0) > now}
            self._limit_sent.add(key)
            _save_pref('limit_warned', sorted(self._limit_sent))
            name, at = _window_name(w.get('window_minutes')), w.get('resets_at')
            self.notifier.notify(f'codex:limit:{slot}', f'⚠️ ChatGPT {name} limit {w["used_percent"]:.0f}% used',
                                 f'Plan: {limits.get("plan_type") or "?"}'
                                 + (f' · resets {time.strftime("%a %H:%M", time.localtime(at))}' if at else ''),
                                 os.path.join(CACHE_DIR, 'agent-tray-warn-4.svg'), 'limit')

    def _notify_ctx(self, r, level, used):
        full = level == 2
        title = f'{"🔴" if full else "⚠️"} {r["name"]} context {"almost full" if full else f"{used:.0%} full"}'
        tip = 'run /compact or start a new session' if full else 'consider /compact soon'
        body = (f'{agent_label(r)} · {fmt_tok(r["ctx"])} of {fmt_tok(r["window"])} used · {tip} · '
                f'{r["cwd"].replace(HOME, "~", 1)}')
        icon = os.path.join(CACHE_DIR, f'agent-tray-{"full" if full else "warn"}-4.svg')
        self.notifier.notify(f'{r["sid"]}:ctx', title, body, icon, 'warn', row=r)

    def _notify_waiting(self, r):
        self.notifier.notify(r['sid'], f'⏳ {r["name"]} needs attention',
                             f'{agent_label(r)} is waiting for your permission · {r["cwd"].replace(HOME, "~", 1)}',
                             os.path.join(CACHE_DIR, 'agent-tray-warn-4.svg'), 'warn', row=r)

    def _notify_done(self, old, r):
        # The turn start (hook / Codex) or the previous status change marks where the busy span began.
        start = r.get('turn_start') or old.get('turn_start') or old['since'] or time.time()
        took = (r['since'] or time.time()) - start
        if took < NOTIFY_MIN_S:
            return
        title = f'✅ {r["name"]} finished'
        left = 1 - min(r['ctx'] / r['window'], 1.0)
        dur = f'{int(took // 60)}m {int(took % 60):02d}s' if 60 <= took < 600 else fmt_dur(took)
        body = (f'{agent_label(r)} · Took {dur} · {short_model(r["model"])} · {left:.0%} context left · '
                f'{r["cwd"].replace(HOME, "~", 1)}')
        self.notifier.notify(r['sid'], title, body, os.path.join(CACHE_DIR, 'agent-tray-done-4.svg'), 'done', row=r)

    def _gauge(self, key):
        g = self._gauges.get(key)
        if g is None:
            g = self._gauges[key] = svg_pixbuf(gauge_svg(key[0], key[1] / 20), 16)
        return g

    def _menu_model(self, snap, now):
        live = snap['live']
        busy = sum(r['status'] == 'busy' for r in live)
        io, cr = snap['today']
        header = (f'Agent Tray — {len(live)} running · {busy} busy', f'Today {fmt_tok(io)} tokens · {fmt_tok(cr)} cached')
        sections = []
        for agent, (title, dot) in AGENTS.items():
            rows = [r for r in live if r['agent'] == agent]
            lim = limits_text(snap.get('limits'), short=True) if agent == 'codex' else ''
            if not rows and not lim:
                continue
            items = []
            for r in rows:
                used = min(r['ctx'] / r['window'], 1.0)
                dur = fmt_dur(now - r['started']) if r['started'] else '?'
                i, o, c_r, _ = r['tok']
                icon = {'busy': '⚡', 'idle': '💤', 'waiting': '⏳'}.get(r['status'], '•')
                items.append((r, f'{dot}  {r["name"]}    {icon} {r["status"]} · {dur}', (
                    f'🧠  {short_model(r["model"])}' + (' · 1M context' if r['window'] == CTX_1M else ''),
                    f'{ctx_bar(1 - used)}  {1 - used:.0%} context left',
                    f'⬆ {fmt_tok(i)} in  ·  ⬇ {fmt_tok(o)} out  ·  {fmt_tok(c_r)} cached',
                    f'⏱  running {dur} · active {fmt_dur(r["active"])}',
                    f'📍  open in {"Agent Tray" if r.get("tmux") else r["where"]}'
                    + (' · status estimated' if r.get('estimated') else '')),
                    (agent, round(used * 20))))
            label = title.upper() + (f'  ·  {len(rows)} running' if rows else '') + (f'  ·  plan {lim} used' if lim else '')
            sections.append((agent, label, items))
        ended = [(f'{AGENTS[r["agent"]][1]}  {r["name"]} — {os.path.basename(r["cwd"]) or "~"}'
                  + (f' · {fmt_dur(now - r["last"])} ago' if r['last'] else ''), r) for r in snap['ended'][:ENDED_SHOWN]]
        return header, sections, ended

    def _build_menu(self, snap, now):
        header, sections, ended = self._menu_model(snap, now)
        sig = (header, tuple((a, lb, tuple((r['key'], r['sid'], r['cwd'], r['pid'], r.get('tmux'), t, d, g) for r, t, d, g in items)) for a, lb, items in sections),
               tuple((t, r['key']) for t, r in ended))
        if sig == self._menu_sig:        # skip DBus menu churn when nothing changed
            return
        self._menu_sig = sig
        menu = Gtk.Menu()

        def add(label, cb=None, icon=None, into=menu):
            if icon is None:
                it = Gtk.MenuItem(label=label)
            else:
                it = Gtk.ImageMenuItem(label=label, always_show_image=True)
                it.set_image(Gtk.Image.new_from_pixbuf(icon) if isinstance(icon, GdkPixbuf.Pixbuf)
                             else Gtk.Image.new_from_icon_name(icon, Gtk.IconSize.MENU))
            if cb:
                it.connect('activate', cb)
            into.append(it)
            return it

        add(header[0], self.show_dashboard, self._logo)
        add(header[1], self.show_dashboard)
        for agent, label, items in sections:
            menu.append(Gtk.SeparatorMenuItem())
            add(label, open_chatgpt if agent == 'codex' and CHATGPT_BIN else self.show_dashboard,
                agent_logo(agent, 16))
            for r, title, details, gauge in items:
                sub = Gtk.Menu()
                for d in details:
                    add(d, self.show_dashboard, into=sub)
                sub.append(Gtk.SeparatorMenuItem())
                if r.get('tmux'):        # runs in the app window: bring its tab up
                    add('🖥  Show in Agent Tray', lambda _i, r=r: self.show_row(r), into=sub)
                elif r['sid']:           # no session id yet: nothing to resume
                    add('▶  Open copy in terminal', lambda _i, r=r: launch_session(r, fork=True), into=sub)
                if agent == 'codex' and CHATGPT_BIN:
                    add('💬  Open the ChatGPT app', open_chatgpt, into=sub)
                add('📁  Open folder', lambda _i, r=r: open_folder(r), into=sub)
                if r['sid']:
                    add('📋  Copy resume command', lambda _i, r=r: copy_resume(r), into=sub)
                sub.append(Gtk.SeparatorMenuItem())
                if r['where'] == 'ChatGPT app':
                    add('⏹  Stop it in the ChatGPT app…', open_chatgpt, into=sub)
                else:     # deferred so the dialog opens after the menu has closed
                    add('⏹  End session…', lambda _i, r=r: GLib.idle_add(self._end_session, r), into=sub)
                add(title, icon=self._gauge(gauge)).set_submenu(sub)
        if not any(items for _, _, items in sections):
            menu.append(Gtk.SeparatorMenuItem())
            add('🌌  No running sessions', self.show_dashboard)
        menu.append(Gtk.SeparatorMenuItem())
        if ended:
            sub = Gtk.Menu()
            for text, r in ended:
                add(text, lambda _i, r=r: self.show_row(r) if HAVE_TERMS else launch_session(r), into=sub)
            add('Resume a past session', icon='document-open-recent-symbolic').set_submenu(sub)
        dash = add('Open Agent Tray…', self.show_dashboard, 'view-grid-symbolic')
        add('Refresh', lambda *_: self.monitor.poke(force=True), 'view-refresh-symbolic')
        add('Preferences', self.show_prefs, 'preferences-system-symbolic')
        menu.append(Gtk.SeparatorMenuItem())
        add('Quit', lambda *_: self.gapp.quit(), 'application-exit-symbolic')
        menu.show_all()
        self.ind.set_menu(menu)
        self.ind.set_secondary_activate_target(dash)    # middle-click opens the window

    def _ask(self, title, body, action=None, destructive=False):
        dlg = Gtk.MessageDialog(message_type=Gtk.MessageType.WARNING if action else Gtk.MessageType.INFO,
                                text=title, secondary_text=body, modal=True)
        dlg.set_keep_above(True)
        if action:
            dlg.add_button('Cancel', Gtk.ResponseType.CANCEL)
            btn = dlg.add_button(action, Gtk.ResponseType.OK)
            if destructive:
                btn.get_style_context().add_class('destructive-action')
            dlg.set_default_response(Gtk.ResponseType.CANCEL)
        else:
            dlg.add_button('OK', Gtk.ResponseType.OK)
        ok = dlg.run() == Gtk.ResponseType.OK
        dlg.destroy()
        return ok

    def _end_from_card(self, r):
        if r['where'] == 'ChatGPT app':      # its threads share one process
            open_chatgpt()
        else:
            self._end_session(r)

    def _end_session(self, r):
        target = end_target(r)
        if isinstance(target, str):
            self._ask(f'Can\'t end "{r["name"]}"', target)
            return
        pid, start, what = target
        body = (f'This stops {what} in {r["cwd"].replace(HOME, "~", 1)}.\n'
                + ('⚡ It\'s working right now, so the current reply will be cut off.\n' if r['status'] == 'busy' else '')
                + 'The conversation is saved; you can resume it later.')
        if not self._ask(f'End "{r["name"]}"?', body, 'End session', destructive=True):
            return
        if not stop_process(pid, start, signal.SIGTERM):
            self._ask(f'"{r["name"]}" already ended', 'The process was no longer running.')
        else:
            GLib.timeout_add_seconds(END_GRACE_S, self._end_check, r, pid, start)
        self.monitor.poke()

    def _end_check(self, r, pid, start):
        if _proc_start(pid) == start and self._ask(
                f'"{r["name"]}" is still running',
                f'It didn\'t stop within {END_GRACE_S} seconds. Force stop it? Anything not yet saved is lost.',
                'Force stop', destructive=True):
            stop_process(pid, start, signal.SIGKILL)
        self.monitor.poke()
        return False

    def show_dashboard(self, *_):
        if self.snap:
            self.win.update(self.snap, time.time())
        self.win.present_with_time(Gtk.get_current_event_time())   # the click's time lets Wayland raise it

    def show_row(self, r):
        self.show_dashboard()
        self.win.open_row(r)

    def show_prefs(self, *_):
        if not self.prefs:
            self.prefs = Prefs(self)
            self.prefs.show_all()
        self.prefs.set_transient_for(self.win if self.win.get_visible() else None)
        self.prefs.present_with_time(Gtk.get_current_event_time())     # the click's time lets Wayland raise it

    def show_about(self, *_):
        if not self.about:
            self.about = self._make_about()
        self.about.set_transient_for(self.win if self.win.get_visible() else None)
        self.about.present_with_time(Gtk.get_current_event_time())

    def _make_about(self):
        d = Gtk.AboutDialog(program_name='Agent Tray', version=__version__, website=REPO_URL, website_label='GitHub',
                            comments='Top-bar indicator and window for Claude Code and ChatGPT / Codex sessions.')
        try:
            d.set_logo(GdkPixbuf.Pixbuf.new_from_file_at_size(
                os.path.join(os.path.dirname(os.path.realpath(__file__)), 'icons', 'agent-tray.svg'), 96, 96))
        except GLib.Error:
            pass                         # no logo; the dialog still works
        d.connect('response', lambda dlg, _r: dlg.destroy())
        d.connect('destroy', lambda _d: setattr(self, 'about', None))
        return d

    def show_popup(self, target, token):
        """A popup's button: its session if it still runs (by key, else by sid after a Resume), else just the
        window. Never resumes: an old popup in the message list must not start an agent."""
        hidden = not self.win.get_visible()
        if token:
            set_activation_token(token)
        key, sid = target or (None, None)
        live = self.snap['live'] if self.snap else []
        r = next((r for r in live if r['key'] == key), None) or next((r for r in live if sid and r['sid'] == sid), None)
        if r:
            self.show_row(r)
        else:
            self.show_dashboard()
        if token and hidden:             # GTK3 spends the token only when presenting a window already shown
            GLib.idle_add(lambda: self.win.present() or False)


def main():
    GLib.set_prgname(APP_ID)                 # X11 WM_CLASS matches the .desktop StartupWMClass
    gapp = Gtk.Application(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
    for opt, text in (('background', 'Start with only the top-bar icon (used at login)'),
                      ('foreground', 'Stay attached to the terminal')):
        gapp.add_main_option(opt, 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE, text, None)
    state = {}

    def startup(a):                          # runs in the first (primary) instance only
        if '--foreground' not in sys.argv:
            _log_to_file()
        try:
            state['app'] = App(a)
        except Exception:                    # never sit on the D-Bus name with no icon, swallowing launches
            traceback.print_exc()
            a.quit()
            return
        a.hold()                             # keep running with no window open

    def command_line(_a, cl):                # every launch, including later ones handed over via D-Bus
        if 'app' not in state:
            return 1
        if not cl.get_options_dict().contains('background'):
            state['app'].show_dashboard()
        return 0

    gapp.connect('startup', startup)
    gapp.connect('command-line', command_line)
    for sig in (signal.SIGINT, signal.SIGTERM):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, lambda: gapp.quit() or GLib.SOURCE_REMOVE)
    sys.exit(gapp.run(sys.argv))


if __name__ == '__main__':
    main()
