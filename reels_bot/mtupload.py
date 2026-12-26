"""Stage a large MP4 in Telegram without sending a chat message."""
import asyncio
import json
import logging
import math
import os
import re
import time

from reels_bot.download_limits import MAX_LARGE_VIDEO_BYTES, MAX_MEDIA_BYTES
from reels_bot.downloader import DownloadError, read_tail, run_process
from web.backend.mtclient import MTClient

LOG = logging.getLogger(__name__)


async def video_info(path):
    probe = path.with_suffix('.json')
    with probe.open('wb') as output:
        code = await run_process([
            'ffprobe', '-v', 'error', '-max_alloc', '33554432', '-protocol_whitelist', 'file',
            '-threads', '1', '-f', 'mov', '-select_streams', 'v:0',
            '-show_entries', 'stream=codec_name,width,height:format=duration', '-of', 'json', str(path),
        ], path.with_suffix('.probe.log'), 10, 'FFprobe', stdout=output, large_video=True)
    try:
        data = json.loads(read_tail(probe, 4096))
        video = data['streams'][0]
        width, height = video['width'], video['height']
        duration = float(data['format']['duration'])
        if (code or video['codec_name'] != 'h264' or not 0 < width <= 8192 or not 0 < height <= 8192
                or not math.isfinite(duration) or duration <= 0):
            raise ValueError
        return width, height, duration
    except (ValueError, KeyError, TypeError, IndexError):
        raise DownloadError('Не удалось получить подходящее видео H.264. Исходное сообщение не удалено.') from None


async def thumbnail(path):
    image = path.with_suffix('.jpg')
    try:
        code = await run_process([
            'ffmpeg', '-v', 'error', '-nostdin', '-max_alloc', '33554432', '-protocol_whitelist', 'file',
            '-threads', '1', '-max_pixels', '8500000', '-f', 'mov', '-i', str(path), '-map', '0:v:0',
            '-filter_threads', '1', '-frames:v', '1', '-vf', 'scale=320:320:force_original_aspect_ratio=decrease',
            '-threads', '1', '-q:v', '5', str(image),
        ], path.with_suffix('.thumb.log'), 10, 'FFmpeg', large_video=True)
        if not code and 0 < image.stat().st_size < 200_000:
            return image
    except OSError:
        pass
    return None


class MTUpload(MTClient):
    async def check_messages(self, chat, ids):
        """Only an explicit MessageEmpty is evidence; ignore omitted IDs."""
        from pyrogram import raw, utils
        from pyrogram.errors import FloodWait

        try:
            client = await self.connect()
            peer = await client.resolve_peer(chat)
            messages = [raw.types.InputMessageID(id=mid) for mid in ids]
            if isinstance(peer, raw.types.InputPeerChannel):
                channel = raw.types.InputChannel(channel_id=peer.channel_id, access_hash=peer.access_hash)
                query = raw.functions.channels.GetMessages(channel=channel, id=messages)
            elif isinstance(peer, raw.types.InputPeerChat):
                query = raw.functions.messages.GetMessages(id=messages)
            else:
                raise ValueError('Expected a group')
            result = await client.invoke(query)
            return {m.id: isinstance(m, raw.types.MessageEmpty) for m in result.messages
                    if m.id in ids and (m.peer_id is None or utils.get_peer_id(m.peer_id) == chat)}
        except FloodWait as exc:
            self.resume_at = time.monotonic() + exc.value
            raise

    @classmethod
    def configured(cls, token):
        api_id = os.getenv('VIDIK_API_ID', '').strip()
        api_hash = os.getenv('VIDIK_API_HASH', '').strip()
        if re.fullmatch('[1-9][0-9]{0,9}', api_id) and re.fullmatch('[a-fA-F0-9]{32}', api_hash):
            return cls(token, int(api_id), api_hash)
        if api_id or api_hash:
            LOG.warning('Invalid MTProto configuration; Instagram limit is 48 MB')
        return None

    async def upload(self, path):
        if path.is_symlink() or not MAX_MEDIA_BYTES < path.stat().st_size <= MAX_LARGE_VIDEO_BYTES:
            raise DownloadError('Недопустимый размер видео. Исходное сообщение не удалено.')
        width, height, duration = await video_info(path)
        image = await thumbnail(path)
        try:
            return await asyncio.wait_for(self.stage(path, width, height, duration, image), 300)
        except Exception as exc:
            LOG.warning('MTProto upload failed: %s', type(exc).__name__)
            raise DownloadError('Не удалось загрузить большой ролик в Telegram. '
                                'Исходное сообщение не удалено.') from None

    async def stage(self, path, width, height, duration, image):
        from pyrogram import raw
        from pyrogram.errors import FloodWait
        from pyrogram.file_id import FileId, FileType

        try:
            client = await self.connect()
            # Pyrofork reads 512 KiB parts with a bounded queue. Strip local paths.
            file = await client.save_file(path)
            if not file:
                raise RuntimeError('Incomplete upload')
            file.name = 'video.mp4'
            thumb = await client.save_file(image) if image else None
            if thumb:
                thumb.name = 'cover.jpg'
            media = raw.types.InputMediaUploadedDocument(
                file=file, thumb=thumb, mime_type='video/mp4',
                attributes=[raw.types.DocumentAttributeVideo(
                    duration=duration, w=width, h=height, supports_streaming=True),
                    raw.types.DocumentAttributeFilename(file_name=file.name)])
            # InputPeerEmpty is rejected by Telegram for this bot. UploadMedia
            # with Self associates the file with the bot, without posting it.
            result = await client.invoke(raw.functions.messages.UploadMedia(
                peer=raw.types.InputPeerSelf(), media=media))
            doc = result.document
            if (doc.size != path.stat().st_size or doc.mime_type != 'video/mp4'
                    or not any(isinstance(a, raw.types.DocumentAttributeVideo) for a in doc.attributes)):
                raise ValueError('Invalid video document')
            return FileId(file_type=FileType.VIDEO, dc_id=doc.dc_id, media_id=doc.id,
                          access_hash=doc.access_hash, file_reference=doc.file_reference).encode()
        except FloodWait as exc:
            self.resume_at = time.monotonic() + exc.value
            raise
