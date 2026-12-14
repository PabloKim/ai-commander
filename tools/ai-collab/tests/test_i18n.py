"""English UI (CEO 2026-12-08): every Korean string on the page has an English entry."""
import html as html_mod
import json
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest
import urllib.request

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import dashboard  # noqa: E402

HANGUL = re.compile('[가-힣]')


def page_strings(text: str) -> set[str]:
    scripts = re.findall(r'<script>(.*?)</script>', text, re.S)
    markup = text
    for sc in scripts:
        markup = markup.replace(sc, '')
    out = set()
    for sc in scripts:
        for quote, pattern in (('"', r'"((?:[^"\\\n]|\\.)*)"'), ("'", r"'((?:[^'\\\n]|\\.)*)'")):
            for m in re.finditer(pattern, sc):
                raw = m.group(1)
                if not HANGUL.search(raw):
                    continue
                body = raw.replace("\\'", "'")
                if quote == "'":
                    body = body.replace('"', '\\"')
                try:
                    out.add(json.loads('"' + body + '"'))
                except ValueError:
                    out.add(raw)
    for m in re.finditer(r'>([^<>]*[가-힣][^<>]*)<', markup):
        out.add(html_mod.unescape(m.group(1).strip()))
    for m in re.finditer(r'(?:title|placeholder|aria-label)="([^"]*[가-힣][^"]*)"', markup):
        out.add(html_mod.unescape(m.group(1)))
    return out


class I18nTests(unittest.TestCase):
    def setUp(self):
        self.en = json.loads((HERE / 'i18n_en.json').read_text('utf-8'))

    def test_every_page_string_has_english(self):
        missing = sorted(page_strings((HERE / 'dashboard.html').read_text('utf-8')) - set(self.en))
        self.assertEqual(missing, [], 'add these to i18n_en.json (null = keep as is)')

    def test_values_are_english(self):
        bad = {k: v for k, v in self.en.items() if v is not None and HANGUL.search(v)}
        self.assertEqual(bad, {})

    def test_inlined_into_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            server = dashboard.DashboardServer(('127.0.0.1', 0), dashboard.make_handler(Path(tmp)))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{server.server_address[1]}/', timeout=10) as r:
                    page = r.read().decode('utf-8')
            finally:
                server.shutdown()
                server.server_close()
        block = re.search(r'<script type="application/json" id="i18nEn">(.*?)</script>', page, re.S).group(1)
        self.assertNotIn('__I18N_EN__', page)
        self.assertEqual(json.loads(block.replace('<\\/', '</')), self.en)
