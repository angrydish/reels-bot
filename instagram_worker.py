"""Одноразовый процесс yt-dlp: видео, фото и необязательные исходники музыки."""
import argparse
import json
import math
import os
import sys
from itertools import islice
from pathlib import Path
from urllib.parse import urlsplit

from downloader import MAX_ALBUM_BYTES, MAX_ALBUM_ITEMS, MAX_AUDIO_BYTES, MAX_BYTES, MAX_PHOTO_BYTES


class PhotoError(Exception):
    pass


def image_url(url):
    """Only accept image URLs supplied by Instagram's own CDN."""
    try:
        parts = urlsplit(url)
        return (parts.scheme == 'https' and not parts.username and not parts.password
                and parts.port is None and bool(parts.hostname)
                and any(parts.hostname.endswith('.' + domain) or parts.hostname == domain
                        for domain in ('cdninstagram.com', 'fbcdn.net')))
    except (ValueError, TypeError):
        return False


def nested(data, *keys):
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def extract_music(product):
    """Only explicit audio assets of this post; never search for a substitute song."""
    for key in ('music_metadata', 'clips_metadata'):
        metadata = nested(product, key) or {}
        music = nested(metadata, 'music_info') or {}
        original = nested(metadata, 'original_sound_info') or {}
        for asset, consumption in (
            (nested(music, 'music_asset_info') or {}, nested(music, 'music_consumption_info') or {}),
            (original, nested(original, 'consumption_info') or {}),
        ):
            url = nested(asset, 'progressive_download_url')
            if not image_url(url) or any(nested(obj, flag) for obj in (metadata, music, asset, consumption)
                                         for flag in ('should_mute_audio', 'is_unavailable')):
                continue
            try:
                offset = nested(consumption, 'audio_start_time_in_ms')
                if offset is None:
                    offset = nested(asset, 'audio_asset_start_time_in_ms')
                start = float(offset or 0) / 1000
                duration = float(nested(consumption, 'duration_in_ms') or 30000) / 1000
            except (TypeError, ValueError, OverflowError):
                continue
            if not math.isfinite(start) or not 0 <= start <= 86400:
                continue
            if not math.isfinite(duration) or duration <= 0:
                continue
            return {'url': url, 'start': start, 'duration': min(duration, 30)}
    return None


def instagram_extractor():
    # yt-dlp normally discards music_metadata when turning product data into formats.
    from yt_dlp.extractor.instagram import InstagramIE

    class PhotoMusicInstagramIE(InstagramIE):
        def _extract_product(self, product_info, *args, **kwargs):
            info = super()._extract_product(product_info, *args, **kwargs)
            product = product_info[0] if isinstance(product_info, list) else product_info
            album_music = extract_music(product)
            if album_music:
                info['_album_music'] = album_music
            target = info
            if info.get('_type') == 'playlist':
                target = next(iter(info.get('entries') or ()), {})
                product = next(iter(product.get('carousel_media') or ()), {})
            if not target.get('formats'):
                music = extract_music(product) or extract_music(
                    product_info[0] if isinstance(product_info, list) else product_info)
                if music:
                    target['_photo_music'] = music
            return info

    return PhotoMusicInstagramIE()


def save_audio(ydl, music, directory):
    from yt_dlp.networking import Request

    if not music or not image_url(music.get('url')):
        raise PhotoError('MUSIC_UNAVAILABLE')
    request = Request(music['url'], headers={'Referer': 'https://www.instagram.com/'})
    with ydl.urlopen(request) as response:
        length = response.headers.get('Content-Length', '')
        if length.isdigit() and int(length) > MAX_AUDIO_BYTES:
            raise PhotoError('MUSIC_TOO_LARGE')
        size = 0
        with (Path(directory) / 'audio.bin').open('wb') as output:
            while chunk := response.read(64 * 1024):
                size += len(chunk)
                if size > MAX_AUDIO_BYTES:
                    raise PhotoError('MUSIC_TOO_LARGE')
                output.write(chunk)
        if not size:
            raise PhotoError('MUSIC_UNAVAILABLE')
    # Signed CDN addresses and cookies never leave this short-lived process.
    (Path(directory) / 'music.json').write_text(json.dumps(
        {'start': music['start'], 'duration': music['duration']}))


def save_photo(ydl, info, directory, stem='photo'):
    from yt_dlp.networking import Request

    candidates = [t for t in info.get('thumbnails') or () if image_url(t.get('url'))]
    if not candidates and image_url(info.get('thumbnail')):
        candidates = [{'url': info['thumbnail']}]
    if not candidates:
        raise PhotoError('PHOTO_UNAVAILABLE')

    def area(thumbnail):
        return (thumbnail.get('width') or 0) * (thumbnail.get('height') or 0)

    small = [t for t in candidates if 0 < (t.get('width') or 0) <= 1280
             and 0 < (t.get('height') or 0) <= 1280]
    candidate = max(small, key=area) if small else min(candidates, key=area)
    request = Request(candidate['url'], headers={'Referer': 'https://www.instagram.com/'})
    with ydl.urlopen(request) as response:
        length = response.headers.get('Content-Length', '')
        if length.isdigit() and int(length) > MAX_PHOTO_BYTES:
            raise PhotoError('PHOTO_TOO_LARGE')
        chunk = response.read(64 * 1024)
        if chunk.startswith(b'\xff\xd8\xff'):
            extension = 'jpg'
        elif chunk.startswith(b'\x89PNG\r\n\x1a\n'):
            extension = 'png'
        else:
            raise PhotoError('PHOTO_UNAVAILABLE')
        size = 0
        path = Path(directory) / f'{stem}.{extension}'
        with path.open('wb') as output:
            while chunk:
                size += len(chunk)
                if size > MAX_PHOTO_BYTES:
                    raise PhotoError('PHOTO_TOO_LARGE')
                output.write(chunk)
                chunk = response.read(64 * 1024)
    return path


