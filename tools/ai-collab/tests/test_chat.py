"""Dashboard chat -> inbox -> task (Runner is the only Git writer), toggles, direct answers."""
import base64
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
sys.path.insert(0, str(Path(__file__).resolve().parent))
import collab  # noqa: E402
import dashboard  # noqa: E402
import inbox  # noqa: E402
import orchestrator  # noqa: E402
import status  # noqa: E402
spec = importlib.util.spec_from_file_location('runner_chat_test', HERE / 'runner.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
PNG = base64.b64encode(b'\x89PNG\r\n\x1a\n' + b'0' * 64).decode()


class InboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)

    def test_submit_stores_request_files_log_and_wake(self):
        meta = inbox.submit(self.state, '이 화면 고쳐줘', 'claude', [{'name': '스크린샷 1.png', 'data': PNG}])
        folder = inbox.inbox_dir(self.state) / meta['id']
        self.assertEqual(meta['files'], ['01-1.png'])   # unsafe characters removed, numbered
        self.assertTrue((folder / 'files' / '01-1.png').is_file())
        self.assertTrue((self.state / 'wake').exists())
        log = [json.loads(x) for x in inbox.conversation_file(self.state).read_text('utf-8').splitlines()]
        self.assertEqual(log[0]['kind'], 'request')

    def test_rejects_bad_input(self):
        bad = [('', 'gpt', []), ('x', 'kilo', []), ('x', 'gpt', [{'name': 'a.exe', 'data': PNG}]),
               ('x', 'gpt', [{'name': 'a.png', 'data': '!!notbase64'}]),
               ('token ghp_' + 'A' * 30, 'gpt', [])]
        for text, head, files in bad:
            with self.subTest(text=text[:10], head=head), self.assertRaises(ValueError):
                inbox.submit(self.state, text, head, files)

    def test_verifier_choice(self):
        inbox.submit(self.state, 'x', 'gemini', [], verifier='gpt')       # Gemini may head (2026-12-06)
        for ver in ('gpt', 'kilo'):
            with self.subTest(ver=ver), self.assertRaises(ValueError):
                inbox.submit(self.state, 'x', 'gpt', [], verifier=ver)
        t = inbox.task_for({'id': '20261206-130000-ab12', 'text': 'q', 'head': 'gemini',
                            'verifier': 'gpt', 'files': []})
        self.assertEqual(t['roles'], {'head': 'gemini', 'verifier': 'gpt'})

    def test_task_for_builds_valid_approved_task(self):
        meta = {'id': '20261117-130000-ab12', 'text': '질문', 'head': 'gpt', 'files': ['01-a.png']}
        t = inbox.task_for(meta)
        self.assertEqual((t['status'], t['agent'], t['roles']), ('approved', 'gemini', {'head': 'gpt'}))
        self.assertEqual(t['attachments'], [f'{collab.INBOX_DIR}/{t["id"]}/01-a.png'])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / collab.TASK_DIR).mkdir(parents=True)
            (root / collab.TASK_DIR / f'{t["id"]}.json').write_text(json.dumps(t), 'utf-8')
            self.assertEqual(collab.load_task(root, t['id'])['request'], meta['id'])

    def test_attachments_outside_inbox_rejected(self):
        t = inbox.task_for({'id': '20261117-130000-ab12', 'text': 'q', 'head': 'gpt', 'files': []})
        t['attachments'] = ['tools/ai-collab/collab.py']
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / collab.TASK_DIR).mkdir(parents=True)
            (root / collab.TASK_DIR / f'{t["id"]}.json').write_text(json.dumps(t), 'utf-8')
            with self.assertRaises(collab.Blocked):
                collab.load_task(root, t['id'])


class DashboardWriteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.server = dashboard.DashboardServer(('127.0.0.1', 0), dashboard.make_handler(self.state))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f'http://127.0.0.1:{self.server.server_address[1]}'

    def post(self, path, data, token=True, host=None, origin=None):
        headers = {'Content-Type': 'application/json'}
        if token:
            headers['X-Conductor-Token'] = dashboard.TOKEN
        if host:
            headers['Host'] = host
        if origin:
            headers['Origin'] = origin
        req = urllib.request.Request(self.base + path, data=json.dumps(data).encode(), headers=headers, method='POST')
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b'{}')

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=5) as r:
            return json.loads(r.read())

    def test_kilo_toggle_public_submit_and_fixed_model(self):
        self.assertFalse(self.get('/api/insights')['enabled']['kilo'])           # off by default
        self.assertEqual(self.post('/api/agents', {'member': 'kilo', 'enabled': True})[0], 200)
        self.assertTrue(self.get('/api/insights')['enabled']['kilo'])
        self.assertEqual(self.post('/api/agents', {'member': 'kilo', 'model': 'x'})[0], 400)
        code, data = self.post('/api/submit', {'text': '사업 문안', 'head': 'gpt', 'public': True})
        self.assertEqual(code, 200)
        meta = json.loads((self.state / 'inbox' / f'{data["request"]}.json').read_text('utf-8')) \
            if (self.state / 'inbox' / f'{data["request"]}.json').exists() else None
        req = [json.loads(x) for x in inbox.conversation_file(self.state).read_text('utf-8').splitlines()][-1]
        self.assertTrue(req['public'])

    def test_hot_reload_keeps_port_and_token(self):
        port = self.server.server_address[1]
        with mock.patch('sys.stdout', new_callable=io.StringIO):
            self.assertTrue(dashboard.hot_reload(self.server, self.state, 1))
        self.assertEqual(self.server.server_address[1], port)
        self.assertEqual(self.post('/api/ui', {'theme': 'dark'})[0], 200)     # old token still accepted
        self.assertEqual(self.get('/api/ui')['theme'], 'dark')

    def test_stop_retry_head_controls(self):
        import control
        self.assertEqual(self.post('/api/cancel', {'task': 'CHAT-9'}, token=False)[0], 403)
        self.assertEqual(self.post('/api/cancel', {'task': 'CHAT-9'})[0], 200)
        self.assertTrue(control.cancel_requested(self.state, 'CHAT-9'))
        self.assertEqual(self.post('/api/head', {'task': 'CHAT-9', 'head': 'gpt'})[0], 200)
        self.assertEqual(control.head_override(self.state, 'CHAT-9'), 'gpt')
        self.assertEqual(self.post('/api/head', {'task': 'CHAT-9', 'head': 'exaone'})[0], 400)
        self.assertEqual(self.post('/api/retry', {'task': 'CHAT-9'})[0], 200)
        self.assertEqual(control.take_retries(self.state), ['CHAT-9'])
        self.assertEqual(self.post('/api/cancel', {'task': 'bad id'})[0], 400)

    def test_cancel_pending_request_without_creating_git_task(self):
        import control
        meta = inbox.submit(self.state, '대기 작업 취소 시험', 'gpt', [])
        task_id = inbox.task_for(meta)['id']
        code, body = self.post('/api/cancel', {'request': meta['id']})
        self.assertEqual((code, body['ok']), (200, True))
        self.assertTrue(control.cancel_requested(self.state, task_id))
        self.assertEqual(self.post('/api/cancel', {'request': meta['id']})[0], 200)
        self.assertEqual(len([x for x in self.get('/api/conversation')
                              if x.get('kind') == 'cancel_requested']), 1)
        with mock.patch.object(runner.status_board, 'legacy_state_dir', return_value=self.state), \
             mock.patch.object(runner, 'isolated_clone', side_effect=AssertionError('must not clone')):
            self.assertEqual(runner.ingest_inbox(self.state, self.state), 0)
        self.assertFalse((self.state / 'inbox' / meta['id'] / 'request.json').exists())
        self.assertTrue((self.state / 'inbox' / 'done' / meta['id'] / 'request.json').exists())
        self.assertFalse(control.cancel_requested(self.state, task_id))
        self.assertEqual(len([x for x in self.get('/api/conversation')
                              if x.get('kind') == 'cancelled' and x.get('task') == task_id]), 1)

    def test_preexisting_cancel_file_is_visible_after_dashboard_reload(self):
        import control
        meta = inbox.submit(self.state, '이전 중지 요청 복원', 'gpt', [])
        task_id = inbox.task_for(meta)['id']
        inbox.log(self.state, {'kind': 'accepted', 'request': meta['id'], 'task': task_id})
        control.request_cancel(self.state, task_id)
        msgs = self.get('/api/conversation')
        self.assertTrue(any(m.get('kind') == 'cancel_requested' and
                            m.get('request') == meta['id'] for m in msgs))
        # GET must not mutate the saved conversation.
        self.assertFalse(any(json.loads(line).get('kind') == 'cancel_requested'
                             for line in inbox.conversation_file(self.state).read_text('utf-8').splitlines()))

    def test_cancel_accepted_request_records_immediate_ack_once(self):
        import control
        meta = inbox.submit(self.state, '실행 전 중지 시험', 'gpt', [])
        task_id = inbox.task_for(meta)['id']
        inbox.log(self.state, {'kind': 'accepted', 'request': meta['id'], 'task': task_id})
        self.assertEqual(self.post('/api/cancel', {'task': task_id, 'request': meta['id']})[0], 200)
        self.assertEqual(self.post('/api/cancel', {'task': task_id, 'request': meta['id']})[0], 200)
        self.assertTrue(control.cancel_requested(self.state, task_id))
        self.assertEqual(len([x for x in self.get('/api/conversation')
                              if x.get('kind') == 'cancel_requested' and x.get('request') == meta['id']]), 1)

    def test_cancel_write_failure_rejects_ack(self):
        import control
        task_id = 'CHAT_20261118_220621_9C92'
        with mock.patch.object(control, '_write', return_value=False):
            code, body = self.post('/api/cancel', {'task': task_id})
        self.assertEqual(code, 400)
        self.assertIn('저장하지 못했습니다', body['error'])
        self.assertFalse(control.cancel_requested(self.state, task_id))
        self.assertFalse(any(x.get('kind') == 'cancel_requested'
                             for x in self.get('/api/conversation')))

    def test_cancel_rejects_invalid_request_and_task_mismatch(self):
        self.assertEqual(self.post('/api/cancel', {'request': '../secret'})[0], 400)
        self.assertEqual(self.post('/api/cancel', {'request': '20261118-220621-abcd'})[0], 400)
        self.assertEqual(self.post('/api/cancel', {
            'task': 'CHAT_wrong', 'request': '20261118-220621-abcd'})[0], 400)

    def test_tailnet_cancel_preserves_token_and_origin_checks(self):
        import control
        tailnet = 'https://my-pc.tailnet-example.ts.net'
        host = 'my-pc.tailnet-example.ts.net'
        self.server.tailnet_origin = tailnet
        data = {'task': 'CHAT_20261118_220621_9C92'}
        self.assertEqual(self.post('/api/cancel', data, token=False, host=host, origin=tailnet)[0], 403)
        self.assertEqual(self.post('/api/cancel', data, host=host, origin='https://evil.ts.net')[0], 403)
        self.assertEqual(self.post('/api/cancel', data, host=host, origin=tailnet)[0], 200)
        self.assertTrue(control.cancel_requested(self.state, data['task']))

    def test_insights_explain_failures_and_quota(self):
        import control
        (self.state / 'failed.json').write_text(json.dumps(
            {'CHAT-9:abc': "2026-11-17T16:15:54+09:00 [WinError 5] 'status.tmp'"}), 'utf-8')
        control.quota_block(self.state, 'gemini', 'Resets in 3h')
        data = self.get('/api/insights')
        self.assertEqual(data['failed'][0]['task'], 'CHAT-9')
        self.assertEqual(data['failed'][0]['title'], 'PC 파일 잠금')
        self.assertIn('gemini', data['quota'])
        self.assertEqual(self.post('/api/quota-clear', {'member': 'gemini'})[0], 200)
        self.assertEqual(self.get('/api/insights')['quota'], {})

    def test_ui_layout_saved_and_read_back(self):
        self.assertEqual(self.get('/api/ui'), {})
        self.assertEqual(self.post('/api/ui', {'h': {'results': 320}}, token=False)[0], 403)
        self.assertEqual(self.post('/api/ui', {'theme': 'dark', 'h': {'results': 320}})[0], 200)
        self.assertEqual(self.get('/api/ui')['h']['results'], 320)

    def test_token_embedded_in_page(self):
        with urllib.request.urlopen(self.base + '/', timeout=5) as r:
            self.assertIn(dashboard.TOKEN, r.read().decode())

    def test_submit_needs_token_and_loopback_host(self):
        self.assertEqual(self.post('/api/submit', {'text': 'x', 'head': 'gpt'}, token=False)[0], 403)
        self.assertEqual(self.post('/api/submit', {'text': 'x', 'head': 'gpt'}, host='evil.example')[0], 403)
        code, body = self.post('/api/submit', {'text': '안녕', 'head': 'gpt', 'files': [{'name': 'a.png', 'data': PNG}]})
        self.assertEqual((code, body['ok']), (200, True))
        submitted = [m for m in self.get('/api/conversation')
                     if m.get('kind') == 'request' and m.get('request') == body['request']]
        self.assertEqual(len(submitted), 1)
        self.assertEqual(submitted[0]['text'], '안녕')

    def test_tailnet_origin_requires_explicit_allowlist_and_token(self):
        tailnet = 'https://my-pc.tailnet-example.ts.net'
        host = 'my-pc.tailnet-example.ts.net'
        data = {'theme': 'dark'}
        # No remote write permission in the ordinary dashboard.
        self.assertEqual(self.post('/api/ui', data, host=host, origin=tailnet)[0], 403)
        self.server.tailnet_origin = tailnet
        self.assertEqual(self.post('/api/ui', data, host=host, origin=tailnet)[0], 200)
        # Serve is allowed to preserve or rewrite Host to the loopback upstream.
        self.assertEqual(self.post('/api/ui', data, host='127.0.0.1:58831', origin=tailnet)[0], 200)
        self.assertEqual(self.post('/api/ui', data, host=host, origin=tailnet, token=False)[0], 403)
        self.assertEqual(self.post('/api/ui', data, host=host)[0], 403)  # Missing Origin.
        self.assertEqual(self.post('/api/ui', data, host=host, origin='http://' + host)[0], 403)
        self.assertEqual(self.post('/api/ui', data, host=host, origin='https://evil.ts.net')[0], 403)
        self.assertEqual(self.post('/api/ui', data, host='evil.example', origin=tailnet)[0], 403)
        self.assertEqual(self.post('/api/ui', data, host=host + '.evil.example', origin=tailnet)[0], 403)
        # Local writes stay available, but unrelated browser origins stay blocked.
        self.assertEqual(self.post('/api/ui', data, origin=self.base)[0], 200)
        self.assertEqual(self.post('/api/ui', data, origin='https://evil.example')[0], 403)

    def test_persistent_server_skips_viewer_watchdog_and_keeps_fixed_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(dashboard.status_board, 'state_dir', return_value=Path(tmp)), \
                 mock.patch.object(dashboard, 'DashboardServer') as server, \
                 mock.patch.object(dashboard.threading, 'Thread') as thread:
                server.return_value.server_address = ('127.0.0.1', 58831)
                self.assertEqual(dashboard.main([
                    '--host', '127.0.0.1', '--port', '58831', '--persistent',
                    '--allow-tailnet-origin', 'https://my-pc.tailnet-example.ts.net']), 0)
                self.assertEqual(server.return_value.tailnet_origin,
                                 'https://my-pc.tailnet-example.ts.net')
                self.assertEqual(thread.call_count, 1)  # Only code reload, not idle shutdown.
                self.assertEqual(json.loads((Path(tmp) / 'dashboard.json').read_text('utf-8'))['url'],
                                 'http://127.0.0.1:58831')
                self.assertEqual(server.return_value.server_address[1], 58831)

    def test_tailnet_origin_must_be_private_https_host(self):
        for bad in ('http://my-pc.tailnet-example.ts.net', 'https://evil.example',
                    'https://my-pc.tailnet-example.ts.net/extra'):
            with self.subTest(bad=bad), self.assertRaises(SystemExit), \
                 mock.patch('sys.stderr', new_callable=io.StringIO):
                dashboard.main(['--allow-tailnet-origin', bad])

    def test_submit_validation_error_is_400(self):
        self.assertEqual(self.post('/api/submit', {'text': '', 'head': 'gpt'})[0], 400)

    def test_toggle_and_insights(self):
        code, body = self.post('/api/agents', {'member': 'gpt', 'enabled': False})
        self.assertEqual((code, body['enabled']['gpt']), (200, False))
        self.assertFalse(self.get('/api/insights')['enabled']['gpt'])
        self.assertEqual(self.post('/api/agents', {'member': 'exaone', 'enabled': True})[0], 400)
        code, body = self.post('/api/agents', {'member': 'claude', 'model': 'sonnet'})
        self.assertEqual((code, body['models']['claude']), (200, 'sonnet'))
        self.assertEqual(self.post('/api/agents', {'member': 'gpt', 'model': 'x; rm -rf'})[0], 400)

    def test_file_serving_limited_to_inbox_and_outputs(self):
        with mock.patch.object(dashboard.collab, 'BASE', self.state):
            img = self.state / collab.INBOX_DIR / 'CHAT-X' / '01-a.png'
            img.parent.mkdir(parents=True)
            img.write_bytes(b'\x89PNG')
            (self.state / 'secret.txt').write_text('x')
            with urllib.request.urlopen(self.base + '/api/file?path=' + collab.INBOX_DIR + '/CHAT-X/01-a.png', timeout=5) as r:
                self.assertEqual(r.headers['Content-Type'], 'image/png')
            out = self.state / 'tools/ai-collab/outputs/CHAT_1_2_AB/result.html'
            out.parent.mkdir(parents=True)
            out.write_text('<p>x</p>', 'utf-8')
            with urllib.request.urlopen(self.base + '/api/file?path=tools/ai-collab/outputs/CHAT_1_2_AB/result.html&download=1',
                                        timeout=5) as r:
                self.assertIn('attachment', r.headers['Content-Disposition'])
                self.assertIn('CHAT_1_2_AB_', r.headers['Content-Disposition'])
                self.assertIn('sandbox', r.headers['Content-Security-Policy'])
            rep = self.state / 'tools/ai-collab/reports/CHAT_1.md'
            rep.parent.mkdir(parents=True)
            rep.write_text('# r', 'utf-8')
            (rep.parent / 'x.png').write_bytes(b'\x89PNG')
            with urllib.request.urlopen(self.base + '/api/file?path=tools/ai-collab/reports/CHAT_1.md', timeout=5) as r:
                self.assertIsNone(r.headers['Content-Disposition'])
            for bad in ('secret.txt', '../x', collab.INBOX_DIR + '/../../secret.txt', 'tools/ai-collab/reports/x.png'):
                with self.subTest(bad=bad), self.assertRaises(urllib.error.HTTPError):
                    urllib.request.urlopen(self.base + '/api/file?path=' + bad, timeout=5)


