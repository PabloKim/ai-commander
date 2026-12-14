#!/usr/bin/env python3
"""Single-PC GitHub task watcher for approved, read-only Claude/Gemini reviews.

No model APIs, no credential files, no automatic task approval. The runner
uses the existing collab.py guardrails, Git configuration and CLI subscriptions.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import socket
import threading
import sys
import tempfile
import time

import collab
import inbox
import apply as applier
import control
import deliver
import orchestrator
import evaluation
import rules
import share
import pipeline
import projects
import workspace
import quota
import status as status_board
import task_claim


class TaskAlreadyClaimed(collab.Blocked):
    """An existing remote claim makes a repeat run a benign skip, not a failure."""


board = status_board.NullBoard()  # replaced by a real StatusBoard in main()

REPORT_LIMIT = 30000
ROLES_REPORT_LIMIT = 60000   # plan + up to 4 sub-task results + integration
QUOTA_WAIT_SECONDS = 1800      # usage-limit: wait, never mark the task failed
MAX_BACKOFF_SECONDS = 1800     # repeated cycle errors: back off up to 30 min
QUOTA_MARKERS = orchestrator.QUOTA_MARKS
MAX_QUOTA_WAITS = 3          # same task hitting the quota wait this often -> failed with the reason
QUOTA_WAITS: dict[str, int] = {}
SECRET_PATTERNS = (
    re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----'),
    re.compile(r'\bgh(?:p|o|u|s|r)_[A-Za-z0-9]{20,}\b'),
    re.compile(r'\bgithub_pat_[A-Za-z0-9_]{20,}\b'),
    re.compile(r'\b(?:sk|rk)-[A-Za-z0-9_-]{24,}\b'),
    re.compile(r'(?i)\b(?:api[_-]?key|secret|password|access[_-]?token)\s*[:=]\s*["\x27]?[^\s,"\x27]{8,}'),
)


def is_python_cache(path: str) -> bool:
    parts = PurePosixPath(path).parts
    return '__pycache__' in parts and path.endswith(('.pyc', '.pyo'))


def expected_report(task: dict) -> str:
    return f'tools/ai-collab/reports/{task["id"]}.md'


def task_is_safe_for_runner(task: dict) -> bool:
    """The initial runner may only create a single review report, never source code."""
    return (task['agent'] in ('claude', 'gemini')
            and task['allowed_files'] == [expected_report(task)])


def remote_head(root: Path) -> str:
    output = collab.git(root, 'ls-remote', 'origin', f'refs/heads/{collab.BRANCH}').stdout.strip()
    tokens = output.split()
    if len(tokens) != 2 or tokens[1] != f'refs/heads/{collab.BRANCH}':
        raise collab.Blocked('Cannot verify GitHub main HEAD')
    return tokens[0]


def blocking_changes(porcelain: str) -> str:
    """Tracked changes that must stop the Runner. Windows shortcuts (*.lnk) are ignored:
    each PC edits or deletes its own launchers and they are never Runner inputs
    (CEO 2026-11-30 18:40, after 'AI Start.lnk' and 'AI커맨더.lnk' stopped two PCs).
    Merge conflicts still block."""
    keep = []
    for line in porcelain.splitlines():
        if not line.strip():
            continue
        code, rest = line[:2], line[3:]
        paths = [p.strip().strip('"') for p in rest.split(' -> ')]
        if 'U' not in code and code != 'AA' and code != 'DD' and paths and all(
                p.lower().endswith('.lnk') for p in paths):
            continue
        keep.append(line)
    return '\n'.join(keep)


def sync_root(root: Path) -> str:
    """Fast-forward only; preserve all unrelated user files and branches."""
    collab.check_remote(root)
    # Untracked user files are not runner inputs. Git itself rejects an
    # incoming tracked file that would overwrite an untracked local file.
    # Tracked edits, conflicts and staged changes remain blocking (except *.lnk shortcuts).
    tracked = blocking_changes(collab.git(root, 'status', '--porcelain=v1',
                                          '--untracked-files=no').stdout)
    if tracked:
        raise collab.Blocked('Runner requires clean tracked files: ' + tracked[:500])
    collab.git(root, 'fetch', '--quiet', 'origin', collab.BRANCH)
    ancestor = collab.git(root, 'merge-base', '--is-ancestor', 'HEAD',
                          f'refs/remotes/origin/{collab.BRANCH}', check=False)
    if ancestor.returncode:
        raise collab.Blocked('Local main is diverged; refusing automatic merge')
    collab.git(root, 'merge', '--ff-only', f'refs/remotes/origin/{collab.BRANCH}')
    after = blocking_changes(collab.git(root, 'status', '--porcelain=v1',
                                        '--untracked-files=no').stdout)
    if after:
        raise collab.Blocked('Tracked changes after synchronization: ' + after[:500])
    head = collab.git(root, 'rev-parse', 'HEAD').stdout.strip()
    if head != remote_head(root):
        raise collab.Blocked('Remote main advanced during synchronization; retry later')
    return head


def guarded_paths(task: dict) -> set[str]:
    """Files whose change on main must invalidate in-flight AI work (same set as the
    checkpoint fingerprint, plus this task's report)."""
    paths = set(task.get('inputs') or [])
    paths.update({f"{collab.TASK_DIR.as_posix()}/{task['id']}.json", 'agent.md',
                  'tools/ai-collab/RULES.md', expected_report(task)})
    return {p.strip('/') for p in paths if p}


def catch_up(work: Path, task: dict, parent_head: str) -> str:
    """Absorb unrelated commits that reached GitHub main while the AIs were working.

    Before 2026-11-30 any new main commit (another task's report, a code fix pushed
    by a different AI) threw away finished AI work with 'main advanced during review'
    and retried later — the most frequent Runner failure. Now the isolated checkout is
    fast-forwarded when the new commits do not touch this task's approved inputs or
    report. Rule 9 still holds: no branch, no merge commit, no force push.
    """
    if remote_head(work) == parent_head:
        return parent_head
    collab.git(work, 'fetch', '--quiet', 'origin', collab.BRANCH)
    remote = collab.git(work, 'rev-parse', f'refs/remotes/origin/{collab.BRANCH}').stdout.strip()
    if remote == parent_head:
        return parent_head
    if collab.git(work, 'merge-base', '--is-ancestor', parent_head, remote, check=False).returncode:
        raise collab.Blocked('GitHub main advanced during review (history rewritten); stop before writing')
    changed = set(filter(None, collab.git(work, 'diff', '--name-only', '-z', parent_head,
                                          remote).stdout.split('\x00')))
    guard = guarded_paths(task)
    hit = sorted(p for p in changed if any(p == g or p.startswith(g + '/') for g in guard))
    if hit:
        raise collab.Blocked('GitHub main advanced during review and changed approved inputs: '
                             + ', '.join(hit[:5]))
    merged = collab.git(work, 'merge', '--ff-only', '--quiet', remote, check=False)
    if merged.returncode:
        # Git refuses rather than overwrite locally applied edits: nothing is lost.
        raise collab.Blocked('GitHub main advanced during review and touched applied files; '
                             'stop before writing: ' + collab.mask_secrets(merged.stderr.strip())[-200:])
    print(f'CATCH-UP {task["id"]}: main {parent_head[:8]} -> {remote[:8]} '
          f'({len(changed)} unrelated file(s))', flush=True)
    board.event('catch_up', f'작업 중 main 변경 {len(changed)}개 파일 → 관련 없음, 이어서 게시',
                task=task['id'])
    return remote


def settle_root(root: Path, attempts: int = 3, sleep=time.sleep) -> None:
    """After a successful push, bring the user's checkout forward. A further race here is
    harmless (the report is already on GitHub) and must not fail the finished task."""
    for attempt in range(attempts):
        try:
            sync_root(root)
            return
        except collab.Blocked as exc:
            if 'advanced' not in str(exc) or attempt == attempts - 1:
                if 'advanced' in str(exc):
                    print('[WARN] published; local sync deferred to next cycle:', exc,
                          file=sys.stderr, flush=True)
                    return
                raise
            sleep(2)


def usage_rows(folder: Path, limit: int = 300) -> list[dict]:
    rows = []
    try:
        for line in (folder / 'usage.jsonl').read_text('utf-8').splitlines()[-limit:]:
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    except OSError:
        pass
    return rows


def install_usage_hooks(target) -> None:
    """Usage bars per AI (CEO 2026-11-30): at task start and end, after every AI call, and
    whenever Claude reports its windows in its own stream. Free reads only; never a prompt."""
    folder = target.dir

    def snapshot():
        return quota.compact(quota.refresh(folder, control.quota_blocks(folder), usage_rows(folder)))

    def after_call(member):
        threading.Thread(target=quota.update_member, daemon=True,
                         args=(folder, member, control.quota_blocks(folder), usage_rows(folder))).start()

    target.quota_snapshot = snapshot
    orchestrator.AFTER_CALL_HOOK = after_call
    collab.RATE_HOOK = lambda member, info: quota.record(folder, member, quota.from_claude_event(info))


def ready_tasks(root: Path, gemini_only: bool = False) -> list[dict]:
    tasks = []
    for task_file in sorted((root / collab.TASK_DIR).glob('*.json')):
        # Only task files tracked in the synchronized GitHub revision are trusted.
        rel = task_file.relative_to(root).as_posix()
        if collab.git(root, 'ls-files', '--error-unmatch', '--', rel,
                      check=False).returncode:
            continue
        try:
            task = collab.load_task(root, task_file.stem)
        except (collab.Blocked, ValueError) as exc:
            # One malformed task file must not stop every other task.
            print(f'SKIP {task_file.stem}: invalid task file ({collab.mask_secrets(str(exc))[:200]})',
                  flush=True)
            continue
        if task['status'] != 'approved':
            continue
        if not task_is_safe_for_runner(task):
            print(f'SKIP {task["id"]}: runner supports report-only Claude/Gemini tasks')
            continue
        if gemini_only and task['agent'] != 'gemini':
            continue  # Retain other AI assignments for the original two-AI mode.
        if (root / expected_report(task)).exists():
            continue  # No rerun or overwrite, including an interrupted local report.
        tasks.append(task)
    # Higher priority first (1 = highest); file order breaks ties.
    return sorted(tasks, key=lambda t: t.get('priority', 3))


def compose_report(task: dict, head: str, reviewer: str,
                   primary: str, review: str) -> str:
    report = (f'# AI-Mem 협업 결과 — {task["id"]}\n\n'
              f'- 작업 ID: {task["id"]}\n'
              f'- 승인 상태: {task["status"]}\n'
              f'- 담당 멤버: {task["agent"]}\n'
              f'- 독립 검토: {reviewer}\n'
              f'- 실행 기준 SHA: {head}\n'
              f'- 기록 시각(UTC): {datetime.now(timezone.utc).isoformat(timespec="seconds")}\n\n'
              f'## 1차 분석 — {task["agent"]}\n\n{primary.strip()}\n\n'
              f'## 독립 교차 검토 — {reviewer}\n\n{review.strip()}\n\n'
              '## 검증 및 미완료\n\n'
              '- 실제 수행: 두 CLI의 읽기 전용 계획 모드 실행 및 Git 작업 트리 검사\n'
              '- 후속 자동 검사: publish 단계에서 지정된 checks만 수행\n'
              '- 미검증: 제안한 개선안의 실서비스 실행·배포 및 GPT 최종 판단\n')
    if len(report) > REPORT_LIMIT:
        raise collab.Blocked('Collaboration result exceeds safe report size')
    if any(p.search(report) for p in SECRET_PATTERNS):
        raise collab.Blocked('Report may contain credentials; refusing to save or publish')
    return report


def compose_gemini_report(task: dict, head: str, analysis: str) -> str:
    """Single-review report: never imply Claude or a second AI was invoked."""
    report = (f'# AI-Mem Gemini 단독 검토 — {task["id"]}\n\n'
              f'- 작업 ID: {task["id"]}\n'
              f'- 승인 상태: {task["status"]}\n'
              '- 실행 멤버: Gemini (단독)\n'
              '- Claude 실행: 없음 (사용량 한도)\n'
              '- AI 간 독립 교차검증: 미수행\n'
              f'- 실행 기준 SHA: {head}\n'
              f'- 기록 시각(UTC): {datetime.now(timezone.utc).isoformat(timespec="seconds")}\n\n'
              f'## Gemini 분석\n\n{analysis.strip()}\n\n'
              '## 검증 및 미완료\n\n'
              '- 실제 수행: Gemini CLI 1회 읽기 전용 계획 모드 및 Git 작업 트리 검사\n'
              '- 후속 자동 검사: publish 단계의 지정된 checks만 수행\n'
              '- 미검증: Claude 교차검토, 제안의 실서비스 실행·배포, GPT 최종 판정\n')
    if len(report) > REPORT_LIMIT:
        raise collab.Blocked('Gemini result exceeds safe report size')
    if any(p.search(report) for p in SECRET_PATTERNS):
        raise collab.Blocked('Report may contain credentials; refusing to save or publish')
    return report


def isolated_clone(root: Path, temporary: Path, origin: str) -> Path:
    work = temporary / 'checkout'
    cloned = collab.subprocess.run(
        ['git', 'clone', '--quiet', '--no-hardlinks', '--single-branch',
         '--branch', collab.BRANCH, str(root), str(work)],
        capture_output=True, text=True, encoding='utf-8', errors='replace',
        timeout=collab.GIT_TIMEOUT)
    if cloned.returncode:
        raise collab.Blocked('Cannot create isolated Runner checkout: '
                             + collab.mask_secrets(cloned.stderr[-500:]))
    collab.git(work, 'remote', 'set-url', 'origin', origin)
    # git clone does not inherit repository-local commit identity settings.
    for key in ('user.name', 'user.email'):
        identity = collab.git(root, 'config', '--get', key, check=False)
        if identity.returncode == 0 and identity.stdout.strip():
            collab.git(work, 'config', key, identity.stdout.strip())
    collab.check_remote(work)
    return work


# Unspecified workspace means a GitHub checkout, never an unrelated PC folder.
# External projects are inspected in a disposable *read-only* sparse checkout.
SOURCE_EXTENSIONS = ('.py', '.md', '.ts', '.tsx', '.js', '.jsx', '.html')


def github_source(task: dict, root: Path | None = None) -> tuple[str, str] | None:
    """Only a registered project named in full (owner/name) in the goal selects an external repo."""
    goal = str(task.get('goal') or '')
    base = Path(root) if root is not None else collab.BASE
    for name, entry in sorted(projects.load(base).get('projects', {}).items()):
        if projects.is_current(name):
            continue
        if re.search(r'(?<![A-Za-z0-9_-])' + re.escape(name) + r'(?![A-Za-z0-9_-])', goal, re.I):
            return name, entry.get('branch') or 'main'
    # Otherwise this task already runs in this repository's checkout.
    return None


# Set by checkout_github_source for the task being run: {'repo','branch','read','write'}.
SOURCE_TARGET: dict = {}


def source_target(task: dict, root: Path | None = None) -> dict | None:
    """Which external repository a task works on (CEO 2026-11-30 project menu).

    1. The project chosen in the dashboard's left menu (task['project']).
    2. Otherwise the older named-project keywords (github_source).
    3. Otherwise None: the task runs in this AI-Mem checkout (the default).
    Read/write and branch come from tools/ai-collab/projects.json (default read-only).
    """
    base = Path(root) if root is not None else collab.BASE
    chosen = str(task.get('project') or '').strip()
    if chosen.startswith(workspace.PREFIX):
        # Local project in this PC's workspace (2026-12-06): read-only source analysis.
        try:
            url, branch = workspace.local_url(status_board.state_dir(base), chosen)
        except workspace.Refused as exc:
            raise collab.Blocked(f'Local project {chosen[:80]}: {exc}') from exc
        return {'repo': chosen, 'branch': branch, 'read': True, 'local': True, 'url': url,
                'write': workspace.writable(status_board.state_dir(base), chosen)}
    if chosen:
        if projects.is_current(chosen):
            return None
        if not projects.valid_repo(chosen):
            raise collab.Blocked('Invalid project name: ' + chosen[:80])
        target = projects.effective(base, chosen)
    else:
        selected = github_source(task, base)
        if selected is None:
            return None
        name, branch = selected
        hit = projects.find(projects.load(base), name)
        entry = hit[1] if hit else {}
        target = {'repo': hit[0] if hit else name,
                  'branch': entry.get('branch') or branch,
                  'read': entry.get('read', True) is not False, 'write': entry.get('write') is True}
    if not target['read']:
        raise collab.Blocked(f'Project {target["repo"]} is switched off (읽기 꺼짐) in the project menu')
    return target


def local_pusher(name: str):
    """apply_external's pusher for a local project: fast-forward into the project, never force."""
    def push(src: Path, branch: str, staged) -> str:
        try:
            return workspace.receive(status_board.state_dir(collab.BASE), name, src, branch, sorted(staged))
        except workspace.Refused as exc:
            raise collab.Blocked(str(exc)) from exc
    return push


def checkout_github_source(task: dict, temporary: Path, root: Path | None = None) -> Path | None:
    """Clone the selected GitHub project without DB/runtime files.

    Read-only projects (the default) get a sparse checkout of source files only.
    A project whose "쓰기" the CEO turned on gets a full checkout of its branch so
    the apply step can commit there. A failed GitHub checkout must not fall back
    to searching an unrelated local machine.
    """
    SOURCE_TARGET.clear()
    selected = source_target(task, root)
    if selected is None:
        return None
    SOURCE_TARGET.update(selected)
    name, branch = selected['repo'], selected['branch']
    target = temporary / 'github-source'
    url = selected.get('url') or f'https://github.com/{name}.git'
    if selected['write'] and selected.get('local'):
        # full local clone: the verified commit is fast-forwarded back into the project
        commands = (['git', 'clone', '--quiet', '--single-branch', '--branch', branch, url, str(target)],)
    elif selected['write']:
        commands = (
            ['git', 'clone', '--quiet', '--depth', '1', '--single-branch', '--branch', branch,
             url, str(target)],
        )
    else:
        commands = (
            ['git', 'clone', '--quiet', '--no-checkout', '--filter=blob:none',
             '--depth', '1', '--single-branch', '--branch', branch, url, str(target)],
            ['git', '-C', str(target), 'sparse-checkout', 'set', '--no-cone',
             *['*' + ext for ext in SOURCE_EXTENSIONS]],
            ['git', '-C', str(target), 'checkout', '--quiet', branch],
        )
    for cmd in commands:
        try:
            cp = collab.subprocess.run(cmd, capture_output=True, text=True,
                                      encoding='utf-8', errors='replace',
                                      timeout=120, env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'})
        except (OSError, collab.subprocess.TimeoutExpired) as exc:
            raise collab.Blocked(f'GitHub source checkout failed ({name}/{branch}): {type(exc).__name__}') from exc
        if cp.returncode:
            raise collab.Blocked(f'GitHub source checkout failed ({name}/{branch}): '
                                 + collab.mask_secrets(cp.stderr)[-240:])
    mode = 'write-enabled' if selected['write'] else 'read-only'
    print(f'GITHUB SOURCE {name}/{branch} -> {mode} workspace', flush=True)
    return target


def commit_project_changes(root: Path, state: Path) -> int:
    """Commit the dashboard project-menu clicks (read/write/branch) to main."""
    changes = projects.read_pending(state)
    if not changes:
        return 0
    try:
        origin = collab.git(root, 'remote', 'get-url', 'origin').stdout.strip()
        if not collab.origin_is_expected(origin):
            raise collab.Blocked('Unexpected GitHub remote')
        with tempfile.TemporaryDirectory(prefix='projects-', dir=collab.local_dir('tmp')) as temporary:
            work = isolated_clone(root, Path(temporary), origin)
            before = projects.load(work)
            after = projects.merge(before, changes, by=socket.gethostname()[:40])
            (work / projects.REGISTRY).write_text(projects.dump(after), 'utf-8')
            if not collab.changed_paths(work):
                projects.drop_pending(state, changes)
                return 0
            summary = ', '.join(sorted({c['repo'].split('/')[-1] + (':쓰기' if c.get('write') else ':읽기' if c.get('read') is not False else ':끔')
                                        for c in changes}))[:120]
            collab.git(work, 'add', '--', projects.REGISTRY)
            collab.git(work, 'commit', '-q', '-m', f'projects: menu change ({summary})')
            collab.git(work, 'push', '-q', 'origin', f'HEAD:refs/heads/{collab.BRANCH}')
        sync_root(root)
        projects.drop_pending(state, changes)
        for c in changes:
            board.event('project_setting', f'{c["repo"]} ' + ', '.join(
                f'{k}={c[k]}' for k in ('read', 'write', 'branch') if k in c), level='info')
        print(f'PROJECTS {len(changes)} change(s) committed', flush=True)
        return len(changes)
    except (collab.Blocked, OSError, ValueError) as exc:
        print('[PROJECTS FAILED]', collab.mask_secrets(str(exc))[:300], file=sys.stderr, flush=True)
        return 0


def ingest_inbox(root: Path, state: Path) -> int:
    """Turn dashboard chat requests into committed, approved task files."""
    count = 0
    # A dashboard server still running old code writes to the old folder; pull those in.
    try:
        legacy = status_board.legacy_state_dir(root)
        if legacy.resolve() != state.resolve():
            for old in inbox.pending(legacy):
                target = inbox.inbox_dir(state) / old.name
                target.parent.mkdir(parents=True, exist_ok=True)
                if not target.exists():
                    shutil.move(str(old), str(target))
    except OSError as exc:
        print('[WARN] legacy inbox move failed:', collab.mask_secrets(str(exc))[:200], file=sys.stderr)
    for request in inbox.pending(state):
        try:
            meta = json.loads((request / 'request.json').read_text('utf-8'))
            task = inbox.task_for(meta)
            if control.cancel_requested(state, task['id']):
                # A still-local request must never become an approved Git task
                # after the user has stopped it.
                inbox.archive(state, request)
                inbox.log(state, {'kind': 'cancelled', 'request': meta['id'],
                                  'task': task['id']})
                control.clear_cancel(state, task['id'])
                continue
            origin = collab.git(root, 'remote', 'get-url', 'origin').stdout.strip()
            if not collab.origin_is_expected(origin):
                raise collab.Blocked('Unexpected GitHub remote')
            with tempfile.TemporaryDirectory(prefix='inbox-', dir=collab.local_dir('tmp')) as temporary:
                work = isolated_clone(root, Path(temporary), origin)
                paths = inbox.write_into(work, request, task)
                collab.load_task(work, task['id'])           # same validation as any task
                collab.git(work, 'add', '--', *paths)
                collab.git(work, 'commit', '-q', '-m',
                           f'task(chat): {task["id"]} from dashboard (head {meta["head"]})')
                collab.git(work, 'push', '-q', 'origin', f'HEAD:refs/heads/{collab.BRANCH}')
            sync_root(root)
            inbox.archive(state, request)
            inbox.log(state, {'kind': 'accepted', 'request': meta['id'], 'task': task['id']})
            board.event('chat_request', meta['text'][:120], task=task['id'], urgent=True)
            print(f'INBOX {meta["id"]} -> {task["id"]}', flush=True)
            count += 1
        except (collab.Blocked, OSError, ValueError, KeyError) as exc:
            reason = collab.mask_secrets(str(exc))[:300]
            print(f'[INBOX FAILED] {request.name}: {reason}', file=sys.stderr, flush=True)
            inbox.log(state, {'kind': 'error', 'request': request.name, 'text': reason})
            inbox.archive(state, request)
    return count


def execute_task(root: Path, task: dict, gemini_only: bool = False) -> None:
    if task['status'] != 'approved' or not task_is_safe_for_runner(task):
        raise collab.Blocked('Task is not approved for read-only runner')
    if gemini_only and task['agent'] != 'gemini':
        raise collab.Blocked('Gemini-only mode requires a Gemini-assigned approved task')
    reviewer = 'gemini' if task['agent'] == 'claude' else 'claude'
    origin = collab.git(root, 'remote', 'get-url', 'origin').stdout.strip()
    if not collab.origin_is_expected(origin):
        raise collab.Blocked('Unexpected GitHub remote')
    parent_head = collab.git(root, 'rev-parse', 'HEAD').stdout.strip()
    if remote_head(root) != parent_head:
        raise collab.Blocked('GitHub main changed; retry after synchronization')
    # Clone only committed files into an ephemeral workspace. The user's other
    # files, including untracked desktop launchers, cannot enter publish scope.
    with tempfile.TemporaryDirectory(prefix='run-', dir=collab.local_dir('tmp')) as temporary:
        work = isolated_clone(root, Path(temporary), origin)
        if collab.git(work, 'rev-parse', 'HEAD').stdout.strip() != parent_head:
            raise collab.Blocked('Runner checkout version differs from parent')
        if collab.load_task(work, task['id']) != task:
            raise collab.Blocked('Runner task differs from approved GitHub revision')
        report_path = work / expected_report(task)
        if report_path.exists():
            raise collab.Blocked('Report already exists; refusing to overwrite')
        if not report_path.parent.resolve().is_relative_to(work.resolve()):
            raise collab.Blocked('Report directory leaves isolated checkout')
        with durable_task(root, task):
            if 'roles' in task and not gemini_only:
                saved_report = stage_cache('report') if not applier.wanted(task) else None
                if saved_report and saved_report.get('text'):
                    report = saved_report['text']
                    LAST_ANSWER.clear()
                    LAST_ANSWER.update(saved_report.get('answer') or {})
                    APPLIED.clear()
                    board.start_task(task, ['approved', 'publish'])
                else:
                    source_root = checkout_github_source(task, Path(temporary), root)
                    report = run_roles_task(work, task, reviewer, parent_head, source_root=source_root)
                    if not applier.wanted(task):
                        persist_stage('report', {'text': report, 'answer': dict(LAST_ANSWER)})
                report_path.parent.mkdir(parents=True, exist_ok=True)
                with report_path.open('x', encoding='utf-8') as file:
                    file.write(report)
                files = (APPLIED.get('files') if APPLIED.get('status') == 'applied'
                         and not APPLIED.get('external') else [])
                catch_up(work, task, parent_head)   # apply/tests may have taken minutes
                collab.publish(work, applier.publish_task(task, files) if files else task, task['agent'],
                               dry_run=False)
                settle_root(root)
                print(f'PUBLISHED {task["id"]}: {expected_report(task)}', flush=True)
                board.end_task('published', expected_report(task))
                delivered = []
                try:
                    delivered = deliver.save(root, task, LAST_ANSWER) if LAST_ANSWER else []
                except (OSError, collab.Blocked) as exc:   # a file problem must not fail a published task
                    print(f'DELIVERY {task["id"]}: {exc}', flush=True)
                folder = getattr(board, 'dir', None)
                if task.get('request') and folder and LAST_ANSWER:
                    inbox.log(folder, {'kind': 'answer', 'request': task['request'], 'task': task['id'],
                                       'report': expected_report(task), 'delivery': delivered, **{k: LAST_ANSWER.get(k) for k in
                                       ('verdict', 'head', 'mode', 'brief')},
                                       'applied': {k: APPLIED.get(k) for k in ('status', 'files', 'note')} if APPLIED else None,
                                       'text': collab.mask_secrets(str(LAST_ANSWER.get('final', '')))[:6000]})
                return
            saved_generic_report = stage_cache('report')
            if saved_generic_report and saved_generic_report.get('text'):
                report = saved_generic_report['text']
                board.start_task(task, ['approved', 'publish'])
            else:
                if gemini_only:
                    print(f'RUN {task["id"]}: gemini only', flush=True)
                    board.start_task(task, ['approved', 'gemini', 'publish'])
                    board.step('gemini', agent='gemini', detail='Gemini 단독 검토')
                    prompt = (f'AI-Mem 승인 작업 {task["id"]}, Gemini 단독 검토.\n'
                              f'목표: {task["goal"]}\n'
                              'Claude는 이번 작업에서 실행하지 않습니다. 독립적인 두 AI 교차검증이라고 주장하지 마세요. '
                              '기존 저장소는 읽기 전용으로 분석하고 확인 근거, 불확실성, 차단 요인을 보고하세요. '
                              '필요한 탐색은 별도 승인이 없는 읽기 전용 도구(code_search, grep_search, view_file 등)만 '
                              '사용하세요. 터미널 명령(run_command 등), 웹 브라우저, 외부 MCP, 파일 쓰기 또는 '
                              '추가 도구 승인 요청을 하지 마세요. 외부 DB·영상·원문에 접근할 수 없다면 '
                              '확인되지 않은 부분을 미검증으로 구분하고 실제 확인한 것처럼 쓰지 마세요. '
                              '파일 생성·수정·삭제, Git commit/push, CLI 설정 변경과 비밀정보 출력은 금지합니다.')
                    analysis = collab.headless_cli('gemini', prompt, work)
                    board.set_output('gemini', analysis)
                else:
                    print(f'RUN {task["id"]}: {task["agent"]} -> {reviewer}', flush=True)
                    board.start_task(task, ['approved', task['agent'], reviewer, 'publish'])

                    def progress(member, role):
                        board.step(member, agent=member,
                                   detail=f'{member} {"1차 분석" if role == "primary" else "교차 검토"}')

                    outputs = collab.relay(work, task, reviewer=reviewer, quiet=True, progress=progress,
                                           on_output=lambda m, text: board.set_output(m, text))
                    if not isinstance(outputs, tuple) or len(outputs) != 2:
                        raise collab.Blocked('Relay did not supply two review results')
                if (collab.changed_paths(work)
                        or collab.git(work, 'rev-parse', 'HEAD').stdout.strip() != parent_head):
                    raise collab.Blocked('Unexpected changes during AI review')
                catch_up(work, task, parent_head)
                report = (compose_gemini_report(task, parent_head, analysis) if gemini_only
                          else compose_report(task, parent_head, reviewer, *outputs))
                persist_stage('report', {'text': report})
            board.step('publish', detail='보고서 커밋·검사·푸시')
            report_path.parent.mkdir(parents=True, exist_ok=True)
            with report_path.open('x', encoding='utf-8') as file:
                file.write(report)
            # All approved Git writes occur in the isolated clone, never in the
            # user's working tree. publish still validates allowlist and tests.
            catch_up(work, task, parent_head)
            collab.publish(work, task, task['agent'], dry_run=False)
    # Bring the published result into the original checkout via FF only.
    settle_root(root)
    print(f'PUBLISHED {task["id"]}: {expected_report(task)}', flush=True)
    board.end_task('published', expected_report(task))


def is_quota_error(exc: BaseException) -> bool:
    message = str(exc).lower()
    return any(marker in message for marker in QUOTA_MARKERS)


def task_key(task: dict) -> str:
    """Changes to the approved task file (e.g. a re-approval) produce a new key."""
    body = json.dumps(task, sort_keys=True, ensure_ascii=False).encode('utf-8')
    return f'{task["id"]}:{hashlib.sha256(body).hexdigest()[:16]}'


def state_path(root: Path) -> Path:
    """Local failure memory in the gitignored workspace, never in a commit."""
    folder = root / collab.WORK_DIR / 'state'
    folder.mkdir(parents=True, exist_ok=True)
    return folder / 'failed.json'


# Failures caused by the PC or network, not by the task: retried automatically.
TRANSIENT_MARKS = ('winerror 5', 'winerror 32', 'status.tmp', 'main advanced during review',
                   'failed to connect', 'could not resolve host', 'connection reset', 'early eof',
                   'remote task claim')
MAX_TRANSIENT_RETRIES = 3
RETRIES: dict[str, int] = {}


def is_transient(reason: object) -> bool:
    text = str(reason).lower()
    return any(m in text for m in TRANSIENT_MARKS)


def load_failed(root: Path) -> dict[str, str]:
    try:
        data = json.loads(state_path(root).read_text('utf-8'))
        failed = {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}
    # Status-file lock failures (AF35) were never the task's fault: give them another run.
    kept = {k: v for k, v in failed.items() if not ('winerror 5' in v.lower() or 'status.tmp' in v.lower())}
    if kept != failed:
        print('RETRY after PC lock error:', ', '.join(k.split(':')[0] for k in failed if k not in kept), flush=True)
        save_failed(root, kept)
    return kept


def save_failed(root: Path, failed: dict[str, str]) -> None:
    try:
        state_path(root).write_text(json.dumps(failed, ensure_ascii=False, indent=1), 'utf-8')
    except OSError as exc:
        print('[WARN] cannot save failed-task memory:', exc, file=sys.stderr, flush=True)


def stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec='seconds')


def agent_config() -> dict:
    folder = getattr(board, 'dir', None)
    try:
        return json.loads((folder / 'agents.json').read_text('utf-8')) if folder else {}
    except (OSError, ValueError):
        return {}


def ctl_dir() -> Path | None:
    """State folder shared with the dashboard (None for the NullBoard in once/dry modes)."""
    return getattr(board, 'dir', None)


def enabled_members() -> dict[str, bool]:
    """agents.json written by the dashboard toggles (missing = enabled), minus AIs whose
    plan quota is exhausted (control.quota_blocks) until their reset time."""
    data = agent_config()
    blocked = control.quota_blocks(ctl_dir())
    out = {m: bool((data.get(m) or {}).get('enabled', True)) and m not in blocked
           for m in ('claude', 'gpt', 'gemini')}
    for m in collab.PUBLIC_WORKERS:   # free public-only workers: opt-in
        out[m] = bool((data.get(m) or {}).get('enabled', False)) and m not in blocked
    import agent_registry
    out.update(agent_registry.enabled(agent_registry.catalog(), data, blocked))
    import accounts
    available = accounts.available_cli_members(ctl_dir())
    for member in collab.HEADS:
        if member not in available:
            out[member] = False
    return out


def on_quota(member: str, reason: str) -> None:
    control.quota_block(ctl_dir(), member, reason)
    board.event('quota_block', f'{member} 한도 초과 → 복구 때까지 배분 제외: {reason[:160]}',
                agent=member, level='warn', urgent=True)


orchestrator.QUOTA_HOOK = on_quota


# ---- live controls: stop button and head switch while a task runs -------------------
LIVE = {'task': None, 'cancel': False, 'restart': False, 'head_step': False, 'head': None}


def checkpoint() -> None:
    if LIVE['task'] and (LIVE['cancel'] or control.cancel_requested(ctl_dir(), LIVE['task'])):
        LIVE['cancel'] = True
        raise control.Cancelled('대표가 중지함 (cancel)')


def current_head(head: str, on: dict) -> str:
    """Head switched on the dashboard for this task wins from the next head step on."""
    want = control.head_override(ctl_dir(), LIVE['task'] or '')
    if want and want != head and on.get(want, False):
        board.event('head_switched', f'대표가 헤드 변경: {head} → {want}', task=LIVE['task'] or '', level='warn')
        board.set_meta(roles={**(board.status.get('task') or {}).get('roles', {}), 'head': want}
                       if hasattr(board, 'status') else {'head': want})
        LIVE['head'] = want
        return want
    return head


def control_watch(task_id: str, stop: threading.Event, interval: float = 2.0) -> None:
    """Kill running AI CLIs at once when the CEO presses stop, or when the head is switched
    during a head step (that step is then redone by the new head)."""
    while not stop.wait(interval):
        state = ctl_dir()
        if control.cancel_requested(state, task_id) and not LIVE['cancel']:
            LIVE['cancel'] = True
            print(f'CANCEL {task_id}: stopping running AI calls', flush=True)
            control.kill_children()
        want = control.head_override(state, task_id)
        if want and LIVE['head_step'] and LIVE['head'] and want != LIVE['head'] and not LIVE['restart']:
            LIVE['restart'] = True
            print(f'HEAD SWITCH {task_id}: {LIVE["head"]} -> {want}, redoing the current head step', flush=True)
            control.kill_children()


def head_step(fn, head: str, on: dict):
    """Run one head call; if the head is switched meanwhile, redo it once with the new head."""
    LIVE['head'], LIVE['head_step'], LIVE['restart'] = head, True, False
    try:
        result = fn(head)
        checkpoint()
        if LIVE['restart']:
            LIVE['restart'] = False
            head = current_head(head, on)
            LIVE['head'] = head
            result = fn(head)
            checkpoint()
        return result, head
    finally:
        LIVE['head_step'] = False


def chosen_models() -> dict[str, str]:
    data = agent_config()
    out = {}
    for m in ('claude', 'gpt', 'gemini'):
        model = str((data.get(m) or {}).get('model') or '').strip()
        if model and collab.model_allowed(m, model):
            out[m] = model
    kilo = str((data.get('kilo') or {}).get('model') or '').strip()
    try:
        import candidates
        if kilo and kilo in {x['id'] for x in candidates.kilo_free_models() if not x.get('custom')}:
            out['kilo'] = kilo          # preferred free model; the rest stay as fallbacks
    except Exception:   # noqa: BLE001 - a bad pick just means automatic order
        pass
    return out


def chosen_effort(member: str = 'gpt') -> str:
    effort = str((agent_config().get(member) or {}).get('effort') or 'medium')
    return effort if effort in collab.EFFORTS else 'medium'


LAST_ANSWER: dict = {}
APPLIED: dict = {}
# Exactly one active task per local Runner; worker callbacks serialize remote
# checkpoint writes and preserve successful stages across explicitly retried jobs.
RUN_CONTEXT: dict = {}
RUN_LOCK = threading.RLock()
EXPLICIT_RETRIES: set[str] = set()


def stage_cache(name: str):
    with RUN_LOCK:
        return RUN_CONTEXT.get('stages', {}).get(name)


def persist_stage(name: str, value) -> None:
    with RUN_LOCK:
        if not RUN_CONTEXT:
            return
        ctx = RUN_CONTEXT
        # Credential fragments must not reach the remote checkpoint commit.
        raw = json.dumps(value, ensure_ascii=False, default=str)
        clean = json.loads(collab.mask_secrets(raw))
        try:
            state = task_claim.checkpoint(
                ctx['root'], ctx['task_id'], ctx['digest'], ctx['owner'],
                name, clean, collab.git)
        except (task_claim.ClaimUnavailable, task_claim.ClaimExists) as exc:
            raise collab.Blocked('Cannot persist AI stage checkpoint: ' + str(exc)) from exc
        ctx['stages'] = state['stages']


def approved_input_fingerprint(root: Path, task: dict) -> str:
    """Only explicitly approved tracked input blobs determine safe reuse.

    Unrelated commits to main (such as another task's report) do not invalidate
    a checkpoint. Changed relevant input bytes must not reuse old AI outputs.
    """
    paths = set(task.get('inputs') or [])
    paths.update({f"{collab.TASK_DIR.as_posix()}/{task['id']}.json",
                  "agent.md", "tools/ai-collab/RULES.md"})
    bits = []
    for path in sorted(paths):
        collab.safe_relative(path)
        blob = collab.git(root, 'ls-tree', 'HEAD', '--', path).stdout.strip()
        bits.append(f"{path}: {blob}")
    return hashlib.sha256("\n".join(bits).encode("utf-8")).hexdigest()


@contextmanager
def durable_task(root: Path, task: dict):
    digest = task_key(task).rsplit(':', 1)[1]
    try:
        state = task_claim.begin(
            root, task['id'], digest, collab.git,
            explicit_retry=task['id'] in EXPLICIT_RETRIES,
            fingerprint=approved_input_fingerprint(root, task))
    except task_claim.ClaimExists as exc:
        raise TaskAlreadyClaimed(str(exc)) from exc
    except task_claim.ClaimUnavailable as exc:
        raise collab.Blocked(str(exc)) from exc
    ctx = {'root': root, 'task_id': task['id'], 'digest': digest,
           'owner': state['owner'], 'stages': state['stages']}
    with RUN_LOCK:
        if RUN_CONTEXT:
            raise collab.Blocked('Another local task is already active')
        RUN_CONTEXT.update(ctx)
    try:
        yield
    except BaseException as exc:
        outcome = ('cancelled' if LIVE['cancel'] or isinstance(exc, control.Cancelled)
                   else 'paused' if is_quota_error(exc) or is_transient(exc)
                   else 'failed')
        try:
            task_claim.finish(root, task['id'], digest, state['owner'], outcome,
                              collab.git, collab.mask_secrets(str(exc))[:300])
        except (task_claim.ClaimUnavailable, task_claim.ClaimExists) as state_error:
            # A lost network is NOT evidence that the previous worker stopped.
            # The remote state remains running and blocks all automatic replay.
            print('[WARN] remote task state not finalized; manual recovery required:',
                  state_error, file=sys.stderr, flush=True)
        raise
    else:
        try:
            task_claim.finish(root, task['id'], digest, state['owner'], 'done', collab.git)
        except (task_claim.ClaimUnavailable, task_claim.ClaimExists) as exc:
            raise collab.Blocked('Report may be published but task state is uncertain: ' + str(exc)) from exc
    finally:
        with RUN_LOCK:
            RUN_CONTEXT.clear()



def verify_rounds(work, task, head, workers, on, plan, results, outcome, roles, started, finished,
                  resumed=None, plan_status='done'):
    """Other upper AI verifies, head grades; below the bar the weak sub-tasks are redone
    by better-scored workers and re-integrated. At most MAX_ROUNDS rounds in total.
    Returns the list of round records, with the final outcome tuple appended last."""
    rounds = list((resumed or {}).get('rounds') or [])
    if rounds and (resumed or {}).get('outcome'):
        outcome = tuple(resumed['outcome'])
    round_no = max((int(r.get('round', 0)) for r in rounds), default=0) + 1
    limit = orchestrator.verify_limit(task, plan)
    terminal_round = bool(rounds and any(
        rounds[-1].get(k) for k in ('pass', 'skipped', 'failed', 'stopped')))
    if terminal_round:
        limit = 0

    def round_saved():
        # Save only AFTER all work/re-integration for this round completed.
        # A crash during a half-finished round does not mark it completed.
        persist_stage('plan', {'plan': plan, 'status': plan_status, 'head': head,
                                'source_sha': (stage_cache('plan') or {}).get('source_sha')})
        persist_stage('verification', {
            'completed': False, 'rounds': list(rounds),
            'outcome': list(outcome)})
 
    if limit == 0 and outcome[0] == 'done' and not rounds:
        rounds.append({'round': 0, 'skipped': '쉬운 작업 — 헤드 판단으로 검증 생략'})
    while outcome[0] == 'done' and limit and round_no <= limit:
        checkpoint()
        head = current_head(head, on)
        verifier = orchestrator.verifier_for(head, on, roles.get('verifier'))
        if not verifier:
            rounds.append({'round': round_no, 'skipped': '검증할 다른 상위 AI가 꺼져 있음'})
            round_saved()
            break
        vname = f'verify{round_no}'
        board.add_steps([vname], before='publish',
                        meta=[{'kind': 'verify', 'assignee': verifier, 'title': f'{round_no}회차 검증'}])
        board.mark(vname, 'running', agent_state='working')
        t0 = time.monotonic()
        with collab.live_step(vname):
            vstatus, ver = orchestrator.verify(work, task, verifier, outcome[1]['final'])
        board.record('usage', {'ts': stamp(), 'task': task['id'], 'member': verifier, 'role': vname,
                               'status': vstatus, 'seconds': round(time.monotonic() - t0, 1)})
        import agent_registry
        registry = agent_registry.catalog()
        evaluation.record(board, evaluation.objective(task, plan.get('difficulty', 'normal'),
                          evaluation.identity(verifier, orchestrator.MODELS, registry), 'verification',
                          vstatus, round(time.monotonic() - t0, 1), vname))
        if vstatus != 'done':
            board.mark(vname, 'failed', agent_state='idle')
            board.set_output(vname, f'검증 미수행: {ver}', label='failed')
            rounds.append({'round': round_no, 'verifier': verifier, 'failed': ver})
            round_saved()
            break
        evaluation.collect_verification(board, task, plan, outcome, verifier, ver,
                                        orchestrator.MODELS, registry, vname)
        t0 = time.monotonic()
        with collab.live_step(vname):
            collab.live_line(f'👑 {head} 헤드가 검증 결과로 품질 평가')
            rv = orchestrator.review(work, task, head, plan, ver, round_no, workers, board.score_summary())
        board.record('usage', {'ts': stamp(), 'task': task['id'], 'member': head, 'role': f'review{round_no}',
                               'status': 'done', 'seconds': round(time.monotonic() - t0, 1)})
        board.mark(vname, 'done', agent_state='idle')
        board.set_output(vname, '\n'.join(
            [f'검증 {verifier}: {ver["score"]}/10 — {ver["summary"]}'] + [f'- {i}' for i in ver['issues']]
            + [f'헤드 {head} 평가: 품질 {rv["quality"]}/10 → {"통과" if rv["pass"] else "재작업"} · {rv["note"]}']
            + [f'재작업 {r["id"]}: {r["why"]}' for r in rv['redo']]), label='pass' if rv['pass'] else 'redo')
        rounds.append({'round': round_no, 'verifier': verifier, 'score': ver['score'],
                       'summary': ver['summary'], 'issues': ver['issues'], 'quality': rv['quality'],
                       'pass': rv['pass'], 'note': rv['note'],
                       'redo': [{'subtask': r['id'], 'assignee': r['assignee'], 'why': r['why']} for r in rv['redo']]})
        prev = [x['quality'] for x in rounds[:-1] if x.get('quality') is not None]
        if not rv['pass'] and prev and rv['quality'] <= prev[-1]:
            # redoing did not raise the score: more rounds only burn time and quota (CEO 2026-11-18)
            rounds[-1]['stopped'] = f'점수가 오르지 않음({prev[-1]}→{rv["quality"]}) → 반복 중단'
            board.set_meta(rounds=rounds)
            round_saved()
            break
        board.set_meta(rounds=rounds)      # live: ② shows each round's score and reason right away
        if rv['pass'] or round_no >= limit and limit > 1:
            round_saved()
            break
        rv['redo'] = rv['redo'][:orchestrator.MAX_REDO]
        round_no += 1
        if limit == 1 or not rv['redo']:
            # normal: one check only, so below the bar the head fixes it once and it is not re-checked.
            # Below the bar but no sub-task named (4719): the head fixes the result itself.
            iname = f'integrate{round_no}'
            board.add_steps([iname], before='publish', meta=[{'kind': 'head', 'assignee': head,
                                                              'title': f'{round_no}차 헤드 직접 보완'}])
            board.mark(iname, 'running', agent_state='working')
            t0 = time.monotonic()
            with collab.live_step(iname):
                outcome = orchestrator.integrate(work, task, head, plan, results, fallback=roles['fallback'],
                                                 feedback=ver['issues'] + ([rv['note']] if rv['note'] else []))
            board.record('usage', {'ts': stamp(), 'task': task['id'], 'member': outcome[2], 'role': iname,
                                   'status': outcome[0], 'seconds': round(time.monotonic() - t0, 1)})
            board.mark(iname, 'done' if outcome[0] == 'done' else 'failed', agent_state='idle')
            if outcome[0] == 'done':
                board.set_output(iname, outcome[1]['final'][:2500], label=outcome[1]['verdict'])
            round_saved()
            if limit == 1:
                break
            continue
        for r in rv['redo']:
            r['step'] = f'{r["id"]}·{r["assignee"]}·{round_no}차'
        board.add_steps([r['step'] for r in rv['redo']], before='publish',
                        meta=[{'kind': 'worker', 'subtask': r['id'], 'assignee': r['assignee'],
                               'title': f'{r["title"]} ({round_no}차 재작업)'} for r in rv['redo']])
        redo = orchestrator.run_subtasks(work, task, {'subtasks': rv['redo'], '_evaluation_head': head},
                                         on_start=started, on_done=finished)
        for r in rv['redo']:
            new = redo.get(r['id'])
            if new and new['status'] == 'done':
                new['text'] = relativize(new['text'], work)
                results[r['id']] = new
                for s in plan['subtasks']:
                    if s['id'] == r['id']:
                        s['assignee'] = r['assignee']
        iname = f'integrate{round_no}'
        board.add_steps([iname], before='publish', meta=[{'kind': 'head', 'assignee': head,
                                                          'title': f'{round_no}차 취합'}])
        board.mark(iname, 'running', agent_state='working')
        t0 = time.monotonic()
        with collab.live_step(iname):
            outcome = orchestrator.integrate(work, task, head, plan, results, fallback=roles['fallback'])
        board.record('usage', {'ts': stamp(), 'task': task['id'], 'member': outcome[2], 'role': iname,
                               'status': outcome[0], 'seconds': round(time.monotonic() - t0, 1)})
        board.mark(iname, 'done' if outcome[0] == 'done' else 'failed', agent_state='idle')
        if outcome[0] == 'done':
            board.set_output(iname, outcome[1]['final'][:2500], label=outcome[1]['verdict'])
            board.set_meta(integration={'verdict': outcome[1]['verdict'], 'judged_by': outcome[2],
                                        'final': outcome[1]['final'], 'fixes': outcome[1]['fixes'],
                                        'reasons': outcome[1]['reasons'], 'next': outcome[1]['next']},
                           scores=outcome[1]['scores'])
            for entry in orchestrator.score_records(task, outcome, results, plan, outcome[2]):
                board.record('scores', entry)
            evaluation.collect_downward(board, task, plan, outcome, results, orchestrator.MODELS,
                                        agent_registry.catalog(), iname)
        round_saved()
    rounds.append(outcome)
    return rounds


def run_peer_evaluation(work, task, plan, plan_head, outcome, results, rounds):
    """One optional blind review on hard work; one more only to settle strong disagreement.
    Only existing CLI participants receive evidence. No fallback call or UI step.
    """
    import agent_registry
    directory = getattr(board, 'dir', None)
    if directory is None:
        return
    registry = agent_registry.catalog()
    participants, targets = evaluation.peer_context(task, plan, plan_head, outcome, results, rounds,
                                                    orchestrator.MODELS, registry)
    for phase, selector in (('peer', evaluation.choose_reviewer),
                            ('peer-dispute', evaluation.choose_dispute_reviewer)):
        checkpoint()
        enabled = enabled_members()
        if orchestrator.GEMINI_VIA_API:
            enabled['gemini'] = False
        reviewer, selected = selector(evaluation.read(directory), participants, targets, enabled, task['id'])
        if reviewer is None or not selected:
            continue
        who = evaluation.identity(reviewer, orchestrator.MODELS, registry)
        if not evaluation.reserve_peer(board, task, plan.get('difficulty', 'normal'), who, phase + '-attempt'):
            continue
        t0 = time.monotonic()
        state = 'failed'
        try:
            raw = orchestrator.upper_ask(work, reviewer, evaluation.peer_prompt(task, selected),
                                         evaluation.PEER_SCHEMA, timeout=90)
            votes = evaluation.parse_peer(raw, selected)
            if votes is not None:
                for target, score, reason in votes:
                    evaluation.record(board, evaluation.subjective(task, plan.get('difficulty', 'normal'), who,
                                      target['identity'], target['role'], score, reason, target['artifact'], phase))
                state = 'done'
        except control.Cancelled:
            raise
        except (collab.Blocked, ValueError, TypeError, OSError):
            # Optional assessment failure must not invalidate the actual deliverable.
            pass
        finally:
            seconds = round(time.monotonic() - t0, 1)
            board.record('usage', {'ts': stamp(), 'task': task['id'], 'member': reviewer,
                                   'role': phase + '-evaluation', 'status': state, 'seconds': seconds})
            evaluation.record(board, evaluation.objective(task, plan.get('difficulty', 'normal'), who,
                              'evaluation', state, seconds, phase + '-result'))


def run_roles_task(work: Path, task: dict, reviewer: str, parent_head: str,
                   source_root: Path | None = None) -> str:
    """AI Commander (AI커맨더): head plans and assigns sub-tasks (or answers directly when that
    is enough), workers run in parallel, head integrates, verifies and scores."""
    analysis_root = source_root if source_root is not None else work
    roles = collab.validate_roles(task)
    orchestrator.configure_parallel(agent_config())
    head, workers = roles['head'], roles['workers']
    on = enabled_members()
    head = control.head_override(ctl_dir(), task['id']) or head
    # Gemini subscription out of quota: a public task may still use 'gemini' through the free API.
    orchestrator.GEMINI_API_FALLBACK = (source_root is None and bool(task.get('public'))
                                        and orchestrator.gemini_api_ready())
    orchestrator.GEMINI_VIA_API = False
    orchestrator.PRIVATE_TASK = source_root is not None or not task.get('public')
    if (orchestrator.GEMINI_API_FALLBACK and not on.get('gemini')
            and (agent_config().get('gemini') or {}).get('enabled', True)
            and 'gemini' in control.quota_blocks(ctl_dir())):
        on['gemini'] = True
        orchestrator.GEMINI_VIA_API = True
        board.event('gemini_api', 'Gemini 구독 한도 → 이번 공개 작업은 Gemini API 무료 등급으로', task=task['id'])
    orchestrator.MODELS.clear()
    orchestrator.MODELS.update(chosen_models())
    orchestrator.EFFORT['gpt'] = chosen_effort('gpt')
    orchestrator.EFFORT['gemini'] = chosen_effort('gemini')
    if not on.get(head):
        other = orchestrator.backup_upper(head, {m: bool(on.get(m)) for m in collab.heads()},
                                          roles.get('verifier'))
        if not other:
            raise collab.Blocked('usage-limit or switched off: no upper AI available as head '
                                 + str(control.quota_blocks(ctl_dir()))[:200])
        board.event('head_switched', f'{head} 꺼짐 → {other}가 헤드', task=task['id'], level='warn')
        head = other
    if source_root is not None:
        # Private project sources and trading logic must never go to free public AI.
        # Exception: the user's own added models with '유료 API 허용' on (kilo_chain then uses only those).
        on.update({m: False for m in collab.PUBLIC_WORKERS if not collab.paid_custom_ready()})
    import candidates
    legacy = head == 'kilo' or roles.get('verifier') == 'kilo'
    if not candidates.kilo_ready() and not legacy:
        on['kilo'] = False
    eligible = collab.worker_pool(not orchestrator.PRIVATE_TASK, legacy and collab.paid_custom_ready())
    orchestrator.UPPER_ENABLED = dict(on)
    off = [m for m in collab.all_members() if not on.get(m) and (not collab.external_worker(m) or task.get('public'))]
    workers = [w for w in workers if on.get(w) and w in eligible]
    if not workers:
        raise collab.Blocked('No worker is switched on (dashboard toggles)')
    print(f'RUN {task["id"]}: head={head} workers={workers}', flush=True)
    board.start_task(task, ['approved', 'plan', 'integrate', 'publish'])
    board.set_meta(estimate=board.estimate(None))
    import agent_registry
    board.set_meta(roles={'head': head, 'workers': workers, 'off': off,
                          'verifier': orchestrator.verifier_for(head, on, roles.get('verifier')),
                          'agent_names': {m: a['name'] for m, a in agent_registry.catalog().items()},
                          'models': dict(orchestrator.MODELS)},
                   priority=task.get('priority', 3), attachments=task.get('attachments', []),
                   report=expected_report(task))
    LAST_ANSWER.clear()
    APPLIED.clear()  # Direct answers must never inherit an earlier task's applied files.
    try:
        folder = getattr(board, 'dir', None)
        orchestrator.RULES_TEXT = rules.digest(Path(folder)) if folder else ''
        orchestrator.SHARE_FILES = (share.collect(work, Path(folder)) if
                                     source_root is None and folder and task.get('public') else {})
        if orchestrator.SHARE_FILES:
            board.event('share', f'무료 AI 공유 파일 {len(orchestrator.SHARE_FILES)}개', task=task['id'])
    except (OSError, ValueError) as exc:   # rules are guidance; a bad file must not stop the task
        orchestrator.RULES_TEXT = ''
        orchestrator.SHARE_FILES = {}
        print('[WARN] rules/share not loaded:', exc, file=sys.stderr)

    board.step('plan', agent=head, detail=f'{head} 헤드가 판단·배분')
    t0 = time.monotonic()
    usage = board.usage_summary() + (f' / 꺼짐: {", ".join(off)}' if off else '')
    eval_directory = getattr(board, 'dir', None)
    if eval_directory is not None:
        usage += evaluation.hint(evaluation.read(eval_directory), task,
                                 {m: evaluation.identity(m, orchestrator.MODELS, agent_registry.catalog()) for m in workers})
    prior_plan = stage_cache('plan')
    source_sha = (collab.git(analysis_root, 'rev-parse', 'HEAD').stdout.strip()
                  if source_root is not None else None)
    if prior_plan and prior_plan.get('plan'):
        if source_root is not None and prior_plan.get('source_sha') != source_sha:
            raise collab.Blocked('External project source changed; cached AI work cannot be reused')
        plan, plan_status = prior_plan['plan'], prior_plan['status']
        head = prior_plan.get('head', head)
    else:
        with collab.live_step('plan'):
            (plan, plan_status), head = head_step(
                lambda h: orchestrator.make_plan(analysis_root, task, h, workers, usage), head, on)
        persist_stage('plan', {'plan': plan, 'status': plan_status, 'head': head,
                                'source_sha': source_sha})
        board.record('usage', {'ts': stamp(), 'task': task['id'], 'member': head, 'role': 'plan',
                               'status': plan_status, 'seconds': round(time.monotonic() - t0, 1)})
    plan_head = head if plan_status == 'done' else None
    if not prior_plan and plan_head:
        evaluation.record(board, evaluation.objective(task, plan.get('difficulty', 'normal'),
                          evaluation.identity(plan_head, orchestrator.MODELS, agent_registry.catalog()),
                          'leadership' if plan['mode'] != 'direct' else 'execution', plan_status,
                          round(time.monotonic() - t0, 1), 'plan'))
    board.set_meta(plan={'mode': plan['mode'], 'status': plan_status, 'notes': plan['notes'],
                         'difficulty': plan.get('difficulty', 'normal'),
                         'estimate_seconds': board.estimate(plan.get('difficulty', 'normal')),
                         'verify_limit': orchestrator.verify_limit(task, plan),
                         'deferred': plan['deferred'],
                         'subtasks': [{k: s[k] for k in ('id', 'assignee', 'priority', 'title', 'why', 'instruction')}
                                      for s in plan['subtasks']]})
    if plan_status != 'done':
        board.event('plan_fallback', plan['notes'], task=task['id'], agent=head, level='warn')

    if plan['mode'] == 'direct':
        # Cheapest path: the head answered alone, no workers, no second head call.
        board.set_output('plan', plan['answer'], label='direct')
        board.mark('plan', 'done', agent_state='idle')
        board.mark('integrate', 'skipped')
        board.set_meta(integration={'verdict': 'approve', 'judged_by': head, 'final': plan['answer'],
                                    'fixes': [], 'reasons': ['헤드가 나누지 않고 바로 답함'], 'next': []})
        LAST_ANSWER.update(final=plan['answer'], verdict='approve', head=head, mode='direct')
        board.step('publish', detail='보고서 커밋·검사·푸시')
        text = orchestrator.report(task, parent_head, head, plan, plan_status, {}, ('done', {}, head), stamp())
        if any(p.search(text) for p in SECRET_PATTERNS):
            raise collab.Blocked('Report may contain credentials; refusing to save or publish')
        return text

    board.set_output('plan', '\n'.join([plan['notes']] + [
        f'{s["id"]} [{s["assignee"]}] 우선순위 {s["priority"]} · {s["title"]}\n  이유: {s["why"]}'
        for s in plan['subtasks']] + [f'미룸: {d}' for d in plan['deferred']]), label=plan_status)
    board.add_steps([f'{s["id"]}·{s["assignee"]}' for s in plan['subtasks']],
                    meta=[{'kind': 'worker', 'subtask': s['id'], 'assignee': s['assignee'],
                           'title': s['title']} for s in plan['subtasks']])
    board.mark('plan', 'done', agent_state='idle')

    def started(sub):
        board.mark(sub.get('step') or f'{sub["id"]}·{sub["assignee"]}', 'running', agent_state='working')
        board.event('step', f'{sub["id"]} {sub["title"]}', task=task['id'], agent=sub['assignee'])

    def finished(sub, result):
        name = sub.get('step') or f'{sub["id"]}·{sub["assignee"]}'
        board.mark(name, 'done' if result['status'] == 'done' else 'failed', agent_state='idle',
                   extra={'seconds': result['seconds'], 'chars': result['chars'],
                          'model': result.get('model'), 'skipped': result.get('skipped') or []})
        board.set_output(name, relativize(result['text'], work), label=result['status'])
        board.record('usage', {'ts': stamp(), 'task': task['id'], 'member': sub['assignee'],
                               'role': sub['id'], 'status': result['status'],
                               'seconds': result['seconds'], 'chars': result['chars'],
                               **({'error': collab.mask_secrets(str(result['text']))[:160]}
                                  if result['status'] != 'done' else {})})
        evaluation.collect_worker(board, task, plan.get('difficulty', 'normal'), sub, result,
                                  orchestrator.MODELS, agent_registry.catalog())
        if result['status'] == 'done':
            saved = {k: v for k, v in result.items() if k not in ('upward', 'evaluation_head')}
            persist_stage('workers', {sub['id']: {'assignee': sub['assignee'], 'result': saved}})

    def model_live(sub, model, skipped):
        board.mark(sub.get('step') or f'{sub["id"]}·{sub["assignee"]}', 'running',
                   extra={'model': model, 'skipped': skipped})

    orchestrator.MODEL_HOOK = model_live
    saved_workers = stage_cache('workers') or {}
    results = {}
    remaining = []
    for sub in plan['subtasks']:
        record = saved_workers.get(sub['id'])
        if (isinstance(record, dict) and record.get('assignee') == sub['assignee']
                and isinstance(record.get('result'), dict)
                and record['result'].get('status') == 'done'):
            results[sub['id']] = record['result']
            board.mark(f'{sub["id"]}·{sub["assignee"]}', 'done', agent_state='idle')
            board.set_output(f'{sub["id"]}·{sub["assignee"]}',
                             relativize(record['result']['text'], work), label='reused')
        else:
            if sub['assignee'] not in workers:
                raise collab.Blocked('Saved plan has an unavailable agent; start a new plan rather than silently changing its target')
            remaining.append(sub)
    if remaining:
        fresh = orchestrator.run_subtasks(
            analysis_root, task, {**plan, 'subtasks': remaining, '_evaluation_head': plan_head},
            on_start=started, on_done=finished)
        results.update(fresh)
    checkpoint()
    # A worker that hit its quota: hand that sub-task to the best AI still available, once.
    on = enabled_members()
    orchestrator.UPPER_ENABLED = dict(on)
    spare = [w for w in workers if on.get(w)]
    redo = []
    for s in plan['subtasks']:
        if results.get(s['id'], {}).get('status') == 'quota' and spare:
            scores = board.score_summary()
            if eval_directory is not None:
                scores = evaluation.adaptive_scores(evaluation.read(eval_directory), task,
                            {m: evaluation.identity(m, orchestrator.MODELS, agent_registry.catalog()) for m in spare}, scores, plan.get('difficulty', 'normal'))
            new = orchestrator.best_worker(spare, scores, exclude=s['assignee']) or spare[0]
            if new != s['assignee']:
                redo.append(dict(s, assignee=new, step=f'{s["id"]}·{new}·대체',
                                 why=f'{s["assignee"]} 한도 초과 → {new}'))
    if redo:
        board.add_steps([r['step'] for r in redo], before='integrate',
                        meta=[{'kind': 'worker', 'subtask': r['id'], 'assignee': r['assignee'],
                               'title': f'{r["title"]} (한도 대체)'} for r in redo])
        again = orchestrator.run_subtasks(analysis_root, task, {'subtasks': redo}, on_start=started, on_done=finished)
        for r in redo:
            if again.get(r['id'], {}).get('status') == 'done':
                results[r['id']] = again[r['id']]
                for s in plan['subtasks']:
                    if s['id'] == r['id']:
                        s['assignee'] = r['assignee']
        checkpoint()
        persist_stage('plan', {'plan': plan, 'status': plan_status, 'head': head,
                                'source_sha': source_sha})
    for r in results.values():
        r['text'] = relativize(r['text'], work)
    if (collab.changed_paths(work)
            or collab.git(work, 'rev-parse', 'HEAD').stdout.strip() != parent_head):
        raise collab.Blocked('A worker changed repository state; stop and inspect')
    if all(r['status'] != 'done' for r in results.values()):
        quota = any(r['status'] == 'quota' for r in results.values())
        raise collab.Blocked(('usage-limit: ' if quota else '') + 'every sub-task failed: '
                             + ' / '.join(r['text'][:120] for r in results.values()))

    head = current_head(head, on)
    board.step('integrate', agent=head, detail=f'{head} 헤드가 취합·검증·보완·평가')
    t0 = time.monotonic()
    prior_integration = stage_cache('integrate')
    if prior_integration and prior_integration.get('status') == 'done':
        outcome = (prior_integration['status'], prior_integration['body'],
                   prior_integration['judged_by'])
        head = prior_integration.get('head', head)
    else:
        with collab.live_step('integrate'):
            outcome, head = head_step(
                lambda h: orchestrator.integrate(analysis_root, task, h, plan, results,
                                                 fallback=roles['fallback']), head, on)
        if outcome[0] == 'done':
            persist_stage('integrate', {'status': outcome[0], 'body': outcome[1],
                                         'judged_by': outcome[2], 'head': head})
        seconds = round(time.monotonic() - t0, 1)
        board.record('usage', {'ts': stamp(), 'task': task['id'], 'member': outcome[2], 'role': 'integrate',
                               'status': outcome[0], 'seconds': seconds})
        evaluation.record(board, evaluation.objective(task, plan.get('difficulty', 'normal'),
                          evaluation.identity(outcome[2], orchestrator.MODELS, agent_registry.catalog()),
                          'execution', outcome[0], seconds, 'integrate'))
    if outcome[0] == 'done':
        body = outcome[1]
        board.set_output('integrate', '\n'.join(
            [f'판정: {pipeline.VERDICT_KO[body["verdict"]]} ({body["verdict"]})'
             + (f' · 판정자 {outcome[2]}(대체)' if outcome[2] != head else '')]
            + [f'보완: {f}' for f in body['fixes']]), label=body['verdict'])
        board.set_meta(integration={'verdict': body['verdict'], 'judged_by': outcome[2], 'final': body['final'],
                                    'fixes': body['fixes'], 'reasons': body['reasons'], 'next': body['next']},
                       scores=body['scores'])
        for entry in orchestrator.score_records(task, outcome, results, plan, outcome[2]):
            board.record('scores', entry)
        evaluation.collect_downward(board, task, plan, outcome, results, orchestrator.MODELS,
                                    agent_registry.catalog(), 'integrate')
        LAST_ANSWER.update(final=body['final'], verdict=body['verdict'], head=outcome[2], mode='split',
                           brief=body.get('brief') or [])
    else:
        board.set_output('integrate', f'미수행: {outcome[1]}', label=outcome[0])
        board.event('integrate_' + outcome[0], str(outcome[1]), task=task['id'], agent=head,
                    level='warn', urgent=True)
        LAST_ANSWER.update(final=f'헤드 취합 미수행: {outcome[1]}', verdict=outcome[0], head=head, mode='split')
    head = current_head(head, on)
    prior_verification = stage_cache('verification')
    if prior_verification and prior_verification.get('completed') and 'outcome' in prior_verification:
        rounds = prior_verification['rounds']
        outcome = tuple(prior_verification['outcome'])
        LAST_ANSWER.update(prior_verification.get('last_answer') or {})
    else:
        rounds = verify_rounds(analysis_root, task, head, workers, on, plan, results, outcome, roles,
                               started, finished, resumed=prior_verification,
                               plan_status=plan_status)
        checkpoint()
        head = current_head(head, on)
        outcome = rounds.pop() if rounds and isinstance(rounds[-1], tuple) else outcome
        if outcome[0] == 'done':
            LAST_ANSWER.update(final=outcome[1]['final'], verdict=outcome[1]['verdict'], head=outcome[2],
                               brief=outcome[1].get('brief') or [])
        # Final verification result supersedes the last complete-round marker.
        persist_stage('verification', {'completed': True, 'rounds': rounds,
                                        'outcome': list(outcome),
                                        'last_answer': dict(LAST_ANSWER)})
    board.set_meta(rounds=rounds)
    if plan.get('difficulty') == 'hard' and outcome[0] == 'done' and eval_directory is not None:
        checkpoint()
        run_peer_evaluation(analysis_root, task, plan, plan_head, outcome, results, rounds)
        checkpoint()
    if (collab.changed_paths(work)
            or collab.git(work, 'rev-parse', 'HEAD').stdout.strip() != parent_head):
        raise collab.Blocked('Unexpected changes during AI review')
    catch_up(work, task, parent_head)
    APPLIED.clear()
    verified = [r for r in rounds if 'pass' in r]
    external_write = source_root is not None and bool(SOURCE_TARGET.get('write'))
    if source_root is not None and applier.wanted(task) and not external_write:
        APPLIED.update(status='skipped', files=[],
                       note=f'외부 GitHub 저장소는 소스 분석 전용(읽기 전용): {SOURCE_TARGET.get("repo", "")} — '
                            '왼쪽 프로젝트 메뉴에서 쓰기를 켜면 자동 적용됨', summary='')
    if ((source_root is None or external_write) and applier.wanted(task) and outcome[0] == 'done'
            and outcome[1].get('verdict') == 'approve' and plan.get('mode') != 'direct'):
        board.add_steps(['apply'], before='publish', meta=[{'kind': 'head', 'assignee': head,
                                                           'title': '자동 적용·테스트'}])
        if head not in ('claude', 'gpt'):
            APPLIED.update(status='skipped', files=[], note='Selected head has no write-capable CLI adapter', summary='')
            board.mark('apply', 'skipped')
        elif verified and not verified[-1]['pass']:
            APPLIED.update(status='skipped', files=[], note='검증 기준 미달이라 적용하지 않음', summary='')
            board.mark('apply', 'skipped')
        else:
            board.mark('apply', 'running', agent_state='working')
            t0 = time.monotonic()
            with collab.live_step('apply'):
                if external_write:
                    APPLIED.update(applier.apply_external(
                        source_root, task, head, outcome[1]['final'], SOURCE_TARGET['repo'],
                        SOURCE_TARGET['branch'], identity_from=work,
                        model=orchestrator.MODELS.get(head),
                        effort=orchestrator.EFFORT.get(head, 'medium'),
                        **({'pusher': local_pusher(SOURCE_TARGET['repo'])} if SOURCE_TARGET.get('local') else {})))
                else:
                    APPLIED.update(applier.apply_final(work, task, head, outcome[1]['final'],
                                                       model=orchestrator.MODELS.get(head),
                                                       effort=orchestrator.EFFORT.get(head, 'medium')))
            seconds = round(time.monotonic() - t0, 1)
            board.record('usage', {'ts': stamp(), 'task': task['id'], 'member': head, 'role': 'apply',
                                   'status': APPLIED['status'], 'seconds': seconds})
            evaluation.record(board, evaluation.objective(task, plan.get('difficulty', 'normal'),
                              evaluation.identity(head, orchestrator.MODELS, agent_registry.catalog()),
                              'execution', 'done' if APPLIED['status'] == 'applied' else APPLIED['status'],
                              seconds, 'apply', check_runs=APPLIED.get('check_runs'),
                              checks_passed=APPLIED.get('checks_passed'), reworks=APPLIED.get('reworks')))
            board.mark('apply', 'failed' if APPLIED['status'] == 'discarded' else 'done', agent_state='idle')
        board.set_output('apply', '\n'.join([APPLIED['note']] + [f'- {f}' for f in APPLIED['files']]
                                             + ([APPLIED['summary'][:1500]] if APPLIED.get('summary') else [])),
                         label=APPLIED['status'])
        board.set_meta(applied={k: APPLIED[k] for k in ('status', 'files', 'note')})
    board.step('publish', detail='보고서 커밋·검사·푸시')
    text = orchestrator.report(task, parent_head, head, plan, plan_status, results, outcome, stamp(),
                               rounds=rounds)
    if APPLIED:
        text += ('\n\n## 자동 적용\n\n- 결과: ' + APPLIED['status'] + ' — ' + APPLIED['note'] + '\n'
                 + ''.join(f'- 파일: `{f}`\n' for f in APPLIED['files']))
    if len(text) > ROLES_REPORT_LIMIT:
        raise collab.Blocked('Collaboration result exceeds safe report size')
    if any(p.search(text) for p in SECRET_PATTERNS):
        raise collab.Blocked('Report may contain credentials; refusing to save or publish')
    return text


class Tee:
    """Copy console output into a daily log file, masking credentials."""
    def __init__(self, stream, log_file):
        self.stream, self.log_file = stream, log_file

    def write(self, text):
        self.stream.write(text)
        try:
            self.log_file.write(collab.mask_secrets(text))
            self.log_file.flush()
        except (OSError, ValueError):
            pass
        return len(text)

    def flush(self):
        self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


def log_dir() -> Path:
    override = os.environ.get('AI_MEM_LOG_DIR')
    if override:
        return Path(override)
    return collab.BASE / collab.LOG_DIR   # <repo>/logs (gitignored)


def start_log() -> Path | None:
    """runner_<PC>_<date>.log next to the test logs; never inside the checkout."""
    try:
        folder = log_dir()
        folder.mkdir(parents=True, exist_ok=True)
        host = re.sub(r'[^A-Za-z0-9_-]', '', os.environ.get('COMPUTERNAME', '') or
                      __import__('socket').gethostname())[:32] or 'pc'
        path = folder / f'runner_{host}_{datetime.now():%Y%m%d}.log'
        handle = path.open('a', encoding='utf-8')
        handle.write(f'\n===== Runner start {stamp()} =====\n')
        sys.stdout = Tee(sys.stdout, handle)
        sys.stderr = Tee(sys.stderr, handle)
        return path
    except OSError as exc:
        print('[WARN] Runner log file unavailable:', exc, file=sys.stderr)
        return None


def run_once(root: Path, dry_run: bool = False, gemini_only: bool = False,
             failed: dict[str, str] | None = None, state: Path | None = None) -> int:
    if dry_run:
        collab.check_remote(root)
        pending = ready_tasks(root, gemini_only=gemini_only)
        print(f'DRY RUN: {len(pending)} approved report-only task(s); no fetch, CLI call, or write')
        return len(pending)
    head = sync_root(root)
    if state is not None and commit_project_changes(root, state):
        head = collab.git(root, 'rev-parse', 'HEAD').stdout.strip()
    if state is not None and ingest_inbox(root, state):
        head = collab.git(root, 'rev-parse', 'HEAD').stdout.strip()
    pending = ready_tasks(root, gemini_only=gemini_only)
    suffix = ' | mode=gemini-only' if gemini_only else ''
    print(f'CHECK {datetime.now().astimezone().isoformat(timespec="seconds")} | main={head[:12]} | approved={len(pending)}{suffix}', flush=True)
    board.runner_state('running' if pending else 'idle', main=head, pending=len(pending),
                       detail=f'승인 대기 작업 {len(pending)}건')
    retry_ids = control.take_retries(ctl_dir())
    EXPLICIT_RETRIES.clear()
    EXPLICIT_RETRIES.update(retry_ids)
    if failed is not None and retry_ids:
        for k in [k for k in failed if k.split(':')[0] in retry_ids]:
            failed.pop(k)
            RETRIES.pop(k, None)
            QUOTA_WAITS.pop(k, None)
        save_failed(root, failed)
        print('RETRY requested on dashboard:', ', '.join(retry_ids), flush=True)
    if pending and failed is not None and STARTED_CODE[0] and code_version(root) not in ('', STARTED_CODE[0]):
        # sync just brought new Runner code: restart first so the task runs on it, not on stale code.
        print(f'RESTART {stamp()}: Runner code updated before task start', flush=True)
        board.event('runner_restart', '새 Runner 코드 → 작업 시작 전 재시작', level='info', urgent=True)
        raise CodeUpdated()
    for task in pending:
        if failed is None:  # once mode: stop on the first problem, as before
            execute_task(root, task, gemini_only=gemini_only)
            continue
        key = task_key(task)
        if key not in failed and control.cancel_requested(ctl_dir(), task['id']):
            failed[key] = f'{stamp()} 대표가 중지함 (cancel, 시작 전)'
            save_failed(root, failed)
            control.clear_cancel(ctl_dir(), task['id'])
            if task.get('request'):
                inbox.log(ctl_dir(), {'kind': 'cancelled', 'request': task['request'],
                                      'task': task['id']})
            board.event('task_cancelled', '시작 전 중지', task=task['id'], level='warn', urgent=True)
            continue
        if key in failed:
            print(f'SKIP {task["id"]}: failed earlier ({failed[key]}); '
                  'edit or re-approve the task to retry', flush=True)
            continue
        stop = threading.Event()
        LIVE.update(task=task['id'], cancel=False, restart=False, head_step=False, head=None)
        watcher = threading.Thread(target=control_watch, args=(task['id'], stop), daemon=True)
        watcher.start()
        try:
            execute_task(root, task, gemini_only=gemini_only)
            control.clear_head(ctl_dir(), task['id'])
        except TaskAlreadyClaimed as exc:
            # Keep this local Runner from polling the same remote claim again.
            # An explicit new approved task ID is required to run a fresh attempt.
            failed[key] = f'{stamp()} 이미 다른 Runner가 선점·실행한 작업 (중복 재실행 차단)'
            save_failed(root, failed)
            print(f'[TASK SKIPPED] {task["id"]}: remote claim already exists', flush=True)
            continue
        except (collab.Blocked, OSError, ValueError) as exc:
            if isinstance(exc, control.Cancelled) or LIVE['cancel']:
                board.end_task('cancelled', '대표가 중지함')
                failed[key] = f'{stamp()} 대표가 중지함 (cancel)'
                save_failed(root, failed)
                control.clear_cancel(ctl_dir(), task['id'])
                if task.get('request'):
                    inbox.log(ctl_dir(), {'kind': 'cancelled', 'request': task['request'],
                                          'task': task['id']})
                print(f'[TASK CANCELLED] {task["id"]}', file=sys.stderr, flush=True)
                continue
            if is_quota_error(exc):
                QUOTA_WAITS[key] = QUOTA_WAITS.get(key, 0) + 1
                if QUOTA_WAITS[key] < MAX_QUOTA_WAITS:
                    board.end_task('quota_wait', f'{QUOTA_WAITS[key]}/{MAX_QUOTA_WAITS}회째 한도 대기: {exc}')
                    raise  # cycle-level wait; the task itself is not at fault
                # Stop the endless loop the CEO saw on 2026-11-17: show why, wait for "다시 시도".
                reason = f'사용 한도 대기 {MAX_QUOTA_WAITS}회 반복으로 멈춤 (quota): {exc}'
                board.end_task('failed', reason)
                failed[key] = f'{stamp()} {collab.mask_secrets(reason)[:300]}'
                save_failed(root, failed)
                QUOTA_WAITS.pop(key, None)
                print(f'[TASK FAILED] {task["id"]}: {collab.mask_secrets(reason)[:400]}', file=sys.stderr, flush=True)
                continue
            if is_transient(exc) and RETRIES.get(key, 0) < MAX_TRANSIENT_RETRIES:
                RETRIES[key] = RETRIES.get(key, 0) + 1
                board.end_task('retry', str(exc))
                print(f'[TASK RETRY {RETRIES[key]}/{MAX_TRANSIENT_RETRIES}] {task["id"]}: '
                      f'{collab.mask_secrets(str(exc))[:300]} (PC·네트워크 일시 오류, 다음 확인 때 다시 실행)',
                      file=sys.stderr, flush=True)
                continue
            board.end_task('failed', str(exc))
            failed[key] = f'{stamp()} {collab.mask_secrets(str(exc))[:300]}'
            save_failed(root, failed)
            print(f'[TASK FAILED] {task["id"]}: {collab.mask_secrets(str(exc))[:500]}',
                  file=sys.stderr, flush=True)
        finally:
            stop.set()
            LIVE.update(task=None, cancel=False, restart=False, head_step=False, head=None)
    EXPLICIT_RETRIES.clear()
    return len(pending)


CODE_PATH = 'tools/ai-collab'
RESTART_CODE = 3   # AI-Mem.bat restarts at once (git pull + fresh Python) on this exit code


def code_version(root: Path) -> str:
    """Hash of the Runner's own code only. Reports and task files live under the
    same folder but must not trigger a restart (every publish adds a report)."""
    cp = collab.git(root, 'ls-tree', 'HEAD', f'{CODE_PATH}/', check=False)
    if cp.returncode:
        return ''
    lines = [x for x in cp.stdout.splitlines()
             if x.rsplit('/', 1)[-1] not in ('reports', 'tasks')]
    launcher = collab.git(root, 'ls-tree', 'HEAD', 'AI-Mem.bat', check=False).stdout.strip()
    return hashlib.sha256(('\n'.join(lines) + launcher).encode('utf-8')).hexdigest()[:16]


def relativize(text: str, work: Path) -> str:
    """Strip the temporary clone location (file:///C:/Users/.../checkout/) from AI output."""
    base = str(work.resolve())
    for variant in {base, base.replace('\\', '/')}:
        text = text.replace('file:///' + variant.lstrip('/') + '/', '').replace(variant + os.sep, '')
        text = text.replace(variant + '/', '')
    return text


class CodeUpdated(Exception):
    pass


STARTED_CODE = ['']   # code hash the running process loaded (set by watch)


def stop_requested(stop_file: Path | None) -> bool:
    return bool(stop_file and stop_file.exists())


def wait_or_stop(seconds: float, stop_file: Path | None, sleep=time.sleep,
                 wake_file: Path | None = None) -> bool:
    """Sleep in 0.25 s steps; True as soon as a stop request appears. A wake
    file (a new chat request) ends the wait early so it starts at once."""
    if stop_file is None and wake_file is None:
        sleep(seconds)
        return False
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if stop_requested(stop_file):
            return True
        if wake_file is not None and wake_file.exists():
            try:
                wake_file.unlink()
            except OSError:
                pass
            return False
        sleep(min(0.25, max(0.0, end - time.monotonic())))
    return stop_requested(stop_file)


def watch(root: Path, interval: int, gemini_only: bool = False,
          sleep=time.sleep, max_cycles: int | None = None,
          stop_file: Path | None = None, state: Path | None = None) -> None:
    """Keep watching after errors: one bad cycle or task must not stop the Runner.
    With stop_file, stop between cycles once the dashboard window is closed
    (a running task always finishes first)."""
    failed = load_failed(root)
    errors = 0
    cycles = 0
    started_code = code_version(root)
    STARTED_CODE[0] = started_code
    while max_cycles is None or cycles < max_cycles:
        cycles += 1
        wait = interval
        try:
            run_once(root, gemini_only=gemini_only, failed=failed, state=state)
            errors = 0
            if started_code and code_version(root) not in ('', started_code):
                # main brought new Runner code: restart between cycles so it is used.
                print(f'RESTART {stamp()}: Runner code updated on main', flush=True)
                board.event('runner_restart', 'main에 새 Runner 코드 → 자동 재시작', level='info',
                            urgent=True)
                raise CodeUpdated()
            board.runner_state('idle', detail='다음 확인 대기',
                               next_check=time.time() + wait)
        except (collab.Blocked, OSError, ValueError) as exc:
            message = collab.mask_secrets(str(exc))[:500]
            if is_quota_error(exc):
                wait = max(interval, QUOTA_WAIT_SECONDS)
                print(f'[QUOTA WAIT] {stamp()} {message} | retry in {wait}s',
                      file=sys.stderr, flush=True)
                board.runner_state('quota_wait', detail=message, next_check=time.time() + wait)
                board.event('quota_wait', message, level='warn', urgent=True)
            else:
                errors += 1
                wait = min(interval * 2 ** (errors - 1), MAX_BACKOFF_SECONDS)
                print(f'[CYCLE ERROR {errors}] {stamp()} {message} | retry in {wait}s',
                      file=sys.stderr, flush=True)
                board.runner_state('backoff', detail=message, next_check=time.time() + wait)
                board.event('cycle_error', f'#{errors} {message}', level='error', urgent=True)
        board.flush(force=True)
        if max_cycles is not None and cycles >= max_cycles:
            break
        if wait_or_stop(wait, stop_file, sleep, wake_file=(state / 'wake') if state else None):
            print(f'STOP {stamp()}: dashboard window closed', flush=True)
            board.event('runner_stop', '상태판 창이 닫혀 Runner를 종료함', level='warn', urgent=True)
            return


@contextmanager
def single_instance(root: Path):
    """OS-released lock, outside the checkout, to prevent duplicate local runners."""
    identity = hashlib.sha256(str(root.resolve()).lower().encode('utf-8')).hexdigest()[:20]
    path = root / collab.WORK_DIR / 'runner.lock'
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as lock_file:
        lock_file.seek(0)
        lock_file.write(b'0')
        lock_file.flush()
        lock_file.seek(0)
        if os.name == 'nt':
            import msvcrt
            try:
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise collab.Blocked('Another Runner already holds the local lock') from exc
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise collab.Blocked('Another Runner already holds the local lock') from exc
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Approved AI-Mem task runner (Claude/Gemini)')
    parser.add_argument('mode', choices=('once', 'watch'))
    parser.add_argument('--interval', type=int, default=120, help='Watch interval, seconds (>=60)')
    parser.add_argument('--dry-run', action='store_true', help='Report queue only')
    parser.add_argument('--gemini-only', action='store_true', help='Run Gemini-assigned tasks without Claude')
    parser.add_argument('--no-status-publish', action='store_true',
                        help='Keep status local; do not mirror to the runner-status branch')
    parser.add_argument('--stop-with-dashboard', action='store_true',
                        help='Exit between cycles when the dashboard window is closed')
    parser.add_argument('--mirror-dir', default=os.environ.get('AI_MEM_STATUS_MIRROR', ''),
                        help='Synced folder (Google Drive for desktop) for status.txt/history.csv')
    args = parser.parse_args(argv)
    if args.interval < 60 or (args.dry_run and args.mode == 'watch'):
        parser.error('Watch interval must be >=60; dry-run is supported only with once')
    try:
        with single_instance(collab.BASE):
            collab.load_local_secrets()  # local-only keys; never committed or mirrored
            if args.mode == 'once':
                run_once(collab.BASE, dry_run=args.dry_run, gemini_only=args.gemini_only)
            else:
                global board
                log_path = start_log()
                if log_path:
                    print(f'Log: {log_path}', flush=True)
                board = status_board.StatusBoard(
                    collab.BASE, mode='gemini-only' if args.gemini_only else 'normal',
                    interval=args.interval, publish=not args.no_status_publish,
                    mirror_dir=Path(args.mirror_dir) if args.mirror_dir else None,
                    available={'gpt': bool(pipeline.resolve_codex()),
                               'exaone': False})
                board.event('runner_start', f'interval={args.interval}s', urgent=True)
                collab.LIVE_HOOK = board.live   # ② shows each AI's progress lines as they arrive
                install_usage_hooks(board)
                stop_file = None
                if args.stop_with_dashboard:
                    stop_file = status_board.state_dir(collab.BASE) / status_board.STOP_FILE
                    stop_file.parent.mkdir(parents=True, exist_ok=True)
                    stop_file.unlink(missing_ok=True)  # ignore a request left from last time
                try:
                    watch(collab.BASE, args.interval, gemini_only=args.gemini_only,
                          stop_file=stop_file, state=board.dir)
                except CodeUpdated:
                    return RESTART_CODE
                finally:
                    board.runner_state('stopped', detail='Runner 종료')
                    board.event('runner_stop', level='warn', urgent=True)
        return 0
    except (collab.Blocked, OSError, ValueError) as exc:
        print('[BLOCKED]', str(exc), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print('Runner stopped by user.')
        return 130


if __name__ == '__main__':
    sys.exit(main())
