"""Reclaim only abandoned download directories created by this bot."""
import fcntl
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def workspace():
    with tempfile.TemporaryDirectory(prefix='vidik-job-') as name:
        marker_path = Path(name) / '.active'
        with (Path(name) / '.new').open('xb') as marker:
            fcntl.flock(marker, fcntl.LOCK_EX)
            os.rename(marker.name, marker_path)
            yield name
            marker_path.unlink(missing_ok=True)


def reclaim(root=None):
    for path in Path(root or tempfile.gettempdir()).glob('vidik-job-*'):
        try:
            info = path.lstat()
            marker = path / '.active'
            if (path.is_symlink() or info.st_uid != os.geteuid() or info.st_mode & 0o077
                    or marker.is_symlink() or not marker.is_file()):
                continue
            with marker.open('rb') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                shutil.rmtree(path)
        except OSError:
            continue
