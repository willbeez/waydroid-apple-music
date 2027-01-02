"""Regression tests for MPRIS session identity, seeking and artwork.

Uses real compiled Java methods from src/android/MediaSessionArtworkHelper.java
and real thread interleaving (threading.Event barriers) where mocks hide races.
"""

import atexit
import base64
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import dbus

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tests.test_bridge import MODULE, ROOT
    from tests.test_local_artwork import VALID_JPEG, VALID_PNG, make_valid_jpeg, make_valid_png
    from tests.test_mpris_seek import make_bridge, make_state, seed_source_duration
else:
    from tests.test_bridge import MODULE, ROOT
    from tests.test_local_artwork import VALID_JPEG, VALID_PNG, make_valid_jpeg, make_valid_png
    from tests.test_mpris_seek import make_bridge, make_state, seed_source_duration

Bridge = MODULE.WaydroidAppleMusic
JAVA_HELPER_SRC = ROOT / "src" / "android" / "MediaSessionArtworkHelper.java"
HAS_JAVA_TOOLCHAIN = bool(shutil.which("javac") and shutil.which("java"))
HAS_DBUS_RUN_SESSION = bool(shutil.which("dbus-run-session"))


ANDROID_TEST_STUBS = {
    "android/content/ComponentName.java": """
package android.content;
public class ComponentName {}
""",
    "android/graphics/Bitmap.java": """
package android.graphics;
import java.io.OutputStream;
public class Bitmap {
    public enum CompressFormat { JPEG, PNG }
    public int getWidth() { return 1; }
    public int getHeight() { return 1; }
    public boolean compress(CompressFormat f, int q, OutputStream out) { return false; }
}
""",
    "android/os/IBinder.java": """
package android.os;
public interface IBinder {}
""",
    "android/os/Looper.java": """
package android.os;
public class Looper {
    public static Looper getMainLooper() { return new Looper(); }
    public static void prepareMainLooper() {}
}
""",
    "android/media/MediaMetadata.java": """
package android.media;
import android.graphics.Bitmap;
import java.util.HashMap;
import java.util.Map;
public class MediaMetadata {
    public static final String METADATA_KEY_TITLE = "android.media.metadata.TITLE";
    public static final String METADATA_KEY_ARTIST = "android.media.metadata.ARTIST";
    public static final String METADATA_KEY_ALBUM_ARTIST = "android.media.metadata.ALBUM_ARTIST";
    public static final String METADATA_KEY_ALBUM = "android.media.metadata.ALBUM";
    public static final String METADATA_KEY_MEDIA_ID = "android.media.metadata.MEDIA_ID";
    public static final String METADATA_KEY_DURATION = "android.media.metadata.DURATION";
    public static final String METADATA_KEY_ALBUM_ART = "android.media.metadata.ALBUM_ART";
    public static final String METADATA_KEY_ART = "android.media.metadata.ART";
    public static final String METADATA_KEY_DISPLAY_ICON = "android.media.metadata.DISPLAY_ICON";
    private final Map<String, String> strings = new HashMap<>();
    private final Map<String, Long> longs = new HashMap<>();
    public MediaMetadata putString(String k, String v) { strings.put(k, v); return this; }
    public MediaMetadata putLong(String k, long v) { longs.put(k, v); return this; }
    public String getString(String k) { return strings.get(k); }
    public long getLong(String k) { Long v = longs.get(k); return v == null ? 0L : v; }
    public Bitmap getBitmap(String k) { return null; }
}
""",
    "android/media/session/PlaybackState.java": """
package android.media.session;
public class PlaybackState {
    public static final long ACTION_SEEK_TO = 1L << 8;
    private final long actions;
    public PlaybackState(long actions) { this.actions = actions; }
    public long getActions() { return actions; }
}
""",
    "android/media/session/MediaSession.java": """
package android.media.session;
public class MediaSession {
    public static class Token {
        private final Object binder;
        public Token(Object binder) { this.binder = binder; }
        public Object getBinder() { return binder; }
    }
}
""",
}


JAVA_DRIVER = r"""
import android.media.MediaMetadata;
import android.media.session.PlaybackState;
import java.io.ByteArrayInputStream;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;

public class HelperTestDriver {
    public static final class FakeController {
        private final String pkg;
        private final String tag;
        private final PlaybackState playbackState;
        private final MediaMetadata metadata;
        public final List<String> calls = new ArrayList<>();
        public long lastSeekMs = -1L;

        public FakeController(String pkg, String tag, PlaybackState playbackState, MediaMetadata metadata) {
            this.pkg = pkg;
            this.tag = tag;
            this.playbackState = playbackState;
            this.metadata = metadata;
        }

        public String getPackageName() { return pkg; }
        public String getTag() { return tag; }

        public PlaybackState getPlaybackState() {
            calls.add("getPlaybackState");
            return playbackState;
        }

        public MediaMetadata getMetadata() {
            calls.add("getMetadata");
            return metadata;
        }

        public void seekTo(String callingPackage, long posMs) {
            calls.add("seekTo:" + posMs);
            lastSeekMs = posMs;
        }
    }

    private static MediaMetadata meta(String id, String title, String artist, String album, long durMs) {
        MediaMetadata m = new MediaMetadata();
        if (id != null) m.putString(MediaMetadata.METADATA_KEY_MEDIA_ID, id);
        if (title != null) m.putString(MediaMetadata.METADATA_KEY_TITLE, title);
        if (artist != null) m.putString(MediaMetadata.METADATA_KEY_ARTIST, artist);
        if (album != null) m.putString(MediaMetadata.METADATA_KEY_ALBUM, album);
        if (durMs > 0) m.putLong(MediaMetadata.METADATA_KEY_DURATION, durMs);
        return m;
    }

    public static void main(String[] args) throws Exception {
        String cmd = args[0];
        if ("test_01_matching".equals(cmd)) {
            MediaSessionArtworkHelper.MetadataFields curConflict =
                    MediaSessionArtworkHelper.extractMetadataFields(meta("0", "New", "Y", "ZZ", 120000));
            boolean sameIdConflictingMeta = MediaSessionArtworkHelper.matchesExpectedTrack(
                    curConflict, "0", "Old", "X", "XX");

            MediaSessionArtworkHelper.MetadataFields curArtistConflict =
                    MediaSessionArtworkHelper.extractMetadataFields(meta("0", "Song", "NewArtist", "LP", 120000));
            boolean sameIdArtistConflict = MediaSessionArtworkHelper.matchesExpectedTrack(
                    curArtistConflict, "0", "Song", "OldArtist", "LP");

            MediaSessionArtworkHelper.MetadataFields curAlbumConflict =
                    MediaSessionArtworkHelper.extractMetadataFields(meta("0", "Song", "Artist", "NewLP", 120000));
            boolean sameIdAlbumConflict = MediaSessionArtworkHelper.matchesExpectedTrack(
                    curAlbumConflict, "0", "Song", "Artist", "OldLP");

            MediaSessionArtworkHelper.MetadataFields curMissingAll =
                    MediaSessionArtworkHelper.extractMetadataFields(meta("", "T", "", "", 120000));
            boolean vanishedIdAndFields = MediaSessionArtworkHelper.matchesExpectedTrack(
                    curMissingAll, "id", "T", "A", "LP");

            MediaSessionArtworkHelper.MetadataFields curMissingIdOnly =
                    MediaSessionArtworkHelper.extractMetadataFields(meta("", "T", "A", "LP", 120000));
            boolean vanishedIdOnly = MediaSessionArtworkHelper.matchesExpectedTrack(
                    curMissingIdOnly, "id", "T", "A", "LP");

            MediaSessionArtworkHelper.MetadataFields curNewId =
                    MediaSessionArtworkHelper.extractMetadataFields(meta("new", "T", "A", "LP", 120000));
            boolean idConflict = MediaSessionArtworkHelper.matchesExpectedTrack(
                    curNewId, "old", "T", "A", "LP");

            boolean bareTitleOnly = MediaSessionArtworkHelper.matchesExpectedTrack(
                    curMissingAll, "", "T", "", "");

            String p512 = "x".repeat(512);
            MediaSessionArtworkHelper.MetadataFields curTruncId =
                    MediaSessionArtworkHelper.extractMetadataFields(meta(p512 + "-B", "T", "A", "LP", 120000));
            boolean truncatedIdFlag = curTruncId.mediaIdTruncated;
            boolean truncatedIdEmpty = curTruncId.mediaId.isEmpty();
            boolean truncatedIdMatchedPrefix = MediaSessionArtworkHelper.matchesExpectedTrack(
                    curTruncId, p512, "T", "A", "LP");

            String t512 = "t".repeat(512);
            MediaSessionArtworkHelper.MetadataFields curLongTitle =
                    MediaSessionArtworkHelper.extractMetadataFields(meta("id1", t512 + "XYZ", "A", "LP", 120000));
            boolean truncatedTitleMatchedPrefix = MediaSessionArtworkHelper.matchesExpectedTrack(
                    curLongTitle, "id1", t512, "A", "LP");

            MediaSessionArtworkHelper.MetadataFields curExact =
                    MediaSessionArtworkHelper.extractMetadataFields(meta("id1", "T", "A", "LP", 120000));
            boolean validExact = MediaSessionArtworkHelper.matchesExpectedTrack(
                    curExact, "id1", "T", "A", "LP");
            boolean validUnstableIdFallback = MediaSessionArtworkHelper.matchesExpectedTrack(
                    curExact, "", "T", "A", "LP");

            MediaSessionArtworkHelper.MetadataFields curIdPlusTitleOnly =
                    MediaSessionArtworkHelper.extractMetadataFields(meta("id1", "T", "", "", 120000));
            boolean validIdPlusTitle = MediaSessionArtworkHelper.matchesExpectedTrack(
                    curIdPlusTitleOnly, "id1", "T", "", "");

            System.out.println("{"
                    + "\"sameIdConflictingMeta\":" + sameIdConflictingMeta + ","
                    + "\"sameIdArtistConflict\":" + sameIdArtistConflict + ","
                    + "\"sameIdAlbumConflict\":" + sameIdAlbumConflict + ","
                    + "\"vanishedIdAndFields\":" + vanishedIdAndFields + ","
                    + "\"vanishedIdOnly\":" + vanishedIdOnly + ","
                    + "\"idConflict\":" + idConflict + ","
                    + "\"bareTitleOnly\":" + bareTitleOnly + ","
                    + "\"truncatedIdFlag\":" + truncatedIdFlag + ","
                    + "\"truncatedIdEmpty\":" + truncatedIdEmpty + ","
                    + "\"truncatedIdMatchedPrefix\":" + truncatedIdMatchedPrefix + ","
                    + "\"truncatedTitleMatchedPrefix\":" + truncatedTitleMatchedPrefix + ","
                    + "\"validExact\":" + validExact + ","
                    + "\"validUnstableIdFallback\":" + validUnstableIdFallback + ","
                    + "\"validIdPlusTitle\":" + validIdPlusTitle
                    + "}");
            return;
        }

        if ("test_01_seek_order".equals(cmd)) {
            FakeController ctrlOk = new FakeController(
                    "com.apple.android.music",
                    "A B",
                    new PlaybackState(PlaybackState.ACTION_SEEK_TO),
                    meta("id1", "Song", "Artist", "Album", 200000));
            MediaSessionArtworkHelper.Request reqOk = new MediaSessionArtworkHelper.Request(
                    "seek", "A B", 55000L, "id1", "Song", "Artist", "Album");
            String respOk = MediaSessionArtworkHelper.executeSeekOnController(ctrlOk, reqOk).trim();

            FakeController ctrlStale = new FakeController(
                    "com.apple.android.music",
                    "A B",
                    new PlaybackState(PlaybackState.ACTION_SEEK_TO),
                    meta("0", "New", "Y", "ZZ", 200000));
            MediaSessionArtworkHelper.Request reqStale = new MediaSessionArtworkHelper.Request(
                    "seek", "A B", 55000L, "0", "Old", "X", "XX");
            String respStale = MediaSessionArtworkHelper.executeSeekOnController(ctrlStale, reqStale).trim();

            FakeController ctrlNoSeek = new FakeController(
                    "com.apple.android.music",
                    "A B",
                    new PlaybackState(0L),
                    meta("id1", "Song", "Artist", "Album", 200000));
            String respNoSeek = MediaSessionArtworkHelper.executeSeekOnController(ctrlNoSeek, reqOk).trim();

            System.out.println("OK_CALLS=" + String.join(",", ctrlOk.calls));
            System.out.println("OK_RESP=" + respOk);
            System.out.println("STALE_CALLS=" + String.join(",", ctrlStale.calls));
            System.out.println("STALE_RESP=" + respStale);
            System.out.println("NOSEEK_CALLS=" + String.join(",", ctrlNoSeek.calls));
            System.out.println("NOSEEK_RESP=" + respNoSeek);
            return;
        }

        if ("test_11_select_controller".equals(cmd)) {
            FakeController c1 = new FakeController("com.apple.android.music", "A B", null, null);
            FakeController c2 = new FakeController("com.apple.android.music", "A B", null, null);
            FakeController cOther = new FakeController("com.example.other", "A B", null, null);

            MediaSessionArtworkHelper.SelectionResult emptyTag =
                    MediaSessionArtworkHelper.selectControllerFromList(Collections.<Object>singletonList(c1), "");
            MediaSessionArtworkHelper.SelectionResult wrongTag =
                    MediaSessionArtworkHelper.selectControllerFromList(Collections.<Object>singletonList(c1), "A");
            MediaSessionArtworkHelper.SelectionResult exactTag =
                    MediaSessionArtworkHelper.selectControllerFromList(Arrays.<Object>asList(cOther, c1), "A B");
            MediaSessionArtworkHelper.SelectionResult duplicateTag =
                    MediaSessionArtworkHelper.selectControllerFromList(Arrays.<Object>asList(c1, c2), "A B");

            System.out.println("EMPTY=" + emptyTag.errorStatus);
            System.out.println("WRONG=" + wrongTag.errorStatus);
            System.out.println("EXACT=" + (exactTag.controller == c1 ? "ok" : exactTag.errorStatus));
            System.out.println("DUP=" + duplicateTag.errorStatus);
            return;
        }

        if ("test_20_stdin_roundtrip".equals(cmd)) {
            MediaSessionArtworkHelper.ParseResult parsed =
                    MediaSessionArtworkHelper.parseStdinRequest(System.in);
            if (parsed.request == null) {
                System.out.println("{\"status\":\"error\",\"error\":\"" + parsed.errorStatus + "\"}");
                return;
            }
            MediaSessionArtworkHelper.Request r = parsed.request;
            MediaMetadata curMeta = meta(r.expectedMediaId, "T", "A, B", "LP", 240000);
            boolean matched = MediaSessionArtworkHelper.matchesExpectedTrack(
                    MediaSessionArtworkHelper.extractMetadataFields(curMeta),
                    r.expectedMediaId, r.expectedTitle, r.expectedArtist, r.expectedAlbum);
            System.out.println("{\"status\":\"ok\","
                    + "\"mode\":\"" + r.mode + "\","
                    + "\"tag\":\"" + r.expectedTag + "\","
                    + "\"pos\":" + r.posMs + ","
                    + "\"media_id\":\"" + r.expectedMediaId + "\","
                    + "\"title\":\"" + r.expectedTitle + "\","
                    + "\"artist\":\"" + r.expectedArtist + "\","
                    + "\"album\":\"" + r.expectedAlbum + "\","
                    + "\"matched\":" + matched
                    + "}");
            return;
        }

        if ("test_20_stdin_validation".equals(cmd)) {
            String tooLong = "v=1 mode=meta pkg=com.apple.android.music tag=" + "a".repeat(9000) + "\n";
            String noNewline = "v=1 mode=meta pkg=com.apple.android.music tag=QQ";
            String dupKey = "v=1 v=1 mode=meta pkg=com.apple.android.music tag=QQ\n";
            String unknownKey = "v=1 mode=meta pkg=com.apple.android.music tag=QQ extra=1\n";
            String overlongId = "v=1 mode=seek pkg=com.apple.android.music tag=QQ pos=1 title=VA media_id="
                    + java.util.Base64.getUrlEncoder().encodeToString("z".repeat(513).getBytes(StandardCharsets.UTF_8))
                    + "\n";

            System.out.println("TOO_LONG=" + MediaSessionArtworkHelper.parseStdinRequest(
                    new ByteArrayInputStream(tooLong.getBytes(StandardCharsets.US_ASCII))).errorStatus);
            System.out.println("NO_NL=" + MediaSessionArtworkHelper.parseStdinRequest(
                    new ByteArrayInputStream(noNewline.getBytes(StandardCharsets.US_ASCII))).errorStatus);
            System.out.println("DUP=" + MediaSessionArtworkHelper.parseStdinRequest(
                    new ByteArrayInputStream(dupKey.getBytes(StandardCharsets.US_ASCII))).errorStatus);
            System.out.println("UNKNOWN=" + MediaSessionArtworkHelper.parseStdinRequest(
                    new ByteArrayInputStream(unknownKey.getBytes(StandardCharsets.US_ASCII))).errorStatus);
            System.out.println("OVERLONG_ID=" + MediaSessionArtworkHelper.parseStdinRequest(
                    new ByteArrayInputStream(overlongId.getBytes(StandardCharsets.US_ASCII))).errorStatus);
            return;
        }
    }
}
"""


