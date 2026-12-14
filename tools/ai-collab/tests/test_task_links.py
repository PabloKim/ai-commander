"""① ↔ ③ task links, re-run/edit of earlier requests, stop vs failure (CEO 2026-11-18)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dashboard  # noqa: E402
import inbox  # noqa: E402
import status  # noqa: E402


class TaskLinkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)

    def test_rerun_keeps_parent_and_reuses_files(self):
        first = inbox.submit(self.state, '원 지시', 'gpt', [{'name': 'a.txt', 'data': 'aGk='}])
        folder = inbox.inbox_dir(self.state) / first['id']
        inbox.archive(self.state, folder)
        again = inbox.submit(self.state, '고친 지시', 'gpt', [], parent='CHAT-X-1', reuse=first['id'])
        self.assertEqual(again['files'], first['files'])
        self.assertEqual(inbox.task_for(again)['parent'], 'CHAT-X-1')
        log = [json.loads(x) for x in inbox.conversation_file(self.state).read_text('utf-8').splitlines()]
        self.assertEqual(log[-1]['parent'], 'CHAT-X-1')
        with self.assertRaises(ValueError):
            inbox.submit(self.state, 'x', 'gpt', [], reuse='../../etc')

    def test_snapshot_saved_and_served(self):
        b = status.StatusBoard(Path('.'), publish=False, directory=self.state)
        b.start_task({'id': 'CHAT-T1', 'goal': 'g', 'roles': {'head': 'gpt'}}, ['approved', 'plan'])
        b.end_task('cancelled', '대표가 중지함')
        (self.state / 'status.json').write_text('{}', 'utf-8')
        self.assertEqual(dashboard.task_snapshot(self.state, 'CHAT-T1')['outcome'], 'cancelled')
        self.assertEqual(dashboard.task_snapshot(self.state, '../x'), {})

    def test_cancel_is_not_failure(self):
        self.assertTrue(dashboard.is_cancel('대표가 중지함 (cancel, 시작 전)'))
        self.assertFalse(dashboard.is_cancel('timeout'))


if __name__ == '__main__':
    unittest.main()
