"""Files the free AIs may see (CEO 2026-11-18: "1번 방식" — open part of the repository).

Only on public tasks. Kilo gets copies in its temporary work folder and opens them itself; the
Gemini API (text only) gets the files the instruction names, pasted into the prompt. The allow list
is set in ⚙ 설정 (.ai-commander/state/share.json). Key files, databases and project data are always
refused, and credential-looking text is masked (***) in the shared copy.

Free tiers may use inputs to improve their models: share only files that may become public.
"""
from __future__ import annotations

import fnmatch
import json
from pathlib import Path, PurePosixPath

import collab

DEFAULT = {
    'enabled': True,
    'allow': ['tools/ai-collab/*.py', 'tools/ai-collab/*.html', 'tools/ai-collab/tests/*.py',
              'agent.md', 'projects/conductor-pilot-01/*.md'],
}
DENY = ('secret', '.env', '.enc.', 'key', 'token', 'password', 'credential', '.db', '.sqlite',
        '.pem', '.p12', 'private')
MAX_FILE = 200_000        # bytes per file
MAX_TOTAL = 1_500_000     # bytes copied for Kilo
PASTE_CAP = 60_000        # characters pasted for the Gemini API


def config_file(state: Path) -> Path:
    return state / 'share.json'


def load_config(state: Path | None) -> dict:
    try:
        data = json.loads(config_file(state).read_text('utf-8'))
        if isinstance(data, dict) and isinstance(data.get('allow'), list):
            return data
    except (OSError, ValueError, TypeError):
        pass
    return json.loads(json.dumps(DEFAULT))


def denied(rel: str) -> bool:
    low = rel.lower()
    return any(word in low for word in DENY) or low.startswith('.') or '/.' in low


def collect(root: Path, state: Path | None) -> dict[str, str]:
    """{repo path: text} of every allowed, readable, credential-free file."""
    cfg = load_config(state)
    if not cfg.get('enabled', True):
        return {}
    out, total = {}, 0
    tracked = collab.git(root, 'ls-files', check=False).stdout.splitlines()
    for rel in sorted(tracked):
        if denied(rel) or not any(fnmatch.fnmatch(rel, g) for g in cfg['allow']):
            continue
        path = root / rel
        try:
            if path.stat().st_size > MAX_FILE:
                continue
            text = path.read_text('utf-8')
        except (OSError, UnicodeDecodeError):
            continue
        text = collab.mask_secrets(text)   # code like TOKEN = ... is shown as *** in the shared copy
        if total + len(text) > MAX_TOTAL:
            continue
        out[rel] = text
        total += len(text)
    return out


def referenced(files: dict[str, str], text: str) -> dict[str, str]:
    """Shared files named in an instruction (full path or file name)."""
    return {rel: body for rel, body in files.items()
            if rel in text or PurePosixPath(rel).name in text}


def paste(files: dict[str, str]) -> dict[str, str]:
    """Keep the pasted part under PASTE_CAP characters (smallest files first)."""
    out, total = {}, 0
    for rel, body in sorted(files.items(), key=lambda kv: len(kv[1])):
        if total + len(body) > PASTE_CAP:
            continue
        out[rel] = body
        total += len(body)
    return out


def describe(root: Path, state: Path) -> dict:
    cfg = load_config(state)
    files = collect(root, state) if cfg.get('enabled', True) else {}
    return {'enabled': cfg.get('enabled', True), 'allow': cfg['allow'],
            'files': [{'path': p, 'chars': len(t)} for p, t in files.items()],
            'chars': sum(len(t) for t in files.values())}


def save(state: Path, data: dict) -> dict:
    allow = [str(g).strip().replace('\\', '/') for g in (data.get('allow') or []) if str(g).strip()][:30]
    for g in allow:
        if g.startswith('/') or '..' in g.split('/') or denied(g.replace('*', 'x')):
            raise ValueError(f'공유할 수 없는 경로: {g}')
    clean = {'enabled': data.get('enabled') is not False, 'allow': allow}
    config_file(state).write_text(json.dumps(clean, ensure_ascii=False, indent=1), 'utf-8')
    return clean
