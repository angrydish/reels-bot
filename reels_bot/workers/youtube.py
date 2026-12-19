"""Run the existing yt-dlp CLI options with bounded native HTTP downloads."""
import errno
import sys

from reels_bot.download_limits import DownloadLimitExceeded, limit_worker_files, limited_ytdlp


def main():
    from yt_dlp import parse_options
    from yt_dlp.utils import DownloadError

    try:
        parsed = parse_options()
        with limited_ytdlp(parsed.ydl_opts) as ydl:
            return ydl.download(parsed.urls)
    except DownloadLimitExceeded as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except DownloadError:
        return 1
    except OSError as exc:
        print('DOWNLOAD_TOO_LARGE' if exc.errno == errno.EFBIG else type(exc).__name__, file=sys.stderr)
        return 1


if __name__ == '__main__':
    limit_worker_files()
    raise SystemExit(main())
