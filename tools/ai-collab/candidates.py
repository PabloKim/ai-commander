"""Isolated test adapter for free fallback AIs (AC-FREE-FALLBACK-20261117, stages 0-3).

Not wired into the Runner, the dashboard or the 3-AI roles. It only lets a candidate
model answer public/mock tasks so it can be compared with GPT/Claude first.

Fail closed:
  * only exact model IDs in ALLOWLIST (no auto/default routing, no Chinese-developed
    models, no EXAONE), and only `:free` IDs,
  * the CLI command must be confirmed by the CEO in a local config file
    (`.ai-commander/candidates/config.json`, gitignored) after checking `--help`;
    nothing is hard-coded from documentation,
  * prompts must be marked public and must not look like credentials,
  * requests per hour are counted against the provider's free limit,
  * any sign of billing, login trouble, policy block or quota stops the call and is
    classified, never retried on another (paid) model.

Usage (PowerShell, from the repo):
  python tools\\ai-collab\\candidates.py check
  python tools\\ai-collab\\candidates.py run --model nvidia/nemotron-3-ultra-550b-a55b:free --prompt-file x.txt --public
  python tools\\ai-collab\\candidates.py bench --model nvidia/nemotron-3-ultra-550b-a55b:free
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import threading
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collab  # noqa: E402

# Exact IDs only. Add an entry only after its free status and developer were checked
# on the provider's official page; record where and when.
ALLOWLIST = {
    'nvidia/nemotron-3-ultra-550b-a55b:free': {
        'provider': 'kilo', 'developer': 'NVIDIA', 'country': 'US',
        'checked': '2026-11-17 22:31 `kilo models kilo --verbose` on CEO PC: cost 0/0, isFree true, '
                   'variants none/medium/high, attachment false, mayTrainOnYourPrompts true '
                   '(NVIDIA trial terms: no personal/confidential data, sessions logged)',
        'may_train_on_prompts': True,
        'free_limit_per_hour': 200,   # kilo.ai/docs/gateway/usage-and-billing (per IP), verified 2026-11-17
        'cli_id': 'kilo/nvidia/nemotron-3-ultra-550b-a55b:free',   # confirmed in `kilo models kilo`
        'variant': 'medium',
    },
    # Added 2026-11-17 23:34 (CEO "1번"): other non-Chinese Kilo free models from the CEO PC's
    # `kilo models kilo --verbose` (cost 0, may train on prompts). Their variants are instant/thinking
    # only, so 'thinking' keeps the medium-or-higher rule.
    'nvidia/nemotron-3.5-super-vl:free': {
        'provider': 'kilo', 'developer': 'NVIDIA', 'country': 'US', 'free_limit_per_hour': 200,
        'cli_id': 'kilo/nvidia/nemotron-3.5-super-vl:free', 'variant': 'thinking',
        'checked': '2026-11-17 kilo models: cost 0, 120B/12B active, images, 1M ctx',
    },
    'nvidia/nemotron-3.5-lightning:free': {
        'provider': 'kilo', 'developer': 'NVIDIA', 'country': 'US', 'free_limit_per_hour': 200,
        'cli_id': 'kilo/nvidia/nemotron-3.5-lightning:free', 'variant': 'thinking',
        'checked': '2026-11-17 kilo models: cost 0, 30B/3B active, fast, 1M ctx',
    },
    'cohere/north-mini-code:free': {
        'provider': 'kilo', 'developer': 'Cohere', 'country': 'CA', 'free_limit_per_hour': 200,
        'cli_id': 'kilo/cohere/north-mini-code:free', 'variant': 'thinking',
        'checked': '2026-11-17 kilo models: cost 0, coding model 30B/3B active, 256K ctx',
    },
    # Added 2026-11-30 (CEO "좋아 반영해"): Reflection AI (US) Beam 1.0, trained from scratch,
    # 501B/23B active, 1M ctx, reasoning effort low..max. Kilo free catalogue since 2026-10-16
    # (vibecoding.app list of 2026-11-14). May train on prompts like every Kilo free entry.
    # Not yet confirmed with `kilo models kilo --verbose` on the CEO PC: an unknown model or
    # variant fails that call and kilo_chain moves on to the next model.
    'reflection/beam-free': {
        'provider': 'kilo', 'developer': 'Reflection AI', 'country': 'US', 'free_limit_per_hour': 200,
        'cli_id': 'kilo/reflection/beam-free', 'variant': 'medium', 'may_train_on_prompts': True,
        'checked': '2026-11-30 Kilo free catalogue (2026-11-14 list): cost 0, 501B/23B active, 1M ctx',
    },
}
KILO_NAMES = {   # short display names for the dashboard
    'nvidia/nemotron-3-ultra-550b-a55b:free': 'Nemotron 3 Ultra',
    'reflection/beam-free': 'Reflection Beam 1.0',
    'nvidia/nemotron-3.5-super-vl:free': 'Nemotron 3.5 Super VL',
    'nvidia/nemotron-3.5-lightning:free': 'Nemotron 3.5 Lightning',
    'cohere/north-mini-code:free': 'Cohere North Mini Code',
}   # same labels as orchestrator.MODEL_LABELS (task monitor)


_CUSTOM_LOCK = threading.RLock()
_CUSTOM_PENDING: dict[str, int] = {}


def sync_custom() -> None:
    """Load the user-added providers (providers.py) into ALLOWLIST as custom/<name>/<model>."""
    try:
        import providers
        with _CUSTOM_LOCK:
            providers.register(ALLOWLIST)
    except Exception:   # noqa: BLE001 - a broken providers.json must never stop the built-in models
        pass


def custom_models() -> list[str]:
    sync_custom()
    with _CUSTOM_LOCK:
        return [m for m, meta in ALLOWLIST.items() if meta.get('provider') == 'custom']


def kilo_free_models() -> list[dict]:
    """The free worker models the dashboard may show and pick: allow-listed, free, policy-clean only
    (CEO 2026-12-08 "보이게 하자. 단, 무료모델만"). Paid or unlisted models never appear.
    User-added providers (CEO 2026-12-09) are listed after the Kilo models."""
    out = []
    sync_custom()
    for mid, meta in list(ALLOWLIST.items()):
        if meta.get('provider') not in ('kilo', 'custom') or model_problem(mid) is not None:
            continue
        custom = meta.get('provider') == 'custom'
        out.append({'id': mid, 'name': (f"{meta['custom']} · {meta['api_id']}" if custom
                                        else KILO_NAMES.get(mid, mid.split('/')[-1])),
                    'developer': meta.get('developer', ''), 'country': meta.get('country', ''),
                    'may_train': meta.get('may_train_on_prompts', True), 'custom': custom})
    order = list(KILO_NAMES)
    out.sort(key=lambda x: order.index(x['id']) if x['id'] in order else len(order))
    return out


def paid_allowed() -> bool:
    """Settings > '유료 API 허용' (off by default, RULES 1 on the CEO's PC)."""
    return bool(load_config().get('allow_paid'))


def set_paid_allowed(on: bool) -> None:
    config = load_config()
    config['allow_paid'] = bool(on)
    (home() / 'config.json').write_text(json.dumps(config, ensure_ascii=False, indent=1), 'utf-8')


def kilo_ready() -> bool:
    """Kilo CLI configured (setup --kilo). Without it the chain uses only user-added providers."""
    return command_problem(load_config().get('command')) is None


# Kilo free calls share one per-IP free limit (200/hour), so the counter is shared too.
# Gemini API free tier (AI Studio key, project without Cloud Billing). The exact Flash model is
# chosen by `setup-gemini-api` from the key's own model list (no lite: medium level minimum).
ALLOWLIST['gemapi/flash'] = {
    'provider': 'gemapi', 'developer': 'Google', 'country': 'US', 'api_id': None,
    'checked': '2026-11-17 ai.google.dev: AI plans separate from API usage tiers; free tier needs no billing',
    'free_limit_per_hour': 60,   # own safety cap; AI Studio shows the real per-project limits
}
GEMAPI_URL = 'https://generativelanguage.googleapis.com/v1beta'
# Confirmed from `kilo run --help` (v7.8.27, CEO PC 2026-11-17 22:27): message is positional,
# -m provider/model, --format json, --dir, -f files (array, so it goes last), --pure,
# --variant reasoning effort. No --auto: without it permission requests are auto-rejected,
# which keeps the run read-only.
# The model reports attachment=false, so the prompt (with any public input files inlined)
# goes as the message text, not as an -f attachment.
RECOMMENDED_ARGS = ['run', '{prompt}', '--pure', '--format', 'json', '-m', '{model}',
                    '--variant', 'medium', '--dir', '{workdir}']
READ_ONLY_NOTE = '\n\n(파일을 수정하거나 명령을 실행하지 말고 답만 쓰세요.)'
# Developers excluded by the CEO (Chinese-developed models, EXAONE) and router aliases.
# 2026-11-17: Kilo `kilo-auto/free` routing list includes baidu/ernie-5.5-flash-preview:free.
DENY_WORDS = ('auto', 'default', 'router', 'deepseek', 'qwen', 'qwq', 'kimi', 'moonshot', 'minimax',
              'glm', 'zhipu', 'chatglm', 'baichuan', 'yi-', '01-ai', 'ernie', 'hunyuan', 'doubao',
              'internlm', 'stepfun', 'step-', 'skywork', 'exaone')
BANNED_FLAGS = ('--auto', '--yolo', 'dangerously', '--approve', 'bypass', 'full-auto', '--allow-all')
SAFETY_MARGIN = 0.75          # use at most 75% of the published free requests per hour
TIMEOUT = 600
STATUSES = ('done', 'quota', 'timeout', 'unauthorized', 'not_free', 'model_unavailable',
            'policy_block', 'blocked', 'failed')

ERROR_RULES = (
    ('quota', ('429', 'rate limit', 'too many requests', 'quota', 'usage limit')),
    ('not_free', ('payment', 'billing', 'credit', 'insufficient', 'balance', 'upgrade', 'paid plan',
                  'subscription required')),
    ('unauthorized', ('401', '403', 'unauthorized', 'not logged in', 'login required', 'sign in',
                      'authentication', 'invalid api key')),
    ('model_unavailable', ('model not found', 'unknown model', 'no such model', 'not available',
                           'deprecated', '404')),
    ('policy_block', ('data collection', 'policy', 'not allowed by your organization')),
    ('timeout', ('timed out', 'timeout')),
)


def home() -> Path:
    path = collab.local_dir('candidates')
    path.mkdir(parents=True, exist_ok=True)
    return path


def now() -> datetime:
    return datetime.now().astimezone()


def launcher(exe: str) -> str:
    """npm puts kilo.ps1, kilo.cmd and kilo side by side on Windows, and PowerShell's
    `(Get-Command kilo).Source` gives the .ps1, which Python can neither find nor start.
    Use the .cmd (or .exe) next to it instead (2026-12-08)."""
    if not isinstance(exe, str) or not exe.lower().endswith('.ps1'):
        return exe
    base = exe[:-4]
    for ext in ('.cmd', '.exe'):
        if Path(base + ext).is_file():
            return base + ext
    return base + '.cmd'


def load_config() -> dict:
    try:
        data = json.loads((home() / 'config.json').read_text('utf-8'))
        data = data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}
    argv = data.get('command')
    if isinstance(argv, list) and argv and isinstance(argv[0], str):
        data['command'] = [launcher(argv[0]), *argv[1:]]   # older configs saved the .ps1
    return data


