"""Project registry for AI Commander (CEO decisions 2026-11-30 17:09 / 17:21 / 17:30).

* The left-hand project menu of the dashboard lists the CEO's GitHub repositories,
  fetched with the GitHub CLI's own sign-in (`gh`). When gh is not signed in, the
  dashboard opens the official browser sign-in (`gh auth login --web`).
* Every project starts **read-only**. Turning on "쓰기" is a checkbox in the menu that
  the page confirms with a dialog first; nothing else (branch, path) is restricted.
* The registry lives in this repository (`tools/ai-collab/projects.json`) so both PCs
  share it. The dashboard only queues a change in the local state folder; the Runner
  commits it to main (same pattern as dashboard chat requests).
* No token is stored or logged: gh keeps its own credentials.
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys

import collab

REGISTRY = 'tools/ai-collab/projects.json'
PENDING = 'projects_pending.json'      # in the dashboard/Runner state folder (gitignored)
REPO_CACHE = 'github_repos.json'
CACHE_SECONDS = 600
GH_TIMEOUT = 30
INSTALL_HINT = 'winget install --id GitHub.cli -e'
LOGIN_ARGS = ['auth', 'login', '--hostname', 'github.com', '--git-protocol', 'https', '--web']

REPO_RE = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$')
BRANCH_RE = re.compile(r'^[A-Za-z0-9._/-]{1,100}$')

# Repositories registered by default. Empty: every user adds their own from the menu.
SEED: dict[str, str] = {}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec='seconds')


def valid_repo(name: str) -> bool:
    return (isinstance(name, str) and bool(REPO_RE.fullmatch(name))
            and not name.lower().endswith('.git') and '..' not in name)


def valid_branch(name: str) -> bool:
    return (isinstance(name, str) and bool(BRANCH_RE.fullmatch(name)) and '..' not in name
            and not name.startswith(('-', '/')) and not name.endswith(('/', '.', '.lock'))
            and '//' not in name)


def is_current(name: str) -> bool:
    """The repository AI Commander itself runs in (the default target)."""
    return str(name or '').lower() == collab.REPO.lower()


def default_registry() -> dict:
    return {'schema': 1, 'projects': {name: {'branch': branch, 'read': True, 'write': False}
                                      for name, branch in SEED.items()}}


def _clean(data) -> dict:
    out = default_registry()
    if not isinstance(data, dict) or not isinstance(data.get('projects'), dict):
        return out
    projects = {}
    for name, entry in data['projects'].items():
        if not valid_repo(name) or not isinstance(entry, dict):
            continue
        item = {'read': entry.get('read', True) is not False,
                'write': entry.get('write') is True}
        if item['write']:
            item['read'] = True          # writing needs the checkout
        if valid_branch(entry.get('branch')):
            item['branch'] = entry['branch']
        for key in ('updated', 'by'):
            if isinstance(entry.get(key), str):
                item[key] = entry[key][:60]
        projects[name] = item
    out['projects'] = projects
    return out


def load(root: Path) -> dict:
    try:
        return _clean(json.loads((Path(root) / REGISTRY).read_text('utf-8')))
    except (OSError, ValueError):
        return default_registry()


def find(registry: dict, name: str) -> tuple[str, dict] | None:
    """Case-insensitive lookup (GitHub names are case-insensitive)."""
    for key, entry in registry.get('projects', {}).items():
        if key.lower() == str(name).lower():
            return key, entry
    return None


def dump(registry: dict) -> str:
    return json.dumps(registry, ensure_ascii=False, indent=2, sort_keys=True) + '\n'


# ---------------------------------------------------------------- pending changes
def read_pending(state: Path) -> list[dict]:
    try:
        data = json.loads((Path(state) / PENDING).read_text('utf-8'))
    except (OSError, ValueError):
        return []
    return [c for c in data if isinstance(c, dict) and valid_repo(c.get('repo'))] if isinstance(data, list) else []


def queue_change(state: Path, change: dict) -> dict:
    """Validate one menu change and queue it for the Runner. Raises ValueError."""
    repo = str(change.get('repo') or '').strip()
    if not valid_repo(repo):
        raise ValueError('저장소 이름이 올바르지 않습니다.')
    if is_current(repo):
        raise ValueError('현재 저장소(AI-Mem)는 기존 자동 적용 규칙을 따릅니다.')
    item = {'repo': repo, 'ts': now_iso(), 'id': secrets.token_hex(4)}
    for key in ('read', 'write'):
        if key in change:
            if not isinstance(change[key], bool):
                raise ValueError(f'{key}는 true/false입니다.')
            item[key] = change[key]
    if 'branch' in change:
        if not valid_branch(change['branch']):
            raise ValueError('브랜치 이름이 올바르지 않습니다.')
        item['branch'] = change['branch']
    if item.get('write'):
        item['read'] = True
    if item.get('read') is False:
        item['write'] = False
    if len(item) <= 3:
        raise ValueError('바꿀 항목이 없습니다.')
    pending = read_pending(state)
    pending.append(item)
    Path(state).mkdir(parents=True, exist_ok=True)
    tmp = Path(state) / (PENDING + '.tmp')
    tmp.write_text(json.dumps(pending[-200:], ensure_ascii=False), 'utf-8')
    os.replace(tmp, Path(state) / PENDING)
    try:
        (Path(state) / 'wake').write_text('projects', 'utf-8')
    except OSError:
        pass
    return item


def merge(registry: dict, changes: list[dict], by: str = '') -> dict:
    out = json.loads(json.dumps(registry))
    for change in changes:
        hit = find(out, change['repo'])
        key, entry = hit if hit else (change['repo'], {'read': True, 'write': False})
        for field in ('read', 'write', 'branch'):
            if field in change:
                entry[field] = change[field]
        if entry.get('write'):
            entry['read'] = True
        entry['updated'] = change.get('ts') or now_iso()
        if by:
            entry['by'] = by
        out['projects'][key] = entry
    return _clean(out)


def drop_pending(state: Path, done: list[dict]) -> None:
    """Remove only the changes that were committed (new clicks may have arrived)."""
    keys = {(c['repo'], c.get('ts'), c.get('id')) for c in done}
    left = [c for c in read_pending(state) if (c['repo'], c.get('ts'), c.get('id')) not in keys]
    path = Path(state) / PENDING
    if left:
        tmp = Path(state) / (PENDING + '.tmp')
        tmp.write_text(json.dumps(left, ensure_ascii=False), 'utf-8')
        os.replace(tmp, path)
    else:
        try:
            path.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------- GitHub (gh CLI)
def _registry_path() -> list[str]:
    """PATH as Windows has it *now* (machine + user), not as this process inherited it.

    The dashboard server keeps the PATH it started with, so a gh installed later with
    winget is invisible to shutil.which until the server restarts. Reading the registry
    picks it up immediately."""
    if sys.platform != 'win32':
        return []
    try:
        import winreg
    except ImportError:
        return []
    parts: list[str] = []
    keys = ((winreg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\Session Manager\Environment'),
            (winreg.HKEY_CURRENT_USER, r'Environment'))
    for hive, sub in keys:
        try:
            with winreg.OpenKey(hive, sub) as key:
                value, _ = winreg.QueryValueEx(key, 'Path')
        except OSError:
            continue
        try:
            value = winreg.ExpandEnvironmentStrings(str(value))
        except (OSError, TypeError):
            value = os.path.expandvars(str(value))
        parts += [p.strip().strip('"') for p in value.split(';') if p.strip()]
    return parts


def _gh_candidates() -> list[str]:
    """Usual gh.exe install locations (winget machine/user scope, scoop, choco)."""
    if sys.platform != 'win32':
        return ['/usr/local/bin/gh', '/opt/homebrew/bin/gh', '/usr/bin/gh']
    env = os.environ.get
    roots = [(env('ProgramFiles') or r'C:\Program Files', 'GitHub CLI'),
             (env('ProgramFiles(x86)') or r'C:\Program Files (x86)', 'GitHub CLI'),
             (env('ProgramW6432') or r'C:\Program Files', 'GitHub CLI'),
             (env('LOCALAPPDATA') or '', r'Programs\GitHub CLI'),
             (env('LOCALAPPDATA') or '', r'Microsoft\WinGet\Links'),
             (env('USERPROFILE') or '', r'scoop\shims'),
             (env('ProgramData') or r'C:\ProgramData', r'chocolatey\bin')]
    return [os.path.join(root, sub, 'gh.exe') for root, sub in roots if root]


def _add_to_path(folder: str) -> None:
    """Let gh's own child processes (git, credential helper) see the same folders."""
    current = os.environ.get('PATH', '')
    have = {p.strip().rstrip('\\/').lower() for p in current.split(os.pathsep) if p.strip()}
    if folder and folder.rstrip('\\/').lower() not in have:
        os.environ['PATH'] = current + (os.pathsep if current else '') + folder


