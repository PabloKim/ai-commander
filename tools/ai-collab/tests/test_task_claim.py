"""Two-PC claim tests with local bare Git, no external services or model calls."""
import hashlib
from pathlib import Path
import subprocess
import tempfile
import unittest

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import task_claim


def git(root, *args, check=True):
    cp = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if check and cp.returncode:
        raise AssertionError(cp.stderr)
    return cp


class ClaimTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.remote = base / "remote.git"
        git(base, "init", "--bare", str(self.remote))
        seed = base / "seed"
        git(base, "init", "seed")
        (seed / "one.txt").write_text("immutable\n")
        git(seed, "add", ".")
        git(seed, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "initial")
        git(seed, "branch", "-M", "main")
        git(seed, "remote", "add", "origin", str(self.remote))
        git(seed, "push", "-u", "origin", "main")
        self.a = base / "PC-A"
        self.b = base / "PC-B"
        for pc in (self.a, self.b):
            git(base, "clone", "--branch", "main", str(self.remote), str(pc))
        self.main = git(self.a, "rev-parse", "HEAD").stdout.strip()
        self.digest = hashlib.sha256(b"approved revision 1").hexdigest()[:16]

    def test_only_one_pc_can_claim_revision(self):
        a = task_claim.acquire(self.a, "WEBTOON-EDITOR-DEV-001", self.digest, git)
        self.assertTrue(a.endswith(self.digest))
        with self.assertRaises(task_claim.ClaimExists):
            task_claim.acquire(self.b, "WEBTOON-EDITOR-DEV-001", self.digest, git)
        self.assertEqual(git(self.a, "rev-parse", "HEAD").stdout.strip(), self.main)
        self.assertEqual(git(self.b, "rev-parse", "HEAD").stdout.strip(), self.main)
        self.assertEqual(git(self.a, "status", "--porcelain").stdout.strip(), "")
        self.assertEqual(git(self.b, "status", "--porcelain").stdout.strip(), "")

    def test_crash_does_not_replay_claim(self):
        task_claim.acquire(self.a, "TEST-01", self.digest, git)
        with self.assertRaises(task_claim.ClaimExists):
            task_claim.acquire(self.b, "TEST-01", self.digest, git)

    def test_new_explicit_revision_is_independent(self):
        task_claim.acquire(self.a, "TEST-01", self.digest, git)
        changed = hashlib.sha256(b"approved revision 2").hexdigest()[:16]
        self.assertIn(changed, task_claim.acquire(self.b, "TEST-01", changed, git))

    def test_fail_closed_on_missing_origin(self):
        git(self.b, "remote", "remove", "origin")
        with self.assertRaises(task_claim.ClaimUnavailable):
            task_claim.acquire(self.b, "TEST-01", self.digest, git)

    def test_invalid_identity_rejected_before_git(self):
        for taskid in ("../evil", "test", "AB", "FOO/ABC", ""):
            with self.assertRaises(ValueError):
                task_claim.claim_ref(taskid, self.digest)

    def test_competing_push_race_does_not_claim_twice(self):
        saved = task_claim._remote_ref
        def stale(root, ref, runner):
            if root == self.b and not hasattr(stale, "called"):
                stale.called = True
                return None
            return saved(root, ref, runner)
        task_claim.acquire(self.a, "TEST-01", self.digest, git)
        try:
            task_claim._remote_ref = stale
            with self.assertRaises(task_claim.ClaimExists):
                task_claim.acquire(self.b, "TEST-01", self.digest, git)
        finally:
            task_claim._remote_ref = saved




