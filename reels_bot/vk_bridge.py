"""Opt-in VK community Long Poll -> Telegram bridge, sharing the bot's one worker."""
import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from telegram import InputFile
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter

from reels_bot.downloader import MAX_BYTES, DownloadError, run_process
from reels_bot.workers.vk import normalize_vk
from reels_bot.workspace import workspace

LOG = logging.getLogger('reels_bot.vk')
CODE_TTL = 600
PENDING_LIMIT = 20
HISTORY_LIMIT = 1000
API_VERSION = '5.199'


@dataclass(frozen=True)
class VKConfig:
    token: str
    group: int
    users: frozenset

    @classmethod
    def from_env(cls):
        token = os.getenv('VK_GROUP_TOKEN', '').strip()
        if not token:
            return None
        try:
            group = int(os.getenv('VK_GROUP_ID', '0'))
            users = frozenset(int(x.strip()) for x in os.getenv('VK_ALLOWED_USER_IDS', '').split(',') if x.strip())
            if group <= 0 or not users or any(x <= 0 for x in users):
                raise ValueError
        except ValueError:
            raise ValueError('VK_GROUP_ID и непустой VK_ALLOWED_USER_IDS должны содержать положительные ID.') from None
        return cls(token, group, users)


class VKError(Exception):
    pass


def safe_server(url):
    try:
        p = urlsplit(url)
        return (len(url) <= 4096 and p.scheme == 'https' and not p.username and not p.password
                and p.port is None and p.hostname is not None
                and any(p.hostname == host or p.hostname.endswith('.' + host) for host in ('vk.com', 'vk.ru')))
    except (ValueError, TypeError):
        return False


class VKClient:
    def __init__(self, config, http):
        self.config, self.http = config, http

    async def request(self, method, url, **kwargs):
        async with self.http.stream(method, url, **kwargs) as response:
            response.raise_for_status()
            body = bytearray()
            async for chunk in response.aiter_bytes(64 * 1024):
                body.extend(chunk)
                if len(body) > 2 * 1024**2:
                    raise VKError('VK_RESPONSE_LIMIT')
            data = json.loads(body)
            if not isinstance(data, dict):
                raise VKError('VK_BAD_RESPONSE')
            return data

    async def api(self, method, **params):
        data = await self.request('POST', 'https://api.vk.com/method/' + method,
            data={**params, 'access_token': self.config.token, 'v': API_VERSION})
        if 'error' in data or 'response' not in data:
            raise VKError('VK_API_ERROR')  # Never propagate request_params, token or provider messages.
        return data['response']

    async def notify(self, peer, text):
        await self.api('messages.send', peer_id=peer, message=text, random_id=secrets.randbelow(2**31-1)+1)


@dataclass(frozen=True)
class VKJob:
    identifier: str
    peer: int
    sender: int
    url: str
    chat: int
    topic: int
    route: str

    @property
    def key(self):
        return self.chat, 'vk', self.identifier


