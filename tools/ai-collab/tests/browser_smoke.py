"""Isolated real Chromium smoke test; no external AI, credentials or operating data."""
import json
import sys
import tempfile
import threading
from pathlib import Path
from unittest import mock
from playwright.sync_api import sync_playwright, expect

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import accounts
import agent_registry
import candidates
import collab
import dashboard
import providers
import status


def main():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        state = root / 'state'
        state.mkdir()
        with mock.patch.object(candidates, 'home', return_value=root), \
             mock.patch.object(collab, 'local_dir', side_effect=lambda *a: root), \
             mock.patch.object(collab, 'SECRETS_FILE', root / 'secrets.local.env'), \
             mock.patch.object(accounts, 'available_cli_members', return_value=()), \
             mock.patch.object(providers, 'search', return_value=[]):
            board = status.StatusBoard(root, publish=False, directory=state)
            board.runner_state('idle')
            board.flush(force=True)
            server = dashboard.DashboardServer(('127.0.0.1', 0), dashboard.make_handler(state))
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}'
                with sync_playwright() as p:
                    browser = p.chromium.launch()
                    page = browser.new_page(viewport={'width': 1440, 'height': 900})
                    errors = []
                    page.on('pageerror', lambda e: errors.append(str(e)))
                    # Keep unrelated setup/search/account endpoints from invoking host tools.
                    core = ('/api/status', '/api/history', '/api/insights', '/api/conversation',
                            '/api/agents', '/api/providers', '/api/ui', '/api/page-version', '/api/ping')
                    def route(r):
                        from urllib.parse import urlsplit
                        u = urlsplit(r.request.url)
                        if not r.request.url.startswith(base + '/'):
                            return r.abort()
                        if u.path.startswith('/api/') and u.path not in core:
                            data = {'checked': 'test', 'items': [], 'members': [], 'local': True}
                            return r.fulfill(status=200, content_type='application/json', body=json.dumps(data))
                        return r.continue_()
                    page.route('**/*', route)
                    page.goto(base + '/', wait_until='domcontentloaded')
                    expect(page.locator('#orderAis .chip')).to_have_count(4, timeout=15000)
                    # Exercise real dashboard POST/auth/persistence; the endpoint is local-only.
                    def post(path, data):
                        res = page.request.post(base + path, data=data, headers={
                            'X-Conductor-Token': dashboard.TOKEN, 'Origin': base})
                        assert res.ok, (path, res.status, res.text())
                        return res.json()
                    post('/api/providers', {'op': 'save', 'name': 'smoke', 'base_url': 'http://127.0.0.1:1/v1',
                         'format': 'openai', 'models': ['model-a', 'model-b'], 'key': 'synthetic-fixture-key',
                         'free_confirmed': True, 'route_kind': 'direct',
                         'model_names': {'model-a': 'Smoke A', 'model-b': 'Smoke B'}})
                    a, b = [agent_registry.api_id('smoke', m) for m in ('model-a', 'model-b')]
                    page.reload(wait_until='domcontentloaded')
                    chips = page.locator('#orderAis .chip')
                    expect(chips).to_have_count(6, timeout=15000)
                    ca, cb = [chips.filter(has=page.locator('b', has_text=name)) for name in ('Smoke A', 'Smoke B')]
                    expect(ca.locator('input')).to_be_checked()
                    expect(cb.locator('input')).to_be_checked()
                    ca.locator('label.sw').click()
                    expect(ca.locator('input')).not_to_be_checked()
                    expect(cb.locator('input')).to_be_checked()
                    page.wait_for_function("m=>fetch('/api/insights').then(r=>r.json()).then(d=>d.enabled[m]===false)", arg=a)
                    if page.locator('#setPanel').is_hidden():
                        page.locator('#setBtn').click()
                    sel = page.locator('#parallelLimit')
                    expect(sel).to_have_value('4')
                    sel.select_option('6')
                    page.wait_for_function("()=>fetch('/api/insights').then(r=>r.json()).then(d=>d.worker_capacity.parallel_subtasks===6)")
                    page.reload(wait_until='domcontentloaded')
                    expect(chips).to_have_count(6, timeout=15000)
                    expect(ca.locator('input')).not_to_be_checked()
                    expect(cb.locator('input')).to_be_checked()
                    if page.locator('#setPanel').is_hidden():
                        page.locator('#setBtn').click()
                    expect(sel).to_have_value('6')
                    post('/api/providers', {'op': 'paid', 'on': True})
                    page.reload(wait_until='domcontentloaded')
                    expect(page.locator(f'#headSeg button[data-h="{b}"]')).to_be_visible(timeout=15000)
                    page.locator(f'#headSeg button[data-h="{b}"]').click()
                    expect(page.locator(f'#headSeg button[data-h="{b}"]')).to_have_class('on')
                    assert page.locator(f'#headSeg button[data-h="{a}"]').count() == 0
                    page.set_viewport_size({'width': 390, 'height': 844})
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'), 'mobile horizontal overflow'
                    post('/api/providers', {'op': 'remove', 'name': 'smoke'})
                    page.reload(wait_until='domcontentloaded')
                    expect(chips).to_have_count(4, timeout=15000)
                    assert not errors, errors
                    print('Chromium smoke: provider registration, separate toggles, saved parallel limit, reload, API head, mobile width, removal passed.')
                    browser.close()
            finally:
                server.shutdown()
                server.server_close()
                worker.join(5)


if __name__ == '__main__':
    main()
