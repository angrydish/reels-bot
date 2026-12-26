import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter

from reels_bot.bot import ReelsBot
from reels_bot.core import Store
from reels_bot.vk_bridge import (BridgeStore, VKBridge, VKClient, VKConfig, VKError,
                                 download_vk, safe_server, video_urls)
from reels_bot.workers.vk import fetch, normalize_vk, options

URL = 'https://vk.com/video-123_456'


class VKInputTests(unittest.TestCase):
    def test_vk_resolution_labels_do_not_select_portrait_1080x1920_as_1080p(self):
        from yt_dlp import YoutubeDL
        info = {'id': '-123_456', 'title': 'clip', 'formats': [
            {'url': f'https://media.vk.com/{size}.mp4', 'format_id': str(size), 'height': size, 'ext': 'mp4'}
            for size in (360, 720, 1080)]}
        with YoutubeDL(options('/unused'), auto_init=False) as ydl:
            with patch.object(ydl, 'extract_info', return_value=info), patch.object(ydl, 'process_info') as process:
                fetch(ydl, URL)
            self.assertEqual(process.call_args.args[0]['format_id'], '720')

    def test_vk_clip_video_wrappers_and_new_hosts_are_canonicalized(self):
        for value in (URL, 'https://vk.com/clip-123_456?tracking=1',
                      'https://vkvideo.ru/video-123_456',
                      'https://m.vk.com/clips-123?z=clip-123_456/secret-context'):
            self.assertEqual(normalize_vk(value), URL)

    def test_foreign_hosts_credentials_ports_playlists_and_private_keys_are_not_used(self):
        for value in ('https://vk.com.evil.org/video-123_456', 'http://vk.com/video-123_456',
                      'https://user:secret@vk.com/video-123_456', 'https://vk.com:443/video-123_456',
                      'https://127.0.0.1/video-123_456', 'file:///video-123_456',
                      'https://vk.com/videos-123', 'https://vk.com/video0_456', 'https://[bad'):
            self.assertIsNone(normalize_vk(value))
        self.assertEqual(normalize_vk(URL + '?access_key=do-not-store'), URL)

    def test_message_attachments_links_dedup_and_limits(self):
        self.assertEqual(video_urls({'attachments': [
            {'type': 'video', 'video': {'owner_id': -123, 'id': 456, 'access_key': 'private'}},
            {'type': 'video', 'video': {'owner_id': -1, 'id': 2, 'platform': 'YouTube'}}],
            'text': URL + ' https://evil.org/video-1_2'}), [URL])
        self.assertEqual(video_urls({'attachments': 'bad'}), [])
        self.assertEqual(len(video_urls({'text': ' '.join(f'https://vk.com/clip-1_{n}' for n in range(1, 8))})), 3)

    def test_longpoll_server_must_be_https_vk_host(self):
        self.assertTrue(safe_server('https://lp.vk.com/wh123'))
        for value in (None, 'http://lp.vk.com/a', 'https://lp.vk.com.evil.org/a',
                      'https://user:pass@lp.vk.com/a', 'https://lp.vk.com:443/a'):
            self.assertFalse(safe_server(value))

    def test_extractor_rejects_foreign_id_live_and_external_embeds_before_processing(self):
        valid = {'id': '-123_456', 'formats': [{'url': 'https://media.vk.com/a.mp4'}]}
        for info in ({**valid, 'id': '-1_2'}, {**valid, 'is_live': True},
                     {'_type': 'url', 'url': 'https://youtube.com/watch?v=abc'},
                     {**valid, 'formats': []}):
            client = SimpleNamespace(extract_info=MagicMock(return_value=info), process_ie_result=MagicMock())
            with self.assertRaises(ValueError):
                fetch(client, URL)
            client.process_ie_result.assert_not_called()
        client = SimpleNamespace(extract_info=MagicMock(return_value=valid), process_ie_result=MagicMock())
        fetch(client, URL)
        client.extract_info.assert_called_once_with(URL, download=False, process=False, ie_key='VK')
        client.process_ie_result.assert_called_once()

    def test_config_is_opt_in_and_requires_explicit_trusted_vk_users(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(VKConfig.from_env())
            os.environ['VK_GROUP_TOKEN'] = 'secret'
            with self.assertRaises(ValueError):
                VKConfig.from_env()
            os.environ.update(VK_GROUP_ID='123', VK_ALLOWED_USER_IDS='5,6')
            self.assertEqual(VKConfig.from_env().users, frozenset({5, 6}))


class VKStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'state.db'
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.close())
        self.bridge = BridgeStore(self.store.db)

    def test_codes_are_hashed_expire_and_can_only_be_used_once(self):
        with patch('reels_bot.vk_bridge.time.time', return_value=100):
            code = self.bridge.code(-100, 7)
            stored = self.store.db.execute('SELECT hash FROM vk_codes').fetchone()[0]
            self.assertNotEqual(code, stored)
            self.assertTrue(self.bridge.bind(5, code))
            self.assertFalse(self.bridge.bind(6, code))
            self.assertEqual(self.bridge.route(5)[:2], (-100, 7))
            expired = self.bridge.code(-100, 8)
        with patch('reels_bot.vk_bridge.time.time', return_value=701):
            self.assertFalse(self.bridge.bind(5, expired))
        self.assertFalse(self.bridge.bind(5, '../malformed'))

    def test_routes_persist_and_queued_work_recovers_without_resending_uncertain_uploads(self):
        self.bridge.bind(5, self.bridge.code(-100, 0))
        target = self.bridge.route(5)
        self.bridge.add('one', 5, 5, URL, target)
        self.bridge.add('two', 5, 5, URL, target)
        job = self.bridge.queued()[0]
        self.bridge.status(job, 'sending')
        self.store.close()
        self.store = Store(self.path)
        self.bridge = BridgeStore(self.store.db)
        self.assertEqual(self.bridge.route(5), target)
        self.assertEqual([j.identifier for j in self.bridge.queued()], ['two'])
        self.assertEqual(self.store.db.execute("SELECT status FROM vk_jobs WHERE id='one'").fetchone()[0], 'uncertain')

    def test_backlog_and_history_are_bounded_and_done_events_deduplicate(self):
        target = (-100, 0, 'nonce')
        with patch('reels_bot.vk_bridge.PENDING_LIMIT', 2), patch('reels_bot.vk_bridge.HISTORY_LIMIT', 1):
            self.assertTrue(self.bridge.add('one', 5, 5, URL, target))
            self.assertTrue(self.bridge.add('two', 5, 5, URL, target))
            self.assertFalse(self.bridge.add('three', 5, 5, URL, target))
            first, second = self.bridge.queued()
            self.bridge.status(first, 'done', 99)
            self.assertTrue(self.bridge.add('one', 5, 5, URL, target))
            self.assertEqual(len(self.bridge.queued()), 1)
            self.bridge.status(second, 'failed')
            self.assertEqual(self.store.db.execute('SELECT count(*) FROM vk_jobs').fetchone()[0], 1)

    def test_switching_community_cannot_inherit_codes_routes_or_queued_jobs(self):
        first = BridgeStore(self.store.db, 123)
        second = BridgeStore(self.store.db, 456)
        code = first.code(-100, 0)
        self.assertFalse(second.bind(5, code))
        self.assertTrue(first.bind(5, code))
        first.add('123:one', 5, 5, URL, first.route(5))
        self.assertIsNone(second.route(5))
        self.assertEqual(second.queued(), [])


class VKBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'bot.db')
        self.service = ReelsBot(self.store, allowed_chats=[-100])
        self.bridge = VKBridge(self.service, VKConfig('secret', 123, frozenset({5})))
        self.service.bridge = self.bridge
        self.bridge.client = SimpleNamespace(notify=AsyncMock(), api=AsyncMock(return_value={
            'items': [{'member_id': 5, 'is_admin': True}]}))

    async def asyncTearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def event(self, **changes):
        message = {'from_id': 5, 'peer_id': 5, 'conversation_message_id': 1, 'text': URL}
        message.update(changes)
        return {'type': 'message_new', 'group_id': 123, 'object': {'message': message}}

    def target(self, peer=5):
        self.assertTrue(self.bridge.store.bind(peer, self.bridge.store.code(-100, 7)))

    def update(self):
        message = SimpleNamespace(chat_id=-100, message_thread_id=7, is_topic_message=True, sender_chat=None, reply_text=AsyncMock())
        update = SimpleNamespace(effective_user=SimpleNamespace(id=42), effective_message=message,
                                 effective_chat=SimpleNamespace(id=-100, type='supergroup'))
        context = SimpleNamespace(args=[], bot=SimpleNamespace(get_chat_member=AsyncMock(
            return_value=SimpleNamespace(status='administrator')), send_message=AsyncMock()))
        return update, context

    async def test_telegram_admin_code_is_only_sent_in_private_and_binds_vk(self):
        update, context = self.update()
        await self.service.vk_link(update, context)
        text = context.bot.send_message.call_args.kwargs['text']
        code = text.split('/tg_bind ')[1].split()[0]
        self.assertNotIn(code, update.effective_message.reply_text.call_args.args[0])
        self.assertEqual(context.bot.send_message.call_args.kwargs['chat_id'], 42)
        await self.bridge.event(self.event(text='/tg_bind ' + code))
        self.assertEqual(self.bridge.store.route(5)[:2], (-100, 7))

    async def test_nonadmin_and_anonymous_telegram_sender_cannot_issue_code(self):
        for anonymous in (False, True):
            update, context = self.update()
            if anonymous:
                update.effective_message.sender_chat = SimpleNamespace(id=-100)
            else:
                context.bot.get_chat_member.return_value.status = 'member'
            await self.service.vk_link(update, context)
            context.bot.send_message.assert_not_awaited()
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM vk_codes').fetchone()[0], 0)

    async def test_allowlist_outgoing_other_groups_and_unbound_sources_are_ignored(self):
        self.target()
        for event in (self.event(from_id=6), self.event(out=1), self.event(peer_id=7),
                      {**self.event(), 'group_id': 999}, {**self.event(), 'object': []}):
            await self.bridge.event(event)
        self.assertEqual(self.bridge.store.queued(), [])
        self.bridge.client.notify.assert_not_awaited()

    async def test_vk_conversation_binding_requires_admin_and_does_not_consume_code_on_denial(self):
        code = self.bridge.store.code(-100, 7)
        self.bridge.client.api.return_value = {'items': [{'member_id': 5}]}
        await self.bridge.event(self.event(peer_id=2000000001, text='/tg_bind ' + code))
        self.assertIsNone(self.bridge.store.route(2000000001))
        self.bridge.client.api.return_value = {'items': [{'member_id': 5, 'is_admin': True}]}
        await self.bridge.event(self.event(peer_id=2000000001, text='/tg_bind ' + code))
        self.assertEqual(self.bridge.store.route(2000000001)[:2], (-100, 7))

    async def test_duplicate_event_only_enters_shared_queue_once(self):
        self.target()
        await self.bridge.event(self.event())
        await self.bridge.event(self.event())
        self.assertEqual(self.service.queue.qsize(), 1)
        self.assertEqual(len(self.bridge.store.queued()), 1)

    async def test_unlink_or_rebind_cancels_waiting_work(self):
        self.target()
        await self.bridge.event(self.event())
        job = self.service.queue.get_nowait()
        self.bridge.store.unlink(-100, 7)
        with patch('reels_bot.vk_bridge.download_vk', AsyncMock()) as download:
            await self.bridge.process(job, SimpleNamespace(send_video=AsyncMock()))
        download.assert_not_awaited()

    async def test_unlink_during_download_prevents_starting_telegram_upload(self):
        self.target()
        await self.bridge.event(self.event())
        job = self.service.queue.get_nowait()
        async def download(url, tmp):
            self.bridge.store.unlink(-100, 7)
            return await self.fake_download(url, tmp)
        bot = SimpleNamespace(send_video=AsyncMock())
        with patch('reels_bot.vk_bridge.download_vk', download):
            await self.bridge.process(job, bot)
        bot.send_video.assert_not_awaited()

    async def test_cancellation_during_upload_preserves_uncertain_state_for_restart(self):
        self.target()
        await self.bridge.event(self.event())
        job = self.service.queue.get_nowait()
        with patch('reels_bot.vk_bridge.download_vk', self.fake_download):
            with self.assertRaises(asyncio.CancelledError):
                await self.bridge.process(job, SimpleNamespace(send_video=AsyncMock(side_effect=asyncio.CancelledError)))
        self.assertEqual(self.store.db.execute('SELECT status FROM vk_jobs').fetchone()[0], 'sending')
        recovered = BridgeStore(self.store.db, 123)
        self.assertEqual(recovered.queued(), [])
        self.assertEqual(self.store.db.execute('SELECT status FROM vk_jobs').fetchone()[0], 'uncertain')

    async def test_poll_checkpoint_is_saved_after_events_are_durably_queued(self):
        self.target()
        request = AsyncMock(side_effect=[{'ts': 'next', 'updates': [self.event()]}, asyncio.CancelledError])
        with patch.object(VKClient, 'api', AsyncMock(return_value={'server': 'https://lp.vk.com/a', 'key': 'private', 'ts': 'initial'})), \
             patch.object(VKClient, 'request', request):
            with self.assertRaises(asyncio.CancelledError):
                await self.bridge.run()
        self.assertEqual(self.store.db.execute("SELECT value FROM vk_state WHERE name='ts:123'").fetchone()[0], 'next')
        self.assertEqual(len(self.bridge.store.queued()), 1)
        self.assertEqual(self.service.queue.qsize(), 1)

    async def fake_download(self, url, tmp):
        path = Path(tmp) / 'video.mp4'
        path.write_bytes(b'fake-video')
        return path

    async def test_streaming_send_topic_dedup_and_temp_cleanup(self):
        self.target()
        await self.bridge.event(self.event())
        job = self.service.queue.get_nowait()
        paths = []
        async def send(**kwargs):
            self.assertEqual(kwargs['chat_id'], -100)
            self.assertEqual(kwargs['message_thread_id'], 7)
            upload = kwargs['video'].input_file_content
            self.assertFalse(isinstance(upload, bytes))
            self.assertFalse(upload.closed)
            paths.append(Path(upload.name))
            return SimpleNamespace(message_id=99)
        with patch('reels_bot.vk_bridge.download_vk', self.fake_download):
            await self.bridge.process(job, SimpleNamespace(send_video=send))
        self.assertFalse(paths[0].exists())
        self.assertEqual(self.store.db.execute('SELECT status,result FROM vk_jobs').fetchone(), ('done', 99))
        self.assertEqual(self.bridge.store.queued(), [])

    async def test_uncertain_telegram_network_result_is_not_automatically_retried(self):
        self.target()
        await self.bridge.event(self.event())
        job = self.service.queue.get_nowait()
        with patch('reels_bot.vk_bridge.download_vk', self.fake_download):
            await self.bridge.process(job, SimpleNamespace(send_video=AsyncMock(side_effect=NetworkError('secret token'))))
        self.assertEqual(self.store.db.execute('SELECT status FROM vk_jobs').fetchone()[0], 'uncertain')
        self.assertNotIn('secret', self.bridge.client.notify.call_args.args[1])

    async def test_explicit_rejections_are_not_uncertain_sends(self):
        self.target()
        await self.bridge.event(self.event())
        job = self.service.queue.get_nowait()
        with patch('reels_bot.vk_bridge.download_vk', self.fake_download):
            for exc in (BadRequest('bad thread'), Forbidden('no access'), RetryAfter(12)):
                await self.bridge.process(job, SimpleNamespace(send_video=AsyncMock(side_effect=exc)))
                self.assertEqual(self.store.db.execute('SELECT status FROM vk_jobs').fetchone()[0], 'failed')
                self.assertIn('отклонил', self.bridge.client.notify.call_args.args[1])

    async def test_existing_worker_processes_vk_job_without_second_download_worker(self):
        self.target()
        await self.bridge.event(self.event())
        bot = SimpleNamespace(send_video=AsyncMock(return_value=SimpleNamespace(message_id=99)))
        with patch('reels_bot.vk_bridge.download_vk', self.fake_download):
            worker = asyncio.create_task(self.service.worker(SimpleNamespace(bot=bot)))
            try:
                await asyncio.wait_for(self.service.queue.join(), 3)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
        bot.send_video.assert_awaited_once()
        self.assertFalse(self.service.pending)

    async def test_longpoll_expired_history_discards_old_ts_and_renews_server(self):
        with self.store.db:
            self.store.db.execute("INSERT INTO vk_state VALUES ('ts:123','expired')")
        request = AsyncMock(side_effect=[{'failed': 3}, asyncio.CancelledError])
        with patch.object(VKClient, 'api', AsyncMock(return_value={'server': 'https://lp.vk.com/a', 'key': 'private', 'ts': 'fresh'})), \
             patch.object(VKClient, 'request', request):
            with self.assertRaises(asyncio.CancelledError):
                await self.bridge.run()
        self.assertEqual(request.call_args_list[0].kwargs['params']['ts'], 'expired')
        self.assertEqual(request.call_args_list[1].kwargs['params']['ts'], 'fresh')


class VKHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def test_api_token_is_only_in_post_body_and_error_details_are_not_exposed(self):
        async def handler(request):
            self.assertNotIn('my-private-token', str(request.url))
            self.assertIn(b'access_token=my-private-token', request.content)
            return httpx.Response(200, json={'error': {'error_msg': 'private provider details'}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = VKClient(VKConfig('my-private-token', 123, frozenset({5})), http)
            with self.assertRaisesRegex(VKError, '^VK_API_ERROR$'):
                await client.api('groups.getLongPollServer', group_id=123)

    async def test_oversized_longpoll_payload_is_stopped(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(
                200, content=b'x' * (2*1024**2+1)))) as http:
            client = VKClient(VKConfig('private', 123, frozenset({5})), http)
            with self.assertRaisesRegex(VKError, 'VK_RESPONSE_LIMIT'):
                await client.request('GET', 'https://lp.vk.com/a')

    async def test_vk_downloader_keeps_worker_cookie_isolation_and_validates_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            async def run(args, *rest, **kwargs):
                if args[0] != 'ffprobe':
                    self.assertEqual(tuple(args[1:3]), ('-m', 'reels_bot.workers.vk'))
                    self.assertNotIn('--cookies', args)
                    (root / 'video.mp4').write_bytes(b'video')
                else:
                    kwargs['stdout'].write(json.dumps({'streams': [
                        {'codec_type': 'video', 'codec_name': 'h264', 'width': 720, 'height': 1280},
                        {'codec_type': 'audio', 'codec_name': 'aac'}]}).encode())
                return 0
            with patch('reels_bot.vk_bridge.run_process', run):
                self.assertEqual(await download_vk(URL, root), root / 'video.mp4')
