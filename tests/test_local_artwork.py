import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from tests.test_bridge import MODULE

Bridge = MODULE.WaydroidAppleMusic


def make_valid_jpeg(size=(4, 4), color=(220, 40, 40)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG")
    return buf.getvalue()


def make_valid_png(size=(4, 4), color=(40, 200, 80, 255)):
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, format="PNG")
    return buf.getvalue()


VALID_JPEG = make_valid_jpeg()
VALID_PNG = make_valid_png()


class LocalArtworkTests(unittest.TestCase):
    def test_response_and_private_cache(self):
        image = VALID_JPEG
        frame = json.dumps({'status': 'ok', 'size': len(image), 'mime': 'image/jpeg', 'title': 'Song', 'artist': 'Artist'}).encode() + b'\n' + image
        status, result = Bridge._parse_local_artwork_response(frame)
        self.assertEqual(status, 'ok')
        self.assertTrue(Bridge._helper_metadata_matches(result, {'title': 'Song', 'artist': 'Artist'}))
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'art'
            uri = Bridge._store_local_artwork('a' * 40, image, result['suffix'], path)
            self.assertTrue(uri)
            self.assertEqual((path.stat().st_mode & 0o777), 0o700)
            self.assertEqual(((path / ('a' * 40 + '.jpg')).stat().st_mode & 0o777), 0o600)

    def test_rejects_bad_response_and_oversized_header(self):
        for frame in (b'bad', b' ' * (MODULE.LOCAL_ARTWORK_HEADER_MAX_BYTES + 1) + b'\n', b'{"status":"ok","size":3,"mime":"image/jpeg"}\nabc'):
            self.assertNotEqual(Bridge._parse_local_artwork_response(frame)[0], 'ok')
        self.assertEqual(Bridge._parse_local_artwork_response(b'{"status":"api_incompatible"}\n')[0], 'api_incompatible')
        self.assertEqual(Bridge._parse_local_artwork_response(b'{"status":"no_artwork"}\n')[0], 'no_artwork')

    def test_bounded_process_timeout_and_overflow(self):
        run = Bridge._run_bounded_bytes
        self.assertEqual(run([sys.executable, '-c', 'import time; time.sleep(2)'], timeout=0.1)[0], 'timeout')
        self.assertEqual(run([sys.executable, '-c', 'print("x" * 10000)'], max_bytes=100)[0], 'overflow')

    def test_no_title_and_stale_track_are_rejected(self):
        self.assertFalse(Bridge._helper_metadata_matches({}, {'title': 'Song'}))
        self.assertFalse(Bridge._helper_metadata_matches({'title': 'Old'}, {'title': 'New'}))

    def test_disabled_does_not_schedule(self):
        bridge = object.__new__(Bridge)
        with mock.patch.object(MODULE, 'LOCAL_ARTWORK', False):
            self.assertFalse(bridge._maybe_schedule_local_artwork({'active': True, 'title': 'Song'}))

    def test_running_request_deduplicates_and_retains_latest_generation(self):
        bridge = object.__new__(Bridge)
        bridge._ensure_local_artwork_state()
        bridge.local_artwork_running = True
        bridge.local_artwork_running_request = {'generation': 1}
        self.assertFalse(bridge._start_local_artwork_request({'generation': 1}))
        self.assertIsNone(bridge.local_artwork_pending)
        self.assertFalse(bridge._start_local_artwork_request({'generation': 2}))
        self.assertEqual(bridge.local_artwork_pending['generation'], 2)
        self.assertFalse(bridge._start_local_artwork_request({'generation': 3}))
        self.assertEqual(bridge.local_artwork_pending['generation'], 3)

    def test_mismatched_album_rejected(self):
        self.assertFalse(Bridge._helper_metadata_matches(
            {'title': 'Song', 'artist': 'Artist', 'album': 'Old'},
            {'title': 'Song', 'artist': 'Artist', 'album': 'New'}))

    def test_wrong_remote_hash_refuses_execution(self):
        bridge = object.__new__(Bridge)
        bridge._run_serial_adb = mock.Mock(return_value=mock.Mock(stdout='f' * 64))
        self.assertEqual(bridge._ensure_remote_dex('serial', Path('/tmp/a.dex'), 'a' * 64), 'dex_mismatch')

    def make_request(self, bridge, serial='device', generation=1):
        bridge._ensure_local_artwork_state()
        bridge.serial = serial
        bridge.published_serial = serial
        bridge.published_session_tag = 'tag'
        bridge.published_user_id = 0
        bridge.session_tag = 'tag'
        bridge.local_artwork_generation = generation
        bridge.session_active = True
        bridge.description = 'Song, Artist, Album'
        bridge.art_url = ''
        bridge.PropertiesChanged = mock.Mock()
        return {'generation': generation, 'serial': serial, 'description': bridge.description,
                'title': 'Song', 'artist': 'Artist', 'album': 'Album', 'key': 'a' * 40,
                'session_tag': 'tag'}

    def test_worker_discards_result_after_serial_or_generation_changes(self):
        for change in ('serial', 'generation'):
            with self.subTest(change=change):
                bridge = object.__new__(Bridge)
                request = self.make_request(bridge)
                bridge._local_dex_info = mock.Mock(return_value=(Path('/tmp/a'), 'a' * 64))
                bridge._ensure_remote_dex = mock.Mock(return_value='ok')
                def helper(*args):
                    if change == 'serial':
                        bridge.serial = 'other'
                    else:
                        bridge.local_artwork_generation += 1
                    return 'ok', {'title': 'Song', 'artist': 'Artist', 'album': 'Album',
                                  'image': VALID_JPEG, 'suffix': '.jpg'}
                bridge._run_local_artwork_helper = helper
                bridge._store_local_artwork = mock.Mock()
                with mock.patch.object(MODULE.GLib, 'idle_add') as idle:
                    bridge._local_artwork_worker(request)
                bridge._store_local_artwork.assert_not_called()
                self.assertEqual(idle.call_args.args[2], 'stale')

    def test_stale_completion_starts_only_current_pending_request(self):
        bridge = object.__new__(Bridge)
        old = self.make_request(bridge)
        bridge.local_artwork_running = True
        bridge.local_artwork_running_request = old
        bridge.local_artwork_generation = 2
        pending = dict(old, generation=2)
        bridge.local_artwork_pending = pending
        bridge._start_local_artwork_request = mock.Mock()
        bridge._finish_local_artwork(old, 'ok', 'file:///old')
        self.assertEqual(bridge.art_url, '')
        bridge.PropertiesChanged.assert_not_called()
        bridge._start_local_artwork_request.assert_called_once_with(pending)

    def test_retry_then_negative_cache_and_expiry(self):
        bridge = object.__new__(Bridge)
        request = self.make_request(bridge)
        with mock.patch.object(MODULE.time, 'monotonic', return_value=100):
            bridge._finish_local_artwork(request, 'no_artwork', None)
            self.assertEqual(bridge.local_artwork_next_retry[request['key']], 101.5)
            bridge._finish_local_artwork(request, 'no_artwork', None)
            self.assertEqual(bridge.local_artwork_next_retry[request['key']], 104)
            bridge._finish_local_artwork(request, 'no_artwork', None)
            self.assertIn(request['key'], bridge.local_artwork_failures)
            self.assertTrue(bridge._local_artwork_fallback_eligible('device', request['key']))
        with mock.patch.object(MODULE.time, 'monotonic', return_value=401), mock.patch.object(bridge, '_local_dex_info', return_value=(Path('/tmp/a'), 'a')):
            self.assertFalse(bridge._local_artwork_fallback_eligible('device', request['key']))

    def test_remote_dex_rechecked_after_success_and_on_serial_change(self):
        bridge = object.__new__(Bridge)
        responses = [mock.Mock(stdout='a' * 64), mock.Mock(stdout='b' * 64), None,
                     mock.Mock(stdout=''), mock.Mock(stdout=''), mock.Mock(stdout=''),
                     mock.Mock(stdout='b' * 64), mock.Mock(stdout='a' * 64)]
        bridge._run_serial_adb = mock.Mock(side_effect=responses)
        self.assertEqual(bridge._ensure_remote_dex('one', Path('/tmp/a'), 'a' * 64), 'ok')
        self.assertEqual(bridge._ensure_remote_dex('one', Path('/tmp/a'), 'a' * 64), 'dex_mismatch')
        self.assertEqual(bridge._ensure_remote_dex('two', Path('/tmp/a'), 'a' * 64), 'ok')
        self.assertEqual(bridge._run_serial_adb.call_args.args[0], 'two')

    def test_cache_trim_and_reject_corrupt_or_symlink(self):
        bridge = object.__new__(Bridge)
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / 'art'
            directory.mkdir(mode=0o700)
            (directory / ('a' * 40 + '.jpg')).write_bytes(b'bad')
            (directory / ('b' * 40 + '.jpg')).symlink_to('/etc/passwd')
            with mock.patch.object(MODULE, 'LOCAL_ARTWORK_DIR', directory), mock.patch.object(bridge, '_artwork_key', return_value='a' * 40):
                self.assertEqual(bridge._cached_local_artwork('Song', '', ''), '')
            for char in 'cd':
                (directory / (char * 40 + '.jpg')).write_bytes(VALID_JPEG)
            Bridge._trim_local_artwork_cache(directory, max_files=1, max_bytes=len(VALID_JPEG) + 10)
            self.assertEqual(len([p for p in directory.iterdir() if p.is_file() and not p.is_symlink()]), 1)
            self.assertTrue((directory / ('b' * 40 + '.jpg')).is_symlink())

    def test_protocol_requires_matching_mime_and_exact_length(self):
        image = VALID_JPEG
        n = len(image)
        for mime, size, extra in [('', n, b''), ('image/png', n, b''), ('image/jpeg', n - 1, b''), ('image/jpeg', n, b'x'), ([], n, b'')]:
            header = json.dumps({'status': 'ok', 'size': size, 'mime': mime}).encode()
            self.assertNotEqual(Bridge._parse_local_artwork_response(header + b'\n' + image + extra)[0], 'ok')

    def test_apply_invalidates_same_description_on_tag_or_metadata_change(self):
        for field in ('session_tag', 'title'):
            with self.subTest(field=field):
                bridge = object.__new__(Bridge)
                self.make_request(bridge)
                bridge.title, bridge.artist, bridge.album = 'Song', 'Artist', 'Album'
                bridge.local_artwork_last_serial = 'device'
                bridge.local_artwork_last_tag = 'tag'
                bridge.local_artwork_failures['a' * 40] = 100
                bridge._player_properties = mock.Mock(return_value={key: None for key in (
                    'PlaybackStatus', 'Metadata', 'CanGoNext', 'CanGoPrevious',
                    'CanPlay', 'CanPause', 'CanControl')})
                bridge._maybe_schedule_local_artwork = mock.Mock()
                state = {'active': True, 'status': 'Playing', 'position_us': 0, 'speed': 1,
                         'description': bridge.description, 'title': 'Song', 'artist': 'Artist',
                         'album': 'Album', 'session_tag': 'tag', 'serial': 'device', 'art_url': ''}
                state[field] = 'new'
                bridge._apply_state(state)
                self.assertEqual(bridge.local_artwork_generation, 2)
                self.assertEqual(bridge.local_artwork_failures, {})
