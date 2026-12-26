import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import requests
from yt_dlp import YoutubeDL
from yt_dlp.extractor.tiktok import TikTokIE, TikTokVMIE
from yt_dlp.utils import ExtractorError

from reels_bot.bot import Job, ReelsBot
from reels_bot.core import Store, extract_urls, normalize_url, only_links
from reels_bot.downloader import DownloadError, MAX_BYTES, download
from reels_bot.workers.tiktok import MAX_REDIRECTS, TikTokError, fetch, main, options, resolve_url, tiktok_extractor

SHORT = 'https://vt.tiktok.com/ZSp1brdRy/'
VIDEO_ID = '7698500517412097298'
VIDEO = f'https://www.tiktok.com/@vendetta_blood0/video/{VIDEO_ID}/'


class TikTokLinkTests(unittest.TestCase):
    def test_short_link_preserves_case_and_discards_tracking(self):
        self.assertEqual(normalize_url(SHORT + '?_t=tracking#fragment'), SHORT)
        self.assertEqual(normalize_url('http://VT.TIKTOK.COM/ZSp1brdRy'), SHORT)
        self.assertTrue(TikTokVMIE.suitable(SHORT))
        self.assertEqual(normalize_url('https://vm.tiktok.com/ZSp1brdRy/'), 'https://vm.tiktok.com/ZSp1brdRy/')

    def test_direct_mobile_share_embed_and_t_links(self):
        for host in ('tiktok.com', 'www.tiktok.com', 'm.tiktok.com'):
            self.assertEqual(normalize_url(f'https://{host}/@vendetta_blood0/video/{VIDEO_ID}?tracking=1'), VIDEO)
        for path in ('share/video', 'embed'):
            value = normalize_url(f'https://www.tiktok.com/{path}/{VIDEO_ID}')
            self.assertEqual(value, f'https://www.tiktok.com/share/video/{VIDEO_ID}/')
            self.assertTrue(TikTokIE.suitable(value))
        self.assertEqual(normalize_url('https://tiktok.com/t/ZSp1brdRy'), 'https://www.tiktok.com/t/ZSp1brdRy/')
        self.assertTrue(TikTokIE.suitable(VIDEO))

    def test_rejects_foreign_hosts_credentials_ports_and_nonvideo_paths(self):
        for value in ('https://vt.tiktok.com.evil.example/ZSp1brdRy/',
                      'https://tiktok.com@evil.example/@user/video/' + VIDEO_ID,
                      'https://user:secret@vt.tiktok.com/ZSp1brdRy/',
                      'https://vt.tiktok.com:443/ZSp1brdRy/', 'file:///ZSp1brdRy/',
                      'https://www.tiktok.com/@user', 'https://www.tiktok.com/@user/live',
                      'https://www.tiktok.com/@user/photo/123',
                      'https://www.tiktok.com/music/' + VIDEO_ID,
                      'https://vt.tiktok.com/ZSp1brdRy/extra', 'https://vt.tiktok.com/' + 'a' * 65,
                      'https://www.tiktok.com/@user/video/123'):
            self.assertIsNone(normalize_url(value), value)

    def test_text_hidden_links_dedup_and_safe_deletion(self):
        self.assertEqual(extract_urls(f'Текст ({SHORT}) {SHORT}?tracking=1', [SHORT]), [SHORT])
        mixed = SHORT + '\nhttps://instagram.com/reel/test/\nhttps://youtube.com/shorts/BGQWPY4IigY'
        self.assertEqual(len(extract_urls(mixed)), 3)
        self.assertTrue(only_links(mixed))
        self.assertFalse(only_links('Мой текст ' + SHORT))
        self.assertFalse(only_links(SHORT + ' https://example.com'))


class Response:
    def __init__(self, location='', status=301):
        self.status_code = status
        self.headers = {'Location': location}
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError('not displayed', response=self)


