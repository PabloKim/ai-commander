"""Server-mode watchdog. No credentials, no model calls, no network exposure changes.

The Runner retains its own lock and task/retry semantics. Only children started
by this watchdog may be terminated, and only the dashboard on failed health checks.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime
import hashlib
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.parse import urlsplit
import urllib.request

INTERVAL = 60
FAILURES = 3
APP_ID = 'ai-mem-dashboard'


class Busy(RuntimeError):
    pass


@contextmanager
def lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as f:
        # Byte-range locks on Windows may cover bytes beyond EOF. Do not write
        # to a lock file before acquiring it (another process may own it).
        f.seek(0)
        if os.name == 'nt':
            import msvcrt
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise Busy(str(path.name)) from exc
            try:
                yield
            finally:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise Busy(str(path.name)) from exc
            try:
                yield
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def held(path: Path) -> bool:
    try:
        with lock(path):
            return False
    except Busy:
        return True


def local_url(state: Path, port: int) -> str:
    if port:
        return f'http://127.0.0.1:{port}'
    try:
        url = urlsplit(json.loads((state / 'dashboard.json').read_text('utf-8'))['url'])
        if (url.scheme == 'http' and url.hostname == '127.0.0.1' and url.port
                and not (url.username or url.password or url.path or url.query or url.fragment)):
            return f'http://127.0.0.1:{url.port}'
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return ''


def healthy(url: str) -> bool:
    if not url:
        return False
    try:
        # A local probe must not go through environment-configured HTTP proxies.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url + '/api/ping', timeout=3) as r:
            return json.loads(r.read(4096)).get('app') == APP_ID
    except (OSError, ValueError, AttributeError, http.client.HTTPException):
        return False


def log(state: Path, message: str) -> None:
    # Fixed operational messages only; never child arguments, AI output or secrets.
    line = f'{datetime.now().astimezone().isoformat(timespec="seconds")} {message}\n'
    print(line.rstrip(), flush=True)
    try:
        path = state / 'watchdog.log'
        if path.exists() and path.stat().st_size > 1024 * 1024:
            os.replace(path, state / 'watchdog.log.1')
        with path.open('a', encoding='utf-8') as f:
            f.write(line)
    except OSError:
        pass


class Watchdog:
    def __init__(self, root: Path, state: Path, port: int = 0, origin: str = '', *,
                 spawn=subprocess.Popen, probe=healthy, lock_held=held, report=None):
        self.root, self.state, self.port, self.origin = root, state, port, origin
        self.spawn, self.probe, self.lock_held = spawn, probe, lock_held
        self.report = report or (lambda msg: log(state, msg))
        self.runner = self.dashboard = None
        self.misses = 0
        self.tool = root / 'tools' / 'ai-collab'
        self.work = root / '.ai-commander'

    def start(self, name: str, argv: list[str]):
        try:
            p = self.spawn([sys.executable, *argv], cwd=self.root)
        except OSError:
            self.report(f'{name}: launch failed; retry next check')
            return None
        self.report(f'{name}: started (pid={p.pid})')
        return p

    def tick(self) -> None:
        if self.runner is not None and self.runner.poll() is not None:
            self.report(f'Runner supervisor exited ({self.runner.returncode})')
            self.runner = None
        if self.runner is None and not self.lock_held(self.work / 'runner-loop.lock'):
            # An older/manual Runner still owns runner.lock; let it finish rather
            # than launching or killing a duplicate. Recheck in the next cycle.
            if not self.lock_held(self.work / 'runner.lock'):
                self.runner = self.start('Runner supervisor', [str(self.tool / 'supervisor.py'), 'runner-loop'])
        if self.dashboard is not None and self.dashboard.poll() is not None:
            self.report(f'Dashboard exited ({self.dashboard.returncode})')
            self.dashboard = None
            self.misses = 0
        ok = self.probe(local_url(self.state, self.port))
        if ok:
            self.misses = 0
        elif self.dashboard is not None:
            self.misses += 1
            if self.misses >= FAILURES:
                # Only our own web process, never an external listener or the Runner.
                self.report('Dashboard health failed 3 checks; restarting owned process')
                try:
                    self.dashboard.terminate()
                    self.dashboard.wait(timeout=10)
                except (OSError, subprocess.TimeoutExpired):
                    self.report('Dashboard termination not confirmed; no duplicate started')
                    return
                self.dashboard = None
                self.misses = 0
        if not ok and self.dashboard is None:
            argv = [str(self.tool / 'dashboard.py'), '--persistent']
            if self.port:
                argv += ['--port', str(self.port)]
            if self.origin:
                argv += ['--allow-tailnet-origin', self.origin]
            self.dashboard = self.start('Dashboard', argv)


def runner_loop(root: Path, state: Path, *, run=subprocess.run, sleep=time.sleep) -> int:
    tool = root / 'tools' / 'ai-collab'
    env = dict(os.environ, GIT_TERMINAL_PROMPT='0')
    with lock(root / '.ai-commander' / 'runner-loop.lock'):
        while True:
            if held(root / '.ai-commander' / 'runner.lock'):
                sleep(INTERVAL)
                continue
            try:
                run([sys.executable, str(tool / 'install.py'), 'backup', '--label', 'update', '--quiet'],
                    cwd=root, env=env, timeout=120, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except (OSError, subprocess.TimeoutExpired):
                log(state, 'Settings backup failed; existing files preserved')
            try:
                pull = run(['git', 'pull', '--ff-only', '--quiet'], cwd=root, env=env, timeout=180)
                if pull.returncode:
                    log(state, 'Git update unavailable; retry in 5 minutes')
                    sleep(300)
                    continue
                child = run([sys.executable, str(tool / 'runner.py'), 'watch', '--interval', '120'], cwd=root, env=env)
                code = child.returncode
            except (OSError, subprocess.TimeoutExpired):
                code = 2
            if code == 3:
                log(state, 'Runner code update; restarting')
                continue
            if code == 130:
                return 130
            log(state, f'Runner exited ({code}); retry in 1 minute')
            sleep(INTERVAL)


# Windows registration is opt-in, current user only. No password or SYSTEM login.
TASK_INSTALL = r'''
$ErrorActionPreference = 'Stop'
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $env:ComSpec -Argument ('/d /c ""' + $env:AIC_LAUNCHER + '" server"')
$logon = New-ScheduledTaskTrigger -AtLogOn -User $user
$repeat = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$existing = Get-ScheduledTask -TaskPath '\' -TaskName $env:AIC_TASK -ErrorAction SilentlyContinue
if ($existing -and ($existing.Actions.Arguments -ne $action.Arguments -or $existing.Actions.Execute -ne $action.Execute)) { throw 'Existing task differs; not overwritten' }
Register-ScheduledTask -TaskPath '\' -TaskName $env:AIC_TASK -Action $action -Trigger @($logon,$repeat) -Settings $settings -Principal $principal -Force | Out-Null
$actual = Get-ScheduledTask -TaskPath '\' -TaskName $env:AIC_TASK
if ($actual.Actions.Arguments -ne $action.Arguments -or $actual.Settings.MultipleInstances -ne 'IgnoreNew' -or -not ($actual.Triggers | Where-Object { $_.Repetition.Interval -eq 'PT1M' })) { throw 'Task readback mismatch' }
Write-Output 'Auto-start task registered and read back.'
'''
TASK_REMOVE = r'''
$ErrorActionPreference = 'Stop'
$t = Get-ScheduledTask -TaskPath '\' -TaskName $env:AIC_TASK -ErrorAction SilentlyContinue
if ($t) {
  $argsExpected = '/d /c ""' + $env:AIC_LAUNCHER + '" server"'
  if ($t.Actions.Arguments -ne $argsExpected) { throw 'Existing task differs; not removed' }
  Unregister-ScheduledTask -TaskPath '\' -TaskName $env:AIC_TASK -Confirm:$false
}
'''


def task_environment(root: Path) -> dict:
    identity = hashlib.sha256(str(root.resolve()).casefold().encode('utf-8')).hexdigest()[:16]
    return dict(os.environ, AIC_TASK='AI-Commander-' + identity, AIC_LAUNCHER=str(root / 'AI-Mem.bat'))


def windows_task(root: Path, install: bool) -> int:
    if os.name != 'nt':
        print('Windows Task Scheduler is not available on this OS.')
        return 2
    if any(c in str(root) for c in '%!"\r\n'):
        print('Unsupported special characters in automatic-start directory.')
        return 2
    try:
        return subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
                               TASK_INSTALL if install else TASK_REMOVE],
                              env=task_environment(root), timeout=60).returncode
    except (OSError, subprocess.TimeoutExpired):
        return 2


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=('serve', 'runner-loop', 'install', 'uninstall'))
    parser.add_argument('--port', type=int, default=0)
    parser.add_argument('--allow-tailnet-origin', default='')
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parents[2]
    if args.mode in ('install', 'uninstall'):
        return windows_task(root, args.mode == 'install')
    import status
    state = status.state_dir(root)
    state.mkdir(parents=True, exist_ok=True)
    try:
        if args.mode == 'runner-loop':
            return runner_loop(root, state)
        with lock(root / '.ai-commander' / 'watchdog.lock'):
            wd = Watchdog(root, state, args.port, args.allow_tailnet_origin)
            log(state, 'Server watchdog started; check every 60 seconds')
            while True:
                try:
                    wd.tick()
                except OSError:
                    log(state, 'Health check failed; retry next check')
                time.sleep(INTERVAL)
    except Busy:
        print('Commander supervisor already running.')
        return 0
    except KeyboardInterrupt:
        # Do not forcibly terminate a Runner executing an approved task.
        log(state, 'Supervisor interrupted; no forced Runner termination')
        return 130


if __name__ == '__main__':
    sys.exit(main())
