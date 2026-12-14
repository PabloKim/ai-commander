"""Two-tier pipeline: lower tier Gemini (execute) + EXAONE (check), upper tier head Claude|GPT."""
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import collab  # noqa: E402
import pipeline  # noqa: E402
import status  # noqa: E402
spec = importlib.util.spec_from_file_location('runner_pipeline_test', HERE / 'runner.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
GIT_OK = subprocess.CompletedProcess([], 0, 'a' * 40, '')


def task(head='gpt', workers=None, **over):
    t = {'schema': 1, 'id': 'P-1', 'repository': collab.REPO, 'branch': 'main',
         'status': 'approved', 'agent': 'gemini', 'goal': '골프 통계 검토',
         'allowed_files': ['tools/ai-collab/reports/P-1.md'], 'checks': [],
         'roles': {'head': head, 'workers': workers or ['gemini', 'exaone']}}
    t.update(over)
    return t


class HeadTests(unittest.TestCase):
    def test_parse_verdict(self):
        v = pipeline.parse_verdict('x {"verdict":"revise","reasons":["a"],"next":["b"]} y')
        self.assertEqual(v, {'verdict': 'revise', 'reasons': ['a'], 'next': ['b']})
        with self.assertRaises(collab.Blocked):
            pipeline.parse_verdict('{"verdict":"maybe"}')

    def test_codex_command_is_read_only_ephemeral_with_schema(self):
        seen = {}

        def fake_run(cmd, input, capture_output, timeout, env):
            seen['cmd'], seen['input'] = cmd, input.decode('utf-8')
            Path(cmd[cmd.index('-o') + 1]).write_text('{"verdict":"approve","reasons":["ok"],"next":[]}', 'utf-8')
            return subprocess.CompletedProcess(cmd, 0, b'', b'')

        with mock.patch.object(pipeline, 'resolve_codex', return_value='C:/codex.exe'), \
             mock.patch.object(pipeline.subprocess, 'run', side_effect=fake_run):
            self.assertEqual(pipeline.codex_head(Path('D:/AI-Mem'), '판정해')['verdict'], 'approve')
        cmd = seen['cmd']
        self.assertEqual(cmd[:4], ['C:/codex.exe', 'exec', '-s', 'read-only'])
        for flag in ('--ephemeral', '--output-schema'):
            self.assertIn(flag, cmd)
        self.assertEqual((cmd[-1], seen['input']), ('-', '판정해'))
        for flag in ('--dangerously-bypass-approvals-and-sandbox', '--approve-for-me', 'workspace-write'):
            self.assertNotIn(flag, cmd)

    def test_gpt_quota_is_reported_not_raised(self):
        with mock.patch.object(pipeline, 'resolve_codex', return_value='codex'), \
             mock.patch.object(pipeline.subprocess, 'run', return_value=subprocess.CompletedProcess(
                 [], 1, b'', b"ERROR: You've hit your usage limit.")):
            t = task()
            t['roles']['fallback'] = False
            self.assertEqual(pipeline.run_head(Path('.'), t, 'g', '')[0], 'quota')

    def test_written_verdict_wins_over_quota_words_in_transcript(self):
        def fake_run(cmd, input, capture_output, timeout, env):
            Path(cmd[cmd.index('-o') + 1]).write_text('{"verdict":"revise","reasons":["r"],"next":[]}', 'utf-8')
            return subprocess.CompletedProcess(cmd, 0, b'... usage limit ... rate limit ...', b'')
        with mock.patch.object(pipeline, 'resolve_codex', return_value='codex'), \
             mock.patch.object(pipeline.subprocess, 'run', side_effect=fake_run):
            self.assertEqual(pipeline.run_head(Path('.'), task(), 'g', '')[1]['verdict'], 'revise')

    def test_other_head_judges_when_chosen_head_unavailable(self):
        with mock.patch.object(pipeline, 'resolve_codex', return_value=''), \
             mock.patch.object(collab, 'headless_cli',
                               return_value='{"verdict":"approve","reasons":["ok"],"next":[]}'):
            st, v = pipeline.run_head(Path('.'), task('gpt'), 'g', '')
        self.assertEqual((st, v['verdict'], v['by']), ('done', 'approve', 'claude'))
        self.assertIn('대신 판정', v['reasons'][0])
        self.assertIn('판정자: claude (대체)', pipeline.verdict_text((st, v)))

    def test_missing_codex_is_soft(self):
        t = task()
        t['roles']['fallback'] = False
        with mock.patch.object(pipeline, 'resolve_codex', return_value=''):
            self.assertEqual(pipeline.run_head(Path('.'), t, 'g', '')[0], 'failed')

    def test_claude_head_uses_cli(self):
        with mock.patch.object(collab, 'headless_cli',
                               return_value='{"verdict":"reject","reasons":["x"],"next":["y"]}') as cli:
            st, v = pipeline.run_head(Path('.'), task('claude'), 'g', 'e')
        self.assertEqual((st, v['verdict'], cli.call_args.args[0]), ('done', 'reject', 'claude'))

    def test_resolve_codex_finds_winget_exe_when_alias_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp, 'Microsoft', 'WinGet', 'Packages', 'OpenAI.Codex_X', 'codex-x86_64-pc-windows-msvc.exe')
            exe.parent.mkdir(parents=True)
            exe.write_text('')
            with mock.patch.dict('os.environ', {'LOCALAPPDATA': tmp, 'CODEX_BIN': ''}), \
                 mock.patch.object(pipeline.shutil, 'which', return_value=None):
                self.assertEqual(pipeline.resolve_codex(), str(exe))


