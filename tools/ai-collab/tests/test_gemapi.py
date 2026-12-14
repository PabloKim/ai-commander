"""Gemini API free-tier worker: key from local secrets only, no billing, Flash (non-lite)."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import candidates  # noqa: E402
import collab  # noqa: E402
import orchestrator  # noqa: E402

M = 'gemapi/flash'
KEY = 'AQ.' + 'x' * 40


class GemApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        p = mock.patch.object(candidates, 'home', return_value=self.root)
        p.start()
        self.addCleanup(p.stop)
        k = mock.patch.object(candidates, 'gemapi_key', return_value=KEY)
        k.start()
        self.addCleanup(k.stop)
        self.cfg({'gemapi_free_tier': True, 'gemapi_model': 'gemini-flash-latest'})

    def cfg(self, data):
        (self.root / 'config.json').write_text(json.dumps(data), 'utf-8')

    def http(self, code, data):
        calls = []

        def fake(method, url, key, body, timeout):
            calls.append((method, url, key, body))
            return code, data, json.dumps(data)
        return fake, calls

    def test_success(self):
        fake, calls = self.http(200, {'candidates': [{'content': {'parts': [
            {'text': '생각', 'thought': True}, {'text': '답'}]}}],
            'usageMetadata': {'promptTokenCount': 4, 'candidatesTokenCount': 1},
            'modelVersion': 'gemini-3.5-flash'})
        r = candidates.call(M, '질문', public=True, http=fake)
        self.assertEqual(r['status'], 'done')
        self.assertIn('models/gemini-flash-latest:generateContent', calls[0][1])
        self.assertEqual(Path(r['output_file']).read_text('utf-8'), '답')     # thoughts dropped
        self.assertNotIn(KEY, json.dumps(r))

    def test_busy_model_moves_to_next_flash(self):
        (self.root / 'gemapi_models.txt').write_text('gemini-flash-latest\ngemini-2.5-flash\ngemini-3-flash-preview', 'utf-8')
        calls = []

        def fake(method, url, key, body, timeout):
            calls.append(url)
            if 'flash-latest' in url:
                err = {'error': {'message': 'This model is currently experiencing high demand.', 'status': 'UNAVAILABLE'}}
                return 503, err, json.dumps(err)
            ok = {'candidates': [{'content': {'parts': [{'text': '답'}]}}], 'modelVersion': 'gemini-2.5-flash'}
            return 200, ok, json.dumps(ok)
        r = candidates.call(M, '질문', public=True, http=fake)
        self.assertEqual(r['status'], 'done')
        self.assertIn('gemini-2.5-flash:generateContent', calls[1])
        self.assertEqual(len(calls), 2)

    def test_all_busy_retries_once_and_reports_tried_models(self):
        (self.root / 'gemapi_models.txt').write_text('gemini-flash-latest\ngemini-2.5-flash', 'utf-8')
        calls = []

        def fake(method, url, key, body, timeout):
            calls.append(url)
            err = {'error': {'message': 'This model is currently experiencing high demand.', 'status': 'UNAVAILABLE'}}
            return 503, err, json.dumps(err)
        r = candidates.call(M, '질문', public=True, http=fake)
        self.assertNotEqual(r['status'], 'done')
        self.assertEqual(len(calls), 3)
        self.assertIn('시도한 모델', r['error'])

    def test_errors_and_gates(self):
        for code, status in ((429, 'quota'), (403, 'unauthorized'), (404, 'model_unavailable')):
            fake, _ = self.http(code, {'error': {'message': 'x'}})
            self.assertEqual(candidates.call(M, 'q', public=True, http=fake)['status'], status)
        fake, calls = self.http(200, {})
        self.assertEqual(candidates.call(M, 'q', public=False, http=fake)['status'], 'blocked')
        self.cfg({'gemapi_model': 'gemini-flash-latest'})
        self.assertEqual(candidates.call(M, 'q', public=True, http=fake)['status'], 'not_free')
        self.assertEqual(calls, [])

    def test_setup_picks_non_lite_flash(self):
        self.assertFalse(candidates.setup_gemini_api(False)['ok'])
        fake, _ = self.http(200, {'models': [
            {'name': 'models/gemini-3.5-flash-lite', 'supportedGenerationMethods': ['generateContent']},
            {'name': 'models/gemini-3.5-flash', 'supportedGenerationMethods': ['generateContent']},
            {'name': 'models/gemini-3.5-flash-preview-tts', 'supportedGenerationMethods': ['generateContent']},
            {'name': 'models/gemini-3.5-pro', 'supportedGenerationMethods': ['generateContent']}]})
        out = candidates.setup_gemini_api(True, http=fake)
        self.assertEqual(out['model'], 'gemini-3.5-flash')
        self.assertTrue(json.loads((self.root / 'config.json').read_text('utf-8'))['gemapi_free_tier'])

    def test_secret_pattern(self):
        self.assertTrue(collab.SECRET_RE.search(KEY))
        self.assertNotIn('gemapi', collab.ALL_MEMBERS)     # merged into 'gemini' (CEO 23:14)


class SecretsFileTests(unittest.TestCase):
    def test_mixed_utf16_file_with_appended_utf8_line(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / 'secrets.local.env'
            f.write_bytes('# keys\r\nGEMINI_API_KEY=\r\n'.encode('utf-16')
                          + ('GEMINI_API_KEY=' + KEY + '\r\n').encode('utf-8'))
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop('GEMINI_API_KEY', None)
                self.assertEqual(collab.load_local_secrets(f), ['GEMINI_API_KEY'])
                self.assertEqual(os.environ['GEMINI_API_KEY'], KEY)

    def test_env_secrets_file_does_not_hide_local_file(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            drive = Path(tmp) / 'drive.env'; drive.write_text('OPENAI_API_KEY=sk-test-abcdef\n')
            local = Path(tmp) / 'secrets.local.env'
            local.write_bytes(b'\xef\xbb\xbfGEMINI_API_KEY=' + KEY.encode() + b'\r\n')
            with mock.patch.dict(os.environ, {'AI_MEM_SECRETS_FILE': str(drive)}), \
                 mock.patch.object(collab, 'SECRETS_FILE', local):
                os.environ.pop('GEMINI_API_KEY', None); os.environ.pop('OPENAI_API_KEY', None)
                self.assertIn('GEMINI_API_KEY', collab.load_local_secrets())
                self.assertEqual(os.environ['GEMINI_API_KEY'], KEY)


class GeminiFallbackTests(unittest.TestCase):
    def tearDown(self):
        orchestrator.GEMINI_API_FALLBACK = False
        orchestrator.GEMINI_VIA_API = False

    def test_agy_quota_continues_on_api_for_public_task(self):
        orchestrator.GEMINI_API_FALLBACK = True
        hook = mock.Mock()
        with mock.patch.object(collab, 'headless_cli', side_effect=collab.Blocked('gemini failed (issue=usage-limit)')), \
             mock.patch.object(orchestrator, 'QUOTA_HOOK', hook), \
             mock.patch.object(orchestrator, 'kilo_call', return_value='api 답') as api:
            self.assertEqual(orchestrator.ask(Path('.'), 'gemini', '일'), 'api 답')
            self.assertEqual(orchestrator.ask(Path('.'), 'gemini', '또'), 'api 답')   # stays on API
        hook.assert_called_once()
        self.assertEqual(api.call_args.kwargs['model'], 'gemapi/flash')

    def test_private_task_does_not_fall_back(self):
        with mock.patch.object(collab, 'headless_cli', side_effect=collab.Blocked('usage-limit')), \
             mock.patch.object(orchestrator, 'kilo_call') as api:
            with self.assertRaises(collab.Blocked):
                orchestrator.ask(Path('.'), 'gemini', '일')
        api.assert_not_called()


if __name__ == '__main__':
    unittest.main()
