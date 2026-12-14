#!/usr/bin/env python3
"""Chat requests from the dashboard -> AI Commander task files.

The dashboard only drops a request (text, chosen head, attachments) into the
local inbox and touches a wake file. The Runner is the single Git writer: it
turns each request into tasks/<ID>.json plus attachments under
tools/ai-collab/inbox/<ID>/, commits and pushes from an isolated clone, and
then runs it like any approved task. Typing the request is the approval.
"""
from __future__ import annotations

import base64
from datetime import datetime
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil

import collab

MAX_FILES = 8
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_TOTAL_BYTES = 25 * 1024 * 1024
MAX_TEXT = 8000
ALLOWED_EXT = {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.pdf', '.txt', '.md', '.csv', '.json'}
IMAGE_EXT = {'.png', '.jpg', '.jpeg', '.gif', '.webp'}
SAFE_NAME = re.compile(r'[^A-Za-z0-9._-]+')


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec='seconds')


def inbox_dir(state: Path) -> Path:
    return state / 'inbox'


def conversation_file(state: Path) -> Path:
    return state / 'conversation.jsonl'


def log(state: Path, entry: dict) -> None:
    entry = {'ts': now(), **entry}
    with conversation_file(state).open('a', encoding='utf-8') as out:
        out.write(json.dumps(entry, ensure_ascii=False) + '\n')


def clean_name(name: str, index: int) -> str:
    stem = PurePosixPath(str(name or 'file')).name
    ext = PurePosixPath(stem).suffix.lower()
    base = SAFE_NAME.sub('_', PurePosixPath(stem).stem)[:40].strip('._') or 'file'
    return f'{index:02d}-{base}{ext}'


REQUEST_RE = re.compile(r'^\d{8}-\d{6}-[0-9a-f]{4}$')
PARENT_RE = re.compile(r'^[A-Z][A-Z0-9_-]{2,60}$')


def submit(state: Path, text: str, head: str, files: list[dict], apply: bool = True,
           public: bool = False, parent: str = '', reuse: str = '', deliver: bool = True,
           deliver_format: str = 'docx', project: str = '', verifier: str = '') -> dict:
    """Validate and store one request (called by the dashboard). Raises ValueError."""
    text = (text or '').strip()
    if not text:
        raise ValueError('내용을 입력하세요.')
    if len(text) > MAX_TEXT:
        raise ValueError(f'지시는 {MAX_TEXT}자 이하로 입력하세요.')
    allowed = collab.heads()
    if head not in allowed:
        raise ValueError('헤드는 GPT·Claude·Gemini 중 하나입니다.')
    verifier = (verifier or '').strip()
    if verifier and (verifier not in allowed or verifier == head):
        raise ValueError('검증은 헤드와 다른 GPT·Claude·Gemini 중 하나입니다.')
    if collab.SECRET_RE.search(text):
        raise ValueError('키나 비밀번호처럼 보이는 내용이 있어 받지 않았습니다.')
    if len(files) > MAX_FILES:
        raise ValueError(f'첨부는 {MAX_FILES}개까지입니다.')
    decoded, total = [], 0
    for i, f in enumerate(files, 1):
        name = clean_name(f.get('name', ''), i)
        if PurePosixPath(name).suffix not in ALLOWED_EXT:
            raise ValueError(f'지원하지 않는 형식: {f.get("name")}')
        try:
            data = base64.b64decode(str(f.get('data', '')), validate=True)
        except (ValueError, TypeError):
            raise ValueError(f'파일을 읽지 못했습니다: {f.get("name")}') from None
        if len(data) > MAX_FILE_BYTES:
            raise ValueError(f'파일 하나는 10MB 이하여야 합니다: {f.get("name")}')
        total += len(data)
        decoded.append((name, data))
    if deliver_format not in ('docx', 'pdf'):
        raise ValueError('결과 파일 형식은 Word 또는 PDF만 됩니다.')
    project = (project or '').strip()
    if project.startswith('local:'):
        import workspace as _workspace
        try:
            _workspace.find(state, project)       # local-first project (requirements 5절)
        except _workspace.Refused as exc:
            raise ValueError(str(exc)) from exc
    elif project:
        import projects as _projects
        if not _projects.valid_repo(project):
            raise ValueError('프로젝트(저장소) 이름이 올바르지 않습니다.')
        if _projects.is_current(project):
            project = ''          # the current repository is the default target
    if parent and not PARENT_RE.match(parent):
        raise ValueError('이전 작업 번호가 올바르지 않습니다.')
    if reuse:
        # re-run / edit of an earlier request: reuse its attachments (kept in inbox/done/<id>/files)
        if not REQUEST_RE.match(reuse):
            raise ValueError('이전 요청 번호가 올바르지 않습니다.')
        old = inbox_dir(state) / 'done' / reuse / 'files'
        for p in sorted(old.glob('*')) if old.is_dir() else []:
            if p.is_file() and p.name not in [n for n, _ in decoded] and len(decoded) < MAX_FILES:
                data = p.read_bytes()
                total += len(data)
                decoded.append((p.name, data))
    if total > MAX_TOTAL_BYTES:
        raise ValueError('첨부 전체는 25MB 이하여야 합니다.')
    request_id = datetime.now().strftime('%Y%m%d-%H%M%S-') + secrets.token_hex(2)
    folder = inbox_dir(state) / request_id
    (folder / 'files').mkdir(parents=True)
    for name, data in decoded:
        (folder / 'files' / name).write_bytes(data)
    meta = {'id': request_id, 'text': text, 'head': head, 'created': now(),
            'files': [n for n, _ in decoded], 'apply': bool(apply), 'public': bool(public),
            'parent': parent, 'deliver': bool(deliver), 'deliver_format': deliver_format,
            'project': project, **({'verifier': verifier} if verifier else {})}
    (folder / 'request.json').write_text(json.dumps(meta, ensure_ascii=False), 'utf-8')
    log(state, {'kind': 'request', 'request': request_id, 'text': text, 'head': head, 'public': bool(public),
                'apply': bool(apply), 'files': meta['files'], 'parent': parent, 'deliver': bool(deliver),
                'deliver_format': deliver_format, 'project': project,
                **({'verifier': verifier} if verifier else {})})
    (state / 'wake').write_text(now(), 'utf-8')
    return meta


