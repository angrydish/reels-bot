"""One-shot TikTok video/photo-album extractor; never receives Instagram cookies."""
import argparse
import json
import math
import os
import sys
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests

from reels_bot.core import (TIKTOK_HOSTS, TIKTOK_SHORT_HOSTS, TIKTOK_SHARE_PATTERN, TIKTOK_PHOTO_PATTERN,
                            TIKTOK_VIDEO_PATTERN, normalize_url)
from reels_bot.downloader import (MAX_BYTES, MAX_ALBUM_BYTES, MAX_ALBUM_ITEMS, MAX_AUDIO_BYTES,
                                  MAX_PHOTO_BYTES, TIKTOK_FORMAT, failure_reason)
from reels_bot.download_limits import DownloadLimitExceeded, limit_worker_files, limited_ytdlp

MAX_REDIRECTS = 5


class TikTokError(Exception):
    pass


def post_id(url):
    path = urlsplit(url).path
    match = TIKTOK_VIDEO_PATTERN.fullmatch(path) or TIKTOK_PHOTO_PATTERN.fullmatch(path)
    if match:
        return match[2]
    match = TIKTOK_SHARE_PATTERN.fullmatch(path)
    return match[1] if match else None


def resolve_url(url, session=None):
    canonical = normalize_url(url)
    if not canonical or urlsplit(canonical).hostname not in TIKTOK_HOSTS | TIKTOK_SHORT_HOSTS:
        raise TikTokError('SHORT_LINK_UNAVAILABLE')
    if post_id(canonical):
        return canonical
    if session is None:
        with requests.Session() as client:
            return resolve_url(canonical, client)
    seen = set()
    for _ in range(MAX_REDIRECTS):
        if canonical in seen:
            raise TikTokError('SHORT_LINK_UNAVAILABLE')
        seen.add(canonical)
        # Do not let requests or yt-dlp follow an unchecked redirect to another service.
        with session.head(canonical, allow_redirects=False, timeout=20, stream=True,
                          headers={'User-Agent': 'facebookexternalhit/1.1'},
                          verify=os.getenv('SSL_CERT_FILE') or True) as response:
            response.raise_for_status()
            if response.status_code not in (301, 302, 303, 307, 308):
                raise TikTokError('SHORT_LINK_UNAVAILABLE')
            location = response.headers.get('Location', '')
        if not location:
            raise TikTokError('SHORT_LINK_UNAVAILABLE')
        if not isinstance(location, str) or len(location) > 4096 or any(c in location for c in '\r\n\t'):
            raise TikTokError('UNSAFE_REDIRECT')
        try:
            target = urljoin(canonical, location)
            parts = urlsplit(target)
            if (parts.scheme != 'https' or parts.hostname not in TIKTOK_HOSTS | TIKTOK_SHORT_HOSTS
                    or parts.username or parts.password or parts.port is not None):
                raise TikTokError('UNSAFE_REDIRECT')
        except ValueError:
            raise TikTokError('UNSAFE_REDIRECT') from None
        canonical = normalize_url(target)
        if not canonical:
            if parts.path.startswith(('/login', '/auth', '/passport')):
                raise TikTokError('login required')
            raise TikTokError('SHORT_LINK_UNAVAILABLE')
        if post_id(canonical):
            return canonical
    raise TikTokError('SHORT_LINK_UNAVAILABLE')


def options(directory):
    return {'quiet': True, 'noprogress': True, 'cachedir': False,
            'socket_timeout': 20, 'retries': 1, 'extractor_retries': 1,
            'noplaylist': True, 'playlist_items': '1',
            'format': TIKTOK_FORMAT, 'max_filesize': MAX_BYTES,
            'buffersize': 64 * 1024, 'noresizebuffer': True, 'concurrent_fragment_downloads': 1,
            'fixup': 'never', 'outtmpl': str(Path(directory) / 'video.%(ext)s'),
            'prefer_system_certs': bool(os.getenv('SSL_CERT_FILE'))}


def media_url(url):
    """Only HTTPS TikTok/ByteDance CDN assets supplied by the official extractor."""
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
        return (parts.scheme == 'https' and not parts.username and not parts.password
                and parts.port is None and bool(parts.hostname)
                and any(parts.hostname == host or parts.hostname.endswith('.' + host) for host in (
                    'tiktokcdn.com', 'tiktokcdn-us.com', 'tiktokcdn-eu.com', 'tiktokv.com',
                    'byteoversea.com', 'ibytedtos.com', 'ibyteimg.com', 'byteimg.com')))
    except ValueError:
        return False


