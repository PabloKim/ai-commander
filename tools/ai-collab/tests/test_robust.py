"""AF35 (2026-11-17): a locked status.json must not fail a task; PC/network errors retry."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import collab  # noqa: E402
import runner  # noqa: E402
import status  # noqa: E402


class StatusWriteTests(unittest.TestCase):
    def test_locked_rename_is_retried_then_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            board = status.StatusBoard(Path('.'), publish=False, directory=Path(tmp))
            real, calls = os.replace, []

            def flaky(a, b):
                calls.append(1)
                if len(calls) < 3:
                    raise PermissionError(5, '액세스가 거부되었습니다')
                return real(a, b)
            with mock.patch.object(status.os, 'replace', side_effect=flaky):
                board.event('x', 'y')
                board.runner_state('idle')
            self.assertGreaterEqual(len(calls), 3)
            self.assertTrue(board.status_file.exists())

    def test_permanently_locked_file_only_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            board = status.StatusBoard(Path('.'), publish=False, directory=Path(tmp))
            with mock.patch.object(status.os, 'replace', side_effect=PermissionError(5, 'denied')), \
                 mock.patch.object(status.time, 'sleep'), mock.patch('sys.stderr', new_callable=io.StringIO) as err:
                board.runner_state('idle')          # must not raise
            self.assertIn('status write failed', err.getvalue())
            self.assertTrue(board.dirty)


class RetryTests(unittest.TestCase):
    def test_transient_classification(self):
        self.assertTrue(runner.is_transient("[WinError 5] 액세스가 거부되었습니다: 'x\\status.tmp'"))
        self.assertTrue(runner.is_transient('GitHub main advanced during review; stop before writing'))
        self.assertFalse(runner.is_transient('Report may contain credentials'))

    def test_transient_failure_retries_then_records(self):
        task = {'id': 'T-1'}
        failed = {}
        runner.RETRIES.clear()
        with mock.patch.object(runner, 'sync_root', return_value='a' * 40), \
             mock.patch.object(runner, 'ready_tasks', return_value=[task]), \
             mock.patch.object(runner, 'task_key', return_value='T-1:k'), \
             mock.patch.object(runner, 'save_failed'), \
             mock.patch.object(runner, 'execute_task', side_effect=OSError("[WinError 5] status.tmp")), \
             mock.patch('sys.stdout', new_callable=io.StringIO), mock.patch('sys.stderr', new_callable=io.StringIO):
            for _ in range(runner.MAX_TRANSIENT_RETRIES):
                runner.run_once(Path('.'), failed=failed)
                self.assertEqual(failed, {})
            runner.run_once(Path('.'), failed=failed)
        self.assertIn('T-1:k', failed)

    def test_quota_wait_stops_after_three_rounds_with_reason(self):
        task = {'id': 'T-Q'}
        failed = {}
        runner.QUOTA_WAITS.clear()
        with mock.patch.object(runner, 'sync_root', return_value='a' * 40), \
             mock.patch.object(runner, 'ready_tasks', return_value=[task]), \
             mock.patch.object(runner, 'task_key', return_value='T-Q:k'), \
             mock.patch.object(runner, 'save_failed'), \
             mock.patch.object(runner, 'execute_task', side_effect=collab.Blocked('usage-limit: every sub-task failed')), \
             mock.patch('sys.stdout', new_callable=io.StringIO), mock.patch('sys.stderr', new_callable=io.StringIO):
            for _ in range(runner.MAX_QUOTA_WAITS - 1):
                with self.assertRaises(collab.Blocked):
                    runner.run_once(Path('.'), failed=failed)
            runner.run_once(Path('.'), failed=failed)
        self.assertIn('한도 대기 3회', failed['T-Q:k'])

    def test_old_lock_failures_cleared_on_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'failed.json'
            path.write_text(json.dumps({'A:1': "t [WinError 5] 'status.tmp'", 'B:2': 't main advanced during review'}), 'utf-8')
            with mock.patch.object(runner, 'state_path', return_value=path), \
                 mock.patch('sys.stdout', new_callable=io.StringIO):
                kept = runner.load_failed(Path('.'))
            self.assertEqual(list(kept), ['B:2'])
            self.assertEqual(list(json.loads(path.read_text('utf-8'))), ['B:2'])


if __name__ == '__main__':
    unittest.main()
