"""Status board, runner-status mirror, dashboard server and Runner wiring."""
import importlib.util
import io
import json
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
import status  # noqa: E402
import dashboard  # noqa: E402
spec = importlib.util.spec_from_file_location('runner_status_test', HERE / 'runner.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def git(root, *args):
    cp = subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True)
    if cp.returncode:
        raise RuntimeError(cp.stderr)
    return cp.stdout.strip()


def clean_env():
    """Keep PATH/SYSTEMROOT so Git still runs (Windows), minus any real keys."""
    import os
    return {k: v for k, v in os.environ.items() if k not in collab.SECRET_KEYS}


class BoardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.board = status.StatusBoard(Path('.'), publish=False, directory=Path(self.tmp.name))

    def read(self):
        return json.loads(self.board.status_file.read_text('utf-8'))

    def history(self):
        return [json.loads(x) for x in self.board.history_file.read_text('utf-8').splitlines()]

    def test_task_lifecycle_updates_steps_agents_and_counts(self):
        task = {'id': 'T-1', 'goal': 'g', 'agent': 'claude'}
        self.board.start_task(task, ['approved', 'claude', 'gemini', 'publish'])
        self.board.step('claude', agent='claude')
        s = self.read()
        self.assertEqual([x['state'] for x in s['task']['steps']], ['done', 'active', 'pending', 'pending'])
        self.assertEqual(s['agents']['claude']['state'], 'working')
        self.board.step('gemini', agent='gemini')
        s = self.read()
        self.assertEqual(s['agents']['claude']['state'], 'idle')
        self.assertEqual(s['agents']['gemini']['state'], 'working')
        self.board.step('publish')
        self.board.end_task('published', 'reports/T-1.md')
        s = self.read()
        self.assertIsNone(s['task'])
        self.assertEqual(s['counts']['published'], 1)
        self.assertEqual(s['last_task']['outcome'], 'published')
        self.assertEqual(s['agents']['gemini']['state'], 'idle')
        self.assertEqual([e['event'] for e in self.history()],
                         ['task_start', 'step', 'step', 'step', 'task_published'])

    def test_outputs_attached_masked_and_kept_in_last_task(self):
        secret = 'github_pat_' + 'O' * 24
        self.board.start_task({'id': 'T-9', 'goal': '줄1\n줄2', 'agent': 'claude'},
                              ['approved', 'claude', 'gemini', 'publish'])
        self.board.set_output('claude', '분석 결과\n두 번째 줄 ' + secret)
        self.board.set_output('gemini', 'x' * 9000)
        s = self.read()
        self.assertEqual(s['task']['goal'], '줄1\n줄2')          # line breaks kept
        claude = s['task']['steps'][1]
        self.assertIn('두 번째 줄 ***', claude['output'])
        self.assertLessEqual(len(s['task']['steps'][2]['output']), status.OUTPUT_LIMIT)
        self.board.end_task('published')
        s = self.read()
        self.assertIn('분석 결과', s['last_task']['steps'][1]['output'])

    def test_gpt_and_exaone_marked_offline(self):
        s = self.read() if self.board.status_file.exists() else self.board.status
        self.assertEqual(s['agents']['gpt']['state'], 'offline')
        self.assertNotIn('exaone', s['agents'])

    def test_failure_is_recorded_and_masked(self):
        secret = 'github_pat_' + 'K' * 24
        self.board.start_task({'id': 'T-2', 'goal': 'x ' + secret}, ['approved', 'gemini'])
        self.board.end_task('failed', 'boom ' + secret)
        raw = self.board.status_file.read_text('utf-8') + self.board.history_file.read_text('utf-8')
        self.assertNotIn(secret, raw)
        s = self.read()
        self.assertEqual(s['counts']['failed'], 1)
        self.assertEqual(s['failed'][0]['task'], 'T-2')

    def test_long_detail_is_shortened(self):
        self.board.event('step', 'y' * 2000)
        self.assertLessEqual(len(self.history()[-1]['detail']), status.TEXT_LIMIT)

    def test_last_task_survives_restart(self):
        self.board.start_task({'id': 'K-1', 'goal': 'g'}, ['approved', 'gemini'])
        self.board.end_task('published')
        again = status.StatusBoard(Path('.'), publish=False, directory=Path(self.tmp.name))
        self.assertEqual(again.status['last_task']['id'], 'K-1')

    def test_recent_survives_restart(self):
        self.board.event('runner_start', 'a')
        again = status.StatusBoard(Path('.'), publish=False, directory=Path(self.tmp.name))
        self.assertEqual(again.status['recent'][0]['event'], 'runner_start')


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.remote = base / 'remote.git'
        subprocess.run(['git', 'init', '--bare', str(self.remote)], check=True, capture_output=True)
        self.root = base / 'project'
        self.root.mkdir()
        git(self.root, 'init', '-b', 'main')
        git(self.root, 'config', 'user.email', 't@example.invalid')
        git(self.root, 'config', 'user.name', 'T')
        (self.root / 'README.md').write_text('x\n', encoding='utf-8')
        git(self.root, 'add', 'README.md')
        git(self.root, 'commit', '-m', 'init')
        git(self.root, 'remote', 'add', 'origin', str(self.remote))
        git(self.root, 'push', '-q', 'origin', 'HEAD:refs/heads/main')
        self.board = status.StatusBoard(self.root, publish=True, directory=base / 'state')

    def test_mirror_branch_without_touching_main_or_worktree(self):
        main_before = git(self.remote, 'rev-parse', 'refs/heads/main')
        self.board.event('runner_start', 'hello', urgent=True)
        branch = git(self.remote, 'rev-parse', 'refs/heads/runner-status')
        files = git(self.remote, 'ls-tree', '--name-only', branch).split()
        status_json = git(self.remote, 'show', f'{branch}:status.json')
        self.assertNotIn('\r', status_json)  # no CRLF injected via stdin
        self.assertEqual(sorted(files), ['README.md', 'history.jsonl', 'status.json'])
        self.board.record('scores', {'subtask': 'S1', 'worker': 'gemini', 'accuracy': 4})
        self.assertEqual(git(self.remote, 'rev-parse', 'refs/heads/main'), main_before)
        self.assertEqual(git(self.root, 'status', '--porcelain'), '')
        self.assertEqual(git(self.root, 'rev-parse', '--abbrev-ref', 'HEAD'), 'main')
        hist = git(self.remote, 'show', f'{branch}:history.jsonl')
        self.assertIn('runner_start', hist)
        self.board.event('step', 'second', urgent=True)
        second = git(self.remote, 'rev-parse', 'refs/heads/runner-status')
        self.assertEqual(git(self.remote, 'rev-parse', f'{second}^'), branch)  # appended, not forced
        self.assertIn('scores.jsonl', git(self.remote, 'ls-tree', '--name-only', second).split())

    def test_quoted_example_in_ai_output_does_not_block_mirror(self):
        # 2026-11-18: `token: "abc"` became `token: \\"abc\\",` in JSON text and blocked every upload
        self.board.start_task({'id': 'T-Q', 'goal': 'g'}, ['approved', 'plan'])
        self.board.set_output('plan', '설정 예시: token: "abc", api_key = "x"')
        self.board.event('step', 'quoted', urgent=True)
        branch = git(self.remote, 'rev-parse', 'refs/heads/runner-status')
        self.assertIn('설정 예시', git(self.remote, 'show', f'{branch}:status.json'))

    def test_throttle_skips_non_urgent_events(self):
        self.board.event('a', urgent=True)
        first = git(self.remote, 'rev-parse', 'refs/heads/runner-status')
        self.board.event('b')  # within PUBLISH_MIN_SECONDS
        self.assertEqual(git(self.remote, 'rev-parse', 'refs/heads/runner-status'), first)
        self.board.flush(force=True)
        self.assertNotEqual(git(self.remote, 'rev-parse', 'refs/heads/runner-status'), first)

    def test_publish_failure_does_not_raise(self):
        git(self.root, 'remote', 'set-url', 'origin', str(Path(self.tmp.name) / 'missing.git'))
        with mock.patch('sys.stderr', new_callable=io.StringIO) as err:
            self.board.event('x', urgent=True)
        self.assertIn('runner-status publish skipped', err.getvalue())


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        board = status.StatusBoard(Path('.'), publish=False, directory=self.state)
        board.event('runner_start', 'hi')
        self.server = dashboard.DashboardServer(('127.0.0.1', 0), dashboard.make_handler(self.state))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f'http://127.0.0.1:{self.server.server_address[1]}'

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=5) as r:
            return r.status, r.headers, r.read().decode('utf-8')

    def test_page_and_apis(self):
        code, headers, body = self.get('/')
        self.assertEqual(code, 200)
        self.assertIn('AI커맨더', body)
        self.assertNotIn('__CONDUCTOR_TOKEN__', body)
        self.assertIn("default-src 'none'", headers['Content-Security-Policy'])
        code, _, body = self.get('/api/status')
        self.assertEqual(json.loads(body)['schema'], status.SCHEMA)
        code, _, body = self.get('/api/history?n=5')
        self.assertEqual(json.loads(body)[0]['event'], 'runner_start')

    def test_port_is_not_shared_and_instance_detected(self):
        port = self.server.server_address[1]
        with self.assertRaises(OSError):
            dashboard.DashboardServer(('127.0.0.1', port), dashboard.make_handler(self.state))
        self.assertTrue(dashboard.already_running('127.0.0.1', port))
        (self.state / 'dashboard.json').write_text(json.dumps({'url': self.base}), 'utf-8')
        with mock.patch.object(dashboard.status_board, 'state_dir', return_value=self.state), \
             mock.patch.object(dashboard, 'open_browser') as browser, \
             mock.patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(dashboard.main(['--open']), 0)
        self.assertIn('already running', out.getvalue())
        browser.assert_called_once_with(self.base)

    def test_free_port_chosen_and_recorded(self):
        captured = {}

        def fake_serve(server_self):
            captured['port'] = server_self.server_address[1]
            raise KeyboardInterrupt

        with mock.patch.object(dashboard.status_board, 'state_dir', return_value=self.state), \
             mock.patch.object(dashboard.DashboardServer, 'serve_forever', fake_serve), \
             mock.patch.object(dashboard, 'open_browser') as browser, \
             mock.patch('sys.stdout', new_callable=io.StringIO):
            (self.state / 'dashboard.json').unlink(missing_ok=True)
            self.assertEqual(dashboard.main(['--open']), 0)
        url = json.loads((self.state / 'dashboard.json').read_text('utf-8'))['url']
        self.assertEqual(url, f'http://127.0.0.1:{captured["port"]}')
        self.assertGreater(captured['port'], 0)
        browser.assert_called_once_with(url)

    def test_foreign_listener_reports_clear_error(self):
        import socket as s
        other = s.socket()
        other.bind(('127.0.0.1', 0))
        other.listen(1)
        self.addCleanup(other.close)
        port = other.getsockname()[1]
        with mock.patch.object(dashboard, 'already_running', return_value=False), \
             mock.patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(dashboard.main(['--port', str(port)]), 2)
        self.assertIn('used by another program', err.getvalue())

    def start_watch(self, grace=0.3, idle=600):
        for name, value in (('CLOSE_GRACE_SECONDS', grace), ('IDLE_SECONDS', idle)):
            patcher = mock.patch.object(dashboard, name, value)  # 3.10-compatible
            patcher.start()
            self.addCleanup(patcher.stop)
        t = threading.Thread(target=dashboard.watch_viewers, args=(self.server, 0.05), daemon=True)
        t.start()
        return t

    def bye(self):
        req = urllib.request.Request(self.base + '/api/bye', data=b'', method='POST')
        with urllib.request.urlopen(req, timeout=5) as r:
            self.assertEqual(r.status, 204)

    def test_closing_page_stops_server(self):
        self.get('/api/status')
        watcher = self.start_watch()
        self.bye()
        watcher.join(timeout=3)
        self.assertFalse(watcher.is_alive())

    def test_reload_cancels_stop(self):
        self.get('/api/status')
        watcher = self.start_watch(grace=0.6)
        self.bye()
        self.get('/api/status')  # page came back (reload)
        watcher.join(timeout=1.2)
        self.assertTrue(watcher.is_alive())

    def test_idle_after_viewer_stops_but_not_before_any_viewer(self):
        watcher = self.start_watch(idle=0.3)
        watcher.join(timeout=0.8)
        self.assertTrue(watcher.is_alive())  # nobody opened the page yet (server mode)
        self.get('/api/status')
        watcher.join(timeout=2)
        self.assertFalse(watcher.is_alive())

    def test_opens_app_window_when_browser_found(self):
        with mock.patch.object(dashboard, 'browser_candidates', return_value=['/x/chrome.exe']), \
             mock.patch.object(dashboard.os.path, 'isfile', return_value=True), \
             mock.patch.object(dashboard.subprocess, 'Popen') as popen:
            dashboard.open_browser('http://127.0.0.1:5')
        popen.assert_called_once_with(['/x/chrome.exe', '--app=http://127.0.0.1:5', '--new-window'])

    def test_page_version_endpoint(self):
        code, _, body = self.get('/api/page-version')
        self.assertEqual(code, 200)
        self.assertIn('-', json.loads(body)['v'])

    def test_read_only(self):
        req = urllib.request.Request(self.base + '/api/status', data=b'{}', method='POST')
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(caught.exception.code, 405)

    def test_missing_status_is_404_json(self):
        (self.state / 'status.json').unlink()
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.get('/api/status')
        self.assertEqual(caught.exception.code, 404)


