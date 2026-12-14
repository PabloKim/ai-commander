"""Rules the head AI must follow, read from the repository (CEO 2026-11-18).

The dashboard ⚙ 설정 picks rule files and sections; the Runner reads them at each task start and
puts the selected text into the head's plan/integration prompts. The rule files themselves are not
copied or changed here: agent.md (global) stays the canonical source.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import re
from pathlib import Path

import collab

ROOT = Path(__file__).resolve().parents[2]
MAX_CHARS = 9000            # head prompt budget for rules
DEFAULT = {
    'version': 2,
    'enabled': True,
    'sources': [
        {'path': 'agent.md', 'label': '전역 지침',
         'sections': ['0.', '1.1', '1.2', '1.3', '1.4', '1.6', '4.']},
        {'path': 'tools/ai-collab/RULES.md', 'label': 'AI커맨더 규칙', 'sections': ['1.', '2.', '3.', '4.', '5.']},
    ],
}
HEAD_RE = re.compile(r'^(#{2,3})\s+(.+?)\s*$')
PATH_RE = re.compile(r'^[\w가-힣 .()/-]{1,160}\.md$')


def config_file(state: Path) -> Path:
    return state / 'rules.json'


def load_config(state: Path) -> dict:
    try:
        data = json.loads(config_file(state).read_text('utf-8'))
        if isinstance(data, dict) and isinstance(data.get('sources'), list):
            if data.get('version', 1) < 2:   # 2026-11-18: AI Commander RULES.md made → applied once by default
                if not any(s.get('path') == 'tools/ai-collab/RULES.md' for s in data['sources']):
                    data['sources'].append(json.loads(json.dumps(DEFAULT['sources'][1])))
                data['version'] = 2
            return data
    except (OSError, ValueError):
        pass
    return json.loads(json.dumps(DEFAULT))


def safe_path(rel: str, root: Path = ROOT) -> Path:
    rel = str(rel or '').strip().replace('\\', '/')
    if not PATH_RE.match(rel) or '..' in rel.split('/') or rel.startswith('/'):
        raise ValueError('규칙 파일은 저장소 안의 .md 경로만 가능합니다.')
    path = (root / rel).resolve()
    if root.resolve() not in path.parents:
        raise ValueError('저장소 밖 파일은 쓸 수 없습니다.')
    return path


def sections(text: str) -> list[dict]:
    """## / ### headings → [{id, title, level, body}]; id is the number prefix ('1.2', '4.') or title."""
    out, cur = [], None
    for line in text.splitlines():
        m = HEAD_RE.match(line)
        if m:
            title = m.group(2)
            num = re.match(r'^(\d+(?:\.\d+)*\.?)', title)
            cur = {'id': num.group(1) if num else title[:40], 'title': title, 'level': len(m.group(1)), 'body': [line]}
            out.append(cur)
        elif cur:
            cur['body'].append(line)
    for s in out:
        s['body'] = '\n'.join(s['body']).strip()
    return out


def pick(secs: list[dict], wanted: list[str]) -> list[dict]:
    """A level-2 pick ('1.') includes its level-3 children; avoid sending a section twice."""
    chosen, inside = [], False
    for s in secs:
        if s['level'] == 2:
            inside = s['id'] in wanted
        if s['id'] in wanted or (inside and s['level'] == 3):
            chosen.append(s)
    return chosen


def describe(state: Path, root: Path = ROOT) -> dict:
    """For the settings panel: each source with its sections, which are on, and the prompt size."""
    cfg = load_config(state)
    out = []
    for src in cfg['sources']:
        item = {'path': src.get('path', ''), 'label': src.get('label', ''), 'exists': False, 'sections': []}
        try:
            text = safe_path(item['path'], root).read_text('utf-8')
            item['exists'] = True
            on = src.get('sections') or []
            item['sections'] = [{'id': s['id'], 'title': s['title'], 'level': s['level'], 'chars': len(s['body']),
                                 'on': s['id'] in on} for s in sections(text)]
        except (OSError, ValueError):
            pass
        out.append(item)
    text = digest(state, root)
    return {'enabled': cfg.get('enabled', True), 'sources': out, 'chars': len(text), 'max': MAX_CHARS,
            'catalog': catalog(state, root)}


# Only real rule documents (agent.md 0절 8항): progress logs such as INSTRUCTIONS.md and README.md are
# instructions/history, not rules (CEO 2026-11-18 13:32).
CATALOG = ('agent.md', '*/RULES.md', '*규칙*.md', '*지침*.md')


def origin(rel: str) -> str:
    """Where a rule/guide was made: global, AI Commander, or a project."""
    if rel == 'agent.md':
        return '전역 지침 (헌법)'
    if rel.startswith('tools/ai-collab/'):
        return 'AI커맨더 규칙 (법률)'
    m = re.match(r'projects/([^/]+)/', rel)
    return f'프로젝트 · {m.group(1)} (법률)' if m else '기타 규칙'