def git(root, *args):
    return subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True, check=True).stdout.strip()


@mock.patch('accounts.available_cli_members', new=lambda state: ('claude', 'gpt', 'gemini', 'kilo'))
class IngestTests(unittest.TestCase):
    def test_request_becomes_committed_task_and_runs(self):
        import test_runner
        base = test_runner.RunnerGitWorkflowTests('test_draft_task_skipped')
        base.setUp()
        self.addCleanup(base.tearDown)
        r = test_runner.runner
        draft = dict(base.task, status='draft')        # keep the fixture's own task out of this run
        (base.root / r.collab.TASK_DIR / 'ABC-01.json').write_text(json.dumps(draft), encoding='utf-8')
        git(base.root, 'commit', '-qam', 'fixture task to draft')
        git(base.root, 'push', '-q', 'origin', 'HEAD:refs/heads/main')
        state = Path(tempfile.mkdtemp())
        board = status.StatusBoard(base.root, publish=False, directory=state)
        meta = inbox.submit(state, '간단한 질문입니다', 'gpt', [{'name': 'a.png', 'data': PNG}])
        answer = json.dumps({'mode': 'direct', 'answer': '바로 답합니다', 'subtasks': [], 'deferred': [], 'notes': '간단'})
        with mock.patch.object(r, 'board', board), \
             mock.patch.object(r.collab, 'origin_is_expected', return_value=True), \
             mock.patch.object(r.orchestrator, 'ask', return_value=answer) as ask, \
             mock.patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(r.run_once(base.root, state=state), 1)
        task_id = inbox.task_for(meta)['id']
        remote_files = git(base.remote, 'ls-tree', '-r', '--name-only', 'main')
        self.assertIn(f'tools/ai-collab/tasks/{task_id}.json', remote_files)
        self.assertIn(f'{collab.INBOX_DIR}/{task_id}/01-a.png', remote_files)
        self.assertIn(f'tools/ai-collab/reports/{task_id}.md', remote_files)
        self.assertEqual(ask.call_count, 1)                    # direct answer: one head call only
        self.assertIn(f'{collab.INBOX_DIR}/{task_id}/01-a.png', ask.call_args.kwargs['images'])
        log = [json.loads(x) for x in inbox.conversation_file(state).read_text('utf-8').splitlines()]
        self.assertEqual([e['kind'] for e in log], ['request', 'accepted', 'answer'])
        self.assertEqual(log[-1]['text'], '바로 답합니다')
        self.assertFalse(inbox.pending(state))


