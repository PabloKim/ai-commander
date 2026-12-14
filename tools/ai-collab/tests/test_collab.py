import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1] / 'collab.py'
spec = importlib.util.spec_from_file_location('collab', SOURCE)
collab = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collab)


def git(root, *args):
    result = subprocess.run(['git', '-C', str(root), *args], text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        raise RuntimeError('git ' + ' '.join(args) + ': ' + result.stderr)
    return result.stdout.strip()


class ValidationTests(unittest.TestCase):
    def test_stable_member_ids_and_cli_mapping(self):
        self.assertEqual(collab.AGENTS, ('gpt', 'claude', 'gemini'))
        self.assertEqual(collab.CLI, {'gpt': 'codex', 'claude': 'claude', 'gemini': 'agy'})

    def test_invalid_paths_are_rejected(self):
        for value in ('../private', '.git/config', '/etc/passwd', 'C:/secrets', 'docs\\file', '-bad'):
            with self.subTest(path=value), self.assertRaises(collab.Blocked):
                collab.safe_relative(value)
        self.assertEqual(collab.safe_relative('tools/ai-collab/reports/task.md'),
                         'tools/ai-collab/reports/task.md')

    def test_remote_origin_must_match_repo(self):
        self.assertTrue(collab.origin_is_expected(f'https://github.com/{collab.REPO}.git'))
        self.assertTrue(collab.origin_is_expected(f'git@github.com:{collab.REPO}.git'))
        self.assertFalse(collab.origin_is_expected('https://github.com/someone-else/other-repo.git'))

    def test_task_validation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / collab.TASK_DIR / 'ABC-01.json'
            path.parent.mkdir(parents=True)
            payload = {'schema': 1, 'id': 'ABC-01', 'repository': collab.REPO,
                       'branch': 'main', 'status': 'approved', 'agent': 'gemini',
                       'goal': 'Test report', 'allowed_files': ['docs/report.md'], 'checks': []}
            path.write_text(json.dumps(payload), encoding='utf-8')
            self.assertEqual(collab.load_task(root, 'ABC-01')['status'], 'approved')
            payload['allowed_files'] = ['../leak']
            path.write_text(json.dumps(payload), encoding='utf-8')
            with self.assertRaises(collab.Blocked):
                collab.load_task(root, 'ABC-01')



class RelayTests(unittest.TestCase):
    def test_relay_dry_run_on_existing_draft(self):
        task = {'id':'ABC-01', 'agent':'gemini', 'status':'draft', 'goal':'Read only'}
        with mock.patch.object(collab, 'headless_cli') as call:
            collab.relay(Path('.'), task, reviewer='claude', dry_run=True)
            call.assert_not_called()

    def test_relay_requires_approval_and_different_member(self):
        task = {'id':'ABC-01', 'agent':'gemini', 'status':'draft', 'goal':'Read only'}
        with self.assertRaisesRegex(collab.Blocked, 'not CEO-approved'):
            collab.relay(Path('.'), task, reviewer='claude')
        task['status'] = 'approved'
        with self.assertRaisesRegex(collab.Blocked, 'different'):
            collab.relay(Path('.'), task, reviewer='gemini')

    def test_headless_cli_parses_both_member_responses(self):
        root = Path('.')
        for member, data, expected in [
            ('claude', {'type':'result', 'result':'initial', 'is_error':False}, 'initial'),
            ('gemini', {'result':{'status':'SUCCESS','response':'checked'}}, 'checked'),
        ]:
            with self.subTest(member=member):
                fake = subprocess.CompletedProcess([], 0, json.dumps(data), '')
                with mock.patch.object(collab.subprocess, 'run', return_value=fake) as run:
                    self.assertEqual(collab.headless_cli(member, 'review', root), expected)
                    cmd = run.call_args.args[0]
                    self.assertIn('-p', cmd)
                    self.assertIn('plan', ' '.join(cmd))
                    self.assertNotIn('--dangerously-skip-permissions', cmd)


    def test_headless_cli_uses_actual_agy_top_level_envelope(self):
        cases = [
            ({'status':'SUCCESS','response':'real agy text'}, 'real agy text'),
            ({'status':'SUCCESS','response':'top-level','result':{'status':'SUCCESS'}}, 'top-level'),
        ]
        for payload, expected in cases:
            with self.subTest(payload=payload), mock.patch.object(
                    collab.subprocess, 'run',
                    return_value=subprocess.CompletedProcess([],0,json.dumps(payload),'')):
                self.assertEqual(collab.headless_cli('gemini','review',Path('.')),expected)

    def test_agy_error_and_empty_envelopes_are_diagnostic_not_success(self):
        cases = [
            ({'status':'ERROR','response':'','error':'quota exceeded'}, '', 'status=ERROR.*usage-limit'),
            ({'status':'SUCCESS','response':''}, '', 'no analysis text.*status=SUCCESS'),
            ({'status':'SUCCESS','response':''}, 'tool permission denied', 'tool approval required'),
        ]
        for payload, stderr, expected in cases:
            with self.subTest(payload=payload, stderr=stderr), mock.patch.object(
                    collab.subprocess, 'run',
                    return_value=subprocess.CompletedProcess([],0,json.dumps(payload),stderr)):
                with self.assertRaisesRegex(collab.Blocked, expected):
                    collab.headless_cli('gemini','review',Path('.'))

    def test_agy_errors_do_not_expose_credential_strings(self):
        secret = 'github_pat_' + 'Z' * 22
        with mock.patch.object(
                collab.subprocess, 'run',
                return_value=subprocess.CompletedProcess([],0,json.dumps(
                    {'status':'ERROR','error':secret}),'')):
            with self.assertRaises(collab.Blocked) as caught:
                collab.headless_cli('gemini','review',Path('.'))
        self.assertNotIn(secret, str(caught.exception))


    def test_agy_permission_diagnostic_identifies_action_class_only(self):
        stderr = 'Permission required for command(git status) - cannot ask in headless mode'
        with mock.patch.object(collab.subprocess, 'run',
                return_value=subprocess.CompletedProcess(
                    [], 0, json.dumps({'status':'SUCCESS', 'response':'partial output'}), stderr)):
            with self.assertRaisesRegex(collab.Blocked, 'tool_types=command') as caught:
                collab.headless_cli('gemini', 'review', Path('.'))
        self.assertNotIn('git status', str(caught.exception))

    def test_agy_read_denial_names_only_the_end_of_the_path(self):
        stderr = 'Permission required for read_file(C:\\Users\\someone\\work\\DemoApp\\desktop\\main.js) - cannot ask'
        with mock.patch.object(collab.subprocess, 'run',
                return_value=subprocess.CompletedProcess(
                    [], 0, json.dumps({'status':'SUCCESS', 'response':'partial output'}), stderr)):
            with self.assertRaisesRegex(collab.Blocked, 'tool_types=read_file') as caught:
                collab.headless_cli('gemini', 'review', Path('.'))
        self.assertIn('…/desktop/main.js', str(caught.exception))
        self.assertNotIn('someone', str(caught.exception))

    def test_agy_permission_diagnostic_without_tool_name_is_blocked(self):
        stderr = 'tool permission denied'
        with mock.patch.object(collab.subprocess, 'run',
                return_value=subprocess.CompletedProcess(
                    [], 0, json.dumps({'status':'SUCCESS', 'response':'partial output'}), stderr)):
            with self.assertRaisesRegex(collab.Blocked, 'tool_types=not-reported'):
                collab.headless_cli('gemini', 'review', Path('.'))

    def test_headless_cli_rejects_errors_or_permission_denials(self):
        for stdout, stderr in [
            ('not json', ''),
            (json.dumps({'result':{'status':'ERROR','error':'failed'}}), ''),
            (json.dumps({'result':'draft'}), 'tool permission denied'),
        ]:
            with self.subTest(stdout=stdout):
                fake = subprocess.CompletedProcess([], 0, stdout, stderr)
                with mock.patch.object(collab.subprocess, 'run', return_value=fake):
                    with self.assertRaises(collab.Blocked):
                        collab.headless_cli('gemini', 'review', Path('.'))


class GitWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.root = base / 'project'; self.root.mkdir()
        self.remote = base / 'remote.git'
        subprocess.run(['git', 'init', '--bare', str(self.remote)], check=True, capture_output=True)
        git(self.root, 'init', '-b', 'main')
        git(self.root, 'config', 'user.email', 'ai-collab-test@example.invalid')
        git(self.root, 'config', 'user.name', 'AI Collaboration Test')
        (self.root / 'README.md').write_text('test repo\n', encoding='utf-8')
        path = self.root / collab.TASK_DIR / 'ABC-01.json'
        path.parent.mkdir(parents=True)
        self.task = {
            'schema':1,'id':'ABC-01','repository':collab.REPO,'branch':'main',
            'status':'approved','agent':'gemini','goal':'Write an independent report',
            'allowed_files':['tools/ai-collab/reports/ABC-01.md'], 'checks':[],
        }
        path.write_text(json.dumps(self.task), encoding='utf-8')
        git(self.root, 'add', '--', 'README.md', str(collab.TASK_DIR / 'ABC-01.json'))
        git(self.root, 'commit', '-m', 'initial')
        git(self.root, 'remote', 'add', 'origin', str(self.remote))
        git(self.root, 'push', '-u', 'origin', 'HEAD:refs/heads/main')
        self.report = self.root / collab.REPORT_DIR / 'ABC-01.md'
        self.report.parent.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.temp.cleanup()

    def test_refuse_unapproved_task(self):
        self.report.write_text('# report\n', encoding='utf-8')
        self.task['status'] = 'draft'
        with self.assertRaisesRegex(collab.Blocked, 'not CEO-approved'):
            collab.publish(self.root, self.task, 'gemini', dry_run=True)

    def test_refuse_extra_files(self):
        self.report.write_text('# report\n', encoding='utf-8')
        (self.root / 'other.txt').write_text('must not be staged', encoding='utf-8')
        with mock.patch.object(collab, 'origin_is_expected', return_value=True):
            with self.assertRaisesRegex(collab.Blocked, 'Unapproved file changes'):
                collab.publish(self.root, self.task, 'gemini', dry_run=False)
        self.assertEqual(git(self.remote, 'rev-parse', 'refs/heads/main'), git(self.root, 'rev-parse', 'HEAD'))

    def test_refuse_wrong_branch(self):
        self.report.write_text('# report\n', encoding='utf-8')
        git(self.root, 'checkout', '-b', 'dev')
        with mock.patch.object(collab, 'origin_is_expected', return_value=True):
            with self.assertRaisesRegex(collab.Blocked, 'must be on main'):
                collab.publish(self.root, self.task, 'gemini', dry_run=False)

    def test_dry_run_does_not_commit(self):
        self.report.write_text('# report\n', encoding='utf-8')
        initial = git(self.root, 'rev-parse', 'HEAD')
        with mock.patch.object(collab, 'origin_is_expected', return_value=True):
            collab.publish(self.root, self.task, 'gemini', dry_run=True)
        self.assertEqual(git(self.root, 'rev-parse', 'HEAD'), initial)
        self.assertEqual(git(self.root, 'rev-parse', 'refs/remotes/origin/main'), initial)

    def test_automatic_commit_push_and_remote_recheck(self):
        self.report.write_text('## 확인 결과\n테스트\n## 검증\n실제 데이터 없음\n', encoding='utf-8')
        original = git(self.root, 'rev-parse', 'HEAD')
        with mock.patch.object(collab, 'origin_is_expected', return_value=True):
            collab.publish(self.root, self.task, 'gemini', dry_run=False)
        latest = git(self.root, 'rev-parse', 'HEAD')
        self.assertNotEqual(latest, original)
        self.assertEqual(latest, git(self.remote, 'rev-parse', 'refs/heads/main'))
        self.assertEqual(latest, git(self.root, 'rev-parse', 'refs/remotes/origin/main'))
        self.assertEqual(git(self.root, 'status', '--porcelain'), '')
        files = git(self.root, 'diff-tree', '--no-commit-id', '--name-only', '-r', 'HEAD')
        self.assertEqual(files, 'tools/ai-collab/reports/ABC-01.md')
        self.assertIn('## 자동 검사 기록', self.report.read_text('utf-8'))


    def test_relay_both_members_in_sequence_without_writes(self):
        calls = []
        def stub(member, prompt, root, timeout):
            calls.append((member, prompt))
            return 'first analysis' if member == 'gemini' else 'second independent review'
        original = git(self.root, 'rev-parse', 'HEAD')
        with mock.patch.object(collab, 'origin_is_expected', return_value=True), \
             mock.patch.object(collab, 'headless_cli', side_effect=stub):
            collab.relay(self.root, self.task, reviewer='claude')
        self.assertEqual([c[0] for c in calls], ['gemini', 'claude'])
        self.assertIn('first analysis', calls[1][1])
        self.assertEqual(original, git(self.root, 'rev-parse', 'HEAD'))
        self.assertEqual(git(self.root, 'status', '--porcelain'), '')

    def test_relay_detects_unexpected_file_write_and_stops(self):
        def bad_cli(member, prompt, root, timeout):
            (root / 'unexpected.txt').write_text('not allowed', encoding='utf-8')
            return 'initial'
        with mock.patch.object(collab, 'origin_is_expected', return_value=True), \
             mock.patch.object(collab, 'headless_cli', side_effect=bad_cli) as headless:
            with self.assertRaisesRegex(collab.Blocked, 'changed repository'):
                collab.relay(self.root, self.task, reviewer='claude')
        self.assertEqual(headless.call_count, 1)




if __name__ == '__main__':
    unittest.main()
