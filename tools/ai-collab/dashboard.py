#!/usr/bin/env python3
"""Read-only Runner dashboard server.

Serves dashboard.html and the Runner's local status files. GET only; it never
writes, runs tasks or touches Git. Binds to 127.0.0.1 by default. For viewing
from another device, prefer a private VPN (e.g. Tailscale) and pass that
interface address with --host; never expose it directly to the internet.

    python tools\\ai-collab\\dashboard.py --open     -> free port, opens the browser
"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import mimetypes
import secrets
from datetime import datetime
from pathlib import Path
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from urllib.parse import parse_qs, quote, urlparse

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]  # the AI-Mem repository root
sys.path.insert(0, str(HERE))
import collab  # noqa: E402
import control  # noqa: E402
import inbox  # noqa: E402
import rules  # noqa: E402
import share  # noqa: E402
import accounts  # noqa: E402
import projects  # noqa: E402
import explorer  # noqa: E402
import install as installer  # noqa: E402
import workspace  # noqa: E402
import apps  # noqa: E402
import remote  # noqa: E402
import gateway  # noqa: E402
import signin  # noqa: E402
import quota  # noqa: E402
if __name__.startswith('dashboard_live_'):
    # Loaded by an older hot_reload that reloads only collab/control/status/inbox: refresh the other
    # helpers here, or new endpoints run old code (rules.catalog was missing on 2026-11-18 13:13).
    import importlib as _il
    for _m in (rules, share, accounts, quota, explorer, installer, workspace, apps, remote, gateway, signin):
        _il.reload(_m)
import status as status_board  # noqa: E402

PAGE = HERE / 'dashboard.html'
APP_ID = 'ai-mem-dashboard'
CLOSE_GRACE_SECONDS = 2     # page closed (beacon) -> stop unless it comes back (reload)
IDLE_SECONDS = 600          # no request at all for 10 min after a viewer connected -> stop


class DashboardServer(ThreadingHTTPServer):
    """Refuse to share the port. On Windows, SO_REUSEADDR (the http.server
    default) lets a second process bind the same port silently, so requests can
    land on a stale or foreign listener (seen as ERR_INVALID_HTTP_RESPONSE)."""
    allow_reuse_address = False
    daemon_threads = True
    seen_client = False
    last_seen = 0.0
    bye_at = 0.0

    def server_bind(self):
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def watch_viewers(server: DashboardServer, poll: float = 1.0, state: Path | None = None) -> None:
    """Stop the server once the dashboard page is closed, so its window closes too.
    Also leaves a stop request for a Runner started with --stop-with-dashboard."""
    while True:
        time.sleep(poll)
        now = time.monotonic()
        if server.bye_at and server.last_seen <= server.bye_at \
                and now - server.bye_at >= CLOSE_GRACE_SECONDS:
            print('Dashboard page closed; stopping.', flush=True)
            break
        if server.seen_client and now - server.last_seen >= IDLE_SECONDS:
            print('No dashboard viewer for a while; stopping.', flush=True)
            break
    if state is not None:
        try:
            (state / status_board.STOP_FILE).write_text(time.strftime('%Y-%m-%d %H:%M:%S'), 'utf-8')
        except OSError:
            pass
    server.shutdown()


def already_running(host: str, port: int) -> bool:
    try:
        with urllib.request.urlopen(f'http://{host}:{port}/api/ping', timeout=2) as r:
            return json.loads(r.read().decode('utf-8')).get('app') == APP_ID
    except (OSError, ValueError):
        return False
MAX_BODY = 36 * 1024 * 1024        # base64 of 25 MB attachments + text
TOKEN = secrets.token_urlsafe(24)   # per server start; embedded in the page, checked on writes
SERVE_ROOTS = (collab.INBOX_DIR + '/', 'tools/ai-collab/outputs/', 'tools/ai-collab/reports/')
PREVIEW_TYPES = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.gif': 'image/gif',
                 '.webp': 'image/webp', '.pdf': 'application/pdf', '.txt': 'text/plain; charset=utf-8',
                 '.md': 'text/plain; charset=utf-8', '.csv': 'text/plain; charset=utf-8',
                 '.json': 'text/plain; charset=utf-8', '.mp4': 'video/mp4', '.webm': 'video/webm',
                 '.mp3': 'audio/mpeg', '.wav': 'audio/wav', '.html': 'text/html; charset=utf-8',
                 '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'}
# Opened result pages run with no scripts, forms or same-origin access.
SANDBOX_CSP = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:"


TASK_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{2,80}$')


def download_name(rel: str) -> str:
    """outputs/<task>/result.md -> <task>_결과.md so downloads are easy to tell apart."""
    p = Path(rel)
    if p.parent.parent.as_posix() == 'tools/ai-collab/outputs' and p.stem == 'result':
        return f'{p.parent.name}_결과{p.suffix}'
    return p.name


def is_cancel(reason: str) -> bool:
    """Stopped by the CEO (■ 중지) — not a failure."""
    return 'cancel' in str(reason).lower() or '중지함' in str(reason)


def task_snapshot(state: Path, task_id: str) -> dict:
    """One task's steps for ③: the running/last task from status.json, else tasks/<id>.json."""
    if not TASK_ID_RE.match(task_id or ''):
        return {}
    try:
        st = json.loads((state / 'status.json').read_text('utf-8'))
    except (OSError, ValueError):
        st = {}
    for t in (st.get('task'), st.get('last_task')):
        if isinstance(t, dict) and t.get('id') == task_id:
            return t
    try:
        return json.loads((state / 'tasks' / f'{task_id}.json').read_text('utf-8'))
    except (OSError, ValueError):
        # A task created directly in GitHub has no conversation request and
        # may not have a local status snapshot on this particular PC.
        path = ROOT / collab.TASK_DIR / f'{task_id}.json'
        try:
            task = json.loads(path.read_text('utf-8'))
        except (OSError, ValueError):
            return {}
        if task.get('id') != task_id or task.get('request'):
            return {}
        return {'id': task_id, 'goal': task.get('goal', ''),
                'roles': task.get('roles', {}), 'priority': task.get('priority', 3),
                'steps': [], 'outcome': 'cancelled' if task.get('status') == 'blocked' else None}


def read_jsonl(path: Path, limit: int = 2000) -> list[dict]:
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


