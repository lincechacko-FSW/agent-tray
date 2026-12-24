"""Unit tests for agent_tray's pure helpers. Run: python3 -m unittest discover -s tests"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location('agent_tray', os.path.join(HERE, '..', 'agent_tray.py'))
at = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(at)

U = 'aaaaaaaa-0000-0000-0000-000000000001'
V = 'bbbbbbbb-0000-0000-0000-000000000002'


class FavoritesTest(unittest.TestCase):
    def test_pin_appends_once_and_keeps_order(self):
        favs = ['a.desktop', 'b.desktop']
        once = at.favorites_with(favs, 'x.desktop', True)
        self.assertEqual(once, ['a.desktop', 'b.desktop', 'x.desktop'])
        self.assertEqual(at.favorites_with(once, 'x.desktop', True), once)

    def test_repin_keeps_users_position(self):
        favs = ['a.desktop', 'x.desktop', 'b.desktop']
        self.assertEqual(at.favorites_with(favs, 'x.desktop', True), favs)

    def test_unpin_removes_only_ours(self):
        self.assertEqual(at.favorites_with(['a.desktop', 'x.desktop', 'b.desktop'], 'x.desktop', False),
                         ['a.desktop', 'b.desktop'])
        self.assertEqual(at.favorites_with(['a.desktop'], 'x.desktop', False), ['a.desktop'])


class ArgvSessionTest(unittest.TestCase):
    def test_forms(self):
        cases = {
            ('claude',): None,
            ('claude', '--resume', U): U,
            ('claude', '-r', U, '--fork-session'): U,
            ('claude', '--resume=' + U): U,
            ('claude', '--session-id', U): U,
            ('claude', '-r', '--model', 'x'): None,   # a flag is not an id
            ('claude', '--resume', 'auth bug'): None,  # picker search, not an id
            ('claude', '-r'): None,
            ('claude', '-c'): None,
        }
        for argv, want in cases.items():
            with self.subTest(argv=argv):
                self.assertEqual(at._argv_session(list(argv)), want)


class GuessSidTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = at.PROJ_DIR
        at.PROJ_DIR = self.tmp.name
        self.dir = os.path.join(self.tmp.name, at._slug('/w/my_proj'))
        os.makedirs(self.dir)
        self.now = time.time()

    def tearDown(self):
        at.PROJ_DIR = self.old
        self.tmp.cleanup()

    def _file(self, sid, mtime):
        p = os.path.join(self.dir, sid + '.jsonl')
        open(p, 'w').close()
        os.utime(p, (mtime, mtime))

    def test_ignores_transcripts_older_than_the_process(self):
        self._file(U, self.now - 3600)
        self.assertIsNone(at.Monitor._guess_sid('/w/my_proj', self.now - 60, set()))

    def test_ignores_writes_within_a_second_of_start(self):
        self._file(U, self.now - 59.5)
        self.assertIsNone(at.Monitor._guess_sid('/w/my_proj', self.now - 60, set()))

    def test_newest_unclaimed(self):
        self._file(U, self.now - 10)
        self._file(V, self.now - 5)
        self.assertEqual(at.Monitor._guess_sid('/w/my_proj', self.now - 60, set()), V)
        self.assertEqual(at.Monitor._guess_sid('/w/my_proj', self.now - 60, {V}), U)

    def test_slug_shared_by_similar_paths(self):
        self.assertEqual(at._slug('/w/my_proj'), at._slug('/w/my-proj'))



class SplitSlotsTest(unittest.TestCase):
    def test_place_keeps_a_shown_session(self):
        self.assertEqual(at.place_slot(['a', 'b'], 'b', 'a'), ['a', 'b'])

    def test_place_prefers_an_empty_slot_then_the_focused_one(self):
        self.assertEqual(at.place_slot(['a', None], 'a', 'c'), ['a', 'c'])
        self.assertEqual(at.place_slot(['a', 'b'], 'b', 'c'), ['a', 'c'])
        self.assertEqual(at.place_slot(['a', 'b'], None, 'c'), ['c', 'b'])

    def test_fit_fills_empty_slots_with_open_tabs(self):
        self.assertEqual(at.fit_slots(['b'], 4, ['a', 'b', 'c']), ['b', 'a', 'c', None])

    def test_fit_keeps_focused_when_shrinking(self):
        self.assertEqual(at.fit_slots(['a', 'b', 'c', 'd'], 1, list('abcd'), 'c'), ['c'])
        self.assertEqual(at.fit_slots(['a', 'b', 'c', 'd'], 2, list('abcd'), 'c'), ['c', 'a'])

    def test_fit_drops_closed_tabs_without_moving_the_others(self):
        self.assertEqual(at.fit_slots(['a', 'b', 'c', 'd'], 4, ['a', 'c', 'd'], 'c'), ['a', None, 'c', 'd'])
        self.assertEqual(at.fit_slots(['a', 'b'], 2, ['b', 'e'], 'b'), ['e', 'b'])

    def test_fit_with_no_tabs(self):
        self.assertEqual(at.fit_slots(['a', 'b'], 2, []), [None, None])

    def test_drop_index_and_slot(self):
        self.assertEqual([at.drop_index([10, 30, 50], x) for x in (0, 10, 11, 35, 99)], [0, 0, 1, 2, 3])
        self.assertEqual(at.drop_slot(['a', 'b'], 0, 'c'), ['c', 'b'])                 # not on screen: replaces
        self.assertEqual(at.drop_slot(['a', 'b', 'c', None], 0, 'c'), ['c', 'b', 'a', None])   # on screen: swaps
        self.assertEqual(at.drop_slot(['a', None], 1, 'a'), [None, 'a'])
        self.assertEqual(at.drop_slot(['a', 'b'], 1, 'b'), ['a', 'b'])


class TmuxMatchTest(unittest.TestCase):
    PANES = at.tmux_parse('at-1\t100\t0\tclaude\t\t\t/w\nat-2\t200\t1\tclaude\t%s\t3\t/w\tx\n'
                          'at-3\t300\t0\tcodex\t\tjunk\t/x\nbad line\n' % U)

    def test_parse(self):
        self.assertEqual(sorted(self.PANES), ['at-1', 'at-2', 'at-3'])
        self.assertEqual(self.PANES['at-2'], {'pid': 200, 'dead': True, 'agent': 'claude', 'sid': U, 'order': 3,
                                              'cwd': '/w\tx'})            # a tab inside the path stays in it
        self.assertIsNone(self.PANES['at-1']['sid'])
        self.assertEqual([self.PANES[n]['order'] for n in ('at-1', 'at-3')], [None, None])   # unset or not a number

    def test_claude_by_pane_pid_and_codex_by_held_rollout(self):
        rows = [{'agent': 'claude', 'pid': 100, 'sid': None}, {'agent': 'claude', 'pid': 200, 'sid': U},
                {'agent': 'claude', 'pid': 999, 'sid': V}, {'agent': 'codex', 'pid': None, 'sid': V}]
        at.match_tmux(rows, self.PANES, {V: ('at-3', 301, '555')})     # 301: codex child of the npm launcher
        self.assertEqual([r['tmux'] for r in rows], ['at-1', None, None, 'at-3'])   # at-2's pane is dead
        self.assertEqual((rows[3]['tmux_pid'], rows[3]['tmux_start']), (301, '555'))

    def test_codex_end_targets_only_the_recorded_process(self):
        me = os.getpid()
        r = {'agent': 'codex', 'where': 'Codex CLI', 'cwd': '/x', 'tmux_pid': me, 'tmux_start': at._proc_start(me)}
        self.assertIsInstance(at.end_target(r), str)            # this test process isn't codex
        r['tmux_start'] = 'other'                                # pid reused since the scan
        self.assertEqual(at.end_target(r), 'This session has already ended.')


@unittest.skipUnless(at.TMUX, 'tmux not installed')
class TmuxServerTest(unittest.TestCase):
    """The tmux helpers against a throwaway server (never the app's real one)."""

    def setUp(self):
        self.saved = at.TMUX_SOCK, at.TMUX_CONF, at.TMUX_UNIT, at.CACHE_DIR
        self.dir = tempfile.mkdtemp()
        at.CACHE_DIR = self.dir
        at.TMUX_SOCK, at.TMUX_UNIT = f'agent-tray-test-{os.getpid()}', f'agent-tray-tmux-test-{os.getpid()}'
        at.TMUX_CONF = os.path.join(self.dir, 'tmux.conf')

    def tearDown(self):
        at.tmux('kill-server')
        os.system(f'systemctl --user stop {at.TMUX_UNIT} 2>/dev/null')
        try:
            os.remove(at.tmux_socket())
        except OSError:
            pass
        at.TMUX_SOCK, at.TMUX_CONF, at.TMUX_UNIT, at.CACHE_DIR = self.saved

    def wait(self, cond):
        for _ in range(50):
            panes = at.tmux_panes()
            if cond(panes):
                return panes
            time.sleep(0.1)
        self.fail(f'timed out; panes: {at.tmux_panes()}')

    def test_sync_conf_updates_a_running_server(self):
        with open(at.TMUX_CONF, 'w') as f:
            f.write('set -g mouse on\n')              # an older version's conf; tmux keeps its default drag binding
        at.tmux('new-session', '-d', '-s', 'old', 'sleep 60')
        self.assertIn('MouseDragEnd1Pane', at.tmux('list-keys', '-T', 'copy-mode'))
        at.tmux_sync_conf()
        self.assertNotIn('MouseDragEnd1Pane', at.tmux('list-keys', '-T', 'copy-mode'))
        calls = []
        with unittest.mock.patch.object(at, 'tmux', lambda *a: calls.append(a[0])):
            at.tmux_sync_conf()                          # unchanged conf: no source-file
            self.assertEqual(calls, [])
            with unittest.mock.patch.object(at, 'TMUX_CONF', '/proc/agent-tray-no/tmux.conf'):
                at.tmux_sync_conf()                      # unwritable: no exception, nothing sourced
            self.assertEqual(calls, [])

    def test_new_dead_resume(self):
        name = at.tmux_new('claude', self.dir, ['sleep', '30'], sid=U)
        self.assertEqual(name, 'at-1')
        self.assertEqual(at.tmux_new('codex', '/no/such/dir', ['true']), 'at-2')   # bad folder: starts in HOME
        panes = self.wait(lambda p: p.get('at-2', {}).get('dead'))
        self.assertEqual((panes['at-1']['agent'], panes['at-1']['sid'], panes['at-1']['dead']), ('claude', U, False))
        self.assertEqual(panes['at-1']['cwd'], self.dir)
        with open(f'/proc/{panes["at-1"]["pid"]}/comm') as f:
            self.assertEqual(f.read().strip(), 'sleep')                # the pane execs the command: pid matches
        self.assertTrue(at.tmux_dead('at-2'))
        self.assertTrue(at.tmux_resume('at-2', ['sleep', '30']))
        live = self.wait(lambda p: not p['at-2']['dead'])['at-2']['pid']
        self.assertFalse(at.tmux_dead('at-2'))
        self.assertFalse(at.tmux_resume('at-2', ['true']))     # a stale Resume never kills a running agent
        self.assertEqual(at.tmux_panes()['at-2']['pid'], live)
        self.assertIsNotNone(at.tmux('has-session', '-t', at.tmux_target('at-1')))
        self.assertIsNone(at.tmux('has-session', '-t', at.tmux_target('at')))   # exact names only
        with open(at.TMUX_CONF) as f:
            self.assertIn('prefix None', f.read())


class RunningTest(unittest.TestCase):
    """Workspace.running: where a session id already runs, so Resume never starts a second agent on it."""

    def test_own_tab_and_elsewhere(self):
        from types import SimpleNamespace as NS
        ws = NS(terms={}, snap={'live': []})
        me = NS(name='at-1', sid=U, dead=True)
        other = NS(name='at-2', sid=U, dead=False)
        run = at.Workspace.running
        ws.terms = {'at-1': me}
        ws.snap = {'live': [{'sid': U, 'tmux': 'at-1'}]}          # stale row of my own agent
        self.assertIsNone(run(ws, U, me))
        ws.snap = {'live': [{'sid': U, 'tmux': None}]}            # outside our tmux
        self.assertEqual(run(ws, U, me), 'elsewhere')
        ws.terms['at-2'] = other                                  # another live tab has it
        self.assertEqual(run(ws, U, me), 'at-2')
        self.assertIsNone(run(ws, None, me))


class SameNameTest(unittest.TestCase):
    def test_only_duplicates_get_start_time(self):
        t1, t2 = time.mktime((2026, 12, 22, 21, 39, 0, 0, 0, -1)), time.mktime((2026, 12, 22, 21, 53, 0, 0, 0, -1))
        rows = [{'name': 'CSP', '_first': t1}, {'name': 'CSP', '_first': t2}, {'name': 'solo', '_first': t1},
                {'name': 'x', '_first': None}, {'name': 'x', '_first': t2}]
        at.tag_same_names(rows)
        b = time.strftime('%b', time.localtime(t1))       # month name follows the locale
        self.assertEqual([r['name'] for r in rows],
                         [f'CSP · 22 {b} 21:39', f'CSP · 22 {b} 21:53', 'solo', 'x', f'x · 22 {b} 21:53'])
        self.assertFalse(any('_first' in r for r in rows))



class HookTest(unittest.TestCase):
    """Runs the hook exactly as Claude Code does (the command install writes), in a temp cache dir."""
    SID = '05ebd0ef-9489-4ac7-9559-e241a4d673c6'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = os.path.join(self.tmp.name, 'agent-tray', 'claude', self.SID + '.json')

    def tearDown(self):
        self.tmp.cleanup()

    def hook(self, event, sid=None, raw=None, **extra):
        import json, subprocess
        ev = dict(session_id=self.SID if sid is None else sid, hook_event_name=event, cwd='/w', **extra)
        env = dict(os.environ, XDG_CACHE_HOME=self.tmp.name)
        r = subprocess.run(['/bin/sh', '-c', at._hook_command()], input=raw or json.dumps(ev), env=env,
                           capture_output=True, text=True, timeout=10)    # through a shell, as Claude Code runs it
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, '', ''))   # never prints: stdout reaches Claude

    def rec(self):
        import json
        with open(self.file) as f:
            return json.load(f)

    def test_status_flow(self):
        self.hook('SessionStart')
        self.assertEqual(self.rec()['status'], 'idle')
        self.hook('UserPromptSubmit')
        r = self.rec()
        self.assertEqual((r['status'], r['cwd'], r['session_id']), ('busy', '/w', self.SID))
        self.assertIn('turn_start', r)
        self.hook('Notification', notification_type='idle_prompt', message='Claude is waiting for your input')
        self.assertEqual(self.rec()['status'], 'busy')            # reminders don't change the status
        self.hook('Notification', message='Claude needs your Permission to use Bash')
        self.assertEqual(self.rec()['status'], 'waiting')
        self.hook('Stop')
        self.assertEqual(self.rec()['status'], 'idle')
        self.hook('SessionEnd')
        self.assertFalse(os.path.exists(self.file))
        self.assertEqual(os.listdir(os.path.dirname(self.file)), [])   # no temp files left behind

    def test_rejects_bad_ids_and_records(self):
        outside = os.path.join(self.tmp.name, 'agent-tray', 'x.json')
        for bad in ('../x', '', 123, 'a' * 65):
            self.hook('UserPromptSubmit', sid=bad)
        self.hook('UserPromptSubmit', raw='[1, 2]')               # event that isn't an object
        self.assertFalse(os.path.exists(outside))
        self.assertFalse(os.path.exists(os.path.dirname(self.file)))
        os.makedirs(os.path.dirname(self.file))
        with open(self.file, 'w') as f:
            f.write('[1, 2]')                                     # not an object: start a fresh record
        self.hook('Stop')
        self.assertEqual(self.rec()['status'], 'idle')

    def test_command_uses_the_small_module(self):
        cmd = at._hook_command()
        self.assertIn('agent_tray_hook.py --hook', cmd)
        self.assertTrue(cmd.endswith(' || true'))
        self.assertIn(' -I -S ', cmd)



