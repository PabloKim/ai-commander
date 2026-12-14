#!/usr/bin/env python3
"""Runner status board: one local status.json plus an append-only history.

Written outside the checkout so it never enters a main commit. Optionally
mirrored to the GitHub branch `runner-status` (plain, non-force commits made
with Git plumbing, so the user's working tree and main are never touched),
which lets web-based AIs (ChatGPT Work, Claude on claude.ai) read the same
state and history. Only short, masked summaries are stored: never report
bodies, keys or tokens.
"""
from __future__ import annotations

import csv
from datetime import datetime, timezone
import io
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time

import collab

SCHEMA = 1
STOP_FILE = 'stop.request'   # written by the dashboard when its window closes
STATUS_BRANCH = 'runner-status'
AGENTS = ('claude', 'gpt', 'gemini', 'kilo')   # EXAONE removed; kilo = free public-only worker
RECENT_LIMIT = 30
HISTORY_LOCAL_LIMIT = 5000      # lines kept on disk
HISTORY_REMOTE_LIMIT = 1000     # lines mirrored to GitHub
PUBLISH_MIN_SECONDS = 30
TEXT_LIMIT = 300
GOAL_LIMIT = 1000
OUTPUT_LIMIT = 2500   # per-AI excerpt shown on the dashboard (full text is in the report)
LIVE_KEEP = 14            # progress lines kept per running step (②, 2026-11-30)
LIVE_LINE_LIMIT = 220
LIVE_LOG_MAX = 400_000    # bytes per step log under <state>/live/
LIVE_WRITE_SECONDS = 1.0  # at most one status.json write per second for live lines
MIRROR_HISTORY_LIMIT = 1000
STATE_KO = {'idle': '대기', 'running': '작업 중', 'working': '작업 중', 'quota_wait': '한도 대기',
            'backoff': '재시도 대기', 'stopped': '정지', 'starting': '시작 중', 'offline': 'Runner 미연결',
            'pending': '대기', 'active': '진행 중', 'done': '완료', 'failed': '실패',
            'published': '게시 완료'}
STEP_KO = {'approved': '대표 승인', 'plan': '헤드 배분', 'integrate': '헤드 취합·평가', 'publish': '보고서 게시', 'claude': 'Claude', 'gemini': 'Gemini',
           'gpt': 'GPT 헤드', 'exaone': 'EXAONE 검토'}


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds')


def clean_block(text: object, limit: int) -> str:
    """Masked excerpt that keeps line breaks (for instructions and AI outputs)."""
    value = collab.mask_secrets(str(text or '').replace('\r\n', '\n')).strip()
    value = re.sub(r'\n{3,}', '\n\n', value)
    return value if len(value) <= limit else value[:limit - 1] + '…'


def clean(text: object, limit: int = TEXT_LIMIT) -> str:
    value = collab.mask_secrets(' '.join(str(text or '').split()))
    return value if len(value) <= limit else value[:limit - 1] + '…'


def legacy_state_dir(root: Path) -> Path:
    """Pre-2026-11-17 location outside the repo; only read to move leftovers in."""
    identity = hashlib.sha256(str(root.resolve()).lower().encode('utf-8')).hexdigest()[:12]
    return Path.home() / '.ai-mem-runner' / identity


def state_dir(root: Path) -> Path:
    """Same folder for Runner and dashboard: <repo>/.ai-commander/state (gitignored).
    Files from the old location (~/.ai-mem-runner/<id>) are moved in once."""
    override = os.environ.get('AI_MEM_RUNNER_STATE')
    if override:
        return Path(override)
    target = root / collab.WORK_DIR / 'state'
    if not target.exists():
        old = legacy_state_dir(root)
        if old.is_dir():
            import shutil
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(old, target)
    return target


