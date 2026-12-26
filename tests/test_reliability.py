import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from telegram.error import BadRequest, Forbidden, RetryAfter, TimedOut

from reels_bot.bot import Job, MusicJob, ReelsBot
from reels_bot.core import Store, only_links
from reels_bot.downloader import DownloadError
from reels_bot.vk_bridge import VKBridge, VKConfig
from reels_bot.workspace import reclaim, workspace

URL = 'https://vt.tiktok.com/Example/'
OTHER = 'https://www.instagram.com/p/Other/'


def incoming(mid, text=URL):
    message = NS(message_id=mid, chat_id=-101, is_topic_message=True, message_thread_id=8,
                 text=text, entities=[NS(type='url', offset=0, length=len(text))],
                 from_user=NS(id=42, full_name='Анна'), sender_chat=None, delete=AsyncMock(), reply_text=AsyncMock())
    return NS(message=message, effective_chat=NS(id=-101))


def video(mid):
    return NS(message_id=mid, video=NS(file_id=f'video{mid}', file_size=20))


class Reliability(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'bot.db'
        self.bot = NS(send_video=AsyncMock(return_value=video(101)), send_message=AsyncMock(),
                      edit_message_reply_markup=AsyncMock(), set_my_commands=AsyncMock())
        self.open()

    def open(self):
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.db = self.store.db
        self.service = ReelsBot(self.store, vidik_chats=[-101])

    def test_only_abandoned_owned_workspace_is_removed(self):
        root = self.path.parent
        orphan = root / 'vidik-job-dead'
        orphan.mkdir(mode=0o700)
        (orphan / '.active').touch()
        (orphan / 'cookies.txt').write_text('fixture')
        other = root / 'vidik-job-unrelated'
        other.mkdir(mode=0o700)
        with patch('tempfile.tempdir', str(root)), workspace() as name:
            reclaim(root)
            self.assertTrue(Path(name).exists())
            self.assertFalse(orphan.exists())
            self.assertTrue(other.exists())

    async def test_only_exact_visible_links_and_edit_revokes_delete(self):
        self.store.set_auto_delete(-101, True)
        for text in (URL+'?x=1,'+OTHER, URL+'?x=1,потом', URL+'?x=https://example.com',
                     URL+'?u=https%3A%2F%2Fexample.com', '😀'+URL):
            self.assertFalse(only_links(text))
        self.assertFalse(only_links(URL, [NS(type='text_link')]))
        self.assertFalse(only_links(URL, [NS(type='url',offset=0,length=len(URL)-1)]))
        self.assertTrue(only_links(URL+' '+OTHER, [NS(type='url',offset=0,length=len(URL)),
                        NS(type='url',offset=len(URL)+1,length=len(OTHER))]))
        update = incoming(1)
        await self.service.receive(update, None)
        job = self.service.queue.get_nowait()
        self.assertTrue(job.delete_original)
        async def edit(**kwargs):
            await self.service.receive(NS(edited_message=incoming(1, 'Новый текст').message), None)
            return video(101)
        self.bot.send_video.side_effect = edit
        self.store.cache_media(-101, URL, 'cached', 'video')
        await self.service.process(job, self.bot)
        update.message.delete.assert_not_awaited()

    async def test_one_active_and_five_waiting_survive_shutdown_and_reopen(self):
        app = NS(bot=self.bot)
        entered = asyncio.Event()
        async def wait(*args):
            entered.set()
            await asyncio.Future()
        self.store.set_auto_delete(-101, True)
        with patch('reels_bot.bot.download', wait):
            await self.service.initialize(app)
            for mid in range(1,7):
                await self.service.receive(incoming(mid), None)
                if mid == 1:
                    await asyncio.wait_for(entered.wait(), 2)
            await self.service.stop(app)
        self.open()
        self.assertEqual(self.db.execute('SELECT count(*) FROM tg_jobs').fetchone()[0], 6)
        self.store.cache_media(-101, URL, 'cached', 'video')
        self.bot.send_video.side_effect = [video(i) for i in range(101,107)]
        await self.service.initialize(app)
        try:
            await asyncio.wait_for(self.service.queue.join(), 3)
            self.assertEqual(self.bot.send_video.await_count, 6)
            self.assertFalse(self.db.execute('SELECT * FROM tg_jobs').fetchall())
            self.assertEqual(self.db.execute('SELECT source,topic,author_id FROM publications ORDER BY id').fetchall(),
                             [(i,8,42) for i in range(1,7)])
        finally:
            await self.service.stop(app)

    async def test_restart_after_unknown_send_skips_it_and_keeps_remaining_work(self):
        update = incoming(1, URL+' '+OTHER)
        await self.service.receive(update, None)
        self.store.cache_media(-101, URL, 'cached', 'video')
        self.bot.send_video.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.service.process(self.service.queue.get_nowait(), self.bot)
        self.store.close()
        self.open()
        self.service.recover()
        self.store.cache_media(-101, OTHER, 'second', 'video')
        self.bot.send_video.side_effect = None
        with self.assertRaisesRegex(DownloadError, 'Проверь чат'):
            await self.service.process(self.service.queue.get_nowait(), self.bot)
        self.assertEqual([x.kwargs['video'] for x in self.bot.send_video.await_args_list], ['cached','second'])

    async def test_index_replay_only_and_changed_allowlist(self):
        self.store.cache_media(-101, URL, 'cached', 'video')
        await self.service.receive(incoming(1), None)
        with patch.object(self.service.publications, 'save', return_value=False):
            await self.service.process(self.service.queue.get_nowait(), self.bot)
        await self.service.receive(incoming(2), None)
        self.store.close()
        self.open()
        self.service.recover()
        await self.service.process(self.service.queue.get_nowait(), self.bot)
        self.assertEqual(self.db.execute('SELECT message FROM publications').fetchall(), [(101,)])
        self.bot.send_video.assert_awaited_once()
        self.store.close()
        self.open()
        self.service.allowed_chats = {-200}
        self.service.recover()
        self.assertTrue(self.service.queue.empty())

    async def test_manual_video_survives_restart_preserves_author_and_falls_back_to_photo(self):
        self.service.confirm(incoming(1).message, 10, URL, 'Анна', [dict(kind='photo',file_id='photo')],
                             'photo', music=True)
        self.store.toggle_vote(-101,10,12,0)
        message = incoming(10).message
        message.from_user = NS(id=99, full_name='Бот')
        query = NS(message=message, answer=AsyncMock())
        await self.service.make_music(NS(callback_query=query,effective_chat=NS(id=-101)), None)
        self.store.close()
        self.open()
        self.service.recover()
        self.store.cache_media(-101, URL+'#music-video', 'ready', 'video')
        await self.service.process_music(self.service.queue.get_nowait(), self.bot)
        self.assertEqual(self.db.execute('SELECT id,author_id,live_message FROM cards').fetchall(), [(1,42,101)])
        self.assertEqual(self.store.counts(-101,101), [1,0,0,0])
        self.assertEqual(self.store.toggle_vote(-101,101,12,1), [0,1,0,0])
        self.assertEqual(self.store.counts(-101,10), [0,1,0,0])
        for _ in range(2):
            self.service.publications.record_checks(-101, {101:True})
        self.assertEqual(self.db.execute('SELECT live_message FROM cards').fetchone(), (10,))

    async def test_legacy_music_votes_and_revisions(self):
        self.service.confirm(incoming(1).message, 10, URL, 'Анна', [dict(kind='photo',file_id='photo')],
                             'photo', music=True)
        self.store.finish_music(-101,10,20)
        with self.db:
            self.db.execute('INSERT INTO votes VALUES (-101,20,42,2)')
        self.store.close()
        self.open()
        self.assertEqual(self.store.counts(-101,10), [0,0,1,0])
        self.store.toggle_vote(-101,20,42,3)
        self.assertEqual(self.store.counts(-101,10), [0,0,0,1])
        self.assertEqual(self.db.execute('SELECT message FROM keyboard_updates ORDER BY message').fetchall(), [(10,), (20,)])

    async def test_failed_edit_does_not_block_next_message(self):
        with self.db:
            self.db.executemany('INSERT INTO keyboard_updates VALUES (-101,?,1)', [(5,), (9,), (10,)])
        self.bot.edit_message_reply_markup.side_effect = [RetryAfter(60), Forbidden('gone'), None]
        for _ in range(3):
            await self.service.sync_keyboard(self.bot)
        self.assertEqual([c.kwargs['message_id'] for c in self.bot.edit_message_reply_markup.await_args_list],[5,9,10])
        self.assertEqual(self.db.execute('SELECT message FROM keyboard_updates').fetchall(), [(5,)])

    async def test_direct_vote_edit_is_retried_in_standalone_bot(self):
        service = ReelsBot(self.store)
        self.store.register(-101, 42)
        query = NS(message=NS(chat=NS(id=-101), message_id=42), data='r:0', from_user=NS(id=55),
                   answer=AsyncMock(), edit_message_reply_markup=AsyncMock(side_effect=TimedOut()))
        await service.react(NS(callback_query=query, effective_chat=query.message.chat), None)
        await service.sync_keyboard(self.bot)
        self.bot.edit_message_reply_markup.assert_not_awaited()
        with self.db:
            self.db.execute('UPDATE keyboard_retry SET retry_at=0')
        await service.sync_keyboard(self.bot)
        edit = self.bot.edit_message_reply_markup.await_args.kwargs
        self.assertEqual(edit['reply_markup'].inline_keyboard[0][0].text, '🔥 1')
        self.assertFalse(self.db.execute('SELECT * FROM keyboard_updates').fetchall())

    async def test_unavailable_audio_and_expired_reference_only_extract_once(self):
        self.store.cache_media(-101, URL, 'expired-photo', 'photo', music=True)
        self.store.cache_media(-101, URL+'#music-video', 'expired', 'video')
        self.bot.send_video.side_effect = BadRequest('FILE_REFERENCE_EXPIRED')
        self.bot.send_photo = AsyncMock(return_value=NS(message_id=55, photo=[NS(file_id='photo')]))
        async def photo(url, tmp, cookies):
            path = Path(tmp)/'photo.jpg'
            path.write_bytes(b'photo')
            path.with_name('photo_music.json').write_text('{"available":true}')
            return path
        with patch('reels_bot.bot.download', side_effect=photo) as fetch, patch('reels_bot.bot.render_music') as retry:
            await self.service.process(Job(incoming(1).message, [URL], False), self.bot)
        fetch.assert_awaited_once()
        retry.assert_not_awaited()
        self.assertIsNotNone(self.store.music_action(-101,55))

    async def test_manual_timeout_never_replays(self):
        self.store.register_music(-101,1,URL,'Анна')
        self.store.cache_media(-101, URL+'#music-video','video','video')
        self.bot.send_video.side_effect = TimedOut()
        for _ in range(2):
            with self.assertRaisesRegex(DownloadError,'Проверь чат'):
                await self.service.process_music(MusicJob(incoming(1).message,URL,'Анна'),self.bot)
        self.bot.send_video.assert_awaited_once()

    async def test_vk_route_or_refill_error_does_not_stop_telegram(self):
        bridge = self.service.bridge = VKBridge(self.service,VKConfig('test',1,{10}))
        bridge.store.bind(10,bridge.store.code(-101,0))
        bridge.store.add('example',10,10,'test',bridge.store.route(10))
        bridge.pump()
        self.store.cache_media(-101,URL,'cached','video')
        await self.service.receive(incoming(1),None)
        with patch.object(bridge.store,'route',side_effect=sqlite3.OperationalError()), \
                patch.object(bridge,'pump',side_effect=sqlite3.OperationalError()):
            task = asyncio.create_task(self.service.worker(NS(bot=self.bot)))
            try:
                await asyncio.wait_for(self.service.queue.join(), 2)
                self.assertFalse(task.done())
                self.bot.send_video.assert_awaited_once()
            finally:
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
