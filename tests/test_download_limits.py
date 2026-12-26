import asyncio
import io
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from reels_bot.download_limits import (CHUNK_BYTES, MAX_LOG_BYTES, MAX_MEDIA_BYTES, BoundedResponse,
                                       DownloadLimitExceeded, TransferBudget, limited_ytdlp)
from reels_bot.downloader import DownloadError, check_workspace, download, failure_message, failure_reason, run_process


class StreamBudgetTests(unittest.TestCase):
    def response(self, data, **limits):
        return BoundedResponse(io.BytesIO(data), TransferBudget(**limits))

    def test_unknown_length_stops_before_returning_excess_to_the_writer(self):
        response = self.response(b'x' * 1000, file_limit=100)
        written = io.BytesIO()
        with self.assertRaisesRegex(DownloadLimitExceeded, 'DOWNLOAD_TOO_LARGE'):
            while chunk := response.read(32):
                written.write(chunk)
        self.assertLessEqual(len(written.getvalue()), 100)
        self.assertTrue(response.response.closed)

    def test_exact_limit_and_empty_stream_are_allowed(self):
        for data in (b'', b'x' * 100):
            response = self.response(data, file_limit=100)
            chunks = []
            while chunk := response.read(32):
                chunks.append(chunk)
            self.assertEqual(b''.join(chunks), data)

    def test_unbounded_read_has_a_separate_small_metadata_cap(self):
        response = self.response(b'x' * 1000, file_limit=2000, metadata_limit=100)
        with self.assertRaisesRegex(DownloadLimitExceeded, 'DOWNLOAD_BUDGET_EXCEEDED'):
            response.read()
        self.assertLessEqual(response.budget.bytes, 101)

    def test_aggregate_budget_survives_retries_and_multiple_streams(self):
        budget = TransferBudget(file_limit=100, total_limit=120)
        first = BoundedResponse(io.BytesIO(b'x' * 80), budget)
        second = BoundedResponse(io.BytesIO(b'y' * 80), budget)
        self.assertEqual(len(first.read(80)), 80)
        self.assertEqual(len(second.read(40)), 40)
        with self.assertRaisesRegex(DownloadLimitExceeded, 'DOWNLOAD_BUDGET_EXCEEDED'):
            second.read(1)
        with self.assertRaises(DownloadLimitExceeded):
            budget.begin_request()

    def test_response_count_cannot_create_unbounded_tiny_fragment_files(self):
        budget = TransferBudget(request_limit=3)
        for _ in range(3):
            budget.begin_request()
        with self.assertRaisesRegex(DownloadLimitExceeded, 'DOWNLOAD_BUDGET_EXCEEDED'):
            budget.begin_request()

    def test_readinto_lines_and_iteration_are_also_bounded(self):
        response = self.response(b'a\nb\n', file_limit=4)
        self.assertEqual(list(response), [b'a\n', b'b\n'])
        response = self.response(b'abc', file_limit=3)
        target = bytearray(10)
        self.assertEqual(response.readinto(target), 3)
        self.assertEqual(target[:3], b'abc')

    def test_progress_caps_the_combined_fragmented_file(self):
        budget = TransferBudget(file_limit=100)
        budget.progress({'downloaded_bytes': 100})
        with self.assertRaisesRegex(DownloadLimitExceeded, 'DOWNLOAD_TOO_LARGE'):
            budget.progress({'downloaded_bytes': 101})