def gh_exe() -> str | None:
    """Find gh every call (never cached): inherited PATH, fresh registry PATH, known folders."""
    found = shutil.which('gh')
    if found:
        return found
    fresh = os.pathsep.join(_registry_path())
    if fresh:
        found = shutil.which('gh', path=fresh)
        if found:
            for folder in _registry_path():
                _add_to_path(folder)
            return found
    for cand in _gh_candidates():
        if os.path.isfile(cand):
            _add_to_path(os.path.dirname(cand))
            return cand
    return None


def _gh(*args: str, timeout: int = GH_TIMEOUT, exe: str | None = None) -> subprocess.CompletedProcess:
    exe = exe or gh_exe()
    if not exe:
        raise collab.Blocked('gh not installed')
    try:
        return subprocess.run([exe, *args], capture_output=True, text=True, encoding='utf-8',
                              errors='replace', timeout=timeout,
                              env={**os.environ, 'GH_PROMPT_DISABLED': '1', 'GH_NO_UPDATE_NOTIFIER': '1'})
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise collab.Blocked(f'gh failed: {type(exc).__name__}') from exc


NOT_LOGGED_IN_RE = re.compile(r'not logged in|no accounts|gh auth login|authentication required|token.*invalid|re-authenticate', re.I)


def github_state() -> dict:
    """installed / logged_in plus `reason`: not_installed, not_logged_in, error or ok."""
    base = {'installed': False, 'logged_in': False, 'user': '', 'install': INSTALL_HINT,
            'reason': 'not_installed', 'detail': '', 'path': ''}
    exe = gh_exe()
    if not exe:
        return base
    base.update(installed=True, path=exe)
    try:
        status = _gh('auth', 'status', '--hostname', 'github.com', exe=exe)
    except collab.Blocked as exc:
        return {**base, 'reason': 'error', 'detail': str(exc)[:200]}
    if status.returncode:
        text = collab.mask_secrets((status.stderr or '') + (status.stdout or '')).strip()
        reason = 'not_logged_in' if NOT_LOGGED_IN_RE.search(text) or not text else 'error'
        return {**base, 'reason': reason, 'detail': text[-200:]}
    user = ''
    try:
        who = _gh('api', 'user', '--jq', '.login', exe=exe)
        user = who.stdout.strip()[:60] if who.returncode == 0 else ''
    except collab.Blocked:
        pass
    return {**base, 'logged_in': True, 'user': user, 'reason': 'ok'}