class _CompiledJavaHelper:
    """Compile MediaSessionArtworkHelper.java once per test class."""

    _tmp_dir = None
    _cls_dir = None

    @classmethod
    def ensure_compiled(cls):
        if cls._cls_dir is not None:
            return cls._cls_dir
        tmp = tempfile.TemporaryDirectory()
        cls._tmp_dir = tmp
        atexit.register(tmp.cleanup)
        tmp_path = Path(tmp.name)
        src_dir = tmp_path / "src"
        cls_dir = tmp_path / "cls"
        cls_dir.mkdir()
        sources = []
        for rel, content in ANDROID_TEST_STUBS.items():
            path = src_dir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            sources.append(str(path))
        driver_path = src_dir / "HelperTestDriver.java"
        driver_path.write_text(JAVA_DRIVER, encoding="utf-8")
        sources.append(str(driver_path))
        sources.append(str(JAVA_HELPER_SRC))
        subprocess.run(
            ["javac", "-encoding", "UTF-8", "-d", str(cls_dir), *sources],
            check=True,
            capture_output=True,
            text=True,
        )
        cls._cls_dir = cls_dir
        return cls_dir

    @classmethod
    def run_driver(cls, *args, stdin_bytes=None):
        cls_dir = cls.ensure_compiled()
        return subprocess.run(
            ["java", "-cp", str(cls_dir), "HelperTestDriver", *args],
            input=stdin_bytes,
            capture_output=True,
            check=True,
            timeout=10,
        )

    @classmethod
    def run_helper_main(cls, *args, stdin_bytes=None):
        cls_dir = cls.ensure_compiled()
        return subprocess.run(
            ["java", "-cp", str(cls_dir), "MediaSessionArtworkHelper", *args],
            input=stdin_bytes,
            capture_output=True,
            check=True,
            timeout=10,
        )


