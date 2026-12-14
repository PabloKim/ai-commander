"""User-added AI model providers (CEO 2026-12-09: "새로운 모델이 나왔을때 유저가 추가로 연결").

A user connects a new model service without a code change: name, API address (OpenAI-compatible
or Anthropic Messages format), model IDs and the key. First case: KRAFTON Raon
(https://raon-api.krafton.ai/v1, OpenAI format).

Rules kept (tools/ai-collab/RULES.md):
  * RULES 1: only free services. The user must confirm "free, no card registered" to add one.
  * RULES 2: these models join the free public worker slot (member 'kilo'): public tasks only,
    never head, verifier or auto-apply.
  * RULES 3: candidates.DENY_WORDS (Chinese models, EXAONE, auto routers) still apply.
  * RULES 6: the key goes only to the gitignored secrets.local.env as AIC_KEY_<NAME>. The
    provider list (.ai-commander/candidates/providers.json) never holds a key.

Model IDs inside AI커맨더: ``custom/<provider>/<model>``.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collab  # noqa: E402

PREFIX = 'custom/'
FORMATS = ('openai', 'anthropic')
NAME_RE = re.compile(r'^[a-z0-9][a-z0-9-]{1,29}$')
MODEL_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,99}$')
LOCAL_HOSTS = ('localhost', '127.0.0.1', '[::1]')
DEFAULT_LIMIT = 60          # own safety cap per hour when the service publishes none
ANTHROPIC_VERSION = '2023-06-01'
MAX_TOKENS = 8192


def key_env(name: str) -> str:
    return 'AIC_KEY_' + name.upper().replace('-', '_')


def _file() -> Path:
    import candidates
    return candidates.home() / 'providers.json'


def load() -> list[dict]:
    try:
        data = json.loads(_file().read_text('utf-8'))
    except (OSError, ValueError):
        return []
    return [p for p in data if isinstance(p, dict) and NAME_RE.match(str(p.get('name', '')))] \
        if isinstance(data, list) else []


def _write(items: list[dict]) -> None:
    path = _file()
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=1), 'utf-8')
    os.replace(tmp, path)


def get(name: str) -> dict | None:
    return next((p for p in load() if p['name'] == name), None)


def api_key(name: str) -> str:
    collab.load_local_secrets()
    return os.environ.get(key_env(name), '').strip()


def _save_key(name: str, key: str | None) -> None:
    """Replace (or with None remove) the AIC_KEY_<NAME> line in secrets.local.env."""
    env = key_env(name)
    path = collab.SECRETS_FILE
    try:
        lines = path.read_bytes().replace(b'\x00', b'').decode('utf-8', 'ignore').splitlines()
    except OSError:
        lines = []
    lines = [ln for ln in lines if not ln.strip().lstrip('﻿').startswith(env + '=')]
    if key:
        lines.append(f'{env}={key}')
    path.write_text('\n'.join(lines) + '\n', 'utf-8')
    os.environ.pop(env, None)          # reload the new value on next use
    if key:
        os.environ[env] = key
        if key not in collab._LOADED_SECRETS:   # masked in every log from now on
            collab._LOADED_SECRETS.append(key)


def check_url(url: str) -> str:
    url = str(url or '').strip().rstrip('/')
    m = re.match(r'^(https?)://([^/\s?#@]+)(/[^\s?#]*)?$', url)
    if not m:
        raise ValueError('API 주소 형식이 아닙니다 (예: https://raon-api.krafton.ai/v1).')
    host = m.group(2).split(':')[0].lower()
    if m.group(1) == 'http' and host not in LOCAL_HOSTS:
        raise ValueError('https 주소만 쓸 수 있습니다 (이 PC의 localhost만 http 허용).')
    return url


def save(name: str, base_url: str, fmt: str, models: list[str], key: str | None,
         free_confirmed: bool, limit_per_hour: int | None = None, *, display_name=None,
         model_names=None, route_kind=None) -> dict:
    """Add or update one provider. key=None/'' keeps the stored key."""
    import candidates
    name = str(name or '').strip().lower()
    if not NAME_RE.match(name):
        raise ValueError('이름은 영문 소문자·숫자·- 2~30자입니다 (예: raon).')
    if fmt not in FORMATS:
        raise ValueError('형식은 openai 또는 anthropic입니다.')
    if not free_confirmed and not candidates.paid_allowed():
        raise ValueError('무료이고 결제수단을 등록하지 않은 서비스만 연결할 수 있습니다. 확인란을 체크하거나 설정에서 유료 API를 허용하세요.')
    base_url = check_url(base_url)
    models = [str(m).strip() for m in (models or []) if str(m).strip()]
    if not models:
        raise ValueError('모델 ID를 하나 이상 넣으세요.')
    for m in models:
        if not MODEL_RE.match(m):
            raise ValueError(f'모델 ID 형식이 아닙니다: {m[:60]}')
        reason = candidates.deny_reason(f'{name}/{m}', custom=True)
        if reason:
            raise ValueError(f'쓰지 않는 모델·자동 라우터입니다(규칙 3): {reason}')
    key = str(key or '').strip()
    if key and (len(key) < 8 or re.search(r'\s', key)):
        raise ValueError('API 키 형식이 아닙니다.')
    if not key and not api_key(name):
        raise ValueError('API 키를 넣으세요.')
    limit = int(limit_per_hour or DEFAULT_LIMIT)
    if not 1 <= limit <= 10000:
        raise ValueError('시간당 한도는 1~10000회입니다.')
    entry = {'name': name, 'base_url': base_url, 'format': fmt, 'models': list(dict.fromkeys(models)),
             'free_confirmed': bool(free_confirmed), 'free_limit_per_hour': limit,
             'added': time.strftime('%Y-%m-%dT%H:%M:%S')}
    previous = get(name) or {}
    # Display metadata only; never infer a gateway from a vendor name or URL.
    # Manual edits preserve known names; deleted model IDs lose their metadata.
    entry['display_name'] = str(display_name or previous.get('display_name') or name)[:120]
    old_names = previous.get('model_names') or {}
    new_names = model_names if isinstance(model_names, dict) else {}
    entry['model_names'] = {m: str(new_names.get(m) or old_names.get(m) or m)[:160] for m in entry['models']}
    kind = route_kind if route_kind in ('gateway', 'direct') else previous.get('route_kind')
    if kind in ('gateway', 'direct'):
        entry['route_kind'] = kind
    items = [p for p in load() if p['name'] != name] + [entry]
    if key:
        _save_key(name, key)
    _write(items)
    return public(entry)


def remove(name: str) -> bool:
    items = load()
    rest = [p for p in items if p['name'] != name]
    if len(rest) == len(items):
        return False
    _write(rest)
    _save_key(name, None)
    return True


def public(p: dict) -> dict:
    """What the dashboard may show: never the key."""
    return {k: p.get(k) for k in ('name', 'base_url', 'format', 'models', 'free_limit_per_hour', 'added', 'display_name', 'model_names', 'route_kind', 'free_confirmed')} \
        | {'has_key': bool(api_key(p['name'])), 'ids': [PREFIX + p['name'] + '/' + m for m in p.get('models', [])]}


def listing() -> list[dict]:
    return [public(p) for p in load()]


def split(model: str) -> tuple[dict | None, str]:
    """custom/<name>/<api model> -> (provider, api model)."""
    rest = str(model)[len(PREFIX):] if str(model).startswith(PREFIX) else ''
    name, _, api_model = rest.partition('/')
    p = get(name) if name else None
    if p and api_model in p.get('models', []):
        return p, api_model
    return None, api_model


def register(allowlist: dict) -> None:
    """Refresh the custom/... entries of candidates.ALLOWLIST from providers.json."""
    for mid in [k for k in allowlist if k.startswith(PREFIX)]:
        del allowlist[mid]
    for p in load():
        for m in p.get('models', []):
            allowlist[PREFIX + p['name'] + '/' + m] = {
                'provider': 'custom', 'developer': p['name'], 'country': '', 'custom': p['name'],
                'api_id': m, 'free_limit_per_hour': p.get('free_limit_per_hour') or DEFAULT_LIMIT,
                'may_train_on_prompts': True, 'checked': f'user-added {p.get("added", "")} (free confirmed)'}


# ---- HTTP -------------------------------------------------------------------------
def _http(method: str, url: str, headers: dict, body: dict | None, timeout: int) -> tuple[int, dict, str]:
    import urllib.error
    import urllib.request
    data = json.dumps(body, ensure_ascii=False).encode('utf-8') if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        **headers, 'Content-Type': 'application/json', 'User-Agent': 'AI-Mem-AICommander'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode('utf-8', 'replace')
            return r.status, json.loads(raw or '{}'), raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode('utf-8', 'replace')
        try:
            return e.code, json.loads(raw or '{}'), raw
        except ValueError:
            return e.code, {}, raw


def _request(p: dict, api_model: str, prompt: str, key: str) -> tuple[str, dict, dict]:
    base = p['base_url'].rstrip('/')
    if p['format'] == 'anthropic':
        root = base[:-3] if base.endswith('/v1') else base
        return (root + '/v1/messages',
                {'x-api-key': key, 'anthropic-version': ANTHROPIC_VERSION},
                {'model': api_model, 'max_tokens': MAX_TOKENS,
                 'messages': [{'role': 'user', 'content': prompt}]})
    return (base + '/chat/completions', {'Authorization': f'Bearer {key}'},
            {'model': api_model, 'messages': [{'role': 'user', 'content': prompt}], 'stream': False})


def _parse(fmt: str, data: dict) -> tuple[str, str | None, int | None, int | None]:
    usage = data.get('usage') or {}
    try:
        if fmt == 'anthropic':
            text = ''.join(str(b.get('text') or '') for b in data.get('content') or [] if b.get('type') == 'text')
            return text.strip(), data.get('model'), usage.get('input_tokens'), usage.get('output_tokens')
        msg = data['choices'][0]['message']
        content = msg.get('content')
        if isinstance(content, list):
            content = ''.join(str(c.get('text') or '') for c in content if isinstance(c, dict))
        return str(content or '').strip(), data.get('model'), usage.get('prompt_tokens'), usage.get('completion_tokens')
    except (KeyError, IndexError, TypeError, AttributeError):
        return '', data.get('model'), None, None


def call(model: str, prompt: str, timeout: int = 600, http=None, *, require_paid=False) -> dict:
    """One call to a user-added provider. Same result shape as candidates.call."""
    import candidates
    p, api_model = split(model)
    if not p:
        return candidates.result(model, 'blocked', '연결된 모델이 아님(설정 > 새 AI 모델 연결 확인)')
    if (require_paid or p.get('free_confirmed') is not True) and not candidates.paid_allowed():
        return candidates.result(model, 'not_free', 'Paid API permission is off')
    key = api_key(p['name'])
    if not key:
        return candidates.result(model, 'unauthorized', f'{key_env(p["name"])} 키가 secrets.local.env에 없음')
    url, headers, body = _request(p, api_model, prompt, key)
    start = time.monotonic()
    try:
        code, data, raw = (http or _http)('POST', url, headers, body, timeout)
    except (OSError, TimeoutError) as exc:
        status = 'timeout' if 'timed out' in str(exc).lower() else 'failed'
        candidates.note_call(model, status)
        return candidates.result(model, status, collab.mask_secrets(str(exc)), time.monotonic() - start)
    seconds = time.monotonic() - start
    if code != 200:
        err = data.get('error') if isinstance(data, dict) else None
        msg = collab.mask_secrets(str((err or {}).get('message') if isinstance(err, dict) else err or raw))[:400]
        status = {429: 'quota', 401: 'unauthorized', 403: 'unauthorized', 404: 'model_unavailable',
                  402: 'not_free'}.get(code) or candidates.classify(msg, 1)
        if status == 'quota':
            msg = f'usage limit ({code}): ' + msg
        candidates.note_call(model, status)
        return candidates.result(model, status, f'HTTP {code}: {msg}', seconds)
    text, actual, tin, tout = _parse(p['format'], data)
    status, error = ('done', '') if text else ('failed', '빈 응답')
    if status == 'done' and actual and api_model.split('/')[-1].lower() not in str(actual).lower() \
            and str(actual).lower() not in api_model.lower():
        status, error = 'blocked', f'요청 {api_model} ≠ 실제 {actual}'   # swapped model: fail closed
    candidates.note_call(model, status, tokens_in=tin, tokens_out=tout)
    out_dir = candidates.home() / 'out'
    out_dir.mkdir(exist_ok=True)
    out_file = out_dir / f'{time.strftime("%Y%m%d-%H%M%S")}-{p["name"]}-{status}-{uuid.uuid4().hex}.txt'
    out_file.write_text(collab.mask_secrets(text), 'utf-8')
    return candidates.result(model, status, error, seconds, model_actual=actual,
                             tokens_in=tin, tokens_out=tout, output_file=str(out_file))


def remote_models(name: str, http=None) -> list[str]:
    """Model IDs the service itself lists (GET /models). Shown to help fill the form."""
    p = get(name)
    if not p:
        raise ValueError('연결된 서비스가 아닙니다.')
    key = api_key(name)
    base = p['base_url'].rstrip('/')
    if p['format'] == 'anthropic':
        url = (base[:-3] if base.endswith('/v1') else base) + '/v1/models'
        headers = {'x-api-key': key, 'anthropic-version': ANTHROPIC_VERSION}
    else:
        url, headers = base + '/models', {'Authorization': f'Bearer {key}'}
    code, data, raw = (http or _http)('GET', url, headers, None, 30)
    if code != 200:
        raise ValueError(f'모델 목록 응답 {code}: {collab.mask_secrets(raw)[:200]}')
    return [str(m.get('id')) for m in data.get('data') or [] if isinstance(m, dict) and m.get('id')]


def probe(name: str, http=None) -> dict:
    """'연결 시험': one short call to the first model (uses 1 request)."""
    import candidates
    p = get(name)
    if not p:
        raise ValueError('연결된 서비스가 아닙니다.')
    model = PREFIX + name + '/' + p['models'][0]
    r = candidates.call(model, 'OK 라고만 답하세요.', public=True, timeout=120, http=http)
    text = ''
    if r.get('output_file'):
        try:
            text = Path(r['output_file']).read_text('utf-8')[:200]
        except OSError:
            pass
    return {'ok': r['status'] == 'done', 'status': r['status'], 'error': r.get('error', ''),
            'answer': text, 'model': r.get('model_actual') or p['models'][0], 'seconds': r.get('seconds')}


# ---- model search (CEO 2026-12-09 "검색할 수 있게 하자") ----------------------------------
# models.dev publishes one open JSON of providers (API address, SDK type) and their models
# (price per million tokens). Fetched by this PC on demand, cached for a day. Models missing
# there (e.g. new ones like Raon) are still entered by hand.
CATALOG_URL = 'https://models.dev/api.json'
CATALOG_TTL = 24 * 3600
# Free services models.dev does not list yet (same shape as api.json). KRAFTON Raon: OpenAI-compatible
# API, free for a limited time (2026-12-09). 'raon-1-mini' since the 2026-11-24 release; the preview
# ID is kept for older keys. Check with the '모델 목록' button after connecting.
EXTRA_CATALOG = {
    'raon': {'name': 'KRAFTON Raon', 'npm': '@ai-sdk/openai-compatible', 'api': 'https://raon-api.krafton.ai/v1',
             'doc': 'https://raon-console.krafton.ai/',
             'models': {'raon-1-mini': {'id': 'raon-1-mini', 'name': 'Raon-1 mini', 'cost': {'input': 0, 'output': 0},
                                        'limit': {'context': 262144}},
                        'raon-1-mini-preview': {'id': 'raon-1-mini-preview', 'name': 'Raon-1 mini (preview)',
                                                'cost': {'input': 0, 'output': 0}, 'limit': {'context': 262144}}}},
}
KNOWN_BASE = {'@ai-sdk/openai': ('openai', 'https://api.openai.com/v1'),
              '@ai-sdk/anthropic': ('anthropic', 'https://api.anthropic.com')}


def catalog(fetch=None) -> dict:
    """models.dev api.json, from the local cache when younger than a day."""
    import candidates
    path = candidates.home() / 'models_dev.json'
    try:
        if fetch is None and time.time() - path.stat().st_mtime < CATALOG_TTL:
            return json.loads(path.read_text('utf-8'))
    except (OSError, ValueError):
        pass
    try:
        if fetch:
            data = fetch(CATALOG_URL)
        else:
            import urllib.request
            req = urllib.request.Request(CATALOG_URL, headers={'User-Agent': 'AI-Mem-AICommander'})
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.loads(r.read().decode('utf-8'))
    except (OSError, ValueError) as exc:
        try:                                   # offline: an old copy is better than nothing
            return json.loads(path.read_text('utf-8'))
        except (OSError, ValueError):
            raise ValueError('모델 목록(models.dev)을 불러오지 못했습니다: ' + str(exc)[:120]) from None
    if not isinstance(data, dict):
        raise ValueError('모델 목록 형식이 다릅니다.')
    path.write_text(json.dumps(data, ensure_ascii=False), 'utf-8')
    return data


def _endpoint(p: dict) -> tuple[str, str] | None:
    npm, api = str(p.get('npm') or ''), str(p.get('api') or '').rstrip('/')
    if npm in KNOWN_BASE:
        fmt, base = KNOWN_BASE[npm]
        return fmt, api or base
    if api.startswith('https://') and npm in ('@ai-sdk/openai-compatible', '@ai-sdk/openai', ''):
        return 'openai', api
    return None    # own SDK only (no OpenAI/Anthropic-format address): cannot connect here


def search(query: str, limit: int = 200, fetch=None) -> list[dict]:
    """Models matching the query (name, ID or provider). Free first; banned models never listed;
    paid models are shown marked so the user knows why they cannot be added (RULES 1).
    Empty query: the whole list of connectable free models (CEO "모델리스트를 보여주고 선택")."""
    import candidates
    words = [w for w in str(query or '').lower().split() if w]
    out = []
    try:
        online = catalog(fetch)
    except ValueError:
        online = {}                            # offline: the built-in extras still show
    for pid, p in {**online, **EXTRA_CATALOG}.items():
        if not isinstance(p, dict) or not isinstance(p.get('models'), dict):
            continue
        ep = _endpoint(p)
        if not ep:
            continue
        name = re.sub(r'[^a-z0-9-]+', '-', str(pid).lower()).strip('-')[:30] or 'custom'
        for mid, m in p['models'].items():
            m = m if isinstance(m, dict) else {}
            mid = str(m.get('id') or mid)
            hay = f'{pid} {p.get("name", "")} {mid} {m.get("name", "")}'.lower()
            if not all(w in hay for w in words):
                continue
            cost = m.get('cost') if isinstance(m.get('cost'), dict) else None
            if not words and not (cost and not (cost.get('input') or 0) and not (cost.get('output') or 0)):
                continue                       # full list: free models only
            if candidates.deny_reason(f'{name}/{mid}', custom=True) or not MODEL_RE.match(mid):
                continue
            cost = m.get('cost') if isinstance(m.get('cost'), dict) else None
            free = bool(cost) and not (cost.get('input') or 0) and not (cost.get('output') or 0)
            out.append({'provider': str(p.get('name') or pid), 'name': name if NAME_RE.match(name) else 'custom',
                        'base_url': ep[1], 'format': ep[0], 'model': mid, 'model_name': str(m.get('name') or mid),
                        'route_kind': ('gateway' if p.get('gateway') is True else
                                       p.get('route_kind') if p.get('route_kind') in ('gateway', 'direct') else
                                       p.get('type') if p.get('type') in ('gateway', 'direct') else None),
                        'free': free, 'doc': str(p.get('doc') or ''), 'context': (m.get('limit') or {}).get('context')
                        if isinstance(m.get('limit'), dict) else None})
    out.sort(key=lambda r: (not r['free'], r['model_name'].lower(), r['provider'].lower()))
    return out[:limit]