class BridgeStore:
    def __init__(self, db, group=0):
        self.db, self.group = db, group
        db.executescript('''
            CREATE TABLE IF NOT EXISTS vk_codes(hash TEXT PRIMARY KEY, group_id INTEGER, chat INTEGER, topic INTEGER,
                expires REAL);
            CREATE TABLE IF NOT EXISTS vk_routes(group_id INTEGER, peer INTEGER, chat INTEGER, topic INTEGER,
                nonce TEXT NOT NULL, PRIMARY KEY(group_id,peer));
            CREATE TABLE IF NOT EXISTS vk_jobs(id TEXT PRIMARY KEY, group_id INTEGER, peer INTEGER, sender INTEGER, url TEXT,
                chat INTEGER, topic INTEGER, route TEXT, status TEXT, result INTEGER);
            CREATE TABLE IF NOT EXISTS vk_state(name TEXT PRIMARY KEY, value TEXT);
        ''')
        with db:
            db.execute("UPDATE vk_jobs SET status='uncertain' WHERE status='sending'")

    def code(self, chat, topic):
        code = secrets.token_urlsafe(12)
        digest = hashlib.sha256(code.encode()).hexdigest()
        with self.db:
            self.db.execute('DELETE FROM vk_codes WHERE expires<? OR (group_id=? AND chat=? AND topic=?)',
                            (time.time(), self.group, chat, topic))
            if self.db.execute('SELECT count(*) FROM vk_codes').fetchone()[0] >= 64:
                raise VKError('VK_CODE_LIMIT')
            self.db.execute('INSERT INTO vk_codes VALUES (?,?,?,?,?)', (digest, self.group, chat, topic, time.time()+CODE_TTL))
        return code

    def bind(self, peer, code):
        if not re.fullmatch(r'[A-Za-z0-9_-]{16}', code):
            return False
        digest = hashlib.sha256(code.encode()).hexdigest()
        with self.db:
            target = self.db.execute('SELECT chat,topic FROM vk_codes WHERE hash=? AND group_id=? AND expires>=?',
                                     (digest, self.group, time.time())).fetchone()
            if not target:
                return False
            self.db.execute('DELETE FROM vk_codes WHERE hash=?', (digest,))
            self.db.execute('INSERT OR REPLACE INTO vk_routes VALUES (?,?,?,?,?)',
                            (self.group, peer, *target, secrets.token_hex(16)))
        return True

    def route(self, peer):
        return self.db.execute('SELECT chat,topic,nonce FROM vk_routes WHERE group_id=? AND peer=?', (self.group, peer)).fetchone()

    def unlink(self, chat, topic):
        with self.db:
            self.db.execute('DELETE FROM vk_routes WHERE group_id=? AND chat=? AND topic=?', (self.group, chat, topic))
            self.db.execute('DELETE FROM vk_codes WHERE group_id=? AND chat=? AND topic=?', (self.group, chat, topic))

    def add(self, identifier, peer, sender, url, target):
        if self.db.execute('SELECT 1 FROM vk_jobs WHERE id=?', (identifier,)).fetchone():
            return True
        with self.db:
            if self.db.execute("SELECT count(*) FROM vk_jobs WHERE group_id=? AND status IN ('queued','sending')", (self.group,)).fetchone()[0] >= PENDING_LIMIT:
                return False
            self.db.execute('INSERT INTO vk_jobs VALUES (?,?,?,?,?,?,?,?,\'queued\',NULL)',
                            (identifier, self.group, peer, sender, url, *target))
        return True

    def queued(self):
        return [VKJob(*row) for row in self.db.execute(
            "SELECT id,peer,sender,url,chat,topic,route FROM vk_jobs WHERE group_id=? AND status='queued' ORDER BY rowid", (self.group,))]

    def status(self, job, status, result=None):
        with self.db:
            self.db.execute('UPDATE vk_jobs SET status=?,result=? WHERE id=?', (status, result, job.identifier))
            self.db.execute("DELETE FROM vk_jobs WHERE rowid IN (SELECT rowid FROM vk_jobs "
                "WHERE status NOT IN ('queued','sending') ORDER BY rowid DESC LIMIT -1 OFFSET ?)", (HISTORY_LIMIT,))


def video_urls(message):
    urls = []
    attachments = message.get('attachments')
    for attachment in attachments[:20] if isinstance(attachments, list) else []:
        if not isinstance(attachment, dict) or attachment.get('type') != 'video':
            continue
        video = attachment.get('video')
        if (not isinstance(video, dict) or video.get('platform') not in (None, '', 'vk', 'VK')
                or video.get('live_status')):
            continue
        owner, identifier = video.get('owner_id'), video.get('id')
        if type(owner) is int and type(identifier) is int:
            url = normalize_vk(f'https://vk.com/video{owner}_{identifier}')
            if url:
                urls.append(url)
    for raw in re.findall(r'https?://[^\s<>]+', str(message.get('text') or '')[:10000]):
        url = normalize_vk(raw)
        if url:
            urls.append(url)
    return list(dict.fromkeys(urls))[:3]


