"""Read-only, operator-run Range probe. Run in the bot container via stdin.

Never starts a listener. Prints aggregate timings only, not URLs or file IDs.
"""
import asyncio
import logging
import os
from pathlib import Path
import sqlite3
import time

import httpx
from telegram import Bot
from telegram.error import BadRequest


async def probe():
    path = Path(os.getenv('DATABASE_PATH') or 'data/bot.sqlite3').resolve()
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
    try:
        rows = db.execute("SELECT file_id FROM media_cache WHERE kind='video' "
                          "ORDER BY used_at DESC LIMIT 5").fetchall()
    finally:
        db.close()
    async with Bot(os.environ['BOT_TOKEN'].strip()) as bot, httpx.AsyncClient(timeout=10) as client:
        for (file_id,) in rows:
            try:
                file = await bot.get_file(file_id)
            except BadRequest:
                continue
            size = file.file_size
            if not size or not file.file_path or size < 262144:
                continue
            for start in (0, size // 2):
                begin = time.monotonic()
                async with client.stream('GET', file.file_path, headers={
                    'Range': f'bytes={start}-', 'Accept-Encoding': 'identity',
                }) as response:
                    if (response.status_code != 206 or
                            response.headers.get('content-range') != f'bytes {start}-{size-1}/{size}'):
                        raise ValueError('Unexpected range')
                    chunk = await anext(response.aiter_bytes(65536))
                    if len(chunk) != 65536:
                        raise ValueError('Unexpected chunk length')
                    elapsed = time.monotonic() - begin
                print(f'206: first 64 KiB in {elapsed*1000:.0f} ms; closed={response.is_closed}')
            return
    raise SystemExit('No suitable cached file')


if __name__ == '__main__':
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(probe())
    except Exception as error:
        raise SystemExit(type(error).__name__) from None
