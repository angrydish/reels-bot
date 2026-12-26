"""Prepare shared mounts for Mini App when launched via the checkout's compose.yaml."""
import os
from pathlib import Path


def main():
    if not os.getenv('VIDIK_CHAT_IDS', '').strip():
        raise SystemExit('Set VIDIK_CHAT_IDS for Mini App')
    if os.getenv('DATABASE_PATH', 'data/bot.sqlite3') not in ('data/bot.sqlite3', '/app/data/bot.sqlite3'):
        raise SystemExit('Mini App requires data/bot.sqlite3')
    gid = os.getegid()
    data = Path('/app/data')
    os.umask(0o007)
    # SQLite creates new databases as 0644 and copies that mode to WAL/SHM.
    # Create the empty file first so the Web group can also write.
    database = data / 'bot.sqlite3'
    if not database.exists() and not database.is_symlink():
        database.touch(mode=0o660, exist_ok=False)
    for path in (data, Path('/cache'), *(data / ('bot.sqlite3'+s) for s in ('', '-wal', '-shm'))):
        if path.is_symlink():
            raise SystemExit('Refusing symlinked storage')
        if not path.exists():
            continue
        if path.stat().st_uid == os.geteuid():
            os.chown(path, -1, gid)
            path.chmod(0o2770 if path.is_dir() else 0o660)
        elif not os.access(path, os.R_OK | os.W_OK):
            raise SystemExit('Check shared storage permissions')
    token = Path('/shared/bot_token.tmp')
    token.write_text(os.environ['BOT_TOKEN'].strip())
    token.chmod(0o440)
    token.replace('/shared/bot_token')
    os.execvp('python', ['python', '-m', 'reels_bot'])


if __name__ == '__main__':
    main()
