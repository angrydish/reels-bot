"""Optional, per-group publication index. Media stays in Telegram."""
import logging
import sqlite3
import time
from urllib.parse import urlsplit

LOG = logging.getLogger(__name__)


def attachment(message, kind):
    value = message.get(kind) if isinstance(message, dict) else getattr(message, kind, None)
    if kind == 'photo' and value:
        value = value[-1]
    fields = ('file_id', 'file_size', 'width', 'height', 'duration')
    return {'kind': kind, **{k: value.get(k) if isinstance(value, dict) else getattr(value, k, None)
                             for k in fields}}


def rich_files(result):
    files = []
    for block in result.get('rich_message', {}).get('blocks', []):
        if block['type'] == 'slideshow':
            files.extend(attachment(item, item['type']) for item in block['blocks'])
        elif block['type'] == 'audio':
            files.append(attachment(block, 'audio'))
    return files


class Publications:
    def __init__(self, db, chats):
        self.db = db
        self.chats = frozenset(chats)
        if db is None:
            return
        if not self.chats:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='vidik_groups'").fetchone():
                with db:
                    db.execute('DELETE FROM vidik_groups')
            return
        db.executescript('''
            CREATE TABLE IF NOT EXISTS vidik_groups(chat INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS publications(
                id INTEGER PRIMARY KEY, chat INTEGER NOT NULL, chat_title TEXT, topic INTEGER,
                message INTEGER NOT NULL, source INTEGER NOT NULL, published INTEGER NOT NULL,
                author_id INTEGER, author TEXT NOT NULL, platform TEXT NOT NULL, url TEXT NOT NULL,
                UNIQUE(chat,message));
            CREATE INDEX IF NOT EXISTS publications_chat ON publications(chat,id DESC);
            CREATE TABLE IF NOT EXISTS attachments(
                publication INTEGER NOT NULL, position INTEGER NOT NULL, kind TEXT NOT NULL,
                file_id TEXT NOT NULL, file_size INTEGER, width INTEGER, height INTEGER, duration INTEGER,
                PRIMARY KEY(publication,position));
            CREATE TABLE IF NOT EXISTS participants(
                chat INTEGER NOT NULL, user INTEGER NOT NULL, name TEXT NOT NULL, username TEXT,
                PRIMARY KEY(chat,user));
            CREATE TABLE IF NOT EXISTS keyboard_updates(
                chat INTEGER, message INTEGER, revision INTEGER, PRIMARY KEY(chat,message));
            CREATE TABLE IF NOT EXISTS bookmarks(
                user INTEGER, publication INTEGER, PRIMARY KEY(user,publication));
        ''')
        with db:
            db.execute('DELETE FROM vidik_groups')
            db.executemany('INSERT INTO vidik_groups VALUES (?)', [(chat,) for chat in self.chats])

    def participant(self, chat, user):
        if chat not in self.chats or not getattr(user, 'full_name', None):
            return
        try:
            with self.db:
                self.db.execute('INSERT OR REPLACE INTO participants VALUES (?,?,?,?)',
                                (chat, user.id, user.full_name, getattr(user, 'username', None)))
        except sqlite3.Error:
            LOG.warning('Could not index participant')

    def save(self, message, mid, url, author, files):
        chat = message.chat_id
        if chat not in self.chats:
            return
        if not files or not all(item.get('file_id') for item in files):
            LOG.warning('Missing Telegram attachment IDs; publication skipped')
            return
        user = None if message.sender_chat else message.from_user
        host = urlsplit(url).hostname or ''
        platform = 'youtube' if 'youtube' in host else 'tiktok' if 'tiktok' in host else 'instagram'
        try:
            with self.db:
                row = self.db.execute('''INSERT OR IGNORE INTO publications
                    (chat,chat_title,topic,message,source,published,author_id,author,platform,url)
                    VALUES (?,?,?,?,?,?,?,?,?,?)''', (
                        chat, getattr(getattr(message, 'chat', None), 'title', None),
                        message.message_thread_id if getattr(message, 'is_topic_message', False) else None,
                        mid, message.message_id, int(time.time()), getattr(user, 'id', None), author, platform, url))
                if not row.rowcount:
                    return
                self.db.executemany('INSERT INTO attachments VALUES (?,?,?,?,?,?,?,?)',
                    [(row.lastrowid, i, item['kind'], item['file_id'], item.get('file_size'),
                      item.get('width'), item.get('height'), item.get('duration')) for i, item in enumerate(files)])
            if getattr(user, 'id', None):
                self.participant(chat, user)
        except sqlite3.Error:
            LOG.warning('Could not index publication')
