import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from reels_bot.downloader import DownloadError, download, failure_message, failure_reason, read_tail
from reels_bot.workers.instagram import PhotoError, fetch, image_url, main, save_photo

URL = 'https://www.instagram.com/p/DfIAJ0tCJcF/'
IMAGE = 'https://scontent.example.cdninstagram.com/photo.jpg?signature=private'
JPEG = b'\xff\xd8\xfftest photo'


class PhotoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)

    def ydl(self, body=JPEG, headers=None):
        response = io.BytesIO(body)
        response.headers = headers or {}
        return SimpleNamespace(urlopen=MagicMock(return_value=response))

    def test_only_instagram_cdn_images_are_accepted(self):
        self.assertTrue(image_url(IMAGE))
        self.assertTrue(image_url('https://scontent.fbcdn.net/image.jpg'))
        for url in (None, 'file:///etc/passwd', 'https://127.0.0.1/image.jpg',
                    'https://cdninstagram.com.evil.org/photo.jpg',
                    'https://user:secret@scontent.cdninstagram.com/photo.jpg',
                    'https://scontent.cdninstagram.com:8443/photo.jpg'):
            self.assertFalse(image_url(url), url)

    def test_saves_jpeg_and_prefers_smaller_image(self):
        ydl = self.ydl()
        save_photo(ydl, {'thumbnails': [
            {'url': IMAGE + '&large=1', 'width': 2000, 'height': 2000},
            {'url': IMAGE, 'width': 1080, 'height': 1080},
            {'url': IMAGE + '&tiny=1', 'width': 150, 'height': 150},
        ]}, self.directory)
        self.assertEqual((self.directory / 'photo.jpg').read_bytes(), JPEG)
        request = ydl.urlopen.call_args.args[0]
        self.assertEqual(request.url, IMAGE)
        self.assertNotIn('Cookie', request.headers)

    def test_saves_png(self):
        body = b'\x89PNG\r\n\x1a\nphoto'
        save_photo(self.ydl(body), {'thumbnail': IMAGE}, self.directory)
        self.assertEqual((self.directory / 'photo.png').read_bytes(), body)

    def test_no_image_or_untrusted_image_fails_without_request(self):
        for info in ({}, {'thumbnail': 'https://evil.org/photo.jpg'}):
            ydl = self.ydl()
            with self.assertRaisesRegex(PhotoError, 'PHOTO_UNAVAILABLE'):
                save_photo(ydl, info, self.directory)
            ydl.urlopen.assert_not_called()

    def test_html_instead_of_photo_is_rejected(self):
        with self.assertRaisesRegex(PhotoError, 'PHOTO_UNAVAILABLE'):
            save_photo(self.ydl(b'<html>login required</html>'), {'thumbnail': IMAGE}, self.directory)

    def test_oversized_content_length_is_rejected_before_read(self):
        with self.assertRaisesRegex(PhotoError, 'PHOTO_TOO_LARGE'):
            save_photo(self.ydl(headers={'Content-Length': '10000001'}),
                       {'thumbnail': IMAGE}, self.directory)

    def test_streaming_limit_also_applies_without_content_length(self):
        with patch('reels_bot.workers.instagram.MAX_PHOTO_BYTES', 8):
            with self.assertRaisesRegex(PhotoError, 'PHOTO_TOO_LARGE'):
                save_photo(self.ydl(), {'thumbnail': IMAGE}, self.directory)

    def test_photo_is_extracted_once_without_video_processing(self):
        ydl = self.ydl()
        ydl.extract_info = MagicMock(return_value={'formats': [], 'thumbnail': IMAGE})
        ydl.process_ie_result = MagicMock()
        fetch(ydl, URL, self.directory)
        ydl.extract_info.assert_called_once_with(URL, download=False, process=False)
        ydl.process_ie_result.assert_not_called()
        self.assertTrue((self.directory / 'photo.jpg').exists())

    def test_all_carousel_photos_are_downloaded(self):
        ydl = self.ydl()
        ydl.extract_info = MagicMock(return_value={'_type': 'playlist', 'entries': iter([
            {'formats': [], 'thumbnail': IMAGE}, {'formats': [], 'thumbnail': IMAGE}
        ])})
        def photo_response(*args, **kwargs):
            response = io.BytesIO(JPEG)
            response.headers = {}
            return response
        ydl.urlopen = MagicMock(side_effect=photo_response)
        ydl.process_ie_result = MagicMock()
        fetch(ydl, URL, self.directory)
        ydl.process_ie_result.assert_not_called()
        data = json.loads((self.directory / 'album.json').read_text())
        self.assertEqual([i['file'] for i in data['items']], ['item-00.jpg', 'item-01.jpg'])

    def test_video_uses_existing_extraction_result(self):
        info = {'formats': [{'url': 'video-url'}], 'thumbnail': IMAGE}
        ydl = self.ydl()
        ydl.extract_info = MagicMock(return_value=info)
        ydl.process_ie_result = MagicMock()
        fetch(ydl, URL, self.directory)
        ydl.process_ie_result.assert_called_once_with(info, download=True)
        ydl.urlopen.assert_not_called()

    def test_real_instagram_extractor_photo_metadata_is_supported(self):
        from yt_dlp import YoutubeDL
        from yt_dlp.extractor.instagram import InstagramIE

        with YoutubeDL({'quiet': True}) as ydl:
            info = InstagramIE(ydl)._extract_product({
                'pk': '123456789', 'media_type': 1,
                'image_versions2': {'candidates': [{'url': IMAGE, 'width': 1080, 'height': 1080}]},
            })
        self.assertEqual(info['formats'], [])
        save_photo(self.ydl(), info, self.directory)
        self.assertEqual((self.directory / 'photo.jpg').read_bytes(), JPEG)

    def test_worker_main_with_real_ytdlp_accepts_photo_without_formats(self):
        from yt_dlp import YoutubeDL

        response = io.BytesIO(JPEG)
        response.headers = {}
        with patch('sys.argv', ['instagram_worker.py', URL, str(self.directory)]), \
             patch('yt_dlp.extractor.instagram.InstagramIE._real_initialize'), \
             patch('yt_dlp.extractor.instagram.InstagramIE._real_extract',
                   return_value={'id': 'DfIAJ0tCJcF', 'formats': [], 'thumbnail': IMAGE}), \
             patch.object(YoutubeDL, 'urlopen', return_value=response):
            self.assertEqual(main(), 0)
        self.assertEqual((self.directory / 'photo.jpg').read_bytes(), JPEG)

    def test_worker_main_with_real_ytdlp_downloads_mixed_carousel(self):
        from yt_dlp import YoutubeDL

        def fake_download(filename, info, *args, **kwargs):
            Path(filename).write_bytes(b'test mp4')
            return True, True
        info = {'_type': 'playlist', 'id': 'parent', 'title': 'Carousel', 'entries': [
            {'id': 'first', 'title': 'Video', 'formats': [
                {'url': 'https://scontent.cdninstagram.com/video.mp4', 'ext': 'mp4'}]},
            {'id': 'second', 'formats': [], 'thumbnail': IMAGE},
        ]}
        response = io.BytesIO(JPEG)
        response.headers = {}
        with patch('sys.argv', ['instagram_worker.py', URL, str(self.directory)]), \
             patch('yt_dlp.extractor.instagram.InstagramIE._real_initialize'), \
             patch('yt_dlp.extractor.instagram.InstagramIE._real_extract', return_value=info), \
             patch.object(YoutubeDL, 'dl', side_effect=fake_download) as downloader, \
             patch.object(YoutubeDL, 'urlopen', return_value=response):
            self.assertEqual(main(), 0)
        downloader.assert_called_once()
        self.assertEqual((self.directory / 'item-00.mp4').read_bytes(), b'test mp4')
        self.assertEqual((self.directory / 'item-01.jpg').read_bytes(), JPEG)
        self.assertTrue((self.directory / 'album.json').exists())

    def test_video_size_known_only_from_http_is_not_a_silent_success(self):
        from yt_dlp import YoutubeDL

        response = io.BytesIO()
        response.headers = {'Content-Length': '53480000'}
        info = {'id': 'demo', 'title': 'Video', 'formats': [
            {'url': 'https://scontent.cdninstagram.com/video.mp4', 'ext': 'mp4'}]}
        log = io.StringIO()
        with patch('sys.argv', ['instagram', URL, str(self.directory)]), \
             patch('yt_dlp.extractor.instagram.InstagramIE._real_initialize'), \
             patch('yt_dlp.extractor.instagram.InstagramIE._real_extract', return_value=info), \
             patch.object(YoutubeDL, 'urlopen', return_value=response), redirect_stderr(log):
            self.assertEqual(main(), 1)
        self.assertIn('DOWNLOAD_TOO_LARGE', log.getvalue())
        self.assertTrue(response.closed)
        self.assertFalse((self.directory / 'video.mp4').exists())

    def test_large_format_available_only_for_single_video(self):
        from yt_dlp import YoutubeDL
        sizes = []

        def capture(ydl, filename, info, *args, **kwargs):
            sizes.append((info['filesize'], ydl.params['max_filesize']))
            Path(filename).write_bytes(b'mp4')
            return True, True

        for album in (False, True):
            info = {'id': 'demo', 'title': 'Video', 'formats': [
                {'url': f'https://scontent.cdninstagram.com/{size}.mp4', 'ext': 'mp4',
                 'filesize': size, 'height': height} for size, height in ((1000, 360), (53480000, 720))]}
            if album:
                info = {'_type': 'playlist', 'entries': [info, dict(info, id='second')]}
            with tempfile.TemporaryDirectory() as tmp, patch('sys.argv', ['instagram', URL, tmp, '--large-video']), \
                 patch('yt_dlp.extractor.instagram.InstagramIE._real_initialize'), \
                 patch('yt_dlp.extractor.instagram.InstagramIE._real_extract', return_value=info), \
                 patch.object(YoutubeDL, 'dl', capture):
                self.assertEqual(main(), 0)
        self.assertEqual(sizes, [(53480000, 200000000), (1000, 48000000), (1000, 48000000)])


