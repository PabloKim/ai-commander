"""Installed applications and per-app run permission (requirements 6절 PERM-01..03, 2026-12-06).

* The list comes from the OS itself: Windows Start Menu shortcuts, Linux .desktop entries,
  macOS /Applications bundles. Nothing is guessed or installed.
* Default deny. An app can be started from the dashboard only after the user allowed that
  one app; a newly installed app is listed but never allowed automatically, and an
  uninstalled app stays in the list as "없음" instead of failing.
* Start (optionally with one file from an allowed storage place) only: no input is typed
  into the app. AIs cannot start apps unless the user also turned on "AI 실행" for that one
  app (2026-12-06, default off), and then only through the opt-in MCP tool `open_app`.
  Every allow/remove/start is recorded locally (permissions.jsonl).
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time

import explorer

CONFIG = 'apps.json'
MAX_APPS = 2000


def _id(path: str) -> str:
    return 'a' + hashlib.sha1(os.path.normcase(path).encode('utf-8', 'replace')).hexdigest()[:12]


def _windows_dirs() -> list[Path]:
    out = []
    for env in ('ProgramData', 'APPDATA'):
        base = os.environ.get(env)
        if base:
            out.append(Path(base) / 'Microsoft' / 'Windows' / 'Start Menu' / 'Programs')
    return out


def _desktop_entry(path: Path) -> dict | None:
    try:
        text = path.read_text('utf-8', errors='replace')
    except OSError:
        return None
    fields, section = {}, ''
    for line in text.splitlines():
        line = line.strip()
        if line.startswith('['):
            section = line
            continue
        if section != '[Desktop Entry]' or '=' not in line:
            continue
        key, value = line.split('=', 1)
        fields.setdefault(key.strip(), value.strip())
    if fields.get('Type', 'Application') != 'Application' or fields.get('NoDisplay', '').lower() == 'true' \
            or fields.get('Hidden', '').lower() == 'true' or not fields.get('Exec') or not fields.get('Name'):
        return None
    return {'name': fields['Name'][:80], 'path': str(path), 'exec': fields['Exec']}


def discover(system: str | None = None, dirs: list[Path] | None = None) -> list[dict]:
    """Apps the OS reports for this user. dirs: override search folders (tests)."""
    system = system or sys.platform
    found = {}
    if system.startswith('win'):
        for base in dirs if dirs is not None else _windows_dirs():
            for p in sorted(base.rglob('*.lnk')) if base.is_dir() else []:
                low = p.stem.lower()
                if 'uninstall' in low or '제거' in low:
                    continue
                found.setdefault(p.stem.lower(), {'name': p.stem[:80], 'path': str(p)})
    elif system == 'darwin':
        for base in dirs if dirs is not None else [Path('/Applications'), Path.home() / 'Applications']:
            for p in sorted(base.glob('*.app')) if base.is_dir() else []:
                found.setdefault(p.stem.lower(), {'name': p.stem[:80], 'path': str(p)})
    else:
        bases = dirs if dirs is not None else [Path('/usr/share/applications'), Path('/usr/local/share/applications'),
                                                Path.home() / '.local' / 'share' / 'applications']
        for base in bases:
            for p in sorted(base.glob('*.desktop')) if base.is_dir() else []:
                entry = _desktop_entry(p)
                if entry:
                    found[p.name] = entry     # later (user) folders override system entries
    apps = [{'id': _id(a['path']), 'name': a['name'], 'path': a['path'], **({'exec': a['exec']} if 'exec' in a else {})}
            for a in found.values()]
    return sorted(apps, key=lambda a: a['name'].lower())[:MAX_APPS]


def load(state: Path) -> dict:
    try:
        data = json.loads((state / CONFIG).read_text('utf-8'))
        if isinstance(data, dict) and isinstance(data.get('allowed'), list):
            return data
    except (OSError, ValueError):
        pass
    return {'allowed': []}


def _save(state: Path, cfg: dict) -> None:
    state.mkdir(parents=True, exist_ok=True)
    tmp = state / (CONFIG + '.tmp')
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), 'utf-8')
    os.replace(tmp, state / CONFIG)


def view(state: Path, offered: list[dict] | None = None) -> dict:
    offered = discover() if offered is None else offered
    allowed = {a['id']: a for a in load(state)['allowed']}
    items = [{'id': a['id'], 'name': a['name'], 'allowed': a['id'] in allowed, 'missing': False,
              'ai': bool(allowed.get(a['id'], {}).get('ai'))} for a in offered]
    present = {a['id'] for a in offered}
    items += [{'id': a['id'], 'name': a['name'], 'allowed': True, 'missing': True, 'ai': bool(a.get('ai'))}
              for a in allowed.values() if a['id'] not in present]
    items.sort(key=lambda a: (not a['allowed'], a['name'].lower()))
    return {'items': items, 'allowed': sum(1 for a in items if a['allowed'])}


def grant(state: Path, app_id: str, offered: list[dict] | None = None) -> dict:
    offered = discover() if offered is None else offered
    app = next((a for a in offered if a['id'] == app_id), None)
    if app is None:
        raise explorer.Denied('이 PC에서 찾은 응용 프로그램이 아닙니다.')
    cfg = load(state)
    if not any(a['id'] == app_id for a in cfg['allowed']):
        cfg['allowed'].append({'id': app['id'], 'name': app['name'], 'path': app['path'], 'run': True,
                               'granted': time.strftime('%Y-%m-%dT%H:%M:%S%z')})
        _save(state, cfg)
        explorer.record(state, 'app', 'grant', app['name'])
    return view(state, offered)


def revoke(state: Path, app_id: str, offered: list[dict] | None = None) -> dict:
    cfg = load(state)
    hit = [a for a in cfg['allowed'] if a['id'] == app_id]
    if hit:
        cfg['allowed'] = [a for a in cfg['allowed'] if a['id'] != app_id]
        _save(state, cfg)
        explorer.record(state, 'app', 'revoke', hit[0]['name'])
    return view(state, offered)


def set_ai(state: Path, app_id: str, on: bool, offered: list[dict] | None = None) -> dict:
    """Let AIs start this one already-allowed app (default off)."""
    cfg = load(state)
    hit = next((a for a in cfg['allowed'] if a['id'] == app_id), None)
    if hit is None:
        raise explorer.Denied('먼저 이 앱의 실행을 허용하세요.')
    hit['ai'] = bool(on)
    _save(state, cfg)
    explorer.record(state, 'app', 'ai-on' if on else 'ai-off', hit['name'])
    return view(state, offered)


def command_for(app: dict, system: str | None = None, file: str | None = None) -> list[str] | None:
    """How to start the app (with an optional file) without a shell. None on Windows
    (os.startfile is used)."""
    system = system or sys.platform
    if system.startswith('win'):
        return None
    if system == 'darwin':
        return ['open', '-a', app['path'], *([file] if file else [])]
    if shutil.which('gtk-launch'):
        return ['gtk-launch', Path(app['path']).stem, *([file] if file else [])]
    try:
        parts = shlex.split(app.get('exec', ''))
    except ValueError:
        return []
    out, used = [], False
    for p in parts:
        if len(p) == 2 and p.startswith('%'):
            if file and p in ('%f', '%F', '%u', '%U') and not used:
                out.append(file)
                used = True
            continue                                   # drop other field codes
        out.append(p)
    if file and not used:
        out.append(file)
    return out


def launch(state: Path, app_id: str, offered: list[dict] | None = None, popen=None, startfile=None,
           by: str = 'user', root: str = '', path: str = '') -> dict:
    """by='ai' needs the app's 'AI 실행' switch. root/path: one file inside an allowed
    storage place (checked by the explorer rules), opened with the app."""
    popen = popen or subprocess.Popen
    startfile = startfile or getattr(os, 'startfile', None)
    allowed = next((a for a in load(state)['allowed'] if a['id'] == app_id), None)
    if allowed is None:
        raise explorer.Denied('실행이 허용되지 않은 응용 프로그램입니다.')
    if by == 'ai' and not allowed.get('ai'):
        raise explorer.Denied('이 앱은 AI 실행이 허용되지 않았습니다.')
    file = str(explorer.open_file(state, root, path)) if (root or path) else None
    offered = discover() if offered is None else offered
    app = next((a for a in offered if a['id'] == app_id), None)
    if app is None:
        raise explorer.Denied('이 응용 프로그램을 더 이상 찾을 수 없습니다 (제거되었을 수 있음).')
    cmd = command_for(app, file=file)
    try:
        if cmd is None:
            if startfile is None:
                raise explorer.Denied('이 OS에서는 실행할 수 없습니다.')
            if file:
                startfile(app['path'], 'open', subprocess.list2cmdline([file]))
            else:
                startfile(app['path'])
        elif not cmd:
            raise explorer.Denied('실행 명령을 읽지 못했습니다.')
        else:
            popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                  start_new_session=True)
    except OSError as exc:
        raise explorer.Denied(f'실행하지 못했습니다: {str(exc)[:120]}') from exc
    explorer.record(state, 'app', 'launch' if by == 'user' else 'ai-launch',
                    app['name'] + (f' · {path}' if file else ''))
    return {'ok': True, 'name': app['name'], **({'file': path} if file else {})}


def ai_list(state: Path, offered: list[dict] | None = None) -> list[dict]:
    """Apps an AI may start: allowed, AI switch on, still installed."""
    return [{'id': a['id'], 'name': a['name']} for a in view(state, offered)['items']
            if a['allowed'] and a.get('ai') and not a['missing']]