def merged_task_conversation(state: Path, messages: list[dict]) -> list[dict]:
    """Include GitHub-created tasks in the existing ① request/result layout.

    Never manufacture a successful result: only an actual published report
    produces an 'answer'. Preserve real user submissions and their order.
    """
    linked = {m.get('task') for m in messages
              if isinstance(m, dict) and m.get('task')}
    snapshots = {}
    for path in sorted((state / 'tasks').glob('*.json')):
        if not TASK_ID_RE.fullmatch(path.stem):
            continue
        try:
            record = json.loads(path.read_text('utf-8'))
            if isinstance(record, dict) and record.get('id') == path.stem:
                snapshots[path.stem] = record
        except (OSError, ValueError):
            continue
    try:
        status = json.loads((state / 'status.json').read_text('utf-8'))
    except (OSError, ValueError):
        status = {}
    for obj in (status.get('task'), status.get('last_task')):
        if isinstance(obj, dict) and TASK_ID_RE.fullmatch(str(obj.get('id', ''))):
            snapshots[obj['id']] = obj
    starts = {}
    for event in read_jsonl(state / 'history.jsonl', 2000):
        if event.get('event') == 'task_start' and TASK_ID_RE.fullmatch(str(event.get('task', ''))):
            starts[event['task']] = event.get('ts', '')
    tasks_path = ROOT / collab.TASK_DIR
    synthetic = []
    for path in sorted(tasks_path.glob('*.json')):
        if not TASK_ID_RE.fullmatch(path.stem) or path.stem in linked:
            continue
        try:
            task = json.loads(path.read_text('utf-8'))
        except (OSError, ValueError):
            continue
        if task.get('id') != path.stem or task.get('request'):
            continue  # Conversation-submitted tasks keep their original history.
        record = snapshots.get(path.stem) or {}
        report = ROOT / f'tools/ai-collab/reports/{path.stem}.md'
        has_report = report.is_file()
        if not record and not has_report and task.get('status') != 'blocked':
            continue  # Do not fill ① with unrelated, never-executed proposals.
        timestamp = (record.get('started') or starts.get(path.stem) or
                     datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat())
        request = 'GIT_' + path.stem
        synthetic.extend([
            {'kind': 'request', 'request': request, 'task': path.stem,
             'head': (task.get('roles') or {}).get('head', task.get('agent')),
             'text': task.get('goal', ''), 'ts': timestamp, 'direct': True,
             'public': bool(task.get('public')), 'apply': bool(task.get('apply')),
             'files': []},
            {'kind': 'accepted', 'request': request, 'task': path.stem, 'ts': timestamp}
        ])
        if has_report and (record.get('outcome') == 'published' or
                           task.get('status') == 'done'):
            synthetic.append({
                'kind': 'answer', 'request': request, 'task': path.stem,
                'head': (record.get('roles') or {}).get('head') or
                        (task.get('roles') or {}).get('head') or task.get('agent'),
                'mode': 'split' if task.get('roles') else 'direct',
                'verdict': ((record.get('integration') or {}).get('verdict') or 'approve'),
                'text': report.read_text('utf-8')[:12000],
                'report': f'tools/ai-collab/reports/{path.stem}.md',
                'ts': record.get('ended') or timestamp
            })
        elif record.get('outcome') == 'cancelled' or task.get('status') == 'blocked':
            synthetic.append({'kind': 'cancelled', 'request': request,
                              'task': path.stem, 'ts': record.get('ended') or timestamp})
    return sorted(messages + synthetic, key=lambda m: str(m.get('ts') or ''))


def kilo_models() -> list[dict]:
    try:
        import candidates
        return candidates.kilo_free_models()
    except Exception:   # noqa: BLE001
        return []


def gemini_api_ready() -> bool:
    try:
        import candidates
        cfg = candidates.load_config()
        return bool(cfg.get('gemapi_free_tier') and cfg.get('gemapi_model'))
    except Exception:   # noqa: BLE001
        return False


def free_ai_name(selected, models, cli_name, services):
    """Names from saved connection metadata, not a hard-coded provider catalogue."""
    available = {m['id'] for m in models}
    routes = []
    for p in services:
        if not p.get('has_key'):
            continue
        name = str(p.get('name') or '')
        provider = str(p.get('display_name') or name)
        labels = p.get('model_names') or {}
        kind = p.get('route_kind')
        for model in p.get('models') or []:
            mid = f'custom/{name}/{model}'
            if mid not in available:
                continue
            model_name = str(labels.get(model) or model)
            label = provider if kind == 'gateway' else model_name if kind == 'direct' else f'{provider} · {model_name}'
            routes.append((mid, label))
    if cli_name:
        routes.insert(0, ('', cli_name))
    if selected:
        routes.sort(key=lambda r: r[0] != selected)
    names = list(dict.fromkeys(label for _, label in routes if label))
    return ' / '.join(names) if names else '미연결'


def free_ai_display_name(selected, models):
    try:
        import candidates
        import providers
        cli_name = accounts.MEMBERS['kilo']['cli'].capitalize() if candidates.kilo_ready() else None
        return free_ai_name(selected, models, cli_name, providers.listing())
    except Exception:   # display only; leave the existing connection state authoritative
        return '미연결'


def api_usage(registry: dict) -> tuple[dict, dict]:
    """Actual local API request records, not provider billing estimates."""
    import candidates
    rows = read_jsonl(candidates.home() / 'usage.jsonl', 0)
    now = datetime.now().astimezone()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    hour = now.timestamp() - 3600
    by_model, by_provider = {}, {}
    for row in rows:
        model = str(row.get('model') or '')
        try:
            stamp = float(row.get('t', 0))
        except (TypeError, ValueError):
            continue
        if not model.startswith('custom/'):
            continue
        if stamp >= hour:
            prefix = model.split('/', 2)[1]
            by_provider[prefix] = by_provider.get(prefix, 0) + 1
        if stamp >= midnight:
            u = by_model.setdefault(model, {'calls': 0, 'failed': 0, 'quota': 0})
            u['calls'] += 1
            u['failed'] += row.get('status') != 'done'
            u['quota'] += row.get('status') == 'quota'
            for name in ('tokens_in', 'tokens_out'):
                if isinstance(row.get(name), int) and not isinstance(row[name], bool) and row[name] >= 0:
                    u[name] = u.get(name, 0) + row[name]
    usage, limits = {}, {}
    for member, agent in registry.items():
        usage[member] = by_model.get(agent['model_id'], {'calls': 0, 'failed': 0, 'quota': 0})
        try:
            budget = int(int(agent.get('hourly_limit') or 60) * candidates.SAFETY_MARGIN)
        except (TypeError, ValueError):
            budget = 0
        used = by_provider.get(agent['provider'], 0)
        limits[member] = quota.entry([quota.window('1시간(공통)', used * 100 / budget, used=used, limit=budget)] if budget else [],
                                    '자체 집계', '서비스 공통 안전 한도')
    return usage, limits


def insights(state: Path) -> dict:
    """Per-AI today usage, score averages, toggles: what the head also weighs."""
    today = datetime.now().astimezone().date().isoformat()
    import agent_registry
    registry = agent_registry.catalog()
    members = collab.ALL_MEMBERS + tuple(registry)
    use = {m: {'calls': 0, 'seconds': 0.0, 'quota': 0, 'failed': 0, 'last': ''} for m in members}
    for e in read_jsonl(state / 'usage.jsonl'):
        m = e.get('member')
        if m in use and str(e.get('ts', '')).startswith(today):
            u = use[m]
            u['calls'] += 1
            u['seconds'] += float(e.get('seconds') or 0)
            u['quota'] += e.get('status') == 'quota'
            u['failed'] += e.get('status') == 'failed'
            u['last'] = e.get('ts', '')
    scores = {m: {'n': 0, 'accuracy': 0.0, 'completeness': 0.0, 'efficiency': 0.0, 'recent': []} for m in members}
    for e in read_jsonl(state / 'scores.jsonl', 500):
        m = e.get('worker')
        if m in scores and e.get('judge') != m:
            s = scores[m]
            s['n'] += 1
            for k in ('accuracy', 'completeness', 'efficiency'):
                s[k] += float(e.get(k) or 0)
            s['recent'] = (s['recent'] + [{'task': e.get('task'), 'subtask': e.get('subtask'),
                                           'avg': round(sum(float(e.get(k) or 0) for k in
                                                            ('accuracy', 'completeness', 'efficiency')) / 3, 1),
                                           'comment': e.get('comment', '')}])[-5:]
    for s in scores.values():
        if s['n']:
            for k in ('accuracy', 'completeness', 'efficiency'):
                s[k] = round(s[k] / s['n'], 1)
    try:
        agents = json.loads((state / 'agents.json').read_text('utf-8'))
    except (OSError, ValueError):
        agents = {}
    toggles = {m: bool((agents.get(m) or {}).get('enabled', m not in collab.PUBLIC_WORKERS))
               for m in members}   # free public-only workers are opt-in
    toggles.update(agent_registry.enabled(registry, agents))
    import candidates
    cli_available = accounts.available_cli_members(state)
    available = {m: m in cli_available for m in collab.ALL_MEMBERS}
    available['kilo'] = available['kilo'] and candidates.kilo_ready()
    available.update({m: a['ready'] for m, a in registry.items()})
    blocks = control.quota_blocks(state)
    api_use, api_limits = api_usage(registry)
    for m, values in api_use.items():
        use[m].update(values)
    models = {m: str((agents.get(m) or {}).get('model') or '') for m in members}
    models.update({m: a['model_id'] for m, a in registry.items()})
    for u in use.values():
        u['seconds'] = round(u['seconds'])
    failed = []
    try:
        memory = json.loads((state / 'failed.json').read_text('utf-8'))
    except (OSError, ValueError):
        memory = {}
    for key, value in (memory.items() if isinstance(memory, dict) else []):
        ts, _, reason = str(value).partition(' ')
        failed.append({'task': str(key).split(':')[0], 'ts': ts, 'reason': reason,
                       'outcome': 'cancelled' if is_cancel(reason) else 'failed', **control.explain(reason)})
    failed.sort(key=lambda f: f['ts'], reverse=True)
    last = {}
    try:
        st = json.loads((state / 'status.json').read_text('utf-8'))
        lt = st.get('last_task') or {}
        if lt.get('outcome') and lt.get('outcome') != 'published':
            last = {'task': lt.get('id'), 'outcome': lt['outcome'], 'reason': lt.get('reason', ''),
                    **control.explain(lt.get('reason') or lt['outcome'])}
    except (OSError, ValueError):
        pass
    free_models = [m for m in kilo_models() if not m.get('custom')]
    if models.get('kilo', '').startswith('custom/'):
        models['kilo'] = ''
    import orchestrator
    return {'today': use, 'scores': scores, 'enabled': toggles, 'models': models,
            'worker_capacity': {'parallel_subtasks': agent_registry.parallel_limit(agents),
                                'max_parallel': agent_registry.MAX_PARALLEL,
                                'additional_slots': sum(bool(available[m]) for m in tuple(registry) + collab.PUBLIC_WORKERS)},
            'api_agents': list(registry.values()),
            'upper_members': [m for m in collab.heads() if m != 'kilo' and available.get(m) and toggles.get(m) and m not in blocks],
            'available': available,
            'quota': blocks, 'limits': {**quota.load(state), **api_limits},
            'failed': failed[:20], 'last_problem': last,
            'gemini_api': gemini_api_ready(), 'kilo_models': free_models,
            'free_ai_name': accounts.MEMBERS['kilo']['cli'].capitalize()}