class DiagnosticTests(unittest.TestCase):
    def test_specific_no_formats_error_does_not_blame_cookies(self):
        detail = 'ERROR: [Instagram] DfIAJ0tCJcF: No video formats found!'
        self.assertEqual(failure_reason(detail), 'no_video_formats')
        self.assertIn('не обязательно ошибка cookies', failure_message('Instagram', detail))

    def test_error_reasons_are_distinguishable_and_do_not_leak_secrets(self):
        cases = {
            'HTTP Error 429: Too Many Requests': 'rate_limit',
            'HTTP Error 403: Forbidden': 'forbidden',
            'HTTP Error 404: Not Found': 'not_found',
            'The provided Instagram account cookies are no longer valid': 'invalid_cookies',
            'does not look like a Netscape format cookies file': 'invalid_cookies',
            'PHOTO_UNAVAILABLE': 'photo_unavailable', 'PHOTO_TOO_LARGE': 'photo_too_large',
            'MemoryError': 'memory',
        }
        for detail, expected in cases.items():
            detail += ' sessionid=secret-cookie https://private.invalid/secret-token'
            self.assertEqual(failure_reason(detail), expected)
            message = failure_message('Instagram', detail)
            self.assertNotIn('secret-cookie', message)
            self.assertNotIn('secret-token', message)

    def test_digits_in_media_id_are_not_http_error(self):
        self.assertEqual(failure_reason('ERROR: abc429xyz: No video formats found!'), 'no_video_formats')

    def test_read_tail_does_not_load_entire_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / 'log'
            with log.open('wb') as stream:
                stream.truncate(1_000_000)
                stream.seek(0, os.SEEK_END)
                stream.write(b'No video formats found!')
            tail = read_tail(log, 100)
        self.assertEqual(len(tail), 100)
        self.assertTrue(tail.endswith('No video formats found!'))


