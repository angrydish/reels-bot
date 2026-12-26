"""Загрузка в отдельном процессе с тайм-аутом и ограничением размера."""
import asyncio
import json
import logging
import math
import os
import re
import shutil
import signal
import stat
import sys
import time
from pathlib import Path

from reels_bot.core import normalize_url
from reels_bot.download_limits import (LARGE_WORKSPACE_BYTES, MAX_LARGE_VIDEO_BYTES,
                                       MAX_LOG_BYTES, MAX_MEDIA_BYTES, MAX_WORKSPACE_BYTES,
                                       MAX_WORKSPACE_ENTRIES, MIN_FREE_BYTES, DownloadLimitExceeded)

MAX_BYTES = MAX_MEDIA_BYTES
MAX_PHOTO_BYTES = 10_000_000
MAX_AUDIO_BYTES = 8_000_000
MAX_RENDER_BYTES = 16_000_000
MAX_RENDER_JPEG_PIXELS = 13_000_000
MAX_RENDER_PNG_PIXELS = 8_000_000
MAX_WEBP_PIXELS = 13_000_000
MAX_AVIF_PIXELS = 8_000_000
RENDER_TIMEOUT = 15
MAX_ALBUM_ITEMS = 20
MAX_ALBUM_BYTES = 48_000_000
# Prefer a ready-made MP4; if necessary, merge streams without re-encoding.
YOUTUBE_FORMAT = ('best[ext=mp4][vcodec^=avc1][height<=1280][width<=1280][filesize<=?48000000]/'
                  'bestvideo[ext=mp4][vcodec^=avc1][height<=1280][width<=1280][filesize<=?40000000]+'
                  'bestaudio[ext=m4a][filesize<=?8000000]')
TIKTOK_FORMAT = ('best[ext=mp4][vcodec~="^(avc1|h264)"][acodec~="^(aac|mp4a)"]'
                 '[height<=1280][width<=1280][filesize<=?48000000]')
LOG = logging.getLogger('reels_bot.download')


class DownloadError(Exception):
    pass


class RenderTimeout(DownloadError):
    """Only the still-image encoder timed out, not extraction or transfer."""


def failure_reason(detail):
    """Allowlisted diagnostic codes: never log arbitrary stderr or credentials."""
    text = detail.lower()
    for code, reason in (('download_too_large', 'too_large'), ('file too large', 'too_large'),
                         ('download_budget_exceeded', 'download_budget'),
                         ('workspace_limit', 'workspace_limit'), ('low_disk_space', 'low_disk')):
        if code in text:
            return reason
    for reason in ('photo_conversion_failed', 'album_too_many', 'album_too_large', 'album_unavailable',
                   'music_unavailable', 'music_too_large', 'render_failed',
                   'short_link_unavailable', 'unsafe_redirect'):
        if reason in text:
            return reason
    if 'photo_too_large' in text:
        return 'photo_too_large'
    if 'photo_unavailable' in text:
        return 'photo_unavailable'
    if 'cookies are no longer valid' in text or 'does not look like a netscape' in text:
        return 'invalid_cookies'
    if 'timed out' in text or 'timeout' in text:
        return 'timeout'
    if 'certificate verify failed' in text:
        return 'certificate'
    if 'http error 429' in text or 'too many requests' in text or 'rate-limit' in text:
        return 'rate_limit'
    if "isn't available to everyone" in text or 'certain audiences' in text or 'age-restricted' in text:
        return 'restricted'
    if any(s in text for s in ('sign in', 'login required', 'log in', 'confirm you’re not a bot', "confirm you're not a bot")):
        return 'login'
    if 'http error 403' in text:
        return 'forbidden'
    if 'http error 404' in text:
        return 'not_found'
    if any(s in text for s in ('larger than', 'max-filesize', 'maximum filesize')):
        return 'too_large'
    if any(s in text for s in ('no video formats', 'there is no video in this post')):
        return 'no_video_formats'
    if 'requested format is not available' in text:
        return 'format'
    if 'out of memory' in text or 'memoryerror' in text or 'heap limit' in text:
        return 'memory'
    return 'unknown'


