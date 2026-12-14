"""Per-AI usage limits for the dashboard (2026-11-30, CEO: "지시할 때, 작업 도중, 마감할 때 용량 체크").

Each AI is read the cheapest honest way; none of these spends model quota:

- gpt:    `codex app-server` → `account/rateLimits/read` (official JSON-RPC, no message sent):
          5-hour and weekly usedPercent + resetsAt.
- claude: the `rate_limit_event` that `claude -p --output-format stream-json` emits with every
          call (unifiedWindows five_hour/seven_day utilization). Not in the official status-line
          schema, so a missing field simply shows as unknown. Updated whenever Claude is called.
- gemini: no script-readable quota (agy /usage is an interactive panel) → the Runner's own
          usage-limit blocks and last successful call.
- kilo:   the shared free limit (200 requests/hour per IP) against our own call counter.

Values are cached in <state>/quota.json (outside Git, not mirrored). A value we could not read
is shown as unknown, never as 0%.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time

import collab

FILE = 'quota.json'
GPT_TIMEOUT = 25
KILO_LIMIT = 200
STATE_KO = {'ok': '여유', 'warn': '주의', 'limited': '한도', 'unknown': '확인 불가'}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec='seconds')


def epoch_iso(value) -> str:
    """Unix seconds (or milliseconds) → local ISO time; '' when absent."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return ''
    if v > 1e12:
        v /= 1000.0
    return datetime.fromtimestamp(v, tz=timezone.utc).astimezone().isoformat(timespec='seconds')


def level(pcts: list[float]) -> str:
    known = [p for p in pcts if p is not None]
    if not known:
        return 'unknown'
    top = max(known)
    return 'limited' if top >= 100 else 'warn' if top >= 80 else 'ok'


def window(name: str, pct, reset='', **extra) -> dict:
    try:
        pct = round(float(pct), 1)
    except (TypeError, ValueError):
        pct = None
    return {'name': name, 'pct': pct, 'reset': reset, **extra}


def entry(windows: list[dict], source: str, note: str = '', state: str | None = None) -> dict:
    return {'windows': windows, 'source': source, 'note': note, 'at': now_iso(),
            'state': state or level([w['pct'] for w in windows])}


# ---- Claude: from the stream-json rate_limit_event --------------------------------------------
def from_claude_event(info: dict) -> dict:
    wins = []
    unified = info.get('unifiedWindows') if isinstance(info, dict) else None
    names = {'five_hour': '5시간', 'seven_day': '주간'}
    if isinstance(unified, dict):
        for key, label in names.items():
            w = unified.get(key)
            if isinstance(w, dict) and w.get('utilization') is not None:
                util = float(w['utilization'])
                wins.append(window(label, util * 100 if util <= 1.5 else util, epoch_iso(w.get('resetsAt'))))
    status = str((info or {}).get('status') or '')
    if not wins:
        util = (info or {}).get('utilization')
        label = names.get(str((info or {}).get('rateLimitType')), '현재 구간')
        if util is not None:
            u = float(util)
            wins.append(window(label, u * 100 if u <= 1.5 else u, epoch_iso(info.get('resetsAt'))))
        elif info.get('resetsAt'):
            wins.append(window(label, None, epoch_iso(info.get('resetsAt'))))
    state = 'limited' if status == 'rejected' else None
    if state is None and status == 'allowed_warning':
        state = 'warn'
    return entry(wins, '호출 결과', '' if wins and wins[0]['pct'] is not None else
                 '사용률은 Claude가 한도에 가까울 때만 알려줌', state=state)


