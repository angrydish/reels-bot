"""Public VK-hosted video only; isolated, bounded, and without session cookies."""
import re
import os
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from reels_bot.download_limits import DownloadLimitExceeded, limit_worker_files, limited_ytdlp
from reels_bot.downloader import MAX_BYTES

VK_HOSTS = {'vk.com', 'm.vk.com', 'vk.ru', 'm.vk.ru', 'vkvideo.ru', 'm.vkvideo.ru'}
VK_PATH = re.compile(r'/(?:video|clip)(-?[1-9]\d{0,18})_([1-9]\d{0,18})/?$')


def normalize_vk(raw):
    if not isinstance(raw, str) or len(raw) > 4096:
        return None
    try:
        parts = urlsplit(raw.rstrip('.,!?;:)]}'))
        if (parts.scheme != 'https' or parts.hostname not in VK_HOSTS or parts.port is not None
                or parts.username or parts.password):
            return None
        path = parts.path
        if not VK_PATH.fullmatch(path):
            embedded = parse_qs(parts.query).get('z', [''])[0].split('/')[0]
            path = '/' + embedded
        match = VK_PATH.fullmatch(path)
        if match:
            return f'https://vk.com/video{match[1]}_{match[2]}'
    except ValueError:
        pass
    return None


def fetch(ydl, url):
    canonical = normalize_vk(url)
    if not canonical:
        raise ValueError('VK_UNSUPPORTED')
    info = ydl.extract_info(canonical, download=False, process=False, ie_key='VK')
    identifier = canonical.split('/video')[1]
    if (not isinstance(info, dict) or info.get('_type', 'video') != 'video'
            or str(info.get('id')) != identifier or info.get('is_live') or not info.get('formats')):
        raise ValueError('VK_UNSUPPORTED')
    return ydl.process_ie_result(info, download=True)


def options(directory):
    return {'quiet': True, 'noprogress': True, 'cachedir': False, 'noplaylist': True,
               'prefer_system_certs': bool(os.getenv('SSL_CERT_FILE')),
               'socket_timeout': 20, 'retries': 1, 'extractor_retries': 1, 'fixup': 'never',
               # VK labels url720 as height=720 even for a 720x1280 clip.
               # Choose at most this rendition, then verify both real dimensions.
               'format': 'best[ext=mp4][protocol=https][height<=720][filesize<=?48000000]',
               'max_filesize': MAX_BYTES, 'outtmpl': str(Path(directory) / 'video.%(ext)s')}


def main():
    from yt_dlp.extractor.vk import VKIE
    from yt_dlp.utils import DownloadError

    if len(sys.argv) != 3:
        return 2
    try:
        with limited_ytdlp(options(sys.argv[2]), auto_init=False) as ydl:
            ydl.add_info_extractor(VKIE())  # No Generic, external videos, playlists or authentication.
            fetch(ydl, sys.argv[1])
    except DownloadLimitExceeded as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except DownloadError:
        return 1
    except Exception:
        print('VK_UNAVAILABLE', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    limit_worker_files()
    raise SystemExit(main())
