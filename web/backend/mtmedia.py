"""Optional read-only MTProto media transport using the same bot identity."""
import time
from contextlib import aclosing

from disk import MIB
from mtclient import MTClient


class MTMedia(MTClient):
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