def failure_message(source, detail, *, video_limit=MAX_BYTES):
    reason = failure_reason(detail)
    messages = {
        'timeout': f'{source} не ответил вовремя. Попробуй позже.',
        'certificate': f'Не удалось проверить сертификат соединения с {source}.',
        'restricted': f'{source} ограничивает просмотр этого ролика. Без подходящей авторизации он недоступен.',
        'login': f'{source} требует вход или проверку пользователя.',
        'invalid_cookies': 'Instagram отклонил cookies или их формат. Обнови файл сессии.',
        'rate_limit': f'{source} ограничил частоту запросов (429/rate limit). Попробуй позже.',
        'forbidden': f'{source} запретил доступ (403). Возможны ограничения сервера или сессии.',
        'not_found': f'{source} не нашёл публикацию (404).',
        'too_large': f'Ролик больше допустимого размера ({video_limit // 1_000_000} МБ).',
        'photo_too_large': 'Фотография больше 10 МБ; отправить её без обработки нельзя.',
        'photo_unavailable': f'{source} не предоставил доступное изображение. Возможно, доступ ограничен или данные публикации неполные.',
        'photo_conversion_failed': 'Не удалось подготовить фотографию в формате JPEG для Telegram.',
        'no_video_formats': ('TikTok не предоставил доступное видео или фотоальбом. Возможно, публикация ограничена или недоступна.'
                             if source == 'TikTok' else f'{source} не вернул видеопоток (No video formats found). Это может быть фотография или ограничение доступа; это не обязательно ошибка cookies.'),
        'format': f'{source} не предоставил подходящее видео MP4.',
        'memory': 'Загрузчику не хватило памяти. Попробуй другой ролик.',
        'music_unavailable': 'Instagram не отдал доступную музыку этой фотографии. Фото остаётся в чате.',
        'music_too_large': 'Аудиодорожка больше 8 МБ. Фото остаётся в чате.',
        'render_failed': 'Не удалось собрать видео в заданных пределах. Фото остаётся в чате.',
        'album_too_many': 'В карусели больше 20 вложений. Не буду отправлять неполный альбом.',
        'album_too_large': 'Альбом больше 48 МБ. Для этой VPS это слишком много.',
        'album_unavailable': 'Не удалось получить все вложения альбома. Исходное сообщение остаётся.',
        'short_link_unavailable': 'Не удалось раскрыть короткую ссылку TikTok. Попробуй прямую ссылку на видео.',
        'unsafe_redirect': 'Короткая ссылка TikTok перенаправляет за пределы разрешённых адресов. Не буду её открывать.',
        'download_budget': 'Загрузка остановлена: превышен безопасный объём данных или число запросов.',
        'workspace_limit': 'Загрузка остановлена: временные файлы превысили безопасный лимит.',
        'low_disk': 'Загрузка не продолжена: на сервере недостаточно свободного места.',
    }
    return messages.get(reason, f'Не удалось получить публикацию из {source}. Она может быть недоступна.') + ' Исходное сообщение не удалено.'


def read_tail(path, limit=16000):
    with path.open('rb') as stream:
        stream.seek(0, os.SEEK_END)
        stream.seek(max(0, stream.tell() - limit))
        return stream.read(limit).decode(errors='replace')


def photo_has_music(path):
    metadata = Path(path).parent / 'photo_music.json'
    try:
        return metadata.stat().st_size <= 1024 and json.loads(metadata.read_text()).get('available') is True
    except (OSError, ValueError, AttributeError):
        return False


