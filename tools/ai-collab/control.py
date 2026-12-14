"""Live controls shared by the dashboard and the Runner through small files in the
state folder (`<repo>/.ai-commander/state/`). CEO request 2026-11-17 20:10:
stop a running task, see why it failed, switch the head while it runs.

  cancel.json        {task_id: ts}          stop request (running or queued task)
  retry.json         {task_id: ts}          forget an earlier failure and run again
  head_override.json {task_id: head}        head switch for a task already queued/running
  quota.json         {member: {until, reason}}  AI with an exhausted plan quota, skipped until reset
"""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

import collab

HEADS = ('claude', 'gpt', 'gemini')   # CEO 2026-12-06: Gemini may head too
DEFAULT_QUOTA_MINUTES = 60
MAX_QUOTA_HOURS = 24 * 8


class Cancelled(collab.Blocked):
    """The CEO pressed stop on the dashboard."""


def now() -> datetime:
    return datetime.now().astimezone()


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text('utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


LOCK = threading.RLock()   # parallel worker threads may report quota at the same time


def _write(path: Path, data: dict) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=1)
    tmp = path.with_name(f'{path.stem}.{os.getpid()}.{threading.get_ident()}.tmp')
    for _ in range(20):
        try:
            tmp.write_text(text, 'utf-8')
            os.replace(tmp, path)
            return True
        except OSError:
            time.sleep(0.05)
    try:
        path.write_text(text, 'utf-8')
        return True
    except OSError as exc:
        print('[WARN] control write failed:', exc, file=sys.stderr, flush=True)
        return False


def _check_id(task_id: str) -> str:
    task_id = str(task_id or '')
    if not collab.TASK_ID_RE.fullmatch(task_id):
        raise ValueError('작업 ID 형식이 올바르지 않습니다.')
    return task_id


# ---- stop / retry ------------------------------------------------------------
def request_cancel(state: Path, task_id: str) -> None:
    task_id = _check_id(task_id)
    with LOCK:
        data = _read(state / 'cancel.json')
        if task_id in data:  # repeated stop requests are harmless
            return
        data[task_id] = now().isoformat(timespec='seconds')
        if not _write(state / 'cancel.json', data):
            raise OSError('중지 요청을 저장하지 못했습니다.')


def cancel_requested(state: Path | None, task_id: str) -> bool:
    return bool(state) and task_id in _read(state / 'cancel.json')


def clear_cancel(state: Path | None, task_id: str) -> None:
    if not state:
        return
    data = _read(state / 'cancel.json')
    if data.pop(task_id, None) is not None:
        _write(state / 'cancel.json', data)


def request_retry(state: Path, task_id: str) -> None:
    data = _read(state / 'retry.json')
    data[_check_id(task_id)] = now().isoformat(timespec='seconds')
    _write(state / 'retry.json', data)
    clear_cancel(state, task_id)


def take_retries(state: Path | None) -> list[str]:
    if not state:
        return []
    data = _read(state / 'retry.json')
    if data:
        _write(state / 'retry.json', {})
    return list(data)


# ---- head switch ---------------------------------------------------------------
def _heads() -> tuple:
    try:
        import collab
        return collab.heads()
    except Exception:   # noqa: BLE001
        return HEADS


def set_head(state: Path, task_id: str, head: str) -> None:
    if head not in _heads():
        raise ValueError('헤드는 GPT·Claude·Gemini 중 하나입니다.')
    data = _read(state / 'head_override.json')
    data[_check_id(task_id)] = head
    _write(state / 'head_override.json', data)


def head_override(state: Path | None, task_id: str) -> str | None:
    if not state:
        return None
    head = _read(state / 'head_override.json').get(task_id)
    return head if head in _heads() else None


def clear_head(state: Path | None, task_id: str) -> None:
    if not state:
        return
    data = _read(state / 'head_override.json')
    if data.pop(task_id, None) is not None:
        _write(state / 'head_override.json', data)


# ---- quota ---------------------------------------------------------------------
RESET_RE = re.compile(r'resets?\s+in\s+(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?', re.I)
AGAIN_RE = re.compile(r'try again in\s+(\d+)\s*(minute|min|hour|h)', re.I)


def reset_after(reason: str) -> timedelta:
    m = RESET_RE.search(reason)
    if m and (m.group(1) or m.group(2)):
        delta = timedelta(hours=int(m.group(1) or 0), minutes=int(m.group(2) or 0))
    else:
        m = AGAIN_RE.search(reason)
        if m:
            n = int(m.group(1))
            delta = timedelta(hours=n) if m.group(2).lower().startswith('h') else timedelta(minutes=n)
        else:
            delta = timedelta(minutes=DEFAULT_QUOTA_MINUTES)
    return min(max(delta, timedelta(minutes=5)), timedelta(hours=MAX_QUOTA_HOURS))


