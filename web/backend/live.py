"""Telegram-only API. One ASGI worker owns the bounded session table."""
import asyncio
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
from fastapi import Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from timeline import page, summary, voters

LOG = logging.getLogger('vidik.startup')


def startup_error(status, reason):
    # Only fixed reason codes, never URLs, headers, chat IDs or Telegram responses.
    LOG.warning('Mini App startup: %s', reason)
    return HTTPException(status, detail=reason)


def verify(raw, token):
    if not raw:
        raise startup_error(401, 'missing_init')
    try:
        pairs = parse_qsl(raw, strict_parsing=True, max_num_fields=32)
        fields = dict(pairs)
        supplied = bytes.fromhex(fields.pop('hash'))
        if len(pairs) != len(fields) + 1:
            raise ValueError
        data = '\n'.join(f'{k}={v}' for k, v in sorted(fields.items()))
        secret = hmac.digest(b'WebAppData', token.encode(), 'sha256')
        if not hmac.compare_digest(supplied, hmac.digest(secret, data.encode(), 'sha256')):
            raise ValueError
        if not -30 <= time.time() - int(fields['auth_date']) <= 600:
            raise startup_error(401, 'expired_init')
        user = json.loads(fields['user'])
        if type(user['id']) is not int or user['id'] <= 0 or not user['first_name']:
            raise ValueError
        return user
    except (KeyError, ValueError, TypeError):
        raise startup_error(401, 'invalid_init') from None


class Telegram:
    def __init__(self, token):
        self.token = token
        self.client = httpx.AsyncClient(base_url='https://api.telegram.org', timeout=12,
                                        limits=httpx.Limits(max_connections=12), trust_env=False)
        self.slots = asyncio.Semaphore(4)

    async def call(self, method, **params):
        try:
            response = await self.client.post(f'/bot{self.token}/{method}', json=params)
            body = response.json()
            if response.is_success and body.get('ok'):
                return body['result']
        except (httpx.HTTPError, ValueError, KeyError):
            pass
        raise HTTPException(502)

    async def member(self, chat, user):
        info = await self.call('getChatMember', chat_id=chat, user_id=user)
        return (info['status'] in ('creator', 'administrator', 'member') or
                info['status'] == 'restricted' and info.get('is_member') is True)

    async def stream(self, item, byte_range):
        if byte_range and not re.fullmatch(r'bytes=(?:\d{1,15}-\d{0,15}|-\d{1,15})', byte_range):
            raise HTTPException(416)
        if (item['file_size'] or 0) > 20 * 1024**2:
            raise HTTPException(413)
        if self.slots.locked():
            raise HTTPException(503)
        await self.slots.acquire()
        upstream = None
        try:
            info = await self.call('getFile', file_id=item['file_id'])
            path = info.get('file_path')
            if not path or not re.fullmatch(r'[\w./-]+', path) or '..' in path:
                raise HTTPException(404)
            request = self.client.build_request('GET', f'/file/bot{self.token}/{path}',
                headers={'Range': byte_range} if byte_range else {})
            upstream = await self.client.send(request, stream=True)
            if upstream.status_code not in (200, 206):
                raise HTTPException(416 if upstream.status_code == 416 else 502)
        except BaseException as exc:
            self.slots.release()
            if upstream:
                await upstream.aclose()
            if isinstance(exc, httpx.HTTPError):
                raise HTTPException(502) from None
            raise

        async def chunks():
            try:
                async for chunk in upstream.aiter_raw(65536):
                    yield chunk
            except httpx.HTTPError:
                raise RuntimeError('Media transfer interrupted') from None

        class MediaResponse(StreamingResponse):
            async def __call__(response, scope, receive, send):
                try:
                    await super().__call__(scope, receive, send)
                finally:
                    self.slots.release()
                    await upstream.aclose()

        headers = {k: upstream.headers[k] for k in ('content-range', 'content-length') if k in upstream.headers}
        headers.update({'Accept-Ranges': 'bytes', 'Cache-Control': 'private, no-store'})
        mime = {'video': 'video/mp4', 'audio': 'audio/mp4', 'photo': 'image/jpeg'}[item['kind']]
        return MediaResponse(chunks(), status_code=upstream.status_code,
                             headers=headers, media_type=mime)