def save_asset(ydl, urls, directory, stem, *, audio=False):
    from yt_dlp.networking import Request
    from yt_dlp.networking.exceptions import RequestError

    limit = MAX_AUDIO_BYTES if audio else MAX_PHOTO_BYTES
    failure = 'MUSIC_UNAVAILABLE' if audio else 'PHOTO_UNAVAILABLE'
    if not isinstance(urls, list):
        raise TikTokError(failure)
    last = failure
    candidates = list(dict.fromkeys(url for url in urls[:16] if media_url(url)))[:3]
    for url in candidates:
        path = None
        try:
            with ydl.urlopen(Request(url, headers={'Referer': 'https://www.tiktok.com/'})) as response:
                if not media_url(response.url):
                    raise TikTokError(failure)
                length = response.headers.get('Content-Length', '')
                if length.isdigit() and int(length) > limit:
                    raise TikTokError('MUSIC_TOO_LARGE' if audio else 'PHOTO_TOO_LARGE')
                chunk = response.read(64 * 1024)
                if audio:
                    extension = 'bin'
                elif chunk.startswith(b'\xff\xd8\xff'):
                    extension = 'jpg'
                elif chunk.startswith(b'\x89PNG\r\n\x1a\n'):
                    extension = 'png'
                elif chunk.startswith(b'RIFF') and chunk[8:12] == b'WEBP':
                    extension = 'webp'
                elif chunk[4:8] == b'ftyp' and any(brand in chunk[8:32] for brand in (b'avif', b'avis')):
                    extension = 'avif'
                else:
                    raise TikTokError(failure)
                path, size = Path(directory) / f'{stem}.{extension}', 0
                with path.open('wb') as output:
                    while chunk:
                        size += len(chunk)
                        if size > limit:
                            raise TikTokError('MUSIC_TOO_LARGE' if audio else 'PHOTO_TOO_LARGE')
                        output.write(chunk)
                        chunk = response.read(64 * 1024)
                if not size:
                    raise TikTokError(failure)
            return path
        except (TikTokError, RequestError, OSError) as exc:
            if path:
                path.unlink(missing_ok=True)
            if isinstance(exc, TikTokError):
                last = str(exc)
    raise TikTokError(last)


def fetch_album(ydl, info, directory):
    images = info.get('_tiktok_images')
    if not isinstance(images, list) or not images:
        raise TikTokError('ALBUM_UNAVAILABLE')
    if len(images) > MAX_ALBUM_ITEMS:
        raise TikTokError('ALBUM_TOO_MANY')
    items, total = [], 0
    for index, image in enumerate(images):
        asset = image.get('imageURL') if isinstance(image, dict) else None
        if not isinstance(asset, dict):
            raise TikTokError('PHOTO_UNAVAILABLE')
        # imageURL is the complete image; cover/shareCover are cropped previews.
        path = save_asset(ydl, asset.get('urlList'), directory, f'item-{index:02d}')
        total += path.stat().st_size
        if total > MAX_ALBUM_BYTES:
            raise TikTokError('ALBUM_TOO_LARGE')
        items.append({'file': path.name, 'kind': 'photo'})
    status = 'none'
    music = info.get('_tiktok_music')
    if isinstance(music, dict) and music.get('playUrl'):
        status = 'failed'
        try:
            duration = float(music.get('duration') or 30)
            if not math.isfinite(duration) or duration <= 0:
                raise TikTokError('MUSIC_UNAVAILABLE')
            save_asset(ydl, [music['playUrl']], directory, 'audio', audio=True)
            (Path(directory) / 'music.json').write_text(json.dumps({'start': 0, 'duration': min(duration, 30)}))
            status = 'pending'
        except (TikTokError, OSError, TypeError, ValueError):
            (Path(directory) / 'audio.bin').unlink(missing_ok=True)
    if len(items) == 1:
        path.rename(path.with_name('photo' + path.suffix))
        (Path(directory) / 'photo_music.json').write_text(json.dumps({'available': status != 'none'}))
        return
    (Path(directory) / 'album.json').write_text(json.dumps({'items': items, 'audio_status': status}))


