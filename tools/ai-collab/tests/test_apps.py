"""Installed apps and run permission, permission history (requirements 6절 PERM-01..06)."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import apps  # noqa: E402
import dashboard  # noqa: E402
import explorer  # noqa: E402
import mcp_server  # noqa: E402


def desktop(folder: Path, name: str, body: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text('[Desktop Entry]\n' + body, 'utf-8')


class AppsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.state = self.base / 'state'
        self.apps_dir = self.base / 'applications'
        desktop(self.apps_dir, 'editor.desktop', 'Type=Application\nName=Editor\nExec=/usr/bin/editor --new %U\n')
        desktop(self.apps_dir, 'hidden.desktop', 'Type=Application\nName=Hidden\nExec=x\nNoDisplay=true\n')
        desktop(self.apps_dir, 'link.desktop', 'Type=Link\nName=Web\nURL=http://x\n')
        self.offered = apps.discover('linux', [self.apps_dir])

    def test_discover_per_os(self):
        self.assertEqual([a['name'] for a in self.offered], ['Editor'])
        win = self.base / 'start'
        (win / 'Tools').mkdir(parents=True)
        for n in ('Notepad++.lnk', 'Uninstall Foo.lnk', 'Tools/Calc.lnk', '프로그램 제거.lnk'):
            (win / n).write_bytes(b'')
        self.assertEqual([a['name'] for a in apps.discover('win32', [win])], ['Calc', 'Notepad++'])
        mac = self.base / 'Applications'
        (mac / 'Safari.app').mkdir(parents=True)
        self.assertEqual([a['name'] for a in apps.discover('darwin', [mac])], ['Safari'])

    def test_default_deny_and_offered_only(self):
        v = apps.view(self.state, self.offered)
        self.assertEqual((v['allowed'], v['items'][0]['allowed']), (0, False))
        with self.assertRaises(explorer.Denied):
            apps.launch(self.state, self.offered[0]['id'], self.offered)
        with self.assertRaises(explorer.Denied):
            apps.grant(self.state, 'a-made-up-id', self.offered)

    def test_grant_launch_without_shell_and_revoke(self):
        app_id = self.offered[0]['id']
        apps.grant(self.state, app_id, self.offered)
        calls = []
        with mock.patch('shutil.which', return_value=None):
            out = apps.launch(self.state, app_id, self.offered, popen=lambda cmd, **kw: calls.append((cmd, kw)))
        self.assertTrue(out['ok'])
        self.assertEqual(calls[0][0], ['/usr/bin/editor', '--new'])          # list argv, %U dropped, no shell
        self.assertNotIn('shell', calls[0][1])
        apps.revoke(self.state, app_id, self.offered)
        with self.assertRaises(explorer.Denied):
            apps.launch(self.state, app_id, self.offered, popen=lambda *a, **k: None)

    def test_new_app_not_auto_allowed_and_removed_app(self):
        apps.grant(self.state, self.offered[0]['id'], self.offered)
        desktop(self.apps_dir, 'new.desktop', 'Type=Application\nName=NewApp\nExec=newapp\n')
        now = apps.discover('linux', [self.apps_dir])
        v = {a['name']: a for a in apps.view(self.state, now)['items']}
        self.assertFalse(v['NewApp']['allowed'])
        (self.apps_dir / 'editor.desktop').unlink()
        gone = apps.discover('linux', [self.apps_dir])
        v = {a['name']: a for a in apps.view(self.state, gone)['items']}
        self.assertTrue(v['Editor']['missing'])
        with self.assertRaisesRegex(explorer.Denied, '찾을 수 없습니다'):
            apps.launch(self.state, self.offered[0]['id'], gone, popen=lambda *a, **k: None)

    def test_permission_history(self):
        disk = self.base / 'disk'
        disk.mkdir()
        offered = [{'path': str(disk), 'label': 'Disk', 'kind': 'external'}]
        rid = explorer.grant(self.state, str(disk), offered)['roots'][0]['id']
        explorer.revoke(self.state, rid)
        apps.grant(self.state, self.offered[0]['id'], self.offered)
        with mock.patch('shutil.which', return_value=None):
            apps.launch(self.state, self.offered[0]['id'], self.offered, popen=lambda *a, **k: None)
        self.assertEqual([(h['kind'], h['action']) for h in explorer.history(self.state)],
                         [('storage', 'grant-read'), ('storage', 'revoke'), ('app', 'grant'), ('app', 'launch')])

    def test_ai_tools_cannot_start_apps(self):
        names = [t['name'] for t in mcp_server.Server(self.state, allow_submit=True)
                 .handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})['result']['tools']]
        self.assertFalse([n for n in names if 'app' in n or 'launch' in n or 'run' in n])


class AppsHttpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        folder = self.state / 'applications'
        desktop(folder, 'editor.desktop', 'Type=Application\nName=Editor\nExec=editor\n')
        self.offered = apps.discover('linux', [folder])
        p = mock.patch.object(apps, 'discover', return_value=self.offered)
        p.start()
        self.addCleanup(p.stop)
        self.server = dashboard.DashboardServer(('127.0.0.1', 0), dashboard.make_handler(self.state))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f'http://127.0.0.1:{self.server.server_address[1]}'

    def call(self, path, data=None, token=True):
        headers = {'Content-Type': 'application/json'}
        if token:
            headers['X-Conductor-Token'] = dashboard.TOKEN
        req = urllib.request.Request(self.base + path, headers=headers, method='GET' if data is None else 'POST',
                                     data=None if data is None else json.dumps(data).encode())
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b'{}')

    def test_token_grant_launch(self):
        self.assertEqual(self.call('/api/apps', token=False)[0], 403)
        self.assertEqual(self.call('/api/permissions', token=False)[0], 403)
        app_id = self.offered[0]['id']
        self.assertEqual(self.call('/api/apps', {'op': 'launch', 'id': app_id})[0], 400)    # not allowed yet
        self.assertEqual(self.call('/api/apps', {'op': 'grant', 'id': app_id}, token=False)[0], 403)
        self.assertEqual(self.call('/api/apps', {'op': 'grant', 'id': app_id})[1]['allowed'], 1)
        with mock.patch.object(apps.subprocess, 'Popen') as popen, mock.patch('shutil.which', return_value=None):
            self.assertEqual(self.call('/api/apps', {'op': 'launch', 'id': app_id}), (200, {'ok': True, 'name': 'Editor'}))
            self.assertEqual(popen.call_args.args[0], ['editor'])
        hist = self.call('/api/permissions')[1]['history']
        self.assertEqual([h['action'] for h in hist], ['grant', 'launch'])


if __name__ == '__main__':
    unittest.main()


class AiLaunchTests(unittest.TestCase):
    """AI 앱 실행 (2026-12-06): per-app switch, default off, file only from an allowed place."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.state = self.base / 'state'
        desktop(self.base / 'applications', 'editor.desktop',
                'Type=Application\nName=Editor\nExec=/usr/bin/editor %f\n')
        self.offered = apps.discover('linux', [self.base / 'applications'])
        self.app = self.offered[0]['id']
        self.disk = self.base / 'disk'
        self.disk.mkdir()
        (self.disk / 'a.txt').write_text('x', 'utf-8')
        (self.base / 'outside.txt').write_text('x', 'utf-8')
        p = mock.patch.object(apps, 'discover', return_value=self.offered)
        p.start()
        self.addCleanup(p.stop)
        w = mock.patch('shutil.which', return_value=None)
        w.start()
        self.addCleanup(w.stop)

    def mcp(self, server, name, args, mid=1):
        return server.handle({'jsonrpc': '2.0', 'id': mid, 'method': 'tools/call',
                              'params': {'name': name, 'arguments': args}})

    def test_switch_needs_allow_and_defaults_off(self):
        with self.assertRaises(explorer.Denied):
            apps.set_ai(self.state, self.app, True)
        apps.grant(self.state, self.app)
        self.assertFalse(apps.view(self.state)['items'][0]['ai'])
        with self.assertRaisesRegex(explorer.Denied, 'AI 실행'):
            apps.launch(self.state, self.app, by='ai', popen=lambda *a, **k: None)
        self.assertEqual(apps.ai_list(self.state), [])
        apps.set_ai(self.state, self.app, True)
        self.assertEqual(apps.ai_list(self.state), [{'id': self.app, 'name': 'Editor'}])

    def test_file_only_inside_allowed_place(self):
        apps.grant(self.state, self.app)
        apps.set_ai(self.state, self.app, True)
        rid = explorer.grant(self.state, str(self.disk),
                             [{'path': str(self.disk), 'label': 'Disk', 'kind': 'external'}])['roots'][0]['id']
        calls = []
        out = apps.launch(self.state, self.app, by='ai', root=rid, path='a.txt',
                          popen=lambda cmd, **kw: calls.append(cmd))
        self.assertEqual(out['file'], 'a.txt')
        self.assertEqual(calls[0], ['/usr/bin/editor', str((self.disk / 'a.txt').resolve())])
        for bad in ('../outside.txt', str(self.base / 'outside.txt')):
            with self.assertRaises(explorer.Denied):
                apps.launch(self.state, self.app, by='ai', root=rid, path=bad, popen=lambda *a, **k: None)
        with self.assertRaises(explorer.Denied):
            apps.launch(self.state, self.app, by='ai', root='nope', path='a.txt', popen=lambda *a, **k: None)
        self.assertEqual(explorer.history(self.state)[-1]['action'], 'ai-launch')

    def test_command_for_each_os(self):
        app = {'path': '/Applications/X.app', 'exec': 'x --open %U --flag %i'}
        self.assertEqual(apps.command_for(app, 'darwin', '/f'), ['open', '-a', '/Applications/X.app', '/f'])
        self.assertEqual(apps.command_for(app, 'linux', '/f'), ['x', '--open', '/f', '--flag'])
        self.assertEqual(apps.command_for({'exec': 'y'}, 'linux', '/f'), ['y', '/f'])
        self.assertIsNone(apps.command_for(app, 'win32', '/f'))
        got = []
        apps.grant(self.state, self.app)
        with mock.patch.object(apps, 'command_for', return_value=None):
            apps.launch(self.state, self.app, startfile=lambda *a: got.append(a))
        self.assertEqual(got, [(self.offered[0]['path'],)])

    def test_mcp_tools_only_with_flag(self):
        names = lambda s: [t['name'] for t in s.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})['result']['tools']]  # noqa: E731
        self.assertNotIn('open_app', names(mcp_server.Server(self.state)))
        server = mcp_server.Server(self.state, allow_apps=True)
        self.assertIn('open_app', names(server))
        apps.grant(self.state, self.app)
        res = self.mcp(server, 'open_app', {'app': self.app})['result']
        self.assertTrue(res['isError'])                                    # AI switch still off
        apps.set_ai(self.state, self.app, True)
        with mock.patch.object(apps.subprocess, 'Popen') as popen:
            res = self.mcp(server, 'open_app', {'app': self.app})['result']
        self.assertFalse(res.get('isError'))
        self.assertEqual(popen.call_args.args[0], ['/usr/bin/editor'])
        listed = json.loads(self.mcp(server, 'list_apps', {})['result']['content'][0]['text'])
        self.assertEqual([a['name'] for a in listed['apps']], ['Editor'])
