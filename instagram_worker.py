"""Одноразовый процесс yt-dlp: видео, фото и необязательные исходники музыки."""
import argparse
import json
import math
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

from downloader import MAX_AUDIO_BYTES, MAX_BYTES, MAX_PHOTO_BYTES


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


def save_photo(ydl, info, directory):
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
        with (Path(directory) / f'photo.{extension}').open('wb') as output:
            while chunk:
                size += len(chunk)
                if size > MAX_PHOTO_BYTES:
                    raise PhotoError('PHOTO_TOO_LARGE')
                output.write(chunk)
                chunk = response.read(64 * 1024)


def fetch(ydl, url, directory, music_video=False):
    # Extract once. Do not scrape the post again just to retrieve a photo.
    info = ydl.extract_info(url, download=False, process=False)
    while info and info.get('_type') in ('playlist', 'multi_video'):
        first = next(iter(info.get('entries') or ()), None)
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
