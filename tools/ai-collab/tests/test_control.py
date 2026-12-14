"""Stop button, failure explanations, head switch while running, quota skip (2026-11-17 20:10)."""
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import collab  # noqa: E402
import control  # noqa: E402
import orchestrator  # noqa: E402
import runner  # noqa: E402
import status  # noqa: E402
from test_orchestrator import GIT_OK, INTEG, PLAN, task  # noqa: E402


class ControlFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)

    def test_cancel_retry_head_files(self):
        control.request_cancel(self.state, 'CHAT-1')
        self.assertTrue(control.cancel_requested(self.state, 'CHAT-1'))
        control.request_retry(self.state, 'CHAT-1')          # retry also clears the stop
        self.assertFalse(control.cancel_requested(self.state, 'CHAT-1'))
        self.assertEqual(control.take_retries(self.state), ['CHAT-1'])
        self.assertEqual(control.take_retries(self.state), [])
        control.set_head(self.state, 'CHAT-1', 'gpt')
        self.assertEqual(control.head_override(self.state, 'CHAT-1'), 'gpt')
        control.set_head(self.state, 'CHAT-1', 'gemini')        # 2026-12-06: Gemini may head
        self.assertEqual(control.head_override(self.state, 'CHAT-1'), 'gemini')
        with self.assertRaises(ValueError):
            control.set_head(self.state, 'CHAT-1', 'kilo')
        with self.assertRaises(ValueError):
            control.request_cancel(self.state, '../x')

    def test_quota_reset_parsed_and_expires(self):
        self.assertEqual(control.reset_after('Resets in 138h45m55s').total_seconds() // 60, 138 * 60 + 45)
        self.assertEqual(control.reset_after('try again in 20 minutes').total_seconds(), 1200)
        self.assertEqual(control.reset_after('usage limit').total_seconds(), 3600)
        control.quota_block(self.state, 'gemini', 'Individual quota reached. Resets in 2h')
        self.assertIn('gemini', control.quota_blocks(self.state))
        control.clear_quota(self.state, 'gemini')
        self.assertEqual(control.quota_blocks(self.state), {})

    def test_explain(self):
        self.assertEqual(control.explain('[WinError 5] status.tmp')['title'], 'PC 파일 잠금')
        self.assertEqual(control.explain('gemini failed (issue=usage-limit)')['title'], '사용 한도 초과')
        self.assertEqual(control.explain('대표가 중지함 (cancel)')['title'], '대표가 중지함')
        self.assertEqual(control.explain('gpt timed out after 600s')['title'], '시간 초과')


@mock.patch('accounts.available_cli_members', new=lambda state: ('claude', 'gpt', 'gemini', 'kilo'))
class RunnerControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.board = status.StatusBoard(Path('.'), publish=False, directory=Path(self.tmp.name),
                                        available={'gpt': True})
        p = mock.patch.object(runner, 'board', self.board)
        p.start()
        self.addCleanup(p.stop)
        h = mock.patch.object(orchestrator, 'QUOTA_HOOK', runner.on_quota)   # test_orchestrator loads a 2nd runner
        h.start()
        self.addCleanup(h.stop)
        a = mock.patch.object(runner, 'agent_config', return_value={})
        a.start()
        self.addCleanup(a.stop)

    def run_task(self, t, fake_ask):
        runner.LIVE.update(task=t['id'], cancel=False, restart=False, head_step=False, head=None)
        self.addCleanup(runner.LIVE.update, task=None, cancel=False)
        with mock.patch.object(orchestrator, '_ask', side_effect=fake_ask), \
             mock.patch.object(collab, 'changed_paths', return_value=set()), \
             mock.patch.object(collab, 'git', return_value=GIT_OK), \
             mock.patch.object(runner, 'remote_head', return_value='a' * 40), \
             mock.patch('sys.stdout', new_callable=io.StringIO):
            return runner.run_roles_task(Path('.'), t, '', 'a' * 40)

    def test_quota_worker_blocked_and_subtask_reassigned(self):
        calls = []

        def fake(root, member, prompt, schema=None, timeout=0, images=None):
            calls.append((member, schema))
            if schema is orchestrator.PLAN_SCHEMA:
                return json.dumps(PLAN)
            if schema is orchestrator.INTEGRATE_SCHEMA:
                return json.dumps(INTEG)
            if schema is None and member == 'gemini':
                raise collab.Blocked('gemini failed (issue=usage-limit) Resets in 138h45m')
            if schema is None:
                return f'{member} 결과'
            raise collab.Blocked('no verify in this test')
        report = self.run_task(task(workers=['gemini', 'gpt']), fake)
        self.assertIn('gemini', control.quota_blocks(self.board.dir))
        self.assertIn(('gpt', None), calls)                 # the sub-task went to gpt
        self.assertFalse(runner.enabled_members()['gemini'])
        self.assertIn('gpt 결과', report)

    def test_head_override_before_start(self):
        heads = []

        def fake(root, member, prompt, schema=None, timeout=0, images=None):
            if schema is orchestrator.PLAN_SCHEMA:
                heads.append(member)
                return json.dumps(PLAN)
            if schema is orchestrator.INTEGRATE_SCHEMA:
                heads.append(member)
                return json.dumps(INTEG)
            if schema is None:
                return 'ok'
            raise collab.Blocked('skip verify')
        control.set_head(self.board.dir, 'CHAT-T1', 'gpt')
        self.run_task(task(head='claude', id='CHAT-T1'), fake)
        self.assertEqual(heads, ['gpt', 'gpt'])

    def test_head_switch_during_plan_redoes_plan_with_new_head(self):
        heads = []

        def fake(root, member, prompt, schema=None, timeout=0, images=None):
            if schema is orchestrator.PLAN_SCHEMA:
                heads.append(member)
                if len(heads) == 1:          # CEO switches the head while claude is planning
                    control.set_head(self.board.dir, 'CHAT-T2', 'gpt')
                    runner.LIVE['restart'] = True
                return json.dumps(PLAN)
            if schema is orchestrator.INTEGRATE_SCHEMA:
                heads.append(member)
                return json.dumps(INTEG)
            if schema is None:
                return 'ok'
            raise collab.Blocked('skip verify')
        self.run_task(task(head='claude', id='CHAT-T2'), fake)
        self.assertEqual(heads, ['claude', 'gpt', 'gpt'])

    def test_cancel_stops_task(self):
        def fake(root, member, prompt, schema=None, timeout=0, images=None):
            if schema is orchestrator.PLAN_SCHEMA:
                control.request_cancel(self.board.dir, 'CHAT-T3')
                return json.dumps(PLAN)
            return 'ok'
        with self.assertRaises(control.Cancelled):
            self.run_task(task(id='CHAT-T3'), fake)

    def test_run_once_records_cancel_and_retry_clears_it(self):
        t = {'id': 'CHAT-T4'}
        failed = {}
        with mock.patch.object(runner, 'sync_root', return_value='a' * 40), \
             mock.patch.object(runner, 'ready_tasks', return_value=[t]), \
             mock.patch.object(runner, 'task_key', return_value='CHAT-T4:k'), \
             mock.patch.object(runner, 'save_failed'), \
             mock.patch.object(control, 'kill_children', return_value=0), \
             mock.patch.object(runner, 'execute_task', side_effect=control.Cancelled('대표가 중지함 (cancel)')), \
             mock.patch('sys.stdout', new_callable=io.StringIO), mock.patch('sys.stderr', new_callable=io.StringIO):
            runner.run_once(Path('.'), failed=failed)
            self.assertIn('중지', failed['CHAT-T4:k'])
            control.request_retry(self.board.dir, 'CHAT-T4')
            with mock.patch.object(runner, 'execute_task') as ok:
                runner.run_once(Path('.'), failed=failed)
            ok.assert_called_once()
        self.assertEqual(failed, {})


class EstimateTests(unittest.TestCase):
    def test_estimate_median_by_difficulty_and_usage_fallback(self):
        import json, tempfile
        from pathlib import Path
        import status
        with tempfile.TemporaryDirectory() as tmp:
            b = status.StatusBoard(Path('.'), publish=False, directory=Path(tmp))
            self.assertIsNone(b.estimate('normal'))
            (Path(tmp) / 'usage.jsonl').write_text(
                '\n'.join(json.dumps(e) for e in [
                    {'ts': '2026-11-18T00:10:00+09:00', 'task': 'A', 'seconds': 60},
                    {'ts': '2026-11-18T00:14:00+09:00', 'task': 'A', 'seconds': 30}]), 'utf-8')
            self.assertEqual(b.estimate('normal'), 300)
            (Path(tmp) / 'durations.jsonl').write_text('\n'.join(json.dumps(e) for e in [
                {'seconds': 100, 'difficulty': 'easy'}, {'seconds': 120, 'difficulty': 'easy'},
                {'seconds': 900, 'difficulty': 'hard'}]), 'utf-8')
            self.assertEqual(b.estimate('easy'), 120)
            self.assertEqual(b.estimate(None), 120)


class LimitDetectionTests(unittest.TestCase):
    def test_transcript_words_are_not_a_limit(self):
        import orchestrator
        transcript = ('exec rg quota runner.py\nrunner.py:39 QUOTA_MARKERS = orchestrator.QUOTA_MARKS\n'
                      '... rate limit handling in candidates.py ...\n' * 20 + 'ERROR: stream disconnected')
        self.assertFalse(orchestrator.collab.limit_hit(transcript))
        self.assertFalse(orchestrator.is_quota('gpt failed (exit 1): ' + transcript))
        self.assertTrue(orchestrator.is_quota("gpt usage-limit: You've hit your usage limit. Try again in 40 minutes"))
        self.assertTrue(orchestrator.collab.limit_hit('ERROR: 429 Too Many Requests'))
        self.assertTrue(orchestrator.is_quota('status=ERROR | error=Individual quota reached. Resets in 1h'))


if __name__ == '__main__':
    unittest.main()