class MprisReviewFixesTests(unittest.TestCase):
    # ------------------------------------------------------------------
    # #01: Track identity, MEDIA_ID conflicts, truncation, Binder order
    # ------------------------------------------------------------------
    @unittest.skipUnless(HAS_JAVA_TOOLCHAIN, "javac/java required for real Java helper tests")
    def test_01_java_media_id_does_not_skip_metadata_check_or_accept_truncation(self):
        res = _CompiledJavaHelper.run_driver("test_01_matching")
        data = json.loads(res.stdout.decode("utf-8").strip())
        self.assertFalse(data["sameIdConflictingMeta"])
        self.assertFalse(data["sameIdArtistConflict"])
        self.assertFalse(data["sameIdAlbumConflict"])
        self.assertFalse(data["vanishedIdAndFields"])
        self.assertFalse(data["vanishedIdOnly"])
        self.assertFalse(data["idConflict"])
        self.assertFalse(data["bareTitleOnly"])
        self.assertTrue(data["truncatedIdFlag"])
        self.assertTrue(data["truncatedIdEmpty"])
        self.assertFalse(data["truncatedIdMatchedPrefix"])
        self.assertFalse(data["truncatedTitleMatchedPrefix"])
        self.assertTrue(data["validExact"])
        self.assertTrue(data["validUnstableIdFallback"])
        self.assertTrue(data["validIdPlusTitle"])

    @unittest.skipUnless(HAS_JAVA_TOOLCHAIN, "javac/java required for real Java helper tests")
    def test_01_java_seek_checks_playback_state_before_metadata_and_minimizes_window(self):
        res = _CompiledJavaHelper.run_driver("test_01_seek_order")
        lines = dict(
            line.split("=", 1)
            for line in res.stdout.decode("utf-8").strip().splitlines()
        )
        # getPlaybackState MUST occur before getMetadata, with seekTo immediately after getMetadata
        self.assertEqual(lines["OK_CALLS"], "getPlaybackState,getMetadata,seekTo:55000")
        self.assertEqual(json.loads(lines["OK_RESP"])["status"], "dispatched")

        # Conflicting metadata with equal MEDIA_ID="0" returns stale_track and NEVER calls seekTo
        self.assertEqual(lines["STALE_CALLS"], "getPlaybackState,getMetadata")
        stale_json = json.loads(lines["STALE_RESP"])
        self.assertEqual(stale_json["status"], "stale_track")
        self.assertEqual(stale_json["title"], "New")

        # Missing ACTION_SEEK_TO rejects before reading metadata or calling seekTo
        self.assertEqual(lines["NOSEEK_CALLS"], "getPlaybackState")
        self.assertEqual(json.loads(lines["NOSEEK_RESP"])["status"], "seek_unsupported")

    def test_01_python_rejects_truncated_media_id_insufficient_identity_and_refreshes_on_stale_track(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)

        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)):
            # 1. Truncated media_id is never trusted or cached
            bridge._apply_state(make_state(title="Runaway", artist="Kanye West", album="MBDTF"))
            key = bridge._artwork_key("Runaway", "Kanye West", "MBDTF")
            bridge._record_helper_metadata(
                bridge.serial,
                key,
                {
                    "title": "Runaway",
                    "artist": "Kanye West",
                    "album": "MBDTF",
                    "media_id": "x" * 512,
                    "media_id_truncated": True,
                    "duration_ms": 300_000,
                },
            )
            self.assertEqual(bridge.track_media_id, "")
            self.assertEqual(bridge.media_id_cache, {})

            # 2. Insufficient identity (bare title only, no media_id/artist/album) is safely rejected
            bridge._apply_state(make_state(title="BareTitleOnly", artist="", album=""))
            bare_key = bridge._artwork_key("BareTitleOnly", "", "")
            bridge._record_helper_metadata(
                bridge.serial,
                bare_key,
                {"title": "BareTitleOnly", "artist": "", "album": "", "media_id": "", "duration_ms": 180_000},
            )
            with mock.patch.object(bridge, "_start_seek_request") as start_seek:
                bridge.SetPosition(bridge._track_id(), 30_000_000)
                start_seek.assert_not_called()

            # 3. stale_track invalidates cached media_id/duration and triggers fresh metadata refresh
            bridge._apply_state(make_state(title="Runaway", artist="Kanye West", album="MBDTF"))
            old_tid = bridge._track_id()
            bridge._record_helper_metadata(
                bridge.serial,
                key,
                {"title": "Runaway", "artist": "Kanye West", "album": "MBDTF", "media_id": "id-old", "duration_ms": 300_000},
            )
            with mock.patch.object(bridge, "_start_seek_request", return_value=True):
                bridge.SetPosition(old_tid, 60_000_000)
                req = bridge.active_seek
            bridge._maybe_schedule_meta.reset_mock()
            bridge._finish_seek_dispatch(
                req,
                "stale_track",
                {"status": "stale_track", "title": "Runaway", "artist": "Kanye West", "album": "MBDTF", "media_id": "id-new"},
            )
            self.assertEqual(bridge.track_media_id, "")
            self.assertEqual(bridge.duration_us, 0)
            self.assertIsNone(bridge.verified_helper_meta)
            self.assertNotEqual(bridge._track_id(), old_tid)
            self.assertFalse(bridge._can_seek())
            bridge._maybe_schedule_meta.assert_called_once()

    # ------------------------------------------------------------------
    # #02: Serial pinning per poll, discovered vs published device split
    # ------------------------------------------------------------------
    def test_02_device_switch_before_apply_state_blocks_seek_and_aborts_inflight_worker(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        seed_source_duration(bridge, serial="192.168.240.112:5555", duration_us=300_000_000)

        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)):
            bridge._apply_state(make_state(serial="192.168.240.112:5555", raw_position_ms=60_000))
            self.assertEqual(bridge.published_serial, "192.168.240.112:5555")
            self.assertTrue(bridge._can_seek())
            tid = bridge._track_id()

            # Background discovery switches connected device to .113 BEFORE _apply_state runs
            bridge._waydroid_ip = mock.Mock(return_value="192.168.240.113")
            bridge._run = mock.Mock(return_value=mock.Mock(stdout="device\n"))
            with mock.patch.object(MODULE.os.path, "isfile", return_value=True):
                self.assertTrue(bridge._ensure_connection())

            self.assertEqual(bridge.serial, "192.168.240.113:5555")
            self.assertEqual(bridge.published_serial, "192.168.240.112:5555")
            # Divergence immediately disables seek and prevents command dispatch to .113
            self.assertFalse(bridge._can_seek())
            with mock.patch.object(bridge, "_start_seek_request") as start_seek:
                bridge.SetPosition(tid, 120_000_000)
                start_seek.assert_not_called()

            # Even if a worker was already in flight for .112, switching serial to .113 aborts it before helper IPC
            bridge.serial = "192.168.240.112:5555"
            dex_entered = threading.Event()
            dex_release = threading.Event()
            helper_calls = []

            def blocking_dex(serial, dex_path, sha, deadline=None, cancel_check=None):
                dex_entered.set()
                dex_release.wait(timeout=5.0)
                return "stale" if (cancel_check and not cancel_check()) else "ok"

            bridge._ensure_remote_dex = blocking_dex
            bridge._run_seek_helper = lambda r: (helper_calls.append(r), ("dispatched", {"requested_ms": 120000}))[1]
            callbacks = []
            with mock.patch.object(MODULE.GLib, "idle_add", side_effect=lambda cb, *a: callbacks.append((cb, a))):
                bridge.SetPosition(tid, 120_000_000)
                self.assertTrue(dex_entered.wait(timeout=2.0))
                # Background discovery switches device while worker is blocked in DEX sync
                with bridge.local_artwork_lock:
                    bridge.serial = "192.168.240.113:5555"
                dex_release.set()
                deadline = time.monotonic() + 2.0
                while not callbacks and time.monotonic() < deadline:
                    time.sleep(0.01)
            self.assertEqual(helper_calls, [])
            self.assertEqual(len(callbacks), 1)
            self.assertEqual(callbacks[0][1][1], "stale")

    def test_02_poll_pins_serial_across_media_session_and_notification_and_emits_can_seek_on_disconnect(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        ips = iter(["192.168.240.112", "192.168.240.113"])
        bridge._waydroid_ip = mock.Mock(side_effect=lambda: next(ips))
        adb_calls = []

        media_dump = (
            "Sessions Stack - have 1 sessions:\n"
            "  A B com.apple.android.music/A B (userId=0)\n"
            "    ownerPid=203, ownerUid=10149, userId=0\n"
            "    package=com.apple.android.music\n"
            "    active=true\n"
            "    state=PlaybackState {state=2, position=60000, speed=0.0, updated=100000, actions=7340027}\n"
            "    metadata: size=3, description=Song, Artist, Album\n"
        )
        notif_dump = (
            "NotificationRecord(pkg=com.apple.android.music category=transport)\n"
            "  android.title=String (Song)\n"
            "  android.text=String (Artist)\n"
        )

        def fake_run(args, timeout=5):
            adb_calls.append(args)
            if args[-1] == "get-state":
                return mock.Mock(stdout="device\n")
            if args[-2:] == ["dumpsys", "media_session"]:
                # Even if discovery would now yield .113, notification MUST still target .112!
                return mock.Mock(stdout=media_dump)
            if args[-3:] == ["dumpsys", "notification", "--noredact"]:
                return mock.Mock(stdout=notif_dump)
            return mock.Mock(stdout="")

        bridge._run = fake_run
        with mock.patch.object(MODULE.os.path, "isfile", return_value=True), \
             mock.patch.object(MODULE, "NOTIFICATION_FALLBACK", True), \
             mock.patch.object(MODULE, "LOCAL_ARTWORK", False), \
             mock.patch.object(MODULE, "CATALOG_ARTWORK", False):
            state = bridge._read_state()

        self.assertEqual(state["serial"], "192.168.240.112:5555")
        shell_serials = [c[2] for c in adb_calls if len(c) > 3 and c[3] == "shell"]
        self.assertEqual(shell_serials, ["192.168.240.112:5555", "192.168.240.112:5555"])
        # _waydroid_ip was called ONLY ONCE for the entire poll
        self.assertEqual(bridge._waydroid_ip.call_count, 1)

        # Verify CanSeek=False is emitted in PropertiesChanged even if serial became None before _apply_state
        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)):
            seed_source_duration(
                bridge,
                title="Song",
                artist="Artist",
                album="Album",
                serial="192.168.240.112:5555",
                session_tag="A B",
                duration_us=300_000_000,
            )
            bridge._apply_state(state)
            self.assertTrue(bridge._can_seek())
            bridge.PropertiesChanged.reset_mock()
            # Simulate disconnect clearing self.serial before _apply_state(_empty_state())
            bridge.serial = None
            bridge._apply_state(bridge._empty_state())
            changed = bridge.PropertiesChanged.call_args.args[1]
            self.assertIn("CanSeek", changed)
            self.assertFalse(bool(changed["CanSeek"]))

    def test_02_dispatch_next_pins_serial_and_aborts_if_device_changes_mid_check(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        seed_source_duration(bridge, serial="192.168.240.112:5555", duration_us=300_000_000)

        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)):
            bridge._apply_state(make_state(serial="192.168.240.112:5555", raw_position_ms=60_000))
            dispatched_cmds = []

            def fake_run(args, timeout=5):
                if "dumpsys" in args:
                    # Switch discovered serial right between dumpsys check and dispatch!
                    with bridge.local_artwork_lock:
                        bridge.serial = "192.168.240.113:5555"
                    return mock.Mock(
                        stdout=(
                            "Media button session is com.apple.android.music/tag (userId=0)\n"
                            "Sessions Stack - have 1 sessions:\n"
                            "  tag com.apple.android.music/tag (userId=0)\n"
                            "    ownerPid=1, userId=0\n"
                            "    package=com.apple.android.music\n"
                            "    active=true\n"
                        )
                    )
                dispatched_cmds.append(args)
                return mock.Mock(stdout="")

            bridge._run = fake_run
            with mock.patch.object(MODULE.os.path, "isfile", return_value=True):
                ok = bridge._dispatch_sync(
                    "next",
                    expected_serial="192.168.240.112:5555",
                    expected_generation=bridge.local_artwork_generation,
                )
            self.assertFalse(ok)
            self.assertEqual(dispatched_cmds, [])

    # ------------------------------------------------------------------
    # #03: Seq, generation, serial, liveness & monotonic deadline budget
    # ------------------------------------------------------------------
    def test_03_expired_seek_blocked_in_dex_is_never_dispatched_after_deadline(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        seed_source_duration(bridge, duration_us=300_000_000)

        now = [1000.0]
        dex_entered = threading.Event()
        dex_release = threading.Event()
        dispatched_targets = []
        callbacks = []

        def fake_dex(serial, dex_path, sha, deadline=None, cancel_check=None):
            dex_entered.set()
            dex_release.wait(timeout=5.0)
            return "ok"

        def fake_helper(req):
            dispatched_targets.append(req["target_us"])
            return "dispatched", {"requested_ms": req["target_us"] // 1000}

        bridge._ensure_remote_dex = fake_dex
        bridge._run_seek_helper = fake_helper

        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)), \
             mock.patch.object(MODULE.time, "monotonic", side_effect=lambda: now[0]), \
             mock.patch.object(MODULE.GLib, "idle_add", side_effect=lambda cb, *a: callbacks.append((cb, a))):
            bridge._apply_state(
                make_state(
                    status="Paused",
                    state_code=MODULE.PLAYBACK_STATE_PAUSED,
                    raw_position_ms=60_000,
                    speed=0.0,
                    poll_mono=1000.0,
                )
            )
            bridge.SetPosition(bridge._track_id(), 100_000_000)
            self.assertTrue(dex_entered.wait(timeout=2.0))

            # Deadline (1005.5) passes; poll expires active_seek and rolls back to 60s
            now[0] = 1006.0
            bridge._apply_state(
                make_state(
                    status="Paused",
                    state_code=MODULE.PLAYBACK_STATE_PAUSED,
                    raw_position_ms=60_000,
                    speed=0.0,
                    poll_mono=1006.0,
                )
            )
            self.assertIsNone(bridge.active_seek)
            self.assertEqual(int(bridge._position()), 60_000_000)

            # Unblock worker: MUST NOT dispatch expired 100s seek!
            dex_release.set()
            deadline = time.monotonic() + 2.0
            while not callbacks and time.monotonic() < deadline:
                time.sleep(0.01)

        self.assertEqual(dispatched_targets, [])
        self.assertEqual(len(callbacks), 1)
        self.assertIn(callbacks[0][1][1], ("stale", "timeout"))

    def test_03_superseded_seek_waiting_on_dex_lock_is_cancelled_and_only_latest_dispatches(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        seed_source_duration(bridge, duration_us=300_000_000)

        dispatched_targets = []
        callbacks = []
        worker_done = threading.Event()

        def fake_helper(req):
            dispatched_targets.append(req["target_us"])
            return "dispatched", {"requested_ms": req["target_us"] // 1000}

        bridge._run_seek_helper = fake_helper
        bridge._run_serial_adb = mock.Mock(return_value=mock.Mock(stdout="a" * 64 + "\n"))

        def record_cb(cb, *args):
            callbacks.append((cb, args))
            worker_done.set()

        # Hold dex_sync_lock BEFORE seq=1 starts so seq=1 waits on the lock
        bridge.dex_sync_lock.acquire()
        try:
            with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)), \
                 mock.patch.object(MODULE.GLib, "idle_add", side_effect=record_cb):
                bridge._apply_state(make_state(raw_position_ms=60_000, poll_mono=time.monotonic()))
                tid = bridge._track_id()
                # Seq 1 (100s) starts worker, blocks trying to acquire dex_sync_lock
                bridge.SetPosition(tid, 100_000_000)
                time.sleep(0.05)
                # Seq 2 (200s) supersedes seq 1 BEFORE seq 1 enters DEX or helper!
                bridge.SetPosition(tid, 200_000_000)
                # Seq 1 notices cancellation within <=50ms lock slice even while lock is STILL held!
                self.assertTrue(worker_done.wait(timeout=1.0))
        finally:
            bridge.dex_sync_lock.release()

        # Seq 1 MUST NOT have dispatched 100s!
        self.assertEqual(dispatched_targets, [])
        self.assertEqual(callbacks[0][1][1], "stale")

        # Now process GLib completion of seq 1 -> launches ONLY seq 2 (200s)!
        worker_done.clear()
        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)), \
             mock.patch.object(MODULE.GLib, "idle_add", side_effect=record_cb):
            cb, cb_args = callbacks.pop(0)
            cb(*cb_args)
            self.assertTrue(worker_done.wait(timeout=2.0))
        self.assertEqual(dispatched_targets, [200_000_000])

    def test_03_dex_lock_wait_is_bounded_by_operation_deadline(self):
        bridge = make_bridge()
        bridge._run_serial_adb = mock.Mock(side_effect=AssertionError("ADB must not run after deadline"))
        bridge.dex_sync_lock.acquire()
        try:
            t0 = time.monotonic()
            status = bridge._ensure_remote_dex(
                bridge.serial,
                Path("/tmp/d.dex"),
                "a" * 64,
                deadline=t0 + 0.12,
            )
            elapsed = time.monotonic() - t0
        finally:
            bridge.dex_sync_lock.release()
        self.assertEqual(status, "timeout")
        self.assertLess(elapsed, 0.5)

    def test_02_ensure_connection_does_not_mutate_serial_before_get_state_succeeds(self):
        bridge = make_bridge()
        bridge.serial = "192.168.240.112:5555"
        bridge._waydroid_ip = mock.Mock(return_value="192.168.240.113")
        observed_during_get_state = []

        def fake_run(args, timeout=5):
            if args[-1] == "get-state":
                observed_during_get_state.append(bridge.serial)
                return None  # simulate offline/unconnected device
            return None

        bridge._run = fake_run
        with mock.patch.object(MODULE.os.path, "isfile", return_value=True):
            self.assertFalse(bridge._ensure_connection())
        # During get-state probes for .113, bridge.serial MUST NOT have prematurely switched to .113
        self.assertNotIn("192.168.240.113:5555", observed_during_get_state)
        self.assertIsNone(bridge.serial)

    def test_03_expired_pending_seek_is_discarded_and_dex_steps_clamp_timeout_to_budget(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        seed_source_duration(bridge, duration_us=300_000_000)

        now = [500.0]
        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)), \
             mock.patch.object(MODULE.time, "monotonic", side_effect=lambda: now[0]), \
             mock.patch.object(MODULE.threading, "Thread", return_value=mock.Mock()):
            bridge._apply_state(make_state(status="Paused", state_code=MODULE.PLAYBACK_STATE_PAUSED, raw_position_ms=30_000, speed=0.0, poll_mono=500.0))
            tid = bridge._track_id()
            bridge.SetPosition(tid, 80_000_000)
            req1 = bridge.seek_running_request
            bridge.SetPosition(tid, 160_000_000)
            self.assertIsNotNone(bridge.seek_pending)

            # Advance past pending's dispatch_deadline (503.0) before req1 finishes
            now[0] = 504.0
            with mock.patch.object(bridge, "_start_seek_request") as start_next:
                bridge._finish_seek_dispatch(req1, "timeout", None)
                start_next.assert_not_called()
            self.assertIsNone(bridge.active_seek)
            self.assertEqual(int(bridge._position()), 30_000_000)

        # Verify _ensure_remote_dex clamps per-step ADB timeout to remaining deadline budget
        recorded_timeouts = []
        clock = [100.0]

        def fake_serial_adb(serial, *args, timeout=5):
            recorded_timeouts.append(timeout)
            clock[0] += 0.4
            return mock.Mock(stdout="mismatch\n")

        bridge._run_serial_adb = fake_serial_adb
        with mock.patch.object(MODULE.time, "monotonic", side_effect=lambda: clock[0]):
            status = bridge._ensure_remote_dex(bridge.serial, Path("/tmp/d.dex"), "a" * 64, deadline=100.7)
        self.assertEqual(status, "timeout")
        self.assertTrue(recorded_timeouts)
        self.assertTrue(all(t <= 0.71 for t in recorded_timeouts))

    # ------------------------------------------------------------------
    # #08: Decoupled track ID, cross-source isolation, enrichment stability
    # ------------------------------------------------------------------
    def test_08_source_change_mints_new_track_id_isolates_caches_and_artwork(self):
        bridge = make_bridge()
        bridge._start_meta_request = mock.Mock(return_value=True)
        bridge._start_local_artwork_request = mock.Mock(return_value=True)

        with tempfile.TemporaryDirectory() as tmp_dir, \
             mock.patch.object(MODULE, "LOCAL_ARTWORK_DIR", Path(tmp_dir)), \
             mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)):
            # Source A: serial .112, tagA
            st_a = make_state(
                serial="192.168.240.112:5555",
                session_tag="tagA",
                title="Same Title",
                artist="Same Artist",
                album="Same Album",
            )
            bridge._apply_state(st_a)
            tid_a = bridge._track_id()
            self.assertTrue(tid_a.startswith(MODULE.TRACK_ID_PREFIX))
            self.assertFalse(tid_a.startswith("/org/mpris/MediaPlayer2/Track/"))

            # Store local artwork scoped to Source A and record helper metadata for Source A
            art_key_a = bridge._local_artwork_key("192.168.240.112:5555", "tagA", "Same Title", "Same Artist", "Same Album")
            uri_a = bridge._store_local_artwork(art_key_a, VALID_JPEG, ".jpg", Path(tmp_dir))
            self.assertTrue(uri_a)
            req_art = bridge._start_local_artwork_request.call_args.args[0]
            bridge._finish_local_artwork(
                req_art,
                "ok",
                uri_a,
                meta={
                    "title": "Same Title",
                    "artist": "Same Artist",
                    "album": "Same Album",
                    "media_id": "id-A",
                    "duration_ms": 300_000,
                },
            )
            # Normal metadata enrichment (artwork + duration + media_id) MUST keep track ID stable!
            self.assertEqual(bridge._track_id(), tid_a)
            self.assertEqual(bridge.duration_us, 300_000_000)
            self.assertEqual(bridge.track_media_id, "id-A")

            # Source B: same text, DIFFERENT session_tag (same serial) -> MUST NOT inherit trust!
            bridge._start_meta_request.reset_mock()
            bridge._start_local_artwork_request.reset_mock()
            self.assertEqual(
                bridge._cached_local_artwork("Same Title", "Same Artist", "Same Album", serial="192.168.240.112:5555", session_tag="tagB"),
                "",
            )
            st_b = make_state(
                serial="192.168.240.112:5555",
                session_tag="tagB",
                title="Same Title",
                artist="Same Artist",
                album="Same Album",
                art_url="",
            )
            bridge._apply_state(st_b)
            tid_b = bridge._track_id()
            self.assertNotEqual(tid_b, tid_a)
            self.assertEqual(bridge.duration_us, 0)
            self.assertEqual(bridge.track_media_id, "")
            self.assertIsNone(bridge.verified_helper_meta)
            self.assertEqual(bridge.art_url, "")
            # Old track ID from Source A is rejected on Source B
            with mock.patch.object(bridge, "_start_seek_request") as start_seek:
                bridge.SetPosition(tid_a, 30_000_000)
                start_seek.assert_not_called()

            # Source C: same text, DIFFERENT serial -> also isolated and mints new track ID!
            bridge.serial = "192.168.240.113:5555"
            st_c = make_state(
                serial="192.168.240.113:5555",
                session_tag="tagA",
                title="Same Title",
                artist="Same Artist",
                album="Same Album",
                art_url="file:///already/some.jpg",
            )
            bridge._start_meta_request.reset_mock()
            bridge._apply_state(st_c)
            self.assertNotEqual(bridge._track_id(), tid_a)
            self.assertNotEqual(bridge._track_id(), tid_b)
            self.assertEqual(bridge.duration_us, 0)
            self.assertEqual(bridge.track_media_id, "")
            bridge._start_meta_request.assert_called_once()

    def test_08_queue_item_change_with_same_text_mints_new_track_id_and_revalidates(self):
        bridge = make_bridge()
        bridge._start_meta_request = mock.Mock(return_value=True)
        bridge._start_local_artwork_request = mock.Mock(return_value=True)

        st1 = make_state(art_url="file:///cache/cover.jpg")
        st1["active_item_id"] = 10
        bridge._apply_state(st1)
        tid1 = bridge._track_id()
        key = bridge._artwork_key("Runaway", "Kanye West", "MBDTF")
        bridge._record_helper_metadata(
            bridge.serial,
            key,
            {"title": "Runaway", "artist": "Kanye West", "album": "MBDTF", "media_id": "q10", "duration_ms": 300_000},
        )
        # Same queue item on next poll -> track ID stays stable, no re-verification
        bridge._start_meta_request.reset_mock()
        bridge._apply_state(st1)
        self.assertEqual(bridge._track_id(), tid1)
        self.assertEqual(bridge.duration_us, 300_000_000)
        bridge._start_meta_request.assert_not_called()

        # Credible active_item_id change (10 -> 11) with identical title/artist/album
        st2 = dict(st1, active_item_id=11)
        bridge._apply_state(st2)
        self.assertNotEqual(bridge._track_id(), tid1)
        self.assertEqual(bridge.duration_us, 0)
        self.assertEqual(bridge.track_media_id, "")
        self.assertEqual(bridge.art_url, "")
        self.assertEqual(bridge._start_local_artwork_request.call_count, 1)

    # ------------------------------------------------------------------
    # #11: Strict user-0, exact tag with spaces, separated helper metadata
    # ------------------------------------------------------------------
    @unittest.skipUnless(HAS_JAVA_TOOLCHAIN, "javac/java required for real Java helper tests")
    def test_11_java_select_controller_requires_exact_non_empty_tag(self):
        res = _CompiledJavaHelper.run_driver("test_11_select_controller")
        lines = dict(
            line.split("=", 1)
            for line in res.stdout.decode("utf-8").strip().splitlines()
        )
        self.assertEqual(lines["EMPTY"], "session_mismatch")
        self.assertEqual(lines["WRONG"], "session_mismatch")
        self.assertEqual(lines["EXACT"], "ok")
        self.assertEqual(lines["DUP"], "ambiguous_session")

    def test_11_python_parses_tag_with_spaces_and_rejects_non_user_0(self):
        dump_user0_spaces = (
            "Media button session is com.apple.android.music/A B (userId=0)\n"
            "Sessions Stack - have 1 sessions:\n"
            "  A B com.apple.android.music/A B (userId=0)\n"
            "    ownerPid=203, ownerUid=10149, userId=0\n"
            "    package=com.apple.android.music\n"
            "    active=true\n"
            "    state=PlaybackState {state=2, position=15000, speed=0.0, updated=100000, actions=7340027}\n"
            "    metadata: size=3, description=T, A, B, LP\n"
        )
        block = Bridge._apple_session_block(dump_user0_spaces)
        self.assertTrue(block)
        self.assertEqual(Bridge._block_user_id(block), 0)
        self.assertEqual(Bridge._block_session_tag(block), "A B")
        self.assertTrue(Bridge._can_dispatch_to_apple(dump_user0_spaces))

        dump_user10 = (
            "Media button session is com.apple.android.music/WorkTag (userId=10)\n"
            "Sessions Stack - have 1 sessions:\n"
            "  WorkTag com.apple.android.music/WorkTag (userId=10)\n"
            "    ownerPid=500, ownerUid=1010149, userId=10\n"
            "    package=com.apple.android.music\n"
            "    active=true\n"
            "    state=PlaybackState {state=3, position=15000, speed=1.0, updated=100000, actions=7340027}\n"
            "    metadata: size=3, description=Work Song, Artist, Album\n"
        )
        self.assertEqual(Bridge._apple_session_block(dump_user10), "")
        self.assertFalse(Bridge._can_dispatch_to_apple(dump_user10))

        # Unverified user or empty tag disables CanSeek
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)):
            st_no_tag = make_state(session_tag="", session_user_id=0)
            bridge._apply_state(st_no_tag)
            bridge.duration_us = 200_000_000
            self.assertFalse(bridge._can_seek())

            st_u10 = make_state(session_tag="WorkTag", session_user_id=10)
            bridge._apply_state(st_u10)
            bridge.duration_us = 200_000_000
            self.assertFalse(bridge._can_seek())

    @unittest.skipUnless(HAS_JAVA_TOOLCHAIN, "javac/java required for real Java helper tests")
    def test_11_and_20_comma_in_artist_uses_verified_helper_metadata_over_stdin_into_real_java(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)

        # dumpsys splits "T, A, B, LP" ambiguously into ("T, A", "B", "LP")
        d_title, d_artist, d_album = Bridge._metadata_from_description("T, A, B, LP", "", "")
        self.assertEqual((d_title, d_artist, d_album), ("T, A", "B", "LP"))

        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)):
            st = make_state(
                title=d_title,
                artist=d_artist,
                album=d_album,
                session_tag="A B",
                session_user_id=0,
            )
            st["description"] = "T, A, B, LP"
            bridge._apply_state(st)

            # Helper meta returns true MediaMetadata fields: title="T", artist="A, B", album="LP"
            parsed_meta = {
                "title": "T",
                "artist": "A, B",
                "album": "LP",
                "media_id": "",
                "media_id_truncated": False,
                "duration_ms": 240_000,
            }
            self.assertTrue(Bridge._helper_metadata_matches(parsed_meta, st))
            key = bridge._artwork_key(d_title, d_artist, d_album)
            bridge._record_helper_metadata(bridge.serial, key, parsed_meta, session_tag="A B")

            # Schedule seek -> request uses verified helper fields ("T", "A, B", "LP"), NOT dumpsys split!
            with mock.patch.object(bridge, "_start_seek_request", return_value=True) as start_seek:
                bridge.SetPosition(bridge._track_id(), 45_000_000)
                req = start_seek.call_args.args[0]

            self.assertEqual(req["title"], "T")
            self.assertEqual(req["artist"], "A, B")
            self.assertEqual(req["album"], "LP")

            # Build actual stdin payload and feed it into REAL Java helper via _run_bounded_bytes!
            stdin_bytes = Bridge._build_helper_stdin(
                "seek",
                session_tag=req["session_tag"],
                pos_ms=req["target_us"] // 1000,
                media_id=req["media_id"],
                title=req["title"],
                artist=req["artist"],
                album=req["album"],
            )
            self.assertIsNotNone(stdin_bytes)
            cls_dir = _CompiledJavaHelper.ensure_compiled()
            status, raw = Bridge._run_bounded_bytes(
                ["java", "-cp", str(cls_dir), "HelperTestDriver", "test_20_stdin_roundtrip"],
                timeout=5.0,
                max_bytes=8192,
                stdin_bytes=stdin_bytes,
            )
            self.assertEqual(status, "ok")
            result = json.loads(raw.decode("utf-8").strip())
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["tag"], "A B")
            self.assertEqual(result["pos"], 45000)
            self.assertEqual(result["title"], "T")
            self.assertEqual(result["artist"], "A, B")
            self.assertEqual(result["album"], "LP")
            self.assertTrue(result["matched"])

    # ------------------------------------------------------------------
    # #20: No track data in argv, bounded stdin validation, no sensitive logs
    # ------------------------------------------------------------------
    @unittest.skipUnless(HAS_JAVA_TOOLCHAIN, "javac/java required for real Java helper tests")
    def test_20_java_rejects_argv_seek_and_malformed_or_oversized_stdin(self):
        # Legacy argv invocation with sensitive metadata MUST be rejected by real Java main()
        res = _CompiledJavaHelper.run_helper_main(
            "--seek", "com.apple.android.music", "--pos=1000", "--title=U29uZw=="
        )
        self.assertEqual(json.loads(res.stdout.decode("utf-8").strip())["status"], "invalid_args")

        # Oversized / malformed / duplicate / unknown / truncated-id stdin payloads rejected
        val = _CompiledJavaHelper.run_driver("test_20_stdin_validation")
        lines = dict(
            line.split("=", 1)
            for line in val.stdout.decode("utf-8").strip().splitlines()
        )
        for k in ("TOO_LONG", "NO_NL", "DUP", "UNKNOWN", "OVERLONG_ID"):
            self.assertEqual(lines[k], "invalid_args", msg=f"Expected invalid_args for {k}")

    def test_20_no_sensitive_track_fields_in_argv_or_error_logs(self):
        bridge = make_bridge()
        captured_calls = []

        def fake_bounded(cmd, timeout=3.0, max_bytes=8192, stdin_bytes=None):
            captured_calls.append((cmd, stdin_bytes))
            return "ok", b'{"status":"ok","title":"SecretTitle","artist":"SecretArtist","album":"SecretAlbum","media_id":"secret-mid-999","duration_ms":123000}\n'

        with mock.patch.object(MODULE.os.path, "isfile", return_value=True), \
             mock.patch.object(bridge, "_run_bounded_bytes", side_effect=fake_bounded):
            bridge._run_meta_helper(bridge.serial, "Secret Tag")
            bridge._run_local_artwork_helper(bridge.serial, "Secret Tag")
            bridge._run_seek_helper(
                {
                    "serial": bridge.serial,
                    "session_tag": "Secret Tag",
                    "target_us": 42_000_000,
                    "media_id": "secret-mid-999",
                    "title": "SecretTitle",
                    "artist": "SecretArtist",
                    "album": "SecretAlbum",
                }
            )

        sensitive_plain = ("SecretTitle", "SecretArtist", "SecretAlbum", "secret-mid-999", "Secret Tag", "42000")
        sensitive_b64 = tuple(
            base64.urlsafe_b64encode(s.encode("utf-8")).decode("ascii")
            for s in sensitive_plain
        )
        for cmd, stdin_bytes in captured_calls:
            argv_joined = " ".join(cmd)
            self.assertIn("shell -T -e none", argv_joined)
            self.assertIn("--stdin", argv_joined)
            for token in sensitive_plain + sensitive_b64:
                self.assertNotIn(token, argv_joined)
            self.assertIsNotNone(stdin_bytes)
            self.assertLessEqual(len(stdin_bytes), MODULE.HELPER_STDIN_MAX_BYTES)

        # Error logging must not emit track metadata or exception details containing track fields
        buf = io.StringIO()
        bridge._apply_state = mock.Mock(side_effect=RuntimeError("SecretTitle secret-mid-999"))
        with redirect_stdout(buf):
            bridge._apply_state_safely({})
        logged = buf.getvalue()
        self.assertNotIn("SecretTitle", logged)
        self.assertNotIn("secret-mid-999", logged)

    # ------------------------------------------------------------------
    # #04: No false Seeked on updated-only, natural movement, or stale snapshot
    # ------------------------------------------------------------------
    def test_04_paused_small_seek_updated_only_does_not_confirm_real_move_does(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        seed_source_duration(bridge, duration_us=300_000_000)

        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)), \
             mock.patch.object(bridge, "_start_seek_request", return_value=True):
            with mock.patch.object(MODULE.time, "monotonic", return_value=1000.0):
                bridge._apply_state(
                    make_state(
                        status="Paused",
                        state_code=MODULE.PLAYBACK_STATE_PAUSED,
                        raw_position_ms=10_000,
                        speed=0.0,
                        updated_ms=100_000,
                        poll_boot_ms=100_000,
                        poll_mono=1000.0,
                    )
                )
                bridge.Seek(200_000)  # target = 10200 ms
                req = bridge.active_seek
            with mock.patch.object(MODULE.time, "monotonic", return_value=1000.2):
                bridge._finish_seek_dispatch(req, "dispatched", {"requested_ms": 10_200})
            bridge.Seeked.assert_not_called()

            # Exact reproducer #04a: raw unchanged (10000), only updated changed (101000) -> NO Seeked!
            with mock.patch.object(MODULE.time, "monotonic", return_value=1001.0):
                bridge._apply_state(
                    make_state(
                        status="Paused",
                        state_code=MODULE.PLAYBACK_STATE_PAUSED,
                        raw_position_ms=10_000,
                        speed=0.0,
                        updated_ms=101_000,
                        poll_boot_ms=101_000,
                        poll_mono=1001.0,
                    )
                )
            bridge.Seeked.assert_not_called()
            self.assertIsNotNone(bridge.active_seek)

            # Real movement to 10200 ms -> CONFIRMED and Seeked emitted!
            with mock.patch.object(MODULE.time, "monotonic", return_value=1001.5):
                bridge._apply_state(
                    make_state(
                        status="Paused",
                        state_code=MODULE.PLAYBACK_STATE_PAUSED,
                        raw_position_ms=10_200,
                        speed=0.0,
                        updated_ms=101_500,
                        poll_boot_ms=101_500,
                        poll_mono=1001.5,
                    )
                )
            self.assertIsNone(bridge.active_seek)
            bridge.Seeked.assert_called_once_with(dbus.Int64(10_200_000))

    def test_04_playing_before_dispatch_updated_only_pre_command_and_natural_progression_do_not_confirm(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        seed_source_duration(bridge, duration_us=300_000_000)

        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)), \
             mock.patch.object(bridge, "_start_seek_request", return_value=True):
            # Exact reproducer #04b: Playing 1x, raw=10s, updated=100s, boot=110s -> est 20s; target 15s
            with mock.patch.object(MODULE.time, "monotonic", return_value=1000.0):
                bridge._apply_state(
                    make_state(
                        raw_position_ms=10_000,
                        updated_ms=100_000,
                        poll_boot_ms=110_000,
                        poll_mono=1000.0,
                    )
                )
                bridge.SetPosition(bridge._track_id(), 15_000_000)
                req = bridge.active_seek

            # Before dispatch callback: same raw=10000, updated=105000, boot=110000 -> MUST NOT confirm!
            with mock.patch.object(MODULE.time, "monotonic", return_value=1000.1):
                bridge._apply_state(
                    make_state(
                        raw_position_ms=10_000,
                        updated_ms=105_000,
                        poll_boot_ms=110_000,
                        poll_mono=1000.1,
                    )
                )
            bridge.Seeked.assert_not_called()

            # Dispatch completes at t=1000.4 (dispatch started at t=1000.3)
            req["dispatch_started_mono"] = 1000.3
            with mock.patch.object(MODULE.time, "monotonic", return_value=1000.4):
                bridge._finish_seek_dispatch(req, "dispatched", {"requested_ms": 15_000})

            # Snapshot captured BEFORE dispatch (poll_mono=1000.2 < 1000.3) delivered late -> MUST NOT confirm!
            with mock.patch.object(MODULE.time, "monotonic", return_value=1000.5):
                bridge._apply_state(
                    make_state(
                        raw_position_ms=15_000,
                        updated_ms=110_200,
                        poll_boot_ms=110_200,
                        poll_mono=1000.2,
                    )
                )
            bridge.Seeked.assert_not_called()

            # Even after dispatch, updated-only with unchanged raw=10000 -> MUST NOT confirm!
            with mock.patch.object(MODULE.time, "monotonic", return_value=1000.8):
                bridge._apply_state(
                    make_state(
                        raw_position_ms=10_000,
                        updated_ms=105_800,
                        poll_boot_ms=110_800,
                        poll_mono=1000.8,
                    )
                )
            bridge.Seeked.assert_not_called()

        # Natural playback progression around a small playing seek MUST NOT falsely confirm
        bridge2 = make_bridge()
        bridge2._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge2._maybe_schedule_meta = mock.Mock(return_value=False)
        seed_source_duration(bridge2, duration_us=300_000_000)
        with mock.patch.object(bridge2, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)), \
             mock.patch.object(bridge2, "_start_seek_request", return_value=True):
            with mock.patch.object(MODULE.time, "monotonic", return_value=2000.0):
                bridge2._apply_state(
                    make_state(raw_position_ms=10_000, updated_ms=200_000, poll_boot_ms=200_000, poll_mono=2000.0)
                )
                bridge2.Seek(200_000)  # small +200ms while playing 1x
                req2 = bridge2.active_seek
            with mock.patch.object(MODULE.time, "monotonic", return_value=2000.1):
                bridge2._finish_seek_dispatch(req2, "dispatched", {"requested_ms": 10_200})
            # 1s later, player ignored seek and simply progressed naturally to 11000ms
            with mock.patch.object(MODULE.time, "monotonic", return_value=2001.0):
                bridge2._apply_state(
                    make_state(raw_position_ms=11_000, updated_ms=201_000, poll_boot_ms=201_000, poll_mono=2001.0)
                )
            bridge2.Seeked.assert_not_called()

    def test_04_clamped_requested_ms_aligns_optimistic_and_confirmation_target(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        seed_source_duration(bridge, duration_us=300_000_000)

        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)), \
             mock.patch.object(bridge, "_start_seek_request", return_value=True):
            with mock.patch.object(MODULE.time, "monotonic", return_value=100.0):
                bridge._apply_state(
                    make_state(status="Paused", state_code=MODULE.PLAYBACK_STATE_PAUSED, raw_position_ms=10_000, speed=0.0, poll_mono=100.0)
                )
                bridge.SetPosition(bridge._track_id(), 290_000_000)
                req = bridge.active_seek
            # Helper clamped target to 250_000 ms
            with mock.patch.object(MODULE.time, "monotonic", return_value=100.2):
                bridge._finish_seek_dispatch(req, "dispatched", {"requested_ms": 250_000})
                self.assertEqual(int(bridge._position()), 250_000_000)
            with mock.patch.object(MODULE.time, "monotonic", return_value=100.8):
                bridge._apply_state(
                    make_state(status="Paused", state_code=MODULE.PLAYBACK_STATE_PAUSED, raw_position_ms=250_000, speed=0.0, updated_ms=100_800, poll_mono=100.8)
                )
            self.assertIsNone(bridge.active_seek)
            bridge.Seeked.assert_called_once_with(dbus.Int64(250_000_000))

    # ------------------------------------------------------------------
    # #05: Separate real vs optimistic position, time-bounded optimism without poll
    # ------------------------------------------------------------------
    def test_05_position_loss_timer_expiry_without_poll_and_api_incompatible_cancel_pending(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        seed_source_duration(bridge, duration_us=300_000_000)

        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)), \
             mock.patch.object(bridge, "_start_seek_request", return_value=True):
            # 1. Position becomes unknown (-1) while seek is pending -> immediately CanSeek=False, Position=0
            with mock.patch.object(MODULE.time, "monotonic", return_value=1000.0):
                bridge._apply_state(
                    make_state(status="Paused", state_code=MODULE.PLAYBACK_STATE_PAUSED, raw_position_ms=10_000, speed=0.0, poll_mono=1000.0)
                )
                bridge.SetPosition(bridge._track_id(), 100_000_000)
                req = bridge.active_seek
                bridge._finish_seek_dispatch(req, "dispatched", {"requested_ms": 100_000})
                self.assertEqual(int(bridge._position()), 100_000_000)
                bridge.PropertiesChanged.reset_mock()
                bridge._apply_state(
                    make_state(status="Paused", state_code=MODULE.PLAYBACK_STATE_PAUSED, raw_position_ms=-1, position_known=False, speed=0.0, poll_mono=1000.5)
                )
                self.assertFalse(bridge.last_confirmed_position_known)
                self.assertIsNone(bridge.active_seek)
                self.assertEqual(int(bridge._position()), 0)
                self.assertFalse(bridge._can_seek())
                self.assertFalse(bool(bridge.PropertiesChanged.call_args.args[1]["CanSeek"]))

            # 2. Optimism expires on time WITHOUT any new poll (and GLib timer cleans up)
            with mock.patch.object(MODULE.time, "monotonic", return_value=1000.0):
                bridge._apply_state(
                    make_state(status="Paused", state_code=MODULE.PLAYBACK_STATE_PAUSED, raw_position_ms=10_000, speed=0.0, poll_mono=1000.0)
                )
                bridge.SetPosition(bridge._track_id(), 100_000_000)
                req2 = bridge.active_seek
                bridge._finish_seek_dispatch(req2, "dispatched", {"requested_ms": 100_000})
                self.assertEqual(int(bridge._position()), 100_000_000)
            # No poll occurs; clock moves to t=1010 (past confirm_deadline=1002.5)
            with mock.patch.object(MODULE.time, "monotonic", return_value=1010.0):
                self.assertEqual(int(bridge._position()), 10_000_000)
                self.assertIsNone(bridge.active_seek)

            # GLib timer callback directly cancels expired active_seek without polling
            with mock.patch.object(MODULE.time, "monotonic", return_value=2000.0):
                bridge._apply_state(
                    make_state(status="Paused", state_code=MODULE.PLAYBACK_STATE_PAUSED, raw_position_ms=10_000, speed=0.0, poll_mono=2000.0)
                )
                bridge.SetPosition(bridge._track_id(), 120_000_000)
                req_t = bridge.active_seek
                bridge._finish_seek_dispatch(req_t, "dispatched", {"requested_ms": 120_000})
            with mock.patch.object(MODULE.time, "monotonic", return_value=2005.0):
                bridge._on_seek_timeout(req_t["seq"])
                self.assertIsNone(bridge.active_seek)
                self.assertEqual(int(bridge._position()), 10_000_000)

            # 3. api_incompatible for seq=1 cancels BOTH pending seq=2 AND active_seek seq=2
        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)):
            with mock.patch.object(MODULE.time, "monotonic", return_value=3000.0):
                bridge._apply_state(
                    make_state(status="Paused", state_code=MODULE.PLAYBACK_STATE_PAUSED, raw_position_ms=20_000, speed=0.0, poll_mono=3000.0)
                )
                tid = bridge._track_id()
            with mock.patch.object(MODULE.threading, "Thread", return_value=mock.Mock()), \
                 mock.patch.object(MODULE.time, "monotonic", return_value=3000.1):
                bridge.SetPosition(tid, 80_000_000)
                req_s1 = bridge.seek_running_request
                bridge.SetPosition(tid, 160_000_000)
                self.assertIsNotNone(bridge.seek_pending)
                self.assertEqual(bridge.active_seek["seq"], bridge.seek_pending["seq"])
                bridge._finish_seek_dispatch(req_s1, "api_incompatible", None)
                self.assertIsNone(bridge.seek_pending)
                self.assertIsNone(bridge.active_seek)
                self.assertEqual(int(bridge._position()), 20_000_000)
                self.assertFalse(bridge._can_seek())

    # ------------------------------------------------------------------
    # #06: Strict > duration in Seek and bounded single-slot Next queue
    # ------------------------------------------------------------------
    def test_06_strict_duration_gt_and_bounded_seek_next_queue(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        seed_source_duration(bridge, duration_us=300_000_000)

        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)):
            bridge._apply_state(
                make_state(status="Paused", state_code=MODULE.PLAYBACK_STATE_PAUSED, raw_position_ms=10_000, speed=0.0)
            )
            # target == duration (10s + 290s == 300s) -> MUST seek to 300s, NOT call Next!
            with mock.patch.object(bridge, "_schedule_seek", return_value=True) as sched_seek, \
                 mock.patch.object(bridge, "_schedule_seek_next", return_value=True) as sched_next:
                bridge.Seek(290_000_000)
                sched_seek.assert_called_once_with(300_000_000)
                sched_next.assert_not_called()

            # Seek(0) at Position == length (300s) -> MUST NOT call Next!
            bridge._apply_state(
                make_state(status="Paused", state_code=MODULE.PLAYBACK_STATE_PAUSED, raw_position_ms=300_000, speed=0.0)
            )
            with mock.patch.object(bridge, "_schedule_seek", return_value=True) as sched_seek, \
                 mock.patch.object(bridge, "_schedule_seek_next", return_value=True) as sched_next:
                bridge.Seek(0)
                sched_seek.assert_called_once_with(300_000_000)
                sched_next.assert_not_called()

            # 24 rapid Seek(+400s) with _dispatch_sync blocked -> spawns at most 1 thread and coalesces!
            bridge._apply_state(
                make_state(status="Paused", state_code=MODULE.PLAYBACK_STATE_PAUSED, raw_position_ms=10_000, speed=0.0)
            )
            gate = threading.Event()
            entered = threading.Event()
            dispatch_count = [0]
            callbacks = []

            def blocking_dispatch(cmd, expected_serial=None, expected_generation=None):
                dispatch_count[0] += 1
                entered.set()
                gate.wait(timeout=5.0)
                return True

            bridge._dispatch_sync = blocking_dispatch
            with mock.patch.object(MODULE.GLib, "idle_add", side_effect=lambda cb, *a: callbacks.append((cb, a))):
                threads_before = threading.active_count()
                for _ in range(24):
                    bridge.Seek(400_000_000)
                self.assertTrue(entered.wait(timeout=2.0))
                threads_during = threading.active_count()
                self.assertLessEqual(threads_during - threads_before, 1)
                gate.set()
                deadline = time.monotonic() + 2.0
                while not callbacks and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(len(callbacks), 1)
                cb, cb_args = callbacks.pop()
                cb(*cb_args)
            self.assertEqual(dispatch_count[0], 1)
            # Another Seek(+400s) on the same generation after Next already dispatched is coalesced
            bridge.Seek(400_000_000)
            self.assertEqual(dispatch_count[0], 1)

    # ------------------------------------------------------------------
    # #09: Fallback preserves monotonic projection, suspend/resume, re-eval
    # ------------------------------------------------------------------
    def test_09_suspend_resume_no_backward_jump_and_single_old_anchor_not_permanent(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        seed_source_duration(bridge, duration_us=300_000_000)

        # Exact reproducer #09: Playing 1x, raw=10s, updated=100s, boot=160s, mono=1000 -> 70s
        with mock.patch.object(MODULE.time, "monotonic", return_value=1000.0):
            bridge._apply_state(
                make_state(raw_position_ms=10_000, updated_ms=100_000, poll_boot_ms=160_000, poll_mono=1000.0)
            )
            self.assertEqual(int(bridge._position()), 70_000_000)

        # Host sleeps 360s: boot advances +361s while mono advances +1s, same raw anchor
        with mock.patch.object(MODULE.time, "monotonic", return_value=1001.0):
            bridge._apply_state(
                make_state(raw_position_ms=10_000, updated_ms=100_000, poll_boot_ms=521_000, poll_mono=1001.0)
            )
            # Must NOT jump backward to 10s, must NOT add 360s sleep, must NOT permanently ban serial clocks!
            self.assertEqual(int(bridge._position()), 71_000_000)
            self.assertIsNone(bridge.clock_incompatible_serial)
            self.assertTrue(bridge.clock_post_suspend_wait_fresh)

        # Shorter 60s sleep (within duration) also must NOT add sleep time to Position
        with mock.patch.object(MODULE.time, "monotonic", return_value=1002.0):
            bridge._apply_state(
                make_state(raw_position_ms=10_000, updated_ms=100_000, poll_boot_ms=582_000, poll_mono=1002.0)
            )
            self.assertEqual(int(bridge._position()), 72_000_000)

        # Fresh anchor post-resume clears post-suspend wait and resumes accurate CLOCK_BOOTTIME!
        with mock.patch.object(MODULE.time, "monotonic", return_value=1003.0):
            bridge._apply_state(
                make_state(raw_position_ms=73_000, updated_ms=582_500, poll_boot_ms=583_000, poll_mono=1003.0)
            )
            self.assertFalse(bridge.clock_post_suspend_wait_fresh)
            self.assertIsNone(bridge.clock_incompatible_serial)
            self.assertEqual(int(bridge._position()), 73_500_000)

        # Single very old anchor (> 6h) falls back without permanently marking clock_incompatible_serial
        bridge2 = make_bridge()
        bridge2._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge2._maybe_schedule_meta = mock.Mock(return_value=False)
        seed_source_duration(bridge2, duration_us=300_000_000)
        with mock.patch.object(MODULE.time, "monotonic", return_value=500.0):
            bridge2._apply_state(
                make_state(raw_position_ms=20_000, updated_ms=10_000, poll_boot_ms=30_000_000, poll_mono=500.0)
            )
            self.assertIsNone(bridge2.clock_incompatible_serial)
            self.assertEqual(int(bridge2._position()), 20_000_000)

    # ------------------------------------------------------------------
    # #10: External seeks on pause, during pending seek, and after buffering
    # ------------------------------------------------------------------
    def test_10_external_seek_on_pause_during_pending_and_exiting_long_buffering(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        seed_source_duration(bridge, duration_us=300_000_000)

        # 1. Exact reproducer #10: Paused 10s -> 12s emits Seeked(12_000_000)
        with mock.patch.object(MODULE.time, "monotonic", return_value=1000.0):
            bridge._apply_state(
                make_state(status="Paused", state_code=MODULE.PLAYBACK_STATE_PAUSED, raw_position_ms=10_000, speed=0.0, updated_ms=100_000, poll_mono=1000.0)
            )
        with mock.patch.object(MODULE.time, "monotonic", return_value=1001.0):
            bridge._apply_state(
                make_state(status="Paused", state_code=MODULE.PLAYBACK_STATE_PAUSED, raw_position_ms=12_000, speed=0.0, updated_ms=101_000, poll_mono=1001.0)
            )
        bridge.Seeked.assert_called_once_with(dbus.Int64(12_000_000))

        # 2. External seek 12s -> 40s while own seek target=100s is pending -> emits Seeked(40s)
        bridge.Seeked.reset_mock()
        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)), \
             mock.patch.object(bridge, "_start_seek_request", return_value=True):
            with mock.patch.object(MODULE.time, "monotonic", return_value=1002.0):
                bridge.SetPosition(bridge._track_id(), 100_000_000)
                req = bridge.active_seek
                bridge._finish_seek_dispatch(req, "dispatched", {"requested_ms": 100_000})
            with mock.patch.object(MODULE.time, "monotonic", return_value=1003.0):
                bridge._apply_state(
                    make_state(status="Paused", state_code=MODULE.PLAYBACK_STATE_PAUSED, raw_position_ms=40_000, speed=0.0, updated_ms=103_000, poll_mono=1003.0)
                )
        bridge.Seeked.assert_called_once_with(dbus.Int64(40_000_000))
        self.assertIsNone(bridge.active_seek)
        self.assertEqual(int(bridge._position()), 40_000_000)

        # 3. Exiting long buffering (>= 1.5s) emits Seeked to resync clients
        bridge.Seeked.reset_mock()
        with mock.patch.object(MODULE.time, "monotonic", return_value=2000.0):
            bridge._apply_state(
                make_state(status="Playing", state_code=MODULE.PLAYBACK_STATE_BUFFERING, raw_position_ms=40_000, speed=1.0, updated_ms=200_000, poll_boot_ms=200_000, poll_mono=2000.0)
            )
        with mock.patch.object(MODULE.time, "monotonic", return_value=2003.0):
            bridge._apply_state(
                make_state(status="Playing", state_code=MODULE.PLAYBACK_STATE_PLAYING, raw_position_ms=40_000, speed=1.0, updated_ms=203_000, poll_boot_ms=203_000, poll_mono=2003.0)
            )
        bridge.Seeked.assert_called_once_with(dbus.Int64(40_000_000))

    # ------------------------------------------------------------------
    # #15: CanSeek notifications, dex_mismatch/seek_unsupported, stale guard
    # ------------------------------------------------------------------
    def test_15_can_seek_updates_on_dex_mismatch_seek_unsupported_dex_loss_and_ignores_stale(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        seed_source_duration(bridge, duration_us=300_000_000)

        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)), \
             mock.patch.object(bridge, "_start_seek_request", return_value=True):
            with mock.patch.object(MODULE.time, "monotonic", return_value=100.0):
                bridge._apply_state(make_state(status="Paused", state_code=MODULE.PLAYBACK_STATE_PAUSED, raw_position_ms=10_000, speed=0.0, poll_mono=100.0))
                self.assertTrue(bridge._can_seek())

                # Single timeout does NOT disable CanSeek
                bridge.SetPosition(bridge._track_id(), 50_000_000)
                req_to = bridge.active_seek
                bridge._finish_seek_dispatch(req_to, "timeout", None)
                self.assertTrue(bridge._can_seek())

                # dex_mismatch temporarily disables CanSeek and emits PropertiesChanged(CanSeek=False)
                bridge.PropertiesChanged.reset_mock()
                bridge.SetPosition(bridge._track_id(), 50_000_000)
                req_dm = bridge.active_seek
                bridge._finish_seek_dispatch(req_dm, "dex_mismatch", None)
                self.assertFalse(bridge._can_seek())
                self.assertFalse(bool(bridge.PropertiesChanged.call_args.args[1]["CanSeek"]))

            # Cooldown expires -> CanSeek available again
            with mock.patch.object(MODULE.time, "monotonic", return_value=135.0):
                self.assertTrue(bridge._can_seek())
                bridge._apply_state(make_state(status="Paused", state_code=MODULE.PLAYBACK_STATE_PAUSED, raw_position_ms=10_000, speed=0.0, poll_mono=135.0))
                bridge.PropertiesChanged.reset_mock()

                # seek_unsupported disables CanSeek for current generation and emits PropertiesChanged
                bridge.SetPosition(bridge._track_id(), 50_000_000)
                req_su = bridge.active_seek
                bridge._finish_seek_dispatch(req_su, "seek_unsupported", None)
                self.assertFalse(bridge._can_seek())
                self.assertFalse(bool(bridge.PropertiesChanged.call_args.args[1]["CanSeek"]))

                # Stale api_incompatible from old session MUST NOT disable seek on new session!
                seed_source_duration(bridge, session_tag="new.tag", duration_us=300_000_000)
                bridge._apply_state(make_state(session_tag="new.tag", status="Paused", state_code=MODULE.PLAYBACK_STATE_PAUSED, raw_position_ms=10_000, speed=0.0, poll_mono=136.0))
                self.assertTrue(bridge._can_seek())
                bridge._finish_seek_dispatch(req_su, "api_incompatible", None)
                self.assertTrue(bridge._can_seek())
                self.assertIsNone(bridge.seek_api_incompatible_serial)

        # Disappearing local DEX published from background poll/worker emits CanSeek=False in PropertiesChanged
        bridge.PropertiesChanged.reset_mock()
        st_missing_dex = make_state(session_tag="new.tag", status="Paused", state_code=MODULE.PLAYBACK_STATE_PAUSED, raw_position_ms=10_000, speed=0.0, poll_mono=137.0)
        st_missing_dex["dex_ready"] = False
        bridge._apply_state(st_missing_dex)
        self.assertFalse(bridge._can_seek())
        self.assertFalse(bool(bridge.PropertiesChanged.call_args.args[1]["CanSeek"]))

    # ------------------------------------------------------------------
    # #16: Int64 bounds before caching/publishing and strict helper validation
    # ------------------------------------------------------------------
    def test_16_int64_overflow_guard_and_strict_helper_response_validation(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        bridge._apply_state(make_state())

        # Exact reproducer #16: Java Long.MAX_VALUE duration_ms must NOT poison cache or raise OverflowError
        key = bridge._artwork_key("Runaway", "Kanye West", "MBDTF")
        bridge._record_helper_metadata(
            bridge.serial,
            key,
            {"title": "Runaway", "artist": "Kanye West", "album": "MBDTF", "duration_ms": (1 << 63) - 1},
        )
        self.assertEqual(bridge.duration_us, 0)
        self.assertEqual(bridge.duration_cache, {})
        meta = bridge._metadata()
        self.assertNotIn("mpris:length", meta)
        props = bridge.GetAll(MODULE.PLAYER_IFACE)
        self.assertNotIn("mpris:length", props["Metadata"])

        # Overflowing raw_position_ms in dumpsys is treated as unknown, never overflows Int64
        pb = Bridge._parse_playback_state(
            f"state=PlaybackState {{state=3, position={(1 << 63) - 1}, speed=1.0, updated=1000, actions=256}}\n"
        )
        self.assertFalse(pb["position_known"])

        # Strict helper validation: trailing binary body and wrong field types rejected as malformed
        for bad_artwork in (
            b'{"status":"no_artwork"}\nextra',
            b'{"status":"api_incompatible"}\nextra',
            b'{"status":"no_session"}\nextra',
            b'{"status":"no_artwork","title":123}\n',
            b'{"status":"no_artwork","artist":[]}\n',
            b'{"status":"no_artwork","duration_ms":"300"}\n',
        ):
            self.assertEqual(Bridge._parse_local_artwork_response(bad_artwork)[0], "malformed")

        for bad_meta in (
            b'{"status":"ok","title":123}\n',
            b'{"status":"ok","media_id":true}\n',
            b'{"status":"ok","duration_ms":true}\n',
        ):
            self.assertEqual(Bridge._parse_meta_response(bad_meta)[0], "malformed")

        for bad_seek in (
            b'{"status":"dispatched","requested_ms":9223372036854775807}\n',
            b'{"status":"stale_track","title":42}\n',
            b'{"status":"dispatched","requested_ms":1000,"artist":{}}\n',
        ):
            self.assertEqual(Bridge._parse_seek_response(bad_seek)[0], "malformed")

    # ------------------------------------------------------------------
    # #19: MPRIS contract (Track_Id prefix, CanControl not signaled, Set(Rate))
    # ------------------------------------------------------------------
    def test_19_mpris_can_control_not_signaled_and_set_rate_semantics(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)

        bridge._apply_state(make_state())
        self.assertTrue(bridge._track_id().startswith(MODULE.TRACK_ID_PREFIX))
        self.assertTrue(bool(bridge._player_properties()["CanControl"]))
        self.assertNotIn("CanControl", bridge.PropertiesChanged.call_args.args[1])

        # Disconnect must NOT emit CanControl in PropertiesChanged
        bridge.PropertiesChanged.reset_mock()
        bridge._apply_state(bridge._empty_state())
        self.assertTrue(bool(bridge._player_properties()["CanControl"]))
        self.assertNotIn("CanControl", bridge.PropertiesChanged.call_args.args[1])

        # Set(Rate, 0.0) pauses when active; unsupported non-zero rates ignored; invalid raises MprisError
        bridge._apply_state(make_state())
        bridge.Pause = mock.Mock()
        bridge.Set(MODULE.PLAYER_IFACE, "Rate", dbus.Double(0.0))
        bridge.Pause.assert_called_once_with()

        bridge.Pause.reset_mock()
        bridge.Set(MODULE.PLAYER_IFACE, "Rate", dbus.Double(1.5))
        bridge.Pause.assert_not_called()

        with self.assertRaises(MODULE.MprisError):
            bridge.Set(MODULE.PLAYER_IFACE, "Rate", float("nan"))
        with self.assertRaises(MODULE.MprisNotSupported):
            bridge.Set(MODULE.PLAYER_IFACE, "Shuffle", dbus.Boolean(True))

    # ------------------------------------------------------------------
    # #07: Real D-Bus + Gio 50 ms budget with 130 ms filesystem delay
    # ------------------------------------------------------------------
    @unittest.skipUnless(HAS_DBUS_RUN_SESSION, "dbus-run-session required for real D-Bus test")
    def test_07_real_dbus_gio_50ms_with_130ms_filesystem_delay(self):
        script = f"""
import importlib.util, json, threading, time
from pathlib import Path
from unittest import mock
import dbus, dbus.service
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import Gio, GLib

SPEC = importlib.util.spec_from_file_location(
    "waydroid_apple_mpris", {str(ROOT / "src" / "waydroid_apple_mpris.py")!r}
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

DBusGMainLoop(set_as_default=True)
bus = dbus.SessionBus()
bus_name = dbus.service.BusName(
    MODULE.BUS_NAME, bus=bus, allow_replacement=True, replace_existing=True
)

main_tid = threading.get_ident()
with mock.patch.object(MODULE.GLib, "timeout_add", return_value=1), \\
     mock.patch.object(MODULE.WaydroidAppleMusic, "_probe_local_dex_worker", lambda self: None):
    bridge = MODULE.WaydroidAppleMusic(bus_name)

bridge.serial = "192.168.240.112:5555"
bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
bridge._maybe_schedule_meta = mock.Mock(return_value=False)
seek_starts = []
bridge._start_seek_request = lambda req: (seek_starts.append(req["target_us"]), True)[1]
key = bridge._artwork_key("Song", "Artist", "Album")
bridge.duration_cache[bridge._source_cache_key(bridge.serial, "tag1", key)] = 300_000_000
bridge._apply_state({{
    "active": True,
    "status": "Paused",
    "state_code": MODULE.PLAYBACK_STATE_PAUSED,
    "position_us": 10_000_000,
    "raw_position_ms": 10_000,
    "position_known": True,
    "speed": 0.0,
    "updated_ms": 100_000,
    "actions": MODULE.ACTION_SEEK_TO,
    "can_seek_action": True,
    "active_item_id": None,
    "poll_mono": time.monotonic(),
    "poll_boot_ms": 100_000,
    "description": "Song, Artist, Album",
    "title": "Song",
    "artist": "Artist",
    "album": "Album",
    "art_url": "",
    "dex_ready": True,
    "session_tag": "tag1",
    "session_user_id": 0,
    "serial": bridge.serial,
}})
tid = bridge._track_id()

orig_stat = Path.stat
orig_is_file = Path.is_file
orig_read_bytes = Path.read_bytes
slow_enabled = [False]
main_fs_calls = [0]

def slow_stat(self, *a, **kw):
    if slow_enabled[0] and threading.get_ident() == main_tid:
        main_fs_calls[0] += 1
        time.sleep(0.13)
    return orig_stat(self, *a, **kw)

def slow_is_file(self, *a, **kw):
    if slow_enabled[0] and threading.get_ident() == main_tid:
        main_fs_calls[0] += 1
        time.sleep(0.13)
    return orig_is_file(self, *a, **kw)

def slow_read_bytes(self, *a, **kw):
    if slow_enabled[0] and threading.get_ident() == main_tid:
        main_fs_calls[0] += 1
        time.sleep(0.13)
    return orig_read_bytes(self, *a, **kw)

loop = GLib.MainLoop()
out = {{}}

def client():
    conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    def call(iface, method, params):
        t0 = time.monotonic()
        res = conn.call_sync(
            MODULE.BUS_NAME, MODULE.OBJECT_PATH, iface, method, params,
            None, Gio.DBusCallFlags.NONE, 50, None,
        )
        return res.unpack(), round((time.monotonic() - t0) * 1000.0, 2)

    try:
        slow_enabled[0] = True
        can_seek_val, t_cs = call(MODULE.PROPERTIES_IFACE, "Get", GLib.Variant("(ss)", (MODULE.PLAYER_IFACE, "CanSeek")))
        _, t_sp = call(MODULE.PLAYER_IFACE, "SetPosition", GLib.Variant("(ox)", (tid, 45_000_000)))
        pos_val, t_gp = call(MODULE.PROPERTIES_IFACE, "Get", GLib.Variant("(ss)", (MODULE.PLAYER_IFACE, "Position")))
        _, t_ga = call(MODULE.PROPERTIES_IFACE, "GetAll", GLib.Variant("(s)", (MODULE.PLAYER_IFACE,)))
        _, t_sk = call(MODULE.PLAYER_IFACE, "Seek", GLib.Variant("(x)", (5_000_000,)))
        out["ok"] = True
        out["can_seek"] = bool(can_seek_val[0])
        out["pos_after_set"] = int(pos_val[0])
        out["seek_starts"] = seek_starts
        out["main_fs_calls"] = main_fs_calls[0]
        out["times_ms"] = [t_cs, t_sp, t_gp, t_ga, t_sk]
    except Exception as exc:
        out["ok"] = False
        out["error"] = repr(exc)
    finally:
        GLib.idle_add(loop.quit)

with mock.patch.object(Path, "stat", slow_stat), \\
     mock.patch.object(Path, "is_file", slow_is_file), \\
     mock.patch.object(Path, "read_bytes", slow_read_bytes):
    t = threading.Thread(target=client, daemon=True)
    t.start()
    loop.run()
    t.join(timeout=5)
print(json.dumps(out))
"""
        proc = subprocess.run(
            ["dbus-run-session", "--", sys.executable, "-B", "-c", script],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(data.get("ok"), msg=f"Gio 50ms D-Bus call failed: {data}")
        self.assertTrue(data["can_seek"])
        self.assertEqual(data["pos_after_set"], 45_000_000)
        self.assertEqual(data["seek_starts"], [45_000_000, 50_000_000])
        self.assertEqual(data["main_fs_calls"], 0)
        self.assertTrue(all(ms < 50.0 for ms in data["times_ms"]), msg=data["times_ms"])

    # ------------------------------------------------------------------
    # #12: Poll vs artwork callback race and deleted-file recovery
    # ------------------------------------------------------------------
    def test_12_poll_artwork_race_preserves_ready_cover_and_recovers_deleted_file(self):
        bridge = make_bridge()
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        bridge._start_local_artwork_request = mock.Mock(return_value=True)

        media_dump = (
            "Sessions Stack - have 1 sessions:\n"
            "  tag1 com.apple.android.music/tag1 (userId=0)\n"
            "    ownerPid=203, ownerUid=10149, userId=0\n"
            "    package=com.apple.android.music\n"
            "    active=true\n"
            "    state=PlaybackState {state=2, position=10000, speed=0.0, updated=100000, actions=7340027}\n"
            "    metadata: size=3, description=Song, Artist, Album\n"
        )
        bridge._adb_shell = lambda *a, timeout=5: media_dump

        with tempfile.TemporaryDirectory() as tmp_dir, \
             mock.patch.object(MODULE, "LOCAL_ARTWORK_DIR", Path(tmp_dir) / "art"), \
             mock.patch.object(MODULE, "NOTIFICATION_FALLBACK", False), \
             mock.patch.object(MODULE, "CATALOG_ARTWORK", False), \
             mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)):
            # Poll 1 sees cache miss (revision 0) and schedules artwork worker
            st1 = bridge._read_state()
            self.assertEqual(st1["art_url"], "")
            self.assertEqual(st1["artwork_revision"], 0)
            bridge._apply_state(st1)
            self.assertEqual(bridge._start_local_artwork_request.call_count, 1)
            req = bridge._start_local_artwork_request.call_args.args[0]

            # Poll 2 ALSO starts before file is written -> captures revision 0 and art_url=""
            stale_poll = bridge._read_state()
            self.assertEqual(stale_poll["art_url"], "")
            self.assertEqual(stale_poll["artwork_revision"], 0)

            # Artwork worker stores real JPEG and _finish_local_artwork delivers ready URI first!
            uri = bridge._store_local_artwork(req["artwork_key"], VALID_JPEG, ".jpg", Path(tmp_dir) / "art")
            self.assertTrue(uri)
            bridge._finish_local_artwork(req, "ok", uri)
            self.assertEqual(bridge.art_url, uri)
            self.assertEqual(bridge.local_artwork_revision, 1)

            # Now stale Poll 2 arrives on GLib (also test stale catalog URL) -> MUST NOT overwrite!
            bridge._apply_state(stale_poll)
            self.assertEqual(bridge.art_url, uri)
            self.assertEqual(bridge._start_local_artwork_request.call_count, 1)
            bridge._apply_state(dict(stale_poll, art_url="file:///old/catalog.jpg"))
            self.assertEqual(bridge.art_url, uri)
            self.assertEqual(bridge._start_local_artwork_request.call_count, 1)

            # Now genuinely delete the artwork file on disk -> fresh Poll 3 (revision 1) recovers it!
            art_file = Path(tmp_dir) / "art" / f"{req['artwork_key']}.jpg"
            art_file.unlink()
            fresh_poll = bridge._read_state()
            self.assertEqual(fresh_poll["art_url"], "")
            self.assertEqual(fresh_poll["artwork_revision"], 1)
            bridge._apply_state(fresh_poll)
            self.assertEqual(bridge.art_url, "")
            self.assertEqual(bridge._start_local_artwork_request.call_count, 2)

    # ------------------------------------------------------------------
    # #13: Real JPEG/PNG validation, corrupt miss, symlinked dirs, cache
    # ------------------------------------------------------------------
    def test_13_real_image_validation_corrupt_miss_symlink_dirs_and_validation_cache(self):
        # 1. Valid real JPEG and PNG accepted; signature-only / truncated / bad CRC / oversized rejected
        self.assertEqual(Bridge._validate_image_bytes(VALID_JPEG, expected_mime="image/jpeg"), ".jpg")
        self.assertEqual(Bridge._validate_image_bytes(VALID_PNG, expected_mime="image/png"), ".png")
        self.assertEqual(Bridge._validate_image_bytes(VALID_JPEG, expected_mime="image/png"), "")

        # Craft an oversized 5000x5000 PNG IHDR (must be rejected before allocating pixel buffer)
        ihdr_data = struct.pack(">IIBBBBB", 5000, 5000, 8, 2, 0, 0, 0)
        ihdr_crc = struct.pack(">I", zlib.crc32(b"IHDR" + ihdr_data) & 0xFFFFFFFF)
        iend_crc = struct.pack(">I", zlib.crc32(b"IEND") & 0xFFFFFFFF)
        oversized_png = (
            b"\x89PNG\r\n\x1a\n"
            + struct.pack(">I", 13) + b"IHDR" + ihdr_data + ihdr_crc
            + struct.pack(">I", 0) + b"IEND" + iend_crc
        )
        # Corrupt CRC on valid PNG
        corrupt_crc_png = bytearray(VALID_PNG)
        corrupt_crc_png[29] ^= 0xFF

        for bad in (
            b"\xff\xd8\xff",
            b"\xff\xd8\xffimage",
            VALID_JPEG[:-20],
            b"\x89PNG\r\n\x1a\n",
            VALID_PNG[:-20],
            bytes(corrupt_crc_png),
            oversized_png,
        ):
            self.assertEqual(Bridge._validate_image_bytes(bad), "", msg=f"Should reject {bad[:16]!r}")

        # 2. Corrupt file on disk is a cache miss; valid file is validated ONCE and cached by version
        bridge = make_bridge()
        with tempfile.TemporaryDirectory() as tmp_dir:
            art_dir = Path(tmp_dir) / "session-artwork"
            art_dir.mkdir(mode=0o700)
            key = bridge._local_artwork_key(bridge.serial, "tag1", "Song", "Artist", "Album")
            corrupt_path = art_dir / f"{key}.jpg"
            corrupt_path.write_bytes(b"\xff\xd8\xff")
            corrupt_path.chmod(0o600)

            with mock.patch.object(MODULE, "LOCAL_ARTWORK_DIR", art_dir):
                self.assertEqual(
                    bridge._cached_local_artwork("Song", "Artist", "Album", serial=bridge.serial, session_tag="tag1"),
                    "",
                )
                # Write a real valid JPEG -> accepted and validation result cached across repeated polls
                uri = bridge._store_local_artwork(key, VALID_JPEG, ".jpg", art_dir)
                self.assertTrue(uri)
                with mock.patch.object(
                    Bridge, "_validate_image_bytes", wraps=Bridge._validate_image_bytes
                ) as val_spy:
                    for _ in range(5):
                        got = bridge._cached_local_artwork(
                            "Song", "Artist", "Album", serial=bridge.serial, session_tag="tag1"
                        )
                        self.assertEqual(got, uri)
                    # Validated ONCE on first read, 0 re-decodes on subsequent 4 polls!
                    self.assertEqual(val_spy.call_count, 1)

            # 3. Tampered/symlinked parent or cache directory rejected on read AND write
            real_target = Path(tmp_dir) / "real-target"
            real_target.mkdir(mode=0o700)
            symlink_dir = Path(tmp_dir) / "symlink-art"
            symlink_dir.symlink_to(real_target)
            self.assertEqual(Bridge._store_local_artwork(key, VALID_JPEG, ".jpg", symlink_dir), "")
            with mock.patch.object(MODULE, "LOCAL_ARTWORK_DIR", symlink_dir):
                self.assertEqual(
                    bridge._cached_local_artwork("Song", "Artist", "Album", serial=bridge.serial, session_tag="tag1"),
                    "",
                )

            symlink_parent = Path(tmp_dir) / "symlink-parent"
            symlink_parent.symlink_to(real_target)
            child_under_symlink = symlink_parent / "session-artwork"
            self.assertEqual(Bridge._store_local_artwork(key, VALID_JPEG, ".jpg", child_under_symlink), "")

            # World-writable tampered directory rejected on read
            world_dir = Path(tmp_dir) / "world-art"
            world_dir.mkdir(mode=0o700)
            (world_dir / f"{key}.jpg").write_bytes(VALID_JPEG)
            world_dir.chmod(0o777)
            try:
                with mock.patch.object(MODULE, "LOCAL_ARTWORK_DIR", world_dir):
                    self.assertEqual(
                        bridge._cached_local_artwork("Song", "Artist", "Album", serial=bridge.serial, session_tag="tag1"),
                        "",
                    )
            finally:
                world_dir.chmod(0o700)

    # ------------------------------------------------------------------
    # #14: Bounded cache dicts and strict own temp-file cleanup
    # ------------------------------------------------------------------
    def test_14_bounded_cache_dicts_and_strict_temp_cleanup_preserves_foreign_files(self):
        bridge = make_bridge()
        with tempfile.TemporaryDirectory() as tmp_dir:
            art_dir = Path(tmp_dir) / "session-artwork"
            art_dir.mkdir(mode=0o700)

            # Foreign files that MUST NEVER be deleted by cache cleanup
            foreign_tmp_like = art_dir / ".other.tmp.log"
            foreign_tmp_like.write_text("keep foreign tmp-like")
            foreign_plain = art_dir / "notes.txt"
            foreign_plain.write_text("keep foreign plain")
            # Stale own temp file (>60s old) that MUST be cleaned up
            stale_own_tmp = art_dir / f".{'a' * 40}.tmp.12345.67890.jpg"
            stale_own_tmp.write_bytes(VALID_JPEG)
            # Fresh own temp file (<60s old) that MUST be preserved
            fresh_own_tmp = art_dir / f".{'b' * 40}.tmp.12345.67890.png"
            fresh_own_tmp.write_bytes(VALID_PNG)

            old_mtime = time.time() - 120
            for p in (foreign_tmp_like, foreign_plain, stale_own_tmp):
                os.utime(p, (old_mtime, old_mtime))

            with mock.patch.object(MODULE, "LOCAL_ARTWORK_DIR", art_dir):
                for i in range(205):
                    title = f"Track {i}"
                    key = bridge._local_artwork_key(bridge.serial, "tag1", title, "Artist", "Album")
                    uri = bridge._store_local_artwork(key, VALID_JPEG, ".jpg", art_dir)
                    self.assertTrue(uri)
                    got = bridge._cached_local_artwork(title, "Artist", "Album", serial=bridge.serial, session_tag="tag1")
                    self.assertEqual(got, uri)

            # Disk files, in-memory cache dict, and validation cache dict all strictly <= 200
            cached_images = [p for p in art_dir.iterdir() if Bridge._is_cache_key_filename(p.name)]
            self.assertEqual(len(cached_images), MODULE.LOCAL_ARTWORK_MAX_FILES)
            self.assertLessEqual(len(bridge.local_artwork_cache), MODULE.LOCAL_ARTWORK_MAX_FILES)
            self.assertLessEqual(len(bridge.local_artwork_validation_cache), MODULE.LOCAL_ARTWORK_MAX_FILES)

            # Foreign files and fresh own temp preserved; stale own temp removed
            self.assertTrue(foreign_tmp_like.exists())
            self.assertTrue(foreign_plain.exists())
            self.assertTrue(fresh_own_tmp.exists())
            self.assertFalse(stale_own_tmp.exists())


