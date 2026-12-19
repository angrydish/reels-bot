"""Optional read-only MTProto media transport using the same bot identity."""
import asyncio
import logging
import time
from contextlib import aclosing

from disk import MIB


class MTMedia:
    def __init__(self, token, api_id, api_hash):
        self.token, self.api_id, self.api_hash = token, api_id, api_hash
        self.client = None
        self.lock = asyncio.Lock()
        self.resume_at = 0

    async def connect(self):
        async with self.lock:
            if time.monotonic() < self.resume_at:
                raise RuntimeError('MTProto cooldown')
            if self.client is None:
                from pyrogram import Client
                logging.getLogger('pyrogram').setLevel(logging.CRITICAL)
                client = Client('vidik', api_id=self.api_id, api_hash=self.api_hash,
                                bot_token=self.token, in_memory=True, no_updates=True,
                                workers=1, max_concurrent_transmissions=4, sleep_threshold=0)
                try:
                    await client.start()
                except BaseException:
                    self.resume_at = time.monotonic()+60
                    if client.is_connected:
                        await client.disconnect()
                    raise
                self.client = client
            return self.client

    async def close(self):
        if self.client:
            await self.client.stop()

    async def resolve(self, file_id, origin):
        client = await self.connect()
        from pyrogram.errors import FloodWait, RPCError
        from pyrogram.file_id import FileId
        try:
            # Old file references expire. Refresh from the indexed message only
            # if it still contains the very same Telegram document.
            if origin:
                try:
                    message = await client.get_messages(*origin, replies=0)
                    media = next((getattr(message, attr, None) for attr in ('video','document','audio','animation')
                                  if getattr(message, attr, None)), None)
                    if media and FileId.decode(media.file_id).media_id == FileId.decode(file_id).media_id:
                        return media.file_id, media.file_size
                except FloodWait:
                    raise
                except RPCError:
                    pass
            return file_id, None
        except FloodWait as exc:
            self.resume_at = time.monotonic()+exc.value
            raise

    async def chunks(self, file_id, start, end):
        client = await self.connect()
        from pyrogram.errors import FloodWait
        try:
            offset, skip = divmod(start, MIB)
            remaining = end-start+1
            source = client.stream_media(file_id, offset=offset, limit=end//MIB-offset+1)
            async with aclosing(source):
                async for block in source:
                    data = block[skip:skip+remaining]
                    skip = 0
                    remaining -= len(data)
                    for pos in range(0, len(data), 65536):
                        yield data[pos:pos+65536]
                    if not remaining:
                        return
            raise RuntimeError('Incomplete Telegram download')
        except FloodWait as exc:
            self.resume_at = time.monotonic()+exc.value
            raise
