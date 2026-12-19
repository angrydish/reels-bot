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
from fastapi import FastAPI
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
        archive = Publications(self.db, [-101, -102])
        for i, chat in enumerate([-101, -102, -101], 1):
            author = SimpleNamespace(id=i, full_name='Аня')
            message = SimpleNamespace(chat_id=chat, message_id=10+i, sender_chat=None, from_user=author)
            self.store.register(chat, i)
            archive.save(message, i, 'https://www.instagram.com/p/Example/', 'Аня',
                         [{'kind':'video','file_id':'private-file'}])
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
            with self.tg.disk.path('private-file').open('wb') as f:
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

    def test_pagination_filters_before_limit(self):
        self.login()
        with self.db:
            self.db.executemany('''INSERT INTO publications(chat,message,source,published,author,platform,url)
                VALUES (?,?,?,1,'Автор','instagram','https://example.com')''',
                [(-101 if i%2 else -102,i,i) for i in range(10,60)])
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
