"""Automatic apply step: scope, secrets, tests, discard on failure."""
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import apply  # noqa: E402
import collab  # noqa: E402
import inbox  # noqa: E402


def repo(tmp):
    root = Path(tmp)
    subprocess.run(['git', 'init', '-q', str(root)], check=True)
    (root / 'tools/ai-collab').mkdir(parents=True)
    (root / 'tools/ai-collab/a.py').write_text('x = 1\n', 'utf-8')
    subprocess.run(['git', '-C', str(root), 'add', '-A'], check=True)
    subprocess.run(['git', '-C', str(root), '-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-qm', 'i'], check=True)
    return root


TASK = {'id': 'CHAT-1', 'goal': 'g', 'allowed_files': ['tools/ai-collab/reports/CHAT-1.md'], 'checks': [],
        'apply': True}


class ScopeTests(unittest.TestCase):
    def test_path_rules(self):
        for ok in ('tools/ai-collab/runner.py', 'projects/conductor-pilot-01/x.md', 'tools/ai-collab/tests/t.py'):
            self.assertTrue(apply.path_allowed(ok), ok)
        for bad in ('agent.md', 'tools/ai-collab/tasks/X.json', 'tools/ai-collab/reports/X.md',
                    'secrets.local.env', 'tools/ai-collab/secret_store.py', '../x', 'src/app.ts'):
            self.assertFalse(apply.path_allowed(bad), bad)

    def test_publish_task_adds_files_and_python_check(self):
        t = apply.publish_task(TASK, ['tools/ai-collab/a.py'])
        self.assertIn('tools/ai-collab/a.py', t['allowed_files'])
        self.assertIn('python-unit', t['checks'])
        self.assertEqual(TASK['checks'], [])          # original untouched


class ApplyFlowTests(unittest.TestCase):
    def run_apply(self, edit, tests=(True,)):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = repo(tmp.name)
        results = list(tests)
        calls = []

        def impl(work, member, prompt, model, effort):
            calls.append(prompt)
            edit(work)
            return '요약'

        def tester(work):
            return (results.pop(0) if results else False), 'FAIL: x'
        out = apply.apply_final(root, TASK, 'claude', '최종', implementer=impl, tester=tester)
        return out, root, calls

    def test_applied_when_in_scope_and_tests_pass(self):
        out, root, _ = self.run_apply(lambda w: (w / 'tools/ai-collab/a.py').write_text('x = 2\n', 'utf-8'))
        self.assertEqual(out['status'], 'applied')
        self.assertEqual(out['files'], ['tools/ai-collab/a.py'])
        self.assertEqual((out['check_runs'], out['checks_passed'], out['reworks']), (1, 1, 0))

    def test_out_of_scope_discarded(self):
        out, root, _ = self.run_apply(lambda w: (w / 'agent.md').write_text('hack', 'utf-8'))
        self.assertEqual(out['status'], 'discarded')
        self.assertFalse((root / 'agent.md').exists())

    def test_secret_discarded(self):
        out, root, _ = self.run_apply(lambda w: (w / 'tools/ai-collab/a.py').write_text(
            'api_key = "abcdefghijklmnop"\n', 'utf-8'))
        self.assertEqual(out['status'], 'discarded')
        self.assertEqual((root / 'tools/ai-collab/a.py').read_text('utf-8'), 'x = 1\n')

    def test_test_failure_retries_once_then_discards(self):
        out, root, calls = self.run_apply(lambda w: (w / 'tools/ai-collab/a.py').write_text('x = 3\n', 'utf-8'),
                                          tests=(False, False))
        self.assertEqual(out['status'], 'discarded')
        self.assertEqual(len(calls), 2)
        self.assertIn('FAIL: x', calls[1])
        self.assertEqual((root / 'tools/ai-collab/a.py').read_text('utf-8'), 'x = 1\n')

    def test_no_change(self):
        out, _, _ = self.run_apply(lambda w: None)
        self.assertEqual(out['status'], 'none')


class TaskFieldTests(unittest.TestCase):
    def test_chat_task_carries_apply(self):
        t = inbox.task_for({'id': '20261117-1-ab', 'text': 't', 'head': 'gpt', 'files': [], 'apply': True})
        self.assertTrue(t['apply'])
        self.assertFalse(inbox.task_for({'id': '20261117-1-ab', 'text': 't', 'head': 'gpt', 'files': []})['apply'])

    def test_sensitive_task_cannot_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / collab.TASK_DIR).mkdir(parents=True)
            t = inbox.task_for({'id': '20261117-1-ab', 'text': 't', 'head': 'gpt', 'files': [], 'apply': True})
            t['sensitive'] = True
            (root / collab.TASK_DIR / f'{t["id"]}.json').write_text(json.dumps(t), 'utf-8')
            with self.assertRaisesRegex(collab.Blocked, 'apply'):
                collab.load_task(root, t['id'])


if __name__ == '__main__':
    unittest.main()