@unittest.skipUnless(at.GIT, 'git not installed')
class GitParseTest(unittest.TestCase):
    """The panel's parsers against real git output from a throwaway repo."""

    def git(self, *args, check=True):
        import subprocess
        env = dict(os.environ, **at.GIT_ENV, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1',
                   GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@t', GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@t')
        return subprocess.run([at.GIT, '-C', self.d, *at.GIT_CFG, *args], env=env, check=check,
                              capture_output=True).stdout

    def write(self, name, data):
        path = os.path.join(self.d.encode(), name if isinstance(name, bytes) else name.encode())
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as f:
            f.write(data)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        self.git('init', '-q', '-b', 'main')

    def tearDown(self):
        self.tmp.cleanup()

    def changes(self):
        info, entries = at.parse_status_v2(self.git('status', '--porcelain=v2', '-z', '--branch',
                                                     '--untracked-files=all'))
        num = {} if info['oid'] == '(initial)' else at.parse_numstat_z(
            self.git(*at.DIFF, 'HEAD', '--numstat', '-z', '--'))
        return info, {r['path']: r for r in at.merge_changes(entries, num)}

    def test_unborn_branch(self):
        self.write('a.txt', b'x\n')
        self.git('add', 'a.txt')
        info, rows = self.changes()
        self.assertEqual((info['oid'], info['head']), ('(initial)', 'main'))
        self.assertEqual(rows[b'a.txt']['code'], 'A')

    def test_every_kind_of_change(self):
        self.write('keep.txt', b'1\n2\n3\n')
        self.write('gone.txt', b'bye\n')
        self.write('old name.txt', b''.join(b'line %d\n' % i for i in range(20)))
        self.write('img.bin', b'\0\1\2')
        self.write('sub/deep.c', b'int x;\n')
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'base')
        self.write('keep.txt', b'1\nTWO\n3\n4\n')                        # modified: +2 -1
        os.remove(os.path.join(self.d, 'gone.txt'))                     # deleted
        self.git('mv', 'old name.txt', 'new name.txt')                  # renamed, path with a space
        self.write('img.bin', b'\0\1\2\3')                              # binary
        self.write('staged.txt', b'new\n')
        self.git('add', 'staged.txt')                                   # added
        self.write('staged-then-edited.txt', b'v1\n')
        self.git('add', 'staged-then-edited.txt')
        self.write('staged-then-edited.txt', b'v2\n')                  # AM: still new against HEAD
        self.write(b'odd [1]\nname.txt', b'?\n')                       # untracked, glob chars + newline
        self.write('fresh/dir/x.txt', b'u\n')                           # untracked inside a new folder
        info, rows = self.changes()
        self.assertEqual(info['head'], 'main')
        got = {p: (r['code'], r['add'], r['dele'], r['binary']) for p, r in rows.items()}
        self.assertEqual(got[b'keep.txt'], ('M', 2, 1, False))
        self.assertEqual(got[b'gone.txt'], ('D', 0, 1, False))
        self.assertEqual(got[b'new name.txt'][0], 'R')
        self.assertEqual(rows[b'new name.txt']['orig'], b'old name.txt')
        self.assertEqual(got[b'img.bin'], ('M', None, None, True))
        self.assertEqual(got[b'staged.txt'], ('A', 1, 0, False))
        self.assertEqual(got[b'staged-then-edited.txt'][0], 'A')
        self.assertEqual(got[b'odd [1]\nname.txt'][0], '?')
        self.assertEqual(got[b'fresh/dir/x.txt'][0], '?')
        self.assertEqual(at.show_path(b'odd [1]\nname.txt'), 'odd [1]\ufffdname.txt')

    def test_conflict_and_upstream(self):
        self.write('c.txt', b'base\n')
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'base')
        self.git('checkout', '-q', '-b', 'other')
        self.write('c.txt', b'other\n')
        self.git('commit', '-qam', 'other')
        self.git('checkout', '-q', 'main')
        self.write('c.txt', b'main\n')
        self.git('commit', '-qam', 'main')
        self.git('branch', '-q', '--set-upstream-to', 'other')
        self.git('merge', '-q', 'other', check=False)
        info, rows = self.changes()
        self.assertEqual(rows[b'c.txt']['code'], 'U')
        self.assertEqual((info['upstream'], info['ahead'], info['behind']), ('other', 1, 1))

    def test_diff_line_kinds(self):
        kinds = [at.diff_line_kind(x) for x in
                 ('diff --git a/x b/x', '--- a/x', '+++ b/x', '@@ -1 +1 @@', '+new', '-old', ' same', 'Binary files a and b differ')]
        self.assertEqual(kinds, ['meta', 'meta', 'meta', 'hunk', 'add', 'del', 'ctx', 'meta'])




