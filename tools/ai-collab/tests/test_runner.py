"""Read-only AI-Mem Runner tests, including isolated local Git remote."""
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1] / 'runner.py'
sys.path.insert(0, str(SOURCE.parent))
spec = importlib.util.spec_from_file_location('runner', SOURCE)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def git(root, *args):
    result = subprocess.run(['git', '-C', str(root), *args],
                            capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(result.stderr)
    return result.stdout.strip()


class RunnerValidationTests(unittest.TestCase):
    def test_windows_task_paths_use_git_separators(self):
        from pathlib import PureWindowsPath
        task = {'id': 'AINOTE-SSD-PROBE-001'}
        expected = 'tools/ai-collab/tasks/AINOTE-SSD-PROBE-001.json'
        with mock.patch.object(runner.collab, 'TASK_DIR', PureWindowsPath('tools/ai-collab/tasks')):
            self.assertIn(expected, runner.guarded_paths(task))
            with mock.patch.object(runner.collab, 'git', return_value=mock.Mock(stdout='blob')) as git_mock:
                self.assertTrue(runner.approved_input_fingerprint(Path('.'), task))
                self.assertIn(expected, [call.args[-1] for call in git_mock.call_args_list])

    def test_report_only_allowlist_and_member(self):
        task = {'id':'ABC-01', 'status':'approved', 'agent':'gemini',
                'allowed_files':['tools/ai-collab/reports/ABC-01.md']}
        self.assertTrue(runner.task_is_safe_for_runner(task))
        task['allowed_files'].append('README.md')
        self.assertFalse(runner.task_is_safe_for_runner(task))
        task['allowed_files'].pop()
        task['agent'] = 'gpt'
        self.assertFalse(runner.task_is_safe_for_runner(task))

    def test_only_python_bytecode_is_cache(self):
        self.assertTrue(runner.is_python_cache('tools/ai-collab/__pycache__/runner.cpython-310.pyc'))
        self.assertFalse(runner.is_python_cache('other.py'))
        self.assertFalse(runner.is_python_cache('__pycache__/important.txt'))

    def test_report_blocks_known_credentials(self):
        task = {'id':'ABC-01', 'status':'approved', 'agent':'gemini'}
        with self.assertRaisesRegex(runner.collab.Blocked, 'credentials'):
            runner.compose_report(task, 'a' * 40, 'claude',
                                  'Found github_pat_' + 'A'*25, 'review')

    def test_watch_status_prints_timestamp_every_check(self):
        with mock.patch.object(runner, 'sync_root', return_value='a'*40):
            with mock.patch.object(runner, 'ready_tasks', return_value=[]):
                with mock.patch('sys.stdout', new_callable=io.StringIO) as out:
                    self.assertEqual(runner.run_once(Path('.')), 0)
                    self.assertEqual(runner.run_once(Path('.')), 0)
        lines = [line for line in out.getvalue().splitlines() if line.startswith('CHECK ')]
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertRegex(line, r'^CHECK \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2} \| main=a{12} \| approved=0$')

    def test_dry_run_does_not_invoke_headless_cli(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with mock.patch.object(runner.collab, 'check_remote'), \
                 mock.patch.object(runner, 'ready_tasks', return_value=[]), \
                 mock.patch.object(runner.collab, 'relay') as relay:
                self.assertEqual(runner.run_once(root, dry_run=True), 0)
                relay.assert_not_called()


class GitHubFirstWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.registry = mock.patch.object(runner.projects, 'load', return_value={'schema': 1, 'projects': {
            'example/app-one': {'branch': 'main', 'read': True, 'write': False},
            'example/app-one-dev': {'branch': 'dev', 'read': True, 'write': False}}})
        self.registry.start()
        self.addCleanup(self.registry.stop)

    def test_default_git_workspace_and_named_project_routing(self):
        self.assertIsNone(runner.github_source({'goal': 'AI커맨더 중지 버튼 개선'}))
        self.assertIsNone(runner.github_source({'goal': '설정 화면 검토'}))
        self.assertIsNone(runner.github_source({'goal': 'app-one 이름만 언급'}))
        self.assertEqual(runner.github_source({'goal': 'example/app-one 저장 오류'}),
                         ('example/app-one', 'main'))
        self.assertEqual(runner.github_source({'goal': 'EXAMPLE/app-one-dev 전략 코드 수정'}),
                         ('example/app-one-dev', 'dev'))

    def test_github_checkout_uses_sparse_code_only_no_local_search(self):
        commands = []
        def done(command, **kwargs):
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, '', '')
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(runner.collab.subprocess, 'run', side_effect=done):
            root = runner.checkout_github_source({'goal': 'example/app-one 오류'}, Path(td))
            self.assertEqual(root, Path(td) / 'github-source')
        self.assertEqual(len(commands), 3)
        self.assertEqual(commands[0][0:2], ['git', 'clone'])
        self.assertIn('--filter=blob:none', commands[0])
        self.assertIn('--no-checkout', commands[0])
        self.assertIn('https://github.com/example/app-one.git', commands[0])
        self.assertEqual(commands[1][3:6], ['sparse-checkout', 'set', '--no-cone'])
        self.assertIn('*.py', commands[1])
        self.assertNotIn('*.db', commands[1])
        self.assertEqual(commands[2][3:5], ['checkout', '--quiet'])

    def test_github_checkout_failure_never_scans_local_pc(self):
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(runner.collab.subprocess, 'run',
                               return_value=subprocess.CompletedProcess([], 1, '', 'no remote access')):
            with self.assertRaisesRegex(runner.collab.Blocked, 'GitHub source checkout failed'):
                runner.checkout_github_source({'goal': 'example/app-one 수정'}, Path(td))


class ShortcutChangeTests(unittest.TestCase):
    """CEO 2026-11-30 18:40: edited/deleted Windows shortcuts must not stop the Runner."""
    def test_blocking_changes_ignores_only_shortcuts(self):
        f = runner.blocking_changes
        self.assertEqual(f(' M "AI\\354\\273\\244\\353\\247\\250\\353\\215\\224.lnk"\n'), '')
        self.assertEqual(f(' D "AI Start.lnk"\n D tools/ai-collab/AI Runner.lnk\n'), '')
        self.assertEqual(f(' M README.md\n M x.lnk\n'), ' M README.md')
        self.assertEqual(f('UU a.lnk\n'), 'UU a.lnk')            # conflicts still block
        self.assertEqual(f('R  a.lnk -> b.txt\n'), 'R  a.lnk -> b.txt')

    def test_sync_root_runs_with_modified_shortcut(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            remote = base / 'remote.git'
            subprocess.run(['git', 'init', '--bare', '-b', 'main', str(remote)], check=True, capture_output=True)
            root = base / 'root'
            root.mkdir()
            git(root, 'init', '-b', 'main')
            git(root, 'config', 'user.email', 't@example.invalid')
            git(root, 'config', 'user.name', 'T')
            (root / 'AI커맨더.lnk').write_bytes(b'old')
            (root / 'README.md').write_text('x\n', encoding='utf-8')
            git(root, 'add', '-A')
            git(root, 'commit', '-qm', 'init')
            git(root, 'remote', 'add', 'origin', str(remote))
            git(root, 'push', '-q', '-u', 'origin', 'HEAD:refs/heads/main')
            (root / 'AI커맨더.lnk').write_bytes(b'edited server shortcut')
            with mock.patch.object(runner.collab, 'origin_is_expected', return_value=True):
                self.assertEqual(runner.sync_root(root), git(root, 'rev-parse', 'HEAD'))
                (root / 'README.md').write_text('changed\n', encoding='utf-8')
                with self.assertRaisesRegex(runner.collab.Blocked, 'README.md'):
                    runner.sync_root(root)


class RunnerGitWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.root = base / 'project'
        self.root.mkdir()
        self.remote = base / 'remote.git'
        subprocess.run(['git', 'init', '--bare', str(self.remote)],
                       check=True, capture_output=True)
        git(self.root, 'init', '-b', 'main')
        git(self.root, 'config', 'user.email', 'runner-test@example.invalid')
        git(self.root, 'config', 'user.name', 'Runner Test')
        (self.root / '.gitignore').write_text('__pycache__/\n*.py[cod]\n', encoding='utf-8')
        (self.root / 'README.md').write_text('test\n', encoding='utf-8')
        task_path = self.root / runner.collab.TASK_DIR / 'ABC-01.json'
        task_path.parent.mkdir(parents=True)
        self.task = {
            'schema':1, 'id':'ABC-01', 'repository':runner.collab.REPO,
            'branch': 'main', 'status':'approved', 'agent':'gemini',
            'goal':'read only report',
            'allowed_files':['tools/ai-collab/reports/ABC-01.md'],
            'checks':[],
        }
        task_path.write_text(json.dumps(self.task), encoding='utf-8')
        git(self.root, 'add', '--', '.gitignore', 'README.md',
            str(runner.collab.TASK_DIR / 'ABC-01.json'))
        git(self.root, 'commit', '-m', 'initial')
        git(self.root, 'remote', 'add', 'origin', str(self.remote))
        git(self.root, 'push', '-u', 'origin', 'HEAD:refs/heads/main')
        self.report = self.root / runner.collab.REPORT_DIR / 'ABC-01.md'

    def tearDown(self):
        self.temp.cleanup()

    def test_draft_task_skipped(self):
        self.task['status'] = 'draft'
        path = self.root / runner.collab.TASK_DIR / 'ABC-01.json'
        path.write_text(json.dumps(self.task), encoding='utf-8')
        git(self.root, 'add', '--', str(runner.collab.TASK_DIR / 'ABC-01.json'))
        git(self.root, 'commit', '-m', 'draft')
        git(self.root, 'push', 'origin', 'HEAD:refs/heads/main')
        with mock.patch.object(runner.collab, 'origin_is_expected', return_value=True), \
             mock.patch.object(runner.collab, 'relay') as relay:
            self.assertEqual(runner.run_once(self.root), 0)
            relay.assert_not_called()
        self.assertFalse(self.report.exists())

    def test_approved_publishes_once_to_only_mock_remote(self):
        head_before = git(self.root, 'rev-parse', 'HEAD')
        with mock.patch.object(runner.collab, 'origin_is_expected', return_value=True), \
             mock.patch.object(runner.collab, 'relay', return_value=('analysis', 'independent review')) as relay:
            self.assertEqual(runner.run_once(self.root), 1)
            self.assertEqual(runner.run_once(self.root), 0)
            relay.assert_called_once()
        head_after = git(self.root, 'rev-parse', 'HEAD')
        self.assertNotEqual(head_before, head_after)
        self.assertEqual(head_after, git(self.remote, 'rev-parse', 'refs/heads/main'))
        self.assertEqual(git(self.root, 'status', '--porcelain'), '')
        names = git(self.root, 'diff-tree', '--no-commit-id', '--name-only', '-r', 'HEAD')
        self.assertEqual(names, 'tools/ai-collab/reports/ABC-01.md')
        body = self.report.read_text('utf-8')
        self.assertIn('analysis', body)
        self.assertIn('independent review', body)
        self.assertIn('## 자동 검사 기록', body)

    def test_untracked_user_file_does_not_block_sync(self):
        user_file = self.root / 'AI-Mem_Runner_Desktop.bat'
        user_file.write_text('user launcher', encoding='utf-8')
        before = git(self.root, 'rev-parse', 'HEAD')
        with mock.patch.object(runner.collab, 'origin_is_expected', return_value=True):
            self.assertEqual(runner.sync_root(self.root), before)
        self.assertEqual(user_file.read_text('utf-8'), 'user launcher')

    def test_tracked_modification_is_still_blocked(self):
        (self.root / 'README.md').write_text('modified by user', encoding='utf-8')
        with mock.patch.object(runner.collab, 'origin_is_expected', return_value=True):
            with self.assertRaisesRegex(runner.collab.Blocked, 'clean tracked files'):
                runner.sync_root(self.root)

    def test_unapproved_write_by_ai_is_not_published(self):
        def bad_relay(work, *args, **kwargs):
            (work / 'unapproved.txt').write_text('mutation', encoding='utf-8')
            return ('analysis', 'review')
        remote_before = git(self.remote, 'rev-parse', 'refs/heads/main')
        with mock.patch.object(runner.collab, 'origin_is_expected', return_value=True), \
             mock.patch.object(runner.collab, 'relay', side_effect=bad_relay):
            with self.assertRaisesRegex(runner.collab.Blocked, 'Unexpected changes'):
                runner.run_once(self.root)
        self.assertEqual(git(self.remote, 'rev-parse', 'refs/heads/main'), remote_before)
        self.assertFalse(self.report.exists())

    def test_untracked_user_files_never_enter_runner_git_publish(self):
        external = self.root / 'my-notes.txt'
        external.write_text('private local note', encoding='utf-8')
        original = git(self.remote, 'rev-parse', 'refs/heads/main')
        def fake_relay(work, *args, **kwargs):
            self.assertFalse((work / 'my-notes.txt').exists())
            return ('analysis', 'review')
        with mock.patch.object(runner.collab, 'origin_is_expected', return_value=True), \
             mock.patch.object(runner.collab, 'relay', side_effect=fake_relay):
            self.assertEqual(runner.run_once(self.root), 1)
        self.assertTrue(external.exists())
        self.assertNotEqual(git(self.remote, 'rev-parse', 'refs/heads/main'), original)
        files = git(self.root, 'diff-tree', '--no-commit-id', '--name-only', '-r', 'HEAD')
        self.assertEqual(files, 'tools/ai-collab/reports/ABC-01.md')

    def test_untracked_approved_task_is_never_executed(self):
        rogue = dict(self.task)
        rogue['id'] = 'ROGUE-01'
        rogue['allowed_files'] = ['tools/ai-collab/reports/ROGUE-01.md']
        p = self.root / runner.collab.TASK_DIR / 'ROGUE-01.json'
        p.write_text(json.dumps(rogue), encoding='utf-8')
        with mock.patch.object(runner.collab, 'origin_is_expected', return_value=True), \
             mock.patch.object(runner.collab, 'relay', return_value=('analysis', 'review')) as invoke:
            self.assertEqual(runner.run_once(self.root), 1)
            self.assertEqual(invoke.call_count, 1)
        self.assertFalse((self.root / runner.collab.REPORT_DIR / 'ROGUE-01.md').exists())


    def test_single_gemini_report_is_explicit(self):
        task = {'id': 'GEMINI-01', 'status': 'approved', 'agent': 'gemini'}
        report = runner.compose_gemini_report(task, 'a' * 40, 'Read-only findings')
        self.assertIn('Gemini (단독)', report)
        self.assertIn('Claude 실행: 없음', report)
        self.assertIn('독립 교차검증: 미수행', report)
        self.assertIn('Read-only findings', report)

    def test_gemini_only_calls_gemini_and_publishes_once(self):
        with mock.patch.object(runner.collab, 'origin_is_expected', return_value=True), \
             mock.patch.object(runner.collab, 'headless_cli', return_value='Gemini verified analysis') as gemini, \
             mock.patch.object(runner.collab, 'relay') as relay:
            self.assertEqual(runner.run_once(self.root, gemini_only=True), 1)
            self.assertEqual(runner.run_once(self.root, gemini_only=True), 0)
            relay.assert_not_called()
            gemini.assert_called_once()
            self.assertEqual(gemini.call_args.args[0], 'gemini')
        self.assertIn('Gemini verified analysis', self.report.read_text('utf-8'))
        self.assertIn('독립 교차검증: 미수행', self.report.read_text('utf-8'))
        self.assertEqual(git(self.root, 'status', '--porcelain'), '')
        self.assertEqual(git(self.root, 'rev-parse', 'HEAD'),
                         git(self.remote, 'rev-parse', 'refs/heads/main'))

    def test_gemini_only_does_not_take_claude_assignment(self):
        self.task['agent'] = 'claude'
        task_file = self.root / runner.collab.TASK_DIR / 'ABC-01.json'
        task_file.write_text(json.dumps(self.task), encoding='utf-8')
        git(self.root, 'add', '--', str(runner.collab.TASK_DIR / 'ABC-01.json'))
        git(self.root, 'commit', '-m', 'assign Claude')
        git(self.root, 'push', 'origin', 'HEAD:refs/heads/main')
        with mock.patch.object(runner.collab, 'origin_is_expected', return_value=True), \
             mock.patch.object(runner.collab, 'headless_cli') as gemini, \
             mock.patch.object(runner.collab, 'relay') as relay:
            self.assertEqual(runner.run_once(self.root, gemini_only=True), 0)
            gemini.assert_not_called()
            relay.assert_not_called()
        self.assertFalse(self.report.exists())

    def test_publish_retry_uses_checkpoint_without_new_ai_calls(self):
        """Transient publish failure resumes saved report, not the expensive relay."""
        failed = {}
        original_publish = runner.collab.publish
        publishes = [0]

        def flaky_publish(*args, **kwargs):
            publishes[0] += 1
            if publishes[0] == 1:
                raise runner.collab.Blocked('[WinError 5] status.tmp locked')
            return original_publish(*args, **kwargs)

        runner.RETRIES.clear()
        with mock.patch.object(runner.collab, 'origin_is_expected', return_value=True), \
             mock.patch.object(runner.collab, 'relay', return_value=('analysis', 'independent review')) as relay, \
             mock.patch.object(runner.collab, 'publish', side_effect=flaky_publish):
            runner.run_once(self.root, failed=failed)
            self.assertFalse(self.report.exists())
            runner.run_once(self.root, failed=failed)
        self.assertEqual(publishes[0], 2)
        relay.assert_called_once()
        self.assertIn('analysis', self.report.read_text('utf-8'))
        self.assertEqual(git(self.root, 'status', '--porcelain'), '')

    def test_another_pc_claim_prevents_duplicate_ai_calls(self):
        digest = runner.task_key(self.task).rsplit(':', 1)[1]
        inputs = runner.approved_input_fingerprint(self.root, self.task)
        runner.task_claim.begin(self.root, self.task['id'], digest, runner.collab.git,
                                fingerprint=inputs)
        with mock.patch.object(runner.collab, 'origin_is_expected', return_value=True), \
             mock.patch.object(runner.collab, 'relay') as relay:
            failed = {}
            runner.run_once(self.root, failed=failed)
            relay.assert_not_called()
        self.assertTrue(any('ABC-01' in key for key in failed))
        self.assertFalse(self.report.exists())

    def test_cache_files_are_ignored(self):
        cache = self.root / 'tools/ai-collab/__pycache__'
        cache.mkdir(parents=True)
        (cache / 'collab.cpython-310.pyc').write_bytes(b'\x00dummy')
        with mock.patch.object(runner.collab, 'origin_is_expected', return_value=True), \
             mock.patch.object(runner.collab, 'relay', return_value=('analysis', 'review')):
            self.assertEqual(runner.run_once(self.root), 1)
        self.assertEqual(git(self.root, 'status', '--porcelain'), '')


if __name__ == '__main__':
    unittest.main()
