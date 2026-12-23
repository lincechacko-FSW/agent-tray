"""Claude Code hook for Agent Tray: records each session's exact status (busy / idle / waiting).
Runs on every hook event, so it imports only what it needs (~15 ms, vs ~56 ms for the whole app)."""
import json
import os
import sys
import time

HOOK_DIR = os.path.join(os.environ.get('XDG_CACHE_HOME') or os.path.join(os.path.expanduser('~'), '.cache'),
                        'agent-tray', 'claude')
HOOK_EVENTS = ('SessionStart', 'UserPromptSubmit', 'Notification', 'Stop', 'SessionEnd')
_ID_CHARS = set('0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_-')


def _claude_ancestor(pid):
    # Hooks run under a shell; walk up to the claude process that owns the session.
    for _ in range(6):
        try:
            with open(f'/proc/{pid}/stat', 'rb') as f:
                st = f.read()
        except OSError:
            return None
        lp, rp = st.find(b'('), st.rfind(b')')
        if st[lp + 1:rp] == b'claude':
            return pid
        pid = int(st[rp + 2:].split()[1])
        if pid <= 1:
            return None
    return None


def _is_permission_prompt(ev):
    kind = ev.get('notification_type') or ''
    if kind:
        return 'permission' in kind
    return 'permission' in (ev.get('message') or '').lower()


def run_hook():
    """Read one hook event from stdin and update <HOOK_DIR>/<session id>.json. Never prints."""
    try:
        ev = json.load(sys.stdin)
    except ValueError:
        return
    if not isinstance(ev, dict):
        return
    sid, name = ev.get('session_id'), ev.get('hook_event_name')
    # The id becomes a file name: letters, digits, _ and - only, so it can't point outside HOOK_DIR.
    if not isinstance(sid, str) or not sid or len(sid) > 64 or not set(sid) <= _ID_CHARS or name not in HOOK_EVENTS:
        return
    path = os.path.join(HOOK_DIR, f'{sid}.json')
    if name == 'SessionEnd':
        try:
            os.remove(path)
        except OSError:
            pass
        return
    try:
        with open(path) as f:
            rec = json.load(f)
    except (OSError, ValueError):
        rec = {}
    if not isinstance(rec, dict):
        rec = {}
    now = time.time()
    if name == 'UserPromptSubmit':
        rec.update(status='busy', turn_start=now)
    elif name == 'Stop':
        rec['status'] = 'idle'
    elif name == 'Notification':
        if not _is_permission_prompt(ev):
            return                           # "waiting for your input" reminders don't change the status
        rec['status'] = 'waiting'
    else:                                    # SessionStart
        rec.setdefault('status', 'idle')
    rec.update(session_id=sid, since=now, cwd=ev.get('cwd'), transcript=ev.get('transcript_path'),
               pid=_claude_ancestor(os.getppid()))
    os.makedirs(HOOK_DIR, exist_ok=True)
    tmp = f'{path}.{os.getpid()}.tmp'
    with open(tmp, 'w') as f:
        json.dump(rec, f)
    os.replace(tmp, path)                    # atomic, so the tray never reads half a file


if __name__ == '__main__':
    run_hook()