class WorkFolderTest(unittest.TestCase):
    """The Changes panel follows where Claude works now (e.g. after /add-dir), not only the start folder."""

    def test_transcript_keeps_start_and_latest_folder(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 's.jsonl')
            lines = [{'type': 'user', 'cwd': '/start', 'message': {'role': 'user', 'content': 'hi'}},
                     {'type': 'assistant', 'cwd': '/other/repo/sub', 'message': {'role': 'assistant', 'content': []}},
                     {'type': 'user', 'cwd': '/agent/side', 'isSidechain': True, 'message': {'role': 'user', 'content': 'x'}}]
            with open(p, 'w') as f:
                f.write(''.join(json.dumps(x, separators=(',', ':')) + '\n' for x in lines))
            t = at.Transcript(p)
            t.update()
            self.assertEqual((t.cwd, t.cwd_last), ('/start', '/other/repo/sub'))

    def test_git_root(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, 'repo', '.git'))
            os.makedirs(os.path.join(d, 'repo', 'a', 'b'))
            os.makedirs(os.path.join(d, 'wt'))
            open(os.path.join(d, 'wt', '.git'), 'w').close()       # worktrees and submodules have a .git file
            self.assertEqual(at.git_root(os.path.join(d, 'repo', 'a', 'b')), os.path.join(d, 'repo'))
            self.assertEqual(at.git_root(os.path.join(d, 'wt')), os.path.join(d, 'wt'))
            self.assertIsNone(at.git_root(''))

    def test_session_repos(self):
        with tempfile.TemporaryDirectory() as d:
            d = os.path.realpath(d)
            start, other, third, plain = (os.path.join(d, x) for x in ('start', 'other', 'third', 'plain'))
            for repo in (start, other, third):
                os.makedirs(os.path.join(repo, '.git'))
            os.makedirs(os.path.join(other, 'sub'))
            os.makedirs(plain)
            sr = at.session_repos
            self.assertEqual(sr(os.path.join(other, 'sub'), start), ([start, other], other))   # Claude's repo is shown
            self.assertEqual(sr(os.path.join(other, 'deleted/build'), start), ([start, other], other))
            self.assertEqual(sr(plain, start), ([start], start))                               # cd /tmp: start's repo
            # /add-dir folders: listed in a fixed order; gone ones and non-repos skipped
            self.assertEqual(sr(plain, start, [third, other, plain, os.path.join(d, 'gone'), third]),
                             ([start, third, other], start))
            self.assertEqual(sr(None, plain, [third]), ([third], third))                       # only an added repo
            gone = [os.path.join(d, f'gone{i}') for i in range(6)]
            os.makedirs(os.path.join(d, 'rel', '.git'))
            cwd = os.getcwd()
            os.chdir(d)                  # 'rel' exists relative to here, so only the absolute-path check skips it
            try:
                self.assertEqual(sr(None, start, [*gone, 'rel', other])[0], [start, other])    # cap after filtering
            finally:
                os.chdir(cwd)
            self.assertEqual(sr(None, plain), ([], plain))                                     # no repo: panel says so
            self.assertEqual(sr(None, ''), ([], ''))

    def test_transcript_reads_added_folders(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 's.jsonl')
            env = lambda dirs: {'type': 'attachment', 'attachment': {'type': 'environment', 'snapshot': {
                'cwd': '/start', 'additionalWorkingDirectories': dirs}}}
            with open(p, 'w') as f:
                for x in (env(['/a', '/b']), env(['/b']), {'type': 'attachment', 'attachment': {'type': 'environment'}}):
                    f.write(json.dumps(x, separators=(',', ':')) + '\n')
            t = at.Transcript(p)
            t.update()
            self.assertEqual(t.dirs, [])                          # the latest snapshot wins, even an empty one
            with open(p, 'a') as f:
                f.write(json.dumps(env(['/c', 3]), separators=(',', ':')) + '\n')
            t.update()
            self.assertEqual(t.dirs, ['/c'])


