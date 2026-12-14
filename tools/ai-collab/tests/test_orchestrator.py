"""Conductor: head plans/assigns -> workers in parallel -> head integrates, verifies, scores."""
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import collab  # noqa: E402
import orchestrator  # noqa: E402
import status  # noqa: E402
spec = importlib.util.spec_from_file_location('runner_orch_test', HERE / 'runner.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
GIT_OK = subprocess.CompletedProcess([], 0, 'a' * 40, '')


def task(head='claude', workers=None, **over):
    t = {'schema': 1, 'id': 'C-1', 'repository': collab.REPO, 'branch': 'main', 'status': 'approved',
         'agent': 'gemini', 'goal': '설계 검토', 'allowed_files': ['tools/ai-collab/reports/C-1.md'],
         'checks': [], 'roles': {'head': head, 'workers': workers or ['gemini']}}
    t.update(over)
    return t


PLAN = {'subtasks': [
    {'id': 'S1', 'assignee': 'gemini', 'priority': 1, 'title': '코드 탐색', 'instruction': 'runner.py 확인', 'why': '저렴'},
    {'id': 'S2', 'assignee': 'gemini', 'priority': 2, 'title': '문서 대조', 'instruction': 'README 대조', 'why': '저렴'}],
    'deferred': ['성능 측정'], 'notes': 'Gemini에 두 작업 병렬', 'mode': 'split', 'answer': ''}
INTEG = {'verdict': 'revise', 'final': '최종 결과', 'fixes': ['S2 누락 보완'], 'reasons': ['근거'],
         'next': ['다음'], 'scores': [
             {'subtask': 'S1', 'worker': 'gemini', 'accuracy': 4, 'completeness': 3, 'efficiency': 5, 'comment': '좋음'},
             {'subtask': 'S2', 'worker': 'gemini', 'accuracy': 2, 'completeness': 2, 'efficiency': 4, 'comment': '누락'}]}


class RolesTests(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(collab.validate_roles(task('gpt', ['gemini', 'claude']))['workers'], ['gemini', 'claude'])

    def test_invalid(self):
        empty = task()
        empty['roles']['workers'] = []
        for t in (task('kilo'), task(workers=['exaone']), dict(task(), roles={'head': 'claude', 'verifier': 'claude', 'workers': ['gemini']}),
                  empty, task(agent='claude')):
            with self.subTest(t=t['roles']), self.assertRaises(collab.Blocked):
                collab.validate_roles(t)

    def test_gemini_head_and_verifier(self):
        t = task('gemini')
        t['roles']['verifier'] = 'gpt'
        self.assertEqual(collab.validate_roles(t)['verifier'], 'gpt')
        for bad in ('gemini', 'kilo'):
            t['roles']['verifier'] = bad
            with self.subTest(bad=bad), self.assertRaises(collab.Blocked):
                collab.validate_roles(t)

    def test_verifier_for(self):
        on = {'gpt': True, 'claude': True, 'gemini': True}
        self.assertEqual(orchestrator.verifier_for('gpt', on), 'claude')
        self.assertEqual(orchestrator.verifier_for('claude', on), 'gpt')
        self.assertEqual(orchestrator.verifier_for('gemini', on), 'claude')
        self.assertEqual(orchestrator.verifier_for('gpt', on, 'gemini'), 'gemini')
        self.assertEqual(orchestrator.verifier_for('gpt', on, 'gpt'), 'claude')      # never the head
        self.assertEqual(orchestrator.verifier_for('gpt', dict(on, gemini=False), 'gemini'), 'claude')
        self.assertIsNone(orchestrator.verifier_for('gpt', {'gpt': True, 'claude': False, 'gemini': False}))
        self.assertEqual(orchestrator.backup_upper('claude', on, 'gemini'), 'gemini')

    def test_upper_call_never_uses_free_gemini_api(self):
        calls = []
        def cli(*a, **k):
            raise collab.Blocked('gemini failed (issue=usage-limit) quota exceeded')
        with mock.patch.object(orchestrator, 'GEMINI_API_FALLBACK', True), \
             mock.patch.object(orchestrator, 'GEMINI_VIA_API', False), \
             mock.patch.object(orchestrator, 'QUOTA_HOOK', None), \
             mock.patch.object(orchestrator, 'gemini_api', lambda *a: calls.append(a) or 'api'), \
             mock.patch.object(collab, 'headless_cli', cli):
            with self.assertRaises(collab.Blocked):
                orchestrator.upper_ask(Path('.'), 'gemini', 'p')
            self.assertEqual(calls, [])
            orchestrator.GEMINI_VIA_API = True
            with self.assertRaises(collab.Blocked):
                orchestrator.upper_ask(Path('.'), 'gemini', 'p')
            self.assertEqual(calls, [])
            self.assertEqual(orchestrator.ask(Path('.'), 'gemini', 'p'), 'api')   # worker path unchanged

    def test_priority_validated_in_load_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / collab.TASK_DIR).mkdir(parents=True)
            (root / collab.TASK_DIR / 'C-1.json').write_text(json.dumps(task(priority=9)), 'utf-8')
            with self.assertRaisesRegex(collab.Blocked, 'priority'):
                collab.load_task(root, 'C-1')


class PlanTests(unittest.TestCase):
    def test_plan_prompt_has_workers_usage_and_rules(self):
        p = orchestrator.plan_prompt(task(priority=1), ['gemini', 'gpt'], 'gemini 3회')
        for part in ('gemini, gpt', 'gemini 3회', '같은 질문을 여러 작업자에게 반복하지 마세요', '우선순위 1, 1이 가장 높음', 'deferred'):
            self.assertIn(part, p)

    def test_normalize_drops_unknown_assignee_and_sorts(self):
        data = {'subtasks': [{'assignee': 'exaone', 'priority': 2, 'title': 'b', 'instruction': 'x'},
                             {'assignee': 'gemini', 'priority': 1, 'title': 'a', 'instruction': 'y'},
                             {'assignee': 'gemini', 'priority': 1, 'title': 'empty', 'instruction': ' '}],
                'deferred': [], 'notes': 'n'}
        plan = orchestrator.normalize_plan(data, ['gemini'])
        self.assertEqual([s['title'] for s in plan['subtasks']], ['a', 'b'])
        self.assertEqual({s['assignee'] for s in plan['subtasks']}, {'gemini'})

    def test_plan_failure_falls_back_to_gemini(self):
        with mock.patch.object(orchestrator, 'ask', side_effect=collab.Blocked('claude failed')):
            plan, st = orchestrator.make_plan(Path('.'), task(), 'claude', ['gemini'], '')
        self.assertEqual(st, 'fallback')
        self.assertEqual(plan['subtasks'][0]['assignee'], 'gemini')


class WorkTests(unittest.TestCase):
    def test_subtasks_run_in_parallel_with_their_own_instruction(self):
        seen, barrier = [], threading.Barrier(2, timeout=3)

        def fake_ask(root, member, prompt, schema=None, timeout=0, images=None):
            barrier.wait()          # both must be running at the same time
            seen.append(prompt)
            return 'ok ' + ('S1' if 'runner.py 확인' in prompt else 'S2')

        with mock.patch.object(orchestrator, 'ask', side_effect=fake_ask):
            results = orchestrator.run_subtasks(Path('.'), task(), PLAN)
        self.assertEqual(results['S1']['text'], 'ok S1')
        self.assertEqual(results['S2']['text'], 'ok S2')
        self.assertTrue(any('runner.py 확인' in p and 'README 대조' not in p for p in seen))

    def test_one_failing_worker_does_not_stop_others(self):
        def fake_ask(root, member, prompt, schema=None, timeout=0, images=None):
            if 'README' in prompt:
                raise collab.Blocked('gemini usage-limit')
            return 'ok'
        with mock.patch.object(orchestrator, 'ask', side_effect=fake_ask):
            r = orchestrator.run_subtasks(Path('.'), task(), PLAN)
        self.assertEqual((r['S1']['status'], r['S2']['status']), ('done', 'quota'))


class IntegrateTests(unittest.TestCase):
    def test_scores_bound_to_plan_workers(self):
        data = dict(INTEG, scores=INTEG['scores'] + [{'subtask': 'S9', 'worker': 'x', 'accuracy': 9,
                                                       'completeness': 1, 'efficiency': 1, 'comment': ''}])
        out = orchestrator.normalize_integration(data, PLAN)
        self.assertEqual([s['subtask'] for s in out['scores']], ['S1', 'S2'])

    def test_other_head_integrates_when_head_fails(self):
        calls = []

        def fake_ask(root, member, prompt, schema=None, timeout=0, images=None):
            calls.append(member)
            if member == 'claude':
                raise collab.Blocked('claude failed (exit 1): (issue=usage-limit)')
            return json.dumps(INTEG)
        with mock.patch.object(orchestrator, 'ask', side_effect=fake_ask):
            st, body, by = orchestrator.integrate(Path('.'), task(), 'claude', PLAN, {})
        self.assertEqual((st, by, calls), ('done', 'gpt', ['claude', 'gpt']))

    def test_both_heads_fail_reports_quota(self):
        with mock.patch.object(orchestrator, 'ask', side_effect=collab.Blocked('usage-limit')):
            st, body, by = orchestrator.integrate(Path('.'), task(), 'claude', PLAN, {})
        self.assertEqual(st, 'quota')

    def test_codex_used_for_gpt_with_schema(self):
        seen = {}

        def fake_run(cmd, input, capture_output, timeout, env):
            seen['cmd'] = cmd
            Path(cmd[cmd.index('-o') + 1]).write_text('{"a":1}', 'utf-8')
            return subprocess.CompletedProcess(cmd, 0, b'', b'')
        with mock.patch.object(orchestrator.pipeline, 'resolve_codex', return_value='codex'), \
             mock.patch.object(orchestrator.subprocess, 'run', side_effect=fake_run):
            self.assertEqual(orchestrator.ask(Path('.'), 'gpt', 'p', {'type': 'object'}), '{"a":1}')
        self.assertIn('read-only', seen['cmd'])
        self.assertIn('--output-schema', seen['cmd'])

    def test_gemini_gets_tool_rule(self):
        with mock.patch.object(collab, 'headless_cli', return_value='x') as cli:
            orchestrator.ask(Path('.'), 'gemini', '지시')
        self.assertIn('run_command', cli.call_args.args[1])


@mock.patch('accounts.available_cli_members', new=lambda state: ('claude', 'gpt', 'gemini', 'kilo'))
class RunnerConductorTests(unittest.TestCase):
    def run_task(self, t, integ=INTEG, plan=PLAN, verification=None, upward=False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        board = status.StatusBoard(Path('.'), publish=False, directory=Path(tmp.name), available={'gpt': True})

        def fake_ask(root, member, prompt, schema=None, timeout=0, images=None):
            if schema is orchestrator.PLAN_SCHEMA:
                return json.dumps(plan)
            if schema is orchestrator.INTEGRATE_SCHEMA:
                return json.dumps(integ)
            if verification is not None:
                if schema is orchestrator.VERIFY_SCHEMA:
                    return json.dumps({'score': 9, 'summary': '검증 통과', 'issues': [], 'weak': []})
                if schema is orchestrator.REVIEW_SCHEMA:
                    return json.dumps({'quality': 9, 'pass': True, 'note': '검증 통과', 'redo': []})
            if upward and schema is None and member == 'gemini':
                return f'{member} 결과\n[[AI360]]{{"score":4,"reason":"지시가 명확함"}}'
            return f'{member} 결과'
        with mock.patch.object(runner, 'board', board), \
             mock.patch.object(orchestrator, 'ask', side_effect=fake_ask), \
             mock.patch.object(collab, 'changed_paths', return_value=set()), \
             mock.patch.object(collab, 'git', return_value=GIT_OK), \
             mock.patch.object(runner, 'remote_head', return_value='a' * 40), \
             mock.patch('sys.stdout', new_callable=io.StringIO):
            report = runner.run_roles_task(Path('.'), t, '', 'a' * 40)
        return report, board

    def test_full_flow_report_status_scores_usage(self):
        report, board = self.run_task(task())
        for part in ('## 지시', '## 헤드 배분 계획', 'S1 [gemini] 우선순위 1', '미룸: 성능 측정',
                     '### S2 · gemini · 문서 대조', '**수정 요청**', '보완: S2 누락 보완',
                     '| S2 | gemini | 2 | 2 | 4 | 누락 |', '### 최종 결과'):
            self.assertIn(part, report)
        s = json.loads(board.status_file.read_text('utf-8'))
        self.assertEqual([x['name'] for x in s['task']['steps']],
                         ['approved', 'plan', 'S1·gemini', 'S2·gemini', 'integrate', 'verify1', 'publish'])
        scores = [json.loads(x) for x in (board.dir / 'scores.jsonl').read_text('utf-8').splitlines()]
        self.assertEqual([x['subtask'] for x in scores], ['S1', 'S2'])
        usage = [json.loads(x) for x in (board.dir / 'usage.jsonl').read_text('utf-8').splitlines()]
        self.assertEqual([u['role'] for u in usage][0], 'plan')
        self.assertIn('S1', [u['role'] for u in usage])
        self.assertIn('claude', board.usage_summary())

    def test_upward_and_downward_evaluation_reuses_normal_calls(self):
        import evaluation
        report, board = self.run_task(task(), upward=True, verification=True)
        rows = evaluation.read(board.dir)
        self.assertEqual(len([r for r in rows if r.get('direction') == 'upward']), 2)
        self.assertEqual(len([r for r in rows if r.get('direction') == 'downward']), 2)
        self.assertEqual(len([r for r in rows if r.get('direction') == 'verification']), 1)
        self.assertFalse(any(r.get('artifact') == 'peer-attempt' for r in rows))
        self.assertNotIn('[[AI360]]', report)
        self.assertNotIn('지시가 명확함', report)

    def test_verify_loop_redoes_weak_subtask_with_better_worker(self):
        seen = {'verify': 0}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        board = status.StatusBoard(Path('.'), publish=False, directory=Path(tmp.name), available={'gpt': True})

        def fake_ask(root, member, prompt, schema=None, timeout=0, images=None):
            if schema is orchestrator.PLAN_SCHEMA:
                return json.dumps({**PLAN, 'difficulty': 'hard'})
            if schema is orchestrator.INTEGRATE_SCHEMA:
                return json.dumps(INTEG)
            if schema is orchestrator.VERIFY_SCHEMA:
                seen['verify'] += 1
                seen.setdefault('verifier', member)
                score = 4 if seen['verify'] == 1 else 9
                return json.dumps({'score': score, 'summary': 's', 'issues': ['S2 부족'] if score < 7 else [],
                                   'weak': [{'subtask': 'S2', 'reason': 'r'}] if score < 7 else []})
            if schema is orchestrator.REVIEW_SCHEMA:
                ok = seen['verify'] > 1
                return json.dumps({'quality': 9 if ok else 4, 'pass': ok, 'note': 'n',
                                   'redo': [] if ok else [{'subtask': 'S2', 'assignee': 'claude', 'instruction': '보완'}]})
            return f'{member} 결과'
        with mock.patch.object(runner, 'board', board), \
             mock.patch.object(orchestrator, 'ask', side_effect=fake_ask), \
             mock.patch.object(collab, 'changed_paths', return_value=set()), \
             mock.patch.object(collab, 'git', return_value=GIT_OK), \
             mock.patch.object(runner, 'remote_head', return_value='a' * 40), \
             mock.patch('sys.stdout', new_callable=io.StringIO):
            report = runner.run_roles_task(Path('.'), task(workers=['gemini', 'claude']), '', 'a' * 40)
        self.assertEqual(seen['verify'], 2)
        self.assertEqual(seen['verifier'], 'gpt')                 # head claude -> gpt verifies
        s = json.loads(board.status_file.read_text('utf-8'))
        names = [x['name'] for x in s['task']['steps']]
        self.assertIn('S2·claude·2차', names)
        self.assertIn('integrate2', names)
        self.assertEqual(len(s['task']['rounds']), 2)
        self.assertIn('## 검증 라운드', report)
        self.assertIn('2회차', report)

    def test_below_bar_without_redo_head_fixes_itself(self):
        seen = {'verify': 0, 'feedback': None}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        board = status.StatusBoard(Path('.'), publish=False, directory=Path(tmp.name), available={'gpt': True})

        def fake_ask(root, member, prompt, schema=None, timeout=0, images=None):
            if schema is orchestrator.PLAN_SCHEMA:
                return json.dumps({**PLAN, 'difficulty': 'hard'})
            if schema is orchestrator.INTEGRATE_SCHEMA:
                if '교차 검증 기준에 못 미쳤습니다' in prompt:
                    seen['feedback'] = prompt
                return json.dumps(INTEG)
            if schema is orchestrator.VERIFY_SCHEMA:
                seen['verify'] += 1
                return json.dumps({'score': 5 if seen['verify'] == 1 else 9, 'summary': 's',
                                   'issues': ['근거 부족'] if seen['verify'] == 1 else [], 'weak': []})
            if schema is orchestrator.REVIEW_SCHEMA:
                ok = seen['verify'] > 1
                return json.dumps({'quality': 9 if ok else 5, 'pass': ok, 'note': '', 'redo': []})
            return f'{member} 결과'
        with mock.patch.object(runner, 'board', board), \
             mock.patch.object(orchestrator, 'ask', side_effect=fake_ask), \
             mock.patch.object(collab, 'changed_paths', return_value=set()), \
             mock.patch.object(collab, 'git', return_value=GIT_OK), \
             mock.patch.object(runner, 'remote_head', return_value='a' * 40), \
             mock.patch('sys.stdout', new_callable=io.StringIO):
            runner.run_roles_task(Path('.'), task(), '', 'a' * 40)
        self.assertEqual(seen['verify'], 2)
        self.assertIn('근거 부족', seen['feedback'])
        names = [x['name'] for x in json.loads(board.status_file.read_text('utf-8'))['task']['steps']]
        self.assertIn('integrate2', names)

    def test_normal_checks_once_then_head_fixes(self):
        seen = {'verify': 0, 'feedback': None}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        board = status.StatusBoard(Path('.'), publish=False, directory=Path(tmp.name), available={'gpt': True})

        def fake_ask(root, member, prompt, schema=None, timeout=0, images=None):
            if schema is orchestrator.PLAN_SCHEMA:
                return json.dumps({**PLAN, 'difficulty': 'normal'})
            if schema is orchestrator.INTEGRATE_SCHEMA:
                if '교차 검증 기준에 못 미쳤습니다' in prompt:
                    seen['feedback'] = prompt
                return json.dumps(INTEG)
            if schema is orchestrator.VERIFY_SCHEMA:
                seen['verify'] += 1
                return json.dumps({'score': 5 if seen['verify'] == 1 else 9, 'summary': 's',
                                   'issues': ['근거 부족'] if seen['verify'] == 1 else [], 'weak': []})
            if schema is orchestrator.REVIEW_SCHEMA:
                ok = seen['verify'] > 1
                return json.dumps({'quality': 9 if ok else 5, 'pass': ok, 'note': '', 'redo': []})
            return f'{member} 결과'
        with mock.patch.object(runner, 'board', board), \
             mock.patch.object(orchestrator, 'ask', side_effect=fake_ask), \
             mock.patch.object(collab, 'changed_paths', return_value=set()), \
             mock.patch.object(collab, 'git', return_value=GIT_OK), \
             mock.patch.object(runner, 'remote_head', return_value='a' * 40), \
             mock.patch('sys.stdout', new_callable=io.StringIO):
            runner.run_roles_task(Path('.'), task(), '', 'a' * 40)
        self.assertEqual(seen['verify'], 1)
        self.assertIn('근거 부족', seen['feedback'])
        names = [x['name'] for x in json.loads(board.status_file.read_text('utf-8'))['task']['steps']]
        self.assertIn('integrate2', names)
        self.assertNotIn('verify2', names)

    def test_easy_skips_verification(self):
        seen = {'verify': 0, 'feedback': None}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        board = status.StatusBoard(Path('.'), publish=False, directory=Path(tmp.name), available={'gpt': True})

        def fake_ask(root, member, prompt, schema=None, timeout=0, images=None):
            if schema is orchestrator.PLAN_SCHEMA:
                return json.dumps({**PLAN, 'difficulty': 'easy'})
            if schema is orchestrator.INTEGRATE_SCHEMA:
                if '교차 검증 기준에 못 미쳤습니다' in prompt:
                    seen['feedback'] = prompt
                return json.dumps(INTEG)
            if schema is orchestrator.VERIFY_SCHEMA:
                seen['verify'] += 1
                return json.dumps({'score': 5 if seen['verify'] == 1 else 9, 'summary': 's',
                                   'issues': ['근거 부족'] if seen['verify'] == 1 else [], 'weak': []})
            if schema is orchestrator.REVIEW_SCHEMA:
                ok = seen['verify'] > 1
                return json.dumps({'quality': 9 if ok else 5, 'pass': ok, 'note': '', 'redo': []})
            return f'{member} 결과'
        with mock.patch.object(runner, 'board', board), \
             mock.patch.object(orchestrator, 'ask', side_effect=fake_ask), \
             mock.patch.object(collab, 'changed_paths', return_value=set()), \
             mock.patch.object(collab, 'git', return_value=GIT_OK), \
             mock.patch.object(runner, 'remote_head', return_value='a' * 40), \
             mock.patch('sys.stdout', new_callable=io.StringIO):
            runner.run_roles_task(Path('.'), task(), '', 'a' * 40)
        self.assertEqual(seen['verify'], 0)
        names = [x['name'] for x in json.loads(board.status_file.read_text('utf-8'))['task']['steps']]
        self.assertNotIn('verify1', names)

    def test_score_not_rising_stops_repeats(self):
        seen = {'verify': 0}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        board = status.StatusBoard(Path('.'), publish=False, directory=Path(tmp.name), available={'gpt': True})

        def fake_ask(root, member, prompt, schema=None, timeout=0, images=None):
            if schema is orchestrator.PLAN_SCHEMA:
                return json.dumps({**PLAN, 'difficulty': 'hard'})
            if schema is orchestrator.INTEGRATE_SCHEMA:
                return json.dumps(INTEG)
            if schema is orchestrator.VERIFY_SCHEMA:
                seen['verify'] += 1
                return json.dumps({'score': 5, 'summary': 's', 'issues': ['부족'], 'weak': []})
            if schema is orchestrator.REVIEW_SCHEMA:
                return json.dumps({'quality': 5, 'pass': False, 'note': '', 'redo': []})
            return f'{member} 결과'
        out = {'status': 'none', 'files': [], 'note': '', 'summary': ''}
        with mock.patch.object(runner, 'board', board), \
             mock.patch.object(orchestrator, 'ask', side_effect=fake_ask), \
             mock.patch.object(runner.applier, 'apply_final', return_value=out), \
             mock.patch.object(collab, 'changed_paths', return_value=set()), \
             mock.patch.object(collab, 'git', return_value=GIT_OK), \
             mock.patch.object(runner, 'remote_head', return_value='a' * 40), \
             mock.patch('sys.stdout', new_callable=io.StringIO):
            runner.run_roles_task(Path('.'), task(apply=True), '', 'a' * 40)   # hard + apply: limit 3
        self.assertEqual(seen['verify'], 2)
        rounds = json.loads(board.status_file.read_text('utf-8'))['task']['rounds']
        self.assertIn('반복 중단', rounds[-1]['stopped'])

    def test_apply_step_runs_after_verification(self):
        out = {'status': 'applied', 'files': ['tools/ai-collab/x.py'], 'note': '테스트 통과 (1회차)', 'summary': 's'}
        with mock.patch.object(runner.applier, 'apply_final', return_value=out) as ap:
            report, board = self.run_task(task(apply=True), integ={**INTEG, 'verdict': 'approve', 'fixes': []},
                                          verification=True)
        ap.assert_called_once()
        s = json.loads(board.status_file.read_text('utf-8'))
        names = [x['name'] for x in s['task']['steps']]
        self.assertLess(names.index('verify1'), names.index('apply'))
        self.assertTrue(s['task']['rounds'][-1]['pass'])
        self.assertEqual(s['task']['applied']['files'], ['tools/ai-collab/x.py'])
        self.assertIn('## 자동 적용', report)
        self.assertEqual(runner.applier.publish_task(task(apply=True), out['files'])['checks'], ['python-unit'])

    def test_no_apply_without_flag(self):
        with mock.patch.object(runner.applier, 'apply_final') as ap:
            self.run_task(task())
        ap.assert_not_called()

    def test_all_subtasks_failed_raises(self):
        with self.assertRaises(collab.Blocked):
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            board = status.StatusBoard(Path('.'), publish=False, directory=Path(tmp.name))
            with mock.patch.object(runner, 'board', board), \
                 mock.patch.object(orchestrator, 'make_plan', return_value=(PLAN, 'done')), \
                 mock.patch.object(orchestrator, 'ask', side_effect=collab.Blocked('down')), \
                 mock.patch.object(collab, 'changed_paths', return_value=set()), \
                 mock.patch.object(collab, 'git', return_value=GIT_OK), \
                 mock.patch('sys.stdout', new_callable=io.StringIO):
                runner.run_roles_task(Path('.'), task(), '', 'a' * 40)

    def test_priority_order_of_ready_tasks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / collab.TASK_DIR).mkdir(parents=True)
            for tid, pr in (('A-1', 4), ('B-1', 1), ('C-2', 3)):
                t = task(id=tid, priority=pr, allowed_files=[f'tools/ai-collab/reports/{tid}.md'])
                (root / collab.TASK_DIR / f'{tid}.json').write_text(json.dumps(t), 'utf-8')
            with mock.patch.object(collab, 'git', return_value=subprocess.CompletedProcess([], 0, '', '')):
                self.assertEqual([t['id'] for t in runner.ready_tasks(root)], ['B-1', 'C-2', 'A-1'])


class EndToEndTests(unittest.TestCase):
    def test_publishes_conductor_report(self):
        import test_runner
        base = test_runner.RunnerGitWorkflowTests('test_draft_task_skipped')
        base.setUp()
        self.addCleanup(base.tearDown)
        r = test_runner.runner
        t = dict(base.task, agent='gemini', roles={'head': 'gpt', 'workers': ['gemini']})
        (base.root / r.collab.TASK_DIR / 'ABC-01.json').write_text(json.dumps(t), encoding='utf-8')
        test_runner.git(base.root, 'commit', '-qam', 'conductor task')
        test_runner.git(base.root, 'push', '-q', 'origin', 'HEAD:refs/heads/main')

        def fake_ask(root, member, prompt, schema=None, timeout=0, images=None):
            if schema is r.orchestrator.PLAN_SCHEMA:
                return json.dumps(PLAN)
            if schema is r.orchestrator.INTEGRATE_SCHEMA:
                return json.dumps(INTEG)
            return '작업자 결과문'
        with mock.patch.object(r.collab, 'origin_is_expected', return_value=True), \
             mock.patch.object(r.orchestrator, 'ask', side_effect=fake_ask), \
             mock.patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(r.run_once(base.root), 1)
        body = base.report.read_text('utf-8')
        for part in ('작업자 결과문', '## 헤드 취합·검증·보완 — gpt', '## 자동 검사 기록'):
            self.assertIn(part, body)


class DifficultyTests(unittest.TestCase):
    def test_verify_limit_by_difficulty(self):
        n = orchestrator.normalize_plan({**PLAN, 'difficulty': 'easy'}, ['gemini'])
        self.assertEqual(orchestrator.verify_limit({}, n), 0)
        self.assertEqual(orchestrator.verify_limit({'apply': True}, n), 1)   # file changes: checked once
        self.assertEqual(orchestrator.verify_limit({}, orchestrator.normalize_plan(PLAN, ['gemini'])), 1)
        self.assertEqual(orchestrator.verify_limit({}, {'difficulty': 'hard'}), 2)
        self.assertEqual(orchestrator.verify_limit({'apply': True}, {'difficulty': 'hard'}), 3)
        self.assertIn('difficulty', orchestrator.PLAN_SCHEMA['required'])


if __name__ == '__main__':
    unittest.main()


class CostTierTests(unittest.TestCase):
    def test_default_pool_is_all_three_including_head(self):
        t = task('gpt')
        del t['roles']['workers']
        self.assertEqual(collab.validate_roles(t)['workers'], ['gemini', 'claude', 'gpt'])
        t['roles']['workers'] = ['claude']
        self.assertEqual(collab.validate_roles(t)['workers'], ['claude'])

    def test_prompt_states_claude_is_most_expensive(self):
        p = orchestrator.plan_prompt(task('gpt'), ['gemini', 'claude'], '')
        self.assertIn('claude=가장 비쌈', p)
        self.assertIn('gemini=가장 저렴', p)
