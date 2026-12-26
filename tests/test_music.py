import asyncio
import io
import json
import shutil
import struct
import subprocess
import tempfile
import unittest
import wave
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from reels_bot.downloader import DownloadError, RenderTimeout, download, photo_has_music, render_files, render_music
from reels_bot.workers.instagram import PhotoError, extract_music, fetch, instagram_extractor, save_audio, save_photo

URL = 'https://www.instagram.com/p/DfIAJ0tCJcF/'
IMAGE = 'https://scontent.cdninstagram.com/photo.jpg'
AUDIO = 'https://scontent.cdninstagram.com/audio.m4a?secret=signature'


def product_music(start=2000, duration=45000, url=AUDIO):
    return {'music_metadata': {'music_info': {
        'music_asset_info': {'progressive_download_url': url},
        'music_consumption_info': {'audio_start_time_in_ms': start, 'duration_in_ms': duration},
    }}}


def response(body, headers=None):
    stream = io.BytesIO(body)
    stream.headers = headers or {}
    return stream


class MusicExtractionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)

    def test_track_segment_is_preserved_and_duration_capped(self):
        self.assertEqual(extract_music(product_music()), {'url': AUDIO, 'start': 2.0, 'duration': 30})
        self.assertEqual(extract_music(product_music(duration=5000))['duration'], 5.0)

    def test_clips_original_sound_is_supported(self):
        data = {'clips_metadata': {'original_sound_info': {'progressive_download_url': AUDIO,
                                                          'consumption_info': {}}}}
        self.assertEqual(extract_music(data), {'url': AUDIO, 'start': 0, 'duration': 30})
        data['clips_metadata']['original_sound_info']['audio_asset_start_time_in_ms'] = 2500
        self.assertEqual(extract_music(data)['start'], 2.5)

    def test_no_substitute_audio_or_untrusted_urls(self):
        for data in ({}, {'audio_url': AUDIO}, product_music(url='https://evil.org/audio.m4a'),
                     product_music(url='file:///etc/passwd'), product_music(start=-1),
                     product_music(start='NaN'), product_music(duration='Infinity'),
                     product_music(duration=-10)):
            self.assertIsNone(extract_music(data), data)

    def test_muted_track_does_not_get_button(self):
        data = product_music()
        data['music_metadata']['music_info']['music_consumption_info']['should_mute_audio'] = True
        self.assertIsNone(extract_music(data))

    def test_real_extractor_preserves_music_metadata(self):
        from yt_dlp import YoutubeDL

        raw = {'pk': '123456789', 'media_type': 1,
               'image_versions2': {'candidates': [{'url': IMAGE, 'width': 1080, 'height': 1080}]},
               **product_music()}
        with YoutubeDL({'quiet': True}, auto_init=False) as ydl:
            extractor = instagram_extractor()
            extractor.set_downloader(ydl)
            info = extractor._extract_product(raw)
        self.assertEqual(info['_photo_music']['url'], AUDIO)

    def test_second_carousel_item_music_is_not_used_for_first_photo(self):
        from yt_dlp import YoutubeDL

        raw = {'pk': '123456789', 'carousel_media': [
            {'pk': '1', 'image_versions2': {'candidates': [{'url': IMAGE}]}},
            {'pk': '2', **product_music()},
        ]}
        with YoutubeDL({'quiet': True}, auto_init=False) as ydl:
            extractor = instagram_extractor()
            extractor.set_downloader(ydl)
            info = extractor._extract_product(raw)
        self.assertNotIn('_photo_music', info['entries'][0])

    def test_initial_photo_does_not_download_audio(self):
        ydl = SimpleNamespace(extract_info=MagicMock(return_value={
            'formats': [], 'thumbnail': IMAGE, '_photo_music': extract_music(product_music())}),
            urlopen=MagicMock(return_value=response(b'\xff\xd8\xffphoto')))
        fetch(ydl, URL, self.directory)
        ydl.urlopen.assert_called_once()
        self.assertTrue(photo_has_music(self.directory / 'photo.jpg'))
        self.assertFalse((self.directory / 'audio.bin').exists())
        self.assertNotIn('signature', (self.directory / 'photo_music.json').read_text())

    def test_audio_is_downloaded_only_in_music_mode(self):
        ydl = SimpleNamespace(extract_info=MagicMock(return_value={
            'formats': [], 'thumbnail': IMAGE, '_photo_music': extract_music(product_music())}),
            urlopen=MagicMock(side_effect=[response(b'\xff\xd8\xffphoto'), response(b'audio')]))
        fetch(ydl, URL, self.directory, music_video=True)
        self.assertEqual(ydl.urlopen.call_count, 2)
        self.assertEqual((self.directory / 'audio.bin').read_bytes(), b'audio')
        metadata = json.loads((self.directory / 'music.json').read_text())
        self.assertEqual(metadata, {'start': 2.0, 'duration': 30})
        self.assertNotIn('signature', (self.directory / 'music.json').read_text())

    def test_unavailable_music_preserves_downloaded_photo(self):
        ydl = SimpleNamespace(extract_info=MagicMock(return_value={'formats': [], 'thumbnail': IMAGE}),
                              urlopen=MagicMock(return_value=response(b'\xff\xd8\xffphoto')))
        with self.assertRaisesRegex(PhotoError, 'MUSIC_UNAVAILABLE'):
            fetch(ydl, URL, self.directory, music_video=True)
        self.assertTrue((self.directory / 'photo.jpg').exists())

    def test_audio_size_is_bounded_with_and_without_header(self):
        for headers in ({'Content-Length': '8000001'}, {}):
            ydl = SimpleNamespace(urlopen=MagicMock(return_value=response(b'oversized audio', headers)))
            with patch('reels_bot.workers.instagram.MAX_AUDIO_BYTES', 4):
                with self.assertRaisesRegex(PhotoError, 'MUSIC_TOO_LARGE'):
                    save_audio(ydl, extract_music(product_music()), self.directory)

    def test_audio_url_is_validated_before_request(self):
        ydl = SimpleNamespace(urlopen=MagicMock())
        with self.assertRaisesRegex(PhotoError, 'MUSIC_UNAVAILABLE'):
            save_audio(ydl, {'url': 'https://evil.org/audio'}, self.directory)
        ydl.urlopen.assert_not_called()

    def test_invalid_sidecar_does_not_show_button(self):
        photo = self.directory / 'photo.jpg'
        sidecar = self.directory / 'photo_music.json'
        self.assertFalse(photo_has_music(photo))
        for content in ('bad json', '[]', '{"available": "true"}', '{"available": false}', ' ' * 1025):
            sidecar.write_text(content)
            self.assertFalse(photo_has_music(photo))


class MusicDownloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_click_uses_separate_worker_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            photo = Path(tmp) / 'photo.jpg'
            photo.write_bytes(b'\xff\xd8\xffphoto')
            process = SimpleNamespace(returncode=0, wait=AsyncMock(return_value=0))
            with patch('reels_bot.downloader.asyncio.create_subprocess_exec', AsyncMock(return_value=process)) as create:
                self.assertEqual(await download(URL, tmp, music_video=True), photo)
            self.assertIn('--music-video', create.call_args.args)

    async def test_youtube_cannot_enter_music_mode(self):
        with patch('reels_bot.downloader.run_process', AsyncMock()) as run:
            with self.assertRaises(DownloadError):
                await download('https://www.youtube.com/shorts/BGQWPY4IigY/', '.', music_video=True)
        run.assert_not_awaited()

    async def test_extract_process_finishes_before_render_starts(self):
        events = []
        async def assets(url, directory, cookies, **kwargs):
            events.append('assets finished')
            self.assertTrue(kwargs['music_video'])
            return Path(directory) / 'photo.jpg'
        async def render(photo, audio, metadata):
            self.assertEqual(events, ['assets finished'])
            events.append('render')
            return Path(photo).parent / 'music-video.mp4'
        with patch('reels_bot.downloader.download', assets), patch('reels_bot.downloader.render_files', render):
            await render_music(URL, '/unused')
        self.assertEqual(events, ['assets finished', 'render'])

    async def test_invalid_duration_does_not_start_ffmpeg(self):
        with tempfile.TemporaryDirectory() as tmp:
            photo, audio, metadata = [Path(tmp) / name for name in ('photo.jpg', 'audio.bin', 'music.json')]
            photo.write_bytes(b'photo')
            audio.write_bytes(b'audio')
            for duration in (-1, float('nan'), float('inf')):
                metadata.write_text(json.dumps({'start': 0, 'duration': duration}))
                with patch('reels_bot.downloader.run_process', AsyncMock()) as run:
                    with self.assertRaises(DownloadError):
                        await render_files(photo, audio, metadata)
                run.assert_not_awaited()

    async def test_render_cancellation_is_not_swallowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            photo, audio, metadata = [Path(tmp) / name for name in ('photo.jpg', 'audio.bin', 'music.json')]
            photo.write_bytes(b'photo')
            audio.write_bytes(b'audio')
            metadata.write_text('{"start": 0, "duration": 1}')
            with patch('reels_bot.downloader.run_process', AsyncMock(side_effect=asyncio.CancelledError)):
                with self.assertRaises(asyncio.CancelledError):
                    await render_files(photo, audio, metadata)


