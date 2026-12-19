import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from reels_bot.core import extract_urls, normalize_url, only_links
from reels_bot.downloader import DownloadError, download, failure_message

SHORT = 'https://www.youtube.com/shorts/BGQWPY4IigY/'


class ShortsTests(unittest.TestCase):
    def test_normalization_and_supported_hosts(self):
        for host in ('youtube.com', 'www.youtube.com', 'm.youtube.com'):
            self.assertEqual(normalize_url(f'https://{host}/shorts/BGQWPY4IigY?si=tracking'), SHORT)
        self.assertEqual(extract_urls(f'{SHORT} https://m.youtube.com/shorts/BGQWPY4IigY?si=tracking'), [SHORT])

    def test_untrusted_or_unsupported_urls(self):
        for url in ('https://youtube.com.evil.org/shorts/BGQWPY4IigY',
                    'https://youtube.com@evil.org/shorts/BGQWPY4IigY',
                    'https://youtube.com:8443/shorts/BGQWPY4IigY',
                    'https://youtube.com/watch?v=BGQWPY4IigY',
                    'https://youtube.com/shorts/abc'):
            self.assertIsNone(normalize_url(url))

    def test_mixed_link_message_preserves_text(self):
        insta = 'https://instagram.com/reel/De0os4tOM3t/'
        self.assertEqual(len(extract_urls(SHORT + '\n' + insta)), 2)
        self.assertTrue(only_links(SHORT + '\n' + insta))
        self.assertFalse(only_links('Не удалять мой текст ' + SHORT))

    def test_errors_are_classified_without_exposing_raw_details(self):
        cases = [('timed out', 'не ответил вовремя'),
                 ('This content isn\'t available to everyone', 'ограничивает просмотр'),
                 ('Sign in to confirm', 'требует вход'),
                 ('Requested format is not available', 'не предоставил подходящее')]
        for detail, expected in cases:
            result = failure_message('YouTube', detail + ' https://secret.invalid/private-token')
            self.assertIn(expected, result)
            self.assertNotIn('private-token', result)


class ShortsDownloaderTests(unittest.IsolatedAsyncioTestCase):
    async def test_short_uses_merging_and_never_instagram_cookies(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / 'video.mp4'
            video.write_bytes(b'test video')
            process = SimpleNamespace(returncode=0, wait=AsyncMock(return_value=0))
            with patch('reels_bot.downloader.asyncio.create_subprocess_exec', AsyncMock(return_value=process)) as create:
                result = await download(SHORT, tmp, cookies='/not/a/real/instagram-cookie-file')
            self.assertEqual(result, video)
            args = create.call_args.args
            self.assertEqual(tuple(args[1:3]), ('-m', 'reels_bot.workers.youtube'))
            self.assertIn('--js-runtimes', args)
            self.assertIn('--merge-output-format', args)
            self.assertNotIn('--cookies', args)
            self.assertEqual(args[-1], SHORT)

    async def test_oversized_final_merge_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / 'video.mp4'
            with video.open('wb') as stream:
                stream.truncate(48_000_001)
            process = SimpleNamespace(returncode=0, wait=AsyncMock(return_value=0))
            with patch('reels_bot.downloader.asyncio.create_subprocess_exec', AsyncMock(return_value=process)):
                with self.assertRaises(DownloadError):
                    await download(SHORT, tmp)
