"""Account connection status for each AI member (2026-11-30, open-source preparation).

AI Commander never stores a password, token or API key for these accounts. Each user
signs in once with the vendor's own CLI (Claude Code, Codex, Antigravity, Kilo) and
AI Commander only *calls* that CLI. This module answers, without spending any model
quota: is the CLI installed, and is it signed in? Results are cached locally in
<state>/accounts.json (outside Git, never mirrored to runner-status or Drive).
"""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import re
import shutil
import subprocess
import time

import collab

CHECK_TIMEOUT = 20
CACHE_NAME = 'accounts.json'

# login: the command the user runs once in their own terminal (opens the vendor's sign-in).
# status: a read-only status command that makes no model call, or None if the CLI has none.
MEMBERS = {
    'claude': {'cli': 'claude', 'service': 'Claude 구독 (Pro·Max)', 'login': 'claude auth login',
               'status': ['auth', 'status', '--json']},
    'gpt': {'cli': 'codex', 'service': 'ChatGPT 구독 (Plus·Pro)', 'login': 'codex login',
            'status': ['login', 'status']},
    'gemini': {'cli': 'agy', 'service': 'Google AI 구독 (Antigravity)',
               'login': 'agy  (처음 실행할 때 Google 계정으로 로그인)', 'status': None},
    'kilo': {'cli': 'kilo', 'service': 'Kilo Gateway',
             'login': 'kilo  (처음 실행할 때 안내에 따라 로그인)', 'status': None},
}
STATE_KO = {'connected': '연결됨', 'not_logged_in': '로그인 필요', 'not_installed': '설치 안 됨',
            'unknown': '설치됨 · 로그인 확인 불가', 'error': '확인 실패'}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec='seconds')


def mask_email(text: str) -> str:
    """a.b@gmail.com -> a***@gmail.com: enough to recognise your own account."""
    return re.sub(r'([A-Za-z0-9])[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+)', r'\1***@\2', text)


def executable(member: str, which=shutil.which) -> str:
    if member == 'gpt':
        try:
            import pipeline
            found = pipeline.resolve_codex()
            if found:
                return found
        except Exception:   # noqa: BLE001 - fall back to PATH lookup
            pass
    cli = MEMBERS[member]['cli']
    if member == 'kilo':
        try:
            import candidates
            argv = candidates.load_config().get('command')
            if isinstance(argv, list) and argv:
                cli = argv[0]
        except Exception:   # noqa: BLE001
            pass
    return which(cli) or ''


def _run(argv: list[str], runner, timeout=CHECK_TIMEOUT) -> subprocess.CompletedProcess:
    cp = runner(argv, capture_output=True, timeout=timeout, env=collab.node_env())
    cp.stdout, cp.stderr = collab.decode_output(cp.stdout), collab.decode_output(cp.stderr)
    return cp


def parse_claude(cp) -> tuple[str, str]:
    try:
        data = json.loads(cp.stdout)
    except ValueError:
        return ('unknown' if cp.returncode == 0 else 'not_logged_in',
                collab.mask_secrets((cp.stdout or cp.stderr).strip())[:120])
    if not isinstance(data, dict):
        data = {}
    logged = data.get('loggedIn', data.get('logged_in'))
    method = data.get('authMethod') or data.get('auth_method') or ''
    plan = data.get('subscriptionType') or data.get('subscription_type') or ''
    who = mask_email(str(data.get('email') or ''))
    if not logged:
        return 'not_logged_in', '로그인되어 있지 않음'
    bits = [b for b in (who, plan, method) if b]
    if method and 'api' in str(method).lower():
        bits.append('⚠ API 키는 종량제 과금(RULES 1)')
    return 'connected', ' · '.join(bits) or '로그인됨'


def parse_codex(cp) -> tuple[str, str]:
    text = ((cp.stdout or '') + '\n' + (cp.stderr or '')).strip()
    low = text.lower()
    if 'not logged in' in low or (cp.returncode and 'logged in' not in low):
        return 'not_logged_in', '로그인되어 있지 않음'
    if 'chatgpt' in low:
        return 'connected', 'ChatGPT 계정'
    if 'api key' in low:
        return 'connected', 'API 키 · ⚠ 종량제 과금(RULES 1)'
    return ('connected' if cp.returncode == 0 else 'unknown'), collab.mask_secrets(text)[:120]


