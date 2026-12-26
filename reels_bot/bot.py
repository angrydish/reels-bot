"""Telegram-бот: ссылки Instagram/Shorts/TikTok -> медиа в том же чате."""
import asyncio
import json
import logging
import math
import os
import sqlite3
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

from dotenv import load_dotenv
from telegram import (BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, InputFile,
                      InputMediaPhoto, InputMediaVideo, ReplyParameters)
from telegram.error import BadRequest, EndPointNotFound, Forbidden, NetworkError, RetryAfter, TelegramError
from telegram.ext import (AIORateLimiter, Application, CallbackQueryHandler,
                          CommandHandler, MessageHandler, filters)
from telegram.request import HTTPXRequest

from reels_bot.core import REACTIONS, Store, extract_urls, only_links
from reels_bot.downloader import (MAX_ALBUM_ITEMS, MAX_BYTES, DownloadError, RenderTimeout, download, photo_has_music,
                                  read_album, render_files, render_music)
from reels_bot.healthcheck import HealthMarker
from reels_bot.jobs import Job, MusicJob, author_name, enqueue, restore_job, restore_message, snapshot, topic
from reels_bot.mtupload import MTUpload
from reels_bot.publications import Publications, attachment, fingerprint, rich_files
from reels_bot.vk_bridge import VKBridge, VKConfig, VKJob
from reels_bot.workspace import reclaim, workspace
from web.backend.disk import Disk, seed_video

LOG = logging.getLogger('reels_bot')
RENDER_RETRY_DELAY = 60
UNCONFIRMED = ('Telegram не подтвердил отправку медиа. Проверь чат перед повтором. '
               'Исходное сообщение не удалено.')
HELP = ('Кидай ссылку на Instagram, kkinstagram.com, YouTube Shorts или TikTok — пришлю видео сюда.\n'
        'Фото с музыкой автоматически соберу в видео до 30 секунд. Без музыки пришлю фото.\n'
        'Карусели Instagram и TikTok пришлю одним сообщением со слайдами, музыкой и реакциями.\n'
        'Под роликом реакции: одна на человека. Повторное нажатие снимает голос.\n\n'
        '/autodelete on - удалять сообщения, состоящие только из ссылок\n'
        '/autodelete off - сохранять исходные сообщения (по умолчанию)\n'
        '/status - состояние и номер чата\n\n'
        'Мост ВК (если включён): /vk_link — привязать беседу, /vk_links — связи, /vk_links off — отключить.\n\n'
        'Удаление настраивают только администраторы группы. '
        'Для чтения ссылок отключи Privacy Mode в BotFather и заново добавь бота '
        'или назначь его администратором.')


class PollingRequest(HTTPXRequest):
    def __init__(self, service, **kwargs):
        super().__init__(**kwargs)
        self.service = service

    async def do_request(self, *args, **kwargs):
        try:
            response = await super().do_request(*args, **kwargs)
        except Exception:
            self.service.poll_failed()
            raise
        try:
            payload = json.loads(response[1]) if response[0] == 200 else {}
            successful = payload.get('ok') is True and isinstance(payload.get('result'), list)
        except (ValueError, TypeError, AttributeError):
            successful = False
        if successful:
            self.service.poll_succeeded()
        else:
            self.service.poll_failed()
        return response


class BotRateLimiter(AIORateLimiter):
    async def process_request(self, callback, args, kwargs, endpoint, data, rate_limit_args):
        # PTB sleeps globally during automatic retries. Keyboard retries have
        # their own persistent deadline and must not suspend unrelated chats.
        retries = 0 if endpoint.lower() == 'editmessagereplymarkup' else 2
        return await super().process_request(callback, args, kwargs, endpoint, data, retries)


def keyboard(counts=None, music=False):
    counts = counts or [0] * len(REACTIONS)
    rows = [[InlineKeyboardButton(f'{emoji} {counts[i]}', callback_data=f'r:{i}')
             for i, emoji in enumerate(REACTIONS)]]
    if music:
        rows.append([InlineKeyboardButton('🎵 Сделать видео', callback_data='music')])
    return InlineKeyboardMarkup(rows)


def album_cache(blob):
    try:
        if len(blob) > 65536:
            return None
        data = json.loads(blob)
        items = data['items']
        if not isinstance(items, list) or not 2 <= len(items) <= MAX_ALBUM_ITEMS:
            return None
        for item in items:
            if item['kind'] not in ('photo', 'video') or not isinstance(item['file_id'], str) or not 0 < len(item['file_id']) <= 4096:
                return None
        audio = data.get('audio')
        if audio is not None and (not isinstance(audio, str) or not 0 < len(audio) <= 4096):
            return None
        return {'items': items, 'audio': audio, 'audio_status': 'ready' if audio else 'none'}
    except (ValueError, TypeError, KeyError):
        return None


def invalid_file(exc):
    detail = str(exc).lower().replace('_', ' ')
    return 'file id' in detail or 'file reference' in detail


