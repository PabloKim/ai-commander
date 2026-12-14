"""User-added model providers: fake HTTP and isolated real loopback integration."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import candidates  # noqa: E402
import collab  # noqa: E402
import orchestrator  # noqa: E402
import providers  # noqa: E402

KEY = 'raon-test-key-123456'
MODEL = 'custom/raon/raon-1-mini'



def setUpModule():
    orchestrator.PRIVATE_TASK = False   # runner tests set it per task

class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        for target, attr, kw in ((candidates, 'home', {'return_value': root}),
                                 (candidates.collab, 'local_dir', {'side_effect': lambda *a: root}),
                                 (collab, 'SECRETS_FILE', {'new': root / 'secrets.local.env'})):
            p = mock.patch.object(target, attr, **kw)
            p.start()
            self.addCleanup(p.stop)
        e = mock.patch.dict(os.environ, {}, clear=False)
        e.start()
        self.addCleanup(e.stop)
        os.environ.pop('AIC_KEY_RAON', None)
        self.addCleanup(candidates.sync_custom)   # drop custom/ entries after the temp dir is gone
        self.root = root

    def add(self, fmt='openai', url='https://raon-api.krafton.ai/v1'):
        return providers.save('raon', url, fmt, ['raon-1-mini'], KEY, True)

    def http(self, code=200, data=None):
        seen = []

        def fake(method, url, headers, body, timeout):
            seen.append((method, url, headers, body))
            return code, data or {}, json.dumps(data or {})
        return fake, seen


class SaveTests(Base):
    def test_key_only_in_secrets_file(self):
        self.add()
        stored = (self.root / 'providers.json').read_text('utf-8')
        self.assertNotIn(KEY, stored)
        self.assertIn(f'AIC_KEY_RAON={KEY}', (self.root / 'secrets.local.env').read_text('utf-8'))
        self.assertEqual(providers.listing()[0]['ids'], [MODEL])
        self.assertTrue(providers.listing()[0]['has_key'])
        os.environ.pop('AIC_KEY_RAON')                 # loader reads it back from the file
        self.assertEqual(providers.api_key('raon'), KEY)

    def test_rules(self):
        with self.assertRaises(ValueError):            # RULES 1: free confirmation required
            providers.save('raon', 'https://x.ai/v1', 'openai', ['m'], KEY, False)
        with self.assertRaises(ValueError):            # automatic router alias
            providers.save('or', 'https://x.ai/v1', 'openai', ['openrouter/auto'], KEY, True)
        providers.save('ds', 'https://x.ai/v1', 'openai', ['deepseek-chat'], KEY, True)   # public release: all developers
        with self.assertRaises(ValueError):
            providers.save('raon', 'http://example.com/v1', 'openai', ['m'], KEY, True)
        with self.assertRaises(ValueError):
            providers.save('Raon!', 'https://x.ai/v1', 'openai', ['m'], KEY, True)
        providers.save('local', 'http://localhost:8000/v1', 'openai', ['m'], KEY, True)

    def test_remove_drops_key(self):
        self.add()
        self.assertTrue(providers.remove('raon'))
        self.assertNotIn('AIC_KEY_RAON', (self.root / 'secrets.local.env').read_text('utf-8'))
        self.assertEqual(candidates.custom_models(), [])


class CallTests(Base):
    def test_openai_call_through_candidates(self):
        self.add()
        self.assertIn(MODEL, [m['id'] for m in candidates.kilo_free_models()])
        fake, seen = self.http(data={'model': 'raon-1-mini', 'choices': [{'message': {'content': '답'}}],
                                     'usage': {'prompt_tokens': 3, 'completion_tokens': 1}})
        r = candidates.call(MODEL, '질문', public=True, http=fake)
        self.assertEqual(r['status'], 'done')
        self.assertEqual(Path(r['output_file']).read_text('utf-8'), '답')
        method, url, headers, body = seen[0]
        self.assertEqual(url, 'https://raon-api.krafton.ai/v1/chat/completions')
        self.assertEqual(headers['Authorization'], f'Bearer {KEY}')
        self.assertEqual(body['model'], 'raon-1-mini')

    def test_anthropic_format(self):
        self.add(fmt='anthropic', url='https://raon-api.krafton.ai')
        fake, seen = self.http(data={'model': 'raon-1-mini', 'content': [{'type': 'text', 'text': 'hi'}]})
        r = candidates.call(MODEL, 'q', public=True, http=fake)
        self.assertEqual(r['status'], 'done')
        self.assertEqual(seen[0][1], 'https://raon-api.krafton.ai/v1/messages')
        self.assertEqual(seen[0][2]['x-api-key'], KEY)

    def test_private_task_and_swapped_model_blocked(self):
        self.add()
        fake, seen = self.http(data={'model': 'other', 'choices': [{'message': {'content': 'x'}}]})
        self.assertEqual(candidates.call(MODEL, 'q', public=False, http=fake)['status'], 'blocked')
        self.assertEqual(seen, [])
        self.assertEqual(candidates.call(MODEL, 'q', public=True, http=fake)['status'], 'blocked')

    def test_errors_classified(self):
        self.add()
        for code, status in ((429, 'quota'), (401, 'unauthorized'), (402, 'not_free'), (404, 'model_unavailable')):
            fake, _ = self.http(code=code, data={'error': {'message': 'x'}})
            self.assertEqual(candidates.call(MODEL, 'q', public=True, http=fake)['status'], status)

    def test_unknown_custom_model(self):
        self.assertEqual(candidates.model_problem('custom/none/x')[0], 'blocked')


class ChainTests(Base):
    def test_independent_api_route_without_kilo(self):
        import agent_registry
        self.add()
        (self.root / 'config.json').write_text('{}', 'utf-8')
        member = agent_registry.api_id('raon', 'raon-1-mini')
        tried = []
        def fake(prompt, timeout, model, label):
            tried.append(model)
            return 'ok'
        with mock.patch.object(orchestrator, 'PRIVATE_TASK', False), mock.patch.object(orchestrator, 'kilo_call', side_effect=fake):
            self.assertEqual(orchestrator._ask(self.root, member, '문안'), 'ok')
            self.assertEqual(tried, [MODEL])
            tried.clear()
            self.assertEqual(orchestrator.kilo_chain('문안', 10), 'ok')
            self.assertEqual(tried, [orchestrator.KILO_CHAIN[0]])
        self.assertEqual(orchestrator.model_label(MODEL), 'raon · raon-1-mini')


CATALOG = {
    'openrouter': {'name': 'OpenRouter', 'npm': '@ai-sdk/openai-compatible', 'api': 'https://openrouter.ai/api/v1',
                   'models': {'meta/llama-4:free': {'id': 'meta/llama-4:free', 'name': 'Llama 4', 'cost': {'input': 0, 'output': 0}},
                              'meta/llama-4': {'id': 'meta/llama-4', 'name': 'Llama 4', 'cost': {'input': 1, 'output': 2}},
                              'deepseek/r2:free': {'id': 'deepseek/r2:free', 'name': 'R2', 'cost': {'input': 0, 'output': 0}}}},
    'anthropic': {'name': 'Anthropic', 'npm': '@ai-sdk/anthropic',
                  'models': {'claude-x': {'id': 'claude-x', 'name': 'Claude X', 'cost': {'input': 3, 'output': 15}}}},
    'google': {'name': 'Google', 'npm': '@ai-sdk/google', 'models': {'llama-g': {'id': 'llama-g', 'cost': {}}}},
}


class SearchTests(Base):
    def test_search_free_first_banned_and_sdk_only_skipped(self):
        rs = providers.search('llama', fetch=lambda url: CATALOG)
        self.assertEqual([(r['model'], r['free']) for r in rs], [('meta/llama-4:free', True), ('meta/llama-4', False)])
        self.assertEqual(providers.search('raon', fetch=lambda url: CATALOG)[0]['base_url'], 'https://raon-api.krafton.ai/v1')
        self.assertEqual((rs[0]['name'], rs[0]['base_url'], rs[0]['format']),
                         ('openrouter', 'https://openrouter.ai/api/v1', 'openai'))
        self.assertEqual(providers.search('r2', fetch=lambda url: CATALOG)[0]['model'], 'deepseek/r2:free')
        self.assertEqual([r['model'] for r in providers.search('', fetch=lambda url: CATALOG)],
                         ['meta/llama-4:free', 'deepseek/r2:free', 'raon-1-mini', 'raon-1-mini-preview'])
        a = providers.search('claude', fetch=lambda url: CATALOG)[0]
        self.assertEqual((a['format'], a['base_url']), ('anthropic', 'https://api.anthropic.com'))

    def test_cache_used_offline(self):
        providers.search('llama', fetch=lambda url: CATALOG)
        def down(url):
            raise OSError('offline')
        self.assertTrue(providers.search('llama', fetch=down))
        (self.root / 'models_dev.json').unlink()
        self.assertEqual(providers.search('llama', fetch=down), [])     # offline: only built-in extras
        self.assertTrue(providers.search('raon', fetch=down))


class FreshInstallTests(Base):
    def test_api_registration_does_not_sign_in_kilo(self):
        import accounts
        self.assertEqual(accounts.check('kilo', which=lambda c: None)['state'], 'not_installed')
        self.add()
        row = accounts.check('kilo', which=lambda c: None)
        self.assertEqual(row['state'], 'not_installed')


class PaidTests(Base):
    def test_paid_off_by_default_keeps_rules(self):
        (self.root / 'config.json').write_text('{}', 'utf-8')
        self.add()
        self.assertFalse(collab.paid_custom_ready())
        self.assertNotIn('kilo', collab.heads())
        with self.assertRaises(ValueError):                    # paid service needs the switch
            providers.save('paid', 'https://x.ai/v1', 'openai', ['m'], KEY, False)
        orchestrator.PRIVATE_TASK = True
        try:
            with self.assertRaises(collab.Blocked):
                orchestrator.kilo_chain('q', 10)
        finally:
            orchestrator.PRIVATE_TASK = False

    def test_paid_on_allows_private_and_head(self):
        (self.root / 'config.json').write_text(json.dumps({'command': ['kilo'] + candidates.RECOMMENDED_ARGS}), 'utf-8')
        candidates.set_paid_allowed(True)
        providers.save('paid', 'https://x.ai/v1', 'openai', ['m1'], KEY, False)
        self.assertIn('kilo', collab.heads())
        roles = collab.validate_roles({'roles': {'head': 'kilo', 'verifier': 'gpt'}, 'public': False, 'agent': 'gemini'})
        self.assertIn('kilo', roles['workers'])
        tried = []
        orchestrator.PRIVATE_TASK = True
        try:
            with mock.patch.object(orchestrator, 'kilo_call', side_effect=lambda p, t, model, label: tried.append(model) or 'ok'):
                orchestrator.kilo_chain('q', 10)
        finally:
            orchestrator.PRIVATE_TASK = False
        self.assertEqual(tried, ['custom/paid/m1'])            # never the Kilo free models


class AccountCacheTests(Base):
    def test_cache_stale_after_kilo_setup(self):
        import accounts
        import time as _t
        accounts.check_all(self.root, which=lambda c: None)
        self.assertFalse(accounts.cached(self.root)['stale'])
        cfg = self.root / 'config.json'
        cfg.write_text('{}', 'utf-8')
        os.utime(cfg, (_t.time() + 5, _t.time() + 5))
        self.assertTrue(accounts.cached(self.root)['stale'])


class WindowsOutputTests(unittest.TestCase):
    def test_cp949_decoded(self):
        raw = "'node'은(는) 내부 또는 외부 명령".encode('cp949')
        # This fixture simulates Korean Windows, not the CI host's English code page.
        with mock.patch('locale.getpreferredencoding', return_value='cp949'):
            self.assertIn('내부', collab.decode_output(raw))

    def test_node_missing_reported(self):
        import accounts
        import subprocess as sp

        def run(argv, **kw):
            return sp.CompletedProcess(argv, 1, b'', "'node'은(는) 내부 또는 외부 명령".encode('cp949'))
        row = accounts.check('kilo', runner=run, which=lambda c: '/x/kilo.cmd')
        self.assertIn('Node.js', row['detail'])


class ProbeTests(Base):
    def test_probe_ok_marks_connected(self):
        import accounts
        state = self.root / 'state'
        accounts.check_all(state, which=lambda c: '/x/' + c,
                           runner=lambda a, **k: __import__('subprocess').CompletedProcess(a, 0, b'1.0', b''))
        row = next(r for r in accounts.cached(state)['members'] if r['member'] == 'gemini')
        self.assertEqual(row['state'], 'unknown')
        accounts.note_probe(state, 'gemini', {'ok': True})
        row = next(r for r in accounts.cached(state)['members'] if r['member'] == 'gemini')
        self.assertEqual(row['state'], 'connected')


class ConnectionDisplayTests(Base):
    def test_dynamic_connection_names(self):
        from dashboard import free_ai_name
        direct = {'name': 'new-vendor', 'has_key': True, 'models': ['m-1'],
                  'display_name': 'New Vendor', 'model_names': {'m-1': 'Model One'},
                  'route_kind': 'direct'}
        gateway = {'name': 'new-router', 'has_key': True, 'models': ['x/a', 'y/b'],
                   'display_name': 'New Router', 'route_kind': 'gateway'}
        unknown = {'name': 'other', 'has_key': True, 'models': ['v3']}
        models = [{'id': f"custom/{p['name']}/{m}"}
                  for p in (direct, gateway, unknown) for m in p['models']]
        self.assertEqual(free_ai_name('', models, 'CLI-X', [direct, gateway]),
                         'CLI-X / Model One / New Router')
        self.assertEqual(free_ai_name('custom/new-router/y/b', models, 'CLI-X', [direct, gateway]),
                         'New Router / CLI-X / Model One')
        self.assertEqual(free_ai_name('', models, None, [unknown]), 'other · v3')
        self.assertEqual(free_ai_name('', [], None, [direct]), '미연결')
        self.assertEqual(free_ai_name('', models, None, [{**direct, 'has_key': False}]), '미연결')
        self.assertEqual(free_ai_name('', models, None, [{**gateway, 'display_name': 'Renamed'}]),
                         'Renamed')

    def test_display_metadata_survives_update_and_prunes_removed_models(self):
        p = providers.save('raon', 'https://example.com/v1', 'openai', ['m1', 'm2'],
                           KEY, True, display_name='Example', model_names={'m1': 'One', 'm2': 'Two'},
                           route_kind='gateway')
        self.assertEqual(p['display_name'], 'Example')
        self.assertEqual(p['route_kind'], 'gateway')
        self.assertEqual(p['model_names'], {'m1': 'One', 'm2': 'Two'})
        p = providers.save('raon', 'https://example.com/v1', 'openai', ['m2', 'm3'], '', True)
        self.assertEqual(p['display_name'], 'Example')
        self.assertEqual(p['route_kind'], 'gateway')
        self.assertEqual(p['model_names'], {'m2': 'Two', 'm3': 'm3'})
        self.assertTrue(providers.remove('raon'))
        self.assertEqual(providers.listing(), [])


class IndependentAgentEngineTests(Base):
    def test_roles_and_private_permission(self):
        import agent_registry
        self.add()
        member = agent_registry.api_id('raon', 'raon-1-mini')
        self.assertIn(member, collab.validate_roles({'roles': {'head': 'gpt'}, 'public': True, 'agent': 'gemini'})['workers'])
        self.assertNotIn(member, collab.validate_roles({'roles': {'head': 'gpt'}, 'public': False, 'agent': 'gemini'})['workers'])
        with mock.patch.object(orchestrator, 'PRIVATE_TASK', True), mock.patch.object(orchestrator, 'kilo_call') as call:
            with self.assertRaises(collab.Blocked):
                orchestrator._ask(self.root, member, 'private')
            call.assert_not_called()
        candidates.set_paid_allowed(True)
        roles = collab.validate_roles({'roles': {'head': member}, 'public': False, 'agent': 'gemini'})
        self.assertIn(member, roles['workers'])
        self.assertNotIn('kilo', roles['workers'])
        with mock.patch.object(orchestrator, 'PRIVATE_TASK', True), mock.patch.object(orchestrator, 'kilo_call', return_value='ok') as call:
            self.assertEqual(orchestrator.upper_ask(self.root, member, 'private'), 'ok')
            self.assertEqual(call.call_args.kwargs['model'], MODEL)

    def test_removed_agent_never_calls_another_model(self):
        import agent_registry
        self.add()
        member = agent_registry.api_id('raon', 'raon-1-mini')
        providers.remove('raon')
        with mock.patch.object(orchestrator, 'PRIVATE_TASK', False), mock.patch.object(orchestrator, 'kilo_call') as call:
            with self.assertRaises(collab.Blocked):
                orchestrator._ask(self.root, member, 'q')
            call.assert_not_called()

    def test_paid_revocation_blocks_http(self):
        candidates.set_paid_allowed(True)
        providers.save('raon', 'https://example.com/v1', 'openai', ['raon-1-mini'], KEY, False)
        candidates.set_paid_allowed(False)
        fake, seen = self.http()
        self.assertEqual(candidates.call(MODEL, 'q', public=True, http=fake)['status'], 'not_free')
        self.assertEqual(seen, [])

    def test_parallel_models_have_separate_outputs(self):
        from concurrent.futures import ThreadPoolExecutor
        providers.save('raon', 'https://example.com/v1', 'openai', ['m1', 'm2'], KEY, True)
        def fake(method, url, headers, body, timeout):
            m = body['model']
            d = {'model': m, 'choices': [{'message': {'content': m}}], 'usage': {'prompt_tokens': 3, 'completion_tokens': 2}}
            return 200, d, json.dumps(d)
        def invoke(m):
            return candidates.call('custom/raon/' + m, 'q', public=True, http=fake)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(invoke, ['m1', 'm2']))
        self.assertEqual([r['status'] for r in results], ['done', 'done'])
        self.assertNotEqual(results[0]['output_file'], results[1]['output_file'])
        self.assertEqual([Path(r['output_file']).read_text('utf-8') for r in results], ['m1', 'm2'])
        import dashboard, agent_registry
        usage, limits = dashboard.api_usage(agent_registry.catalog())
        for m in ('m1', 'm2'):
            u = usage[agent_registry.api_id('raon', m)]
            self.assertEqual((u['calls'], u['tokens_in'], u['tokens_out']), (1, 3, 2))
            self.assertEqual(limits[agent_registry.api_id('raon', m)]['windows'][0]['used'], 2)

    def test_shared_service_budget_reserves_inflight_call(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        providers.save('raon', 'https://example.com/v1', 'openai', ['m1', 'm2'], KEY, True, 2)
        entered, release = threading.Event(), threading.Event()
        def fake(method, url, headers, body, timeout):
            entered.set()
            if not release.wait(5):
                raise TimeoutError('test wait')
            return 200, {'model': 'm1', 'choices': [{'message': {'content': 'ok'}}]}, ''
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(candidates.call, 'custom/raon/m1', 'q', True, http=fake)
            try:
                self.assertTrue(entered.wait(5))
                second = candidates.call('custom/raon/m2', 'q', public=True, http=fake)
                self.assertEqual(second['status'], 'quota')
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5)['status'], 'done')

    def test_api_only_head_and_independent_usage(self):
        import dashboard, agent_registry, accounts, quota
        self.add()
        candidates.set_paid_allowed(True)
        member = agent_registry.api_id('raon', 'raon-1-mini')
        state = self.root / 'state'
        state.mkdir()
        candidates.note_call(MODEL, 'done', tokens_in=5, tokens_out=2)
        candidates.note_call('gemapi/flash', 'done')
        candidates.note_call(orchestrator.KILO_CHAIN[0], 'done')
        with mock.patch.object(accounts, 'available_cli_members', return_value=()):
            d = dashboard.insights(state)
        self.assertEqual(d['upper_members'], [member])
        self.assertEqual(d['today'][member]['calls'], 1)
        self.assertEqual(d['today'][member]['tokens_in'], 5)
        self.assertEqual(quota.kilo_entry()['windows'][0]['used'], 1)
        self.assertIsNone(orchestrator.backup_upper(member, {member: True}))

    def test_real_loopback_parallel_agent_calls_and_usage(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        import agent_registry
        import dashboard
        seen = []
        barrier = threading.Barrier(2)
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                model = body['model']
                seen.append((self.path, model))
                barrier.wait(timeout=10)
                data = json.dumps({'model': model, 'choices': [{'message': {'content': 'answer-' + model}}],
                                   'usage': {'prompt_tokens': 3, 'completion_tokens': 2}}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            def log_message(self, *args): pass
        with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                providers.save('raon', f'http://127.0.0.1:{server.server_port}/v1', 'openai',
                               ['m1', 'm2'], KEY, True, 20)
                plan = {'subtasks': [{'id': 'S' + str(i), 'assignee': agent_registry.api_id('raon', m),
                                      'instruction': 'public synthetic task', 'title': 'test'}
                                     for i, m in enumerate(('m1', 'm2'), 1)]}
                with mock.patch.object(orchestrator, 'PRIVATE_TASK', False), mock.patch.object(orchestrator, 'SHARE_FILES', {}):
                    result = orchestrator.run_subtasks(self.root, {'id': 'LOOPBACK', 'goal': 'test', 'public': True}, plan)
                self.assertEqual([result[k]['text'] for k in ('S1', 'S2')], ['answer-m1', 'answer-m2'])
                self.assertCountEqual(seen, [('/v1/chat/completions', 'm1'), ('/v1/chat/completions', 'm2')])
                usage, _ = dashboard.api_usage(agent_registry.catalog())
                for m in ('m1', 'm2'):
                    u = usage[agent_registry.api_id('raon', m)]
                    self.assertEqual((u['calls'], u['tokens_in'], u['tokens_out']), (1, 3, 2))
            finally:
                server.shutdown()
                thread.join(5)

    def test_permission_revoked_after_registry_check(self):
        import agent_registry
        self.add()
        candidates.set_paid_allowed(True)
        member = agent_registry.api_id('raon', 'raon-1-mini')
        original = candidates.call
        def revoked(*args, **kwargs):
            candidates.set_paid_allowed(False)
            return original(*args, **kwargs)
        with mock.patch.object(candidates, 'call', side_effect=revoked), mock.patch.object(providers, '_http') as http, mock.patch.object(orchestrator, 'PRIVATE_TASK', True):
            with self.assertRaises(collab.Blocked):
                orchestrator.upper_ask(self.root, member, 'synthetic private task')
            http.assert_not_called()

    def test_provider_reservation_visible_across_processes(self):
        import subprocess
        import threading
        from concurrent.futures import ThreadPoolExecutor
        providers.save('raon', 'https://example.invalid/v1', 'openai', ['m1', 'm2'], KEY, True, 2)
        entered, release = threading.Event(), threading.Event()
        def fake(method, url, headers, body, timeout):
            entered.set()
            if not release.wait(15):
                raise TimeoutError('test wait')
            return 200, {'model': 'm1', 'choices': [{'message': {'content': 'ok'}}]}, ''
        script = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import candidates, collab, providers
root = Path(sys.argv[2])
candidates.home = lambda: root
collab.SECRETS_FILE = root / 'secrets.local.env'
def no_http(*args): raise AssertionError('second process must not call HTTP')
print(json.dumps(candidates.call('custom/raon/m2', 'synthetic', public=True, http=no_http)))
"""
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(candidates.call, 'custom/raon/m1', 'q', True, http=fake)
            try:
                self.assertTrue(entered.wait(5))
                cp = subprocess.run([sys.executable, '-c', script, str(Path(candidates.__file__).parent),
                                     str(self.root)], capture_output=True, text=True, timeout=10, check=True)
                self.assertEqual(json.loads(cp.stdout)['status'], 'quota')
            finally:
                release.set()
            self.assertEqual(first.result(timeout=10)['status'], 'done')

    def test_parallel_limit_updates_schema_and_default(self):
        try:
            self.assertEqual(orchestrator.configure_parallel({'_parallel_limit': 8}), 8)
            self.assertEqual(orchestrator.PLAN_SCHEMA['properties']['subtasks']['maxItems'], 8)
            self.assertEqual(orchestrator.REVIEW_SCHEMA['properties']['redo']['maxItems'], 8)
        finally:
            orchestrator.configure_parallel({})
        self.assertEqual(orchestrator.MAX_SUBTASKS, 4)


if __name__ == '__main__':
    unittest.main()
