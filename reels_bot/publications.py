"""One card per group and media item, with a record of every Telegram delivery."""
import hashlib
import json
import logging
import sqlite3
import time
from urllib.parse import urlsplit

from reels_bot.core import normalize_url

LOG = logging.getLogger(__name__)


def attachment(message, kind):
    value = message.get(kind) if isinstance(message, dict) else getattr(message, kind, None)
    if kind == 'photo' and value:
        value = value[-1]
    fields = ('file_id', 'file_unique_id', 'file_size', 'width', 'height', 'duration')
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


def link_key(url):
    link = normalize_url(url)
    if not link:
        return None  # An unknown/empty URL in imported history is not an identity.
    if link.startswith('https://www.instagram.com/'):
        return 'instagram:' + link.split('/')[-2]
    if link.startswith('https://www.tiktok.com/') and not link.startswith('https://www.tiktok.com/t/'):
        return 'tiktok:' + link.split('/')[-2]
    return link


def fingerprint(files, field):
    # Match the entire ordered album, never a shared cover or soundtrack.
    if not files or not all(f.get(field) for f in files):
        return None
    data = [(f['kind'], f[field]) for f in files]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def legacy_file(kind, fid):
    item = dict(kind=kind, file_id=fid)
    if kind in ('video', 'audio'):
        # A document's identity survives a refreshed Telegram file reference.
        # Do not guess photo identities from thumbnails or unfamiliar formats.
        try:
            from pyrogram.file_id import FileId, FileUniqueId, FileUniqueType
            media_id = FileId.decode(fid).media_id
            if media_id:
                item['file_unique_id'] = FileUniqueId(
                    file_unique_type=FileUniqueType.DOCUMENT, media_id=media_id).encode()
        except Exception:
            pass  # The URL and exact file_id are still usable.
    return item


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
            CREATE TABLE IF NOT EXISTS album_origins(
                publication INTEGER, position INTEGER, chat INTEGER, message INTEGER,
                checked INTEGER NOT NULL DEFAULT 0, missing INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(publication,position), UNIQUE(chat,message));
            CREATE INDEX IF NOT EXISTS album_check ON album_origins(chat,checked) WHERE missing<2;
            CREATE TABLE IF NOT EXISTS bookmarks(
                user INTEGER, publication INTEGER, PRIMARY KEY(user,publication));
            CREATE TABLE IF NOT EXISTS playback(
                user INTEGER NOT NULL, publication INTEGER NOT NULL, touched INTEGER NOT NULL,
                watched INTEGER, seconds REAL NOT NULL, PRIMARY KEY(user,publication));
            CREATE INDEX IF NOT EXISTS playback_card ON playback(publication);
            CREATE INDEX IF NOT EXISTS bookmark_card ON bookmarks(publication);
            -- One content digest per group and exact Telegram attachment, not per repost.
            CREATE TABLE IF NOT EXISTS video_hashes(
                chat INTEGER NOT NULL, exact TEXT NOT NULL, sha256 BLOB NOT NULL,
                PRIMARY KEY(chat,exact));
            CREATE INDEX IF NOT EXISTS video_content ON video_hashes(chat,sha256);
            CREATE VIEW IF NOT EXISTS visible_files AS
                SELECT a.*,o.message origin FROM attachments a
                LEFT JOIN album_origins o USING(publication,position) WHERE coalesce(o.missing,0)<2;
        ''')
        with db:
            db.execute('DELETE FROM vidik_groups')
            db.executemany('INSERT INTO vidik_groups VALUES (?)', [(chat,) for chat in self.chats])
            # Atomic replacement also upgrades databases with the old view.
            db.execute('DROP VIEW IF EXISTS cards')
            db.execute('''CREATE VIEW cards AS
                SELECT p.id,p.chat,p.message,p.published,d.id delivery,
                       coalesce((SELECT message FROM album_origins WHERE publication=d.id AND position=0),
                                d.message) live_message,
                       first.author,first.author_id,first.chat_title,d.platform,d.url,d.source
                FROM publications p JOIN publications first ON first.id=(
                    SELECT x.publication FROM deliveries x JOIN publications original ON original.id=x.publication
                    WHERE x.card=p.id AND x.missing<2 ORDER BY original.published,x.publication LIMIT 1)
                JOIN publications d ON d.id=CASE WHEN EXISTS (
                    SELECT 1 FROM deliveries alt WHERE alt.card=p.id AND alt.missing<2 AND alt.publication<>first.id)
                THEN (
                    SELECT x.publication FROM deliveries x JOIN publications original ON original.id=x.publication
                    WHERE x.card=p.id AND x.missing<2
                    ORDER BY (SELECT count(*) FROM visible_files a WHERE a.publication=x.publication
                              AND a.kind!='audio') DESC,
                        EXISTS(SELECT 1 FROM visible_files a WHERE a.publication=x.publication AND a.kind='audio') DESC,
                        EXISTS(SELECT 1 FROM visible_files a WHERE a.publication=x.publication AND a.kind='video') DESC,
                        original.published,x.publication LIMIT 1) ELSE first.id END
                AND d.chat=p.chat AND first.chat=p.chat''')
            # Also picks up messages written by an older bot during a rollback.
            for pid, chat, mid, url in db.execute('''SELECT id,chat,message,url FROM publications p
                    JOIN vidik_groups USING(chat) WHERE NOT EXISTS (
                        SELECT 1 FROM deliveries WHERE publication=p.id)
                    ORDER BY published,id'''):
                files = [legacy_file(k, fid) for k, fid in db.execute(
                    'SELECT kind,file_id FROM attachments WHERE publication=? ORDER BY position', (pid,))]
                self.index(pid, chat, mid, url, files)
            # Pre-journal manual videos have a known result ID, but not necessarily
            # a recoverable file ID. Share their votes without guessing the media.
            for chat, mid, result, root in db.execute('''SELECT m.chat,m.message,m.result,r.message
                    FROM music_actions m JOIN deliveries d USING(chat,message)
                    JOIN deliveries r ON r.publication=d.card JOIN vidik_groups g ON g.chat=m.chat
                    WHERE m.result IS NOT NULL AND NOT EXISTS (
                        SELECT 1 FROM deliveries v WHERE v.chat=m.chat AND v.message=m.result)
                    AND EXISTS (SELECT 1 FROM votes WHERE chat=m.chat AND message=m.result)''').fetchall():
                db.execute('UPDATE OR REPLACE votes SET message=? WHERE chat=? AND message=?', (root, chat, result))
                db.execute('''INSERT OR REPLACE INTO keyboard_updates
                    SELECT chat,message,? FROM deliveries WHERE card=(
                    SELECT card FROM deliveries WHERE chat=? AND message=?) AND missing<2''',
                           (time.time_ns(), chat, mid))
                db.execute('INSERT OR REPLACE INTO keyboard_updates VALUES (?,?,?)', (chat, result, time.time_ns()))

    def index(self, pid, chat, mid, url, files, video_digest=None):
        """Called inside the same write transaction as the publication."""
        link = link_key(url)
        signature = fingerprint(files, 'file_unique_id')
        exact = fingerprint(files, 'file_id')  # Historical rows have no file_unique_id.
        db = self.db
        roots = db.execute('''SELECT p.id,p.message FROM publications p WHERE p.id IN (
            SELECT card FROM deliveries WHERE chat=? AND link=?
            UNION SELECT card FROM deliveries WHERE chat=? AND signature=?
            UNION SELECT card FROM deliveries WHERE chat=? AND exact=?)
            ORDER BY p.published,p.id''', (chat, link, chat, signature, chat, exact)).fetchall()
        card = roots[0][0] if roots else pid
        db.execute('''INSERT INTO deliveries(publication,chat,message,card,link,signature,exact)
            VALUES (?,?,?,?,?,?,?)''', (pid, chat, mid, card, link, signature, exact))
        if roots:
            self.merge(chat, [*roots, (pid, mid)], new=pid)
        if video_digest and len(files) == 1 and files[0]['kind'] == 'video':
            self.remember_video(chat, exact, video_digest)

    def remember_video(self, chat, exact, digest):
        db = self.db
        added = db.execute('INSERT OR IGNORE INTO video_hashes VALUES (?,?,?)', (chat, exact, digest))
        if not added.rowcount:
            return
        roots = db.execute('''SELECT id,message FROM publications WHERE id IN (
            SELECT d.card FROM video_hashes h JOIN deliveries d USING(chat,exact)
            WHERE h.chat=? AND h.sha256=?) ORDER BY published,id''', (chat, digest)).fetchall()
        if len(roots) > 1:
            self.merge(chat, roots)

    def unhashed_videos(self):
        """Close each read transaction before the caller starts file I/O."""
        after = float('-inf')  # Imported publications may have negative IDs.
        while True:
            rows = self.db.execute('''SELECT d.publication,d.chat,d.exact,a.file_id,a.file_size
                FROM deliveries d JOIN vidik_groups USING(chat)
                JOIN attachments a USING(publication)
                LEFT JOIN video_hashes h ON h.chat=d.chat AND h.exact=d.exact
                WHERE d.publication>? AND d.exact IS NOT NULL AND h.sha256 IS NULL
                AND a.position=0 AND a.kind='video' AND a.file_size>0
                AND NOT EXISTS (SELECT 1 FROM attachments x WHERE x.publication=d.publication AND x.position>0)
                ORDER BY d.publication LIMIT 100''', (after,)).fetchall()
            if not rows:
                return
            after = rows[-1][0]
            yield rows

    def merge(self, chat, roots, new=None):
        """Keep the original card and move all later cards' state in the same transaction."""
        db = self.db
        card, target = roots[0]
        changed = False
        for other, message in roots[1:]:
            db.execute('UPDATE deliveries SET card=? WHERE card=?', (card, other))
            # Legacy votes have no timestamps: the later publication wins conflicts.
            moved = db.execute('UPDATE OR REPLACE votes SET message=? WHERE chat=? AND message=?',
                               (target, chat, message))
            changed |= moved.rowcount > 0
            db.execute('UPDATE OR REPLACE bookmarks SET publication=? WHERE publication=?', (card, other))
            db.execute('''INSERT INTO playback SELECT user,?,touched,watched,seconds FROM playback
                WHERE publication=? ON CONFLICT(user,publication) DO UPDATE SET
                touched=max(playback.touched,excluded.touched),
                watched=coalesce(max(playback.watched,excluded.watched),playback.watched,excluded.watched)''',
                (card, other))
            db.execute('DELETE FROM playback WHERE publication=?', (other,))
        if db.execute('SELECT 1 FROM votes WHERE chat=? AND message=?', (chat, target)).fetchone():
            # A normal repost only needs its own fresh keyboard.
            db.execute('''INSERT OR REPLACE INTO keyboard_updates
                SELECT chat,message,? FROM keyboard_targets WHERE card=? AND missing<2 AND
                (? OR message=(SELECT message FROM deliveries WHERE publication=?))''',
                (time.time_ns(), card, changed or new is None or len(roots)>2, new))

    def due(self, chat):
        # Rotate even failed batches so one inaccessible message cannot stall a chat.
        now = int(time.time())
        with self.db:
            ids = [mid for mid, _, _ in self.db.execute('''SELECT message,checked,publication FROM deliveries d
                WHERE chat=? AND checked<=? AND missing<2 AND message>0 AND NOT EXISTS
                (SELECT 1 FROM album_origins o WHERE o.publication=d.publication)
                UNION ALL SELECT o.message,o.checked,o.publication FROM album_origins o
                JOIN deliveries d USING(publication) WHERE o.chat=? AND o.checked<=? AND o.missing<2 AND d.missing<2
                ORDER BY checked,publication LIMIT 50''', (chat, now-300, chat, now-300))]
            self.db.executemany('UPDATE deliveries SET checked=? WHERE chat=? AND message=?',
                                [(now, chat, mid) for mid in ids])
            self.db.executemany('UPDATE album_origins SET checked=? WHERE chat=? AND message=?',
                                [(now, chat, mid) for mid in ids])
        return ids

    def record_checks(self, chat, results):
        with self.db:
            for table in ('deliveries', 'album_origins'):
                self.db.executemany(f'''UPDATE {table} SET missing=CASE WHEN ? THEN missing+1 ELSE 0 END
                    WHERE chat=? AND message=? AND missing<2''',
                    [(deleted, chat, mid) for mid, deleted in results.items()])
            # An incomplete fallback carousel must not be presented as complete.
            # Losing only its optional audio leaves the slides available.
            if any(results.values()):
                self.db.execute('''UPDATE deliveries SET missing=2 WHERE publication IN (
                    SELECT o.publication FROM album_origins o JOIN attachments a USING(publication,position)
                    WHERE o.chat=? AND o.missing>=2 AND a.kind!='audio')''', (chat,))

    def participant(self, chat, user):
        if chat not in self.chats or not getattr(user, 'full_name', None):
            return
        try:
            with self.db:
                self.db.execute('INSERT OR REPLACE INTO participants VALUES (?,?,?,?)',
                                (chat, user.id, user.full_name, getattr(user, 'username', None)))
        except sqlite3.Error:
            LOG.warning('Could not index participant')

    def save(self, message, mid, url, author, files, *, video_digest=None, manual=False, published=None):
        chat = message.chat_id
        if chat not in self.chats:
            return
        if not files or not all(item.get('file_id') for item in files):
            LOG.warning('Missing Telegram attachment IDs; publication skipped')
            return
        user = None if manual or message.sender_chat else message.from_user
        uid = getattr(user, 'id', None)
        if manual:
            original = self.db.execute('SELECT author_id FROM publications WHERE chat=? AND message=?',
                                       (chat, message.message_id)).fetchone()
            uid = original[0] if original else None
        host = urlsplit(url).hostname or ''
        platform = 'youtube' if 'youtube' in host else 'tiktok' if 'tiktok' in host else 'instagram'
        try:
            with self.db:
                row = self.db.execute('''INSERT OR IGNORE INTO publications
                    (chat,chat_title,topic,message,source,published,author_id,author,platform,url)
                    VALUES (?,?,?,?,?,?,?,?,?,?)''', (
                        chat, getattr(getattr(message, 'chat', None), 'title', None),
                        message.message_thread_id if getattr(message, 'is_topic_message', False) else None,
                        mid, message.message_id, published or int(time.time()), uid, author, platform, url))
                if not row.rowcount:
                    return True
                self.db.executemany('INSERT INTO attachments VALUES (?,?,?,?,?,?,?,?)',
                    [(row.lastrowid, i, item['kind'], item['file_id'], item.get('file_size'),
                      item.get('width'), item.get('height'), item.get('duration')) for i, item in enumerate(files)])
                self.db.executemany('INSERT INTO album_origins(publication,position,chat,message) VALUES (?,?,?,?)',
                    [(row.lastrowid, i, chat, item['origin']) for i, item in enumerate(files) if item.get('origin')])
                self.index(row.lastrowid, chat, mid, url, files, video_digest)
            if getattr(user, 'id', None):
                self.participant(chat, user)
            return True
        except sqlite3.Error:
            LOG.warning('Could not index publication')