# ---- policy checks ---------------------------------------------------------------
ROUTER_WORDS = ('auto', 'default', 'router')


def deny_reason(text: str, custom: bool = False) -> str | None:
    """RULES 3. Built-in (Kilo) models: the full deny list. User-added 'name/model' (public
    release, CEO 2026-12-09 "중국 모델도 넣어"): every developer allowed; only automatic router
    aliases in the model ID are refused, because they hide which model really answers."""
    low = str(text).lower()
    if not custom:
        for word in DENY_WORDS:
            if word in low:
                return f'금지 모델/라우터 표현 포함: {word}'
        return None
    model = low.partition('/')[2]
    last = model.split('/')[-1].split(':')[0]
    if last in ('router', 'auto', 'free', 'default') or last.endswith(('-auto', '-router')):
        return '자동 라우터 모델'
    return None


def model_problem(model: str) -> tuple[str, str] | None:
    """(status, reason) when the model may not be called, else None."""
    m = str(model or '').strip()
    low = m.lower()
    if not m:
        return 'blocked', '모델 ID가 비어 있음(자동 선택 금지)'
    reason = deny_reason(low[7:] if low.startswith('custom/') else low, custom=low.startswith('custom/'))
    if reason:
        return 'blocked', reason
    if m.startswith('custom/'):
        import providers
        p, _ = providers.split(m)
        if not p:
            return 'blocked', 'API model is not registered'
        if p.get('free_confirmed') is not True and not paid_allowed():
            return 'not_free', 'Paid API permission is off'
        return None
    if m not in ALLOWLIST:
        if m.startswith('custom/'):
            return 'blocked', '연결된 모델이 아님(설정 > 새 AI 모델 연결에서 추가)'
        if not low.endswith(':free') and not low.startswith('gemapi/'):
            return 'not_free', '무료(:free) 모델 ID가 아님'
        return 'blocked', '허용 목록에 없는 모델(공식 확인 후 ALLOWLIST에 추가 필요)'
    provider = ALLOWLIST[m]['provider']
    # Kilo names most free models '<id>:free'; some catalogue entries are '<id>-free' (Beam).
    # Both only when allow-listed; a reply that reports any cost still fails as not_free.
    if provider == 'kilo' and not low.endswith((':free', '-free')):
        return 'not_free', '무료(:free) 모델 ID가 아님'
    if provider == 'gemapi':
        cfg = load_config()
        if not cfg.get('gemapi_free_tier'):
            return 'not_free', 'Gemini API 무료 등급 확인 전(setup-gemini-api --no-billing 실행 필요)'
        if not cfg.get('gemapi_model'):
            return 'blocked', 'Gemini API 모델 미선택(setup-gemini-api 실행 필요)'
    return None