class InstagramDownloaderTests(unittest.IsolatedAsyncioTestCase):
    async def test_photo_output_is_recognized(self):
        with tempfile.TemporaryDirectory() as tmp:
            photo = Path(tmp) / 'photo.jpg'
            photo.write_bytes(JPEG)
            process = SimpleNamespace(returncode=0, wait=AsyncMock(return_value=0))
            with patch('reels_bot.downloader.asyncio.create_subprocess_exec', AsyncMock(return_value=process)) as create:
                result = await download(URL, tmp)
            self.assertEqual(result, photo)
            self.assertEqual(tuple(create.call_args.args[1:3]), ('-m', 'reels_bot.workers.instagram'))
            self.assertEqual(create.call_args.kwargs['env']['NODE_OPTIONS'], '--max-old-space-size=128')

    async def test_cookies_are_private_copy_and_original_is_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            original = Path(tmp) / 'original.txt'
            original.write_text('private session')
            target = Path(tmp) / 'download'
            target.mkdir()
            (target / 'video.mp4').write_bytes(b'mp4')
            process = SimpleNamespace(returncode=0, wait=AsyncMock(return_value=0))
            with patch('reels_bot.downloader.asyncio.create_subprocess_exec', AsyncMock(return_value=process)) as create:
                await download(URL, target, cookies=original)
            self.assertIn('--cookies', create.call_args.args)
            cookie_copy = target / 'cookies.txt'
            self.assertEqual(cookie_copy.read_text(), 'private session')
            self.assertEqual(cookie_copy.stat().st_mode & 0o777, 0o600)
            self.assertEqual(original.read_text(), 'private session')

    async def test_failure_log_shows_reason_but_not_raw_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            async def create(*args, **kwargs):
                import asyncio
                stderr = asyncio.StreamReader()
                stderr.feed_data(b'ERROR: No video formats found! sessionid=secret-cookie https://private.invalid/token')
                stderr.feed_eof()
                return SimpleNamespace(returncode=1, wait=AsyncMock(return_value=1), stderr=stderr)
            with patch('reels_bot.downloader.asyncio.create_subprocess_exec', create):
                with self.assertLogs('reels_bot.download', level='WARNING') as logs:
                    with self.assertRaises(DownloadError):
                        await download(URL, tmp)
            output = '\n'.join(logs.output)
            self.assertIn('reason=no_video_formats', output)
            self.assertNotIn('secret-cookie', output)
            self.assertNotIn('private.invalid', output)

    async def test_cancellation_kills_process_and_propagates(self):
        import asyncio

        with tempfile.TemporaryDirectory() as tmp:
            process = SimpleNamespace(returncode=None, pid=999, wait=AsyncMock(return_value=None))
            async def cancel(awaitable, timeout):
                await awaitable
                raise asyncio.CancelledError
            with patch('reels_bot.downloader.asyncio.create_subprocess_exec', AsyncMock(return_value=process)), \
                 patch('reels_bot.downloader.asyncio.wait_for', cancel), patch('reels_bot.downloader.os.killpg') as kill:
                with self.assertRaises(asyncio.CancelledError):
                    await download(URL, tmp)
                kill.assert_called_once()
