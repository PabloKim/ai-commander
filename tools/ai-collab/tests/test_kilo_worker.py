"""Kilo free worker in AI Commander: public tasks only, never head/verifier, off by default."""
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import collab  # noqa: E402
import control  # noqa: E402
import inbox  # noqa: E402
import orchestrator  # noqa: E402
import runner  # noqa: E402
import status  # noqa: E402
from test_orchestrator import GIT_OK, INTEG, task  # noqa: E402

PLAN_K = {'mode': 'split', 'answer': '', 'notes': '문안은 무료 kilo', 'deferred': [], 'subtasks': [
    {'id': 'S1', 'assignee': 'kilo', 'priority': 1, 'title': '문안 초안', 'instruction': '상품 설명 3안', 'why': '무료'},
    {'id': 'S2', 'assignee': 'gpt', 'priority': 2, 'title': '검토', 'instruction': '검토', 'why': '정밀'}]}



def setUpModule():
    orchestrator.PRIVATE_TASK = False   # runner tests set it per task

class RulesTests(unittest.TestCase):
    def test_kilo_only_for_public_tasks(self):
        with self.assertRaises(collab.Blocked):
            collab.validate_roles(task(workers=['kilo']))
        self.assertEqual(collab.validate_roles(task(workers=['kilo', 'gpt'], public=True))['workers'], ['kilo', 'gpt'])
        t = task(public=True)
        del t['roles']['workers']
        self.assertIn('kilo', collab.validate_roles(t)['workers'])
        t = task()
        del t['roles']['workers']
        self.assertNotIn('kilo', collab.validate_roles(t)['workers'])
        with self.assertRaises(collab.Blocked):
            collab.validate_roles(task(head='kilo', public=True))

    def test_public_cannot_be_sensitive_and_inbox_carries_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / collab.TASK_DIR).mkdir(parents=True)
            t = inbox.task_for({'id': '20261117-1-ab', 'text': 't', 'head': 'gpt', 'files': [], 'public': True})
            self.assertTrue(t['public'])
            t['sensitive'] = True
            (root / collab.TASK_DIR / f'{t["id"]}.json').write_text(json.dumps(t), 'utf-8')
            with self.assertRaisesRegex(collab.Blocked, 'public'):
                collab.load_task(root, t['id'])
        self.assertFalse(inbox.task_for({'id': '20261117-1-ab', 'text': 't', 'head': 'gpt', 'files': []})['public'])

    def test_kilo_off_by_default(self):
        with mock.patch.object(runner, 'agent_config', return_value={}):
            self.assertFalse(runner.enabled_members()['kilo'])
        with mock.patch.object(runner, 'agent_config', return_value={'kilo': {'enabled': True}}):
            self.assertTrue(runner.enabled_members()['kilo'])

    def test_kilo_prompt_has_no_repo_instructions(self):
        p = orchestrator.worker_prompt(task(), PLAN_K['subtasks'][0])
        self.assertNotIn('저장소', p)
        self.assertIn('상품 설명 3안', p)

    def test_kilo_call_maps_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'o.txt'
            out.write_text('초안', 'utf-8')
            with mock.patch('candidates.call', return_value={'status': 'done', 'output_file': str(out)}):
                self.assertEqual(orchestrator.ask(Path('.'), 'kilo', 'p'), '초안')
            hook = mock.Mock()
            with mock.patch('candidates.call', return_value={'status': 'quota', 'error': '429'}), \
                 mock.patch.object(orchestrator, 'QUOTA_HOOK', hook):
                with self.assertRaisesRegex(collab.Blocked, 'usage-limit'):
                    orchestrator.ask(Path('.'), 'kilo', 'p')
            hook.assert_called_once()
            with mock.patch('candidates.call', return_value={'status': 'not_free', 'error': 'cost'}):
                with self.assertRaisesRegex(collab.Blocked, r'kilo\(.*\) not_free'):
                    orchestrator.ask(Path('.'), 'kilo', 'p')


