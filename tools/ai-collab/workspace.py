"""Local-first projects (requirements 5절 REPO-01..05, 2026-12-06).

Projects live in one workspace folder on this PC (default ~/AI-Commander/projects) as plain
local Git repositories. GitHub is optional: nothing is uploaded until the user picks a
project, sees the file list, and confirms; a new remote is private unless public is
separately allowed. Only this workspace is managed: no other disk, USB or personal folder
is put under Git. Existing folders/repositories are never overwritten.
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess

import collab

CONFIG = 'workspace.json'
DEFAULT_ROOT = Path.home() / 'AI-Commander' / 'projects'
NAME_RE = re.compile(r'^[A-Za-z0-9가-힣][A-Za-z0-9가-힣._-]{0,59}$')
PREFIX = 'local:'
MAX_FILE = 50 * 2**20          # larger files are "large original data": never committed/uploaded
GIT_TIMEOUT = 60
IDENTITY = ('AI Commander', 'ai-commander@localhost')
GITIGNORE = """# AI Commander default exclusions (REPO-05): secrets, keys, local data
.env
*.env
*.local.env
*.pem
*.key
*.p12
*.pfx
id_rsa*
id_ed25519*
credentials*.json
secrets*.json
*.sqlite
*.db
__pycache__/
node_modules/
.DS_Store
Thumbs.db
"""
SECRET_NAME_RE = re.compile(r'(^|/)(\.env|[^/]*\.(pem|key|p12|pfx)|id_(rsa|ed25519)[^/]*|credentials[^/]*\.json)$',
                            re.I)


class Refused(ValueError):
    """A request the workspace will not carry out (shown to the user as is)."""


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec='seconds')


def root(state: Path) -> Path:
    override = os.environ.get('AI_COMMANDER_WORKSPACE')
    if override:
        return Path(override)
    try:
        value = json.loads((state / CONFIG).read_text('utf-8')).get('root')
        if value:
            return Path(value)
    except (OSError, ValueError, AttributeError):
        pass
    return DEFAULT_ROOT


def git(cwd: Path, *args: str, timeout: int = GIT_TIMEOUT, check: bool = True) -> subprocess.CompletedProcess:
    cp = subprocess.run(['git', '-C', str(cwd), *args], capture_output=True, text=True, encoding='utf-8',
                        errors='replace', timeout=timeout, env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'})
    if check and cp.returncode:
        raise Refused(collab.mask_secrets((cp.stderr or cp.stdout).strip())[-300:] or f'git {args[0]} 실패')
    return cp


def valid_name(name: str) -> bool:
    return isinstance(name, str) and bool(NAME_RE.fullmatch(name)) and '..' not in name


def project_dir(state: Path, name: str) -> Path:
    if name.startswith(PREFIX):
        name = name[len(PREFIX):]
    if not valid_name(name):
        raise Refused('프로젝트 이름은 한글·영문·숫자와 . _ - 만, 60자 이하로 쓰세요.')
    base = root(state).resolve()
    path = (base / name).resolve()
    if path.parent != base:
        raise Refused('작업 공간 밖의 경로입니다.')
    return path


def ensure_root(state: Path) -> Path:
    base = root(state)
    base.mkdir(parents=True, exist_ok=True)
    return base


def info(path: Path) -> dict:
    out = {'name': PREFIX + path.name, 'title': path.name, 'path': str(path), 'local': True}
    try:
        out['branch'] = git(path, 'rev-parse', '--abbrev-ref', 'HEAD').stdout.strip()
        last = git(path, 'log', '-1', '--format=%h%x1f%cI%x1f%s', check=False).stdout.strip().split('\x1f')
        out['last'] = {'commit': last[0], 'time': last[1], 'subject': collab.mask_secrets(last[2])[:120]} \
            if len(last) == 3 else None
        out['commits'] = int(git(path, 'rev-list', '--count', 'HEAD', check=False).stdout.strip() or 0)
        out['dirty'] = bool(git(path, 'status', '--porcelain').stdout.strip())
        remote = git(path, 'remote', 'get-url', 'origin', check=False).stdout.strip()
        out['remote'] = collab.mask_secrets(re.sub(r'//[^@/]+@', '//', remote)) if remote else ''
    except (Refused, OSError, subprocess.SubprocessError) as exc:
        out['error'] = str(exc)[:160]
    return out


def list_projects(state: Path) -> list[dict]:
    base = root(state)
    if not base.is_dir():
        return []
    allowed = _config(state).get('write') or {}
    return [{**info(p), 'write': bool(allowed.get(p.name))} for p in sorted(base.iterdir(), key=lambda p: p.name.lower())
            if p.is_dir() and (p / '.git').exists() and valid_name(p.name)]


def find(state: Path, name: str) -> Path:
    path = project_dir(state, name)
    if not (path / '.git').exists():
        raise Refused('그런 로컬 프로젝트가 없습니다.')
    return path


def create(state: Path, name: str) -> dict:
    """New local project with its own Git history. An existing folder is never reused or
    overwritten (REPO-02), so a second 'create' with the same name is refused."""
    path = project_dir(state, name)
    if path.exists():
        raise Refused('같은 이름의 폴더가 이미 있습니다. 기존 프로젝트는 그대로 둡니다.')
    ensure_root(state)
    path.mkdir()
    try:
        git(path, 'init', '-q')
        git(path, 'symbolic-ref', 'HEAD', 'refs/heads/main')
        if not git(path, 'config', 'user.email', check=False).stdout.strip():
            git(path, 'config', 'user.name', IDENTITY[0])
            git(path, 'config', 'user.email', IDENTITY[1])
        (path / '.gitignore').write_text(GITIGNORE, 'utf-8')
        (path / 'README.md').write_text(f'# {path.name}\n\nAI커맨더 로컬 프로젝트 ({now_iso()[:10]} 생성)\n', 'utf-8')
        git(path, 'add', '.gitignore', 'README.md')
        git(path, 'commit', '-q', '-m', 'AI Commander: new local project')
    except Exception:
        # Only the folder this call just created is removed.
        import shutil
        shutil.rmtree(path, ignore_errors=True)
        raise
    grant_explorer(state)
    return info(path)


def grant_explorer(state: Path) -> None:
    """Show the workspace in the left explorer (read-only). Creating a project is the user's
    consent for this one folder; no other place is granted."""
    try:
        import explorer
        base = str(root(state))
        explorer.grant(state, base, [{'path': base, 'label': 'AI커맨더 작업 공간', 'kind': 'workspace'}])
    except Exception:   # noqa: BLE001  explorer is optional here
        pass


def history(state: Path, name: str, limit: int = 20) -> list[dict]:
    path = find(state, name)
    limit = max(1, min(100, int(limit)))
    cp = git(path, 'log', f'-{limit}', '--format=%h%x1f%cI%x1f%an%x1f%s', check=False)
    rows = []
    for line in cp.stdout.splitlines():
        parts = line.split('\x1f')
        if len(parts) == 4:
            rows.append({'commit': parts[0], 'time': parts[1], 'author': parts[2],
                         'subject': collab.mask_secrets(parts[3])[:200]})
    return rows


def pending_files(path: Path) -> list[str]:
    """Files git would add (new or changed), honouring .gitignore."""
    cp = git(path, 'status', '--porcelain', '-uall', '-z')
    out = []
    items = cp.stdout.split('\0')
    i = 0
    while i < len(items):
        entry = items[i]
        if len(entry) > 3:
            code, name = entry[:2], entry[3:]
            if code.startswith('R'):
                i += 1               # rename: next item is the old name
            if 'D' not in code:
                out.append(name)
        i += 1
    return out


def scan(path: Path, files: list[str]) -> list[dict]:
    """REPO-05: refuse secrets, keys and large original data before commit/upload."""
    problems = []
    for rel in files:
        full = path / rel
        if SECRET_NAME_RE.search(rel.replace('\\', '/')):
            problems.append({'file': rel, 'reason': '비밀키·인증 파일 이름'})
            continue
        try:
            size = full.stat().st_size
        except OSError:
            continue
        if size > MAX_FILE:
            problems.append({'file': rel, 'reason': f'50MB 초과 대형 파일 ({size // 2**20}MB)'})
            continue
        try:
            head = full.read_bytes()[:2 * 2**20]
        except OSError:
            continue
        if b'\0' not in head[:4096] and collab.SECRET_RE.search(head.decode('utf-8', errors='ignore')):
            problems.append({'file': rel, 'reason': '키·토큰으로 보이는 내용'})
    return problems


def commit(state: Path, name: str, message: str) -> dict:
    path = find(state, name)
    message = ' '.join(str(message or '').split())[:200] or '변경 저장'
    files = pending_files(path)
    if not files:
        return {'committed': False, 'note': '바뀐 파일이 없습니다.', **info(path)}
    problems = scan(path, files)
    if problems:
        raise Refused('커밋하지 않음: ' + ', '.join(f'{p["file"]}({p["reason"]})' for p in problems[:5]))
    git(path, 'add', '-A')
    git(path, 'commit', '-q', '-m', message)
    return {'committed': True, 'files': files, **info(path)}


# ---- optional GitHub (REPO-03/04) ------------------------------------------------------
def tracked_files(path: Path) -> list[str]:
    return [f for f in git(path, 'ls-files', '-z').stdout.split('\0') if f]


def publish(state: Path, name: str, repo: str = '', visibility: str = 'private', confirm: bool = False,
            allow_public: bool = False, gh_exe: str | None = None) -> dict:
    """Without confirm: the plan (what would be uploaded, where, private/public).
    With confirm: create the remote (private by default) or push to the existing one.
    Local commits are never rewritten; a failure leaves the local history as it was."""
    path = find(state, name)
    if visibility not in ('private', 'public'):
        raise Refused('공개 범위는 private 또는 public입니다.')
    if visibility == 'public' and not allow_public:
        raise Refused('공개 저장소는 별도 승인이 필요합니다. 기본은 비공개입니다.')
    if pending_files(path):
        raise Refused('저장하지 않은 변경이 있습니다. 먼저 커밋하세요.')
    files = tracked_files(path)
    problems = scan(path, files)
    remote = git(path, 'remote', 'get-url', 'origin', check=False).stdout.strip()
    import projects
    repo = repo.strip()
    repo_ok = True
    if not remote:
        if not repo:
            user = projects.github_state().get('user') or ''
            repo = f'{user}/{path.name}' if user else ''
        repo_ok = bool(repo) and projects.valid_repo(repo) and bool(re.fullmatch(r'[A-Za-z0-9._/-]+', repo))
    branch = git(path, 'rev-parse', '--abbrev-ref', 'HEAD').stdout.strip()
    plan = {'project': PREFIX + path.name, 'repo': repo or re.sub(r'//[^@/]+@', '//', remote),
            'new_remote': not remote, 'visibility': visibility, 'branch': branch,
            'files': files[:200], 'file_count': len(files), 'problems': problems, 'repo_ok': repo_ok}
    if not confirm:
        return {'confirmed': False, **plan}
    if not repo_ok:
        raise Refused('GitHub 저장소 이름을 영문 owner/name 형식으로 정해 주세요 (예: myname/webtoon-memo).')
    if problems:
        raise Refused('올리지 않음: ' + ', '.join(f'{p["file"]}({p["reason"]})' for p in problems[:5]))
    exe = gh_exe or projects.gh_exe()
    try:
        if not remote:
            if not exe:
                raise Refused('GitHub CLI(gh)가 없습니다. 설치 후 GitHub 로그인하세요.')
            cp = subprocess.run([exe, 'repo', 'create', repo, f'--{visibility}', '--source', str(path),
                                 '--remote', 'origin', '--push'], capture_output=True, text=True,
                                encoding='utf-8', errors='replace', timeout=180,
                                env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'})
            if cp.returncode:
                raise Refused('GitHub 저장소를 만들지 못함 (로컬 이력은 그대로): '
                              + collab.mask_secrets(cp.stderr or cp.stdout)[-240:])
        else:
            git(path, 'push', '-u', 'origin', branch, timeout=180)
    except subprocess.TimeoutExpired as exc:
        raise Refused('네트워크 시간 초과 (로컬 이력은 그대로). 연결을 확인하고 다시 시도하세요.') from exc
    except Refused as exc:
        text = str(exc)
        if any(m in text for m in ('rejected', 'non-fast-forward', 'fetch first', 'remote contains work')):
            raise Refused('원격에 다른 변경이 있어 올리지 않음 (로컬 이력은 그대로). 덮어쓰지 않습니다.') from exc
        raise
    return {'confirmed': True, **plan, **info(path)}


def local_url(state: Path, name: str) -> tuple[str, str]:
    """(clone URL, current branch) of a local project, for the Runner's checkout."""
    path = find(state, name)
    return path.as_uri(), git(path, 'rev-parse', '--abbrev-ref', 'HEAD').stdout.strip()


