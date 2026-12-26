"""Shared, best-effort file LRU. A locked sparse part reserves its full budget."""
import fcntl
import hashlib
import os
import re
import shutil
from pathlib import Path

MIB = 1024**2


class Disk:
    def __init__(self, path, limit):
        self.root = Path(path)
        self.limit = limit

    @classmethod
    def configured(cls):
        path = os.getenv('VIDIK_CACHE_DIR')
        budget = os.getenv('VIDIK_CACHE_MB') or '200'
        if path and not re.fullmatch('[0-9]{1,4}', budget):
            raise ValueError('VIDIK_CACHE_MB must be 0..9999')
        return cls(path or '.', int(budget)*MIB if path else 0)

    def path(self, file_id):
        return self.root / hashlib.sha256(file_id.encode()).hexdigest()

    def contains(self, file_id, size):
        stream = self.open(file_id, size, touch=False)
        if not stream:
            return False
        stream.close()
        return True

    def open(self, file_id, size, *, touch=True):
        if not self.limit:
            return None
        try:
            stream = self.path(file_id).open('rb')
            try:
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
                if size and os.fstat(stream.fileno()).st_size != size:
                    stream.close()
                    return None
                if touch:
                    os.utime(stream.fileno())
                return stream
            except OSError:
                stream.close()
        except OSError:
            pass
        return None

    def video_digest(self, file_id, size):
        """Only read completed, size-checked entries; indexing isn't a playback."""
        if not size or not 0 < size <= self.limit:
            return None
        try:
            stream = self.open(file_id, size, touch=False)
            if stream:
                with stream:
                    return hashlib.file_digest(stream, 'sha256').digest()
        except OSError:
            pass
        return None

    def reserve(self, file_id=None, size=0):
        """With no file requested, only reconcile the budget after a restart."""
        if file_id is not None and (not size or not 0 < size <= self.limit):
            return None
        path = self.path(file_id) if file_id is not None else None
        part = path.with_suffix('.part') if path else None
        try:
            with (self.root / '.lock').open('a') as lock:
                if os.fstat(lock.fileno()).st_uid == os.geteuid():
                    os.fchmod(lock.fileno(), 0o660)
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if path and path.exists():
                    if path.is_symlink() or path.stat().st_size == size or not self.remove_idle(path):
                        return None
                entries = []
                used = pending = 0
                for entry in self.root.iterdir():
                    if not re.fullmatch(r'[a-f0-9]{64}(\.part)?', entry.name) or entry.is_symlink():
                        continue
                    stat = entry.stat()
                    if entry.suffix == '.part':
                        if self.remove_idle(entry):
                            continue
                        pending += max(0, stat.st_size - stat.st_blocks * 512)
                    else:
                        entries.append((stat.st_mtime_ns, entry, stat.st_size))
                    used += stat.st_size
                if part and (part.exists() or path.exists() or shutil.disk_usage(self.root).free < pending + size + 256*MIB):
                    return None
                for _, entry, length in sorted(entries):
                    if used + size <= self.limit:
                        break
                    if self.remove_idle(entry):
                        used -= length
                if not part or used + size > self.limit:
                    return None
                stream = part.open('xb')
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX)
                    os.fchmod(stream.fileno(), 0o660)
                    stream.truncate(size)
                    return Writer(stream, path, size)
                except OSError:
                    stream.close()
                    part.unlink(missing_ok=True)
        except OSError:
            pass
        return None

    @staticmethod
    def remove_idle(path):
        try:
            with path.open('rb') as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                path.unlink()
                return True
        except OSError:
            return False


class Writer:
    def __init__(self, stream, path, size):
        self.stream, self.path, self.size = stream, path, size

    def write(self, data):
        if self.stream.closed:
            return
        try:
            if self.stream.tell()+len(data) > self.size:
                self.close()
                return
            self.stream.write(data)
            if self.stream.tell() == self.size:
                self.stream.flush()
                os.replace(self.stream.name, self.path)
                self.stream.close()
        except OSError:
            self.close()

    def close(self):
        if not self.stream.closed:
            try:
                Path(self.stream.name).unlink(missing_ok=True)
            except OSError:
                pass
            try:
                self.stream.close()
            except OSError:
                pass


def seed_video(file_id, size, path, *, cache=True, digest=False):
    """Hash a local upload in the same pass as the optional LRU copy."""
    writer = None
    try:
        length = path.stat().st_size
        if not length or (size and length != size):
            return
        if cache and file_id and size:
            try:
                writer = Disk.configured().reserve(file_id, size)
            except ValueError:
                pass
        if not writer and not digest:
            return
        sha = hashlib.sha256() if digest else None
        with path.open('rb') as src:
            while chunk := src.read(65536):
                if sha:
                    sha.update(chunk)
                if writer:
                    writer.write(chunk)
                    if writer.stream.closed and not sha:
                        break
            if sha and src.tell() == length:
                return sha.digest()
    except OSError:
        pass
    finally:
        if writer:
            writer.close()
