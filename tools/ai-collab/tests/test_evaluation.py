"""360 evaluation: isolation, identity, evidence, bounded calls and backward compatibility."""
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import evaluation as e
import orchestrator
import runner

MODELS = {'gpt': 'gpt-5', 'claude': 'claude-sonnet-4', 'gemini': 'gemini-3-pro'}
REG = {'api_a': {'model': 'gpt-5', 'model_id': 'custom/gateway/gpt-5'},
       'api_b': {'model': 'raon-1', 'model_id': 'custom/raon/raon-1'},
       'api_c': {'model': 'unknown-alias', 'model_id': 'custom/route/unknown-alias'}}

def ident(member, actual=None):
    return e.identity(member, MODELS, REG, actual)

def task(n=1):
    return {'id': f'T-{n}', 'goal': '코드 개발', 'public': False}

def vote(n, a, b, role='execution', score=4, artifact='S1', difficulty='normal'):
    return e.subjective(task(n), difficulty, ident(a), ident(b), role, score, '구체적 근거', artifact, 'test')

class Board:
    def __init__(self, root):
        self.dir = root
        self.lock = threading.RLock()
    def record(self, kind, row):
        with self.lock, (self.dir / (kind + '.jsonl')).open('a', encoding='utf-8') as out:
            out.write(json.dumps(row, ensure_ascii=False) + '\n')

class IdentityTests(unittest.TestCase):
    def test_same_model_different_transport_not_independent(self):
        self.assertFalse(e.distinct_model(ident('gpt'), ident('api_a')))
        self.assertIsNone(vote(1, 'api_a', 'gpt'))
        self.assertIsNone(vote(1, 'gpt', 'gpt'))

    def test_different_developers_and_unknown(self):
        self.assertTrue(e.independent(ident('gpt'), ident('claude')))
        self.assertFalse(e.independent(ident('gpt'), ident('api_c')))
        self.assertFalse(vote(1, 'gpt', 'api_c')['independent'])
        self.assertEqual(ident('api_b', 'custom/raon/raon-1')['model'], 'raon-1')

    def test_invalid_or_secret_evidence_abstains(self):
        for score in (0, 6, True, '4', None):
            self.assertIsNone(vote(1, 'gpt', 'claude', score=score))
        self.assertIsNone(e.subjective(task(), 'normal', ident('gpt'), ident('claude'), 'execution',
                                      5, ' ', 'S1', 'test'))
        self.assertEqual(e.category(task()), 'development')

class LedgerTests(unittest.TestCase):
    def test_upward_metadata_removed_not_in_answer(self):
        body, v = e.split_upward('실제 결과\n[[AI360]]{"score":4,"reason":"명확한 목표"}')
        self.assertEqual(body, '실제 결과')
        self.assertEqual(v, {'score': 4, 'reason': '명확한 목표'})
        self.assertEqual(e.split_upward('answer\n[[AI360]]bad'), ('answer', None))
        self.assertEqual(e.split_upward('answer'), ('answer', None))
        self.assertEqual(e.split_upward('answer\n[[AI360]]{"score":true,"reason":"x"}'), ('answer', None))

    def test_dedup_and_corrupt_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            board = Board(Path(tmp))
            r = vote(1, 'gpt', 'claude')
            e.record(board, r)
            e.record(board, {**r, 'score': 1})
            with (board.dir / 'evaluation.jsonl').open('a') as f:
                f.write('invalid\n{"id":"bad","kind":"subjective"}\n')
            self.assertEqual(e.read(board.dir), [r])

    def test_objective_missing_not_zero(self):
        r = e.objective(task(), 'normal', ident('gpt'), 'execution', 'done', 1.2, 'S1',
                        tokens_in=None, tokens_out=5, check_runs=2, checks_passed=1)
        self.assertNotIn('tokens_in', r)
        self.assertEqual(r['tokens_out'], 5)
        self.assertEqual(r['check_runs'], 2)

    def test_profile_task_weight_and_family_diversity(self):
        rows = [vote(1, 'gpt', 'claude', score=5, artifact='S'+str(i)) for i in range(10)]
        rows += [vote(2, 'gemini', 'claude', score=1), vote(3, 'gpt', 'claude', score=3)]
        p = e.profiles(rows, 'development', {'claude': ident('claude')})['claude']['execution']
        self.assertEqual((p['score'], p['n'], p['families'], p['ready']), (3.0, 3, 2, True))
        new = e.identity('claude', {'claude': 'claude-new'})
        self.assertIsNone(e.profiles(rows, 'development', {'claude': new})['claude']['execution']['score'])
        self.assertFalse(e.profiles(rows, 'development', {'claude': ident('claude')}, 'hard')['claude']['execution']['ready'])

    def test_insufficient_evidence_preserves_legacy(self):
        legacy = {'gpt': {'n': 2, 'accuracy': 4}}
        self.assertEqual(e.adaptive_scores([vote(1, 'gemini', 'gpt')], task(),
                                           {'gpt': ident('gpt'), 'claude': ident('claude')}, legacy), legacy)

    def test_disagreement_not_penalty(self):
        rows = [vote(1, 'gpt', 'claude', score=1), vote(1, 'gemini', 'claude', score=5)]
        self.assertEqual(len(e.diagnostics(rows)['disagreements']), 1)
        p = e.profiles(rows, 'development', {'claude': ident('claude')})['claude']['execution']
        self.assertIsNone(p['score'])
        self.assertEqual(p['unresolved'], 1)
        rows.append(vote(1, 'api_b', 'claude', score=4))
        self.assertEqual(e.profiles(rows, 'development', {'claude': ident('claude')})['claude']['execution']['score'], 4)

    def test_objective_worker_and_upward_direction(self):
        with tempfile.TemporaryDirectory() as tmp:
            board = Board(Path(tmp))
            sub = {'id': 'S1', 'assignee': 'gemini'}
            e.collect_worker(board, task(), 'normal', sub,
                {'status': 'done', 'seconds': 3, 'tokens_in': 7, 'upward': {'score': 4, 'reason': 'clear'},
                 'evaluation_head': 'claude'}, MODELS, REG)
            rows = e.read(board.dir)
            self.assertEqual([r['kind'] for r in rows], ['objective', 'subjective'])
            self.assertEqual(rows[1]['direction'], 'upward')
            self.assertEqual(rows[1]['assessor']['member'], 'gemini')
            self.assertEqual(rows[1]['target']['member'], 'claude')
            self.assertEqual(rows[0]['tokens_in'], 7)