# ---- GPT: codex app-server -------------------------------------------------------------------
def gpt_read(exe: str, timeout: float = GPT_TIMEOUT, popen=subprocess.Popen, *, account=False) -> dict:
    """One app-server session: initialize → account/read or account/rateLimits/read. No prompt."""
    try:
        proc = popen([exe, 'app-server'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                     stderr=subprocess.DEVNULL, text=True, encoding='utf-8', errors='replace',
                     env=collab.node_env({**os.environ, 'GIT_TERMINAL_PROMPT': '0'}))
    except OSError as exc:
        return {} if account else entry([], '공식 조회', f'codex 실행 실패: {exc}'[:120], state='unknown')
    lines: queue.Queue = queue.Queue()
    threading.Thread(target=lambda: [lines.put(x) for x in iter(proc.stdout.readline, '')],
                     daemon=True).start()

    def send(msg):
        proc.stdin.write(json.dumps(msg) + '\n')
        proc.stdin.flush()

    def wait_for(msg_id, deadline):
        while time.monotonic() < deadline:
            try:
                raw = lines.get(timeout=max(0.1, deadline - time.monotonic()))
            except queue.Empty:
                break
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get('id') == msg_id:
                return msg
        return None

    deadline = time.monotonic() + timeout
    try:
        send({'method': 'initialize', 'id': 0,
              'params': {'clientInfo': {'name': 'ai_commander', 'title': 'AI Commander', 'version': '1'}}})
        if not wait_for(0, deadline):
            return {} if account else entry([], '공식 조회', 'codex app-server 응답 없음', state='unknown')
        send({'method': 'initialized', 'params': {}})
        send({'method': 'account/read', 'id': 1, 'params': {'refreshToken': False}} if account
             else {'method': 'account/rateLimits/read', 'id': 1})
        reply = wait_for(1, deadline)
    except (OSError, ValueError) as exc:
        return {} if account else entry([], '공식 조회', f'codex 통신 실패: {exc}'[:120], state='unknown')
    finally:
        for close in (proc.kill, lambda: proc.wait(timeout=5), proc.stdin.close, proc.stdout.close):
            try:
                close()
            except (OSError, ValueError, subprocess.TimeoutExpired):
                pass
    if not reply or 'result' not in reply:
        err = (reply or {}).get('error') or {}
        return {} if account else entry([], '공식 조회', ('codex: ' + str(err.get('message') or '응답 없음'))[:120], state='unknown')
    if account:
        value = reply['result'].get('account') if isinstance(reply['result'], dict) else None
        if not isinstance(value, dict):
            return {}
        return {k: value.get(k) for k in ('type', 'email', 'planType')}
    return from_gpt_result(reply['result'])


def from_gpt_result(result: dict) -> dict:
    limits = (result or {}).get('rateLimits') or {}
    wins = []
    for key in ('primary', 'secondary'):
        w = limits.get(key)
        if isinstance(w, dict) and w.get('usedPercent') is not None:
            mins = w.get('windowDurationMins')
            name = ('5시간' if mins == 300 else '주간' if mins == 10080 else
                    f'{round(mins / 60)}시간' if isinstance(mins, (int, float)) and mins < 1440 else
                    f'{round(mins / 1440)}일' if isinstance(mins, (int, float)) else key)
            wins.append(window(name, w['usedPercent'], epoch_iso(w.get('resetsAt'))))
    plan = limits.get('planType') or result.get('planType') or ''
    return entry(wins, '공식 조회', f'요금제 {plan}' if plan else '',
                 state=None if wins else 'unknown')


# ---- Kilo / Gemini: own records ----------------------------------------------------------------
def kilo_entry(calls: int | None = None) -> dict:
    if calls is None:
        try:
            import candidates
            calls = candidates.recent_calls(exclude=('custom/', 'gemapi/'))
        except Exception:   # noqa: BLE001
            calls = None
    if calls is None:
        return entry([], '자체 집계', '호출 기록을 읽지 못함', state='unknown')
    return entry([window('최근 1시간', calls * 100.0 / KILO_LIMIT, '', used=calls, limit=KILO_LIMIT)],
                 '자체 집계', f'무료 모델 5종 공통 · IP당 시간당 {KILO_LIMIT}회')


def gemini_entry(blocks: dict, usage_rows: list[dict]) -> dict:
    block = (blocks or {}).get('gemini')
    if block:
        return entry([window('구독 한도', None, block.get('until', ''))], '오류 기록',
                     '한도 초과로 쉬는 중 · 공개 작업은 Gemini API 무료 등급 사용 가능', state='limited')
    ok = [r for r in usage_rows if r.get('member') == 'gemini' and r.get('status') == 'done']
    note = f'마지막 성공 {ok[-1].get("ts", "")}' if ok else '최근 성공 기록 없음'
    return entry([], '오류 기록', note + ' · 남은 양은 agy /usage에서만 확인 가능',
                 state='ok' if ok else 'unknown')


# ---- cache ----------------------------------------------------------------------------------
_LOCK = threading.RLock()


def passed(reset: str, now: datetime | None = None) -> bool:
    """True when a window's reset time is already over (its percentage no longer applies)."""
    try:
        t = datetime.fromisoformat(str(reset))
    except ValueError:
        return False
    if t.tzinfo is None:
        t = t.astimezone()
    return t <= (now or datetime.now().astimezone())


def expire(data: dict, now: datetime | None = None) -> dict:
    """Drop percentages whose window has already reset (대표 2026-12-09: Claude showed an old 52%)."""
    for m, e in data.items():
        if not isinstance(e, dict):
            continue
        wins = e.get('windows') or []
        stale = [w for w in wins if w.get('pct') is not None and w.get('reset') and passed(w['reset'], now)]
        if not stale:
            continue
        for w in stale:
            w['pct'] = None
        e['state'] = level([w.get('pct') for w in wins])
        if m == 'claude' and e['state'] == 'unknown':
            e['state'] = 'ok'   # the window reset since Claude last warned: nowhere near its limit
        e['note'] = '이전 값은 초기화 시각이 지나 지움 · 다음 호출 때 다시 확인'
    return data


def load(state: Path) -> dict:
    try:
        return expire(json.loads((state / FILE).read_text('utf-8')))
    except (OSError, ValueError):
        return {}


def record(state: Path, member: str, value: dict) -> dict:
    with _LOCK:
        data = load(state)
        prev = data.get(member) or {}
        # Claude says nothing about utilization far from its limit: keep the last real percentage,
        # but only for the same window (same reset time). A new window means the old % is gone.
        if member == 'claude' and value['windows'] and all(w['pct'] is None for w in value['windows']):
            old = {w['name']: w for w in prev.get('windows') or []}
            keep = lambda w: (old.get(w['name']) if old.get(w['name']) and old[w['name']].get('pct') is not None
                              and (not w.get('reset') or old[w['name']].get('reset') == w['reset']) else None)
            value['windows'] = [keep(w) or w for w in value['windows']]
            if value['state'] == 'unknown' and value.get('source') == '호출 결과':
                value['state'] = level([w['pct'] for w in value['windows']])
                if value['state'] == 'unknown':
                    value['state'] = 'ok'   # Claude only reports usage near its limit
        data[member] = value
        data['updated'] = now_iso()
        try:
            state.mkdir(parents=True, exist_ok=True)
            tmp = state / (FILE + f'.{os.getpid()}.{threading.get_ident()}.tmp')
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), 'utf-8')
            os.replace(tmp, state / FILE)
        except OSError:
            pass
        return data


