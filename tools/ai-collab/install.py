"""Install check, first-run preparation, connection test and settings backup (2026-12-06).

Requirements doc section 3 (INS-01..05). One entry point for every OS:

    python tools/ai-collab/install.py check            # what is missing, and what to do (no model call)
    python tools/ai-collab/install.py probe claude     # one tiny real call ("OK"), read-only
    python tools/ai-collab/install.py backup           # copy settings to .ai-commander/backups/<time>
    python tools/ai-collab/install.py restore <name>   # put a backup back (current settings saved first)
    python tools/ai-collab/install.py backups          # list backups

Nothing here installs software by itself, opens the dashboard to the network, or sends a
key/token anywhere: the user installs the vendor CLIs and signs in with the vendor's own
command. `check` never spends model quota; `probe` spends one short call of the chosen AI.
"""
from __future__ import annotations

import argparse
import hashlib
from datetime import datetime
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import accounts  # noqa: E402
import collab  # noqa: E402
import status as status_board  # noqa: E402

MIN_PY = (3, 10)
OS_NAME = {'Windows': 'Windows', 'Linux': 'Linux', 'Darwin': 'macOS'}
# Verified on real machines so far (README 이력): Windows (two PCs), Linux (Debian, CI).
VERIFIED_OS = ('Windows', 'Linux')
BACKUP_DIR = 'backups'
KEEP_BACKUPS = 10
MAX_BACKUP_FILE = 20 * 2**20
# Runtime files rebuilt by the Runner/dashboard: never backed up or restored.
RUNTIME = {'status.json', 'dashboard.json', 'wake', 'runner.lock', 'accounts.json', 'cancel.json',
           'retry.json', 'head_override.json'}
# Hosts only used to tell "no internet" from "this AI is down". HEAD request, no data sent.
NET_HOSTS = {'GitHub': 'https://api.github.com', 'Claude': 'https://api.anthropic.com',
             'GPT': 'https://chatgpt.com', 'Gemini': 'https://generativelanguage.googleapis.com'}
PROBE_PROMPT = '연결 확인입니다. 파일을 읽거나 바꾸지 말고 OK 두 글자만 답하세요.'
PROBE_MEMBERS = ('claude', 'gpt', 'gemini', 'kilo')
AI_NAME = {'claude': 'Claude', 'gpt': 'GPT', 'gemini': 'Gemini', 'kilo': 'Kilo'}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec='seconds')


def item(key: str, title: str, ok: bool | None, detail: str = '', fix: str = '', need: bool = True) -> dict:
    """ok: True pass · False fail · None unknown/skipped. need=False: optional (warning only)."""
    level = 'ok' if ok else ('fail' if ok is False and need else 'warn')
    return {'key': key, 'title': title, 'level': level, 'detail': detail, 'fix': fix if level != 'ok' else ''}


def tool_version(cmd: list[str], runner=subprocess.run) -> str:
    try:
        cp = runner(cmd, capture_output=True, text=True, timeout=15, encoding='utf-8', errors='replace')
        return ' '.join((cp.stdout or cp.stderr).split())[:60] if cp.returncode == 0 else ''
    except (OSError, subprocess.SubprocessError):
        return ''


def check_python(version=sys.version_info) -> dict:
    ok = tuple(version[:2]) >= MIN_PY
    return item('python', 'Python', ok, f'{version[0]}.{version[1]}.{version[2]}',
                f'Python {MIN_PY[0]}.{MIN_PY[1]} 이상을 설치하세요 (python.org 또는 OS 패키지 관리자).')


def check_os(system: str | None = None) -> dict:
    name = OS_NAME.get(system or platform.system(), system or platform.system())
    if name in VERIFIED_OS:
        return item('os', '운영체제', True, f'{name} (검증된 OS)')
    return item('os', '운영체제', None, f'{name} (아직 실기 검증 전)',
                '동작할 수 있으나 지원 완료로 표시하지 않습니다. 문제가 있으면 알려 주세요.', need=False)


def check_git(which=shutil.which, runner=subprocess.run) -> dict:
    exe = which('git')
    ver = tool_version([exe, '--version'], runner) if exe else ''
    return item('git', 'Git', bool(exe and ver), ver or '찾지 못함',
                'Git을 설치하세요 (Windows: git-scm.com 또는 winget install Git.Git · macOS: xcode-select '
                '--install · Linux: apt install git). GitHub 가입은 필요 없습니다.')