def read_album(path, *, allow_unconverted=False):
    """Validate a bounded manifest and local files before sending anything to Telegram."""
    path = Path(path)
    try:
        if path.stat().st_size > 65536:
            raise ValueError
        data = json.loads(path.read_text())
        items = data['items']
        if not isinstance(items, list) or not 2 <= len(items) <= MAX_ALBUM_ITEMS:
            raise ValueError
        total = 0
        result = []
        for item in items:
            name, kind = item['file'], item['kind']
            extensions = 'jpg|png|mp4|webp|avif' if allow_unconverted else 'jpg|png|mp4'
            if not isinstance(name, str) or not re.fullmatch(r'item-\d{2}\.(' + extensions + ')', name):
                raise ValueError
            media = path.parent / name
            expected = 'video' if media.suffix == '.mp4' else 'photo'
            limit = MAX_BYTES if expected == 'video' else MAX_PHOTO_BYTES
            if kind != expected or media.is_symlink() or not 0 < media.stat().st_size <= limit:
                raise ValueError
            total += media.stat().st_size
            result.append((media, kind))
        if total > MAX_ALBUM_BYTES or len({p for p, _ in result}) != len(result):
            raise ValueError
        status = data.get('audio_status', 'none')
        if status not in ('none', 'pending', 'ready', 'failed'):
            raise ValueError
        audio = path.parent / 'album-audio.m4a'
        if status == 'ready' and (audio.is_symlink() or not 0 < audio.stat().st_size <= MAX_AUDIO_BYTES):
            raise ValueError
        return {'items': result, 'audio': audio if status == 'ready' else None, 'audio_status': status}
    except (OSError, ValueError, TypeError, KeyError):
        raise DownloadError(failure_message('Instagram', 'ALBUM_UNAVAILABLE')) from None


def check_workspace(directory, *, large_video=False):
    if shutil.disk_usage(directory).free < MIN_FREE_BYTES:
        raise DownloadLimitExceeded('LOW_DISK_SPACE')
    root = Path(directory)
    pending, size, entries = [root], 0, 0
    while pending:
        path = pending.pop()
        try:
            children = os.scandir(path)
        except FileNotFoundError:
            if path == root:
                raise DownloadLimitExceeded('WORKSPACE_LIMIT') from None
            continue
        with children:
            for child in children:
                entries += 1
                if entries > MAX_WORKSPACE_ENTRIES:
                    raise DownloadLimitExceeded('WORKSPACE_LIMIT')
                try:
                    info = child.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue  # A downloader can rename/remove a partial fragment between scans.
                if stat.S_ISDIR(info.st_mode):
                    pending.append(Path(child.path))
                elif stat.S_ISREG(info.st_mode):
                    size += max(info.st_size, getattr(info, 'st_blocks', 0) * 512)
                    if size > (LARGE_WORKSPACE_BYTES if large_video else MAX_WORKSPACE_BYTES):
                        raise DownloadLimitExceeded('WORKSPACE_LIMIT')
                else:
                    raise DownloadLimitExceeded('WORKSPACE_LIMIT')


