"""People sign-in for AI Commander: GitHub or Google account (OAuth), 2026-12-08.

AI Commander is self-hosted, so each installer registers their own OAuth app and pastes
its Client ID / Client Secret in Settings > Sign-in (or sets environment variables).
Nothing here talks to a server of ours.

* Off until configured. With no provider set up the dashboard behaves exactly as
  before: open on this PC (127.0.0.1), remote devices through the private network
  and optional device approval.
* When on, only accounts on the allow list get in (``github:login`` or
  ``google:email``). An empty list lets nobody in.
* By default this PC itself (127.0.0.1) skips sign-in, so a wrong setup can never
  lock the owner out of their own PC. "Require sign-in on this PC too" turns that off;
  ``python3 signin.py --off`` switches sign-in off again from a terminal.
* Sessions: HttpOnly cookie, 14 days, stored only as SHA-256 hashes. OAuth ``state``
  is random, single use, 10 minutes, and bound to a cookie of the browser that started.
* Client secrets live in ``signin.json`` in the local state folder (never in the
  repository) or in environment variables, and are never sent back to the page.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import hmac
import html
import json
import os
from pathlib import Path
import secrets
import sys
import threading
import time
from urllib.parse import urlencode
import urllib.request

CONFIG = 'signin.json'
COOKIE = 'ac_user'
STATE_COOKIE = 'ac_oauth'
SESSION_DAYS = 14
STATE_TTL = 600
MAX_ALLOW = 50
_LOCK = threading.Lock()
_PENDING: dict = {}       # state -> {'provider', 'redirect', 'expires'}; memory only

PROVIDERS = {
    'github': {'name': 'GitHub',
               'auth': 'https://github.com/login/oauth/authorize',
               'token': 'https://github.com/login/oauth/access_token',
               'user': 'https://api.github.com/user',
               'scope': 'read:user',
               'console': 'https://github.com/settings/developers'},
    'google': {'name': 'Google',
               'auth': 'https://accounts.google.com/o/oauth2/v2/auth',
               'token': 'https://oauth2.googleapis.com/token',
               'user': 'https://openidconnect.googleapis.com/v1/userinfo',
               'scope': 'openid email profile',
               'console': 'https://console.cloud.google.com/apis/credentials'},
}
ENV = {'github': ('AIC_GITHUB_CLIENT_ID', 'AIC_GITHUB_CLIENT_SECRET'),
       'google': ('AIC_GOOGLE_CLIENT_ID', 'AIC_GOOGLE_CLIENT_SECRET')}


class Denied(Exception):
    """Sign-in refused; the message is safe to show."""


def _now() -> datetime:
    return datetime.now().astimezone()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def _http(method: str, url: str, data: dict | None = None, headers: dict | None = None) -> dict:
    body = urlencode(data).encode('utf-8') if data is not None else None
    req = urllib.request.Request(url, data=body, method=method,
                                 headers={'Accept': 'application/json', 'User-Agent': 'AI-Commander',
                                          **(headers or {})})
    with urllib.request.urlopen(req, timeout=15) as resp:   # noqa: S310 (fixed https URLs)
        return json.loads(resp.read().decode('utf-8') or '{}')


HTTP = _http      # tests replace this


# ---- config -------------------------------------------------------------------------

def load(state: Path) -> dict:
    cfg = {}
    try:
        data = json.loads((state / CONFIG).read_text('utf-8'))
        if isinstance(data, dict):
            cfg = data
    except (OSError, ValueError):
        pass
    cfg.setdefault('enabled', False)
    cfg.setdefault('local_required', False)
    cfg.setdefault('allow', [])
    cfg.setdefault('providers', {})
    cfg.setdefault('sessions', [])
    for p in PROVIDERS:
        cfg['providers'].setdefault(p, {})
    return cfg


def _save(state: Path, cfg: dict) -> None:
    state.mkdir(parents=True, exist_ok=True)
    tmp = state / (CONFIG + '.tmp')
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), 'utf-8')
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, state / CONFIG)


def _creds(cfg: dict, provider: str) -> tuple[str, str]:
    env_id, env_secret = ENV[provider]
    p = cfg['providers'].get(provider, {})
    return (os.environ.get(env_id) or p.get('client_id', ''),
            os.environ.get(env_secret) or p.get('client_secret', ''))


def ready(cfg: dict) -> list[str]:
    return [p for p in PROVIDERS if all(_creds(cfg, p))]


def active(state: Path) -> bool:
    cfg = load(state)
    return bool(cfg['enabled'] and ready(cfg))


def norm_allow(lines) -> list[str]:
    """'github:Name' / 'google:Mail@x' / bare email (Google) / bare id (GitHub), lowercased."""
    if isinstance(lines, str):
        lines = lines.replace(',', '\n').splitlines()
    out = []
    for raw in lines or []:
        s = str(raw).strip().lower().lstrip('@')
        if not s or s.startswith('#'):
            continue
        if ':' in s:
            kind, _, ident = s.partition(':')
            kind, ident = kind.strip(), ident.strip().lstrip('@')
        else:
            kind, ident = ('google' if '@' in s else 'github'), s
        if kind not in PROVIDERS or not ident or len(ident) > 120 or any(c.isspace() for c in ident):
            raise ValueError(f'허용 계정 형식이 맞지 않습니다: {raw}')
        item = f'{kind}:{ident}'
        if item not in out:
            out.append(item)
    if len(out) > MAX_ALLOW:
        raise ValueError(f'허용 계정은 {MAX_ALLOW}개까지입니다.')
    return out


def view(state: Path) -> dict:
    cfg = load(state)
    prov = {}
    for p, meta in PROVIDERS.items():
        cid, secret = _creds(cfg, p)
        prov[p] = {'name': meta['name'], 'client_id': cid, 'secret_set': bool(secret),
                   'from_env': bool(os.environ.get(ENV[p][0]) or os.environ.get(ENV[p][1])),
                   'console': meta['console']}
    return {'enabled': bool(cfg['enabled']), 'active': bool(cfg['enabled'] and ready(cfg)),
            'ready': ready(cfg), 'local_required': bool(cfg['local_required']),
            'allow': cfg['allow'], 'providers': prov,
            'sessions': sum(1 for s in cfg['sessions'] if s.get('expires', '') > _now().isoformat())}


def configure(state: Path, data: dict) -> dict:
    """Save settings from the page. An empty secret keeps the stored one."""
    with _LOCK:
        cfg = load(state)
        for p in PROVIDERS:
            got = data.get(p)
            if not isinstance(got, dict):
                continue
            cur = cfg['providers'][p]
            if 'client_id' in got:
                cid = str(got['client_id']).strip()
                if len(cid) > 200 or any(c.isspace() for c in cid):
                    raise ValueError(f'{PROVIDERS[p]["name"]} Client ID 형식이 맞지 않습니다.')
                cur['client_id'] = cid
            if got.get('clear_secret') is True:
                cur['client_secret'] = ''
            elif str(got.get('client_secret', '')).strip():
                sec = str(got['client_secret']).strip()
                if len(sec) > 300 or any(c.isspace() for c in sec):
                    raise ValueError(f'{PROVIDERS[p]["name"]} Client Secret 형식이 맞지 않습니다.')
                cur['client_secret'] = sec
        if 'allow' in data:
            cfg['allow'] = norm_allow(data['allow'])
        if 'local_required' in data:
            cfg['local_required'] = data['local_required'] is True
        if 'enabled' in data:
            on = data['enabled'] is True
            problem = ('GitHub 또는 Google의 Client ID와 Client Secret을 먼저 넣어 주세요.' if on and not ready(cfg) else
                       '허용 계정을 한 개 이상 넣어 주세요. 비어 있으면 아무도 들어올 수 없습니다.' if on and not cfg['allow']
                       else '')
            cfg['enabled'] = on and not problem
            if problem:               # keep what was typed, stay off
                cfg['local_required'] = False
                _save(state, cfg)
                raise ValueError(problem)
        _save(state, cfg)
    return view(state)


# ---- OAuth flow ---------------------------------------------------------------------

def redirect_uri(base: str, provider: str) -> str:
    return f'{base.rstrip("/")}/auth/{provider}/callback'


def begin(state: Path, provider: str, base: str) -> tuple[str, str]:
    """Return (authorize URL, state token to also put in the browser's cookie)."""
    cfg = load(state)
    if provider not in ready(cfg):
        raise Denied('이 로그인 방식은 설정되지 않았습니다.')
    cid, _ = _creds(cfg, provider)
    st = secrets.token_urlsafe(24)
    t = time.time()
    with _LOCK:
        for k in [k for k, v in _PENDING.items() if v['expires'] < t]:
            _PENDING.pop(k, None)
        if len(_PENDING) > 200:
            _PENDING.clear()
        _PENDING[st] = {'provider': provider, 'redirect': redirect_uri(base, provider), 'expires': t + STATE_TTL}
    meta = PROVIDERS[provider]
    q = {'client_id': cid, 'redirect_uri': redirect_uri(base, provider), 'scope': meta['scope'],
         'state': st, 'response_type': 'code'}
    if provider == 'github':
        q['allow_signup'] = 'false'
    else:
        q['prompt'] = 'select_account'
    return meta['auth'] + '?' + urlencode(q), st


def _identity(provider: str, cfg: dict, code: str, redirect: str) -> dict:
    cid, secret = _creds(cfg, provider)
    meta = PROVIDERS[provider]
    form = {'client_id': cid, 'client_secret': secret, 'code': code, 'redirect_uri': redirect}
    if provider == 'google':
        form['grant_type'] = 'authorization_code'
    try:
        tok = HTTP('POST', meta['token'], form)
        access = tok.get('access_token') if isinstance(tok, dict) else None
        if not access:
            raise Denied('로그인 확인에 실패했습니다. 다시 시도해 주세요.')
        user = HTTP('GET', meta['user'], None, {'Authorization': f'Bearer {access}'})
    except Denied:
        raise
    except Exception:   # network/HTTP errors: never echo provider responses or secrets
        raise Denied('로그인 서버에 연결하지 못했습니다. 잠시 후 다시 시도해 주세요.') from None
    if provider == 'github':
        login = str(user.get('login') or '').lower()
        if not login:
            raise Denied('GitHub 계정 정보를 받지 못했습니다.')
        return {'provider': 'github', 'id': login, 'name': str(user.get('name') or login)[:80]}
    email = str(user.get('email') or '').lower()
    if not email or user.get('email_verified') is not True:
        raise Denied('확인된 Google 이메일이 없습니다.')
    return {'provider': 'google', 'id': email, 'name': str(user.get('name') or email)[:80]}


def finish(state: Path, provider: str, code: str, st: str, cookie_state: str) -> tuple[str, dict]:
    """Check state, exchange code, check the allow list. Returns (session token, user)."""
    with _LOCK:
        pend = _PENDING.pop(st or '', None)
    if not pend or pend['expires'] < time.time() or pend['provider'] != provider \
            or not cookie_state or not hmac.compare_digest(cookie_state, st):
        raise Denied('로그인 요청이 만료됐거나 맞지 않습니다. 처음부터 다시 시도해 주세요.')
    if not code:
        raise Denied('로그인이 취소됐습니다.')
    cfg = load(state)
    if not cfg['enabled'] or provider not in ready(cfg):
        raise Denied('로그인이 꺼져 있습니다.')
    who = _identity(provider, cfg, code, pend['redirect'])
    if f'{who["provider"]}:{who["id"]}' not in cfg['allow']:
        raise Denied(f'{PROVIDERS[provider]["name"]} 계정 {who["id"]}은(는) 허용 목록에 없습니다.')
    token = secrets.token_urlsafe(32)
    t = _now()
    with _LOCK:
        cfg = load(state)
        now_s = t.isoformat(timespec='seconds')
        cfg['sessions'] = [s for s in cfg['sessions'] if s.get('expires', '') > now_s][-100:]
        cfg['sessions'].append({'hash': _hash(token), **who, 'created': now_s,
                                'expires': (t + timedelta(days=SESSION_DAYS)).isoformat(timespec='seconds')})
        _save(state, cfg)
    return token, who


def user_for(state: Path, token: str) -> dict | None:
    """The signed-in account for a cookie, if it is still valid and still allowed."""
    if not token:
        return None
    h = _hash(token)
    cfg = load(state)
    now_s = _now().isoformat(timespec='seconds')
    for s in cfg['sessions']:
        if hmac.compare_digest(s.get('hash', ''), h):
            if s.get('expires', '') < now_s or f'{s.get("provider")}:{s.get("id")}' not in cfg['allow']:
                return None
            return {k: s.get(k, '') for k in ('provider', 'id', 'name')}
    return None


def logout(state: Path, token: str) -> None:
    if not token:
        return
    h = _hash(token)
    with _LOCK:
        cfg = load(state)
        cfg['sessions'] = [s for s in cfg['sessions'] if not hmac.compare_digest(s.get('hash', ''), h)]
        _save(state, cfg)


def cookie(header: str, name: str) -> str:
    for part in (header or '').split(';'):
        k, _, v = part.strip().partition('=')
        if k == name:
            return v
    return ''


def login_page(state: Path, error: str = '') -> str:
    cfg = load(state)
    btns = ''.join(f'<a class="b" href="/auth/{p}">{PROVIDERS[p]["name"]}로 로그인 · Sign in with {PROVIDERS[p]["name"]}</a>'
                   for p in ready(cfg))
    err = f'<p class="e">{html.escape(error)}</p>' if error else ''
    return ('<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1"><title>AI Commander</title>'
            '<style>body{font-family:system-ui,sans-serif;background:#f4f3ef;color:#222;display:flex;'
            'min-height:100vh;align-items:center;justify-content:center;margin:0}'
            '.c{background:#fff;border:1px solid #e4e2dc;border-radius:16px;padding:28px;width:min(380px,90vw)}'
            'h1{font-size:20px;margin:0 0 6px}p{color:#666;font-size:14px}.b{display:block;text-align:center;'
            'margin:10px 0;padding:10px;border-radius:10px;background:#222;color:#fff;text-decoration:none;'
            'font-weight:600}.e{color:#b3261e}</style></head><body><div class="c"><h1>AI커맨더 · AI Commander</h1>'
            '<p>허용된 계정으로 로그인하세요.<br>Sign in with an allowed account.</p>'
            f'{err}{btns or "<p>로그인 방식이 설정되지 않았습니다. · No sign-in method is set up.</p>"}'
            '</div></body></html>')


def main(argv: list[str]) -> int:
    """`python3 signin.py --off`: switch sign-in off (recovery when locked out)."""
    if argv[1:2] != ['--off']:
        print('usage: python3 signin.py --off   (switch AI Commander sign-in off)')
        return 2
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import collab        # noqa: E402
    import status as status_board   # noqa: E402
    state = status_board.state_dir(collab.BASE)
    with _LOCK:
        cfg = load(state)
        cfg['enabled'] = False
        _save(state, cfg)
    print(f'sign-in is off ({state / CONFIG})')
    return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