def command_problem(argv: list) -> str | None:
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        return 'CLI 명령이 설정되지 않음(config.json의 "command"에 --help로 확인한 형식을 넣어야 함)'
    if '{model}' not in ' '.join(argv):
        return '명령에 {model} 자리가 없음(모델 고정 필수)'
    if not any(p in ' '.join(argv) for p in ('{prompt}', '{prompt_file}')):
        return '명령에 {prompt} 또는 {prompt_file} 자리가 없음'
    for a in argv:
        if any(b in a.lower() for b in BANNED_FLAGS):
            return f'자동 승인·우회 옵션 금지: {a}'
    return None


def prompt_problem(prompt: str, public: bool) -> str | None:
    if not public and not load_config().get('allow_private'):
        return '공개·모의 자료라는 표시(--public)가 없음. 비공개 코드·사업 데이터 전송 금지'
    if collab.SECRET_RE.search(prompt or ''):
        return '프롬프트에 비밀값처럼 보이는 내용이 있음'
    return None


# ---- free-limit counter (separate from the Runner's quota.json) ----------------------
def _usage_file() -> Path:
    return home() / 'usage.jsonl'


def recent_calls(seconds: int = 3600, prefix: str | None = None, exclude: str | tuple | None = None) -> int:
    """Calls in the window. prefix: only models starting with it; exclude: skip models starting with it."""
    cutoff = time.time() - seconds
    n = 0
    try:
        for line in _usage_file().read_text('utf-8').splitlines():
            try:
                row = json.loads(line)
                model = str(row.get('model') or '')
                if prefix and not model.startswith(prefix) or exclude and model.startswith(exclude):
                    continue
                if row.get('t', 0) >= cutoff:
                    n += 1
            except ValueError:
                continue
    except OSError:
        pass
    return n