class ReelsBot:
    def __init__(self, store, allowed_chats=(), cookies=None, health=None, vidik_chats=()):
        self.store = store
        self.allowed_chats = set(allowed_chats)
        groups = {c for c in vidik_chats if c < 0 and (not self.allowed_chats or c in self.allowed_chats)}
        self.publications = Publications(store.db if store else None, groups)
        self.cookies = cookies
        self.health = health
        self.queue = asyncio.Queue(maxsize=5)
        self.pending = set()
        self.active = set()
        self.render_retry_at = {}
        self.workers = []
        self.editing = set()
        self.edited = set()
        self.recovered = []
        self.bridge = None
        self.bridge_task = None
        self.uploader = None

    def poll_succeeded(self):
        if self.health:
            try:
                if self.workers and all(not worker.done() for worker in self.workers):
                    self.health.mark()
                else:
                    self.health.clear()
            except OSError:
                LOG.warning('Could not update health marker')

    def poll_failed(self):
        if self.health:
            try:
                self.health.clear()
            except OSError:
                LOG.warning('Could not clear health marker')

    def allowed(self, update):
        chat = update.effective_chat
        return bool(chat and (not self.allowed_chats or chat.id in self.allowed_chats))

    async def start(self, update, context):
        if self.allowed(update):
            await update.effective_message.reply_text(HELP)

    async def status(self, update, context):
        if self.allowed(update):
            chat = update.effective_chat.id
            mode = 'включено' if self.store.auto_delete(chat) else 'выключено'
            active = sum(key[0] == chat for key in self.active)
            queued = sum(key[0] == chat for key in self.pending - self.active)
            await update.effective_message.reply_text(
                f'Бот работает.\nНомер чата: {chat}\nУдаление: {mode}'
                f'\nВ обработке: {active}\nВ очереди: {queued}')

    async def bridge_admin(self, update, context):
        if not self.allowed(update) or not update.effective_user or not update.effective_message:
            return False
        chat = update.effective_chat
        if chat.type == 'private':
            return chat.id == update.effective_user.id
        try:
            member = await context.bot.get_chat_member(chat.id, update.effective_user.id)
            return member.status in ('creator', 'administrator') and not update.effective_message.sender_chat
        except TelegramError:
            return False

    async def vk_link(self, update, context):
        if not await self.bridge_admin(update, context):
            if self.allowed(update):
                await update.effective_message.reply_text('Связи ВК настраивает администратор чата от своего имени.')
            return
        if not self.bridge:
            await update.effective_message.reply_text('Мост ВК выключен. Нужны VK_GROUP_TOKEN, VK_GROUP_ID и VK_ALLOWED_USER_IDS в .env.')
            return
        message = update.effective_message
        thread = topic(message) or 0
        code = self.bridge.store.code(message.chat_id, thread)
        try:
            await context.bot.send_message(chat_id=update.effective_user.id,
                text=f'Связь ВК → Telegram: чат {message.chat_id}, тема {thread or "основная"}.\n'
                     f'В течение 10 минут отправь боту в нужной беседе ВК:\n/tg_bind {code}\n'
                     'Код одноразовый. Команду в ВК примем только от разрешённых VK_ALLOWED_USER_IDS.')
        except TelegramError:
            await message.reply_text('Сначала открой личку с этим ботом и нажми /start, затем повтори /vk_link в нужном чате.')
            return
        await message.reply_text('Одноразовый код отправлен тебе в личку. Настраивается только ВК → этот чат/тема.')

    async def vk_links(self, update, context):
        if not await self.bridge_admin(update, context):
            return
        if not self.bridge:
            await update.effective_message.reply_text('Мост ВК выключен.')
            return
        message = update.effective_message
        thread = topic(message) or 0
        if context.args == ['off']:
            self.bridge.store.unlink(message.chat_id, thread)
            await message.reply_text('Связи ВК с этим чатом/темой удалены; ожидающие задания отменятся. Уже отправляемое видео может успеть прийти.')
            return
        peers = [str(row[0]) for row in self.store.db.execute(
            'SELECT peer FROM vk_routes WHERE group_id=? AND chat=? AND topic=?',
            (self.bridge.config.group, message.chat_id, thread))]
        uncertain = self.store.db.execute("SELECT count(*) FROM vk_jobs WHERE group_id=? AND chat=? AND topic=? AND status='uncertain'",
                                          (self.bridge.config.group, message.chat_id, thread)).fetchone()[0]
        await message.reply_text(f'Чат Telegram: {message.chat_id}; тема: {thread}.\n'
            f'ВК подключён: {"да" if self.bridge.ready else "нет"}.\n'
            f'Источники ВК: {", ".join(peers) or "нет"}.\n'
            f'Доставок без подтверждения: {uncertain} (проверь чат перед повтором).\n'
            '/vk_links off — отключить связи этой темы.')

    async def auto_delete(self, update, context):
        if not self.allowed(update):
            return
        message, chat, user = update.effective_message, update.effective_chat, update.effective_user
        if chat.type not in ('group', 'supergroup'):
            await message.reply_text('Эта настройка доступна в группе.')
            return
        # Anonymous admin messages cannot be safely tied to a particular member.
        if not user or message.sender_chat:
            await message.reply_text('Отправь команду от своего имени, без анонимного режима.')
            return
        member = await context.bot.get_chat_member(chat.id, user.id)
        if member.status not in ('administrator', 'creator'):
            await message.reply_text('Настройку может менять только администратор группы.')
            return
        if context.args not in (['on'], ['off']):
            await message.reply_text('Используй /autodelete on или /autodelete off.')
            return
        enabled = context.args == ['on']
        if enabled:
            me = await context.bot.get_chat_member(chat.id, context.bot.id)
            if me.status != 'administrator' or not me.can_delete_messages:
                await message.reply_text('Сначала дай боту право администратора «Удаление сообщений».')
                return
        self.store.set_auto_delete(chat.id, enabled)
        await message.reply_text('Удаление включено: только сообщения из ссылок и только после отправки всех видео.'
                                 if enabled else 'Удаление выключено. Сообщения остаются на месте.')

    async def receive(self, update, context):
        # Edits only revoke deletion; never download a second time.
        edited = getattr(update, 'edited_message', None)
        if edited:
            key = edited.chat_id, edited.message_id
            if key in self.pending:
                self.edited.add(key)
            return
        message = update.message
        if not message or not self.allowed(update):
            return
        text = message.text or message.caption or ''
        entities = message.entities or message.caption_entities or ()
        extra = [e.url for e in entities if e.type == 'text_link' and e.url]
        if hasattr(message, 'parse_entity'):
            parse = message.parse_entity if message.text else message.parse_caption_entity
            extra.extend(parse(e) for e in entities if e.type == 'url')
        urls = extract_urls(text, extra)
        if not urls:
            return
        if len(urls) > 3:
            await message.reply_text('Пришли не больше трёх разных ссылок одним сообщением.')
            return
        key = (message.chat_id, message.message_id)
        if key in self.pending:
            return
        if all(self.store.was_sent(*key, url) for url in urls):
            return
        job = Job(message, urls, bool(message.text and only_links(text, entities)
                                      and self.store.auto_delete(message.chat_id)))
        if self.queue.full() or not enqueue(self.store.db, job):
            await message.reply_text('Очередь заполнена. Пришли ссылку чуть позже.')
            return
        self.pending.add(key)
        self.queue.put_nowait(job)

    @contextmanager
    def sending(self, chat, source, url):
        key = chat, source, url
        if self.store.sent_kind(*key) == 'unconfirmed':
            raise DownloadError(UNCONFIRMED)
        self.store.mark_sent(*key, 'unconfirmed')
        try:
            yield
        except (BadRequest, EndPointNotFound, Forbidden, RetryAfter):
            self.store.clear_unconfirmed(*key)
            raise
        # All other failures (including cancellation or a malformed response)
        # may have happened after delivery. Keep the durable guard.

    def confirm(self, message, mid, url, author, files, kind, *, music=False, manual=False):
        """Commit delivery before optional cache I/O. Replay only the index on restart."""
        chat, source = message.chat_id, message.message_id
        if type(mid) is not int or mid <= 0:
            raise DownloadError(UNCONFIRMED)
        data = snapshot(message, author)
        if manual:
            data.update(uid=None, username=None)
        data.update(url=url, files=files, source=source, manual=manual, published=int(time.time()))
        db = self.store.db
        index = chat in self.publications.chats and files and all(f.get('file_id') for f in files)
        with db:
            db.execute('INSERT OR IGNORE INTO videos VALUES (?,?)', (chat, mid))
            if manual:
                db.execute('UPDATE music_actions SET result=? WHERE chat=? AND message=?', (mid, chat, source))
                db.execute('INSERT OR REPLACE INTO keyboard_updates VALUES (?,?,?)',
                           (chat, source, time.time_ns()))
            if music:
                db.execute('INSERT OR IGNORE INTO music_actions VALUES (?,?,?,?,NULL)', (chat, mid, url, author))
            db.execute('INSERT OR REPLACE INTO sent VALUES (?,?,?,?)',
                       (chat, -source if manual else source, url, kind))
            if index:
                db.execute('INSERT OR REPLACE INTO tg_receipts VALUES (?,?,?)', (chat, mid, json.dumps(data)))
        if index:
            self.index_receipt(chat, mid, data)
        elif chat in self.publications.chats:
            LOG.warning('Missing Telegram attachment IDs; publication skipped')

    def index_receipt(self, chat, mid, data):
        msg = restore_message(chat, data['source'], data)
        if self.publications.save(msg, mid, data['url'], data['author'], data['files'],
                                  manual=data['manual'], published=data.get('published')):
            with self.store.db:
                self.store.db.execute('DELETE FROM tg_receipts WHERE chat=? AND message=?', (chat, mid))

    async def send_single(self, bot, message, url, author, media, kind, *, music=False,
                          music_video=False, manual=False):
        source = -message.message_id if manual else message.message_id
        try:
            with self.sending(message.chat_id, source, url):
                sent = await self.send_media(bot, message, media, kind, author, music, music_video)
        except BadRequest:
            raise
        except NetworkError:
            raise DownloadError(UNCONFIRMED) from None
        item = attachment(sent, kind)
        if not item.get('file_id'):
            raise DownloadError(UNCONFIRMED)
        self.confirm(message, getattr(sent, 'message_id', None), url, author, [item],
                     'music' if music_video else kind, music=music, manual=manual)
        return sent

    async def process(self, job, bot):
        message = job.message
        chat = message.chat_id
        has_photo = False
        author = author_name(message)
        uncertain = False
        for url in job.urls:
            deadline = asyncio.get_running_loop().time() + 180
            previous_kind = self.store.sent_kind(chat, message.message_id, url)
            if previous_kind == 'unconfirmed':
                uncertain = True
                continue
            if previous_kind:
                has_photo |= previous_kind in ('photo', 'album', 'rich', 'music')
                continue
            cached = self.store.cached_media(chat, url)
            large_video = self.uploader is not None and url.startswith('https://www.instagram.com/')
            if cached and cached[1] == 'album':
                data = album_cache(cached[0])
                if data:
                    try:
                        await self.send_album(bot, message, url, author, cached=data)
                    except BadRequest as exc:
                        if not invalid_file(exc):
                            raise
                    else:
                        has_photo = True
                        continue
                self.store.forget_cached_media(chat, url)
                cached = None
            sent = None
            music = self.store.cached_music(chat, url) if cached and cached[1] == 'photo' else False
            cached_video = not cached and self.store.cached_media(chat, url + '#music-video')
            refresh_photo = music and not url.startswith('https://www.instagram.com/') and not self.render_delay(chat, url)
            if music or cached_video:
                if await self.auto_music(bot, message, url, author, deadline=deadline,
                                         cache_only=bool(cached_video or refresh_photo)):
                    has_photo = True
                    continue
            if music is None:
                cached, music = None, False
            if cached and not refresh_photo:
                file_id, kind = cached
                try:
                    sent = await self.send_single(bot, message, url, author, file_id, kind, music=music)
                except BadRequest as exc:
                    if not invalid_file(exc):
                        raise
                    self.store.forget_cached_media(chat, url)
            if sent is None:
                with workspace() as tmp:
                    try:
                        async with asyncio.timeout_at(deadline):
                            if large_video:
                                media = await download(url, tmp, self.cookies, large_video=True)
                            else:
                                media = await download(url, tmp, self.cookies)
                    except (TimeoutError, DownloadError) as exc:
                        if refresh_photo:
                            # The one TikTok extraction failed. Keep the known
                            # photo and its retry button without another fetch.
                            try:
                                await self.send_single(bot, message, url, author, cached[0], 'photo', music=True)
                            except BadRequest as error:
                                if invalid_file(error):
                                    self.store.forget_cached_media(chat, url)
                                raise
                            has_photo = True
                            continue
                        if isinstance(exc, DownloadError):
                            raise
                        raise DownloadError('Превышено время обработки ссылки. Исходное сообщение не удалено.') from None
                    if media.name == 'album.json':
                        await self.send_album(bot, message, url, author, manifest=media)
                        has_photo = True
                        continue
                    kind = 'photo' if media.suffix in ('.jpg', '.png') else 'video'
                    attempted = music and not refresh_photo
                    music = kind == 'photo' and photo_has_music(media)
                    if music and not attempted and await self.auto_music(bot, message, url, author, media, deadline=deadline):
                        has_photo = True
                        continue
                    if large_video and kind == 'video' and media.stat().st_size > MAX_BYTES:
                        staged = await self.uploader.upload(media)
                        sent = await self.send_single(bot, message, url, author, staged, kind)
                    else:
                        with media.open('rb') as stream:
                            # Passing a plain file handle makes PTB read the entire file into RAM.
                            upload = InputFile(stream, filename=media.name, read_file_handle=False)
                            sent = await self.send_single(bot, message, url, author, upload, kind, music=music)
                    if kind == 'video':
                        await self.cache_upload(chat, attachment(sent, kind), media, digest=True)
                if kind == 'photo':
                    photos = getattr(sent, 'photo', ())
                    file_id = photos[-1].file_id if photos else None
                else:
                    video = getattr(sent, 'video', None)
                    file_id = video.file_id if video else None
                if file_id:
                    self.store.cache_media(chat, url, file_id, kind, music=music)
            has_photo |= kind == 'photo'
        if uncertain:
            raise DownloadError(UNCONFIRMED)
        # Recheck setting: an admin can disable deletion while a job is running.
        # A photo/cover is not a replacement for a post with music or a carousel.
        if job.delete_original and job.key not in self.edited and not has_photo and self.store.auto_delete(chat):
            try:
                await message.delete()
            except TelegramError:
                await message.reply_text('Видео отправлено, но удалить ссылку не получилось. Проверь право бота на удаление сообщений.')

    async def cache_upload(self, chat, item, path, *, digest=False):
        if item['kind'] != 'video' or chat not in self.publications.chats:
            return
        cache = os.getenv('VIDIK_ENABLED') == 'true' and bool(os.getenv('VIDIK_CACHE_DIR'))
        if cache or digest:
            sha = await asyncio.to_thread(seed_video, item.get('file_id'), item.get('file_size'), path,
                                          cache=cache, digest=digest)
            if sha:
                with self.store.db:
                    self.publications.remember_video(chat, fingerprint([item], 'file_id'), sha)

    async def send_rich(self, bot, message, url, author, data, *, cached=False):
        # PTB 22.8 supports new Bot API endpoints via do_api_request. Nested
        # media need explicit attach:// references to top-level multipart fields.
        params = {'chat_id': message.chat_id, 'reply_markup': keyboard()}
        # A regular reply may carry the parent message ID even outside forums.
        if getattr(message, 'is_topic_message', False) and message.message_thread_id:
            params['message_thread_id'] = message.message_thread_id
        with ExitStack() as stack:
            def block(kind, name, value):
                if not cached:
                    params[name] = InputFile(stack.enter_context(value.open('rb')),
                                             filename=value.name, read_file_handle=False)
                    value = 'attach://' + name
                return {'type': kind, kind: {'type': kind, 'media': value}}

            slides = []
            for index, item in enumerate(data['items']):
                path, kind = (item['file_id'], item['kind']) if cached else item
                slides.append(block(kind, f'slide{index}', path))
            blocks = [{'type': 'paragraph', 'text': f'Принёс: {author}'},
                      {'type': 'slideshow', 'blocks': slides}]
            if data['audio']:
                blocks.append(block('audio', 'soundtrack', data['audio']))
            elif data['audio_status'] == 'failed':
                blocks.append({'type': 'paragraph', 'text': 'Музыку загрузить не удалось.'})
            params['rich_message'] = {'blocks': blocks}
            with self.sending(message.chat_id, message.message_id, url):
                result = await bot.do_api_request('sendRichMessage', api_kwargs=params,
                                                  read_timeout=90, write_timeout=90)
        mid = result.get('message_id') if isinstance(result, dict) else None
        if type(mid) is not int or mid <= 0:
            raise DownloadError('Telegram не подтвердил отправку альбома. Проверь чат перед повтором.')
        try:
            files = rich_files(result)
        except (KeyError, TypeError, AttributeError):
            # The post was already delivered. Never resend for a metadata error.
            files = []
        expected = [item['kind'] if cached else item[1] for item in data['items']]
        if data['audio']:
            expected.append('audio')
        if [f['kind'] for f in files] != expected or not all(f['file_id'] for f in files):
            files = [*data['items']] if cached else []
            if cached and data['audio']:
                files.append({'kind': 'audio', 'file_id': data['audio']})
        self.confirm(message, mid, url, author, files, 'album')
        if not cached:
            for item, (path, _) in zip(files, data['items']):
                await self.cache_upload(message.chat_id, item, path)
        if files and data['audio_status'] != 'failed':
            slides = files[:len(data['items'])]
            audio = files[-1]['file_id'] if data['audio'] else None
            self.store.cache_media(message.chat_id, url, json.dumps({'items': slides, 'audio': audio}), 'album')

    async def send_album(self, bot, message, url, author, manifest=None, cached=None):
        chat, source = message.chat_id, message.message_id
        data = cached or read_album(manifest)
        # Resume interrupted legacy batches without duplicating their first slides.
        if not self.store.album_part(chat, source, url, 0):
            try:
                await self.send_rich(bot, message, url, author, data, cached=bool(cached))
                return
            except (BadRequest, EndPointNotFound) as exc:
                if cached and invalid_file(exc):
                    raise
                LOG.warning('Rich message rejected, using regular album')
        items = data['items']
        files, anchor, offset = [], None, 0
        while offset < len(items):
            count = min(10, len(items) - offset)
            if len(items) - offset - count == 1:
                count -= 1  # Telegram albums require 2–10 items: 11 becomes 9 + 2.
            previous = self.store.album_part(chat, source, url, offset)
            if previous:
                first, saved = previous
                if len(saved) != count:
                    raise DownloadError('Состав или разбиение альбома изменились после частичной отправки. '
                                        'Пришли ссылку новым сообщением. Исходное сообщение остаётся.')
            else:
                with ExitStack() as stack:
                    media = []
                    for index in range(offset, offset + count):
                        if cached:
                            kind, upload = items[index]['kind'], items[index]['file_id']
                        else:
                            path, kind = items[index]
                            upload = InputFile(stack.enter_context(path.open('rb')),
                                               filename=path.name, attach=True, read_file_handle=False)
                        options = {'media': upload}
                        if index == 0:
                            options['caption'] = f'Принёс: {author}\nАльбом · {len(items)} вложений'
                        media.append(InputMediaVideo(supports_streaming=True, **options) if kind == 'video'
                                     else InputMediaPhoto(**options))
                    with self.sending(chat, source, url):
                        sent = await bot.send_media_group(chat_id=chat, media=media,
                            message_thread_id=topic(message), read_timeout=90, write_timeout=90)
                if len(sent) != count or not all(result.message_id > 0 for result in sent):
                    raise DownloadError('Telegram не подтвердил все вложения альбома. Исходное сообщение остаётся.')
                first, saved = sent[0].message_id, []
                for result, item in zip(sent, items[offset:offset + count]):
                    kind = item['kind'] if cached else item[1]
                    saved.append(dict(attachment(result, kind), origin=result.message_id))
                self.store.mark_album_part(chat, source, url, offset, first, saved)
                if not cached:
                    for item, (path, _) in zip(saved, items[offset:offset+count]):
                        await self.cache_upload(chat, item, path)
            anchor = first if anchor is None else anchor
            files.extend(saved)
            offset += count

        audio_id, audio_status = None, data['audio_status']
        previous = self.store.album_part(chat, source, url, -1)
        if previous:
            audio_status = 'ready' if previous[0] else 'failed'
            audio_id = previous[1][0]['file_id'] if previous[1] else None
        elif data['audio']:
            try:
                with ExitStack() as stack:
                    audio = data['audio'] if cached else InputFile(
                        stack.enter_context(data['audio'].open('rb')), filename='album-audio.m4a', read_file_handle=False)
                    with self.sending(chat, source, url):
                        sent = await bot.send_audio(chat_id=chat, audio=audio, title='Музыка к альбому',
                            caption=f'Музыка к альбому · фрагмент до 30 секунд\nПринёс: {author}',
                            message_thread_id=topic(message),
                            reply_parameters=ReplyParameters(anchor, allow_sending_without_reply=True),
                            read_timeout=90, write_timeout=90)
                if not getattr(sent, 'message_id', None):
                    raise DownloadError(UNCONFIRMED)
                audio_id = sent.audio.file_id if getattr(sent, 'audio', None) else None
                self.store.mark_album_part(chat, source, url, -1, sent.message_id,
                                           [dict(attachment(sent, 'audio'), origin=sent.message_id)])
                audio_status = 'ready'
            except TelegramError as exc:
                if self.store.sent_kind(chat, source, url) == 'unconfirmed':
                    raise
                LOG.warning('Album audio send failed: %s', type(exc).__name__)
                self.store.mark_album_part(chat, source, url, -1, 0)
                audio_status = 'failed'

        if not self.store.album_part(chat, source, url, -2):
            notice = ('Музыка — отдельным сообщением.' if audio_status == 'ready' else
                      'Музыку получить или отправить не удалось.' if audio_status == 'failed' else 'Музыка не найдена.')
            # sendMediaGroup has no inline keyboard: reactions belong to this one album summary.
            with self.sending(chat, source, url):
                summary = await bot.send_message(chat_id=chat,
                    text=f'Альбом · {len(items)} вложений\nПринёс: {author}\n{notice}\nИсходная ссылка остаётся.',
                    reply_markup=keyboard(), message_thread_id=topic(message),
                    reply_parameters=ReplyParameters(anchor, allow_sending_without_reply=True))
            if not getattr(summary, 'message_id', None):
                raise DownloadError(UNCONFIRMED)
            self.store.mark_album_part(chat, source, url, -2, summary.message_id)
        mid = self.store.album_part(chat, source, url, -2)[0]
        audio_files = self.store.album_part(chat, source, url, -1)[1] if audio_id else []
        self.confirm(message, mid, url, author, files + audio_files, 'album')
        cacheable_audio = audio_status == 'none' or audio_status == 'ready' and bool(audio_id)
        if cacheable_audio and len(files) == len(items) and all(item['file_id'] for item in files):
            slides = [{k: v for k, v in item.items() if k != 'origin'} for item in files]
            self.store.cache_media(chat, url, json.dumps({'items': slides, 'audio': audio_id}), 'album')
        elif audio_status == 'failed':
            # Do not permanently hide a transient audio failure behind a successful album cache.
            self.store.forget_cached_media(chat, url)

    async def send_media(self, bot, message, media, kind, author, music=False, music_video=False):
        options = dict(chat_id=message.chat_id, caption=f'Принёс: {author}',
                       reply_markup=keyboard(music=music),
                       message_thread_id=topic(message),
                       read_timeout=90, write_timeout=90)
        if kind == 'photo':
            options['caption'] += '\nФото без музыки. Оригинал — по исходной ссылке.'
            return await bot.send_photo(photo=media, **options)
        if music_video:
            options['caption'] += '\nФото с музыкой • до 30 секунд'
            options['reply_parameters'] = ReplyParameters(message.message_id, allow_sending_without_reply=True)
        return await bot.send_video(video=media, supports_streaming=True, **options)

    def render_delay(self, chat, url):
        wait = self.render_retry_at.get((chat, url), 0) - time.monotonic()
        if wait > 0:
            return f'Сборка видео заняла слишком много времени. Повтори через {math.ceil(wait)} с.'
        return None

    async def make_music(self, update, context):
        query = update.callback_query
        if not query or not query.message or not self.allowed(update):
            if query:
                await query.answer()
            return
        message = query.message
        action = self.store.music_action(message.chat_id, message.message_id)
        if not action:
            await query.answer('Музыка для этого фото не найдена.', show_alert=True)
            return
        if action[2] is not None:
            await query.answer('Видео уже отправлено в чат.')
            return
        if delay := self.render_delay(message.chat_id, action[0]):
            await query.answer(delay, show_alert=True)
            return
        job = MusicJob(message, action[0], action[1])
        if job.key in self.pending:
            await query.answer('Видео уже в очереди или собирается.')
            return
        if self.store.sent_kind(*job.key, job.url) == 'unconfirmed':
            await query.answer(UNCONFIRMED, show_alert=True)
            return
        if self.queue.full() or not enqueue(self.store.db, job):
            await query.answer('Очередь заполнена. Попробуй чуть позже.', show_alert=True)
            return
        self.pending.add(job.key)
        self.queue.put_nowait(job)
        await query.answer('Добавил в очередь: фото с музыкой, до 30 секунд.')

    async def process_music(self, job, bot):
        message = job.message
        chat, source = message.chat_id, message.message_id
        action = self.store.music_action(chat, source)
        if not action or action[2] is not None:
            return
        if self.store.sent_kind(*job.key, job.url) == 'unconfirmed':
            raise DownloadError(UNCONFIRMED)
        await self.music_video(bot, message, job.url, job.author, manual=True)
        await self.edit_keyboard(chat, source, bot.edit_message_reply_markup)

    async def auto_music(self, bot, message, url, author, photo=None, *, deadline=None, cache_only=False):
        try:
            await self.music_video(bot, message, url, author, photo, deadline=deadline, cache_only=cache_only)
        except DownloadError:
            if self.store.sent_kind(message.chat_id, message.message_id, url) == 'unconfirmed':
                raise
            return False
        return True

    async def music_video(self, bot, message, url, author, photo=None, *, manual=False, deadline=None, cache_only=False):
        chat = message.chat_id
        cache_key = url + '#music-video'
        cached = self.store.cached_media(chat, cache_key)
        sent = None
        if cached:
            try:
                sent = await self.send_single(bot, message, url, author, cached[0], 'video',
                                              music_video=True, manual=manual)
            except BadRequest as exc:
                if not invalid_file(exc):
                    raise
                self.store.forget_cached_media(chat, cache_key)
        if sent is None:
            if cache_only:
                raise DownloadError('Нужно обновить исходное фото.')
            # Also check automatic attempts and jobs queued before the timeout.
            if delay := self.render_delay(chat, url):
                raise DownloadError(delay)
            with workspace() as tmp:
                try:
                    async with asyncio.timeout_at(deadline):
                        if photo and (photo.parent / 'audio.bin').is_file():
                            video = await render_files(photo, photo.parent / 'audio.bin', photo.parent / 'music.json')
                        elif photo and not url.startswith('https://www.instagram.com/'):
                            raise DownloadError('TikTok не предоставил доступный звук.')
                        else:
                            video = await render_music(url, tmp, self.cookies)
                except TimeoutError:
                    raise DownloadError('Превышено время обработки ссылки. Фото остаётся в чате.') from None
                except RenderTimeout:
                    now = time.monotonic()
                    self.render_retry_at = {k: t for k, t in self.render_retry_at.items() if t > now}
                    self.render_retry_at[chat, url] = now + RENDER_RETRY_DELAY
                    raise DownloadError(self.render_delay(chat, url)) from None
                with video.open('rb') as stream:
                    upload = InputFile(stream, filename='photo-music.mp4', read_file_handle=False)
                    sent = await self.send_single(bot, message, url, author, upload, 'video',
                                                  music_video=True, manual=manual)
                await self.cache_upload(chat, attachment(sent, 'video'), video, digest=True)
            if getattr(sent, 'video', None):
                self.store.cache_media(chat, cache_key, sent.video.file_id, 'video')
        return sent

    async def worker(self, app):
        while True:
            job = await self.queue.get()
            key = job.key
            self.active.add(key)
            interrupted = False
            try:
                if isinstance(job, VKJob):
                    await self.bridge.process(job, app.bot)
                elif isinstance(job, MusicJob):
                    await self.process_music(job, app.bot)
                else:
                    await self.process(job, app.bot)
            except asyncio.CancelledError:
                interrupted = True
                raise
            except Exception as exc:
                # Avoid logging tokens, signed media links or cookie contents.
                LOG.warning('Job failed: %s', str(exc) if isinstance(exc, DownloadError) else type(exc).__name__)
                text = str(exc) if isinstance(exc, DownloadError) else 'Не удалось отправить медиа. Исходное сообщение не удалено; попробуй ещё раз.'
                if isinstance(job, VKJob):
                    # Long Poll will refill from SQLite, with a delay on failure.
                    self.bridge.pause()
                else:
                    if isinstance(exc, NetworkError) and not isinstance(exc, BadRequest):
                        text = UNCONFIRMED
                    try:
                        if hasattr(job.message, 'reply_text'):
                            await job.message.reply_text(text)
                        else:
                            await app.bot.send_message(chat_id=key[0], message_thread_id=topic(job.message), text=text)
                    except Exception:
                        LOG.warning('Could not send failure notice')
            finally:
                self.active.discard(key)
                self.pending.discard(key)
                self.edited.discard(key)
                self.queue.task_done()
                if not interrupted:
                    if not isinstance(job, VKJob):
                        try:
                            with self.store.db:
                                self.store.db.execute('DELETE FROM tg_jobs WHERE chat=? AND source=?', key)
                        except sqlite3.Error:
                            LOG.warning('Could not clear Telegram job')
                    self.refill()

    def refill(self):
        while self.recovered and not self.queue.full():
            self.queue.put_nowait(self.recovered.pop(0))
        if self.bridge:
            try:
                self.bridge.pump()
            except Exception:
                self.bridge.pause()
                LOG.warning('VK queue temporarily unavailable')

    def recover(self):
        db = self.store.db
        for chat, mid, payload in db.execute('SELECT * FROM tg_receipts ORDER BY rowid'):
            if chat in self.publications.chats:
                try:
                    self.index_receipt(chat, mid, json.loads(payload))
                except (ValueError, KeyError, TypeError, AttributeError):
                    LOG.warning('Invalid Telegram receipt; index skipped')
        for chat, source, payload in db.execute('SELECT * FROM tg_jobs ORDER BY rowid').fetchall():
            try:
                if self.allowed_chats and chat not in self.allowed_chats:
                    raise ValueError
                job = restore_job(chat, source, payload)
            except (ValueError, KeyError, TypeError):
                with db:
                    db.execute('DELETE FROM tg_jobs WHERE chat=? AND source=?', (chat, source))
                LOG.warning('Removed invalid or disallowed pending Telegram job')
                continue
            self.pending.add(job.key)
            self.recovered.append(job)
        self.refill()

    async def react(self, update, context):
        query = update.callback_query
        if not query or not query.message or not self.allowed(update):
            if query:
                await query.answer()
            return
        await query.answer()
        chat, mid = query.message.chat.id, query.message.message_id
        if self.store.toggle_vote(chat, mid, query.from_user.id, int(query.data.split(':')[1])) is None:
            return
        self.publications.participant(chat, query.from_user)

        async def edit(**kwargs):
            await query.edit_message_reply_markup(reply_markup=kwargs['reply_markup'])
        await self.edit_keyboard(chat, mid, edit)

    async def edit_keyboard(self, chat, mid, edit):
        key = chat, mid
        if key in self.editing:
            return  # The later revision stays queued.
        db = self.store.db
        row = db.execute('''SELECT revision,coalesce(retry_at,0) FROM keyboard_updates
            LEFT JOIN keyboard_retry USING(chat,message) WHERE chat=? AND message=?''', key).fetchone()
        if row and row[1] and row[1] > time.time():
            return
        action = self.store.music_action(*key)
        markup = keyboard(self.store.counts(*key), music=bool(action and action[2] is None))
        self.editing.add(key)
        try:
            try:
                await edit(chat_id=chat, message_id=mid, reply_markup=markup)
            except (BadRequest, Forbidden):
                pass  # Already current, inaccessible or not editable.
            except TelegramError as exc:
                if row:
                    delay = exc.retry_after if isinstance(exc, RetryAfter) else 5
                    if hasattr(delay, 'total_seconds'):
                        delay = delay.total_seconds()
                    with db:
                        db.execute('INSERT OR REPLACE INTO keyboard_retry VALUES (?,?,?)',
                                   (*key, time.time() + max(1, delay)))
                LOG.warning('Reaction edit deferred: %s', type(exc).__name__)
                return
            if row:
                with db:
                    db.execute('DELETE FROM keyboard_updates WHERE chat=? AND message=? AND revision=?',
                               (*key, row[0]))
                    db.execute('DELETE FROM keyboard_retry WHERE chat=? AND message=?', key)
        finally:
            self.editing.discard(key)

    async def sync_keyboard(self, bot):
        # Coalesce web votes; serialize edits with Telegram callbacks. A later
        # revision arriving during the network request must remain queued.
        db = self.store.db
        chats = tuple(self.allowed_chats)
        allowed = f"chat IN ({','.join('?' for _ in chats)})" if chats else '1'
        rows = db.execute(f'''SELECT chat,message FROM keyboard_updates u
            LEFT JOIN keyboard_retry USING(chat,message)
            WHERE {allowed} AND coalesce(retry_at,0)<=?
            ORDER BY u.rowid LIMIT 5''', (*chats, time.time())).fetchall()
        for chat, mid in rows:
            if (chat, mid) not in self.editing:
                await self.edit_keyboard(chat, mid, bot.edit_message_reply_markup)
                return

    async def index_cached_videos(self):
        disk = Disk.configured()
        if disk.limit <= 0:
            return
        for rows in self.publications.unhashed_videos():
            # Repeated cached sends share the same exact file ID.
            files = {(chat, exact): (fid, size) for _, chat, exact, fid, size in rows}
            for (chat, exact), (fid, size) in files.items():
                digest = await asyncio.to_thread(disk.video_digest, fid, size)
                if digest:
                    with self.store.db:
                        self.publications.remember_video(chat, exact, digest)

    async def keyboard_worker(self, bot):
        if self.publications.chats and os.getenv('VIDIK_ENABLED') == 'true':
            try:
                await self.index_cached_videos()
            except (OSError, ValueError, sqlite3.Error):
                LOG.warning('Could not index cached videos')
        while True:
            await asyncio.sleep(1)
            try:
                await self.sync_keyboard(bot)
            except (TelegramError, sqlite3.Error):
                LOG.warning('Could not synchronize reaction keyboard')
                await asyncio.sleep(5)

    async def check_deliveries(self, bot, chat):
        ids = self.publications.due(chat)
        if not ids:
            return
        results = await self.uploader.check_messages(chat, ids)
        if any(results.values()):
            member = await bot.get_chat_member(chat, bot.id)
            if member.status not in ('administrator', 'creator', 'member'):
                return
        self.publications.record_checks(chat, results)

    async def delivery_worker(self, bot):
        while True:
            for chat in self.publications.chats:
                await asyncio.sleep(30)
                try:
                    await asyncio.wait_for(self.check_deliveries(bot, chat), timeout=25)
                except Exception as exc:
                    LOG.warning('Could not check Vidik deliveries: %s', type(exc).__name__)

    async def initialize(self, app):
        await asyncio.to_thread(reclaim)
        await app.bot.set_my_commands([BotCommand('start', 'Как пользоваться'),
                                       BotCommand('status', 'Состояние бота'),
                                       BotCommand('autodelete', 'Удаление ссылок: on или off'),
                                       BotCommand('vk_link', 'Привязать ВК к этому чату (админ)'),
                                       BotCommand('vk_links', 'Связи ВК с этим чатом (админ)')])
        self.recover()
        self.workers = [asyncio.create_task(self.worker(app), name='media'),
                        asyncio.create_task(self.keyboard_worker(app.bot), name='keyboards')]
        if self.publications.chats:
            if self.uploader and os.getenv('VIDIK_ENABLED') == 'true':
                self.workers.append(asyncio.create_task(self.delivery_worker(app.bot)))
        if self.bridge:
            self.bridge_task = asyncio.create_task(self.bridge.run())
        LOG.info('Bot started: workers=1 queue=%s', self.queue.maxsize)
        if self.cookies and not self.allowed_chats:
            LOG.warning('Instagram cookies enabled without ALLOWED_CHAT_IDS; restrict access to trusted chats')

    async def stop(self, app):
        self.poll_failed()
        if self.bridge_task:
            self.bridge_task.cancel()
            await asyncio.gather(self.bridge_task, return_exceptions=True)
        for worker in self.workers:
            worker.cancel()
        await asyncio.gather(*self.workers, return_exceptions=True)
        self.store.close()
        if self.uploader:
            await self.uploader.close()