class DurableStateTests(unittest.TestCase):
    setUp = ClaimTests.setUp
    def test_initial_begin_is_exclusive_and_does_not_touch_main(self):
        state = task_claim.begin(self.a, "TEST-01", self.digest, git)
        self.assertEqual((state["status"], state["attempt"]), ("running", 1))
        with self.assertRaises(task_claim.ClaimExists):
            task_claim.begin(self.b, "TEST-01", self.digest, git)
        self.assertEqual(git(self.a, "rev-parse", "HEAD").stdout.strip(), self.main)
        self.assertEqual(git(self.b, "status", "--porcelain").stdout.strip(), "")

    def test_checkpoint_from_a_recovered_on_b_after_explicit_retry(self):
        t = task_claim.begin(self.a, "TEST-01", self.digest, git)
        task_claim.checkpoint(self.a, "TEST-01", self.digest, t["owner"], "plan",
                              {"plan": {"subtasks": ["S1", "S2"]}}, git)
        task_claim.checkpoint(self.a, "TEST-01", self.digest, t["owner"], "workers",
                              {"S1": {"assignee": "claude", "result": {"status": "done", "text": "done"}}}, git)
        task_claim.finish(self.a, "TEST-01", self.digest, t["owner"], "cancelled", git)
        with self.assertRaises(task_claim.ClaimExists):
            task_claim.begin(self.b, "TEST-01", self.digest, git)
        resumed = task_claim.begin(self.b, "TEST-01", self.digest, git, explicit_retry=True)
        self.assertEqual(resumed["attempt"], 2)
        self.assertNotEqual(resumed["owner"], t["owner"])
        self.assertEqual(resumed["stages"]["workers"]["S1"]["result"]["text"], "done")
        self.assertEqual(resumed["stages"]["plan"]["plan"]["subtasks"], ["S1", "S2"])
        with self.assertRaises(task_claim.ClaimExists):
            task_claim.checkpoint(self.a, "TEST-01", self.digest, t["owner"], "workers", {"S2": {}}, git)

    def test_explicit_retry_refused_while_other_pc_running(self):
        task_claim.begin(self.a, "TEST-01", self.digest, git)
        with self.assertRaises(task_claim.ClaimExists):
            task_claim.begin(self.b, "TEST-01", self.digest, git, explicit_retry=True)

    def test_paused_task_auto_resume_keeps_checkpoint(self):
        t = task_claim.begin(self.a, "TEST-01", self.digest, git)
        task_claim.checkpoint(self.a, "TEST-01", self.digest, t["owner"], "plan", {"plan": {"mode": "split"}}, git)
        task_claim.finish(self.a, "TEST-01", self.digest, t["owner"], "paused", git)
        rejoined = task_claim.begin(self.b, "TEST-01", self.digest, git)
        self.assertEqual(rejoined["attempt"], 2)
        self.assertEqual(rejoined["stages"]["plan"]["plan"]["mode"], "split")

    def test_done_checkpoint_does_not_retry_even_explicitly(self):
        t = task_claim.begin(self.a, "TEST-01", self.digest, git)
        task_claim.finish(self.a, "TEST-01", self.digest, t["owner"], "done", git)
        with self.assertRaises(task_claim.ClaimExists):
            task_claim.begin(self.b, "TEST-01", self.digest, git, explicit_retry=True)

    def test_failed_checkpoint_requires_explicit_retry(self):
        t = task_claim.begin(self.a, "TEST-01", self.digest, git)
        task_claim.finish(self.a, "TEST-01", self.digest, t["owner"], "failed", git)
        with self.assertRaises(task_claim.ClaimExists):
            task_claim.begin(self.b, "TEST-01", self.digest, git)
        self.assertEqual(task_claim.begin(self.b, "TEST-01", self.digest, git, explicit_retry=True)["attempt"], 2)

    def test_durable_state_never_silently_truncates_large_output(self):
        t = task_claim.begin(self.a, "TEST-01", self.digest, git)
        with self.assertRaises(task_claim.ClaimUnavailable):
            task_claim.checkpoint(self.a, "TEST-01", self.digest, t["owner"], "workers",
                                  {"S1": {"result": {"text": "x" * task_claim.MAX_STATE_BYTES}}}, git)
        self.assertEqual(task_claim.state(self.b, "TEST-01", self.digest, git)["stages"], {})

    def test_competing_explicit_retries_only_one_wins(self):
        t = task_claim.begin(self.a, "TEST-01", self.digest, git)
        task_claim.finish(self.a, "TEST-01", self.digest, t["owner"], "cancelled", git)
        self.assertEqual(task_claim.begin(self.a, "TEST-01", self.digest, git, explicit_retry=True)["attempt"], 2)
        with self.assertRaises(task_claim.ClaimExists):
            task_claim.begin(self.b, "TEST-01", self.digest, git, explicit_retry=True)

    def test_changed_input_digest_blocks_stale_result_reuse(self):
        t = task_claim.begin(self.a, "TEST-01", self.digest, git, fingerprint="original-inputs")
        task_claim.finish(self.a, "TEST-01", self.digest, t["owner"], "paused", git)
        with self.assertRaises(task_claim.ClaimUnavailable):
            task_claim.begin(self.b, "TEST-01", self.digest, git, fingerprint="changed-inputs")
        resumed = task_claim.begin(self.b, "TEST-01", self.digest, git, fingerprint="original-inputs")
        self.assertEqual(resumed["attempt"], 2)

    def test_unreachable_remote_fails_closed_during_resume(self):
        t = task_claim.begin(self.a, "TEST-01", self.digest, git)
        task_claim.finish(self.a, "TEST-01", self.digest, t["owner"], "paused", git)
        git(self.b, "remote", "remove", "origin")
        with self.assertRaises(task_claim.ClaimUnavailable):
            task_claim.begin(self.b, "TEST-01", self.digest, git)


if __name__ == "__main__":
    unittest.main()
