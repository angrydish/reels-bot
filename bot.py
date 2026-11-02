"""Telegram-бот: ссылки Instagram/Shorts -> видео или фото в том же чате."""
import asyncio
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from dotenv import load_dotenv
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, InputFile, ReplyParameters
from telegram.error import BadRequest, TelegramError
from telegram.ext import (AIORateLimiter, Application, CallbackQueryHandler,
                          CommandHandler, MessageHandler, filters)

from core import REACTIONS, Store, extract_urls, only_links
from downloader import DownloadError, download, photo_has_music, render_music

LOG = logging.getLogger('reels_bot')
HELP = ('Кидай ссылку на Instagram, kkinstagram.com или YouTube Shorts - пришлю видео сюда.\n'
        'Если в Instagram нет видеопотока, попробую прислать фото без музыки. Исходная ссылка останется.\n'
        'Если найдена музыка, под фото будет кнопка «🎵 Сделать видео» (до 30 секунд).\n'
        'Под роликом реакции: одна на человека. Повторное нажатие снимает голос.\n\n'
        '/autodelete on - удалять сообщения, состоящие только из ссылок\n'
        '/autodelete off - сохранять исходные сообщения (по умолчанию)\n'
        '/status - состояние и номер чата\n\n'
        'Удаление настраивают только администраторы группы. '
        'Для чтения ссылок отключи Privacy Mode в BotFather и заново добавь бота '
        'или назначь его администратором.')


def keyboard(counts=None, music=False):
    counts = counts or [0] * len(REACTIONS)
    rows = [[InlineKeyboardButton(f'{emoji} {counts[i]}', callback_data=f'r:{i}')
             for i, emoji in enumerate(REACTIONS)]]
    if music:
        rows.append([InlineKeyboardButton('🎵 Сделать видео', callback_data='music')])
    return InlineKeyboardMarkup(rows)


@dataclass
class Job:
    message: object
    urls: list[str]
    delete_original: bool

    @property
    def key(self):
        return self.message.chat_id, self.message.message_id


@dataclass
class MusicJob:
    message: object
    url: str
    author: str

    @property
    def key(self):
        # Keep music tasks distinct from incoming messages in the same shared queue.
        return self.message.chat_id, -self.message.message_id