class CleanupTests(unittest.TestCase):
    def test_relativize_strips_temp_clone_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / 'checkout'
            work.mkdir()
            base = str(work.resolve()).replace('\\', '/')
            text = f'[a.md](file:///{base.lstrip("/")}/tools/a.md#L1) and {base}/tools/b.py'
            self.assertEqual(runner.relativize(text, work), '[a.md](tools/a.md#L1) and tools/b.py')

    def test_code_version_ignores_reports_and_tasks(self):
        tree = ('100644 blob aaa\ttools/ai-collab/runner.py\n'
                '040000 tree bbb\ttools/ai-collab/reports\n040000 tree ccc\ttools/ai-collab/tasks')
        changed = tree.replace('bbb', 'zzz').replace('ccc', 'yyy')
        def fake(t):
            return lambda root, *a, **k: subprocess.CompletedProcess([], 0, t if 'tools/ai-collab/' in a else 'x', '')
        with mock.patch.object(collab, 'git', side_effect=fake(tree)):
            v1 = runner.code_version(Path('.'))
        with mock.patch.object(collab, 'git', side_effect=fake(changed)):
            v2 = runner.code_version(Path('.'))
        self.assertEqual(v1, v2)


class LogStopUpdateTests(unittest.TestCase):
    def test_tee_writes_masked_copy(self):
        buf, log = io.StringIO(), io.StringIO()
        secret = 'github_pat_' + 'L' * 24
        runner.Tee(buf, log).write('hello ' + secret + '\n')
        self.assertIn(secret, buf.getvalue())
        self.assertIn('hello ***', log.getvalue())

    def test_log_dir_override(self):
        with mock.patch.dict('os.environ', {'AI_MEM_LOG_DIR': '/tmp/x-logs'}):
            self.assertEqual(runner.log_dir(), Path('/tmp/x-logs'))

    def test_stop_file_ends_watch(self):
        with tempfile.TemporaryDirectory() as tmp:
            stop = Path(tmp) / status.STOP_FILE
            with mock.patch.object(runner, 'state_path', return_value=Path(tmp) / 'f.json'), \
                 mock.patch.object(runner, 'code_version', return_value='t'), \
                 mock.patch.object(runner, 'sync_root', return_value='a' * 40), \
                 mock.patch.object(runner, 'ready_tasks', return_value=[]), \
                 mock.patch('sys.stdout', new_callable=io.StringIO) as out:
                runner.watch(Path('.'), 120, sleep=lambda s: stop.write_text('x'), max_cycles=5, stop_file=stop)
            self.assertIn('dashboard window closed', out.getvalue())

    def test_code_update_restarts(self):
        with tempfile.TemporaryDirectory() as tmp:
            versions = iter(['old', 'new'])
            with mock.patch.object(runner, 'state_path', return_value=Path(tmp) / 'f.json'), \
                 mock.patch.object(runner, 'code_version', side_effect=lambda r: next(versions)), \
                 mock.patch.object(runner, 'sync_root', return_value='a' * 40), \
                 mock.patch.object(runner, 'ready_tasks', return_value=[]), \
                 mock.patch('sys.stdout', new_callable=io.StringIO):
                with self.assertRaises(runner.CodeUpdated):
                    runner.watch(Path('.'), 120, sleep=lambda s: None, max_cycles=3)

    def test_dashboard_close_writes_stop_request(self):
        import dashboard
        with tempfile.TemporaryDirectory() as tmp:
            server = mock.Mock(bye_at=1.0, last_seen=0.5, seen_client=True)
            with mock.patch.object(dashboard, 'CLOSE_GRACE_SECONDS', 0), \
                 mock.patch('sys.stdout', new_callable=io.StringIO):
                dashboard.watch_viewers(server, 0, Path(tmp))
            self.assertTrue((Path(tmp) / status.STOP_FILE).exists())


if __name__ == '__main__':
    unittest.main()