# ---- AI writes to a local project (opt-in per project) ---------------------------------
def _config(state: Path) -> dict:
    try:
        data = json.loads((state / CONFIG).read_text('utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def writable(state: Path, name: str) -> bool:
    title = name[len(PREFIX):] if name.startswith(PREFIX) else name
    return bool((_config(state).get('write') or {}).get(title))


def set_write(state: Path, name: str, on: bool) -> dict:
    """Let verified AI changes be committed into this local project (default off)."""
    path = find(state, name)
    cfg = _config(state)
    cfg.setdefault('write', {})[path.name] = bool(on)
    state.mkdir(parents=True, exist_ok=True)
    tmp = state / (CONFIG + '.tmp')
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), 'utf-8')
    os.replace(tmp, state / CONFIG)
    try:
        import explorer
        explorer.record(state, 'project', 'write-on' if on else 'write-off', PREFIX + path.name)
    except Exception:   # noqa: BLE001
        pass
    return {**info(path), 'write': bool(on)}


def receive(state: Path, name: str, src: Path, branch: str, files: list[str]) -> str:
    """Bring one verified AI commit from the Runner's clone into the local project.
    Only a fast-forward onto a clean working tree: the user's own uncommitted work or newer
    commits are never overwritten (the change is refused instead). Returns the new HEAD."""
    path = find(state, name)
    if not writable(state, name):
        raise Refused('이 로컬 프로젝트는 AI 수정이 꺼져 있습니다.')
    current = git(path, 'rev-parse', '--abbrev-ref', 'HEAD').stdout.strip()
    if current != branch:
        raise Refused(f'로컬 프로젝트 브랜치가 바뀌었습니다 ({branch} → {current}). 반영하지 않음.')
    if pending_files(path):
        raise Refused('로컬 프로젝트에 저장하지 않은 변경이 있어 반영하지 않음 (덮어쓰지 않습니다).')
    problems = scan(Path(src), files)
    if problems:
        raise Refused('반영하지 않음: ' + ', '.join(f'{p["file"]}({p["reason"]})' for p in problems[:5]))
    git(path, 'fetch', '-q', str(src), 'HEAD', timeout=120)
    merged = git(path, 'merge', '--ff-only', '-q', 'FETCH_HEAD', check=False)
    if merged.returncode:
        raise Refused('로컬 프로젝트에 새 커밋이 있어 반영하지 않음 (덮어쓰지 않습니다).')
    return git(path, 'rev-parse', 'HEAD').stdout.strip()