class ReelsBot:
    def __init__(self, store, allowed_chats=(), cookies=None):
        self.store = store
        self.allowed_chats = set(allowed_chats)
        self.cookies = cookies
        self.queue = asyncio.Queue(maxsize=5)
        self.pending = set()
        self.active = set()
        self.workers = []
        self.reaction_lock = asyncio.Lock()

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
        # Edits and channel posts are intentionally excluded.
        message = update.message
        if not message or not self.allowed(update):
            return
        text = message.text or message.caption or ''
        entities = message.entities or message.caption_entities or ()
        urls = extract_urls(text, [e.url for e in entities if e.type == 'text_link' and e.url])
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
        if self.queue.full():
            await message.reply_text('Очередь заполнена. Пришли ссылку чуть позже.')
            return
        self.pending.add(key)
        self.queue.put_nowait(Job(message, urls, bool(message.text and only_links(text)
                                 and self.store.auto_delete(message.chat_id))))

    async def process(self, job, bot):
        message = job.message
        chat = message.chat_id
        has_photo = False
        author = (message.sender_chat.title if message.sender_chat else
                  message.from_user.full_name if message.from_user else 'Участник')[:100]
        for url in job.urls:
            previous_kind = self.store.sent_kind(chat, message.message_id, url)
            if previous_kind:
                has_photo |= previous_kind == 'photo'
                continue
            cached = self.store.cached_media(chat, url)
            sent = None
            music = self.store.cached_music(chat, url) if cached and cached[1] == 'photo' else False
            if music is None:
                cached, music = None, False
            if cached:
                file_id, kind = cached
                try:
                    sent = await self.send_media(bot, message, file_id, kind, author, music=music)
                except BadRequest as exc:
                    if not any(term in str(exc).lower() for term in
                               ('file identifier', 'file_id', 'file reference')):
                        raise
                    self.store.forget_cached_media(chat, url)
            if sent is None:
                with TemporaryDirectory(prefix='reels-') as tmp:
                    media = await download(url, tmp, self.cookies)
                    kind = 'photo' if media.suffix in ('.jpg', '.png') else 'video'
                    music = kind == 'photo' and photo_has_music(media)
                    with media.open('rb') as stream:
                        # Passing a plain file handle makes PTB read the entire file into RAM.
                        upload = InputFile(stream, filename=media.name, read_file_handle=False)
                        sent = await self.send_media(bot, message, upload, kind, author, music=music)
                if kind == 'photo':
                    photos = getattr(sent, 'photo', ())
                    file_id = photos[-1].file_id if photos else None
                else:
                    video = getattr(sent, 'video', None)
                    file_id = video.file_id if video else None
                if file_id:
                    self.store.cache_media(chat, url, file_id, kind, music=music)
            self.store.register(chat, sent.message_id)
            if music:
                self.store.register_music(chat, sent.message_id, url, author)
            self.store.mark_sent(chat, message.message_id, url, kind)
            has_photo |= kind == 'photo'
        # Recheck setting: an admin can disable deletion while a job is running.
        # A photo/cover is not a replacement for a post with music or a carousel.
        if job.delete_original and not has_photo and self.store.auto_delete(chat):
            try:
                await message.delete()
            except TelegramError:
                await message.reply_text('Видео отправлено, но удалить ссылку не получилось. Проверь право бота на удаление сообщений.')

    async def send_media(self, bot, message, media, kind, author, music=False, music_video=False):
        options = dict(chat_id=message.chat_id, caption=f'Принёс: {author}',
                       reply_markup=keyboard(music=music), message_thread_id=message.message_thread_id,
                       read_timeout=90, write_timeout=90)
        if kind == 'photo':
            options['caption'] += '\nФото/обложка без музыки. Оригинал — по исходной ссылке.'
            return await bot.send_photo(photo=media, **options)
        if music_video:
            options['caption'] += '\nФото с музыкой • до 30 секунд'
            options['reply_parameters'] = ReplyParameters(message.message_id, allow_sending_without_reply=True)
        return await bot.send_video(video=media, supports_streaming=True, **options)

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
        job = MusicJob(message, action[0], action[1])
        if job.key in self.pending:
            await query.answer('Видео уже в очереди или собирается.')
            return
        if self.queue.full():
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
        cache_key = job.url + '#music-video'
        cached = self.store.cached_media(chat, cache_key)
        sent = None
        if cached:
            try:
                sent = await self.send_media(bot, message, cached[0], 'video', job.author, music_video=True)
            except BadRequest as exc:
                if not any(term in str(exc).lower() for term in ('file identifier', 'file_id', 'file reference')):
                    raise
                self.store.forget_cached_media(chat, cache_key)
        if sent is None:
            with TemporaryDirectory(prefix='reels-music-') as tmp:
                video = await render_music(job.url, tmp, self.cookies)
                with video.open('rb') as stream:
                    upload = InputFile(stream, filename='photo-music.mp4', read_file_handle=False)
                    sent = await self.send_media(bot, message, upload, 'video', job.author, music_video=True)
            if getattr(sent, 'video', None):
                self.store.cache_media(chat, cache_key, sent.video.file_id, 'video')
        self.store.finish_music(chat, source, sent.message_id)
        # Keep photo votes intact, and prevent a concurrent vote from restoring the button.
        async with self.reaction_lock:
            try:
                await bot.edit_message_reply_markup(chat_id=chat, message_id=source,
                    reply_markup=keyboard(self.store.counts(chat, source)))
            except TelegramError:
                LOG.warning('Could not remove completed music button')

    async def worker(self, app):
        while True:
            job = await self.queue.get()
            key = job.key
            self.active.add(key)
            try:
                if isinstance(job, MusicJob):
                    await self.process_music(job, app.bot)
                else:
                    await self.process(job, app.bot)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Avoid logging tokens, signed media links or cookie contents.
                LOG.warning('Job failed: %s', str(exc) if isinstance(exc, DownloadError) else type(exc).__name__)
                text = str(exc) if isinstance(exc, DownloadError) else 'Не удалось отправить видео. Ссылка сохранена; попробуй ещё раз.'
                try:
                    await job.message.reply_text(text)
                except TelegramError:
                    LOG.warning('Could not send failure notice')
            finally:
                self.active.discard(key)
                self.pending.discard(key)
                self.queue.task_done()

    async def react(self, update, context):
        query = update.callback_query
        if not query or not query.message or not self.allowed(update):
            if query:
                await query.answer()
            return
        await query.answer()
        async with self.reaction_lock:
            counts = self.store.toggle_vote(query.message.chat.id, query.message.message_id,
                                            query.from_user.id, int(query.data.split(':')[1]))
            if counts is None:
                return
            try:
                action = self.store.music_action(query.message.chat.id, query.message.message_id)
                await query.edit_message_reply_markup(reply_markup=keyboard(counts, music=bool(action and action[2] is None)))
            except BadRequest as exc:
                if 'message is not modified' not in str(exc).lower():
                    raise

    async def initialize(self, app):
        await app.bot.set_my_commands([BotCommand('start', 'Как пользоваться'),
                                      BotCommand('status', 'Состояние бота'),
                                      BotCommand('autodelete', 'Удаление ссылок: on или off')])
        self.workers = [asyncio.create_task(self.worker(app))]
        LOG.info('Bot started: workers=1 queue=%s', self.queue.maxsize)
        if self.cookies and not self.allowed_chats:
            LOG.warning('Instagram cookies enabled without ALLOWED_CHAT_IDS; restrict access to trusted chats')

    async def stop(self, app):
        for worker in self.workers:
            worker.cancel()
        await asyncio.gather(*self.workers, return_exceptions=True)
        self.store.close()


async def on_error(update, context):
    LOG.warning('Update failed: %s', type(context.error).__name__)


def main():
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
    service = ReelsBot(Store(os.getenv('DATABASE_PATH', 'data/bot.sqlite3')), allowed, cookies)
    app = (Application.builder().token(token).concurrent_updates(2).connection_pool_size(4)
           .pool_timeout(30)
           .connect_timeout(30).read_timeout(30)
           .get_updates_connect_timeout(30).get_updates_read_timeout(30)
           .rate_limiter(AIORateLimiter(max_retries=2)).media_write_timeout(90)
           .post_init(service.initialize).post_stop(service.stop).build())
    app.add_handler(CommandHandler(['start', 'help'], service.start))
    app.add_handler(CommandHandler('status', service.status))
    app.add_handler(CommandHandler('autodelete', service.auto_delete))
    app.add_handler(CallbackQueryHandler(service.react, pattern=r'^r:[0-3]$'))
    app.add_handler(CallbackQueryHandler(service.make_music, pattern=r'^music$'))
    app.add_handler(MessageHandler((filters.TEXT | filters.CAPTION) & ~filters.COMMAND, service.receive))
    app.add_error_handler(on_error)
    app.run_polling(allowed_updates=['message', 'callback_query'], drop_pending_updates=False,
                    bootstrap_retries=3)


if __name__ == '__main__':
    logging.basicConfig(level=logging.WARNING, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    LOG.setLevel(logging.INFO)
    main()
