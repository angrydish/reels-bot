import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from reels_bot.bot import ReelsBot
from reels_bot.core import Store
from reels_bot.mtupload import MTUpload
from reels_bot.publications import Publications
from web.backend.disk import Disk, seed_video


class Cards(unittest.TestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.addCleanup(self.store.close)
        self.db = self.store.db
        self.archive = Publications(self.db, [-101])

    def test_existing_history_is_merged_once(self):
        with self.db:
            self.db.executemany('''INSERT INTO publications
                (id,chat,message,source,published,author,platform,url)
                VALUES (?,-101,?,1,?,'Анна','instagram',?)''', [
                    (-9, 20, 1, 'https://instagram.com/p/Example/?utm_source=abc'),
                    (1, 21, 2, 'https://www.instagram.com/reel/Example/'),
                    (2, 22, 3, 'https://www.instagram.com/p/Another/')])
            self.db.executemany('''INSERT INTO attachments(publication,position,kind,file_id)
                VALUES (?,0,'video',?)''', [(-9, 'one'), (1, 'two'), (2, 'two')])
            self.db.executemany('INSERT INTO votes VALUES (-101,?,?,?)',
                                [(20, 3, 0), (21, 3, 2), (22, 4, 1)])
            self.db.executemany('INSERT INTO bookmarks VALUES (?,?)', [(5, -9), (5, 1), (6, 2)])
            self.db.executemany('INSERT INTO playback VALUES (?,?,?,?,0)',
                                [(5,-9,10,10), (5,1,20,None), (6,1,15,None), (6,2,18,18)])
        Publications(self.db, [-101])
        self.assertEqual(self.db.execute('SELECT id FROM cards').fetchall(), [(-9,)])
        self.assertEqual(self.store.counts(-101, 22), [0,1,1,0])
        self.assertEqual(self.db.execute('SELECT * FROM bookmarks ORDER BY user').fetchall(), [(5,-9), (6,-9)])
        self.assertEqual(self.db.execute('SELECT * FROM playback ORDER BY user').fetchall(),
                         [(5,-9,20,10,0), (6,-9,18,18,0)])
        self.assertEqual(self.db.execute('SELECT count(*) FROM attachments').fetchone()[0], 3)
        self.store.register(-101, 21)
        self.store.toggle_vote(-101, 21, 3, 2)
        with self.db:
            self.db.execute('DELETE FROM bookmarks WHERE user=5')
        Publications(self.db, [-101])
        self.assertEqual(self.store.counts(-101, 20), [0,1,0,0])
        self.assertEqual(self.db.execute('SELECT * FROM bookmarks').fetchall(), [(6,-9)])

    def test_album_identity_requires_all_slides_in_order(self):
        msg = SimpleNamespace(chat_id=-101, sender_chat=True, message_id=1)
        for mid, keys in enumerate(['ab', 'ac', 'ba', 'ab'], 1):
            files = [dict(kind='photo', file_id=f'{mid}-{k}', file_unique_id=k) for k in keys]
            self.archive.save(msg, mid, f'https://instagram.com/p/Album{mid}/', 'Группа', files)
        self.assertEqual(self.db.execute('SELECT card FROM deliveries ORDER BY publication').fetchall(),
                         [(1,), (2,), (3,), (1,)])

    def test_imported_video_matches_refreshed_file_id(self):
        from pyrogram.file_id import FileId, FileType, FileUniqueId, FileUniqueType
        old = FileId(file_type=FileType.VIDEO, dc_id=2, media_id=42, access_hash=5, file_reference=b'old')
        unique = FileUniqueId(file_unique_type=FileUniqueType.DOCUMENT, media_id=42).encode()
        with self.db:
            self.db.execute('''INSERT INTO publications(chat,message,source,published,author,platform,url)
                VALUES (-101,20,19,1,'Анна','instagram','')''')
            self.db.execute('''INSERT INTO attachments(publication,position,kind,file_id)
                VALUES (1,0,'video',?)''', (old.encode(),))
        Publications(self.db, [-101])
        msg = SimpleNamespace(chat_id=-101, sender_chat=True, message_id=21)
        self.archive.save(msg, 22, 'https://instagram.com/p/New/', 'Канал',
                          [dict(kind='video', file_id='new', file_unique_id=unique)])
        self.assertEqual(self.db.execute('SELECT id FROM cards').fetchall(), [(1,)])

    def test_url_and_file_can_join_two_cards(self):
        msg = SimpleNamespace(chat_id=-101, sender_chat=True, message_id=1)
        for mid, url, key in [(1,'a','x'), (2,'b','y'), (3,'a','y')]:
            self.archive.save(msg, mid, f'https://instagram.com/p/{url}/', 'Канал',
                              [dict(kind='video', file_id=str(mid), file_unique_id=key)])
            self.store.register(-101, mid)
            self.store.toggle_vote(-101, mid, mid, 0)
        self.assertEqual(self.db.execute('SELECT id FROM cards').fetchall(), [(1,)])
        self.assertEqual(self.store.counts(-101, 2), [3,0,0,0])


class VideoHashes(unittest.IsolatedAsyncioTestCase):
    def test_hash_and_cache_in_one_read_even_if_cache_unavailable(self):
        data = b'x' * 140000
        expected = hashlib.sha256(data).digest()
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, VIDIK_CACHE_DIR=root, VIDIK_CACHE_MB='1'):
            path = Path(root) / 'upload.mp4'
            path.write_bytes(data)
            with patch('web.backend.disk.shutil.disk_usage', return_value=SimpleNamespace(free=512*1024**2)):
                self.assertEqual(seed_video('f', len(data), path, digest=True), expected)
            self.assertEqual(Disk.configured().path('f').read_bytes(), data)
            self.assertEqual(seed_video('f', len(data), path, digest=True), expected)
            self.assertIsNone(seed_video('bad', len(data)+1, path, digest=True))
            self.assertIsNone(seed_video('gone', 5, Path(root)/'missing', digest=True))

    async def test_index_only_complete_cached_single_videos_preserving_lru_and_state(self):
        store = Store(':memory:')
        self.addCleanup(store.close)
        service = ReelsBot(store, vidik_chats=[-101])
        db = store.db
        msg = SimpleNamespace(chat_id=-101, sender_chat=True, message_id=1)
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, VIDIK_CACHE_DIR=root, VIDIK_CACHE_MB='1'):
            disk = Disk.configured()
            for mid in range(1, 6):
                fid = f'old-{mid}'
                files = [dict(kind='video', file_id=fid, file_size=5)]
                if mid == 3:
                    files.append(dict(kind='photo', file_id='cover'))
                service.publications.save(msg, mid, f'https://instagram.com/p/Post{mid}/', 'Группа', files)
                path = disk.path(fid)
                if mid == 4:
                    path = path.with_suffix('.part')
                path.write_bytes(b'video' if mid != 5 else b'cut')
                os.utime(path, (1,1))
            with db:
                db.execute('INSERT INTO votes VALUES (-101,2,42,3)')
                db.execute('INSERT INTO bookmarks VALUES (42,2)')
                db.execute('INSERT INTO playback VALUES (42,2,123,123,0)')
            await service.index_cached_videos()
            self.assertEqual(db.execute('SELECT id FROM cards ORDER BY id').fetchall(), [(1,), (3,), (4,), (5,)])
            self.assertEqual(db.execute('SELECT count(*) FROM video_hashes').fetchone(), (2,))
            self.assertEqual(db.execute('SELECT * FROM bookmarks').fetchall(), [(42,1)])
            self.assertEqual(db.execute('SELECT publication,watched FROM playback').fetchall(), [(1,123)])
            self.assertEqual(store.counts(-101, 1), [0,0,0,1])
            self.assertEqual(disk.path('old-1').stat().st_mtime, 1)
            self.assertEqual([row[3] for batch in service.publications.unhashed_videos() for row in batch],
                             ['old-4', 'old-5'])