def main(argv: list[str] | None = None) -> int:
    import argparse
    import sys
    import status as status_board
    parser = argparse.ArgumentParser(description='AI Commander local projects')
    sub = parser.add_subparsers(dest='cmd', required=True)
    sub.add_parser('list')
    c = sub.add_parser('create')
    c.add_argument('name')
    h = sub.add_parser('history')
    h.add_argument('name')
    m = sub.add_parser('commit')
    m.add_argument('name')
    m.add_argument('message', nargs='?', default='')
    p = sub.add_parser('publish', help='GitHub에 올리기 (먼저 계획만 보여 줌, --yes로 실행)')
    p.add_argument('name')
    p.add_argument('--repo', default='')
    p.add_argument('--public', action='store_true')
    p.add_argument('--yes', action='store_true')
    args = parser.parse_args(argv)
    state = status_board.state_dir(collab.BASE)
    try:
        if args.cmd == 'list':
            out = {'root': str(root(state)), 'projects': list_projects(state)}
        elif args.cmd == 'create':
            out = create(state, args.name)
        elif args.cmd == 'history':
            out = history(state, args.name)
        elif args.cmd == 'commit':
            out = commit(state, args.name, args.message)
        else:
            out = publish(state, args.name, args.repo, 'public' if args.public else 'private', args.yes,
                          allow_public=args.public and args.yes)
    except Refused as exc:
        print(f'[거부] {exc}', file=sys.stderr)
        return 2
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
