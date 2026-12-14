"""Project menu registry (CEO 2026-11-30): default read-only, write via confirmed checkbox,
GitHub list through gh sign-in, Runner commits menu changes and writes to external repos."""
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import apply as applier  # noqa: E402
import collab  # noqa: E402
import inbox  # noqa: E402
import projects  # noqa: E402

spec = importlib.util.spec_from_file_location('runner_projects', HERE / 'runner.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def git(root, *args):
    cp = subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True)
    if cp.returncode:
        raise RuntimeError(cp.stderr)
    return cp.stdout.strip()


def make_remote(base: Path, name: str, branch: str = 'main', files=None) -> Path:
    remote = base / f'{name}.git'
    subprocess.run(['git', 'init', '--bare', '-b', branch, str(remote)], check=True, capture_output=True)
    seed = base / f'{name}-seed'
    seed.mkdir()
    git(seed, 'init', '-b', branch)
    git(seed, 'config', 'user.email', 't@example.invalid')
    git(seed, 'config', 'user.name', 'T')
    for rel, text in (files or {'README.md': 'x\n'}).items():
        (seed / rel).parent.mkdir(parents=True, exist_ok=True)
        (seed / rel).write_text(text, 'utf-8')
    git(seed, 'add', '-A')
    git(seed, 'commit', '-qm', 'seed')
    git(seed, 'remote', 'add', 'origin', str(remote))
    git(seed, 'push', '-q', 'origin', f'HEAD:refs/heads/{branch}')
    return remote


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'repo'
        (self.root / 'tools/ai-collab').mkdir(parents=True)
        self.state = Path(self.tmp.name) / 'state'

    def test_seed_is_read_only_and_committed_file_matches(self):
        reg = projects.default_registry()
        self.assertEqual(set(reg['projects']), set(projects.SEED))
        self.assertTrue(all(e['read'] and not e['write'] for e in reg['projects'].values()))
        committed = projects.load(HERE.parents[1])
        raw = json.loads((HERE.parents[1] / projects.REGISTRY).read_text('utf-8'))
        self.assertEqual(committed, projects._clean(raw))
        self.assertTrue(all(e['read'] for e in committed['projects'].values() if e['write']))
        self.assertFalse(committed['projects'].get('example-user/demo-app', {}).get('write', False))

    def test_missing_or_broken_registry_falls_back_to_read_only_seed(self):
        self.assertEqual(projects.load(self.root), projects.default_registry())
        (self.root / projects.REGISTRY).write_text('{broken', 'utf-8')
        self.assertEqual(projects.load(self.root), projects.default_registry())

    def test_unregistered_repo_is_read_only_default_branch(self):
        got = projects.effective(self.root, 'example-user/DemoApp', branch_lookup=lambda r: 'main')
        self.assertEqual(got, {'repo': 'example-user/DemoApp', 'branch': 'main', 'read': True, 'write': False})

    def test_queue_validation(self):
        with self.assertRaises(ValueError):
            projects.queue_change(self.state, {'repo': '../evil', 'write': True})
        with self.assertRaises(ValueError):
            projects.queue_change(self.state, {'repo': collab.REPO, 'write': True})
        with self.assertRaises(ValueError):
            projects.queue_change(self.state, {'repo': 'example-user/DemoApp', 'write': 'yes'})
        with self.assertRaises(ValueError):
            projects.queue_change(self.state, {'repo': 'example-user/DemoApp', 'branch': '-x'})
        with self.assertRaises(ValueError):
            projects.queue_change(self.state, {'repo': 'example-user/DemoApp'})
        on = projects.queue_change(self.state, {'repo': 'example-user/DemoApp', 'write': True})
        self.assertTrue(on['read'])                       # write implies read
        off = projects.queue_change(self.state, {'repo': 'example-user/DemoApp', 'read': False})
        self.assertFalse(off['write'])                    # read off turns write off
        self.assertEqual(len(projects.read_pending(self.state)), 2)
        self.assertTrue((self.state / 'wake').exists())

    def test_merge_and_drop_keep_later_clicks(self):
        a = projects.queue_change(self.state, {'repo': 'example-user/DemoApp', 'write': True})
        merged = projects.merge(projects.load(self.root), [a], by='PC')
        self.assertEqual(merged['projects']['example-user/DemoApp']['write'], True)
        self.assertEqual(merged['projects']['example-user/DemoApp']['by'], 'PC')
        b = projects.queue_change(self.state, {'repo': 'example-user/DemoApp', 'branch': 'dev'})
        projects.drop_pending(self.state, [a])
        self.assertEqual(projects.read_pending(self.state), [b])

    def test_view_orders_current_then_registered_then_recent(self):
        repos = {'github': {'logged_in': True}, 'repos': [
            {'name': 'example-user/Zed', 'pushed': '2026-11-30T09:00:00Z', 'default_branch': 'main'},
            {'name': collab.REPO, 'pushed': '2026-11-30T08:00:00Z', 'default_branch': 'main'},
            {'name': 'example-user/TAI', 'pushed': '2026-01-01T00:00:00Z', 'default_branch': 'main'},
            {'name': 'example-user/Old', 'pushed': '2025-01-01T00:00:00Z', 'default_branch': 'main'}]}
        reg = self.root / projects.REGISTRY
        reg.parent.mkdir(parents=True, exist_ok=True)
        reg.write_text(json.dumps({'schema': 1, 'projects': {
            'example-user/TAI': {'branch': 'dev', 'read': True, 'write': False}}}), 'utf-8')
        projects.queue_change(self.state, {'repo': 'example-user/Zed', 'write': True})
        items = projects.view(self.root, self.state, repos)['items']
        self.assertTrue(items[0]['current'])
        names = [i['name'] for i in items]
        self.assertLess(names.index('example-user/TAI'), names.index('example-user/Old'))
        zed = next(i for i in items if i['name'] == 'example-user/Zed')
        self.assertTrue(zed['write'] and zed['pending'])
        tai = next(i for i in items if i['name'] == 'example-user/TAI')
        self.assertEqual(tai['branch'], 'dev')            # registry branch beats default branch
        self.assertFalse(tai['write'])

    def test_ai_auto_apply_may_never_edit_the_registry(self):
        self.assertFalse(applier.path_allowed(projects.REGISTRY))
        self.assertTrue(applier.path_allowed('tools/ai-collab/runner.py'))


