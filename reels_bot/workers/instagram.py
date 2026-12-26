"""Одноразовый процесс yt-dlp: видео, фото и необязательные исходники музыки."""
import argparse
import json
import math
import os
import sys
from itertools import islice
from pathlib import Path
from urllib.parse import urlsplit

from reels_bot.core import normalize_url
from reels_bot.download_limits import (LARGE_TRANSFER_BYTES, MAX_LARGE_VIDEO_BYTES, DownloadLimitExceeded,
                                       TransferBudget, limit_worker_files, limited_ytdlp)
from reels_bot.downloader import (MAX_ALBUM_BYTES, MAX_ALBUM_ITEMS, MAX_AUDIO_BYTES, MAX_BYTES,
                                  MAX_PHOTO_BYTES, failure_reason)


class PhotoError(Exception):
    pass


def image_url(url):
    """Only accept image URLs supplied by Instagram's own CDN."""
    if not isinstance(url, str):
        return False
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


def photo_candidates(info):
    """Instagram exposes images in both API-v1 and GraphQL shapes."""
    candidates, seen = [], set()

    def dimension(value):
        try:
            number = int(value)
            return number if 0 < number <= 100000 else 0
        except (ValueError, TypeError, OverflowError):
            return 0

    def add(url, width=0, height=0):
        if len(candidates) < 32 and image_url(url) and url not in seen:
            seen.add(url)
            candidates.append({'url': url, 'width': dimension(width), 'height': dimension(height)})

    for key in ('thumbnails', 'display_resources', 'thumbnail_resources'):
        values = info.get(key)
        if isinstance(values, list):
            for value in values[:32]:
                if isinstance(value, dict):
                    add(value.get('url') or value.get('src'),
                        value.get('width') or value.get('config_width'),
                        value.get('height') or value.get('config_height'))
    values = nested(info, 'image_versions2', 'candidates')
    if isinstance(values, list):
        for value in values[:32]:
            if isinstance(value, dict):
                add(value.get('url'), value.get('width'), value.get('height'))
    for key in ('display_url', 'display_src', 'thumbnail_src', 'thumbnail'):
        add(info.get(key), nested(info, 'dimensions', 'width'), nested(info, 'dimensions', 'height'))
    return candidates


def photo_dimensions(info, candidates):
    """Keep original geometry: Instagram also supplies cropped square previews."""
    for dimensions in (info.get('_photo_dimensions'),
                       {'width': info.get('original_width'), 'height': info.get('original_height')},
                       info.get('dimensions')):
        if isinstance(dimensions, dict):
            try:
                width, height = int(dimensions['width']), int(dimensions['height'])
                if 0 < width <= 100000 and 0 < height <= 100000:
                    return {'width': width, 'height': height}
            except (KeyError, TypeError, ValueError, OverflowError):
                pass
    # Prefer explicit display/original resources over generic thumbnails when
    # geometry is missing. No CDN URL rewriting or guessed crop parameters.
    originals = photo_candidates({key: info[key] for key in (
        'image_versions2', 'display_resources', 'display_url', 'display_src') if key in info})
    known = [item for item in originals or candidates if item['width'] and item['height']]
    largest = max(known, key=lambda item: item['width'] * item['height'], default=None)
    return {key: largest[key] for key in ('width', 'height')} if largest else None


def normalize_product(product, children=True):
    """Adapt GraphImage/GraphSidecar results without losing the carousel or video type."""
    result = dict(product)
    if not result.get('pk') and str(result.get('id', '')).isdigit():
        result['pk'] = result['id']
    is_video = (result.get('is_video') is True or result.get('media_type') == 2
                or result.get('__typename') in ('GraphVideo', 'XDTGraphVideo'))
    if is_video and not result.get('video_versions') and image_url(result.get('video_url')):
        result['video_versions'] = [{'url': result['video_url'],
            'width': nested(result, 'dimensions', 'width'), 'height': nested(result, 'dimensions', 'height')}]
    if children:
        media = result.get('carousel_media')
        if not media:
            edges = nested(result, 'edge_sidecar_to_children', 'edges')
            if isinstance(edges, list):
                if any(not isinstance(edge, dict) for edge in edges[:MAX_ALBUM_ITEMS + 1]):
                    raise PhotoError('ALBUM_UNAVAILABLE')
                media = [edge.get('node') for edge in edges[:MAX_ALBUM_ITEMS + 1]]
                count = nested(result, 'edge_sidecar_to_children', 'count')
                if isinstance(count, int) and count > len(edges):
                    raise PhotoError('ALBUM_UNAVAILABLE')
        if media:
            count = result.get('carousel_media_count')
            if (not isinstance(media, list) or len(media) < 2
                    or isinstance(count, int) and count > len(media)
                    or not all(isinstance(item, dict) for item in media[:MAX_ALBUM_ITEMS + 1])):
                raise PhotoError('ALBUM_UNAVAILABLE')
            result['carousel_media'] = [normalize_product(item, children=False)
                                       for item in media[:MAX_ALBUM_ITEMS + 1]]
        elif result.get('__typename') in ('GraphSidecar', 'XDTGraphSidecar') or result.get('media_type') == 8:
            raise PhotoError('ALBUM_UNAVAILABLE')
    return result