async def run_process(args, diagnostics, timeout, source, stdout=asyncio.subprocess.DEVNULL, *,
                      large_video=False, timeout_error=DownloadError):
    env = os.environ.copy()
    env.setdefault('NODE_OPTIONS', '--max-old-space-size=128')
    env.setdefault('MALLOC_ARENA_MAX', '2')
    env.setdefault('OMP_NUM_THREADS', '1')
    directory = Path(diagnostics).parent
    env.update(TMPDIR=str(directory.resolve()), TMP=str(directory.resolve()), TEMP=str(directory.resolve()))
    try:
        check_workspace(directory, large_video=large_video)
    except DownloadLimitExceeded as exc:
        raise DownloadError(failure_message(source, str(exc))) from None
    Path(diagnostics).write_bytes(b'')
    process = await asyncio.create_subprocess_exec(
        *args, stdout=stdout, stderr=asyncio.subprocess.PIPE,
        start_new_session=(os.name == 'posix'), env=env)
    tail = bytearray()
    killed = False

    def terminate_group():
        nonlocal killed
        if killed:
            return
        killed = True
        try:
            if os.name == 'posix':
                pid = getattr(process, 'pid', None)
                if isinstance(pid, int) and pid > 1:
                    os.killpg(pid, signal.SIGKILL)
            elif process.returncode is None:
                process.kill()
        except ProcessLookupError:
            pass

    async def drain_diagnostics():
        while chunk := await process.stderr.read(64 * 1024):
            tail.extend(chunk)
            if len(tail) > MAX_LOG_BYTES:
                del tail[:-MAX_LOG_BYTES]

    async def watch_workspace():
        while True:
            check_workspace(directory, large_video=large_video)
            await asyncio.sleep(0.1)

    reader = asyncio.create_task(drain_diagnostics()) if getattr(process, 'stderr', None) is not None else None

    async def wait_and_drain():
        await process.wait()
        if reader:
            await asyncio.shield(reader)

    waiter = asyncio.create_task(wait_and_drain())
    watcher = asyncio.create_task(watch_workspace())

    async def supervise():
        done, _ = await asyncio.wait((waiter, watcher), return_when=asyncio.FIRST_COMPLETED)
        if watcher in done:
            watcher.result()
        await waiter
        if watcher.done():
            watcher.result()
        check_workspace(directory, large_video=large_video)

    try:
        await asyncio.wait_for(supervise(), timeout)
    except (TimeoutError, asyncio.CancelledError, DownloadLimitExceeded) as exc:
        terminate_group()
        await waiter
        if isinstance(exc, asyncio.CancelledError):
            raise
        if isinstance(exc, DownloadLimitExceeded):
            raise DownloadError(failure_message(source, str(exc))) from None
        raise timeout_error(f'{source} отвечает слишком долго. Попробуй позже. Исходное сообщение не удалено.') from None
    finally:
        terminate_group()  # Reap leftover children even if the main worker has already exited.
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        await asyncio.gather(waiter, return_exceptions=True)
        if reader and not reader.done():
            await asyncio.wait((reader,), timeout=1)
            if not reader.done():
                reader.cancel()
        if reader:
            await asyncio.gather(reader, return_exceptions=True)
            Path(diagnostics).write_bytes(tail)
    if process.returncode == -getattr(signal, 'SIGXFSZ', 9999):
        limit = MAX_LARGE_VIDEO_BYTES if large_video else MAX_BYTES
        raise DownloadError(failure_message(source, 'DOWNLOAD_TOO_LARGE', video_limit=limit))
    return process.returncode