class GitHubCliTests(unittest.TestCase):
    def test_not_installed_gives_install_hint_and_no_login(self):
        with mock.patch.object(projects, 'gh_exe', return_value=None):
            self.assertFalse(projects.github_state()['installed'])
            self.assertEqual(projects.start_login()['reason'], 'not_installed')

    def test_logged_out_lists_nothing(self):
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(projects, 'gh_exe', return_value='gh'), \
             mock.patch.object(projects.subprocess, 'run',
                               return_value=subprocess.CompletedProcess([], 1, '', 'not logged in')):
            data = projects.list_repos(Path(td), refresh=True)
        self.assertFalse(data['github']['logged_in'])
        self.assertEqual(data['repos'], [])

    def test_repo_list_parsed_cached_archived_skipped(self):
        rows = [{'nameWithOwner': 'example-user/DemoApp', 'isPrivate': True, 'isArchived': False,
                 'defaultBranchRef': {'name': 'main'}, 'pushedAt': '2026-11-30T07:56:25Z', 'description': '수족관'},
                {'nameWithOwner': 'example-user/Old', 'isArchived': True, 'defaultBranchRef': {'name': 'main'}},
                {'nameWithOwner': 'bad name', 'isArchived': False}]
        def run(cmd, **kw):
            if cmd[1:3] == ['auth', 'status']:
                return subprocess.CompletedProcess(cmd, 0, '', 'Logged in')
            if cmd[1:3] == ['api', 'user']:
                return subprocess.CompletedProcess(cmd, 0, 'example-user\n', '')
            if cmd[1:3] == ['repo', 'list']:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(rows), '')
            raise AssertionError(cmd)
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(projects, 'gh_exe', return_value='gh'), \
             mock.patch.object(projects.subprocess, 'run', side_effect=run) as called:
            data = projects.list_repos(Path(td), refresh=True)
            again = projects.list_repos(Path(td))          # served from the 10-minute cache
            self.assertEqual(called.call_count, 3)
        self.assertEqual([r['name'] for r in data['repos']], ['example-user/DemoApp'])
        self.assertEqual(again['repos'], data['repos'])
        self.assertEqual(data['github']['user'], 'example-user')
        self.assertNotIn('token', json.dumps(data).lower())

    def test_gh_found_in_install_folder_when_not_on_path(self):
        with tempfile.TemporaryDirectory() as td:
            exe = Path(td) / 'gh.exe'
            exe.write_text('')
            with mock.patch.object(projects.shutil, 'which', return_value=None), \
                 mock.patch.object(projects, '_registry_path', return_value=[]), \
                 mock.patch.object(projects, '_gh_candidates', return_value=['/nope/gh.exe', str(exe)]), \
                 mock.patch.dict(projects.os.environ, {'PATH': '/bin'}):
                self.assertEqual(projects.gh_exe(), str(exe))
                self.assertIn(td, projects.os.environ['PATH'])

    def test_gh_found_on_fresh_registry_path(self):
        def which(name, path=None):
            return 'C:/GH/gh.exe' if path and 'C:/GH' in path else None
        with mock.patch.object(projects.shutil, 'which', side_effect=which), \
             mock.patch.object(projects, '_registry_path', return_value=['C:/GH']), \
             mock.patch.dict(projects.os.environ, {'PATH': '/bin'}):
            self.assertEqual(projects.gh_exe(), 'C:/GH/gh.exe')

    def test_state_tells_not_logged_in_from_other_errors(self):
        def state(stderr):
            with mock.patch.object(projects, 'gh_exe', return_value='gh'), \
                 mock.patch.object(projects.subprocess, 'run',
                                   return_value=subprocess.CompletedProcess([], 1, '', stderr)):
                return projects.github_state()
        self.assertEqual(state('You are not logged into any GitHub hosts. Run gh auth login')['reason'],
                         'not_logged_in')
        bad = state('error connecting to api.github.com')
        self.assertEqual((bad['installed'], bad['logged_in'], bad['reason']), (True, False, 'error'))
        self.assertIn('api.github.com', bad['detail'])
        with mock.patch.object(projects, 'gh_exe', return_value=None):
            self.assertEqual(projects.github_state()['reason'], 'not_installed')

    def test_missing_gh_is_not_cached(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(projects, 'gh_exe', return_value=None):
                self.assertFalse(projects.list_repos(Path(td))['github']['installed'])
            with mock.patch.object(projects, 'gh_exe', return_value='gh'), \
                 mock.patch.object(projects.subprocess, 'run',
                                   return_value=subprocess.CompletedProcess([], 1, '', 'not logged in')):
                data = projects.list_repos(Path(td))          # no refresh flag: still re-checked
            self.assertTrue(data['github']['installed'])
            self.assertEqual(data['github']['reason'], 'not_logged_in')

    def test_login_opens_official_web_flow_on_windows(self):
        with mock.patch.object(projects, 'gh_exe', return_value='C:/gh.exe'), \
             mock.patch.object(projects.sys, 'platform', 'win32'), \
             mock.patch.object(projects.subprocess, 'Popen') as popen:
            self.assertTrue(projects.start_login()['started'])
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd[:2], ['cmd', '/c'])
        self.assertIn('--web', cmd)
        self.assertIn('auth', cmd)


class TaskTargetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'tools/ai-collab').mkdir(parents=True)

    def write_registry(self, entries):
        reg = projects.default_registry()
        reg['projects'].update(entries)
        (self.root / projects.REGISTRY).write_text(projects.dump(reg), 'utf-8')

    def test_chosen_project_wins_and_current_repo_is_default(self):
        self.write_registry({'example-user/DemoApp': {'branch': 'dev', 'read': True, 'write': True}})
        got = runner.source_target({'goal': '데모 오류', 'project': 'example-user/DemoApp'}, self.root)
        self.assertEqual(got, {'repo': 'example-user/DemoApp', 'branch': 'dev', 'read': True, 'write': True})
        self.assertIsNone(runner.source_target({'goal': 'x', 'project': collab.REPO}, self.root))
        self.assertIsNone(runner.source_target({'goal': '설정 화면 검토'}, self.root))

    def test_switched_off_project_is_blocked(self):
        self.write_registry({'example-user/DemoApp': {'branch': 'dev', 'read': False, 'write': False}})
        with self.assertRaisesRegex(collab.Blocked, '읽기 꺼짐'):
            runner.source_target({'goal': 'x', 'project': 'example-user/DemoApp'}, self.root)

    def test_keyword_route_uses_registry_branch(self):
        self.write_registry({'example/app-two': {'branch': 'feature', 'read': True, 'write': False}})
        got = runner.source_target({'goal': 'example/app-two 모델 검증'}, self.root)
        self.assertEqual((got['repo'], got['branch'], got['write']), ('example/app-two', 'feature', False))
        self.assertIsNone(runner.source_target({'goal': 'app-two 모델 검증'}, self.root))

    def test_write_project_gets_full_checkout_read_only_gets_sparse(self):
        self.write_registry({'example-user/DemoApp': {'branch': 'dev', 'read': True, 'write': True},
                             'example-user/Other': {'branch': 'main', 'read': True, 'write': False}})
        for name, expect in (('example-user/DemoApp', 1), ('example-user/Other', 3)):
            commands = []
            def done(cmd, **kw):
                commands.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, '', '')
            with tempfile.TemporaryDirectory() as td, \
                 mock.patch.object(runner.collab.subprocess, 'run', side_effect=done), \
                 mock.patch('sys.stdout', new_callable=io.StringIO):
                runner.checkout_github_source({'goal': 'g', 'project': name}, Path(td), self.root)
            self.assertEqual(len(commands), expect)
            self.assertIn(f'https://github.com/{name}.git', commands[0])
            if expect == 1:
                self.assertNotIn('--no-checkout', commands[0])
                self.assertTrue(runner.SOURCE_TARGET['write'])
            else:
                self.assertIn('--no-checkout', commands[0])
                self.assertFalse(runner.SOURCE_TARGET['write'])

    def test_inbox_task_carries_project_and_schema_validates(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td)
            meta = inbox.submit(state, '수족관 물고기 개선', 'gpt', [], project='example-user/DemoApp')
            task = inbox.task_for(meta)
            self.assertEqual(task['project'], 'example-user/DemoApp')
            plain = inbox.task_for(inbox.submit(state, '현재 저장소', 'gpt', [], project=collab.REPO))
            self.assertNotIn('project', plain)
            with self.assertRaises(ValueError):
                inbox.submit(state, 'x', 'gpt', [], project='a/b/c')
            tdir = state / 'repo' / collab.TASK_DIR
            tdir.mkdir(parents=True)
            (tdir / f'{task["id"]}.json').write_text(json.dumps(task), 'utf-8')
            self.assertEqual(collab.load_task(state / 'repo', task['id'])['project'], 'example-user/DemoApp')
            bad = dict(task, project='../x')
            (tdir / f'{task["id"]}.json').write_text(json.dumps(bad), 'utf-8')
            with self.assertRaisesRegex(collab.Blocked, 'owner/repository'):
                collab.load_task(state / 'repo', task['id'])


class ExternalApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.remote = make_remote(base, 'demoapp', 'dev', {'prototype/a.html': '<p>1</p>\n', 'app.py': 'x = 1\n'})
        self.src = base / 'src'
        subprocess.run(['git', 'clone', '-q', '--depth', '1', '--branch', 'dev', str(self.remote), str(self.src)],
                       check=True, capture_output=True)
        self.ident = base / 'ident'
        self.ident.mkdir()
        git(self.ident, 'init', '-q')
        git(self.ident, 'config', 'user.email', 'runner@example.invalid')
        git(self.ident, 'config', 'user.name', 'Runner')
        self.task = {'id': 'CHAT_TEST', 'goal': '물고기 개선'}

    def test_verified_change_is_committed_and_pushed_to_selected_branch(self):
        def implementer(work, member, prompt, model, effort):
            self.assertIn('example-user/DemoApp (dev 브랜치)', prompt)
            (work / 'prototype/a.html').write_text('<p>2</p>\n', 'utf-8')
            (work / 'docs').mkdir()
            (work / 'docs/CHANGELOG.md').write_text('v0.2\n', 'utf-8')
            return '물고기 체형 수정'
        out = applier.apply_external(self.src, self.task, 'claude', 'final', 'example-user/DemoApp', 'dev',
                                     identity_from=self.ident, implementer=implementer)
        self.assertEqual(out['status'], 'applied', out)
        self.assertEqual(out['files'], ['docs/CHANGELOG.md', 'prototype/a.html'])
        self.assertEqual(out['external'], 'example-user/DemoApp')
        self.assertEqual(git(self.remote, 'rev-parse', 'refs/heads/dev'), out['commit'])
        self.assertEqual(git(self.remote, 'log', '-1', '--format=%an', 'dev'), 'Runner')
        self.assertIn('CHAT_TEST', git(self.remote, 'log', '-1', '--format=%s', 'dev'))

    def test_secret_like_file_or_syntax_error_is_discarded(self):
        def secret(work, *a):
            (work / 'secrets.env').write_text('A=1\n', 'utf-8')
            return ''
        out = applier.apply_external(self.src, self.task, 'claude', 'f', 'example-user/DemoApp', 'dev',
                                     implementer=secret)
        self.assertEqual(out['status'], 'discarded')
        def broken(work, *a):
            (work / 'app.py').write_text('def (:\n', 'utf-8')
            return ''
        before = git(self.remote, 'rev-parse', 'refs/heads/dev')
        out = applier.apply_external(self.src, self.task, 'claude', 'f', 'example-user/DemoApp', 'dev',
                                     implementer=broken)
        self.assertEqual(out['status'], 'discarded')
        self.assertIn('문법 검사', out['note'])
        self.assertEqual(git(self.remote, 'rev-parse', 'refs/heads/dev'), before)

    def test_branch_moved_meanwhile_replays_commit(self):
        other = Path(self.tmp.name) / 'other'
        subprocess.run(['git', 'clone', '-q', '--branch', 'dev', str(self.remote), str(other)],
                       check=True, capture_output=True)
        git(other, 'config', 'user.email', 'o@example.invalid')
        git(other, 'config', 'user.name', 'O')
        (other / 'STATUS.md').write_text('other\n', 'utf-8')
        git(other, 'add', '-A')
        git(other, 'commit', '-qm', 'other session')
        git(other, 'push', '-q', 'origin', 'HEAD:refs/heads/dev')
        def implementer(work, *a):
            (work / 'prototype/a.html').write_text('<p>3</p>\n', 'utf-8')
            return ''
        out = applier.apply_external(self.src, self.task, 'claude', 'f', 'example-user/DemoApp', 'dev',
                                     identity_from=self.ident, implementer=implementer)
        self.assertEqual(out['status'], 'applied', out)
        files = git(self.remote, 'ls-tree', '-r', '--name-only', 'dev')
        self.assertIn('STATUS.md', files)                 # the other session's commit kept
        self.assertEqual(git(self.remote, 'show', 'dev:prototype/a.html'), '<p>3</p>')


