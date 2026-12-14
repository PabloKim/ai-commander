"""⚙ 설정 rules: picked agent.md sections reach the head prompts; brief summary field (CEO 2026-11-18)."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import orchestrator  # noqa: E402
import rules  # noqa: E402

DOC = '# T\n\n## 0. 권위\n최우선 규칙\n\n## 1. 원칙\n\n### 1.1 시작\n시작 규칙\n\n### 1.2 보고\n한국어 보고\n\n## 2. 기타\n제외 내용\n'


class RulesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'agent.md').write_text(DOC, 'utf-8')
        self.state = self.root / 'state'
        self.state.mkdir()

    def test_default_picks_and_parent_includes_children(self):
        rules.save(self.state, {'sources': [{'path': 'agent.md', 'label': 'g', 'sections': ['0.', '1.2']}]}, self.root)
        text = rules.digest(self.state, self.root)
        self.assertIn('최우선 규칙', text)
        self.assertIn('한국어 보고', text)
        self.assertNotIn('시작 규칙', text)
        rules.save(self.state, {'sources': [{'path': 'agent.md', 'label': 'g', 'sections': ['1.']}]}, self.root)
        text = rules.digest(self.state, self.root)
        self.assertIn('시작 규칙', text)
        self.assertNotIn('제외 내용', text)
        rules.save(self.state, {'enabled': False, 'sources': []}, self.root)
        self.assertEqual(rules.digest(self.state, self.root), '')

    def test_paths_must_stay_in_repo(self):
        for bad in ('../x.md', '/etc/passwd', 'agent.txt', 'missing.md'):
            with self.assertRaises(ValueError):
                rules.save(self.state, {'sources': [{'path': bad, 'sections': []}]}, self.root)

    def test_real_agent_md_default_is_small_enough(self):
        with tempfile.TemporaryDirectory() as st:
            d = rules.describe(Path(st))
        self.assertTrue(d['sources'][0]['exists'])
        self.assertLess(d['chars'], rules.MAX_CHARS)

    def test_rules_and_brief_rule_in_head_prompts(self):
        task = {'id': 'T1', 'goal': 'g', 'priority': 2}
        plan = {'notes': 'n', 'subtasks': [{'id': 'S1', 'assignee': 'gemini', 'title': 't'}]}
        with mock.patch.object(orchestrator, 'RULES_TEXT', '규칙본문XYZ'):
            self.assertIn('규칙본문XYZ', orchestrator.plan_prompt(task, ['gemini'], ''))
            p = orchestrator.integrate_prompt(task, plan, {'S1': {'status': 'done', 'text': 'r'}})
        self.assertIn('규칙본문XYZ', p)
        self.assertIn('번호 요약', p)
        self.assertIn('brief', orchestrator.INTEGRATE_SCHEMA['required'])
        body = orchestrator.normalize_integration(
            {'verdict': 'approve', 'brief': ['1. 첫째', '둘째'], 'final': 'f', 'scores': []}, plan)
        self.assertEqual(body['brief'], ['첫째', '둘째'])


class RuleDocTests(unittest.TestCase):
    def setUp(self):
        import subprocess
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.remote = base / 'r.git'
        subprocess.run(['git', 'init', '-q', '--bare', str(self.remote)], check=True)
        self.root = base / 'p'
        self.root.mkdir()
        g = lambda *a: subprocess.run(['git', '-C', str(self.root), *a], check=True, capture_output=True, text=True).stdout
        self.g = g
        g('init', '-q', '-b', 'main'); g('config', 'user.email', 't@x.invalid'); g('config', 'user.name', 'T')
        (self.root / 'agent.md').write_text(DOC, 'utf-8')
        (self.root / 'projects' / 'p1').mkdir(parents=True)
        (self.root / 'projects' / 'p1' / 'INSTRUCTIONS.md').write_text('# x\n', 'utf-8')
        (self.root / 'projects' / 'p1' / 'RULES.md').write_text('# r\n', 'utf-8')
        g('add', '.'); g('commit', '-q', '-m', 'init'); g('remote', 'add', 'origin', str(self.remote))
        g('push', '-q', 'origin', 'HEAD:main'); g('branch', '-q', '-u', 'origin/main')
        self.state = base / 'state'
        self.state.mkdir()
        (self.state / 'status.json').write_text('{"task": null}', 'utf-8')

    def test_catalog_groups_by_origin(self):
        cat = rules.catalog(self.state, self.root)
        self.assertEqual([(c['origin'], c['path']) for c in cat],      # INSTRUCTIONS.md is a log, not a rule
                         [('전역 지침 (헌법)', 'agent.md'), ('프로젝트 · p1 (법률)', 'projects/p1/RULES.md')])

    def test_edit_commits_and_guards(self):
        doc = rules.read_doc(self.state, 'agent.md', self.root)
        out = rules.write_doc(self.state, 'agent.md', doc['text'] + '\n추가 규칙\n', doc['hash'], self.root)
        self.assertIn('추가 규칙', out['text'])
        log = __import__('subprocess').run(['git', '-C', str(self.remote), 'log', '-1', '--format=%s', 'main'],
                                           capture_output=True, text=True).stdout
        self.assertIn('rules: agent.md', log)
        with self.assertRaises(ValueError):          # stale: opened before the change above
            rules.write_doc(self.state, 'agent.md', 'x', doc['hash'], self.root)
        (self.state / 'status.json').write_text('{"task": {"id": "T1"}}', 'utf-8')
        with self.assertRaises(ValueError):          # a running task would be stopped by a new main commit
            rules.write_doc(self.state, 'agent.md', 'x', out['hash'], self.root)


class ReloadTests(unittest.TestCase):
    def test_fresh_dashboard_copy_refreshes_rules_module(self):
        import importlib.util
        saved = rules.catalog
        try:
            del rules.catalog                      # what an old in-memory module looked like
            spec = importlib.util.spec_from_file_location('dashboard_live_99', Path(__file__).resolve().parents[1] / 'dashboard.py')
            spec.loader.exec_module(importlib.util.module_from_spec(spec))
            self.assertTrue(hasattr(rules, 'catalog'))
        finally:
            if not hasattr(rules, 'catalog'):
                rules.catalog = saved


if __name__ == '__main__':
    unittest.main()
