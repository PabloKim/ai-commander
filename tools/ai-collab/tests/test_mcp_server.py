"""MCP tool server: discovery, schema checks, allowed-place-only reads, opt-in submit (AI-03)."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import explorer  # noqa: E402
import inbox  # noqa: E402
import mcp_server  # noqa: E402


class McpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.state = base / 'state'
        self.state.mkdir()
        self.disk = base / 'disk'
        (self.disk / 'docs').mkdir(parents=True)
        (self.disk / 'docs' / 'note.txt').write_text('메모 token ghp_' + 'A' * 36, 'utf-8')
        (self.disk / 'bin.dat').write_bytes(b'\0\1\2')
        (base / 'outside.txt').write_text('secret', 'utf-8')
        self.offered = [{'path': str(self.disk), 'label': 'Disk', 'kind': 'external'}]

    def call(self, server, name, args=None, mid=1):
        return server.handle({'jsonrpc': '2.0', 'id': mid, 'method': 'tools/call',
                              'params': {'name': name, 'arguments': args or {}}})

    def grant(self):
        return explorer.grant(self.state, str(self.disk), self.offered)['roots'][0]['id']

    def test_initialize_and_list(self):
        s = mcp_server.Server(self.state)
        init = s.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                         'params': {'protocolVersion': '2025-06-18', 'capabilities': {}}})
        self.assertEqual(init['result']['protocolVersion'], '2025-06-18')
        self.assertIn('tools', init['result']['capabilities'])
        self.assertIsNone(s.handle({'jsonrpc': '2.0', 'method': 'notifications/initialized'}))
        names = [t['name'] for t in s.handle({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})['result']['tools']]
        self.assertEqual(names, ['commander_status', 'recent_requests', 'storage_places', 'list_folder',
                                 'read_text_file', 'local_projects'])     # read-only by default
        self.assertEqual(s.handle({'jsonrpc': '2.0', 'id': 3, 'method': 'nope'})['error']['code'], -32601)

    def test_schema_validation(self):
        s = mcp_server.Server(self.state)
        self.assertEqual(self.call(s, 'list_folder', {})['error']['code'], -32602)
        self.assertEqual(self.call(s, 'recent_requests', {'limit': 'x'})['error']['code'], -32602)
        self.assertEqual(self.call(s, 'recent_requests', {'limit': 99})['error']['code'], -32602)
        self.assertEqual(self.call(s, 'commander_status', {'x': 1})['error']['code'], -32602)
        self.assertEqual(self.call(s, 'submit_task', {'text': 'x', 'head': 'gpt'})['error']['code'], -32602)

    def test_reads_only_inside_allowed_places(self):
        s = mcp_server.Server(self.state)
        self.assertEqual(self.call(s, 'storage_places')['result']['structuredContent']['places'], [])
        denied = self.call(s, 'list_folder', {'root': 'r1'})['result']
        self.assertTrue(denied['isError'])                                # nothing allowed yet
        root = self.grant()
        listing = self.call(s, 'list_folder', {'root': root})['result']['structuredContent']
        self.assertIn('docs', [e['name'] for e in listing['entries']])
        text = self.call(s, 'read_text_file', {'root': root, 'path': 'docs/note.txt'})['result']
        self.assertFalse(text['isError'])
        self.assertIn('메모', text['structuredContent']['text'])
        self.assertNotIn('A' * 36, text['structuredContent']['text'])      # secret masked
        for bad in ('../outside.txt', 'bin.dat', '/etc/passwd'):
            with self.subTest(bad=bad):
                self.assertTrue(self.call(s, 'read_text_file', {'root': root, 'path': bad})['result']['isError'])

    def test_status_and_recent(self):
        (self.state / 'status.json').write_text(json.dumps({'updated': 't', 'runner': {'state': 'idle'}}), 'utf-8')
        inbox.log(self.state, {'kind': 'request', 'request': 'r1', 'text': '키 ghp_' + 'B' * 36, 'head': 'gpt'})
        s = mcp_server.Server(self.state)
        st = self.call(s, 'commander_status')['result']['structuredContent']
        self.assertEqual(st['runner'], {'state': 'idle'})
        rows = self.call(s, 'recent_requests', {'limit': 5})['result']['structuredContent']['entries']
        self.assertEqual(rows[-1]['request'], 'r1')
        self.assertNotIn('B' * 36, rows[-1]['text'])

    def test_submit_opt_in_and_apply_off_by_default(self):
        s = mcp_server.Server(self.state, allow_submit=True)
        self.assertIn('submit_task', [t['name'] for t in
                                      s.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})['result']['tools']])
        out = self.call(s, 'submit_task', {'text': '보고서 요약', 'head': 'gemini', 'verifier': 'gpt', 'apply': True})
        res = out['result']['structuredContent']
        self.assertFalse(res['apply'])                                    # needs --allow-apply too
        meta = json.loads((inbox.inbox_dir(self.state) / res['request'] / 'request.json').read_text('utf-8'))
        self.assertEqual((meta['head'], meta['verifier'], meta['apply'], meta['public']), ('gemini', 'gpt', False, False))
        bad = self.call(s, 'submit_task', {'text': 'x', 'head': 'gpt', 'verifier': 'gpt'})['result']
        self.assertTrue(bad['isError'])                                   # same checks as the dashboard
        s2 = mcp_server.Server(self.state, allow_submit=True, allow_apply=True)
        self.assertTrue(self.call(s2, 'submit_task', {'text': 'y', 'head': 'gpt', 'apply': True})
                        ['result']['structuredContent']['apply'])

    def test_real_stdio_session(self):
        env = dict(os.environ, AI_MEM_RUNNER_STATE=str(self.state))
        msgs = [{'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2024-11-05'}},
                {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
                {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
                {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'storage_places'}}]
        cp = subprocess.run([sys.executable, str(HERE / 'mcp_server.py')], input='\n'.join(json.dumps(m) for m in msgs)
                            + '\nnot json\n', capture_output=True, text=True, encoding='utf-8', env=env, timeout=30)
        replies = [json.loads(x) for x in cp.stdout.splitlines()]
        self.assertEqual([r.get('id') for r in replies], [1, 2, 3, None])
        self.assertEqual(replies[0]['result']['protocolVersion'], '2024-11-05')
        self.assertEqual(replies[3]['error']['code'], -32700)
        self.assertEqual(cp.stderr, '')


if __name__ == '__main__':
    unittest.main()
