"""2026-11-30: finished AI work survives unrelated commits that land on main meanwhile."""
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1] / 'runner.py'
sys.path.insert(0, str(SOURCE.parent))
spec = importlib.util.spec_from_file_location('runner_catch_up', SOURCE)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
collab = runner.collab


def git(root, *args):
    cp = subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True)
    if cp.returncode:
        raise RuntimeError(cp.stderr)
    return cp.stdout.strip()


class Repo:
    """A bare 'GitHub' remote, the Runner's isolated checkout and another AI's clone."""

    def __init__(self, base: Path):
        self.remote = base / 'remote.git'
        subprocess.run(['git', 'init', '--bare', '-b', 'main', str(self.remote)],
                       check=True, capture_output=True)
        seed = base / 'seed'
        seed.mkdir()
        self._init(seed)
        (seed / 'agent.md').write_text('rules\n', 'utf-8')
        (seed / 'notes.md').write_text('a\n', 'utf-8')
        task = seed / collab.TASK_DIR / 'T-01.json'
        task.parent.mkdir(parents=True)
        task.write_text('{}', 'utf-8')
        git(seed, 'add', '-A')
        git(seed, 'commit', '-qm', 'init')
        git(seed, 'push', '-q', 'origin', 'HEAD:refs/heads/main')
        self.work = base / 'work'
        subprocess.run(['git', 'clone', '-q', str(self.remote), str(self.work)], check=True)
        self._ident(self.work)
        self.other = base / 'other'
        subprocess.run(['git', 'clone', '-q', str(self.remote), str(self.other)], check=True)
        self._ident(self.other)
        self.parent = git(self.work, 'rev-parse', 'HEAD')

    def _init(self, path):
        git(path, 'init', '-q', '-b', 'main')
        self._ident(path)
        git(path, 'remote', 'add', 'origin', str(self.remote))

    @staticmethod
    def _ident(path):
        git(path, 'config', 'user.email', 't@example.invalid')
        git(path, 'config', 'user.name', 'T')

    def other_commit(self, rel, text):
        target = self.other / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, 'utf-8')
        git(self.other, 'add', '--', rel)
        git(self.other, 'commit', '-qm', f'other {rel}')
        git(self.other, 'push', '-q', 'origin', 'HEAD:refs/heads/main')
        return git(self.other, 'rev-parse', 'HEAD')


class CatchUpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Repo(Path(self.tmp.name))
        self.task = {'id': 'T-01', 'inputs': ['projects/input.md']}
        live = lambda root: git(root, 'ls-remote', 'origin', 'refs/heads/main').split()[0]
        self.patches = [mock.patch.object(runner, 'remote_head', side_effect=live),
                        mock.patch.object(runner, 'board', runner.status_board.NullBoard())]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_unchanged_main_is_a_no_op(self):
        self.assertEqual(runner.catch_up(self.repo.work, self.task, self.repo.parent), self.repo.parent)

    def test_unrelated_commit_is_absorbed(self):
        new = self.repo.other_commit('tools/ai-collab/reports/OTHER.md', 'other report\n')
        self.assertEqual(runner.catch_up(self.repo.work, self.task, self.repo.parent), new)
        self.assertEqual(git(self.repo.work, 'rev-parse', 'HEAD'), new)

    def test_change_to_approved_input_stops(self):
        self.repo.other_commit('projects/input.md', 'changed\n')
        with self.assertRaisesRegex(collab.Blocked, 'approved inputs: projects/input.md'):
            runner.catch_up(self.repo.work, self.task, self.repo.parent)
        self.assertEqual(git(self.repo.work, 'rev-parse', 'HEAD'), self.repo.parent)

    def test_change_to_global_rules_stops(self):
        self.repo.other_commit('agent.md', 'new constitution\n')
        with self.assertRaises(collab.Blocked):
            runner.catch_up(self.repo.work, self.task, self.repo.parent)

    def test_same_report_on_main_stops(self):
        self.repo.other_commit(runner.expected_report(self.task), 'someone else\n')
        with self.assertRaises(collab.Blocked):
            runner.catch_up(self.repo.work, self.task, self.repo.parent)

    def test_applied_file_conflict_keeps_local_edit(self):
        (self.repo.work / 'notes.md').write_text('applied by head\n', 'utf-8')
        self.repo.other_commit('notes.md', 'edited on main\n')
        with self.assertRaisesRegex(collab.Blocked, 'touched applied files'):
            runner.catch_up(self.repo.work, self.task, self.repo.parent)
        self.assertEqual((self.repo.work / 'notes.md').read_text('utf-8'), 'applied by head\n')

    def test_still_marked_transient_for_retry(self):
        self.assertTrue(runner.is_transient('GitHub main advanced during review and changed approved inputs: x'))


class PushReplayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Repo(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def _commit_report(self):
        rel = 'tools/ai-collab/reports/T-01.md'
        path = self.repo.work / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('report\n', 'utf-8')
        git(self.repo.work, 'add', '--', rel)
        git(self.repo.work, 'commit', '-qm', 'handoff')
        return rel

    def test_replays_on_unrelated_new_main(self):
        rel = self._commit_report()
        other = self.repo.other_commit('notes.md', 'b\n')
        collab.push_with_rebase(self.repo.work, {rel})
        remote = git(self.repo.work, 'ls-remote', 'origin', 'refs/heads/main').split()[0]
        self.assertEqual(remote, git(self.repo.work, 'rev-parse', 'HEAD'))
        self.assertEqual(git(self.repo.work, 'rev-parse', 'HEAD~1'), other)
        self.assertEqual(git(self.repo.work, 'rev-list', '--merges', '--count', 'HEAD'), '0')

    def test_overlap_refuses(self):
        rel = self._commit_report()
        self.repo.other_commit(rel, 'theirs\n')
        with self.assertRaisesRegex(collab.Blocked, 'same files'):
            collab.push_with_rebase(self.repo.work, {rel})


if __name__ == '__main__':
    unittest.main()
