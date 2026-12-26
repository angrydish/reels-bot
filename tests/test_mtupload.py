import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram import InputFile
from telegram.error import BadRequest, TimedOut

from reels_bot.bot import Job, ReelsBot
from reels_bot.core import Store
from reels_bot.download_limits import MAX_LARGE_VIDEO_BYTES, MAX_MEDIA_BYTES
from reels_bot.downloader import DownloadError, download
from reels_bot.mtupload import MTUpload

URL = 'https://www.instagram.com/reel/Example123/'


def sparse_mp4(directory, size):
    path = Path(directory) / 'video.mp4'
    with path.open('wb') as stream:
        stream.truncate(size)
    return path


class UploadTests(unittest.IsolatedAsyncioTestCase):
    def test_optional_independent_of_web(self):
        with patch.dict(os.environ, {'VIDIK_ENABLED': 'false', 'VIDIK_API_ID': '123'}, clear=True):
            self.assertIsNone(MTUpload.configured('test'))
            os.environ['VIDIK_API_HASH'] = 'test'
            self.assertIsNone(MTUpload.configured('test'))
            os.environ['VIDIK_API_HASH'] = 'a' * 32
            self.assertIsNotNone(MTUpload.configured('test'))

    async def test_only_single_instagram_download_can_exceed_48_mb(self):
        for url, enabled, size, accepted in (
                (URL, False, MAX_MEDIA_BYTES + 1, False),
                ('https://www.tiktok.com/@demo/video/1234567890123456789/', True, MAX_MEDIA_BYTES + 1, False),
                (URL, True, MAX_LARGE_VIDEO_BYTES, True),
                (URL, True, MAX_LARGE_VIDEO_BYTES + 1, False)):
            with self.subTest(url=url, size=size), tempfile.TemporaryDirectory() as tmp:
                async def worker(args, log, timeout, source, **kwargs):
                    self.assertEqual('--large-video' in args, enabled and url == URL)
                    sparse_mp4(tmp, size)
                    return 0
                with patch('reels_bot.downloader.run_process', worker):
                    if accepted:
                        path = await download(url, tmp, large_video=enabled)
                        self.assertEqual(path.stat().st_size, size)
                    else:
                        with self.assertRaisesRegex(DownloadError, '48 МБ|200 МБ'):
                            await download(url, tmp, large_video=enabled)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'needs FFmpeg')
    async def test_real_probe_cover_and_mtproto_document_without_chat_send(self):
        from pyrogram import raw
        from pyrogram.file_id import FileId, FileType
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'video.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=size=360x640:rate=1',
                            '-t', '2', '-threads', '1', '-c:v', 'libx264', str(path)], check=True)
            with path.open('ab') as stream:
                stream.write((MAX_LARGE_VIDEO_BYTES - stream.tell()).to_bytes(4, 'big') + b'free')
                stream.truncate(MAX_LARGE_VIDEO_BYTES)
            uploader = MTUpload('test', 1, 'test')
            async def invoke(query):
                self.assertIsInstance(query, raw.functions.messages.UploadMedia)
                self.assertIsInstance(query.peer, raw.types.InputPeerSelf)
                self.assertEqual(query.media.thumb.name, 'cover.jpg')
                attr = query.media.attributes[0]
                self.assertEqual((attr.w, attr.h, attr.duration, attr.supports_streaming), (360, 640, 2, True))
                return SimpleNamespace(document=SimpleNamespace(
                    id=42, access_hash=10, dc_id=2, file_reference=b'ref', size=path.stat().st_size,
                    mime_type='video/mp4', attributes=[attr]))
            uploader.client = SimpleNamespace(invoke=invoke, save_file=AsyncMock(
                side_effect=[SimpleNamespace(), SimpleNamespace()]))
            fid = FileId.decode(await uploader.upload(path))
            self.assertEqual((fid.media_id, fid.file_type, fid.file_reference), (42, FileType.VIDEO, b'ref'))
            self.assertEqual(uploader.client.save_file.await_args_list[0].args, (path,))
            self.assertTrue(path.with_suffix('.jpg').read_bytes().startswith(b'\xff\xd8'))


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'bot.db')
        self.addCleanup(self.store.close)
        self.store.set_auto_delete(-123, True)
        self.service = ReelsBot(self.store, vidik_chats=[-123])
        self.service.uploader = SimpleNamespace(upload=AsyncMock(return_value='staged'))
        self.message = SimpleNamespace(chat_id=-123, message_id=7, message_thread_id=5, is_topic_message=True,
                                       from_user=SimpleNamespace(full_name='Автор', id=2), sender_chat=None,
                                       delete=AsyncMock())
        self.job = Job(self.message, [URL], True)
        self.size = 53_480_000
        self.bot = SimpleNamespace(send_video=AsyncMock(return_value=SimpleNamespace(
            message_id=98, video=SimpleNamespace(file_id='confirmed', file_size=self.size))))

        async def fetch(url, directory, cookies, *, large_video):
            self.assertTrue(large_video)
            return sparse_mp4(directory, self.size)
        self.enterContext(patch('reels_bot.bot.download', fetch))

    async def test_one_send_in_topic_reactions_index_cache_and_deletion(self):
        await self.service.process(self.job, self.bot)
        self.service.uploader.upload.assert_awaited_once()
        self.bot.send_video.assert_awaited_once()
        options = self.bot.send_video.await_args.kwargs
        self.assertEqual((options['chat_id'], options['message_thread_id'], options['video']), (-123, 5, 'staged'))
        self.assertTrue(options['supports_streaming'])
        self.assertEqual(options['caption'], 'Принёс: Автор')
        self.assertEqual(len(options['reply_markup'].inline_keyboard[0]), 4)
        self.assertEqual(self.store.toggle_vote(-123, 98, 3, 0), [1, 0, 0, 0])
        self.assertEqual(self.store.sent_kind(-123, 7, URL), 'video')
        self.assertEqual(self.store.cached_media(-123, URL), ('confirmed', 'video'))
        self.assertEqual(self.store.db.execute('SELECT length(sha256) FROM video_hashes').fetchall(), [(32,)])
        self.assertEqual(self.store.db.execute('''SELECT topic,message,file_id,file_size FROM publications
            JOIN attachments ON publication=publications.id''').fetchone(), (5, 98, 'confirmed', self.size))
        self.message.delete.assert_awaited_once()
        self.message.message_id = 8
        self.message.is_topic_message = False
        await self.service.process(self.job, self.bot)
        self.assertEqual(self.bot.send_video.await_args.kwargs['video'], 'confirmed')
        self.assertIsNone(self.bot.send_video.await_args.kwargs['message_thread_id'])
        self.service.uploader.upload.assert_awaited_once()

    async def test_limit_inclusive_uses_normal_multipart(self):
        self.size = MAX_MEDIA_BYTES
        await self.service.process(self.job, self.bot)
        self.service.uploader.upload.assert_not_awaited()
        self.assertIsInstance(self.bot.send_video.await_args.kwargs['video'], InputFile)

    async def test_timeout_and_replay_do_not_duplicate_or_delete(self):
        self.bot.send_video.side_effect = TimedOut()
        for _ in range(2):
            with self.assertRaisesRegex(DownloadError, 'Проверь чат'):
                await self.service.process(self.job, self.bot)
        self.bot.send_video.assert_awaited_once()
        self.assertIsNone(self.store.cached_media(-123, URL))
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM publications').fetchone()[0], 0)
        self.message.delete.assert_not_awaited()

    async def test_explicit_rejection_and_upload_failure_keep_source(self):
        self.service.uploader.upload.side_effect = DownloadError('upload failed')
        with self.assertRaises(DownloadError):
            await self.service.process(self.job, self.bot)
        self.bot.send_video.assert_not_awaited()
        self.service.uploader.upload.side_effect = None
        self.bot.send_video.side_effect = BadRequest('invalid media')
        with self.assertRaises(BadRequest):
            await self.service.process(self.job, self.bot)
        self.assertFalse(self.store.was_sent(-123, 7, URL))
        self.message.delete.assert_not_awaited()
