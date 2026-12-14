"""External AI gateway: MCP over HTTP behind a secret, off by default (대표 결정 2026-12-06)."""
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
import dashboard  # noqa: E402
import gateway  # noqa: E402
import remote  # noqa: E402

LIST = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}


class GatewayHttpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        gateway._CALLS.clear()
        self.server = dashboard.DashboardServer(('127.0.0.1', 0), dashboard.make_handler(self.state))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f'http://127.0.0.1:{self.server.server_address[1]}'

    def req(self, path, data=None, headers=None, raw=None, method=None):
        h = {'Content-Type': 'application/json', **(headers or {})}
        body = raw if raw is not None else (None if data is None else json.dumps(data).encode())
        r = urllib.request.Request(self.base + path, data=body, headers=h,
                                   method=method or ('GET' if body is None else 'POST'))
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                text = resp.read()
                return resp.status, (json.loads(text) if text else None)
        except urllib.error.HTTPError as e:
            text = e.read()
            try:
                return e.code, json.loads(text)
            except ValueError:
                return e.code, text

    def admin(self, data):
        return self.req('/api/gateway', data, {'X-Conductor-Token': dashboard.TOKEN})

    def tools(self, path, headers=None):
        code, body = self.req(path, LIST, headers)
        self.assertEqual(code, 200, body)
        return [t['name'] for t in body['result']['tools']]

    def test_off_by_default_and_admin_local_only(self):
        self.assertEqual(self.req('/mcp/anything', LIST)[0], 404)
        self.assertEqual(self.req('/mcp', LIST)[0], 404)
        self.assertEqual(self.req('/api/gateway')[0], 403)                          # no token
        self.assertEqual(self.req('/api/gateway', {'op': 'enable'})[0], 403)
        self.assertFalse(self.req('/api/gateway', headers={'X-Conductor-Token': dashboard.TOKEN})[1]['enabled'])
        code, _ = self.req('/api/gateway', {'op': 'enable'},
                           {'X-Conductor-Token': dashboard.TOKEN, 'X-Forwarded-For': '1.2.3.4'})
        self.assertEqual(code, 403)                                                  # never from a remote device
        self.assertFalse(gateway.load(self.state).get('enabled'))

    def test_secret_path_and_bearer(self):
        on = self.admin({'op': 'enable'})[1]
        token = on['token']
        self.assertEqual(on['path'], '/mcp/' + token)
        self.assertNotIn(token, (self.state / gateway.CONFIG).read_text('utf-8'))    # hash only
        self.assertNotIn('token', self.admin({'op': 'options'})[1])                 # shown once
        self.assertEqual(self.req('/mcp/wrong', LIST)[0], 401)
        self.assertEqual(self.req('/mcp', LIST)[0], 401)
        self.assertEqual(self.req('/mcp', LIST, {'Authorization': 'Bearer wrong'})[0], 401)
        names = self.tools('/mcp/' + token)
        self.assertEqual(names, ['commander_status', 'recent_requests', 'storage_places', 'list_folder',
                                 'read_text_file', 'local_projects'])               # read-only by default
        self.assertEqual(self.tools('/mcp', {'Authorization': 'Bearer ' + token}), names)
        self.assertEqual(self.req('/mcp/' + token, method='GET')[0], 405)
        log = (self.state / remote.LOG).read_text('utf-8')
        self.assertNotIn(token, log)
        self.assertIn('tools/list', log)

    def test_options_and_disable(self):
        token = self.admin({'op': 'enable'})[1]['token']
        self.admin({'op': 'options', 'allow_submit': True})
        names = self.tools('/mcp/' + token)
        self.assertIn('submit_task', names)
        self.assertNotIn('open_app', names)
        self.admin({'op': 'options', 'allow_apps': True, 'allow_submit': False})
        names = self.tools('/mcp/' + token)
        self.assertIn('open_app', names)
        self.assertNotIn('submit_task', names)
        self.admin({'op': 'disable'})
        self.assertEqual(self.req('/mcp/' + token, LIST)[0], 404)
        token2 = self.admin({'op': 'enable'})[1]['token']
        self.assertNotEqual(token, token2)
        self.assertEqual(self.req('/mcp/' + token, LIST)[0], 401)                  # old secret is dead
        actions = [h['action'] for h in __import__('explorer').history(self.state) if h['kind'] == 'gateway']
        self.assertEqual(actions, ['enable', 'options', 'options', 'disable', 'enable'])

    def test_notification_origin_size_rate(self):
        token = self.admin({'op': 'enable'})[1]['token']
        p = '/mcp/' + token
        self.assertEqual(self.req(p, {'jsonrpc': '2.0', 'method': 'notifications/initialized'}), (202, None))
        self.assertEqual(self.req(p, raw=b'{bad')[0], 400)
        self.assertEqual(self.req(p, raw=b'[1]')[0], 400)
        self.assertEqual(self.req(p, LIST, {'Origin': 'https://evil.example'})[0], 403)
        gateway.set_options(self.state, origins=['https://claude.ai', 'http://plain.example'])
        self.assertEqual(gateway.view(self.state)['origins'], ['https://claude.ai'])
        self.assertEqual(self.req(p, LIST, {'Origin': 'https://claude.ai'})[0], 200)
        self.assertEqual(self.req(p, raw=b'x' * (gateway.MAX_BODY + 1))[0], 413)
        with mock.patch.object(gateway, 'RATE', 3):
            gateway._CALLS.clear()
            codes = [self.req(p, LIST)[0] for _ in range(4)]
        self.assertEqual(codes, [200, 200, 200, 429])

    def test_works_with_device_pairing_on(self):
        remote.set_pairing(self.state, True)
        token = self.admin({'op': 'enable'})[1]['token']
        h = {'X-Forwarded-For': '9.9.9.9', 'Host': 'pc.example.ts.net'}
        self.assertEqual(self.req('/api/submit', {'text': 'x'}, h)[0], 401)          # pairing still guards the rest
        self.assertIn('commander_status', self.tools('/mcp/' + token, h))
        self.assertEqual(self.req('/mcp/wrong', LIST, h)[0], 401)


class GatewayUnitTests(unittest.TestCase):
    def test_describe_never_includes_arguments(self):
        body = json.dumps({'method': 'tools/call', 'params': {'name': 'read_text_file',
                                                                'arguments': {'path': 'secret.txt'}}}).encode()
        self.assertEqual(gateway.describe(body), 'tools/call:read_text_file')
        self.assertEqual(gateway.describe(b'nope'), '?')

    def test_rate_window(self):
        gateway._CALLS.clear()
        with mock.patch.object(gateway, 'RATE', 2):
            self.assertTrue(gateway.rate_ok(0))
            self.assertTrue(gateway.rate_ok(1))
            self.assertFalse(gateway.rate_ok(2))
            self.assertTrue(gateway.rate_ok(62))