class RunnerWiringTests(unittest.TestCase):
    def test_execute_path_reports_steps_to_board(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        board = status.StatusBoard(Path('.'), publish=False, directory=Path(tmp.name))
        task = {'id': 'W-1', 'status': 'approved', 'agent': 'claude', 'goal': 'g',
                'allowed_files': ['tools/ai-collab/reports/W-1.md']}

        def fake_execute(root, t, gemini_only=False):
            runner.board.start_task(t, ['approved', 'claude', 'gemini', 'publish'])
            runner.board.step('claude', agent='claude')
            raise collab.Blocked('Relay did not supply two review results')

        state = Path(tmp.name) / 'failed.json'
        with mock.patch.object(runner, 'board', board), \
             mock.patch.object(runner, 'state_path', return_value=state), \
             mock.patch.object(runner, 'sync_root', return_value='a' * 40), \
             mock.patch.object(runner, 'ready_tasks', return_value=[task]), \
             mock.patch.object(runner, 'execute_task', side_effect=fake_execute), \
             mock.patch('sys.stdout', new_callable=io.StringIO), \
             mock.patch('sys.stderr', new_callable=io.StringIO):
            runner.watch(Path('.'), 120, sleep=lambda s: None, max_cycles=1)
        s = json.loads(board.status_file.read_text('utf-8'))
        self.assertEqual(s['counts']['failed'], 1)
        self.assertEqual(s['runner']['state'], 'idle')
        events = [json.loads(x)['event'] for x in board.history_file.read_text('utf-8').splitlines()]
        self.assertEqual(events, ['task_start', 'step', 'task_failed'])

    def test_relay_progress_hook_called_in_order(self):
        calls = []
        with mock.patch.object(collab, 'check_remote'), \
             mock.patch.object(collab, 'changed_paths', return_value=set()), \
             mock.patch.object(collab, 'git', side_effect=lambda root, *a, **k: subprocess.CompletedProcess(
                 [], 0, 'abc\trefs/heads/main' if a[0] == 'ls-remote' else 'abc', '')), \
             mock.patch.object(collab, 'headless_cli', return_value='text'), \
             mock.patch('sys.stdout', new_callable=io.StringIO):
            collab.relay(Path('.'), {'id': 'R', 'agent': 'claude', 'status': 'approved', 'goal': 'g'},
                         reviewer='gemini', quiet=True, progress=lambda m, r: calls.append((m, r)))
        self.assertEqual(calls, [('claude', 'primary'), ('gemini', 'review')])


if __name__ == '__main__':
    unittest.main()


class MirrorAndSecretsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def test_drive_mirror_writes_txt_and_csv(self):
        mirror = self.base / 'drive' / 'runner-status'
        board = status.StatusBoard(self.base / 'repo', publish=False,
                                   directory=self.base / 'state', mirror_dir=mirror)
        board.start_task({'id': 'M-1', 'goal': '골프 통계 검토', 'agent': 'claude'},
                         ['approved', 'claude', 'gemini', 'publish'])
        board.step('claude', agent='claude', detail='claude 1차 분석')
        text = (mirror / 'status.txt').read_text('utf-8')
        self.assertIn('지시: 골프 통계 검토', text)
        self.assertIn('Claude(진행 중)', text)
        raw = (mirror / 'history.csv').read_bytes()
        self.assertTrue(raw.startswith(b'\xef\xbb\xbf'))  # BOM so Excel/Sheets read Korean
        rows = raw.decode('utf-8-sig').splitlines()
        self.assertEqual(rows[0], '시각,이벤트,수준,작업,AI,내용')
        self.assertIn('step', rows[1])  # newest first

    def test_mirror_inside_checkout_is_refused(self):
        repo = self.base / 'repo'
        repo.mkdir()
        with self.assertRaises(collab.Blocked):
            status.StatusBoard(repo, publish=False, directory=self.base / 's',
                               mirror_dir=repo / 'tools' / 'mirror')

    def test_mirror_never_contains_loaded_key(self):
        key = 'exa-' + 'Z' * 30
        with mock.patch.object(collab, '_LOADED_SECRETS', [key]):
            mirror = self.base / 'm'
            board = status.StatusBoard(self.base / 'repo', publish=False,
                                       directory=self.base / 'state', mirror_dir=mirror)
            board.event('cycle_error', 'HTTP 401 with key ' + key)
            for name in ('status.txt', 'history.csv'):
                self.assertNotIn(key, (mirror / name).read_text('utf-8-sig'))

    def make_secrets(self, body):
        folder = self.base / 'local'
        folder.mkdir()
        subprocess.run(['git', 'init', '-q', str(folder)], check=True)
        path = folder / 'secrets.local.env'
        path.write_text(body, encoding='utf-8')
        return folder, path

    def test_local_secrets_loaded_allowlisted_only_and_env_wins(self):
        _, path = self.make_secrets('# c\nEXAONE_API_KEY="exa-local-1234567890"\n'
                                    'OPENAI_API_KEY=sk-env-should-not-override\nOTHER=1\n')
        env = {**clean_env(), 'OPENAI_API_KEY': 'from-env-value'}
        with mock.patch.dict('os.environ', env, clear=True), \
             mock.patch.object(collab, '_LOADED_SECRETS', []):
            loaded = collab.load_local_secrets(path)
            import os
            self.assertEqual(loaded, ['EXAONE_API_KEY'])
            self.assertEqual(os.environ['EXAONE_API_KEY'], 'exa-local-1234567890')
            self.assertEqual(os.environ['OPENAI_API_KEY'], 'from-env-value')
            self.assertNotIn('OTHER', os.environ)
            self.assertEqual(collab.mask_secrets('k=exa-local-1234567890 ok'), 'k=*** ok')

    def test_tracked_secrets_file_is_refused(self):
        folder, path = self.make_secrets('EXAONE_API_KEY=exa-tracked-1234567890\n')
        subprocess.run(['git', '-C', str(folder), 'add', '-f', path.name], check=True)
        with mock.patch.dict('os.environ', clean_env(), clear=True), \
             mock.patch.object(collab, '_LOADED_SECRETS', []):
            with self.assertRaises(collab.Blocked):
                collab.load_local_secrets(path)

    def test_exaone_refuses_secrets_files(self):
        root = self.base / 'r'
        (root / 'tools').mkdir(parents=True)
        (root / 'tools' / 'secrets.local.env').write_text('x\n', encoding='utf-8')
        with self.assertRaisesRegex(collab.Blocked, 'secrets file'):
            collab.exaone_inputs(root, ['tools/secrets.local.env'])