@mock.patch('accounts.available_cli_members', new=lambda state: ('claude', 'gpt', 'gemini', 'kilo'))
class DirectAndToggleTests(unittest.TestCase):
    def run_task(self, t, plan_json, agents=None, verdict='approve', source_root=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        board = status.StatusBoard(Path('.'), publish=False, directory=Path(tmp.name))
        if agents:
            (Path(tmp.name) / 'agents.json').write_text(json.dumps(agents), 'utf-8')
        calls = []

        def fake_ask(root, member, prompt, schema=None, timeout=0, images=None):
            calls.append((member, schema is orchestrator.PLAN_SCHEMA, prompt))
            if schema is orchestrator.PLAN_SCHEMA:
                return plan_json
            if schema is orchestrator.INTEGRATE_SCHEMA:
                return json.dumps({'verdict': verdict, 'final': 'f', 'fixes': [], 'reasons': [], 'next': [], 'scores': []})
            return 'w'
        with mock.patch.object(runner, 'board', board), \
             mock.patch.object(orchestrator, 'ask', side_effect=fake_ask), \
             mock.patch.object(collab, 'changed_paths', return_value=set()), \
             mock.patch.object(collab, 'git', return_value=subprocess.CompletedProcess([], 0, 'a' * 40, '')), \
             mock.patch.object(runner, 'remote_head', return_value='a' * 40), \
             mock.patch('sys.stdout', new_callable=io.StringIO):
            report = runner.run_roles_task(Path('.'), t, '', 'a' * 40, source_root=source_root)
        return report, calls, json.loads(board.status_file.read_text('utf-8'))

    def task(self, head='gpt'):
        return {'schema': 1, 'id': 'T-1', 'repository': collab.REPO, 'branch': 'main', 'status': 'approved',
                'agent': 'gemini', 'goal': 'g', 'allowed_files': ['tools/ai-collab/reports/T-1.md'],
                'checks': [], 'roles': {'head': head}}

    def test_direct_mode_one_call_no_workers(self):
        plan = json.dumps({'mode': 'direct', 'answer': '답', 'subtasks': [], 'deferred': [], 'notes': '간단'})
        report, calls, st = self.run_task(self.task(), plan)
        self.assertEqual(len(calls), 1)
        self.assertIn('## 헤드 직접 답변', report)
        self.assertEqual(st['task']['integration']['final'], '답')

    def test_switched_off_worker_excluded_and_head_swapped(self):
        plan = json.dumps({'mode': 'split', 'answer': '', 'deferred': [], 'notes': 'n', 'subtasks': [
            {'id': 'S1', 'assignee': 'gemini', 'priority': 1, 'title': 't', 'instruction': 'i', 'why': 'w'}]})
        _, calls, st = self.run_task(self.task('gpt'), plan, agents={'gpt': {'enabled': False}})
        self.assertEqual(calls[0][0], 'claude')               # gpt off -> claude heads
        self.assertEqual(st['task']['roles']['workers'], ['gemini', 'claude'])   # head may also work
        self.assertIn('gpt', st['task']['roles']['off'])

    def test_auto_apply_requires_approve_not_revise(self):
        task = dict(self.task(), apply=True)
        plan = json.dumps({'mode': 'split', 'difficulty': 'easy', 'notes': '',
                           'subtasks': [{'id': 'S1', 'assignee': 'gemini', 'priority': 1,
                                         'title': '수정', 'instruction': '코드 수정', 'why': '선택'}]})
        with mock.patch.object(runner.applier, 'apply_final') as apply_final:
            self.run_task(task, plan, verdict='revise')
            apply_final.assert_not_called()

    def test_auto_apply_allowed_only_in_approved_ai_mem_scope(self):
        task = dict(self.task(), apply=True)
        plan = json.dumps({'mode': 'split', 'difficulty': 'easy', 'notes': '',
                           'subtasks': [{'id': 'S1', 'assignee': 'gemini', 'priority': 1,
                                         'title': '수정', 'instruction': '코드 수정', 'why': '선택'}]})
        result = {'status': 'applied', 'files': ['tools/ai-collab/runner.py'],
                  'note': '시험 통과', 'summary': ''}
        with mock.patch.object(runner.applier, 'apply_final', return_value=result) as apply_final:
            self.run_task(task, plan, verdict='approve')
            apply_final.assert_called_once()
        with mock.patch.object(runner.applier, 'apply_final') as apply_final:
            report, _, _ = self.run_task(task, plan, verdict='approve', source_root=Path('.'))
            apply_final.assert_not_called()
            self.assertIn('외부 GitHub 저장소는 소스 분석 전용', report)

    def test_write_enabled_project_applies_to_its_own_repository(self):
        task = dict(self.task(), apply=True, project='example-user/DemoApp')
        plan = json.dumps({'mode': 'split', 'difficulty': 'easy', 'notes': '',
                           'subtasks': [{'id': 'S1', 'assignee': 'gemini', 'priority': 1,
                                         'title': '수정', 'instruction': '코드 수정', 'why': '선택'}]})
        result = {'status': 'applied', 'files': ['prototype/aquarium_prototype.html'], 'external': 'example-user/DemoApp',
                  'branch': 'dev', 'commit': 'b' * 40, 'note': 'example-user/DemoApp@dev 커밋 bbbbbbbb 푸시 완료', 'summary': ''}
        runner.SOURCE_TARGET.clear()
        runner.SOURCE_TARGET.update(repo='example-user/DemoApp', branch='dev', read=True, write=True)
        self.addCleanup(runner.SOURCE_TARGET.clear)
        with mock.patch.object(runner.applier, 'apply_external', return_value=result) as external, \
             mock.patch.object(runner.applier, 'apply_final') as apply_final:
            report, _, _ = self.run_task(task, plan, verdict='approve', source_root=Path('.'))
            external.assert_called_once()
            apply_final.assert_not_called()
        self.assertEqual(external.call_args.args[4:6], ('example-user/DemoApp', 'dev'))
        self.assertIn('example-user/DemoApp@dev', report)
        self.assertTrue(runner.APPLIED.get('external'))   # publish must not add these files to AI-Mem

    def test_direct_answer_clears_previous_auto_apply(self):
        task = dict(self.task(), apply=True)
        plan = json.dumps({'mode': 'direct', 'answer': '바로 답합니다', 'subtasks': [],
                           'notes': '소규모', 'deferred': []})
        runner.APPLIED.update(status='applied', files=['tools/ai-collab/old.py'],
                              note='previous', summary='')
        with mock.patch.object(runner.applier, 'apply_final') as apply_final:
            self.run_task(task, plan)
            apply_final.assert_not_called()
        self.assertFalse(runner.APPLIED)

    def test_all_workers_off_blocks(self):
        with self.assertRaises(collab.Blocked):
            self.run_task(self.task('gpt'), '{}', agents={m: {'enabled': False} for m in ('gemini', 'claude', 'gpt')})


class WakeTests(unittest.TestCase):
    def test_wake_file_ends_wait_early(self):
        with tempfile.TemporaryDirectory() as tmp:
            wake = Path(tmp) / 'wake'
            wake.write_text('x')
            self.assertFalse(runner.wait_or_stop(60, None, sleep=lambda s: None, wake_file=wake))
            self.assertFalse(wake.exists())



class ModelTests(unittest.TestCase):
    def test_claude_model_flag(self):
        with mock.patch.object(collab.subprocess, 'run', return_value=subprocess.CompletedProcess(
                [], 0, json.dumps({'type': 'result', 'result': 'ok'}), '')) as run:
            collab.headless_cli('claude', 'p', Path('.'), model='sonnet')
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index('--model') + 1], 'sonnet')

    def test_below_medium_models_rejected(self):
        for member, model in (('claude', 'haiku'), ('claude', 'claude-haiku-4-5'), ('gpt', 'gpt-5-mini'),
                              ('gemini', 'gemini-2.5-flash-lite')):
            with self.subTest(model=model):
                self.assertFalse(collab.model_allowed(member, model))
        self.assertTrue(collab.model_allowed('claude', 'opus'))
        with self.assertRaises(collab.Blocked):
            collab.headless_cli('claude', 'p', Path('.'), model='haiku')

    def test_codex_effort_at_least_medium(self):
        seen = {}

        def fake_run(cmd, input, capture_output, timeout, env):
            seen['cmd'] = cmd
            Path(cmd[cmd.index('-o') + 1]).write_text('ok', 'utf-8')
            return subprocess.CompletedProcess(cmd, 0, b'', b'')
        orchestrator.EFFORT['gpt'] = 'low'
        self.addCleanup(orchestrator.EFFORT.__setitem__, 'gpt', 'medium')
        with mock.patch.object(orchestrator.pipeline, 'resolve_codex', return_value='codex'), \
             mock.patch.object(orchestrator.subprocess, 'run', side_effect=fake_run):
            orchestrator.ask(Path('.'), 'gpt', 'p')
        self.assertIn('model_reasoning_effort="medium"', seen['cmd'])

    def test_gpt_model_flag_and_gemini_model_effort(self):
        seen = {}

        def fake_run(cmd, input, capture_output, timeout, env):
            seen['cmd'] = cmd
            Path(cmd[cmd.index('-o') + 1]).write_text('ok', 'utf-8')
            return subprocess.CompletedProcess(cmd, 0, b'', b'')
        with mock.patch.dict(orchestrator.MODELS, {'gpt': 'gpt-mini', 'gemini': 'x'}, clear=True), \
             mock.patch.object(orchestrator.pipeline, 'resolve_codex', return_value='codex'), \
             mock.patch.object(orchestrator.subprocess, 'run', side_effect=fake_run):
            orchestrator.ask(Path('.'), 'gpt', 'p')
            self.assertEqual(seen['cmd'][seen['cmd'].index('-m') + 1], 'gpt-mini')
            with mock.patch.object(collab, 'headless_cli', return_value='w') as cli:
                orchestrator.ask(Path('.'), 'gemini', 'p')
            self.assertEqual(cli.call_args.kwargs['model'], 'x')
            self.assertEqual(cli.call_args.kwargs['effort'], 'medium')
        with mock.patch.object(collab.subprocess, 'run', return_value=subprocess.CompletedProcess(
                [], 0, json.dumps({'type': 'result', 'result': 'ok'}), '')) as run:
            collab.headless_cli('gemini', 'p', Path('.'), model='gemini-3-pro', effort='low')
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index('--effort') + 1], 'medium')    # low is lifted to medium
        self.assertEqual(cmd[cmd.index('--model') + 1], 'gemini-3-pro')

    def test_invalid_model_rejected(self):
        with self.assertRaises(collab.Blocked):
            collab.headless_cli('claude', 'p', Path('.'), model='--dangerous')


if __name__ == '__main__':
    unittest.main()