def check_gh(which=shutil.which, runner=subprocess.run) -> dict:
    exe = which('gh')
    ver = tool_version([exe, '--version'], runner) if exe else ''
    return item('gh', 'GitHub CLI (선택)', bool(ver) or None, ver.split(' (')[0] if ver else '없음 · GitHub 연동만 못 씀',
                'GitHub 저장소를 연결할 때만 필요합니다 (cli.github.com).', need=False)


def check_tailscale(which=shutil.which, runner=subprocess.run) -> dict:
    """Remote use (NET-02): an encrypted private network is the supported way. Optional."""
    exe = which('tailscale')
    if not exe:
        return item('tailscale', '원격 접속 (선택)', None, 'Tailscale 없음 · 이 PC에서만 사용',
                    '휴대폰·다른 PC에서 쓰려면 tailscale.com에서 이 PC와 접속 기기 모두에 설치·로그인하세요. '
                    '접속 기기에는 AI커맨더를 설치하지 않습니다.', need=False)
    try:
        cp = runner([exe, 'status', '--json'], capture_output=True, text=True, timeout=15,
                    encoding='utf-8', errors='replace')
        data = json.loads(cp.stdout or '{}')
        online = data.get('BackendState') == 'Running'
        name = ((data.get('Self') or {}).get('DNSName') or '').rstrip('.')
    except (OSError, subprocess.SubprocessError, ValueError):
        online, name = False, ''
    return item('tailscale', '원격 접속 (선택)', online or None,
                f'Tailscale 연결됨 · {name}' if online else 'Tailscale 설치됨 · 로그인 또는 연결 필요',
                '터미널에서 tailscale up 으로 로그인하세요. 상태판을 사설망에 열 때는 '
                '`tailscale serve --bg <상태판 포트>`(외부 공개 funnel은 쓰지 않음).', need=False)


def check_workspace(root: Path, state: Path | None = None) -> list[dict]:
    """INS-03: prepare the local workspace (gitignored state folder) and confirm it is writable."""
    out = []
    state = state or status_board.state_dir(root)
    try:
        state.mkdir(parents=True, exist_ok=True)
        probe = state / '.write-test'
        probe.write_text('ok', 'utf-8')
        probe.unlink()
        out.append(item('workspace', '로컬 작업 공간', True, str(state)))
    except OSError as exc:
        out.append(item('workspace', '로컬 작업 공간', False, collab.mask_secrets(str(exc))[:160],
                        '저장소 폴더에 쓰기 권한이 있는지 확인하세요 (읽기 전용 USB·보호 폴더 제외).'))
    is_repo = (root / '.git').exists()
    out.append(item('repo', '로컬 저장소', is_repo or None, str(root) if is_repo else 'Git 저장소가 아님',
                    '업데이트·되돌리기를 쓰려면 git clone으로 받은 폴더에서 실행하세요.', need=False))
    try:
        free = shutil.disk_usage(root).free
        out.append(item('disk', '남은 저장 공간', free >= 1 * 2**30, f'{free / 2**30:.1f}GB',
                        '1GB 이상 확보하세요 (작업용 임시 복제본이 생깁니다).', need=False))
    except OSError:
        pass
    # INS-03 minimum permission: no storage allowed until the user grants it, no outside access.
    try:
        import explorer
        allowed = len(explorer.load(state).get('roots', []))
    except Exception:   # noqa: BLE001
        allowed = 0
    out.append(item('perm', '저장장치 권한', True,
                    f'허용 {allowed}곳' + (' · 기본은 모두 막힘' if not allowed else '')))
    host = ''
    try:
        host = urlparse(json.loads((state / 'dashboard.json').read_text('utf-8')).get('url', '')).hostname or ''
    except (OSError, ValueError, AttributeError):
        pass
    local = host in ('', '127.0.0.1', 'localhost', '::1')
    out.append(item('remote', '외부 접속', local or None,
                    '꺼짐 (이 PC에서만 열림) · 원격은 직접 켤 때만' if local else f'상태판이 {host}에서 열려 있음',
                    '같은 네트워크의 다른 기기도 접속할 수 있습니다. 원하지 않으면 --host 없이 다시 실행하세요.',
                    need=False))
    return out