async def download(url, directory, cookies=None, timeout=150, *, music_video=False, large_video=False):
    canonical = normalize_url(url)
    if not canonical:
        raise DownloadError('Неподдерживаемая ссылка.')
    youtube = canonical.startswith('https://www.youtube.com/')
    instagram = canonical.startswith('https://www.instagram.com/')
    large_video = large_video and instagram and not music_video
    video_limit = MAX_LARGE_VIDEO_BYTES if large_video else MAX_BYTES
    if not instagram and music_video:
        raise DownloadError(failure_message('Instagram', 'MUSIC_UNAVAILABLE'))
    source = 'YouTube' if youtube else 'Instagram' if instagram else 'TikTok'
    try:
        check_workspace(directory)
    except DownloadLimitExceeded as exc:
        raise DownloadError(failure_message(source, str(exc))) from None
    args = [sys.executable, '-m', 'reels_bot.workers.youtube', '--ignore-config', '--no-cache-dir',
             '--no-playlist', '--playlist-items', '1', '--no-progress', '--quiet',
             '--socket-timeout', '20', '--retries', '1', '--extractor-retries', '1',
             '--concurrent-fragments', '1', '--buffer-size', '64K', '--no-resize-buffer',
             '--max-filesize', str(MAX_BYTES), '-f', YOUTUBE_FORMAT,
             '-o', str(Path(directory) / 'video.%(ext)s')]
    if os.getenv('SSL_CERT_FILE'):
        # Respect the trusted CA bundle supplied by the hosting environment.
        # Certificate verification remains enabled.
        args += ['--compat-options', 'no-certifi']
    if youtube:
        args += ['--js-runtimes', 'node', '--merge-output-format', 'mp4',
                  '--postprocessor-args', 'ffmpeg:-threads 1',
                  '--postprocessor-args', 'ffmpeg_i:-protocol_whitelist file,pipe -threads 1']
    elif instagram:
        # yt-dlp stays out of the long-lived Telegram process, including for photos.
        args = [sys.executable, '-m', 'reels_bot.workers.instagram',
                 canonical, str(directory)]
        if music_video:
            args += ['--music-video']
        elif large_video:
            args += ['--large-video']
    else:
        args = [sys.executable, '-m', 'reels_bot.workers.tiktok', canonical, str(directory)]
    if cookies and instagram:
        cookie_copy = Path(directory) / 'cookies.txt'
        with Path(cookies).open('rb') as stream:
            content = stream.read(1024 * 1024 + 1)
        if len(content) > 1024 * 1024:
            raise DownloadError(failure_message(source, 'does not look like a Netscape format cookies file'))
        cookie_copy.write_bytes(content)
        cookie_copy.chmod(0o600)
        args += ['--cookies', str(cookie_copy)]
    if youtube:
        args += ['--', canonical]
    diagnostics = Path(directory) / 'download.log'
    if large_video:
        returncode = await run_process(args, diagnostics, timeout, source, large_video=True)
    else:
        returncode = await run_process(args, diagnostics, timeout, source)
    album = Path(directory) / 'album.json'
    if not youtube and not music_video and returncode == 0 and album.exists():
        data = read_album(album, allow_unconverted=True)
        manifest = json.loads(album.read_text())
        changed = False
        for index, (media, kind) in enumerate(data['items']):
            if kind == 'photo' and media.suffix in ('.webp', '.avif'):
                manifest['items'][index]['file'] = (await normalize_photo(media)).name
                changed = True
        if changed:
            album.write_text(json.dumps(manifest))
        data = read_album(album)
        if data['audio_status'] == 'pending':
            try:
                await prepare_album_audio(directory)
                status = 'ready'
            except DownloadError:
                LOG.warning('Album audio unavailable; album will be sent without it')
                status = 'failed'
            manifest = json.loads(album.read_text())
            manifest['audio_status'] = status
            album.write_text(json.dumps(manifest))
        return album
    video = Path(directory) / 'video.mp4'
    if not youtube and returncode == 0 and not video.exists() and (
            instagram or (Path(directory) / 'photo_music.json').is_file()):
        for name in ('photo.jpg', 'photo.png', 'photo.webp', 'photo.avif'):
            photo = Path(directory) / name
            if photo.exists() and 0 < photo.stat().st_size <= MAX_PHOTO_BYTES:
                return await normalize_photo(photo)
    if returncode != 0 or not video.exists():
        detail = read_tail(diagnostics)
        # Enough to distinguish the common failures, without leaking raw stderr.
        LOG.warning('Download failed: source=%s reason=%s exit=%s',
                    source, failure_reason(detail), returncode)
        raise DownloadError(failure_message(source, detail, video_limit=video_limit))
    if not 0 < video.stat().st_size <= video_limit:
        raise DownloadError(f'Ролик пустой или больше {video_limit // 1_000_000} МБ. Исходное сообщение не удалено.')
    return video


def check_pixel_error(log, limit, *, render=False):
    if not log.is_file():
        return
    size = re.search(r'Picture size (\d{1,6})x(\d{1,6}) exceeds specified max pixel count '
                     + str(limit) + r'\b', read_tail(log))
    if size:
        width, height = map(int, size.groups())
        LOG.warning('%s failed: reason=photo_pixels width=%d height=%d limit=%d',
                    'Music render' if render else 'Photo conversion', width, height, limit)
        suffix = 'Фото остаётся в чате.' if render else 'Исходное сообщение не удалено.'
        raise DownloadError(f'Разрешение фото {width}×{height} слишком велико. '
                            f'Лимит — {limit // 1_000_000} Мп. {suffix}')


