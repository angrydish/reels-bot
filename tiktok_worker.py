"""One-shot, video-only TikTok extractor; never receives Instagram session cookies."""
import argparse
import os
import sys
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests

from core import (TIKTOK_HOSTS, TIKTOK_SHORT_HOSTS, TIKTOK_SHARE_PATTERN,
                  TIKTOK_VIDEO_PATTERN, normalize_url)
from downloader import MAX_BYTES, TIKTOK_FORMAT, failure_reason
from download_limits import DownloadLimitExceeded, limit_worker_files, limited_ytdlp

MAX_REDIRECTS = 5


class TikTokError(Exception):
    pass


def video_id(url):
    path = urlsplit(url).path
    match = TIKTOK_VIDEO_PATTERN.fullmatch(path)
    if match:
        return match[2]
    match = TIKTOK_SHARE_PATTERN.fullmatch(path)
    return match[1] if match else None


def resolve_url(url, session=None):
    canonical = normalize_url(url)
    if not canonical or urlsplit(canonical).hostname not in TIKTOK_HOSTS | TIKTOK_SHORT_HOSTS:
        raise TikTokError('SHORT_LINK_UNAVAILABLE')
    if video_id(canonical):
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
            if '/photo/' in parts.path:
                raise TikTokError('No video formats found')
            raise TikTokError('SHORT_LINK_UNAVAILABLE')
        if video_id(canonical):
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


def fetch(ydl, canonical):
    expected = video_id(canonical)
    if not expected or normalize_url(canonical) != canonical:
        raise TikTokError('SHORT_LINK_UNAVAILABLE')
    info = ydl.extract_info(canonical, download=False, process=False, ie_key='TikTok')
    if (not isinstance(info, dict) or info.get('_type', 'video') != 'video'
            or str(info.get('id')) != expected or not info.get('formats')):
        raise TikTokError('No video formats found')
    return ydl.process_ie_result(info, download=True)


def main():
    from yt_dlp.extractor.tiktok import TikTokIE
    from yt_dlp.utils import DownloadError, ExtractorError

    parser = argparse.ArgumentParser()
    parser.add_argument('url')
    parser.add_argument('directory')
    args = parser.parse_args()
    try:
        canonical = resolve_url(args.url)
        with limited_ytdlp(options(args.directory), auto_init=False) as ydl:
            ydl.add_info_extractor(TikTokIE())  # No Generic, playlists, profiles or live streams.
            fetch(ydl, canonical)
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