PARSERS = {'claude': parse_claude, 'gpt': parse_codex}


def check(member: str, runner=subprocess.run, which=shutil.which) -> dict:
    spec = MEMBERS[member]
    row = {'member': member, 'service': spec['service'], 'cli': spec['cli'], 'login': spec['login'],
           'install': INSTALL_HINT.get(member, ''),
           'installed': False, 'version': '', 'state': 'not_installed', 'detail': '', 'checked': now_iso()}
    exe = executable(member, which)
    if not exe:
        row['detail'] = f'`{spec["cli"]}` 명령을 찾지 못함'
        return row
    row['installed'] = True
    try:
        cp = _run([exe, '--version'], runner)
        out = ' '.join((cp.stdout or cp.stderr).split())
        if cp.returncode and 'node' in out.lower():
            row.update(state='error', detail='Node.js를 찾지 못함: 이 CLI는 Node.js가 필요함(nodejs.org에서 설치 후 다시 확인)')
            return row
        else:
            row['version'] = out[:60]
    except (OSError, subprocess.SubprocessError):
        pass
    if not spec['status']:
        row['state'] = 'unknown'
        row['detail'] = '이 CLI는 로그인 상태 조회 명령이 없음 · 작업이 실패하면 로그인부터 확인'
        return row
    try:
        cp = _run([exe, *spec['status']], runner)
    except subprocess.TimeoutExpired:
        row.update(state='error', detail='상태 확인 시간 초과')
        return row
    except OSError as exc:
        row.update(state='error', detail=collab.mask_secrets(str(exc))[:120])
        return row
    row['state'], row['detail'] = PARSERS[member](cp)
    return row


def from_records(row: dict, rows: list[dict], blocks: dict) -> dict:
    """CLIs without a status command (agy, kilo): judge by the Runner's own recent calls
    (CEO 2026-11-30). No model call is made for this."""
    if row['state'] != 'unknown':
        return row
    member = row['member']
    block = (blocks or {}).get(member)
    mine = [r for r in rows if r.get('member') == member]
    last_ok = next((r for r in reversed(mine) if r.get('status') == 'done'), None)
    if block:
        row.update(state='connected', detail=f'로그인됨 · 사용 한도로 쉬는 중 ({block.get("until", "")[:16]}까지)')
    elif mine and mine[-1].get('status') == 'done':
        row.update(state='connected', detail=f'최근 호출 성공 {str(mine[-1].get("ts", ""))[:16]} (실행 기록 기준)')
    elif mine and mine[-1].get('status') == 'quota':
        row.update(state='connected', detail=f'최근 호출에서 사용 한도 {str(mine[-1].get("ts", ""))[:16]}')
    elif mine:
        row['detail'] = (f'최근 호출 실패 {str(mine[-1].get("ts", ""))[:16]}'
                         + (f' · 마지막 성공 {str(last_ok.get("ts", ""))[:16]}' if last_ok else '')
                         + (f' · 원인: {mine[-1]["error"][:120]}' if mine[-1].get('error') else '')
                         + " · 로그인 확인 또는 '호출 시험'으로 원인 보기")
    else:
        row['detail'] = '아직 실행 기록 없음 · 첫 작업에서 확인됨'
    return row


def account_action_times(state: Path) -> dict:
    """Read local account-operation history; old model successes cannot prove new sign-in."""
    try:
        import explorer
        events = explorer.history(state, 10000)
    except (OSError, ValueError):
        return {}
    by_cli = {spec['cli']: member for member, spec in MEMBERS.items()}
    result = {}
    for event in events:
        if not isinstance(event, dict):
            continue
        member = by_cli.get(event.get('target'))
        if member and event.get('kind') == 'account' and event.get('action') in ('connect', 'disconnect'):
            try:
                result[member] = datetime.fromisoformat(event['ts']).timestamp()
            except (KeyError, TypeError, ValueError):
                continue
    return result


def after_account_action(row: dict, cutoff: float) -> bool:
    try:
        return datetime.fromisoformat(str(row.get('ts', ''))).timestamp() > cutoff
    except (TypeError, ValueError):
        return False