def quota_block(state: Path | None, member: str, reason: str) -> None:
    if not state or member not in collab.all_members():
        return
    with LOCK:
        data = _read(state / 'quota.json')
        until = now() + reset_after(reason)
        data[member] = {'until': until.isoformat(timespec='seconds'),
                        'reason': collab.mask_secrets(str(reason))[:240]}
        _write(state / 'quota.json', data)


def quota_blocks(state: Path | None) -> dict:
    """Active blocks only: {member: {until, reason}}."""
    if not state:
        return {}
    out = {}
    for member, info in _read(state / 'quota.json').items():
        try:
            if datetime.fromisoformat(info['until']) > now():
                out[member] = info
        except (KeyError, TypeError, ValueError):
            continue
    return out


def clear_quota(state: Path, member: str) -> None:
    data = _read(state / 'quota.json')
    if data.pop(member, None) is not None:
        _write(state / 'quota.json', data)


# ---- failure explanation ----------------------------------------------------------
HINTS = (
    (('usage-limit', 'usage limit', 'quota', '한도'), '사용 한도 초과',
     '해당 AI의 요금제 한도가 찼음. 복구 시각까지 자동으로 배분에서 빠짐. 다른 AI로 다시 시도 가능.'),
    (('cancel', '중지'), '대표가 중지함', '다시 시도를 누르면 처음부터 다시 실행함.'),
    (('authentication', 'not logged in', 'not signed in', 'login required', 'unauthorized'), '로그인 필요',
     '해당 AI가 로그인돼 있지 않음. 터미널에서 다시 로그인한 뒤 다시 시도(로그인 명령은 설정 > 계정 연결).'),
    (('winerror 5', 'winerror 32', 'status.tmp'), 'PC 파일 잠금',
     '대시보드와 Runner가 같은 파일을 동시에 썼음. 자동으로 다시 실행함.'),
    (('main advanced',), '작업 중 저장소 변경',
     '다른 커밋이 먼저 올라와 안전하게 멈춤. 자동으로 다시 실행함.'),
    (('failed to connect', 'could not resolve', 'connection reset', 'early eof'), '네트워크 끊김',
     'GitHub 접속 실패. 인터넷 연결을 확인하면 자동으로 다시 실행함.'),
    (('timed out', 'timeout'), '시간 초과', 'AI 응답이 너무 오래 걸림. 범위를 줄이거나 다른 헤드로 다시 시도.'),
    (('max-turns', 'max_turns'), '작업 단계 초과', '작업이 너무 커서 AI가 정해진 단계 안에 못 끝냄. 지시를 나눠서 다시 시도.'),
    (('not found', 'not recognized', 'not installed'), 'AI 프로그램 없음', '해당 AI CLI가 설치·로그인돼 있는지 확인 필요.'),
    (('all sub-tasks failed', 'all subtasks failed'), '모든 하위 작업 실패', '작업자 AI가 모두 실패함. 아래 단계별 오류 확인.'),
    (('credential', '비밀값'), '비밀값 의심', '결과에 키·토큰처럼 보이는 내용이 있어 게시를 막았음.'),
    (('scope', 'allowed'), '허용 범위 밖 변경', '승인된 파일 밖을 바꾸려 해서 막았음.'),
)


def explain(reason: str) -> dict:
    text = str(reason or '').lower()
    for marks, title, action in HINTS:
        if any(m in text for m in marks):
            return {'title': title, 'action': action}
    return {'title': '기타 오류', 'action': '아래 원문을 확인하고 필요하면 다시 시도.'}


# ---- stopping child processes -------------------------------------------------------
def kill_children(pid: int | None = None) -> int:
    """Terminate every process started by the Runner (AI CLIs), not the Runner itself."""
    pid = pid or os.getpid()
    killed = 0
    if sys.platform.startswith('win'):
        try:
            out = subprocess.run(
                ['powershell', '-NoProfile', '-Command',
                 f'(Get-CimInstance Win32_Process -Filter "ParentProcessId={pid}").ProcessId'],
                capture_output=True, text=True, timeout=20).stdout.split()
        except (OSError, subprocess.SubprocessError):
            out = []
        for child in out:
            if child.isdigit() and int(child) != pid:
                subprocess.run(['taskkill', '/F', '/T', '/PID', child], capture_output=True, timeout=20)
                killed += 1
    else:
        try:
            out = subprocess.run(['pgrep', '-P', str(pid)], capture_output=True, text=True, timeout=10).stdout.split()
        except (OSError, subprocess.SubprocessError):
            out = []
        for child in out:
            if child.isdigit():
                subprocess.run(['pkill', '-TERM', '-P', child], capture_output=True)
                subprocess.run(['kill', '-TERM', child], capture_output=True)
                killed += 1
    return killed
