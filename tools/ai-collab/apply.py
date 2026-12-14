"""Automatic apply step (CEO approval 2026-11-17 15:29: "자동화 승인").

After the cross-verification passes, the head's implementer edits files in the
Runner's throw-away clone. Nothing reaches GitHub unless:
  * every changed path is inside APPLY_SCOPE and outside APPLY_DENY,
  * no change looks like a credential,
  * the python unit tests pass (one repair attempt with the failure output),
  * the normal publish checks pass again (scope, fresh origin, no force push).
On any failure the edits are discarded and only the report is published.
The user's own checkout is never written by an AI.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import collab

APPLY_SCOPE = ('tools/ai-collab/', 'projects/conductor-pilot-01/')
APPLY_DENY = ('tools/ai-collab/tasks/', 'tools/ai-collab/reports/', 'tools/ai-collab/inbox/',
              'tools/ai-collab/projects.json')   # the CEO's menu checkboxes, never an AI edit
DENY_WORDS = ('secret', '.env', 'token', 'credential')
MAX_FILES = 25
APPLY_TIMEOUT = 1500
TEST_TIMEOUT = 600


def path_allowed(path: str) -> bool:
    p = path.replace('\\', '/')
    if '..' in p.split('/') or p.startswith('/'):
        return False
    if not p.startswith(APPLY_SCOPE) or p.startswith(APPLY_DENY):
        return False
    return not any(w in p.lower() for w in DENY_WORDS)


def wanted(task: dict) -> bool:
    return bool(task.get('apply'))


def prompt_for(task: dict, final: str, extra: str = '', scope: str = '') -> str:
    return (
        f'AI-Mem 승인 작업 {task["id"]}의 자동 적용 단계입니다. 아래 "최종 결과"는 헤드 취합과 교차 검증을 통과했습니다.\n'
        f'원래 지시: {task["goal"]}\n\n최종 결과:\n{final[:12000]}\n\n'
        '할 일: 최종 결과를 이 저장소 파일에 직접 반영하세요.\n'
        + (scope if scope else
           f'- 수정 가능 범위: {", ".join(APPLY_SCOPE)} 아래 파일만. '
           f'{", ".join(APPLY_DENY)} 와 비밀값·.env 관련 파일은 수정 금지.\n')
        + f'- 최대 {MAX_FILES}개 파일. 기존 테스트를 지우거나 약하게 만들지 말고, 바뀐 동작에는 테스트를 추가하세요.\n'
        '- git commit/push, 패키지 설치, 네트워크 접근, 파일 삭제 대량 실행 금지. 커밋은 Runner가 검사 후 합니다.\n'
        '- 반영할 파일 변경이 없다고 판단되면 아무것도 바꾸지 마세요. 질문·조사·아이디어·분석 요청처럼 '
        '답이 곧 결과인 지시는 파일을 만들거나 바꾸지 마세요(결과는 보고서로 게시됨).\n'
        '- 마지막에 바꾼 파일과 이유를 짧게 요약하세요.'
        + (f'\n\n이전 시도 테스트 실패 출력(이것을 고치세요):\n{extra[-4000:]}' if extra else ''))


def run_implementer(work: Path, member: str, prompt: str, model: str | None, effort: str) -> str:
    """Write-capable CLI call confined to the throw-away clone."""
    env = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'}
    if member == 'claude':
        cmd = ['claude', '-p', prompt, '--permission-mode', 'acceptEdits', '--output-format', 'json',
               '--max-turns', '80', '--disallowedTools', 'Bash', 'WebFetch', 'WebSearch']
        if model and collab.model_allowed('claude', model):
            cmd[cmd.index('--max-turns'):cmd.index('--max-turns')] = ['--model', model]
        try:
            cp = subprocess.run(cmd, cwd=work, capture_output=True, text=True, encoding='utf-8',
                                errors='replace', timeout=APPLY_TIMEOUT, env=env)
        except subprocess.TimeoutExpired as exc:
            raise collab.Blocked('implementer timed out') from exc
        if cp.returncode:
            raise collab.Blocked('claude implementer failed: ' + collab.describe_cli_failure(cp.stdout, cp.stderr))
        return collab.parse_headless_response('claude', cp.stdout, cp.stderr)
    if member == 'gpt':
        import pipeline
        exe = pipeline.resolve_codex()
        if not exe:
            raise collab.Blocked('codex CLI not found')
        with tempfile.TemporaryDirectory(prefix='apply-', dir=collab.local_dir('tmp')) as tmp:
            out = Path(tmp) / 'answer.txt'
            # workspace-write is limited to this clone; codex keeps network off in this sandbox.
            cmd = [exe, 'exec', '-s', 'workspace-write', '-C', str(work), '--ephemeral', '--color', 'never',
                   '-c', f'model_reasoning_effort="{effort if effort in collab.EFFORTS else "medium"}"']
            if model and collab.model_allowed('gpt', model):
                cmd += ['-m', model]
            cmd += ['-o', str(out), '-']
            try:
                cp = subprocess.run(cmd, input=prompt.encode('utf-8'), capture_output=True,
                                    timeout=APPLY_TIMEOUT, env=env)
            except subprocess.TimeoutExpired as exc:
                raise collab.Blocked('implementer timed out') from exc
            text = out.read_text('utf-8', errors='replace') if out.exists() else ''
            if cp.returncode and not text:
                raise collab.Blocked(f'codex implementer failed (exit {cp.returncode})')
            return text
    raise collab.Blocked(f'no implementer for {member}')


def run_tests(work: Path) -> tuple[bool, str]:
    cmd = [sys.executable, '-m', 'unittest', 'discover', '-s', 'tools/ai-collab/tests', '-p', 'test_*.py']
    try:
        cp = subprocess.run(cmd, cwd=work, capture_output=True, text=True, encoding='utf-8', errors='replace',
                            timeout=TEST_TIMEOUT, env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
    except subprocess.TimeoutExpired:
        return False, 'tests timed out'
    tail = collab.mask_secrets((cp.stdout + '\n' + cp.stderr)[-6000:])
    return cp.returncode == 0, tail


def discard(work: Path) -> None:
    collab.git(work, 'checkout', '--', '.', check=False)
    collab.git(work, 'clean', '-fdq', check=False)


def external_path_allowed(path: str) -> bool:
    """Write-enabled external project: the whole repository except Git internals and secrets."""
    p = path.replace('\\', '/')
    parts = p.split('/')
    if '..' in parts or '.git' in parts or p.startswith('/') or not p:
        return False
    return not any(w in p.lower() for w in DENY_WORDS)


def check_changes(work: Path, allowed=path_allowed) -> list[str]:
    changed = sorted(collab.changed_paths(work))
    bad = [p for p in changed if not allowed(p)]
    if bad:
        raise collab.Blocked('scope: ' + ', '.join(bad[:5]))
    if len(changed) > MAX_FILES:
        raise collab.Blocked(f'too many files changed ({len(changed)})')
    diff = collab.git(work, 'diff', check=False).stdout
    for rel in changed:   # untracked files are not in `git diff`
        try:
            diff += (work / rel).read_text('utf-8', errors='replace')
        except OSError:
            pass
    if collab.SECRET_RE.search(diff):
        raise collab.Blocked('change looks like a credential')
    return changed


def apply_final(work: Path, task: dict, member: str, final: str, model: str | None = None,
                effort: str = 'medium', implementer=run_implementer, tester=run_tests) -> dict:
    """Returns {'status': applied|none|discarded|skipped, 'files': [...], 'note': str, 'summary': str}."""
    summary, extra = '', ''
    checks = {'check_runs': 0, 'checks_passed': 0, 'reworks': 0}
    for attempt in (1, 2):
        checks['reworks'] = attempt - 1
        try:
            summary = implementer(work, member, prompt_for(task, final, extra), model, effort)
            files = check_changes(work)
        except collab.Blocked as exc:
            discard(work)
            return {**checks, 'status': 'discarded', 'files': [], 'note': f'적용 취소: {exc}', 'summary': summary}
        if not files:
            return {**checks, 'status': 'none', 'files': [], 'note': '반영할 파일 변경 없음', 'summary': summary}
        ok, out = tester(work)
        checks['check_runs'] += 1
        checks['checks_passed'] += int(ok)
        if ok:
            return {**checks, 'status': 'applied', 'files': files, 'note': f'테스트 통과 ({attempt}회차)', 'summary': summary}
        extra = out
    discard(work)
    return {**checks, 'status': 'discarded', 'files': [], 'note': '테스트 2회 실패로 변경 취소', 'summary': summary + '\n' + extra[-1500:]}


def publish_task(task: dict, files: list[str]) -> dict:
    """Task copy whose allowed_files/checks cover the applied files (publish re-validates)."""
    out = json.loads(json.dumps(task))
    out['allowed_files'] = sorted(set(out['allowed_files']) | set(files))
    if any(f.startswith('tools/ai-collab/') and f.endswith('.py') for f in files):
        out['checks'] = sorted(set(out.get('checks', [])) | {'python-unit'})
    return out


# ---------------------------------------------------------------------------
# Write-enabled external projects (CEO 2026-11-30: project menu "쓰기" checkbox,
# confirmed by a dialog; no branch restriction requested).
def external_checks(work: Path, files: list[str]) -> tuple[bool, str]:
    """Generic checks for a repository without AI-Mem's test suite: syntax of changed
    Python / JSON / JavaScript files. A repository's own tests are not run here."""
    import shutil as _shutil
    problems, done = [], []
    node = _shutil.which('node')
    for rel in files:
        path = work / rel
        if not path.is_file():
            continue            # deleted file
        low = rel.lower()
        try:
            if low.endswith('.py'):
                compile(path.read_text('utf-8'), rel, 'exec')   # syntax only, writes no .pyc
                done.append(rel)
            elif low.endswith('.json'):
                json.loads(path.read_text('utf-8'))
                done.append(rel)
            elif low.endswith(('.js', '.mjs', '.cjs')) and node:
                cp = subprocess.run([node, '--check', str(path)], capture_output=True, text=True,
                                    encoding='utf-8', errors='replace', timeout=60)
                if cp.returncode:
                    problems.append(f'{rel}: {cp.stderr.strip()[-300:]}')
                else:
                    done.append(rel)
        except (SyntaxError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
            problems.append(f'{rel}: {str(exc)[-300:]}')
    if problems:
        return False, collab.mask_secrets('\n'.join(problems))
    return True, (f'문법 검사 {len(done)}개 파일 통과' if done else '문법 검사 대상 없음(HTML·문서 등)')


def push_branch(work: Path, branch: str, staged: set[str], attempts: int = 3) -> str:
    """Push one commit to `branch` of the external repository. No force push; if the
    branch moved meanwhile, replay our commit when none of our files changed there."""
    pushed = None
    for attempt in range(attempts):
        pushed = collab.git(work, 'push', 'origin', f'HEAD:refs/heads/{branch}', check=False)
        if pushed.returncode == 0:
            return collab.git(work, 'rev-parse', 'HEAD').stdout.strip()
        if attempt == attempts - 1:
            break
        base = collab.git(work, 'rev-parse', 'HEAD~1').stdout.strip()
        collab.git(work, 'fetch', '--quiet', '--depth', '50', 'origin', branch)
        remote = collab.git(work, 'rev-parse', 'FETCH_HEAD').stdout.strip()
        if remote == base:
            break               # rejected for another reason (auth, protection): do not loop
        changed = set(filter(None, collab.git(work, 'diff', '--name-only', '-z', base, remote,
                                              check=False).stdout.split('\x00')))
        overlap = staged & changed
        if overlap:
            raise collab.Blocked(f'{branch} changed the same files meanwhile: ' + ', '.join(sorted(overlap)[:5]))
        rebased = collab.git(work, 'rebase', '--quiet', '--onto', remote, base, check=False)
        if rebased.returncode:
            collab.git(work, 'rebase', '--abort', check=False)
            raise collab.Blocked('cannot replay the commit on the new ' + branch)
    raise collab.Blocked(f'push to {branch} failed: ' + collab.mask_secrets((pushed.stderr if pushed else '').strip())[-300:])


def apply_external(src: Path, task: dict, member: str, final: str, repo: str, branch: str,
                   identity_from: Path | None = None, model: str | None = None, effort: str = 'medium',
                   implementer=run_implementer, tester=external_checks, pusher=push_branch) -> dict:
    """Apply the verified result to a write-enabled external repository and push its branch.
    Returns the same shape as apply_final plus 'external' (repo) and 'commit'."""
    scope = (f'- 대상 저장소: {repo} ({branch} 브랜치). 저장소 안의 필요한 파일만 수정. '
             '.git 폴더와 비밀값·.env·token·credential 관련 파일은 수정 금지.\n'
             '- 그 저장소의 AGENTS.md·CLAUDE.md·README 등 작업 규칙이 있으면 먼저 읽고 따르세요.\n')
    summary, extra = '', ''
    base = {'external': repo, 'branch': branch, 'check_runs': 0, 'checks_passed': 0, 'reworks': 0}
    for attempt in (1, 2):
        base['reworks'] = attempt - 1
        try:
            summary = implementer(src, member, prompt_for(task, final, extra, scope=scope), model, effort)
            files = check_changes(src, allowed=external_path_allowed)
        except collab.Blocked as exc:
            discard(src)
            return {**base, 'status': 'discarded', 'files': [], 'note': f'적용 취소: {exc}', 'summary': summary}
        if not files:
            return {**base, 'status': 'none', 'files': [], 'note': f'{repo}: 반영할 파일 변경 없음', 'summary': summary}
        ok, out = tester(src, files)
        base['check_runs'] += 1
        base['checks_passed'] += int(ok)
        if ok:
            break
        extra = out
    else:
        discard(src)
        return {**base, 'status': 'discarded', 'files': [], 'note': f'{repo}: 문법 검사 2회 실패로 변경 취소',
                'summary': summary + '\n' + extra[-1500:]}
    try:
        if identity_from is not None:
            for key in ('user.name', 'user.email'):
                got = collab.git(identity_from, 'config', '--get', key, check=False)
                if got.returncode == 0 and got.stdout.strip():
                    collab.git(src, 'config', key, got.stdout.strip())
        collab.git(src, 'add', '-A', '--', *files)
        staged = set(filter(None, collab.git(src, 'diff', '--cached', '--name-only', '-z').stdout.split('\x00')))
        bad = [p for p in staged if not external_path_allowed(p)]
        if bad or not staged:
            raise collab.Blocked('staged files escaped scope' if bad else 'no staged changes')
        collab.git(src, 'commit', '-q', '-m', f'ai-commander: {task["id"]} ({member})')
        sha = pusher(src, branch, staged)
    except collab.Blocked as exc:
        return {**base, 'status': 'discarded', 'files': [], 'note': f'{repo}@{branch} 커밋·푸시 실패: {exc}',
                'summary': summary}
    return {**base, 'status': 'applied', 'files': files, 'commit': sha,
            'note': f'{repo}@{branch} 커밋 {sha[:8]} 푸시 완료 · {out}', 'summary': summary}
