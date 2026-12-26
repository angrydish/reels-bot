"""Разбор ссылок и постоянное состояние бота."""
import json
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

HOSTS = {'instagram.com', 'www.instagram.com', 'm.instagram.com',
         'kkinstagram.com', 'www.kkinstagram.com'}
YOUTUBE_HOSTS = {'youtube.com', 'www.youtube.com', 'm.youtube.com'}
TIKTOK_HOSTS = {'tiktok.com', 'www.tiktok.com', 'm.tiktok.com'}
TIKTOK_SHORT_HOSTS = {'vt.tiktok.com', 'vm.tiktok.com'}
TIKTOK_VIDEO_PATTERN = re.compile(r'/@([A-Za-z0-9_.-]{1,32})/video/([0-9]{15,22})/?$')
TIKTOK_PHOTO_PATTERN = re.compile(r'/@([A-Za-z0-9_.-]{1,32})/photo/([0-9]{15,22})/?$')
TIKTOK_SHARE_PATTERN = re.compile(r'/(?:share/video|embed)/([0-9]{15,22})/?$')
TIKTOK_CODE_PATTERN = re.compile(r'/([A-Za-z0-9_-]{4,64})/?$')
TIKTOK_T_PATTERN = re.compile(r'/t/([A-Za-z0-9_-]{4,64})/?$')
SHORTS_PATTERN = re.compile(r'/shorts/([A-Za-z0-9_-]{11})/?$')
URL_PATTERN = re.compile(r'https?://[^\s<>]+', re.IGNORECASE)
PATH_PATTERN = re.compile(r'/(?P<kind>reel|reels|p)/(?P<code>[A-Za-z0-9_-]{1,64})/?$')
REACTIONS = ('🔥', '😂', '❤️', '💩')
CACHE_LIMIT = 256
CACHE_VERSION = 2  # Earlier Instagram caches may contain only the first carousel item.


def media_cache_version(url, kind):
    # Refresh potentially cropped photos/derived videos without flushing normal
    # video caches or modifying historical sent/music-action records.
    if kind in ('photo', 'album') and url.startswith('https://www.instagram.com/'):
        return 4  # Older extractions may have cached an incomplete carousel or video cover.
    return 3 if kind in ('photo', 'album') or url.endswith('#music-video') else CACHE_VERSION


def normalize_url(raw):
    try:
        parts = urlsplit(raw.rstrip('.,!?;:)]}'))
        if (parts.scheme not in ('http', 'https')
                or parts.hostname not in HOSTS | YOUTUBE_HOSTS | TIKTOK_HOSTS | TIKTOK_SHORT_HOSTS):
            return None
        if parts.username or parts.password or parts.port is not None:
            return None
        if parts.hostname in YOUTUBE_HOSTS:
            match = SHORTS_PATTERN.fullmatch(parts.path)
            return f'https://www.youtube.com/shorts/{match[1]}/' if match else None
        if parts.hostname in TIKTOK_SHORT_HOSTS:
            match = TIKTOK_CODE_PATTERN.fullmatch(parts.path)
            return f'https://{parts.hostname}/{match[1]}/' if match else None
        if parts.hostname in TIKTOK_HOSTS:
            match = TIKTOK_VIDEO_PATTERN.fullmatch(parts.path)
            if match:
                return f'https://www.tiktok.com/@{match[1]}/video/{match[2]}/'
            match = TIKTOK_PHOTO_PATTERN.fullmatch(parts.path)
            if match:
                return f'https://www.tiktok.com/@{match[1]}/photo/{match[2]}/'
            match = TIKTOK_SHARE_PATTERN.fullmatch(parts.path)
            if match:
                return f'https://www.tiktok.com/share/video/{match[1]}/'
            match = TIKTOK_T_PATTERN.fullmatch(parts.path)
            return f'https://www.tiktok.com/t/{match[1]}/' if match else None
        match = PATH_PATTERN.fullmatch(parts.path)
        if not match:
            return None
        kind = 'p' if match['kind'] == 'p' else 'reel'
        return f"https://www.instagram.com/{kind}/{match['code']}/"
    except ValueError:
        return None