def configure(app, *, telegram=None, database=None):
    tg = telegram or Telegram(Path('/run/secrets/bot_token').read_text().strip())
    groups = {int(c) for c in os.environ['VIDIK_CHAT_IDS'].split(',') if c.strip()}
    if not groups or max(groups) >= 0 or not tg.token:
        raise RuntimeError('Missing Vidik group or token')
    db = database or sqlite3.connect('file:/data/bot.sqlite3?mode=rw', uri=True, timeout=1)
    db.execute('''CREATE TABLE IF NOT EXISTS playback(
        user INTEGER NOT NULL, publication INTEGER NOT NULL, touched INTEGER NOT NULL,
        watched INTEGER, seconds REAL NOT NULL, PRIMARY KEY(user,publication))''')
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA cache_size=-1024')
    for table in ('vidik_groups', 'publications', 'attachments', 'participants', 'votes', 'bookmarks', 'keyboard_updates'):
        db.execute(f'SELECT 1 FROM {table} LIMIT 0')
    def enabled(chat):
        return chat in groups and db.execute('SELECT 1 FROM vidik_groups WHERE chat=?', (chat,)).fetchone()
    sessions = OrderedDict()
    cookie = '__Host-vidik'

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            await tg.client.aclose()
            db.close()

    app.router.lifespan_context = lifespan

    @app.post('/api/session')
    async def login(request: Request, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        user = verify(request.headers.get('x-telegram-init-data', ''), tg.token)
        key = secrets.token_urlsafe(32)
        sessions[key] = (time.monotonic() + 3600, user)
        if len(sessions) > 1024:
            sessions.popitem(last=False)
        response.set_cookie(cookie, key, secure=True, httponly=True, samesite='strict', max_age=3600)
        return {'id': user['id'], 'name': user['first_name']}

    async def identity(request: Request, response: Response):
        response.headers['Cache-Control'] = 'private, no-store'
        key = request.cookies.get(cookie)
        if not key:
            raise startup_error(401, 'missing_cookie')
        session = sessions.get(key)
        if not session or session[0] < time.monotonic():
            raise startup_error(401, 'expired_session')
        if request.method != 'GET' and request.headers.get('x-vidik') != '1':
            raise HTTPException(403)
        return session[1]

    async def scope(chat: int = 0, user=Depends(identity)):
        chats = []
        unavailable = False
        for group in groups:
            if (chat and chat != group) or not enabled(group):
                continue
            try:
                if await tg.member(group, user['id']):
                    chats.append(group)
            except HTTPException:
                unavailable = True
        if not chats:
            if unavailable:
                raise startup_error(503, 'membership_unavailable')
            raise startup_error(403, 'no_access')
        return chats

    async def publication(pid: int, user=Depends(identity)):
        row = db.execute('SELECT * FROM publications WHERE id=?', (pid,)).fetchone()
        if not row or not enabled(row['chat']) or not await tg.member(row['chat'], user['id']):
            raise HTTPException(404)
        return row

    @app.get('/api/feed')
    async def feed(sort: str = 'new', offset: int = 0, days: int = 0,
                   cursor: str = '', chats=Depends(scope), user=Depends(identity)):
        if sort not in ('personal', 'history', 'new', 'best', 'saved', 'random') or offset < 0 or days not in (0, 7, 30):
            raise HTTPException(400)
        if cursor and (sort != 'personal' or not re.fullmatch(r'\d{1,18}:[0-3]:-?\d{1,18}:-?\d{1,18}', cursor)):
            raise HTTPException(400)
        return page(db, chats, user['id'], sort, offset, days, cursor)

    @app.get('/api/stats')
    async def stats(days: int = 0, chats=Depends(scope), user=Depends(identity)):
        if days not in (0, 7, 30):
            raise HTTPException(400)
        return summary(db, chats, user['id'], days)

    @app.post('/api/posts/{pid}/progress')
    async def progress(watched: bool, seconds: float, post=Depends(publication), user=Depends(identity)):
        if not 0 <= seconds <= 86400:
            raise HTTPException(400)
        now = time.time_ns() // 1000
        with db:
            previous = db.execute('SELECT watched FROM playback WHERE user=? AND publication=?',
                                  (user['id'], post['id'])).fetchone()
            db.execute('''INSERT INTO playback VALUES (?,?,?,?,?)
                ON CONFLICT(user,publication) DO UPDATE SET touched=excluded.touched,
                watched=coalesce(excluded.watched,playback.watched), seconds=excluded.seconds''',
                (user['id'], post['id'], now, now if watched else None, seconds))
        return {'first': watched and not (previous and previous[0] is not None)}

    @app.get('/api/posts/{pid}/voters')
    async def people(post=Depends(publication), user=Depends(identity)):
        return voters(db, post, user['id'])

    @app.post('/api/posts/{pid}/vote')
    async def vote(reaction: int, post=Depends(publication), user=Depends(identity)):
        if reaction not in range(-1, 4):
            raise HTTPException(400)
        chat, mid, uid = post['chat'], post['message'], user['id']
        with db:
            db.execute('DELETE FROM votes WHERE chat=? AND message=? AND user=?', (chat, mid, uid))
            if reaction >= 0:
                db.execute('INSERT INTO votes VALUES (?,?,?,?)', (chat, mid, uid, reaction))
                name = (user['first_name'] + ' ' + user.get('last_name', '')).strip()
                db.execute('INSERT OR REPLACE INTO participants VALUES (?,?,?,?)',
                           (chat, uid, name, user.get('username')))
            db.execute('INSERT OR REPLACE INTO keyboard_updates VALUES (?,?,?)', (chat, mid, time.time_ns()))
        return voters(db, post, uid)

    @app.post('/api/posts/{pid}/bookmark')
    async def bookmark(saved: bool, post=Depends(publication), user=Depends(identity)):
        with db:
            db.execute('INSERT OR IGNORE INTO bookmarks VALUES (?,?)' if saved else
                       'DELETE FROM bookmarks WHERE user=? AND publication=?', (user['id'], post['id']))
        return saved

    @app.get('/api/posts/{pid}/media/{position}')
    async def media(position: int, request: Request, post=Depends(publication)):
        item = db.execute('SELECT * FROM attachments WHERE publication=? AND position=?',
                          (post['id'], position)).fetchone()
        if not item:
            raise HTTPException(404)
        return await tg.stream(item, request.headers.get('range'))

    @app.get('/api/posts/{pid}/avatar/{uid}')
    async def avatar(uid: int, post=Depends(publication)):
        if uid != post['author_id'] and not db.execute(
                'SELECT 1 FROM votes WHERE chat=? AND message=? AND user=?',
                (post['chat'], post['message'], uid)).fetchone():
            raise HTTPException(404)
        photos = await tg.call('getUserProfilePhotos', user_id=uid, limit=1)
        if not photos['photos']:
            raise HTTPException(404)
        return await tg.stream(dict(photos['photos'][0][0], kind='photo'), None)