def tiktok_extractor():
    from yt_dlp.extractor.tiktok import TikTokIE as BaseTikTokIE
    from yt_dlp.utils.traversal import traverse_obj

    class TikTokIE(BaseTikTokIE):
        _VALID_URL = BaseTikTokIE._VALID_URL.replace('/video)', '/(?:video|photo))')

        def _extract_web_formats(self, data):
            formats = super()._extract_web_formats(data)
            # yt-dlp estimates dimensions from the quality label and aspect ratio:
            # a 1280x718 stream labelled 720p becomes 1284x720 and fails our cap.
            # Match exact PlayAddr dimensions to each rendition's own CDN URLs.
            sizes = {}
            for addr in traverse_obj(data, ('video', 'bitrateInfo', ..., 'PlayAddr', {dict})):
                width, height = addr.get('Width'), addr.get('Height')
                if not all(type(n) is int and n > 0 for n in (width, height)):
                    continue
                for url in traverse_obj(addr, ('UrlList', ..., {str})):
                    sizes[self._proto_relative_url(url)] = width, height
            for fmt in formats:
                if fmt['url'] in sizes:
                    fmt['width'], fmt['height'] = sizes[fmt['url']]
            return formats

        def _parse_aweme_video_web(self, data, webpage_url, identifier, extract_flat=False):
            post = data.get('imagePost')
            if isinstance(post, dict) and 'images' in post:
                return {'id': str(data.get('id')), '_tiktok_images': post['images'],
                        '_tiktok_music': data.get('music'), 'formats': []}
            return super()._parse_aweme_video_web(data, webpage_url, identifier, extract_flat)

    # The inherited extractor requests the official /video/<same-id> page, which
    # includes imagePost metadata; /photo/<same-id> only serves the app shell.
    return TikTokIE()


def fetch(ydl, canonical, directory=None):
    expected = post_id(canonical)
    if not expected or normalize_url(canonical) != canonical:
        raise TikTokError('SHORT_LINK_UNAVAILABLE')
    info = ydl.extract_info(canonical, download=False, process=False, ie_key='TikTok')
    if (not isinstance(info, dict) or info.get('_type', 'video') != 'video'
            or str(info.get('id')) != expected):
        raise TikTokError('No video formats found')
    if '_tiktok_images' in info:
        if directory is None:
            raise TikTokError('ALBUM_UNAVAILABLE')
        return fetch_album(ydl, info, directory)
    if not info.get('formats') or TIKTOK_PHOTO_PATTERN.fullmatch(urlsplit(canonical).path):
        raise TikTokError('No video formats found')
    return ydl.process_ie_result(info, download=True)


def main():
    from yt_dlp.utils import DownloadError, ExtractorError

    parser = argparse.ArgumentParser()
    parser.add_argument('url')
    parser.add_argument('directory')
    args = parser.parse_args()
    try:
        canonical = resolve_url(args.url)
        with limited_ytdlp(options(args.directory), auto_init=False) as ydl:
            ydl.add_info_extractor(tiktok_extractor())  # No Generic, profiles or live streams.
            fetch(ydl, canonical, args.directory)
    except DownloadLimitExceeded as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except TikTokError as exc:
        print(str(exc), file=sys.stderr)  # Only our fixed diagnostic strings, never response data.
        return 1
    except requests.Timeout:
        print('timed out', file=sys.stderr)
        return 1
    except requests.HTTPError as exc:
        print('HTTP Error ' + str(exc.response.status_code), file=sys.stderr)
        return 1
    except requests.exceptions.SSLError:
        print('certificate verify failed', file=sys.stderr)
        return 1
    except requests.RequestException:
        print('SHORT_LINK_UNAVAILABLE', file=sys.stderr)
        return 1
    except DownloadError:
        return 1  # yt-dlp already wrote its diagnostic to the private temporary log.
    except ExtractorError as exc:
        reason = failure_reason(str(exc))
        message = {'format': 'Requested format is not available', 'no_video_formats': 'No video formats found'}
        print(message.get(reason, 'TikTok extraction failed'), file=sys.stderr)
        return 1
    except Exception as exc:
        print(type(exc).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    limit_worker_files()
    raise SystemExit(main())