class RedirectTests(unittest.TestCase):
    def client(self, *responses):
        return SimpleNamespace(head=MagicMock(side_effect=responses))

    def test_direct_video_needs_no_redirect_request(self):
        client = self.client()
        self.assertEqual(resolve_url(VIDEO, client), VIDEO)
        client.head.assert_not_called()

    def test_allowed_redirect_is_checked_before_following_and_tracking_is_removed(self):
        response = Response(VIDEO + '?_t=secret-tracking')
        client = self.client(response)
        self.assertEqual(resolve_url(SHORT, client), VIDEO)
        client.head.assert_called_once()
        self.assertFalse(client.head.call_args.kwargs['allow_redirects'])
        self.assertTrue(response.closed)
        self.assertTrue(client.head.call_args.kwargs['verify'])
        self.assertLessEqual(client.head.call_args.kwargs['timeout'], 20)

    def test_supported_short_chain_and_protocol_relative_target(self):
        client = self.client(Response('https://vm.tiktok.com/SecondCode/'),
                             Response('https://www.tiktok.com/t/ThirdCode/'),
                             Response(VIDEO.removeprefix('https:')))
        self.assertEqual(resolve_url(SHORT, client), VIDEO)
        self.assertEqual(client.head.call_count, 3)

    def test_never_requests_external_private_http_credential_or_port_targets(self):
        for target in ('https://evil.example/video', 'http://127.0.0.1/private',
                       'https://169.254.169.254/latest/meta-data', 'file:///etc/passwd', 'https://[',
                       'https://www.tiktok.com.evil.example/' + VIDEO_ID,
                       VIDEO.replace('https://', 'http://'),
                       VIDEO.replace('www.tiktok.com', 'user:password@www.tiktok.com'),
                       VIDEO.replace('www.tiktok.com', 'www.tiktok.com:443'),
                       VIDEO + '\r\nmalicious-header'):
            client = self.client(Response(target))
            with self.assertRaisesRegex(TikTokError, 'UNSAFE_REDIRECT'):
                resolve_url(SHORT, client)
            self.assertEqual(client.head.call_count, 1)

    def test_loops_and_long_chains_are_bounded(self):
        client = self.client(Response(SHORT + '?again=1'))
        with self.assertRaisesRegex(TikTokError, 'SHORT_LINK_UNAVAILABLE'):
            resolve_url(SHORT, client)
        self.assertEqual(client.head.call_count, 1)
        client = self.client(*(Response(f'https://vt.tiktok.com/Code{index}/') for index in range(MAX_REDIRECTS)))
        with self.assertRaises(TikTokError):
            resolve_url(SHORT, client)
        self.assertEqual(client.head.call_count, MAX_REDIRECTS)

    def test_missing_redirect_html_and_login_are_not_downloaded_as_video(self):
        for response, diagnostic in ((Response('', 200), 'SHORT_LINK_UNAVAILABLE'),
                                     (Response('', 301), 'SHORT_LINK_UNAVAILABLE'),
                                     (Response('https://www.tiktok.com/login'), 'login required')):
            with self.assertRaisesRegex(TikTokError, diagnostic):
                resolve_url(SHORT, self.client(response))

    def test_http_errors_and_trusted_ca_are_preserved(self):
        client = self.client(Response(status=429))
        with self.assertRaises(requests.HTTPError):
            resolve_url(SHORT, client)
        client = self.client(Response(VIDEO))
        with patch.dict('os.environ', {'SSL_CERT_FILE': '/trusted/ca.pem'}):
            resolve_url(SHORT, client)
        self.assertEqual(client.head.call_args.kwargs['verify'], '/trusted/ca.pem')


