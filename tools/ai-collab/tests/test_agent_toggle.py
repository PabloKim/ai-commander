"""AI on/off saves must not corrupt agents.json when two arrive at once (2026-12-07)."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.request

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import dashboard  # noqa: E402


class ToggleRaceTests(unittest.TestCase):
    def test_parallel_toggles_keep_valid_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            server = dashboard.DashboardServer(('127.0.0.1', 0), dashboard.make_handler(state))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                base = f'http://127.0.0.1:{server.server_address[1]}/api/agents'

                def post(member, on):
                    req = urllib.request.Request(base, data=json.dumps({'member': member, 'enabled': on}).encode(),
                                                 headers={'Content-Type': 'application/json',
                                                          'X-Conductor-Token': dashboard.TOKEN}, method='POST')
                    with urllib.request.urlopen(req, timeout=10) as r:
                        self.assertEqual(r.status, 200)

                for rnd in range(5):
                    threads = [threading.Thread(target=post, args=(m, bool(rnd % 2)))
                               for m in ('gpt', 'claude', 'gemini', 'kilo')]
                    for t in threads:
                        t.start()
                    for t in threads:
                        t.join()
                    data = json.loads((state / 'agents.json').read_text('utf-8'))     # always valid JSON
                    self.assertEqual({m: data[m]['enabled'] for m in data},
                                     {m: bool(rnd % 2) for m in ('gpt', 'claude', 'gemini', 'kilo')})
            finally:
                server.shutdown()
                server.server_close()
