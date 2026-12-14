import sys
import tempfile
import unittest
from unittest import mock
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import deliver  # noqa: E402
import inbox  # noqa: E402
import collab  # noqa: E402


class TaskIdTests(unittest.TestCase):
    def test_new_ids_have_no_hyphen(self):
        t = inbox.task_for({'id': '20261118-183418-5d20', 'text': 'q', 'head': 'gpt', 'files': []})
        self.assertEqual(t['id'], 'CHAT_20261118_183418_5D20')
        self.assertNotIn('-', t['id'])
        self.assertTrue(collab.TASK_ID_RE.match(t['id']))
        self.assertTrue(inbox.PARENT_RE.match(t['id']))
        self.assertTrue(inbox.PARENT_RE.match('CHAT-20261118-183418-5D20'))   # old IDs still link

    def test_deliver_flag_defaults_on(self):
        base = {'id': '20261118-1-ab', 'text': 'q', 'head': 'gpt', 'files': []}
        self.assertTrue(inbox.task_for(base)['deliver'])
        self.assertFalse(inbox.task_for({**base, 'deliver': False})['deliver'])


class SaveTests(unittest.TestCase):
    def test_writes_md_and_safe_html(self):
        task = {'id': 'CHAT_1_2_AB', 'goal': '결과 줘', 'roles': {'head': 'claude'}}
        answer = {'final': '## 결론\n- 하나 <script>alert(1)</script>\n- **둘**\n\n```\ncode\n```',
                  'brief': ['핵심 1'], 'head': 'claude'}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = deliver.save(root, task, answer)
            self.assertEqual(paths, ['tools/ai-collab/outputs/CHAT_1_2_AB/result.docx',
                                     'tools/ai-collab/outputs/CHAT_1_2_AB/result.md',
                                     'tools/ai-collab/outputs/CHAT_1_2_AB/result.html'])
            md = (root / paths[1]).read_text('utf-8')
            self.assertIn('1. 핵심 1', md)
            with zipfile.ZipFile(root / paths[0]) as z:
                doc = z.read('word/document.xml').decode('utf-8')
                self.assertIn('word/styles.xml', z.namelist())
            self.assertIn('Heading2', doc)
            self.assertIn('&lt;script&gt;', doc)
            self.assertIn('<w:b/>', doc)
            page = (root / paths[2]).read_text('utf-8')
            self.assertNotIn('<script>', page)
            self.assertIn('&lt;script&gt;', page)
            self.assertIn('<b>둘</b>', page)
            self.assertIn('<pre>code</pre>', page)

    def test_pdf_choice_and_fallback_to_word(self):
        task = {'id': 'CHAT_1', 'goal': 'g', 'deliver_format': 'pdf'}

        def fake_pdf(page, target, timeout=90):
            target.write_bytes(b'%PDF-1.4')
            return True
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.object(deliver, 'html_to_pdf', fake_pdf):
                self.assertTrue(deliver.save(root, task, {'final': 'x'})[0].endswith('result.pdf'))
            with mock.patch.object(deliver, 'html_to_pdf', return_value=False):
                self.assertTrue(deliver.save(root, task, {'final': 'x'})[0].endswith('result.docx'))
        self.assertEqual(deliver.fmt({'deliver_format': 'exe'}), 'docx')

    def test_format_passed_from_request(self):
        base = {'id': '20261118-1-ab', 'text': 'q', 'head': 'gpt', 'files': []}
        self.assertEqual(inbox.task_for(base)['deliver_format'], 'docx')
        self.assertEqual(inbox.task_for({**base, 'deliver_format': 'pdf'})['deliver_format'], 'pdf')
        self.assertEqual(inbox.task_for({**base, 'deliver_format': 'bat'})['deliver_format'], 'docx')

    def test_off_or_empty_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(deliver.save(root, {'id': 'CHAT_1', 'deliver': False}, {'final': 'x'}), [])
            self.assertEqual(deliver.save(root, {'id': 'CHAT_1'}, {'final': ' '}), [])
            self.assertFalse((root / deliver.OUT_DIR).exists())

    def test_secrets_masked(self):
        key = 'AIza' + 'A' * 35
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = deliver.save(root, {'id': 'CHAT_1', 'goal': 'g'}, {'final': f'key {key}'})
            self.assertNotIn(key, (root / paths[1]).read_text('utf-8'))
            with zipfile.ZipFile(root / paths[0]) as z:
                self.assertNotIn(key, z.read('word/document.xml').decode('utf-8'))


if __name__ == '__main__':
    unittest.main()
