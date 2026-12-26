"""Bound streamed reads before disk writes; no yt-dlp import in the bot process."""
import os
from contextlib import contextmanager

CHUNK_BYTES = 64 * 1024
MAX_MEDIA_BYTES = 48_000_000
MAX_LARGE_VIDEO_BYTES = 200_000_000
LARGE_TRANSFER_BYTES = 216 * 1024**2
LARGE_WORKSPACE_BYTES = 224 * 1024**2
MAX_TRANSFER_BYTES = 64 * 1024**2
MAX_METADATA_BYTES = 8 * 1024**2
MAX_REQUESTS = 256
MAX_WORKSPACE_BYTES = 128 * 1024**2
MAX_WORKSPACE_ENTRIES = 256
MIN_FREE_BYTES = 256 * 1024**2
MAX_LOG_BYTES = 64 * 1024


class DownloadLimitExceeded(Exception):
    pass


class TransferBudget:
    def __init__(self, *, file_limit=MAX_MEDIA_BYTES, total_limit=MAX_TRANSFER_BYTES,
                 metadata_limit=MAX_METADATA_BYTES, request_limit=MAX_REQUESTS):
        self.file_limit = file_limit
        self.total_limit = total_limit
        self.metadata_limit = metadata_limit
        self.request_limit = request_limit
        self.bytes = 0
        self.requests = 0
        self.failure = None
        self.check_length = False

    def fail(self, code):
        self.failure = self.failure or code
        self.check()

    def check(self):
        if self.failure:
            raise DownloadLimitExceeded(self.failure)

    def begin_request(self):
        self.check()
        if self.requests >= self.request_limit:
            self.fail('DOWNLOAD_BUDGET_EXCEEDED')
        self.requests += 1

    def progress(self, event):
        self.check()
        size = event.get('downloaded_bytes')
        if isinstance(size, (int, float)) and size > self.file_limit:
            self.fail('DOWNLOAD_TOO_LARGE')


class BoundedResponse:
    def __init__(self, response, budget):
        self.response = response
        self.budget = budget
        self.bytes = 0

    def __getattr__(self, name):
        return getattr(self.response, name)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        self.response.close()

    def _read(self, amount):
        self.budget.check()
        remaining = min(self.budget.file_limit - self.bytes, self.budget.total_limit - self.budget.bytes)
        # One extra byte distinguishes an exact-limit EOF from an oversized stream.
        # Excess bytes are never returned to the downloader or written to disk.
        data = self.response.read(min(amount, max(0, remaining) + 1))
        if self.bytes + len(data) > self.budget.file_limit:
            self.close()
            self.budget.fail('DOWNLOAD_TOO_LARGE')
        if self.budget.bytes + len(data) > self.budget.total_limit:
            self.close()
            self.budget.fail('DOWNLOAD_BUDGET_EXCEEDED')
        self.bytes += len(data)
        self.budget.bytes += len(data)
        return data

    def read(self, amt=None):
        if amt is not None and amt >= 0:
            return self._read(amt)
        # Extractors read HTML/JSON/JS wholesale. Never let read() allocate an
        # unbounded response before our streamed-video limit gets a chance to run.
        chunks, size = [], 0
        while True:
            data = self._read(min(CHUNK_BYTES, self.budget.metadata_limit - size + 1))
            if not data:
                return b''.join(chunks)
            size += len(data)
            if size > self.budget.metadata_limit:
                self.close()
                self.budget.fail('DOWNLOAD_BUDGET_EXCEEDED')
            chunks.append(data)

    def readinto(self, buffer):
        data = self.read(len(buffer))
        buffer[:len(data)] = data
        return len(data)

    def readline(self, limit=-1):
        data = bytearray()
        maximum = self.budget.metadata_limit if limit < 0 else min(limit, self.budget.metadata_limit)
        while len(data) < maximum:
            value = self.read(1)
            if not value:
                break
            data.extend(value)
            if value == b'\n':
                break
        if limit < 0 and len(data) == maximum and not data.endswith(b'\n'):
            self.budget.fail('DOWNLOAD_BUDGET_EXCEEDED')
        return bytes(data)

    def __iter__(self):
        return self

    def __next__(self):
        value = self.readline()
        if not value:
            raise StopIteration
        return value


@contextmanager
def limited_ytdlp(options, *, auto_init=True, budget=None):
    from yt_dlp import YoutubeDL

    budget = budget or TransferBudget()
    params = {**options, 'buffersize': CHUNK_BYTES, 'noresizebuffer': True,
              'concurrent_fragment_downloads': 1, 'hls_prefer_native': True,
              'external_downloader': {'default': 'native'},
              'progress_hooks': [budget.progress, *options.get('progress_hooks', [])]}
    with YoutubeDL(params, auto_init=auto_init) as ydl:
        original = ydl.urlopen

        def bounded_open(request):
            budget.begin_request()
            response = original(request)
            # yt-dlp silently skips an oversized HTTP download in quiet mode.
            if budget.check_length:
                length = response.headers.get('Content-Length', '')
                if length.isdecimal() and int(length) > budget.file_limit:
                    response.close()
                    budget.fail('DOWNLOAD_TOO_LARGE')
            return BoundedResponse(response, budget)

        ydl.urlopen = bounded_open
        try:
            yield ydl
        finally:
            # Extractor fallback/retry/optional-audio handlers cannot swallow a
            # limit and continue downloading through another code path.
            budget.check()


def limit_worker_files(*, large_video=False):
    if os.name != 'posix':
        return
    import resource

    _, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    limit = MAX_LARGE_VIDEO_BYTES if large_video else MAX_MEDIA_BYTES
    ceiling = limit if hard == resource.RLIM_INFINITY else min(limit, hard)
    resource.setrlimit(resource.RLIMIT_FSIZE, (ceiling, ceiling))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