async def download_vk(url, directory):
    root = Path(directory)
    code = await run_process([sys.executable, '-m', 'reels_bot.workers.vk', url, str(root)],
                             root / 'vk.log', 150, 'ВКонтакте')
    path = root / 'video.mp4'
    if code or not path.exists() or not 0 < path.stat().st_size <= MAX_BYTES:
        raise DownloadError('Не удалось получить публичное видео ВК в пределах 48 МБ.')
    probe = root / 'vk-probe.json'
    with probe.open('wb') as output:
        code = await run_process(['ffprobe', '-v', 'error', '-show_entries',
            'stream=codec_type,codec_name,width,height', '-of', 'json', str(path)], root / 'vk-probe.log',
            10, 'FFprobe', stdout=output)
    try:
        if probe.stat().st_size > 16384:
            raise ValueError
        streams = json.loads(probe.read_text())['streams']
        video = next(s for s in streams if s['codec_type'] == 'video')
        if (code or video['codec_name'] != 'h264' or not 0 < video['width'] <= 1280
                or not 0 < video['height'] <= 1280
                or any(s['codec_name'] != 'aac' for s in streams if s['codec_type'] == 'audio')):
            raise ValueError
    except (ValueError, KeyError, TypeError, StopIteration):
        raise DownloadError('ВК не предоставил совместимый H.264/AAC ролик до 1280 пикселей.') from None
    return path