class WindowHelpersTest(unittest.TestCase):
    def test_zoom_steps_clamp_and_reset(self):
        s = 1.0
        for _ in range(3):
            s = at.zoom_scale(s, 1)
        self.assertEqual(s, 1.33)
        for _ in range(3):
            s = at.zoom_scale(s, -1)
        self.assertEqual(s, 1.0)                      # in and back out lands on 100% (no drift)
        for _ in range(30):
            s = at.zoom_scale(s, 1)
        self.assertEqual(s, at.FONT_MAX)
        self.assertEqual(at.zoom_scale(0.5, -1), at.FONT_MIN)
        self.assertEqual(at.zoom_scale(2.4, 0), 1.0)

    def test_cycle_wraps_and_starts_at_an_end(self):
        tabs = ['a', 'b', 'c']
        self.assertEqual(at.cycle(tabs, 'a', 1), 'b')
        self.assertEqual(at.cycle(tabs, 'c', 1), 'a')
        self.assertEqual(at.cycle(tabs, 'a', -1), 'c')
        self.assertEqual(at.cycle(tabs, None, 1), 'a')    # nothing focused / focused one isn't waiting
        self.assertEqual(at.cycle(tabs, 'x', -1), 'c')
        self.assertIsNone(at.cycle([], 'a', 1))
        self.assertEqual(at.cycle(['a'], 'a', 1), 'a')

    def test_next_waiting_starts_after_focused_and_skips_other_terminals(self):
        live = [{'tmux': 'A', 'status': 'waiting'}, {'tmux': 'B', 'status': 'idle'}, {'tmux': 'C', 'status': 'idle'},
                {'tmux': None, 'status': 'waiting'}, {'tmux': 'D', 'status': 'waiting'}]
        opened = []
        ws = types.SimpleNamespace(snap={'live': live}, focused='C', open_row=lambda r: opened.append(r['tmux']))
        for focused in ('C', 'D', 'A', None):
            ws.focused = focused
            at.Workspace.next_waiting(ws)
        self.assertEqual(opened, ['D', 'A', 'D', 'A'])
        ws.snap = {'live': [{'tmux': None, 'status': 'waiting'}]}
        at.Workspace.next_waiting(ws)
        self.assertEqual(len(opened), 4)              # waiting only in another terminal: nothing to jump to

    def test_mouse_leaves_drags_to_tmux(self):
        P, S = at.Gdk.EventType.BUTTON_PRESS, at.Gdk.ModifierType.SHIFT_MASK
        t = at.Term.__new__(at.Term)
        t.maybe_mode = False
        unselected = []
        v = types.SimpleNamespace(unselect_all=lambda: unselected.append(1))

        def press(button, state=0):
            e = types.SimpleNamespace(type=P, button=button, state=state)
            t._on_mouse(v, e)
            return e.state
        self.assertEqual((press(1), unselected, t.maybe_mode), (0, [1], True))   # tmux selects; old VTE one dropped
        t.maybe_mode = False
        self.assertEqual((press(1, S), unselected, t.maybe_mode), (S, [1], False))  # Shift+drag: VTE's own
        self.assertEqual(press(2), S)                                            # middle click: VTE pastes PRIMARY
        self.assertEqual(press(3), 0)

    @unittest.skipUnless(at.Gdk.Display.get_default(), 'needs a display')
    def test_middle_click_on_tab_or_close_asks_to_close(self):
        G = at.Gdk
        closes = []
        t = at.Term.__new__(at.Term)
        t.name, t.ws = 'at-1', types.SimpleNamespace(ask_close=closes.append, show_session=lambda n: None)
        _label, btn, box = t._title()
        close = box.get_children()[1]
        css = at.Gtk.CssProvider()
        css.load_from_data(b'button { margin: 4px; }')         # like the app's CSS margin around the × ring
        close.get_style_context().add_provider(css, at.Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        win = at.Gtk.OffscreenWindow()
        win.add(box)
        win.show_all()
        while at.Gtk.events_pending():
            at.Gtk.main_iteration()

        def release(w, button, x, y):
            e = G.Event.new(G.EventType.BUTTON_RELEASE)
            e.button.button, e.button.x, e.button.y, e.button.window = button, x, y, w.get_event_window()
            return w.emit('button-release-event', e)
        cw = close.get_event_window().get_width()
        self.assertTrue(release(btn, 2, 5, 5))
        self.assertTrue(release(close, 2, cw - 1, 5))
        self.assertEqual(closes, [t, t])
        for w, button, x in ((btn, 1, 5), (btn, 3, 5), (btn, 2, -1), (close, 2, cw), (close, 2, cw + 3)):
            self.assertFalse(release(w, button, x, 5), (button, x))     # other buttons, or released off it
        self.assertEqual(closes, [t, t])
        win.destroy()

    def test_copy_mode_actions(self):
        G, C, S = at.Gdk, at.Gdk.ModifierType.CONTROL_MASK, at.Gdk.ModifierType.SHIFT_MASK
        A = at.copy_mode_action
        self.assertEqual(A(False, False, C | S, G.KEY_c), 'pass')
        for mods, key in ((C | S, G.KEY_c), (C, G.KEY_c), (0, G.KEY_Return)):
            self.assertEqual(A(True, True, mods, key), 'copy', (mods, key))
        for mods, key in ((0, G.KEY_Down), (0, G.KEY_Up), (0, G.KEY_Page_Up), (0, G.KEY_End), (0, G.KEY_Escape)):
            self.assertEqual(A(True, True, mods, key), 'tmux', (mods, key))
        for mods, key in ((0, G.KEY_a), (C | S, G.KEY_v), (S, G.KEY_Return), (C, G.KEY_Down), (S, G.KEY_Up)):
            self.assertEqual(A(True, True, mods, key), 'cancel', (mods, key))
        # scrolled with nothing selected: PgUp/PgDn/Esc stay in tmux, everything else goes to the agent
        self.assertEqual([A(True, False, 0, k) for k in (G.KEY_Page_Down, G.KEY_Escape, G.KEY_Up, G.KEY_Return)],
                         ['tmux', 'tmux', 'cancel', 'cancel'])
        self.assertEqual(A(True, False, C, G.KEY_c), 'cancel')                 # Ctrl+C interrupts as usual
        self.assertEqual(A(True, False, C | S, G.KEY_c), 'vte')                # Shift+drag copy, stay scrolled

    def test_copy_key_takes_the_tmux_selection(self):
        G, C, S = at.Gdk, at.Gdk.ModifierType.CONTROL_MASK, at.Gdk.ModifierType.SHIFT_MASK
        calls, clip = [], []
        state = {'display': '1 1', 'buffers': ['buffer0'], 'adds': True}

        def fake_tmux(*args):
            calls.append(args[args.index('-X') + 1] if args[0] == 'send' else args[0])
            if args[0] == 'display':
                return state['display']
            if args[0] == 'list-buffers':
                return '\n'.join(state['buffers'])
            if args[0] == 'send' and 'copy-selection-and-cancel' in args:
                state['buffers'].insert(0, f'buffer{len(state["buffers"]) + 9}')  # another client copies meanwhile
                if state['adds']:
                    state['buffers'].insert(0, args[-1] + '0')
            if args[0] == 'show-buffer':
                return 'line 1\nline 2\n' if args[-1] == at.COPY_PREFIX + '0' else 'OLD or FOREIGN'
            if args[0] == 'delete-buffer':
                state['buffers'].remove(args[-1])
            return ''
        t = at.Term.__new__(at.Term)
        t.name, t.maybe_mode = 'at-1', True
        v = types.SimpleNamespace(get_has_selection=lambda: True, copy_clipboard_format=lambda f: clip.append('vte'))

        def key(keyval, state_, modifier=False):
            return t._on_key(v, types.SimpleNamespace(keyval=keyval, state=state_, is_modifier=modifier))
        with unittest.mock.patch.object(at, 'tmux', fake_tmux), \
                unittest.mock.patch.object(at, 'set_clipboard', clip.append):
            key(G.KEY_Control_L, C, True)                                      # Ctrl alone: no query, no cancel
            key(G.KEY_Shift_L, C | S, True)
            self.assertEqual((calls, t.maybe_mode), ([], True))
            self.assertTrue(key(G.KEY_C, C | S))
            self.assertEqual((clip, state['buffers'], t.maybe_mode),
                             (['line 1\nline 2\n'], ['buffer10', 'buffer0'], False))   # foreign copy left alone
            clip.clear()
            t.maybe_mode, state['adds'] = True, False                          # empty selection: tmux adds no buffer
            self.assertTrue(key(G.KEY_C, C | S))
            self.assertEqual(clip, [])                                         # never an older or foreign copy
            self.assertEqual(len(state['buffers']), 3)                         # nothing deleted
            t.maybe_mode, state['adds'] = True, True
            with unittest.mock.patch.object(at, 'tmux', lambda *a: None if a[0] == 'list-buffers' else fake_tmux(*a)):
                self.assertTrue(key(G.KEY_C, C | S))                           # tmux can't list buffers: copy nothing
            self.assertEqual(clip, [])
            state['buffers'] = ['buffer0']
            self.assertTrue(key(G.KEY_C, C | S))                               # not in copy mode: VTE's selection
            self.assertEqual(clip, ['vte'])
            t.maybe_mode, state['display'] = True, '1 '                        # scrolled, nothing selected
            calls.clear(), clip.clear()
            self.assertTrue(key(G.KEY_C, C | S))                               # VTE copy, stays scrolled
            self.assertEqual((calls, clip), (['display'], ['vte']))
            t.maybe_mode = True
            calls.clear()
            self.assertFalse(key(G.KEY_a, 0))                                  # cancels copy mode, 'a' goes on
            self.assertEqual((calls, t.maybe_mode), (['display', 'cancel'], False))


class FilterChangesTest(unittest.TestCase):
    def test_filter_by_shown_path(self):
        rows = [{'path': p} for p in (b'src/gnss/Parser.c', b'tests/test_parser.py', b'README.md', b'docs/\xff.md')]
        names = [at.show_path(r['path']).lower() for r in rows]
        paths = lambda q: [r['path'] for r in at.filter_changes(rows, names, q)]
        self.assertEqual(paths(''), [r['path'] for r in rows])
        self.assertEqual(paths('parser'), [b'src/gnss/Parser.c', b'tests/test_parser.py'])     # any case
        self.assertEqual(paths('gnss/'), [b'src/gnss/Parser.c'])                             # folder part
        self.assertEqual(paths('\ufffd'), [b'docs/\xff.md'])                                 # as shown
        self.assertEqual(paths('nothing'), [])


class PopupTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        live = [{'key': 'claude:1', 'sid': 's1'}, {'key': 'claude:2', 'sid': 's2'}]
        self.app = types.SimpleNamespace(snap={'live': live, 'ended': [{'key': 'claude:old', 'sid': 'old'}]},
                                         win=types.SimpleNamespace(get_visible=lambda: True),
                                         show_row=lambda r: self.calls.append(r['key']),
                                         show_dashboard=lambda: self.calls.append('window'))

    def test_popup_finds_live_session_and_never_resumes(self):
        for target in (('claude:1', 's1'), ('claude:gone', 's2'), ('claude:gone', 'old'), None):
            at.App.show_popup(self.app, target, None)
        self.assertEqual(self.calls, ['claude:1', 'claude:2', 'window', 'window'])

    def test_hidden_window_is_presented_again_only_with_a_token(self):
        idles, tokens, presented, at_show, shown = [], [], [], [], [False]
        self.app.win = types.SimpleNamespace(get_visible=lambda: shown[0], present=lambda: presented.append(1))
        self.app.show_row = lambda r: (at_show.append(list(tokens)), shown.__setitem__(0, True))
        with unittest.mock.patch.object(at.GLib, 'idle_add', idles.append), \
                unittest.mock.patch.object(at, 'set_activation_token', tokens.append):
            at.App.show_popup(self.app, ('claude:1', 's1'), None)
            self.assertEqual((idles, tokens), ([], []))        # no token: nothing more to do
            shown[0] = False
            at.App.show_popup(self.app, ('claude:1', 's1'), 'tok')     # hidden: presented again from idle
            at.App.show_popup(self.app, ('claude:1', 's1'), 'tok2')    # already visible: no second present
        self.assertEqual((len(idles), tokens), (1, ['tok', 'tok2']))
        self.assertEqual(at_show[1], ['tok'])                # token set before the window is shown
        self.assertFalse(idles[0]())                         # one-shot idle, and it presents the window
        self.assertEqual(presented, [1])

    def test_notifier_tracks_ids_and_tokens(self):
        got = []
        n = at.Notifier.__new__(at.Notifier)
        n.on_action, n.ids, n.target, n.token = (lambda tg, tok: got.append((tg, tok))), {}, {}, None

        def sent(nid):
            n._sent(types.SimpleNamespace(call_finish=lambda _r: (nid,)), None, ('sA', ('claude:a', 'sA')))

        def sig(name, nid, arg):
            n._signal(None, None, name, at.GLib.Variant('(us)', (nid, arg)))
        sent(7)
        sent(9)                                       # old popup closed: new id, the old one is forgotten
        self.assertEqual((n.ids, n.target), ({'sA': 9}, {9: ('claude:a', 'sA')}))
        sig('ActivationToken', 9, 'tok')
        sig('ActionInvoked', 9, 'dash')
        sig('ActionInvoked', 7, 'dash')               # forgotten id (or another app's popup): ignored
        sig('ActivationToken', 5, 'other')
        sig('ActionInvoked', 9, 'default')            # token for another popup: not used
        self.assertEqual(got, [(('claude:a', 'sA'), 'tok'), (('claude:a', 'sA'), None)])


class PaletteTest(unittest.TestCase):
    def test_only_the_question_greys_change(self):
        hexes = ['#%02X%02X%02X' % tuple(round(x * 255) for x in (c.red, c.green, c.blue))
                 for c in at.term_palette('#123456')]
        self.assertEqual(len(hexes), 256)
        # Values measured from VTE's own default palette.
        for i, want in {0: '#000000', 1: '#C00000', 7: '#C0C0C0', 8: '#3F3F3F', 9: '#FF3F3F', 15: '#FFFFFF',
                        100: '#878700', 232: '#080808', 235: '#262626', 238: '#444444', 240: '#585858',
                        255: '#EEEEEE'}.items():
            self.assertEqual(hexes[i], want, i)
        self.assertEqual((hexes[236], hexes[237]), ('#123456', '#123456'))


class SettingsTest(unittest.TestCase):
    D = at.SETTINGS_DEFAULT

    def test_defaults_for_missing_or_broken_prefs(self):
        for raw in ({}, None, [], 'x', {k: None for k in self.D}):
            self.assertEqual(at.load_settings(raw), self.D)

    def test_good_values_are_kept(self):
        raw = {'sound': False, 'ctx_warn': 60, 'ctx_full': 90, 'term_font': 'DejaVu Sans Mono 13',
               'question_bg': '#2f5597'}
        self.assertEqual(at.load_settings(raw), raw)

    def test_each_bad_value_falls_back_alone(self):
        good = {'sound': False, 'ctx_warn': 60, 'ctx_full': 90, 'term_font': 'Mono 12', 'question_bg': '#112233'}
        bad = {'sound': 'no', 'ctx_warn': True, 'ctx_full': 99.0, 'term_font': 'Monospace',
               'question_bg': 'rgb(1,2,3)'}
        for key, value in bad.items():
            got = at.load_settings({**good, key: value})
            self.assertEqual(got[key], self.D[key], key)
            self.assertEqual({k: v for k, v in got.items() if k != key}, {k: v for k, v in good.items() if k != key})

    def test_levels_stay_in_range_and_ordered(self):
        L = at.load_settings
        self.assertEqual((L({'ctx_warn': 49})['ctx_warn'], L({'ctx_warn': 99})['ctx_warn']), (80, 80))
        self.assertEqual((L({'ctx_full': 50})['ctx_full'], L({'ctx_full': 100})['ctx_full']), (95, 95))
        for warn, full in ((98, 99), (50, 51), (95, 99)):           # every pair the Preferences spins allow
            got = L({'ctx_warn': warn, 'ctx_full': full})
            self.assertEqual((got['ctx_warn'], got['ctx_full']), (warn, full))
        self.assertEqual(L({'ctx_warn': 99, 'ctx_full': 99})['ctx_warn'], 80)
        self.assertEqual(L({'term_font': 'Monospace 900'})['term_font'], 'Monospace 11')
        self.assertEqual(L({'term_font': 'Monospace 72'})['term_font'], 'Monospace 72')
        for warn, full in ((90, 90), (90, 85), (60, 51)):
            got = L({'ctx_warn': warn, 'ctx_full': full})
            self.assertEqual((got['ctx_warn'], got['ctx_full']), (80, 95), (warn, full))

    def test_context_levels_follow_settings(self):
        popups = []
        app = types.SimpleNamespace(_ctx_level={}, _notify_ctx=lambda r, level, used: popups.append((r['sid'], level)),
                                    anim=types.SimpleNamespace(play=lambda _a: None))

        def poll(used):
            r = {'agent': 'claude', 'sid': 's', 'ctx': used, 'window': 100, 'last': time.time(), 'name': 'n'}
            at.App._check_context(app, [r], False)
        with unittest.mock.patch.dict(at.SETTINGS, ctx_warn=60, ctx_full=70), \
                unittest.mock.patch.object(at, '_save_pref', lambda *a: None):
            for used in (55, 61, 65, 71, 51, 50, 62, 49, 62):
                poll(used)
        # 61 warns, 71 says full; 51 and 50 are not below 50, so 62 stays quiet; 49 re-arms, so 62 warns again
        self.assertEqual(popups, [('s', 1), ('s', 2), ('s', 1)])
        popups.clear()
        app._ctx_level = {}
        with unittest.mock.patch.dict(at.SETTINGS, ctx_warn=80, ctx_full=95), \
                unittest.mock.patch.object(at, '_save_pref', lambda *a: None):
            for used in (81, 70, 81):
                poll(used)
        self.assertEqual(popups, [('s', 1)])       # 70 is not below 80 - 10 (0.8 - 0.1 = 0.7000000000000001 in floats)

    def test_font_size_is_clamped(self):
        btn = types.SimpleNamespace(font=None, get_font=lambda: btn.font, set_font=lambda f: setattr(btn, 'font', f))
        prefs = types.SimpleNamespace(_set=lambda k, v, style=False: saved.append(v))
        for given, want in (('Monospace 14', 'Monospace 14'), ('Monospace 900', 'Monospace 72'),
                            ('Monospace 0', 'Monospace 11')):
            saved, btn.font = [], given
            at.Prefs._on_font(prefs, btn)
            self.assertEqual((saved, btn.font), ([want], want), given)

    def test_version_flag_needs_no_display(self):
        env = {k: v for k, v in os.environ.items() if k not in ('DISPLAY', 'WAYLAND_DISPLAY')}
        p = subprocess.run([sys.executable, '-B', os.path.join(HERE, '..', 'agent_tray.py'), '--version'],
                           env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual((p.returncode, p.stdout.strip()), (0, 'agent-tray ' + at.__version__))

    def test_save_pref_recovers_from_a_non_dict_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'prefs.json')
            with open(path, 'w') as f:
                f.write('[1, 2]')
            with unittest.mock.patch.object(at, 'PREFS', path):
                at._save_pref('sound', False)
                self.assertEqual(at._load_pref('sound', True), False)


if __name__ == '__main__':
    unittest.main()