def hourly_budget(model: str) -> int:
    published = ALLOWLIST.get(model, {}).get('free_limit_per_hour') or 0
    return int(published * SAFETY_MARGIN)


def note_call(model: str, status: str, *, tokens_in=None, tokens_out=None) -> None:
    row = {'t': time.time(), 'model': model, 'status': status}
    for name, value in (('tokens_in', tokens_in), ('tokens_out', tokens_out)):
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            row[name] = value
    with _CUSTOM_LOCK:
        with _usage_file().open('a', encoding='utf-8') as out:
            out.write(json.dumps(row) + '\n')


# ---- result handling ---------------------------------------------------------------
def classify(text: str, returncode: int) -> str:
    low = (text or '').lower()
    for status, marks in ERROR_RULES:
        if any(m in low for m in marks):
            return status
    return 'done' if returncode == 0 else 'failed'


def _same_model(actual: str, model: str) -> bool:
    a = str(actual).lower()
    return a == model.lower() or a.endswith('/' + model.lower()) or a == str(ALLOWLIST.get(model, {}).get('cli_id', '')).lower()


def _walk(obj, key):
    """All values of `key` anywhere inside nested dicts/lists."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key:
                yield v
            yield from _walk(v, key)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v, key)


def parse_output(stdout: str) -> dict:
    """`kilo run --format json` prints one JSON event per line (opencode style). Collect text
    parts, error events, token counts, cost and the model id. Plain text output is kept as is."""
    info = {'text': '', 'model_actual': None, 'tokens_in': None, 'tokens_out': None,
            'cost': 0.0, 'errors': []}
    events = []
    for line in (stdout or '').splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except ValueError:
            events = None
            break
    if not events:
        try:
            single = json.loads(stdout)
            events = [single] if isinstance(single, dict) else None
        except ValueError:
            events = None
    if not events:
        info['text'] = (stdout or '').strip()
        return info
    texts = []
    for e in events:
        if not isinstance(e, dict):
            continue
        kind = str(e.get('type', ''))
        part = e.get('part') if isinstance(e.get('part'), dict) else {}
        if kind == 'text' or part.get('type') == 'text':
            texts.append(str(part.get('text') or e.get('text') or ''))
        elif kind in ('result',) or 'result' in e:
            texts.append(str(e.get('result') or ''))
        if kind == 'error' or e.get('error'):
            err = e.get('error')
            info['errors'].append(json.dumps(err, ensure_ascii=False)[:300] if not isinstance(err, str) else err[:300])
        for c in _walk(e, 'cost'):
            if isinstance(c, (int, float)):
                info['cost'] += float(c)
        for tok in _walk(e, 'tokens'):
            if isinstance(tok, dict):
                info['tokens_in'] = (info['tokens_in'] or 0) + int(tok.get('input') or 0)
                info['tokens_out'] = (info['tokens_out'] or 0) + int(tok.get('output') or 0)
        for key in ('modelID', 'model'):
            for m in _walk(e, key):
                if isinstance(m, str) and m:
                    provider = next((p for p in _walk(e, 'providerID') if isinstance(p, str)), '')
                    info['model_actual'] = f'{provider}/{m}' if provider and not m.startswith(provider) else m
    info['text'] = ''.join(texts).strip()
    return info


def result(model: str, status: str, error: str = '', seconds: float = 0.0, **extra) -> dict:
    out = {'provider': ALLOWLIST.get(model, {}).get('provider'), 'model_requested': model,
           'model_actual': None, 'status': status, 'seconds': round(seconds, 1),
           'usage_available': None, 'tokens_in': None, 'tokens_out': None,
           'output_file': None, 'error_class': None if status == 'done' else status,
           'error': collab.mask_secrets(error)[:500], 'ts': now().isoformat(timespec='seconds')}
    out.update(extra)
    return out


def _http_json(method: str, url: str, key: str, body: dict | None, timeout: int,
               header: str = 'Authorization') -> tuple[int, dict, str]:
    import urllib.error
    import urllib.request
    data = json.dumps(body).encode('utf-8') if body is not None else None
    auth = {header: f'Bearer {key}'} if header == 'Authorization' else {header: key}
    req = urllib.request.Request(url, data=data, method=method, headers={
        **auth, 'Content-Type': 'application/json', 'User-Agent': 'AI-Mem-AICommander'})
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


def gemapi_key() -> str:
    collab.load_local_secrets()
    return os.environ.get('GEMINI_API_KEY', '').strip()


def _gem_http(http):
    if http:
        return http
    return lambda m, u, k, b, t: _http_json(m, u, k, b, t, header='x-goog-api-key')


GEMAPI_TRIES = 3          # chosen model + up to 2 other free Flash models
GEMAPI_BUSY_WAIT = 20     # seconds before the last retry when all were busy
BUSY_WORDS = ('high demand', 'overloaded', 'unavailable', 'try again later')


def gemapi_models() -> list[str]:
    """Chosen Flash model first, then other stable Flash models from setup (newest first)."""
    first = load_config().get('gemapi_model')
    try:
        names = (home() / 'gemapi_models.txt').read_text('utf-8').split()
    except OSError:
        names = []
    stable = sorted((n for n in names if 'preview' not in n and 'omni' not in n and n != first), reverse=True)
    if 'gemini-2.5-flash' in stable:          # long-standing GA model: steadiest under load
        stable.remove('gemini-2.5-flash')
        stable.insert(0, 'gemini-2.5-flash')
    return [m for m in [first, *stable] if m][:GEMAPI_TRIES]


def gemapi_call(model: str, prompt: str, timeout: int = TIMEOUT, http=None) -> dict:
    """Gemini API free tier. When a model is busy (503 high demand) or out of its own free quota,
    move to the next free Flash model instead of failing the sub-task (CEO 2026-11-18)."""
    r = None
    tried = []
    order = gemapi_models() or [None]
    for api_id in order + order[:1]:   # every model busy → wait once, then the first model again
        if len(tried) == len(order) and tried:
            time.sleep(GEMAPI_BUSY_WAIT if http is None else 0)
        r = _gemapi_once(model, prompt, timeout, http, api_id)
        tried.append(api_id)
        busy = r['status'] in ('quota', 'model_unavailable', 'timeout') or (
            r['status'] == 'failed' and any(w in str(r.get('error', '')).lower() for w in BUSY_WORDS))
        if r['status'] == 'done' or not busy:
            break
        time.sleep(2 if http is None else 0)
    if len(tried) > 1:
        r['tried'] = tried
        if r['status'] != 'done':
            r['error'] = f"{r.get('error', '')} (시도한 모델: {', '.join(str(t) for t in tried)})"
    return r


def _gemapi_once(model: str, prompt: str, timeout: int, http, api_id: str | None) -> dict:
    """One generateContent call on the free tier (key from the local secrets file)."""
    key = gemapi_key()
    if not key:
        return result(model, 'unauthorized', 'GEMINI_API_KEY가 secrets.local.env에 없음')
    start = time.monotonic()
    try:
        code, data, raw = _gem_http(http)('POST', f'{GEMAPI_URL}/models/{api_id}:generateContent', key,
                                          {'contents': [{'role': 'user', 'parts': [{'text': prompt}]}]}, timeout)
    except (OSError, TimeoutError) as exc:
        status = 'timeout' if 'timed out' in str(exc).lower() else 'failed'
        note_call(model, status)
        return result(model, status, collab.mask_secrets(str(exc)), time.monotonic() - start)
    seconds = time.monotonic() - start
    if code != 200:
        msg = collab.mask_secrets(str((data.get('error') or {}).get('message') or raw))[:400]
        status = {429: 'quota', 401: 'unauthorized', 403: 'unauthorized', 404: 'model_unavailable'}.get(code) \
            or classify(msg, 1)
        if status == 'quota':
            msg = 'usage limit (429 RESOURCE_EXHAUSTED): ' + msg
        note_call(model, status)
        return result(model, status, msg, seconds)
    try:
        parts = data['candidates'][0]['content']['parts']
        text = ''.join(str(p.get('text') or '') for p in parts if not p.get('thought')).strip()
    except (KeyError, IndexError, TypeError):
        text = ''
    usage = data.get('usageMetadata') or {}
    actual = data.get('modelVersion')
    status, error = ('done', '') if text else ('failed', '빈 응답 또는 차단: ' + str(data.get('promptFeedback') or '')[:200])
    if status == 'done' and actual and not str(actual).startswith(str(api_id).split('-latest')[0]) \
            and 'flash' not in str(actual).lower():
        status, error = 'blocked', f'요청 {api_id} ≠ 실제 {actual}'
    note_call(model, status)
    out_dir = home() / 'out'
    out_dir.mkdir(exist_ok=True)
    out_file = out_dir / f'{now().strftime("%Y%m%d-%H%M%S")}-gemapi-{status}.txt'
    out_file.write_text(collab.mask_secrets(text), 'utf-8')
    return result(model, status, error, seconds, model_actual=actual,
                  tokens_in=usage.get('promptTokenCount'), tokens_out=usage.get('candidatesTokenCount'),
                  output_file=str(out_file))


def setup_gemini_api(no_billing: bool, http=None) -> dict:
    """Check the key, pick the newest non-lite Flash text model from the key's model list."""
    if not no_billing:
        return {'ok': False, 'problem': '--no-billing으로 프로젝트에 결제(Cloud Billing) 미연결을 확인해야 함'}
    key = gemapi_key()
    if not key:
        f = collab.SECRETS_FILE
        seen = []
        if f.is_file():
            data = f.read_bytes()
            seen = [n for n in ('EXAONE_API_KEY', 'GEMINI_API_KEY', 'OPENAI_API_KEY', 'ANTHROPIC_API_KEY')
                    if n.encode() in data or n.encode('utf-16-le') in data]
        return {'ok': False, 'problem': 'tools/ai-collab/secrets.local.env에서 GEMINI_API_KEY를 못 읽음',
                'env_secrets_file': os.environ.get('AI_MEM_SECRETS_FILE') or None,
                'env_has_empty_key': 'GEMINI_API_KEY' in os.environ and not os.environ['GEMINI_API_KEY'].strip(),
                'file': str(f), 'file_exists': f.is_file(), 'key_names_in_file': seen,
                'file_bytes': f.stat().st_size if f.is_file() else 0}
    code, data, raw = _gem_http(http)('GET', f'{GEMAPI_URL}/models?pageSize=200', key, None, 30)
    if code != 200:
        return {'ok': False, 'problem': f'Gemini API 응답 {code}: {collab.mask_secrets(raw)[:200]}'}
    names = []
    for m in data.get('models', []):
        name = str(m.get('name', '')).removeprefix('models/')
        methods = m.get('supportedGenerationMethods') or []
        low = name.lower()
        if 'generateContent' in methods and 'flash' in low and not any(
                x in low for x in ('lite', 'tts', 'image', 'audio', 'live', 'embed', 'robotics', 'exp')):
            names.append(name)
    stable = [n for n in names if 'preview' not in n] or names
    pick = 'gemini-flash-latest' if 'gemini-flash-latest' in names else (sorted(stable)[-1] if stable else None)
    if not pick:
        return {'ok': False, 'problem': '쓸 수 있는 Flash 모델이 목록에 없음', 'models': names}
    config = load_config()
    config.update(gemapi_free_tier=True, gemapi_model=pick, gemapi_checked=now().isoformat(timespec='seconds'))
    (home() / 'config.json').write_text(json.dumps(config, ensure_ascii=False, indent=1), 'utf-8')
    (home() / 'gemapi_models.txt').write_text('\n'.join(names), 'utf-8')
    return {'ok': True, 'model': pick, 'flash_models': names}


