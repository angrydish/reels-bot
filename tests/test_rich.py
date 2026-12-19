import json
import tempfile
import unittest
from email import policy
from email.parser import BytesParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from telegram.error import BadRequest, EndPointNotFound, TimedOut
from telegram.ext import AIORateLimiter, ExtBot
from telegram.request import HTTPXRequest

from reels_bot.bot import Job, ReelsBot
from reels_bot.core import Store
from reels_bot.downloader import DownloadError

URL = 'https://vt.tiktok.com/ZSpNGABeo/'
IG = 'https://www.instagram.com/p/Example/'
CACHE = json.dumps({'items': [{'kind': 'photo', 'file_id': 'a'}, {'kind': 'video', 'file_id': 'b'}],
                    'audio': 'song'})


class RichTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.addCleanup(self.store.close)
        self.store.set_auto_delete(-100, True)
        self.service = ReelsBot(self.store, [-100])
        self.message = SimpleNamespace(chat_id=-100, message_id=42, message_thread_id=7, is_topic_message=True,
            text='/rich ' + URL, entities=(), caption_entities=(), caption=None, reply_to_message=None,
            from_user=SimpleNamespace(full_name='Аня <b>'), sender_chat=None, delete=AsyncMock(), reply_text=AsyncMock())
        self.update = SimpleNamespace(message=self.message, effective_chat=SimpleNamespace(id=-100))
        self.context = SimpleNamespace(args=[URL])
        self.bot = SimpleNamespace(do_api_request=AsyncMock(return_value={'message_id': 123}))

    async def job(self):
        await self.service.rich(self.update, self.context)
        return self.service.queue.get_nowait()

    async def test_default_album_timeout_does_not_fall_back_or_delete(self):
        self.store.cache_media(-100, URL, CACHE, 'album')
        self.bot.do_api_request.side_effect = TimedOut()
        with self.assertRaises(TimedOut):
            await self.service.process(Job(self.message, [URL], True), self.bot)
        self.bot.do_api_request.assert_awaited_once()
        self.message.delete.assert_not_awaited()

    async def test_archive_only_indexes_allowed_groups_and_survives_cache_eviction(self):
        service = ReelsBot(self.store, [-100], vidik_chats=[-100, -200])
        for chat in (-100, -200):
            self.message.chat_id = chat
            self.store.cache_media(chat, URL, CACHE, 'album')
            await service.process(Job(self.message, [URL], True), self.bot)
            self.store.forget_cached_media(chat, URL)
        self.assertEqual(self.store.db.execute('SELECT chat,topic,message FROM publications').fetchall(),
                         [(-100, 7, 123)])
        self.assertEqual(self.store.db.execute('SELECT file_id FROM attachments ORDER BY position').fetchall(),
                         [('a',), ('b',), ('song',)])

    async def test_reply_uses_hidden_caption_url_and_command_id_with_cached_media(self):
        self.context.args = []
        self.message.text = '/rich'
        self.message.is_topic_message = False
        self.message.reply_to_message = SimpleNamespace(message_id=35, text=None, caption='Глянь', entities=(),
            caption_entities=[SimpleNamespace(type='text_link', url=IG)], delete=AsyncMock())
        self.store.mark_sent(-100, 35, IG, 'album')
        self.store.cache_media(-100, IG, CACHE, 'album')
        job = await self.job()
        self.assertFalse(job.delete_original)
        with patch('reels_bot.bot.download', AsyncMock()) as download:
            await self.service.process(job, self.bot)
        download.assert_not_awaited()
        params = self.bot.do_api_request.call_args.kwargs['api_kwargs']
        self.assertNotIn('message_thread_id', params)
        slides, music = params['rich_message']['blocks'][1:]
        self.assertEqual(slides['blocks'][0]['photo']['media'], 'a')
        self.assertEqual(slides['blocks'][1]['video']['media'], 'b')
        self.assertEqual(music['audio']['media'], 'song')
        self.assertEqual(self.store.sent_kind(-100, 42, IG), 'rich')
        self.assertEqual(self.store.sent_kind(-100, 35, IG), 'album')
        self.assertEqual(self.store.cached_media(-100, IG), (CACHE, 'album'))
        self.message.delete.assert_not_awaited()
        self.message.reply_to_message.delete.assert_not_awaited()
        self.service.pending.clear()
        await self.service.rich(self.update, self.context)
        self.assertTrue(self.service.queue.empty())

    async def test_invalid_input_and_allowlist(self):
        for text in ('/rich', '/rich ' + URL + ' ' + IG, '/rich https://youtube.com/shorts/BGQWPY4IigY'):
            self.message.text = text
            await self.service.rich(self.update, self.context)
        self.update.effective_chat.id = -99
        self.message.text = '/rich ' + URL
        await self.service.rich(self.update, self.context)
        self.assertEqual(self.message.reply_text.await_count, 3)
        self.assertTrue(self.service.queue.empty())

    async def test_single_video_does_not_trigger_normal_send_or_deletion(self):
        with patch('reels_bot.bot.download', AsyncMock(return_value=Path('video.mp4'))):
            with self.assertRaisesRegex(DownloadError, 'нужен альбом'):
                await self.service.process(await self.job(), self.bot)
        self.message.delete.assert_not_awaited()
        self.assertFalse(self.store.was_sent(-100, 42, URL))

    async def test_rejection_or_unknown_result_never_sends_duplicate(self):
        self.store.cache_media(-100, URL, CACHE, 'album')
        job = await self.job()
        for error in (BadRequest('BAD_REQUEST'), EndPointNotFound('no method'), TimedOut(), {}):
            self.bot.do_api_request = AsyncMock(side_effect=[error])
            with self.assertRaises(DownloadError):
                await self.service.process(job, self.bot)
            self.bot.do_api_request.assert_awaited_once()
            self.assertFalse(self.store.was_sent(-100, 42, URL))
            self.assertIsNone(self.store.toggle_vote(-100, 123, 1, 0))

    async def test_real_ptb_multipart_contains_slideshow_audio_keyboard_and_topic(self):
        calls = []

        async def transport(request):
            if request.url.path.endswith('/getMe'):
                return httpx.Response(200, json={'ok': True, 'result': {'id': 1, 'is_bot': True, 'first_name': 'Test'}})
            calls.append(request.url.path.split('/')[-1])
            header = ('Content-Type: ' + request.headers['Content-Type'] + '\r\n\r\n').encode()
            form = BytesParser(policy=policy.default).parsebytes(header + await request.aread())
            fields = {p.get_param('name', header='content-disposition'): p.get_payload(decode=True)
                      for p in form.iter_parts()}
            self.assertEqual(fields['chat_id'], b'-100')
            self.assertEqual(fields['message_thread_id'], b'7')
            self.assertEqual(len(json.loads(fields['reply_markup'])['inline_keyboard'][0]), 4)
            author, slideshow, audio = json.loads(fields['rich_message'])['blocks']
            self.assertEqual(author['text'], 'Принёс: Аня <b>')
            self.assertEqual(slideshow['type'], 'slideshow')
            for block, expected in zip([*slideshow['blocks'], audio], [b'one', b'two', b'song'], strict=True):
                kind = 'audio' if expected == b'song' else 'photo'
                self.assertEqual(block['type'], kind)
                self.assertEqual(block[kind]['type'], kind)
                reference = block[kind]['media']
                self.assertTrue(reference.startswith('attach://'))
                self.assertEqual(fields[reference[9:]], expected)
            return httpx.Response(200, json={'ok': True, 'result': {'message_id': 123}})

        async def download(url, directory, cookies):
            root = Path(directory)
            items = []
            for i, body in enumerate((b'one', b'two')):
                name = f'item-{i:02d}.jpg'
                (root / name).write_bytes(body)
                items.append({'file': name, 'kind': 'photo'})
            (root / 'album-audio.m4a').write_bytes(b'song')
            path = root / 'album.json'
            path.write_text(json.dumps({'items': items, 'audio_status': 'ready'}))
            return path

        request = HTTPXRequest(httpx_kwargs={'transport': httpx.MockTransport(transport)})
        async with ExtBot('123:test', request=request, rate_limiter=AIORateLimiter()) as bot:
            with patch('reels_bot.bot.download', download):
                await self.service.process(await self.job(), bot)
        self.assertEqual(calls, ['sendRichMessage'])
        self.assertEqual(self.store.toggle_vote(-100, 123, 55, 1), [0, 1, 0, 0])
        self.assertIsNone(self.store.cached_media(-100, URL))

    async def test_invalid_file_reference_retries_once_and_can_send_silent_album(self):
        self.store.cache_media(-100, URL, CACHE, 'album')
        self.bot.do_api_request.side_effect = [BadRequest('wrong file identifier'), {'message_id': 123}]
        with tempfile.TemporaryDirectory() as tmp:
            files = [Path(tmp) / f'{i}.jpg' for i in range(2)]
            for path in files:
                path.write_bytes(b'photo')
            data = {'items': [(path, 'photo') for path in files], 'audio': None, 'audio_status': 'none'}
            with patch('reels_bot.bot.download', AsyncMock(return_value=Path('album.json'))), \
                 patch('reels_bot.bot.read_album', return_value=data):
                await self.service.process(await self.job(), self.bot)
        params = self.bot.do_api_request.call_args.kwargs['api_kwargs']
        self.assertEqual([b['type'] for b in params['rich_message']['blocks']], ['paragraph', 'slideshow'])
        self.assertTrue(params['slide0'].input_file_content.closed)
        self.assertEqual(self.bot.do_api_request.await_count, 2)
