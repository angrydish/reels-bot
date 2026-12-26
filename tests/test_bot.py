import asyncio
import copy
import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram.error import BadRequest

from reels_bot.bot import Job, MusicJob, ReelsBot
from reels_bot.core import Store, extract_urls, normalize_url, only_links
from reels_bot.downloader import DownloadError, RenderTimeout, download

URL = 'https://www.instagram.com/reel/De0os4tOM3t/'


class LinkTests(unittest.TestCase):
    def test_original_link(self):
        self.assertEqual(normalize_url('https://www.kkinstagram.com/reel/De0os4tOM3t/?srtk=MWViZzZuODRlc29jaw=='), URL)

    def test_post_url_keeps_post_path(self):
        self.assertEqual(normalize_url('https://www.instagram.com/p/DesUaIIsjTK/?srtk=test'),
                         'https://www.instagram.com/p/DesUaIIsjTK/')
        self.assertEqual(normalize_url('https://kkinstagram.com/p/DesUaIIsjTK/'),
                         'https://www.instagram.com/p/DesUaIIsjTK/')

    def test_reels_alias(self):
        self.assertEqual(normalize_url('https://instagram.com/reels/De0os4tOM3t/'), URL)

    def test_untrusted_hosts_and_paths(self):
        for value in ('https://instagram.com.evil.org/reel/abc/', 'https://evil.org/instagram.com/reel/abc/',
                      'https://instagram.com@evil.org/reel/abc/', 'https://instagram.com:8443/reel/abc/',
                      'file:///reel/abc/', 'https://instagram.com/stories/abc/', 'https://instagram.com/reel/../'):
            self.assertIsNone(normalize_url(value), value)

    def test_dedup_and_hidden(self):
        self.assertEqual(extract_urls(f'Текст ({URL}) {URL}', [URL]), [URL])

    def test_deletion_rules(self):
        self.assertTrue(only_links(URL + '\n' + URL))
        for text in (f'Мой комментарий {URL}', f'{URL} https://example.com', 'Привет', ''):
            self.assertFalse(only_links(text))


