import asyncio
import io
import json
import shutil
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from telegram.error import BadRequest, TelegramError, TimedOut

from reels_bot.bot import Job, ReelsBot, album_cache
from reels_bot.core import Store
from reels_bot.downloader import DownloadError, download, prepare_album_audio, read_album
from reels_bot.workers.instagram import PhotoError, fetch

URL = 'https://www.instagram.com/p/album/'
IMAGE = 'https://scontent.cdninstagram.com/photo.jpg'


def album_fixture(directory, count=2, audio_status='none', kinds=None):
    directory = Path(directory)
    items = []
    for index in range(count):
        kind = kinds[index] if kinds else 'photo'
        name = f'item-{index:02d}.mp4' if kind == 'video' else f'item-{index:02d}.jpg'
        (directory / name).write_bytes(b'video' if kind == 'video' else b'\xff\xd8\xffphoto' + bytes([index]))
        items.append({'file': name, 'kind': kind})
    if audio_status == 'ready':
        (directory / 'album-audio.m4a').write_bytes(b'audio')
    manifest = directory / 'album.json'
    manifest.write_text(json.dumps({'items': items, 'audio_status': audio_status}))
    return manifest


class AlbumExtractionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)

    def ydl(self, count=2, music=False):
        info = {'_type': 'playlist', 'entries': [{'formats': [], 'thumbnail': IMAGE} for _ in range(count)]}
        if music:
            info['_album_music'] = {'url': IMAGE + '?audio', 'start': 1, 'duration': 10}
        counter = 0
        def response(request):
            nonlocal counter
            counter += 1
            stream = io.BytesIO(b'\xff\xd8\xffphoto' + bytes([counter]))
            stream.headers = {}
            return stream
        return SimpleNamespace(extract_info=MagicMock(return_value=info),
                               urlopen=MagicMock(side_effect=response), process_ie_result=MagicMock())

    def test_all_photos_download_once_in_order(self):
        ydl = self.ydl(4)
        fetch(ydl, URL, self.directory)
        ydl.extract_info.assert_called_once_with(URL, download=False, process=False)
        self.assertEqual(ydl.urlopen.call_count, 4)
        data = read_album(self.directory / 'album.json')
        self.assertEqual([p.read_bytes()[-1] for p, _ in data['items']], [1, 2, 3, 4])
        self.assertEqual(data['audio_status'], 'none')

    def test_album_music_is_optional_separate_asset(self):
        ydl = self.ydl(music=True)
        fetch(ydl, URL, self.directory)
        data = json.loads((self.directory / 'album.json').read_text())
        self.assertEqual(data['audio_status'], 'pending')
        self.assertEqual(ydl.urlopen.call_count, 3)
        self.assertTrue((self.directory / 'audio.bin').exists())
        self.assertNotIn('https:', (self.directory / 'album.json').read_text())

    def test_audio_failure_does_not_break_photo_album(self):
        ydl = self.ydl(music=True)
        with patch('reels_bot.workers.instagram.save_audio', side_effect=OSError('private url must not leak')):
            fetch(ydl, URL, self.directory)
        data = read_album(self.directory / 'album.json')
        self.assertEqual(len(data['items']), 2)
        self.assertEqual(data['audio_status'], 'failed')
        self.assertNotIn('private', (self.directory / 'album.json').read_text())

    def test_media_failure_does_not_produce_partial_album_manifest(self):
        ydl = self.ydl()
        original = ydl.urlopen.side_effect
        calls = 0
        def response(request):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError('unavailable image')
            return original(request)
        ydl.urlopen.side_effect = response
        with self.assertRaises(OSError):
            fetch(ydl, URL, self.directory)
        self.assertFalse((self.directory / 'album.json').exists())

    def test_too_many_items_is_not_silently_truncated(self):
        ydl = self.ydl(21)
        with self.assertRaisesRegex(PhotoError, 'ALBUM_TOO_MANY'):
            fetch(ydl, URL, self.directory)
        ydl.urlopen.assert_not_called()

    def test_combined_size_is_limited(self):
        ydl = self.ydl()
        with patch('reels_bot.workers.instagram.MAX_ALBUM_BYTES', 12):
            with self.assertRaisesRegex(PhotoError, 'ALBUM_TOO_LARGE'):
                fetch(ydl, URL, self.directory)
        self.assertFalse((self.directory / 'album.json').exists())

    def test_manifest_cannot_escape_directory_or_duplicate_files(self):
        path = album_fixture(self.directory)
        valid = json.loads(path.read_text())
        for name in ('../secret.jpg', '/etc/passwd', 'https://evil.org/photo.jpg'):
            data = json.loads(json.dumps(valid))
            data['items'][0]['file'] = name
            path.write_text(json.dumps(data))
            with self.assertRaises(DownloadError):
                read_album(path)
        valid['items'][1] = valid['items'][0]
        path.write_text(json.dumps(valid))
        with self.assertRaises(DownloadError):
            read_album(path)

    def test_manifest_checks_media_sizes_before_sending(self):
        path = album_fixture(self.directory)
        with (self.directory / 'item-00.jpg').open('wb') as stream:
            stream.truncate(10_000_001)
        with self.assertRaises(DownloadError):
            read_album(path)

    def test_mixed_album_manifest_keeps_video_type(self):
        path = album_fixture(self.directory, kinds=['video', 'photo'])
        self.assertEqual([kind for _, kind in read_album(path)['items']], ['video', 'photo'])


class AlbumDownloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_downloader_returns_album_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = album_fixture(tmp)
            process = SimpleNamespace(returncode=0, wait=AsyncMock(return_value=0))
            with patch('reels_bot.downloader.asyncio.create_subprocess_exec', AsyncMock(return_value=process)):
                self.assertEqual(await download(URL, tmp), path)

    async def test_audio_conversion_failure_keeps_the_album(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = album_fixture(tmp, audio_status='pending')
            with patch('reels_bot.downloader.run_process', AsyncMock(return_value=0)), \
                 patch('reels_bot.downloader.prepare_album_audio', AsyncMock(side_effect=DownloadError('no audio'))):
                with self.assertLogs('reels_bot.download', level='WARNING'):
                    self.assertEqual(await download(URL, tmp), path)
            self.assertEqual(read_album(path)['audio_status'], 'failed')

    async def test_audio_conversion_starts_after_extractor_exits(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = album_fixture(tmp, audio_status='pending')
            events = []
            async def run(*args, **kwargs):
                events.append('extractor finished')
                return 0
            async def prepare(directory):
                self.assertEqual(events, ['extractor finished'])
                (Path(directory) / 'album-audio.m4a').write_bytes(b'audio')
                events.append('audio converted')
            with patch('reels_bot.downloader.run_process', run), patch('reels_bot.downloader.prepare_album_audio', prepare):
                self.assertEqual(await download(URL, tmp), path)
            self.assertEqual(events, ['extractor finished', 'audio converted'])
            self.assertEqual(read_album(path)['audio_status'], 'ready')

    async def test_audio_cancellation_is_not_swallowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            album_fixture(tmp, audio_status='pending')
            with patch('reels_bot.downloader.run_process', AsyncMock(return_value=0)), \
                 patch('reels_bot.downloader.prepare_album_audio', AsyncMock(side_effect=asyncio.CancelledError)):
                with self.assertRaises(asyncio.CancelledError):
                    await download(URL, tmp)


class AlbumHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'db')
        self.service = ReelsBot(self.store)
        self.message = SimpleNamespace(chat_id=-100, message_id=7, message_thread_id=5, is_topic_message=True,
            from_user=SimpleNamespace(full_name='Автор'), sender_chat=None,
            delete=AsyncMock(), reply_text=AsyncMock())
        self.counter = 100
        self.bot = SimpleNamespace(do_api_request=AsyncMock(side_effect=BadRequest('unsupported rich message')),
            send_media_group=AsyncMock(side_effect=self.group),
            send_audio=AsyncMock(return_value=SimpleNamespace(message_id=400, audio=SimpleNamespace(file_id='audio-id'))),
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=500)))

    async def asyncTearDown(self):
        self.store.close()
        self.tmp.cleanup()

    async def group(self, **kwargs):
        results = []
        for media in kwargs['media']:
            self.counter += 1
            result = SimpleNamespace(message_id=self.counter, photo=(), video=None)
            if media.type == 'photo':
                result.photo = [SimpleNamespace(file_id=f'photo-{self.counter}')]
            else:
                result.video = SimpleNamespace(file_id=f'video-{self.counter}')
            results.append(result)
        return results

    async def run_album(self, count=2, audio_status='none', kinds=None, url=URL):
        async def fake_download(url, directory, cookies):
            return album_fixture(directory, count, audio_status, kinds)
        with patch('reels_bot.bot.download', fake_download):
            await self.service.process(Job(self.message, [url], True), self.bot)

    async def test_album_has_all_photos_thread_author_and_one_reaction_summary(self):
        self.store.set_auto_delete(-100, True)
        await self.run_album(3)
        options = self.bot.send_media_group.call_args.kwargs
        self.assertEqual(len(options['media']), 3)
        self.assertEqual(options['message_thread_id'], 5)
        self.assertIn('Автор', options['media'][0].caption)
        for media in options['media']:
            self.assertFalse(isinstance(media.media.input_file_content, bytes))
            self.assertTrue(media.media.input_file_content.closed)
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.store.toggle_vote(-100, 500, 42, 0), [1, 0, 0, 0])
        self.assertEqual(self.store.sent_kind(-100, 7, URL), 'album')
        self.message.delete.assert_not_awaited()

    async def test_batches_always_have_two_to_ten_items(self):
        for count, expected in ((10, [10]), (11, [9, 2]), (20, [10, 10])):
            self.bot.send_media_group.reset_mock()
            await self.run_album(count, url=URL + str(count))
            actual = [len(call.kwargs['media']) for call in self.bot.send_media_group.call_args_list]
            self.assertEqual(actual, expected)

    async def test_available_audio_is_separate_streamed_reply(self):
        await self.run_album(audio_status='ready')
        options = self.bot.send_audio.call_args.kwargs
        self.assertEqual(options['reply_parameters'].message_id, 101)
        self.assertEqual(options['message_thread_id'], 5)
        self.assertFalse(isinstance(options['audio'].input_file_content, bytes))
        self.assertTrue(options['audio'].input_file_content.closed)
        self.assertIn('отдельным сообщением', self.bot.send_message.call_args.kwargs['text'])

    async def test_failed_audio_download_still_sends_whole_album(self):
        await self.run_album(audio_status='failed')
        self.bot.send_audio.assert_not_awaited()
        self.assertEqual(len(self.bot.send_media_group.call_args.kwargs['media']), 2)
        self.assertTrue(self.store.was_sent(-100, 7, URL))
        self.assertIn('не удалось', self.bot.send_message.call_args.kwargs['text'])
        self.assertIsNone(self.store.cached_media(-100, URL))

    async def test_failed_audio_send_is_not_a_failed_album(self):
        self.bot.send_audio.side_effect = BadRequest('unavailable')
        with self.assertLogs('reels_bot', level='WARNING'):
            await self.run_album(audio_status='ready')
        self.assertTrue(self.store.was_sent(-100, 7, URL))
        self.message.delete.assert_not_awaited()
        self.assertIsNone(self.store.cached_media(-100, URL))

    async def test_audio_timeout_is_not_replayed_or_mistaken_for_rejection(self):
        self.message.is_topic_message = False
        self.bot.send_audio.side_effect = TimedOut()
        with self.assertRaises(TimedOut):
            await self.run_album(audio_status='ready')
        self.assertEqual(self.store.sent_kind(-100,7,URL), 'unconfirmed')
        with self.assertRaisesRegex(DownloadError, 'Проверь чат'):
            await self.run_album(audio_status='ready')
        self.bot.send_audio.assert_awaited_once()
        self.bot.send_media_group.assert_awaited_once()
        for request in (self.bot.send_media_group, self.bot.send_audio):
            self.assertIsNone(request.call_args.kwargs['message_thread_id'])

    async def test_cached_album_and_audio_do_not_download_again(self):
        await self.run_album(audio_status='ready')
        self.message.message_id = 8
        with patch('reels_bot.bot.download', AsyncMock()) as downloader:
            await self.service.process(Job(self.message, [URL], True), self.bot)
        downloader.assert_not_awaited()
        self.assertTrue(all(isinstance(media.media, str) for media in self.bot.send_media_group.call_args.kwargs['media']))
        self.assertEqual(self.bot.send_audio.call_args.kwargs['audio'], 'audio-id')
        self.message.delete.assert_not_awaited()

    async def test_partial_group_failure_retries_only_unsent_part(self):
        calls = 0
        async def partial(**kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise BadRequest('second group failed')
            return await self.group(**kwargs)
        self.bot.send_media_group.side_effect = partial
        with self.assertRaises(TelegramError):
            await self.run_album(11)
        self.assertFalse(self.store.was_sent(-100, 7, URL))
        await self.run_album(11)
        self.assertEqual(calls, 3)
        cache = album_cache(self.store.cached_media(-100, URL)[0])
        self.assertEqual(len(cache['items']), 11)
        self.message.delete.assert_not_awaited()

    async def test_summary_retry_does_not_repeat_media_or_audio(self):
        self.bot.send_message.side_effect = [BadRequest('failed summary'), SimpleNamespace(message_id=500)]
        with self.assertRaises(TelegramError):
            await self.run_album(audio_status='ready')
        await self.run_album(audio_status='failed')  # Later metadata can differ; sent audio is remembered.
        self.bot.send_media_group.assert_awaited_once()
        self.bot.send_audio.assert_awaited_once()
        self.assertIn('отдельным сообщением', self.bot.send_message.call_args.kwargs['text'])
        self.assertTrue(self.store.was_sent(-100, 7, URL))

    async def test_invalid_cached_file_falls_back_to_download(self):
        cache = {'items': [{'kind': 'photo', 'file_id': 'old1'}, {'kind': 'photo', 'file_id': 'old2'}], 'audio': None}
        self.store.cache_media(-100, URL, json.dumps(cache), 'album')
        calls = 0
        async def send(**kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise BadRequest('Wrong file identifier/HTTP URL specified')
            return await self.group(**kwargs)
        self.bot.send_media_group.side_effect = send
        await self.run_album()
        self.assertEqual(calls, 2)
        self.assertTrue(self.store.was_sent(-100, 7, URL))

    async def test_partial_cached_album_fallback_does_not_repeat_first_group(self):
        cache = {'items': [{'kind': 'photo', 'file_id': f'old-{i}'} for i in range(11)]}
        self.store.cache_media(-100, URL, json.dumps(cache), 'album')
        calls = 0
        async def send(**kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise BadRequest('Wrong file identifier/HTTP URL specified')
            return await self.group(**kwargs)
        self.bot.send_media_group.side_effect = send
        await self.run_album(11)
        self.assertEqual([len(c.kwargs['media']) for c in self.bot.send_media_group.call_args_list], [9, 2, 2])
        self.assertTrue(self.store.was_sent(-100, 7, URL))
        self.assertEqual(len(album_cache(self.store.cached_media(-100, URL)[0])['items']), 11)

    async def test_unrelated_cached_album_error_does_not_redownload(self):
        cache = {'items': [{'kind': 'photo', 'file_id': 'one'}, {'kind': 'photo', 'file_id': 'two'}]}
        self.store.cache_media(-100, URL, json.dumps(cache), 'album')
        self.bot.send_media_group.side_effect = BadRequest('Not enough rights')
        with patch('reels_bot.bot.download', AsyncMock()) as downloader:
            with self.assertRaises(BadRequest):
                await self.service.process(Job(self.message, [URL], True), self.bot)
        downloader.assert_not_awaited()

    async def test_mixed_album_uses_input_media_video(self):
        await self.run_album(kinds=['photo', 'video'])
        self.assertEqual([m.type for m in self.bot.send_media_group.call_args.kwargs['media']], ['photo', 'video'])
        self.message.delete.assert_not_awaited()

    async def test_album_progress_survives_database_reopen(self):
        self.store.mark_album_part(-100, 7, URL, 0, 100, [{'kind': 'photo', 'file_id': 'one'}])
        self.store.close()
        self.store = Store(Path(self.tmp.name) / 'db')
        self.service.store = self.store
        self.assertEqual(self.store.album_part(-100, 7, URL, 0), (100, [{'kind': 'photo', 'file_id': 'one'}]))
        self.assertIsNone(self.store.album_part(-200, 7, URL, 0))

    async def test_changed_batch_layout_is_not_silently_skipped(self):
        self.store.mark_album_part(-100, 7, URL, 0, 100,
            [{'kind': 'photo', 'file_id': str(i)} for i in range(9)])
        with self.assertRaisesRegex(DownloadError, 'альбома изменились'):
            await self.run_album(20)
        self.bot.send_media_group.assert_not_awaited()
        self.assertFalse(self.store.was_sent(-100, 7, URL))


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg/FFprobe required; run in Docker')
class RealAlbumAudioTests(unittest.IsolatedAsyncioTestCase):
    async def test_album_audio_is_real_m4a_without_video(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            with wave.open(str(directory / 'audio.bin'), 'wb') as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(22050)
                wav.writeframes(b'\0\0' * 22050 * 4)
            (directory / 'music.json').write_text('{"start":1,"duration":2}')
            output = await prepare_album_audio(directory)
            data = json.loads(subprocess.check_output(['ffprobe', '-v', 'error', '-show_streams',
                '-show_format', '-of', 'json', str(output)]))
            self.assertEqual([s['codec_type'] for s in data['streams']], ['audio'])
            self.assertGreater(float(data['format']['duration']), 1.9)
            self.assertLess(float(data['format']['duration']), 2.2)