class StreamingServer:
    def __init__(self):
        self.sent = 0
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == '/manifest.m3u8':
                    body = ('#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:1\n#EXT-X-MEDIA-SEQUENCE:0\n' +
                            ''.join(f'#EXTINF:1.0,\n/fragment-{index}.ts\n' for index in range(40)) +
                            '#EXT-X-ENDLIST\n').encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/vnd.apple.mpegurl')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path.startswith('/fragment-'):
                    body = b'x' * CHUNK_BYTES
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    owner.sent += len(body)
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'video/mp4')
                if self.path == '/lying-length':
                    self.send_header('Content-Length', '1')
                self.send_header('Transfer-Encoding', 'chunked')
                self.end_headers()
                block = b'x' * (16 * 1024)
                try:
                    for _ in range(1024):  # 16 MiB, generated in constant memory.
                        self.wfile.write(f'{len(block):x}\r\n'.encode() + block + b'\r\n')
                        self.wfile.flush()
                        owner.sent += len(block)
                        time.sleep(0.0005)
                    self.wfile.write(b'0\r\n\r\n')
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f'http://127.0.0.1:{self.server.server_port}'

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class RealHTTPBudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.server = StreamingServer()
        self.addCleanup(self.server.close)

    def transfer(self, path, *, fragmented=False):
        params = {'quiet': True, 'noprogress': True, 'cachedir': False, 'proxy': '',
                  'socket_timeout': 3, 'retries': 0, 'fragment_retries': 0, 'fixup': 'never',
                  'outtmpl': str(self.root / 'video.%(ext)s')}
        budget = TransferBudget(file_limit=256 * 1024, total_limit=1024 * 1024)
        media = {'url': self.server.url + path, 'ext': 'mp4', 'vcodec': 'h264', 'acodec': 'aac'}
        if fragmented:
            media['protocol'] = 'm3u8_native'
        with limited_ytdlp(params, auto_init=False, budget=budget) as ydl:
            ydl.process_ie_result({'id': 'fixture', 'title': 'bounded stream', 'formats': [media]}, download=True)

    def test_real_native_ytdlp_without_content_length_stops_while_downloading(self):
        with self.assertRaisesRegex(DownloadLimitExceeded, 'DOWNLOAD_TOO_LARGE'):
            self.transfer('/unknown-length')
        self.assertTrue(list(self.root.glob('*.part')))
        self.assertLessEqual(max(path.stat().st_size for path in self.root.iterdir()), 256 * 1024)
        self.assertLess(self.server.sent, 16 * 1024**2)

    def test_misleading_content_length_cannot_disable_the_stream_limit(self):
        with self.assertRaisesRegex(DownloadLimitExceeded, 'DOWNLOAD_TOO_LARGE'):
            self.transfer('/lying-length')
        self.assertLessEqual(max(path.stat().st_size for path in self.root.iterdir()), 256 * 1024)

    def test_native_hls_fragments_cannot_bypass_combined_progress_budget(self):
        with self.assertRaises(DownloadLimitExceeded):
            self.transfer('/manifest.m3u8', fragmented=True)
        # The hook runs after a fragment write. Real workers additionally inherit
        # RLIMIT_FSIZE, which prevents even that one-fragment file-size overshoot.
        self.assertLessEqual(max(path.stat().st_size for path in self.root.iterdir()), 256 * 1024 + CHUNK_BYTES)
        self.assertLess(self.server.sent, 40 * CHUNK_BYTES)

    def test_extractors_cannot_swallow_a_budget_failure_and_retry(self):
        budget = TransferBudget(file_limit=64, metadata_limit=32)
        with self.assertRaises(DownloadLimitExceeded):
            with limited_ytdlp({'quiet': True, 'proxy': ''}, auto_init=False, budget=budget) as ydl:
                try:
                    with ydl.urlopen(self.server.url + '/metadata') as response:
                        response.read()
                except DownloadLimitExceeded:
                    pass

    def test_native_downloader_cannot_be_replaced_with_an_unmetered_external_tool(self):
        with limited_ytdlp({'quiet': True, 'external_downloader': {'default': 'ffmpeg'},
                            'js_runtimes': {'node': {}}, 'merge_output_format': 'mp4'}, auto_init=False) as ydl:
            self.assertEqual(ydl.params['external_downloader'], {'default': 'native'})
            self.assertTrue(ydl.params['hls_prefer_native'])
            self.assertIn('node', ydl.params['js_runtimes'])
            self.assertEqual(ydl.params['merge_output_format'], 'mp4')