class PeerTests(unittest.TestCase):
    def context(self):
        p = {'difficulty': 'hard', 'subtasks': [
            {'id': 'S1', 'assignee': 'gemini', 'title': 'one', 'instruction': 'first'},
            {'id': 'S2', 'assignee': 'api_b', 'title': 'two', 'instruction': 'second'}]}
        outcome = ('done', {'final': 'integrated', 'scores': [{'worker': 'gemini', 'accuracy': 5,
                     'comment': 'reason'}]}, 'claude')
        results = {'S1': {'status': 'done', 'text': 'result-one'},
                   'S2': {'status': 'done', 'text': 'result-two'}}
        rounds = [{'round': 1, 'verifier': 'gpt', 'summary': 'found issue', 'issues': ['issue'],
                   'score': 9, 'quality': 8, 'pass': True}]
        return p, outcome, results, rounds

    def test_rotating_peer_selection_and_blind_evidence(self):
        p, out, res, rounds = self.context()
        members, targets = e.peer_context(task(), p, 'claude', out, res, rounds, MODELS, REG)
        self.assertEqual(set(members), {'gpt', 'claude', 'gemini', 'api_b'})
        who, selected = e.choose_reviewer([], members, targets, {'gemini': True, 'api_b': True}, 'T-1')
        self.assertEqual(who, 'gemini')
        self.assertTrue(all(t['identity']['member'] != who for t in selected))
        self.assertLessEqual(len(selected), 4)
        prompt = e.peer_prompt(task(), targets)
        self.assertNotIn('"accuracy": 5', prompt)
        self.assertNotIn('"quality": 8', prompt)
        self.assertNotIn('"score": 9', prompt)
        self.assertEqual(e.choose_reviewer([], members, targets, {'api_b': True}, 'T-1'), (None, []))

    def test_third_distinct_family_only_on_same_artifact_conflict(self):
        p, out, res, rounds = self.context()
        members, targets = e.peer_context(task(), p, 'claude', out, res, rounds, MODELS, REG)
        target = next(t for t in targets if t['identity']['member'] == 'api_b' and t['role'] == 'execution')
        rows = [vote(1, 'gpt', 'api_b', score=1, artifact=target['artifact']),
                vote(1, 'claude', 'api_b', score=5, artifact=target['artifact'])]
        who, selected = e.choose_dispute_reviewer(rows, members, targets,
                                                   {'gpt': True, 'claude': True, 'gemini': True}, 'T-1')
        self.assertEqual(who, 'gemini')
        self.assertEqual(selected, [target])
        self.assertEqual(e.choose_dispute_reviewer(rows, members, targets, {'gpt': True}, 'T-1'), (None, []))
        rows.append(vote(1, 'gemini', 'api_b', score=3, artifact=target['artifact']))
        self.assertEqual(e.choose_dispute_reviewer(rows, members, targets, {'gemini': True}, 'T-1'), (None, []))

    def test_strict_peer_response(self):
        targets = [{'x': 1}, {'x': 2}]
        self.assertIsNone(e.parse_peer('no json', targets))
        raw = '{"ratings":[{"id":"0","score":4,"reason":"evidence"},{"id":"00","score":5,"reason":"duplicate"},{"id":"1","score":true,"reason":"bad"},{"id":"9","score":4,"reason":"outside"}]}'
        self.assertEqual(e.parse_peer(raw, targets), [(targets[0], 4, 'evidence')])

    def test_runner_one_optional_call_and_no_retry_on_resume(self):
        p, out, res, rounds = self.context()
        with tempfile.TemporaryDirectory() as tmp:
            board = Board(Path(tmp))
            def answer(root, member, prompt, schema, timeout):
                self.assertEqual(member, 'gemini')
                self.assertIs(schema, e.PEER_SCHEMA)
                self.assertEqual(timeout, 90)
                return '{"ratings":[{"id":"0","score":4,"reason":"evidence"}]}'
            with mock.patch.object(runner, 'board', board), \
                 mock.patch.object(runner, 'enabled_members', return_value={'gemini': True}), \
                 mock.patch.object(orchestrator, 'MODELS', MODELS), \
                 mock.patch.object(orchestrator, 'GEMINI_VIA_API', False), \
                 mock.patch('agent_registry.catalog', return_value=REG), \
                 mock.patch.object(orchestrator, 'upper_ask', side_effect=answer) as ask:
                for _ in range(2):
                    runner.run_peer_evaluation(Path(tmp), task(), p, 'claude', out, res, rounds)
                ask.assert_called_once()
            rows = e.read(board.dir)
            self.assertEqual(len([r for r in rows if r['kind'] == 'subjective']), 1)
            self.assertEqual(len([r for r in rows if r['artifact'] == 'peer-attempt']), 1)
            self.assertTrue(any(r['artifact'] == 'peer-result' and r['status'] == 'done' for r in rows))

if __name__ == '__main__':
    unittest.main()
