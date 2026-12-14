"""External AI gateway: AI Commander's MCP tools over HTTPS for cloud AIs (requirements 7절
NET-03, 4절 AI-03; CEO decision 2026-12-06 "앱 조작·게이트웨이도 개발").

A cloud AI (e.g. a custom connector in a chat app) cannot reach this PC's private network,
so the same MCP tools as mcp_server.py are offered at one HTTP path of the dashboard:

    POST /mcp/<secret>        (or POST /mcp with "Authorization: Bearer <secret>")

* Off by default. Turning it on creates a random secret shown once; only its SHA-256 is kept.
* The dashboard itself still listens on 127.0.0.1. Making the path reachable from the
  internet is a separate step the user takes (e.g. Tailscale Funnel for /mcp only).
* Read-only tools unless the user also allows task submission and/or AI app start.
* Rate limit (60 calls/min), JSON-RPC body size limit, every call in the access log.
* Origin header, when present, must be on the allow-list (DNS-rebinding protection).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import threading
import time

CONFIG = 'gateway.json'
RATE = 60                # calls per minute
MAX_BODY = 256 * 1024
_LOCK = threading.Lock()
_CALLS: list[float] = []


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def load(state: Path) -> dict:
    try:
        data = json.loads((state / CONFIG).read_text('utf-8'))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {'enabled': False}


def _save(state: Path, cfg: dict) -> None:
    state.mkdir(parents=True, exist_ok=True)
    tmp = state / (CONFIG + '.tmp')
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), 'utf-8')
    os.replace(tmp, state / CONFIG)


def view(state: Path) -> dict:
    cfg = load(state)
    return {'enabled': bool(cfg.get('enabled')), 'allow_submit': bool(cfg.get('allow_submit')),
            'allow_apps': bool(cfg.get('allow_apps')), 'created': cfg.get('created', ''),
            'origins': cfg.get('origins', [])}


def _record(state: Path, action: str) -> None:
    try:
        import explorer
        explorer.record(state, 'gateway', action, 'MCP 게이트웨이')
    except Exception:   # noqa: BLE001
        pass


def enable(state: Path) -> dict:
    """Turn on with a new secret (returned once)."""
    token = secrets.token_urlsafe(32)
    with _LOCK:
        cfg = load(state)
        cfg.update(enabled=True, hash=_hash(token), created=time.strftime('%Y-%m-%dT%H:%M:%S%z'))
        _save(state, cfg)
    _record(state, 'enable')
    return {**view(state), 'token': token, 'path': f'/mcp/{token}'}


def disable(state: Path) -> dict:
    with _LOCK:
        cfg = load(state)
        cfg['enabled'] = False
        cfg.pop('hash', None)              # the old secret can never be used again
        _save(state, cfg)
    _record(state, 'disable')
    return view(state)


def set_options(state: Path, allow_submit: bool | None = None, allow_apps: bool | None = None,
                origins: list[str] | None = None) -> dict:
    with _LOCK:
        cfg = load(state)
        if allow_submit is not None:
            cfg['allow_submit'] = bool(allow_submit)
        if allow_apps is not None:
            cfg['allow_apps'] = bool(allow_apps)
        if origins is not None:
            cfg['origins'] = [o for o in origins if isinstance(o, str) and o.startswith('https://')][:10]
        _save(state, cfg)
    _record(state, 'options')
    return view(state)


def authorized(state: Path, path: str, authorization: str) -> bool:
    cfg = load(state)
    if not cfg.get('enabled') or not cfg.get('hash'):
        return False
    token = ''
    if path.startswith('/mcp/'):
        token = path[len('/mcp/'):].strip('/')
    elif (authorization or '').startswith('Bearer '):
        token = authorization[len('Bearer '):].strip()
    return bool(token) and hmac.compare_digest(_hash(token), cfg['hash'])


def origin_ok(state: Path, origin: str) -> bool:
    return not origin or origin in load(state).get('origins', [])


def rate_ok(now: float | None = None) -> bool:
    now = time.monotonic() if now is None else now
    with _LOCK:
        while _CALLS and _CALLS[0] < now - 60:
            _CALLS.pop(0)
        if len(_CALLS) >= RATE:
            return False
        _CALLS.append(now)
        return True


def describe(body: bytes) -> str:
    """Short log label: JSON-RPC method and tool name only (never arguments)."""
    try:
        msg = json.loads(body.decode('utf-8'))
        method = str(msg.get('method', ''))[:40]
        if method == 'tools/call':
            method += ':' + str((msg.get('params') or {}).get('name', ''))[:40]
        return method
    except (ValueError, UnicodeDecodeError, AttributeError):
        return '?'


def handle(state: Path, body: bytes) -> tuple[int, dict | None]:
    """One JSON-RPC message → (HTTP status, reply). Notifications get 202 and no body."""
    import mcp_server
    try:
        msg = json.loads(body.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return 400, mcp_server.Server.err(None, -32700, 'parse error')
    if not isinstance(msg, dict):
        return 400, mcp_server.Server.err(None, -32600, 'single JSON-RPC message only')
    cfg = load(state)
    server = mcp_server.Server(state, allow_submit=bool(cfg.get('allow_submit')),
                               allow_apps=bool(cfg.get('allow_apps')))
    reply = server.handle(msg)
    return (202, None) if reply is None else (200, reply)
