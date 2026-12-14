"""Fail-closed, cross-PC claim for an approved AI-Mem task revision.

Run state uses a dedicated Git notes ref (not a branch, and never main).
One PC owns the running state at a time; checkpoints are fast-forward-only.
Failed/cancelled tasks can resume only via the existing explicit Retry action.
Crashes without a terminal record stay locked until manually recovered.
"""
from __future__ import annotations

import os
import re
import subprocess
import uuid
from pathlib import Path

CLAIM_RE = re.compile(r"^[A-Z][A-Z0-9_-]{2,48}$")
DIGEST_RE = re.compile(r"^[0-9a-f]{16}$")
NAMESPACE = "refs/notes/ai-commander-claims"


class ClaimUnavailable(RuntimeError):
    """GitHub could not safely confirm exclusive ownership: do not run."""


class ClaimExists(RuntimeError):
    """This exact task revision has already been attempted by a Runner."""


def claim_ref(task_id: str, task_digest: str) -> str:
    if not CLAIM_RE.fullmatch(task_id) or not DIGEST_RE.fullmatch(task_digest):
        raise ValueError("Invalid task claim identity")
    return f"{NAMESPACE}/{task_id}-{task_digest}"


def _remote_ref(root: Path, ref: str, git_run) -> str | None:
    cp = git_run(root, "ls-remote", "origin", ref, check=False)
    if cp.returncode:
        raise ClaimUnavailable("Cannot check remote task claim (network/authentication)")
    rows = [line.split() for line in cp.stdout.splitlines() if line.strip()]
    if not rows:
        return None
    if len(rows) != 1 or len(rows[0]) != 2 or rows[0][1] != ref:
        raise ClaimUnavailable("Unexpected remote claim response")
    return rows[0][0]


def acquire(root: Path, task_id: str, task_digest: str, git_run) -> str:
    """Atomically claim this task on origin without modifying main.

    A unique sibling commit prevents another PC's ordinary push from becoming
    a no-op even when both start from the same main commit. Never force-push.
    The ref remains after failure or cancellation to prevent automatic replay.
    """
    ref = claim_ref(task_id, task_digest)
    if _remote_ref(root, ref, git_run):
        raise ClaimExists(f"Task {task_id} already claimed; no automatic replay")
    parent = git_run(root, "rev-parse", "HEAD").stdout.strip()
    tree = git_run(root, "rev-parse", "HEAD^{tree}").stdout.strip()
    nonce = uuid.uuid4().hex
    # -c applies only to this call; neither user identity nor working tree changes.
    commit = git_run(
        root, "-c", "user.name=AI-Commander", "-c",
        "user.email=ai-commander@users.noreply.github.com", "commit-tree",
        tree, "-p", parent, "-m", f"Runner claim: {task_id} [{nonce}]"
    ).stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ClaimUnavailable("Git did not create a valid claim commit")
    cp = git_run(root, "push", "--porcelain", "origin", f"{commit}:{ref}", check=False)
    owned = _remote_ref(root, ref, git_run)
    if owned == commit and cp.returncode == 0:
        return ref
    if owned:
        raise ClaimExists(f"Task {task_id} claimed by another Runner; skipping")
    raise ClaimUnavailable("Remote task claim push/verification failed: no model calls started")


# Durable state is attached to the SAME remote claim ref, never to main.
# State changes are fast-forward-only, which provides an atomic CAS on GitHub.
# No automatic expiry/takeover: a disconnected but still-running PC must never
# be allowed to race a second PC.
import copy
import json
import threading
from datetime import datetime, timezone

STATE_TAG = "AI_COMMANDER_RUN_STATE_V1"
MAX_STATE_BYTES = 240_000
REMOTE_STATE_LOCK = threading.RLock()


def _state_from_remote(root: Path, ref: str, git_run):
    oid = _remote_ref(root, ref, git_run)
    if oid is None:
        return None, None
    fetch = git_run(root, "fetch", "--quiet", "origin", ref, check=False)
    if fetch.returncode:
        raise ClaimUnavailable("Cannot fetch existing task checkpoint")
    cp = git_run(root, "show", "-s", "--format=%B", oid, check=False)
    if cp.returncode:
        raise ClaimUnavailable("Cannot inspect task checkpoint commit")
    marker = STATE_TAG + "\n"
    body = cp.stdout
    if not body.startswith(marker):
        raise ClaimUnavailable("Remote claim predates checkpoint support; manual recovery required")
    try:
        obj = json.loads(body[len(marker):])
    except (ValueError, TypeError) as exc:
        raise ClaimUnavailable("Remote task checkpoint JSON invalid") from exc
    if not isinstance(obj, dict) or obj.get("version") != 1:
        raise ClaimUnavailable("Unsupported remote task checkpoint")
    return oid, obj