class NullBoard:
    """No-op board used by tests and `once` mode unless a real board is set."""
    def event(self, *args, **kwargs): pass
    def start_task(self, *args, **kwargs): pass
    def step(self, *args, **kwargs): pass
    def end_task(self, *args, **kwargs): pass
    def set_output(self, *args, **kwargs): pass
    def live(self, *args, **kwargs): pass
    def mark(self, *args, **kwargs): pass
    def add_steps(self, *args, **kwargs): pass
    def set_meta(self, *args, **kwargs): pass
    def record(self, *args, **kwargs): pass
    def usage_summary(self, *args, **kwargs): return '기록 없음'
    def score_summary(self, *args, **kwargs): return {}
    def estimate(self, *args, **kwargs): return None
    def runner_state(self, *args, **kwargs): pass
    def flush(self, *args, **kwargs): pass


class StatusBoard(NullBoard):
    def __init__(self, root: Path, mode: str = 'normal', interval: int = 120,
                 publish: bool = True, directory: Path | None = None,
                 mirror_dir: Path | None = None, available: dict | None = None):
        self.root = root
        self.mirror_dir = None
        if mirror_dir:
            mirror = Path(mirror_dir).resolve()
            if mirror == root.resolve() or root.resolve() in mirror.parents:
                raise collab.Blocked('Mirror folder must be outside the Git checkout')
            mirror.mkdir(parents=True, exist_ok=True)
            self.mirror_dir = mirror
        self.dir = directory or state_dir(root)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.status_file = self.dir / 'status.json'
        self.history_file = self.dir / 'history.jsonl'
        self.lock = threading.RLock()   # sub-tasks report from parallel threads
        self.publish_enabled = publish
        self.last_publish = 0.0
        self.dirty = False
        self.status = {
            'schema': SCHEMA,
            'updated': now_iso(),
            'runner': {'state': 'starting', 'host': clean(socket.gethostname(), 64),
                       'mode': mode, 'interval': interval, 'main': '',
                       'next_check': '', 'detail': '', 'started': now_iso()},
            'agents': {a: {'state': 'idle', 'since': now_iso(), 'task': ''} for a in collab.all_members()},
            'task': None,
            'counts': {'pending': 0, 'published': 0, 'failed': 0},
            'failed': [],
            'recent': [],
        }
        available = available or {}
        for a in ('gpt',):  # idle when its CLI is present, else offline
            self.status['agents'][a]['state'] = 'idle' if available.get(a) else 'offline'
        self._load_recent()
        try:  # keep the last task and failures visible across Runner restarts
            previous = json.loads(self.status_file.read_text('utf-8'))
            for key in ('last_task', 'failed'):
                if previous.get(key):
                    self.status[key] = previous[key]
        except (OSError, ValueError, AttributeError):
            pass

    # ---- writing -----------------------------------------------------
    def _load_recent(self) -> None:
        try:
            lines = self.history_file.read_text('utf-8').splitlines()[-RECENT_LIMIT:]
            self.status['recent'] = [json.loads(x) for x in lines if x.strip()][::-1]
        except (OSError, ValueError):
            pass

    def _write(self) -> None:
        self.status['updated'] = now_iso()
        self.dirty = True   # GitHub mirror uses the in-memory status even if the file write fails
        text = json.dumps(self.status, ensure_ascii=False, indent=1)
        tmp = self.status_file.with_suffix('.tmp')
        # Windows refuses the rename while the dashboard is reading status.json (WinError 5/32).
        # Retry briefly; a status display problem must never fail an AI task (AF35, 2026-11-17).
        for attempt in range(20):
            try:
                tmp.write_text(text, 'utf-8')
                os.replace(tmp, self.status_file)
                break
            except OSError as exc:
                if attempt == 19:
                    print('[WARN] status write failed after retries:', clean(exc), file=sys.stderr, flush=True)
                    return
                time.sleep(0.05)
        if self.mirror_dir:
            try:
                write_mirror(self.mirror_dir, self.status, self.history_file)
            except OSError as exc:
                print('[WARN] Drive mirror write failed:', clean(exc), file=sys.stderr, flush=True)

    def event(self, kind: str, detail: str = '', task: str = '', agent: str = '',
              level: str = 'info', urgent: bool = False) -> None:
        with self.lock:
            record = {'ts': now_iso(), 'event': kind, 'level': level,
                      'task': clean(task, 64), 'agent': agent, 'detail': clean(detail)}
            try:
                with self.history_file.open('a', encoding='utf-8') as out:
                    out.write(json.dumps(record, ensure_ascii=False) + '\n')
                self._trim_history()
            except OSError as exc:
                print('[WARN] status history write failed:', exc, file=sys.stderr)
            self.status['recent'] = ([record] + self.status['recent'])[:RECENT_LIMIT]
            try:
                self._write()
            except OSError as exc:
                print('[WARN] status write failed:', exc, file=sys.stderr)
            if urgent:
                self.flush(force=True)
            else:
                self.flush()

    def _trim_history(self) -> None:
        if self.history_file.stat().st_size < 2_000_000:
            return
        lines = self.history_file.read_text('utf-8').splitlines()[-HISTORY_LOCAL_LIMIT:]
        self.history_file.write_text('\n'.join(lines) + '\n', 'utf-8')

    def runner_state(self, state: str, detail: str = '', main: str = '',
                     next_check: float | None = None, pending: int | None = None) -> None:
        with self.lock:
            r = self.status['runner']
            r['state'] = state
            r['detail'] = clean(detail)
            if main:
                r['main'] = main[:12]
            r['next_check'] = (datetime.fromtimestamp(next_check, timezone.utc).astimezone()
                               .isoformat(timespec='seconds') if next_check else '')
            if pending is not None:
                self.status['counts']['pending'] = pending
            self._write()

    def _agent(self, name: str, state: str, task: str = '') -> None:
        if name in self.status['agents'] or name in collab.all_members():
            self.status['agents'][name] = {'state': state, 'since': now_iso(), 'task': task}

    quota_snapshot = None   # runner sets: () -> {member: usage summary}; read at task start/end

    def _snapshot(self):
        try:
            return self.quota_snapshot() if self.quota_snapshot else None
        except Exception as exc:   # noqa: BLE001 - usage display must never fail a task
            print('[WARN] usage snapshot failed:', clean(exc), file=sys.stderr, flush=True)
            return None

    def start_task(self, task: dict, steps: list[str]) -> None:
        snap = self._snapshot()   # outside the lock: reading GPT limits takes a few seconds
        with self.lock:
            self.status['task'] = {
                'id': clean(task['id'], 64), 'goal': clean_block(task.get('goal', ''), GOAL_LIMIT),
                'agent': task.get('agent', ''), 'started': now_iso(),
                'steps': [{'name': s, 'state': 'pending'} for s in steps],
            }
            if snap:
                self.status['task']['quota_start'] = snap
            if self.status['task']['steps']:
                self.status['task']['steps'][0]['state'] = 'done'  # approval already given
            self.status['runner']['state'] = 'running'
            self.event('task_start', 'steps: ' + ' → '.join(steps), task=task['id'], urgent=True)

    def step(self, name: str, agent: str = '', detail: str = '') -> None:
        with self.lock:
            t = self.status['task']
            if t:
                for s in t['steps']:
                    if s['state'] == 'active':
                        s['state'] = 'done'
                        if s['name'] in self.status['agents']:
                            self._agent(s['name'], 'idle')
                for s in t['steps']:
                    if s['name'] == name and s['state'] == 'pending':
                        s['state'] = 'active'
                        break
            if agent:
                self._agent(agent, 'working', t['id'] if t else '')
            self.event('step', detail or name, task=t['id'] if t else '', agent=agent)

    def add_steps(self, names: list[str], before: str = 'integrate', meta: list[dict] | None = None) -> None:
        with self.lock:
            t = self.status['task']
            if not t:
                return
            at = next((i for i, s in enumerate(t['steps']) if s['name'] == before), len(t['steps']))
            t['steps'][at:at] = [dict({'name': n, 'state': 'pending'}, **((meta or [{}] * len(names))[i]))
                                 for i, n in enumerate(names)]
            self._write()

    def set_meta(self, **fields) -> None:
        """Structured task data for the dashboard (roles, plan, integration, scores...).
        Strings are masked; last_task copies it when the task ends."""
        with self.lock:
            t = self.status['task']
            if not t:
                return
            t.update(json.loads(collab.mask_secrets(json.dumps(fields, ensure_ascii=False))))
            self._write()

    def record(self, kind: str, entry: dict) -> None:
        with self.lock:
            """Append to usage.jsonl or scores.jsonl (kept outside the checkout)."""
            try:
                with (self.dir / f'{kind}.jsonl').open('a', encoding='utf-8') as out:
                    out.write(json.dumps(entry, ensure_ascii=False) + '\n')
            except OSError as exc:
                print(f'[WARN] {kind} record failed:', exc, file=sys.stderr)

    def score_summary(self) -> dict:
        """Average head scores per worker from scores.jsonl (recent 500)."""
        out: dict[str, dict] = {}
        try:
            rows = [json.loads(x) for x in (self.dir / 'scores.jsonl').read_text('utf-8').splitlines()[-500:]]
        except (OSError, ValueError):
            rows = []
        for e in rows:
            m = e.get('worker')
            if not m or e.get('judge') == m:
                continue
            s = out.setdefault(m, {'n': 0, 'accuracy': 0.0, 'completeness': 0.0, 'efficiency': 0.0})
            s['n'] += 1
            for k in ('accuracy', 'completeness', 'efficiency'):
                s[k] += float(e.get(k) or 0)
        for s in out.values():
            for k in ('accuracy', 'completeness', 'efficiency'):
                s[k] = round(s[k] / s['n'], 2)
        return out

    def save_snapshot(self, task: dict) -> None:
        """tasks/<id>.json: the finished task as the dashboard saw it (③ shows AI work per task)."""
        folder = self.dir / 'tasks'
        try:
            folder.mkdir(exist_ok=True)
            (folder / f'{task["id"]}.json').write_text(json.dumps(task, ensure_ascii=False), 'utf-8')
            old = sorted(folder.glob('*.json'), key=lambda p: p.stat().st_mtime)[:-500]
            for p in old:
                p.unlink()
        except (OSError, KeyError) as exc:
            print('[WARN] task snapshot failed:', exc, file=sys.stderr)

    def estimate(self, difficulty: str | None = None) -> int | None:
        """Expected task seconds: median of the last 10 published tasks (same difficulty when known)."""
        try:
            rows = [json.loads(x) for x in (self.dir / 'durations.jsonl').read_text('utf-8').splitlines()[-200:]]
        except (OSError, ValueError):
            rows = []
        if len(rows) < 2:
            rows = rows + self._durations_from_usage()
        same = [r['seconds'] for r in rows if difficulty and r.get('difficulty') == difficulty]
        pick = (same if len(same) >= 2 else [r['seconds'] for r in rows])[-10:]
        if not pick:
            return None
        pick = sorted(pick)
        return int(pick[len(pick) // 2])

    def _durations_from_usage(self) -> list[dict]:
        """Before durations.jsonl has data: rough task lengths from usage.jsonl step records."""
        spans: dict[str, list[float]] = {}
        try:
            lines = (self.dir / 'usage.jsonl').read_text('utf-8').splitlines()[-3000:]
        except OSError:
            return []
        for line in lines:
            try:
                e = json.loads(line)
                end = datetime.fromisoformat(e['ts']).timestamp()
            except (ValueError, KeyError, TypeError):
                continue
            begin = end - float(e.get('seconds') or 0)
            span = spans.setdefault(e.get('task', ''), [begin, end])
            span[0], span[1] = min(span[0], begin), max(span[1], end)
        return [{'seconds': round(b - a)} for k, (a, b) in spans.items() if k and 30 <= b - a <= 4 * 3600][-10:]

    def usage_summary(self) -> str:
        """Today's calls per AI for the head's allocation (short text)."""
        today = datetime.now().astimezone().date().isoformat()
        stats: dict[str, dict] = {}
        try:
            for line in (self.dir / 'usage.jsonl').read_text('utf-8').splitlines()[-2000:]:
                e = json.loads(line)
                if not str(e.get('ts', '')).startswith(today):
                    continue
                s = stats.setdefault(e['member'], {'calls': 0, 'seconds': 0.0, 'quota': 0})
                s['calls'] += 1
                s['seconds'] += float(e.get('seconds', 0))
                s['quota'] += 1 if e.get('status') == 'quota' else 0
        except (OSError, ValueError, KeyError):
            pass
        if not stats:
            return '오늘 호출 없음'
        return ', '.join(f'{m} {s["calls"]}회 {int(s["seconds"])}초' + (f' 한도오류 {s["quota"]}회' if s['quota'] else '')
                         for m, s in sorted(stats.items()))

    def mark(self, name: str, state: str, agent_state: str = '', extra: dict | None = None) -> None:
        with self.lock:
            """Set one step's state directly (for steps that run in parallel, e.g. EXAONE)."""
            t = self.status['task']
            if t:
                for s in t['steps']:
                    if s['name'] == name:
                        s['state'] = state
                        s['started' if state in ('running', 'active') else 'ended'] = now_iso()
                        s.update(extra or {})
            if agent_state:
                step = next((s for s in (t or {}).get('steps', []) if s['name'] == name), {})
                member = step.get('assignee') or name
                if agent_state == 'idle' and any(s.get('assignee') == member and s.get('state') in ('running', 'active') for s in (t or {}).get('steps', [])):
                    agent_state = 'working'
                self._agent(member, agent_state, t['id'] if t else '')
            self._write()

    def live(self, name: str, line: str) -> None:
        """One progress line from an AI CLI that is still running (collab.LIVE_HOOK).
        The dashboard keeps the last LIVE_KEEP lines per step; the full stream goes to
        <state>/live/<task>/<step>.log. Writes are throttled so a chatty CLI cannot hammer
        status.json (Windows rename races, AF35)."""
        with self.lock:
            t = self.status['task']
            if not t:
                return
            line = clean(line, LIVE_LINE_LIMIT)
            stamp = now_iso()
            for s in t['steps']:
                if s['name'] == name:
                    s['live'] = (s.get('live') or [])[-(LIVE_KEEP - 1):] + [{'ts': stamp, 't': line}]
                    s['live_at'] = stamp
                    break
            else:
                return
            try:
                folder = self.dir / 'live' / re.sub(r'[^A-Za-z0-9_-]', '_', t['id'])
                folder.mkdir(parents=True, exist_ok=True)
                log = folder / (re.sub(r'[^\w-]', '_', name) + '.log')
                if not log.exists() or log.stat().st_size < LIVE_LOG_MAX:
                    with log.open('a', encoding='utf-8') as out:
                        out.write(f'{stamp} {line}\n')
            except OSError:
                pass
            if time.monotonic() - getattr(self, '_live_written', 0.0) >= LIVE_WRITE_SECONDS:
                self._live_written = time.monotonic()
                self._write()

    def set_output(self, name: str, text: str, label: str = '') -> None:
        with self.lock:
            """Attach a masked excerpt of what an AI produced to its step."""
            t = self.status['task']
            if not t:
                return
            for s in t['steps']:
                if s['name'] == name:
                    s['output'] = clean_block(text, OUTPUT_LIMIT)
                    if label:
                        s['label'] = clean(label, 40)
                    break
            try:
                self._write()
            except OSError:
                pass

    def end_task(self, outcome: str, detail: str = '') -> None:
        snap = self._snapshot() if self.status.get('task') else None
        with self.lock:
            t = self.status['task']
            if t and snap:
                t['quota_end'] = snap
            task_id = t['id'] if t else ''
            if t:
                for s in t['steps']:
                    if s['state'] == 'active':
                        s['state'] = 'done' if outcome == 'published' else outcome
            for name, info in self.status['agents'].items():
                if info['state'] in ('working',):
                    self._agent(name, 'quota_wait' if outcome == 'quota_wait' else 'idle')
            counts = self.status['counts']
            if outcome == 'published':
                counts['published'] += 1
            elif outcome == 'failed':
                counts['failed'] += 1
                self.status['failed'] = ([{'task': task_id, 'ts': now_iso(), 'reason': clean(detail)}]
                                         + self.status['failed'])[:20]
            if t and outcome == 'published' and t.get('started'):
                try:
                    took = (datetime.now().astimezone() - datetime.fromisoformat(t['started'])).total_seconds()
                    self.record('durations', {'ts': now_iso(), 'task': task_id, 'seconds': round(took),
                                              'difficulty': (t.get('plan') or {}).get('difficulty'),
                                              'subtasks': len((t.get('plan') or {}).get('subtasks') or [])})
                except (TypeError, ValueError):
                    pass
            self.status['last_task'] = dict(t or {}, outcome=outcome, ended=now_iso(),
                                            reason=clean(detail) if outcome != 'published' else '')
            if t:
                self.save_snapshot(self.status['last_task'])
            self.status['task'] = None
            level = {'published': 'info', 'quota_wait': 'warn'}.get(outcome, 'error')
            self.event('task_' + outcome, detail, task=task_id, level=level, urgent=True)

        # ---- GitHub mirror ----------------------------------------------
    def flush(self, force: bool = False) -> None:
        with self.lock:
            if not (self.publish_enabled and self.dirty):
                return
            if not force and time.monotonic() - self.last_publish < PUBLISH_MIN_SECONDS:
                return
            try:
                sha = publish_status(self.root, self.status_file, self.history_file, self.status)
                self.dirty = False
                if not self.last_publish:
                    print(f'runner-status published {sha[:12]}', flush=True)
                self.last_publish = time.monotonic()
            except Exception as exc:   # never let the mirror stop the Runner; always say why
                print('[WARN] runner-status publish skipped:', clean(exc), file=sys.stderr, flush=True)
                self.last_publish = time.monotonic()  # do not hammer GitHub on failure


def status_text(st: dict) -> str:
    """Plain-text summary for readers that cannot parse JSON (e.g. Gemini via Drive)."""
    r = st.get('runner', {})
    ko = lambda v: STATE_KO.get(v, v or '-')
    lines = ['AI-Mem Runner 상태 (자동 생성 파일, 직접 수정 금지)',
             f'갱신: {st.get("updated", "-")}', '',
             f'Runner: {ko(r.get("state"))} | 호스트 {r.get("host", "-")} | 모드 {r.get("mode", "-")} | '
             f'main {r.get("main") or "-"} | 다음 확인 {r.get("next_check") or "-"}']
    if r.get('detail'):
        lines.append(f'설명: {r["detail"]}')
    c = st.get('counts', {})
    lines += [f'승인 대기 {c.get("pending", 0)}건 · 게시 완료 {c.get("published", 0)}건 · '
              f'실패 {c.get("failed", 0)}건 (이번 실행 기준)', '', '[AI 상태]']
    for name, info in st.get('agents', {}).items():
        extra = f' ({info["task"]})' if info.get('task') else ''
        lines.append(f'- {name}: {ko(info.get("state"))}{extra}')
    lines += ['', '[진행 중 작업]']
    t = st.get('task')
    def task_lines(t):
        out = [f'{t["id"]}', f'지시: {t.get("goal", "")}',
               '단계: ' + ' → '.join(f'{STEP_KO.get(s["name"], s["name"])}({ko(s["state"])})'
                                   for s in t.get('steps', []))]
        for s in t.get('steps', []):
            if s.get('output'):
                out += [f'--- {STEP_KO.get(s["name"], s["name"])} 작업 내용 ---', s['output']]
        return out
    lines += task_lines(t) if t else ['없음']
    lt = st.get('last_task')
    if lt and lt.get('id'):
        lines += ['', f'[직전 작업] {lt.get("id", "")} · {ko(lt.get("outcome"))} · {lt.get("ended", "")}']
        lines += task_lines(lt)[1:]
    lines += ['', '[최근 실패]']
    lines += [f'- {f["ts"]} {f["task"]}: {f["reason"]}' for f in st.get('failed', [])] or ['없음']
    lines += ['', '[최근 이벤트 15건, 최신순]']
    lines += [f'- {e["ts"]} {e["event"]} {e.get("task", "")} {e.get("agent", "")} {e.get("detail", "")}'.rstrip()
              for e in st.get('recent', [])[:15]] or ['없음']
    lines += ['', '전체 히스토리: 같은 폴더의 history.csv, GitHub runner-status 브랜치의 history.jsonl']
    return '\n'.join(lines) + '\n'


def write_mirror(folder: Path, st: dict, history_file: Path) -> None:
    """Write status.txt + history.csv into a synced folder (Google Drive for desktop)."""
    try:
        lines = history_file.read_text('utf-8').splitlines()[-MIRROR_HISTORY_LIMIT:]
    except OSError:
        lines = []
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(['시각', '이벤트', '수준', '작업', 'AI', '내용'])
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        writer.writerow([e.get('ts', ''), e.get('event', ''), e.get('level', ''),
                         e.get('task', ''), e.get('agent', ''), e.get('detail', '')])
    for name, text, enc in (('status.txt', status_text(st), 'utf-8'),
                            ('history.csv', buf.getvalue(), 'utf-8-sig')):
        if collab.SECRET_RE.search(text):
            raise OSError('mirror text may contain credentials; not written')
        tmp = folder / (name + '.tmp')
        tmp.write_text(text, encoding=enc, newline='')
        os.replace(tmp, folder / name)


def _git_input(root: Path, args: list[str], data: str) -> str:
    # Bytes, not text mode: on Windows text-mode stdin turns "\n" into "\r\n",
    # which corrupted mktree entry names (e.g. "status.json\r").
    try:
        cp = subprocess.run(['git', '-C', str(root), *args], input=data.encode('utf-8'),
                            capture_output=True, timeout=collab.GIT_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        raise collab.Blocked('Git timed out: git ' + ' '.join(args[:2])) from exc
    if cp.returncode:
        raise collab.Blocked('Git failed: git ' + ' '.join(args[:2]) + ' '
                             + collab.mask_secrets(cp.stderr.decode('utf-8', 'replace').strip())[:300])
    return cp.stdout.decode('utf-8', 'replace').strip()


def _deep_mask(value):
    if isinstance(value, str):
        return collab.mask_secrets(value)
    if isinstance(value, list):
        return [_deep_mask(v) for v in value]
    if isinstance(value, dict):
        return {k: _deep_mask(v) for k, v in value.items()}
    return value


def _has_secret(value) -> bool:
    if isinstance(value, str):
        return bool(collab.SECRET_RE.search(value))
    if isinstance(value, list):
        return any(_has_secret(v) for v in value)
    if isinstance(value, dict):
        return any(_has_secret(v) for v in value.values())
    return False


def _mask_jsonl(lines: list[str]) -> list[str]:
    """Mask credential-looking text inside every JSON line (AI outputs may quote code
    such as TOKEN=\"...\"); a line that is not JSON is dropped rather than published."""
    out = []
    for line in lines:
        try:
            out.append(json.dumps(_deep_mask(json.loads(line)), ensure_ascii=False))
        except ValueError:
            continue
    return out


def without_live(st: dict) -> dict:
    """Live progress lines are a local display aid: keep them out of the GitHub mirror."""
    out = json.loads(json.dumps(st, ensure_ascii=False, default=str))
    for key in ('task', 'last_task'):
        for s in ((out.get(key) or {}).get('steps') or []):
            if isinstance(s, dict):
                s.pop('live', None)
    return out


def publish_status(root: Path, status_file: Path, history_file: Path, status: dict | None = None) -> str:
    """Commit status.json + recent history onto runner-status without touching
    the working tree, index or main. Never force-pushes; one retry on a race."""
    try:
        current = status if status is not None else json.loads(status_file.read_text('utf-8'))
    except ValueError as exc:
        raise collab.Blocked(f'status.json unreadable: {exc}') from exc
    masked = _deep_mask(without_live(current))
    status_text = json.dumps(masked, ensure_ascii=False, indent=1)
    try:
        lines = _mask_jsonl(history_file.read_text('utf-8').splitlines()[-HISTORY_REMOTE_LIMIT:])
    except OSError:
        lines = []
    history_text = '\n'.join(lines) + ('\n' if lines else '')
    extra = {}
    for name in ('scores.jsonl', 'usage.jsonl', 'conversation.jsonl'):   # shared so every AI can continue
        try:
            rows = _mask_jsonl((status_file.parent / name).read_text('utf-8').splitlines()[-HISTORY_REMOTE_LIMIT:])
            extra[name] = '\n'.join(rows) + ('\n' if rows else '')
        except OSError:
            pass
    readme = ('# runner-status\n\nAI-Mem Runner(AI커맨더)가 자동 기록하는 공유 브랜치입니다. '
              'main과 병합하지 않습니다.\n\n- `status.json`: 현재 상태, 진행 중·직전 작업의 지시와 '
              '단계별 결과(헤드 배분 계획, 하위 작업 결과, 헤드 취합·평가)\n'
              '- `history.jsonl`: 이벤트(한 줄 한 건)\n'
              '- `scores.jsonl`: 헤드가 매긴 작업자 점수(정확성·완성도·효율)\n'
              '- `usage.jsonl`: AI 호출 기록(역할, 결과, 소요 시간)\n'
              '- `conversation.jsonl`: 대시보드 ① 작업 지시 원문·접수·답변(다른 AI가 이력을 이어받는 용도)\n'
              f'\n각 파일 최근 {HISTORY_REMOTE_LIMIT}건. 전체 원문은 main의 tools/ai-collab/reports/. '
              '자동 생성 파일이므로 직접 수정하지 마세요.\n')
    # Check the decoded strings, not the JSON text: escaping (\" → 3 chars) made `token: "abc"` look like
    # a credential and blocked every upload after 2026-11-18 11:56 (the text stayed in history).
    decoded = [masked] + [json.loads(x) for t in (history_text, *extra.values()) for x in t.splitlines() if x]
    if _has_secret(decoded):
        raise collab.Blocked('Status may contain credentials; refusing to publish')
    blobs = {name: _git_input(root, ['hash-object', '-w', '--stdin'], text)
             for name, text in (('README.md', readme), ('history.jsonl', history_text),
                                ('status.json', status_text), *extra.items())}
    tree = _git_input(root, ['mktree'], ''.join(
        f'100644 blob {sha}\t{name}\n' for name, sha in sorted(blobs.items())))
    for attempt in (1, 2):
        remote = collab.git(root, 'ls-remote', 'origin', f'refs/heads/{STATUS_BRANCH}').stdout.split()
        parent = []
        if remote:
            collab.git(root, 'fetch', '--quiet', 'origin',
                       f'refs/heads/{STATUS_BRANCH}:refs/remotes/origin/{STATUS_BRANCH}')
            parent = ['-p', remote[0]]
            if collab.git(root, 'rev-parse', f'{remote[0]}^{{tree}}').stdout.strip() == tree:
                return remote[0]  # nothing changed
        commit = _git_input(root, ['commit-tree', tree, *parent, '-m',
                                   f'runner-status: {now_iso()}'], '')
        pushed = collab.git(root, 'push', '--quiet', 'origin',
                            f'{commit}:refs/heads/{STATUS_BRANCH}', check=False)
        if pushed.returncode == 0:
            return commit
        if attempt == 2:
            raise collab.Blocked('runner-status push rejected: '
                                 + collab.mask_secrets(pushed.stderr.strip())[:300])
    raise collab.Blocked('unreachable')