def compact(data: dict) -> dict:
    """Small per-AI summary for a task's start/end snapshot."""
    out = {}
    for m in ('claude', 'gpt', 'gemini', 'kilo'):
        e = data.get(m) or {}
        out[m] = {'at': e.get('at', ''), 'state': e.get('state', 'unknown'),
                  'windows': [{'name': w['name'], 'pct': w['pct']} for w in e.get('windows') or []]}
    return out


def update_member(state: Path, member: str, blocks: dict | None = None,
                  usage_rows: list[dict] | None = None) -> dict:
    """After one AI call: re-read only that AI (free)."""
    if member == 'gpt':
        try:
            import pipeline
            exe = pipeline.resolve_codex()
        except Exception:   # noqa: BLE001
            exe = ''
        return record(state, 'gpt', gpt_read(exe) if exe else
                      entry([], '공식 조회', 'codex 설치 안 됨', state='unknown'))
    if member == 'kilo':
        return record(state, 'kilo', kilo_entry())
    if member == 'gemini':
        return record(state, 'gemini', gemini_entry(blocks or {}, usage_rows or []))
    return load(state)


def refresh(state: Path, blocks: dict | None = None, usage_rows: list[dict] | None = None,
            gpt_exe: str | None = None, include_gpt: bool = True) -> dict:
    """Re-read everything that is free to read now (Claude keeps its last call's value)."""
    if include_gpt:
        if gpt_exe is None:
            try:
                import pipeline
                gpt_exe = pipeline.resolve_codex()
            except Exception:   # noqa: BLE001
                gpt_exe = ''
        if gpt_exe:
            record(state, 'gpt', gpt_read(gpt_exe))
        else:
            record(state, 'gpt', entry([], '공식 조회', 'codex 설치 안 됨', state='unknown'))
    record(state, 'kilo', kilo_entry())
    return record(state, 'gemini', gemini_entry(blocks or {}, usage_rows or []))