CSP = ("default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; "
       "connect-src 'self'; img-src 'self' data: blob:; media-src 'self'; frame-src 'self'; base-uri 'none'; form-action 'none'")


def make_handler(state: Path):
    class Handler(BaseHTTPRequestHandler):
        server_version = 'AIMemDashboard/1'

        def log_message(self, *args):  # keep the console quiet
            pass

        def send(self, code: int, body: bytes, kind: str, csp: str = CSP, disposition: str | None = None) -> None:
            self.send_response(code)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', csp)
            if disposition:
                self.send_header('Content-Disposition', disposition)
            self.send_header('Referrer-Policy', 'no-referrer')
            self.end_headers()
            self.wfile.write(body)

        def send_json(self, data, code: int = 200) -> None:
            self.send(code, json.dumps(data, ensure_ascii=False).encode('utf-8'),
                      'application/json; charset=utf-8')

        def is_remote(self) -> bool:
            """Came through the private-network proxy (or any non-loopback host). Local browsers
            never send forwarding/identity headers; Tailscale Serve does."""
            host = (self.headers.get('Host') or '').split(':')[0].lower()
            return host not in ('127.0.0.1', 'localhost') or any(
                self.headers.get(h) for h in ('X-Forwarded-For', 'Forwarded', 'X-Forwarded-Host',
                                              'Tailscale-User-Login'))

        def who(self) -> dict:
            return {'from': 'remote' if self.is_remote() else 'local',
                    'login': self.headers.get('Tailscale-User-Login', ''),
                    'ip': self.headers.get('X-Forwarded-For', '') or self.client_address[0]}

        def base_url(self) -> str:
            """Where the browser reached us: the OAuth callback must come back to the same place."""
            tailnet = getattr(self.server, 'tailnet_origin', '')
            if self.is_remote():
                return tailnet or 'https://' + (self.headers.get('Host') or '')
            host = (self.headers.get('Host') or '').split(':')[0].lower()
            port = self.server.server_address[1]
            return f'http://127.0.0.1:{port}'   # OAuth apps register 127.0.0.1 (RFC 8252), not localhost

        def account_manage_allowed(self) -> bool:
            """Local owner, signed-in user, approved device, or authenticated private proxy."""
            if not self.is_remote():
                return True
            tailnet = getattr(self.server, 'tailnet_origin', '')
            if not tailnet or (self.command == 'POST' and self.headers.get('Origin') != tailnet):
                return False
            if self.signed_user():
                return True
            if remote.device_for(state, remote.cookie_value(self.headers.get('Cookie', ''))):
                return True
            # Tailscale Serve adds identity only for authenticated private-network clients.
            # Never accept this header from a direct non-loopback peer.
            return (self.client_address[0] in ('127.0.0.1', '::1')
                    and bool(self.headers.get('Tailscale-User-Login')))

        def signed_user(self) -> dict | None:
            # computed per request: one handler object can serve several keep-alive requests
            if not signin.active(state):
                return None
            return signin.user_for(state, signin.cookie(self.headers.get('Cookie', ''), signin.COOKIE))

        def signin_gate(self, method: str, path: str) -> bool:
            """GitHub/Google sign-in (off unless configured). True when answered here."""
            if path.startswith('/auth/') or path in ('/api/ping', '/api/bye') or not signin.active(state):
                return False
            if not self.is_remote() and not signin.load(state)['local_required']:
                return False
            if self.signed_user():
                return False
            if method == 'GET' and path in ('/', '/index.html'):
                self.send_response(302)
                self.send_header('Location', '/auth/login')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', '0')
                self.end_headers()
            else:
                self.send_json({'error': '로그인이 필요합니다. 페이지를 새로고침해 로그인하세요.'}, 401)
            return True

        def set_cookie_headers(self, cookies: list[tuple[str, str, int]]) -> None:
            secure = '; Secure' if self.base_url().startswith('https://') else ''
            for name, value, age in cookies:
                self.send_header('Set-Cookie', f'{name}={value}; Path=/; Max-Age={age}; HttpOnly; SameSite=Lax{secure}')

        def redirect(self, where: str, cookies: list[tuple[str, str, int]] = ()) -> None:
            self.send_response(302)
            self.send_header('Location', where)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.set_cookie_headers(list(cookies))
            self.send_header('Content-Length', '0')
            self.end_headers()

        def do_auth(self, url) -> None:
            """/auth/login, /auth/<provider>, /auth/<provider>/callback."""
            parts = url.path.strip('/').split('/')
            if not self.is_remote() and (self.headers.get('Host') or '').split(':')[0].lower() == 'localhost':
                # cookies are per host: sign in on 127.0.0.1, where the callback comes back
                return self.redirect(self.base_url() + self.path)
            if parts == ['auth', 'login']:
                if self.signed_user() or not signin.active(state):
                    return self.redirect('/')
                return self.send(200, signin.login_page(state).encode('utf-8'), 'text/html; charset=utf-8')
            provider = parts[1] if len(parts) > 1 else ''
            if provider not in signin.PROVIDERS or len(parts) > 3 or (len(parts) == 3 and parts[2] != 'callback'):
                return self.send(404, b'not found', 'text/plain; charset=utf-8')
            try:
                if len(parts) == 2:
                    if not signin.active(state):
                        raise signin.Denied('로그인이 꺼져 있습니다.')
                    where, st = signin.begin(state, provider, self.base_url())
                    return self.redirect(where, [(signin.STATE_COOKIE, st, signin.STATE_TTL)])
                q = parse_qs(url.query)
                token, who = signin.finish(state, provider, q.get('code', [''])[0], q.get('state', [''])[0],
                                           signin.cookie(self.headers.get('Cookie', ''), signin.STATE_COOKIE))
            except signin.Denied as exc:
                remote.log(state, {**self.who(), 'method': 'GET', 'path': f'/auth/{provider}', 'result': 'denied'})
                page = signin.login_page(state, str(exc)) if signin.active(state) else str(exc)
                return self.send(403, page.encode('utf-8'), 'text/html; charset=utf-8')
            remote.log(state, {**self.who(), 'event': 'signin', 'account': f"{who['provider']}:{who['id']}"})
            self.redirect('/', [(signin.COOKIE, token, signin.SESSION_DAYS * 86400), (signin.STATE_COOKIE, '', 0)])

        def remote_gate(self, method: str, path: str) -> bool:
            """True when the request was answered here (blocked or the approval page)."""
            if not self.is_remote() or path.startswith('/auth/'):
                return False
            if self.signed_user():   # a signed-in allowed account stands in for device approval
                if method == 'POST' or path in ('/', '/index.html'):
                    u = self.signed_user()
                    remote.log(state, {**self.who(), 'account': f"{u['provider']}:{u['id']}", 'method': method, 'path': path})
                return False
            if not remote.load(state)['pairing']:
                if method == 'POST' or path in ('/', '/index.html'):
                    remote.log(state, {**self.who(), 'method': method, 'path': path})
                return False
            if method == 'POST' and path == '/api/pair':
                return False
            device = remote.device_for(state, remote.cookie_value(self.headers.get('Cookie', '')))
            if device:
                if method == 'POST' or path in ('/', '/index.html'):
                    remote.log(state, {**self.who(), 'device': device['id'], 'method': method, 'path': path})
                return False
            remote.log(state, {**self.who(), 'method': method, 'path': path, 'result': 'denied'})
            if method == 'GET' and path in ('/', '/index.html'):
                self.send(200, remote.PAIR_PAGE.encode('utf-8'), 'text/html; charset=utf-8')
            else:
                self.send_json({'error': '이 기기는 승인되지 않았습니다. PC에서 만든 코드로 승인하세요.'}, 401)
            return True

        def do_pair(self) -> None:
            origin = self.headers.get('Origin') or ''
            tailnet = getattr(self.server, 'tailnet_origin', '')
            host = (self.headers.get('Host') or '').split(':')[0].lower()
            if not (self.is_remote() and remote.load(state)['pairing']) or \
                    (origin and origin != tailnet and urlparse(origin).hostname != host):
                return self.send_json({'error': '승인을 받을 수 없는 요청입니다.'}, 403)
            try:
                data = self.read_json()
                token = remote.pair(state, str(data.get('code', '')), str(data.get('name', '')),
                                    self.headers.get('Tailscale-User-Login', ''))
            except ValueError as exc:
                remote.log(state, {**self.who(), 'method': 'POST', 'path': '/api/pair', 'result': 'denied'})
                return self.send_json({'error': str(exc)[:200]}, 400)
            body = json.dumps({'ok': True}).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Set-Cookie', f'{remote.COOKIE}={token}; Path=/; Max-Age={remote.SESSION_DAYS * 86400}; '
                                           'HttpOnly; Secure; SameSite=Strict')
            self.end_headers()
            self.wfile.write(body)

        def do_logout(self) -> None:
            """Same-origin POST only (a cross-site page cannot sign you out)."""
            origin = self.headers.get('Origin') or ''
            if not self.write_allowed() and not (origin and origin.rstrip('/') == self.base_url().rstrip('/')):
                return self.send_json({'error': '로그아웃 요청을 확인하지 못했습니다.'}, 403)
            signin.logout(state, signin.cookie(self.headers.get('Cookie', ''), signin.COOKIE))
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.set_cookie_headers([(signin.COOKIE, '', 0)])
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_mcp(self, path: str) -> None:
            """External AI gateway (off by default). Own secret, so no device pairing; the
            secret part of the path is never written to any log."""
            entry = {**self.who(), 'method': 'POST', 'path': '/mcp', 'kind': 'gateway'}
            if not gateway.load(state).get('enabled'):
                return self.send(404, b'not found', 'text/plain; charset=utf-8')
            if not gateway.authorized(state, path, self.headers.get('Authorization', '')):
                remote.log(state, {**entry, 'result': 'denied'})
                return self.send_json({'error': 'unauthorized'}, 401)
            if not gateway.origin_ok(state, self.headers.get('Origin', '')):
                remote.log(state, {**entry, 'result': 'origin'})
                return self.send_json({'error': 'origin not allowed'}, 403)
            if not gateway.rate_ok():
                remote.log(state, {**entry, 'result': 'rate'})
                return self.send_json({'error': 'too many requests'}, 429)
            try:
                size = int(self.headers.get('Content-Length') or 0)
            except ValueError:
                size = 0
            if size <= 0 or size > gateway.MAX_BODY:
                return self.send_json({'error': 'bad size'}, 413)
            body = self.rfile.read(size)
            code, reply = gateway.handle(state, body)
            remote.log(state, {**entry, 'result': str(code), 'call': gateway.describe(body)})
            if reply is None:
                return self.send(202, b'', 'text/plain; charset=utf-8')
            self.send_json(reply, code)

        def do_GET(self):
            url = urlparse(self.path)
            if url.path == '/mcp' or url.path.startswith('/mcp/'):
                return self.send(405, b'POST only', 'text/plain; charset=utf-8')
            if self.signin_gate('GET', url.path) or self.remote_gate('GET', url.path):
                return
            if url.path.startswith('/auth/'):
                return self.do_auth(url)
            if url.path != '/api/ping':  # our own reuse probe is not a viewer
                self.server.seen_client = True
                self.server.last_seen = time.monotonic()
            if url.path in ('/', '/index.html'):
                page = PAGE.read_text('utf-8').replace('__CONDUCTOR_TOKEN__', TOKEN)
                page = page.replace('__I18N_EN__', i18n_json())
                self.send(200, page.encode('utf-8'), 'text/html; charset=utf-8')
            elif url.path == '/api/rules':
                self.send_json(rules.describe(state))
            elif url.path == '/api/rules/file':
                try:
                    self.send_json(rules.read_doc(state, parse_qs(url.query).get('path', [''])[0]))
                except (OSError, ValueError) as exc:
                    self.send_json({'error': str(exc)[:200]}, 400)
            elif url.path == '/api/share':
                self.send_json(share.describe(rules.ROOT, state))
            elif url.path == '/api/task':
                self.send_json(task_snapshot(state, parse_qs(url.query).get('id', [''])[0]))
            elif url.path == '/api/conversation':
                messages = read_jsonl(inbox.conversation_file(state), 400)
                # Reflect cancellations saved before this UI fix, without changing
                # or replaying the existing conversation history.
                pending = control._read(state / 'cancel.json')
                seen = {(e.get('request'), e.get('task')) for e in messages
                        if e.get('kind') in ('cancel_requested', 'cancelled')}
                for e in list(messages):
                    key = (e.get('request'), e.get('task'))
                    if (e.get('kind') == 'accepted' and e.get('task') in pending
                            and key not in seen):
                        messages.append({'kind': 'cancel_requested',
                                         'request': key[0], 'task': key[1]})
                        seen.add(key)
                self.send_json(merged_task_conversation(state, messages))
            elif url.path == '/api/ui':
                try:
                    self.send_json(json.loads((state / 'ui.json').read_text('utf-8')))
                except (OSError, ValueError):
                    self.send_json({})
            elif url.path == '/api/install':
                self.send_json(installer.cached_check(state))   # checking runs programs: POST only
            elif url.path == '/api/providers':
                import candidates
                import providers
                self.send_json({'providers': providers.listing(), 'paid': candidates.paid_allowed(),
                                'upper': collab.paid_custom_ready()})
            elif url.path == '/api/accounts':
                self.send_json({**accounts.cached(state), 'can_manage': self.account_manage_allowed()})
            elif url.path == '/api/projects':
                # Left project menu: GitHub repositories (gh sign-in, cached 10 min) + registry.
                refresh = parse_qs(url.query).get('refresh', [''])[0] == '1'
                try:
                    repos = projects.list_repos(state, refresh=refresh)
                except collab.Blocked as exc:
                    repos = {'github': projects.github_state(), 'repos': [], 'error': str(exc)[:200]}
                menu = projects.view(rules.ROOT, state, repos)
                menu['local'] = workspace.list_projects(state)      # local-first projects (5절)
                menu['workspace'] = str(workspace.root(state))
                self.send_json(menu)
            elif url.path == '/api/projects/branches':
                try:
                    self.send_json({'branches': projects.list_branches(
                        parse_qs(url.query).get('repo', [''])[0])})
                except (ValueError, collab.Blocked) as exc:
                    self.send_json({'error': str(exc)[:200], 'branches': []}, 400)
            elif url.path == '/api/explorer/file':
                # One-time ticket issued to the token holder (POST /api/explorer op=ticket).
                try:
                    target = explorer.redeem(state, parse_qs(url.query).get('t', [''])[0])
                    kind = mimetypes.guess_type(target.name)[0] or 'application/octet-stream'
                    return self.send(200, target.read_bytes(), kind,
                                     disposition=f"attachment; filename*=UTF-8''{quote(target.name)}")
                except (explorer.Denied, OSError) as exc:
                    msg = str(exc)[:200] if isinstance(exc, explorer.Denied) else '읽지 못했습니다.'
                    return self.send(400, msg.encode('utf-8'), 'text/plain; charset=utf-8')
            elif url.path == '/api/remote':
                # Remote devices and access log: managed only from this PC itself.
                if self.is_remote() or not self.write_allowed():
                    return self.send_json({'error': '이 PC의 상태판에서만 볼 수 있습니다.'}, 403)
                return self.send_json({**remote.public_view(state), 'log': remote.recent(state, 40),
                                       'tailnet': getattr(self.server, 'tailnet_origin', '')})
            elif url.path == '/api/signin':
                if not self.write_allowed():
                    return self.send_json({'error': '이 PC의 상태판에서만 볼 수 있습니다.'}, 403)
                me = self.signed_user()
                info = {'user': me, 'local': not self.is_remote(), 'base': self.base_url()}
                if self.is_remote():
                    return self.send_json({**info, 'active': signin.active(state)})
                return self.send_json({**signin.view(state), **info})
            elif url.path == '/api/gateway':
                if self.is_remote() or not self.write_allowed():
                    return self.send_json({'error': '이 PC의 상태판에서만 볼 수 있습니다.'}, 403)
                return self.send_json({**gateway.view(state),
                                       'log': [e for e in remote.recent(state, 200) if e.get('kind') == 'gateway'][-20:]})
            elif url.path in ('/api/apps', '/api/permissions'):
                # Installed apps (allowed first) and the local permission history: token holder only.
                if not self.write_allowed():
                    return self.send_json({'error': '이 PC의 상태판에서만 볼 수 있습니다.'}, 403)
                if url.path == '/api/apps':
                    return self.send_json(apps.view(state))
                return self.send_json({'history': explorer.history(state)})
            elif url.path in ('/api/explorer', '/api/explorer/list'):
                # Local files: same origin/token checks as writes, read-only, default deny.
                if not self.write_allowed():
                    return self.send_json({'error': '이 PC의 상태판에서만 볼 수 있습니다.'}, 403)
                q = parse_qs(url.query)
                arg = lambda k: q.get(k, [''])[0]  # noqa: E731
                try:
                    if url.path == '/api/explorer':
                        return self.send_json(explorer.view(state))
                    return self.send_json(explorer.list_dir(state, arg('root'), arg('path')))
                except (explorer.Denied, OSError) as exc:
                    return self.send_json({'error': str(exc)[:200] if isinstance(exc, explorer.Denied)
                                           else '읽지 못했습니다.'}, 400)
            elif url.path == '/api/insights':
                self.send_json(insights(state))
            elif url.path == '/api/file':
                q = parse_qs(url.query)
                self.serve_file(q.get('path', [''])[0], q.get('download', [''])[0] == '1')
            elif url.path == '/api/ping':
                self.send_json({'app': APP_ID})
            elif url.path == '/api/page-version':
                # The page reloads itself when dashboard.html changes on disk (git pull).
                st = PAGE.stat()
                # TOKEN changes on every server start, so a restarted server also reloads the page.
                self.send_json({'v': f'{st.st_mtime_ns}-{st.st_size}-{TOKEN[:6]}'})
            elif url.path == '/api/status':
                try:
                    data = json.loads((state / 'status.json').read_text('utf-8'))
                except (OSError, ValueError):
                    return self.send_json({'error': 'no-status',
                                           'detail': 'Runner가 아직 상태를 기록하지 않았습니다.'}, 404)
                self.send_json(data)
            elif url.path == '/api/history':
                try:
                    n = max(1, min(int(parse_qs(url.query).get('n', ['200'])[0]), 2000))
                except ValueError:
                    n = 200
                try:
                    lines = (state / 'history.jsonl').read_text('utf-8').splitlines()[-n:]
                except OSError:
                    lines = []
                events = []
                for line in reversed(lines):
                    try:
                        events.append(json.loads(line))
                    except ValueError:
                        continue
                self.send_json(events)
            else:
                self.send(404, b'not found', 'text/plain; charset=utf-8')

        def serve_file(self, rel: str, download: bool = False):
            """Preview attachments and outputs that live in the repository only."""
            try:
                rel = collab.safe_relative(rel)
            except collab.Blocked:
                return self.send(400, b'bad path', 'text/plain; charset=utf-8')
            kind = PREVIEW_TYPES.get(Path(rel).suffix.lower())
            path = (collab.BASE / rel).resolve()
            if (not rel.startswith(SERVE_ROOTS) or kind is None or not path.is_file()
                    or not path.is_relative_to(collab.BASE.resolve())):
                return self.send(404, b'not found', 'text/plain; charset=utf-8')
            if rel.startswith('tools/ai-collab/reports/') and path.suffix.lower() != '.md':
                return self.send(404, b'not found', 'text/plain; charset=utf-8')
            name = download_name(rel)
            self.send(200, path.read_bytes(), kind, csp=SANDBOX_CSP if path.suffix.lower() == '.html' else CSP,
                      disposition=(f"attachment; filename*=UTF-8''{quote(name)}" if download else None))

        def write_allowed(self) -> bool:
            """Keep loopback writes unchanged; allow only the configured HTTPS Tailnet origin.

            A Tailscale Serve proxy may forward the original Host or rewrite it to
            127.0.0.1. Remote writes always require the exact HTTPS Origin and the
            existing per-start token. Other hosts/origins remain blocked.
            """
            host = (self.headers.get('Host') or '').split(':')[0].lower()
            origin = self.headers.get('Origin') or ''
            loopback = ('127.0.0.1', 'localhost')
            local = host in loopback and (not origin or urlparse(origin).hostname in loopback)
            tailnet = getattr(self.server, 'tailnet_origin', '')
            remote_host = urlparse(tailnet).hostname if tailnet else None
            remote = bool(tailnet and origin == tailnet and host in (*loopback, remote_host))
            return (local or remote) and secrets.compare_digest(
                self.headers.get('X-Conductor-Token', ''), TOKEN)

        def read_json(self):
            size = int(self.headers.get('Content-Length') or 0)
            if size <= 0 or size > MAX_BODY:
                raise ValueError('요청 크기가 허용 범위를 벗어났습니다.')
            if 'application/json' not in (self.headers.get('Content-Type') or ''):
                raise ValueError('JSON 요청만 받습니다.')
            return json.loads(self.rfile.read(size).decode('utf-8'))

        def do_POST(self):
            path = urlparse(self.path).path
            if path == '/mcp' or path.startswith('/mcp/'):
                return self.do_mcp(path)
            if self.signin_gate('POST', path) or self.remote_gate('POST', path):
                return
            if path == '/auth/logout':
                return self.do_logout()
            if path == '/api/pair':
                return self.do_pair()
            if not self.is_remote() and path != '/api/bye':
                remote.log(state, {**self.who(), 'method': 'POST', 'path': path})
            # The page's "closing" beacon carries no body and changes nothing on disk.
            if path == '/api/bye':
                self.server.bye_at = time.monotonic()
                return self.send(204, b'', 'text/plain; charset=utf-8')
            if path not in ('/api/submit', '/api/agents', '/api/ui', '/api/cancel', '/api/retry', '/api/head',
                            '/api/quota-clear', '/api/rules', '/api/rules/file', '/api/share',
                            '/api/accounts', '/api/projects', '/api/github/login', '/api/explorer',
                            '/api/install', '/api/workspace', '/api/apps', '/api/remote', '/api/gateway', '/api/signin',
                            '/api/providers'):
                return self.send(405, b'read-only', 'text/plain; charset=utf-8')
            if not self.write_allowed():
                return self.send_json({'error': '이 PC의 상태판에서만 보낼 수 있습니다.'}, 403)
            self.server.last_seen = time.monotonic()
            try:
                data = self.read_json()
                if path == '/api/cancel':
                    task_id = str(data.get('task') or '').strip()
                    request_id = str(data.get('request') or '').strip()
                    history = read_jsonl(inbox.conversation_file(state), 400)
                    if request_id:
                        if not inbox.REQUEST_RE.fullmatch(request_id):
                            raise ValueError('요청 번호가 올바르지 않습니다.')
                        expected = 'CHAT_' + re.sub(r'[^A-Z0-9]', '_', request_id.upper())[:40]
                        if task_id and task_id != expected:
                            raise ValueError('작업과 요청 번호가 일치하지 않습니다.')
                        if not task_id:
                            queued = (inbox.inbox_dir(state) / request_id / 'request.json').is_file()
                            accepted = any(e.get('kind') == 'accepted' and
                                           e.get('request') == request_id for e in history)
                            if not (queued or accepted):
                                raise ValueError('중지할 요청을 찾을 수 없습니다.')
                            task_id = expected
                    if not task_id:
                        raise ValueError('작업 번호가 필요합니다.')
                    if not request_id:
                        request_id = next((e.get('request', '') for e in reversed(history)
                                           if e.get('kind') == 'accepted' and
                                           e.get('task') == task_id), '')
                    control.request_cancel(state, task_id)
                    if request_id and not any(
                            e.get('request') == request_id and
                            e.get('kind') in ('cancel_requested', 'cancelled') for e in history):
                        inbox.log(state, {'kind': 'cancel_requested',
                                          'request': request_id, 'task': task_id})
                    try:
                        (state / 'wake').write_text('cancel', 'utf-8')
                    except OSError:
                        pass  # Runner still checks the persisted cancellation each cycle.
                    return self.send_json({'ok': True})
                if path == '/api/retry':
                    control.request_retry(state, str(data.get('task', '')))
                    (state / 'wake').write_text('retry', 'utf-8')
                    return self.send_json({'ok': True})
                if path == '/api/rules':
                    rules.save(state, data)
                    return self.send_json(rules.describe(state))
                if path == '/api/rules/file':
                    try:
                        return self.send_json(rules.write_doc(state, str(data.get('path', '')),
                                                              str(data.get('text', '')), str(data.get('hash', ''))))
                    except collab.Blocked as exc:
                        raise ValueError(str(exc)[:300]) from exc
                if path == '/api/accounts':
                    op = data.get('op')
                    if op in ('connect', 'disconnect', 'reconnect'):
                        # The existing sign-in, device, exact-origin and token gates run above.
                        if not self.account_manage_allowed():
                            return self.send_json({'error': 'AI 계정 관리 권한이 없습니다.'}, 403)
                        member = str(data.get('member', ''))
                        try:
                            res = getattr(accounts, op)(member, state)
                        except ValueError as exc:
                            return self.send_json({'error': str(exc)[:300]}, 400)
                        if res.get('ok'):
                            res['accounts'] = {**accounts.check_all(state),
                                               'can_manage': self.account_manage_allowed()}
                        return self.send_json(res)
                    return self.send_json({**accounts.check_all(state),
                                           'can_manage': self.account_manage_allowed()})
                if path == '/api/providers':
                    # User-added model services (providers.py). Remote pages pass write_allowed() above
                    # (exact Tailnet origin + token, encrypted private network), so the CEO can add models
                    # from the Mac too (2026-12-09: the online list failed on the remote page).
                    import providers
                    op, name = data.get('op'), str(data.get('name') or '')
                    try:
                        if op == 'save':
                            import agent_registry
                            previous_agents = agent_registry.catalog()
                            models = data.get('models')
                            if isinstance(models, str):
                                models = [m for m in re.split(r'[\s,]+', models) if m]
                            providers.save(name, str(data.get('base_url') or ''), str(data.get('format') or 'openai'),
                                           models if isinstance(models, list) else [], str(data.get('key') or ''),
                                           data.get('free_confirmed') is True, data.get('limit') or None,
                                           display_name=data.get('display_name'), model_names=data.get('model_names'),
                                           route_kind=data.get('route_kind'))
                            self.seed_api_agents(previous_agents)
                        elif op == 'remove':
                            providers.remove(name)
                        elif op == 'probe':
                            return self.send_json(providers.probe(name))
                        elif op == 'models':
                            return self.send_json({'models': providers.remote_models(name)})
                        elif op == 'paid':
                            if self.is_remote():
                                return self.send_json({'error': '유료 API 허용은 이 PC의 상태판에서만 바꿀 수 있습니다.'}, 403)
                            import candidates
                            candidates.set_paid_allowed(data.get('on') is True)
                        elif op == 'search':
                            return self.send_json({'results': providers.search(str(data.get('q') or '')[:100])})
                        else:
                            raise ValueError('op는 save·remove·probe·models·search입니다.')
                    except ValueError as exc:
                        return self.send_json({'error': str(exc)[:300]}, 400)
                    import candidates
                    return self.send_json({'ok': True, 'providers': providers.listing(),
                                           'paid': candidates.paid_allowed(), 'upper': collab.paid_custom_ready()})
                if path == '/api/remote':
                    if self.is_remote():
                        return self.send_json({'error': '원격 기기 관리는 이 PC에서만 할 수 있습니다.'}, 403)
                    op = data.get('op')
                    try:
                        if op == 'pairing':
                            return self.send_json(remote.set_pairing(state, data.get('on') is True))
                        if op == 'code':
                            return self.send_json({'code': remote.new_code(), 'ttl': remote.CODE_TTL})
                        if op == 'revoke':
                            return self.send_json(remote.revoke(state, str(data.get('id', ''))))
                        raise ValueError('알 수 없는 요청입니다.')
                    except ValueError as exc:
                        return self.send_json({'error': str(exc)[:200]}, 400)
                if path == '/api/signin':
                    if self.is_remote():
                        return self.send_json({'error': '로그인 설정은 이 PC에서만 바꿀 수 있습니다.'}, 403)
                    data = data if isinstance(data, dict) else {}
                    if data.get('local_required') is True and not signin.load(state)['local_required'] \
                            and not self.signed_user():
                        return self.send_json({'error': '이 PC에서도 로그인을 요구하려면 먼저 이 PC에서 한 번 로그인해 보세요 '
                                                        '(저장 후 "로그인 해 보기").'}, 400)
                    try:
                        res = signin.configure(state, data)
                    except ValueError as exc:
                        return self.send_json({'error': str(exc)[:300]}, 400)
                    remote.log(state, {**self.who(), 'event': 'signin-config', 'enabled': res['enabled']})
                    return self.send_json(res)
                if path == '/api/gateway':
                    if self.is_remote():
                        return self.send_json({'error': '게이트웨이 설정은 이 PC에서만 바꿀 수 있습니다.'}, 403)
                    op = data.get('op')
                    if op == 'enable':
                        return self.send_json(gateway.enable(state))
                    if op == 'disable':
                        return self.send_json(gateway.disable(state))
                    if op == 'options':
                        flag = lambda k: data[k] is True if k in data else None  # noqa: E731
                        return self.send_json(gateway.set_options(state, flag('allow_submit'), flag('allow_apps')))
                    return self.send_json({'error': '알 수 없는 요청입니다.'}, 400)
                if path == '/api/apps':
                    # Allow / remove / start one discovered app (the page confirms allow first).
                    op, app_id = data.get('op'), str(data.get('id', ''))
                    try:
                        if op == 'grant':
                            return self.send_json(apps.grant(state, app_id))
                        if op == 'revoke':
                            return self.send_json(apps.revoke(state, app_id))
                        if op == 'launch':
                            return self.send_json(apps.launch(state, app_id))
                        if op == 'ai':
                            return self.send_json(apps.set_ai(state, app_id, data.get('on') is True))
                        raise explorer.Denied('알 수 없는 요청입니다.')
                    except explorer.Denied as exc:
                        return self.send_json({'error': str(exc)[:200]}, 400)
                if path == '/api/workspace':
                    # Local projects: create / history / commit / GitHub upload (plan first, then confirm).
                    op, name = data.get('op'), str(data.get('name', ''))
                    try:
                        if op == 'create':
                            return self.send_json(workspace.create(state, name))
                        if op == 'history':
                            return self.send_json({'history': workspace.history(state, name)})
                        if op == 'write':
                            return self.send_json(workspace.set_write(state, name, data.get('on') is True))
                        if op == 'commit':
                            return self.send_json(workspace.commit(state, name, str(data.get('message', ''))))
                        if op == 'publish':
                            return self.send_json(workspace.publish(
                                state, name, str(data.get('repo', '')), str(data.get('visibility', 'private')),
                                confirm=data.get('confirm') is True, allow_public=data.get('allow_public') is True))
                        raise workspace.Refused('알 수 없는 요청입니다.')
                    except workspace.Refused as exc:
                        return self.send_json({'error': str(exc)[:300]}, 400)
                if path == '/api/install':
                    # Install check (no AI call) or one short real call to a chosen AI (INS-04).
                    if data.get('op') == 'probe':
                        member = str(data.get('member', ''))
                        res = installer.probe(member)
                        accounts.note_probe(state, member, res)   # a real call settles 'login unknown'
                        return self.send_json(res)
                    return self.send_json(installer.run_check(collab.BASE, state=state))
                if path == '/api/projects':
                    # Menu checkbox / branch change. The page asks for confirmation before
                    # turning on write; the Runner commits the change to projects.json.
                    item = projects.queue_change(state, data)
                    return self.send_json({'ok': True, 'queued': item})
                if path == '/api/explorer':
                    # Allow/remove read access to one offered place (the page confirms first).
                    try:
                        if data.get('op') == 'grant':
                            explorer.grant(state, str(data.get('path', '')))
                        elif data.get('op') == 'ticket':
                            return self.send_json({'url': '/api/explorer/file?t=' + explorer.ticket(
                                state, str(data.get('root', '')), str(data.get('path', '')))})
                        elif data.get('op') == 'revoke':
                            explorer.revoke(state, str(data.get('root', '')))
                        else:
                            raise explorer.Denied('알 수 없는 요청입니다.')
                    except explorer.Denied as exc:
                        raise ValueError(str(exc)) from exc
                    return self.send_json(explorer.view(state))
                if path == '/api/github/login':
                    return self.send_json(projects.start_login())
                if path == '/api/share':
                    share.save(state, data)
                    return self.send_json(share.describe(rules.ROOT, state))
                if path == '/api/head':
                    control.set_head(state, str(data.get('task', '')), str(data.get('head', '')))
                    return self.send_json({'ok': True})
                if path == '/api/quota-clear':
                    member = str(data.get('member', ''))
                    if member not in collab.all_members():
                        raise ValueError('알 수 없는 AI')
                    control.clear_quota(state, member)
                    return self.send_json({'ok': True})
                if path == '/api/ui':
                    # Layout only (section heights, theme, open items); survives restarts and port changes.
                    raw = json.dumps(data, ensure_ascii=False)
                    if len(raw) > 20000:
                        raise ValueError('화면 설정이 너무 큽니다.')
                    (state / 'ui.json').write_text(raw, 'utf-8')
                    return self.send_json({'ok': True})
                if path == '/api/submit':
                    files = data.get('files') or []
                    if not isinstance(files, list):
                        raise ValueError('첨부 형식이 잘못됐습니다.')
                    meta = inbox.submit(state, str(data.get('text', '')), str(data.get('head', 'gpt')), files,
                                        apply=data.get('apply', True) is not False,
                                        public=data.get('public') is True,
                                        deliver=data.get('deliver', True) is not False,
                                        deliver_format=str(data.get('deliver_format') or 'docx'),
                                        parent=str(data.get('parent') or ''),
                                        reuse=str(data.get('reuse') or ''),
                                        project=str(data.get('project') or ''),
                                        verifier=str(data.get('verifier') or ''))
                    return self.send_json({'ok': True, 'request': meta['id'], 'files': meta['files']})
                if path == '/api/agents' and 'parallel_limit' in data:
                    return self.save_parallel(data['parallel_limit'])
                member = data.get('member')
                if member not in collab.all_members():
                    raise ValueError('member가 필요합니다.')
                AGENTS_LOCK.acquire()   # two quick toggles used to interleave and corrupt agents.json
                try:
                    return self.save_agent(data, member)
                finally:
                    AGENTS_LOCK.release()
            except (ValueError, OSError, json.JSONDecodeError) as exc:
                return self.send_json({'error': str(exc)[:300]}, 400)

        def save_parallel(self, value) -> None:
            import agent_registry
            if type(value) is not int or not 1 <= value <= agent_registry.MAX_PARALLEL:
                raise ValueError('Invalid parallel limit')
            with AGENTS_LOCK:
                try:
                    agents = json.loads((state / 'agents.json').read_text('utf-8'))
                except (OSError, ValueError):
                    agents = {}
                agents['_parallel_limit'] = value
                tmp = state / 'agents.json.tmp'
                tmp.write_text(json.dumps(agents, ensure_ascii=False), 'utf-8')
                os.replace(tmp, state / 'agents.json')
            return self.send_json({'ok': True, 'parallel_limit': value})

        def seed_api_agents(self, previous: dict) -> None:
            """Migrate old settings; newly registered API agents are independent of Kilo."""
            import agent_registry
            with AGENTS_LOCK:
                try:
                    agents = json.loads((state / 'agents.json').read_text('utf-8'))
                except (OSError, ValueError):
                    agents = {}
                agent_registry.seed_settings(agents, previous)
                agent_registry.seed_settings(agents, agent_registry.catalog(), new=True)
                tmp = state / 'agents.json.tmp'
                tmp.write_text(json.dumps(agents, ensure_ascii=False), 'utf-8')
                os.replace(tmp, state / 'agents.json')

        def save_agent(self, data: dict, member: str) -> None:
            import agent_registry
            try:
                agents = json.loads((state / 'agents.json').read_text('utf-8'))
            except (OSError, ValueError):
                agents = {}
            agent_registry.seed_settings(agents, agent_registry.catalog())
            if 'model' in data and agent_registry.is_api(member):
                raise ValueError('API agent model is fixed by its registration')
            if 'enabled' in data:
                if not isinstance(data['enabled'], bool):
                    raise ValueError('enabled는 true/false입니다.')
                agents.setdefault(member, {})['enabled'] = data['enabled']
            if 'model' in data and member in collab.PUBLIC_WORKERS:
                import candidates
                model = str(data['model'] or '').strip()
                if model and model not in {x['id'] for x in candidates.kilo_free_models() if not x.get('custom')}:
                    raise ValueError('무료 모델 목록에 있는 모델만 고를 수 있습니다.')
                agents.setdefault(member, {})['model'] = model
            elif 'model' in data:
                model = str(data['model'] or '').strip()
                if model and not collab.model_allowed(member, model):
                    raise ValueError('모델 이름이 올바르지 않거나 미디움 미만 등급입니다(haiku·mini·lite 불가).')
                agents.setdefault(member, {})['model'] = model
            if 'enabled' not in data and 'model' not in data:
                raise ValueError('enabled 또는 model이 필요합니다.')
            tmp = state / 'agents.json.tmp'
            tmp.write_text(json.dumps(agents, ensure_ascii=False), 'utf-8')
            os.replace(tmp, state / 'agents.json')
            info = insights(state)
            return self.send_json({'ok': True, 'enabled': info['enabled'], 'models': info['models']})

        def do_PUT(self):
            self.send(405, b'read-only', 'text/plain; charset=utf-8')

        do_DELETE = do_PATCH = do_PUT

    return Handler