def profile_fields(profile: dict) -> dict:
    """Return only display-safe identity fields. Never expose raw credentials."""
    if not isinstance(profile, dict):
        return {}
    email = profile.get('email')
    masked = mask_email(email) if isinstance(email, str) and re.fullmatch(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+', email) else ''
    if masked and masked == email:
        masked = email[0] + '***@' + email.split('@', 1)[1]
    plan = profile.get('planType')
    plan = plan if isinstance(plan, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,40}', plan) else ''
    return {'account_email': masked, 'account_plan': plan}


def gemini_quota_available(cp) -> bool:
    """Only affirmative structured quota evidence; never interpret arbitrary text as login."""
    if cp.returncode != 0:
        return False
    try:
        data = json.loads(cp.stdout)
    except (ValueError, TypeError):
        return False
    def has_quota(value):
        if isinstance(value, list):
            return any(has_quota(item) for item in value)
        if not isinstance(value, dict):
            return False
        keys = {re.sub(r'[^a-z]', '', str(k).lower()): v for k, v in value.items()}
        if keys.get('error') or keys.get('errors'):
            return False
        remaining = {'remaining', 'remainingfraction', 'remainingpercentage', 'remainingpercent',
                     'remainingcount', 'remainingquota', 'percentremaining', 'percentleft', 'left'}
        if any(k in keys and type(keys[k]) in (int, float) and keys[k] >= 0 for k in remaining):
            return True
        return any(has_quota(v) for v in value.values())
    return has_quota(data)


def enrich_account(row: dict, runner=subprocess.run, which=shutil.which, gpt_reader=None) -> dict:
    """Read vendor-owned identity, without sending any model prompt."""
    member = row.get('member')
    if not row.get('installed'):
        return row
    if member == 'gpt' and row.get('state') == 'connected' and '종량제' not in row.get('detail', ''):
        try:
            if gpt_reader is None:
                import quota
                gpt_reader = lambda exe: quota.gpt_read(exe, timeout=20, account=True)
            data = gpt_reader(executable(member, which))
            if isinstance(data, dict) and data.get('type') == 'chatgpt':
                row.update(profile_fields(data))
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            pass
    elif member == 'gemini':
        # Official noninteractive quota query is available since Antigravity 1.5.22.
        version = re.search(r'\b(\d+)\.(\d+)\.(\d+)\b', row.get('version', ''))
        if version and tuple(map(int, version.groups())) >= (1, 5, 22):
            try:
                cp = _run([executable(member, which), 'usage', '--json'], runner)
                if gemini_quota_available(cp):
                    row.update(state='connected', detail='공식 할당량 조회 성공')
            except (OSError, ValueError, TypeError, subprocess.SubprocessError):
                pass
    elif member == 'kilo':
        try:
            cp = _run([executable(member, which), 'profile', '--json'], runner, timeout=35)
            if cp.returncode == 0:
                data = json.loads(cp.stdout)
                if isinstance(data, dict):
                    fields = profile_fields(data)
                    if not fields.get('account_email'):
                        for key in ('profile', 'user'):
                            nested = profile_fields(data.get(key))
                            if nested.get('account_email'):
                                fields = nested
                                break
                    if fields.get('account_email'):
                        row.update(fields, state='connected')
            elif re.search(r'not signed in to kilo|not logged in to kilo', cp.stderr + '\n' + cp.stdout, re.I):
                row.update(state='not_logged_in', detail='로그인되어 있지 않음')
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            pass
    return row


def check_all(state: Path | None = None, runner=subprocess.run, which=shutil.which, *, identity_reader=None) -> dict:
    result = {'checked': now_iso(), 'members': [check(m, runner, which) for m in MEMBERS]}
    if state is not None:
        rows = []
        try:
            for line in (state / 'usage.jsonl').read_text('utf-8').splitlines()[-500:]:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
        except OSError:
            pass
        try:
            import control
            blocks = control.quota_blocks(state)
        except Exception:   # noqa: BLE001
            blocks = {}
        actions = account_action_times(state)
        # Shared historical 'kilo' calls may actually have been custom API models.
        result['members'] = [r if r['member'] == 'kilo' else
                             from_records(r, [e for e in rows if after_account_action(e, actions[r['member']])],
                                          {k: v for k, v in blocks.items() if k != r['member']})
                             if r['member'] in actions else from_records(r, rows, blocks)
                             for r in result['members']]
    for row in result['members']:
        # Explicit test readers can be injected without starting real vendor programs.
        reader = identity_reader or (enrich_account if runner is subprocess.run else None)
        if reader is not None:
            reader(row, runner, which)
        row['state_ko'] = STATE_KO[row['state']]
    if state is not None:
        try:
            state.mkdir(parents=True, exist_ok=True)
            (state / CACHE_NAME).write_text(json.dumps(result, ensure_ascii=False, indent=1), 'utf-8')
        except OSError:
            pass
    return result


# ---- connect / disconnect / reconnect (CEO 2026-12-08, for publishing on GitHub) ----------
# A new user connects each AI once; a user can also sign out and sign in again (e.g. another
# account). Sign-in always happens in the vendor's own CLI in a visible terminal window on this
# PC, so AI Commander still never sees a password or token.
LOGIN_ARGS = {'claude': ['auth', 'login'], 'gpt': ['login'], 'gemini': [], 'kilo': []}
LOGOUT_ARGS = {'claude': ['auth', 'logout'], 'gpt': ['logout'], 'gemini': None, 'kilo': None}
# CLIs without a sign-out command: what to do in the terminal that opens.
LOGOUT_HINT = {'gemini': '열린 창에서 /logout 을 입력하세요 (Antigravity 로그아웃).',
               'kilo': '열린 창에서 Kilo 안내에 따라 로그아웃하세요.'}
INSTALL_HINT = {'claude': 'npm install -g @anthropic-ai/claude-code', 'gpt': 'npm install -g @openai/codex',
                'gemini': 'https://antigravity.google/docs/cli/install', 'kilo': 'https://kilocode.ai/cli'}


def terminal_command(argv: list[str], system: str | None = None, which=shutil.which) -> list[str] | None:
    """A command that opens a new visible terminal window running argv, or None if unknown."""
    import sys
    system = system or sys.platform
    if system.startswith('win'):
        return ['cmd', '/c', 'start', 'AI Commander', 'cmd', '/k', *argv]
    line = ' '.join(shlex_quote(a) for a in argv)
    if system == 'darwin':
        script = 'tell application "Terminal" to do script "' + line.replace('\\', '\\\\').replace('"', '\\"') + '"'
        return ['osascript', '-e', script, '-e', 'tell application "Terminal" to activate']
    import os
    if not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
        return None                     # no desktop session: the user runs the command themselves
    for term, flag in (('x-terminal-emulator', '-e'), ('gnome-terminal', '--'), ('konsole', '-e'),
                       ('xfce4-terminal', '-x'), ('xterm', '-e')):
        if which(term):
            return [term, flag, *argv]
    return None


def shlex_quote(text: str) -> str:
    import shlex
    return shlex.quote(text)


def _record(state: Path | None, member: str, action: str) -> None:
    if state is None:
        return
    try:
        import explorer
        explorer.record(state, 'account', action, MEMBERS[member]['cli'])
    except Exception:   # noqa: BLE001
        pass


def connect(member: str, state: Path | None = None, popen=None, which=shutil.which,
            system: str | None = None) -> dict:
    """Open the vendor's sign-in in a new terminal window on this PC."""
    if member not in MEMBERS:
        raise ValueError('알 수 없는 AI입니다.')
    exe = executable(member, which)
    if not exe:
        raise ValueError(f'{MEMBERS[member]["cli"]} 이(가) 설치되어 있지 않습니다. 설치: {INSTALL_HINT[member]}')
    argv = [exe, *LOGIN_ARGS[member]]
    cmd = terminal_command(argv, system, which)
    if cmd is None:
        return {'ok': False, 'manual': ' '.join(argv), 'note': '터미널 창을 열 수 없습니다. 직접 실행하세요.'}
    try:
        (popen or subprocess.Popen)(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as exc:
        return {'ok': False, 'manual': ' '.join(argv), 'note': collab.mask_secrets(str(exc))[:120]}
    _record(state, member, 'connect')
    if member == 'kilo':
        import candidates
        config = candidates.load_config()
        # First-time setup only; never replace a user's configured command.
        if not config.get('command'):
            launch = candidates.launcher(exe)
            command = [launch, *candidates.RECOMMENDED_ARGS]
            if candidates.command_problem(command) is None:
                config['command'] = command
                try:
                    (candidates.home() / 'config.json').write_text(json.dumps(config, ensure_ascii=False, indent=1), 'utf-8')
                except OSError as exc:
                    return {'ok': False, 'opened': True, 'note': collab.mask_secrets(str(exc))[:120]}
    return {'ok': True, 'opened': True, 'note': '로그인 창을 열었습니다.'}


def disconnect(member: str, state: Path | None = None, runner=subprocess.run, popen=None,
               which=shutil.which, system: str | None = None) -> dict:
    """Sign out of the vendor CLI (the AI can no longer be called until connected again)."""
    if member not in MEMBERS:
        raise ValueError('알 수 없는 AI입니다.')
    exe = executable(member, which)
    if not exe:
        raise ValueError(f'{MEMBERS[member]["cli"]} 이(가) 설치되어 있지 않습니다.')
    args = LOGOUT_ARGS[member]
    if args is None:   # interactive sign-out only: open the CLI and tell the user what to type
        cmd = terminal_command([exe], system, which)
        if cmd is None:
            return {'ok': False, 'manual': exe, 'note': LOGOUT_HINT[member]}
        (popen or subprocess.Popen)(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, start_new_session=True)
        _record(state, member, 'disconnect')
        return {'ok': True, 'opened': True, 'note': LOGOUT_HINT[member]}
    try:
        cp = _run([exe, *args], runner)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f'로그아웃하지 못했습니다: {collab.mask_secrets(str(exc))[:120]}') from exc
    if cp.returncode != 0:
        raise ValueError('로그아웃하지 못했습니다: ' + collab.mask_secrets((cp.stderr or cp.stdout or '').strip())[:160])
    _record(state, member, 'disconnect')
    return {'ok': True, 'note': '연결을 해제했습니다.'}


def reconnect(member: str, state: Path | None = None, runner=subprocess.run, popen=None,
              which=shutil.which, system: str | None = None) -> dict:
    """Sign out, then open a fresh sign-in (e.g. to switch account)."""
    out = {}
    if LOGOUT_ARGS.get(member):
        disconnect(member, state, runner, popen, which, system)
    else:
        out['hint'] = LOGOUT_HINT.get(member, '')
    res = connect(member, state, popen, which, system)
    return {**res, **out}


STALE_SECONDS = 6 * 3600


def note_probe(state: Path, member: str, res: dict) -> None:
    """'호출 시험' answered: that is proof of sign-in for CLIs without a status command
    (agy, kilo), so the cached row turns 연결됨 (CEO screenshot 2026-12-09: Gemini test OK,
    badge still '로그인 확인 불가')."""
    if not isinstance(res, dict) or not res.get('ok'):
        return
    path = state / CACHE_NAME
    try:
        data = json.loads(path.read_text('utf-8'))
    except (OSError, ValueError):
        return
    for row in data.get('members', []):
        if row.get('member') == member and row.get('state') != 'connected':
            row.update(state='connected', state_ko=STATE_KO['connected'],
                       detail=f'호출 시험 성공 {now_iso()[:16]}')
    try:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=1), 'utf-8')
    except OSError:
        pass


