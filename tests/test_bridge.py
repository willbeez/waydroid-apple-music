import importlib.util
import os
from pathlib import Path
from unittest import mock
import unittest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "waydroid_apple_mpris", ROOT / "src" / "waydroid_apple_mpris.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class BridgeTests(unittest.TestCase):
    def test_env_flag(self):
        with mock.patch.dict(os.environ, {"TEST_FLAG": "yes"}):
            self.assertTrue(MODULE.env_flag("TEST_FLAG"))
        with mock.patch.dict(os.environ, {"TEST_FLAG": "off"}):
            self.assertFalse(MODULE.env_flag("TEST_FLAG", True))

    def test_env_float_uses_safe_minimum(self):
        with mock.patch.dict(os.environ, {"TEST_FLOAT": "not-a-number"}):
            self.assertEqual(MODULE.env_float("TEST_FLOAT", 1.0, 0.05), 1.0)
        with mock.patch.dict(os.environ, {"TEST_FLOAT": "0"}):
            self.assertEqual(MODULE.env_float("TEST_FLOAT", 1.0, 0.05), 0.05)

    def test_notification_parser(self):
        dump = """
NotificationRecord(pkg=com.apple.android.music category=transport)
  android.title=String (Bene Gesserit)
  android.text=String (Hans Zimmer)
"""
        title, artist = MODULE.WaydroidAppleMusic._parse_notification(dump)
        self.assertEqual(title, "Bene Gesserit")
        self.assertEqual(artist, "Hans Zimmer")

    def test_description_supplies_album(self):
        values = MODULE.WaydroidAppleMusic._metadata_from_description(
            "Bene Gesserit, Hans Zimmer, Dune: Part Two", "Bene Gesserit", "Hans Zimmer"
        )
        self.assertEqual(values, ("Bene Gesserit", "Hans Zimmer", "Dune: Part Two"))

    def test_description_replaces_stale_notification_values(self):
        values = MODULE.WaydroidAppleMusic._metadata_from_description(
            "New Song, New Artist, New Album", "Old Song", "Old Artist"
        )
        self.assertEqual(values, ("New Song", "New Artist", "New Album"))

    def test_artwork_key_includes_album(self):
        first = MODULE.WaydroidAppleMusic._artwork_key("Song", "Artist", "Album")
        second = MODULE.WaydroidAppleMusic._artwork_key(
            "Song", "Artist", "Deluxe Album"
        )
        self.assertNotEqual(first, second)

    def test_catalog_prefers_exact_album(self):
        bridge = object.__new__(MODULE.WaydroidAppleMusic)
        results = [
            {"title": "Song", "artist": "Artist", "album": "Other"},
            {"title": "Song", "artist": "Artist", "album": "Album"},
        ]
        match = bridge._catalog_match(results, "Song", "Artist", "Album")
        self.assertEqual(match["album"], "Album")

    def test_catalog_prefers_closest_album_name(self):
        bridge = object.__new__(MODULE.WaydroidAppleMusic)
        results = [
            {"title": "Song", "artist": "Artist", "album": "Greatest Hits"},
            {
                "title": "Song",
                "artist": "Artist",
                "album": "Album (Deluxe Edition)",
            },
        ]
        match = bridge._catalog_match(results, "Song", "Artist", "Album")
        self.assertEqual(match["album"], "Album (Deluxe Edition)")

    def test_musicbrainz_candidates(self):
        recordings = [
            {
                "title": "Song",
                "artist-credit": [{"name": "Artist"}],
                "releases": [{"id": "123", "title": "Album"}],
            }
        ]
        self.assertEqual(
            MODULE.WaydroidAppleMusic._musicbrainz_candidates(recordings),
            [
                {
                    "title": "Song",
                    "artist": "Artist",
                    "album": "Album",
                    "release_id": "123",
                }
            ],
        )

    def test_poll_error_can_retry(self):
        bridge = object.__new__(MODULE.WaydroidAppleMusic)
        bridge.poll_running = True
        bridge._read_state = mock.Mock(side_effect=RuntimeError("test failure"))
        callbacks = []

        def remember(callback, *args):
            callbacks.append((callback, args))

        with mock.patch.object(MODULE.GLib, "idle_add", side_effect=remember):
            bridge._poll_worker()
        self.assertTrue(bridge.poll_running)
        callback, args = callbacks.pop()
        callback(*args)
        self.assertFalse(bridge.poll_running)

    def test_waydroid_status_and_lease_discovery_reject_stopped_and_ambiguous(self):
        self.assertEqual(
            MODULE.WaydroidAppleMusic._parse_waydroid_status(
                "Session:\tRUNNING\nIP address:\t192.168.240.112\n"
            ),
            (True, "192.168.240.112"),
        )
        self.assertEqual(
            MODULE.WaydroidAppleMusic._parse_waydroid_status(
                "Session:\tSTOPPED\nIP address:\t192.168.240.112\n"
            ),
            (False, None),
        )
        self.assertEqual(
            MODULE.WaydroidAppleMusic._parse_leases_ip(
                "1700000000 02:00:00:00:00:01 192.168.240.112 WayDroid 01\n"
            ),
            "192.168.240.112",
        )
        # Ambiguous multiple IPs in leases must be rejected
        self.assertIsNone(
            MODULE.WaydroidAppleMusic._parse_leases_ip(
                "100 aa:bb 192.168.240.112 host1 01\n"
                "200 cc:dd 192.168.240.113 host2 01\n"
            )
        )

    def test_read_state_skips_notification_dump_when_disabled_and_clears_stale(self):
        bridge = object.__new__(MODULE.WaydroidAppleMusic)
        bridge.title = "Old Song"
        bridge.artist = "Old Artist"
        bridge.album = "Old Album"
        bridge.description = "Old Song, Old Artist, Old Album"
        bridge.last_notification_poll = 0.0
        bridge.last_volume_check = 0.0
        bridge.artwork_cache = {}
        bridge.catalog_failures = {}
        bridge.last_catalog_request = 0.0
        bridge.audio_recovery_running = False
        bridge.audio_path_missing_since = None

        competing_dump = (
            "  Session #1: other\n"
            "    package=com.example.other\n"
            "    active=true\n"
            "    state=PlaybackState {state=3, position=1000, speed=1.0}\n"
            "    metadata: description=Other Song, Other Artist, Other Album\n"
            "  Session #2: apple\n"
            "    package=com.apple.android.music\n"
            "    active=true\n"
            "    state=PlaybackState {state=3, position=42000, speed=1.0}\n"
            "    metadata: size=4, description=Example Track, Example Artist, Example Track\n"
        )

        adb_calls = []

        def fake_adb(*args, timeout=5):
            adb_calls.append(args)
            if args[:2] == ("dumpsys", "media_session"):
                return competing_dump
            raise AssertionError(f"Unexpected ADB call: {args}")

        bridge._adb_shell = fake_adb
        with mock.patch.object(MODULE, "NOTIFICATION_FALLBACK", False), mock.patch.object(
            MODULE, "CATALOG_ARTWORK", False
        ):
            state = bridge._read_state()
        self.assertEqual(adb_calls, [("dumpsys", "media_session")])
        self.assertTrue(state["active"])
        self.assertEqual(state["status"], "Playing")
        self.assertEqual(state["title"], "Example Track")
        self.assertEqual(state["artist"], "Example Artist")
        self.assertEqual(state["album"], "Example Track")
        self.assertEqual(state["position_us"], 42_000_000)

        # When Apple Music session exits, stale metadata must be cleared
        bridge.title = state["title"]
        bridge.artist = state["artist"]
        bridge.description = state["description"]
        bridge._adb_shell = lambda *args, timeout=5: "  Session #1: other\n    package=com.example.other\n"
        with mock.patch.object(MODULE, "NOTIFICATION_FALLBACK", False):
            cleared = bridge._read_state()
        self.assertFalse(cleared["active"])
        self.assertEqual(cleared["status"], "Stopped")
        self.assertEqual(cleared["title"], "")
        self.assertEqual(cleared["artist"], "")
        self.assertEqual(cleared["album"], "")

    def test_ensure_connection_reconnects_after_ip_change(self):
        bridge = object.__new__(MODULE.WaydroidAppleMusic)
        bridge.adb = "/usr/bin/adb"
        bridge.serial = "192.168.240.112:5555"
        bridge._waydroid_ip = mock.Mock(return_value="192.168.240.113")

        calls = []

        def fake_run(args, timeout=5):
            calls.append(args)
            if args[-1] == "get-state" and len(calls) == 1:
                return None
            return mock.Mock(stdout="device\n")

        bridge._run = fake_run
        with mock.patch.object(os.path, "isfile", return_value=True):
            self.assertTrue(bridge._ensure_connection())
        self.assertEqual(bridge.serial, "192.168.240.113:5555")
        self.assertIn(["/usr/bin/adb", "connect", "192.168.240.113:5555"], calls)

    def test_root_properties_honest_quit_and_desktop_entry(self):
        bridge = object.__new__(MODULE.WaydroidAppleMusic)
        props = bridge._root_properties()
        self.assertFalse(bool(props["CanQuit"]))
        self.assertTrue(bool(props["CanRaise"]))
        self.assertEqual(str(props["DesktopEntry"]), "waydroid.com.apple.android.music")

    def test_b12_android13_session_isolation_orders_prefix_ambiguity_and_dispatch_guard(self):
        def make_bridge():
            bridge = object.__new__(MODULE.WaydroidAppleMusic)
            bridge.title = ""
            bridge.artist = ""
            bridge.album = ""
            bridge.description = ""
            bridge.last_notification_poll = 0.0
            bridge.last_volume_check = 0.0
            bridge.artwork_cache = {}
            bridge.catalog_failures = {}
            bridge.last_catalog_request = 0.0
            bridge.audio_recovery_running = False
            bridge.audio_path_missing_since = None
            return bridge

        other_rec = (
            "  com.example.other/OtherTag/1 (userId=0)\n"
            "    ownerPid=101, ownerUid=10101, userId=0\n"
            "    package=com.example.other\n"
            "    active=true\n"
            "    state=PlaybackState {state=3, position=1111, speed=1.0}\n"
            "    metadata: size=3, description=Other Track, Other Artist, Other Album\n"
        )
        prefix_rec = (
            "  com.apple.android.music.fake/FakeTag/2 (userId=0)\n"
            "    ownerPid=102, ownerUid=10102, userId=0\n"
            "    package=com.apple.android.music.fake\n"
            "    active=true\n"
            "    state=PlaybackState {state=3, position=2222, speed=1.0}\n"
            "    metadata: size=3, description=Fake Track, Fake Artist, Fake Album\n"
        )
        apple_rec = (
            "  com.apple.android.music/AppleMusic/3 (userId=0)\n"
            "    ownerPid=203, ownerUid=10149, userId=0\n"
            "    package=com.apple.android.music\n"
            "    active=true\n"
            "    state=PlaybackState {state=3, position=42000, speed=1.0}\n"
            "    metadata: size=4, description=Apple Song, Apple Artist, Apple Album\n"
        )

        # 1. Both session orders isolate Apple Music cleanly without leaking other player metadata
        for dump in (
            "Media button session is com.apple.android.music/AppleMusic/3 (userId=0)\n"
            "Sessions Stack - have 2 sessions:\n" + other_rec + apple_rec,
            "Media button session is com.apple.android.music/AppleMusic/3 (userId=0)\n"
            "Sessions Stack - have 2 sessions:\n" + apple_rec + other_rec,
        ):
            bridge = make_bridge()
            bridge._adb_shell = lambda *a, timeout=5, d=dump: d
            with mock.patch.object(MODULE, "NOTIFICATION_FALLBACK", False), mock.patch.object(
                MODULE, "CATALOG_ARTWORK", False
            ):
                st = bridge._read_state()
            self.assertEqual(st["title"], "Apple Song")
            self.assertEqual(st["artist"], "Apple Artist")
            self.assertEqual(st["album"], "Apple Album")
            self.assertEqual(st["position_us"], 42_000_000)

        # 2. Package prefix collision (com.apple.android.music.fake) is NEVER matched
        bridge_prefix = make_bridge()
        dump_prefix = "Sessions Stack - have 1 sessions:\n" + prefix_rec
        bridge_prefix._adb_shell = lambda *a, timeout=5: dump_prefix
        with mock.patch.object(MODULE, "NOTIFICATION_FALLBACK", False):
            st_p = bridge_prefix._read_state()
        self.assertFalse(st_p["active"])
        self.assertEqual(st_p["title"], "")

        # 3. Ambiguous duplicate active Apple Music sessions with no media-button disambiguation clear metadata
        apple_dup = apple_rec.replace("AppleMusic/3", "AppleMusic/4").replace("Apple Song", "Second Song")
        dump_ambig = "Sessions Stack - have 2 sessions:\n" + apple_rec + apple_dup
        bridge_ambig = make_bridge()
        bridge_ambig._adb_shell = lambda *a, timeout=5: dump_ambig
        with mock.patch.object(MODULE, "NOTIFICATION_FALLBACK", False):
            st_a = bridge_ambig._read_state()
        self.assertFalse(st_a["active"])
        self.assertEqual(st_a["title"], "")

        # 4. Global dispatch guard refuses when another app is the Media button session
        dispatched = []
        bridge_guard = make_bridge()
        dump_other_mb = (
            "Media button session is com.example.other/OtherTag/1 (userId=0)\n"
            "Sessions Stack - have 2 sessions:\n" + other_rec + apple_rec
        )

        def fake_adb_other(*args, timeout=5):
            if args[:2] == ("dumpsys", "media_session"):
                return dump_other_mb
            dispatched.append(args)
            return ""

        bridge_guard._adb_shell = fake_adb_other
        self.assertFalse(bridge_guard._dispatch_sync("next"))
        self.assertEqual(dispatched, [])

        # Allowed when Apple Music IS the Media button session
        dump_apple_mb = (
            "Media button session is com.apple.android.music/AppleMusic/3 (userId=0)\n"
            "Sessions Stack - have 2 sessions:\n" + other_rec + apple_rec
        )

        def fake_adb_apple(*args, timeout=5):
            if args[:2] == ("dumpsys", "media_session"):
                return dump_apple_mb
            dispatched.append(args)
            return ""

        bridge_guard._adb_shell = fake_adb_apple
        self.assertTrue(bridge_guard._dispatch_sync("next"))
        self.assertEqual(dispatched, [("cmd", "media_session", "dispatch", "next")])

    def test_r4_clears_inactive_stopped_and_persistent_poll_failures_preserves_paused(self):
        bridge = object.__new__(MODULE.WaydroidAppleMusic)
        bridge.session_active = True
        bridge.playback_status = "Playing"
        bridge.position_us = 10_000_000
        bridge.speed = 1.0
        bridge.position_time = 0.0
        bridge.title = "Old Song"
        bridge.artist = "Old Artist"
        bridge.album = "Old Album"
        bridge.art_url = "file:///tmp/old.jpg"
        bridge.description = "Old Song, Old Artist, Old Album"
        bridge.last_notification_poll = 0.0
        bridge.last_volume_check = 0.0
        bridge.artwork_cache = {}
        bridge.catalog_failures = {}
        bridge.last_catalog_request = 0.0
        bridge.audio_recovery_running = False
        bridge.audio_path_missing_since = None
        bridge.consecutive_poll_failures = 0
        bridge.poll_running = True
        bridge.PropertiesChanged = mock.Mock()

        # 1. Inactive stopped record RETAINING description MUST clear stale metadata
        inactive_stopped = (
            "Sessions Stack - have 1 sessions:\n"
            "  com.apple.android.music/AppleMusic/1 (userId=0)\n"
            "    ownerPid=203, ownerUid=10149, userId=0\n"
            "    package=com.apple.android.music\n"
            "    active=false\n"
            "    state=PlaybackState {state=1, position=0, speed=0.0}\n"
            "    metadata: size=4, description=Old Song, Old Artist, Old Album\n"
        )
        bridge._adb_shell = lambda *a, timeout=5: inactive_stopped
        with mock.patch.object(MODULE, "NOTIFICATION_FALLBACK", False):
            st_cleared = bridge._read_state()
        self.assertFalse(st_cleared["active"])
        self.assertEqual(st_cleared["status"], "Stopped")
        self.assertEqual(st_cleared["title"], "")
        self.assertEqual(st_cleared["artist"], "")
        self.assertEqual(st_cleared["album"], "")
        self.assertEqual(st_cleared["art_url"], "")

        # 2. Active PAUSED playback MUST survive with metadata intact
        active_paused = (
            "Sessions Stack - have 1 sessions:\n"
            "  com.apple.android.music/AppleMusic/1 (userId=0)\n"
            "    ownerPid=203, ownerUid=10149, userId=0\n"
            "    package=com.apple.android.music\n"
            "    active=true\n"
            "    state=PlaybackState {state=2, position=15000, speed=0.0}\n"
            "    metadata: size=4, description=Paused Song, Paused Artist, Paused Album\n"
        )
        bridge._adb_shell = lambda *a, timeout=5: active_paused
        with mock.patch.object(MODULE, "NOTIFICATION_FALLBACK", False), mock.patch.object(
            MODULE, "CATALOG_ARTWORK", False
        ):
            st_paused = bridge._read_state()
        self.assertTrue(st_paused["active"])
        self.assertEqual(st_paused["status"], "Paused")
        self.assertEqual(st_paused["title"], "Paused Song")
        bridge._apply_state(st_paused)
        self.assertEqual(bridge.title, "Paused Song")

        # 3. Bounded poll failure policy: 1..2 transient errors preserve state, 3rd clears stale metadata
        bridge._poll_failed("transient 1")
        self.assertEqual(bridge.title, "Paused Song")
        bridge._poll_failed("transient 2")
        self.assertEqual(bridge.title, "Paused Song")
        bridge._poll_failed("persistent 3")
        self.assertEqual(bridge.title, "")
        self.assertEqual(bridge.playback_status, "Stopped")
        self.assertFalse(bridge.session_active)

        # 4. Reconnect / next successful poll restores metadata and resets failure counter
        bridge._apply_state(st_paused)
        self.assertEqual(bridge.title, "Paused Song")
        self.assertEqual(bridge.consecutive_poll_failures, 0)


if __name__ == "__main__":
    unittest.main()