def public_photo_info(ydl, url):
    """Last resort: bounded OpenGraph metadata of this exact post, never a login/avatar page."""
    from html.parser import HTMLParser
    from yt_dlp.networking import Request

    canonical = normalize_url(url)
    if not canonical or not canonical.startswith('https://www.instagram.com/'):
        raise PhotoError('PHOTO_UNAVAILABLE')

    class Metadata(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.values = {}

        def handle_starttag(self, tag, attrs):
            if tag == 'meta':
                attrs = dict(attrs)
                key = attrs.get('property') or attrs.get('name')
                if key in ('og:url', 'og:image', 'og:image:secure_url', 'og:video', 'og:video:url'):
                    self.values[key] = attrs.get('content') or ''

    with ydl.urlopen(Request(canonical, headers={'Accept': 'text/html'})) as response:
        if normalize_url(response.url) != canonical:
            raise PhotoError('PHOTO_UNAVAILABLE')
        body, total = [], 0
        while chunk := response.read(64 * 1024):
            total += len(chunk)
            if total > 2_000_000:
                raise PhotoError('PHOTO_UNAVAILABLE')
            body.append(chunk)
    parser = Metadata()
    parser.feed(b''.join(body).decode('utf-8', errors='replace'))
    values = parser.values
    image = values.get('og:image:secure_url') or values.get('og:image')
    if (normalize_url(values.get('og:url', '')) != canonical or values.get('og:video')
            or values.get('og:video:url') or not image_url(image)):
        raise PhotoError('PHOTO_UNAVAILABLE')
    return {'formats': [], 'thumbnail': image}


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
        def _extract_product_media(self, product_media):
            info = super()._extract_product_media(product_media)
            if (product_media.get('is_video') or product_media.get('media_type') == 2 or
                    product_media.get('__typename') in ('GraphVideo', 'XDTGraphVideo')):
                if not info.get('formats') and not info.get('url'):
                    raise PhotoError('No video formats found')
            info['thumbnails'] = photo_candidates({**product_media, 'thumbnails': info.get('thumbnails') or []})
            info['_photo_dimensions'] = photo_dimensions(product_media, info['thumbnails'])
            return info

        def _extract_product(self, product_info, *args, **kwargs):
            product_info = normalize_product(product_info[0] if isinstance(product_info, list) else product_info)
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
    from yt_dlp.networking.exceptions import RequestError

    candidates = photo_candidates(info)
    if not candidates:
        raise PhotoError('PHOTO_UNAVAILABLE')
    dimensions = photo_dimensions(info, candidates)
    if dimensions:
        ratio = dimensions['width'] / dimensions['height']
        # One percent tolerates rounding in resized CDN variants, not a square
        # crop of a landscape/portrait original. Never silently fall back to it.
        candidates = [item for item in candidates if not item['width'] or not item['height']
                      or abs(item['width'] / item['height'] / ratio - 1) <= 0.01]

    def rank(thumbnail):
        width, height = thumbnail['width'], thumbnail['height']
        area = width * height
        return (0, -area) if 0 < width <= 1280 and 0 < height <= 1280 else (1, area or float('inf'))

    last = PhotoError('PHOTO_UNAVAILABLE')
    for candidate in sorted(candidates, key=rank)[:3]:
        path = None
        request = Request(candidate['url'], headers={'Referer': 'https://www.instagram.com/',
            'Accept': 'image/jpeg,image/png;q=0.9,image/webp;q=0.5,image/avif;q=0.3'})
        try:
            with ydl.urlopen(request) as response:
                length = response.headers.get('Content-Length', '')
                if length.isdigit() and int(length) > MAX_PHOTO_BYTES:
                    raise PhotoError('PHOTO_TOO_LARGE')
                chunk = response.read(64 * 1024)
                if chunk.startswith(b'\xff\xd8\xff'):
                    extension = 'jpg'
                elif chunk.startswith(b'\x89PNG\r\n\x1a\n'):
                    extension = 'png'
                elif chunk.startswith(b'RIFF') and chunk[8:12] == b'WEBP':
                    extension = 'webp'
                elif chunk[4:8] == b'ftyp' and any(brand in chunk[8:32] for brand in (b'avif', b'avis')):
                    extension = 'avif'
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
        except (PhotoError, RequestError, OSError) as exc:
            if path:
                path.unlink(missing_ok=True)
            last = exc
    raise last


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


def fetch(ydl, url, directory, music_video=False, *, budget=None, large_video=False):
    from yt_dlp.utils import DownloadError

    # Extract once. Do not scrape the post again just to retrieve a photo.
    try:
        info = ydl.extract_info(url, download=False, process=False)
    except DownloadError as exc:
        if failure_reason(str(exc)) != 'no_video_formats':
            raise
        info = public_photo_info(ydl, url)
    while info and info.get('_type') in ('playlist', 'multi_video'):
        entries = list(islice(info.get('entries') or (), MAX_ALBUM_ITEMS + 1))
        if not all(isinstance(entry, dict) for entry in entries):
            raise PhotoError('ALBUM_UNAVAILABLE')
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
        # Only a single video can use MTProto. Keep the original counters,
        # including bytes already spent on extraction.
        if budget is not None:
            budget.check_length = True
            if large_video:
                budget.file_limit = MAX_LARGE_VIDEO_BYTES
                budget.total_limit = LARGE_TRANSFER_BYTES
                ydl.params['max_filesize'] = budget.file_limit
                ydl.format_selector = ydl.build_format_selector(f'best[ext=mp4][filesize<=?{budget.file_limit}]')
            ready = [f for f in info.get('formats') or [info] if f.get('ext') == 'mp4'
                     and f.get('vcodec') != 'none' and f.get('acodec') != 'none']
            if ready and all((f.get('filesize') or 0) > budget.file_limit for f in ready):
                budget.fail('DOWNLOAD_TOO_LARGE')
        ydl.process_ie_result(info, download=True)
    else:
        if not photo_candidates(info):
            info = {**info, **public_photo_info(ydl, url)}
        save_photo(ydl, info, directory)
        music = info.get('_photo_music')
        if music_video:
            save_audio(ydl, music, directory)
        else:
            (Path(directory) / 'photo_music.json').write_text(json.dumps({'available': bool(music)}))


def main(*, worker=False):
    from yt_dlp.networking.exceptions import HTTPError
    from yt_dlp.utils import DownloadError

    parser = argparse.ArgumentParser()
    parser.add_argument('url')
    parser.add_argument('directory')
    parser.add_argument('--cookies')
    parser.add_argument('--music-video', action='store_true')
    parser.add_argument('--large-video', action='store_true')
    args = parser.parse_args()
    if worker:
        limit_worker_files(large_video=args.large_video)
    directory = args.directory
    options = {
        'quiet': True, 'noprogress': True, 'cachedir': False,
        'socket_timeout': 20, 'retries': 1, 'extractor_retries': 1,
        'noplaylist': True, 'playlist_items': '1',
        'ignore_no_formats_error': True,
        'format': f'best[ext=mp4][filesize<=?{MAX_BYTES}]',
        'format_sort': ['res:720'], 'max_filesize': MAX_BYTES,
        'buffersize': 64 * 1024, 'noresizebuffer': True,
        'concurrent_fragment_downloads': 1, 'fixup': 'never',
        'outtmpl': str(Path(directory) / 'video.%(ext)s'),
        'prefer_system_certs': bool(os.getenv('SSL_CERT_FILE')),
    }
    if args.cookies:
        options['cookiefile'] = args.cookies
    try:
        budget = TransferBudget()
        with limited_ytdlp(options, auto_init=False, budget=budget) as ydl:
            ydl.add_info_extractor(instagram_extractor())
            fetch(ydl, args.url, directory, args.music_video, budget=budget, large_video=args.large_video)
    except DownloadLimitExceeded as exc:
        print(str(exc), file=sys.stderr)
        return 1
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
    raise SystemExit(main(worker=True))
