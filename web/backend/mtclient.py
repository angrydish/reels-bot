"""Lazy in-memory bot session, independent in each container."""
import asyncio
import logging
import time


class MTClient:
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