async def on_error(update, context):
    LOG.warning('Update failed: %s', type(context.error).__name__)


def main():
    health = HealthMarker()
    health.clear()  # A restart must not inherit the previous process's ready marker.
    load_dotenv()
    token = os.getenv('BOT_TOKEN', '').strip()
    if not token or token == 'PUT_TOKEN_HERE':
        raise SystemExit('Укажи BOT_TOKEN в файле .env. Токен выдаёт @BotFather через /newbot.')
    cookies = os.getenv('INSTAGRAM_COOKIES_FILE') or None
    if cookies and not Path(cookies).is_file():
        raise SystemExit('Не найден файл INSTAGRAM_COOKIES_FILE.')
    try:
        allowed = [int(value.strip()) for value in os.getenv('ALLOWED_CHAT_IDS', '').split(',') if value.strip()]
    except ValueError:
        raise SystemExit('ALLOWED_CHAT_IDS должен содержать номера чатов через запятую.') from None
    try:
        vidik = [int(v) for v in os.getenv('VIDIK_CHAT_IDS', '').split(',') if v.strip()]
        if any(c >= 0 or allowed and c not in allowed for c in vidik):
            raise ValueError
    except ValueError:
        raise SystemExit('VIDIK_CHAT_IDS: укажи только ID разрешённых групп через запятую.') from None
    service = ReelsBot(Store(os.getenv('DATABASE_PATH', 'data/bot.sqlite3')), allowed, cookies, health, vidik)
    service.uploader = MTUpload.configured(token)
    try:
        vk_config = VKConfig.from_env()
    except ValueError as exc:
        service.store.close()
        raise SystemExit(str(exc)) from None
    if vk_config:
        service.bridge = VKBridge(service, vk_config)
    polling = PollingRequest(service, connection_pool_size=1, connect_timeout=30, read_timeout=30,
                             pool_timeout=30)
    app = (Application.builder().token(token).concurrent_updates(2).connection_pool_size(4)
           .pool_timeout(30)
           .connect_timeout(30).read_timeout(30)
           .get_updates_request(polling)
            .rate_limiter(BotRateLimiter(max_retries=0)).media_write_timeout(90)
           .post_init(service.initialize).post_stop(service.stop).build())
    app.add_handler(MessageHandler(filters.UpdateType.EDITED_MESSAGE, service.receive))
    app.add_handler(CommandHandler(['start', 'help'], service.start))
    app.add_handler(CommandHandler('status', service.status))
    app.add_handler(CommandHandler('autodelete', service.auto_delete))
    app.add_handler(CommandHandler('vk_link', service.vk_link))
    app.add_handler(CommandHandler('vk_links', service.vk_links))
    app.add_handler(CallbackQueryHandler(service.react, pattern=r'^r:[0-3]$'))
    app.add_handler(CallbackQueryHandler(service.make_music, pattern=r'^music$'))
    app.add_handler(MessageHandler(filters.UpdateType.MESSAGE & (filters.TEXT | filters.CAPTION) &
                                   ~filters.COMMAND, service.receive))
    app.add_error_handler(on_error)
    app.run_polling(allowed_updates=['message', 'edited_message', 'callback_query'], drop_pending_updates=False,
                    bootstrap_retries=3)
