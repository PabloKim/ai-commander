"""2026-11-30: account connection = CLI sign-in state only; nothing secret is stored."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import accounts  # noqa: E402


def cp(stdout='', rc=0, stderr=''):
    return subprocess.CompletedProcess([], rc, stdout, stderr)


def fake_runner(table):
    def run(argv, **kw):
        key = ' '.join(argv[1:])
        if key not in table:
            raise AssertionError('unexpected command ' + key)
        result = table[key]
        if isinstance(result, BaseException):
            raise result
        return result
    return run


WHICH = {'claude': '/bin/claude', 'codex': '/bin/codex', 'agy': '/bin/agy', 'kilo': ''}


class AccountTests(unittest.TestCase):
    def setUp(self):
        self.which = lambda name: WHICH.get(name, '')
        self.p = mock.patch('pipeline.resolve_codex', return_value='/bin/codex')
        self.p.start()

    def tearDown(self):
        self.p.stop()

    def test_claude_logged_in_masks_email(self):
        runner = fake_runner({'--version': cp('2.1.332 (Claude Code)'),
                              'auth status --json': cp(json.dumps({'loggedIn': True, 'authMethod': 'claude.ai',
                                                                   'email': 'someone.else@gmail.com',
                                                                   'subscriptionType': 'max'}))})
        row = accounts.check('claude', runner, self.which)
        self.assertEqual(row['state'], 'connected')
        self.assertIn('s***@gmail.com', row['detail'])
        self.assertNotIn('someone.else', row['detail'])
        self.assertIn('max', row['detail'])

    def test_claude_not_logged_in(self):
        runner = fake_runner({'--version': cp('2'), 'auth status --json': cp('{"loggedIn": false, "authMethod": "none"}')})
        self.assertEqual(accounts.check('claude', runner, self.which)['state'], 'not_logged_in')

    def test_claude_api_key_warns_about_metered_billing(self):
        runner = fake_runner({'--version': cp('2'), 'auth status --json': cp('{"loggedIn": true, "authMethod": "api_key"}')})
        self.assertIn('종량제', accounts.check('claude', runner, self.which)['detail'])

    def test_codex_states(self):
        for out, rc, state in (('Logged in using ChatGPT', 0, 'connected'), ('Not logged in', 1, 'not_logged_in'),
                               ('Logged in using an API key - sk-proj-***ABCDE', 0, 'connected')):
            runner = fake_runner({'--version': cp('codex-cli 0.160.0'), 'login status': cp(out, rc)})
            row = accounts.check('gpt', runner, self.which)
            self.assertEqual(row['state'], state, out)
            self.assertNotIn('sk-proj', row['detail'])

    def test_cli_without_status_command_is_unknown_not_connected(self):
        runner = fake_runner({'--version': cp('agy 1.0')})
        self.assertEqual(accounts.check('gemini', runner, self.which)['state'], 'unknown')

    def test_missing_cli(self):
        with mock.patch('candidates.load_config', return_value={}):
            row = accounts.check('kilo', fake_runner({}), self.which)
        self.assertEqual(row['state'], 'not_installed')

    def test_timeout_is_reported_not_raised(self):
        runner = fake_runner({'--version': cp('2'),
                              'auth status --json': subprocess.TimeoutExpired('claude', 20)})
        self.assertEqual(accounts.check('claude', runner, self.which)['state'], 'error')

    def test_cache_round_trip_outside_git(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(accounts, 'check',
                                                                     side_effect=lambda m, r, w: {'member': m, 'state': 'unknown'}):
            data = accounts.check_all(Path(tmp))
            self.assertEqual(accounts.cached(Path(tmp))['members'], data['members'])
            self.assertEqual(data['members'][0]['state_ko'], accounts.STATE_KO['unknown'])
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(accounts.cached(Path(tmp))['members'], [])



    def test_gemini_official_quota_without_model_call(self):
        row = {'member': 'gemini', 'installed': True, 'state': 'unknown', 'version': 'agy 1.5.22'}
        runner = fake_runner({'usage --json': cp('{"quotas":[{"remainingPercent":0}]}')})
        self.assertEqual(accounts.enrich_account(dict(row), runner, self.which)['state'], 'connected')
        for out, rc in [('{}', 0), ('{"error":"unauthorized"}', 0), ('{"remainingPercent":10}', 1)]:
            runner = fake_runner({'usage --json': cp(out, rc)})
            self.assertEqual(accounts.enrich_account(dict(row), runner, self.which)['state'], 'unknown')
        self.assertEqual(accounts.enrich_account(dict(row, version='agy 1.5.18'), fake_runner({}), self.which)['state'], 'unknown')

    def test_kilo_profile_and_signed_out(self):
        row = {'member': 'kilo', 'installed': True, 'state': 'unknown'}
        with mock.patch('accounts.executable', return_value='/bin/kilo'):
            for payload in ({'email':'test@example.com'}, {'profile':{'email':'test@example.com'}}):
                got = accounts.enrich_account(dict(row), fake_runner({'profile --json': cp(json.dumps(payload))}), self.which)
                self.assertEqual(got['state'], 'connected')
                self.assertEqual(got['account_email'], 't***@example.com')
            got = accounts.enrich_account(dict(row), fake_runner({'profile --json': cp('Not signed in to Kilo.', 1)}), self.which)
            self.assertEqual(got['state'], 'not_logged_in')
            got = accounts.enrich_account(dict(row), fake_runner({'profile --json': cp('unavailable', 1)}), self.which)
            self.assertEqual(got['state'], 'unknown')

if __name__ == '__main__':
    unittest.main()