def recorded_url(state: Path) -> str:
    try:
        return json.loads((state / 'dashboard.json').read_text('utf-8')).get('url', '')
    except (OSError, ValueError):
        return ''


def browser_candidates() -> list[str]:
    roots = [os.environ.get(k, '') for k in ('ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA')]
    rel = (r'Google\Chrome\Application\chrome.exe', r'Microsoft\Edge\Application\msedge.exe')
    return [os.path.join(root, r) for r in rel for root in roots if root]


def open_browser(url: str) -> None:
    """Open the dashboard in its own window (Chrome/Edge app window), so closing
    that window closes the dashboard. Falls back to the default browser."""
    for exe in browser_candidates():
        if os.path.isfile(exe):
            subprocess.Popen([exe, f'--app={url}', '--new-window'])
            return
    import webbrowser
    webbrowser.open_new(url)


AGENTS_LOCK = threading.Lock()


def i18n_json() -> str:
    """English UI strings (i18n_en.json), safe to inline in a <script> block."""
    try:
        text = (Path(__file__).resolve().parent / 'i18n_en.json').read_text('utf-8')
        json.loads(text)
    except (OSError, ValueError):
        return 'null'
    return text.replace('</', '<\\/')

CODE_FILES = ('dashboard.py', 'status.py', 'inbox.py', 'collab.py', 'projects.py', 'explorer.py', 'install.py', 'workspace.py', 'apps.py', 'remote.py', 'gateway.py', 'signin.py', 'mcp_server.py')