class ExtractorTests(unittest.TestCase):
    def test_720p_label_does_not_exclude_1280x718_tiktok(self):
        url = 'https://www.tiktok.com/@tenzer_or1g1nal/video/7699094275820129567/'
        mirrors = ['https://v16.tiktok.com/clip', 'https://v19.tiktok.com/clip']
        video = {'width': 1280, 'height': 718, 'playAddr': mirrors[0], 'bitrateInfo': [
            {'PlayAddr': {'UrlKey': 'v1_h264_720p_557380', 'UrlList': mirrors,
                          'Width': 1280, 'Height': 718, 'DataSize': '5160440'}},
            {'PlayAddr': {'UrlKey': 'v2_bytevc1_540p_251145', 'UrlList': ['https://v16.tiktok.com/hevc'],
                          'Width': 1026, 'Height': 576}}]}
        post = {'id': '7699094275820129567', 'desc': 'clip', 'video': video}
        with tempfile.TemporaryDirectory() as tmp, YoutubeDL(options(tmp), auto_init=False) as ydl:
            extractor = tiktok_extractor()
            ydl.add_info_extractor(extractor)
            with patch.object(extractor, '_extract_web_data_and_status', return_value=(post, 0)), \
                 patch.object(ydl, 'process_info') as process:
                fetch(ydl, url, tmp)
            selected = process.call_args.args[0]
            self.assertIn(selected['url'], mirrors)
            self.assertEqual((selected['width'], selected['height']), (1280, 718))
            self.assertEqual((selected['vcodec'], selected['acodec']), ('h264', 'aac'))

    def test_dimensions_stay_per_rendition_and_oversize_is_still_rejected(self):
        video = {'width': 720, 'height': 1280, 'bitrateInfo': [
            {'PlayAddr': {'UrlKey': 'v1_h264_720p_800000', 'UrlList': ['https://v16.tiktok.com/large'],
                          'Width': 720, 'Height': 1284}},
            {'PlayAddr': {'UrlKey': 'v2_h264_540p_400000', 'UrlList': ['https://v16.tiktok.com/small'],
                          'Width': 560, 'Height': None}}]}
        with tempfile.TemporaryDirectory() as tmp, YoutubeDL(options(tmp), auto_init=False) as ydl:
            extractor = tiktok_extractor()
            ydl.add_info_extractor(extractor)
            formats = extractor._extract_web_formats({'video': video})
            self.assertEqual([(f['width'], f['height']) for f in formats], [(720, 1284), (576, 1024)])
            with patch.object(ydl, 'extract_info', return_value={**self.info(), 'formats': formats}), \
                 patch.object(ydl, 'process_info') as process:
                fetch(ydl, VIDEO)
            self.assertEqual(process.call_args.args[0]['url'], 'https://v16.tiktok.com/small')

    def info(self):
        def media(identifier, **kwargs):
            return {'format_id': identifier, 'url': 'https://media.example/' + identifier + '.mp4',
                    'ext': 'mp4', 'vcodec': 'h264', 'acodec': 'aac', 'width': 576, 'height': 1024,
                    'filesize': 2_000_000, **kwargs}
        return {'id': VIDEO_ID, 'title': 'TikTok fixture', 'extractor': 'TikTok', 'extractor_key': 'TikTok',
                'webpage_url': VIDEO, 'formats': [media('audio', ext='mp3', vcodec='none', width=None, height=None),
                    media('hevc', vcodec='hevc', width=720, height=1280),
                    media('opus', acodec='opus'),
                    media('too-large', filesize=MAX_BYTES + 1), media('too-tall', height=1920), media('h264')]}

    def test_real_ytdlp_selection_keeps_ready_h264_mp4_with_audio_in_limits(self):
        with tempfile.TemporaryDirectory() as tmp, YoutubeDL(options(tmp), auto_init=False) as ydl:
            with patch.object(ydl, 'extract_info', return_value=self.info()) as extract, \
                 patch.object(ydl, 'process_info') as process:
                fetch(ydl, VIDEO)
            extract.assert_called_once_with(VIDEO, download=False, process=False, ie_key='TikTok')
            self.assertEqual(process.call_args.args[0]['format_id'], 'h264')
            self.assertEqual(process.call_args.args[0]['acodec'], 'aac')

    def test_playlist_wrong_video_id_and_no_formats_are_rejected_before_download(self):
        for info in (None, {**self.info(), '_type': 'playlist'}, {**self.info(), 'id': '1111111111111111111'},
                     {**self.info(), 'formats': []}):
            ydl = SimpleNamespace(extract_info=MagicMock(return_value=info), process_ie_result=MagicMock())
            with self.assertRaises(TikTokError):
                fetch(ydl, VIDEO)
            ydl.process_ie_result.assert_not_called()

    def test_audio_only_is_not_a_video_format(self):
        info = self.info()
        info['formats'] = info['formats'][:1]
        with tempfile.TemporaryDirectory() as tmp, YoutubeDL(options(tmp), auto_init=False) as ydl:
            with patch.object(ydl, 'extract_info', return_value=info), patch.object(ydl, 'process_info') as process:
                with self.assertRaises(ExtractorError):
                    fetch(ydl, VIDEO)
                process.assert_not_called()

    def test_worker_options_are_bounded_and_have_no_session_file(self):
        config = options('/tmp/example')
        self.assertEqual(config['max_filesize'], MAX_BYTES)
        self.assertEqual(config['concurrent_fragment_downloads'], 1)
        self.assertEqual(config['buffersize'], 64 * 1024)
        self.assertFalse(config['cachedir'])
        self.assertNotIn('cookiefile', config)
        self.assertNotIn('js_runtimes', config)

    def test_pinned_impersonation_backend_is_supported_without_a_browser(self):
        from yt_dlp.networking._curlcffi import CurlCFFIRH
        with YoutubeDL({'quiet': True}, auto_init=False) as ydl:
            self.assertTrue(list(ydl._get_available_impersonate_targets()))
        self.assertIsNotNone(CurlCFFIRH)

    def test_worker_reports_format_errors_without_raw_private_details(self):
        diagnostic = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, patch('sys.argv', ['tiktok_worker.py', SHORT, tmp]), \
             patch('reels_bot.workers.tiktok.resolve_url', return_value=VIDEO), patch('yt_dlp.YoutubeDL'), \
             patch('reels_bot.workers.tiktok.fetch', side_effect=ExtractorError('Requested format is not available https://secret/private-token')), \
             patch('sys.stderr', diagnostic):
            self.assertEqual(main(), 1)
        self.assertIn('Requested format is not available', diagnostic.getvalue())
        self.assertNotIn('private-token', diagnostic.getvalue())


