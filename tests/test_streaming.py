"""Exercise the real PTB -> HTTPX upload path, without Telegram/network access."""
import tempfile
import tracemalloc
import unittest

import httpx
from telegram import Bot, InputFile
from telegram.request import HTTPXRequest

from downloader import MAX_BYTES


class SinkTransport(httpx.AsyncBaseTransport):
    def __init__(self):
        self.total = 0
        self.largest_chunk = 0

    async def handle_async_request(self, request):
        async for chunk in request.stream:
            self.total += len(chunk)
            self.largest_chunk = max(self.largest_chunk, len(chunk))
        if request.url.path.endswith('/getMe'):
            result = {'id': 1, 'is_bot': True, 'first_name': 'Test'}
        else:
            result = {'message_id': 1, 'date': 0, 'chat': {'id': -100, 'type': 'supergroup'},
                      'video': {'file_id': 'video-id', 'file_unique_id': 'unique',
                                'width': 1, 'height': 1, 'duration': 1}}
        return httpx.Response(200, json={'ok': True, 'result': result})


class StreamingTests(unittest.IsolatedAsyncioTestCase):
    async def test_48mb_upload_is_streamed_by_real_telegram_backend(self):
        sink = SinkTransport()
        request = HTTPXRequest(httpx_kwargs={'transport': sink})
        async with Bot('123456:test-token', request=request) as bot:
            with tempfile.TemporaryFile() as stream:
                stream.truncate(MAX_BYTES)
                tracemalloc.start()
                try:
                    await bot.send_video(-100, InputFile(stream, filename='video.mp4', read_file_handle=False))
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
        self.assertGreater(sink.total, MAX_BYTES)
        self.assertLessEqual(sink.largest_chunk, 64 * 1024)
        # A regression to reading the whole video would allocate at least 48 MB.
        self.assertLess(peak, 4 * 1024 * 1024)
