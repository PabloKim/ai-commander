"""Install check, connection test and settings backup (requirements 3절 INS-01..05)."""
import contextlib
import io
import json
import os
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
import collab  # noqa: E402
import control  # noqa: E402
import dashboard  # noqa: E402
import install  # noqa: E402


def no_cli(name):
    return None


def fake_run(cmd, **kw):
    return subprocess.CompletedProcess(cmd, 0, 'git version 2.43.0', '')


class Root:
    """A throwaway repository root whose state folder is <root>/.ai-commander/state."""
    def __init__(self, case):
        tmp = tempfile.TemporaryDirectory()
        case.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ)
        env.start()
        case.addCleanup(env.stop)
        os.environ.pop('AI_MEM_RUNNER_STATE', None)
        self.root = Path(tmp.name)
        self.state = self.root / collab.WORK_DIR / 'state'


class CheckTests(unittest.TestCase):
    def test_python_and_os(self):
        self.assertEqual(install.check_python((3, 10, 0))['level'], 'ok')
        bad = install.check_python((3, 8, 10))
        self.assertEqual(bad['level'], 'fail')
        self.assertIn('3.10', bad['fix'])
        self.assertEqual(install.check_os('Linux')['level'], 'ok')
        mac = install.check_os('Darwin')        # not verified on a real Mac: never shown as supported
        self.assertEqual(mac['level'], 'warn')
        self.assertIn('검증 전', mac['detail'])

    def test_git_missing_is_required_gh_optional(self):
        self.assertEqual(install.check_git(no_cli)['level'], 'fail')
        self.assertIn('GitHub 가입은 필요 없습니다', install.check_git(no_cli)['fix'])
        self.assertEqual(install.check_gh(no_cli)['level'], 'warn')
        self.assertEqual(install.check_git(lambda n: '/usr/bin/git', fake_run)['level'], 'ok')

    def test_workspace_prepared_with_minimum_permission(self):
        r = Root(self)
        items = {i['key']: i for i in install.check_workspace(r.root)}
        self.assertTrue(r.state.is_dir())                        # INS-03: prepared automatically
        self.assertEqual(items['workspace']['level'], 'ok')
        self.assertIn('기본은 모두 막힘', items['perm']['detail'])   # no storage allowed by default
        self.assertEqual(items['remote']['level'], 'ok')          # not opened to the network
        (r.state / 'dashboard.json').write_text(json.dumps({'url': 'http://0.0.0.0:8000'}), 'utf-8')
        items = {i['key']: i for i in install.check_workspace(r.root)}
        self.assertEqual(items['remote']['level'], 'warn')

    def test_broken_settings_reported(self):
        r = Root(self)
        r.state.mkdir(parents=True)
        (r.state / 'ui.json').write_text('{"a": 1}', 'utf-8')
        self.assertEqual(install.check_settings(r.state)['level'], 'ok')
        (r.state / 'rules.json').write_text('{broken', 'utf-8')
        bad = install.check_settings(r.state)
        self.assertEqual(bad['level'], 'fail')
        self.assertIn('rules.json', bad['detail'])

    def test_no_upper_ai_connected_is_a_failure_with_fix(self):
        r = Root(self)
        items = install.check_accounts(r.state, which=no_cli)
        any_ = [i for i in items if i['key'] == 'ai-any'][0]
        self.assertEqual(any_['level'], 'fail')
        claude = [i for i in items if i['key'] == 'ai-claude'][0]
        self.assertIn('설치', claude['fix'])

    def test_network_offline_vs_partial(self):
        def down(req, timeout):
            raise urllib.error.URLError('no route')
        offline = install.check_network(down)[0]
        self.assertIn('로컬 파일 기능만', offline['detail'])

        def partial(req, timeout):
            if 'chatgpt' in req.full_url:
                raise urllib.error.URLError('blocked')
            raise urllib.error.HTTPError(req.full_url, 404, 'nf', {}, None)   # an answer = reachable
        part = install.check_network(partial)[0]
        self.assertEqual(part['level'], 'warn')
        self.assertIn('GPT', part['detail'])

    def test_run_check_never_calls_an_ai(self):
        r = Root(self)
        import orchestrator
        with mock.patch.object(orchestrator, 'ask', side_effect=AssertionError('model call')):
            out = install.run_check(r.root, network=False, which=no_cli)
        self.assertFalse(out['ok'])
        self.assertTrue((r.state / 'install_check.json').is_file())
        self.assertEqual(install.cached_check(r.state)['checked'], out['checked'])