def png(width=16, height=24, edges=False):
    def chunk(kind, payload):
        return struct.pack('>I', len(payload)) + kind + payload + struct.pack('>I', zlib.crc32(kind + payload))
    row = (b'\0\0\xff' * (width // 10) + b'\xff\0\0' * (width - 2 * (width // 10))
           + b'\0\xff\0' * (width // 10)) if edges else b'\xff\0\0' * width
    return (b'\x89PNG\r\n\x1a\n'
            + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress((b'\0' + row) * height)) + chunk(b'IEND', b''))


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg/FFprobe required; run in Docker')
class RealRenderTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_photo_edges_survive_selection_and_real_mp4_render(self):
        for width, height in ((1080, 782), (782, 1080), (640, 640)):
            with self.subTest(size=(width, height)), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                full = IMAGE + '?full=1'
                preview_size = 1042 if width != height else 320
                data = {'pk': '123456789', 'original_width': width, 'original_height': height,
                        'image_versions2': {'candidates': [
                            {'url': IMAGE, 'width': preview_size, 'height': preview_size},
                            {'url': full, 'width': width, 'height': height}]}}
                from yt_dlp import YoutubeDL
                with YoutubeDL({'quiet': True}, auto_init=False) as real:
                    extractor = instagram_extractor()
                    extractor.set_downloader(real)
                    info = extractor._extract_product(data)
                ydl = SimpleNamespace(urlopen=MagicMock(side_effect=lambda req: response(
                    png(width, height, edges=True) if req.url == full else png(1042, 1042))))
                photo = save_photo(ydl, info, root)
                audio, metadata = root / 'audio.wav', root / 'music.json'
                with wave.open(str(audio), 'wb') as wav:
                    wav.setnchannels(1)
                    wav.setsampwidth(2)
                    wav.setframerate(22050)
                    wav.writeframes(b'\0\0' * 22050)
                metadata.write_text('{"start":0,"duration":1}')
                output = await render_files(photo, audio, metadata)
                stream = json.loads(subprocess.check_output(['ffprobe', '-v', 'error', '-show_streams',
                    '-of', 'json', str(output)]))['streams'][0]
                w, h = stream['width'], stream['height']
                self.assertLess(abs(w / h / (width / height) - 1), 0.01)
                self.assertEqual(stream['sample_aspect_ratio'], '1:1')
                frame = subprocess.check_output(['ffmpeg', '-v', 'error', '-threads', '1', '-i', str(output),
                    '-frames:v', '1', '-threads', '1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'])
                for x, channel in ((w // 20, 2), (w - w // 20 - 1, 1)):
                    index = ((h // 2) * w + x) * 3
                    pixel = frame[index:index + 3]
                    self.assertGreater(pixel[channel], 180, (width, height, pixel))
                    self.assertLess(pixel[0], 60, (width, height, pixel))

    async def test_real_jpeg_and_m4a_inputs_are_supported(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / 'photo.png').write_bytes(png())
            with wave.open(str(directory / 'source.wav'), 'wb') as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(22050)
                wav.writeframes(b'\0\0' * 22050 * 3)
            for args in (
                ['-i', str(directory / 'photo.png'), '-frames:v', '1', '-threads', '1', str(directory / 'photo.jpg')],
                ['-i', str(directory / 'source.wav'), '-c:a', 'aac', '-threads', '1', str(directory / 'audio.m4a')],
            ):
                subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-threads', '1', *args],
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True)
            (directory / 'music.json').write_text('{"start":1,"duration":1}')
            video = await render_files(directory / 'photo.jpg', directory / 'audio.m4a', directory / 'music.json')
            self.assertGreater(video.stat().st_size, 0)

    async def test_large_jpeg_is_scaled_but_pixel_limits_still_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio, metadata = root / 'audio.wav', root / 'music.json'
            with wave.open(str(audio), 'wb') as wav:
                wav.setparams((1, 2, 22050, 0, 'NONE', ''))
                wav.writeframes(bytes(22050 * 2 * 20))
            metadata.write_text('{"start":0,"duration":20}')

            def jpeg(size):
                path = root / f'{size}.jpg'
                subprocess.run(['ffmpeg', '-v', 'error', '-filter_threads', '1', '-f', 'lavfi',
                                '-i', f'color=s={size}', '-frames:v', '1', '-threads', '1', str(path)],
                               check=True)
                return path

            video = await render_files(jpeg('4112x2084'), audio, metadata)
            data = json.loads(subprocess.check_output(['ffprobe', '-v', 'error', '-show_streams',
                                                      '-of', 'json', str(video)]))
            streams = {s['codec_name']: s for s in data['streams']}
            self.assertEqual(int(streams['h264']['nb_frames']), 240)
            self.assertEqual(streams['h264']['width'], 480)
            self.assertAlmostEqual(streams['h264']['height'], 480 * 2084 / 4112, delta=2)
            self.assertAlmostEqual(float(streams['aac']['duration']), 20, delta=0.1)

            png_photo = root / 'private.png'
            png_photo.write_bytes(png(4112, 2084))
            for photo, limit in ((jpeg('4200x3200'), 13), (png_photo, 8)):
                with self.subTest(limit=limit), self.assertLogs('reels_bot.download', 'WARNING') as logs:
                    with self.assertRaisesRegex(DownloadError, f'{limit} Мп'):
                        await render_files(photo, audio, metadata)
                    self.assertTrue(photo.exists())
                    self.assertIn('reason=photo_pixels', logs.output[0])
                    self.assertNotIn(photo.name, logs.output[0])

    async def test_real_30_second_mp4_has_both_streams_and_small_dimensions(self):
        with tempfile.TemporaryDirectory() as tmp:
            photo, audio, metadata = [Path(tmp) / name for name in ('photo.png', 'audio.bin', 'music.json')]
            photo.write_bytes(png(2560, 1440, edges=True))
            with wave.open(str(audio), 'wb') as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(22050)
                wav.writeframes(b'\0\0' * 22050 * 35)
            metadata.write_text('{"start": 2, "duration": 60}')
            output = await render_files(photo, audio, metadata)
            data = json.loads(subprocess.check_output(['ffprobe', '-v', 'error', '-show_streams',
                '-show_format', '-of', 'json', str(output)]))
            self.assertGreater(float(data['format']['duration']), 29)
            self.assertLessEqual(float(data['format']['duration']), 30.2)
            video = next(s for s in data['streams'] if s['codec_type'] == 'video')
            self.assertEqual(video['codec_name'], 'h264')
            self.assertEqual((video['width'], video['height']), (480, 270))
            self.assertEqual(int(video['nb_frames']), 360)
            self.assertEqual(video['r_frame_rate'], '12/1')
            sound = next(s for s in data['streams'] if s['codec_type'] == 'audio')
            self.assertEqual(sound['codec_name'], 'aac')
            self.assertAlmostEqual(float(sound['duration']), 30, delta=0.1)
            self.assertLess(output.stat().st_size, 16_000_000)

    async def test_short_audio_ends_cloned_frames_and_render_timeout_preserves_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            photo, audio, metadata = [Path(tmp) / name for name in ('photo.png', 'audio.bin', 'music.json')]
            photo.write_bytes(png())
            with wave.open(str(audio), 'wb') as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(22050)
                wav.writeframes(b'\0\0' * 22050 * 3)
            metadata.write_text('{"start": 1, "duration": 30}')
            with patch('reels_bot.downloader.RENDER_TIMEOUT', 0), \
                 self.assertLogs('reels_bot.download', level='WARNING') as logs, \
                 self.assertRaises(RenderTimeout):
                await render_files(photo, audio, metadata)
            self.assertIn('reason=timeout', logs.output[0])
            output = await render_files(photo, audio, metadata)
            data = json.loads(subprocess.check_output(['ffprobe', '-v', 'error', '-show_streams',
                                                      '-of', 'json', str(output)]))
            for stream in data['streams']:
                self.assertAlmostEqual(float(stream['duration']), 2, delta=0.2)

    async def test_empty_audio_segment_is_not_sent_as_silent_video(self):
        with tempfile.TemporaryDirectory() as tmp:
            photo, audio, metadata = [Path(tmp) / name for name in ('photo.png', 'audio.bin', 'music.json')]
            photo.write_bytes(png())
            with wave.open(str(audio), 'wb') as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(22050)
                wav.writeframes(b'\0\0' * 22050)
            metadata.write_text('{"start": 10, "duration": 1}')
            with self.assertLogs('reels_bot.download', level='WARNING'):
                with self.assertRaises(DownloadError):
                    await render_files(photo, audio, metadata)
            self.assertTrue(photo.exists())
