"""Local-first projects and optional GitHub (requirements 5절 REPO-01..05, T-07/T-08)."""
import importlib.util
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
import dashboard  # noqa: E402
import explorer  # noqa: E402
import inbox  # noqa: E402
import workspace  # noqa: E402

spec = importlib.util.spec_from_file_location('runner_ws_test', HERE / 'runner.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def git(cwd, *args):
    return subprocess.run(['git', '-C', str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.state = self.base / 'state'
        self.state.mkdir()
        self.ws = self.base / 'ws'
        env = mock.patch.dict(os.environ, {'AI_COMMANDER_WORKSPACE': str(self.ws),
                                           'AI_MEM_RUNNER_STATE': str(self.state)})
        env.start()
        self.addCleanup(env.stop)


class LocalProjectTests(Base):
    def test_create_without_github(self):
        with mock.patch('projects.gh_exe', return_value=None):
            p = workspace.create(self.state, '웹툰-메모')
        path = Path(p['path'])
        self.assertEqual((p['name'], p['branch'], p['commits'], p['remote']), ('local:웹툰-메모', 'main', 1, ''))
        self.assertIn('.env', (path / '.gitignore').read_text('utf-8'))
        self.assertEqual([x['name'] for x in workspace.list_projects(self.state)], ['local:웹툰-메모'])
        roots = explorer.load(self.state)['roots']                     # shown in the explorer, read-only
        self.assertEqual((roots[0]['path'], roots[0]['write']), (str(self.ws), False))

    def test_never_overwrites_or_duplicates(self):
        workspace.create(self.state, 'a')
        with self.assertRaises(workspace.Refused):
            workspace.create(self.state, 'a')
        (self.ws / 'mine').mkdir()
        (self.ws / 'mine' / 'keep.txt').write_text('x', 'utf-8')
        with self.assertRaises(workspace.Refused):
            workspace.create(self.state, 'mine')
        self.assertEqual((self.ws / 'mine' / 'keep.txt').read_text('utf-8'), 'x')
        self.assertFalse((self.ws / 'mine' / '.git').exists())
        for bad in ('../x', '', '.hidden', 'a/b', 'x' * 61):
            with self.subTest(bad=bad), self.assertRaises(workspace.Refused):
                workspace.create(self.state, bad)

    def test_commit_history_and_restart(self):
        workspace.create(self.state, 'p')
        path = self.ws / 'p'
        self.assertFalse(workspace.commit(self.state, 'local:p', 'x')['committed'])
        (path / 'a.txt').write_text('hello', 'utf-8')
        (path / '.env').write_text('KEY=1', 'utf-8')                   # ignored by default rules
        out = workspace.commit(self.state, 'local:p', '첫 변경')
        self.assertEqual(out['files'], ['a.txt'])
        hist = workspace.history(self.state, 'local:p')
        self.assertEqual([h['subject'] for h in hist], ['첫 변경', 'AI Commander: new local project'])
        importlib_state = self.base / 'state2'                       # a fresh process / restart
        importlib_state.mkdir()
        self.assertEqual(workspace.list_projects(importlib_state)[0]['commits'], 2)

    def test_commit_refuses_secrets_and_large_files(self):
        workspace.create(self.state, 'p')
        path = self.ws / 'p'
        (path / 'notes.txt').write_text('token ghp_' + 'A' * 36, 'utf-8')
        with self.assertRaisesRegex(workspace.Refused, 'notes.txt'):
            workspace.commit(self.state, 'local:p', 'x')
        (path / 'notes.txt').unlink()
        (path / 'big.bin').write_bytes(b'0' * 2048)
        with mock.patch.object(workspace, 'MAX_FILE', 1024), self.assertRaisesRegex(workspace.Refused, '대형'):
            workspace.commit(self.state, 'local:p', 'x')
        self.assertEqual(workspace.scan(path, ['keys/id_rsa_old'])[0]['reason'], '비밀키·인증 파일 이름')
        self.assertEqual(int(git(path, 'rev-list', '--count', 'HEAD')), 1)   # nothing committed


class PublishTests(Base):
    def setUp(self):
        super().setUp()
        workspace.create(self.state, 'p')
        self.path = self.ws / 'p'
        (self.path / 'a.txt').write_text('a', 'utf-8')
        workspace.commit(self.state, 'local:p', 'a')

    def test_plan_first_private_default_public_needs_approval(self):
        with mock.patch('projects.github_state', return_value={'user': 'me'}), \
             mock.patch('subprocess.run', wraps=subprocess.run) as run:
            plan = workspace.publish(self.state, 'local:p', 'me/p-test')
        self.assertFalse(plan['confirmed'])
        self.assertEqual((plan['visibility'], plan['new_remote'], plan['file_count']), ('private', True, 3))
        self.assertFalse(any('gh' in str(c.args[0][0]) for c in run.call_args_list))   # nothing uploaded
        with self.assertRaisesRegex(workspace.Refused, '별도 승인'):
            workspace.publish(self.state, 'local:p', 'me/p-test', 'public', confirm=True)
        (self.path / 'b.txt').write_text('b', 'utf-8')
        with self.assertRaisesRegex(workspace.Refused, '커밋'):
            workspace.publish(self.state, 'local:p', 'me/p-test', confirm=True)

    def test_new_remote_via_gh_then_push_and_conflict_keeps_history(self):
        bare = self.base / 'remote.git'
        subprocess.run(['git', 'init', '-q', '--bare', str(bare)], check=True)
        git(bare, 'symbolic-ref', 'HEAD', 'refs/heads/main')
        fake = self.base / 'gh'
        fake.write_text('#!/bin/sh\n# fake gh repo create NAME --private --source DIR --remote origin --push\n'
                        f'git -C "$6" remote add origin "{bare}" && git -C "$6" push -q -u origin HEAD\n', 'utf-8')
        fake.chmod(0o755)
        if os.name == 'nt':
            self.skipTest('fake gh script needs a POSIX shell')
        out = workspace.publish(self.state, 'local:p', 'me/p-test', confirm=True, gh_exe=str(fake))
        self.assertTrue(out['confirmed'])
        self.assertEqual(git(bare, 'rev-parse', 'main'), git(self.path, 'rev-parse', 'HEAD'))
        # someone else pushes to the remote; our new local commit must not overwrite it
        other = self.base / 'other'
        subprocess.run(['git', 'clone', '-q', str(bare), str(other)], check=True)
        git(other, 'config', 'user.email', 'o@x'), git(other, 'config', 'user.name', 'o')
        (other / 'o.txt').write_text('o', 'utf-8')
        git(other, 'add', '.'), git(other, 'commit', '-q', '-m', 'other'), git(other, 'push', '-q')
        (self.path / 'c.txt').write_text('c', 'utf-8')
        workspace.commit(self.state, 'local:p', 'c')
        mine = git(self.path, 'rev-parse', 'HEAD')
        with self.assertRaisesRegex(workspace.Refused, '덮어쓰지 않습니다'):
            workspace.publish(self.state, 'local:p', confirm=True)
        self.assertEqual(git(self.path, 'rev-parse', 'HEAD'), mine)              # local history kept
        self.assertEqual(git(bare, 'log', '-1', '--format=%s', 'main'), 'other')  # remote not overwritten

    def test_missing_gh_is_explained(self):
        with mock.patch('projects.gh_exe', return_value=None), mock.patch('projects.github_state', return_value={}):
            with self.assertRaisesRegex(workspace.Refused, 'gh'):
                workspace.publish(self.state, 'local:p', 'me/p', confirm=True)


class IntegrationTests(Base):
    def test_inbox_and_runner_use_local_project_read_only(self):
        workspace.create(self.state, 'p')
        (self.ws / 'p' / 'main.py').write_text('print(1)\n', 'utf-8')
        workspace.commit(self.state, 'local:p', 'code')
        meta = inbox.submit(self.state, '구조 설명', 'gpt', [], project='local:p')
        self.assertEqual(meta['project'], 'local:p')
        with self.assertRaises(ValueError):
            inbox.submit(self.state, 'x', 'gpt', [], project='local:none')
        target = runner.source_target({'project': 'local:p'}, collab.BASE)
        self.assertEqual((target['repo'], target['write'], target['branch']), ('local:p', False, 'main'))
        with tempfile.TemporaryDirectory() as tmp:
            src = runner.checkout_github_source({'project': 'local:p'}, Path(tmp))
            self.assertTrue((src / 'main.py').is_file())
        with self.assertRaises(collab.Blocked):
            runner.source_target({'project': 'local:none'}, collab.BASE)


class LocalWriteTests(Base):
    """AI changes go into a local project only when allowed, only as a fast-forward."""
    def setUp(self):
        super().setUp()
        workspace.create(self.state, 'p')
        self.path = self.ws / 'p'

    def checkout(self, tmp):
        return runner.checkout_github_source({'project': 'local:p'}, Path(tmp))

    def implement(self, name='new.py', text='print(2)\n'):
        def fake(src, member, prompt, model, effort):
            (Path(src) / name).write_text(text, 'utf-8')
            return '구현함'
        return fake

    def test_default_off_then_apply_end_to_end(self):
        self.assertFalse(workspace.list_projects(self.state)[0]['write'])
        self.assertFalse(runner.source_target({'project': 'local:p'}, collab.BASE)['write'])
        workspace.set_write(self.state, 'local:p', True)
        target = runner.source_target({'project': 'local:p'}, collab.BASE)
        self.assertTrue(target['write'] and target['local'])
        import apply as applier
        with tempfile.TemporaryDirectory() as tmp:
            src = self.checkout(tmp)
            out = applier.apply_external(src, {'id': 'CHAT-9', 'goal': 'g'}, 'claude', 'final', 'local:p', 'main',
                                         implementer=self.implement(), tester=lambda s, f: (True, 'ok'),
                                         pusher=runner.local_pusher('local:p'))
        self.assertEqual(out['status'], 'applied', out)
        self.assertEqual((self.path / 'new.py').read_text('utf-8'), 'print(2)\n')
        self.assertEqual(git(self.path, 'rev-parse', 'HEAD'), out['commit'])
        self.assertEqual(git(self.path, 'log', '-1', '--format=%s'), 'ai-commander: CHAT-9 (claude)')
        self.assertIn(('project', 'write-on'), [(h['kind'], h['action']) for h in explorer.history(self.state)])

    def _clone_with_commit(self, tmp, name='x.py', text='x=1\n'):
        src = Path(tmp) / 'clone'
        subprocess.run(['git', 'clone', '-q', str(self.path), str(src)], check=True)
        git(src, 'config', 'user.email', 'a@b'), git(src, 'config', 'user.name', 'a')
        (src / name).write_text(text, 'utf-8')
        git(src, 'add', '-A'), git(src, 'commit', '-q', '-m', 'ai')
        return src

    def test_never_overwrites_user_work(self):
        workspace.set_write(self.state, 'local:p', True)
        before = git(self.path, 'rev-parse', 'HEAD')
        with tempfile.TemporaryDirectory() as tmp:
            src = self._clone_with_commit(tmp)
            (self.path / 'mine.txt').write_text('내 작업', 'utf-8')                 # uncommitted user work
            with self.assertRaisesRegex(workspace.Refused, '저장하지 않은 변경'):
                workspace.receive(self.state, 'local:p', src, 'main', ['x.py'])
            workspace.commit(self.state, 'local:p', '내 커밋')                       # user moved ahead
            with self.assertRaisesRegex(workspace.Refused, '새 커밋'):
                workspace.receive(self.state, 'local:p', src, 'main', ['x.py'])
        self.assertNotEqual(git(self.path, 'rev-parse', 'HEAD'), before)
        self.assertFalse((self.path / 'x.py').exists())
        self.assertEqual((self.path / 'mine.txt').read_text('utf-8'), '내 작업')

    def test_refused_when_off_or_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._clone_with_commit(tmp, 'k.txt', 'token ghp_' + 'C' * 36)
            with self.assertRaisesRegex(workspace.Refused, '꺼져'):
                workspace.receive(self.state, 'local:p', src, 'main', ['k.txt'])
            workspace.set_write(self.state, 'local:p', True)
            with self.assertRaisesRegex(workspace.Refused, 'k.txt'):
                workspace.receive(self.state, 'local:p', src, 'main', ['k.txt'])
        self.assertEqual(int(git(self.path, 'rev-list', '--count', 'HEAD')), 1)


class WorkspaceHttpTests(Base):
    def setUp(self):
        super().setUp()
        self.server = dashboard.DashboardServer(('127.0.0.1', 0), dashboard.make_handler(self.state))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}/api/workspace'

    def post(self, data, token=True):
        headers = {'Content-Type': 'application/json'}
        if token:
            headers['X-Conductor-Token'] = dashboard.TOKEN
        req = urllib.request.Request(self.url, data=json.dumps(data).encode(), headers=headers, method='POST')
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b'{}')

    def test_create_commit_history_plan(self):
        self.assertEqual(self.post({'op': 'create', 'name': 'p'}, token=False)[0], 403)
        code, p = self.post({'op': 'create', 'name': 'p'})
        self.assertEqual((code, p['name']), (200, 'local:p'))
        self.assertEqual(self.post({'op': 'create', 'name': 'p'})[0], 400)
        (self.ws / 'p' / 'a.txt').write_text('a', 'utf-8')
        self.assertTrue(self.post({'op': 'commit', 'name': 'local:p', 'message': 'm'})[1]['committed'])
        self.assertEqual(len(self.post({'op': 'history', 'name': 'local:p'})[1]['history']), 2)
        with mock.patch('projects.github_state', return_value={'user': 'me'}):
            plan = self.post({'op': 'publish', 'name': 'local:p'})[1]
        self.assertEqual((plan['confirmed'], plan['visibility'], plan['repo']), (False, 'private', 'me/p'))
        self.assertEqual(self.post({'op': 'nope'})[0], 400)
        self.assertTrue(self.post({'op': 'write', 'name': 'local:p', 'on': True})[1]['write'] is not None)
        self.assertTrue(workspace.writable(self.state, 'local:p'))


if __name__ == '__main__':
    unittest.main()