def _write_state(root: Path, ref: str, old_oid: str | None, obj: dict, git_run) -> str:
    payload = (STATE_TAG + "\n" + json.dumps(obj, ensure_ascii=False,
               sort_keys=True, separators=(",", ":"), default=str))
    if len(payload.encode("utf-8")) > MAX_STATE_BYTES:
        raise ClaimUnavailable("Task checkpoint exceeds safe size; no silent truncation")
    parent = old_oid or git_run(root, "rev-parse", "HEAD").stdout.strip()
    # Using the checkout's current tree does not modify any tracked file.
    tree = git_run(root, "rev-parse", "HEAD^{tree}").stdout.strip()
    # Feed checkpoint through stdin. On Windows the CreateProcess argument
    # length limit (~32k chars) makes `git commit-tree -m <payload>` unsafe.
    cp = subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=AI-Commander",
         "-c", "user.email=ai-commander@users.noreply.github.com",
         "commit-tree", tree, "-p", parent, "-F", "-"],
        input=payload, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=120,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    if cp.returncode or not re.fullmatch(r"[0-9a-f]{40}", cp.stdout.strip()):
        raise ClaimUnavailable("Cannot create task checkpoint commit")
    new_oid = cp.stdout.strip()
    pushed = git_run(root, "push", "--porcelain", "origin", f"{new_oid}:{ref}", check=False)
    observed = _remote_ref(root, ref, git_run)
    if pushed.returncode == 0 and observed == new_oid:
        return new_oid
    if observed and observed != new_oid:
        raise ClaimExists("Another Runner changed the task checkpoint; stopping")
    raise ClaimUnavailable("Task checkpoint push not acknowledged; stopping")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def begin(root: Path, task_id: str, task_digest: str, git_run, *, explicit_retry: bool = False,
          fingerprint: str | None = None):
    """Start once or safely resume: paused automatically; failed/cancelled by user.

    Running checkpoints are NEVER reclaimed. A crash with an unclosed claim
    requires manual recovery after confirming all prior PCs are stopped.
    """
    ref = claim_ref(task_id, task_digest)
    with REMOTE_STATE_LOCK:
        previous, obj = _state_from_remote(root, ref, git_run)
        if obj is None:
            if explicit_retry:
                raise ClaimUnavailable("No durable checkpoint for explicit retry")
            obj = {"version": 1, "id": task_id, "digest": task_digest,
                   "attempt": 1, "status": "running", "owner": uuid.uuid4().hex,
                   "fingerprint": fingerprint,
                   "stages": {}, "updated_at": _now()}
        else:
            if obj.get("id") != task_id or obj.get("digest") != task_digest:
                raise ClaimUnavailable("Checkpoint task identity mismatch")
            if fingerprint is not None and obj.get("fingerprint") != fingerprint:
                raise ClaimUnavailable("Approved input source changed; new task approval required")
            if not explicit_retry and obj.get("status") != "paused":
                raise ClaimExists(f"Task {task_id} already claimed")
            if obj.get("status") not in (("paused", "failed", "cancelled") if explicit_retry else ("paused",)):
                raise ClaimExists("Retry denied: previous task is not safely resumable")
            obj = copy.deepcopy(obj)
            obj.update(status="running", owner=uuid.uuid4().hex,
                       attempt=int(obj.get("attempt", 0)) + 1, updated_at=_now())
            obj.pop("reason", None)
        _write_state(root, ref, previous, obj, git_run)
        return copy.deepcopy(obj)


def state(root: Path, task_id: str, task_digest: str, git_run):
    with REMOTE_STATE_LOCK:
        _, value = _state_from_remote(root, claim_ref(task_id, task_digest), git_run)
        return copy.deepcopy(value)


def _change(root, task_id, task_digest, owner, git_run, transform):
    ref = claim_ref(task_id, task_digest)
    with REMOTE_STATE_LOCK:
        previous, obj = _state_from_remote(root, ref, git_run)
        if obj is None or obj.get("owner") != owner or obj.get("status") != "running":
            raise ClaimExists("Task ownership lost or no longer running")
        obj = copy.deepcopy(obj)
        transform(obj)
        obj["updated_at"] = _now()
        _write_state(root, ref, previous, obj, git_run)
        return copy.deepcopy(obj)


def checkpoint(root: Path, task_id: str, task_digest: str, owner: str,
               stage: str, value, git_run):
    if not re.fullmatch(r"(plan|workers|integrate|verification|report)", stage):
        raise ValueError("Unknown checkpoint stage")
    def apply(obj):
        if stage == "workers":
            if not isinstance(value, dict):
                raise ValueError("Worker checkpoint requires mapping")
            obj["stages"].setdefault("workers", {}).update(value)
        else:
            obj["stages"][stage] = value
    return _change(root, task_id, task_digest, owner, git_run, apply)


def finish(root: Path, task_id: str, task_digest: str, owner: str,
           outcome: str, git_run, reason: str = ""):
    if outcome not in ("done", "cancelled", "failed", "paused"):
        raise ValueError("Invalid terminal outcome")
    def apply(obj):
        obj["status"] = outcome
        obj["reason"] = reason[:300]
    return _change(root, task_id, task_digest, owner, git_run, apply)