class TikTokDownloaderTests(unittest.IsolatedAsyncioTestCase):
    async def test_tiktok_uses_its_worker_without_instagram_cookies_or_node(self):
        with tempfile.TemporaryDirectory() as tmp:
            async def run(args, diagnostics, timeout, source):
                Path(diagnostics).write_text('')
                (Path(tmp) / 'video.mp4').write_bytes(b'test video')
                self.assertEqual(source, 'TikTok')
                return 0
            with patch('reels_bot.downloader.run_process', AsyncMock(side_effect=run)) as process:
                result = await download(SHORT, tmp, cookies='/does-not-exist/instagram.txt')
            self.assertEqual(result.name, 'video.mp4')
            args = process.call_args.args[0]
            self.assertEqual(tuple(args[1:3]), ('-m', 'reels_bot.workers.tiktok'))
            self.assertNotIn('--cookies', args)
            self.assertNotIn('--js-runtimes', args)
            self.assertFalse((Path(tmp) / 'cookies.txt').exists())

    async def test_diagnostics_are_tiktok_specific_and_do_not_expose_raw_urls(self):
        for detail, expected in (('HTTP Error 403 https://secret.example/private-token', 'TikTok запретил'),
                                 ('SHORT_LINK_UNAVAILABLE', 'прямую ссылку'),
                                 ('UNSAFE_REDIRECT', 'пределы разрешённых')):
            with tempfile.TemporaryDirectory() as tmp:
                async def run(*args):
                    (Path(tmp) / 'download.log').write_text(detail)
                    return 1
                with patch('reels_bot.downloader.run_process', AsyncMock(side_effect=run)):
                    with self.assertRaises(DownloadError) as error:
                        await download(SHORT, tmp)
            self.assertIn(expected, str(error.exception))
            self.assertNotIn('private-token', str(error.exception))
            self.assertNotIn('Instagram', str(error.exception))
            self.assertIn('Исходное сообщение не удалено', str(error.exception))

    async def test_oversized_empty_and_photo_only_results_are_not_sent_as_video(self):
        for size in (0, MAX_BYTES + 1, None):
            with tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / 'download.log').write_text('')
                if size is None:
                    (Path(tmp) / 'photo.jpg').write_bytes(b'not-a-tiktok-video')
                else:
                    with (Path(tmp) / 'video.mp4').open('wb') as output:
                        output.truncate(size)
                with patch('reels_bot.downloader.run_process', AsyncMock(return_value=0)):
                    with self.assertRaises(DownloadError):
                        await download(SHORT, tmp)

    async def test_music_render_and_unsupported_profiles_never_start_a_process(self):
        with tempfile.TemporaryDirectory() as tmp, patch('reels_bot.downloader.run_process', AsyncMock()) as process:
            for url, kwargs in ((SHORT, {'music_video': True}), ('https://www.tiktok.com/@user', {})):
                with self.assertRaises(DownloadError):
                    await download(url, tmp, **kwargs)
            process.assert_not_awaited()


class TikTokHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'bot.db')
        self.service = ReelsBot(self.store, allowed_chats=[-100])
        self.message = SimpleNamespace(chat_id=-100, message_id=7, message_thread_id=5, is_topic_message=True, text=SHORT,
            caption=None, entities=(), caption_entities=(), from_user=SimpleNamespace(full_name='Никита'),
            sender_chat=None, delete=AsyncMock(), reply_text=AsyncMock())
        self.update = SimpleNamespace(message=self.message, effective_chat=SimpleNamespace(id=-100))
        self.bot = SimpleNamespace(send_video=AsyncMock(return_value=SimpleNamespace(message_id=99,
            video=SimpleNamespace(file_id='tiktok-video-id'))))

    async def asyncTearDown(self):
        self.store.close()
        self.tmp.cleanup()

    async def fake_download(self, url, directory, cookies):
        result = Path(directory) / 'video.mp4'
        result.write_bytes(b'test mp4')
        return result

    async def test_receive_and_send_use_normal_queue_streaming_reactions_and_cache(self):
        self.store.set_auto_delete(-100, True)
        self.message.entities = [SimpleNamespace(type='url', offset=0, length=len(SHORT))]
        await self.service.receive(self.update, None)
        job = self.service.queue.get_nowait()
        self.assertEqual(job.urls, [SHORT])
        async def send(**kwargs):
            self.assertFalse(isinstance(kwargs['video'].input_file_content, bytes))
            self.assertFalse(kwargs['video'].input_file_content.closed)
            self.assertTrue(kwargs['supports_streaming'])
            self.assertEqual(kwargs['message_thread_id'], 5)
            self.assertEqual(len(kwargs['reply_markup'].inline_keyboard[0]), 4)
            self.assertEqual(len(kwargs['reply_markup'].inline_keyboard), 1)
            self.message.delete.assert_not_awaited()
            return SimpleNamespace(message_id=99, video=SimpleNamespace(file_id='tiktok-video-id'))
        self.bot.send_video.side_effect = send
        with patch('reels_bot.bot.download', self.fake_download):
            await self.service.process(job, self.bot)
        self.message.delete.assert_awaited_once()
        self.assertEqual(self.store.cached_media(-100, SHORT), ('tiktok-video-id', 'video'))
        self.assertEqual(self.store.sent_kind(-100, 7, SHORT), 'video')
        self.assertEqual(self.store.toggle_vote(-100, 99, 42, 0), [1, 0, 0, 0])

    async def test_repeated_normalized_short_url_uses_telegram_file_id(self):
        with patch('reels_bot.bot.download', self.fake_download):
            await self.service.process(Job(self.message, [SHORT], False), self.bot)
        self.message.message_id = 8
        self.message.text = SHORT + '?tracking=1'
        await self.service.receive(self.update, None)
        with patch('reels_bot.bot.download', AsyncMock()) as process:
            await self.service.process(self.service.queue.get_nowait(), self.bot)
        process.assert_not_awaited()
        self.assertEqual(self.bot.send_video.call_args.kwargs['video'], 'tiktok-video-id')

    async def test_hidden_caption_links_keep_original_attachment(self):
        self.store.set_auto_delete(-100, True)
        self.message.text = None
        self.message.caption = 'Смотреть здесь'
        self.message.caption_entities = [SimpleNamespace(type='text_link', url=SHORT)]
        await self.service.receive(self.update, None)
        job = self.service.queue.get_nowait()
        self.assertEqual(job.urls, [SHORT])
        self.assertFalse(job.delete_original)

    async def test_mixed_tiktok_instagram_youtube_links_share_one_job(self):
        self.message.text = SHORT + '\nhttps://instagram.com/reel/test/\nhttps://youtube.com/shorts/BGQWPY4IigY'
        await self.service.receive(self.update, None)
        self.assertEqual(len(self.service.queue.get_nowait().urls), 3)

    async def test_download_and_send_failures_leave_source_and_do_not_mark_success(self):
        self.store.set_auto_delete(-100, True)
        with patch('reels_bot.bot.download', AsyncMock(side_effect=DownloadError('TikTok unavailable'))):
            with self.assertRaises(DownloadError):
                await self.service.process(Job(self.message, [SHORT], True), self.bot)
        self.assertFalse(self.store.was_sent(-100, 7, SHORT))
        self.bot.send_video.side_effect = RuntimeError('Telegram failed')
        with patch('reels_bot.bot.download', self.fake_download):
            with self.assertRaises(RuntimeError):
                await self.service.process(Job(self.message, [SHORT], True), self.bot)
        self.message.delete.assert_not_awaited()
        self.assertEqual(self.store.sent_kind(-100, 7, SHORT), 'unconfirmed')
