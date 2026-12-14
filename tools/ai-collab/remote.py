"""Remote access: device approval, sessions and access log (requirements 7절 NET-01..05, 2026-12-06).

The dashboard listens on 127.0.0.1 only; remote use goes through an encrypted private
network (Tailscale Serve) that forwards to it. This module adds, on top of the existing
per-start token:

* Device approval (opt-in, off by default so the current remote access keeps working):
  a phone/tablet/PC coming through the private network sees a code screen and must enter
  a short code created on this PC. It then gets its own device session (HttpOnly cookie,
  30 days), which can be revoked from this PC at any time.
* Access log: every request from outside this PC and every write, kept on this PC.
* Device management (approval on/off, codes, revocation) only from this PC itself.

No password or key is stored: device tokens are kept only as SHA-256 hashes.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import threading
import time

CONFIG = 'remote.json'
LOG = 'access.jsonl'
LOG_MAX = 5 * 2**20
COOKIE = 'ac_device'
SESSION_DAYS = 30
CODE_TTL = 300
CODE_TRIES = 5
_LOCK = threading.Lock()
_CODE: dict = {}          # {'hash', 'expires', 'tries'}: one pending code, in memory only


def now() -> datetime:
    return datetime.now().astimezone()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def load(state: Path) -> dict:
    try:
        data = json.loads((state / CONFIG).read_text('utf-8'))
        if isinstance(data, dict):
            data.setdefault('pairing', False)
            data.setdefault('devices', [])
            return data
    except (OSError, ValueError):
        pass
    return {'pairing': False, 'devices': []}


def _save(state: Path, cfg: dict) -> None:
    state.mkdir(parents=True, exist_ok=True)
    tmp = state / (CONFIG + '.tmp')
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), 'utf-8')
    os.replace(tmp, state / CONFIG)


def public_view(state: Path) -> dict:
    cfg = load(state)
    t = now().isoformat(timespec='seconds')
    return {'pairing': bool(cfg['pairing']),
            'devices': [{k: d.get(k, '') for k in ('id', 'name', 'created', 'last_seen', 'expires', 'login')}
                        | {'expired': d.get('expires', '') < t} for d in cfg['devices']],
            'code_pending': bool(_CODE and _CODE.get('expires', 0) > time.time())}


def set_pairing(state: Path, on: bool) -> dict:
    with _LOCK:
        cfg = load(state)
        cfg['pairing'] = bool(on)
        _save(state, cfg)
    log(state, {'event': 'pairing-' + ('on' if on else 'off')})
    return public_view(state)


def new_code() -> str:
    """A 6-digit code, valid 5 minutes, 5 tries. Only its hash is kept."""
    code = f'{secrets.randbelow(10**6):06d}'
    with _LOCK:
        _CODE.clear()
        _CODE.update(hash=_hash(code), expires=time.time() + CODE_TTL, tries=0)
    return code


def pair(state: Path, code: str, name: str, login: str = '') -> str:
    """Exchange a valid code for a device token. Raises ValueError."""
    with _LOCK:
        if not _CODE or _CODE['expires'] < time.time():
            raise ValueError('코드가 없거나 만료됐습니다. PC의 상태판에서 새 코드를 만드세요.')
        _CODE['tries'] += 1
        if _CODE['tries'] > CODE_TRIES:
            _CODE.clear()
            raise ValueError('시도 횟수를 넘었습니다. PC에서 새 코드를 만드세요.')
        if not hmac.compare_digest(_CODE['hash'], _hash(str(code or '').strip())):
            raise ValueError('코드가 맞지 않습니다.')
        _CODE.clear()
        token = secrets.token_urlsafe(32)
        cfg = load(state)
        t = now()
        cfg['devices'].append({'id': 'd' + secrets.token_hex(4), 'name': (' '.join(str(name).split()) or '기기')[:40],
                               'hash': _hash(token), 'created': t.isoformat(timespec='seconds'),
                               'last_seen': t.isoformat(timespec='seconds'), 'login': str(login)[:80],
                               'expires': (t + timedelta(days=SESSION_DAYS)).isoformat(timespec='seconds')})
        _save(state, cfg)
    log(state, {'event': 'device-paired', 'device': cfg['devices'][-1]['id'], 'name': cfg['devices'][-1]['name']})
    return token


def device_for(state: Path, token: str) -> dict | None:
    if not token:
        return None
    h = _hash(token)
    t = now().isoformat(timespec='seconds')
    cfg = load(state)
    for d in cfg['devices']:
        if hmac.compare_digest(d.get('hash', ''), h):
            if d.get('expires', '') < t:
                return None
            if d.get('last_seen', '')[:16] != t[:16]:      # at most one write per minute
                with _LOCK:
                    fresh = load(state)
                    for x in fresh['devices']:
                        if x.get('id') == d['id']:
                            x['last_seen'] = t
                    _save(state, fresh)
            return d
    return None


def revoke(state: Path, device_id: str) -> dict:
    with _LOCK:
        cfg = load(state)
        keep = [d for d in cfg['devices'] if d.get('id') != device_id]
        if len(keep) == len(cfg['devices']):
            raise ValueError('해당 기기가 없습니다.')
        cfg['devices'] = keep
        _save(state, cfg)
    log(state, {'event': 'device-revoked', 'device': device_id})
    return public_view(state)


def cookie_value(header: str) -> str:
    for part in (header or '').split(';'):
        k, _, v = part.strip().partition('=')
        if k == COOKIE:
            return v
    return ''


def log(state: Path, entry: dict) -> None:
    """Access log on this PC (NET-04). Rotates at 5MB; never raises."""
    try:
        path = state / LOG
        if path.exists() and path.stat().st_size > LOG_MAX:
            os.replace(path, state / (LOG + '.1'))
        line = {'ts': now().isoformat(timespec='seconds'), **{k: str(v)[:200] for k, v in entry.items()}}
        with open(path, 'a', encoding='utf-8') as fh:
            fh.write(json.dumps(line, ensure_ascii=False) + '\n')
    except OSError:
        pass


def recent(state: Path, limit: int = 50) -> list[dict]:
    try:
        lines = (state / LOG).read_text('utf-8').splitlines()[-limit:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


PAIR_PAGE = """<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>AI커맨더 기기 승인</title><style>body{font:16px system-ui,sans-serif;max-width:420px;margin:40px auto;padding:0 16px;color:#222}
input,button{font:inherit;padding:10px;width:100%;box-sizing:border-box;margin:6px 0;border:1px solid #bbb;border-radius:8px}
button{background:#222;color:#fff;border:0}#m{color:#b00;min-height:1.4em}</style></head><body>
<h2>AI커맨더 기기 승인</h2><p>이 기기는 아직 승인되지 않았습니다. PC의 상태판 설정 &gt; 원격 접속에서 만든 6자리 코드를 입력하세요.</p>
<input id="c" inputmode="numeric" maxlength="6" placeholder="6자리 코드"><input id="n" maxlength="40" placeholder="기기 이름 (예: 내 휴대폰)">
<button id="b">승인</button><div id="m"></div>
<script>document.getElementById("b").onclick=function(){fetch("/api/pair",{method:"POST",headers:{"Content-Type":"application/json"},
body:JSON.stringify({code:document.getElementById("c").value,name:document.getElementById("n").value})}).then(function(r){return r.json()})
.then(function(d){if(d.ok)location.replace("/");else document.getElementById("m").textContent=d.error||"승인 실패"})}</script></body></html>"""