class ChainTests(unittest.TestCase):
    def test_falls_through_free_models_and_code_first(self):
        tried = []

        def fake(prompt, timeout, model, label):
            tried.append(model)
            if len(tried) < 3:
                raise collab.Blocked(f'usage-limit: {label} quota')
            return 'ok'
        with mock.patch.object(orchestrator, 'kilo_call', side_effect=fake):
            self.assertEqual(orchestrator.kilo_chain('문안 써줘', 10), 'ok')
        self.assertEqual(tried[0], 'nvidia/nemotron-3-ultra-550b-a55b:free')
        tried.clear()
        with mock.patch.object(orchestrator, 'kilo_call', side_effect=fake):
            orchestrator.kilo_chain('이 함수의 버그 찾아줘', 10)
        self.assertEqual(tried[0], 'cohere/north-mini-code:free')
        tried.clear()
        with mock.patch.object(orchestrator, 'kilo_call', side_effect=fake):
            orchestrator.kilo_chain('code 근거로 플랫폼을 비교 분석해 (Claude Code, Codex)', 10)
        self.assertEqual(tried[0], 'nvidia/nemotron-3-ultra-550b-a55b:free')   # comparison, not coding

    def test_answering_model_is_recorded_per_subtask(self):
        def fake(prompt, timeout, model, label):
            if model.endswith('ultra-550b-a55b:free'):
                raise collab.Blocked('usage-limit: quota')
            return 'ok'
        plan = {'subtasks': [{'id': 'S1', 'assignee': 'kilo', 'title': 't', 'instruction': '문안', 'priority': 1}]}
        with mock.patch.object(orchestrator, 'kilo_call', side_effect=fake):
            res = orchestrator.run_subtasks(Path('.'), task(public=True), plan)
        self.assertEqual(res['S1']['model'], 'Reflection Beam 1.0')   # 2nd in chain since 2026-11-30
        self.assertEqual(res['S1']['skipped'], ['Nemotron 3 Ultra'])

    def test_beam_is_allowlisted_us_model_second_in_chain(self):
        import candidates
        info = candidates.ALLOWLIST['reflection/beam-free']
        self.assertEqual((info['country'], info['variant']), ('US', 'medium'))
        self.assertEqual(orchestrator.KILO_CHAIN[1], 'reflection/beam-free')

    def test_model_being_tried_is_shown_live(self):
        seen = []

        def fake(prompt, timeout, model, label):
            if model.endswith('ultra-550b-a55b:free'):
                raise collab.Blocked('usage-limit: quota')
            return 'ok'
        plan = {'subtasks': [{'id': 'S1', 'assignee': 'kilo', 'title': 't', 'instruction': '문안', 'priority': 1}]}
        with mock.patch.object(orchestrator, 'kilo_call', side_effect=fake), \
             mock.patch.object(orchestrator, 'MODEL_HOOK', lambda sub, m, sk: seen.append((sub['id'], m, sk))):
            orchestrator.run_subtasks(Path('.'), task(public=True), plan)
        self.assertEqual(seen[0][0], 'S1')
        self.assertIn('응답 대기', seen[0][1])
        self.assertEqual(seen[1][2], [orchestrator.model_label('nvidia/nemotron-3-ultra-550b-a55b:free')])

    def test_dashboard_pick_goes_first_and_others_stay_as_fallback(self):
        tried = []

        def fake(prompt, timeout, model, label):
            tried.append(model)
            if len(tried) == 1:
                raise collab.Blocked(f'usage-limit: {label} quota')
            return 'ok'
        with mock.patch.dict(orchestrator.MODELS, {'kilo': 'nvidia/nemotron-3.5-lightning:free'}), \
             mock.patch.object(orchestrator, 'kilo_call', side_effect=fake):
            orchestrator.kilo_chain('이 함수의 버그 찾아줘', 10)          # pick beats the code rule
        self.assertEqual(tried, ['nvidia/nemotron-3.5-lightning:free', 'cohere/north-mini-code:free'])

    def test_only_free_allowlisted_models_are_offered_and_saved(self):
        import candidates
        import dashboard
        ids = [m['id'] for m in candidates.kilo_free_models()]
        self.assertEqual(ids, list(orchestrator.KILO_CHAIN))                    # same set, chain order
        self.assertTrue(all(i.endswith((':free', '-free')) for i in ids))
        self.assertNotIn('gemapi/flash', ids)
        self.assertIsNone(candidates.model_problem('reflection/beam-free'))     # was stopping the chain
        self.assertEqual(candidates.model_problem('other/x-free')[0], 'not_free')  # not allow-listed
        for mid in ids:
            self.assertEqual(candidates.KILO_NAMES[mid], orchestrator.model_label(mid))
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            h = dashboard.make_handler(state)
            fake = mock.Mock()
            fake.send_json = lambda *a, **k: None
            h.save_agent(fake, {'model': ids[2]}, 'kilo')
            self.assertEqual(json.loads((state / 'agents.json').read_text('utf-8'))['kilo']['model'], ids[2])
            with self.assertRaises(ValueError):
                h.save_agent(fake, {'model': 'anthropic/claude-opus'}, 'kilo')   # paid / not listed
            with mock.patch.object(runner, 'agent_config',
                                   return_value={'kilo': {'model': ids[2]}, 'gpt': {'model': 'gpt-5'}}):
                self.assertEqual(runner.chosen_models()['kilo'], ids[2])
            with mock.patch.object(runner, 'agent_config', return_value={'kilo': {'model': 'paid/model'}}):
                self.assertNotIn('kilo', runner.chosen_models())

    def test_policy_problem_stops_chain(self):
        with mock.patch.object(orchestrator, 'kilo_call', side_effect=collab.Blocked('kilo(x) not_free: cost')) as k:
            with self.assertRaises(collab.Blocked):
                orchestrator.kilo_chain('문안', 10)
        self.assertEqual(k.call_count, 1)

    def test_variant_per_model(self):
        import candidates
        self.assertEqual(candidates.ALLOWLIST['cohere/north-mini-code:free']['variant'], 'thinking')
        self.assertIsNone(candidates.model_problem('nvidia/nemotron-3.5-lightning:free'))