def extract_urls(text, hidden_urls=()):
    result = []
    for raw in [*URL_PATTERN.findall(text), *hidden_urls]:
        url = normalize_url(raw)
        if url and url not in result:
            result.append(url)
    return result


def only_links(text, entities=None):
    """Никогда не удалять авторский текст, вложения и чужие ссылки."""
    matches = list(URL_PATTERN.finditer(text))
    if not matches or URL_PATTERN.sub('', text).strip():
        return False
    for match in matches:
        raw = match[0]
        # A query may hide a second URL or a trailing comment from normalize_url.
        if (not normalize_url(raw) or not re.fullmatch(r'[\w@./:?&=%+~-]+', raw, re.ASCII)
                or ':' in raw.split('://', 1)[1] or '//' in unquote(urlsplit(raw).query)):
            return False
    if entities is not None:
        # Above we only allow ASCII links. Telegram counts UTF-16 code units.
        spans = {(len(text[:m.start()].encode('utf-16-le')) // 2, len(m[0])) for m in matches}
        return (all(e.type == 'url' for e in entities)
                and {(e.offset, e.length) for e in entities} == spans)
    return True


class Store:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA cache_size=-1024')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS settings(chat INTEGER PRIMARY KEY, auto_delete INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS videos(chat INTEGER, message INTEGER, PRIMARY KEY(chat,message));
            CREATE TABLE IF NOT EXISTS votes(chat INTEGER, message INTEGER, user INTEGER, reaction INTEGER,
                PRIMARY KEY(chat,message,user));
            CREATE TABLE IF NOT EXISTS keyboard_updates(
                chat INTEGER, message INTEGER, revision INTEGER, PRIMARY KEY(chat,message));
            CREATE TABLE IF NOT EXISTS keyboard_retry(
                chat INTEGER, message INTEGER, retry_at REAL, PRIMARY KEY(chat,message));
            CREATE TABLE IF NOT EXISTS deliveries(
                publication INTEGER PRIMARY KEY, chat INTEGER NOT NULL, message INTEGER NOT NULL,
                card INTEGER NOT NULL, link TEXT, signature TEXT, exact TEXT,
                checked INTEGER NOT NULL DEFAULT 0, missing INTEGER NOT NULL DEFAULT 0,
                UNIQUE(chat,message));
            CREATE INDEX IF NOT EXISTS delivery_card ON deliveries(card,publication);
            CREATE INDEX IF NOT EXISTS delivery_link ON deliveries(chat,link);
            CREATE INDEX IF NOT EXISTS delivery_signature ON deliveries(chat,signature);
            CREATE INDEX IF NOT EXISTS delivery_exact ON deliveries(chat,exact);
            CREATE INDEX IF NOT EXISTS delivery_check ON deliveries(chat,checked) WHERE missing<2;
            CREATE TABLE IF NOT EXISTS sent(chat INTEGER, source INTEGER, url TEXT,
                kind TEXT NOT NULL DEFAULT 'video', PRIMARY KEY(chat,source,url));
            CREATE TABLE IF NOT EXISTS tg_jobs(chat INTEGER, source INTEGER, payload TEXT NOT NULL,
                PRIMARY KEY(chat,source));
            CREATE TABLE IF NOT EXISTS tg_receipts(chat INTEGER, message INTEGER, payload TEXT NOT NULL,
                PRIMARY KEY(chat,message));
            CREATE TABLE IF NOT EXISTS media_cache(chat INTEGER, url TEXT, file_id TEXT NOT NULL,
                kind TEXT NOT NULL, used_at INTEGER NOT NULL, music INTEGER,
                version INTEGER NOT NULL DEFAULT 2,
                PRIMARY KEY(chat,url));
            CREATE TABLE IF NOT EXISTS music_actions(chat INTEGER, message INTEGER, url TEXT NOT NULL,
                author TEXT NOT NULL, result INTEGER, PRIMARY KEY(chat,message));
            CREATE INDEX IF NOT EXISTS music_result ON music_actions(chat,result);
            CREATE VIEW IF NOT EXISTS keyboard_targets AS
                SELECT chat,message,card,missing FROM deliveries
                UNION ALL SELECT m.chat,m.result,d.card,0 FROM music_actions m JOIN deliveries d USING(chat,message)
                WHERE m.result IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM deliveries v WHERE v.chat=m.chat AND v.message=m.result);
            CREATE TABLE IF NOT EXISTS album_parts(chat INTEGER, source INTEGER, url TEXT,
                part INTEGER, message INTEGER NOT NULL, files TEXT NOT NULL,
                PRIMARY KEY(chat,source,url,part));
        ''')
        # Migrate existing databases without touching votes, settings or sent URLs.
        if 'kind' not in {row[1] for row in self.db.execute('PRAGMA table_info(sent)')}:
            with self.db:
                self.db.execute("ALTER TABLE sent ADD COLUMN kind TEXT NOT NULL DEFAULT 'video'")
        if 'music' not in {row[1] for row in self.db.execute('PRAGMA table_info(media_cache)')}:
            with self.db:
                self.db.execute('ALTER TABLE media_cache ADD COLUMN music INTEGER')
        if 'version' not in {row[1] for row in self.db.execute('PRAGMA table_info(media_cache)')}:
            with self.db:
                self.db.execute('ALTER TABLE media_cache ADD COLUMN version INTEGER NOT NULL DEFAULT 0')

    def auto_delete(self, chat):
        row = self.db.execute('SELECT auto_delete FROM settings WHERE chat=?', (chat,)).fetchone()
        return bool(row and row[0])

    def set_auto_delete(self, chat, enabled):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (chat, int(enabled)))

    def register(self, chat, message):
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO videos VALUES (?,?)', (chat, message))

    def vote_target(self, chat, message):
        row = self.db.execute('''SELECT root.message,d.card FROM keyboard_targets d
            JOIN deliveries root ON root.publication=d.card AND root.chat=d.chat
            WHERE d.chat=? AND d.message=?''', (chat, message)).fetchone()
        return row or (message, None)

    def toggle_vote(self, chat, message, user, reaction):
        if reaction not in range(len(REACTIONS)):
            return None
        if not self.db.execute('SELECT 1 FROM videos WHERE chat=? AND message=?', (chat, message)).fetchone():
            return None
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            clicked = message
            message, card = self.vote_target(chat, clicked)
            row = self.db.execute('SELECT reaction FROM votes WHERE chat=? AND message=? AND user=?',
                                  (chat, message, user)).fetchone()
            if row and row[0] == reaction:
                self.db.execute('DELETE FROM votes WHERE chat=? AND message=? AND user=?', (chat, message, user))
            else:
                self.db.execute('INSERT OR REPLACE INTO votes VALUES (?,?,?,?)', (chat, message, user, reaction))
            if card is not None:
                # Direct callback edits acknowledge their own revision on success.
                self.db.execute('''INSERT OR REPLACE INTO keyboard_updates
                    SELECT chat,message,? FROM keyboard_targets
                    WHERE chat=? AND card=? AND missing<2 ORDER BY message=?''',
                    (time.time_ns(), chat, card, clicked))
            else:
                self.db.execute('INSERT OR REPLACE INTO keyboard_updates VALUES (?,?,?)',
                                (chat, clicked, time.time_ns()))
        return self.counts(chat, message)

    def counts(self, chat, message):
        message, _ = self.vote_target(chat, message)
        counts = [0] * len(REACTIONS)
        for reaction, count in self.db.execute('SELECT reaction,COUNT(*) FROM votes WHERE chat=? AND message=? GROUP BY reaction', (chat, message)):
            counts[reaction] = count
        return counts

    def was_sent(self, chat, source, url):
        return bool(self.db.execute('SELECT 1 FROM sent WHERE chat=? AND source=? AND url=?', (chat, source, url)).fetchone())

    def sent_kind(self, chat, source, url):
        row = self.db.execute('SELECT kind FROM sent WHERE chat=? AND source=? AND url=?',
                              (chat, source, url)).fetchone()
        return row[0] if row else None

    def mark_sent(self, chat, source, url, kind='video'):
        with self.db:
            self.db.execute('''INSERT INTO sent(chat,source,url,kind) VALUES (?,?,?,?)
                            ON CONFLICT(chat,source,url) DO UPDATE SET kind=excluded.kind
                            WHERE sent.kind='unconfirmed' ''',
                            (chat, source, url, kind))

    def clear_unconfirmed(self, chat, source, url):
        with self.db:
            self.db.execute("DELETE FROM sent WHERE chat=? AND source=? AND url=? AND kind='unconfirmed'",
                            (chat, source, url))

    def cached_media(self, chat, url):
        # Do not reuse authenticated/private content across different chats.
        row = self.db.execute('SELECT file_id,kind,version FROM media_cache WHERE chat=? AND url=?',
                               (chat, url)).fetchone()
        if row and row[2] != media_cache_version(url, row[1]):
            return None
        if row:
            with self.db:
                self.db.execute('UPDATE media_cache SET used_at=? WHERE chat=? AND url=?',
                                (time.time_ns(), chat, url))
        return row[:2] if row else None

    def cache_media(self, chat, url, file_id, kind, music=False):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO media_cache(chat,url,file_id,kind,used_at,music,version) '
                            'VALUES (?,?,?,?,?,?,?)',
                            (chat, url, file_id, kind, time.time_ns(), int(music), media_cache_version(url, kind)))
            self.db.execute('''DELETE FROM media_cache WHERE rowid IN (
                SELECT rowid FROM media_cache ORDER BY used_at DESC,rowid DESC LIMIT -1 OFFSET ?
            )''', (CACHE_LIMIT,))

    def forget_cached_media(self, chat, url):
        with self.db:
            self.db.execute('DELETE FROM media_cache WHERE chat=? AND url=?', (chat, url))

    def cached_music(self, chat, url):
        row = self.db.execute('SELECT music FROM media_cache WHERE chat=? AND url=?', (chat, url)).fetchone()
        # NULL marks an old cached photo whose music metadata has not been checked yet.
        return bool(row[0]) if row and row[0] is not None else None

    def register_music(self, chat, message, url, author):
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO music_actions VALUES (?,?,?,?,NULL)',
                            (chat, message, url, author))

    def music_action(self, chat, message):
        return self.db.execute('SELECT url,author,result FROM music_actions WHERE chat=? AND message=?',
                               (chat, message)).fetchone()

    def finish_music(self, chat, message, result):
        with self.db:
            self.db.execute('UPDATE music_actions SET result=? WHERE chat=? AND message=?',
                            (result, chat, message))
            self.db.execute('INSERT OR IGNORE INTO videos VALUES (?,?)', (chat, result))

    def album_part(self, chat, source, url, part):
        row = self.db.execute('SELECT message,files FROM album_parts WHERE chat=? AND source=? AND url=? AND part=?',
                              (chat, source, url, part)).fetchone()
        return (row[0], json.loads(row[1])) if row else None

    def mark_album_part(self, chat, source, url, part, message, files=()):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO album_parts VALUES (?,?,?,?,?,?)',
                            (chat, source, url, part, message, json.dumps(files)))
            self.db.execute("DELETE FROM sent WHERE chat=? AND source=? AND url=? AND kind='unconfirmed'",
                            (chat, source, url))

    def close(self):
        self.db.close()