def available_cli_members(state: Path | None) -> tuple:
    """No model calls. An installed CLI with unknown login may be tried; a known logged-out one may not."""
    if state is None:  # dry-run/test without a local status directory
        return tuple(MEMBERS)
    data = cached(state)
    rows = {r.get('member'): r for r in data.get('members', []) if isinstance(r, dict)}
    return tuple(m for m in MEMBERS if executable(m) and
                 (m not in rows or rows[m].get('state') not in ('not_logged_in', 'error', 'not_installed')))


def cached(state: Path) -> dict:
    """Last check. 'stale' when older than 6 hours or older than a later AI setup (Kilo
    `setup --kilo`, added models): the page then re-checks by itself. A check from 12/06 kept
    showing Kilo as not installed after Kilo was set up on 12/08 (CEO report 2026-12-09)."""
    path = state / CACHE_NAME
    try:
        data = json.loads(path.read_text('utf-8'))
        made = path.stat().st_mtime
    except (OSError, ValueError):
        return {'checked': '', 'members': []}
    newer = Path(__file__).stat().st_mtime   # checked by older code: check again after an update
    try:
        import candidates
        for name in ('config.json', 'providers.json'):
            f = candidates.home() / name
            if f.is_file():
                newer = max(newer, f.stat().st_mtime)
    except Exception:   # noqa: BLE001
        pass
    data['stale'] = time.time() - made > STALE_SECONDS or newer > made
    return data


def main() -> int:
    for row in check_all()['members']:
        print(f'{row["member"]:7} {row["state_ko"]:18} {row["detail"]}  (로그인: {row["login"]})')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
