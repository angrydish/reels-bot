import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from reels_bot.bot import PollingRequest, ReelsBot
from reels_bot.healthcheck import HealthMarker


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'health.json'
        self.marker = HealthMarker(self.path)

    def test_only_recent_successful_poll_of_live_process_is_ready(self):
        self.assertFalse(self.marker.ready())
        self.marker.mark()
        self.assertTrue(self.marker.ready())
        data = json.loads(self.path.read_text())
        data['last_poll'] -= 61
        self.path.write_text(json.dumps(data))
        self.assertFalse(self.marker.ready())

    def test_missing_or_invalid_or_dead_marker_is_unhealthy(self):
        for content in ('[]', '{}', 'invalid', '{"pid":true,"last_poll":0}', ' ' * 513):
            self.path.write_text(content)
            self.assertFalse(self.marker.ready())
        self.marker.mark()
        with patch('reels_bot.healthcheck.os.kill', side_effect=ProcessLookupError):
            self.assertFalse(self.marker.ready())

    def test_future_or_nan_timestamp_is_unhealthy(self):
        self.marker.mark()
        data = json.loads(self.path.read_text())
        for timestamp in (data['last_poll'] + 1000, float('nan')):
            self.path.write_text(json.dumps({**data, 'last_poll': timestamp}))
            self.assertFalse(self.marker.ready())

    def test_stale_marker_is_cleared_on_failure_or_missing_worker(self):
        service = ReelsBot(None, health=self.marker)
        self.marker.mark()
        service.poll_succeeded()
        self.assertFalse(self.marker.ready())
        service.workers = [SimpleNamespace(done=lambda: False)]
        service.poll_succeeded()
        self.assertTrue(self.marker.ready())
        service.poll_failed()
        self.assertFalse(self.marker.ready())
        service.workers = [SimpleNamespace(done=lambda: True)]
        service.poll_succeeded()
        self.assertFalse(self.marker.ready())

    def test_marker_storage_error_does_not_lose_polled_updates(self):
        marker = SimpleNamespace(mark=MagicMock(side_effect=OSError), clear=MagicMock(side_effect=OSError))
        service = ReelsBot(None, health=marker)
        service.workers = [SimpleNamespace(done=lambda: False)]
        with self.assertLogs('reels_bot', level='WARNING'):
            service.poll_succeeded()
            service.poll_failed()


class PollingHealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_application_builds_with_the_instrumented_polling_request(self):
        from reels_bot import bot

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict('os.environ', {'BOT_TOKEN': '123456:test-token', 'DATABASE_PATH': str(Path(tmp) / 'db'),
                                           'INSTAGRAM_COOKIES_FILE': '', 'ALLOWED_CHAT_IDS': ''}), \
                 patch('reels_bot.bot.load_dotenv'), patch('reels_bot.bot.HealthMarker'), \
                 patch('telegram.ext.Application.run_polling', autospec=True) as start:
                bot.main()
            app = start.call_args.args[0]
            try:
                self.assertIsInstance(app.bot._request[0], PollingRequest)
                app.bot._request[0].service.store.close()
            finally:
                for request in app.bot._request:
                    await request.shutdown()

    async def test_transport_reports_only_real_success_and_clears_failures(self):
        service = SimpleNamespace(poll_succeeded=MagicMock(), poll_failed=MagicMock())
        request = PollingRequest(service)
        try:
            for status, body, expected in ((200, b'{"ok":true,"result":[]}', True),
                                           (409, b'{"ok":false}', False),
                                           (200, b'{"ok":false}', False),
                                           (200, b'{"ok":true}', False),
                                           (200, b'{"ok":true,"result":{}}', False),
                                           (200, b'[]', False),
                                           (200, b'invalid json', False)):
                service.poll_succeeded.reset_mock()
                service.poll_failed.reset_mock()
                with patch('telegram.request.HTTPXRequest.do_request', AsyncMock(return_value=(status, body))):
                    self.assertEqual(await request.do_request(url='unused', method='POST'), (status, body))
                self.assertEqual(service.poll_succeeded.called, expected)
                self.assertEqual(service.poll_failed.called, not expected)
            with patch('telegram.request.HTTPXRequest.do_request', AsyncMock(side_effect=OSError)):
                with self.assertRaises(OSError):
                    await request.do_request(url='unused', method='POST')
            service.poll_failed.assert_called()
        finally:
            await request.shutdown()
