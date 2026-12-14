"""GitHub/Google sign-in for people using AI Commander (대표 요청 2026-12-08)."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlparse
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import dashboard  # noqa: E402
import signin  # noqa: E402


def fake_http(user):
    calls = []

    def http(method, url, data=None, headers=None):
        calls.append((method, url, data, headers))
        if method == 'POST':
            return {'access_token': 'at-1'} if data.get('code') == 'good' else {'error': 'bad_verification_code'}
        return user
    return http, calls


GH = {'github': {'client_id': 'gh-id', 'client_secret': 'gh-secret'}}
GO = {'google': {'client_id': 'go-id', 'client_secret': 'go-secret'}}


class SigninUnitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        signin._PENDING.clear()
        env = mock.patch.dict(os.environ, {k: '' for pair in signin.ENV.values() for k in pair})
        env.start()
        self.addCleanup(env.stop)

    def login(self, provider, user, code='good'):
        url, st = signin.begin(self.state, provider, 'http://127.0.0.1:9')
        q = parse_qs(urlparse(url).query)
        self.assertEqual(q['state'], [st])
        self.assertEqual(q['redirect_uri'], [f'http://127.0.0.1:9/auth/{provider}/callback'])
        http, calls = fake_http(user)
        with mock.patch.object(signin, 'HTTP', http):
            return signin.finish(self.state, provider, code, st, st), calls

    def test_off_until_configured_and_allow_list_required(self):
        self.assertFalse(signin.active(self.state))
        with self.assertRaisesRegex(ValueError, 'Client ID'):
            signin.configure(self.state, {'enabled': True})
        with self.assertRaisesRegex(ValueError, '허용 계정'):
            signin.configure(self.state, {**GH, 'enabled': True})
        v = signin.view(self.state)                                  # typed values kept, still off
        self.assertEqual(v['providers']['github']['client_id'], 'gh-id')
        self.assertFalse(v['enabled'])
        v = signin.configure(self.state, {'allow': 'github:example-user\nsomeone@Gmail.com', 'enabled': True})
        self.assertTrue(v['active'])
        self.assertEqual(v['allow'], ['github:example-user', 'google:someone@gmail.com'])
        self.assertNotIn('gh-secret', json.dumps(v))                  # secret never goes back to the page
        self.assertTrue(v['providers']['github']['secret_set'])
        signin.configure(self.state, {'github': {'client_id': 'gh-id', 'client_secret': ''}})
        self.assertTrue(signin.view(self.state)['providers']['github']['secret_set'])   # empty keeps it
        with self.assertRaises(ValueError):
            signin.norm_allow('gitlab:x')

    def test_github_login_allowed_and_denied(self):
        signin.configure(self.state, {**GH, 'allow': ['github:example-user'], 'enabled': True})
        (token, who), calls = self.login('github', {'login': 'example-user', 'name': 'P'})
        self.assertEqual(who['id'], 'example-user')
        self.assertEqual(calls[1][3]['Authorization'], 'Bearer at-1')
        self.assertEqual(signin.user_for(self.state, token)['id'], 'example-user')
        self.assertNotIn(token, (self.state / signin.CONFIG).read_text('utf-8'))      # hash only
        with self.assertRaisesRegex(signin.Denied, '허용 목록'):
            self.login('github', {'login': 'stranger'})
        with self.assertRaises(signin.Denied):
            self.login('github', {'login': 'example-user'}, code='bad')
        signin.configure(self.state, {'allow': ['github:other']})              # removed -> session stops
        self.assertIsNone(signin.user_for(self.state, token))
        signin.configure(self.state, {'allow': ['github:example-user']})
        signin.logout(self.state, token)
        self.assertIsNone(signin.user_for(self.state, token))

    def test_google_needs_verified_email(self):
        signin.configure(self.state, {**GO, 'allow': ['google:a@gmail.com'], 'enabled': True})
        with self.assertRaisesRegex(signin.Denied, '확인된'):
            self.login('google', {'email': 'a@gmail.com', 'email_verified': False})
        (token, who), calls = self.login('google', {'email': 'A@gmail.com', 'email_verified': True})
        self.assertEqual(who, {'provider': 'google', 'id': 'a@gmail.com', 'name': 'a@gmail.com'})
        self.assertEqual(calls[0][2]['grant_type'], 'authorization_code')

    def test_state_is_single_use_and_bound_to_browser(self):
        signin.configure(self.state, {**GH, 'allow': ['github:example-user'], 'enabled': True})
        _, st = signin.begin(self.state, 'github', 'http://127.0.0.1:9')
        http, _ = fake_http({'login': 'example-user'})
        with mock.patch.object(signin, 'HTTP', http):
            with self.assertRaises(signin.Denied):
                signin.finish(self.state, 'github', 'good', st, 'other-browser')
            with self.assertRaises(signin.Denied):                         # consumed by the failed try
                signin.finish(self.state, 'github', 'good', st, st)
            with self.assertRaises(signin.Denied):
                signin.finish(self.state, 'google', 'good', st, st)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class SigninHttpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        signin._PENDING.clear()
        env = mock.patch.dict(os.environ, {k: '' for pair in signin.ENV.values() for k in pair})
        env.start()
        self.addCleanup(env.stop)
        self.server = dashboard.DashboardServer(('127.0.0.1', 0), dashboard.make_handler(self.state))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f'http://127.0.0.1:{self.server.server_address[1]}'
        self.opener = urllib.request.build_opener(NoRedirect)

    def req(self, path, data=None, headers=None):
        body = None if data is None else json.dumps(data).encode()
        r = urllib.request.Request(self.base + path, data=body,
                                   headers={'Content-Type': 'application/json', **(headers or {})})
        try:
            with self.opener.open(r, timeout=10) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def admin(self, data):
        code, _, body = self.req('/api/signin', data, {'X-Conductor-Token': dashboard.TOKEN})
        return code, json.loads(body)

    def test_unconfigured_changes_nothing(self):
        self.assertEqual(self.req('/')[0], 200)
        self.assertEqual(self.req('/', headers={'X-Forwarded-For': '1.2.3.4'})[0], 200)   # as before
        self.assertEqual(self.req('/auth/github')[0], 403)
        code, _, body = self.req('/api/signin', headers={'X-Conductor-Token': dashboard.TOKEN})
        self.assertFalse(json.loads(body)['active'])
        self.assertEqual(self.req('/api/signin')[0], 403)                               # no token

    def test_remote_must_sign_in_local_skips_by_default(self):
        self.assertEqual(self.admin({**GH, 'allow': 'example-user', 'enabled': True})[0], 200)
        remote = {'X-Forwarded-For': '1.2.3.4'}
        code, h, _ = self.req('/', headers=remote)
        self.assertEqual((code, h['Location']), (302, '/auth/login'))
        self.assertEqual(self.req('/api/state', headers=remote)[0], 401)
        self.assertEqual(self.req('/')[0], 200)                                         # this PC
        code, _, body = self.req('/api/signin', {'enabled': False},
                                 {'X-Conductor-Token': dashboard.TOKEN, **remote})
        self.assertEqual(code, 401)                                                     # not even reachable
        # local "require sign-in" only after signing in once on this PC
        code, v = self.admin({'local_required': True})
        self.assertEqual(code, 400)
        self.assertIn('로그인', v['error'])

    def test_full_flow_sets_cookie_and_logout_clears(self):
        self.admin({**GH, 'allow': 'example-user', 'enabled': True})
        code, h, _ = self.req('/auth/github')
        self.assertEqual(code, 302)
        loc = urlparse(h['Location'])
        self.assertEqual(loc.netloc, 'github.com')
        st = parse_qs(loc.query)['state'][0]
        self.assertIn(f'{signin.STATE_COOKIE}={st}', h['Set-Cookie'])
        http, _ = fake_http({'login': 'example-user'})
        with mock.patch.object(signin, 'HTTP', http):
            code, h, _ = self.req(f'/auth/github/callback?code=good&state={st}',
                                  headers={'Cookie': f'{signin.STATE_COOKIE}={st}'})
        self.assertEqual((code, h['Location']), (302, '/'))
        cookie = [c for c in h.get_all('Set-Cookie') if c.startswith(signin.COOKIE + '=')][0]
        self.assertIn('HttpOnly', cookie)
        self.assertIn('SameSite=Lax', cookie)
        sess = cookie.split(';')[0]
        remote = {'X-Forwarded-For': '1.2.3.4', 'Cookie': sess}
        self.assertEqual(self.req('/', headers=remote)[0], 200)
        code, _, body = self.req('/api/signin', headers={'X-Conductor-Token': dashboard.TOKEN, 'Cookie': sess})
        self.assertEqual(json.loads(body)['user']['id'], 'example-user')
        self.assertEqual(self.admin({'local_required': True})[0], 400)               # no cookie on this call
        code, _, _ = self.req('/api/signin', {'local_required': True},
                              {'X-Conductor-Token': dashboard.TOKEN, 'Cookie': sess})
        self.assertEqual(code, 200)
        self.assertEqual(self.req('/')[0], 302)                                         # now this PC too
        self.assertEqual(self.req('/auth/logout', {}, {'Origin': 'https://evil.example', 'Cookie': sess})[0], 403)
        code, h, _ = self.req('/auth/logout', {}, {'X-Conductor-Token': dashboard.TOKEN, 'Cookie': sess})
        self.assertEqual(code, 200)
        self.assertIn(f'{signin.COOKIE}=;', h['Set-Cookie'])
        self.assertEqual(self.req('/', headers={'Cookie': sess})[0], 302)

    def test_callback_with_wrong_state_is_refused(self):
        self.admin({**GH, 'allow': 'example-user', 'enabled': True})
        code, _, body = self.req('/auth/github/callback?code=good&state=nope', headers={'Cookie': 'ac_oauth=nope'})
        self.assertEqual(code, 403)
        self.assertIn('만료'.encode(), body)


if __name__ == '__main__':
    unittest.main()
