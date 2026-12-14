"""AI connect / disconnect / reconnect (CEO 2026-12-08, preparing the public GitHub release)."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import accounts  # noqa: E402
import dashboard  # noqa: E402
import explorer  # noqa: E402


def which_all(name):
    return f'/usr/bin/{name}'


class ConnectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        p = mock.patch.object(accounts, 'executable', side_effect=lambda m, which=None: f'/usr/bin/{accounts.MEMBERS[m]["cli"]}')
        p.start()
        self.addCleanup(p.stop)

    def test_terminal_per_os(self):
        self.assertEqual(accounts.terminal_command(['c', 'auth', 'login'], 'win32')[:6],
                         ['cmd', '/c', 'start', 'AI Commander', 'cmd', '/k'])
        mac = accounts.terminal_command(['/a b/c', 'login'], 'darwin')
        self.assertEqual(mac[0], 'osascript')
        self.assertIn("'/a b/c' login", mac[2])
        with mock.patch.dict('os.environ', {'DISPLAY': ':0'}):
            self.assertEqual(accounts.terminal_command(['c'], 'linux', which=lambda t: t == 'konsole'), ['konsole', '-e', 'c'])
        with mock.patch.dict('os.environ', {'DISPLAY': '', 'WAYLAND_DISPLAY': ''}):
            self.assertIsNone(accounts.terminal_command(['c'], 'linux', which=lambda t: True))
        self.assertIsNone(accounts.terminal_command(['c'], 'linux', which=lambda t: None))

    def test_connect_opens_vendor_login_without_shell(self):
        calls = []
        out = accounts.connect('claude', self.state, popen=lambda cmd, **kw: calls.append((cmd, kw)), system='win32')
        self.assertTrue(out['opened'])
        self.assertEqual(calls[0][0][-3:], ['/usr/bin/claude', 'auth', 'login'])
        self.assertNotIn('shell', calls[0][1])
        accounts.connect('gpt', self.state, popen=lambda cmd, **kw: calls.append((cmd, kw)), system='win32')
        self.assertEqual(calls[1][0][-2:], ['/usr/bin/codex', 'login'])
        self.assertEqual([h['action'] for h in explorer.history(self.state)], ['connect', 'connect'])
        manual = accounts.connect('claude', self.state, popen=lambda *a, **k: None, system='linux', which=lambda t: None)
        self.assertEqual((manual['ok'], manual['manual']), (False, '/usr/bin/claude auth login'))
        with self.assertRaises(ValueError):
            accounts.connect('nope', self.state)

    def test_not_installed(self):
        with mock.patch.object(accounts, 'executable', return_value=''):
            with self.assertRaisesRegex(ValueError, '설치'):
                accounts.connect('gpt', self.state)

    def test_disconnect_runs_logout_and_reports_failure(self):
        seen = []

        def runner(argv, **kw):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, 'ok', '')
        self.assertTrue(accounts.disconnect('gpt', self.state, runner=runner)['ok'])
        self.assertEqual(seen[-1], ['/usr/bin/codex', 'logout'])
        accounts.disconnect('claude', self.state, runner=runner)
        self.assertEqual(seen[-1], ['/usr/bin/claude', 'auth', 'logout'])
        bad = lambda argv, **kw: subprocess.CompletedProcess(argv, 1, '', 'boom')   # noqa: E731
        with self.assertRaisesRegex(ValueError, 'boom'):
            accounts.disconnect('gpt', self.state, runner=bad)

    def test_interactive_logout_and_reconnect(self):
        calls = []
        out = accounts.disconnect('gemini', self.state, popen=lambda cmd, **kw: calls.append(cmd), system='win32')
        self.assertIn('/logout', out['note'])
        self.assertEqual(calls[0][-1], '/usr/bin/agy')
        seen = []
        runner = lambda argv, **kw: seen.append(argv) or subprocess.CompletedProcess(argv, 0, '', '')   # noqa: E731
        out = accounts.reconnect('claude', self.state, runner=runner, popen=lambda cmd, **kw: calls.append(cmd), system='win32')
        self.assertEqual(seen[-1][-2:], ['auth', 'logout'])
        self.assertEqual(calls[-1][-2:], ['auth', 'login'])
        self.assertTrue(out['opened'])


class ConnectHttpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.server = dashboard.DashboardServer(('127.0.0.1', 0), dashboard.make_handler(self.state))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f'http://127.0.0.1:{self.server.server_address[1]}/api/accounts'

    def post(self, data, headers=None):
        req = urllib.request.Request(self.base, data=json.dumps(data).encode(), method='POST',
                                     headers={'Content-Type': 'application/json',
                                              'X-Conductor-Token': dashboard.TOKEN, **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_connect_local_only(self):
        with mock.patch.object(accounts, 'connect', return_value={'ok': True, 'opened': True, 'note': 'x'}) as c:
            self.assertEqual(self.post({'op': 'connect', 'member': 'claude'})[0], 200)
            c.assert_called_once()
            self.assertEqual(self.post({'op': 'connect', 'member': 'claude'}, {'X-Forwarded-For': '1.2.3.4'})[0], 403)
            self.assertEqual(c.call_count, 1)
        with mock.patch.object(accounts, 'disconnect', side_effect=ValueError('로그아웃하지 못했습니다: x')):
            self.assertEqual(self.post({'op': 'disconnect', 'member': 'gpt'})[0], 400)
