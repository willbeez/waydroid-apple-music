#!/usr/bin/python3
"""Expose Apple Music in Waydroid as a desktop MPRIS player."""

import base64
import hashlib
try:
    import grp
    import pwd
except ImportError:
    grp = pwd = None
import io
import json
import math
import os
from pathlib import Path
import re
import selectors
import shlex
import shutil
import stat
import struct
import subprocess
import sys
import threading
import time
import unicodedata
import zlib
from difflib import SequenceMatcher
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import dbus
import dbus.service
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib

try:
    from PIL import Image as _PIL_IMAGE
except Exception:
    _PIL_IMAGE = None


BUS_NAME = "org.mpris.MediaPlayer2.WaydroidAppleMusic"
OBJECT_PATH = "/org/mpris/MediaPlayer2"
ROOT_IFACE = "org.mpris.MediaPlayer2"
PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"
PROPERTIES_IFACE = "org.freedesktop.DBus.Properties"
PACKAGE = "com.apple.android.music"
LEASES_FILE = "/var/lib/misc/dnsmasq.waydroid0.leases"

_THIS_DIR = Path(__file__).resolve().parent
for _candidate in (_THIS_DIR, _THIS_DIR.parent / "scripts"):
    if _candidate.is_dir() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))
import waydroid_adb as _waydroid_adb  # type: ignore[import-not-found]


