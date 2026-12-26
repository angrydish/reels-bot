import asyncio
import hashlib
import hmac
import json
import os
import sqlite3
import time
import unittest
import tempfile
from unittest.mock import patch
from types import SimpleNamespace
from urllib.parse import urlencode

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from live import Telegram, configure
from disk import Disk, MIB
from mtmedia import MTMedia
from reels_bot.core import Store
from reels_bot.publications import Publications


class API(unittest.TestCase):
    def setUp(self):
        os.environ['VIDIK_CHAT_IDS'] = '-101,-102'
        self.store = Store(':memory:')
        self.db = sqlite3.connect(':memory:', check_same_thread=False)
        self.store.db.backup(self.db)
        self.store.close()
        self.store.db = self.db
        self.db.row_factory = sqlite3.Row
        self.archive = Publications(self.db, [-101, -102])
        for i, chat in enumerate([-101, -102, -101], 1):
            author = SimpleNamespace(id=i, full_name='Аня')
            message = SimpleNamespace(chat_id=chat, message_id=10+i, sender_chat=None, from_user=author)
            self.store.register(chat, i)
            self.archive.save(message, i, f'https://www.instagram.com/p/Example{i}/', 'Аня',
                              [{'kind':'video','file_id':f'private-file{i}', 'file_unique_id':f'uid{i}'}])
        self.allowed = {-101}
        self.calls = []
        self.tg = Telegram('test-only')
        self.tg.client = httpx.AsyncClient(base_url='https://api.telegram.org',
                                           transport=httpx.MockTransport(self.transport))
        app = FastAPI()
        configure(app, telegram=self.tg, database=self.db)
        self.client = TestClient(app, base_url='https://vidik.example', headers={'X-Vidik':'1'})
        self.addCleanup(self.client.close)
        self.addCleanup(self.store.close)

    def transport(self, request):
        method = request.url.path.split('/')[-1]
        self.calls.append(method)
        if method == 'getChatMember':
            data = json.loads(request.content)
            result = {'status': 'member' if data['chat_id'] in self.allowed else 'left'}
        elif method == 'getFile':
            result = {'file_path':'files/clip.mp4'}
        else:
            self.assertEqual(method, 'clip.mp4')
            self.assertEqual(request.headers['range'], 'bytes=2-4')
            return httpx.Response(206, stream=httpx.ByteStream(b'abc'), headers={'Content-Range':'bytes 2-4/10'})
        return httpx.Response(200, json={'ok': True, 'result':result})

    def login(self, uid=1, age=0, suffix=''):
        values = {'user':json.dumps({'id':uid,'first_name':'Аня'}), 'auth_date':str(int(time.time())-age)}
        data = '\n'.join(f'{k}={v}' for k,v in sorted(values.items()))
        key = hmac.new(b'WebAppData', self.tg.token.encode(), hashlib.sha256).digest()
        values['hash'] = hmac.new(key, data.encode(), hashlib.sha256).hexdigest()
        return self.client.post('/api/session', headers={'X-Telegram-Init-Data':urlencode(values)+suffix})

    def test_signed_login_and_revocation(self):
        self.assertEqual(self.client.get('/api/feed').status_code, 401)
        self.assertEqual(self.login(age=650).status_code, 401)
        self.assertEqual(self.login(suffix='&user=other').status_code, 401)
        self.assertEqual(self.login(suffix='&extra=1').status_code, 401)
        self.assertEqual(self.login().status_code, 200)
        self.assertEqual(self.client.get('/api/feed?chat=-102').status_code, 403)
        feed = self.client.get('/api/feed')
        self.assertNotIn('private-file', feed.text)
        self.assertEqual([p['id'] for p in feed.json()['posts']], [3,1])
        self.assertEqual(self.client.get('/api/posts/2/voters').status_code, 404)
        self.allowed.clear()
        for endpoint in ('voters','media/0','avatar/1'):
            self.assertEqual(self.client.get('/api/posts/1/'+endpoint).status_code,404)
        self.assertEqual(self.client.post('/api/posts/1/vote?reaction=1').status_code,404)
        self.assertNotIn('getFile', self.calls)
        self.allowed.add(-101)
        Publications(self.db, [])
        self.assertEqual(self.client.get('/api/feed').status_code,403)

    def test_startup_diagnostics_are_redacted_and_fail_closed(self):
        with self.assertLogs('vidik.startup') as logs:
            self.assertEqual(self.client.post('/api/session').json()['detail'], 'missing_init')
            invalid = self.client.post('/api/session', headers={'X-Telegram-Init-Data':'secret-marker'})
            self.assertEqual(invalid.json()['detail'], 'invalid_init')
            self.assertEqual(self.login(age=650).json()['detail'], 'expired_init')
            self.assertEqual(self.client.get('/api/feed').json()['detail'], 'missing_cookie')
            self.login()
            async def offline(request):
                raise httpx.ConnectError('secret-marker')
            self.tg.client = httpx.AsyncClient(base_url='https://api.telegram.org',
                                               transport=httpx.MockTransport(offline))
            result = self.client.get('/api/feed')
            self.assertEqual(result.status_code,503)
            self.assertEqual(result.json(),{'detail':'membership_unavailable'})
        self.assertNotIn('secret-marker',str(logs.output))
        self.assertNotIn('Аня',str(logs.output))

    def test_range_proxy(self):
        self.login()
        response = self.client.get('/api/posts/1/media/0', headers={'Range':'bytes=2-4'})
        self.assertEqual(response.status_code,206)
        self.assertEqual(response.headers['content-range'],'bytes 2-4/10')
        self.assertEqual(response.content,b'abc')
        self.assertEqual(response.headers['content-type'],'video/mp4')
        self.db.execute('UPDATE attachments SET file_size=30000000')
        self.assertEqual(self.client.get('/api/posts/1/media/0').status_code,413)
        self.assertEqual(self.calls.count('getFile'),1)

    def test_large_cached_media_still_requires_membership(self):
        self.login()
        with tempfile.TemporaryDirectory() as root:
            self.tg.disk = Disk(root, 30*MIB)
            self.db.execute('UPDATE attachments SET file_size=?',(21*MIB,))
            for i in (1, 3):
                with self.tg.disk.path(f'private-file{i}').open('wb') as f:
                    f.write(b'hello')
                    f.truncate(21*MIB)
            self.assertFalse(self.client.get('/api/feed').json()['posts'][0]['files'][0]['large'])
            url = '/api/posts/1/media/0'
            response = self.client.get(url, headers={'Range':'bytes=1-3'})
            self.assertEqual(response.status_code,206)
            self.assertEqual(response.content,b'ell')
            self.assertEqual(self.client.get(url,headers={'Range':'bytes=90000000-'}).status_code,416)
            self.allowed.clear()
            self.assertEqual(self.client.get(url).status_code,404)
            self.assertNotIn('getFile',self.calls)

    def test_large_mtproto_ranges(self):
        self.login()
        self.db.execute('UPDATE attachments SET file_size=?',(21*MIB,))
        self.tg.mt = MTMedia('test-only',1,'test')
        offsets = []
        async def chunks(fid,offset,limit):
            offsets.append((offset,limit))
            yield b'a'*MIB
            yield b'b'*MIB
        async def get(chat,mid,replies):
            self.assertEqual((chat,mid),(-101,1))
            return SimpleNamespace(video=None,document=None,audio=None,animation=None)
        self.tg.mt.client = SimpleNamespace(stream_media=chunks,get_messages=get)
        result = self.client.get('/api/posts/1/media/0',headers={'Range':f'bytes={2*MIB-3}-{2*MIB+1}'})
        self.assertEqual(result.content,b'aaabb')
        self.assertEqual(result.status_code,206)
        self.assertEqual(offsets,[(1,2)])
        self.assertNotIn('getFile',self.calls)

    def test_complete_download_populates_cache(self):
        self.login()
        async def download(request):
            if request.url.path.endswith('.mp4'):
                return httpx.Response(200,stream=httpx.ByteStream(b'abcdef'))
            return self.transport(request)
        self.tg.client = httpx.AsyncClient(base_url='https://api.telegram.org',
                                           transport=httpx.MockTransport(download))
        with tempfile.TemporaryDirectory() as root, patch('disk.shutil.disk_usage',return_value=SimpleNamespace(free=500*MIB)):
            self.tg.disk = Disk(root, 10)
            self.db.execute('UPDATE attachments SET file_size=6')
            url = '/api/posts/1/media/0'
            self.assertEqual(self.client.get(url).content,b'abcdef')
            self.assertEqual(self.client.get(url,headers={'Range':'bytes=-3'}).content,b'def')
            self.assertEqual(self.calls.count('getFile'),1)

    def test_lru_reader_lock_and_partial_download(self):
        with tempfile.TemporaryDirectory() as root, patch('disk.shutil.disk_usage',return_value=SimpleNamespace(free=500*MIB)):
            disk = Disk(root,8)
            for name in ('one','two'):
                disk.reserve(name,4).write(b'1234')
            os.utime(disk.path('one'),(1,1))
            os.utime(disk.path('two'),(2,2))
            with disk.open('one',4):
                writer=disk.reserve('three',4)
                self.assertFalse(disk.path('two').exists())
                writer.write(b'12')
                self.assertIsNone(disk.open('three',4))
                self.assertIsNone(disk.reserve('three',4))
                self.assertIsNone(disk.reserve('four',4))
                writer.close()
            self.assertFalse(list(disk.root.glob('*.part')))
            self.assertTrue(disk.path('one').exists())

    def share(self, mid, url, unique, chat=-101):
        user = SimpleNamespace(id=4, full_name='Петя')
        msg = SimpleNamespace(chat_id=chat, message_id=100+mid, sender_chat=None, from_user=user)
        self.store.register(chat, mid)
        self.archive.save(msg, mid, url, user.full_name, [
            dict(kind='video', file_id=f'ref{mid}', file_unique_id=unique)])

    def test_group_card_and_synchronized_votes(self):
        self.login()
        self.client.post('/api/posts/1/progress?watched=true').raise_for_status()
        self.client.post('/api/posts/1/bookmark?saved=true').raise_for_status()
        self.store.toggle_vote(-101, 1, 3, 0)
        self.share(4, 'https://instagram.com/reels/Example1/?igsh=abc', 'alias')
        self.share(5, 'https://www.instagram.com/p/Other/', 'alias')
        self.share(6, 'https://www.instagram.com/p/Other/', 'alias', chat=-102)
        feed = self.client.get('/api/feed?sort=personal').json()
        self.assertEqual(feed['unseen'], 1)
        self.assertEqual([p['id'] for p in feed['posts']], [3, 1])
        card, = self.client.get('/api/feed?sort=saved').json()['posts']
        self.assertTrue(card['watched'])
        self.assertEqual((card['author'], card['shares'], card['others']), ('Аня', 3, ['Петя']))
        self.assertEqual(self.store.counts(-102, 6), [0,0,0,0])
        self.assertEqual(self.store.toggle_vote(-101, 5, 3, 1), [0,1,0,0])
        self.assertEqual(self.store.counts(-101, 4), [0,1,0,0])
        self.db.execute('DELETE FROM keyboard_updates')
        self.db.commit()
        voters = self.client.post('/api/posts/1/vote?reaction=2').json()
        self.assertEqual([(v['id'],v['reaction']) for v in voters], [(1,2),(3,1)])
        self.assertEqual(self.client.get('/api/stats').json()['metrics'], [2,1,1])
        self.assertEqual([tuple(r) for r in self.db.execute(
            'SELECT chat,message FROM keyboard_updates ORDER BY message')], [(-101,1),(-101,4),(-101,5)])
        self.assertEqual(self.store.toggle_vote(-101, 4, 1, 2), [0,1,0,0])
        self.assertEqual(self.client.get('/api/posts/5/media/0').status_code, 404)

    def test_album_prefers_complete_copy_and_uses_actual_origin(self):
        self.login()
        for mid in (11,21):
            msg = SimpleNamespace(chat_id=-101, sender_chat=None, message_id=mid-1,
                                  from_user=SimpleNamespace(id=mid,full_name=str(mid)))
            items = [dict(kind='photo',file_id='p',origin=mid+1),
                     dict(kind='video',file_id='v',file_size=30000000,origin=mid+4)]
            if mid == 21:
                items.append(dict(kind='audio',file_id='audio',origin=mid+6))
            self.archive.save(msg,mid,'https://instagram.com/p/Album/',str(mid),items)
        card = self.client.get('/api/feed').json()['posts'][0]
        self.assertEqual((card['author'],len(card['files'])),('11',3))
        with patch.object(self.tg,'stream',return_value={}) as stream:
            self.client.get(card['files'][1]['src']).raise_for_status()
            self.assertEqual(stream.call_args.args[2],(-101,25))
        self.assertEqual(set(self.archive.due(-101)),{1,3,12,15,22,25,27})
        for _ in range(2):
            self.archive.record_checks(-101,{27:True,12:True})
        card = self.client.get('/api/feed').json()['posts'][0]
        self.assertEqual((card['author'],card['shares'],len(card['files'])),('21',1,2))
        self.assertEqual(self.client.get(f"/api/posts/{card['id']}/media/2").status_code,404)

    def test_partial_membership_is_explicit(self):
        self.login()
        async def member(chat,uid):
            if chat==-102:
                raise HTTPException(502)
            return True
        with patch.object(self.tg,'member',member):
            for endpoint in ('feed','stats'):
                result = self.client.get('/api/'+endpoint)
                self.assertTrue(result.json()['partial'])
                self.assertNotIn('-102',result.text)

    def test_cursor_survives_deleted_bookmark(self):
        self.login()
        for mid in range(4,27):
            self.share(mid,f'https://instagram.com/p/Post{mid}/',str(mid))
        with self.db:
            self.db.execute('INSERT INTO bookmarks SELECT 1,id FROM cards WHERE chat=-101')
            self.db.execute('INSERT INTO playback SELECT 1,id,id,id,0 FROM cards WHERE chat=-101')
        for mode in ('history','best','new','saved'):
            url = '/api/feed?sort='+mode
            first = self.client.get(url).json()
            if mode=='saved':
                self.client.post('/api/posts/26/bookmark?saved=false').raise_for_status()
            second = self.client.get(url+'&cursor='+first['cursor']).json()
            self.assertEqual(len({p['id'] for p in first['posts']+second['posts']}),25)

    def test_wrong_size_replaced_only_without_readers(self):
        with tempfile.TemporaryDirectory() as tmp, patch('disk.shutil.disk_usage',return_value=SimpleNamespace(free=500*MIB)):
            disk=Disk(tmp,100)
            disk.path('file').write_bytes(b'old')
            with disk.open('file',3):
                self.assertFalse(disk.contains('file',4))
                self.assertIsNone(disk.reserve('file',4))
            disk.reserve('file',4).write(b'next')
            self.assertTrue(disk.contains('file',4))

    def test_prefetch_does_not_consume_last_slot(self):
        async def run():
            item = dict(kind='video',file_id='file',file_size=8)
            replies = [await self.tg.stream(item, None, (-101,1), preload=i>0) for i in range(3)]
            with self.assertRaises(HTTPException) as error:
                await self.tg.stream(item,None,(-101,1),preload=True)
            self.assertEqual(error.exception.status_code,503)
            replies.append(await self.tg.stream(item,None,(-101,1)))
            seek = asyncio.create_task(self.tg.stream(item,'bytes=3-5',(-101,1)))
            await asyncio.sleep(0)
            self.assertFalse(seek.done())
            self.assertEqual(self.tg.transfers,4)
            async def send(event):
                pass
            await replies.pop(1)({'type':'http','asgi':{'spec_version':'2.4'}},None,send)
            transfer = await asyncio.wait_for(seek, 1)
            self.assertEqual(transfer.headers['content-range'],'bytes 3-5/8')
            replies.append(transfer)
            for reply in replies:
                await reply({'type':'http','asgi':{'spec_version':'2.4'}},None,send)
            self.assertEqual(self.tg.transfers,0)
        with tempfile.TemporaryDirectory() as tmp:
            self.tg.disk=Disk(tmp,100)
            self.tg.disk.path('file').write_bytes(bytes(8))
            asyncio.run(run())

    def test_bad_preload_fails_at_startup(self):
        with patch.dict(os.environ, VIDIK_PRELOAD='bad'), self.assertRaisesRegex(RuntimeError,'VIDIK_PRELOAD'):
            configure(FastAPI(),telegram=self.tg,database=self.db)

    def test_last_deleted_copy_hides_all_routes_and_repost_keeps_progress(self):
        self.login()
        self.share(4, 'https://www.instagram.com/p/Example1/', 'copy')
        self.client.post('/api/posts/1/progress?watched=true').raise_for_status()
        self.client.post('/api/posts/1/bookmark?saved=true').raise_for_status()
        self.client.post('/api/posts/1/vote?reaction=2').raise_for_status()
        def deleted(mid):
            self.archive.record_checks(-101, {mid: True})
        deleted(1)
        self.assertEqual(self.client.get('/api/feed?sort=saved').json()['posts'][0]['shares'], 2)
        deleted(1)
        card, = self.client.get('/api/feed?sort=saved').json()['posts']
        self.assertEqual((card['id'], card['author'], card['shares'], card['vote']), (1, 'Петя', 1, 2))
        with patch.object(self.tg, 'stream', return_value={}) as stream:
            self.client.get('/api/posts/1/media/0').raise_for_status()
            self.assertEqual(stream.call_args.args[0]['file_id'], 'ref4')
            self.assertEqual(stream.call_args.args[2], (-101, 4))
        deleted(4)
        deleted(4)
        for sort in ('history', 'saved'):
            self.assertFalse(self.client.get('/api/feed?sort='+sort).json()['posts'])
        self.assertEqual(self.client.get('/api/stats').json()['metrics'], [0,0,0])
        self.assertEqual(self.client.get('/api/stats').json()['watched'], 0)
        for path in ('media/0','voters','avatar/1'):
            self.assertEqual(self.client.get('/api/posts/1/'+path).status_code, 404)
        self.assertEqual(self.client.post('/api/posts/1/vote?reaction=1').status_code, 404)
        self.share(5, 'https://www.instagram.com/p/Example1/', 'new')
        card, = self.client.get('/api/feed?sort=saved').json()['posts']
        self.assertEqual((card['id'], card['watched'], card['shares']), (1, True, 1))

    def test_pagination_filters_before_limit(self):
        self.login()
        with self.db:
            self.db.executemany('''INSERT INTO publications(chat,message,source,published,author,platform,url)
                VALUES (?,?,?,1,'Автор','instagram','https://example.com')''',
                [(-101 if i%2 else -102,i,i) for i in range(10,60)])
        Publications(self.db, [-101, -102])
        first = self.client.get('/api/feed').json()
        last = self.client.get('/api/feed?offset=20').json()
        self.assertTrue(first['more'])
        self.assertFalse(last['more'])
        posts = first['posts'] + last['posts']
        self.assertEqual(len({p['id'] for p in posts}),27)
        self.assertTrue(all(p['chat']['id']=='-101' for p in posts))
        self.assertEqual(len(self.client.get('/api/feed?days=7').json()['posts']),2)

    def test_private_progress_and_history(self):
        self.login()
        def watch(pid, watched=True):
            return self.client.post(f'/api/posts/{pid}/progress?watched={watched}')
        self.assertEqual(watch(2).status_code,404)
        watch(3).raise_for_status()
        watch(3,False).raise_for_status()
        page = self.client.get('/api/feed?sort=personal').json()
        self.assertEqual(page['unseen'],1)
        self.assertEqual([p['id'] for p in page['posts']],[1,3])
        self.assertNotIn('seconds',page['posts'][1])
        self.assertTrue(page['posts'][1]['watched'])
        watch(1,False).raise_for_status()
        self.db.execute('update publications set published=1')
        self.assertEqual(self.client.get('/api/stats?days=7').json()['watched'],1)
        self.assertEqual([p['id'] for p in self.client.get('/api/feed?sort=history&days=7').json()['posts']],[3])
        self.login(5)
        self.assertFalse(self.client.get('/api/feed?sort=history').json()['posts'])
        self.assertEqual(self.client.get('/api/feed?sort=personal').json()['unseen'],2)
        self.assertNotIn('seconds',self.client.get('/api/feed').json()['posts'][0])

    def test_personal_cursor_survives_swipes(self):
        self.login()
        with self.db:
            self.db.executemany('''INSERT INTO publications(id,chat,message,source,published,author,platform,url)
                VALUES (?,-101,?,?,1,'Автор','instagram','https://example.com')''',
                [(-i,i,i) for i in range(10,55)])
        Publications(self.db, [-101, -102])
        ids, cursor = [], ''
        while True:
            page=self.client.get('/api/feed?sort=personal&cursor='+cursor).json()
            ids.extend(p['id'] for p in page['posts'])
            if not page['more']:
                break
            cursor=page['cursor']
            self.client.post(f'/api/posts/{ids[-1]}/progress?watched=true&seconds=5').raise_for_status()
        self.assertEqual(len(ids),47)
        self.assertEqual(len(set(ids)),47)

    def test_votes_stats_and_private_bookmarks(self):
        self.login()
        self.client.post('/api/posts/3/bookmark?saved=true').raise_for_status()
        self.client.post('/api/posts/3/vote?reaction=3').raise_for_status()
        self.assertEqual(self.store.counts(-101,3),[0,0,0,1])
        self.assertEqual(self.client.get('/api/stats').json()['metrics'],[0,1,1])
        self.assertEqual(len(self.client.get('/api/feed?sort=saved').json()['posts']),1)
        self.login(3)
        stats = self.client.get('/api/stats').json()
        self.assertEqual(stats['metrics'],[1,0,0])
        self.assertEqual(stats['poop'],[['Аня',1]])
        self.assertEqual(len(stats['authors']),2)
        self.assertFalse(self.client.get('/api/feed?sort=saved').json()['posts'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM keyboard_updates').fetchone()[0],1)
        self.store.toggle_vote(-101,3,1,2)
        self.assertEqual(self.client.get('/api/posts/3/voters').json()[0]['reaction'],2)