async def normalize_photo(path):
    """Convert only non-Telegram image formats, after the yt-dlp process has exited."""
    path = Path(path)
    if path.suffix in ('.jpg', '.png'):
        return path
    output = path.with_suffix('.jpg')
    limit = MAX_WEBP_PIXELS if path.suffix == '.webp' else MAX_AVIF_PIXELS
    log = path.with_suffix('.convert.log')
    try:
        if path.suffix not in ('.webp', '.avif') or path.is_symlink() or not 0 < path.stat().st_size <= MAX_PHOTO_BYTES:
            raise ValueError
        code = await run_process(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
            '-max_alloc', '67108864', '-filter_threads', '1', '-protocol_whitelist', 'file,pipe',
            '-threads', '1', '-max_pixels', str(limit), '-i', str(path), '-map', '0:v:0',
            '-frames:v', '1', '-vf', "scale=w='min(1280,iw)':h='min(1280,ih)':force_original_aspect_ratio=decrease",
            '-c:v', 'mjpeg', '-q:v', '3', '-threads', '1', '-fs', str(MAX_PHOTO_BYTES), str(output)],
            log, 20, 'FFmpeg')
        if code or not output.exists() or not 0 < output.stat().st_size <= MAX_PHOTO_BYTES:
            raise ValueError
        with output.open('rb') as stream:
            if not stream.read(3).startswith(b'\xff\xd8\xff'):
                raise ValueError
        path.unlink()
        return output
    except (OSError, ValueError, DownloadError):
        output.unlink(missing_ok=True)
        check_pixel_error(log, limit)
        LOG.warning('Photo conversion failed: reason=photo_conversion_failed')
        raise DownloadError(failure_message('Instagram', 'PHOTO_CONVERSION_FAILED')) from None


async def prepare_album_audio(directory):
    """A lightweight audio-only conversion; never generate a video for an album."""
    directory = Path(directory)
    try:
        metadata = directory / 'music.json'
        audio = directory / 'audio.bin'
        if not 0 < audio.stat().st_size <= MAX_AUDIO_BYTES or metadata.stat().st_size > 1024:
            raise ValueError
        info = json.loads(metadata.read_text())
        start, duration = float(info['start']), float(info['duration'])
        if not math.isfinite(start) or not 0 <= start <= 86400 or not math.isfinite(duration) or duration <= 0:
            raise ValueError
        output = directory / 'album-audio.m4a'
        code = await run_process(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
            '-max_alloc', '67108864', '-protocol_whitelist', 'file,pipe', '-ss', str(start),
            '-threads', '1', '-i', str(audio), '-map', '0:a:0', '-vn', '-t', str(min(duration, 30)),
            '-c:a', 'aac', '-b:a', '96k', '-threads', '1', '-fs', str(MAX_AUDIO_BYTES), str(output)],
            directory / 'album-audio.log', 45, 'FFmpeg')
        if code or not output.exists() or not 0 < output.stat().st_size <= MAX_AUDIO_BYTES:
            raise ValueError
        probe = directory / 'album-audio-probe.json'
        with probe.open('wb') as stdout:
            code = await run_process(['ffprobe', '-v', 'error', '-show_entries',
                'stream=codec_type:format=duration', '-of', 'json', str(output)],
                directory / 'album-audio-probe.log', 10, 'FFprobe', stdout=stdout)
        data = json.loads(read_tail(probe, 4096))
        if code or not 0 < float(data['format']['duration']) <= 30.2 or not any(
                s['codec_type'] == 'audio' for s in data['streams']):
            raise ValueError
        return output
    except (OSError, ValueError, TypeError, KeyError):
        raise DownloadError(failure_message('Instagram', 'MUSIC_UNAVAILABLE')) from None


async def render_music(url, directory, cookies=None):
    # Instagram needs a fresh extractor pass for the signed audio address.
    instagram = (normalize_url(url) or '').startswith('https://www.instagram.com/')
    photo = await download(url, directory, cookies, music_video=instagram)
    if photo.suffix not in ('.jpg', '.png'):
        raise DownloadError('Фотография с музыкой больше недоступна.')
    return await render_files(photo, Path(directory) / 'audio.bin', Path(directory) / 'music.json')


