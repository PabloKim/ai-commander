"""Left explorer: default deny, offered places only, read-only, no escape (PERM-01..04)."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import dashboard  # noqa: E402
import explorer  # noqa: E402


class ExplorerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.state = base / 'state'
        self.disk = base / 'disk'
        self.outside = base / 'outside'
        for d in (self.state, self.disk / 'sub', self.outside):
            d.mkdir(parents=True)
        (self.disk / 'a.txt').write_text('hello', 'utf-8')
        (self.disk / 'sub' / 'b.md').write_text('# b', 'utf-8')
        (self.disk / '.hidden').write_text('x', 'utf-8')
        (self.outside / 'secret.txt').write_text('no', 'utf-8')
        self.offered = [{'path': str(self.disk), 'label': 'Disk', 'kind': 'external'}]

    def granted(self):
        cfg = explorer.grant(self.state, str(self.disk), self.offered)
        return cfg['roots'][0]['id']

    def test_default_deny_nothing_browsable(self):
        self.assertEqual(explorer.load(self.state), {'roots': []})
        items = explorer.view(self.state, self.offered)['items']
        self.assertIsNone(items[0]['root'])
        with self.assertRaises(explorer.Denied):
            explorer.list_dir(self.state, 'r1', '')

    def test_only_offered_places_can_be_allowed(self):
        with self.assertRaises(explorer.Denied):
            explorer.grant(self.state, str(self.outside), self.offered)
        with self.assertRaises(explorer.Denied):
            explorer.grant(self.state, '', self.offered)
        rid = self.granted()
        self.assertEqual(explorer.grant(self.state, str(self.disk), self.offered)['roots'][0]['id'], rid)
        root = explorer.load(self.state)['roots'][0]
        self.assertEqual((root['read'], root['write']), (True, False))

    def test_list_sorted_hidden_skipped(self):
        rid = self.granted()
        data = explorer.list_dir(self.state, rid, '')
        self.assertEqual([e['name'] for e in data['entries']], ['sub', 'a.txt'])
        self.assertEqual(data['skipped'], 1)
        self.assertEqual(explorer.list_dir(self.state, rid, 'sub')['entries'][0]['name'], 'b.md')

    def test_traversal_and_bad_syntax_blocked(self):
        rid = self.granted()
        for bad in ('..', 'sub/../..', '/etc', 'C:/x', 'sub\\..\\..', 'a\x00b', '-x', 'file:ads'):
            with self.subTest(bad=bad), self.assertRaises(explorer.Denied):
                explorer.list_dir(self.state, rid, bad)

    @unittest.skipIf(os.name == 'nt', 'symlink creation needs privileges on Windows')
    def test_symlink_escape_hidden_and_blocked(self):
        rid = self.granted()
        os.symlink(self.outside, self.disk / 'link_out')
        os.symlink(self.disk / 'sub', self.disk / 'link_in')
        names = [e['name'] for e in explorer.list_dir(self.state, rid, '')['entries']]
        self.assertNotIn('link_out', names)
        self.assertIn('link_in', names)
        with self.assertRaises(explorer.Denied):
            explorer.list_dir(self.state, rid, 'link_out')
        with self.assertRaises(explorer.Denied):
            explorer.open_file(self.state, rid, 'link_out/secret.txt')

    def test_open_file_limits(self):
        rid = self.granted()
        self.assertEqual(explorer.open_file(self.state, rid, 'a.txt').read_text('utf-8'), 'hello')
        for bad in ('', 'sub'):
            with self.subTest(bad=bad), self.assertRaises(explorer.Denied):
                explorer.open_file(self.state, rid, bad)
        with mock.patch.object(explorer, 'MAX_DOWNLOAD', 3), self.assertRaises(explorer.Denied):
            explorer.open_file(self.state, rid, 'a.txt')

    def test_ticket_single_use_and_expiry(self):
        rid = self.granted()
        key = explorer.ticket(self.state, rid, 'a.txt')
        self.assertEqual(explorer.redeem(self.state, key).name, 'a.txt')
        with self.assertRaises(explorer.Denied):
            explorer.redeem(self.state, key)
        key = explorer.ticket(self.state, rid, 'a.txt')
        with mock.patch.object(explorer.time, 'monotonic', return_value=explorer.time.monotonic() + 999):
            with self.assertRaises(explorer.Denied):
                explorer.redeem(self.state, key)
        key = explorer.ticket(self.state, rid, 'a.txt')
        explorer.revoke(self.state, rid)  # revoked after issue: refused on use
        with self.assertRaises(explorer.Denied):
            explorer.redeem(self.state, key)
        with self.assertRaises(explorer.Denied):
            explorer.ticket(self.state, rid, 'a.txt')

    def test_revoke_and_removed_device(self):
        rid = self.granted()
        # Device removed: the root stays listed as missing and browsing is refused, not crashing.
        moved = self.disk.with_name('gone')
        self.disk.rename(moved)
        items = explorer.view(self.state, [])['items']
        self.assertEqual((items[0]['root'], items[0]['missing']), (rid, True))
        with self.assertRaises(explorer.Denied):
            explorer.list_dir(self.state, rid, '')
        moved.rename(self.disk)
        self.assertEqual(explorer.list_dir(self.state, rid, '')['entries'][0]['name'], 'sub')
        explorer.revoke(self.state, rid)
        with self.assertRaises(explorer.Denied):
            explorer.list_dir(self.state, rid, '')
        with self.assertRaises(explorer.Denied):
            explorer.revoke(self.state, rid)

    def test_new_device_not_allowed_automatically(self):
        self.granted()
        extra = self.outside
        items = explorer.view(self.state, self.offered + [{'path': str(extra), 'label': 'USB',
                                                           'kind': 'removable'}])['items']
        usb = [i for i in items if i['label'] == 'USB'][0]
        self.assertIsNone(usb['root'])

    def test_candidates_never_crash(self):
        for c in explorer.candidates():
            self.assertIn('path', c)
            self.assertIn(c['kind'], ('documents', 'local', 'removable', 'network', 'optical',
                                      'ram', 'other', 'external'))


class ExplorerHttpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / 'state'
        self.disk = Path(tmp.name) / 'disk'
        self.state.mkdir()
        self.disk.mkdir()
        (self.disk / '한글 파일.txt').write_text('내용', 'utf-8')
        offered = [{'path': str(self.disk), 'label': 'Disk', 'kind': 'external'}]
        patch = mock.patch.object(explorer, 'candidates', return_value=offered)
        patch.start()
        self.addCleanup(patch.stop)
        self.server = dashboard.DashboardServer(('127.0.0.1', 0), dashboard.make_handler(self.state))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f'http://127.0.0.1:{self.server.server_address[1]}'

    def call(self, path, data=None, token=True, host=None):
        headers = {'Content-Type': 'application/json'}
        if token:
            headers['X-Conductor-Token'] = dashboard.TOKEN
        if host:
            headers['Host'] = host
        req = urllib.request.Request(self.base + path, headers=headers,
                                     data=None if data is None else json.dumps(data).encode(),
                                     method='GET' if data is None else 'POST')
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                body = r.read()
                return r.status, (json.loads(body) if 'json' in r.headers['Content-Type'] else body)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b'{}')

    def test_requires_token_and_local_origin(self):
        self.assertEqual(self.call('/api/explorer', token=False)[0], 403)
        self.assertEqual(self.call('/api/explorer', host='evil.example')[0], 403)
        self.assertEqual(self.call('/api/explorer', {'op': 'grant', 'path': str(self.disk)}, token=False)[0], 403)

    def test_grant_list_download_revoke(self):
        code, view = self.call('/api/explorer')
        self.assertEqual((code, view['items'][0]['root']), (200, None))
        self.assertEqual(self.call('/api/explorer', {'op': 'grant', 'path': '/etc'})[0], 400)
        code, view = self.call('/api/explorer', {'op': 'grant', 'path': str(self.disk)})
        rid = view['items'][0]['root']
        self.assertTrue(rid)
        code, listing = self.call('/api/explorer/list?root=' + rid)
        self.assertEqual(listing['entries'][0]['name'], '한글 파일.txt')
        code, t = self.call('/api/explorer', {'op': 'ticket', 'root': rid, 'path': '한글 파일.txt'})
        self.assertEqual(code, 200)
        with urllib.request.urlopen(self.base + t['url'], timeout=5) as r:
            self.assertEqual(r.read().decode('utf-8'), '내용')
            self.assertIn(urllib.parse.quote('한글 파일.txt'), r.headers['Content-Disposition'])
        with self.assertRaises(urllib.error.HTTPError):  # single use
            urllib.request.urlopen(self.base + t['url'], timeout=5)
        self.assertEqual(self.call('/api/explorer', {'op': 'ticket', 'root': rid, 'path': '..'})[0], 400)
        self.assertEqual(self.call('/api/explorer', {'op': 'ticket', 'root': rid, 'path': 'x'},
                                   token=False)[0], 403)
        self.assertEqual(self.call('/api/explorer/list?root=' + rid + '&path=..')[0], 400)
        self.assertEqual(self.call('/api/explorer', {'op': 'revoke', 'root': rid})[0], 200)
        self.assertEqual(self.call('/api/explorer/list?root=' + rid)[0], 400)


class LayoutTests(unittest.TestCase):
    """UI-01~07 layout keeps every existing element; order: explorer | monitoring, conversation, input."""
    EXISTING = ('navBtn', 'statusDot', 'statusLine', 'metaLine', 'setBtn', 'setPanel', 'setClose', 'themeSeg',
                'projNav', 'ghState', 'projList', 'projRefresh', 'headSeg', 'verSeg', 'costHint', 'composer', 'orderAis',
                'target', 'editOf', 'input', 'att', 'attachBtn', 'file', 'send', 'err', 'results', 'monTitle',
                'monTime', 'phase', 'flow', 'edges', 'rows', 'liveBox', 'detail', 'aiStats', 'stepModal',
                'deliverChk', 'fmtSel', 'publicChk', 'applyChk', 'ruleModal')

    def test_existing_elements_kept_and_layout_order(self):
        page = (HERE / 'dashboard.html').read_text('utf-8')
        for i in self.EXISTING:
            self.assertEqual(page.count(f' id="{i}"'), 1, i)
        order = [page.index(f' id="{i}"') for i in ('projNav', 'exTree', 'recent', 'setBtn', 'navSplit',
                                                     'statusLine', 'headSeg', 'setPanel', 'detail', 'monPane', 'flow',
                                                     'paneSplit', 'results', 'input', 'send')]
        self.assertEqual(order, sorted(order))
        self.assertNotIn('<div class="wrap">', page)
        # 2026-12-09: no panel numbers or titles; failed tasks, AI usage and the log live in settings;
        # the conversation has no folding rows, AI steps open in their own window.
        for n in ('①', '②', '③'):
            self.assertNotIn(f'<span class="n">{n}</span>', page)
        mon = page[page.index(' id="monPane"'):page.index(' id="paneSplit"')]
        self.assertNotIn('id="lane"', mon)
        self.assertNotIn('id="detail"', mon)
        self.assertIn('function openSteps(', page)
        self.assertIn('function idleFlow(', page)
        self.assertNotIn('function exSteps(', page)


if __name__ == '__main__':
    unittest.main()
