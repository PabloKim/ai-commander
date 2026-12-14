"""Direct GitHub task visibility in existing dashboard results (no synthetic success)."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dashboard


class DirectTaskHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / ".ai-commander"
        self.state.mkdir()
        self.taskdir = self.root / dashboard.collab.TASK_DIR
        self.taskdir.mkdir(parents=True)
        self.override = mock.patch.object(dashboard, "ROOT", self.root)
        self.override.start()
        self.addCleanup(self.override.stop)

    def task(self, *, id="WEBTOON-EDITOR-DEV-001", status="blocked", request=None):
        task = {"id": id, "status": status, "goal": "웹툰 에디터 개발 지시",
                "agent": "gemini", "roles": {"head": "gpt", "workers": ["claude"]}}
        if request is not None:
            task["request"] = request
        (self.taskdir / (id + ".json")).write_text(
            json.dumps(task, ensure_ascii=False), encoding="utf-8")
        return task

    def snapshot(self, id="WEBTOON-EDITOR-DEV-001", outcome="cancelled"):
        folder = self.state / "tasks"
        folder.mkdir(exist_ok=True)
        (folder / (id + ".json")).write_text(
            json.dumps({"id": id, "started": "2026-11-19T21:10:19+09:00",
                        "ended": "2026-11-19T21:15:45+09:00", "outcome": outcome}),
            encoding="utf-8")

    def test_cancelled_direct_task_is_visible_without_fake_result(self):
        self.task()
        self.snapshot()
        messages = dashboard.merged_task_conversation(self.state, [])
        self.assertEqual([m["kind"] for m in messages],
                         ["request", "accepted", "cancelled"])
        self.assertIn("웹툰", messages[0]["text"])
        self.assertTrue(messages[0]["direct"])
        self.assertEqual(messages[1]["task"], "WEBTOON-EDITOR-DEV-001")
        self.assertFalse(any(m["kind"] == "answer" for m in messages))

    def test_approval_alone_does_not_pretend_task_ran(self):
        self.task(status="approved")
        self.assertEqual(dashboard.merged_task_conversation(self.state, []), [])

    def test_report_link_only_with_actual_published_file(self):
        self.task(id="DIRECT-001", status="approved")
        self.snapshot(id="DIRECT-001", outcome="published")
        report = self.root / "tools/ai-collab/reports/DIRECT-001.md"
        report.parent.mkdir(parents=True)
        report.write_text("실제 검증 결과", encoding="utf-8")
        rows = dashboard.merged_task_conversation(self.state, [])
        result = next(x for x in rows if x["kind"] == "answer")
        self.assertIn("실제 검증", result["text"])
        self.assertEqual(result["report"], "tools/ai-collab/reports/DIRECT-001.md")

    def test_external_message_not_duplicated_when_already_in_conversation(self):
        self.task()
        conv = [{"kind": "accepted", "request": "r1", "task": "WEBTOON-EDITOR-DEV-001",
                 "ts": "2026-11-19T20:50:00+09:00"}]
        self.assertEqual(dashboard.merged_task_conversation(self.state, conv), conv)

    def test_submitted_task_remains_unchanged(self):
        self.task(id="CHAT_20261119_123222_EF0A", request="20261119-123222-ef0a")
        self.assertEqual(dashboard.merged_task_conversation(self.state, []), [])

    def test_task_details_fall_back_to_repository_source(self):
        self.task()
        data = dashboard.task_snapshot(self.state, "WEBTOON-EDITOR-DEV-001")
        self.assertEqual(data["goal"], "웹툰 에디터 개발 지시")
        self.assertEqual(data["outcome"], "cancelled")


if __name__ == "__main__":
    unittest.main()