def code_stamp() -> tuple:
    here = Path(__file__).resolve().parent
    out = []
    for name in CODE_FILES:
        try:
            st = (here / name).stat()
            out.append((name, st.st_mtime_ns, st.st_size))
        except OSError:
            out.append((name, 0, 0))
    return tuple(out)


def hot_reload(server, state: Path, generation: int) -> bool:
    """Swap in new request-handling code without leaving the port or changing the token,
    so the open window keeps working. (A process restart lost the port to Windows
    TIME_WAIT on 2026-11-17 20:28 and the page could not reconnect.)"""
    import importlib
    import importlib.util
    try:
        here = Path(__file__).resolve().parent
        for module in list(sys.modules.values()):   # every helper of this folder, not a fixed list
            path = getattr(module, '__file__', None)
            if path and Path(path).resolve().parent == here and not module.__name__.startswith(('dashboard', '__main__')):
                importlib.reload(module)
        spec = importlib.util.spec_from_file_location(f'dashboard_live_{generation}', Path(__file__).resolve())
        fresh = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fresh)
        fresh.TOKEN = TOKEN                    # open pages keep their write token
        server.RequestHandlerClass = fresh.make_handler(state)
        print(f'Dashboard code reloaded (#{generation}); same port and token.', flush=True)
        return True
    except Exception as exc:   # a broken update must not take the dashboard down
        print('[WARN] dashboard reload failed, keeping old code:', str(exc)[:300], file=sys.stderr, flush=True)
        return False


