"""AI Commander as an MCP tool server (requirements 4절 AI-03, 2026-12-06).

A local MCP client on this PC (Claude Desktop, Claude Code, any stdio MCP client) can use
AI Commander's existing functions as tools. Standard input/output only: nothing listens on
the network, no key or token is stored, and the dashboard/Runner APIs stay as they are.

    python tools/ai-collab/mcp_server.py                 # read-only tools (default)
    python tools/ai-collab/mcp_server.py --allow-submit  # also lets the client hand over a task

Tools (read-only unless noted):
    commander_status   Runner state, current task, AI on/off, usage blocks
    recent_requests    Last requests and results from the conversation log (secrets masked)
    storage_places     Places the user allowed in the explorer (default: none)
    list_folder        One folder inside an allowed place
    read_text_file     A text file inside an allowed place (size-limited, secrets masked)
    local_projects     Local projects in this PC's workspace, or one project's commit history
    list_apps/open_app (only with --allow-apps) start an app the user marked "AI 실행",
                       optionally with one file from an allowed place; no typing/clicking
    submit_task        (only with --allow-submit) a new request, same checks as the dashboard;
                       automatic apply is off unless the client asks and the flag allows it
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import collab  # noqa: E402
import explorer  # noqa: E402
import inbox  # noqa: E402
import status as status_board  # noqa: E402
import workspace  # noqa: E402

PROTOCOL = '2025-06-18'
SUPPORTED = ('2025-06-18', '2025-03-26', '2024-11-05')
MAX_TEXT_READ = 200 * 1024
NAME = 'ai-commander'


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text('utf-8'))
    except (OSError, ValueError):
        return default


def read_jsonl(path: Path, limit: int) -> list[dict]:
    try:
        lines = path.read_text('utf-8').splitlines()[-limit:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def mask(value):
    if isinstance(value, str):
        return collab.mask_secrets(value)
    if isinstance(value, list):
        return [mask(v) for v in value]
    if isinstance(value, dict):
        return {k: mask(v) for k, v in value.items()}
    return value


# ---- tools ------------------------------------------------------------------------------
def t_status(state: Path, args: dict) -> dict:
    st = read_json(state / 'status.json', {})
    task = st.get('task') or {}
    return mask({'updated': st.get('updated', ''), 'runner': st.get('runner', {}),
                 'task': {k: task.get(k) for k in ('id', 'goal', 'state', 'roles', 'started', 'steps') if k in task},
                 'agents': read_json(state / 'agents.json', {}),
                 'usage_blocks': read_json(state / 'quota.json', {})})


def t_recent(state: Path, args: dict) -> dict:
    limit = max(1, min(50, int(args.get('limit') or 10)))
    keep = ('ts', 'kind', 'request', 'task', 'text', 'head', 'verifier', 'state', 'summary', 'result',
            'report', 'error')
    rows = [{k: str(e[k])[:2000] for k in keep if k in e}
            for e in read_jsonl(inbox.conversation_file(state), 400)]
    return {'entries': mask(rows[-limit * 4:])}


def t_places(state: Path, args: dict) -> dict:
    roots = explorer.load(state).get('roots', [])
    return {'places': [{'root': r['id'], 'label': r.get('label') or r['path'], 'path': r['path']} for r in roots],
            'note': '사용자가 상태판 탐색기에서 허용한 곳만 보입니다. 없으면 아직 허용된 곳이 없습니다.'}


def t_list(state: Path, args: dict) -> dict:
    return explorer.list_dir(state, str(args.get('root', '')), str(args.get('path', '') or ''))


def t_read(state: Path, args: dict) -> dict:
    target = explorer.open_file(state, str(args.get('root', '')), str(args.get('path', '')))
    data = target.read_bytes()[:MAX_TEXT_READ + 1]
    if b'\0' in data[:4096]:
        raise explorer.Denied('텍스트 파일만 읽을 수 있습니다.')
    text = data[:MAX_TEXT_READ].decode('utf-8', errors='replace')
    return {'path': str(args.get('path')), 'truncated': len(data) > MAX_TEXT_READ,
            'text': collab.mask_secrets(text)}


def t_local(state: Path, args: dict) -> dict:
    name = str(args.get('name', '') or '')
    if name:
        return {'project': workspace.info(workspace.find(state, name)), 'history': workspace.history(state, name)}
    return {'workspace': str(workspace.root(state)), 'projects': workspace.list_projects(state)}


def t_apps(state: Path, args: dict) -> dict:
    import apps
    return {'apps': apps.ai_list(state),
            'note': '사용자가 상태판에서 "AI 실행"을 켠 앱만 보입니다. 열 파일은 허용된 저장 위치 안에서만 고를 수 있습니다.'}


def t_open_app(state: Path, args: dict) -> dict:
    import apps
    return apps.launch(state, str(args.get('app', '')), by='ai', root=str(args.get('root', '') or ''),
                       path=str(args.get('path', '') or ''))


def t_submit(state: Path, args: dict, allow_apply: bool = False) -> dict:
    apply = bool(args.get('apply')) and allow_apply
    meta = inbox.submit(state, str(args.get('text', '')), str(args.get('head', '')), [],
                        apply=apply, public=False, verifier=str(args.get('verifier', '') or ''),
                        project=str(args.get('project', '') or ''))
    return {'accepted': True, 'request': meta.get('id', ''), 'apply': apply,
            'note': '상태판 대화창과 commander_status로 진행을 확인할 수 있습니다.'}


AI = {'type': 'string', 'enum': list(collab.HEADS)}
TOOLS = {
    'commander_status': (t_status, '현재 Runner 상태, 진행 중 작업, AI 켜짐/꺼짐, 사용 한도를 봅니다 (읽기 전용).',
                         {'type': 'object', 'properties': {}, 'additionalProperties': False}),
    'recent_requests': (t_recent, '최근 지시와 결과를 대화 기록에서 봅니다 (읽기 전용, 비밀값 가림).',
                        {'type': 'object', 'properties': {'limit': {'type': 'integer', 'minimum': 1, 'maximum': 50}},
                         'additionalProperties': False}),
    'storage_places': (t_places, '사용자가 허용한 저장장치·폴더 목록 (기본은 없음).',
                       {'type': 'object', 'properties': {}, 'additionalProperties': False}),
    'list_folder': (t_list, '허용된 곳 안의 폴더 하나를 나열합니다 (읽기 전용).',
                    {'type': 'object', 'properties': {'root': {'type': 'string'}, 'path': {'type': 'string'}},
                     'required': ['root'], 'additionalProperties': False}),
    'read_text_file': (t_read, '허용된 곳 안의 텍스트 파일을 읽습니다 (200KB까지, 비밀값 가림).',
                       {'type': 'object', 'properties': {'root': {'type': 'string'}, 'path': {'type': 'string'}},
                        'required': ['root', 'path'], 'additionalProperties': False}),
    'local_projects': (t_local, '이 PC 작업 공간의 로컬 프로젝트 목록, 또는 name을 주면 그 프로젝트의 커밋 이력 (읽기 전용).',
                       {'type': 'object', 'properties': {'name': {'type': 'string'}}, 'additionalProperties': False}),
}
APPS = {
    'list_apps': (t_apps, 'AI가 실행해도 된다고 사용자가 허용한 앱 목록.',
                  {'type': 'object', 'properties': {}, 'additionalProperties': False}),
    'open_app': (t_open_app, '허용된 앱을 실행합니다. root/path를 주면 허용된 저장 위치 안의 그 파일을 그 앱으로 엽니다. '
                             '앱 안에서 입력·클릭은 하지 않습니다.',
                 {'type': 'object', 'properties': {'app': {'type': 'string'}, 'root': {'type': 'string'},
                                                   'path': {'type': 'string'}},
                  'required': ['app'], 'additionalProperties': False}),
}
SUBMIT = ('submit_task', t_submit, 'AI커맨더에 새 작업을 지시합니다. 상태판과 같은 검사를 거치고, 자동 적용은 기본 꺼짐.',
          {'type': 'object', 'properties': {'text': {'type': 'string', 'maxLength': inbox.MAX_TEXT},
                                            'head': AI, 'verifier': AI, 'apply': {'type': 'boolean'},
                                            'project': {'type': 'string', 'maxLength': 120}},
           'required': ['text', 'head'], 'additionalProperties': False})


def validate(schema: dict, args) -> str:
    """Small JSON-schema check for the shapes used above. Returns an error or ''."""
    if not isinstance(args, dict):
        return 'arguments must be an object'
    props = schema.get('properties', {})
    for key in schema.get('required', []):
        if key not in args:
            return f'missing argument: {key}'
    for key, value in args.items():
        spec = props.get(key)
        if spec is None:
            if schema.get('additionalProperties') is False:
                return f'unknown argument: {key}'
            continue
        kind = spec.get('type')
        ok = {'string': isinstance(value, str), 'boolean': isinstance(value, bool),
              'integer': isinstance(value, int) and not isinstance(value, bool)}.get(kind, True)
        if not ok:
            return f'{key} must be {kind}'
        if 'enum' in spec and value not in spec['enum']:
            return f'{key} must be one of {", ".join(spec["enum"])}'
        if kind == 'integer' and not (spec.get('minimum', value) <= value <= spec.get('maximum', value)):
            return f'{key} out of range'
        if kind == 'string' and len(value) > spec.get('maxLength', 10**6):
            return f'{key} too long'
    return ''


class Server:
    def __init__(self, state: Path, allow_submit: bool = False, allow_apply: bool = False,
                 allow_apps: bool = False):
        self.state = state
        self.tools = dict(TOOLS)
        if allow_apps:
            self.tools.update(APPS)
        if allow_submit:
            name, fn, desc, schema = SUBMIT
            self.tools[name] = ((lambda s, a: fn(s, a, allow_apply)), desc, schema)

    def handle(self, msg: dict) -> dict | None:
        mid, method = msg.get('id'), msg.get('method')
        if mid is None:          # notification (e.g. notifications/initialized): no answer
            return None
        try:
            if method == 'initialize':
                asked = (msg.get('params') or {}).get('protocolVersion')
                return self.ok(mid, {'protocolVersion': asked if asked in SUPPORTED else PROTOCOL,
                                     'capabilities': {'tools': {'listChanged': False}},
                                     'serverInfo': {'name': NAME, 'version': '1.0'}})
            if method == 'ping':
                return self.ok(mid, {})
            if method == 'tools/list':
                return self.ok(mid, {'tools': [{'name': n, 'description': d, 'inputSchema': s}
                                               for n, (_, d, s) in self.tools.items()]})
            if method == 'tools/call':
                params = msg.get('params') or {}
                name, args = params.get('name'), params.get('arguments') or {}
                if name not in self.tools:
                    return self.err(mid, -32602, f'unknown tool: {name}')
                fn, _, schema = self.tools[name]
                problem = validate(schema, args)
                if problem:
                    return self.err(mid, -32602, problem)
                try:
                    result = fn(self.state, args)
                except (ValueError, explorer.Denied, workspace.Refused, OSError) as exc:   # tool error, shown to the AI
                    text = collab.mask_secrets(str(exc))[:300] if not isinstance(exc, OSError) else '읽지 못했습니다.'
                    return self.ok(mid, {'content': [{'type': 'text', 'text': text}], 'isError': True})
                return self.ok(mid, {'content': [{'type': 'text', 'text': json.dumps(result, ensure_ascii=False)}],
                                     'structuredContent': result, 'isError': False})
            return self.err(mid, -32601, f'method not found: {method}')
        except Exception as exc:   # noqa: BLE001  never crash the client session
            return self.err(mid, -32603, collab.mask_secrets(str(exc))[:200])

    @staticmethod
    def ok(mid, result):
        return {'jsonrpc': '2.0', 'id': mid, 'result': result}

    @staticmethod
    def err(mid, code, message):
        return {'jsonrpc': '2.0', 'id': mid, 'error': {'code': code, 'message': message}}

    def serve(self, inp=None, out=None) -> None:
        inp = inp or sys.stdin
        out = out or sys.stdout
        for line in inp:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                reply = self.err(None, -32700, 'parse error')
            else:
                reply = self.handle(msg) if isinstance(msg, dict) else self.err(None, -32600, 'invalid request')
            if reply is not None:
                out.write(json.dumps(reply, ensure_ascii=False) + '\n')
                out.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='AI Commander MCP tool server (stdio)')
    parser.add_argument('--allow-submit', action='store_true', help='submit_task 도구도 노출')
    parser.add_argument('--allow-apps', action='store_true',
                        help='list_apps/open_app 도구도 노출 (앱별 "AI 실행"을 켠 앱만)')
    parser.add_argument('--allow-apply', action='store_true',
                        help='submit_task가 apply=true를 요청하면 승인 범위 자동 적용을 허용')
    args = parser.parse_args(argv)
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding='utf-8')
        except (AttributeError, ValueError):
            pass
    Server(status_board.state_dir(collab.BASE), args.allow_submit, args.allow_apply, args.allow_apps).serve()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
