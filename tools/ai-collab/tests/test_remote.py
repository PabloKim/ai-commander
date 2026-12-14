"""Remote access: device approval, sessions, revocation, access log (requirements 7절 NET-01..05)."""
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
import remote  # noqa: E402

TAILNET = 'https://pc.example.ts.net'


class RemoteUnitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)

    def test_code_single_use_expiry_and_tries(self):
        code = remote.new_code()
        with self.assertRaises(ValueError):
            remote.pair(self.state, '000000' if code != '000000' else '111111', 'x')
        token = remote.pair(self.state, code, '휴대폰')
        self.assertEqual(remote.device_for(self.state, token)['name'], '휴대폰')
        with self.assertRaises(ValueError):
            remote.pair(self.state, code, 'again')                       # single use
        code = remote.new_code()
        for _ in range(remote.CODE_TRIES):
            with self.assertRaises(ValueError):
                remote.pair(self.state, 'bad', 'x')
        with self.assertRaises(ValueError):
            remote.pair(self.state, code, 'x')                           # locked after 5 tries
        code = remote.new_code()
        with mock.patch.object(remote.time, 'time', return_value=remote.time.time() + remote.CODE_TTL + 1):
            with self.assertRaises(ValueError):
                remote.pair(self.state, code, 'x')                       # expired

    def test_token_hash_only_revoke_and_expiry(self):
        token = remote.pair(self.state, remote.new_code(), 'tab')
        raw = (self.state / remote.CONFIG).read_text('utf-8')
        self.assertNotIn(token, raw)
        dev = remote.load(self.state)['devices'][0]
        cfg = remote.load(self.state)
        cfg['devices'][0]['expires'] = '2000-01-01T00:00:00+00:00'
        remote._save(self.state, cfg)
        self.assertIsNone(remote.device_for(self.state, token))          # session expired
        remote.revoke(self.state, dev['id'])
        self.assertIsNone(remote.device_for(self.state, token))
        with self.assertRaises(ValueError):
            remote.revoke(self.state, dev['id'])

    def test_log_rotates(self):
        with mock.patch.object(remote, 'LOG_MAX', 200):
            for i in range(20):
                remote.log(self.state, {'path': '/x' * 10, 'n': i})
        self.assertTrue((self.state / (remote.LOG + '.1')).exists())
        self.assertTrue(remote.recent(self.state))


class RemoteHttpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.server = dashboard.DashboardServer(('127.0.0.1', 0), dashboard.make_handler(self.state))
        self.server.tailnet_origin = TAILNET
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f'http://127.0.0.1:{self.server.server_address[1]}'

    def req(self, path, data=None, remote_=False, token=True, cookie='', origin=None):
        headers = {'Content-Type': 'application/json'}
        if token:
            headers['X-Conductor-Token'] = dashboard.TOKEN
        if remote_:                                   # as forwarded by Tailscale Serve
            headers.update({'X-Forwarded-For': '100.64.0.9', 'Tailscale-User-Login': 'me@example.com'})
            if data is not None:
                headers['Origin'] = origin or TAILNET
        if cookie:
            headers['Cookie'] = f'{remote.COOKIE}={cookie}'
        r = urllib.request.Request(self.base + path, headers=headers, method='GET' if data is None else 'POST',
                                   data=None if data is None else json.dumps(data).encode())
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                body = resp.read()
                return resp.status, body, resp.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers

    def js(self, *a, **k):
        code, body, _ = self.req(*a, **k)
        return code, json.loads(body or b'{}')

    def test_existing_remote_access_kept_when_approval_off(self):
        self.assertEqual(self.req('/', remote_=True)[0], 200)
        self.assertIn(dashboard.TOKEN.encode(), self.req('/', remote_=True)[1])
        self.assertEqual(self.js('/api/ui', {'x': 1}, remote_=True)[0], 200)      # tailnet write as before
        log = remote.recent(self.state)
        self.assertTrue(any(e.get('from') == 'remote' and e.get('login') == 'me@example.com' for e in log))

    def test_approval_flow(self):
        self.assertEqual(self.js('/api/remote', {'op': 'pairing', 'on': True}, remote_=True)[0], 403)  # PC only
        self.assertEqual(self.js('/api/remote', {'op': 'pairing', 'on': True})[1]['pairing'], True)
        code, body, _ = self.req('/', remote_=True)
        self.assertIn('기기 승인'.encode(), body)                                    # approval page, no token
        self.assertNotIn(dashboard.TOKEN.encode(), body)
        self.assertEqual(self.js('/api/conversation', remote_=True)[0], 401)
        self.assertEqual(self.js('/api/ui', {'x': 1}, remote_=True)[0], 401)
        self.assertEqual(self.req('/', remote_=False)[0], 200)                      # this PC unchanged
        pair_code = self.js('/api/remote', {'op': 'code'})[1]['code']
        self.assertEqual(self.js('/api/pair', {'code': 'nope', 'name': 'p'}, remote_=True, token=False)[0], 400)
        self.assertEqual(self.js('/api/pair', {'code': pair_code, 'name': 'p'}, remote_=True, token=False,
                                 origin='https://evil.example')[0], 403)
        code, body, headers = self.req('/api/pair', {'code': pair_code, 'name': '내 휴대폰'}, remote_=True, token=False)
        self.assertEqual(code, 200)
        cookie = headers['Set-Cookie']
        self.assertIn('HttpOnly', cookie)
        self.assertIn('Secure', cookie)
        self.assertIn('SameSite=Strict', cookie)
        dev = cookie.split(';')[0].split('=', 1)[1]
        code, body, _ = self.req('/', remote_=True, cookie=dev)
        self.assertIn(dashboard.TOKEN.encode(), body)                               # dashboard after approval
        self.assertEqual(self.js('/api/conversation', remote_=True, cookie=dev)[0], 200)
        view = self.js('/api/remote')[1]
        self.assertEqual(view['devices'][0]['name'], '내 휴대폰')
        self.assertEqual(self.js('/api/remote', remote_=True, cookie=dev)[0], 403)  # no management remotely
        self.js('/api/remote', {'op': 'revoke', 'id': view['devices'][0]['id']})
        self.assertEqual(self.js('/api/conversation', remote_=True, cookie=dev)[0], 401)   # revoked
        events = [e.get('event') or e.get('result') for e in remote.recent(self.state)]
        for word in ('pairing-on', 'device-paired', 'device-revoked', 'denied'):
            self.assertIn(word, events)

    def test_pair_refused_when_approval_off_or_local(self):
        code = remote.new_code()
        self.assertEqual(self.js('/api/pair', {'code': code, 'name': 'x'}, remote_=True, token=False)[0], 403)
        remote.set_pairing(self.state, True)
        self.assertEqual(self.js('/api/pair', {'code': code, 'name': 'x'}, token=False)[0], 403)


class ReconnectTests(unittest.TestCase):
    def test_page_state_survives_server_restart(self):
        """NET-05: progress comes from the state folder, so a new server shows the same state."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / 'status.json').write_text(json.dumps({'updated': 't', 'runner': {'state': 'working'}}), 'utf-8')
            for _ in range(2):
                srv = dashboard.DashboardServer(('127.0.0.1', 0), dashboard.make_handler(state))
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                try:
                    with urllib.request.urlopen(f'http://127.0.0.1:{srv.server_address[1]}/api/status', timeout=5) as r:
                        self.assertEqual(json.loads(r.read())['runner']['state'], 'working')
                finally:
                    srv.shutdown()
                    srv.server_close()


if __name__ == '__main__':
    unittest.main()