class StoreTests(unittest.TestCase):
    def test_crop_fix_refreshes_photos_albums_and_music_but_preserves_video_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'state.db'
            store = Store(path)
            cases = [(URL, 'photo'), (URL + 'album', 'album'), (URL + '#music-video', 'video')]
            for url, kind in [*cases, (URL + 'video', 'video')]:
                store.cache_media(1, url, 'old-id', kind)
            with store.db:
                store.db.execute('UPDATE media_cache SET version=2')
            store.mark_sent(1, 10, URL, 'photo')
            store.register_music(1, 20, URL, 'Автор')
            store.finish_music(1, 20, 30)
            store.close()
            store = Store(path)
            try:
                for url, kind in cases:
                    self.assertIsNone(store.cached_media(1, url))
                    store.cache_media(1, url, 'fixed-id', kind)
                    self.assertEqual(store.cached_media(1, url), ('fixed-id', kind))
                self.assertEqual(store.cached_media(1, URL + 'video'), ('old-id', 'video'))
                self.assertEqual(store.sent_kind(1, 10, URL), 'photo')
                self.assertEqual(store.music_action(1, 20), (URL, 'Автор', 30))
            finally:
                store.close()

    def test_persistence_and_votes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.db'
            s = Store(path)
            self.assertFalse(s.auto_delete(1))
            s.set_auto_delete(1, True)
            s.register(1, 10)
            self.assertEqual(s.toggle_vote(1, 10, 42, 0), [1, 0, 0, 0])
            self.assertEqual(s.toggle_vote(1, 10, 42, 1), [0, 1, 0, 0])
            self.assertEqual(s.toggle_vote(1, 10, 43, 1), [0, 2, 0, 0])
            s.mark_sent(1, 2, URL)
            s.close()
            s = Store(path)
            self.assertTrue(s.auto_delete(1))
            self.assertTrue(s.was_sent(1, 2, URL))
            self.assertEqual(s.toggle_vote(1, 10, 42, 1), [0, 1, 0, 0])
            self.assertIsNone(s.toggle_vote(2, 10, 42, 1))
            self.assertIsNone(s.toggle_vote(1, 10, 42, 9))
            s.close()

    def test_old_database_is_migrated_without_losing_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'old.db'
            with sqlite3.connect(path) as old:
                old.execute('CREATE TABLE sent(chat INTEGER, source INTEGER, url TEXT, PRIMARY KEY(chat,source,url))')
                old.execute('INSERT INTO sent VALUES (1,2,?)', (URL,))
            store = Store(path)
            try:
                self.assertTrue(store.was_sent(1, 2, URL))
                self.assertEqual(store.sent_kind(1, 2, URL), 'video')
                store.mark_sent(1, 3, URL, 'photo')
                self.assertEqual(store.sent_kind(1, 3, URL), 'photo')
            finally:
                store.close()

    def test_cache_is_bounded_persistent_and_scoped_to_chat(self):
        with tempfile.TemporaryDirectory() as directory, patch('reels_bot.core.CACHE_LIMIT', 2):
            path = Path(directory) / 'cache.db'
            store = Store(path)
            store.cache_media(1, URL, 'file1', 'photo')
            store.cache_media(1, 'second', 'file2', 'video')
            self.assertIsNone(store.cached_media(2, URL))
            self.assertEqual(store.cached_media(1, URL), ('file1', 'photo'))
            store.cache_media(1, 'third', 'file3', 'video')
            self.assertIsNone(store.cached_media(1, 'second'))
            store.close()
            store = Store(path)
            try:
                self.assertEqual(store.cached_media(1, URL), ('file1', 'photo'))
                store.forget_cached_media(1, URL)
                self.assertIsNone(store.cached_media(1, URL))
            finally:
                store.close()

    def test_old_photo_cache_music_state_and_actions_survive_migration(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'old-cache.db'
            with sqlite3.connect(path) as old:
                old.execute('CREATE TABLE media_cache(chat INTEGER, url TEXT, file_id TEXT NOT NULL, '
                            'kind TEXT NOT NULL, used_at INTEGER NOT NULL, PRIMARY KEY(chat,url))')
                old.execute('INSERT INTO media_cache VALUES (1,?,?,?,0)', (URL, 'photo-id', 'photo'))
            store = Store(path)
            self.assertIsNone(store.cached_media(1, URL))  # Old cache may hide the rest of a carousel.
            self.assertEqual(store.db.execute('SELECT file_id FROM media_cache').fetchone(), ('photo-id',))
            self.assertIsNone(store.cached_music(1, URL))
            store.cache_media(1, URL, 'photo-id', 'photo', music=True)
            store.register_music(1, 100, URL, 'Автор')
            store.close()
            store = Store(path)
            try:
                self.assertTrue(store.cached_music(1, URL))
                self.assertEqual(store.music_action(1, 100), (URL, 'Автор', None))
                self.assertIsNone(store.music_action(2, 100))
                store.finish_music(1, 100, 200)
                self.assertEqual(store.music_action(1, 100)[2], 200)
                self.assertEqual(store.toggle_vote(1, 200, 42, 0), [1, 0, 0, 0])
            finally:
                store.close()


class HandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'bot.db')
        self.service = ReelsBot(self.store)
        self.message = SimpleNamespace(chat_id=-100, message_id=7, message_thread_id=5, is_topic_message=True,
            text=URL, caption=None, entities=(), caption_entities=(),
            from_user=SimpleNamespace(full_name='Никита'), sender_chat=None,
            delete=AsyncMock(), reply_text=AsyncMock())
        self.bot = SimpleNamespace(
            send_video=AsyncMock(return_value=SimpleNamespace(message_id=99, video=SimpleNamespace(file_id='video-id'))),
            send_photo=AsyncMock(return_value=SimpleNamespace(message_id=100, photo=[SimpleNamespace(file_id='photo-id')])),
            edit_message_reply_markup=AsyncMock()
        )
        self.update = SimpleNamespace(message=self.message, effective_chat=SimpleNamespace(id=-100))

    async def asyncTearDown(self):
        self.store.close()
        self.tmp.cleanup()

    async def fake_download(self, url, directory, cookies):
        video = Path(directory) / 'video.mp4'
        video.write_bytes(b'test mp4')
        return video

    async def test_success_then_delete(self):
        self.store.set_auto_delete(-100, True)
        with patch('reels_bot.bot.download', self.fake_download):
            await self.service.process(Job(self.message, [URL], True), self.bot)
        self.bot.send_video.assert_awaited_once()
        self.assertEqual(self.bot.send_video.call_args.kwargs['message_thread_id'], 5)
        self.message.delete.assert_awaited_once()
        self.assertTrue(self.store.was_sent(-100, 7, URL))

    async def test_same_bytes_different_links_and_ids_still_send_each_video(self):
        service = ReelsBot(self.store, vidik_chats=[-100, -200])
        content = b'A' * 65536 + b'B'
        other = 'https://www.youtube.com/shorts/BGQWPY4IigY/'
        changed = 'https://www.instagram.com/reel/Other/'

        async def download(url, directory, cookies):
            path = Path(directory) / 'video.mp4'
            path.write_bytes(content if url != changed else content[:-1] + b'C')
            return path

        self.bot.send_video.side_effect = [
            SimpleNamespace(message_id=i, video=SimpleNamespace(
                file_id=f'file-{i}', file_unique_id=f'unique-{i}', file_size=len(content)))
            for i in range(10, 15)]
        with patch('reels_bot.bot.download', AsyncMock(side_effect=download)) as fetch, \
                patch.dict('os.environ', VIDIK_CACHE_MB='0'):
            for i, url in enumerate([URL, other, changed, other, other]):
                self.message.message_id = i+1
                self.message.chat_id = -200 if i == 4 else -100
                await service.process(Job(self.message, [url], False), self.bot)
        self.assertEqual(fetch.await_count, 4)
        self.assertEqual(self.bot.send_video.await_count, 5)
        self.assertEqual(self.bot.send_video.await_args_list[3].kwargs['video'], 'file-11')
        self.assertEqual(self.store.db.execute('SELECT card FROM deliveries ORDER BY publication').fetchall(),
                         [(1,), (1,), (3,), (1,), (5,)])
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM video_hashes WHERE sha256=?',
                         (hashlib.sha256(content).digest(),)).fetchone(), (3,))
        self.store.toggle_vote(-100, 11, 42, 0)
        self.assertEqual(self.store.counts(-100, 10), [1,0,0,0])
        self.assertEqual(self.store.counts(-100, 12), [0,0,0,0])
        self.assertEqual(self.store.counts(-200, 14), [0,0,0,0])

    async def test_download_failure_never_deletes(self):
        with patch('reels_bot.bot.download', AsyncMock(side_effect=DownloadError('no'))):
            with self.assertRaises(DownloadError):
                await self.service.process(Job(self.message, [URL], True), self.bot)
        self.message.delete.assert_not_awaited()
        self.bot.send_video.assert_not_awaited()

    async def test_send_failure_never_deletes(self):
        self.store.set_auto_delete(-100, True)
        self.bot.send_video.side_effect = RuntimeError('Telegram unavailable')
        with patch('reels_bot.bot.download', self.fake_download):
            with self.assertRaises(RuntimeError):
                await self.service.process(Job(self.message, [URL], True), self.bot)
        self.message.delete.assert_not_awaited()
        self.assertEqual(self.store.sent_kind(-100, 7, URL), 'unconfirmed')

    async def test_disabled_during_download(self):
        with patch('reels_bot.bot.download', self.fake_download):
            await self.service.process(Job(self.message, [URL], True), self.bot)
        self.message.delete.assert_not_awaited()

    async def test_partial_failure_no_delete_retry_skips_sent(self):
        self.store.set_auto_delete(-100, True)
        other = 'https://www.instagram.com/reel/other/'
        async def partial(url, directory, cookies):
            if url == other:
                raise DownloadError('no')
            return await self.fake_download(url, directory, cookies)
        job = Job(self.message, [URL, other], True)
        with patch('reels_bot.bot.download', partial):
            with self.assertRaises(DownloadError):
                await self.service.process(job, self.bot)
        self.message.delete.assert_not_awaited()
        self.assertEqual(self.bot.send_video.await_count, 1)
        with patch('reels_bot.bot.download', self.fake_download):
            await self.service.process(job, self.bot)
        self.assertEqual(self.bot.send_video.await_count, 2)
        self.message.delete.assert_awaited_once()

    async def test_queue_dedup_and_text_preservation(self):
        self.store.set_auto_delete(-100, True)
        self.message.text = 'Авторский текст ' + URL
        await self.service.receive(self.update, None)
        await self.service.receive(self.update, None)
        self.assertEqual(self.service.queue.qsize(), 1)
        self.assertFalse(self.service.queue.get_nowait().delete_original)

    async def test_caption_preserves_attachment(self):
        self.store.set_auto_delete(-100, True)
        self.message.text = None
        self.message.caption = URL
        await self.service.receive(self.update, None)
        self.assertFalse(self.service.queue.get_nowait().delete_original)

    async def test_allowlist(self):
        self.service.allowed_chats = {123}
        await self.service.receive(self.update, None)
        self.assertTrue(self.service.queue.empty())

    async def test_post_is_queued(self):
        self.message.text = 'https://www.instagram.com/p/DesUaIIsjTK/?srtk=test'
        await self.service.receive(self.update, None)
        self.assertEqual(self.service.queue.get_nowait().urls,
                         ['https://www.instagram.com/p/DesUaIIsjTK/'])

    async def test_status_distinguishes_active_and_queued_in_current_chat(self):
        self.service.pending = {(-100, 7), (-100, 8), (-200, 1), (-200, 2)}
        self.service.active = {(-100, 7), (-200, 1)}
        self.update.effective_message = self.message
        await self.service.status(self.update, None)
        reply = self.message.reply_text.call_args.args[0]
        self.assertIn('В обработке: 1\nВ очереди: 1', reply)

    async def test_active_task_visible_and_cleaned_on_cancellation(self):
        entered = asyncio.Event()
        async def process(job, bot):
            entered.set()
            await asyncio.Event().wait()
        await self.service.receive(self.update, None)
        with patch.object(self.service, 'process', process):
            task = asyncio.create_task(self.service.worker(SimpleNamespace(bot=self.bot)))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                self.assertEqual(self.service.active, {(-100, 7)})
                self.assertEqual(self.service.queue.qsize(), 0)
                self.update.effective_message = self.message
                await self.service.status(self.update, None)
                self.assertIn('В обработке: 1\nВ очереди: 0', self.message.reply_text.call_args.args[0])
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.service.active, set())
        self.assertEqual(self.service.pending, set())

    async def test_non_admin_cannot_enable_deletion(self):
        update = SimpleNamespace(effective_chat=SimpleNamespace(id=-100, type='supergroup'),
            effective_message=self.message, effective_user=SimpleNamespace(id=42))
        context = SimpleNamespace(args=['on'], bot=SimpleNamespace(
            get_chat_member=AsyncMock(return_value=SimpleNamespace(status='member'))))
        await self.service.auto_delete(update, context)
        self.assertFalse(self.store.auto_delete(-100))

    async def test_timeout_kills_downloader(self):
        process = SimpleNamespace(returncode=None, pid=999, wait=AsyncMock(return_value=None))
        async def timeout(awaitable, timeout):
            await awaitable
            raise TimeoutError
        with patch('reels_bot.downloader.asyncio.create_subprocess_exec', AsyncMock(return_value=process)), \
             patch('reels_bot.downloader.asyncio.wait_for', timeout), patch('reels_bot.downloader.os.killpg') as kill:
            with self.assertRaises(DownloadError):
                await download(URL, self.tmp.name, timeout=.01)
            kill.assert_called_once()

    async def test_upload_does_not_read_entire_video_into_memory(self):
        async def inspect(**kwargs):
            upload = kwargs['video']
            self.assertFalse(isinstance(upload.input_file_content, bytes))
            self.assertFalse(upload.input_file_content.closed)
            self.assertEqual(upload.input_file_content.tell(), 0)
            self.assertEqual(upload.input_file_content.read(4), b'test')
            return SimpleNamespace(message_id=99, video=SimpleNamespace(file_id='video-id'))
        self.bot.send_video.side_effect = inspect
        with patch('reels_bot.bot.download', self.fake_download):
            await self.service.process(Job(self.message, [URL], False), self.bot)
        upload = self.bot.send_video.call_args.kwargs['video']
        self.assertTrue(upload.input_file_content.closed)

    async def test_repeated_link_uses_telegram_cache_without_download(self):
        with patch('reels_bot.bot.download', self.fake_download):
            await self.service.process(Job(self.message, [URL], False), self.bot)
        self.message.message_id = 8
        with patch('reels_bot.bot.download', AsyncMock()) as downloader:
            await self.service.process(Job(self.message, [URL], False), self.bot)
        downloader.assert_not_awaited()
        self.assertEqual(self.bot.send_video.call_args.kwargs['video'], 'video-id')
        self.assertTrue(self.store.was_sent(-100, 8, URL))

    async def test_invalid_cached_file_is_downloaded_again_once(self):
        self.store.cache_media(-100, URL, 'expired-id', 'video')
        self.bot.send_video.side_effect = [BadRequest('Wrong file identifier/HTTP URL specified'),
            SimpleNamespace(message_id=99, video=SimpleNamespace(file_id='new-id'))]
        with patch('reels_bot.bot.download', self.fake_download):
            await self.service.process(Job(self.message, [URL], False), self.bot)
        self.assertEqual(self.bot.send_video.await_count, 2)
        self.assertEqual(self.store.cached_media(-100, URL), ('new-id', 'video'))

    async def test_unrelated_telegram_error_does_not_trigger_download(self):
        self.store.cache_media(-100, URL, 'valid-id', 'video')
        self.bot.send_video.side_effect = BadRequest('Not enough rights to send videos')
        with patch('reels_bot.bot.download', AsyncMock()) as downloader:
            with self.assertRaises(BadRequest):
                await self.service.process(Job(self.message, [URL], True), self.bot)
        downloader.assert_not_awaited()
        self.assertFalse(self.store.was_sent(-100, 7, URL))
        self.message.delete.assert_not_awaited()

    async def test_photo_and_cached_photo_preserve_original(self):
        async def photo_download(url, directory, cookies):
            photo = Path(directory) / 'photo.jpg'
            photo.write_bytes(b'\xff\xd8\xffphoto')
            return photo
        self.store.set_auto_delete(-100, True)
        with patch('reels_bot.bot.download', photo_download):
            await self.service.process(Job(self.message, [URL], True), self.bot)
        self.bot.send_photo.assert_awaited_once()
        self.assertIn('без музыки', self.bot.send_photo.call_args.kwargs['caption'])
        self.assertEqual(self.store.sent_kind(-100, 7, URL), 'photo')
        self.assertEqual(self.store.toggle_vote(-100, 100, 42, 0), [1, 0, 0, 0])
        self.message.message_id = 8
        with patch('reels_bot.bot.download', AsyncMock()) as downloader:
            await self.service.process(Job(self.message, [URL], True), self.bot)
        downloader.assert_not_awaited()
        self.assertEqual(self.bot.send_photo.call_args.kwargs['photo'], 'photo-id')
        self.message.delete.assert_not_awaited()

    async def test_retry_after_photo_does_not_delete_source(self):
        self.store.set_auto_delete(-100, True)
        self.store.mark_sent(-100, 7, URL, 'photo')
        other = 'https://www.instagram.com/reel/other/'
        with patch('reels_bot.bot.download', self.fake_download):
            await self.service.process(Job(self.message, [URL, other], True), self.bot)
        self.message.delete.assert_not_awaited()
        self.bot.send_video.assert_awaited_once()

    async def test_small_queue_rejects_extra_messages_without_pending_leak(self):
        self.assertEqual(self.service.queue.maxsize, 5)
        for message_id in range(6):
            message = copy.copy(self.message)
            message.message_id = message_id
            await self.service.receive(SimpleNamespace(message=message,
                effective_chat=self.update.effective_chat), None)
        self.assertEqual(self.service.queue.qsize(), 5)
        self.assertEqual(len(self.service.pending), 5)
        self.message.reply_text.assert_awaited_once()

    async def test_only_one_worker_is_started_and_stopped(self):
        app = SimpleNamespace(bot=SimpleNamespace(set_my_commands=AsyncMock()))
        try:
            await self.service.initialize(app)
            self.assertEqual([task.get_name() for task in self.service.workers], ['media', 'keyboards'])
        finally:
            await self.service.stop(app)
        self.assertTrue(all(worker.done() for worker in self.service.workers))

    def music_update(self, register=True):
        message = SimpleNamespace(chat_id=-100, message_id=100, message_thread_id=5, is_topic_message=True,
            chat=SimpleNamespace(id=-100), reply_text=AsyncMock(), delete=AsyncMock())
        query = SimpleNamespace(message=message, data='music', from_user=SimpleNamespace(id=42),
                                answer=AsyncMock(), edit_message_reply_markup=AsyncMock())
        if register:
            self.store.register(-100, 100)
            self.store.register_music(-100, 100, URL, 'Никита')
        return SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=-100))

    async def fake_music_render(self, url, directory, cookies):
        video = Path(directory) / 'music-video.mp4'
        video.write_bytes(b'test music mp4')
        return video

    async def test_auto_music_uses_video_cache_and_preserves_source(self):
        self.store.set_auto_delete(-100, True)
        self.service = ReelsBot(self.store, vidik_chats=[-100])
        self.message.from_user.id = 42
        self.store.cache_media(-100, URL, 'photo-id', 'photo', music=True)
        with patch('reels_bot.bot.render_music', AsyncMock(side_effect=self.fake_music_render)) as render:
            await self.service.process(Job(self.message, [URL], True), self.bot)
            self.message.message_id += 1
            self.bot.send_video.return_value = SimpleNamespace(message_id=101, video=SimpleNamespace(file_id='video-id'))
            await self.service.process(Job(self.message, [URL], True), self.bot)
        render.assert_awaited_once()
        self.bot.send_photo.assert_not_awaited()
        self.message.delete.assert_not_awaited()
        self.assertEqual(self.bot.send_video.call_args.kwargs['video'], 'video-id')
        self.assertEqual(self.store.db.execute('SELECT author_id,message FROM publications ORDER BY id').fetchall(),
                         [(42, 99), (42, 101)])
        self.assertEqual(self.bot.send_video.await_count, 2)
        self.assertEqual(self.store.db.execute('SELECT live_message FROM cards').fetchall(), [(99,)])
        self.assertEqual(self.store.db.execute('SELECT sha256 FROM video_hashes').fetchall(),
                         [(hashlib.sha256(b'test music mp4').digest(),)])
        self.store.toggle_vote(-100, 101, 42, 0)
        await self.service.sync_keyboard(self.bot)
        edit = self.bot.edit_message_reply_markup.call_args.kwargs
        self.assertEqual(edit['message_id'], 99)
        self.assertEqual(edit['reply_markup'].inline_keyboard[0][0].text, '🔥 1')

    async def test_new_web_vote_during_keyboard_edit_stays_queued(self):
        service = ReelsBot(self.store, vidik_chats=[-100])
        self.store.register(-100, 99)
        db = self.store.db
        with db:
            db.execute('INSERT INTO keyboard_updates VALUES (-100,99,1)')
        self.store.toggle_vote(-100, 99, 42, 0)

        async def change_vote(**kwargs):
            self.assertEqual(kwargs['reply_markup'].inline_keyboard[0][0].text, '🔥 1')
            self.store.toggle_vote(-100, 99, 42, 1)
            with db:
                db.execute('UPDATE keyboard_updates SET revision=2')

        self.bot.edit_message_reply_markup.side_effect = change_vote
        await service.sync_keyboard(self.bot)
        self.assertEqual(db.execute('SELECT revision FROM keyboard_updates').fetchone(), (2,))
        self.bot.edit_message_reply_markup.side_effect = None
        await service.sync_keyboard(self.bot)
        markup = self.bot.edit_message_reply_markup.call_args.kwargs['reply_markup']
        self.assertEqual(markup.inline_keyboard[0][1].text, '😂 1')
        self.assertIsNone(db.execute('SELECT revision FROM keyboard_updates').fetchone())

    @patch('reels_bot.bot.render_music', AsyncMock(side_effect=DownloadError('unavailable')))
    async def test_music_button_allows_retry_after_failed_automatic_render(self):
        async def photo_download(url, directory, cookies):
            photo = Path(directory) / 'photo.jpg'
            photo.write_bytes(b'\xff\xd8\xffphoto')
            (Path(directory) / 'photo_music.json').write_text('{"available":true}')
            return photo
        with patch('reels_bot.bot.download', photo_download):
            await self.service.process(Job(self.message, [URL], True), self.bot)
        markup = self.bot.send_photo.call_args.kwargs['reply_markup']
        self.assertEqual(markup.inline_keyboard[1][0].callback_data, 'music')
        self.assertEqual(self.store.music_action(-100, 100), (URL, 'Никита', None))
        self.assertTrue(self.store.cached_music(-100, URL))
        self.message.message_id = 8
        self.bot.send_photo.return_value = SimpleNamespace(message_id=101, photo=[SimpleNamespace(file_id='photo-id')])
        with patch('reels_bot.bot.download', AsyncMock()) as downloader:
            await self.service.process(Job(self.message, [URL], False), self.bot)
        downloader.assert_not_awaited()
        self.assertEqual(self.bot.send_photo.call_args.kwargs['reply_markup'].inline_keyboard[1][0].callback_data, 'music')
        self.assertEqual(self.store.music_action(-100, 101), (URL, 'Никита', None))

    async def test_plain_photo_does_not_get_music_button(self):
        self.store.cache_media(-100, URL, 'photo-id', 'photo', music=False)
        await self.service.process(Job(self.message, [URL], False), self.bot)
        self.assertEqual(len(self.bot.send_photo.call_args.kwargs['reply_markup'].inline_keyboard), 1)
        self.assertIsNone(self.store.music_action(-100, 100))

    async def test_legacy_photo_cache_is_refreshed_to_check_audio_once(self):
        self.store.db.execute('INSERT INTO media_cache(chat,url,file_id,kind,used_at,music) VALUES (?,?,?,?,?,NULL)',
                              (-100, URL, 'old', 'photo', 0))
        self.store.db.commit()
        with patch('reels_bot.bot.download', AsyncMock(side_effect=self.fake_download)) as downloader:
            await self.service.process(Job(self.message, [URL], False), self.bot)
        downloader.assert_awaited_once()

    async def test_music_click_only_queues_and_deduplicates(self):
        update = self.music_update()
        with patch('reels_bot.bot.render_music', AsyncMock()) as render:
            await self.service.make_music(update, None)
            await self.service.make_music(update, None)
        render.assert_not_awaited()
        self.assertEqual(self.service.queue.qsize(), 1)
        job = self.service.queue.get_nowait()
        self.assertIsInstance(job, MusicJob)
        self.assertEqual(job.key, (-100, -100))
        self.assertEqual(self.service.pending, {job.key})

    async def test_render_timeout_blocks_immediate_button_and_queued_retries_for_same_chat_link(self):
        self.store.cache_media(-100, URL, 'photo-id', 'photo', music=True)
        with patch('reels_bot.bot.time') as clock, \
             patch('reels_bot.bot.render_music', side_effect=RenderTimeout('timeout')) as render:
            clock.monotonic.return_value = 100
            clock.time_ns.return_value = 123456
            await self.service.process(Job(self.message, [URL], True), self.bot)
            self.bot.send_photo.assert_awaited_once()
            update = self.music_update(register=False)
            await self.service.make_music(update, None)
            self.assertTrue(self.service.queue.empty())
            self.assertIn('60 с', update.callback_query.answer.call_args.args[0])
            job = MusicJob(update.callback_query.message, URL, 'Никита')
            with self.assertRaisesRegex(DownloadError, 'через'):
                await self.service.process_music(job, self.bot)
            self.message.message_id += 1
            await self.service.process(Job(self.message, [URL], True), self.bot)
            render.assert_awaited_once()
            self.assertEqual(self.bot.send_photo.await_count, 2)
            self.assertIsNone(self.service.render_delay(-200, URL))
            self.assertIsNone(self.service.render_delay(-100, URL + 'other'))

            clock.monotonic.return_value = 160
            render.side_effect = self.fake_music_render
            await self.service.make_music(update, None)
            await self.service.process_music(self.service.queue.get_nowait(), self.bot)
            self.bot.send_video.assert_awaited_once()
            self.assertEqual(render.await_count, 2)

    async def test_music_click_rejects_unknown_or_completed_action(self):
        update = self.music_update(register=False)
        await self.service.make_music(update, None)
        self.assertTrue(self.service.queue.empty())
        self.store.register_music(-100, 100, URL, 'Никита')
        self.store.finish_music(-100, 100, 99)
        await self.service.make_music(update, None)
        self.assertTrue(self.service.queue.empty())

    async def test_music_click_respects_allowlist_and_full_queue(self):
        update = self.music_update()
        self.service.allowed_chats = {123}
        await self.service.make_music(update, None)
        self.assertTrue(self.service.queue.empty())
        self.service.allowed_chats = set()
        for _ in range(5):
            self.service.queue.put_nowait(Job(self.message, [URL], False))
        await self.service.make_music(update, None)
        self.assertEqual(self.service.queue.qsize(), 5)
        self.assertEqual(self.service.pending, set())

    async def test_photo_vote_does_not_remove_music_button(self):
        update = self.music_update()
        update.callback_query.data = 'r:0'
        await self.service.react(update, None)
        markup = update.callback_query.edit_message_reply_markup.call_args.kwargs['reply_markup']
        self.assertEqual(markup.inline_keyboard[0][0].text, '🔥 1')
        self.assertEqual(markup.inline_keyboard[1][0].callback_data, 'music')

    async def test_music_video_preserves_photo_votes_thread_and_author(self):
        update = self.music_update()
        self.store.toggle_vote(-100, 100, 42, 0)
        job = MusicJob(update.callback_query.message, URL, 'Никита')
        with patch('reels_bot.bot.render_music', self.fake_music_render):
            await self.service.process_music(job, self.bot)
        options = self.bot.send_video.call_args.kwargs
        self.assertEqual(options['message_thread_id'], 5)
        self.assertEqual(options['reply_parameters'].message_id, 100)
        self.assertIn('Никита', options['caption'])
        self.assertFalse(isinstance(options['video'].input_file_content, bytes))
        self.assertEqual(self.store.music_action(-100, 100)[2], 99)
        self.assertEqual(self.store.counts(-100, 100), [1, 0, 0, 0])
        self.assertEqual(self.store.toggle_vote(-100, 99, 42, 1), [0, 1, 0, 0])
        markup = self.bot.edit_message_reply_markup.call_args.kwargs['reply_markup']
        self.assertEqual(len(markup.inline_keyboard), 1)
        update.callback_query.message.delete.assert_not_awaited()
        with patch('reels_bot.bot.render_music', AsyncMock()) as render:
            await self.service.process_music(job, self.bot)
        render.assert_not_awaited()
        self.assertEqual(self.bot.send_video.await_count, 1)

    async def test_music_video_cache_avoids_second_render(self):
        update = self.music_update()
        self.store.cache_media(-100, URL + '#music-video', 'rendered-id', 'video')
        with patch('reels_bot.bot.render_music', AsyncMock()) as render:
            await self.service.process_music(MusicJob(update.callback_query.message, URL, 'Никита'), self.bot)
        render.assert_not_awaited()
        self.assertEqual(self.bot.send_video.call_args.kwargs['video'], 'rendered-id')

    async def test_music_failure_keeps_photo_and_allows_retry(self):
        update = self.music_update()
        await self.service.make_music(update, None)
        with patch('reels_bot.bot.render_music', AsyncMock(side_effect=DownloadError('Музыка недоступна'))):
            task = asyncio.create_task(self.service.worker(SimpleNamespace(bot=self.bot)))
            try:
                with self.assertLogs('reels_bot', level='WARNING'):
                    await asyncio.wait_for(self.service.queue.join(), 1)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.bot.send_video.assert_not_awaited()
        update.callback_query.message.reply_text.assert_awaited_once()
        update.callback_query.message.delete.assert_not_awaited()
        self.assertIsNone(self.store.music_action(-100, 100)[2])
        self.assertEqual(self.service.pending, set())
        await self.service.make_music(update, None)
        self.assertEqual(self.service.queue.qsize(), 1)

    async def test_download_and_music_render_share_one_worker(self):
        update = self.music_update()
        await self.service.receive(self.update, None)
        await self.service.make_music(update, None)
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def process(job, bot):
            calls.append('download')
            entered.set()
            await release.wait()
            calls.append('download finished')
        async def process_music(job, bot):
            calls.append('render')
        with patch.object(self.service, 'process', process), patch.object(self.service, 'process_music', process_music):
            task = asyncio.create_task(self.service.worker(SimpleNamespace(bot=self.bot)))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                self.assertEqual(calls, ['download'])
                release.set()
                await asyncio.wait_for(self.service.queue.join(), 1)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(calls, ['download', 'download finished', 'render'])
        self.assertEqual(self.service.pending, set())


if __name__ == '__main__':
    unittest.main()
