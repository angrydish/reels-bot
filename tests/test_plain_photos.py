import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from reels_bot.downloader import DownloadError, download, failure_message, normalize_photo, read_album
from reels_bot.workers.instagram import (PhotoError, fetch, instagram_extractor, normalize_product,
                                         photo_candidates, public_photo_info, save_photo)

URL = 'https://www.instagram.com/p/DesUalIsjTK/'
IMAGE = 'https://scontent.cdninstagram.com/plain.jpg?signature=private'
JPEG = b'\xff\xd8\xffphoto'


def response(body, url=IMAGE):
    stream = io.BytesIO(body)
    stream.headers = {}
    stream.url = url
    return stream


class PlainPhotoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)

    def test_known_image_fields_without_any_music_are_supported(self):
        shapes = [
            {'display_url': IMAGE}, {'display_src': IMAGE}, {'thumbnail_src': IMAGE},
            {'display_resources': [{'src': IMAGE, 'config_width': 1080, 'config_height': 1350}]},
            {'thumbnail_resources': [{'src': IMAGE, 'config_width': 640, 'config_height': 640}]},
            {'image_versions2': {'candidates': [{'url': IMAGE, 'width': 1080, 'height': 1350}]}},
        ]
        for shape in shapes:
            ydl = SimpleNamespace(urlopen=MagicMock(return_value=response(JPEG)))
            photo = save_photo(ydl, shape, self.directory)
            self.assertEqual(photo.read_bytes(), JPEG)
            self.assertEqual(photo_candidates(shape)[0]['url'], IMAGE)

    def test_real_extractor_preserves_graphimage_display_resources(self):
        from yt_dlp import YoutubeDL

        raw = {'__typename': 'GraphImage', 'id': '123456789', 'shortcode': 'DesUalIsjTK',
               'display_url': IMAGE, 'dimensions': {'width': 1080, 'height': 1080},
               'display_resources': [{'src': IMAGE, 'config_width': 1080, 'config_height': 1080}]}
        with YoutubeDL({'quiet': True}, auto_init=False) as real:
            extractor = instagram_extractor()
            extractor.set_downloader(real)
            info = extractor._extract_product(raw)
        self.assertEqual(info['formats'], [])
        self.assertNotIn('_photo_music', info)
        ydl = SimpleNamespace(extract_info=MagicMock(return_value=info),
                              urlopen=MagicMock(return_value=response(JPEG)), process_ie_result=MagicMock())
        fetch(ydl, URL, self.directory)
        ydl.process_ie_result.assert_not_called()
        self.assertEqual((self.directory / 'photo.jpg').read_bytes(), JPEG)
        self.assertEqual(json.loads((self.directory / 'photo_music.json').read_text()), {'available': False})

    def test_original_landscape_wins_over_larger_square_thumbnail(self):
        from yt_dlp import YoutubeDL

        full = IMAGE + '&full=1'
        raw = {'pk': '123456789', 'media_type': 1, 'original_width': 1440, 'original_height': 1042,
               'image_versions2': {'candidates': [
                   {'url': IMAGE, 'width': 1042, 'height': 1042},
                   {'url': full, 'width': 1080, 'height': 782}]}}
        with YoutubeDL({'quiet': True}, auto_init=False) as real:
            extractor = instagram_extractor()
            extractor.set_downloader(real)
            info = extractor._extract_product(raw)
        ydl = SimpleNamespace(urlopen=MagicMock(return_value=response(JPEG)))
        save_photo(ydl, info, self.directory)
        self.assertEqual(ydl.urlopen.call_args.args[0].url, full)

    def test_graphql_portrait_display_is_not_replaced_with_square_preview(self):
        from yt_dlp import YoutubeDL

        full = IMAGE + '&portrait=1'
        raw = {'__typename': 'GraphImage', 'id': '123456789',
               'dimensions': {'width': 1080, 'height': 1440}, 'display_url': full,
               'thumbnail_resources': [{'src': IMAGE, 'config_width': 1080, 'config_height': 1080}]}
        with YoutubeDL({'quiet': True}, auto_init=False) as real:
            extractor = instagram_extractor()
            extractor.set_downloader(real)
            info = extractor._extract_product(raw)
        ydl = SimpleNamespace(urlopen=MagicMock(return_value=response(JPEG)))
        save_photo(ydl, info, self.directory)
        self.assertEqual(ydl.urlopen.call_args.args[0].url, full)

    def test_failed_full_frame_does_not_silently_fall_back_to_a_crop(self):
        full = IMAGE + '&full=1'
        ydl = SimpleNamespace(urlopen=MagicMock(return_value=response(b'<html>expired</html>')))
        with self.assertRaisesRegex(PhotoError, 'PHOTO_UNAVAILABLE'):
            save_photo(ydl, {'original_width': 1440, 'original_height': 1042, 'thumbnails': [
                {'url': IMAGE, 'width': 1042, 'height': 1042},
                {'url': full, 'width': 1080, 'height': 782}]}, self.directory)
        self.assertEqual(ydl.urlopen.call_count, 1)
        self.assertEqual(ydl.urlopen.call_args.args[0].url, full)

    def test_display_geometry_fallback_and_rounding_keep_the_full_frame(self):
        full = IMAGE + '&full=1'
        for info in (
            {'display_resources': [{'src': full, 'config_width': 1080, 'config_height': 782}]},
            {'original_width': 1440, 'original_height': 1042,
             'image_versions2': {'candidates': [{'url': full, 'width': 480, 'height': 347}]}},
        ):
            info['thumbnail_resources'] = [{'src': IMAGE, 'config_width': 1042, 'config_height': 1042}]
            ydl = SimpleNamespace(urlopen=MagicMock(return_value=response(JPEG)))
            save_photo(ydl, info, self.directory)
            self.assertEqual(ydl.urlopen.call_args.args[0].url, full)

    def test_carousel_children_keep_independent_original_geometry(self):
        from yt_dlp import YoutubeDL

        raw = {'pk': '123456789', 'carousel_media': [
            {'pk': '1', 'original_width': 1440, 'original_height': 1042,
             'image_versions2': {'candidates': [{'url': IMAGE, 'width': 1080, 'height': 782}]}},
            {'pk': '2', 'original_width': 1080, 'original_height': 1440,
             'image_versions2': {'candidates': [{'url': IMAGE, 'width': 810, 'height': 1080}]}},
        ]}
        with YoutubeDL({'quiet': True}, auto_init=False) as real:
            extractor = instagram_extractor()
            extractor.set_downloader(real)
            info = extractor._extract_product(raw)
        self.assertEqual([entry['_photo_dimensions'] for entry in info['entries']], [
            {'width': 1440, 'height': 1042}, {'width': 1080, 'height': 1440}])

    def test_graphql_carousel_is_not_collapsed_to_cover(self):
        from yt_dlp import YoutubeDL

        raw = {'__typename': 'GraphSidecar', 'id': '123456789', 'edge_sidecar_to_children': {'edges': [
            {'node': {'__typename': 'GraphImage', 'id': '1', 'display_url': IMAGE}},
            {'node': {'__typename': 'GraphImage', 'id': '2', 'display_url': IMAGE + '&second=1'}},
        ]}}
        with YoutubeDL({'quiet': True}, auto_init=False) as real:
            extractor = instagram_extractor()
            extractor.set_downloader(real)
            info = extractor._extract_product(raw)
        self.assertEqual(info['_type'], 'playlist')
        self.assertEqual(len(info['entries']), 2)
        self.assertEqual(info['entries'][1]['thumbnails'][0]['url'], IMAGE + '&second=1')

    def test_known_carousel_without_children_is_not_sent_as_one_photo(self):
        with self.assertRaisesRegex(PhotoError, 'ALBUM_UNAVAILABLE'):
            normalize_product({'__typename': 'GraphSidecar', 'display_url': IMAGE})

    def test_incomplete_video_and_carousel_cannot_be_cached_as_cover(self):
        from yt_dlp import YoutubeDL
        image = {'node': {'__typename': 'GraphImage', 'id': '1', 'display_url': IMAGE}}
        for data in ({'edges':[image, None, image]}, {'edges':[image]}, {'edges':[image,image], 'count':3}):
            with self.assertRaises(PhotoError):
                normalize_product({'__typename':'GraphSidecar', 'edge_sidecar_to_children':data})
        with YoutubeDL({'quiet':True}, auto_init=False) as ydl:
            extractor = instagram_extractor()
            extractor.set_downloader(ydl)
            with self.assertRaises(PhotoError):
                extractor._extract_product({'pk':'123456789', 'media_type':2, 'display_url':IMAGE})

    def test_graphvideo_remains_video(self):
        normalized = normalize_product({'__typename': 'GraphVideo', 'id': '123', 'is_video': True,
                                        'video_url': IMAGE + '&video=1', 'display_url': IMAGE})
        self.assertEqual(normalized['video_versions'][0]['url'], IMAGE + '&video=1')

    def test_bad_first_image_candidate_uses_next_candidate(self):
        ydl = SimpleNamespace(urlopen=MagicMock(side_effect=[
            response(b'<html>expired image</html>'), response(JPEG)]))
        photo = save_photo(ydl, {'thumbnails': [{'url': IMAGE}, {'url': IMAGE + '&fallback=1'}]}, self.directory)
        self.assertEqual(photo.read_bytes(), JPEG)
        self.assertEqual(ydl.urlopen.call_count, 2)

    def test_candidate_requests_are_bounded_and_partial_files_removed(self):
        ydl = SimpleNamespace(urlopen=MagicMock(side_effect=lambda request: response(JPEG * 3)))
        with patch('reels_bot.workers.instagram.MAX_PHOTO_BYTES', 10):
            with self.assertRaisesRegex(PhotoError, 'PHOTO_TOO_LARGE'):
                save_photo(ydl, {'thumbnails': [{'url': IMAGE + f'&index={i}'} for i in range(12)]}, self.directory)
        self.assertEqual(ydl.urlopen.call_count, 3)
        self.assertFalse((self.directory / 'photo.jpg').exists())

    def test_webp_and_avif_are_detected_by_body_not_url_extension(self):
        for extension, body in [('webp', b'RIFF\x10\0\0\0WEBPdata'),
                                ('avif', b'\0\0\0\x20ftypavif\0\0\0\0avif')]:
            ydl = SimpleNamespace(urlopen=MagicMock(return_value=response(body)))
            path = save_photo(ydl, {'display_url': IMAGE}, self.directory)
            self.assertEqual(path.suffix, '.' + extension)
            self.assertEqual(path.read_bytes(), body)

    def test_plain_photo_failure_message_does_not_assume_music(self):
        message = failure_message('Instagram', 'PHOTO_UNAVAILABLE')
        self.assertNotIn('музык', message)
        self.assertNotIn('Ссылка сохранена', message)
        self.assertIn('Исходное сообщение не удалено', message)

    def test_all_download_error_reasons_use_honest_message(self):
        for reason in ('timeout', 'HTTP Error 403', 'PHOTO_UNAVAILABLE', 'PHOTO_TOO_LARGE',
                       'MUSIC_UNAVAILABLE', 'RENDER_FAILED', 'ALBUM_UNAVAILABLE', 'unknown'):
            message = failure_message('Instagram', reason)
            self.assertNotIn('Ссылка сохранена', message)
            self.assertIn('Исходное сообщение не удалено', message)


class PublicPhotoFallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)

    def page(self, page_url=URL, extra=''):
        return (f'<meta property="og:url" content="{page_url}">'
                f'<meta property="og:image" content="{IMAGE.replace("&", "&amp;")}">{extra}').encode()

    def test_exact_post_opengraph_can_supply_missing_image(self):
        ydl = SimpleNamespace(extract_info=MagicMock(return_value={'formats': []}),
            urlopen=MagicMock(side_effect=[response(self.page(), URL), response(JPEG)]))
        fetch(ydl, URL, self.directory)
        self.assertEqual((self.directory / 'photo.jpg').read_bytes(), JPEG)
        self.assertEqual(ydl.urlopen.call_count, 2)

    def test_no_video_formats_error_can_recover_a_plain_photo(self):
        from yt_dlp.utils import DownloadError as YtdlpError

        ydl = SimpleNamespace(extract_info=MagicMock(side_effect=YtdlpError('No video formats found!')),
            urlopen=MagicMock(side_effect=[response(self.page(), URL), response(JPEG)]))
        fetch(ydl, URL, self.directory)
        self.assertEqual((self.directory / 'photo.jpg').read_bytes(), JPEG)

    def test_login_or_restriction_errors_are_not_bypassed(self):
        from yt_dlp.utils import DownloadError as YtdlpError

        ydl = SimpleNamespace(extract_info=MagicMock(side_effect=YtdlpError('Login required')),
                              urlopen=MagicMock())
        with self.assertRaises(YtdlpError):
            fetch(ydl, URL, self.directory)
        ydl.urlopen.assert_not_called()

    def test_login_redirect_and_wrong_post_metadata_are_rejected(self):
        for body, final_url in ((self.page(), 'https://www.instagram.com/accounts/login/'),
                                (self.page('https://www.instagram.com/p/other/'), URL),
                                (self.page(extra='<meta property="og:video" content="video">'), URL),
                                (b'<meta property="og:image" content="https://scontent.cdninstagram.com/logo.jpg">', URL)):
            ydl = SimpleNamespace(urlopen=MagicMock(return_value=response(body, final_url)))
            with self.assertRaises(PhotoError):
                public_photo_info(ydl, URL)

    def test_untrusted_opengraph_image_is_not_requested(self):
        page = f'<meta property="og:url" content="{URL}"><meta property="og:image" content="https://evil.org/image">'
        ydl = SimpleNamespace(urlopen=MagicMock(return_value=response(page.encode(), URL)))
        with self.assertRaises(PhotoError):
            public_photo_info(ydl, URL)
        self.assertEqual(ydl.urlopen.call_count, 1)

    def test_html_response_size_is_bounded(self):
        ydl = SimpleNamespace(urlopen=MagicMock(return_value=response(b'x' * 2_000_001, URL)))
        with self.assertRaises(PhotoError):
            public_photo_info(ydl, URL)


class PhotoNormalizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_jpeg_and_png_do_not_start_ffmpeg(self):
        with patch('reels_bot.downloader.run_process', AsyncMock()) as run:
            self.assertEqual(await normalize_photo(Path('photo.jpg')), Path('photo.jpg'))
            self.assertEqual(await normalize_photo(Path('photo.png')), Path('photo.png'))
        run.assert_not_awaited()

    async def test_downloader_normalizes_single_photo_after_extraction(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'photo.webp'
            path.write_bytes(b'RIFF\x10\0\0\0WEBPdata')
            events = []
            async def extract(*args, **kwargs):
                events.append('extractor exited')
                return 0
            async def normalize(photo):
                self.assertEqual(events, ['extractor exited'])
                events.append('convert')
                return photo.with_suffix('.jpg')
            with patch('reels_bot.downloader.run_process', extract), patch('reels_bot.downloader.normalize_photo', normalize):
                self.assertEqual(await download(URL, tmp), path.with_suffix('.jpg'))
            self.assertEqual(events, ['extractor exited', 'convert'])

    async def test_album_manifest_is_updated_after_webp_normalization(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'item-00.webp').write_bytes(b'webp')
            (root / 'item-01.jpg').write_bytes(JPEG)
            manifest = root / 'album.json'
            manifest.write_text(json.dumps({'items': [{'file': 'item-00.webp', 'kind': 'photo'},
                                                      {'file': 'item-01.jpg', 'kind': 'photo'}], 'audio_status': 'none'}))
            async def normalize(path):
                path.with_suffix('.jpg').write_bytes(JPEG)
                path.unlink()
                return path.with_suffix('.jpg')
            with patch('reels_bot.downloader.run_process', AsyncMock(return_value=0)), patch('reels_bot.downloader.normalize_photo', normalize):
                self.assertEqual(await download(URL, tmp), manifest)
            self.assertEqual([p.suffix for p, _ in read_album(manifest)['items']], ['.jpg', '.jpg'])

    async def test_conversion_failure_is_explicit_and_keeps_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'photo.webp'
            path.write_bytes(b'webp')
            with patch('reels_bot.downloader.run_process', AsyncMock(return_value=1)):
                with self.assertLogs('reels_bot.download', level='WARNING'):
                    with self.assertRaisesRegex(DownloadError, 'формате JPEG'):
                        await normalize_photo(path)
            self.assertTrue(path.exists())


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg/FFprobe required; run in Docker')
class RealImageNormalizationTests(unittest.IsolatedAsyncioTestCase):
    async def check_format(self, extension, encoder):
        from test_music import png

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'source.png').write_bytes(png(64, 96))
            path = root / ('photo.' + extension)
            subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-threads', '1', '-i', str(root / 'source.png'),
                '-frames:v', '1', '-pix_fmt', 'yuv420p', '-threads', '1', *encoder, str(path)],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True)
            original_create = __import__('asyncio').create_subprocess_exec
            async def create(*args, **kwargs):
                if args[0] == sys.executable:
                    return SimpleNamespace(returncode=0, wait=AsyncMock(return_value=0))
                return await original_create(*args, **kwargs)
            with patch('reels_bot.downloader.asyncio.create_subprocess_exec', create):
                result = await download(URL, root)
            self.assertEqual(result, path.with_suffix('.jpg'))
            self.assertTrue(result.read_bytes().startswith(b'\xff\xd8\xff'))
            self.assertFalse(path.exists())
            dimensions = json.loads(subprocess.check_output(['ffprobe', '-v', 'error',
                '-show_entries', 'stream=width,height', '-of', 'json', str(result)]))['streams'][0]
            self.assertLessEqual(max(dimensions['width'], dimensions['height']), 1280)
            self.assertEqual((dimensions['width'], dimensions['height']), (64, 96))

    async def test_real_webp_is_converted_to_small_jpeg(self):
        await self.check_format('webp', ['-c:v', 'libwebp'])

    async def test_large_webp_decode_and_diagnostic(self):
        with tempfile.TemporaryDirectory() as tmp:
            for size in ('4112x2084','4200x3200'):
                path = Path(tmp) / (size+'.webp')
                subprocess.run(['ffmpeg','-v','error','-filter_threads','1','-f','lavfi','-i','color=s='+size,
                                '-frames:v','1','-threads','1',str(path)],check=True)
                if size=='4112x2084':
                    self.assertTrue((await normalize_photo(path)).is_file())
                else:
                    with self.assertRaisesRegex(DownloadError, '13 Мп'):
                        await normalize_photo(path)

    async def test_real_avif_is_converted_to_small_jpeg(self):
        await self.check_format('avif', ['-c:v', 'libaom-av1', '-cpu-used', '8', '-still-picture', '1'])
