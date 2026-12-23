"""Unit tests for agent_tray's pure helpers. Run: python3 -m unittest discover -s tests"""
import importlib.util
import os
import tempfile
import time
import unittest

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


class TmuxMatchTest(unittest.TestCase):
    PANES = at.tmux_parse('at-1\t100\t0\tclaude\t\t/w\nat-2\t200\t1\tclaude\t%s\t/w\nat-3\t300\t0\tcodex\t\t/x\nbad line\n' % U)

    def test_parse(self):
        self.assertEqual(sorted(self.PANES), ['at-1', 'at-2', 'at-3'])
        self.assertEqual(self.PANES['at-2'], {'pid': 200, 'dead': True, 'agent': 'claude', 'sid': U, 'cwd': '/w'})
        self.assertIsNone(self.PANES['at-1']['sid'])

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
        self.saved = at.TMUX_SOCK, at.TMUX_CONF, at.TMUX_UNIT
        self.dir = tempfile.mkdtemp()
        at.TMUX_SOCK, at.TMUX_UNIT = f'agent-tray-test-{os.getpid()}', f'agent-tray-tmux-test-{os.getpid()}'
        at.TMUX_CONF = os.path.join(self.dir, 'tmux.conf')

    def tearDown(self):
        at.tmux('kill-server')
        os.system(f'systemctl --user stop {at.TMUX_UNIT} 2>/dev/null')
        try:
            os.remove(at.tmux_socket())
        except OSError:
            pass
        at.TMUX_SOCK, at.TMUX_CONF, at.TMUX_UNIT = self.saved

    def wait(self, cond):
        for _ in range(50):
            panes = at.tmux_panes()
            if cond(panes):
                return panes
            time.sleep(0.1)
        self.fail(f'timed out; panes: {at.tmux_panes()}')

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


if __name__ == '__main__':
    unittest.main()
