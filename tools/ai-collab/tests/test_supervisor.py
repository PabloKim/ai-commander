import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import supervisor as s


class FakeProcess:
    next_pid = 100

    def __init__(self):
        FakeProcess.next_pid += 1
        self.pid = FakeProcess.next_pid
        self.returncode = None
        self.terminated = False
        self.stuck = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        if not self.stuck:
            self.returncode = -15

    def wait(self, timeout=None):
        if self.stuck:
            raise subprocess.TimeoutExpired('fake', timeout)
        return self.returncode


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.probe = Mock(return_value=False)
        self.held = Mock(return_value=False)
        self.spawn = Mock(side_effect=lambda *a, **k: FakeProcess())
        self.wd = s.Watchdog(self.root, self.root, 58831, 'https://example.ts.net',
                             spawn=self.spawn, probe=self.probe, lock_held=self.held, report=lambda m: None)

    def test_first_launch_preserves_port_and_origin(self):
        self.wd.tick()
        self.assertEqual(self.spawn.call_count, 2)
        self.assertIn('runner-loop', self.spawn.call_args_list[0].args[0])
        self.assertEqual(self.spawn.call_args_list[1].args[0][-5:],
                         ['--persistent', '--port', '58831', '--allow-tailnet-origin', 'https://example.ts.net'])

    def test_only_dead_dashboard_restarts(self):
        self.wd.tick()
        r, d = self.wd.runner, self.wd.dashboard
        d.returncode = 1
        self.wd.tick()
        self.assertIs(self.wd.runner, r)
        self.assertIsNot(self.wd.dashboard, d)
        self.assertEqual(self.spawn.call_count, 3)
        self.assertFalse(r.terminated)

    def test_only_dead_runner_supervisor_restarts(self):
        self.wd.tick()
        r, d = self.wd.runner, self.wd.dashboard
        r.returncode = 1
        self.probe.return_value = True
        self.wd.tick()
        self.assertIsNot(self.wd.runner, r)
        self.assertIs(self.wd.dashboard, d)
        self.assertEqual(self.spawn.call_count, 3)

    def test_three_failed_checks_restart_owned_web_only(self):
        self.wd.tick()
        r, d = self.wd.runner, self.wd.dashboard
        self.wd.tick(); self.wd.tick()
        self.assertFalse(d.terminated)
        self.wd.tick()
        self.assertTrue(d.terminated)
        self.assertFalse(r.terminated)
        self.assertIsNot(self.wd.dashboard, d)

    def test_transient_failure_resets_counter(self):
        self.wd.tick()
        d = self.wd.dashboard
        self.wd.tick(); self.wd.tick()
        self.probe.return_value = True
        self.wd.tick()
        self.probe.return_value = False
        self.wd.tick()
        self.assertIs(self.wd.dashboard, d)
        self.assertFalse(d.terminated)

    def test_no_duplicate_if_termination_unconfirmed(self):
        self.wd.tick()
        d = self.wd.dashboard
        d.stuck = True
        for _ in range(3):
            self.wd.tick()
        self.assertIs(self.wd.dashboard, d)
        self.assertEqual(self.spawn.call_count, 2)

    def test_reuse_existing_runner_and_dashboard(self):
        self.held.return_value = True
        self.probe.return_value = True
        self.wd.tick()
        self.assertEqual(self.spawn.call_count, 0)
        self.assertIsNone(self.wd.runner)
        self.assertIsNone(self.wd.dashboard)

    def test_legacy_runner_lock_prevents_duplicate(self):
        self.held.side_effect = lambda p: p.name == 'runner.lock'
        self.wd.tick()
        self.assertIsNone(self.wd.runner)
        self.assertEqual(self.spawn.call_count, 1)

    def test_failed_launch_retries(self):
        self.spawn.side_effect = OSError('test')
        self.wd.tick()
        self.assertIsNone(self.wd.runner)
        self.assertIsNone(self.wd.dashboard)
        self.spawn.side_effect = lambda *a, **k: FakeProcess()
        self.wd.tick()
        self.assertIsNotNone(self.wd.runner)
        self.assertIsNotNone(self.wd.dashboard)

    def test_local_probe_never_uses_external_url(self):
        path = self.root / 'dashboard.json'
        for url in ['https://example.com:123', 'http://127.0.0.1:123/x', 'http://u:p@127.0.0.1:123',
                    'http://127.0.0.1:123?x=1', 'http://127.0.0.1:abc']:
            path.write_text(json.dumps({'url': url}), 'utf-8')
            self.assertEqual(s.local_url(self.root, 0), '')
        path.write_text(json.dumps({'url': 'http://127.0.0.1:123'}), 'utf-8')
        self.assertEqual(s.local_url(self.root, 0), 'http://127.0.0.1:123')
        self.assertEqual(s.local_url(self.root, 58831), 'http://127.0.0.1:58831')

    def test_real_cross_process_lock(self):
        path = self.root / 'test.lock'
        code = 'import sys; from pathlib import Path; import supervisor as s; print(s.held(Path(sys.argv[1])))'
        args = [sys.executable, '-c', code, str(path)]
        with s.lock(path):
            result = subprocess.check_output(args, cwd=Path(s.__file__).parent, text=True, timeout=10)
            self.assertEqual(result.strip(), 'True')
        result = subprocess.check_output(args, cwd=Path(s.__file__).parent, text=True, timeout=10)
        self.assertEqual(result.strip(), 'False')

    def test_real_local_http_probe(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200); self.end_headers()
                self.wfile.write(json.dumps({'app': self.server.app}).encode())
            def log_message(self, *args): pass
        with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            server.app = s.APP_ID
            th = threading.Thread(target=server.serve_forever, daemon=True)
            th.start()
            try:
                url = f'http://127.0.0.1:{server.server_port}'
                self.assertTrue(s.healthy(url))
                server.app = 'foreign-app'
                self.assertFalse(s.healthy(url))
            finally:
                server.shutdown(); th.join(5)

    def test_runner_update_and_failure_recovery(self):
        calls, sleeps = [], []
        results = iter([3, 1, 130])
        def run(args, **kwargs):
            calls.append(args)
            rc = next(results) if 'watch' in args else 0
            return subprocess.CompletedProcess(args, rc)
        self.assertEqual(s.runner_loop(self.root, self.root, run=run, sleep=sleeps.append), 130)
        self.assertEqual(sleeps, [60])
        self.assertEqual(sum('watch' in a for a in calls), 3)
        self.assertTrue(all('--ff-only' in a for a in calls if a[0] == 'git'))

    def test_git_failure_does_not_launch_runner(self):
        calls = []
        def run(args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 1 if args[0] == 'git' else 0)
        def sleep(n):
            self.assertEqual(n, 300)
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            s.runner_loop(self.root, self.root, run=run, sleep=sleep)
        self.assertFalse(any('watch' in a for a in calls))

    def test_task_identity_and_user_privilege(self):
        env = s.task_environment(self.root)
        self.assertEqual(env['AIC_TASK'], s.task_environment(self.root)['AIC_TASK'])
        self.assertNotEqual(env['AIC_TASK'], s.task_environment(self.root / 'other')['AIC_TASK'])
        self.assertIn('-LogonType Interactive -RunLevel Limited', s.TASK_INSTALL)
        self.assertIn('-MultipleInstances IgnoreNew', s.TASK_INSTALL)
        self.assertIn('-RepetitionInterval (New-TimeSpan -Minutes 1)', s.TASK_INSTALL)
        self.assertNotIn('SYSTEM', s.TASK_INSTALL)


if __name__ == '__main__':
    unittest.main()