def list_repos(state: Path, refresh: bool = False) -> dict:
    """The signed-in account's repositories (cached 10 minutes, never any token)."""
    cache = Path(state) / REPO_CACHE
    if not refresh:
        try:
            data = json.loads(cache.read_text('utf-8'))
            age = datetime.now().astimezone() - datetime.fromisoformat(data['checked'])
            # Only a good answer is cached: a missing gh or sign-in is checked again every
            # time, so installing gh or logging in shows up without waiting 10 minutes.
            ok = (data.get('github') or {}).get('logged_in') and not data.get('error')
            if ok and age.total_seconds() < CACHE_SECONDS and isinstance(data.get('repos'), list):
                return data
        except (OSError, ValueError, KeyError, TypeError):
            pass
    gh = github_state()
    out = {'checked': now_iso(), 'github': gh, 'repos': []}
    if gh['logged_in']:
        cp = _gh('repo', 'list', '--limit', '300', '--json',
                 'nameWithOwner,isPrivate,isArchived,defaultBranchRef,pushedAt,description', timeout=60)
        if cp.returncode:
            out['error'] = collab.mask_secrets(cp.stderr.strip())[-200:]
        else:
            try:
                rows = json.loads(cp.stdout or '[]')
            except ValueError:
                rows = []
            for r in rows:
                name = r.get('nameWithOwner')
                if not valid_repo(name) or r.get('isArchived'):
                    continue
                out['repos'].append({
                    'name': name, 'private': bool(r.get('isPrivate')),
                    'default_branch': ((r.get('defaultBranchRef') or {}).get('name') or 'main'),
                    'pushed': r.get('pushedAt') or '',
                    'description': str(r.get('description') or '')[:120]})
            out['repos'].sort(key=lambda r: r['pushed'], reverse=True)
    try:
        Path(state).mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(out, ensure_ascii=False), 'utf-8')
    except OSError:
        pass
    return out