@mock.patch('accounts.available_cli_members', new=lambda state: ('claude', 'gpt', 'gemini', 'kilo'))
@mock.patch('candidates.kilo_ready', new=lambda: True)
class FlowTests(unittest.TestCase):
    def run_task(self, t, agents):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        board = status.StatusBoard(Path('.'), publish=False, directory=Path(tmp.name), available={'gpt': True})
        seen = []

        def fake(root, member, prompt, schema=None, timeout=0, images=None):
            if schema is orchestrator.PLAN_SCHEMA:
                seen.append(('plan', prompt))
                return json.dumps(PLAN_K)
            if schema is orchestrator.INTEGRATE_SCHEMA:
                return json.dumps(INTEG)
            if schema is None:
                seen.append((member, prompt))
                return f'{member} 결과'
            raise collab.Blocked('skip verify')
        with mock.patch.object(runner, 'board', board), \
             mock.patch.object(runner, 'agent_config', return_value=agents), \
             mock.patch.object(orchestrator, '_ask', side_effect=fake), \
             mock.patch.object(collab, 'changed_paths', return_value=set()), \
             mock.patch.object(collab, 'git', return_value=GIT_OK), \
             mock.patch.object(runner, 'remote_head', return_value='a' * 40), \
             mock.patch('sys.stdout', new_callable=io.StringIO):
            report = runner.run_roles_task(Path('.'), t, '', 'a' * 40)
        return report, seen

    def test_public_task_uses_kilo_when_on(self):
        t = task(public=True)
        del t['roles']['workers']
        report, seen = self.run_task(t, {'kilo': {'enabled': True}})
        self.assertIn('kilo', [m for m, _ in seen])
        self.assertIn('kilo=무료', seen[0][1])               # head told about kilo
        self.assertIn('mode="split"으로 kilo에게 맡기고', seen[0][1])   # and to delegate, not answer directly
        self.assertIn('kilo 결과', report)

    def test_kilo_off_or_private_task_never_reaches_kilo(self):
        t = task(public=True)
        del t['roles']['workers']
        _, seen = self.run_task(t, {})                       # kilo switched off
        self.assertNotIn('kilo', [m for m, _ in seen])
        t = task()
        del t['roles']['workers']
        _, seen = self.run_task(t, {'kilo': {'enabled': True}})   # private task
        self.assertNotIn('kilo', [m for m, _ in seen])
        self.assertNotIn('kilo=무료', seen[0][1])


class SpreadTests(unittest.TestCase):
    def test_parallel_kilo_subtasks_start_on_different_models(self):
        first = {}

        def fake(prompt, timeout, model, label):
            first.setdefault(prompt, model)
            return 'ok'
        subs = [{'id': f'S{i}', 'assignee': 'kilo', 'title': 't', 'instruction': f'문안 {i}', 'priority': 1}
                for i in (1, 2, 3)]
        with mock.patch.object(orchestrator, 'kilo_call', side_effect=fake):
            orchestrator.run_subtasks(Path('.'), task(public=True), {'subtasks': subs})
        self.assertEqual(len(set(first.values())), 3)

    def test_plan_prompt_allows_many_per_worker_and_head_as_worker(self):
        text = orchestrator.plan_prompt(task(public=True), ['gemini', 'gpt', 'kilo'], '')
        self.assertIn('여러 하위 작업', text)
        self.assertIn('헤드인 당신도', text)