def fetch_album(ydl, info, entries, directory):
    if len(entries) > MAX_ALBUM_ITEMS:
        raise PhotoError('ALBUM_TOO_MANY')
    context = {key: info[key] for key in ('extractor', 'extractor_key', 'webpage_url', 'original_url')
               if key in info}
    items, total = [], 0
    music = info.get('_album_music') or entries[0].get('_photo_music')
    for index, entry in enumerate(entries):
        entry = {**context, **entry}
        stem = f'item-{index:02d}'
        if entry.get('formats') or entry.get('url'):
            ydl.process_ie_result(entry, download=True)
            path = Path(directory) / 'video.mp4'
            if not path.exists() or not 0 < path.stat().st_size <= MAX_BYTES:
                raise PhotoError('ALBUM_UNAVAILABLE')
            path = path.replace(Path(directory) / f'{stem}.mp4')
            kind = 'video'
        else:
            path = save_photo(ydl, entry, directory, stem)
            kind = 'photo'
        total += path.stat().st_size
        if total > MAX_ALBUM_BYTES:
            raise PhotoError('ALBUM_TOO_LARGE')
        items.append({'file': path.name, 'kind': kind})
    status = 'none'
    if music:
        try:
            save_audio(ydl, music, directory)
            status = 'pending'
        except Exception:
            # Optional music must not turn an otherwise available album into a failure.
            # Do not print exception details: they can contain signed media URLs.
            status = 'failed'
            (Path(directory) / 'audio.bin').unlink(missing_ok=True)
    (Path(directory) / 'album.json').write_text(json.dumps({'items': items, 'audio_status': status}))


def fetch(ydl, url, directory, music_video=False):
    # Extract once. Do not scrape the post again just to retrieve a photo.
    info = ydl.extract_info(url, download=False, process=False)
    while info and info.get('_type') in ('playlist', 'multi_video'):
        entries = list(islice(info.get('entries') or (), MAX_ALBUM_ITEMS + 1))
        if not music_video and len(entries) > 1:
            return fetch_album(ydl, info, entries, directory)
        first = next(iter(entries), None)
        # Normally YoutubeDL supplies this context when processing a playlist.
        context = {key: info[key] for key in ('extractor', 'extractor_key', 'webpage_url', 'original_url')
                   if key in info}
        info = {**context, **first} if first else None
    if not info:
        raise PhotoError('PHOTO_UNAVAILABLE')
    if info.get('formats') or info.get('url'):
        if music_video:
            raise PhotoError('MUSIC_UNAVAILABLE')
        ydl.process_ie_result(info, download=True)
    else:
        save_photo(ydl, info, directory)
        music = info.get('_photo_music')
        if music_video:
            save_audio(ydl, music, directory)
        else:
            (Path(directory) / 'photo_music.json').write_text(json.dumps({'available': bool(music)}))


def main():
    from yt_dlp import YoutubeDL
    from yt_dlp.networking.exceptions import HTTPError
    from yt_dlp.utils import DownloadError

    parser = argparse.ArgumentParser()
    parser.add_argument('url')
    parser.add_argument('directory')
    parser.add_argument('--cookies')
    parser.add_argument('--music-video', action='store_true')
    args = parser.parse_args()
    directory = args.directory
    options = {
        'quiet': True, 'noprogress': True, 'cachedir': False,
        'socket_timeout': 20, 'retries': 1, 'extractor_retries': 1,
        'noplaylist': True, 'playlist_items': '1',
        'ignore_no_formats_error': True,
        'format': 'best[ext=mp4][filesize<=?48000000]',
        'format_sort': ['res:720'], 'max_filesize': MAX_BYTES,
        'buffersize': 64 * 1024, 'noresizebuffer': True,
        'concurrent_fragment_downloads': 1, 'fixup': 'never',
        'outtmpl': str(Path(directory) / 'video.%(ext)s'),
        'prefer_system_certs': bool(os.getenv('SSL_CERT_FILE')),
    }
    if args.cookies:
        options['cookiefile'] = args.cookies
    try:
        with YoutubeDL(options, auto_init=False) as ydl:
            ydl.add_info_extractor(instagram_extractor())
            fetch(ydl, args.url, directory, args.music_video)
    except PhotoError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except DownloadError:
        # yt-dlp has already written its diagnostic to the private temporary log.
        return 1
    except HTTPError as exc:
        print(f'HTTP Error {exc.status}', file=sys.stderr)
        return 1
    except Exception as exc:
        print(type(exc).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