def catalog(state: Path, root: Path = ROOT) -> list[dict]:
    """Rule/guide documents in the repository, grouped by origin, with how many sections are applied."""
    applied = {}
    for src in load_config(state)['sources']:
        applied[src.get('path')] = applied.get(src.get('path'), 0) + len(src.get('sections') or [])
    tracked = collab.git(root, 'ls-files', '*.md', check=False).stdout.splitlines()
    out = []
    for rel in tracked:
        if '/reports/' not in rel and any(fnmatch.fnmatch(rel, g) for g in CATALOG):
            ts = collab.git(root, 'log', '-1', '--format=%ct', '--', rel, check=False).stdout.strip()
            out.append({'path': rel, 'origin': origin(rel), 'name': Path(rel).name, 'applied': applied.get(rel, 0),
                        'updated': int(ts) if ts.isdigit() else 0})
    order = lambda d: (not d['origin'].startswith('전역'), not d['origin'].startswith('AI커맨더'), d['origin'], d['path'])
    return sorted(out, key=order)


def read_doc(state: Path, rel: str, root: Path = ROOT) -> dict:
    path = safe_path(rel, root)
    text = path.read_text('utf-8')
    on = []
    for src in load_config(state)['sources']:
        if src.get('path') == rel:
            on += src.get('sections') or []
    return {'path': rel, 'origin': origin(rel), 'text': text, 'hash': hashlib.sha1(text.encode()).hexdigest(),
            'sections': [{'id': x['id'], 'title': x['title'], 'level': x['level'], 'chars': len(x['body']),
                          'on': x['id'] in on} for x in sections(text)]}


def write_doc(state: Path, rel: str, text: str, base: str, root: Path = ROOT) -> dict:
    """Save an edited rule file and commit it to main (CEO 2026-11-18: 팝업 수정·저장).
    Refused while a task runs (a new main commit would stop that task's publish) or if the file
    changed since it was opened."""
    try:
        running = (json.loads((state / 'status.json').read_text('utf-8')) or {}).get('task')
    except (OSError, ValueError):
        running = None
    if running:
        raise ValueError(f'작업 {running.get("id", "")} 진행 중에는 저장할 수 없음. 끝난 뒤 저장하세요.')
    if collab.SECRET_RE.search(text or ''):
        raise ValueError('키나 비밀번호처럼 보이는 내용이 있어 저장하지 않았습니다.')
    if not text.strip() or len(text) > 400_000:
        raise ValueError('내용이 비었거나 너무 깁니다.')
    path = safe_path(rel, root)
    collab.git(root, 'pull', '--ff-only', '--quiet', check=False)
    current = path.read_text('utf-8')
    if hashlib.sha1(current.encode()).hexdigest() != base:
        raise ValueError('연 뒤에 파일이 바뀌었습니다. 다시 열어서 고쳐 주세요.')
    path.write_text(text if text.endswith('\n') else text + '\n', 'utf-8', newline='\n')
    collab.git(root, 'add', '--', rel)
    collab.git(root, 'commit', '-q', '-m', f'rules: {rel} edited from AI Commander settings', '--', rel)
    pushed = collab.git(root, 'push', '-q', 'origin', 'HEAD:main', check=False)
    if pushed.returncode:
        collab.git(root, 'reset', '-q', '--hard', 'HEAD~1', check=False)
        raise ValueError('GitHub에 올리지 못해 저장을 되돌렸습니다: ' + collab.mask_secrets(pushed.stderr)[:200])
    return read_doc(state, rel, root)


def digest(state: Path, root: Path = ROOT) -> str:
    cfg = load_config(state)
    if not cfg.get('enabled', True):
        return ''
    parts, seen = [], set()
    for src in cfg['sources']:
        try:
            text = safe_path(src.get('path', ''), root).read_text('utf-8')
        except (OSError, ValueError):
            continue
        for s in pick(sections(text), src.get('sections') or []):
            key = (src.get('path'), s['id'])
            if key not in seen:
                seen.add(key)
                parts.append(s['body'])
    text = '\n\n'.join(parts)
    return text[:MAX_CHARS] + ('\n…(규칙 길이 제한으로 잘림)' if len(text) > MAX_CHARS else '')


def save(state: Path, data: dict, root: Path = ROOT) -> dict:
    if not isinstance(data, dict) or not isinstance(data.get('sources'), list) or len(data['sources']) > 8:
        raise ValueError('규칙 설정 형식이 잘못됐습니다.')
    clean = {'version': 2, 'enabled': data.get('enabled') is not False, 'sources': []}
    for src in data['sources']:
        path = str(src.get('path', ''))
        if not safe_path(path, root).is_file():
            raise ValueError(f'규칙 파일이 없습니다: {path}')
        clean['sources'].append({'path': path, 'label': str(src.get('label', ''))[:30] or '규칙',
                                 'sections': [str(x)[:40] for x in (src.get('sections') or [])][:60]})
    config_file(state).write_text(json.dumps(clean, ensure_ascii=False, indent=1), 'utf-8')
    return clean
