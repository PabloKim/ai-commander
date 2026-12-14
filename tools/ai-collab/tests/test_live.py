"""2026-11-30: each AI's intermediate progress reaches the dashboard while it runs."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import collab  # noqa: E402
import status  # noqa: E402

PY = sys.executable


class LiveHookMixin:
    def setUp(self):
        self.lines = []
        self.prev = collab.LIVE_HOOK
        collab.LIVE_HOOK = lambda step, line: self.lines.append((step, line))

    def tearDown(self):
        collab.LIVE_HOOK = self.prev


class RunCliTests(LiveHookMixin, unittest.TestCase):
    def test_without_step_is_plain_subprocess_run(self):
        with mock.patch.object(collab.subprocess, 'run', return_value='ran') as run:
            self.assertEqual(collab.run_cli(['x'], timeout=5, text=True), 'ran')
        run.assert_called_once()
        self.assertEqual(self.lines, [])

    def test_streams_lines_and_still_collects_output(self):
        code = 'import sys,time\nfor i in range(3):\n print("out",i,flush=True)\n print("err",i,file=sys.stderr,flush=True)'
        with collab.live_step('S1·gpt'):
            cp = collab.run_cli([PY, '-c', code], timeout=30, text=True, encoding='utf-8',
                                stdout_line=collab.plain_line)
        self.assertEqual(cp.returncode, 0)
        self.assertEqual(cp.stdout.split(), ['out', '0', 'out', '1', 'out', '2'])
        self.assertIn('err 2', cp.stderr)
        shown = [l for s, l in self.lines]
        self.assertTrue(all(s == 'S1·gpt' for s, _ in self.lines))
        self.assertIn('out 1', shown)
        self.assertIn('err 1', shown)

    def test_binary_input_mode(self):
        code = 'import sys\nsys.stdout.write(sys.stdin.read().upper())'
        with collab.live_step('plan'):
            cp = collab.run_cli([PY, '-c', code], input='abc'.encode(), timeout=30)
        self.assertEqual(cp.stdout, b'ABC')

    def test_timeout_kills_and_raises(self):
        with collab.live_step('plan'):
            with self.assertRaises(subprocess.TimeoutExpired):
                collab.run_cli([PY, '-c', 'import time; time.sleep(30)'], timeout=1, text=True)

    def test_secrets_are_masked_and_lines_trimmed(self):
        with collab.live_step('plan'):
            collab.live_line('token: abcdefghijklmnop ' + 'x' * 500)
        line = self.lines[-1][1]
        self.assertNotIn('abcdefghijklmnop', line)
        self.assertLessEqual(len(line), collab.LIVE_LINE_LIMIT)

    def test_hook_error_never_breaks_the_call(self):
        collab.LIVE_HOOK = mock.Mock(side_effect=RuntimeError('display down'))
        with collab.live_step('plan'):
            collab.live_line('still fine')


class HeadlessStreamingTests(LiveHookMixin, unittest.TestCase):
    def test_claude_uses_stream_json_when_live_and_parses_result(self):
        events = [
            {'type': 'system', 'subtype': 'init', 'model': 'claude-sonnet-5-5'},
            {'type': 'assistant', 'message': {'content': [
                {'type': 'tool_use', 'name': 'Read', 'input': {'file_path': 'tools/ai-collab/runner.py'}}]}},
            {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': '분석 중입니다'}]}},
            {'type': 'result', 'subtype': 'success', 'is_error': False, 'result': '최종 답',
             'duration_ms': 4200, 'num_turns': 3},
        ]
        stdout = '\n'.join(json.dumps(e, ensure_ascii=False) for e in events) + '\n'
        seen = {}

        def fake(command, **kw):
            seen['cmd'] = command
            for raw in stdout.splitlines():
                shown = kw['stdout_line'](raw)
                if shown:
                    collab.live_line(shown)
            return subprocess.CompletedProcess(command, 0, stdout, '')

        with collab.live_step('integrate'), mock.patch.object(collab, 'run_cli', side_effect=fake):
            self.assertEqual(collab.headless_cli('claude', 'p', Path('.')), '최종 답')
        self.assertIn('stream-json', seen['cmd'])
        self.assertIn('--verbose', seen['cmd'])
        shown = [l for _, l in self.lines]
        self.assertTrue(any('Read tools/ai-collab/runner.py' in l for l in shown))
        self.assertTrue(any('분석 중입니다' in l for l in shown))
        self.assertTrue(any(l.startswith('■ 끝') for l in shown))

    def test_claude_keeps_json_without_live(self):
        collab.LIVE_HOOK = None
        fake = subprocess.CompletedProcess([], 0, json.dumps({'result': 'ok'}), '')
        with mock.patch.object(collab.subprocess, 'run', return_value=fake) as run:
            self.assertEqual(collab.headless_cli('claude', 'p', Path('.')), 'ok')
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[cmd.index('--output-format') + 1], 'json')

    def test_stream_result_falls_back_to_raw_output(self):
        self.assertEqual(collab.claude_stream_result('{"result": "x"}'), '{"result": "x"}')


class CodexProgressTests(unittest.TestCase):
    def test_hides_header_and_prompt_echo(self):
        fmt = collab.CodexProgress()
        raw = ['OpenAI Codex v0.159.0', '--------', 'workdir: D:/x', 'model: gpt-6.1-sol', '--------',
               'user', '비밀 지시문 전체', '두 번째 줄', 'thinking', '**Inspecting runner**',
               'exec', "bash -lc 'rg catch_up'", 'codex', '결론을 씁니다', 'tokens used', '12345']
        shown = [x for x in map(fmt, raw) if x]
        self.assertEqual(shown, ['🤔 생각 중', '**Inspecting runner**', '🔧 명령 실행',
                                 "bash -lc 'rg catch_up'", '💬 답 작성', '결론을 씁니다'])


class BoardLiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name) / 'repo'
        root.mkdir()
        self.board = status.StatusBoard(root, publish=False, directory=Path(self.tmp.name) / 'state')
        self.board.start_task({'id': 'T-01', 'goal': 'g'}, ['approved', 'plan', 'publish'])

    def tearDown(self):
        self.tmp.cleanup()

    def test_keeps_last_lines_and_full_log(self):
        for i in range(status.LIVE_KEEP + 5):
            self.board.live('plan', f'line {i}')
        step = self.board.status['task']['steps'][1]
        self.assertEqual(len(step['live']), status.LIVE_KEEP)
        self.assertEqual(step['live'][-1]['t'], f'line {status.LIVE_KEEP + 4}')
        log = Path(self.tmp.name) / 'state' / 'live' / 'T-01' / 'plan.log'
        self.assertEqual(len(log.read_text('utf-8').splitlines()), status.LIVE_KEEP + 5)

    def test_unknown_step_ignored(self):
        self.board.live('nope', 'x')
        self.assertFalse(any('live' in s for s in self.board.status['task']['steps']))

    def test_live_lines_not_mirrored_to_github(self):
        self.board.live('plan', 'private progress')
        out = status.without_live(self.board.status)
        self.assertNotIn('private progress', json.dumps(out, ensure_ascii=False))
        self.assertIn('live', self.board.status['task']['steps'][1])   # original untouched


if __name__ == '__main__':
    unittest.main()