def watch_code(server, state: Path, interval: float = 5.0) -> None:
    """Runner pulls new code from main; reload it in place."""
    last = code_stamp()
    generation = 0
    while True:
        time.sleep(interval)
        stamp = code_stamp()
        if stamp != last:
            time.sleep(1.0)        # let git finish writing every file
            stamp = code_stamp()
            generation += 1
            hot_reload(server, state, generation)
            last = stamp


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Read-only AI-Mem Runner dashboard')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=0,
                        help='Fixed port. Default: any free port, chosen automatically')
    parser.add_argument('--open', action='store_true', help='Open the dashboard in the browser')
    parser.add_argument('--persistent', action='store_true',
                        help='Keep server running after viewers close or go idle')
    parser.add_argument('--allow-tailnet-origin', default='',
                        help='Exact HTTPS .ts.net Origin allowed to write with the normal token')
    args = parser.parse_args(argv)
    if args.allow_tailnet_origin:
        origin = urlparse(args.allow_tailnet_origin)
        if (origin.scheme != 'https' or not origin.hostname or
                not origin.hostname.endswith('.ts.net') or
                origin.path or origin.query or origin.fragment or origin.username or origin.password or
                origin.port not in (None, 443)):
            parser.error('Tailnet origin must be a bare HTTPS .ts.net address')
    if args.host in ('0.0.0.0', '::'):
        print('[WARN] all interfaces: anyone on this network can read Runner status. '
              'Prefer 127.0.0.1 or a VPN address.', file=sys.stderr)
    state = status_board.state_dir(collab.BASE)
    state.mkdir(parents=True, exist_ok=True)
    # Reuse a running dashboard. Only the address this tool recorded itself is
    # probed, so no request ever goes to another program's port.
    url = recorded_url(state)
    if url and not args.port:
        port = int(url.rsplit(':', 1)[1])
        if already_running(args.host, port):
            print(f'Dashboard already running: {url}')
            if args.open:
                open_browser(url)
            return 0
    tries = 40 if os.environ.get('AI_COMMANDER_RESTART') else 1
    for attempt in range(tries):
        try:
            server = DashboardServer((args.host, args.port), make_handler(state))
            break
        except OSError as exc:
            if attempt + 1 < tries:
                time.sleep(0.25)
                continue
            if tries > 1 and not args.port:   # free-port fallback only for ordinary dashboard mode
                server = DashboardServer((args.host, 0), make_handler(state))
                break
            print(f'[ERROR] Port {args.port} is used by another program ({exc}). '
                  'Run without --port to pick a free port automatically.', file=sys.stderr)
            return 2
    server.tailnet_origin = args.allow_tailnet_origin
    url = f'http://{args.host}:{server.server_address[1]}'
    (state / 'dashboard.json').write_text(json.dumps({'url': url}), 'utf-8')
    print(f'Dashboard: {url}  (state: {state})', flush=True)
    if not args.persistent:
        threading.Thread(target=watch_viewers, args=(server, 0.25, state), daemon=True).start()
    threading.Thread(target=watch_code, args=(server, state), daemon=True).start()
    if args.open:
        open_browser(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == '__main__':
    sys.exit(main())