class ProbeTests(unittest.TestCase):
    def test_success_and_tool(self):
        seen = {}

        def asker(root, member, prompt, schema, timeout):
            seen.update(member=member, prompt=prompt)
            return 'OK'
        row = install.probe('claude', collab.BASE, asker=asker)
        self.assertTrue(row['ok'])
        self.assertIn('OK', row['detail'])
        self.assertIn('바꾸지 말고', install.PROBE_PROMPT)                 # read-only wording
        self.assertTrue(row['tool']['ok'])

    def test_failure_explained(self):
        def asker(*a, **k):
            raise collab.Blocked('claude failed (exit 1): Authentication error, not logged in')
        row = install.probe('claude', collab.BASE, asker=asker)
        self.assertFalse(row['ok'])
        self.assertEqual(row['title'], '로그인 필요')
        self.assertTrue(row['fix'])

    def test_unknown_member(self):
        with self.assertRaises(ValueError):
            install.probe('exaone')

    def test_upper_probe_uses_upper_call(self):
        import orchestrator
        with mock.patch.object(orchestrator, 'ask', side_effect=lambda *a, **k: str(orchestrator._UPPER.on)):
            self.assertIn('True', install.probe('gemini')['detail'])
            self.assertIn('False', install.probe('kilo')['detail'])

    def test_auth_hint(self):
        self.assertEqual(control.explain('Authentication error')['title'], '로그인 필요')
        self.assertEqual(control.explain('gemini CLI not installed')['title'], 'AI 프로그램 없음')


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.r = Root(self)
        self.r.state.mkdir(parents=True)
        (self.r.state / 'ui.json').write_text('{"v": 1}', 'utf-8')
        (self.r.state / 'conversation.jsonl').write_text('{"kind":"request"}\n', 'utf-8')
        (self.r.state / 'status.json').write_text('{}', 'utf-8')        # runtime: not backed up
        (self.r.state / 'secret.txt').write_text('x', 'utf-8')          # not a settings file

    def test_backup_restore_roundtrip(self):
        b = install.backup(self.r.root)
        self.assertEqual(sorted(b['files']), ['conversation.jsonl', 'ui.json'])
        (self.r.state / 'ui.json').write_text('{"v": 2}', 'utf-8')
        out = install.restore(b['name'], self.r.root)
        self.assertEqual(json.loads((self.r.state / 'ui.json').read_text('utf-8')), {'v': 1})
        saved = [x for x in install.list_backups(self.r.root) if x['name'] == out['saved_current_as']][0]
        self.assertEqual(saved['label'], 'before-restore')               # current settings kept first
        before = install.backup_root(self.r.root) / saved['name'] / 'ui.json'
        self.assertEqual(json.loads(before.read_text('utf-8')), {'v': 2})

    def test_auto_backup_skips_unchanged_and_rotates_per_label(self):
        manual = install.backup(self.r.root)
        first = install.backup(self.r.root, 'update')
        self.assertTrue(install.backup(self.r.root, 'update').get('skipped'))
        for i in range(4):
            (self.r.state / 'ui.json').write_text(json.dumps({'v': 10 + i}), 'utf-8')
            install.backup(self.r.root, 'update', keep=3)
        names = [b['name'] for b in install.list_backups(self.r.root)]
        self.assertEqual(sum(1 for b in install.list_backups(self.r.root) if b['label'] == 'update'), 3)
        self.assertIn(manual['name'], names)                             # never pushed out by updates
        self.assertNotIn(first['name'], names)

    def test_restore_rejects_bad_names(self):
        for bad in ('', '../x', '.hidden', 'nope'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                install.restore(bad, self.r.root)

    def test_cli(self):
        with mock.patch.object(install.collab, 'BASE', self.r.root), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(install.main(['backup']), 0)
            self.assertEqual(install.main(['backups']), 0)
            self.assertEqual(install.main(['restore', '../x']), 2)
        self.assertEqual(len(install.list_backups(self.r.root)), 1)       # landed in the given root


class InstallHttpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.server = dashboard.DashboardServer(('127.0.0.1', 0), dashboard.make_handler(self.state))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f'http://127.0.0.1:{self.server.server_address[1]}'

    def call(self, path, data=None, token=True):
        headers = {'Content-Type': 'application/json'}
        if token:
            headers['X-Conductor-Token'] = dashboard.TOKEN
        req = urllib.request.Request(self.base + path, headers=headers,
                                     data=None if data is None else json.dumps(data).encode(),
                                     method='GET' if data is None else 'POST')
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b'{}')

    def test_check_and_probe(self):
        self.assertEqual(self.call('/api/install'), (200, {'checked': '', 'ok': None, 'items': []}))
        self.assertEqual(self.call('/api/install', {}, token=False)[0], 403)
        fake = {'checked': 't', 'ok': True, 'items': []}
        with mock.patch.object(install, 'run_check', return_value=fake) as rc:
            self.assertEqual(self.call('/api/install', {}), (200, fake))
            self.assertEqual(rc.call_args.kwargs['state'], self.state)
        with mock.patch.object(install, 'probe', return_value={'ok': True}) as pr:
            self.assertEqual(self.call('/api/install', {'op': 'probe', 'member': 'gpt'}), (200, {'ok': True}))
            pr.assert_called_once_with('gpt')
        self.assertEqual(self.call('/api/install', {'op': 'probe', 'member': 'exaone'})[0], 400)


