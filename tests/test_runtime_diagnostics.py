import json
import unittest
from unittest.mock import patch

from runtime_diagnostics import DiagnosticFlask, install_http_diagnostics, observe_phase


class RuntimeDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.app = DiagnosticFlask(__name__)
        install_http_diagnostics(self.app)

    def get_with_logs(self, path):
        with self.assertLogs('TelegramAutomation.diagnostics', level='WARNING') as capture:
            response = self.app.test_client().get(path)
        return response, [json.loads(record.getMessage()) for record in capture.records]

    def test_exception_and_http_status_share_id_without_private_values(self):
        @self.app.get('/api/test/<value>')
        def fail(value):
            try:
                raise ValueError('private-telegram-token')
            except ValueError as error:
                raise RuntimeError(value) from error

        response, records = self.get_with_logs('/api/test/private-phone?code=private-code')
        self.assertEqual(response.status_code, 500)
        self.assertEqual([record['event'] for record in records], ['http.exception', 'http.failed'])
        self.assertEqual([item['type'] for item in records[0]['exceptions']], ['RuntimeError', 'ValueError'])
        self.assertEqual(records[0]['route'], '/api/test/<value>')
        self.assertTrue(all(record['trace_id'] == response.headers['X-Request-ID'] for record in records))
        self.assertNotIn('private-', json.dumps(records))

    def test_reported_json_failure_is_visible_even_with_http_200(self):
        @self.app.get('/api/test')
        def fail():
            return {'success': False, 'error': 'private-data'}

        response, records = self.get_with_logs('/api/test')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(records[0]['event'], 'http.failed')
        self.assertTrue(records[0]['reported_failure'])
        self.assertNotIn('private-data', json.dumps(records))

    def test_slow_phase_and_request_share_trace(self):
        @self.app.get('/api/test')
        def slow():
            with observe_phase('test.sqlite_query'):
                return {'success': True}

        with patch('runtime_diagnostics.SLOW_REQUEST_MS', 0):
            response, records = self.get_with_logs('/api/test')
        self.assertEqual([record['event'] for record in records], ['phase.slow', 'http.slow'])
        self.assertTrue(all(record['trace_id'] == response.headers['X-Request-ID'] for record in records))
        self.assertIn('app;dur=', response.headers['Server-Timing'])
