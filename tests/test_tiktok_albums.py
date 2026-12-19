import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from yt_dlp import YoutubeDL

from reels_bot.bot import Job, ReelsBot
from reels_bot.core import Store, extract_urls, normalize_url
from reels_bot.download_limits import DownloadLimitExceeded
from reels_bot.downloader import DownloadError, download, failure_message, read_album
from reels_bot.workers.tiktok import TikTokError, fetch, media_url, options, resolve_url, save_asset, tiktok_extractor

SHORT = 'https://vt.tiktok.com/ZSpNGABeo/'
POST_ID = '7704379303017909512'
PHOTO = f'https://www.tiktok.com/@svp_dev/photo/{POST_ID}/'
VIDEO = PHOTO.replace('/photo/', '/video/')
IMAGE = 'https://p16-sign.tiktokcdn-us.com/image.jpg?private=signature'
AUDIO = 'https://sf16-music.tiktokcdn.com/audio.mp3?private=signature'
JPEG = b'\xff\xd8\xffphoto'


def raw_post(count=2, music=True):
    return {'id': POST_ID, 'imagePost': {'cover': {'urlList': ['https://evil.example/crop.jpg']},
            'images': [{'imageURL': {'urlList': [IMAGE + f'&index={i}']},
                        'imageWidth': 1180, 'imageHeight': 1198} for i in range(count)]},
            'music': {'playUrl': AUDIO, 'duration': 60} if music else {}}


def response(url=IMAGE, body=JPEG, headers=None):
    stream = io.BytesIO(body)
    stream.headers = headers or {}
    stream.url = url
    return stream


def album_client(raw=None):
    extractor = tiktok_extractor()
    info = extractor._parse_aweme_video_web(raw or raw_post(), VIDEO, POST_ID)
    return SimpleNamespace(extract_info=MagicMock(return_value=info),
                           process_ie_result=MagicMock(),
                           urlopen=MagicMock(side_effect=lambda req: response(req.url,
                               b'audio' if req.url == AUDIO else JPEG)))


class TikTokAlbumTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    client = staticmethod(album_client)

    def test_direct_photo_short_redirect_and_hidden_links_are_supported(self):
        self.assertEqual(normalize_url(PHOTO.replace('www.', 'm.') + '?tracking=1'), PHOTO)
        self.assertEqual(extract_urls('Фото', [PHOTO, SHORT]), [PHOTO, SHORT])
        result = MagicMock()
        result.__enter__.return_value = SimpleNamespace(status_code=301, headers={'Location': PHOTO},
                                                       raise_for_status=MagicMock())
        session = SimpleNamespace(head=MagicMock(return_value=result))
        self.assertEqual(resolve_url(SHORT, session), PHOTO)
        session.head.assert_called_once()
        self.assertFalse(session.head.call_args.kwargs['allow_redirects'])
        self.assertEqual(resolve_url(PHOTO, session), PHOTO)
        session.head.assert_called_once()

    def test_photo_and_video_extractor_share_same_post_metadata_without_generic(self):
        for url in (PHOTO, VIDEO):
            with YoutubeDL(options(self.root), auto_init=False) as ydl:
                extractor = tiktok_extractor()
                self.assertTrue(extractor.suitable(url))
                self.assertFalse(extractor.suitable('https://www.tiktok.com/@svp_dev'))
                ydl.add_info_extractor(extractor)
                with patch.object(extractor, '_extract_web_data_and_status', return_value=(raw_post(), 0)) as get:
                    info = ydl.extract_info(url, download=False, process=False, ie_key='TikTok')
                self.assertEqual(info['_tiktok_images'], raw_post()['imagePost']['images'])
                self.assertEqual(info['_tiktok_music']['playUrl'], AUDIO)
                self.assertEqual(get.call_args.args[0], VIDEO.rstrip('/'))
                self.assertEqual(get.call_args.args[1], POST_ID)

    def test_all_images_in_order_and_music_as_separate_bounded_asset(self):
        client = self.client()
        fetch(client, PHOTO, self.root)
        data = read_album(self.root / 'album.json')
        self.assertEqual([path.name for path, _ in data['items']], ['item-00.jpg', 'item-01.jpg'])
        self.assertEqual(data['audio_status'], 'pending')
        self.assertEqual([call.args[0].url for call in client.urlopen.call_args_list],
                         [IMAGE + '&index=0', IMAGE + '&index=1', AUDIO])
        self.assertEqual(json.loads((self.root / 'music.json').read_text()), {'start': 0, 'duration': 30})
        self.assertNotIn('https:', (self.root / 'album.json').read_text())
        self.assertNotIn('signature', (self.root / 'music.json').read_text())
        client.process_ie_result.assert_not_called()

    def test_photo_data_on_video_url_is_not_mistaken_for_audio_only_video(self):
        client = self.client(raw_post(music=False))
        fetch(client, VIDEO, self.root)
        self.assertEqual(read_album(self.root / 'album.json')['audio_status'], 'none')
        client.process_ie_result.assert_not_called()

    def test_foreign_credentials_ports_and_local_asset_urls_are_rejected(self):
        for url in ('https://tiktokcdn.com.evil.org/a', 'https://evil.org/a',
                    'http://p16.tiktokcdn.com/a', 'https://p16.tiktokcdn.com:443/a',
                    'https://user:secret@p16.tiktokcdn.com/a', 'file:///etc/passwd',
                    'https://127.0.0.1/a', 'https://[broken'):
            self.assertFalse(media_url(url))
            client = SimpleNamespace(urlopen=MagicMock())
            with self.assertRaises(TikTokError):
                save_asset(client, [url], self.root, 'photo')
            client.urlopen.assert_not_called()

    def test_media_request_fallback_is_bounded_and_rejects_html_and_partial_files(self):
        client = SimpleNamespace(urlopen=MagicMock(side_effect=lambda req: response(req.url, b'<html>blocked</html>')))
        with self.assertRaises(TikTokError):
            save_asset(client, [IMAGE + f'&i={i}' for i in range(10)], self.root, 'photo')
        self.assertEqual(client.urlopen.call_count, 3)
        self.assertFalse(list(self.root.iterdir()))

    def test_asset_sizes_are_checked_with_or_without_content_length(self):
        for audio, marker in ((False, 'PHOTO_TOO_LARGE'), (True, 'MUSIC_TOO_LARGE')):
            for headers in ({}, {'Content-Length': '100'}):
                client = SimpleNamespace(urlopen=MagicMock(return_value=response(IMAGE, JPEG * 10, headers)))
                with patch('reels_bot.workers.tiktok.MAX_PHOTO_BYTES', 8), patch('reels_bot.workers.tiktok.MAX_AUDIO_BYTES', 8):
                    with self.assertRaisesRegex(TikTokError, marker):
                        save_asset(client, [IMAGE], self.root, 'asset', audio=audio)
                self.assertFalse(list(self.root.iterdir()))

    def test_missing_image_does_not_publish_partial_album(self):
        raw = raw_post()
        raw['imagePost']['images'][1] = {'thumbnail': IMAGE}
        with self.assertRaisesRegex(TikTokError, 'PHOTO_UNAVAILABLE'):
            fetch(self.client(raw), PHOTO, self.root)
        self.assertFalse((self.root / 'album.json').exists())

    def test_count_and_total_size_limits_do_not_truncate_the_album(self):
        for count, diagnostic in ((0, 'ALBUM_UNAVAILABLE'), (21, 'ALBUM_TOO_MANY')):
            client = self.client(raw_post(count=count))
            with self.assertRaisesRegex(TikTokError, diagnostic):
                fetch(client, PHOTO, self.root)
            client.urlopen.assert_not_called()
        with patch('reels_bot.workers.tiktok.MAX_ALBUM_BYTES', len(JPEG)):
            with self.assertRaisesRegex(TikTokError, 'ALBUM_TOO_LARGE'):
                fetch(self.client(), PHOTO, self.root)
        self.assertFalse((self.root / 'album.json').exists())

    def test_wrong_post_id_is_rejected_before_any_cdn_request(self):
        raw = raw_post()
        raw['id'] = '1111111111111111111'
        client = self.client(raw)
        with self.assertRaises(TikTokError):
            fetch(client, PHOTO, self.root)
        client.urlopen.assert_not_called()

    def test_optional_music_failure_preserves_all_photos(self):
        client = self.client()
        original = client.urlopen.side_effect
        client.urlopen.side_effect = lambda req: response(AUDIO, b'') if req.url == AUDIO else original(req)
        fetch(client, PHOTO, self.root)
        data = read_album(self.root / 'album.json')
        self.assertEqual(len(data['items']), 2)
        self.assertEqual(data['audio_status'], 'failed')
        self.assertFalse((self.root / 'audio.bin').exists())

    def test_global_budget_failure_cannot_be_swallowed_as_optional_audio(self):
        client = self.client()
        original = client.urlopen.side_effect
        def get(req):
            if req.url == AUDIO:
                raise DownloadLimitExceeded('DOWNLOAD_BUDGET_EXCEEDED')
            return original(req)
        client.urlopen.side_effect = get
        with self.assertRaises(DownloadLimitExceeded):
            fetch(client, PHOTO, self.root)
        self.assertFalse((self.root / 'album.json').exists())

    def test_tiktok_errors_do_not_blame_instagram_cookies(self):
        for detail in ('No video formats found', 'PHOTO_UNAVAILABLE'):
            message = failure_message('TikTok', detail)
            self.assertNotIn('Instagram', message)
            self.assertNotIn('cookies', message)
            self.assertIn('Исходное сообщение не удалено.', message)


class TikTokAlbumPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_album_reuses_pipeline_without_cookies_or_music_render_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = album_client()
            async def run(args, diagnostics, timeout, source):
                self.assertEqual(tuple(args[1:3]), ('-m', 'reels_bot.workers.tiktok'))
                self.assertNotIn('--cookies', args)
                self.assertNotIn('--music-video', args)
                fetch(client, PHOTO, root)
                return 0
            async def audio(directory):
                (Path(directory) / 'album-audio.m4a').write_bytes(b'audio')
            with patch('reels_bot.downloader.run_process', run), patch('reels_bot.downloader.prepare_album_audio', audio):
                album = await download(SHORT, root, cookies='/nonexistent-instagram-cookie')
            self.assertEqual(read_album(album)['audio_status'], 'ready')
            self.assertFalse((root / 'cookies.txt').exists())

    async def test_real_handler_sends_album_audio_reactions_and_caches_without_deleting_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / 'state.db')
            try:
                service = ReelsBot(store, vidik_chats=[-100])
                message = SimpleNamespace(chat_id=-100, message_id=7, message_thread_id=5,
                    from_user=SimpleNamespace(full_name='Никита'), sender_chat=None, delete=AsyncMock())
                blocks = [{'type': 'slideshow', 'blocks': [
                    {'type': 'photo', 'photo': [{'file_id': f'p{i}', 'width': 640}]} for i in range(2)]},
                    {'type': 'audio', 'audio': {'file_id': 'song', 'duration': 20}}]
                bot = SimpleNamespace(do_api_request=AsyncMock(return_value={
                    'message_id': 100, 'rich_message': {'blocks': blocks}}))
                async def assets(url, directory, cookies):
                    fetch(album_client(), PHOTO, directory)
                    path = Path(directory) / 'album.json'
                    data = json.loads(path.read_text())
                    data['audio_status'] = 'ready'
                    (Path(directory) / 'album-audio.m4a').write_bytes(b'audio')
                    path.write_text(json.dumps(data))
                    return path
                store.set_auto_delete(-100, True)
                with patch('reels_bot.bot.download', assets):
                    await service.process(Job(message, [SHORT], True), bot)
                bot.do_api_request.assert_awaited_once()
                params = bot.do_api_request.call_args.kwargs['api_kwargs']
                self.assertEqual(len(params['rich_message']['blocks'][1]['blocks']), 2)
                self.assertIn('soundtrack', params)
                self.assertEqual(store.toggle_vote(-100, 100, 42, 0), [1, 0, 0, 0])
                self.assertEqual(store.db.execute('SELECT file_id,width,duration FROM attachments ORDER BY position').fetchall(),
                                 [('p0', 640, None), ('p1', 640, None), ('song', None, 20)])
                self.assertEqual(store.sent_kind(-100, 7, SHORT), 'album')
                self.assertEqual(store.cached_media(-100, SHORT)[1], 'album')
                message.delete.assert_not_awaited()
                message.message_id = 8
                with patch('reels_bot.bot.download', AsyncMock()) as get:
                    await service.process(Job(message, [SHORT], False), bot)
                get.assert_not_awaited()
            finally:
                store.close()

    async def test_one_photo_without_track_returns_plain_photo(self):
        async def run(args, diagnostics, timeout, source):
            fetch(album_client(raw_post(count=1, music=False)), PHOTO, diagnostics.parent)
            return 0

        with tempfile.TemporaryDirectory() as tmp, patch('reels_bot.downloader.run_process', run):
            photo = await download(SHORT, tmp)
            self.assertEqual(photo.read_bytes(), JPEG)
            self.assertFalse(json.loads((photo.parent / 'photo_music.json').read_text())['available'])

    async def test_one_photo_uses_original_track_without_second_download(self):
        async def run(args, diagnostics, timeout, source):
            fetch(album_client(raw_post(count=1)), PHOTO, diagnostics.parent)
            return 0

        async def render(photo, audio, metadata):
            self.assertEqual(photo.read_bytes(), JPEG)
            self.assertEqual(audio.read_bytes(), b'audio')
            self.assertLessEqual(json.loads(metadata.read_text())['duration'], 30)
            output = photo.parent / 'music-video.mp4'
            output.write_bytes(b'video')
            return output

        store = Store(':memory:')
        self.addCleanup(store.close)
        bot = SimpleNamespace(send_video=AsyncMock(return_value=SimpleNamespace(
            message_id=100, video=SimpleNamespace(file_id='clip'))))
        message = SimpleNamespace(chat_id=-100, message_id=7, message_thread_id=None,
            from_user=SimpleNamespace(full_name='Автор'), sender_chat=None, delete=AsyncMock())
        with patch('reels_bot.downloader.run_process', AsyncMock(side_effect=run)) as worker, \
             patch('reels_bot.bot.render_files', render):
            await ReelsBot(store).process(Job(message, [SHORT], True), bot)
        worker.assert_awaited_once()
        bot.send_video.assert_awaited_once()
        self.assertEqual(store.sent_kind(-100, 7, SHORT), 'music')