def check_accounts(state: Path | None, runner=subprocess.run, which=shutil.which) -> list[dict]:
    """Installed + signed in, without a model call (accounts.py)."""
    data = accounts.check_all(state, runner, which)
    out = []
    for row in data['members']:
        name = AI_NAME.get(row['member'], row['member'])
        state_ = row['state']
        ok = True if state_ == 'connected' else (None if state_ == 'unknown' else False)
        fix = ''
        if state_ == 'not_installed':
            fix = f'{row["service"]}을 쓰려면 `{row["cli"]}` CLI를 설치하고 로그인하세요 (로그인: {row["login"]}).'
        elif state_ in ('not_logged_in', 'error'):
            fix = f'터미널에서 로그인하세요: {row["login"]}'
        elif state_ == 'unknown':
            fix = '로그인 상태는 실제 작업 실행 기록으로 확인합니다.'
        out.append(item('ai-' + row['member'], f'AI · {name}', ok,
                        ' · '.join(x for x in (row['state_ko'], row.get('version', ''), row.get('detail', '')) if x),
                        fix, need=False))
    import agent_registry
    reg = agent_registry.catalog()
    for member, a in reg.items():
        out.append(item('ai-' + member, 'AI · ' + a['name'], None if a['ready'] else False,
                        'API 키 등록됨' if a['ready'] else 'API 연결 설정 필요', '', need=False))
    if not any(r['state'] == 'connected' for r in data['members'] if r['member'] in collab.HEADS) and not agent_registry.allowed(reg, False, upper=True):
        out.append(item('ai-any', '상위 AI 연결', False, '사용 가능한 상위 AI 없음',
                        '구독 AI에 로그인하거나 허용된 API 모델을 연결하세요.'))
    return out


def check_network(opener=urllib.request.urlopen, timeout: float = 5) -> list[dict]:
    """Tell 'no internet' from 'one service unreachable'. Local file features work offline."""
    reach = {}
    for name, url in NET_HOSTS.items():
        try:
            opener(urllib.request.Request(url, method='HEAD', headers={'User-Agent': 'ai-commander-check'}),
                   timeout=timeout).close()
            reach[name] = True
        except urllib.error.HTTPError:
            reach[name] = True          # any HTTP answer means the host is reachable
        except (OSError, ValueError):
            reach[name] = False
    if not any(reach.values()):
        return [item('net', '인터넷', False, '연결 안 됨 · 로컬 파일 기능만 사용 가능',
                     '네트워크 연결을 확인하세요. 클라우드 AI는 인터넷이 있어야 동작합니다.', need=False)]
    down = [n for n, ok in reach.items() if not ok]
    return [item('net', '인터넷', not down, '정상' if not down else '연결됨 · 접속 안 되는 곳: ' + ', '.join(down),
                 '해당 서비스 상태나 회사·학교 방화벽을 확인하세요.', need=False)]


def check_settings(state: Path) -> dict:
    """INS-05: every saved settings file still parses (compatibility before an update)."""
    bad = []
    for path in sorted(state.glob('*.json')):
        if path.name in RUNTIME:
            continue
        try:
            json.loads(path.read_text('utf-8'))
        except (OSError, ValueError):
            bad.append(path.name)
    return item('settings', '저장된 설정', not bad, '정상' if not bad else '읽을 수 없는 파일: ' + ', '.join(bad),
                '`install.py backups`로 백업을 확인하고 `install.py restore <이름>`으로 되돌리세요.')


def run_check(root: Path | None = None, network: bool = True, runner=subprocess.run,
              which=shutil.which, opener=urllib.request.urlopen, state: Path | None = None) -> dict:
    root = root or collab.BASE
    state = state or status_board.state_dir(root)
    items = [check_os(), check_python(), check_git(which, runner), check_gh(which, runner)]
    items += check_workspace(root, state)
    items.append(check_tailscale(which, runner))
    items.append(check_settings(state))
    items += check_accounts(state, runner, which)
    if network:
        items += check_network(opener)
    result = {'checked': now_iso(), 'ok': not any(i['level'] == 'fail' for i in items), 'items': items}
    try:
        (state / 'install_check.json').write_text(json.dumps(result, ensure_ascii=False, indent=1), 'utf-8')
    except OSError:
        pass
    return result


def cached_check(state: Path) -> dict:
    try:
        return json.loads((state / 'install_check.json').read_text('utf-8'))
    except (OSError, ValueError):
        return {'checked': '', 'ok': None, 'items': []}


