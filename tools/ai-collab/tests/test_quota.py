"""2026-11-30: per-AI usage bars (start / during / end of a task), no model quota spent."""
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import accounts  # noqa: E402
import collab  # noqa: E402
import quota  # noqa: E402
import status  # noqa: E402

FAKE_APP_SERVER = textwrap.dedent('''\
    #!{py}
    import json, sys
    assert sys.argv[1] == "app-server"
    for line in sys.stdin:
        msg = json.loads(line)
        if msg.get("method") == "initialize":
            print(json.dumps({{"id": msg["id"], "result": {{"userAgent": "fake"}}}}), flush=True)
        elif msg.get("method") == "account/rateLimits/read":
            print(json.dumps({{"method": "noise", "params": {{}}}}), flush=True)
            print(json.dumps({{"id": msg["id"], "result": {{"rateLimits": {{"limitId": "codex",
                "primary": {{"usedPercent": 62, "windowDurationMins": 300, "resetsAt": 1764500000}},
                "secondary": {{"usedPercent": 41, "windowDurationMins": 10080, "resetsAt": 1764900000}},
                "planType": "plus"}}}}}}), flush=True)
''')


class ClaudeEventTests(unittest.TestCase):
    def test_unified_windows(self):
        e = quota.from_claude_event({'status': 'allowed', 'unifiedWindows': {
            'five_hour': {'utilization': 0.09, 'resetsAt': 1790578200},
            'seven_day': {'utilization': 0.85, 'resetsAt': 1791036000}}})
        self.assertEqual([(w['name'], w['pct']) for w in e['windows']], [('5시간', 9.0), ('주간', 85.0)])
        self.assertEqual(e['state'], 'warn')
        self.assertTrue(e['windows'][0]['reset'])

    def test_rejected_is_limited(self):
        e = quota.from_claude_event({'status': 'rejected', 'rateLimitType': 'five_hour', 'resetsAt': 1790578200})
        self.assertEqual(e['state'], 'limited')

    def test_status_only_event_keeps_last_known_percent(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            future = 4102444800   # 2100-01-01: same window, not reset yet
            quota.record(state, 'claude', quota.from_claude_event(
                {'status': 'allowed', 'unifiedWindows': {'five_hour': {'utilization': 0.3, 'resetsAt': future}}}))
            quota.record(state, 'claude', quota.from_claude_event(
                {'status': 'allowed', 'rateLimitType': 'five_hour', 'resetsAt': future}))
            self.assertEqual(quota.load(state)['claude']['windows'][0]['pct'], 30.0)

    def test_new_window_drops_old_percent(self):
        # 대표 2026-12-09: Claude kept showing 52% from an earlier window.
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            quota.record(state, 'claude', quota.from_claude_event(
                {'status': 'allowed_warning', 'unifiedWindows': {'five_hour': {'utilization': 0.52, 'resetsAt': 4102444800}}}))
            quota.record(state, 'claude', quota.from_claude_event(
                {'status': 'allowed', 'rateLimitType': 'five_hour', 'resetsAt': 4102462800}))
            e = quota.load(state)['claude']
            self.assertIsNone(e['windows'][0]['pct'])
            self.assertEqual(e['state'], 'ok')

    def test_percent_expires_after_reset_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            quota.record(state, 'claude', quota.from_claude_event(
                {'status': 'allowed_warning', 'unifiedWindows': {'seven_day': {'utilization': 0.52, 'resetsAt': 1000}}}))
            e = quota.load(state)['claude']
            self.assertIsNone(e['windows'][0]['pct'])
            self.assertEqual(e['state'], 'ok')

    def test_stream_event_reaches_hook_and_is_not_shown_as_progress(self):
        seen = []
        with mock.patch.object(collab, 'RATE_HOOK', lambda m, info: seen.append((m, info))):
            line = collab.claude_stream_line(json.dumps({'type': 'rate_limit_event',
                                                         'rate_limit_info': {'status': 'allowed'}}))
        self.assertIsNone(line)
        self.assertEqual(seen, [('claude', {'status': 'allowed'})])


class GptTests(unittest.TestCase):
    def test_reads_app_server_without_sending_a_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / 'codex'
            exe.write_text(FAKE_APP_SERVER.format(py=sys.executable), 'utf-8')
            exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
            e = quota.gpt_read(str(exe), timeout=15)
        self.assertEqual([(w['name'], w['pct']) for w in e['windows']], [('5시간', 62.0), ('주간', 41.0)])
        self.assertEqual(e['source'], '공식 조회')
        self.assertIn('plus', e['note'])

    def test_missing_or_silent_server_is_unknown_not_zero(self):
        e = quota.gpt_read('/nonexistent/codex', timeout=2)
        self.assertEqual((e['state'], e['windows']), ('unknown', []))
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / 'codex'
            exe.write_text(f'#!{sys.executable}\nimport time\ntime.sleep(30)\n', 'utf-8')
            exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
            self.assertEqual(quota.gpt_read(str(exe), timeout=1)['state'], 'unknown')


class OwnRecordTests(unittest.TestCase):
    def test_kilo_counts_shared_free_limit(self):
        e = quota.kilo_entry(calls=170)
        self.assertEqual((e['windows'][0]['pct'], e['state']), (85.0, 'warn'))

    def test_gemini_block_and_last_success(self):
        self.assertEqual(quota.gemini_entry({'gemini': {'until': '2026-12-01T00:00'}}, [])['state'], 'limited')
        e = quota.gemini_entry({}, [{'member': 'gemini', 'status': 'done', 'ts': '2026-11-30T16:00'}])
        self.assertEqual(e['state'], 'ok')
        self.assertIn('16:00', e['note'])

    def test_compact_snapshot(self):
        snap = quota.compact({'kilo': quota.kilo_entry(calls=20)})
        self.assertEqual(snap['kilo']['windows'][0]['pct'], 10.0)
        self.assertEqual(snap['gpt']['state'], 'unknown')


class BoardSnapshotTests(unittest.TestCase):
    def test_start_and_end_snapshots_on_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'r'
            root.mkdir()
            board = status.StatusBoard(root, publish=False, directory=Path(tmp) / 's')
            calls = iter([{'gpt': {'windows': [{'name': '5시간', 'pct': 10}]}},
                          {'gpt': {'windows': [{'name': '5시간', 'pct': 25}]}}])
            board.quota_snapshot = lambda: next(calls)
            board.start_task({'id': 'T-01', 'goal': 'g'}, ['approved', 'publish'])
            board.end_task('published', 'r.md')
            last = board.status['last_task']
            self.assertEqual(last['quota_start']['gpt']['windows'][0]['pct'], 10)
            self.assertEqual(last['quota_end']['gpt']['windows'][0]['pct'], 25)

    def test_snapshot_failure_never_fails_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'r'
            root.mkdir()
            board = status.StatusBoard(root, publish=False, directory=Path(tmp) / 's')
            board.quota_snapshot = mock.Mock(side_effect=RuntimeError('codex down'))
            board.start_task({'id': 'T-01', 'goal': 'g'}, ['approved', 'publish'])
            self.assertNotIn('quota_start', board.status['task'])


class AccountRecordTests(unittest.TestCase):
    def row(self, member='gemini'):
        return {'member': member, 'state': 'unknown', 'detail': ''}

    def test_recent_success_means_connected(self):
        r = accounts.from_records(self.row(), [{'member': 'gemini', 'status': 'done', 'ts': '2026-11-30T16:00:00'}], {})
        self.assertEqual(r['state'], 'connected')

    def test_quota_block_means_signed_in_but_resting(self):
        r = accounts.from_records(self.row('kilo'), [], {'kilo': {'until': '2026-11-30T17:00:00'}})
        self.assertEqual(r['state'], 'connected')
        self.assertIn('한도', r['detail'])

    def test_recent_failure_stays_unknown_with_hint(self):
        r = accounts.from_records(self.row(), [{'member': 'gemini', 'status': 'failed', 'ts': 'x'}], {})
        self.assertEqual(r['state'], 'unknown')
        self.assertIn('로그인', r['detail'])

    def test_cli_with_status_command_is_untouched(self):
        r = accounts.from_records({'member': 'claude', 'state': 'not_logged_in', 'detail': 'd'},
                                  [{'member': 'claude', 'status': 'done'}], {})
        self.assertEqual(r['state'], 'not_logged_in')


if __name__ == '__main__':
    unittest.main()