def pending(state: Path) -> list[Path]:
    folder = inbox_dir(state)
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.is_dir() and (p / 'request.json').is_file())


def task_for(meta: dict) -> dict:
    # No hyphens: a double-click selects the whole ID (CHAT_20261118_183418_5D20).
    task_id = 'CHAT_' + re.sub(r'[^A-Z0-9]', '_', meta['id'].upper())[:40]
    attachments = [f'{collab.INBOX_DIR}/{task_id}/{n}' for n in meta['files']]
    return {
        'schema': 1, 'id': task_id, 'repository': collab.REPO, 'branch': collab.BRANCH,
        'status': 'approved', 'priority': 2, 'agent': 'gemini',
        'roles': {'head': meta['head'], **({'verifier': meta['verifier']} if meta.get('verifier')
                                            and meta['verifier'] != meta['head'] else {})},
        'sensitive': False, 'request': meta['id'],
        'apply': bool(meta.get('apply', False)),
        'public': bool(meta.get('public', False)),
        'deliver': meta.get('deliver', True) is not False,
        'deliver_format': meta.get('deliver_format') if meta.get('deliver_format') in ('docx', 'pdf') else 'docx',
        'goal': meta['text'], 'attachments': attachments, 'parent': meta.get('parent', ''),
        'allowed_files': [f'tools/ai-collab/reports/{task_id}.md'], 'checks': [],
        **({'project': meta['project']} if meta.get('project') else {}),
    }


def write_into(work: Path, request: Path, task: dict) -> list[str]:
    """Write the task file and attachments into a clone; return repo paths."""
    paths = [f'{collab.TASK_DIR}/{task["id"]}.json']
    (work / paths[0]).write_text(json.dumps(task, ensure_ascii=False, indent=2) + '\n', 'utf-8')
    for rel in task['attachments']:
        target = work / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(request / 'files' / PurePosixPath(rel).name, target)
        paths.append(rel)
    return paths


def archive(state: Path, request: Path) -> None:
    done = inbox_dir(state) / 'done'
    done.mkdir(parents=True, exist_ok=True)
    os.replace(request, done / request.name)