class VKBridge:
    def __init__(self, service, config):
        self.service, self.config = service, config
        self.store = BridgeStore(service.store.db, config.group)
        self.client = None
        self.ready = False
        self.resume_at = 0

    def pause(self):
        self.resume_at = time.monotonic() + 10

    def pump(self):
        if time.monotonic() < self.resume_at:
            return
        for job in self.store.queued():
            if self.service.queue.full():
                break
            if job.key not in self.service.pending:
                self.service.pending.add(job.key)
                self.service.queue.put_nowait(job)

    async def notify(self, peer, text):
        if self.client:
            try:
                await self.client.notify(peer, text)
            except Exception:
                LOG.warning('VK notification unavailable')

    async def event(self, update):
        if update.get('type') != 'message_new' or update.get('group_id') != self.config.group:
            return
        obj = update.get('object')
        message = obj.get('message') if isinstance(obj, dict) else None
        if not isinstance(message, dict) or message.get('out', 0):
            return
        peer, sender = message.get('peer_id'), message.get('from_id')
        mid = message.get('conversation_message_id')
        if type(peer) is not int or peer <= 0 or type(sender) is not int or sender not in self.config.users:
            return
        if peer < 2000000000 and peer != sender:
            return
        text = str(message.get('text') or '').strip()
        if text.startswith('/tg_bind '):
            if peer >= 2000000000:
                try:
                    members = await self.client.api('messages.getConversationMembers', peer_id=peer)
                    items = members.get('items') if isinstance(members, dict) else []
                    admin = any(item.get('member_id') == sender and (item.get('is_admin') or item.get('is_owner'))
                                for item in items if isinstance(item, dict))
                except Exception:
                    admin = False
                if not admin:
                    await self.notify(peer, 'Привязку создаёт администратор беседы ВК. Боту нужен доступ к списку участников.')
                    return
            bound = self.store.bind(peer, text.removeprefix('/tg_bind ').strip())
            await self.notify(peer, 'Связь с Telegram сохранена.' if bound else 'Код неверен или истёк. Получи новый через /vk_link в Telegram.')
            return
        target = self.store.route(peer)
        if not target or type(mid) is not int or mid <= 0:
            return
        for index, url in enumerate(video_urls(message)):
            identifier = f'{self.config.group}:{peer}:{mid}:{index}'
            if not self.store.add(identifier, peer, sender, url, target):
                await self.notify(peer, 'Очередь моста заполнена. Пришли видео позже.')
                break
        self.pump()

    async def run(self):
        delay = 1
        async with httpx.AsyncClient(timeout=35, follow_redirects=False,
                headers={'Accept-Encoding': 'identity'},
                limits=httpx.Limits(max_connections=3, max_keepalive_connections=3)) as http:
            self.client = VKClient(self.config, http)
            while True:
                try:
                    server = await self.client.api('groups.getLongPollServer', group_id=self.config.group)
                    if not isinstance(server, dict) or not safe_server(server.get('server')):
                        raise VKError('VK_UNSAFE_SERVER')
                    state_key = f'ts:{self.config.group}'
                    saved = self.store.db.execute('SELECT value FROM vk_state WHERE name=?', (state_key,)).fetchone()
                    ts = saved[0] if saved else server['ts']
                    while True:
                        self.pump()
                        data = await self.client.request('GET', server['server'], params={
                            'act': 'a_check', 'key': server['key'], 'ts': ts, 'wait': 25})
                        failed = data.get('failed')
                        if failed in (2, 3):
                            self.ready = False
                            if failed == 3:
                                with self.store.db:
                                    self.store.db.execute('DELETE FROM vk_state WHERE name=?', (state_key,))
                                LOG.warning('VK Long Poll history expired; offline events may be unavailable')
                            await asyncio.sleep(delay)
                            delay = min(delay * 2, 30)
                            break
                        if failed not in (None, 1):
                            raise VKError('VK_BAD_LONGPOLL')
                        if failed == 1:
                            LOG.warning('VK Long Poll checkpoint expired; some offline events may be unavailable')
                        if not failed:
                            updates = data.get('updates')
                            if not isinstance(updates, list) or len(updates) > 1000:
                                raise VKError('VK_BAD_EVENTS')
                            for update in updates:
                                if isinstance(update, dict):
                                    await self.event(update)
                        ts = str(data['ts'])
                        if len(ts) > 128:
                            raise VKError('VK_BAD_TS')
                        with self.store.db:
                            self.store.db.execute('INSERT OR REPLACE INTO vk_state VALUES (?,?)', (state_key, ts))
                        self.ready, delay = True, 1
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self.ready = False
                    LOG.warning('VK polling unavailable; retrying (no private diagnostics)')
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 30)

    async def process(self, job, bot):
        target = self.store.route(job.peer)
        if (target != (job.chat, job.topic, job.route) or job.sender not in self.config.users
                or self.service.allowed_chats and job.chat not in self.service.allowed_chats):
            self.store.status(job, 'cancelled')
            return
        try:
            with workspace() as tmp:
                path = await download_vk(job.url, tmp)
                if self.store.route(job.peer) != target:
                    self.store.status(job, 'cancelled')
                    return
                self.store.status(job, 'sending')
                with path.open('rb') as stream:
                    sent = await bot.send_video(chat_id=job.chat, message_thread_id=job.topic or None,
                        video=InputFile(stream, filename='vk-video.mp4', read_file_handle=False),
                        caption=f'Из ВК · id{job.sender}\n{job.url}', supports_streaming=True,
                        read_timeout=90, write_timeout=90)
            self.store.status(job, 'done', sent.message_id)
        except asyncio.CancelledError:
            # A persisted 'sending' is quarantined on restart, never blindly resent.
            raise
        except (BadRequest, Forbidden, RetryAfter):
            self.store.status(job, 'failed')
            await self.notify(job.peer, 'Telegram отклонил отправку. Проверь тему и права бота или повтори позже.')
        except NetworkError:
            self.store.status(job, 'uncertain')
            await self.notify(job.peer, 'Не удалось подтвердить доставку. Проверь Telegram перед повторной отправкой.')
        except DownloadError as exc:
            self.store.status(job, 'failed')
            await self.notify(job.peer, str(exc) + ' Исходник ВК не удалён.')
        except Exception:
            self.store.status(job, 'failed')
            await self.notify(job.peer, 'Не удалось переслать видео. Нужен доступный публичный ролик ВК до 48 МБ. Исходник не удалён.')