def env_flag(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().casefold() in {"1", "true", "yes", "on"}


def env_float(name, default, minimum):
    try:
        value = float(os.environ.get(name, str(default)))
    except ValueError:
        value = default
    return max(minimum, value)


LOCAL_ARTWORK = env_flag("WAYDROID_APPLE_MPRIS_LOCAL_ARTWORK", True)
CATALOG_ARTWORK = env_flag("WAYDROID_APPLE_MPRIS_CATALOG_ARTWORK", False)
FORCE_VOLUME = env_flag("WAYDROID_APPLE_MPRIS_FORCE_VOLUME", False)
AUDIO_WATCHDOG = env_flag("WAYDROID_APPLE_MPRIS_AUDIO_WATCHDOG", False)
NOTIFICATION_FALLBACK = env_flag(
    "WAYDROID_APPLE_MPRIS_NOTIFICATION_FALLBACK", True
)
WATCHDOG_GRACE_SECONDS = env_float(
    "WAYDROID_APPLE_MPRIS_WATCHDOG_GRACE", 1.0, 0.05
)
WATCHDOG_COOLDOWN_SECONDS = 600
MAX_CONSECUTIVE_POLL_FAILURES = 3
CACHE_HOME = Path(
    os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache"))
)
ARTWORK_DIR = CACHE_HOME / "waydroid-apple-music" / "artwork"
LOCAL_ARTWORK_DIR = CACHE_HOME / "waydroid-apple-music" / "session-artwork"
LOCAL_ARTWORK_MAX_FILES = 200
LOCAL_ARTWORK_MAX_BYTES = 20 * 1024 * 1024
LOCAL_ARTWORK_MAX_DIMENSION = 4096
CATALOG_ARTWORK_MAX_ENTRIES = 200
LOCAL_ARTWORK_HEADER_MAX_BYTES = 8192
LOCAL_ARTWORK_IMAGE_MAX_BYTES = 4 * 1024 * 1024
LOCAL_ARTWORK_STDOUT_MAX_BYTES = (
    LOCAL_ARTWORK_HEADER_MAX_BYTES + LOCAL_ARTWORK_IMAGE_MAX_BYTES + 64
)
LOCAL_ARTWORK_TIMEOUT_SECONDS = 3.0
LOCAL_ARTWORK_RETRY_DELAYS = (1.5, 4.0)
LOCAL_ARTWORK_NEGATIVE_TTL = 300.0
LOCAL_ARTWORK_DEX_FILENAME = "waydroid_media_artwork.dex"
LOCAL_ARTWORK_DEX_MAX_BYTES = 256 * 1024
LOCAL_ARTWORK_REMOTE_DEX = "/data/local/tmp/waydroid_media_artwork.dex"
LOCAL_ARTWORK_HELPER_CLASS = "MediaSessionArtworkHelper"
LOCAL_ARTWORK_TAG_RE = re.compile(r"^[A-Za-z0-9._:/-]+$")
LOCAL_ARTWORK_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
LOCAL_ARTWORK_TMP_RE = re.compile(r"^\.[0-9a-f]{40}\.tmp\.\d+\.\d+\.(?:jpg|png)$")
HELPER_STDIN_MAX_BYTES = 8192
HELPER_MAX_FIELD_CHARS = 512
HELPER_MAX_MEDIA_ID_CHARS = 512
HELPER_MAX_TAG_CHARS = 512
TRACK_ID_PREFIX = "/org/mpris/MediaPlayer2/WaydroidAppleMusic/Track/"
DEFAULT_ADB = shutil.which("adb") or "/usr/bin/adb"

ACTION_SEEK_TO = 1 << 8
PLAYBACK_STATE_NONE = 0
PLAYBACK_STATE_STOPPED = 1
PLAYBACK_STATE_PAUSED = 2
PLAYBACK_STATE_PLAYING = 3
PLAYBACK_STATE_BUFFERING = 6

CLOCK_FUTURE_TOLERANCE_MS = 2_000
CLOCK_FRESH_ANCHOR_MAX_SKEW_MS = 15_000
CLOCK_MAX_ANCHOR_AGE_MS = 6 * 3600 * 1000
CLOCK_DURATION_OVERSHOOT_MS = 30_000
CLOCK_SUSPEND_GAP_MS = 3_000

INT64_MAX = (1 << 63) - 1
MAX_DURATION_MS = INT64_MAX // 1000
MAX_POSITION_MS = INT64_MAX // 1000
MAX_POSITION_US = INT64_MAX

DURATION_CACHE_MAX_ENTRIES = 512
META_HELPER_TIMEOUT_SECONDS = 3.0
META_RETRY_DELAYS = (1.5, 4.0)
META_NEGATIVE_TTL = 300.0

SEEK_HELPER_TIMEOUT_SECONDS = 3.0
SEEK_CONFIRM_TIMEOUT_SECONDS = 2.5
SEEK_CONFIRM_TOLERANCE_US = 3_000_000
SEEK_SIGNIFICANT_DELTA_US = 1_500_000
SEEK_DEX_FAILURE_COOLDOWN_SECONDS = 30.0
EXTERNAL_SEEK_JUMP_US = 2_500_000
STATIONARY_EXTERNAL_SEEK_US = 50_000
BUFFERING_RESYNC_SECONDS = 1.5

_DEX_INFO_CACHE = None
_DEX_INFO_CACHE_LOCK = threading.Lock()


def _default_local_artwork_dex():
    for candidate in (
        _THIS_DIR / LOCAL_ARTWORK_DEX_FILENAME,
        _THIS_DIR.parent / "src" / LOCAL_ARTWORK_DEX_FILENAME,
    ):
        if candidate.is_file():
            return candidate
    return _THIS_DIR / LOCAL_ARTWORK_DEX_FILENAME


LOCAL_ARTWORK_DEX = _default_local_artwork_dex()


class MprisError(dbus.DBusException):
    _dbus_error_name = "org.mpris.MediaPlayer2.Error.Failed"


class MprisNotSupported(dbus.DBusException):
    _dbus_error_name = "org.mpris.MediaPlayer2.Error.NotSupported"


class WaydroidAppleMusic(dbus.service.Object):
    def __init__(self, bus_name):
        super().__init__(bus_name, OBJECT_PATH)
        self.adb = (
            os.environ.get("WAYDROID_APPLE_MPRIS_ADB", "").strip()
            or DEFAULT_ADB
        )
        self.serial = None
        self.session_active = False
        self.playback_status = "Stopped"
        self.playback_state_code = PLAYBACK_STATE_NONE
        self.position_us = 0
        self.position_known = False
        self.speed = 0.0
        self.playback_rate = 1.0
        self.position_time = time.monotonic()
        self.duration_us = 0
        self.can_seek_action = False
        self.session_tag = ""
        self.track_media_id = ""
        self.title = ""
        self.artist = ""
        self.album = ""
        self.art_url = ""
        self.description = ""
        self.artwork_cache = {}
        self.catalog_failures = {}
        self.last_catalog_request = 0.0
        self.local_artwork_cache = {}
        self.local_artwork_validation_cache = {}
        self.local_artwork_revision = 0
        self.local_dex_ready = False
        self.local_artwork_failures = {}
        self.local_artwork_attempts = {}
        self.local_artwork_next_retry = {}
        self.local_artwork_running = False
        self.local_artwork_pending = None
        self.local_artwork_running_request = None
        self.local_artwork_generation = 0
        self.local_artwork_dex_serial = None
        self.local_artwork_dex_sha256 = ""
        self.local_artwork_api_incompatible_serial = None
        self.local_artwork_last_serial = None
        self.local_artwork_last_tag = None
        self.published_serial = None
        self.published_session_tag = ""
        self.published_user_id = None
        self.published_track_id = ""
        self.track_instance_seq = 0
        self.published_active_item_id = None
        self.published_can_seek = False
        self.track_artwork_untrusted_generation = None
        self.local_artwork_lock = threading.Lock()
        self._ensure_seek_state()
        self.last_notification_poll = 0.0
        self.last_volume_check = 0.0
        self.audio_path_missing_since = None
        self.last_audio_recovery = 0.0
        self.audio_recovery_running = False
        self.consecutive_poll_failures = 0
        self.pipewire_playback_nodes = set()
        self.pipewire_monitor_ready = False
        self.pipewire_lock = threading.Lock()
        self.poll_running = False
        if AUDIO_WATCHDOG:
            threading.Thread(
                target=self._pipewire_monitor_worker, daemon=True
            ).start()
        threading.Thread(target=self._probe_local_dex_worker, daemon=True).start()
        GLib.timeout_add(1000, self.poll)

    def _probe_local_dex_worker(self):
        dex_path, _ = self._local_dex_info()
        GLib.idle_add(self._apply_local_dex_ready, dex_path is not None)

    def _apply_local_dex_ready(self, ready):
        self._ensure_local_artwork_state()
        old_can_seek = self.published_can_seek
        with self.local_artwork_lock:
            self.local_dex_ready = bool(ready)
        new_can_seek = self._can_seek()
        self.published_can_seek = new_can_seek
        if new_can_seek != old_can_seek:
            self.PropertiesChanged(
                PLAYER_IFACE, {"CanSeek": dbus.Boolean(new_can_seek)}, []
            )
        return False

    @staticmethod
    def _artwork_key(title, artist, album=""):
        identity = "\0".join(
            value.strip().casefold() for value in (title, artist, album)
        )
        return hashlib.sha1(identity.encode("utf-8")).hexdigest()

    def _cached_artwork(self, title, artist, album):
        if not title:
            return ""
        key = self._artwork_key(title, artist, album)
        cached = self.artwork_cache.get(key)
        if cached:
            return cached
        for suffix in (".jpg", ".png"):
            path = ARTWORK_DIR / f"{key}{suffix}"
            if path.is_file():
                uri = path.resolve().as_uri()
                self._bounded_cache_set(
                    self.artwork_cache, key, uri, max_entries=CATALOG_ARTWORK_MAX_ENTRIES
                )
                return uri
        return ""

    @staticmethod
    def _trim_artwork_cache(max_files=200, max_bytes=100 * 1024 * 1024):
        try:
            files = sorted(
                (
                    path
                    for path in ARTWORK_DIR.iterdir()
                    if path.is_file() and path.suffix in {".jpg", ".png"}
                ),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            return
        used = 0
        for index, path in enumerate(files):
            try:
                size = path.stat().st_size
                if index >= max_files or used + size > max_bytes:
                    path.unlink()
                else:
                    used += size
            except OSError:
                pass

    def _ensure_local_artwork_state(self):
        if not hasattr(self, "local_artwork_lock"):
            self.local_artwork_lock = threading.Lock()
        if not hasattr(self, "local_artwork_cache"):
            self.local_artwork_cache = {}
        if not hasattr(self, "local_artwork_validation_cache"):
            self.local_artwork_validation_cache = {}
        if not hasattr(self, "local_artwork_revision"):
            self.local_artwork_revision = 0
        if not hasattr(self, "local_dex_ready"):
            self.local_dex_ready = False
        if not hasattr(self, "local_artwork_failures"):
            self.local_artwork_failures = {}
        if not hasattr(self, "local_artwork_attempts"):
            self.local_artwork_attempts = {}
        if not hasattr(self, "local_artwork_next_retry"):
            self.local_artwork_next_retry = {}
        if not hasattr(self, "local_artwork_running"):
            self.local_artwork_running = False
        if not hasattr(self, "local_artwork_pending"):
            self.local_artwork_pending = None
        if not hasattr(self, "local_artwork_running_request"):
            self.local_artwork_running_request = None
        if not hasattr(self, "local_artwork_generation"):
            self.local_artwork_generation = 0
        if not hasattr(self, "local_artwork_dex_serial"):
            self.local_artwork_dex_serial = None
        if not hasattr(self, "local_artwork_dex_sha256"):
            self.local_artwork_dex_sha256 = ""
        if not hasattr(self, "local_artwork_api_incompatible_serial"):
            self.local_artwork_api_incompatible_serial = None
        if not hasattr(self, "local_artwork_last_serial"):
            self.local_artwork_last_serial = None
        if not hasattr(self, "local_artwork_last_tag"):
            self.local_artwork_last_tag = None
        if not hasattr(self, "published_serial"):
            self.published_serial = None
        if not hasattr(self, "published_session_tag"):
            self.published_session_tag = ""
        if not hasattr(self, "published_user_id"):
            self.published_user_id = None
        if not hasattr(self, "published_track_id"):
            self.published_track_id = ""
        if not hasattr(self, "track_instance_seq"):
            self.track_instance_seq = 0
        if not hasattr(self, "published_active_item_id"):
            self.published_active_item_id = None
        if not hasattr(self, "published_can_seek"):
            self.published_can_seek = False
        if not hasattr(self, "track_artwork_untrusted_generation"):
            self.track_artwork_untrusted_generation = None
        if not hasattr(self, "serial"):
            self.serial = None
        if not hasattr(self, "adb"):
            self.adb = DEFAULT_ADB
        self._ensure_seek_state()

    def _ensure_seek_state(self):
        if not hasattr(self, "playback_state_code"):
            self.playback_state_code = PLAYBACK_STATE_NONE
        if not hasattr(self, "position_known"):
            self.position_known = False
        if not hasattr(self, "playback_rate"):
            self.playback_rate = 1.0
        if not hasattr(self, "duration_us"):
            self.duration_us = 0
        if not hasattr(self, "can_seek_action"):
            self.can_seek_action = False
        if not hasattr(self, "session_tag"):
            self.session_tag = ""
        if not hasattr(self, "track_media_id"):
            self.track_media_id = ""
        if not hasattr(self, "raw_anchor"):
            self.raw_anchor = None
        if not hasattr(self, "last_confirmed_position_us"):
            self.last_confirmed_position_us = 0
        if not hasattr(self, "last_confirmed_position_time"):
            self.last_confirmed_position_time = 0.0
        if not hasattr(self, "last_confirmed_position_known"):
            self.last_confirmed_position_known = False
        if not hasattr(self, "last_confirmed_state_code"):
            self.last_confirmed_state_code = PLAYBACK_STATE_NONE
        if not hasattr(self, "last_confirmed_speed"):
            self.last_confirmed_speed = 0.0
        if not hasattr(self, "clock_incompatible_serial"):
            self.clock_incompatible_serial = None
        if not hasattr(self, "duration_cache"):
            self.duration_cache = {}
        if not hasattr(self, "media_id_cache"):
            self.media_id_cache = {}
        if not hasattr(self, "media_id_owner"):
            self.media_id_owner = {}
        if not hasattr(self, "media_id_unstable_serial"):
            self.media_id_unstable_serial = None
        if not hasattr(self, "verified_helper_meta"):
            self.verified_helper_meta = None
        if not hasattr(self, "verified_helper_meta_cache"):
            self.verified_helper_meta_cache = {}
        if not hasattr(self, "meta_running"):
            self.meta_running = False
        if not hasattr(self, "meta_pending"):
            self.meta_pending = None
        if not hasattr(self, "meta_running_request"):
            self.meta_running_request = None
        if not hasattr(self, "meta_attempts"):
            self.meta_attempts = {}
        if not hasattr(self, "meta_next_retry"):
            self.meta_next_retry = {}
        if not hasattr(self, "meta_failures"):
            self.meta_failures = {}
        if not hasattr(self, "seek_running"):
            self.seek_running = False
        if not hasattr(self, "seek_pending"):
            self.seek_pending = None
        if not hasattr(self, "seek_running_request"):
            self.seek_running_request = None
        if not hasattr(self, "seek_seq"):
            self.seek_seq = 0
        if not hasattr(self, "active_seek"):
            self.active_seek = None
        if not hasattr(self, "seek_api_incompatible_serial"):
            self.seek_api_incompatible_serial = None
        if not hasattr(self, "seek_timer_id"):
            self.seek_timer_id = None
        if not hasattr(self, "seek_dex_blocked_serial"):
            self.seek_dex_blocked_serial = None
        if not hasattr(self, "seek_dex_blocked_until"):
            self.seek_dex_blocked_until = 0.0
        if not hasattr(self, "seek_unsupported_generation"):
            self.seek_unsupported_generation = None
        if not hasattr(self, "seek_unsupported_actions"):
            self.seek_unsupported_actions = None
        if not hasattr(self, "last_actions"):
            self.last_actions = None
        if not hasattr(self, "seek_next_running"):
            self.seek_next_running = False
        if not hasattr(self, "seek_next_pending"):
            self.seek_next_pending = None
        if not hasattr(self, "seek_next_running_request"):
            self.seek_next_running_request = None
        if not hasattr(self, "seek_next_dispatched_generation"):
            self.seek_next_dispatched_generation = None
        if not hasattr(self, "last_poll_mono"):
            self.last_poll_mono = None
        if not hasattr(self, "last_poll_boot_ms"):
            self.last_poll_boot_ms = None
        if not hasattr(self, "clock_post_suspend_wait_fresh"):
            self.clock_post_suspend_wait_fresh = False
        if not hasattr(self, "buffering_started_mono"):
            self.buffering_started_mono = None
        if not hasattr(self, "dex_sync_lock"):
            self.dex_sync_lock = threading.Lock()
        if not hasattr(self, "title"):
            self.title = ""
        if not hasattr(self, "artist"):
            self.artist = ""
        if not hasattr(self, "album"):
            self.album = ""
        if not hasattr(self, "description"):
            self.description = ""
        if not hasattr(self, "art_url"):
            self.art_url = ""
        if not hasattr(self, "session_active"):
            self.session_active = False
        if not hasattr(self, "playback_status"):
            self.playback_status = "Stopped"
        if not hasattr(self, "position_us"):
            self.position_us = 0
        if not hasattr(self, "speed"):
            self.speed = 0.0
        if not hasattr(self, "position_time"):
            self.position_time = time.monotonic()

    @staticmethod
    def _validate_png_structure(image):
        if len(image) < 33 or not image.startswith(b"\x89PNG\r\n\x1a\n"):
            return None
        offset = 8
        total = len(image)
        width = 0
        height = 0
        color_type = -1
        bit_depth = 0
        saw_ihdr = False
        saw_idat = False
        saw_iend = False
        idat_chunks = []

        while offset + 12 <= total:
            length = struct.unpack(">I", image[offset : offset + 4])[0]
            chunk_type = image[offset + 4 : offset + 8]
            data_start = offset + 8
            data_end = data_start + length
            crc_end = data_end + 4
            if crc_end > total:
                return None
            chunk_data = image[data_start:data_end]
            expected_crc = struct.unpack(">I", image[data_end:crc_end])[0]
            if (zlib.crc32(chunk_type + chunk_data) & 0xFFFFFFFF) != expected_crc:
                return None

            if not saw_ihdr:
                if chunk_type != b"IHDR" or length != 13:
                    return None
                width, height, bit_depth, color_type, comp, flt, interlace = struct.unpack(
                    ">IIBBBBB", chunk_data
                )
                if (
                    width <= 0
                    or height <= 0
                    or width > LOCAL_ARTWORK_MAX_DIMENSION
                    or height > LOCAL_ARTWORK_MAX_DIMENSION
                ):
                    return None
                if comp != 0 or flt != 0 or interlace not in (0, 1):
                    return None
                if color_type not in (0, 2, 3, 4, 6) or bit_depth not in (1, 2, 4, 8, 16):
                    return None
                saw_ihdr = True
            elif chunk_type == b"IDAT":
                saw_idat = True
                idat_chunks.append(chunk_data)
            elif chunk_type == b"IEND":
                if length != 0:
                    return None
                saw_iend = True
                offset = crc_end
                break
            offset = crc_end

        if not (saw_ihdr and saw_idat and saw_iend) or offset != total:
            return None

        # Verify compressed IDAT stream integrity with bounded decompression
        channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color_type]
        bytes_per_row = 1 + ((width * channels * bit_depth + 7) // 8)
        # Allow slightly larger buffer for Adam7 interlaced images
        max_raw = min((LOCAL_ARTWORK_MAX_DIMENSION * 4 + 1) * LOCAL_ARTWORK_MAX_DIMENSION + 4096, (bytes_per_row * height) * 2 + 4096)
        decompressor = zlib.decompressobj()
        decompressed_len = 0
        try:
            for chunk in idat_chunks:
                out = decompressor.decompress(chunk, max_raw - decompressed_len + 1)
                decompressed_len += len(out)
                if decompressed_len > max_raw or decompressor.unconsumed_tail:
                    return None
            tail = decompressor.flush(max_raw - decompressed_len + 1)
            decompressed_len += len(tail)
            if not decompressor.eof or decompressed_len <= 0 or decompressed_len > max_raw:
                return None
        except zlib.error:
            return None
        return width, height

    @staticmethod
    def _validate_jpeg_structure(image):
        total = len(image)
        if total < 16 or not image.startswith(b"\xff\xd8\xff"):
            return None
        offset = 2
        width = 0
        height = 0
        saw_sof = False
        saw_sos = False
        sof_markers = {
            0xC0, 0xC1, 0xC2, 0xC3,
            0xC5, 0xC6, 0xC7,
            0xC9, 0xCA, 0xCB,
            0xCD, 0xCE, 0xCF,
        }
        standalone = {0x01, 0xD0, 0xD1, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7, 0xD8, 0xD9}

        while offset < total:
            if image[offset] != 0xFF:
                return None
            while offset < total and image[offset] == 0xFF:
                offset += 1
            if offset >= total:
                return None
            marker = image[offset]
            offset += 1
            if marker == 0xD9:  # EOI before SOS
                return None
            if marker in standalone:
                continue
            if offset + 2 > total:
                return None
            seg_len = struct.unpack(">H", image[offset : offset + 2])[0]
            if seg_len < 2 or offset + seg_len > total:
                return None
            if marker in sof_markers:
                if seg_len < 7:
                    return None
                height, width = struct.unpack(">HH", image[offset + 3 : offset + 7])
                if (
                    width <= 0
                    or height <= 0
                    or width > LOCAL_ARTWORK_MAX_DIMENSION
                    or height > LOCAL_ARTWORK_MAX_DIMENSION
                ):
                    return None
                saw_sof = True
            elif marker == 0xDA:  # SOS
                saw_sos = True
                offset += seg_len
                break
            offset += seg_len

        if not (saw_sof and saw_sos) or offset >= total:
            return None
        # Require EOI marker (0xFF 0xD9) at end of JPEG bitstream (allow trailing NUL/whitespace? No, strict EOI)
        if not image.endswith(b"\xff\xd9"):
            return None
        return width, height

    @classmethod
    def _decode_verify_image(cls, image, expected_format, actual_mime):
        if _PIL_IMAGE is not None:
            try:
                with _PIL_IMAGE.open(io.BytesIO(image)) as img:
                    if img.format != expected_format:
                        return False
                    w, h = img.size
                    if (
                        w <= 0
                        or h <= 0
                        or w > LOCAL_ARTWORK_MAX_DIMENSION
                        or h > LOCAL_ARTWORK_MAX_DIMENSION
                    ):
                        return False
                    img.load()
                return True
            except Exception:
                return False
        # Fallback to GdkPixbuf if Pillow is unavailable
        try:
            import gi
            gi.require_version("GdkPixbuf", "2.0")
            from gi.repository import GdkPixbuf

            loader = GdkPixbuf.PixbufLoader.new_with_mime_type(actual_mime)
            size_bad = [False]

            def on_size(_loader, w, h):
                if (
                    w <= 0
                    or h <= 0
                    or w > LOCAL_ARTWORK_MAX_DIMENSION
                    or h > LOCAL_ARTWORK_MAX_DIMENSION
                ):
                    size_bad[0] = True

            loader.connect("size-prepared", on_size)
            try:
                loader.write(image)
                loader.close()
                pb = loader.get_pixbuf()
                if size_bad[0] or pb is None:
                    return False
                return (
                    0 < pb.get_width() <= LOCAL_ARTWORK_MAX_DIMENSION
                    and 0 < pb.get_height() <= LOCAL_ARTWORK_MAX_DIMENSION
                )
            except Exception:
                try:
                    loader.close()
                except Exception:
                    pass
                return False
        except Exception:
            return True

    @classmethod
    def _validate_image_bytes(cls, image, expected_mime=""):
        if not isinstance(image, (bytes, bytearray)):
            return ""
        size = len(image)
        if size == 0 or size > LOCAL_ARTWORK_IMAGE_MAX_BYTES:
            return ""
        raw = bytes(image)
        if raw.startswith(b"\xff\xd8\xff"):
            suffix = ".jpg"
            actual_mime = "image/jpeg"
            expected_format = "JPEG"
            dims = cls._validate_jpeg_structure(raw)
        elif raw.startswith(b"\x89PNG\r\n\x1a\n"):
            suffix = ".png"
            actual_mime = "image/png"
            expected_format = "PNG"
            dims = cls._validate_png_structure(raw)
        else:
            return ""
        if expected_mime and expected_mime != actual_mime:
            return ""
        if dims is None:
            return ""
        if not cls._decode_verify_image(raw, expected_format, actual_mime):
            return ""
        return suffix

    @staticmethod
    def _is_cache_key_filename(name):
        stem, dot, ext = name.partition(".")
        if not dot or ext not in {"jpg", "png"}:
            return False
        return len(stem) == 40 and all(c in "0123456789abcdef" for c in stem)

    @staticmethod
    def _safe_artwork_group(st, *, require_private=False):
        if not require_private and not (st.st_mode & 0o020):
            return True
        if grp is None or pwd is None or st.st_gid != os.getegid():
            return False
        try:
            username = pwd.getpwuid(os.geteuid()).pw_name
            group = grp.getgrgid(st.st_gid)
            # Include users whose primary group is this group as well as explicit members.
            return all(name == username for name in group.gr_mem) and all(
                entry.pw_name == username for entry in pwd.getpwall()
                if entry.pw_gid == st.st_gid
            )
        except (KeyError, OSError):
            return False

    @staticmethod
    def _open_safe_artwork_dir_fd(target_dir, *, create=False):
        target_dir = Path(target_dir)
        parent = target_dir.parent
        euid = os.geteuid()
        parent_fd = None
        try:
            if create:
                parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            p_st = os.fstat(parent_fd)
            sticky = bool(p_st.st_mode & stat.S_ISVTX)
            if not stat.S_ISDIR(p_st.st_mode):
                return None
            if not sticky:
                if (p_st.st_uid != euid or p_st.st_mode & 0o002
                        or not WaydroidAppleMusic._safe_artwork_group(p_st)):
                    return None
                if create and parent.name == "waydroid-apple-music":
                    os.fchmod(parent_fd, 0o700)
            if create:
                try:
                    os.mkdir(target_dir.name, 0o700, dir_fd=parent_fd)
                except FileExistsError:
                    pass
            dir_fd = os.open(target_dir.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
            try:
                st = os.fstat(dir_fd)
                if (not stat.S_ISDIR(st.st_mode) or st.st_uid != euid
                        or st.st_mode & 0o002
                        or (st.st_mode & 0o070 and not WaydroidAppleMusic._safe_artwork_group(st, require_private=True))):
                    os.close(dir_fd)
                    return None
                if create:
                    os.fchmod(dir_fd, 0o700)
                return dir_fd
            except BaseException:
                os.close(dir_fd)
                raise
        except OSError:
            return None
        finally:
            if parent_fd is not None:
                os.close(parent_fd)

    @classmethod
    def _trim_local_artwork_cache(
        cls,
        cache_dir=None,
        max_files=LOCAL_ARTWORK_MAX_FILES,
        max_bytes=LOCAL_ARTWORK_MAX_BYTES,
    ):
        target_dir = Path(cache_dir) if cache_dir is not None else LOCAL_ARTWORK_DIR
        dir_fd = cls._open_safe_artwork_dir_fd(target_dir, create=False)
        if dir_fd is None:
            return
        try:
            now = time.time()
            files = []
            for name in os.listdir(dir_fd):
                try:
                    st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    continue
                if LOCAL_ARTWORK_TMP_RE.fullmatch(name):
                    if now - st.st_mtime > 60:
                        try:
                            os.unlink(name, dir_fd=dir_fd)
                        except OSError:
                            pass
                    continue
                if cls._is_cache_key_filename(name):
                    files.append((st.st_mtime, st.st_size, name))
            files.sort(key=lambda item: item[0], reverse=True)
            used = 0
            for index, (_, size, name) in enumerate(files):
                try:
                    if index >= max_files or used + size > max_bytes:
                        os.unlink(name, dir_fd=dir_fd)
                    else:
                        used += size
                except OSError:
                    pass
        except OSError:
            return
        finally:
            os.close(dir_fd)

    @classmethod
    def _local_artwork_key(cls, serial, session_tag, title, artist, album=""):
        text_key = cls._artwork_key(title, artist, album)
        scoped = "\0".join((serial or "", session_tag or "", text_key))
        return hashlib.sha1(scoped.encode("utf-8")).hexdigest()

    @staticmethod
    def _source_cache_key(serial, session_tag, track_key):
        return (serial or "", session_tag or "", track_key or "")

    @staticmethod
    def _is_valid_session_tag(tag):
        if not isinstance(tag, str) or not tag or len(tag) > HELPER_MAX_TAG_CHARS:
            return False
        return not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in tag)

    def _cached_local_artwork(self, title, artist, album, *, serial=None, session_tag=None):
        if not title:
            return ""
        self._ensure_local_artwork_state()
        if serial is not None or session_tag is not None:
            if not serial or not self._is_valid_session_tag(session_tag):
                return ""
            key = self._local_artwork_key(serial, session_tag, title, artist, album)
        else:
            key = self._artwork_key(title, artist, album)

        dir_fd = self._open_safe_artwork_dir_fd(LOCAL_ARTWORK_DIR, create=False)
        if dir_fd is None:
            with self.local_artwork_lock:
                self.local_artwork_cache.pop(key, None)
            return ""

        euid = os.geteuid()
        try:
            resolved_dir = LOCAL_ARTWORK_DIR.resolve()
            for suffix, expected_mime in ((".jpg", "image/jpeg"), (".png", "image/png")):
                filename = f"{key}{suffix}"
                cache_entry_key = f"{resolved_dir}/{filename}"
                try:
                    st = os.stat(filename, dir_fd=dir_fd, follow_symlinks=False)
                except OSError:
                    continue
                if (
                    stat.S_ISLNK(st.st_mode)
                    or not stat.S_ISREG(st.st_mode)
                    or st.st_uid != euid
                    or (st.st_mode & 0o022) != 0
                ):
                    continue
                if st.st_size <= 0 or st.st_size > LOCAL_ARTWORK_IMAGE_MAX_BYTES:
                    continue

                file_version = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
                with self.local_artwork_lock:
                    cached_validation = self.local_artwork_validation_cache.get(cache_entry_key)
                if cached_validation is not None and cached_validation[0] == file_version:
                    if cached_validation[1]:
                        uri = cached_validation[2]
                        with self.local_artwork_lock:
                            self._bounded_cache_set(
                                self.local_artwork_cache,
                                key,
                                uri,
                                max_entries=LOCAL_ARTWORK_MAX_FILES,
                            )
                        return uri
                    continue

                file_fd = None
                try:
                    file_fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
                    fst = os.fstat(file_fd)
                    if (
                        not stat.S_ISREG(fst.st_mode)
                        or fst.st_uid != euid
                        or (fst.st_mode & 0o022) != 0
                        or fst.st_dev != st.st_dev
                        or fst.st_ino != st.st_ino
                        or fst.st_size <= 0
                        or fst.st_size > LOCAL_ARTWORK_IMAGE_MAX_BYTES
                    ):
                        continue
                    with os.fdopen(file_fd, "rb") as fp:
                        file_fd = None
                        data = fp.read(LOCAL_ARTWORK_IMAGE_MAX_BYTES + 1)
                    if len(data) > LOCAL_ARTWORK_IMAGE_MAX_BYTES:
                        valid = False
                    else:
                        valid = bool(
                            self._validate_image_bytes(data, expected_mime=expected_mime)
                        )
                except OSError:
                    continue
                finally:
                    if file_fd is not None:
                        os.close(file_fd)

                uri = (resolved_dir / filename).as_uri() if valid else ""
                with self.local_artwork_lock:
                    self._bounded_cache_set(
                        self.local_artwork_validation_cache,
                        cache_entry_key,
                        (file_version, valid, uri),
                        max_entries=LOCAL_ARTWORK_MAX_FILES,
                    )
                    if valid:
                        self._bounded_cache_set(
                            self.local_artwork_cache,
                            key,
                            uri,
                            max_entries=LOCAL_ARTWORK_MAX_FILES,
                        )
                if valid:
                    return uri
        finally:
            os.close(dir_fd)

        with self.local_artwork_lock:
            self.local_artwork_cache.pop(key, None)
        return ""

    @classmethod
    def _store_local_artwork(cls, key, image, suffix, cache_dir=None):
        if suffix not in {".jpg", ".png"}:
            return ""
        expected_mime = "image/jpeg" if suffix == ".jpg" else "image/png"
        if not cls._validate_image_bytes(image, expected_mime=expected_mime):
            return ""
        target_dir = Path(cache_dir) if cache_dir is not None else LOCAL_ARTWORK_DIR
        dir_fd = cls._open_safe_artwork_dir_fd(target_dir, create=True)
        if dir_fd is None:
            return ""
        target_name = f"{key}{suffix}"
        tmp_name = f".{key}.tmp.{os.getpid()}.{threading.get_ident()}{suffix}"
        try:
            try:
                existing_st = os.stat(target_name, dir_fd=dir_fd, follow_symlinks=False)
                if stat.S_ISLNK(existing_st.st_mode):
                    return ""
            except FileNotFoundError:
                pass
            descriptor = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=dir_fd,
            )
            try:
                os.fchmod(descriptor, 0o600)
                with os.fdopen(descriptor, "wb") as artwork_file:
                    artwork_file.write(image)
            except BaseException:
                try:
                    os.unlink(tmp_name, dir_fd=dir_fd)
                except OSError:
                    pass
                raise
            os.replace(tmp_name, target_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            other_suffix = ".png" if suffix == ".jpg" else ".jpg"
            other_name = f"{key}{other_suffix}"
            try:
                other_st = os.stat(other_name, dir_fd=dir_fd, follow_symlinks=False)
                if not stat.S_ISLNK(other_st.st_mode):
                    os.unlink(other_name, dir_fd=dir_fd)
            except OSError:
                pass
            uri = (target_dir.resolve() / target_name).as_uri()
        except OSError:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
            return ""
        finally:
            os.close(dir_fd)
        cls._trim_local_artwork_cache(cache_dir=target_dir)
        return uri

    @staticmethod
    def _local_dex_info():
        global _DEX_INFO_CACHE
        dex_path = Path(LOCAL_ARTWORK_DEX)
        try:
            if not dex_path.is_file():
                return None, ""
            stat_info = dex_path.stat()
            size = stat_info.st_size
            if size <= 0 or size > LOCAL_ARTWORK_DEX_MAX_BYTES:
                return None, ""
            cache_key = (str(dex_path), stat_info.st_mtime_ns, size)
            with _DEX_INFO_CACHE_LOCK:
                if _DEX_INFO_CACHE is not None and _DEX_INFO_CACHE[0] == cache_key:
                    return dex_path, _DEX_INFO_CACHE[1]
            data = dex_path.read_bytes()
            if not data.startswith(b"dex\n"):
                return None, ""
            digest = hashlib.sha256(data).hexdigest()
            with _DEX_INFO_CACHE_LOCK:
                _DEX_INFO_CACHE = (cache_key, digest)
            return dex_path, digest
        except OSError:
            return None, ""

    @staticmethod
    def _parse_sha256_output(output):
        if not output:
            return ""
        first_line = output.strip().splitlines()[0].strip() if output.strip() else ""
        token = first_line.split()[0].lower() if first_line else ""
        return token if LOCAL_ARTWORK_SHA256_RE.fullmatch(token) else ""

    def _run_serial_adb(self, serial, *adb_args, timeout=5):
        if not serial or not os.path.isfile(self.adb):
            return None
        return self._run([self.adb, "-s", serial, *adb_args], timeout=timeout)

    def _ensure_remote_dex(
        self, serial, dex_path, expected_sha, deadline=None, cancel_check=None
    ):
        self._ensure_local_artwork_state()

        def _aborted():
            if cancel_check is not None and not cancel_check():
                return "stale"
            if deadline is not None and time.monotonic() >= deadline:
                return "timeout"
            return ""

        abort = _aborted()
        if abort:
            return abort

        acquired = False
        while not acquired:
            abort = _aborted()
            if abort:
                return abort
            if deadline is None and cancel_check is None:
                acquired = self.dex_sync_lock.acquire()
            else:
                wait_slice = 0.05
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return "timeout"
                    wait_slice = min(wait_slice, remaining)
                acquired = self.dex_sync_lock.acquire(timeout=wait_slice)

        try:
            def _step_timeout(default_timeout):
                if deadline is None:
                    return default_timeout
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return 0.0
                return min(default_timeout, remaining)

            abort = _aborted()
            if abort:
                return abort
            t = _step_timeout(3)
            if t <= 0:
                return "timeout"
            check = self._run_serial_adb(
                serial, "shell", "sha256sum", LOCAL_ARTWORK_REMOTE_DEX, timeout=t
            )
            remote_sha = self._parse_sha256_output(check.stdout if check else "")
            if remote_sha != expected_sha:
                abort = _aborted()
                if abort:
                    return abort
                remote_tmp = f"{LOCAL_ARTWORK_REMOTE_DEX}.tmp"
                t = _step_timeout(3)
                if t <= 0:
                    return "timeout"
                self._run_serial_adb(serial, "shell", "rm", "-f", remote_tmp, timeout=t)

                abort = _aborted()
                if abort:
                    return abort
                t = _step_timeout(5)
                if t <= 0:
                    return "timeout"
                pushed = self._run_serial_adb(
                    serial, "push", str(dex_path), remote_tmp, timeout=t
                )
                if pushed is None:
                    return "timeout" if (deadline is not None and time.monotonic() >= deadline) else "push_failed"

                abort = _aborted()
                if abort:
                    return abort
                t = _step_timeout(3)
                if t <= 0:
                    return "timeout"
                chmod_res = self._run_serial_adb(
                    serial, "shell", "chmod", "400", remote_tmp, timeout=t
                )
                if chmod_res is None:
                    cleanup_t = _step_timeout(1)
                    if cleanup_t > 0:
                        self._run_serial_adb(serial, "shell", "rm", "-f", remote_tmp, timeout=cleanup_t)
                    return "timeout" if (deadline is not None and time.monotonic() >= deadline) else "chmod_failed"

                abort = _aborted()
                if abort:
                    return abort
                t = _step_timeout(3)
                if t <= 0:
                    return "timeout"
                moved = self._run_serial_adb(
                    serial, "shell", "mv", "-f", remote_tmp, LOCAL_ARTWORK_REMOTE_DEX, timeout=t
                )
                if moved is None:
                    cleanup_t = _step_timeout(1)
                    if cleanup_t > 0:
                        self._run_serial_adb(serial, "shell", "rm", "-f", remote_tmp, timeout=cleanup_t)
                    return "timeout" if (deadline is not None and time.monotonic() >= deadline) else "push_failed"

                abort = _aborted()
                if abort:
                    return abort
                t = _step_timeout(3)
                if t <= 0:
                    return "timeout"
                verify = self._run_serial_adb(
                    serial, "shell", "sha256sum", LOCAL_ARTWORK_REMOTE_DEX, timeout=t
                )
                remote_sha = self._parse_sha256_output(verify.stdout if verify else "")
                if remote_sha != expected_sha:
                    if deadline is not None and time.monotonic() >= deadline:
                        return "timeout"
                    print(
                        "Local artwork DEX SHA-256 verification failed; refusing execution",
                        flush=True,
                    )
                    return "dex_mismatch"

            abort = _aborted()
            if abort:
                return abort
            with self.local_artwork_lock:
                self.local_artwork_dex_serial = serial
                self.local_artwork_dex_sha256 = expected_sha
                if self.seek_dex_blocked_serial == serial:
                    self.seek_dex_blocked_serial = None
                    self.seek_dex_blocked_until = 0.0
            return "ok"
        finally:
            self.dex_sync_lock.release()

    @staticmethod
    def _run_bounded_bytes(
        args,
        timeout=LOCAL_ARTWORK_TIMEOUT_SECONDS,
        max_bytes=LOCAL_ARTWORK_STDOUT_MAX_BYTES,
        stdin_bytes=None,
    ):
        if timeout <= 0:
            return "timeout", None
        if stdin_bytes is not None:
            if not isinstance(stdin_bytes, (bytes, bytearray)) or len(stdin_bytes) > HELPER_STDIN_MAX_BYTES:
                return "invalid_args", None
        try:
            proc = subprocess.Popen(
                args,
                stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            return "exec_error", None

        chunks = []
        total = 0
        deadline = time.monotonic() + timeout
        selector = selectors.DefaultSelector()
        stdin_view = memoryview(stdin_bytes) if stdin_bytes is not None else None
        stdin_offset = 0
        stdout_open = True
        stdin_open = stdin_bytes is not None and proc.stdin is not None
        try:
            assert proc.stdout is not None
            os.set_blocking(proc.stdout.fileno(), False)
            selector.register(proc.stdout, selectors.EVENT_READ, data="stdout")
            if stdin_open:
                assert proc.stdin is not None
                if len(stdin_view) == 0:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
                    stdin_open = False
                else:
                    os.set_blocking(proc.stdin.fileno(), False)
                    selector.register(proc.stdin, selectors.EVENT_WRITE, data="stdin")
            while stdout_open:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    proc.kill()
                    try:
                        proc.wait(timeout=1)
                    except subprocess.SubprocessError:
                        pass
                    return "timeout", None
                events = selector.select(timeout=min(remaining, 0.25))
                if not events:
                    if proc.poll() is not None and not stdin_open:
                        break
                    continue
                for key, _mask in events:
                    if key.data == "stdin":
                        assert proc.stdin is not None
                        try:
                            written = os.write(
                                proc.stdin.fileno(), stdin_view[stdin_offset:]
                            )
                            stdin_offset += written
                            if stdin_offset >= len(stdin_view):
                                selector.unregister(proc.stdin)
                                proc.stdin.close()
                                stdin_open = False
                        except BlockingIOError:
                            continue
                        except OSError:
                            try:
                                selector.unregister(proc.stdin)
                            except (KeyError, ValueError):
                                pass
                            try:
                                proc.stdin.close()
                            except OSError:
                                pass
                            stdin_open = False
                    elif key.data == "stdout":
                        try:
                            data = os.read(proc.stdout.fileno(), 65536)
                        except BlockingIOError:
                            continue
                        if not data:
                            try:
                                selector.unregister(proc.stdout)
                            except (KeyError, ValueError):
                                pass
                            stdout_open = False
                            break
                        total += len(data)
                        if total > max_bytes:
                            proc.kill()
                            try:
                                proc.wait(timeout=1)
                            except subprocess.SubprocessError:
                                pass
                            return "overflow", None
                        chunks.append(data)
            if stdin_open and proc.stdin is not None:
                try:
                    selector.unregister(proc.stdin)
                except (KeyError, ValueError):
                    pass
                try:
                    proc.stdin.close()
                except OSError:
                    pass
                stdin_open = False
            remaining = max(0.05, deadline - time.monotonic())
            try:
                returncode = proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=1)
                except subprocess.SubprocessError:
                    pass
                return "timeout", None
        finally:
            try:
                selector.close()
            except OSError:
                pass
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass

        if returncode != 0:
            return "exec_error", None
        return "ok", b"".join(chunks)

    @staticmethod
    def _sanitize_duration_ms(value):
        if (
            isinstance(value, int)
            and not isinstance(value, bool)
            and 0 < value <= MAX_DURATION_MS
        ):
            return value
        return 0

    @staticmethod
    def _sanitize_position_ms(value):
        if (
            isinstance(value, int)
            and not isinstance(value, bool)
            and 0 <= value <= MAX_POSITION_MS
        ):
            return value
        return None

    @staticmethod
    def _clamp_int64_us(value):
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return 0
        if isinstance(value, float) and not math.isfinite(value):
            return 0
        ival = int(value)
        if ival <= 0:
            return 0
        if ival > MAX_POSITION_US:
            return MAX_POSITION_US
        return ival

    @staticmethod
    def _validate_helper_meta_fields(header):
        for field in ("title", "artist", "album", "media_id"):
            if field in header and header[field] is not None:
                if not isinstance(header[field], str):
                    return False
        if "media_id_truncated" in header and not isinstance(
            header["media_id_truncated"], bool
        ):
            return False
        if "duration_ms" in header and header["duration_ms"] is not None:
            if not isinstance(header["duration_ms"], int) or isinstance(
                header["duration_ms"], bool
            ):
                return False
        return True

    @staticmethod
    def _b64url_encode(value):
        if not value:
            return ""
        return base64.urlsafe_b64encode(value.encode("utf-8")).decode("ascii")

    @staticmethod
    def _bounded_cache_set(cache, key, value, max_entries=DURATION_CACHE_MAX_ENTRIES):
        if key in cache:
            del cache[key]
        cache[key] = value
        while len(cache) > max_entries:
            cache.pop(next(iter(cache)))

    @classmethod
    def _parse_json_header(cls, raw):
        if not isinstance(raw, (bytes, bytearray)) or not raw:
            return None, None
        newline_index = raw.find(b"\n", 0, LOCAL_ARTWORK_HEADER_MAX_BYTES + 1)
        if newline_index < 0 or newline_index > LOCAL_ARTWORK_HEADER_MAX_BYTES:
            return None, None
        header_bytes = bytes(raw[:newline_index])
        body = bytes(raw[newline_index + 1 :])
        try:
            header = json.loads(header_bytes.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None, None
        if not isinstance(header, dict):
            return None, None
        return header, body

    @staticmethod
    def _extract_exact_media_id(header):
        truncated = bool(header.get("media_id_truncated", False))
        raw_id = str(header.get("media_id", "") or "").strip()
        if truncated or len(raw_id) > HELPER_MAX_MEDIA_ID_CHARS:
            return "", True
        return raw_id, False

    @classmethod
    def _parse_local_artwork_response(cls, raw):
        header, body = cls._parse_json_header(raw)
        if header is None or body is None:
            return "malformed", None
        status = header.get("status")
        if not isinstance(status, str):
            return "malformed", None
        if status != "ok":
            if body:
                return "malformed", None
            if status == "api_incompatible":
                return "api_incompatible", None
            if status in {"no_artwork", "no_metadata"}:
                if not cls._validate_helper_meta_fields(header):
                    return "malformed", None
                media_id, media_id_truncated = cls._extract_exact_media_id(header)
                parsed = dict(header)
                parsed["media_id"] = media_id
                parsed["media_id_truncated"] = media_id_truncated
                parsed["duration_ms"] = cls._sanitize_duration_ms(
                    header.get("duration_ms")
                )
                return "no_artwork", parsed
            if status in {"no_session", "ambiguous_session", "session_mismatch"}:
                return "session_unavailable", None
            return "helper_error", None

        if not cls._validate_helper_meta_fields(header):
            return "malformed", None

        declared_size = header.get("size")
        if (
            not isinstance(declared_size, int)
            or isinstance(declared_size, bool)
            or declared_size <= 0
            or declared_size > LOCAL_ARTWORK_IMAGE_MAX_BYTES
        ):
            return "malformed", None
        if len(body) != declared_size:
            return "malformed", None

        mime = header.get("mime", "")
        if not isinstance(mime, str) or mime not in {"image/jpeg", "image/png"}:
            return "malformed", None
        suffix = cls._validate_image_bytes(body, expected_mime=mime)
        if not suffix:
            return "invalid_image", None

        media_id, media_id_truncated = cls._extract_exact_media_id(header)
        return "ok", {
            "title": str(header.get("title", "") or ""),
            "artist": str(header.get("artist", "") or ""),
            "album": str(header.get("album", "") or ""),
            "media_id": media_id,
            "media_id_truncated": media_id_truncated,
            "duration_ms": cls._sanitize_duration_ms(header.get("duration_ms")),
            "suffix": suffix,
            "image": body,
        }

    @classmethod
    def _parse_meta_response(cls, raw):
        header, body = cls._parse_json_header(raw)
        if header is None or body is None or body:
            return "malformed", None
        status = header.get("status")
        if not isinstance(status, str):
            return "malformed", None
        if status == "api_incompatible":
            return "api_incompatible", None
        if status == "no_metadata":
            return "no_metadata", None
        if status in {"no_session", "ambiguous_session", "session_mismatch"}:
            return "session_unavailable", None
        if status != "ok":
            return "helper_error", None
        if not cls._validate_helper_meta_fields(header):
            return "malformed", None
        media_id, media_id_truncated = cls._extract_exact_media_id(header)
        return "ok", {
            "title": str(header.get("title", "") or ""),
            "artist": str(header.get("artist", "") or ""),
            "album": str(header.get("album", "") or ""),
            "media_id": media_id,
            "media_id_truncated": media_id_truncated,
            "duration_ms": cls._sanitize_duration_ms(header.get("duration_ms")),
        }

    @classmethod
    def _parse_seek_response(cls, raw):
        header, body = cls._parse_json_header(raw)
        if header is None or body is None or body:
            return "malformed", None
        status = header.get("status")
        if not isinstance(status, str):
            return "malformed", None
        if status == "api_incompatible":
            return "api_incompatible", None
        if status in {"no_session", "ambiguous_session", "session_mismatch"}:
            return "session_unavailable", None
        if status in {
            "stale_track",
            "seek_unsupported",
            "no_playback_state",
            "no_metadata",
            "seek_failed",
            "invalid_args",
        }:
            if not cls._validate_helper_meta_fields(header):
                return "malformed", None
            media_id, media_id_truncated = cls._extract_exact_media_id(header)
            parsed = dict(header)
            parsed["media_id"] = media_id
            parsed["media_id_truncated"] = media_id_truncated
            parsed["duration_ms"] = cls._sanitize_duration_ms(
                header.get("duration_ms")
            )
            return status, parsed
        if status != "dispatched":
            return "helper_error", None
        if not cls._validate_helper_meta_fields(header):
            return "malformed", None
        requested_ms = cls._sanitize_position_ms(header.get("requested_ms"))
        if requested_ms is None:
            return "malformed", None
        media_id, media_id_truncated = cls._extract_exact_media_id(header)
        return "dispatched", {
            "requested_ms": requested_ms,
            "title": str(header.get("title", "") or ""),
            "artist": str(header.get("artist", "") or ""),
            "album": str(header.get("album", "") or ""),
            "media_id": media_id,
            "media_id_truncated": media_id_truncated,
            "duration_ms": cls._sanitize_duration_ms(header.get("duration_ms")),
        }

    @classmethod
    def _helper_metadata_matches(cls, parsed, request):
        helper_title = cls._normalize(parsed.get("title", ""))
        helper_artist = cls._normalize(parsed.get("artist", ""))
        helper_album = cls._normalize(parsed.get("album", ""))
        req_title = cls._normalize(request.get("title", ""))
        req_artist = cls._normalize(request.get("artist", ""))
        req_album = cls._normalize(request.get("album", ""))
        req_description = cls._normalize(request.get("description", ""))

        if not helper_title:
            return False
        expected_media_id = str(request.get("expected_media_id", "") or "").strip()
        helper_media_id = str(parsed.get("media_id", "") or "").strip()
        if expected_media_id:
            if parsed.get("media_id_truncated"):
                return False
            if helper_media_id and helper_media_id != expected_media_id:
                return False
        if (helper_title == req_title
                and (not helper_artist or not req_artist or helper_artist == req_artist)
                and (not helper_album or not req_album or helper_album == req_album)):
            return True
        if helper_artist:
            combined = cls._normalize(f"{parsed.get('title', '')}, {parsed.get('artist', '')}")
            if req_description == combined or req_description.startswith(f"{combined}, "):
                if not helper_album:
                    return True
                full = cls._normalize(
                    f"{parsed.get('title', '')}, {parsed.get('artist', '')}, {parsed.get('album', '')}"
                )
                if req_description == full:
                    return True
        return False

    def _helper_adb_cmd(self, serial):
        remote_cmd = (
            f"CLASSPATH={shlex.quote(LOCAL_ARTWORK_REMOTE_DEX)} "
            f"app_process /system/bin {LOCAL_ARTWORK_HELPER_CLASS} --stdin"
        )
        return [self.adb, "-s", serial, "shell", "-T", "-e", "none", remote_cmd]

    @classmethod
    def _build_helper_stdin(
        cls,
        mode,
        *,
        session_tag,
        pos_ms=None,
        media_id="",
        title="",
        artist="",
        album="",
    ):
        if mode not in {"artwork", "meta", "seek"}:
            return None
        if not cls._is_valid_session_tag(session_tag):
            return None
        tokens = [
            "v=1",
            f"mode={mode}",
            f"pkg={PACKAGE}",
            f"tag={cls._b64url_encode(session_tag)}",
        ]
        if mode == "seek":
            if (
                not isinstance(pos_ms, int)
                or isinstance(pos_ms, bool)
                or pos_ms < 0
            ):
                return None
            clean_title = str(title or "").strip()
            clean_artist = str(artist or "").strip()
            clean_album = str(album or "").strip()
            clean_media_id = str(media_id or "").strip()
            if not clean_title or len(clean_title) > HELPER_MAX_FIELD_CHARS:
                return None
            if len(clean_artist) > HELPER_MAX_FIELD_CHARS:
                return None
            if len(clean_album) > HELPER_MAX_FIELD_CHARS:
                return None
            if len(clean_media_id) > HELPER_MAX_MEDIA_ID_CHARS:
                return None
            tokens.append(f"pos={pos_ms}")
            tokens.append(f"title={cls._b64url_encode(clean_title)}")
            if clean_media_id:
                tokens.append(f"media_id={cls._b64url_encode(clean_media_id)}")
            if clean_artist:
                tokens.append(f"artist={cls._b64url_encode(clean_artist)}")
            if clean_album:
                tokens.append(f"album={cls._b64url_encode(clean_album)}")
        payload = (" ".join(tokens) + "\n").encode("ascii")
        if len(payload) > HELPER_STDIN_MAX_BYTES:
            return None
        return payload

    def _run_local_artwork_helper(self, serial, session_tag="", timeout=LOCAL_ARTWORK_TIMEOUT_SECONDS):
        if not serial or not os.path.isfile(self.adb):
            return "exec_error", None
        stdin_bytes = self._build_helper_stdin("artwork", session_tag=session_tag)
        if stdin_bytes is None:
            return "session_unavailable", None
        cmd = self._helper_adb_cmd(serial)
        status, raw = self._run_bounded_bytes(
            cmd,
            timeout=timeout,
            max_bytes=LOCAL_ARTWORK_STDOUT_MAX_BYTES,
            stdin_bytes=stdin_bytes,
        )
        if status != "ok":
            return status, None
        return self._parse_local_artwork_response(raw)

    def _run_meta_helper(self, serial, session_tag="", timeout=META_HELPER_TIMEOUT_SECONDS):
        if not serial or not os.path.isfile(self.adb):
            return "exec_error", None
        stdin_bytes = self._build_helper_stdin("meta", session_tag=session_tag)
        if stdin_bytes is None:
            return "session_unavailable", None
        cmd = self._helper_adb_cmd(serial)
        status, raw = self._run_bounded_bytes(
            cmd,
            timeout=timeout,
            max_bytes=LOCAL_ARTWORK_HEADER_MAX_BYTES + 64,
            stdin_bytes=stdin_bytes,
        )
        if status != "ok":
            return status, None
        return self._parse_meta_response(raw)

    def _run_seek_helper(self, request):
        serial = request.get("serial")
        if not serial or not os.path.isfile(self.adb):
            return "exec_error", None
        dispatch_deadline = request.get("dispatch_deadline")
        if dispatch_deadline is not None:
            remaining = dispatch_deadline - time.monotonic()
            if remaining <= 0:
                return "timeout", None
            timeout = min(SEEK_HELPER_TIMEOUT_SECONDS, remaining)
        else:
            timeout = SEEK_HELPER_TIMEOUT_SECONDS
        pos_ms = max(0, int(request["target_us"] // 1000))
        stdin_bytes = self._build_helper_stdin(
            "seek",
            session_tag=request.get("session_tag", ""),
            pos_ms=pos_ms,
            media_id=request.get("media_id", ""),
            title=request.get("title", ""),
            artist=request.get("artist", ""),
            album=request.get("album", ""),
        )
        if stdin_bytes is None:
            return "invalid_args", None
        if request.get("seq") is not None and not self._is_seek_request_current(request):
            return "stale", None
        cmd = self._helper_adb_cmd(serial)
        status, raw = self._run_bounded_bytes(
            cmd,
            timeout=timeout,
            max_bytes=LOCAL_ARTWORK_HEADER_MAX_BYTES + 64,
            stdin_bytes=stdin_bytes,
        )
        if status != "ok":
            return status, None
        return self._parse_seek_response(raw)

    def _is_local_artwork_request_current(self, request):
        self._ensure_local_artwork_state()
        req_serial = request.get("serial")
        req_tag = request.get("session_tag", "")
        with self.local_artwork_lock:
            if (
                not req_serial
                or self.local_artwork_generation != request["generation"]
                or self.published_serial != req_serial
                or self.serial != req_serial
                or not self.session_active
            ):
                return False
            if self.published_user_id != 0:
                return False
            if not self._is_valid_session_tag(req_tag) or self.published_session_tag != req_tag:
                return False
            return True

    def _is_seek_request_current_locked(
        self, request, *, now_mono=None, require_latest=True, check_dispatch_deadline=True
    ):
        now = time.monotonic() if now_mono is None else now_mono
        if check_dispatch_deadline:
            dispatch_deadline = request.get("dispatch_deadline")
            if dispatch_deadline is not None and now >= dispatch_deadline:
                return False
        confirm_deadline = request.get("confirm_deadline")
        if confirm_deadline is not None and now >= confirm_deadline:
            return False
        active = self.active_seek
        if active is None:
            return False
        req_seq = request.get("seq")
        if require_latest:
            if active.get("seq") != req_seq:
                return False
            if self.seek_seq != req_seq:
                return False
            if (
                self.seek_pending is not None
                and self.seek_pending.get("seq") != req_seq
            ):
                return False
        req_serial = request.get("serial")
        req_tag = request.get("session_tag", "")
        if (
            not req_serial
            or self.local_artwork_generation != request["generation"]
            or self.published_serial != req_serial
            or self.serial != req_serial
            or not self.session_active
            or self.published_user_id != 0
            or not self._is_valid_session_tag(req_tag)
            or self.published_session_tag != req_tag
            or self.playback_status not in ("Playing", "Paused")
            or not self.can_seek_action
            or not self.last_confirmed_position_known
            or self.duration_us <= 0
            or self.seek_api_incompatible_serial == req_serial
            or self.local_artwork_api_incompatible_serial == req_serial
            or (
                self.seek_dex_blocked_serial == req_serial
                and now < self.seek_dex_blocked_until
            )
            or self.seek_unsupported_generation == self.local_artwork_generation
        ):
            return False
        req_track_id = request.get("track_id", "")
        return bool(req_track_id) and self.published_track_id == req_track_id

    def _is_seek_request_current(
        self, request, *, now_mono=None, require_latest=True, check_dispatch_deadline=True
    ):
        self._ensure_local_artwork_state()
        with self.local_artwork_lock:
            return self._is_seek_request_current_locked(
                request,
                now_mono=now_mono,
                require_latest=require_latest,
                check_dispatch_deadline=check_dispatch_deadline,
            )

    def _current_track_key(self):
        if not self.title:
            return ""
        return self._artwork_key(self.title, self.artist, self.album)

    def _record_helper_metadata(self, serial, track_key, meta, *, session_tag=None):
        if not isinstance(meta, dict) or not track_key or not serial:
            return False
        effective_tag = (
            session_tag
            if session_tag is not None
            else (self.published_session_tag or self.session_tag)
        )
        if not effective_tag:
            return False
        cache_key = self._source_cache_key(serial, effective_tag, track_key)
        is_current_target = (
            self._current_track_key() == track_key
            and self.published_serial == serial
            and self.published_session_tag == effective_tag
        )
        changed = False
        duration_ms = self._sanitize_duration_ms(meta.get("duration_ms"))
        if duration_ms > 0:
            duration_us = duration_ms * 1000
            self._bounded_cache_set(self.duration_cache, cache_key, duration_us)
            self.meta_attempts.pop(cache_key, None)
            self.meta_next_retry.pop(cache_key, None)
            self.meta_failures.pop(cache_key, None)
            if is_current_target and self.duration_us != duration_us:
                self.duration_us = duration_us
                changed = True
                if (
                    self.position_known
                    and self.position_us > duration_us
                ):
                    self.position_us = duration_us

        media_id, media_id_truncated = self._extract_exact_media_id(meta)
        stored_media_id = ""
        if media_id and not media_id_truncated and self.media_id_unstable_serial != serial:
            owner_key = (serial, media_id)
            existing_owner = self.media_id_owner.get(owner_key)
            if existing_owner is not None and existing_owner != track_key:
                self.media_id_unstable_serial = serial
                self.media_id_cache.clear()
                self.media_id_owner.clear()
                self.track_media_id = ""
                if isinstance(self.verified_helper_meta, dict):
                    self.verified_helper_meta = dict(
                        self.verified_helper_meta, media_id=""
                    )
                for cached_k, cached_v in list(self.verified_helper_meta_cache.items()):
                    if cached_k[0] == serial and isinstance(cached_v, dict):
                        self.verified_helper_meta_cache[cached_k] = dict(
                            cached_v, media_id=""
                        )
            else:
                self._bounded_cache_set(self.media_id_owner, owner_key, track_key)
                self._bounded_cache_set(self.media_id_cache, cache_key, media_id)
                stored_media_id = media_id
                if is_current_target:
                    self.track_media_id = media_id
        elif media_id_truncated and is_current_target:
            self.track_media_id = ""

        verified_title = str(meta.get("title", "") or "").strip()
        verified_artist = str(meta.get("artist", "") or "").strip()
        verified_album = str(meta.get("album", "") or "").strip()
        if not verified_title and is_current_target:
            verified_title = self.title
            if not verified_artist:
                verified_artist = self.artist
            if not verified_album:
                verified_album = self.album
        if verified_title:
            verified_record = {
                "title": verified_title,
                "artist": verified_artist,
                "album": verified_album,
                "media_id": stored_media_id,
                "media_id_truncated": media_id_truncated,
                "duration_ms": duration_ms,
            }
            self._bounded_cache_set(
                self.verified_helper_meta_cache, cache_key, verified_record
            )
            if is_current_target:
                self.verified_helper_meta = dict(verified_record)
        return changed

    def _local_artwork_worker(self, request):
        outcome = "exec_error"
        payload = None
        meta = None
        deadline = time.monotonic() + LOCAL_ARTWORK_TIMEOUT_SECONDS
        try:
            dex_path, expected_sha = self._local_dex_info()
            if dex_path is None or not expected_sha:
                outcome = "dex_missing"
            elif not self._is_local_artwork_request_current(request):
                outcome = "stale"
            else:
                dex_status = self._ensure_remote_dex(
                    request["serial"],
                    dex_path,
                    expected_sha,
                    deadline=deadline,
                    cancel_check=lambda: self._is_local_artwork_request_current(request),
                )
                if dex_status != "ok":
                    outcome = dex_status
                elif not self._is_local_artwork_request_current(request):
                    outcome = "stale"
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        outcome = "timeout"
                    else:
                        if "_run_local_artwork_helper" in self.__dict__:
                            outcome, parsed = self._run_local_artwork_helper(
                                request["serial"],
                                request.get("session_tag", ""),
                            )
                        else:
                            outcome, parsed = self._run_local_artwork_helper(
                                request["serial"],
                                request.get("session_tag", ""),
                                timeout=min(LOCAL_ARTWORK_TIMEOUT_SECONDS, remaining),
                            )
                        if outcome == "ok" and parsed is not None:
                            if not self._is_local_artwork_request_current(request):
                                outcome = "stale"
                            elif not self._helper_metadata_matches(parsed, request):
                                outcome = "stale_track"
                            else:
                                meta = {
                                    "title": parsed.get("title", ""),
                                    "artist": parsed.get("artist", ""),
                                    "album": parsed.get("album", ""),
                                    "media_id": parsed.get("media_id", ""),
                                    "media_id_truncated": bool(
                                        parsed.get("media_id_truncated", False)
                                    ),
                                    "duration_ms": self._sanitize_duration_ms(
                                        parsed.get("duration_ms")
                                    ),
                                }
                                cache_key = request.get("artwork_key") or request["key"]
                                uri = self._store_local_artwork(
                                    cache_key,
                                    parsed["image"],
                                    parsed["suffix"],
                                )
                                if uri:
                                    payload = uri
                                else:
                                    outcome = "cache_write_failed"
                        elif outcome == "no_artwork" and isinstance(parsed, dict):
                            if not self._is_local_artwork_request_current(request):
                                outcome = "stale"
                            elif self._helper_metadata_matches(parsed, request):
                                meta = {
                                    "title": str(parsed.get("title", "") or ""),
                                    "artist": str(parsed.get("artist", "") or ""),
                                    "album": str(parsed.get("album", "") or ""),
                                    "media_id": str(parsed.get("media_id", "") or ""),
                                    "media_id_truncated": bool(
                                        parsed.get("media_id_truncated", False)
                                    ),
                                    "duration_ms": self._sanitize_duration_ms(
                                        parsed.get("duration_ms")
                                    ),
                                }
        except Exception:
            outcome = "exec_error"
        if outcome == "api_incompatible":
            print(
                "Local artwork helper reported incompatible Android MediaSession API; "
                "continuing without local cover art",
                flush=True,
            )
        GLib.idle_add(self._finish_local_artwork, request, outcome, payload, meta)

    def _finish_local_artwork(self, request, outcome, payload, meta=None):
        self._ensure_local_artwork_state()
        self.local_artwork_running = False
        self.local_artwork_running_request = None
        pending = self.local_artwork_pending
        self.local_artwork_pending = None

        key = request["key"]
        artwork_key = request.get("artwork_key") or key
        serial = request["serial"]
        session_tag = request.get("session_tag", "")
        now = time.monotonic()
        old_can_seek = self.published_can_seek
        duration_changed = False
        art_changed = False

        with self.local_artwork_lock:
            if outcome == "dex_missing":
                self.local_dex_ready = False
            elif outcome in {"ok", "no_artwork", "cache_write_failed", "stale_track"}:
                self.local_dex_ready = True

            is_current = (
                request["generation"] == self.local_artwork_generation
                and self.session_active
                and self.published_serial == serial
                and self.serial == serial
                and self.published_user_id == 0
                and bool(session_tag)
                and self.published_session_tag == session_tag
                and self.description == request["description"]
            )
            if outcome in {"exec_error", "timeout", "dex_mismatch", "push_failed", "chmod_failed"}:
                if self.local_artwork_dex_serial == serial:
                    self.local_artwork_dex_serial = None
                    self.local_artwork_dex_sha256 = ""

            if is_current:
                if outcome == "ok" and payload:
                    self._bounded_cache_set(
                        self.local_artwork_cache,
                        artwork_key,
                        payload,
                        max_entries=LOCAL_ARTWORK_MAX_FILES,
                    )
                    self.local_artwork_attempts.pop(key, None)
                    self.local_artwork_next_retry.pop(key, None)
                    self.local_artwork_failures.pop(key, None)
                    if self.track_artwork_untrusted_generation == self.local_artwork_generation:
                        self.track_artwork_untrusted_generation = None
                    self.local_artwork_revision += 1
                    if self.art_url != payload:
                        self.art_url = payload
                        art_changed = True
                elif outcome == "api_incompatible":
                    self.local_artwork_api_incompatible_serial = serial
                    self.local_artwork_failures[key] = now
                elif outcome in {"dex_mismatch", "dex_missing", "malformed", "overflow", "invalid_image"}:
                    self.local_artwork_failures[key] = now
                elif outcome != "stale":
                    attempts = self.local_artwork_attempts.get(key, 0) + 1
                    if (
                        outcome in {"no_artwork", "stale_track"}
                        and attempts <= len(LOCAL_ARTWORK_RETRY_DELAYS)
                    ):
                        self.local_artwork_attempts[key] = attempts
                        self.local_artwork_next_retry[key] = (
                            now + LOCAL_ARTWORK_RETRY_DELAYS[attempts - 1]
                        )
                    else:
                        self.local_artwork_attempts.pop(key, None)
                        self.local_artwork_next_retry.pop(key, None)
                        self.local_artwork_failures[key] = now

                if meta is not None and outcome in {"ok", "no_artwork", "cache_write_failed"}:
                    duration_changed = self._record_helper_metadata(
                        serial, key, meta, session_tag=session_tag
                    )

        new_can_seek = self._can_seek()
        self.published_can_seek = new_can_seek
        changed_props = {}
        if art_changed or duration_changed:
            changed_props["Metadata"] = self._metadata()
        if new_can_seek != old_can_seek:
            changed_props["CanSeek"] = dbus.Boolean(new_can_seek)
        if changed_props:
            self.PropertiesChanged(PLAYER_IFACE, changed_props, [])

        if pending is not None:
            with self.local_artwork_lock:
                pending_tag = pending.get("session_tag", "")
                pending_current = (
                    pending["generation"] == self.local_artwork_generation
                    and self.session_active
                    and self.published_serial == pending["serial"]
                    and self.serial == pending["serial"]
                    and self.published_user_id == 0
                    and bool(pending_tag)
                    and self.published_session_tag == pending_tag
                    and self.description == pending["description"]
                    and not self.art_url
                )
            if pending_current:
                self._start_local_artwork_request(pending)
        return False

    def _start_local_artwork_request(self, request):
        self._ensure_local_artwork_state()
        if self.local_artwork_running:
            running = self.local_artwork_running_request
            if running is None or running["generation"] != request["generation"]:
                self.local_artwork_pending = request
            return False
        self.local_artwork_running = True
        self.local_artwork_running_request = request
        threading.Thread(
            target=self._local_artwork_worker, args=(request,), daemon=True
        ).start()
        return True

    def _meta_worker(self, request):
        outcome = "exec_error"
        parsed = None
        deadline = time.monotonic() + META_HELPER_TIMEOUT_SECONDS
        try:
            dex_path, expected_sha = self._local_dex_info()
            if dex_path is None or not expected_sha:
                outcome = "dex_missing"
            elif not self._is_local_artwork_request_current(request):
                outcome = "stale"
            else:
                dex_status = self._ensure_remote_dex(
                    request["serial"],
                    dex_path,
                    expected_sha,
                    deadline=deadline,
                    cancel_check=lambda: self._is_local_artwork_request_current(request),
                )
                if dex_status != "ok":
                    outcome = dex_status
                elif not self._is_local_artwork_request_current(request):
                    outcome = "stale"
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        outcome = "timeout"
                    else:
                        if "_run_meta_helper" in self.__dict__:
                            outcome, data = self._run_meta_helper(
                                request["serial"],
                                request.get("session_tag", ""),
                            )
                        else:
                            outcome, data = self._run_meta_helper(
                                request["serial"],
                                request.get("session_tag", ""),
                                timeout=min(META_HELPER_TIMEOUT_SECONDS, remaining),
                            )
                        if outcome == "ok" and data is not None:
                            if not self._is_local_artwork_request_current(request):
                                outcome = "stale"
                            elif not self._helper_metadata_matches(data, request):
                                outcome = "stale_track"
                            else:
                                parsed = data
        except Exception:
            outcome = "exec_error"
        GLib.idle_add(self._finish_meta, request, outcome, parsed)

    def _finish_meta(self, request, outcome, parsed):
        self._ensure_local_artwork_state()
        self.meta_running = False
        self.meta_running_request = None
        pending = self.meta_pending
        self.meta_pending = None

        key = request["key"]
        serial = request["serial"]
        session_tag = request.get("session_tag", "")
        meta_cache_key = self._source_cache_key(serial, session_tag, key)
        now = time.monotonic()
        old_can_seek = self.published_can_seek
        duration_changed = False

        with self.local_artwork_lock:
            if outcome == "dex_missing":
                self.local_dex_ready = False
            elif outcome in {"ok", "no_metadata", "stale_track"}:
                self.local_dex_ready = True
            is_current = (
                request["generation"] == self.local_artwork_generation
                and self.session_active
                and self.published_serial == serial
                and self.serial == serial
                and self.published_user_id == 0
                and bool(session_tag)
                and self.published_session_tag == session_tag
                and self.description == request["description"]
            )
            if outcome in {"exec_error", "timeout", "dex_mismatch", "push_failed", "chmod_failed"}:
                if self.local_artwork_dex_serial == serial:
                    self.local_artwork_dex_serial = None
                    self.local_artwork_dex_sha256 = ""

            if is_current:
                if outcome == "ok" and parsed is not None:
                    duration_changed = self._record_helper_metadata(
                        serial, key, parsed, session_tag=session_tag
                    )
                    if not self._sanitize_duration_ms(parsed.get("duration_ms")):
                        attempts = self.meta_attempts.get(meta_cache_key, 0) + 1
                        if attempts <= len(META_RETRY_DELAYS):
                            self.meta_attempts[meta_cache_key] = attempts
                            self.meta_next_retry[meta_cache_key] = now + META_RETRY_DELAYS[attempts - 1]
                        else:
                            self.meta_attempts.pop(meta_cache_key, None)
                            self.meta_next_retry.pop(meta_cache_key, None)
                            self.meta_failures[meta_cache_key] = now
                elif outcome == "api_incompatible":
                    self.local_artwork_api_incompatible_serial = serial
                    self.seek_api_incompatible_serial = serial
                    self.meta_failures[meta_cache_key] = now
                elif outcome in {"dex_mismatch", "dex_missing", "malformed", "overflow"}:
                    self.meta_failures[meta_cache_key] = now
                elif outcome != "stale":
                    attempts = self.meta_attempts.get(meta_cache_key, 0) + 1
                    if (
                        outcome in {"no_metadata", "stale_track", "session_unavailable"}
                        and attempts <= len(META_RETRY_DELAYS)
                    ):
                        self.meta_attempts[meta_cache_key] = attempts
                        self.meta_next_retry[meta_cache_key] = now + META_RETRY_DELAYS[attempts - 1]
                    else:
                        self.meta_attempts.pop(meta_cache_key, None)
                        self.meta_next_retry.pop(meta_cache_key, None)
                        self.meta_failures[meta_cache_key] = now

        new_can_seek = self._can_seek()
        self.published_can_seek = new_can_seek
        changed_props = {}
        if duration_changed:
            changed_props["Metadata"] = self._metadata()
        if new_can_seek != old_can_seek:
            changed_props["CanSeek"] = dbus.Boolean(new_can_seek)
        if changed_props:
            self.PropertiesChanged(PLAYER_IFACE, changed_props, [])

        if pending is not None:
            with self.local_artwork_lock:
                pending_tag = pending.get("session_tag", "")
                pending_current = (
                    pending["generation"] == self.local_artwork_generation
                    and self.session_active
                    and self.published_serial == pending["serial"]
                    and self.serial == pending["serial"]
                    and self.published_user_id == 0
                    and bool(pending_tag)
                    and self.published_session_tag == pending_tag
                    and self.description == pending["description"]
                    and self.duration_us <= 0
                )
            if pending_current:
                self._start_meta_request(pending)
        return False

    def _start_meta_request(self, request):
        self._ensure_local_artwork_state()
        if self.meta_running:
            running = self.meta_running_request
            if running is None or running["generation"] != request["generation"]:
                self.meta_pending = request
            return False
        self.meta_running = True
        self.meta_running_request = request
        threading.Thread(
            target=self._meta_worker, args=(request,), daemon=True
        ).start()
        return True

    def _maybe_schedule_meta(self, state):
        self._ensure_local_artwork_state()
        if not state.get("active") or not state.get("title"):
            return False
        if self.duration_us > 0:
            return False
        session_tag = state.get("session_tag", "")
        if not self._is_valid_session_tag(session_tag):
            return False
        key = self._artwork_key(
            state["title"], state.get("artist", ""), state.get("album", "")
        )
        now = time.monotonic()
        with self.local_artwork_lock:
            serial = state.get("serial") if "serial" in state else self.published_serial
            if not serial or self.published_serial != serial or self.serial != serial:
                return False
            if self.published_user_id != 0 or self.published_session_tag != session_tag:
                return False
            if self.local_artwork_api_incompatible_serial == serial:
                return False
            meta_cache_key = self._source_cache_key(serial, session_tag, key)
            if (
                meta_cache_key in self.meta_failures
                and now - self.meta_failures[meta_cache_key] < META_NEGATIVE_TTL
            ):
                return False
            if now < self.meta_next_retry.get(meta_cache_key, 0.0):
                return False
            generation = self.local_artwork_generation
            artwork_covers_generation = (
                (
                    self.local_artwork_running
                    and self.local_artwork_running_request is not None
                    and self.local_artwork_running_request.get("generation") == generation
                )
                or (
                    self.local_artwork_pending is not None
                    and self.local_artwork_pending.get("generation") == generation
                )
            )
            if artwork_covers_generation:
                return False
        request = {
            "generation": generation,
            "serial": serial,
            "description": state.get("description", ""),
            "title": state["title"],
            "artist": state.get("artist", ""),
            "album": state.get("album", ""),
            "key": key,
            "session_tag": session_tag,
        }
        return self._start_meta_request(request)

    def _cancel_seek_timer_locked(self):
        timer_id = self.seek_timer_id
        self.seek_timer_id = None
        if timer_id is not None:
            try:
                GLib.source_remove(timer_id)
            except Exception:
                pass

    def _arm_seek_timer_locked(self, seq, deadline_mono, now_mono):
        self._cancel_seek_timer_locked()
        delay_ms = max(50, int(max(0.0, deadline_mono - now_mono) * 1000) + 20)
        try:
            self.seek_timer_id = GLib.timeout_add(
                delay_ms, self._on_seek_timeout, seq
            )
        except Exception:
            self.seek_timer_id = None

    def _on_seek_timeout(self, seq):
        self._ensure_local_artwork_state()
        now = time.monotonic()
        old_can_seek = self.published_can_seek
        with self.local_artwork_lock:
            self.seek_timer_id = None
            active = self.active_seek
            if active is not None and active["seq"] == seq:
                expired = now >= active["confirm_deadline"] or (
                    not active["dispatched"] and now >= active["dispatch_deadline"]
                )
                if expired:
                    self.active_seek = None
                    if (
                        self.seek_pending is not None
                        and self.seek_pending.get("seq") == seq
                    ):
                        self.seek_pending = None
                    self._restore_confirmed_position()
                else:
                    next_dl = (
                        active["confirm_deadline"]
                        if active["dispatched"]
                        else active["dispatch_deadline"]
                    )
                    self._arm_seek_timer_locked(seq, next_dl, now)
        new_can_seek = self._can_seek()
        self.published_can_seek = new_can_seek
        if new_can_seek != old_can_seek:
            self.PropertiesChanged(
                PLAYER_IFACE, {"CanSeek": dbus.Boolean(new_can_seek)}, []
            )
        return False

    def _restore_confirmed_position(self):
        self._ensure_local_artwork_state()
        self.position_us = self.last_confirmed_position_us
        self.position_time = self.last_confirmed_position_time
        self.position_known = self.last_confirmed_position_known

    def _seek_worker(self, request):
        outcome = "exec_error"
        detail = None
        deadline = request.get("dispatch_deadline")
        if deadline is None:
            deadline = time.monotonic() + SEEK_HELPER_TIMEOUT_SECONDS
        try:
            if not self._is_seek_request_current(request):
                outcome = "stale"
            else:
                dex_path, expected_sha = self._local_dex_info()
                if dex_path is None or not expected_sha:
                    outcome = "dex_missing"
                elif not self._is_seek_request_current(request):
                    outcome = "stale"
                else:
                    dex_status = self._ensure_remote_dex(
                        request["serial"],
                        dex_path,
                        expected_sha,
                        deadline=deadline,
                        cancel_check=lambda: self._is_seek_request_current(request),
                    )
                    if dex_status != "ok":
                        outcome = dex_status
                    elif not self._is_seek_request_current(request):
                        outcome = "stale"
                    elif time.monotonic() >= deadline:
                        outcome = "timeout"
                    else:
                        with self.local_artwork_lock:
                            request["dispatch_started_mono"] = time.monotonic()
                        outcome, detail = self._run_seek_helper(request)
                        if outcome == "dispatched" and not self._is_seek_request_current(
                            request, check_dispatch_deadline=False
                        ):
                            outcome = "stale"
        except Exception:
            outcome = "exec_error"
        if outcome == "api_incompatible":
            print(
                "MediaSession seek helper reported incompatible Android API; "
                "disabling MPRIS seek while keeping playback and artwork active",
                flush=True,
            )
        GLib.idle_add(self._finish_seek_dispatch, request, outcome, detail)

    def _finish_seek_dispatch(self, request, outcome, detail=None):
        self._ensure_local_artwork_state()
        self.seek_running = False
        self.seek_running_request = None
        with self.local_artwork_lock:
            pending = self.seek_pending
            self.seek_pending = None

        serial = request["serial"]
        session_tag = request.get("session_tag", "")
        now = time.monotonic()
        old_can_seek = self.published_can_seek
        metadata_changed = False
        stale_refresh_state = None
        cancel_all_seeks = False

        with self.local_artwork_lock:
            if outcome == "dex_missing":
                self.local_dex_ready = False
            elif outcome in {"dispatched", "stale_track", "seek_unsupported"}:
                self.local_dex_ready = True

            same_source_gen = (
                request["generation"] == self.local_artwork_generation
                and self.published_serial == serial
                and self.serial == serial
                and self.published_session_tag == session_tag
            )
            if outcome in {"exec_error", "timeout", "dex_mismatch", "push_failed", "chmod_failed"}:
                if self.local_artwork_dex_serial == serial:
                    self.local_artwork_dex_serial = None
                    self.local_artwork_dex_sha256 = ""
            if outcome == "api_incompatible" and same_source_gen:
                self.seek_api_incompatible_serial = serial
                cancel_all_seeks = True
            elif outcome in {"dex_mismatch", "dex_missing"} and same_source_gen:
                self.seek_dex_blocked_serial = serial
                self.seek_dex_blocked_until = now + SEEK_DEX_FAILURE_COOLDOWN_SECONDS
                cancel_all_seeks = True
            elif outcome == "seek_unsupported" and same_source_gen:
                self.seek_unsupported_generation = self.local_artwork_generation
                self.seek_unsupported_actions = self.last_actions
                cancel_all_seeks = True
            if outcome == "stale_track" and same_source_gen and self.session_active:
                cancel_all_seeks = True
                track_key = request.get("track_key") or self._current_track_key()
                cache_key = self._source_cache_key(serial, session_tag, track_key)
                old_media_id = self.track_media_id
                self.verified_helper_meta = None
                self.track_media_id = ""
                self.verified_helper_meta_cache.pop(cache_key, None)
                self.media_id_cache.pop(cache_key, None)
                self.duration_cache.pop(cache_key, None)
                self.meta_attempts.pop(cache_key, None)
                self.meta_next_retry.pop(cache_key, None)
                self.meta_failures.pop(cache_key, None)
                if self.duration_us != 0:
                    self.duration_us = 0
                    metadata_changed = True
                if isinstance(detail, dict):
                    detail_media_id = str(detail.get("media_id", "") or "").strip()
                    detail_title = self._normalize(detail.get("title", ""))
                    cur_title = self._normalize(self.title)
                    identity_shifted = (
                        (detail_title and detail_title != cur_title)
                        or (old_media_id and detail_media_id and detail_media_id != old_media_id)
                        or bool(detail.get("media_id_truncated", False))
                    )
                    if identity_shifted and self.published_track_id:
                        self.track_instance_seq += 1
                        self.published_track_id = f"{TRACK_ID_PREFIX}{self.track_instance_seq}"
                        self.track_artwork_untrusted_generation = self.local_artwork_generation
                        if self.art_url:
                            self.art_url = ""
                        metadata_changed = True
                if self.title:
                    stale_refresh_state = {
                        "active": True,
                        "serial": serial,
                        "session_tag": session_tag,
                        "description": self.description,
                        "title": self.title,
                        "artist": self.artist,
                        "album": self.album,
                    }
            if cancel_all_seeks:
                self.seek_seq += 1
                self.seek_pending = None
                self.active_seek = None
                self._cancel_seek_timer_locked()
                self._restore_confirmed_position()

        if pending is not None and not cancel_all_seeks:
            if (
                self._is_seek_request_current(pending, now_mono=now)
                and self.seek_api_incompatible_serial != pending["serial"]
            ):
                self._start_seek_request(pending)
                new_can_seek = self._can_seek()
                self.published_can_seek = new_can_seek
                if new_can_seek != old_can_seek:
                    self.PropertiesChanged(
                        PLAYER_IFACE, {"CanSeek": dbus.Boolean(new_can_seek)}, []
                    )
                return False
            # Pending request expired, cancelled, or invalidated: roll back if it was active_seek
            with self.local_artwork_lock:
                if self.active_seek is not None and self.active_seek["seq"] == pending["seq"]:
                    self.active_seek = None
                    self._cancel_seek_timer_locked()
                    self._restore_confirmed_position()

        with self.local_artwork_lock:
            active = self.active_seek
            if active is not None and active["seq"] == request["seq"]:
                if outcome == "dispatched" and self._is_seek_request_current_locked(
                    request, now_mono=now, check_dispatch_deadline=False
                ):
                    if isinstance(detail, dict):
                        req_ms = self._sanitize_position_ms(detail.get("requested_ms"))
                        if req_ms is not None:
                            eff_us = self._clamp_int64_us(req_ms * 1000)
                            if self.duration_us > 0:
                                eff_us = min(eff_us, self.duration_us)
                            active["effective_target_us"] = eff_us
                            active["optimistic_position_us"] = eff_us
                            active["optimistic_time"] = now
                    active["dispatched"] = True
                    active["dispatched_mono"] = now
                    active["confirm_deadline"] = now + SEEK_CONFIRM_TIMEOUT_SECONDS
                    self._arm_seek_timer_locked(
                        active["seq"], active["confirm_deadline"], now
                    )
                else:
                    self.active_seek = None
                    self._cancel_seek_timer_locked()
                    self._restore_confirmed_position()

        new_can_seek = self._can_seek()
        self.published_can_seek = new_can_seek
        changed_props = {}
        if metadata_changed:
            changed_props["Metadata"] = self._metadata()
        if new_can_seek != old_can_seek:
            changed_props["CanSeek"] = dbus.Boolean(new_can_seek)
        if changed_props:
            self.PropertiesChanged(PLAYER_IFACE, changed_props, [])
        if stale_refresh_state is not None:
            self._maybe_schedule_meta(stale_refresh_state)
        return False

    def _start_seek_request(self, request):
        self._ensure_local_artwork_state()
        if self.seek_running:
            with self.local_artwork_lock:
                self.seek_pending = request
            return False
        self.seek_running = True
        self.seek_running_request = request
        threading.Thread(
            target=self._seek_worker, args=(request,), daemon=True
        ).start()
        return True

    def _seek_identity(self, serial):
        verified = self.verified_helper_meta
        if isinstance(verified, dict) and verified.get("title"):
            title = str(verified.get("title", "") or "").strip()
            artist = str(verified.get("artist", "") or "").strip()
            album = str(verified.get("album", "") or "").strip()
            media_id = str(verified.get("media_id", "") or "").strip() if (
                self.media_id_unstable_serial != serial and not verified.get("media_id_truncated", False)
            ) else ""
        else:
            title = str(self.title or "").strip()
            artist = str(self.artist or "").strip()
            album = str(self.album or "").strip()
            media_id = str(self.track_media_id or "").strip() if self.media_id_unstable_serial != serial else ""
        return (title, artist, album, media_id) if title and (artist or album or media_id) else None

    def _schedule_seek(self, target_us):
        self._ensure_local_artwork_state()
        now = time.monotonic()
        current_pos_us = int(self._position())
        target_us = self._clamp_int64_us(target_us)
        if self.duration_us > 0:
            target_us = min(target_us, self.duration_us)
        with self.local_artwork_lock:
            generation = self.local_artwork_generation
            serial = self.published_serial
            session_tag = self.published_session_tag
            track_id = self.published_track_id
            if (
                not serial
                or self.serial != serial
                or self.published_user_id != 0
                or not self._is_valid_session_tag(session_tag)
                or not track_id
                or not self.last_confirmed_position_known
            ):
                return False
            identity = self._seek_identity(serial)
            if identity is None:
                return False
            seek_title, seek_artist, seek_album, seek_media_id = identity
            # Supersede any pending Seek->Next for the same generation
            if (
                self.seek_next_pending is not None
                and self.seek_next_pending.get("generation") == generation
            ):
                self.seek_next_pending = None
            self.seek_seq += 1
            seq = self.seek_seq
            pre_seek_pos_us = self._project_position_us(
                self.last_confirmed_position_us,
                self.last_confirmed_position_time,
                self.last_confirmed_state_code,
                self.last_confirmed_speed,
                now,
            )
            pre_state_code = self.last_confirmed_state_code
            pre_speed = self.last_confirmed_speed
            pre_raw_pos = self.raw_anchor[2] if self.raw_anchor is not None else None
            pre_updated = self.raw_anchor[3] if self.raw_anchor is not None else None
            dispatch_deadline = now + SEEK_HELPER_TIMEOUT_SECONDS
            request = {
                "seq": seq,
                "generation": generation,
                "serial": serial,
                "session_tag": session_tag,
                "track_id": track_id,
                "track_key": self._current_track_key(),
                "title": seek_title,
                "artist": seek_artist,
                "album": seek_album,
                "media_id": seek_media_id,
                "target_us": target_us,
                "effective_target_us": target_us,
                "optimistic_position_us": target_us,
                "optimistic_time": now,
                "optimistic_state_code": self.playback_state_code,
                "optimistic_speed": self.speed,
                "pre_seek_position_us": pre_seek_pos_us,
                "pre_seek_raw_position_ms": pre_raw_pos,
                "pre_seek_updated_ms": pre_updated,
                "pre_seek_state_code": pre_state_code,
                "pre_seek_speed": pre_speed,
                "created_mono": now,
                "dispatch_started_mono": None,
                "dispatched_mono": None,
                "dispatch_deadline": dispatch_deadline,
                "confirm_deadline": now + SEEK_CONFIRM_TIMEOUT_SECONDS + SEEK_HELPER_TIMEOUT_SECONDS,
                "dispatched": False,
            }
            # Keep confirmed position untouched; optimistic position lives strictly
            # on active_seek and is bounded by GLib timer + deadline checks.
            self.active_seek = request
            self._arm_seek_timer_locked(seq, dispatch_deadline, now)
        self._start_seek_request(request)
        return True

    def _is_seek_next_request_current(self, request, *, now_mono=None):
        self._ensure_local_artwork_state()
        now = time.monotonic() if now_mono is None else now_mono
        with self.local_artwork_lock:
            deadline = request.get("deadline")
            if deadline is not None and now >= deadline:
                return False
            req_serial = request.get("serial")
            req_tag = request.get("session_tag", "")
            req_track_id = request.get("track_id", "")
            if (
                not req_serial
                or self.local_artwork_generation != request.get("generation")
                or self.published_serial != req_serial
                or self.serial != req_serial
                or not self.session_active
                or self.published_user_id != 0
                or not self._is_valid_session_tag(req_tag)
                or self.published_session_tag != req_tag
                or not req_track_id
                or self.published_track_id != req_track_id
            ):
                return False
            if self.seek_next_dispatched_generation == request.get("generation"):
                return False
            return True

    def _seek_next_worker(self, request):
        dispatched = False
        try:
            if self._is_seek_next_request_current(request):
                dispatched = bool(
                    self._dispatch_sync(
                        "next",
                        expected_serial=request["serial"],
                        expected_generation=request["generation"],
                    )
                )
        except Exception:
            dispatched = False
        GLib.idle_add(self._finish_seek_next, request, dispatched)

    def _finish_seek_next(self, request, dispatched):
        self._ensure_local_artwork_state()
        with self.local_artwork_lock:
            self.seek_next_running = False
            self.seek_next_running_request = None
            if dispatched and self.local_artwork_generation == request.get("generation"):
                self.seek_next_dispatched_generation = request.get("generation")
            pending = self.seek_next_pending
            self.seek_next_pending = None
        if pending is not None and self._is_seek_next_request_current(pending):
            self._start_seek_next_request(pending)
        return False

    def _start_seek_next_request(self, request):
        self._ensure_local_artwork_state()
        with self.local_artwork_lock:
            if self.seek_next_running:
                running = self.seek_next_running_request
                if running is None or running.get("generation") != request.get("generation"):
                    self.seek_next_pending = request
                return False
            self.seek_next_running = True
            self.seek_next_running_request = request
        threading.Thread(
            target=self._seek_next_worker, args=(request,), daemon=True
        ).start()
        return True

    def _schedule_seek_next(self):
        self._ensure_local_artwork_state()
        now = time.monotonic()
        with self.local_artwork_lock:
            generation = self.local_artwork_generation
            serial = self.published_serial
            session_tag = self.published_session_tag
            track_id = self.published_track_id
            if (
                not serial
                or self.serial != serial
                or not self.session_active
                or self.published_user_id != 0
                or not self._is_valid_session_tag(session_tag)
                or not track_id
            ):
                return False
            # Cancel any active/pending seek targets superseded by Seek->Next
            self.seek_seq += 1
            self.seek_pending = None
            self.active_seek = None
            self._cancel_seek_timer_locked()
            self._restore_confirmed_position()
            # Bounded single transition per track generation; coalesce duplicates
            if self.seek_next_dispatched_generation == generation:
                return False
            if (
                self.seek_next_running
                and self.seek_next_running_request is not None
                and self.seek_next_running_request.get("generation") == generation
            ):
                return False
            if (
                self.seek_next_pending is not None
                and self.seek_next_pending.get("generation") == generation
            ):
                return False
            request = {
                "generation": generation,
                "serial": serial,
                "session_tag": session_tag,
                "track_id": track_id,
                "created_mono": now,
                "deadline": now + SEEK_HELPER_TIMEOUT_SECONDS,
            }
        return self._start_seek_next_request(request)

    def _local_artwork_fallback_eligible(self, serial, key):
        """Return True if optional CATALOG_ARTWORK fallback may run for this track."""
        if not LOCAL_ARTWORK:
            return True
        self._ensure_local_artwork_state()
        now = time.monotonic()
        with self.local_artwork_lock:
            if not serial:
                return True
            if self.local_artwork_api_incompatible_serial == serial:
                return True
            if key in self.local_artwork_failures and now - self.local_artwork_failures[key] < LOCAL_ARTWORK_NEGATIVE_TTL:
                return True
        dex_path, _ = self._local_dex_info()
        return dex_path is None

    def _maybe_schedule_local_artwork(self, state):
        if not LOCAL_ARTWORK:
            return False
        self._ensure_local_artwork_state()
        if not state.get("active") or not state.get("title"):
            return False
        if state.get("art_url") and self.track_artwork_untrusted_generation != self.local_artwork_generation:
            return False
        session_tag = state.get("session_tag", "")
        if not self._is_valid_session_tag(session_tag):
            return False
        key = self._artwork_key(
            state["title"], state.get("artist", ""), state.get("album", "")
        )
        now = time.monotonic()
        with self.local_artwork_lock:
            serial = state.get("serial") if "serial" in state else self.published_serial
            if not serial or self.published_serial != serial or self.serial != serial:
                return False
            if self.published_user_id != 0 or self.published_session_tag != session_tag:
                return False
            if self.local_artwork_api_incompatible_serial == serial:
                return False
            if key in self.local_artwork_failures and now - self.local_artwork_failures[key] < LOCAL_ARTWORK_NEGATIVE_TTL:
                return False
            if now < self.local_artwork_next_retry.get(key, 0.0):
                return False
            generation = self.local_artwork_generation
            expected_media_id = (
                self.track_media_id
                if self.media_id_unstable_serial != serial
                else ""
            )
        artwork_key = self._local_artwork_key(
            serial, session_tag, state["title"], state.get("artist", ""), state.get("album", "")
        )
        request = {
            "generation": generation,
            "serial": serial,
            "description": state.get("description", ""),
            "title": state["title"],
            "artist": state.get("artist", ""),
            "album": state.get("album", ""),
            "key": key,
            "artwork_key": artwork_key,
            "session_tag": session_tag,
            "expected_media_id": expected_media_id,
        }
        return self._start_local_artwork_request(request)

    def _reset_local_artwork_connection_state(self):
        self._ensure_local_artwork_state()
        with self.local_artwork_lock:
            self.local_artwork_generation += 1
            self.local_artwork_pending = None
            self.local_artwork_dex_serial = None
            self.local_artwork_dex_sha256 = ""
            self.local_artwork_api_incompatible_serial = None
            self.local_artwork_attempts.clear()
            self.local_artwork_next_retry.clear()
            self.local_artwork_failures.clear()
            self.local_artwork_last_serial = None
            self.local_artwork_last_tag = None
            self.published_serial = None
            self.published_session_tag = ""
            self.published_user_id = None
            self.published_track_id = ""
            self.published_active_item_id = None
            self.track_artwork_untrusted_generation = None
            self.meta_pending = None
            self.meta_attempts.clear()
            self.meta_next_retry.clear()
            self.meta_failures.clear()
            self.seek_pending = None
            self.active_seek = None
            self._cancel_seek_timer_locked()
            self.seek_api_incompatible_serial = None
            self.seek_dex_blocked_serial = None
            self.seek_dex_blocked_until = 0.0
            self.seek_unsupported_generation = None
            self.seek_unsupported_actions = None
            self.last_actions = None
            self.seek_next_pending = None
            self.seek_next_dispatched_generation = None
            self.clock_incompatible_serial = None
            self.last_poll_mono = None
            self.last_poll_boot_ms = None
            self.clock_post_suspend_wait_fresh = False
            self.buffering_started_mono = None
            self.media_id_unstable_serial = None
            self.media_id_owner.clear()
            self.media_id_cache.clear()
            self.verified_helper_meta = None
            self.verified_helper_meta_cache.clear()
            self.duration_us = 0
            self.track_media_id = ""
            self.session_tag = ""
            self.raw_anchor = None
            self.position_known = False
            self.last_confirmed_position_us = 0
            self.last_confirmed_position_time = 0.0
            self.last_confirmed_position_known = False
            self.last_confirmed_state_code = PLAYBACK_STATE_NONE
            self.last_confirmed_speed = 0.0

    @staticmethod
    def _normalize(value):
        normalized = unicodedata.normalize("NFKC", value or "").casefold()
        return " ".join(normalized.split())

    def _catalog_match(self, results, title, artist, album):
        wanted_title = self._normalize(title)
        wanted_artist = self._normalize(artist)
        wanted_album = self._normalize(album)
        exact = [
            result
            for result in results
            if self._normalize(result.get("title")) == wanted_title
            and self._normalize(result.get("artist")) == wanted_artist
        ]
        if exact:
            return max(
                exact,
                key=lambda result: SequenceMatcher(
                    None,
                    wanted_album,
                    self._normalize(result.get("album")),
                ).ratio(),
            )

        best_result = None
        best_score = 0.0
        for result in results:
            result_title = self._normalize(result.get("title"))
            result_artist = self._normalize(result.get("artist"))
            result_album = self._normalize(result.get("album"))
            title_score = SequenceMatcher(None, wanted_title, result_title).ratio()
            artist_score = SequenceMatcher(None, wanted_artist, result_artist).ratio()
            album_score = SequenceMatcher(None, wanted_album, result_album).ratio()
            score = title_score * 3 + artist_score * 2 + album_score
            if title_score >= 0.9 and artist_score >= 0.65 and score > best_score:
                best_result = result
                best_score = score
        return best_result

    @staticmethod
    def _musicbrainz_phrase(value):
        escaped = (value or "").replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'

    @staticmethod
    def _musicbrainz_candidates(recordings):
        candidates = []
        for recording in recordings:
            credits = recording.get("artist-credit", [])
            artist = "".join(
                (
                    credit.get("name")
                    or credit.get("artist", {}).get("name", "")
                )
                + credit.get("joinphrase", "")
                for credit in credits
                if isinstance(credit, dict)
            ).strip()
            for release in recording.get("releases", []):
                if not isinstance(release, dict) or not release.get("id"):
                    continue
                candidates.append(
                    {
                        "title": recording.get("title", ""),
                        "artist": artist,
                        "album": release.get("title", ""),
                        "release_id": release["id"],
                    }
                )
        return candidates

    def _catalog_artwork(self, title, artist, album):
        if not CATALOG_ARTWORK or not title or not artist:
            return ""
        key = self._artwork_key(title, artist, album)
        now = time.monotonic()
        if now - self.catalog_failures.get(key, 0.0) < 600:
            return ""
        if now - self.last_catalog_request < 3:
            return ""
        self.last_catalog_request = now

        terms = [
            f"recording:{self._musicbrainz_phrase(title)}",
            f"artist:{self._musicbrainz_phrase(artist)}",
        ]
        params = urlencode({"query": " AND ".join(terms), "fmt": "json", "limit": 10})
        user_agent = (
            "WaydroidAppleMPRIS/1 "
            "(https://github.com/willbeez/waydroid-apple-music)"
        )
        search_request = Request(
            f"https://musicbrainz.org/ws/2/recording/?{params}",
            headers={
                "Accept": "application/json",
                "User-Agent": user_agent,
            },
        )
        temporary = None
        try:
            with urlopen(search_request, timeout=8) as response:
                payload = response.read(2_000_001)
            if len(payload) > 2_000_000:
                raise ValueError("catalog response too large")
            response_data = json.loads(payload.decode("utf-8"))
            if not isinstance(response_data, dict):
                raise ValueError("catalog response is not an object")
            candidates = self._musicbrainz_candidates(
                response_data.get("recordings", [])
            )
            match = self._catalog_match(candidates, title, artist, album)
            release_id = match.get("release_id", "") if match else ""
            if not re.fullmatch(r"[0-9a-fA-F-]{36}", release_id):
                raise ValueError("no matching artwork")
            artwork_url = (
                f"https://coverartarchive.org/release/{release_id}/front-500"
            )
            image_request = Request(
                artwork_url, headers={"User-Agent": user_agent}
            )
            with urlopen(image_request, timeout=8) as response:
                image = response.read(8_000_001)
            if not image or len(image) > 8_000_000:
                raise ValueError("artwork response invalid")

            if image.startswith(b"\xff\xd8\xff"):
                suffix = ".jpg"
            elif image.startswith(b"\x89PNG\r\n\x1a\n"):
                suffix = ".png"
            else:
                raise ValueError("artwork format is not JPEG or PNG")
            artwork_fd = self._open_safe_artwork_dir_fd(ARTWORK_DIR, create=True)
            if artwork_fd is None:
                raise OSError("unsafe artwork directory")
            os.close(artwork_fd)
            path = ARTWORK_DIR / f"{key}{suffix}"
            temporary = ARTWORK_DIR / f".{key}.tmp{suffix}"
            descriptor = os.open(
                temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
            )
            with os.fdopen(descriptor, "wb") as artwork_file:
                artwork_file.write(image)
            os.replace(temporary, path)
            path.chmod(0o600)
            self._trim_artwork_cache()
        except (OSError, ValueError, json.JSONDecodeError):
            self.catalog_failures[key] = now
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
            return ""
        uri = path.resolve().as_uri()
        self._bounded_cache_set(
            self.artwork_cache, key, uri, max_entries=CATALOG_ARTWORK_MAX_ENTRIES
        )
        return uri

    def _run(self, args, timeout=5):
        try:
            result = subprocess.run(
                args,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return result if result.returncode == 0 else None

    @staticmethod
    def _parse_waydroid_status(output):
        """Return (session_running, ipv4_or_none) from `waydroid status` output."""
        running, ip, ambiguous = _waydroid_adb.parse_waydroid_status(output)
        return running, (None if ambiguous else ip)

    @staticmethod
    def _parse_leases_ip(text):
        """Return unambiguous container IPv4 from dnsmasq leases, or None."""
        ips = _waydroid_adb.parse_leases_ips(text)
        return ips[0] if len(ips) == 1 else None

    def _waydroid_ip(self):
        def _status_runner(cmd, timeout):
            res = self._run(cmd, timeout=timeout)
            if res is None:
                return 1, ""
            return 0, res.stdout

        return _waydroid_adb.resolve_waydroid_ip(
            leases_file=Path(LEASES_FILE),
            status_runner=_status_runner,
            timeout=3.0,
        )

    def _snapshot_discovered_serial(self):
        self._ensure_local_artwork_state()
        with self.local_artwork_lock:
            return self.serial

    def _resolve_connected_serial(self):
        self._ensure_local_artwork_state()
        ip = self._waydroid_ip()
        if not ip or not os.path.isfile(self.adb):
            with self.local_artwork_lock:
                self.serial = None
            return None
        candidate = f"{ip}:5555"
        state = self._run([self.adb, "-s", candidate, "get-state"], timeout=2)
        if state and state.stdout.strip() == "device":
            with self.local_artwork_lock:
                self.serial = candidate
            return candidate
        self._run([self.adb, "connect", candidate], timeout=5)
        state = self._run([self.adb, "-s", candidate, "get-state"], timeout=2)
        if state and state.stdout.strip() == "device":
            with self.local_artwork_lock:
                self.serial = candidate
            return candidate
        with self.local_artwork_lock:
            self.serial = None
        return None

    def _ensure_connection(self):
        return bool(self._resolve_connected_serial())

    def _run_serial_adb_shell(self, serial, *args, timeout=5):
        if not serial or not os.path.isfile(self.adb):
            return None
        result = self._run([self.adb, "-s", serial, "shell", *args], timeout)
        return result.stdout if result else None

    def _adb_shell(self, *args, timeout=5):
        serial = self._resolve_connected_serial()
        if not serial:
            return None
        return self._run_serial_adb_shell(serial, *args, timeout=timeout)

    def _handle_pipewire_event(self, block):
        id_match = re.search(r"(?m)^[ \t]*id:[ \t]*(\d+)[ \t]*$", block)
        if not id_match:
            return
        node_id = int(id_match.group(1))
        is_node = "type: PipeWire:Interface:Node" in block
        is_waydroid_playback = (
            is_node
            and 'application.name = "Waydroid"' in block
            and 'media.class = "Stream/Output/Audio"' in block
        )
        with self.pipewire_lock:
            if is_node:
                self.pipewire_monitor_ready = True
            if block.lstrip().startswith("added:") and is_waydroid_playback:
                self.pipewire_playback_nodes.add(node_id)
                self.audio_path_missing_since = None
            elif block.lstrip().startswith("removed:"):
                self.pipewire_playback_nodes.discard(node_id)
                if (
                    not self.pipewire_playback_nodes
                    and self.playback_status == "Playing"
                ):
                    self.audio_path_missing_since = time.monotonic()

    def _pipewire_monitor_worker(self):
        while True:
            with self.pipewire_lock:
                self.pipewire_monitor_ready = False
                self.pipewire_playback_nodes.clear()
            try:
                process = subprocess.Popen(
                    ["pw-mon", "-N", "-a", "-p"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    errors="replace",
                    bufsize=1,
                )
                block = []
                for line in process.stdout:
                    if line.strip():
                        block.append(line)
                    elif block:
                        self._handle_pipewire_event("".join(block))
                        block = []
            except OSError:
                pass
            time.sleep(1)

    def _recover_audio_path(self):
        print(
            "Apple Music reports playback but Waydroid has no Linux output; "
            "restarting the Waydroid session",
            flush=True,
        )
        try:
            self._run(["waydroid", "session", "stop"], timeout=25)
            time.sleep(3)
            subprocess.Popen(
                ["waydroid", "session", "start"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

            ready = False
            for _ in range(35):
                time.sleep(2)
                booted = self._adb_shell("getprop", "sys.boot_completed", timeout=3)
                if booted and booted.strip() == "1":
                    ready = True
                    break
            if not ready:
                print("Waydroid audio recovery timed out", flush=True)
                return

            launched = False
            for _ in range(5):
                result = self._run(
                    ["waydroid", "app", "launch", PACKAGE], timeout=12
                )
                if result is not None:
                    launched = True
                    break
                time.sleep(2)
            if not launched:
                print("Waydroid restarted but Apple Music did not relaunch", flush=True)
                return
            time.sleep(5)
            self._adb_shell(
                "cmd", "media_session", "dispatch", "play", timeout=4
            )
            print("Waydroid audio recovery completed", flush=True)
        finally:
            self.audio_recovery_running = False

    def _check_audio_watchdog(self, active, status):
        if not AUDIO_WATCHDOG:
            return
        now = time.monotonic()
        if self.audio_recovery_running:
            return
        if not active or status != "Playing":
            self.audio_path_missing_since = None
            return
        with self.pipewire_lock:
            monitor_ready = self.pipewire_monitor_ready
            present = bool(self.pipewire_playback_nodes)
        if not monitor_ready:
            return
        if present:
            self.audio_path_missing_since = None
            return
        if self.audio_path_missing_since is None:
            self.audio_path_missing_since = now
            return
        if now - self.audio_path_missing_since < WATCHDOG_GRACE_SECONDS:
            return
        if now - self.last_audio_recovery < WATCHDOG_COOLDOWN_SECONDS:
            return
        self.last_audio_recovery = now
        self.audio_path_missing_since = None
        self.audio_recovery_running = True
        threading.Thread(target=self._recover_audio_path, daemon=True).start()

    def _enforce_media_volume(self, serial=None):
        if not FORCE_VOLUME:
            return
        now = time.monotonic()
        if now - self.last_volume_check < 20:
            return
        shell_fn = (
            (lambda *a, timeout=3: self._run_serial_adb_shell(serial, *a, timeout=timeout))
            if serial
            else self._adb_shell
        )
        safe_state = shell_fn(
            "settings", "get", "global", "audio_safe_volume_state", timeout=3
        )
        volume = shell_fn(
            "settings", "get", "system", "volume_music_speaker", timeout=3
        )
        if safe_state is None or volume is None:
            return
        self.last_volume_check = now
        if safe_state.strip() != "2":
            shell_fn(
                "settings", "put", "global", "audio_safe_volume_state", "2", timeout=3
            )
            time.sleep(0.5)
        try:
            current_volume = int(volume.strip())
        except ValueError:
            current_volume = 0
        if current_volume < 15:
            for _ in range(15 - current_volume):
                shell_fn("input", "keyevent", "24", timeout=3)
                time.sleep(0.15)

    @staticmethod
    def _split_session_blocks(dump):
        """Split Android 13 (or legacy Session #N:) dumpsys media_session into per-record blocks."""
        if not dump:
            return []
        blocks = []
        current = []
        has_record_body = False
        header_re = re.compile(
            r"^(?:\s*Session #\d+:|\s*(?:.+?\s+)?[A-Za-z][A-Za-z0-9_.]*/.*\(userId=\d+\)\s*$)"
        )
        section_re = re.compile(
            r"^(?:MEDIA SESSION SERVICE|Global priority session|Media button session|"
            r"Sessions Stack|User Records:|Volume key long-press|OnMediaKeyEvent|"
            r"Audio playback|MediaSessionManager)"
        )
        owner_re = re.compile(r"^\s*ownerPid=\d+")

        def flush():
            nonlocal current, has_record_body
            if current:
                blocks.append("\n".join(current))
                current = []
                has_record_body = False

        for line in dump.splitlines():
            if section_re.match(line.strip()):
                flush()
                continue
            if header_re.match(line):
                flush()
                current = [line]
                has_record_body = False
                continue
            if owner_re.match(line):
                if has_record_body:
                    flush()
                    current = [line]
                else:
                    current.append(line)
                has_record_body = True
                continue
            if current:
                if re.match(r"^\s*package=\S+\s*$", line):
                    has_record_body = True
                current.append(line)
        flush()
        return blocks

    @staticmethod
    def _block_package(block):
        match = re.search(r"(?m)^\s*package=([^\s]+)\s*$", block)
        return match.group(1) if match else ""

    @staticmethod
    def _block_user_id(block):
        if not block:
            return None
        first_line = block.splitlines()[0].strip()
        header_m = re.search(r"\(userId=(\d+)\)\s*$", first_line)
        header_uid = int(header_m.group(1)) if header_m else None
        body_m = re.search(r"(?m)^\s*ownerPid=\d+[^\n]*\buserId=(\d+)\b", block)
        body_uid = int(body_m.group(1)) if body_m else None
        if header_uid is not None and body_uid is not None and header_uid != body_uid:
            return -1
        if body_uid is not None:
            return body_uid
        return header_uid

    @classmethod
    def _block_session_tag(cls, block):
        if not block:
            return ""
        if cls._block_user_id(block) != 0:
            return ""
        first_line = block.splitlines()[0].strip()
        header_m = re.match(r"^(.*)\s+\(userId=(\d+)\)$", first_line)
        if not header_m or int(header_m.group(2)) != 0:
            return ""
        head = header_m.group(1)
        marker = f" {PACKAGE}/"
        search_from = 0
        while True:
            idx = head.find(marker, search_from)
            if idx < 0:
                break
            left = head[:idx]
            right = head[idx + len(marker) :]
            if left and left == right and cls._is_valid_session_tag(left):
                return left
            search_from = idx + 1
        prefix = f"{PACKAGE}/"
        if head.startswith(prefix):
            tag = head[len(prefix) :]
            if cls._is_valid_session_tag(tag):
                return tag
        return ""

    @staticmethod
    def _media_button_session_info(dump):
        match = re.search(r"(?m)^\s*Media button session is\s+(.+?)\s*$", dump or "")
        if not match:
            return None, None, None
        target = match.group(1).strip()
        if not target or target.lower() == "null":
            return None, None, None
        uid_m = re.match(r"^(.*?)\s+\(userId=(\d+)\)$", target)
        if uid_m:
            spec = uid_m.group(1).strip()
            uid = int(uid_m.group(2))
        else:
            spec = target.split()[0]
            uid = None
        pkg = spec.split("/", 1)[0] if spec else None
        return pkg, spec, uid

    @classmethod
    def _media_button_session_package(cls, dump):
        pkg, _spec, uid = cls._media_button_session_info(dump)
        if pkg is None:
            return None
        if uid is not None and uid != 0:
            return f"user{uid}:{pkg}"
        return pkg

    @classmethod
    def _apple_session_block(cls, dump):
        blocks = cls._split_session_blocks(dump)
        apple_blocks = [
            b
            for b in blocks
            if cls._block_package(b) == PACKAGE and cls._block_user_id(b) in (0, None)
        ]
        if not apple_blocks:
            return ""
        active_blocks = [
            b for b in apple_blocks if re.search(r"(?m)^\s*active=true\s*$", b)
        ]
        if len(active_blocks) == 1:
            return active_blocks[0]
        if len(active_blocks) > 1:
            # Ambiguous multiple active user-0 sessions: prefer exact Media button session header if unique.
            mb_pkg, mb_spec, mb_uid = cls._media_button_session_info(dump)
            if mb_pkg == PACKAGE and mb_spec and mb_uid in (0, None):
                suffix = f"{mb_spec} (userId={mb_uid})" if mb_uid is not None else mb_spec
                matched = [
                    b
                    for b in active_blocks
                    if b.splitlines() and b.splitlines()[0].strip().endswith(suffix)
                ]
                if len(matched) == 1:
                    return matched[0]
            return ""
        if len(apple_blocks) == 1:
            return apple_blocks[0]
        return ""

    @classmethod
    def _can_dispatch_to_apple(cls, dump):
        """Return True only when global media_session dispatch will target user-0 Apple Music."""
        if not dump:
            return False
        mb_pkg = cls._media_button_session_package(dump)
        if mb_pkg is not None:
            return mb_pkg == PACKAGE
        # No explicit media-button session: allow only if user-0 Apple Music is the sole active session.
        blocks = cls._split_session_blocks(dump)
        active_identities = set()
        for b in blocks:
            if not re.search(r"(?m)^\s*active=true\s*$", b):
                continue
            pkg = cls._block_package(b)
            if not pkg:
                continue
            uid = cls._block_user_id(b)
            active_identities.add((pkg, 0 if uid is None else uid))
        return active_identities == {(PACKAGE, 0)}

    @staticmethod
    def _parse_notification(dump):
        candidates = dump.split("NotificationRecord(")
        pkg_re = re.compile(rf"(?<![\w.]){re.escape(PACKAGE)}(?![\w.])")
        for block in candidates:
            if not pkg_re.search(block) or "category=transport" not in block:
                continue
            title_match = re.search(
                r"(?m)^\s*android\.title=String \((.*)\)\s*$", block
            )
            artist_match = re.search(
                r"(?m)^\s*android\.text=String \((.*)\)\s*$", block
            )
            if title_match or artist_match:
                return (
                    title_match.group(1) if title_match else "",
                    artist_match.group(1) if artist_match else "",
                )
        return "", ""

    @staticmethod
    def _metadata_from_description(description, title, artist):
        album = ""
        if title and artist:
            prefix = f"{title}, {artist}, "
            if description.startswith(prefix):
                album = description[len(prefix) :]
                return title, artist, album
        if description:
            parts = description.rsplit(", ", 2)
            if len(parts) == 3:
                fallback_title, fallback_artist, fallback_album = parts
                return fallback_title, fallback_artist, fallback_album
        return title or description, artist, album

    @staticmethod
    def _host_boottime_ms():
        clock_id = getattr(time, "CLOCK_BOOTTIME", None)
        if clock_id is None:
            return None
        try:
            return int(time.clock_gettime(clock_id) * 1000)
        except OSError:
            return None

    @staticmethod
    def _parse_playback_state(block):
        match = re.search(r"(?m)state=PlaybackState \{([^\n]+)", block or "")
        if not match:
            return {
                "state_code": PLAYBACK_STATE_NONE,
                "raw_position_ms": None,
                "position_known": False,
                "speed": 0.0,
                "updated_ms": None,
                "actions": None,
                "can_seek_action": False,
                "active_item_id": None,
                "status": "Stopped",
            }
        full_body = match.group(1)
        head = full_body.split("custom actions=", 1)[0]
        state_m = re.search(r"\bstate=(-?\d+)", head)
        pos_m = re.search(r"\bposition=(-?\d+)", head)
        speed_m = re.search(r"\bspeed=([-\d.]+)", head)
        upd_m = re.search(r"\bupdated=(-?\d+)", head)
        act_m = re.search(r"\bactions=(-?\d+)", head)
        item_m = re.search(r"\bactive item id=(-?\d+)", full_body)

        state_code = int(state_m.group(1)) if state_m else PLAYBACK_STATE_NONE
        raw_position_ms = int(pos_m.group(1)) if pos_m else None
        sanitized_pos = (
            WaydroidAppleMusic._sanitize_position_ms(raw_position_ms)
            if raw_position_ms is not None
            else None
        )
        position_known = sanitized_pos is not None
        if raw_position_ms is not None and not position_known and raw_position_ms > MAX_POSITION_MS:
            raw_position_ms = -1
        try:
            speed = float(speed_m.group(1)) if speed_m else 0.0
            if not math.isfinite(speed):
                speed = 0.0
        except ValueError:
            speed = 0.0
        updated_ms = int(upd_m.group(1)) if upd_m else None
        if updated_ms is not None and updated_ms <= 0:
            updated_ms = None
        actions = int(act_m.group(1)) if act_m else None
        can_seek_action = bool(actions is not None and (actions & ACTION_SEEK_TO))
        active_item_id = int(item_m.group(1)) if item_m else None
        if active_item_id is not None and active_item_id < 0:
            active_item_id = None
        if state_code == PLAYBACK_STATE_PAUSED:
            status = "Paused"
        elif state_code in (3, 4, 5, 6, 8, 10, 11):
            status = "Playing"
        else:
            status = "Stopped"
        return {
            "state_code": state_code,
            "raw_position_ms": raw_position_ms,
            "position_known": position_known,
            "speed": speed,
            "updated_ms": updated_ms,
            "actions": actions,
            "can_seek_action": can_seek_action,
            "active_item_id": active_item_id,
            "status": status,
        }

    @staticmethod
    def _empty_state():
        return {
            "active": False,
            "status": "Stopped",
            "state_code": PLAYBACK_STATE_NONE,
            "position_us": 0,
            "raw_position_ms": None,
            "position_known": False,
            "speed": 0.0,
            "updated_ms": None,
            "actions": None,
            "can_seek_action": False,
            "active_item_id": None,
            "poll_mono": None,
            "poll_boot_ms": None,
            "description": "",
            "title": "",
            "artist": "",
            "album": "",
            "art_url": "",
            "session_tag": "",
            "session_user_id": None,
            "serial": None,
        }

    def _read_state(self):
        self._ensure_local_artwork_state()
        with self.local_artwork_lock:
            poll_artwork_revision = self.local_artwork_revision
        dex_path, _ = self._local_dex_info()
        dex_ready = dex_path is not None
        custom_shell = "_adb_shell" in self.__dict__
        if custom_shell:
            poll_serial = self._snapshot_discovered_serial()
            self._enforce_media_volume()
            poll_started_mono = time.monotonic()
            media = self._adb_shell("dumpsys", "media_session", timeout=5)
        else:
            poll_serial = self._resolve_connected_serial()
            if not poll_serial:
                self._check_audio_watchdog(False, "Stopped")
                empty = self._empty_state()
                empty["dex_ready"] = dex_ready
                return empty
            self._enforce_media_volume(serial=poll_serial)
            poll_started_mono = time.monotonic()
            media = self._run_serial_adb_shell(
                poll_serial, "dumpsys", "media_session", timeout=5
            )
        poll_mono = time.monotonic()
        poll_boot_ms = self._host_boottime_ms()
        if not media:
            self._check_audio_watchdog(False, "Stopped")
            empty = self._empty_state()
            empty["dex_ready"] = dex_ready
            return empty

        block = self._apple_session_block(media)
        if not block:
            self._check_audio_watchdog(False, "Stopped")
            empty = self._empty_state()
            empty["dex_ready"] = dex_ready
            return empty

        active = bool(re.search(r"(?m)^\s*active=true\s*$", block))
        pb = self._parse_playback_state(block)
        state_code = pb["state_code"]
        raw_position_ms = pb["raw_position_ms"]
        position_known = pb["position_known"]
        position_us = max(0, raw_position_ms) * 1000 if position_known else 0
        speed = pb["speed"]
        status = pb["status"]

        description_match = re.search(
            r"(?m)^\s*metadata:.*?description=(.*)\s*$", block
        )
        description = description_match.group(1).strip() if description_match else ""

        if not active and status == "Stopped":
            self._check_audio_watchdog(False, "Stopped")
            empty = self._empty_state()
            empty["dex_ready"] = dex_ready
            return empty

        title, artist = (
            (self.title, self.artist) if description == self.description else ("", "")
        )
        now = time.monotonic()
        if NOTIFICATION_FALLBACK and description and (
            description != self.description or now - self.last_notification_poll >= 5
        ):
            if custom_shell:
                notification = self._adb_shell(
                    "dumpsys", "notification", "--noredact", timeout=5
                )
            else:
                notification = self._run_serial_adb_shell(
                    poll_serial, "dumpsys", "notification", "--noredact", timeout=5
                )
            if notification:
                new_title, new_artist = self._parse_notification(notification)
                title = new_title or title
                artist = new_artist or artist
            self.last_notification_poll = now
        title, artist, album = self._metadata_from_description(
            description, title, artist
        )
        session_user_id = self._block_user_id(block)
        session_tag = self._block_session_tag(block)
        serial = poll_serial
        art_url = ""
        if LOCAL_ARTWORK and title and session_user_id == 0 and session_tag:
            art_url = self._cached_local_artwork(
                title, artist, album, serial=serial, session_tag=session_tag
            )
        if not art_url and CATALOG_ARTWORK and title:
            key = self._artwork_key(title, artist, album)
            if self._local_artwork_fallback_eligible(serial, key):
                art_url = self._cached_artwork(title, artist, album)
                if not art_url:
                    art_url = self._catalog_artwork(title, artist, album)
        self._check_audio_watchdog(active, status)
        return {
            "active": active,
            "status": status,
            "state_code": state_code,
            "position_us": position_us,
            "raw_position_ms": raw_position_ms,
            "position_known": position_known,
            "speed": speed,
            "updated_ms": pb["updated_ms"],
            "actions": pb["actions"],
            "can_seek_action": pb["can_seek_action"],
            "active_item_id": pb["active_item_id"],
            "poll_mono": poll_mono,
            "poll_started_mono": poll_started_mono,
            "poll_boot_ms": poll_boot_ms,
            "description": description,
            "title": title,
            "artist": artist,
            "album": album,
            "art_url": art_url,
            "artwork_revision": poll_artwork_revision,
            "dex_ready": dex_ready,
            "session_tag": session_tag,
            "session_user_id": session_user_id,
            "serial": serial,
        }

    def _resolve_position_from_state(self, state, now_mono, same_track, track_key, serial):
        if "state_code" in state:
            state_code = state["state_code"]
        elif state["status"] == "Playing":
            state_code = PLAYBACK_STATE_PLAYING
        elif state["status"] == "Paused":
            state_code = PLAYBACK_STATE_PAUSED
        else:
            state_code = PLAYBACK_STATE_NONE

        if "raw_position_ms" in state:
            raw_position_ms = state["raw_position_ms"]
        else:
            raw_position_ms = int(state.get("position_us", 0)) // 1000

        sanitized_raw_ms = self._sanitize_position_ms(raw_position_ms)
        if "position_known" in state:
            position_known = bool(state["position_known"]) and sanitized_raw_ms is not None
        else:
            position_known = sanitized_raw_ms is not None

        try:
            speed = float(state.get("speed", 0.0) or 0.0)
            if not math.isfinite(speed):
                speed = 0.0
        except (TypeError, ValueError):
            speed = 0.0
        updated_ms = state.get("updated_ms")
        poll_mono = state.get("poll_mono")
        if poll_mono is None:
            poll_mono = now_mono
        poll_boot_ms = state.get("poll_boot_ms")

        self._position_clock_consistent = False

        # Detect host suspend/resume via divergence between CLOCK_BOOTTIME and CLOCK_MONOTONIC
        suspend_detected = False
        if (
            poll_boot_ms is not None
            and self.last_poll_boot_ms is not None
            and self.last_poll_mono is not None
            and self.published_serial == serial
        ):
            delta_boot_ms = poll_boot_ms - self.last_poll_boot_ms
            delta_mono_ms = (poll_mono - self.last_poll_mono) * 1000.0
            if (delta_boot_ms - delta_mono_ms) >= CLOCK_SUSPEND_GAP_MS:
                suspend_detected = True
                self.clock_post_suspend_wait_fresh = True
        if poll_boot_ms is not None:
            self.last_poll_boot_ms = poll_boot_ms
            self.last_poll_mono = poll_mono

        if not state["active"] or not position_known or sanitized_raw_ms is None:
            return 0, poll_mono, False, None, state_code, speed, False

        raw_position_ms = sanitized_raw_ms
        new_raw_anchor = (track_key, state_code, raw_position_ms, updated_ms, speed)
        prev_raw_anchor = self.raw_anchor if same_track else None
        same_raw_anchor = prev_raw_anchor is not None and prev_raw_anchor == new_raw_anchor
        anchor_changed = (
            prev_raw_anchor is not None
            and (
                prev_raw_anchor[1] != state_code
                or prev_raw_anchor[2] != raw_position_ms
                or prev_raw_anchor[3] != updated_ms
            )
        )
        if anchor_changed or not same_track:
            self.clock_post_suspend_wait_fresh = False

        # Stationary states (Paused, Buffering, Stopped, etc.): never extrapolate
        if state_code != PLAYBACK_STATE_PLAYING or speed <= 0.0:
            pos_us = self._clamp_int64_us(raw_position_ms * 1000)
            if self.duration_us > 0:
                pos_us = min(pos_us, self.duration_us)
            return pos_us, poll_mono, True, new_raw_anchor, state_code, speed, anchor_changed

        # Actively PLAYING (state == 3, speed > 0): use CLOCK_BOOTTIME when compatible
        # On a fresh anchor, re-evaluate clock compatibility instead of keeping a permanent ban.
        if (
            updated_ms is not None
            and updated_ms > 0
            and poll_boot_ms is not None
            and not self.clock_post_suspend_wait_fresh
            and not suspend_detected
        ):
            delta_ms = poll_boot_ms - updated_ms
            future_skew = delta_ms < -CLOCK_FUTURE_TOLERANCE_MS
            fresh_skew = anchor_changed and abs(delta_ms) > CLOCK_FRESH_ANCHOR_MAX_SKEW_MS
            stale_age = delta_ms > CLOCK_MAX_ANCHOR_AGE_MS
            duration_overshoot = (
                self.duration_us > 0
                and delta_ms > 0
                and (raw_position_ms + delta_ms * speed)
                > (self.duration_us / 1000.0 + CLOCK_DURATION_OVERSHOOT_MS)
            )

            if self.clock_incompatible_serial == serial:
                # Re-evaluate when a fresh anchor proves clocks now agree cleanly
                if (
                    anchor_changed
                    and not future_skew
                    and not fresh_skew
                    and not stale_age
                    and not duration_overshoot
                ):
                    self.clock_incompatible_serial = None

            if self.clock_incompatible_serial != serial:
                if future_skew or fresh_skew or (
                    duration_overshoot and not stale_age and not same_raw_anchor
                ):
                    self.clock_incompatible_serial = serial
                elif not stale_age and not duration_overshoot:
                    effective_delta_ms = max(0, delta_ms)
                    pos_us = self._clamp_int64_us(
                        (raw_position_ms + effective_delta_ms * speed) * 1000
                    )
                    if self.duration_us > 0:
                        pos_us = min(pos_us, self.duration_us)
                    self._position_clock_consistent = True
                    return pos_us, poll_mono, True, new_raw_anchor, state_code, speed, anchor_changed

        # Safe fallback when clocks are incompatible, post-suspend, or anchor is stale:
        # ALWAYS preserve monotonic extrapolation across repeated identical anchors
        # (including on the first transition to fallback) so Position never jumps backward.
        if (
            same_raw_anchor
            and self.last_confirmed_position_known
            and self.last_confirmed_state_code == PLAYBACK_STATE_PLAYING
            and self.last_confirmed_speed > 0.0
        ):
            return (
                self.last_confirmed_position_us,
                self.last_confirmed_position_time,
                True,
                new_raw_anchor,
                state_code,
                speed,
                False,
            )

        pos_us = self._clamp_int64_us(raw_position_ms * 1000)
        if self.duration_us > 0:
            pos_us = min(pos_us, self.duration_us)
        return pos_us, poll_mono, True, new_raw_anchor, state_code, speed, anchor_changed

    def _project_position_us(self, base_us, base_mono, state_code, speed, now_mono):
        pos = base_us
        if state_code == PLAYBACK_STATE_PLAYING and speed > 0.0 and math.isfinite(speed):
            pos += int(max(0.0, now_mono - base_mono) * speed * 1_000_000)
        pos = self._clamp_int64_us(pos)
        if self.duration_us > 0:
            pos = min(pos, self.duration_us)
        return pos

    def _evaluate_active_seek(
        self,
        active_seek,
        real_pos_us,
        real_mono,
        real_known,
        state_code,
        speed,
        raw_position_ms,
        updated_ms,
        now_mono,
        poll_mono,
        prev_real_projected_us,
        old_state_code,
        old_speed,
        old_pos_known,
    ):
        """Return ('confirmed', pos_us) | ('external_seek', pos_us) | ('expired', None) | ('pending', None)."""
        target_us = active_seek.get("effective_target_us", active_seek["target_us"])
        pre_raw_ms = active_seek["pre_seek_raw_position_ms"]
        raw_pos_changed = (
            raw_position_ms is not None
            and pre_raw_ms is not None
            and raw_position_ms != pre_raw_ms
        )
        dispatch_ref_mono = (
            active_seek["dispatch_started_mono"]
            if active_seek.get("dispatch_started_mono") is not None
            else active_seek["created_mono"]
        )
        snapshot_is_fresh = poll_mono is None or poll_mono >= dispatch_ref_mono

        if real_known:
            real_now_us = self._project_position_us(
                real_pos_us, real_mono, state_code, speed, now_mono
            )
            ref_mono = (
                active_seek["dispatched_mono"]
                if active_seek["dispatched_mono"] is not None
                else active_seek["created_mono"]
            )
            expected_us = self._project_position_us(
                target_us, ref_mono, state_code, speed, now_mono
            )
            old_expected_us = self._project_position_us(
                active_seek["pre_seek_position_us"],
                active_seek["created_mono"],
                active_seek["pre_seek_state_code"],
                active_seek["pre_seek_speed"],
                now_mono,
            )
            seek_delta_us = abs(target_us - active_seek["pre_seek_position_us"])
            err_to_target = abs(real_now_us - expected_us)
            err_to_old = abs(real_now_us - old_expected_us)
            is_playing = state_code == PLAYBACK_STATE_PLAYING and speed > 0.0

            # 1. Own-command confirmation: requires dispatched command, fresh snapshot,
            #    actual raw position change (never updated-only), and displacement beyond
            #    natural playback progression toward effective_target_us.
            if (
                self.seek_pending is None
                and active_seek["dispatched"]
                and snapshot_is_fresh
                and raw_pos_changed
            ):
                if not is_playing:
                    if seek_delta_us >= 500_000:
                        if (
                            err_to_target <= SEEK_CONFIRM_TOLERANCE_US
                            and err_to_target < err_to_old
                        ):
                            return "confirmed", real_now_us
                    elif seek_delta_us >= 1_000:
                        tol = max(100_000, seek_delta_us // 2)
                        if err_to_target <= tol and err_to_target < err_to_old:
                            return "confirmed", real_now_us
                else:
                    if seek_delta_us >= 500_000:
                        if (
                            err_to_target <= SEEK_CONFIRM_TOLERANCE_US
                            and err_to_target < err_to_old
                            and err_to_old >= 250_000
                        ):
                            return "confirmed", real_now_us
                    elif seek_delta_us >= 50_000:
                        tol = max(150_000, seek_delta_us // 2)
                        min_shift = max(100_000, seek_delta_us // 2)
                        if (
                            err_to_target <= tol
                            and err_to_target < err_to_old
                            and err_to_old >= min_shift
                        ):
                            return "confirmed", real_now_us

            pre_updated = active_seek.get("pre_seek_updated_ms")
            if (self.seek_pending is None and active_seek["dispatched"] and snapshot_is_fresh
                    and is_playing and self._position_clock_consistent
                    and raw_position_ms is not None and raw_position_ms == pre_raw_ms
                    and updated_ms is not None and pre_updated is not None and updated_ms > pre_updated
                    and seek_delta_us >= 500_000
                    and abs(raw_position_ms * 1000 - target_us) <= SEEK_CONFIRM_TOLERANCE_US
                    and err_to_target <= SEEK_CONFIRM_TOLERANCE_US
                    and err_to_target < err_to_old and err_to_old >= 500_000):
                return "confirmed", real_now_us

            # 2. External seek during pending: distinguish credible external jump relative
            #    to the last real trajectory from confirmation of our own target.
            if snapshot_is_fresh and old_pos_known and prev_real_projected_us is not None and raw_pos_changed:
                stationary = (
                    (old_state_code != PLAYBACK_STATE_PLAYING or old_speed <= 0.0)
                    and not is_playing
                )
                ext_threshold = (
                    STATIONARY_EXTERNAL_SEEK_US if stationary else EXTERNAL_SEEK_JUMP_US
                )
                if abs(real_now_us - prev_real_projected_us) >= ext_threshold:
                    looks_like_own_target = (
                        active_seek["dispatched"]
                        and snapshot_is_fresh
                        and err_to_target <= SEEK_CONFIRM_TOLERANCE_US
                        and err_to_target < err_to_old
                    )
                    if not looks_like_own_target:
                        return "external_seek", real_now_us

        if now_mono >= active_seek["confirm_deadline"] or (
            not active_seek["dispatched"] and now_mono >= active_seek["dispatch_deadline"]
        ):
            return "expired", None
        return "pending", None

    def _apply_state(self, state):
        self._ensure_local_artwork_state()
        self.consecutive_poll_failures = 0
        now_mono = time.monotonic()
        old_player = self._player_properties()
        if "CanSeek" in old_player:
            old_player["CanSeek"] = dbus.Boolean(self.published_can_seek)
        old_description = self.description
        old_state_code = self.playback_state_code
        old_speed = self.speed
        old_confirmed_pos_us = self.last_confirmed_position_us
        old_confirmed_pos_time = self.last_confirmed_position_time
        old_confirmed_pos_known = self.last_confirmed_position_known
        old_raw_anchor = self.raw_anchor
        old_had_anchor = old_raw_anchor is not None
        old_actions = self.last_actions
        old_can_seek_action = self.can_seek_action
        state_serial = (
            state.get("serial")
            if "serial" in state
            else self._snapshot_discovered_serial()
        )
        state_tag = state.get("session_tag", "")
        state_user_id = (
            state["session_user_id"]
            if "session_user_id" in state
            else (0 if state.get("active") else None)
        )
        state_active_item_id = state.get("active_item_id")
        state_track_key = (
            self._artwork_key(state["title"], state["artist"], state["album"])
            if state.get("title")
            else ""
        )

        serial_changed = False
        track_or_tag_changed = False
        queue_item_changed = False
        became_active = bool(state["active"] and not self.session_active)
        effective_art_url = state["art_url"]

        if "dex_ready" in state:
            with self.local_artwork_lock:
                self.local_dex_ready = bool(state["dex_ready"])

        if not state["active"]:
            self._reset_local_artwork_connection_state()
        else:
            with self.local_artwork_lock:
                prev_serial = (
                    self.published_serial
                    if self.published_serial is not None
                    else self.local_artwork_last_serial
                )
                prev_tag = (
                    self.published_session_tag
                    if self.published_session_tag
                    else self.local_artwork_last_tag
                )
                serial_changed = (
                    prev_serial is not None and state_serial != prev_serial
                )
                tag_changed = (
                    prev_tag is not None and state_tag != prev_tag
                )
                user_changed = (
                    self.published_user_id is not None
                    and state_user_id != self.published_user_id
                )
                queue_item_changed = (
                    self.published_active_item_id is not None
                    and state_active_item_id is not None
                    and state_active_item_id != self.published_active_item_id
                )
                metadata_changed = (
                    state["description"] != old_description
                    or (state["title"], state["artist"], state["album"])
                    != (self.title, self.artist, self.album)
                )
                track_or_tag_changed = (
                    tag_changed
                    or user_changed
                    or queue_item_changed
                    or metadata_changed
                )
                source_changed = serial_changed or tag_changed or user_changed

                if serial_changed:
                    self.local_artwork_generation += 1
                    self.local_artwork_pending = None
                    self.local_artwork_dex_serial = None
                    self.local_artwork_dex_sha256 = ""
                    self.local_artwork_api_incompatible_serial = None
                    self.local_artwork_attempts.clear()
                    self.local_artwork_next_retry.clear()
                    self.local_artwork_failures.clear()
                    self.meta_pending = None
                    self.meta_attempts.clear()
                    self.meta_next_retry.clear()
                    self.meta_failures.clear()
                    self.seek_pending = None
                    self.active_seek = None
                    self._cancel_seek_timer_locked()
                    self.seek_api_incompatible_serial = None
                    self.seek_dex_blocked_serial = None
                    self.seek_dex_blocked_until = 0.0
                    self.seek_unsupported_generation = None
                    self.seek_unsupported_actions = None
                    self.seek_next_pending = None
                    self.seek_next_dispatched_generation = None
                    self.clock_incompatible_serial = None
                    self.last_poll_mono = None
                    self.last_poll_boot_ms = None
                    self.clock_post_suspend_wait_fresh = False
                    self.buffering_started_mono = None
                    self.media_id_unstable_serial = None
                    self.media_id_owner.clear()
                    self.media_id_cache.clear()
                    self.duration_cache.clear()
                    self.verified_helper_meta = None
                    self.verified_helper_meta_cache.clear()
                    self.track_artwork_untrusted_generation = None
                    self.raw_anchor = None
                elif track_or_tag_changed:
                    self.local_artwork_generation += 1
                    self.local_artwork_pending = None
                    self.local_artwork_attempts.clear()
                    self.local_artwork_next_retry.clear()
                    self.local_artwork_failures.clear()
                    self.meta_pending = None
                    self.meta_attempts.clear()
                    self.meta_next_retry.clear()
                    self.meta_failures.clear()
                    self.seek_pending = None
                    self.active_seek = None
                    self._cancel_seek_timer_locked()
                    self.seek_unsupported_generation = None
                    self.seek_unsupported_actions = None
                    self.seek_next_pending = None
                    self.seek_next_dispatched_generation = None
                    self.buffering_started_mono = None
                    self.verified_helper_meta = None
                    self.raw_anchor = None

                cache_key = self._source_cache_key(
                    state_serial, state_tag, state_track_key
                )
                if queue_item_changed:
                    self.duration_cache.pop(cache_key, None)
                    self.media_id_cache.pop(cache_key, None)
                    self.verified_helper_meta_cache.pop(cache_key, None)
                    self.track_artwork_untrusted_generation = self.local_artwork_generation

                self.published_serial = state_serial
                self.local_artwork_last_serial = state_serial
                self.published_session_tag = state_tag
                self.local_artwork_last_tag = state_tag
                self.published_user_id = state_user_id
                self.published_active_item_id = state_active_item_id

                has_track_meta = bool(
                    state["title"] or state["artist"] or state["album"]
                )
                if not has_track_meta:
                    self.published_track_id = ""
                elif (
                    became_active
                    or source_changed
                    or track_or_tag_changed
                    or not self.published_track_id
                ):
                    self.track_instance_seq += 1
                    self.published_track_id = (
                        f"{TRACK_ID_PREFIX}{self.track_instance_seq}"
                    )

                if (
                    serial_changed
                    or track_or_tag_changed
                    or became_active
                    or (self.duration_us <= 0 and cache_key in self.duration_cache)
                ):
                    self.duration_us = self.duration_cache.get(cache_key, 0)
                    self.track_media_id = (
                        self.media_id_cache.get(cache_key, "")
                        if self.media_id_unstable_serial != state_serial
                        else ""
                    )
                    cached_verified = self.verified_helper_meta_cache.get(cache_key)
                    self.verified_helper_meta = (
                        dict(cached_verified)
                        if isinstance(cached_verified, dict)
                        else None
                    )
                if self.track_artwork_untrusted_generation == self.local_artwork_generation:
                    effective_art_url = ""

        same_track = (
            state["active"]
            and not became_active
            and not serial_changed
            and not track_or_tag_changed
        )

        if same_track:
            state_art_rev = state.get("artwork_revision")
            with self.local_artwork_lock:
                cur_art_rev = self.local_artwork_revision
                untrusted = (
                    self.track_artwork_untrusted_generation
                    == self.local_artwork_generation
                )
            if (
                not untrusted
                and self.art_url
                and state_art_rev is not None
                and state_art_rev < cur_art_rev
            ):
                # Stale poll captured before _finish_local_artwork wrote the cover:
                # preserve ready artwork without overwriting or re-scheduling.
                effective_art_url = self.art_url

        (
            real_pos_us,
            real_mono,
            real_known,
            real_raw_anchor,
            state_code,
            speed,
            anchor_changed,
        ) = self._resolve_position_from_state(
            state, now_mono, same_track, state_track_key, state_serial
        )

        with self.local_artwork_lock:
            self.session_active = state["active"]
            self.playback_status = state["status"]
            self.playback_state_code = state_code
            self.speed = speed
            if not state["active"]:
                self.playback_rate = 1.0
            elif state_code == PLAYBACK_STATE_PLAYING and speed > 0.0:
                self.playback_rate = speed
            new_actions = state.get("actions")
            new_can_seek_action = bool(state.get("can_seek_action", False))
            if (
                self.seek_unsupported_generation == self.local_artwork_generation
                and new_can_seek_action
                and (
                    (not old_can_seek_action)
                    or (
                        new_actions is not None
                        and self.seek_unsupported_actions is not None
                        and new_actions != self.seek_unsupported_actions
                    )
                )
            ):
                self.seek_unsupported_generation = None
                self.seek_unsupported_actions = None
            self.last_actions = new_actions
            self.can_seek_action = new_can_seek_action
            self.session_tag = state_tag
            self.description = state["description"]
            self.title = state["title"]
            self.artist = state["artist"]
            self.album = state["album"]
            self.art_url = effective_art_url

            self.raw_anchor = real_raw_anchor
            self.last_confirmed_position_us = real_pos_us
            self.last_confirmed_position_time = real_mono
            self.last_confirmed_position_known = real_known
            self.last_confirmed_state_code = state_code
            self.last_confirmed_speed = speed
            # Real position fields always reflect confirmed PlaybackState (never optimistic overlay)
            self.position_us = real_pos_us
            self.position_time = real_mono
            self.position_known = real_known

            # Track buffering duration to re-sync clients exiting long buffering
            exited_long_buffering = False
            if state["active"] and state_code == PLAYBACK_STATE_BUFFERING:
                if self.buffering_started_mono is None:
                    self.buffering_started_mono = now_mono
            else:
                if (
                    same_track
                    and old_state_code == PLAYBACK_STATE_BUFFERING
                    and state_code == PLAYBACK_STATE_PLAYING
                    and self.buffering_started_mono is not None
                    and (now_mono - self.buffering_started_mono) >= BUFFERING_RESYNC_SECONDS
                ):
                    exited_long_buffering = True
                self.buffering_started_mono = None

            # If real position became unknown (e.g. raw=-1) or seek action dropped,
            # cancel active and pending seeks immediately.
            if not real_known or not self.can_seek_action:
                if self.active_seek is not None or self.seek_pending is not None:
                    self.seek_seq += 1
                    self.active_seek = None
                    self.seek_pending = None
                    self._cancel_seek_timer_locked()

            prev_real_projected = (
                self._project_position_us(
                    old_confirmed_pos_us,
                    old_confirmed_pos_time,
                    old_state_code,
                    old_speed,
                    now_mono,
                )
                if (same_track and old_had_anchor and old_confirmed_pos_known)
                else None
            )

            seeked_position_us = None
            active_seek = self.active_seek
            if active_seek is not None:
                raw_pos_ms = state.get("raw_position_ms")
                if raw_pos_ms is None and "raw_position_ms" not in state:
                    raw_pos_ms = int(state.get("position_us", 0)) // 1000
                verdict, confirmed_us = self._evaluate_active_seek(
                    active_seek,
                    real_pos_us,
                    real_mono,
                    real_known,
                    state_code,
                    speed,
                    raw_pos_ms,
                    state.get("updated_ms"),
                    now_mono,
                    state.get("poll_started_mono", state.get("poll_mono")),
                    prev_real_projected,
                    old_state_code,
                    old_speed,
                    old_confirmed_pos_known,
                )
                if verdict == "confirmed":
                    self.active_seek = None
                    self._cancel_seek_timer_locked()
                    seeked_position_us = confirmed_us
                elif verdict == "external_seek":
                    if self.seek_pending is None:
                        self.active_seek = None
                        self._cancel_seek_timer_locked()
                    seeked_position_us = confirmed_us
                elif verdict == "expired":
                    self.active_seek = None
                    self._cancel_seek_timer_locked()
                else:
                    # Keep optimistic position on active_seek while awaiting confirmation;
                    # freeze optimistic extrapolation if playback paused or buffered.
                    if (
                        active_seek["optimistic_state_code"] == PLAYBACK_STATE_PLAYING
                        and state_code != PLAYBACK_STATE_PLAYING
                    ):
                        active_seek["optimistic_position_us"] = self._project_position_us(
                            active_seek["optimistic_position_us"],
                            active_seek["optimistic_time"],
                            active_seek["optimistic_state_code"],
                            active_seek["optimistic_speed"],
                            now_mono,
                        )
                        active_seek["optimistic_time"] = now_mono
                        active_seek["optimistic_state_code"] = state_code
                        active_seek["optimistic_speed"] = speed
            else:
                if (
                    same_track
                    and old_had_anchor
                    and old_confirmed_pos_known
                    and real_known
                    and prev_real_projected is not None
                ):
                    real_now_us = self._project_position_us(
                        real_pos_us, real_mono, state_code, speed, now_mono
                    )
                    old_raw_ms = old_raw_anchor[2] if old_raw_anchor is not None else None
                    new_raw_ms = real_raw_anchor[2] if real_raw_anchor is not None else None
                    raw_changed = (
                        old_raw_ms is not None
                        and new_raw_ms is not None
                        and new_raw_ms != old_raw_ms
                    )
                    both_stationary = (
                        (old_state_code != PLAYBACK_STATE_PLAYING or old_speed <= 0.0)
                        and (state_code != PLAYBACK_STATE_PLAYING or speed <= 0.0)
                    )
                    if both_stationary:
                        if raw_changed and abs(real_now_us - prev_real_projected) >= STATIONARY_EXTERNAL_SEEK_US:
                            seeked_position_us = real_now_us
                    elif anchor_changed and (raw_changed or (
                        state_code == PLAYBACK_STATE_PLAYING and speed > 0.0
                        and self._position_clock_consistent
                        and old_raw_anchor[3] is not None and real_raw_anchor[3] is not None
                        and real_raw_anchor[3] > old_raw_anchor[3]
                    )):
                        if abs(real_now_us - prev_real_projected) >= EXTERNAL_SEEK_JUMP_US:
                            seeked_position_us = real_now_us
                    if seeked_position_us is None and exited_long_buffering:
                        seeked_position_us = real_now_us

        new_player = self._player_properties()
        self.published_can_seek = bool(new_player.get("CanSeek", False))
        changed = {}
        # CanControl MUST NOT be emitted in PropertiesChanged per MPRIS specification.
        for key in (
            "PlaybackStatus",
            "Metadata",
            "Rate",
            "MinimumRate",
            "MaximumRate",
            "CanGoNext",
            "CanGoPrevious",
            "CanPlay",
            "CanPause",
            "CanSeek",
        ):
            if key in new_player and old_player.get(key) != new_player[key]:
                changed[key] = new_player[key]
        if changed:
            self.PropertiesChanged(PLAYER_IFACE, changed, [])
        if seeked_position_us is not None:
            self.Seeked(dbus.Int64(self._clamp_int64_us(seeked_position_us)))
        if state["active"] and not effective_art_url:
            self._maybe_schedule_local_artwork(state)
        if state["active"] and state["title"] and self.duration_us <= 0:
            self._maybe_schedule_meta(state)
        return False

    def _apply_state_safely(self, state):
        try:
            return self._apply_state(state)
        except Exception as error:
            print(
                f"Could not publish Apple Music state: {type(error).__name__}",
                flush=False,
            )
            return False
        finally:
            self.poll_running = False

    def _poll_failed(self, error):
        self.consecutive_poll_failures = (
            getattr(self, "consecutive_poll_failures", 0) + 1
        )
        if self.consecutive_poll_failures >= MAX_CONSECUTIVE_POLL_FAILURES:
            try:
                self._apply_state(self._empty_state())
                self.consecutive_poll_failures = MAX_CONSECUTIVE_POLL_FAILURES
            except Exception:
                pass
        self.poll_running = False
        return False

    def _poll_worker(self):
        try:
            state = self._read_state()
        except Exception as error:
            err_name = type(error).__name__
            print(f"Could not read Apple Music state: {err_name}", flush=True)
            GLib.idle_add(self._poll_failed, err_name)
            return
        GLib.idle_add(self._apply_state_safely, state)

    def poll(self):
        if not self.poll_running:
            self.poll_running = True
            threading.Thread(target=self._poll_worker, daemon=True).start()
        return True

    def _dispatch_sync(self, command, expected_serial=None, expected_generation=None):
        self._ensure_local_artwork_state()
        if expected_serial is None and "_adb_shell" in self.__dict__:
            media = self._adb_shell("dumpsys", "media_session", timeout=3)
            if not self._can_dispatch_to_apple(media):
                return False
            self._adb_shell("cmd", "media_session", "dispatch", command, timeout=3)
            return True

        def _matches_expected():
            if expected_serial is None:
                return True
            with self.local_artwork_lock:
                if (
                    self.published_serial != expected_serial
                    or self.serial != expected_serial
                    or not self.session_active
                ):
                    return False
                if (
                    expected_generation is not None
                    and self.local_artwork_generation != expected_generation
                ):
                    return False
            return True

        if not _matches_expected():
            return False

        serial = (
            expected_serial
            if expected_serial is not None
            else self._resolve_connected_serial()
        )
        if not serial:
            return False
        media = self._run_serial_adb_shell(serial, "dumpsys", "media_session", timeout=3)
        if not self._can_dispatch_to_apple(media):
            return False
        if not _matches_expected():
            return False
        self._run_serial_adb_shell(
            serial, "cmd", "media_session", "dispatch", command, timeout=3
        )
        return True

    def _dispatch(self, command, expected_serial=None, expected_generation=None):
        def worker():
            self._dispatch_sync(
                command,
                expected_serial=expected_serial,
                expected_generation=expected_generation,
            )

        threading.Thread(target=worker, daemon=True).start()

    def _launch(self):
        def worker():
            self._run(["waydroid", "app", "launch", PACKAGE], timeout=15)

        threading.Thread(target=worker, daemon=True).start()

    def _track_id(self):
        self._ensure_local_artwork_state()
        return self.published_track_id

    def _metadata(self):
        self._ensure_seek_state()
        track_id = self._track_id()
        if not track_id:
            return dbus.Dictionary({}, signature="sv")
        metadata = {
            "mpris:trackid": dbus.ObjectPath(track_id),
            "xesam:title": dbus.String(self.title or "Apple Music"),
        }
        if 0 < self.duration_us <= MAX_POSITION_US:
            metadata["mpris:length"] = dbus.Int64(self.duration_us)
        if self.artist:
            metadata["xesam:artist"] = dbus.Array(
                [dbus.String(self.artist)], signature="s"
            )
        if self.album:
            metadata["xesam:album"] = dbus.String(self.album)
        if self.art_url:
            metadata["mpris:artUrl"] = dbus.String(self.art_url)
        return dbus.Dictionary(metadata, signature="sv")

    def _position(self):
        self._ensure_local_artwork_state()
        now = time.monotonic()
        with self.local_artwork_lock:
            if not self.last_confirmed_position_known:
                return dbus.Int64(0)
            active = self.active_seek
            if active is not None:
                optimistic_valid = now < active["confirm_deadline"] and (
                    active["dispatched"] or now < active["dispatch_deadline"]
                )
                if optimistic_valid:
                    position = self._project_position_us(
                        active["optimistic_position_us"],
                        active["optimistic_time"],
                        active["optimistic_state_code"],
                        active["optimistic_speed"],
                        now,
                    )
                    return dbus.Int64(position)
                # Time-bounded optimism expires even without a new poll
                self.active_seek = None
                self._cancel_seek_timer_locked()
            position = self._project_position_us(
                self.last_confirmed_position_us,
                self.last_confirmed_position_time,
                self.last_confirmed_state_code,
                self.last_confirmed_speed,
                now,
            )
            return dbus.Int64(position)

    def _can_seek(self):
        self._ensure_local_artwork_state()
        now = time.monotonic()
        with self.local_artwork_lock:
            if not self.session_active:
                return False
            if self.playback_status not in ("Playing", "Paused"):
                return False
            if not self.can_seek_action:
                return False
            if not self.last_confirmed_position_known or not (0 < self.duration_us <= MAX_POSITION_US):
                return False
            if not self.published_track_id:
                return False
            if self.published_user_id != 0:
                return False
            if not self._is_valid_session_tag(self.published_session_tag):
                return False
            serial = self.published_serial
            if not serial or self.serial != serial or self._seek_identity(serial) is None:
                return False
            if (
                self.seek_api_incompatible_serial == serial
                or self.local_artwork_api_incompatible_serial == serial
            ):
                return False
            if (
                self.seek_dex_blocked_serial == serial
                and now < self.seek_dex_blocked_until
            ):
                return False
            if self.seek_unsupported_generation == self.local_artwork_generation:
                return False
            return bool(self.local_dex_ready)

    def _root_properties(self):
        return {
            "CanQuit": dbus.Boolean(False),
            "CanRaise": dbus.Boolean(True),
            "HasTrackList": dbus.Boolean(False),
            "Identity": dbus.String("Apple Music (Waydroid)"),
            "DesktopEntry": dbus.String("waydroid.com.apple.android.music"),
            "SupportedUriSchemes": dbus.Array([], signature="s"),
            "SupportedMimeTypes": dbus.Array([], signature="s"),
        }

    def _player_properties(self):
        self._ensure_seek_state()
        controllable = self.session_active
        rate = self.playback_rate if self.playback_rate > 0.0 else 1.0
        min_rate = min(1.0, rate)
        max_rate = max(1.0, rate)
        return {
            "PlaybackStatus": dbus.String(self.playback_status),
            "LoopStatus": dbus.String("None"),
            "Rate": dbus.Double(rate),
            "Shuffle": dbus.Boolean(False),
            "Metadata": self._metadata(),
            "Volume": dbus.Double(1.0),
            "Position": self._position(),
            "MinimumRate": dbus.Double(min_rate),
            "MaximumRate": dbus.Double(max_rate),
            "CanGoNext": dbus.Boolean(controllable),
            "CanGoPrevious": dbus.Boolean(controllable),
            "CanPlay": dbus.Boolean(controllable),
            "CanPause": dbus.Boolean(controllable),
            "CanSeek": dbus.Boolean(self._can_seek()),
            "CanControl": dbus.Boolean(True),
        }

    @dbus.service.method(PROPERTIES_IFACE, in_signature="ss", out_signature="v")
    def Get(self, interface_name, property_name):
        if interface_name == PLAYER_IFACE and property_name == "Position":
            return self._position()
        properties = self.GetAll(interface_name)
        if property_name not in properties:
            raise MprisError(f"Unknown property {property_name}")
        return properties[property_name]

    @dbus.service.method(PROPERTIES_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface_name):
        if interface_name == ROOT_IFACE:
            return dbus.Dictionary(self._root_properties(), signature="sv")
        if interface_name == PLAYER_IFACE:
            return dbus.Dictionary(self._player_properties(), signature="sv")
        raise MprisError(f"Unknown interface {interface_name}")

    @dbus.service.method(PROPERTIES_IFACE, in_signature="ssv")
    def Set(self, interface_name, property_name, value):
        if interface_name == PLAYER_IFACE and property_name == "Rate":
            if isinstance(value, bool):
                raise MprisError("Invalid Rate value")
            try:
                rate = float(value)
            except (TypeError, ValueError) as exc:
                raise MprisError("Invalid Rate value") from exc
            if not math.isfinite(rate):
                raise MprisError("Invalid Rate value")
            if rate == 0.0:
                if self.session_active:
                    self.Pause()
                return
            # Unsupported non-zero rates are ignored without controlling Android playback speed.
            return
        raise MprisNotSupported(f"{interface_name}.{property_name} is read-only")

    @dbus.service.signal(PROPERTIES_IFACE, signature="sa{sv}as")
    def PropertiesChanged(self, interface_name, changed_properties, invalidated):
        pass

    @dbus.service.method(ROOT_IFACE)
    def Raise(self):
        self._launch()

    @dbus.service.method(ROOT_IFACE)
    def Quit(self):
        pass

    @dbus.service.method(PLAYER_IFACE)
    def Next(self):
        self._dispatch("next")

    @dbus.service.method(PLAYER_IFACE)
    def Previous(self):
        self._dispatch("previous")

    @dbus.service.method(PLAYER_IFACE)
    def Pause(self):
        self._dispatch("pause")

    @dbus.service.method(PLAYER_IFACE)
    def PlayPause(self):
        self._dispatch("play-pause")

    @dbus.service.method(PLAYER_IFACE)
    def Stop(self):
        self._dispatch("stop")

    @dbus.service.method(PLAYER_IFACE)
    def Play(self):
        self._dispatch("play")

    @dbus.service.method(PLAYER_IFACE, in_signature="x")
    def Seek(self, offset):
        self._ensure_local_artwork_state()
        if not self._can_seek():
            return
        try:
            offset_us = int(offset)
        except (TypeError, ValueError):
            return
        target_us = int(self._position()) + offset_us
        if target_us < 0:
            target_us = 0
        elif self.duration_us > 0 and target_us > self.duration_us:
            self._schedule_seek_next()
            return
        self._schedule_seek(target_us)

    @dbus.service.method(PLAYER_IFACE, in_signature="ox")
    def SetPosition(self, track_id, position):
        self._ensure_local_artwork_state()
        if not self._can_seek():
            return
        current_track_id = self._track_id()
        if not current_track_id or str(track_id) != current_track_id:
            return
        try:
            pos_us = int(position)
        except (TypeError, ValueError):
            return
        if pos_us < 0:
            return
        if self.duration_us > 0 and pos_us > self.duration_us:
            return
        self._schedule_seek(pos_us)

    @dbus.service.method(PLAYER_IFACE, in_signature="s")
    def OpenUri(self, uri):
        raise MprisNotSupported("Opening URIs is not exposed by this bridge")

    @dbus.service.signal(PLAYER_IFACE, signature="x")
    def Seeked(self, position):
        pass


def main():
    DBusGMainLoop(set_as_default=True)
    bus = dbus.SessionBus()
    bus_name = dbus.service.BusName(
        BUS_NAME, bus=bus, allow_replacement=True, replace_existing=True
    )
    WaydroidAppleMusic(bus_name)
    GLib.MainLoop().run()


if __name__ == "__main__":
    main()
