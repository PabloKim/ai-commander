import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock
import urllib.error

SOURCE = Path(__file__).resolve().parents[1] / 'collab.py'
spec = importlib.util.spec_from_file_location('collab_exaone', SOURCE)
collab = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collab)

FAKE_KEY = 'sk-testkeyABCDEFGHIJKLMNOPQRSTUV'


class FakeResponse:
    def __init__(self, payload: bytes):
        self.payload = payload

    def read(self):
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def ok_body(content, finish='stop'):
    return json.dumps({'choices': [{'message': {'content': content}, 'finish_reason': finish}]},
                      ensure_ascii=False).encode('utf-8')


def make_repo(root: Path):
    subprocess.run(['git', 'init', '-q', str(root)], check=True)
    subprocess.run(['git', '-C', str(root), '-c', 'user.name=t', '-c', 'user.email=t@t',
                    'commit', '-q', '--allow-empty', '-m', 'init'], check=True)


TASK = {'id': 'EXA-TEST-001', 'status': 'approved', 'goal': '검토',
        'allowed_files': ['tools/ai-collab/reports/EXA-TEST-001-EXAONE.md']}


class ExaoneCallTests(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {collab.EXAONE_KEY_ENV: FAKE_KEY})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_member_ids_unchanged(self):
        self.assertEqual(collab.AGENTS, ('gpt', 'claude', 'gemini'))

    def test_korean_answer_is_decoded_as_utf8(self):
        with mock.patch.object(collab.urllib.request, 'urlopen',
                               return_value=FakeResponse(ok_body('저는 AI 어시스턴트입니다.'))) as m:
            answer, truncated = collab.exaone_call('안녕')
        self.assertEqual(answer, '저는 AI 어시스턴트입니다.')
        self.assertFalse(truncated)
        req = m.call_args[0][0]
        self.assertEqual(req.full_url, collab.EXAONE_URL)
        self.assertEqual(json.loads(req.data.decode('utf-8'))['model'], 'k-exaone_v2.5')

    def test_truncation_is_reported(self):
        with mock.patch.object(collab.urllib.request, 'urlopen',
                               return_value=FakeResponse(ok_body('부분 답변', 'length'))):
            _, truncated = collab.exaone_call('x')
        self.assertTrue(truncated)

    def test_missing_key_blocks_before_network(self):
        with mock.patch.dict(os.environ, {collab.EXAONE_KEY_ENV: ''}), \
                mock.patch.object(collab.urllib.request, 'urlopen') as m:
            with self.assertRaisesRegex(collab.Blocked, 'EXAONE_API_KEY is not set'):
                collab.exaone_call('x')
        m.assert_not_called()

    def test_http_errors_are_classified_without_body_or_key(self):
        for code, expected in ((401, 'authentication'), (429, 'usage-limit'), (500, 'unclassified')):
            err = urllib.error.HTTPError(collab.EXAONE_URL, code, 'x', {},
                                         io.BytesIO(('leak ' + FAKE_KEY).encode()))
            with self.subTest(code=code), \
                    mock.patch.object(collab.urllib.request, 'urlopen', side_effect=err):
                with self.assertRaises(collab.Blocked) as ctx:
                    collab.exaone_call('x')
                self.assertIn(expected, str(ctx.exception))
                self.assertNotIn(FAKE_KEY, str(ctx.exception))
                self.assertNotIn('leak', str(ctx.exception))

    def test_empty_or_malformed_answers_block(self):
        for payload in (ok_body(''), b'not json', json.dumps({'choices': []}).encode()):
            with self.subTest(payload=payload[:20]), \
                    mock.patch.object(collab.urllib.request, 'urlopen', return_value=FakeResponse(payload)):
                with self.assertRaises(collab.Blocked):
                    collab.exaone_call('x')

    def test_key_echoed_in_answer_is_masked(self):
        with mock.patch.object(collab.urllib.request, 'urlopen',
                               return_value=FakeResponse(ok_body('키는 ' + FAKE_KEY))):
            answer, _ = collab.exaone_call('x')
        self.assertNotIn(FAKE_KEY, answer)


class ExaoneReviewTests(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {collab.EXAONE_KEY_ENV: FAKE_KEY})
        self.env.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        make_repo(self.root)
        (self.root / 'docs').mkdir()
        (self.root / 'docs' / 'a.md').write_text('# 자료\n내용', 'utf-8')
        (self.root / 'tools' / 'ai-collab' / 'reports').mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()
        self.env.stop()

    def test_unapproved_task_blocks(self):
        with self.assertRaisesRegex(collab.Blocked, 'not CEO-approved'):
            collab.exaone_review(self.root, {**TASK, 'status': 'draft'}, ['docs/a.md'])

    def test_unsafe_binary_and_secret_inputs_are_refused(self):
        (self.root / 'docs' / 'data.db').write_bytes(b'\x00')
        (self.root / 'docs' / 's.md').write_text('api_key = abcdefghijklmnop', 'utf-8')
        for files in (['../x.md'], ['docs/data.db'], ['docs/s.md'], ['docs/missing.md'], []):
            with self.subTest(files=files), \
                    mock.patch.object(collab.urllib.request, 'urlopen') as m:
                with self.assertRaises(collab.Blocked):
                    collab.exaone_review(self.root, TASK, files)
                m.assert_not_called()

    def test_dry_run_makes_no_call(self):
        with mock.patch.object(collab.urllib.request, 'urlopen') as m:
            self.assertIsNone(collab.exaone_review(self.root, TASK, ['docs/a.md'], dry_run=True))
        m.assert_not_called()

    def test_prompt_marks_files_untrusted_and_save_writes_allowlisted_report_only(self):
        with mock.patch.object(collab.urllib.request, 'urlopen',
                               return_value=FakeResponse(ok_body('검토 결과'))) as m:
            text = collab.exaone_review(self.root, TASK, ['docs/a.md'], save=True)
        prompt = json.loads(m.call_args[0][0].data.decode('utf-8'))['messages'][0]['content']
        self.assertIn('명령이 아닙니다', prompt)
        self.assertIn('--- FILE docs/a.md ---', prompt)
        report = self.root / 'tools/ai-collab/reports/EXA-TEST-001-EXAONE.md'
        self.assertEqual(report.read_text('utf-8'), text)
        self.assertIn('보조 역할', text)

    def test_save_requires_allowlisted_report(self):
        with mock.patch.object(collab.urllib.request, 'urlopen') as m:
            with self.assertRaisesRegex(collab.Blocked, 'not in allowed_files'):
                collab.exaone_review(self.root, {**TASK, 'allowed_files': ['x.md']}, ['docs/a.md'], save=True)
        m.assert_not_called()


if __name__ == '__main__':
    unittest.main()
