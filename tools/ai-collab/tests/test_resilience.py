"""Runner resilience: watch survives errors, quota waits, no silent truncation, masked stderr."""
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
import collab  # noqa: E402
spec = importlib.util.spec_from_file_location('runner', HERE / 'runner.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)

TASK = {'id': 'RES-01', 'status': 'approved', 'agent': 'claude',
        'allowed_files': ['tools/ai-collab/reports/RES-01.md'], 'goal': 'g'}


class WatchResilienceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / 'failed.json'
        patcher = mock.patch.object(runner, 'state_path', return_value=self.state)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def watch(self, cycles, **patches):
        sleeps = []
        with mock.patch('sys.stdout', new_callable=io.StringIO), \
             mock.patch('sys.stderr', new_callable=io.StringIO) as err:
            runner.watch(Path('.'), 120, sleep=sleeps.append, max_cycles=cycles)
        return sleeps, err.getvalue()

    def test_cycle_error_does_not_stop_watch_and_backs_off(self):
        with mock.patch.object(runner, 'sync_root',
                               side_effect=collab.Blocked('Cannot verify GitHub main HEAD')) as sync:
            sleeps, err = self.watch(4)
        self.assertEqual(sync.call_count, 4)
        self.assertEqual(sleeps, [120, 240, 480])
        self.assertIn('[CYCLE ERROR 3]', err)

    def test_backoff_is_capped_and_resets_after_success(self):
        results = [collab.Blocked('x')] * 6 + ['a' * 40, collab.Blocked('y')]
        with mock.patch.object(runner, 'sync_root', side_effect=results), \
             mock.patch.object(runner, 'ready_tasks', return_value=[]):
            sleeps, _ = self.watch(8)
        self.assertEqual(sleeps[:6], [120, 240, 480, 960, 1800, 1800])
        self.assertEqual(sleeps[6], 120)  # success resets the error count

    def test_quota_error_waits_without_marking_task_failed(self):
        quota = collab.Blocked('claude CLI status=ERROR (issue=usage-limit)')
        with mock.patch.object(runner, 'sync_root', return_value='a' * 40), \
             mock.patch.object(runner, 'ready_tasks', return_value=[dict(TASK)]), \
             mock.patch.object(runner, 'execute_task', side_effect=quota) as run:
            sleeps, err = self.watch(2)
        self.assertEqual(run.call_count, 2)  # retried after the wait
        self.assertEqual(sleeps, [runner.QUOTA_WAIT_SECONDS])
        self.assertIn('[QUOTA WAIT]', err)
        self.assertFalse(self.state.exists())

    def test_failed_task_is_skipped_until_task_changes(self):
        with mock.patch.object(runner, 'sync_root', return_value='a' * 40), \
             mock.patch.object(runner, 'ready_tasks', return_value=[dict(TASK)]), \
             mock.patch.object(runner, 'execute_task',
                               side_effect=collab.Blocked('Relay did not supply two review results')) as run:
            sleeps, err = self.watch(3)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(sleeps, [120, 120])  # task failure is not a cycle error
        self.assertIn('[TASK FAILED] RES-01', err)
        saved = json.loads(self.state.read_text('utf-8'))
        self.assertEqual(list(saved), [runner.task_key(TASK)])
        changed = dict(TASK, goal='g2')
        self.assertNotEqual(runner.task_key(changed), runner.task_key(TASK))

    def test_one_failed_task_does_not_block_the_next(self):
        other = dict(TASK, id='RES-02', allowed_files=['tools/ai-collab/reports/RES-02.md'])
        calls = []

        def fake(root, task, gemini_only=False):
            calls.append(task['id'])
            if task['id'] == 'RES-01':
                raise collab.Blocked('boom')

        with mock.patch.object(runner, 'sync_root', return_value='a' * 40), \
             mock.patch.object(runner, 'ready_tasks', return_value=[dict(TASK), other]), \
             mock.patch.object(runner, 'execute_task', side_effect=fake):
            self.watch(1)
        self.assertEqual(calls, ['RES-01', 'RES-02'])

    def test_failure_memory_masks_credentials(self):
        secret = 'github_pat_' + 'Q' * 24
        with mock.patch.object(runner, 'sync_root', return_value='a' * 40), \
             mock.patch.object(runner, 'ready_tasks', return_value=[dict(TASK)]), \
             mock.patch.object(runner, 'execute_task', side_effect=collab.Blocked('bad ' + secret)):
            _, err = self.watch(1)
        self.assertNotIn(secret, self.state.read_text('utf-8'))
        self.assertNotIn(secret, err)

    def test_once_mode_still_stops_on_first_error(self):
        with mock.patch.object(runner, 'sync_root', return_value='a' * 40), \
             mock.patch.object(runner, 'ready_tasks', return_value=[dict(TASK)]), \
             mock.patch.object(runner, 'execute_task', side_effect=collab.Blocked('boom')), \
             mock.patch('sys.stdout', new_callable=io.StringIO):
            with self.assertRaises(collab.Blocked):
                runner.run_once(Path('.'))


class CliOutputTests(unittest.TestCase):
    def test_long_answer_is_marked_not_silently_cut(self):
        long = 'x' * (collab.ANSWER_LIMIT + 500)
        payload = json.dumps({'type': 'result', 'result': long})
        with mock.patch('sys.stderr', new_callable=io.StringIO) as err:
            answer = collab.parse_headless_response('claude', payload, '')
        self.assertTrue(answer.startswith('x' * collab.ANSWER_LIMIT))
        self.assertIn('[잘림: claude 응답', answer)
        self.assertIn('truncated', err.getvalue())

    def test_short_answer_unchanged(self):
        payload = json.dumps({'type': 'result', 'result': 'ok'})
        self.assertEqual(collab.parse_headless_response('claude', payload, ''), 'ok')

    def test_nonzero_exit_stderr_is_masked(self):
        secret = 'github_pat_' + 'W' * 24
        with mock.patch.object(collab.subprocess, 'run',
                               return_value=subprocess.CompletedProcess([], 1, '', 'fail ' + secret)):
            with self.assertRaises(collab.Blocked) as caught:
                collab.headless_cli('claude', 'p', Path('.'))
        self.assertNotIn(secret, str(caught.exception))
        self.assertIn('exit 1', str(caught.exception))

    def test_git_timeout_becomes_blocked_not_hang(self):
        with mock.patch.object(collab.subprocess, 'run',
                               side_effect=subprocess.TimeoutExpired(['git'], 180)):
            with self.assertRaisesRegex(collab.Blocked, 'timed out'):
                collab.git(Path('.'), 'fetch', 'origin')

    def test_git_never_prompts_for_credentials(self):
        with mock.patch.object(collab.subprocess, 'run',
                               return_value=subprocess.CompletedProcess([], 0, '', '')) as run:
            collab.git(Path('.'), 'status')
        self.assertEqual(run.call_args.kwargs['env']['GIT_TERMINAL_PROMPT'], '0')
        self.assertEqual(run.call_args.kwargs['timeout'], collab.GIT_TIMEOUT)

    def test_nonzero_exit_reports_json_reason_from_stdout(self):
        out = json.dumps({'type': 'result', 'subtype': 'error_max_turns', 'is_error': True})
        with mock.patch.object(collab.subprocess, 'run',
                               return_value=subprocess.CompletedProcess([], 1, out, '')):
            with self.assertRaises(collab.Blocked) as caught:
                collab.headless_cli('claude', 'p', Path('.'))
        self.assertIn('max-turns', str(caught.exception))
        self.assertIn('error_max_turns', str(caught.exception))

    def test_nonzero_exit_usage_limit_is_classified_for_quota_wait(self):
        out = json.dumps({'type': 'result', 'is_error': True, 'result': 'Claude AI usage limit reached|1763300000'})
        with mock.patch.object(collab.subprocess, 'run',
                               return_value=subprocess.CompletedProcess([], 1, out, '')):
            with self.assertRaises(collab.Blocked) as caught:
                collab.headless_cli('claude', 'p', Path('.'))
        self.assertTrue(runner.is_quota_error(caught.exception))

    def test_git_error_stderr_is_masked(self):
        secret = 'ghp_' + 'E' * 30
        with mock.patch.object(collab.subprocess, 'run',
                               return_value=subprocess.CompletedProcess([], 128, '', 'auth ' + secret)):
            with self.assertRaises(collab.Blocked) as caught:
                collab.git(Path('.'), 'fetch', 'origin')
        self.assertNotIn(secret, str(caught.exception))


if __name__ == '__main__':
    unittest.main()