class RunnerMenuCommitTests(unittest.TestCase):
    def test_menu_change_committed_to_main_and_pending_cleared(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            remote = make_remote(base, 'aimem', 'main', {'tools/ai-collab/projects.json':
                                                         projects.dump(projects.default_registry())})
            root = base / 'root'
            subprocess.run(['git', 'clone', '-q', str(remote), str(root)], check=True, capture_output=True)
            git(root, 'config', 'user.email', 'r@example.invalid')
            git(root, 'config', 'user.name', 'R')
            state = base / 'state'
            projects.queue_change(state, {'repo': 'example-user/DemoApp', 'write': True})
            projects.queue_change(state, {'repo': 'example-user/DemoApp', 'branch': 'dev'})
            board = mock.Mock()
            with mock.patch.object(runner.collab, 'origin_is_expected', return_value=True), \
                 mock.patch.object(runner, 'board', board), \
                 mock.patch('sys.stdout', new_callable=io.StringIO):
                self.assertEqual(runner.commit_project_changes(root, state), 2)
            self.assertEqual(projects.read_pending(state), [])
            saved = json.loads(git(remote, 'show', 'main:tools/ai-collab/projects.json'))
            entry = saved['projects']['example-user/DemoApp']
            self.assertEqual((entry['read'], entry['write'], entry['branch']), (True, True, 'dev'))
            self.assertIn('projects: menu change', git(remote, 'log', '-1', '--format=%s', 'main'))
            self.assertEqual(git(root, 'rev-parse', 'HEAD'), git(remote, 'rev-parse', 'main'))


if __name__ == '__main__':
    unittest.main()