async def render_files(photo, audio, metadata):
    """Run FFmpeg only after the extractor has exited, with bounded local inputs."""
    directory = Path(photo).parent
    output = directory / 'music-video.mp4'
    try:
        if not (0 < Path(photo).stat().st_size <= MAX_PHOTO_BYTES
                and 0 < Path(audio).stat().st_size <= MAX_AUDIO_BYTES
                and Path(metadata).stat().st_size <= 1024):
            raise ValueError
        info = json.loads(Path(metadata).read_text())
        start, duration = float(info['start']), float(info['duration'])
        if not math.isfinite(start) or not 0 <= start <= 86400 or not math.isfinite(duration) or duration <= 0:
            raise ValueError
        duration = min(30.0, duration)
    except (OSError, ValueError, TypeError, KeyError):
        raise DownloadError(failure_message('Instagram', 'RENDER_FAILED')) from None
    # max_pixels checks the original dimensions, before scale. Allow typical
    # 12 MP JPEGs; PNG can need far more memory per pixel (16-bit RGBA).
    pixel_limit = MAX_RENDER_JPEG_PIXELS if Path(photo).suffix == '.jpg' else MAX_RENDER_PNG_PIXELS
    # Decode and resize once. Clone only the small, converted frame; -shortest
    # and -t still stop the output at the end of the selected audio segment.
    args = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
            '-max_alloc', '67108864', '-filter_threads', '1', '-filter_complex_threads', '1',
            '-protocol_whitelist', 'file,pipe', '-f', 'image2', '-pattern_type', 'none', '-framerate', '12',
            '-threads', '1', '-max_pixels', str(pixel_limit), '-i', str(photo),
            '-protocol_whitelist', 'file,pipe', '-ss', str(start), '-threads', '1', '-i', str(audio),
            '-map', '0:v:0', '-map', '1:a:0', '-vf',
            'scale=480:480:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1,'
            'format=yuv420p,tpad=stop_mode=clone:stop_duration=30',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-tune', 'stillimage', '-crf', '28',
            '-pix_fmt', 'yuv420p', '-threads', '1', '-c:a', 'aac', '-b:a', '96k',
            '-t', str(duration), '-shortest', '-movflags', '+faststart', '-fs', str(MAX_RENDER_BYTES), str(output)]
    if shutil.which('nice'):
        args = ['nice', '-n', '10', *args]
    started = time.monotonic()
    stage, code = 'encode', None
    try:
        code = await run_process(args, directory / 'render.log', RENDER_TIMEOUT, 'FFmpeg',
                                 timeout_error=RenderTimeout)
        if code:
            check_pixel_error(directory / 'render.log', pixel_limit, render=True)
            raise ValueError
        if not output.exists() or not 0 < output.stat().st_size <= MAX_RENDER_BYTES:
            raise ValueError
        stage, code = 'probe', None
        probe = directory / 'probe.json'
        with probe.open('wb') as stdout:
            code = await run_process(['ffprobe', '-v', 'error', '-show_entries',
                'stream=codec_type,width,height:format=duration', '-of', 'json', str(output)],
                directory / 'probe.log', 10, 'FFprobe', stdout=stdout)
        data = json.loads(read_tail(probe, 4096))
        streams = data['streams']
        if (code or not 0 < float(data['format']['duration']) <= 30.2
                or not any(s['codec_type'] == 'audio' for s in streams)
                or not any(s['codec_type'] == 'video' and 0 < s['width'] <= 480
                           and 0 < s['height'] <= 480 for s in streams)):
            raise ValueError
    except RenderTimeout:
        LOG.warning('Music render failed: reason=timeout elapsed=%.2fs requested=%.2fs',
                    time.monotonic() - started, duration)
        raise
    except (OSError, ValueError, KeyError, TypeError):
        LOG.warning('Music render failed: reason=render_failed stage=%s exit=%s elapsed=%.2fs',
                    stage, code, time.monotonic() - started)
        raise DownloadError(failure_message('Instagram', 'RENDER_FAILED')) from None
    LOG.info('Music render complete: elapsed=%.2fs duration=%.2fs',
             time.monotonic() - started, float(data['format']['duration']))
    return output