class Deletions(unittest.IsolatedAsyncioTestCase):
    async def test_only_explicit_empty_in_the_right_group_counts(self):
        from pyrogram import raw
        mt = MTUpload('test', 1, 'test')
        peer = raw.types.InputPeerChannel(channel_id=101, access_hash=1)
        messages = [raw.types.MessageEmpty(id=5), raw.types.MessageEmpty(id=6),
                    raw.types.MessageEmpty(id=7, peer_id=raw.types.PeerChannel(channel_id=102)),
                    SimpleNamespace(id=8, peer_id=raw.types.PeerChannel(channel_id=101))]
        mt.client = SimpleNamespace(resolve_peer=AsyncMock(return_value=peer),
                                    invoke=AsyncMock(return_value=SimpleNamespace(messages=messages)))
        self.assertEqual(await mt.check_messages(-1000000000101, [5,7,8,9]), {5: True, 8: False})
        query = mt.client.invoke.call_args.args[0]
        self.assertIsInstance(query, raw.functions.channels.GetMessages)
        self.assertEqual(query.channel.channel_id, 101)

    async def test_confirm_twice_with_access_and_delay(self):
        store = Store(':memory:')
        self.addCleanup(store.close)
        service = ReelsBot(store, vidik_chats=[-101])
        msg = SimpleNamespace(chat_id=-101, sender_chat=True, message_id=99)
        service.publications.save(msg, 100, 'https://instagram.com/p/abc/', 'Имя',
                                  [dict(kind='video', file_id='one')])
        check = AsyncMock(side_effect=[{100: True}, {100: True}, {100: False},
                                       {100: True}, TimeoutError(), {100: True}])
        service.uploader = SimpleNamespace(check_messages=check)
        member = SimpleNamespace(status='left')
        bot = SimpleNamespace(id=1, get_chat_member=AsyncMock(return_value=member))
        async def run(t):
            with patch('reels_bot.publications.time.time', return_value=t):
                await service.check_deliveries(bot, -101)
        await run(500)
        member.status = 'administrator'
        await run(510)
        check.assert_awaited_once_with(-101, [100])
        for t in (800, 1100, 1400):
            await run(t)
            self.assertTrue(store.db.execute('SELECT id FROM cards').fetchone())
        with self.assertRaises(TimeoutError):
            await run(1700)
        self.assertTrue(store.db.execute('SELECT id FROM cards').fetchone())
        await run(2000)
        self.assertFalse(store.db.execute('SELECT id FROM cards').fetchone())