@unittest.skipUnless(os.name == 'posix', 'POSIX kernel file limit required')
class KernelFileLimitTests(unittest.TestCase):
    def test_hard_file_limit_is_inherited_by_child_processes(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'child-output'
            child = 'import pathlib,sys; pathlib.Path(sys.argv[1]).write_bytes(bytes(1048576))'
            code = ('import subprocess,sys\nimport reels_bot.download_limits as limits\n'
                    'limits.MAX_MEDIA_BYTES=131072\nlimits.limit_worker_files()\n'
                    f'result=subprocess.run([sys.executable,"-c",{child!r},sys.argv[1]],capture_output=True)\n'
                    'raise SystemExit(0 if result.returncode else 1)\n')
            result = subprocess.run([sys.executable, '-c', code, str(target)], capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            self.assertTrue(target.exists())
            self.assertLessEqual(target.stat().st_size, 131072)
            self.assertEqual(MAX_MEDIA_BYTES, 48_000_000)


class WorkspaceTests(unittest.TestCase):
    def test_limit_diagnostics_are_allowlisted_and_preserve_the_source(self):
        for code, reason in (('DOWNLOAD_TOO_LARGE', 'too_large'), ('File too large', 'too_large'),
                             ('DOWNLOAD_BUDGET_EXCEEDED', 'download_budget'),
                             ('WORKSPACE_LIMIT', 'workspace_limit'), ('LOW_DISK_SPACE', 'low_disk')):
            self.assertEqual(failure_reason(code), reason)
            message = failure_message('Test', code + ' secret-cookie')
            self.assertIn('Исходное сообщение не удалено.', message)
            self.assertNotIn('secret-cookie', message)

    def test_size_entry_and_symlink_checks_do_not_follow_outside_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'payload').write_bytes(b'x' * 100)
            with patch('reels_bot.downloader.MAX_WORKSPACE_BYTES', 50):
                with self.assertRaisesRegex(DownloadLimitExceeded, 'WORKSPACE_LIMIT'):
                    check_workspace(root)
            with patch('reels_bot.downloader.MAX_WORKSPACE_ENTRIES', 0):
                with self.assertRaises(DownloadLimitExceeded):
                    check_workspace(root)
            (root / 'symlink').symlink_to('/etc')
            with self.assertRaises(DownloadLimitExceeded):
                check_workspace(root)


class ProcessBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_and_cancellation_kill_and_reap_the_worker(self):
        original = asyncio.create_subprocess_exec
        for cancel in (False, True):
            with self.subTest(cancel=cancel), tempfile.TemporaryDirectory() as tmp:
                started = asyncio.Event()
                processes = []

                async def create(*args, **kwargs):
                    process = await original(*args, **kwargs)
                    processes.append(process)
                    started.set()
                    return process

                with patch('reels_bot.downloader.asyncio.create_subprocess_exec', create):
                    task = asyncio.create_task(run_process(
                        [sys.executable, '-c', 'import time;time.sleep(30)'], Path(tmp) / 'log',
                        10 if cancel else 0.15, 'Test'))
                    await started.wait()
                    if cancel:
                        task.cancel()
                    with self.assertRaises(asyncio.CancelledError if cancel else DownloadError):
                        await asyncio.wait_for(task, 3)
                self.assertIsNotNone(processes[0].returncode)
                self.assertLess(processes[0].returncode, 0)

    async def test_watchdog_remains_active_after_parent_exits_with_stderr_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            child = ('import pathlib,sys,time;time.sleep(.2);'
                     'pathlib.Path(sys.argv[1]).write_bytes(bytes(2097152));time.sleep(30)')
            code = ('import subprocess,sys\n'
                    f'subprocess.Popen([sys.executable,"-c",{child!r},sys.argv[1]])')
            with patch('reels_bot.downloader.MAX_WORKSPACE_BYTES', 1024 * 1024):
                with self.assertRaisesRegex(DownloadError, 'временные файлы'):
                    await asyncio.wait_for(run_process(
                        [sys.executable, '-c', code, str(root / 'payload')], root / 'log', 5, 'Test'), 3)

    async def test_low_disk_rejects_before_launching_any_worker(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch('reels_bot.downloader.shutil.disk_usage', return_value=SimpleNamespace(free=0)), \
             patch('reels_bot.downloader.asyncio.create_subprocess_exec', AsyncMock()) as create:
            with self.assertRaisesRegex(DownloadError, 'недостаточно свободного места'):
                await download('https://vt.tiktok.com/ZSp1brdRy/', tmp)
            create.assert_not_awaited()

    async def test_flooded_stderr_keeps_only_a_bounded_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            diagnostic = Path(tmp) / 'worker.log'
            code = 'import sys\nfor _ in range(200): sys.stderr.buffer.write(b"x"*8192)\nsys.stderr.write("DOWNLOAD_TOO_LARGE")'
            self.assertEqual(await run_process([sys.executable, '-c', code], diagnostic, 10, 'Test'), 0)
            self.assertLessEqual(diagnostic.stat().st_size, MAX_LOG_BYTES)
            self.assertTrue(diagnostic.read_bytes().endswith(b'DOWNLOAD_TOO_LARGE'))

    async def test_workspace_overflow_kills_the_writer_and_cleans_temporary_files(self):
        original = asyncio.create_subprocess_exec
        processes = []

        async def create(*args, **kwargs):
            process = await original(*args, **kwargs)
            processes.append(process)
            return process

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            code = 'import pathlib,sys,time\np=pathlib.Path(sys.argv[1]);p.write_bytes(bytes(2097152));time.sleep(30)'
            with patch('reels_bot.downloader.MAX_WORKSPACE_BYTES', 1024 * 1024), \
                 patch('reels_bot.downloader.asyncio.create_subprocess_exec', create):
                with self.assertRaisesRegex(DownloadError, 'временные файлы'):
                    await run_process([sys.executable, '-c', code, str(root / 'payload')], root / 'log', 5, 'Test')
            self.assertIsNotNone(processes[0].returncode)
            self.assertLess(processes[0].returncode, 0)
        self.assertFalse(root.exists())

    async def test_children_receive_a_job_local_temp_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            code = 'import pathlib,tempfile\np=pathlib.Path(tempfile.gettempdir());(p/"child-marker").write_text("ok")'
            self.assertEqual(await run_process([sys.executable, '-c', code], root / 'log', 5, 'Test'), 0)
            self.assertEqual((root / 'child-marker').read_text(), 'ok')

    async def test_running_job_stops_if_shared_disk_reserve_is_consumed(self):
        calls = 0

        def check(directory, *, large_video=False):
            nonlocal calls
            calls += 1
            if calls > 2:
                raise DownloadLimitExceeded('LOW_DISK_SPACE')

        with tempfile.TemporaryDirectory() as tmp, patch('reels_bot.downloader.check_workspace', check):
            with self.assertRaisesRegex(DownloadError, 'недостаточно свободного места'):
                await run_process([sys.executable, '-c', 'import time;time.sleep(30)'], Path(tmp) / 'log', 5, 'Test')

    async def test_workspace_guard_kills_grandchildren_as_well_as_the_writer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            code = ('import pathlib,subprocess,sys,time\nroot=pathlib.Path(sys.argv[1])\n'
                    'child=subprocess.Popen([sys.executable,"-c","import time;time.sleep(30)"])\n'
                    '(root/"pid").write_text(str(child.pid))\n'
                    '(root/"payload").write_bytes(bytes(2097152))\ntime.sleep(30)')
            with patch('reels_bot.downloader.MAX_WORKSPACE_BYTES', 1024 * 1024):
                with self.assertRaises(DownloadError):
                    await run_process([sys.executable, '-c', code, str(root)], root / 'log', 5, 'Test')
            pid = int((root / 'pid').read_text())
            status = Path(f'/proc/{pid}/stat')
            if status.exists():
                self.assertEqual(status.read_text().split()[2], 'Z')  # Dead; init may not have reaped it yet.

    async def test_oversized_cookies_are_not_copied_into_the_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cookie = root / 'original.txt'
            cookie.write_bytes(bytes(1024 * 1024 + 1))
            job = root / 'job'
            job.mkdir()
            with patch('reels_bot.downloader.asyncio.create_subprocess_exec', AsyncMock()) as create:
                with self.assertRaises(DownloadError):
                    await download('https://instagram.com/reel/test/', job, cookies=cookie)
                create.assert_not_awaited()
            self.assertFalse((job / 'cookies.txt').exists())