# ---- real connection test (INS-04) ------------------------------------------------------
def probe(member: str, root: Path | None = None, timeout: int = 120, asker=None) -> dict:
    """One short read-only call. Upper AIs never fall back to the free Gemini API (RULES 2).
    Also runs one read-only tool (git status) so 'AI answers' and 'tools run' are both shown."""
    root = root or collab.BASE
    if member not in PROBE_MEMBERS:
        raise ValueError('시험할 수 없는 AI입니다.')
    import control
    import orchestrator
    started = time.monotonic()
    row = {'member': member, 'checked': now_iso()}
    ask = asker or (orchestrator.upper_ask if member in collab.HEADS else orchestrator.ask)
    try:
        answer = ask(root, member, PROBE_PROMPT, None, timeout=timeout)
        row.update(ok=True, detail='응답 받음: ' + collab.mask_secrets(str(answer)).strip()[:40])
    except Exception as exc:   # noqa: BLE001  (Blocked, timeout, missing CLI …)
        text = collab.mask_secrets(str(exc))[:300]
        info = control.explain(text)
        row.update(ok=False, detail=text, title=info.get('title', '호출 실패'), fix=info.get('action', ''))
    row['seconds'] = round(time.monotonic() - started, 1)
    try:
        cp = subprocess.run(['git', '-C', str(root), 'status', '--porcelain', '--branch'],
                            capture_output=True, text=True, timeout=20, encoding='utf-8', errors='replace')
        row['tool'] = {'ok': cp.returncode == 0, 'detail': 'git status (읽기 전용) ' +
                       ('성공' if cp.returncode == 0 else '실패: ' + (cp.stderr or '').strip()[:120])}
    except (OSError, subprocess.SubprocessError) as exc:
        row['tool'] = {'ok': False, 'detail': f'git status 실행 실패: {str(exc)[:120]}'}
    return row


# ---- settings backup / restore (INS-05) -------------------------------------------------
def backup_root(root: Path) -> Path:
    return root / collab.WORK_DIR / BACKUP_DIR


def backup_files(state: Path) -> list[Path]:
    out = []
    for path in sorted(state.iterdir()) if state.is_dir() else []:
        if (path.is_file() and path.name not in RUNTIME and path.suffix in ('.json', '.jsonl')
                and not path.name.endswith('.tmp') and path.stat().st_size <= MAX_BACKUP_FILE):
            out.append(path)
    return out


def code_version(root: Path) -> str:
    try:
        cp = subprocess.run(['git', '-C', str(root), 'rev-parse', 'HEAD'], capture_output=True, text=True,
                            timeout=10)
        return cp.stdout.strip() if cp.returncode == 0 else ''
    except (OSError, subprocess.SubprocessError):
        return ''


def files_hash(files: list[Path]) -> str:
    h = hashlib.sha256()
    for path in files:
        h.update(path.name.encode() + b'\0' + path.read_bytes() + b'\0')
    return h.hexdigest()


def backup(root: Path | None = None, label: str = 'manual', keep: int = KEEP_BACKUPS) -> dict:
    """Copy settings files. Old backups rotate per label (an automatic 'update' backup never
    pushes out a manual one); an unchanged automatic backup is not repeated."""
    root = root or collab.BASE
    label = ''.join(c for c in label if c.isalnum() or c == '-')[:20] or 'manual'
    state = status_board.state_dir(root)
    files = backup_files(state)
    digest = files_hash(files)
    same = [b for b in list_backups(root) if b.get('label') == label]
    if label != 'manual' and same and same[0].get('hash') == digest:
        return {**same[0], 'skipped': True}
    name = datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + label
    dest = backup_root(root) / name
    n = 1
    while dest.exists():
        n += 1
        dest = backup_root(root) / f'{name}-{n}'
    dest.mkdir(parents=True)
    for path in files:
        shutil.copy2(path, dest / path.name)
    meta = {'created': now_iso(), 'label': label, 'code': code_version(root),
            'files': [p.name for p in files], 'hash': digest}
    (dest / 'backup.json').write_text(json.dumps(meta, ensure_ascii=False, indent=1), 'utf-8')
    for old in [b for b in list_backups(root) if b.get('label') == label][keep:]:
        shutil.rmtree(backup_root(root) / old['name'], ignore_errors=True)
    return {'name': dest.name, **meta}