def list_branches(repo: str) -> list[str]:
    if not valid_repo(repo):
        raise ValueError('저장소 이름이 올바르지 않습니다.')
    cp = _gh('api', f'repos/{repo}/branches?per_page=100', '--jq', '.[].name')
    if cp.returncode:
        raise collab.Blocked('branch list failed: ' + collab.mask_secrets(cp.stderr.strip())[-160:])
    return [b for b in cp.stdout.split() if valid_branch(b)][:100]


def start_login() -> dict:
    """Open GitHub's own browser sign-in in a visible console window (Windows)."""
    exe = gh_exe()
    if not exe:
        return {'started': False, 'reason': 'not_installed', 'install': INSTALL_HINT}
    command = 'gh ' + ' '.join(LOGIN_ARGS)
    if sys.platform != 'win32':
        return {'started': False, 'reason': 'run_in_terminal', 'command': command}
    try:
        # A console window shows gh's one-time code; gh opens the browser itself.
        subprocess.Popen(['cmd', '/c', 'start', 'GitHub 로그인', 'cmd', '/k', exe, *LOGIN_ARGS],
                         creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except OSError as exc:
        return {'started': False, 'reason': str(exc)[:120], 'command': command}
    return {'started': True, 'command': command}


def default_branch(repo: str) -> str:
    """Default branch through plain git (no gh needed on the Runner PC)."""
    try:
        cp = subprocess.run(['git', 'ls-remote', '--symref', f'https://github.com/{repo}.git', 'HEAD'],
                            capture_output=True, text=True, encoding='utf-8', errors='replace',
                            timeout=60, env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'})
    except (OSError, subprocess.TimeoutExpired):
        return 'main'
    m = re.search(r'ref: refs/heads/(\S+)\s+HEAD', cp.stdout or '')
    return m.group(1) if m and valid_branch(m.group(1)) else 'main'


def effective(root: Path, repo: str, branch_lookup=default_branch) -> dict:
    """Settings the Runner uses for one repository (unregistered = read-only, default branch)."""
    hit = find(load(root), repo)
    name, entry = hit if hit else (repo, {'read': True, 'write': False})
    branch = entry.get('branch') or branch_lookup(name)
    return {'repo': name, 'branch': branch, 'read': entry.get('read', True) is not False,
            'write': entry.get('write') is True}


def view(root: Path, state: Path, repos: dict) -> dict:
    """Menu data: current repository first, then registered and GitHub repositories."""
    registry = load(root)
    pending = read_pending(state)
    shown = merge(registry, pending) if pending else registry
    waiting = {c['repo'].lower() for c in pending}
    items, seen = [], set()

    def add(name, info):
        hit = find(shown, name)
        entry = hit[1] if hit else {}
        items.append({'name': name, 'private': info.get('private'), 'pushed': info.get('pushed', ''),
                      'description': info.get('description', ''),
                      'default_branch': info.get('default_branch', ''),
                      'branch': entry.get('branch') or info.get('default_branch') or '',
                      'read': entry.get('read', True) is not False, 'write': entry.get('write') is True,
                      'registered': bool(hit), 'pending': name.lower() in waiting,
                      'current': is_current(name)})
        seen.add(name.lower())

    for info in repos.get('repos', []):
        if is_current(info['name']):
            add(info['name'], info)
    if collab.REPO.lower() not in seen:
        add(collab.REPO, {'default_branch': collab.BRANCH})
    for name in shown['projects']:
        if name.lower() not in seen:
            info = next((r for r in repos.get('repos', []) if r['name'].lower() == name.lower()), {})
            add(name, info)
    for info in repos.get('repos', []):
        if info['name'].lower() not in seen:
            add(info['name'], info)
    # Registered first (after current), then by recent push.
    head, rest = items[:1], items[1:]
    rest.sort(key=lambda i: i['pushed'], reverse=True)
    rest.sort(key=lambda i: not i['registered'])          # stable: keeps push order inside groups
    return {'github': repos.get('github') or {}, 'checked': repos.get('checked', ''),
            'error': repos.get('error', ''), 'items': head + rest}