class PlanGuardTests(unittest.TestCase):
    def test_merge_subtask_dropped_and_repo_work_moved_off_api_gemini(self):
        data = {'mode': 'split', 'difficulty': 'hard', 'notes': 'n', 'deferred': [], 'subtasks': [
            {'id': 'S1', 'assignee': 'gemini', 'priority': 1, 'title': '구조 분석', 'instruction': '저장소를 읽고 병목을 file:line으로'},
            {'id': 'S2', 'assignee': 'kilo', 'priority': 1, 'title': '외부 비교', 'instruction': '공개 플랫폼 비교'},
            {'id': 'S3', 'assignee': 'claude', 'priority': 2, 'title': '최종 종합', 'instruction': 'S1과 S2 결과를 종합해 로드맵'}]}
        with mock.patch.object(orchestrator, 'GEMINI_VIA_API', True):
            plan = orchestrator.normalize_plan(data, ['gemini', 'gpt', 'claude', 'kilo'])
        self.assertEqual([s['assignee'] for s in plan['subtasks']], ['gpt', 'kilo'])
        self.assertIn('취합 단계', plan['deferred'][0])
        with mock.patch.object(orchestrator, 'GEMINI_VIA_API', False):
            plan = orchestrator.normalize_plan(data, ['gemini', 'gpt', 'claude', 'kilo'])
        self.assertEqual(plan['subtasks'][0]['assignee'], 'gemini')   # CLI Gemini can read the repo

    def test_plan_prompt_korean_and_api_gemini_note(self):
        with mock.patch.object(orchestrator, 'GEMINI_VIA_API', True):
            text = orchestrator.plan_prompt(task(public=True), ['gemini', 'gpt'], '')
        self.assertIn('한국어로', text)
        self.assertIn('저장소를 직접 못 읽습니다', text)
        self.assertIn('취합은 헤드가', text)


class ShareAndSpreadTests(unittest.TestCase):
    def test_paid_cap_and_repo_work_stays_with_kilo_when_files_shared(self):
        data = {'mode': 'split', 'difficulty': 'hard', 'notes': 'n', 'deferred': [], 'subtasks': [
            {'id': f'S{i}', 'assignee': 'gpt', 'priority': 1, 'title': f't{i}', 'instruction': f'일 {i}'} for i in (1, 2, 3)]
            + [{'id': 'S4', 'assignee': 'kilo', 'priority': 1, 'title': 'k', 'instruction': '저장소의 dashboard.html 검토'}]}
        with mock.patch.object(orchestrator, 'SHARE_FILES', {'tools/ai-collab/dashboard.html': '<html>'}):
            plan = orchestrator.normalize_plan(data, ['gemini', 'gpt', 'claude', 'kilo'])
        who = [s['assignee'] for s in plan['subtasks']]
        self.assertEqual(who.count('gpt'), 2)
        self.assertEqual(who.count('claude'), 1)
        self.assertEqual(who[3], 'kilo')
        with mock.patch.object(orchestrator, 'SHARE_FILES', {}):
            plan = orchestrator.normalize_plan(data, ['gemini', 'gpt', 'claude', 'kilo'])
        self.assertNotEqual(plan['subtasks'][3]['assignee'], 'kilo')   # nothing shared: kilo cannot read

    def test_kilo_gets_shared_files_and_api_gemini_only_named_ones(self):
        seen = {}

        def fake(model, prompt, public=False, timeout=0, files=None, **kw):
            seen[model] = files
            return {'status': 'done', 'output_file': __file__}
        files = {'agent.md': '규칙', 'tools/ai-collab/runner.py': 'code'}
        plan = {'subtasks': [{'id': 'S1', 'assignee': 'kilo', 'title': 't', 'instruction': '검토', 'priority': 1}]}
        import candidates
        with mock.patch.object(orchestrator, 'SHARE_FILES', files), \
             mock.patch.object(candidates, 'call', side_effect=fake):
            orchestrator.run_subtasks(Path('.'), task(public=True), plan)
            orchestrator.CALL_INFO.files = orchestrator.share.paste(orchestrator.share.referenced(files, 'runner.py 확인'))
            orchestrator.gemini_api('runner.py 확인', 10)
        self.assertEqual(set(next(v for k, v in seen.items() if k != 'gemapi/flash')), set(files))
        self.assertEqual(list(seen['gemapi/flash']), ['tools/ai-collab/runner.py'])


class ShareModuleTests(unittest.TestCase):
    def test_denied_and_masked(self):
        import share
        self.assertTrue(share.denied('tools/ai-collab/secrets.local.env'))
        self.assertTrue(share.denied('tools/ai-collab/exaone_api_key.enc.json'))
        self.assertFalse(share.denied('tools/ai-collab/runner.py'))
        with self.assertRaises(ValueError):
            share.save(Path('.'), {'allow': ['../x/*']})
        files = share.collect(Path(__file__).resolve().parents[3], None)
        self.assertIn('tools/ai-collab/dashboard.html', files)
        self.assertFalse(any(orchestrator.collab.SECRET_RE.search(t) for t in files.values()))


if __name__ == '__main__':
    unittest.main()