def list_backups(root: Path | None = None) -> list[dict]:
    root = root or collab.BASE
    out = []
    base = backup_root(root)
    for folder in sorted(base.iterdir(), reverse=True) if base.is_dir() else []:
        try:
            meta = json.loads((folder / 'backup.json').read_text('utf-8'))
        except (OSError, ValueError):
            continue
        out.append({'name': folder.name, **meta})
    return out


def restore(name: str, root: Path | None = None) -> dict:
    root = root or collab.BASE
    if not name or name != Path(name).name or name.startswith('.'):
        raise ValueError('백업 이름이 올바르지 않습니다.')
    src = backup_root(root) / name
    try:
        meta = json.loads((src / 'backup.json').read_text('utf-8'))
    except (OSError, ValueError) as exc:
        raise ValueError('해당 백업을 찾지 못했습니다.') from exc
    before = backup(root, 'before-restore')
    state = status_board.state_dir(root)
    state.mkdir(parents=True, exist_ok=True)
    restored = []
    for fname in meta.get('files', []):
        if fname != Path(fname).name or fname in RUNTIME or not (src / fname).is_file():
            continue
        tmp = state / (fname + '.restore.tmp')
        shutil.copy2(src / fname, tmp)
        os.replace(tmp, state / fname)
        restored.append(fname)
    return {'restored': restored, 'from': name, 'saved_current_as': before['name'], 'code': meta.get('code', '')}


# ---- CLI -------------------------------------------------------------------------------
def print_check(result: dict) -> None:
    mark = {'ok': '[ OK ]', 'warn': '[참고]', 'fail': '[필요]'}
    for it in result['items']:
        print(f'{mark[it["level"]]} {it["title"]}: {it["detail"]}')
        if it['fix']:
            print(f'        → {it["fix"]}')
    print('\n결과: ' + ('사용 가능' if result['ok'] else '위 [필요] 항목을 먼저 해결하세요'))


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(description='AI Commander install check / backup')
    sub = parser.add_subparsers(dest='cmd', required=True)
    c = sub.add_parser('check', help='필수 구성요소·로그인·작업 공간 점검 (AI 호출 없음)')
    c.add_argument('--offline', action='store_true', help='인터넷 확인 생략')
    c.add_argument('--json', action='store_true')
    p = sub.add_parser('probe', help='AI 하나에 짧은 실제 호출 (사용량 1회 소모)')
    p.add_argument('member', choices=PROBE_MEMBERS)
    b = sub.add_parser('backup', help='설정 백업')
    b.add_argument('--label', default='manual')
    b.add_argument('--quiet', action='store_true')
    sub.add_parser('backups', help='백업 목록')
    r = sub.add_parser('restore', help='백업 되돌리기 (지금 설정은 먼저 백업)')
    r.add_argument('name')
    args = parser.parse_args(argv)
    if args.cmd == 'check':
        result = run_check(network=not args.offline)
        print(json.dumps(result, ensure_ascii=False, indent=1)) if args.json else print_check(result)
        return 0 if result['ok'] else 1
    if args.cmd == 'probe':
        row = probe(args.member)
        print(json.dumps(row, ensure_ascii=False, indent=1))
        return 0 if row['ok'] else 1
    if args.cmd == 'backup':
        try:
            meta = backup(label=args.label)
        except OSError as exc:
            print(f'[WARN] 설정 백업 실패: {exc}', file=sys.stderr)
            return 1
        if not args.quiet:
            print(f'백업: {meta["name"]} ({len(meta["files"])}개 파일)' + (' · 바뀐 것 없음, 기존 백업 유지' if meta.get('skipped') else ''))
        return 0
    if args.cmd == 'backups':
        for row in list_backups():
            print(f'{row["name"]}  {row.get("label", "")}  파일 {len(row.get("files", []))}개  코드 {row.get("code", "")[:10]}')
        return 0
    try:
        out = restore(args.name)
    except ValueError as exc:
        print(f'[ERROR] {exc}', file=sys.stderr)
        return 2
    print(f'복구: {len(out["restored"])}개 파일 ← {out["from"]} (복구 전 설정은 {out["saved_current_as"]})')
    if out['code']:
        print(f'그때 코드 버전: {out["code"][:12]} · 코드까지 되돌리려면: git checkout {out["code"][:12]}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