class FinalReviewRegressionTests(unittest.TestCase):
    def test_r2_private_group_cache_and_unsafe_directories(self):
        bridge = make_bridge()
        with tempfile.TemporaryDirectory() as temp:
            parent = Path(temp) / 'waydroid-apple-music'
            parent.mkdir(mode=0o700)
            parent.chmod(0o775)
            target = parent / 'session-artwork'
            key = bridge._artwork_key('Song', 'Artist', '')
            previous = os.umask(0o002)
            try:
                with mock.patch.object(MODULE, 'LOCAL_ARTWORK_DIR', target):
                    # Existing UPG parent is accepted for reading before it is tightened.
                    target.mkdir(mode=0o700)
                    (target / (key + '.jpg')).write_bytes(VALID_JPEG)
                    (target / (key + '.jpg')).chmod(0o600)
                    self.assertTrue(bridge._cached_local_artwork('Song', 'Artist', ''))
                    parent.chmod(0o700)
                    with mock.patch.object(MODULE, 'grp', None), \
                         mock.patch.object(MODULE.pwd, 'getpwall', side_effect=AssertionError('unexpected passwd scan')):
                        self.assertIsNotNone(Bridge._open_safe_artwork_dir_fd(target))
                        self.assertTrue(bridge._cached_local_artwork('Song', 'Artist', ''))
                    parent.chmod(0o775)
                    target.chmod(0o750)
                    with mock.patch.object(MODULE, 'grp', None):
                        self.assertIsNone(Bridge._open_safe_artwork_dir_fd(target))
                    target.chmod(0o700)
                    self.assertTrue(Bridge._store_local_artwork(key, VALID_JPEG, '.jpg', target))
                    self.assertEqual(parent.stat().st_mode & 0o777, 0o700)
                    parent.chmod(0o777)
                    self.assertIsNone(Bridge._open_safe_artwork_dir_fd(target))
                    self.assertIsNone(Bridge._open_safe_artwork_dir_fd(target, create=True))
                    parent.chmod(0o775)
                    with mock.patch.object(MODULE.grp, 'getgrgid', return_value=mock.Mock(gr_mem=['outsider'])):
                        self.assertIsNone(Bridge._open_safe_artwork_dir_fd(target))
                    parent.chmod(0o700)
                    target.chmod(0o750)
                    with mock.patch.object(MODULE, 'grp', None):
                        self.assertIsNone(Bridge._open_safe_artwork_dir_fd(target))
                    link = Path(temp) / 'link'
                    link.symlink_to(parent, target_is_directory=True)
                    self.assertIsNone(Bridge._open_safe_artwork_dir_fd(link / target.name))
                    target.rename(parent / 'real')
                    target.symlink_to(parent / 'real', target_is_directory=True)
                    self.assertIsNone(Bridge._open_safe_artwork_dir_fd(target, create=True))
            finally:
                os.umask(previous)

    def test_r3_rejected_fstat_closes_file_and_maximum_png(self):
        bridge = make_bridge()
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / 'art'
            key = bridge._artwork_key('Song', 'Artist', '')
            self.assertTrue(Bridge._store_local_artwork(key, VALID_JPEG, '.jpg', target))
            real_fstat = os.fstat
            opened = []
            def reject_file(fd):
                st = real_fstat(fd)
                if MODULE.stat.S_ISREG(st.st_mode):
                    opened.append(fd)
                    values = list(st)
                    values[4] = st.st_uid + 1
                    return os.stat_result(values)
                return st
            with mock.patch.object(MODULE, 'LOCAL_ARTWORK_DIR', target), mock.patch.object(MODULE.os, 'fstat', side_effect=reject_file):
                self.assertEqual(bridge._cached_local_artwork('Song', 'Artist', ''), '')
            self.assertTrue(opened)
            with self.assertRaises(OSError):
                real_fstat(opened[0])
        png = make_valid_png((4096, 4096))
        self.assertIsNotNone(Bridge._validate_png_structure(png))

    def test_r4_seek_identity_matches_capability(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        seed_source_duration(bridge, title='Song', artist='', album='')
        bridge._apply_state(make_state(title='Song', artist='', album=''))
        self.assertFalse(bridge._can_seek())
        for field in ('artist', 'album', 'track_media_id'):
            with self.subTest(field=field):
                setattr(bridge, field, 'valid')
                self.assertTrue(bridge._can_seek())
                setattr(bridge, field, '')
        bridge.verified_helper_meta = {'title': 'Song', 'media_id': 'id', 'media_id_truncated': True}
        self.assertFalse(bridge._can_seek())
        bridge.verified_helper_meta['media_id_truncated'] = False
        self.assertTrue(bridge._can_seek())
        bridge.media_id_unstable_serial = bridge.published_serial
        self.assertFalse(bridge._can_seek())

    def test_r1_playing_zero_anchor_confirm_and_external(self):
        for own in (True, False):
            with self.subTest(own=own):
                bridge = make_bridge()
                bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
                bridge._maybe_schedule_meta = mock.Mock(return_value=False)
                seed_source_duration(bridge)
                with mock.patch.object(bridge, '_local_dex_info', return_value=(Path('/tmp/d.dex'), 'a' * 64)), \
                     mock.patch.object(bridge, '_start_seek_request', return_value=True):
                    with mock.patch.object(MODULE.time, 'monotonic', return_value=1000.0):
                        bridge._apply_state(make_state(raw_position_ms=0, updated_ms=100000, poll_boot_ms=160000))
                        if own:
                            bridge.SetPosition(bridge._track_id(), 0)
                            req = bridge.active_seek
                            req['dispatch_started_mono'] = 1000.1
                    if own:
                        with mock.patch.object(MODULE.time, 'monotonic', return_value=1000.2):
                            bridge._finish_seek_dispatch(req, 'dispatched', {'requested_ms': 0})
                        stale = make_state(raw_position_ms=0, updated_ms=160200, poll_boot_ms=160200, poll_mono=1000.3)
                        stale['poll_started_mono'] = 1000.05
                        with mock.patch.object(MODULE.time, 'monotonic', return_value=1000.3):
                            bridge._apply_state(stale)
                        bridge.Seeked.assert_not_called()
                    fresh = make_state(raw_position_ms=0, updated_ms=160200, poll_boot_ms=160400, poll_mono=1000.4)
                    fresh['poll_started_mono'] = 1000.3
                    with mock.patch.object(MODULE.time, 'monotonic', return_value=1000.4):
                        bridge._apply_state(fresh)
                    bridge.Seeked.assert_called_once()
                    self.assertLess(int(bridge.Seeked.call_args.args[0]), 1_000_000)

if __name__ == "__main__":
    unittest.main()