class PageTests(unittest.TestCase):
    def test_settings_has_install_check_and_account_controls(self):
        page = (HERE / 'dashboard.html').read_text('utf-8')
        for word in ('id="insCheck"', 'id="insList"', 'function firstRun', 'function loadAccounts', 'function renderAccounts', '"/api/install"'):
            self.assertIn(word, page)


class RawHiddenTests(unittest.TestCase):
    """UI-08: code, logs, JSON and stack traces only under '원문 보기 (진단)'."""
    def test_page(self):
        page = (HERE / 'dashboard.html').read_text('utf-8')
        for word in ('function rawBox', 'function technical', 'function plainText', '오류 원문 보기 (진단)',
                     'pl=plainText(full)', 'rawBox(full,'):   # answer shown whole, raw only in 원문 보기
            self.assertIn(word, page)
        self.assertNotIn('el("div","raw",(id?id+" · ":"")+p.reason)', page)   # failure text no longer inline

    def test_js_rules(self):
        import re
        import shutil
        if not shutil.which('node'):
            self.skipTest('node not installed')
        page = (HERE / 'dashboard.html').read_text('utf-8')
        start = page.index('var TECH_RE=')
        end = page.index('function rawBox')
        js = page[start:end] + '''
var cases=[["```py\\nx=1\\n```",true],["Traceback (most recent call last):",true],["  File \\"a.py\\", line 3",true],
["{\\"a\\": 1}",true],["$ git push",true],["claude failed (exit 1)",true],["보고서를 정리했습니다.",false],["3단계로 나눠 진행",false]];
var bad=cases.filter(function(c){return technical(c[0])!==c[1]});
var p=plainText("앞\\n```js\\nalert(1)\\n```\\n뒤");
if(bad.length||p.indexOf("alert")>=0||p.indexOf("뒤")<0){console.log(JSON.stringify(bad),p);process.exit(1)}'''
        cp = subprocess.run(['node', '-e', js], capture_output=True, text=True)
        self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)


class LauncherTests(unittest.TestCase):
    def test_entry_points(self):
        bat = (HERE.parents[1] / 'AI-Mem.bat').read_text('utf-8')
        for word in ('goto setup', 'install.py backup --label update --quiet', 'install.py %*'):
            self.assertIn(word, bat)
        self.assertLess(bat.index('install.py backup --label update'), bat.index('git pull --ff-only'))
        sh = HERE.parents[1] / 'ai-mem.sh'
        self.assertTrue(os.access(sh, os.X_OK) or os.name == 'nt')
        text = sh.read_text('utf-8')
        self.assertIn('install.py backup --label update', text)
        self.assertNotIn('0.0.0.0', text.replace('# The dashboard listens on 127.0.0.1 only.', ''))
        if os.name != 'nt':
            self.assertEqual(subprocess.run(['bash', '-n', str(sh)]).returncode, 0)
            cp = subprocess.run([str(sh), 'nope'], capture_output=True, text=True)
            self.assertEqual(cp.returncode, 2)


if __name__ == '__main__':
    unittest.main()