INLINE_LIMIT = 12_000    # Windows command lines stop near 32k characters; bigger sets stay in the folder


def call_custom(model: str, prompt: str, public: bool, files: dict | None,
                timeout: int, http=None, *, require_paid=False) -> dict:
    import providers
    p, _ = providers.split(model)
    if not p:
        return result(model, 'blocked', 'API model is not registered')
    for rel, text in (files or {}).items():
        prompt += f'\n\n--- {rel} ---\n{text}'
    prompt += READ_ONLY_NOTE
    reason = prompt_problem(prompt, public)
    if reason:
        return result(model, 'blocked', reason)
    prefix = f"custom/{p['name']}/"
    budget = int((p.get('free_limit_per_hour') or providers.DEFAULT_LIMIT) * SAFETY_MARGIN)
    # Durable in-flight markers coordinate different local processes (CLI/Runner/dashboard).
    # A crash conservatively holds one slot for the call timeout plus the quota window.
    from supervisor import lock, Busy
    folder = home() / 'reservations' / p['name']
    folder.mkdir(parents=True, exist_ok=True)
    marker = folder / (uuid.uuid4().hex + '.json')
    deadline = time.monotonic() + 5
    while True:
        try:
            with _CUSTOM_LOCK, lock(folder / 'quota.lock'):
                pending = 0
                for path in folder.glob('*.json'):
                    try:
                        expiry = float(json.loads(path.read_text('utf-8'))['expires'])
                        if expiry <= time.time():
                            path.unlink(missing_ok=True)
                            continue
                    except (OSError, ValueError, KeyError, TypeError):
                        # An unreadable marker must not silently give away a slot.
                        pass
                    pending += 1
                used = recent_calls(prefix=prefix) + pending
                if used >= budget:
                    return result(model, 'quota', f'API usage limit: {used}/{budget}')
                marker.write_text(json.dumps({'expires': time.time() + max(0, timeout) + 3600}), 'utf-8')
            break
        except Busy:
            if time.monotonic() >= deadline:
                return result(model, 'quota', 'API quota reservation busy; retry later')
            time.sleep(0.05)
        except OSError:
            return result(model, 'blocked', 'API quota reservation unavailable')
    try:
        return providers.call(model, prompt, timeout=timeout, http=http, require_paid=require_paid)
    finally:
        # Provider records the completed call before releasing its reservation.
        try:
            marker.unlink(missing_ok=True)
        except OSError:
            pass


