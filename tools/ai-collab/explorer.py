"""Left explorer of the Commander dashboard: storage devices and user-allowed folders.

Requirements 2026-12-06 (projects/conductor-pilot-01/AI_Commander_Development_Requirements.md)
UI-01, PERM-01..04, PERM-06:

* Default deny. Nothing is browsable until the user allows a root on this PC.
* A root can only be one of the offered candidates (a detected storage volume or
  the user's Documents folder), never an arbitrary path sent by the browser.
* Read-only. This module never writes, deletes, runs or uploads anything; listing
  results stay on this PC and are not sent to any AI.
* Every path is resolved on the server and must stay inside its allowed root
  (blocks "..", absolute paths, NUL, Windows drive/ADS syntax, and symlink /
  junction escapes).
* Newly attached devices are shown but never allowed automatically; a removed
  device makes its root unavailable instead of failing the page.

The allow-list lives in <state>/explorer.json (state is .ai-commander/, Git-ignored),
so it is per PC and never committed.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import stat
import sys
import time
from pathlib import Path, PurePosixPath

MAX_ENTRIES = 500
MAX_DOWNLOAD = 50 * 1024 * 1024
CONFIG = 'explorer.json'


class Denied(ValueError):
    """The request is outside what the user allowed (shown to the user as a 4xx)."""


# ---------- candidates (what the user may allow) ----------

def _usage(path: str) -> tuple[int | None, int | None]:
    try:
        u = shutil.disk_usage(path)
        return u.total, u.free
    except OSError:
        return None, None


def _windows_volumes() -> list[dict]:
    import ctypes  # Windows only
    kinds = {2: 'removable', 3: 'local', 4: 'network', 5: 'optical', 6: 'ram'}
    k32 = ctypes.windll.kernel32
    mask = k32.GetLogicalDrives()
    out = []
    for i in range(26):
        if not mask & (1 << i):
            continue
        root = f'{chr(65 + i)}:\\'
        kind = kinds.get(k32.GetDriveTypeW(ctypes.c_wchar_p(root)), 'other')
        name = ctypes.create_unicode_buffer(261)
        ok = k32.GetVolumeInformationW(ctypes.c_wchar_p(root), name, 261, None, None, None, None, 0)
        if not ok and kind in ('removable', 'optical'):
            continue  # empty card reader / optical drive: nothing to show
        label = (name.value or '').strip()
        out.append({'path': root, 'label': f'{label} ({root[:2]})' if label else root[:2], 'kind': kind})
    return out


def _posix_volumes() -> list[dict]:
    out = [{'path': '/', 'label': '/', 'kind': 'local'}]
    if sys.platform == 'darwin':
        vols = Path('/Volumes')
        for p in sorted(vols.iterdir()) if vols.is_dir() else []:
            if p.is_symlink():  # the boot volume alias
                continue
            out.append({'path': str(p), 'label': p.name, 'kind': 'external'})
        return out
    seen = {'/'}
    try:
        lines = Path('/proc/mounts').read_text('utf-8', 'replace').splitlines()
    except OSError:
        lines = []
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        dev, mnt = parts[0], parts[1].replace('\\040', ' ')
        if not dev.startswith('/dev/') or mnt in seen:
            continue
        if not mnt.startswith(('/media/', '/mnt/', '/run/media/')):
            continue
        seen.add(mnt)
        out.append({'path': mnt, 'label': Path(mnt).name, 'kind': 'external'})
    return out


def volumes() -> list[dict]:
    try:
        vols = _windows_volumes() if os.name == 'nt' else _posix_volumes()
    except (OSError, AttributeError, ValueError):
        vols = []
    for v in vols:
        v['total'], v['free'] = _usage(v['path'])
    return vols


def documents_dir() -> str | None:
    home = Path.home()
    for name in ('Documents', '문서', 'My Documents'):
        p = home / name
        if p.is_dir():
            return str(p)
    return None


def candidates() -> list[dict]:
    """Places the user can allow: Documents first, then storage volumes."""
    out = []
    doc = documents_dir()
    if doc:
        out.append({'path': doc, 'label': '문서', 'kind': 'documents'})
    out.extend(volumes())
    return out


# ---------- allow-list ----------

def _norm(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def load(state: Path) -> dict:
    try:
        data = json.loads((state / CONFIG).read_text('utf-8'))
    except (OSError, ValueError):
        return {'roots': []}
    roots = [r for r in data.get('roots', []) if isinstance(r, dict)
             and isinstance(r.get('path'), str) and isinstance(r.get('id'), str)]
    return {'roots': roots}


def _save(state: Path, cfg: dict) -> None:
    state.mkdir(parents=True, exist_ok=True)
    tmp = state / (CONFIG + '.tmp')
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), 'utf-8')
    os.replace(tmp, state / CONFIG)


HISTORY = 'permissions.jsonl'


def record(state: Path, kind: str, action: str, target: str) -> None:
    """Permission change history, kept on this PC only (PERM-06). Never raises."""
    try:
        state.mkdir(parents=True, exist_ok=True)
        line = {'ts': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'kind': kind, 'action': action, 'target': str(target)[:300]}
        with open(state / HISTORY, 'a', encoding='utf-8') as fh:
            fh.write(json.dumps(line, ensure_ascii=False) + '\n')
    except OSError:
        pass


def history(state: Path, limit: int = 50) -> list[dict]:
    try:
        lines = (state / HISTORY).read_text('utf-8').splitlines()[-limit:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def grant(state: Path, path: str, offered: list[dict] | None = None) -> dict:
    """Allow read access to one offered candidate. Arbitrary paths are refused."""
    offered = candidates() if offered is None else offered
    match = next((c for c in offered if isinstance(path, str) and _norm(c['path']) == _norm(path)), None)
    if match is None:
        raise Denied('허용할 수 있는 위치가 아닙니다.')
    cfg = load(state)
    if any(_norm(r['path']) == _norm(match['path']) for r in cfg['roots']):
        return cfg
    rid = 'r' + format(int(time.time() * 1000) % 10**10, 'x')
    while any(r['id'] == rid for r in cfg['roots']):
        rid += 'x'
    cfg['roots'].append({'id': rid, 'path': match['path'], 'label': match['label'],
                         'kind': match['kind'], 'read': True, 'write': False,
                         'granted': time.strftime('%Y-%m-%dT%H:%M:%S%z')})
    _save(state, cfg)
    record(state, 'storage', 'grant-read', match['path'])
    return cfg


def revoke(state: Path, root_id: str) -> dict:
    cfg = load(state)
    keep = [r for r in cfg['roots'] if r['id'] != root_id]
    if len(keep) == len(cfg['roots']):
        raise Denied('해당 허용 항목이 없습니다.')
    gone = [r for r in cfg['roots'] if r['id'] == root_id]
    cfg['roots'] = keep
    _save(state, cfg)
    record(state, 'storage', 'revoke', gone[0]['path'] if gone else root_id)
    return cfg


def view(state: Path, offered: list[dict] | None = None) -> dict:
    """Tree roots for the page: candidates with their allowed state, plus allowed roots."""
    offered = candidates() if offered is None else offered
    cfg = load(state)
    by = {_norm(r['path']): r for r in cfg['roots']}
    items = []
    for c in offered:
        r = by.pop(_norm(c['path']), None)
        items.append({**c, 'root': r['id'] if r else None})
    for r in by.values():  # allowed earlier, now missing (e.g. USB removed)
        items.append({'path': r['path'], 'label': r.get('label') or r['path'], 'kind': r.get('kind', 'local'),
                      'root': r['id'], 'missing': not os.path.isdir(r['path'])})
    for it in items:
        it.setdefault('missing', False)
    return {'items': items}


# ---------- browsing ----------

def _clean_rel(rel: str) -> PurePosixPath:
    if not isinstance(rel, str) or '\x00' in rel or '\\' in rel or ':' in rel:
        raise Denied('잘못된 경로입니다.')
    p = PurePosixPath(rel) if rel else PurePosixPath()
    if p.is_absolute() or '..' in p.parts or rel.startswith('-'):
        raise Denied('잘못된 경로입니다.')
    return p


def resolve(state: Path, root_id: str, rel: str) -> tuple[dict, Path]:
    root = next((r for r in load(state)['roots'] if r['id'] == root_id), None)
    if root is None or not root.get('read'):
        raise Denied('허용되지 않은 위치입니다.')
    base = Path(os.path.realpath(root['path']))
    if not base.is_dir():
        raise Denied('장치가 연결되어 있지 않습니다.')
    target = Path(os.path.realpath(base.joinpath(*_clean_rel(rel).parts)))
    if target != base and not target.is_relative_to(base):
        raise Denied('허용된 위치 밖입니다.')
    return root, target


def _hidden(entry: os.DirEntry, st: os.stat_result) -> bool:
    if entry.name.startswith('.') or entry.name.startswith('$'):
        return True
    attrs = getattr(st, 'st_file_attributes', 0)
    return bool(attrs & (getattr(stat, 'FILE_ATTRIBUTE_HIDDEN', 2) | getattr(stat, 'FILE_ATTRIBUTE_SYSTEM', 4)))


def list_dir(state: Path, root_id: str, rel: str = '') -> dict:
    root, target = resolve(state, root_id, rel)
    if not target.is_dir():
        raise Denied('폴더가 아닙니다.')
    base = Path(os.path.realpath(root['path']))
    entries, skipped, total = [], 0, 0
    try:
        it = os.scandir(target)
    except OSError:
        raise Denied('이 폴더를 읽을 권한이 없습니다.') from None
    with it:
        for e in it:
            total += 1
            try:
                st = e.stat(follow_symlinks=False)
                if _hidden(e, st):
                    skipped += 1
                    continue
                if e.is_symlink() or getattr(e, 'is_junction', lambda: False)():
                    real = Path(os.path.realpath(e.path))
                    if real != base and not real.is_relative_to(base):
                        skipped += 1  # never show a way out of the allowed root
                        continue
                    st = os.stat(e.path)
                is_dir = stat.S_ISDIR(st.st_mode)
            except OSError:
                skipped += 1
                continue
            entries.append({'name': e.name, 'dir': is_dir,
                            'size': None if is_dir else st.st_size, 'mtime': int(st.st_mtime)})
    entries.sort(key=lambda x: (not x['dir'], x['name'].lower()))
    more = len(entries) > MAX_ENTRIES
    rel_out = target.relative_to(base).as_posix()
    return {'root': root_id, 'path': '' if rel_out == '.' else rel_out, 'entries': entries[:MAX_ENTRIES],
            'truncated': more, 'skipped': skipped, 'total': total}


def open_file(state: Path, root_id: str, rel: str) -> Path:
    """A file the user explicitly asked to download from an allowed root (read-only)."""
    if not rel:
        raise Denied('파일을 지정해야 합니다.')
    _, target = resolve(state, root_id, rel)
    if not target.is_file():
        raise Denied('파일이 아닙니다.')
    if target.stat().st_size > MAX_DOWNLOAD:
        raise Denied('50MB를 넘는 파일은 내려받을 수 없습니다.')
    return target


# One-time download tickets: the page asks with its token (POST), then the browser opens
# a plain link so the OS/browser receives the real file name (Korean names included).
_TICKETS: dict[str, tuple[float, str, str]] = {}
TICKET_TTL = 60.0


def ticket(state: Path, root_id: str, rel: str) -> str:
    open_file(state, root_id, rel)  # validate now, again on use
    now = time.monotonic()
    for k in [k for k, v in _TICKETS.items() if v[0] < now]:
        _TICKETS.pop(k, None)
    key = secrets.token_urlsafe(24)
    _TICKETS[key] = (now + TICKET_TTL, root_id, rel)
    return key


def redeem(state: Path, key: str) -> Path:
    item = _TICKETS.pop(key, None) if isinstance(key, str) else None
    if item is None or item[0] < time.monotonic():
        raise Denied('내려받기 링크가 만료되었습니다. 다시 눌러 주세요.')
    return open_file(state, item[1], item[2])
