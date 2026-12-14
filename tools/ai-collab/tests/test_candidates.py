"""Free fallback candidate adapter (stage 3: mock only, no network, no real CLI)."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import candidates  # noqa: E402

MODEL = 'nvidia/nemotron-3-ultra-550b-a55b:free'
CMD = ['kilo'] + candidates.RECOMMENDED_ARGS


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        p = mock.patch.object(candidates, 'home', return_value=root)
        p.start()
        self.addCleanup(p.stop)
        q = mock.patch.object(candidates.collab, 'local_dir', side_effect=lambda *a: root)
        q.start()
        self.addCleanup(q.stop)
        self.root = root
        self.config({'command': CMD})

    def config(self, data):
        (self.root / 'config.json').write_text(json.dumps(data), 'utf-8')

    def fake(self, stdout='답변', stderr='', rc=0):
        calls = []

        def run(cmd, **kw):
            calls.append((cmd, kw))
            return subprocess.CompletedProcess(cmd, rc, stdout, stderr)
        return run, calls


class PolicyTests(Base):
    def test_model_rules(self):
        self.assertIsNone(candidates.model_problem(MODEL))
        for bad, status in (('', 'blocked'), ('kilo/auto', 'blocked'), ('deepseek/deepseek-r1:free', 'blocked'),
                            ('qwen/qwen3-coder:free', 'blocked'), ('lg/exaone-4:free', 'blocked'),
                            ('nvidia/nemotron-3-ultra-550b-a55b', 'not_free'), ('mistral/x:free', 'blocked')):
            self.assertEqual(candidates.model_problem(bad)[0], status, bad)

    def test_command_rules(self):
        self.assertIsNone(candidates.command_problem(CMD))
        self.assertIn('설정', candidates.command_problem(None))
        self.assertIn('{model}', candidates.command_problem(['kilo', 'run', '{prompt}']))
        self.assertIn('금지', candidates.command_problem(CMD + ['--auto']))

    def test_private_or_secret_prompt_refused(self):
        run, calls = self.fake()
        self.assertEqual(candidates.call(MODEL, 'hello', public=False, runner=run)['status'], 'blocked')
        r = candidates.call(MODEL, 'api_key = "abcdefghijklmnop"', public=True, runner=run)
        self.assertEqual(r['status'], 'blocked')
        self.assertEqual(calls, [])

    def test_unconfirmed_command_blocks(self):
        self.config({})
        run, calls = self.fake()
        r = candidates.call(MODEL, 'hello', public=True, runner=run)
        self.assertEqual(r['status'], 'blocked')
        self.assertEqual(calls, [])


class CallTests(Base):
    def test_success_runs_in_temp_dir_with_model_pinned_and_no_keys(self):
        events = [{'type': 'step_start', 'part': {'providerID': 'kilo', 'modelID': MODEL}},
                  {'type': 'text', 'part': {'type': 'text', 'text': '좋은 '}},
                  {'type': 'text', 'part': {'type': 'text', 'text': '답'}},
                  {'type': 'step_finish', 'part': {'tokens': {'input': 10, 'output': 4}, 'cost': 0}}]
        run, calls = self.fake('\n'.join(json.dumps(e) for e in events), 'INFO service=default policy loaded')
        with mock.patch.dict(candidates.os.environ, {'OPENAI_API_KEY': 'x', 'PATH': '/bin'}):
            r = candidates.call(MODEL, '질문', public=True, files={'files/a.py': 'x=1'}, runner=run)
        self.assertEqual(r['status'], 'done')
        cmd, kw = calls[0]
        self.assertIn('kilo/' + MODEL, cmd)
        self.assertNotIn('--auto', cmd)
        self.assertEqual(cmd[cmd.index('--dir') + 1], kw['cwd'].__str__())
        self.assertNotIn('OPENAI_API_KEY', kw['env'])
        self.assertEqual(r['tokens_in'], 10)
        self.assertEqual(Path(r['output_file']).read_text('utf-8'), '좋은 답')
        msg = cmd[cmd.index('run') + 1]
        self.assertIn('--- files/a.py ---', msg)          # public input inlined
        self.assertIn('x=1', msg)

    def test_cost_means_not_free_and_error_event_classified(self):
        ev = [{'type': 'text', 'part': {'type': 'text', 'text': 'x'}},
              {'type': 'step_finish', 'part': {'cost': 0.002}}]
        run, _ = self.fake('\n'.join(json.dumps(e) for e in ev))
        self.assertEqual(candidates.call(MODEL, 'q', public=True, runner=run)['status'], 'not_free')
        ev = [{'type': 'error', 'error': {'message': 'Rate limit exceeded for free models'}}]
        run, _ = self.fake(json.dumps(ev[0]))
        self.assertEqual(candidates.call(MODEL, 'q', public=True, runner=run)['status'], 'quota')

    def test_setup_writes_confirmed_command(self):
        with mock.patch('sys.stdout'):
            candidates.main(['setup', '--kilo', r'D:\GitHub\AI-Mem\.ai-commander\kilo-cli\kilo.exe'])
        cmd = json.loads((self.root / 'config.json').read_text('utf-8'))['command']
        self.assertIsNone(candidates.command_problem(cmd))
        self.assertIn('{prompt}', cmd)
        self.assertNotIn('-f', cmd)

    def test_swapped_model_fails_closed(self):
        run, _ = self.fake('{"result": "x", "model": "qwen/qwen3"}')
        self.assertEqual(candidates.call(MODEL, 'q', public=True, runner=run)['status'], 'blocked')

    def test_error_classification(self):
        for stderr, status in (('HTTP 429 Rate limit exceeded for free models', 'quota'),
                               ('Error: insufficient credits, please add billing', 'not_free'),
                               ('401 Unauthorized: not logged in', 'unauthorized'),
                               ('model not found', 'model_unavailable'),
                               ('requires data collection to be allowed', 'policy_block')):
            run, _ = self.fake('', stderr, 1)
            self.assertEqual(candidates.call(MODEL, 'q', public=True, runner=run)['status'], status, stderr)

    def test_timeout(self):
        def run(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, 1)
        self.assertEqual(candidates.call(MODEL, 'q', public=True, runner=run)['status'], 'timeout')

    def test_hourly_budget_stops_calls(self):
        budget = candidates.hourly_budget(MODEL)
        self.assertEqual(budget, 150)
        for _ in range(budget):
            candidates.note_call(MODEL, 'done')
        run, calls = self.fake()
        self.assertEqual(candidates.call(MODEL, 'q', public=True, runner=run)['status'], 'quota')
        self.assertEqual(calls, [])

    def test_file_outside_workspace_refused(self):
        run, calls = self.fake()
        r = candidates.call(MODEL, 'q', public=True, files={'../evil.txt': 'x'}, runner=run)
        self.assertEqual(r['status'], 'blocked')


class BenchTests(Base):
    def test_bench_tasks_are_public_and_scored(self):
        tasks = json.loads(candidates.BENCH_FILE.read_text('utf-8'))
        self.assertGreaterEqual(len(tasks), 5)
        run, calls = self.fake('os.replace 교체 중 대시보드가 읽고 있어 잠금. 재시도로 해결')
        rows = candidates.bench(MODEL, runner=run)
        self.assertEqual(len(rows), len(tasks))
        self.assertEqual(rows[0]['requirements_covered'], '3/3')

    def test_bench_stops_on_quota(self):
        run, calls = self.fake('', '429 rate limit', 1)
        rows = candidates.bench(MODEL, runner=run)
        self.assertEqual(len(rows), 1)

    def test_check_saves_help(self):
        run, _ = self.fake('Usage: kilo run ...')
        out = candidates.check(which=lambda exe: '/usr/bin/kilo', runner=run)
        self.assertTrue(out['installed'])
        self.assertIn('Usage', (self.root / 'cli_help.txt').read_text('utf-8'))

    def test_windows_ps1_shim_is_replaced_by_the_cmd_next_to_it(self):
        npm = self.root / 'npm'
        npm.mkdir()
        for name in ('kilo.ps1', 'kilo.cmd', 'kilo'):
            (npm / name).write_text('', 'utf-8')
        ps1 = str(npm / 'kilo.ps1')
        self.assertEqual(candidates.launcher(ps1), str(npm / 'kilo.cmd'))
        self.assertEqual(candidates.launcher(str(npm / 'kilo.cmd')), str(npm / 'kilo.cmd'))
        candidates.main(['setup', '--kilo', ps1])
        saved = json.loads((self.root / 'config.json').read_text('utf-8'))['command'][0]
        self.assertEqual(saved, str(npm / 'kilo.cmd'))
        (self.root / 'config.json').write_text(json.dumps({'command': [ps1, 'run', '{prompt}', '-m', '{model}']}), 'utf-8')
        self.assertEqual(candidates.load_config()['command'][0], str(npm / 'kilo.cmd'))   # old config


if __name__ == '__main__':
    unittest.main()