def call(model: str, prompt: str, public: bool = False, files: dict | None = None,
         runner=subprocess.run, timeout: int = TIMEOUT, http=None, *, require_paid=False) -> dict:
    """One candidate call in an empty temp workspace. Never raises for model trouble."""
    problem = model_problem(model)
    if problem:
        return result(model, problem[0], problem[1])
    if model.startswith('custom/'):
        return call_custom(model, prompt, public, files, timeout, http, require_paid=require_paid)
    if ALLOWLIST.get(model, {}).get('provider') == 'gemapi':
        for rel, text in (files or {}).items():   # inline: the API takes no folder
            prompt += f'\n\n--- {rel} ---\n{text}'
    elif files:
        for text in files.values():               # written into the work folder below; still checked
            if collab.SECRET_RE.search(text):
                return result(model, 'blocked', '공유 파일에 키처럼 보이는 내용이 있어 보내지 않음')
        if sum(len(t) for t in files.values()) <= INLINE_LIMIT:   # small: also inline (argv length is limited)
            for rel, text in files.items():
                prompt += f'\n\n--- {rel} ---\n{text}'
        else:
            prompt += '\n\n(작업 폴더의 파일: ' + ', '.join(list(files)[:60]) + ')'
    prompt += READ_ONLY_NOTE
    reason = prompt_problem(prompt, public)
    if reason:
        return result(model, 'blocked', reason)
    if ALLOWLIST[model]['provider'] == 'gemapi':
        used, budget = recent_calls(prefix='gemapi/'), hourly_budget(model)
        if used >= budget:
            return result(model, 'quota', f'무료 한도 안전선 도달: 최근 1시간 {used}/{budget}회')
        return gemapi_call(model, prompt, timeout=timeout, http=http)
    config = load_config()
    argv = config.get('command')
    reason = command_problem(argv)
    if reason:
        return result(model, 'blocked', reason)
    used, budget = recent_calls(exclude=('custom/', 'gemapi/')), hourly_budget(model)
    if used >= budget:
        return result(model, 'quota', f'무료 한도 안전선 도달: 최근 1시간 {used}/{budget}회')
    with tempfile.TemporaryDirectory(prefix='cand-', dir=collab.local_dir('tmp')) as tmp:
        work = Path(tmp)
        for rel, text in (files or {}).items():   # public/mock inputs only
            target = (work / rel).resolve()
            if work.resolve() not in target.parents:
                return result(model, 'blocked', f'작업 폴더 밖 경로: {rel}')
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, 'utf-8')
        prompt_file = work / 'PROMPT.txt'
        prompt_file.write_text(prompt, 'utf-8')
        cli_model = ALLOWLIST[model].get('cli_id') or model
        cmd = [a.replace('{model}', cli_model).replace('{prompt_file}', str(prompt_file))
               .replace('{workdir}', str(work)).replace('{prompt}', prompt) for a in argv]
        if '--variant' in cmd and ALLOWLIST[model].get('variant'):   # per-model reasoning level
            cmd[cmd.index('--variant') + 1] = ALLOWLIST[model]['variant']
        env = {k: v for k, v in os.environ.items()
               if not re.search(r'(OPENAI|ANTHROPIC|GEMINI|GOOGLE|GITHUB|GH_|AWS|AZURE)', k)}
        env = collab.node_env(env)   # kilo.cmd needs node on PATH
        start = time.monotonic()
        try:
            cp = runner(cmd, cwd=work, capture_output=True, text=True, encoding='utf-8',
                        errors='replace', timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            note_call(model, 'timeout')
            return result(model, 'timeout', f'{timeout}초 안에 응답 없음', time.monotonic() - start)
        except OSError as exc:
            return result(model, 'blocked', f'CLI 실행 불가: {exc}')
        seconds = time.monotonic() - start
    info = parse_output(cp.stdout or '')
    if cp.returncode:
        combined = (cp.stderr or '') + '\n' + (cp.stdout or '')
        status = classify(combined, cp.returncode)
    elif info['errors']:                       # error events inside a successful exit
        combined = ' / '.join(info['errors'])
        status = classify(combined, 1)
    else:                                      # kilo prints INFO logs on stderr: not an error
        combined, status = '', 'done'
    if status == 'done' and not info['text']:
        status, combined = 'failed', '빈 응답'
    if status == 'done' and info['cost']:
        status, combined = 'not_free', f'과금 발생 표시: cost={info["cost"]}'
    if status == 'done' and info['model_actual'] and not _same_model(info['model_actual'], model):
        status = 'blocked'                      # provider swapped the model: fail closed
        combined = f'요청 {model} ≠ 실제 {info["model_actual"]}'
    note_call(model, status)
    out_dir = home() / 'out'
    out_dir.mkdir(exist_ok=True)
    out_file = out_dir / f'{now().strftime("%Y%m%d-%H%M%S")}-{status}.txt'
    out_file.write_text(collab.mask_secrets(info['text']), 'utf-8')
    return result(model, status, '' if status == 'done' else combined.strip(), seconds,
                  model_actual=info['model_actual'], tokens_in=info['tokens_in'],
                  tokens_out=info['tokens_out'], output_file=str(out_file))


# ---- environment check (stage 1, no network) ----------------------------------------
def check(which=shutil.which, runner=subprocess.run) -> dict:
    config = load_config()
    argv = config.get('command')
    exe = argv[0] if isinstance(argv, list) and argv else 'kilo'
    path = which(exe)
    help_text = ''
    if path:
        try:
            cp = runner([path, '--help'], capture_output=True, text=True, encoding='utf-8',
                        errors='replace', timeout=30)
            help_text = ((cp.stdout or '') + (cp.stderr or ''))[:4000]
        except (OSError, subprocess.SubprocessError) as exc:
            help_text = f'help failed: {exc}'
    (home() / 'cli_help.txt').write_text(help_text, 'utf-8')
    return {'cli': exe, 'installed': bool(path), 'path': path,
            'command_ok': command_problem(argv) is None, 'command_problem': command_problem(argv),
            'allowlist': sorted(ALLOWLIST), 'calls_last_hour': recent_calls(),
            'config_file': str(home() / 'config.json'), 'help_saved': str(home() / 'cli_help.txt')}


# ---- public benchmark (stage 4 harness; runs only when the CEO starts it) ----------
BENCH_FILE = Path(__file__).resolve().parent / 'candidate_bench' / 'tasks.json'


def score(task: dict, text: str) -> dict:
    checks = task.get('must_mention', [])
    hit = [c for c in checks if re.search(c, text or '', re.I)]
    banned = [c for c in task.get('must_not', []) if re.search(c, text or '', re.I)]
    return {'requirements_covered': f'{len(hit)}/{len(checks)}', 'missed': [c for c in checks if c not in hit],
            'critical_error_count': len(banned), 'auto_score': round(10 * len(hit) / max(1, len(checks)), 1)
            - 3 * len(banned)}


def bench(model: str, runner=subprocess.run) -> list[dict]:
    tasks = json.loads(BENCH_FILE.read_text('utf-8'))
    rows = []
    for t in tasks:
        r = call(model, t['prompt'], public=True, files=t.get('files'), runner=runner)
        text = ''
        if r.get('output_file'):
            try:
                text = Path(r['output_file']).read_text('utf-8')
            except OSError:
                pass
        row = {'task': t['id'], **r, **score(t, text), 'evaluator': 'auto-keywords (독립 AI 채점 별도 필요)',
               'evidence': 'mock/public input'}
        rows.append(row)
        with (home() / 'bench.jsonl').open('a', encoding='utf-8') as out:
            out.write(json.dumps(row, ensure_ascii=False) + '\n')
        if r['status'] in ('quota', 'not_free', 'unauthorized', 'policy_block', 'blocked'):
            break                                   # stop the whole run on a policy/limit signal
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Free fallback AI candidate test (isolated)')
    sub = parser.add_subparsers(dest='cmd', required=True)
    sub.add_parser('check')
    run = sub.add_parser('run')
    run.add_argument('--model', required=True)
    run.add_argument('--prompt-file', required=True)
    run.add_argument('--public', action='store_true', help='입력이 공개·모의 자료임을 확인')
    b = sub.add_parser('bench')
    b.add_argument('--model', required=True)
    ga = sub.add_parser('setup-gemini-api', help='check the Gemini API key (free tier) and pick a Flash model')
    ga.add_argument('--no-billing', action='store_true', help='대표 확인: 프로젝트에 결제(Cloud Billing)를 연결하지 않았음')
    s = sub.add_parser('setup', help='write config.json with the confirmed kilo run format')
    s.add_argument('--kilo', required=True, help='full path to kilo.exe')
    ap = sub.add_parser('add-provider', help='connect a new free model service (OpenAI/Anthropic format)')
    ap.add_argument('--name', required=True, help='짧은 이름 (예: raon)')
    ap.add_argument('--url', required=True, help='API 주소 (예: https://raon-api.krafton.ai/v1)')
    ap.add_argument('--format', default='openai', choices=('openai', 'anthropic'))
    ap.add_argument('--model', action='append', required=True, help='모델 ID (여러 개면 반복)')
    ap.add_argument('--key-stdin', action='store_true', help='API 키를 표준 입력으로 받음 (명령 기록에 남지 않게)')
    ap.add_argument('--limit', type=int, default=None, help='시간당 호출 한도 (기본 60)')
    ap.add_argument('--free', action='store_true', help='대표 확인: 무료이고 결제수단 미등록')
    rp = sub.add_parser('remove-provider')
    rp.add_argument('--name', required=True)
    sub.add_parser('providers')
    pp = sub.add_parser('probe-provider', help='short real call (1 request)')
    pp.add_argument('--name', required=True)
    args = parser.parse_args(argv)
    if args.cmd in ('add-provider', 'remove-provider', 'providers', 'probe-provider'):
        import providers
        try:
            if args.cmd == 'add-provider':
                key = sys.stdin.readline().strip() if args.key_stdin else None
                out = providers.save(args.name, args.url, args.format, args.model, key, args.free, args.limit)
            elif args.cmd == 'remove-provider':
                out = {'removed': providers.remove(args.name)}
            elif args.cmd == 'probe-provider':
                out = providers.probe(args.name)
            else:
                out = providers.listing()
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0
    if args.cmd == 'setup-gemini-api':
        print(json.dumps(setup_gemini_api(args.no_billing), ensure_ascii=False, indent=1))
        return 0
    if args.cmd == 'setup':
        exe = launcher(str(args.kilo))
        if not re.split(r'[\\/]', exe)[-1].lower().startswith('kilo'):
            raise SystemExit('kilo.exe 경로가 아님')
        config = load_config()
        config['command'] = [exe] + RECOMMENDED_ARGS
        (home() / 'config.json').write_text(json.dumps(config, ensure_ascii=False, indent=1), 'utf-8')
        out = {'config_file': str(home() / 'config.json'), 'command': config['command'],
               'problem': command_problem(config['command'])}
    elif args.cmd == 'check':
        out = check()
    elif args.cmd == 'run':
        out = call(args.model, Path(args.prompt_file).read_text('utf-8'), public=args.public)
    else:
        out = bench(args.model)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
