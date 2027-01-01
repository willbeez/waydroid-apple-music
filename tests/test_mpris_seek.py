import base64
import json
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import dbus

from tests.test_bridge import MODULE

Bridge = MODULE.WaydroidAppleMusic


def make_bridge():
    bridge = object.__new__(Bridge)
    bridge._ensure_local_artwork_state()
    bridge.adb = "/usr/bin/adb"
    bridge.serial = "192.168.240.112:5555"
    bridge.local_dex_ready = True
    bridge.PropertiesChanged = mock.Mock()
    bridge.Seeked = mock.Mock()
    bridge.last_notification_poll = 0.0
    bridge.last_volume_check = 0.0
    bridge.artwork_cache = {}
    bridge.catalog_failures = {}
    bridge.last_catalog_request = 0.0
    bridge.audio_recovery_running = False
    bridge.audio_path_missing_since = None
    bridge.consecutive_poll_failures = 0
    bridge.poll_running = False
    return bridge


def make_state(
    *,
    active=True,
    status="Playing",
    state_code=MODULE.PLAYBACK_STATE_PLAYING,
    raw_position_ms=60_000,
    position_known=True,
    speed=1.0,
    updated_ms=100_000,
    actions=7340027,
    poll_mono=1000.0,
    poll_boot_ms=100_500,
    title="Runaway",
    artist="Kanye West",
    album="MBDTF",
    art_url="",
    session_tag="androidx.media3.session.id.com.apple.android.music",
    session_user_id=0,
    serial="192.168.240.112:5555",
):
    description = f"{title}, {artist}, {album}" if title else ""
    return {
        "active": active,
        "status": status,
        "state_code": state_code,
        "position_us": max(0, raw_position_ms) * 1000 if (position_known and raw_position_ms is not None) else 0,
        "raw_position_ms": raw_position_ms,
        "position_known": position_known,
        "speed": speed,
        "updated_ms": updated_ms,
        "actions": actions,
        "can_seek_action": bool(actions is not None and (actions & MODULE.ACTION_SEEK_TO)),
        "active_item_id": None,
        "poll_mono": poll_mono,
        "poll_boot_ms": poll_boot_ms,
        "description": description,
        "title": title,
        "artist": artist,
        "album": album,
        "art_url": art_url,
        "session_tag": session_tag,
        "session_user_id": session_user_id,
        "serial": serial,
    }


def seed_source_duration(
    bridge,
    title="Runaway",
    artist="Kanye West",
    album="MBDTF",
    duration_us=300_000_000,
    media_id="",
    serial="192.168.240.112:5555",
    session_tag="androidx.media3.session.id.com.apple.android.music",
):
    key = bridge._artwork_key(title, artist, album)
    cache_key = bridge._source_cache_key(serial, session_tag, key)
    bridge.duration_cache[cache_key] = duration_us
    if media_id:
        bridge.media_id_cache[cache_key] = media_id
    return key


class MprisSeekAndPositionTests(unittest.TestCase):
    def test_playback_state_parser_extracts_updated_actions_and_unknown_position(self):
        block = (
            "  androidx.media3.session.id.com.apple.android.music "
            "com.apple.android.music/androidx.media3.session.id.com.apple.android.music (userId=0)\n"
            "    package=com.apple.android.music\n"
            "    active=true\n"
            "    state=PlaybackState {state=3, position=138798, buffered position=0, "
            "speed=1.0, updated=983431, actions=7340027, custom actions=[Action:mName='Test {x}'], "
            "active item id=0, error=null}\n"
        )
        pb = Bridge._parse_playback_state(block)
        self.assertEqual(pb["state_code"], 3)
        self.assertEqual(pb["raw_position_ms"], 138798)
        self.assertTrue(pb["position_known"])
        self.assertEqual(pb["speed"], 1.0)
        self.assertEqual(pb["updated_ms"], 983431)
        self.assertEqual(pb["actions"], 7340027)
        self.assertTrue(pb["can_seek_action"])
        self.assertEqual(pb["status"], "Playing")

        unknown_block = (
            "    state=PlaybackState {state=3, position=-1, speed=1.0, updated=983431, actions=7339771}\n"
        )
        pb_unknown = Bridge._parse_playback_state(unknown_block)
        self.assertFalse(pb_unknown["position_known"])
        self.assertEqual(pb_unknown["raw_position_ms"], -1)
        self.assertFalse(pb_unknown["can_seek_action"])

    def test_position_extrapolation_with_repeated_stale_anchor_and_boottime(self):
        bridge = make_bridge()
        seed_source_duration(bridge, duration_us=547_781_000)
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)

        # Poll 1: anchor is 138798ms updated at 983431ms; host CLOCK_BOOTTIME is 1048460ms (+65029ms)
        st1 = make_state(
            raw_position_ms=138_798,
            updated_ms=983_431,
            poll_boot_ms=1_048_460,
            poll_mono=500.0,
        )
        with mock.patch.object(MODULE.time, "monotonic", return_value=500.0):
            bridge._apply_state(st1)
            self.assertEqual(int(bridge._position()), 203_827_000)

        # Mid-poll monotonic extrapolation (+0.5s)
        with mock.patch.object(MODULE.time, "monotonic", return_value=500.5):
            self.assertEqual(int(bridge._position()), 204_327_000)

        # Poll 2: exact same raw anchor (position=138798, updated=983431), 2s later -> MUST advance, not reset!
        st2 = make_state(
            raw_position_ms=138_798,
            updated_ms=983_431,
            poll_boot_ms=1_050_460,
            poll_mono=502.0,
        )
        with mock.patch.object(MODULE.time, "monotonic", return_value=502.0):
            bridge._apply_state(st2)
            self.assertEqual(int(bridge._position()), 205_827_000)

    def test_paused_buffering_and_unknown_position_do_not_extrapolate(self):
        bridge = make_bridge()
        seed_source_duration(bridge, duration_us=547_781_000)
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)

        # 1. PAUSED: fixed position even as monotonic clock advances
        st_paused = make_state(
            status="Paused",
            state_code=MODULE.PLAYBACK_STATE_PAUSED,
            raw_position_ms=180_000,
            speed=0.0,
            updated_ms=1_105_353,
            poll_boot_ms=1_106_000,
            poll_mono=100.0,
        )
        with mock.patch.object(MODULE.time, "monotonic", return_value=100.0):
            bridge._apply_state(st_paused)
        with mock.patch.object(MODULE.time, "monotonic", return_value=105.0):
            self.assertEqual(int(bridge._position()), 180_000_000)

        # 2. BUFFERING (state=6) even with speed=1.0 MUST NOT extrapolate
        st_buf = make_state(
            status="Playing",
            state_code=MODULE.PLAYBACK_STATE_BUFFERING,
            raw_position_ms=0,
            speed=1.0,
            updated_ms=1_125_360,
            poll_boot_ms=1_128_360,
            poll_mono=200.0,
        )
        with mock.patch.object(MODULE.time, "monotonic", return_value=200.0):
            bridge._apply_state(st_buf)
        with mock.patch.object(MODULE.time, "monotonic", return_value=204.0):
            self.assertEqual(int(bridge._position()), 0)

        # 3. Unknown position (-1): returns 0, CanSeek is False
        st_unknown = make_state(
            status="Playing",
            state_code=MODULE.PLAYBACK_STATE_PLAYING,
            raw_position_ms=-1,
            position_known=False,
            speed=1.0,
            updated_ms=1_130_000,
            poll_boot_ms=1_130_500,
            poll_mono=300.0,
        )
        with mock.patch.object(MODULE.time, "monotonic", return_value=300.0):
            bridge._apply_state(st_unknown)
        with mock.patch.object(MODULE.time, "monotonic", return_value=305.0):
            self.assertEqual(int(bridge._position()), 0)
            self.assertFalse(bridge._can_seek())

    def test_clock_incompatibility_falls_back_safely_without_resetting_repeated_anchor(self):
        # Case A: Android clock is ahead of host CLOCK_BOOTTIME (>2s future)
        bridge = make_bridge()
        seed_source_duration(bridge, duration_us=547_781_000)
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)

        st1 = make_state(
            raw_position_ms=30_000,
            updated_ms=500_000,
            poll_boot_ms=100_000,  # -400s skew
            poll_mono=1000.0,
        )
        with mock.patch.object(MODULE.time, "monotonic", return_value=1000.0):
            bridge._apply_state(st1)
            self.assertEqual(bridge.clock_incompatible_serial, bridge.serial)
            self.assertEqual(int(bridge._position()), 30_000_000)

        # Repeated identical anchor 2s later: fallback keeps advancing monotonically, never resets to 30s!
        st2 = make_state(
            raw_position_ms=30_000,
            updated_ms=500_000,
            poll_boot_ms=102_000,
            poll_mono=1002.0,
        )
        with mock.patch.object(MODULE.time, "monotonic", return_value=1002.0):
            bridge._apply_state(st2)
            self.assertEqual(int(bridge._position()), 32_000_000)

        # Case B: Host boot clock far ahead causing duration overshoot (> duration + 30s)
        bridge2 = make_bridge()
        seed_source_duration(bridge2, duration_us=200_000_000)
        bridge2._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge2._maybe_schedule_meta = mock.Mock(return_value=False)

        st_over = make_state(
            raw_position_ms=10_000,
            updated_ms=100_000,
            poll_boot_ms=1_000_000,  # +900s overshoot vs 200s track
            poll_mono=2000.0,
        )
        with mock.patch.object(MODULE.time, "monotonic", return_value=2000.0):
            bridge2._apply_state(st_over)
            self.assertEqual(bridge2.clock_incompatible_serial, bridge2.serial)
            self.assertEqual(int(bridge2._position()), 10_000_000)

    def test_duration_fetched_when_local_artwork_disabled_and_on_cache_hit(self):
        # 1. LOCAL_ARTWORK=False -> meta worker is scheduled
        bridge = make_bridge()
        bridge._start_meta_request = mock.Mock(return_value=True)
        bridge._start_local_artwork_request = mock.Mock(return_value=True)
        st = make_state(art_url="")
        with mock.patch.object(MODULE, "LOCAL_ARTWORK", False), mock.patch.object(
            MODULE.time, "monotonic", return_value=100.0
        ):
            bridge._apply_state(st)
        bridge._start_local_artwork_request.assert_not_called()
        bridge._start_meta_request.assert_called_once()

        # 2. LOCAL_ARTWORK=True + artwork cache hit (art_url already set) -> meta worker is scheduled
        bridge2 = make_bridge()
        bridge2._start_meta_request = mock.Mock(return_value=True)
        bridge2._start_local_artwork_request = mock.Mock(return_value=True)
        st_hit = make_state(art_url="file:///cache/cover.jpg")
        with mock.patch.object(MODULE, "LOCAL_ARTWORK", True), mock.patch.object(
            MODULE.time, "monotonic", return_value=100.0
        ):
            bridge2._apply_state(st_hit)
        bridge2._start_local_artwork_request.assert_not_called()
        bridge2._start_meta_request.assert_called_once()

        # 3. LOCAL_ARTWORK=True + artwork miss -> artwork worker runs, meta skipped, artwork supplies duration
        bridge3 = make_bridge()
        bridge3._start_meta_request = mock.Mock(return_value=True)
        with mock.patch.object(MODULE, "LOCAL_ARTWORK", True), mock.patch.object(
            MODULE.threading, "Thread"
        ) as thread_cls, mock.patch.object(
            MODULE.time, "monotonic", return_value=100.0
        ):
            bridge3._apply_state(make_state(art_url=""))
        self.assertEqual(thread_cls.call_count, 1)
        bridge3._start_meta_request.assert_not_called()
        req = bridge3.local_artwork_running_request
        with mock.patch.object(bridge3, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)):
            bridge3._finish_local_artwork(
                req,
                "ok",
                "file:///cache/new.jpg",
                meta={
                    "title": "Runaway",
                    "artist": "Kanye West",
                    "album": "MBDTF",
                    "media_id": "am-12345",
                    "duration_ms": 547_781,
                },
            )
        self.assertEqual(bridge3.duration_us, 547_781_000)
        self.assertEqual(bridge3.track_media_id, "am-12345")
        self.assertEqual(bridge3.art_url, "file:///cache/new.jpg")
        meta_dict = bridge3._metadata()
        self.assertEqual(int(meta_dict["mpris:length"]), 547_781_000)

    def test_mpris_dbus_types_rate_semantics_and_missing_duration(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)

        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)):
            # Missing duration -> mpris:length omitted and CanSeek=False
            with mock.patch.object(MODULE.time, "monotonic", return_value=10.0):
                bridge._apply_state(make_state(raw_position_ms=10_000, poll_mono=10.0))
            props = bridge._player_properties()
            self.assertIsInstance(props["Position"], dbus.Int64)
            self.assertIsInstance(props["CanSeek"], dbus.Boolean)
            self.assertIsInstance(props["Rate"], dbus.Double)
            self.assertIsInstance(props["MinimumRate"], dbus.Double)
            self.assertIsInstance(props["MaximumRate"], dbus.Double)
            self.assertNotIn("mpris:length", props["Metadata"])
            self.assertFalse(bool(props["CanSeek"]))
            self.assertEqual(float(props["Rate"]), 1.0)

            # With duration + ACTION_SEEK_TO -> mpris:length is dbus.Int64 and CanSeek=True
            key = bridge._artwork_key("Runaway", "Kanye West", "MBDTF")
            bridge._record_helper_metadata(bridge.serial, key, {"duration_ms": 300_000, "media_id": "id1"})
            props2 = bridge._player_properties()
            self.assertIsInstance(props2["Metadata"]["mpris:length"], dbus.Int64)
            self.assertEqual(int(props2["Metadata"]["mpris:length"]), 300_000_000)
            self.assertTrue(bool(props2["CanSeek"]))

            # When Paused with speed=0.0 -> Rate MUST stay > 0.0 per MPRIS spec
            with mock.patch.object(MODULE.time, "monotonic", return_value=12.0):
                bridge._apply_state(
                    make_state(
                        status="Paused",
                        state_code=MODULE.PLAYBACK_STATE_PAUSED,
                        raw_position_ms=12_000,
                        speed=0.0,
                        poll_mono=12.0,
                    )
                )
            props_paused = bridge._player_properties()
            self.assertGreater(float(props_paused["Rate"]), 0.0)
            self.assertLessEqual(float(props_paused["MinimumRate"]), float(props_paused["Rate"]))
            self.assertLessEqual(float(props_paused["Rate"]), float(props_paused["MaximumRate"]))
            self.assertTrue(bool(props_paused["CanSeek"]))

    def test_set_position_and_seek_confirm_flow_and_updated_only_does_not_confirm(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        seed_source_duration(bridge, duration_us=300_000_000, media_id="am-track-1")

        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)):
            with mock.patch.object(MODULE.time, "monotonic", return_value=100.0):
                bridge._apply_state(
                    make_state(
                        raw_position_ms=200_000,
                        updated_ms=100_000,
                        poll_boot_ms=100_000,
                        poll_mono=100.0,
                    )
                )

            track_id = bridge._track_id()
            # Absolute seek to 60s
            with mock.patch.object(bridge, "_start_seek_request", return_value=True) as start_seek, mock.patch.object(
                MODULE.time, "monotonic", return_value=100.5
            ):
                bridge.SetPosition(dbus.ObjectPath(track_id), dbus.Int64(60_000_000))
                self.assertEqual(start_seek.call_count, 1)
                req = start_seek.call_args.args[0]
                self.assertEqual(req["target_us"], 60_000_000)
                self.assertEqual(req["media_id"], "am-track-1")
                # Optimistic local position updated immediately, Seeked NOT emitted yet!
                self.assertEqual(int(bridge._position()), 60_000_000)
                bridge.Seeked.assert_not_called()

            # Binder IPC dispatched -> STILL must NOT emit Seeked!
            with mock.patch.object(MODULE.time, "monotonic", return_value=100.7):
                bridge._finish_seek_dispatch(req, "dispatched", {"requested_ms": 60_000})
            bridge.Seeked.assert_not_called()

            # Poll where `updated` changed BUT position stayed near old ~201s -> MUST NOT confirm!
            with mock.patch.object(MODULE.time, "monotonic", return_value=101.0):
                bridge._apply_state(
                    make_state(
                        raw_position_ms=201_000,
                        updated_ms=101_000,
                        poll_boot_ms=101_000,
                        poll_mono=101.0,
                    )
                )
            bridge.Seeked.assert_not_called()
            self.assertIsNotNone(bridge.active_seek)

            # Poll where actual Android PlaybackState moved to ~60s -> CONFIRMED and Seeked emitted!
            with mock.patch.object(MODULE.time, "monotonic", return_value=101.5):
                bridge._apply_state(
                    make_state(
                        raw_position_ms=60_000,
                        updated_ms=101_200,
                        poll_boot_ms=101_500,
                        poll_mono=101.5,
                    )
                )
            self.assertIsNone(bridge.active_seek)
            bridge.Seeked.assert_called_once()
            seeked_pos = bridge.Seeked.call_args.args[0]
            self.assertIsInstance(seeked_pos, dbus.Int64)
            self.assertEqual(int(seeked_pos), 60_300_000)

            # Relative Seek(-100s) clamps to 0; Relative Seek(+500s) calls Next()
            with mock.patch.object(bridge, "_start_seek_request", return_value=True) as start_seek, mock.patch.object(
                MODULE.time, "monotonic", return_value=102.0
            ):
                bridge.Seek(dbus.Int64(-100_000_000))
                self.assertEqual(start_seek.call_args.args[0]["target_us"], 0)
            bridge.active_seek = None

            with mock.patch.object(bridge, "_schedule_seek_next", return_value=True) as seek_next_mock, mock.patch.object(
                MODULE.time, "monotonic", return_value=102.0
            ):
                bridge.Seek(dbus.Int64(500_000_000))
                seek_next_mock.assert_called_once_with()

    def test_stale_track_id_and_out_of_range_set_position_ignored(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        seed_source_duration(bridge, duration_us=200_000_000)

        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)):
            with mock.patch.object(MODULE.time, "monotonic", return_value=50.0):
                bridge._apply_state(make_state(raw_position_ms=20_000, poll_mono=50.0))
            valid_id = bridge._track_id()
            with mock.patch.object(bridge, "_start_seek_request") as start_seek:
                bridge.SetPosition(dbus.ObjectPath("/org/mpris/MediaPlayer2/Track/stale"), dbus.Int64(50_000_000))
                bridge.SetPosition(dbus.ObjectPath(valid_id), dbus.Int64(-1))
                bridge.SetPosition(dbus.ObjectPath(valid_id), dbus.Int64(200_000_001))
                start_seek.assert_not_called()
            self.assertIsNone(bridge.active_seek)

    def test_rapid_consecutive_seeks_coalesce_latest_wins(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        seed_source_duration(bridge, duration_us=300_000_000)

        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)):
            with mock.patch.object(MODULE.time, "monotonic", return_value=10.0):
                bridge._apply_state(make_state(raw_position_ms=10_000, poll_mono=10.0))
            tid = bridge._track_id()

            started_targets = []

            def fake_thread(*args, **kwargs):
                started_targets.append(kwargs["args"][0]["target_us"])
                return mock.Mock()

            with mock.patch.object(MODULE.threading, "Thread", side_effect=fake_thread), mock.patch.object(
                MODULE.time, "monotonic", return_value=10.1
            ):
                bridge.SetPosition(tid, 50_000_000)
                bridge.SetPosition(tid, 100_000_000)
                bridge.SetPosition(tid, 150_000_000)
                bridge.SetPosition(tid, 200_000_000)

            # Only 1 thread spawned for first request; pending holds only latest (200s)
            self.assertEqual(started_targets, [50_000_000])
            self.assertTrue(bridge.seek_running)
            self.assertEqual(bridge.seek_pending["target_us"], 200_000_000)
            self.assertEqual(bridge.active_seek["target_us"], 200_000_000)
            first_req = bridge.seek_running_request

            # Completing first request launches only the latest coalesced target (200s)
            with mock.patch.object(MODULE.threading, "Thread", side_effect=fake_thread), mock.patch.object(
                MODULE.time, "monotonic", return_value=10.3
            ):
                bridge._finish_seek_dispatch(first_req, "dispatched", {"requested_ms": 50_000})
            self.assertEqual(started_targets, [50_000_000, 200_000_000])
            self.assertIsNone(bridge.seek_pending)

    def test_track_change_session_change_and_serial_change_cancel_inflight_seek(self):
        for change_kind in ("track", "session_tag", "serial"):
            with self.subTest(change_kind=change_kind):
                bridge = make_bridge()
                bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
                bridge._maybe_schedule_meta = mock.Mock(return_value=False)
                seed_source_duration(bridge, duration_us=300_000_000)

                with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)):
                    with mock.patch.object(MODULE.time, "monotonic", return_value=10.0):
                        bridge._apply_state(make_state(raw_position_ms=10_000, poll_mono=10.0))
                    tid = bridge._track_id()
                    with mock.patch.object(MODULE.threading, "Thread", return_value=mock.Mock()), mock.patch.object(
                        MODULE.time, "monotonic", return_value=10.1
                    ):
                        bridge.SetPosition(tid, 120_000_000)
                    req = bridge.seek_running_request
                    self.assertIsNotNone(bridge.active_seek)

                    kwargs = {"raw_position_ms": 0, "updated_ms": 102_000, "poll_boot_ms": 102_000, "poll_mono": 11.0}
                    if change_kind == "track":
                        kwargs["title"] = "Power"
                    elif change_kind == "session_tag":
                        kwargs["session_tag"] = "new.session.tag"
                    elif change_kind == "serial":
                        kwargs["serial"] = "192.168.240.113:5555"
                        bridge.serial = "192.168.240.113:5555"

                    with mock.patch.object(MODULE.time, "monotonic", return_value=11.0):
                        bridge._apply_state(make_state(**kwargs))
                    self.assertIsNone(bridge.active_seek)
                    self.assertIsNone(bridge.seek_pending)
                    self.assertFalse(bridge._is_seek_request_current(req))
                    bridge.Seeked.assert_not_called()

                    # Late worker completion must not resurrect old seek or emit Seeked
                    with mock.patch.object(MODULE.time, "monotonic", return_value=11.2):
                        bridge._finish_seek_dispatch(req, "dispatched", {"requested_ms": 120_000})
                    self.assertIsNone(bridge.active_seek)
                    bridge.Seeked.assert_not_called()

    def test_dex_failure_api_incompatibility_and_unconfirmed_seek_timeout(self):
        # 1. Unconfirmed seek timeout restores real position without emitting Seeked
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        seed_source_duration(bridge, duration_us=300_000_000)

        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)):
            with mock.patch.object(MODULE.time, "monotonic", return_value=100.0):
                bridge._apply_state(
                    make_state(raw_position_ms=20_000, updated_ms=100_000, poll_boot_ms=100_000, poll_mono=100.0)
                )
            with mock.patch.object(bridge, "_start_seek_request", return_value=True), mock.patch.object(
                MODULE.time, "monotonic", return_value=100.2
            ):
                bridge.SetPosition(bridge._track_id(), 180_000_000)
                req = bridge.active_seek
            with mock.patch.object(MODULE.time, "monotonic", return_value=100.4):
                bridge._finish_seek_dispatch(req, "dispatched", {"requested_ms": 180_000})

            # Confirmation deadline passes without Android moving to 180s
            with mock.patch.object(MODULE.time, "monotonic", return_value=104.0):
                bridge._apply_state(
                    make_state(raw_position_ms=20_000, updated_ms=100_000, poll_boot_ms=104_000, poll_mono=104.0)
                )
                self.assertIsNone(bridge.active_seek)
                self.assertEqual(int(bridge._position()), 24_000_000)
            bridge.Seeked.assert_not_called()

            # 2. DEX seek api_incompatible disables CanSeek without breaking playback or artwork
            with mock.patch.object(bridge, "_start_seek_request", return_value=True), mock.patch.object(
                MODULE.time, "monotonic", return_value=105.0
            ):
                bridge.SetPosition(bridge._track_id(), 150_000_000)
                req2 = bridge.active_seek
            with mock.patch.object(MODULE.time, "monotonic", return_value=105.2):
                bridge._finish_seek_dispatch(req2, "api_incompatible", None)
            self.assertEqual(bridge.seek_api_incompatible_serial, bridge.serial)
            self.assertIsNone(bridge.local_artwork_api_incompatible_serial)
            self.assertFalse(bridge._can_seek())
            self.assertIsNone(bridge.active_seek)
            # Restored immediately back to real confirmed position (~25.2s)
            with mock.patch.object(MODULE.time, "monotonic", return_value=105.2):
                self.assertEqual(int(bridge._position()), 25_200_000)

            # 3. DEX mismatch/timeout on seek worker restores confirmed position
            bridge.seek_api_incompatible_serial = None
            with mock.patch.object(bridge, "_start_seek_request", return_value=True), mock.patch.object(
                MODULE.time, "monotonic", return_value=106.0
            ):
                bridge.SetPosition(bridge._track_id(), 200_000_000)
                req3 = bridge.active_seek
            with mock.patch.object(MODULE.time, "monotonic", return_value=106.2):
                bridge._finish_seek_dispatch(req3, "dex_mismatch", None)
            self.assertIsNone(bridge.active_seek)
            with mock.patch.object(MODULE.time, "monotonic", return_value=106.2):
                self.assertEqual(int(bridge._position()), 26_200_000)

    def test_dbus_position_and_set_position_are_nonblocking(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        seed_source_duration(bridge, duration_us=300_000_000)

        gate = threading.Event()
        worker_started = threading.Event()

        def slow_seek_worker(req):
            worker_started.set()
            gate.wait(timeout=2.0)

        bridge._adb_shell = mock.Mock(side_effect=AssertionError("D-Bus handler must not run ADB synchronously"))
        bridge._run = mock.Mock(side_effect=AssertionError("D-Bus handler must not run subprocess synchronously"))

        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)):
            bridge._apply_state(make_state(raw_position_ms=30_000, poll_mono=time.monotonic()))
            bridge._seek_worker = slow_seek_worker

            t0 = time.monotonic()
            pos = bridge.Get(MODULE.PLAYER_IFACE, "Position")
            bridge.SetPosition(bridge._track_id(), 120_000_000)
            bridge.Seek(5_000_000)
            elapsed = time.monotonic() - t0

            self.assertIsInstance(pos, dbus.Int64)
            # Must stay well below AMC's 50ms call_sync timeout
            self.assertLess(elapsed, 0.04)
            self.assertTrue(worker_started.wait(timeout=1.0))
            gate.set()

    def test_seek_helper_command_encoding_and_media_id_stability_fallback(self):
        bridge = make_bridge()
        tag = "androidx.media3.session.id.com.apple.android.music"
        bridge.published_serial = bridge.serial
        bridge.published_session_tag = tag
        k1 = bridge._artwork_key("Track One", "Artist", "Album")
        k2 = bridge._artwork_key("Track Two", "Artist", "Album")
        ck1 = bridge._source_cache_key(bridge.serial, tag, k1)

        # Same MEDIA_ID across two distinct tracks marks MEDIA_ID unstable -> falls back to title/artist/album
        bridge._record_helper_metadata(bridge.serial, k1, {"duration_ms": 100_000, "media_id": "const-0"}, session_tag=tag)
        self.assertIsNone(bridge.media_id_unstable_serial)
        self.assertEqual(bridge.media_id_cache[ck1], "const-0")

        bridge._record_helper_metadata(bridge.serial, k2, {"duration_ms": 120_000, "media_id": "const-0"}, session_tag=tag)
        self.assertEqual(bridge.media_id_unstable_serial, bridge.serial)
        self.assertEqual(bridge.media_id_cache, {})

        # Verify _run_seek_helper uses bounded stdin (no track metadata in argv) and parses dispatched response
        captured = {}

        def fake_bounded(cmd, timeout=3.0, max_bytes=8192, stdin_bytes=None):
            captured["cmd"] = cmd
            captured["stdin_bytes"] = stdin_bytes
            resp = json.dumps({"status": "dispatched", "requested_ms": 60000}).encode("utf-8") + b"\n"
            return "ok", resp

        with mock.patch.object(MODULE.os.path, "isfile", return_value=True), mock.patch.object(
            bridge, "_run_bounded_bytes", side_effect=fake_bounded
        ):
            status, parsed = bridge._run_seek_helper(
                {
                    "serial": bridge.serial,
                    "session_tag": tag,
                    "target_us": 60_500_000,
                    "media_id": "id/42",
                    "title": "Песня 'Test'",
                    "artist": "Артист",
                    "album": "Альбом",
                }
            )
        self.assertEqual(status, "dispatched")
        self.assertEqual(parsed["requested_ms"], 60000)
        argv_joined = " ".join(captured["cmd"])
        self.assertIn("shell -T -e none", argv_joined)
        self.assertIn("--stdin", argv_joined)
        self.assertNotIn("id/42", argv_joined)
        self.assertNotIn("--title=", argv_joined)
        self.assertNotIn("--media-id=", argv_joined)
        stdin_text = captured["stdin_bytes"].decode("ascii")
        self.assertIn("mode=seek", stdin_text)
        self.assertIn("pos=60500", stdin_text)
        expected_b64 = base64.urlsafe_b64encode("Песня 'Test'".encode("utf-8")).decode("ascii")
        self.assertIn(f"title={expected_b64}", stdin_text)
        self.assertNotIn(expected_b64, argv_joined)

    def test_meta_and_seek_response_parsers_validate_strictly(self):
        self.assertEqual(Bridge._parse_meta_response(b'{"status":"ok","duration_ms":12345,"media_id":"m1","title":"T"}\n')[0], "ok")
        self.assertEqual(Bridge._parse_meta_response(b'{"status":"ok"}\nextra')[0], "malformed")
        self.assertEqual(Bridge._parse_meta_response(b'{"status":"api_incompatible"}\n')[0], "api_incompatible")
        self.assertEqual(Bridge._parse_seek_response(b'{"status":"dispatched","requested_ms":5000}\n')[0], "dispatched")
        self.assertEqual(Bridge._parse_seek_response(b'{"status":"dispatched","requested_ms":-1}\n')[0], "malformed")
        self.assertEqual(Bridge._parse_seek_response(b'{"status":"dispatched","requested_ms":true}\n')[0], "malformed")
        self.assertEqual(Bridge._parse_seek_response(b'{"status":"stale_track"}\n')[0], "stale_track")
        self.assertEqual(Bridge._parse_seek_response(b'{"status":"seek_unsupported"}\n')[0], "seek_unsupported")
        self.assertEqual(Bridge._parse_seek_response(b'{"status":"api_incompatible"}\n')[0], "api_incompatible")

    def test_paused_seek_confirmation_and_seek_worker_stale_guard(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        seed_source_duration(bridge, duration_us=300_000_000)

        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)):
            with mock.patch.object(MODULE.time, "monotonic", return_value=200.0):
                bridge._apply_state(
                    make_state(
                        status="Paused",
                        state_code=MODULE.PLAYBACK_STATE_PAUSED,
                        raw_position_ms=61_000,
                        speed=0.0,
                        updated_ms=200_000,
                        poll_boot_ms=200_500,
                        poll_mono=200.0,
                    )
                )
            with mock.patch.object(bridge, "_start_seek_request", return_value=True), mock.patch.object(
                MODULE.time, "monotonic", return_value=200.2
            ):
                bridge.SetPosition(bridge._track_id(), 180_000_000)
                req = bridge.active_seek
            with mock.patch.object(MODULE.time, "monotonic", return_value=200.4):
                bridge._finish_seek_dispatch(req, "dispatched", {"requested_ms": 180_000})
            bridge.Seeked.assert_not_called()

            with mock.patch.object(MODULE.time, "monotonic", return_value=201.0):
                bridge._apply_state(
                    make_state(
                        status="Paused",
                        state_code=MODULE.PLAYBACK_STATE_PAUSED,
                        raw_position_ms=180_000,
                        speed=0.0,
                        updated_ms=200_500,
                        poll_boot_ms=201_000,
                        poll_mono=201.0,
                    )
                )
            self.assertIsNone(bridge.active_seek)
            bridge.Seeked.assert_called_once_with(dbus.Int64(180_000_000))
            with mock.patch.object(MODULE.time, "monotonic", return_value=205.0):
                self.assertEqual(int(bridge._position()), 180_000_000)

            # _seek_worker discards result when generation changes before helper finishes
            bridge._ensure_remote_dex = mock.Mock(return_value="ok")
            with mock.patch.object(bridge, "_start_seek_request", return_value=True):
                bridge.SetPosition(bridge._track_id(), 90_000_000)
                worker_req = bridge.active_seek

            def helper_mid_change(_req):
                bridge.local_artwork_generation += 1
                return "dispatched", {"requested_ms": 90_000}

            bridge._run_seek_helper = helper_mid_change
            with mock.patch.object(MODULE.GLib, "idle_add") as idle:
                bridge._seek_worker(worker_req)
            self.assertEqual(idle.call_args.args[2], "stale")

    def test_meta_worker_updates_duration_and_artwork_no_artwork_reuses_duration(self):
        bridge = make_bridge()
        bridge._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge._maybe_schedule_meta = mock.Mock(return_value=False)
        with mock.patch.object(MODULE.time, "monotonic", return_value=50.0):
            bridge._apply_state(make_state(raw_position_ms=10_000, poll_mono=50.0))

        # 1. _meta_worker fetches duration and publishes Metadata + CanSeek via PropertiesChanged
        key = bridge._artwork_key("Runaway", "Kanye West", "MBDTF")
        meta_req = {
            "generation": bridge.local_artwork_generation,
            "serial": bridge.serial,
            "description": bridge.description,
            "title": bridge.title,
            "artist": bridge.artist,
            "album": bridge.album,
            "key": key,
            "session_tag": bridge.session_tag,
        }
        bridge._ensure_remote_dex = mock.Mock(return_value="ok")
        bridge._run_meta_helper = mock.Mock(
            return_value=(
                "ok",
                {
                    "title": "Runaway",
                    "artist": "Kanye West",
                    "album": "MBDTF",
                    "media_id": "id-99",
                    "duration_ms": 400_000,
                },
            )
        )
        callbacks = []
        with mock.patch.object(bridge, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)), mock.patch.object(
            MODULE.GLib, "idle_add", side_effect=lambda cb, *a: callbacks.append((cb, a))
        ):
            bridge._meta_worker(meta_req)
            self.assertEqual(len(callbacks), 1)
            cb, args = callbacks.pop()
            cb(*args)
            self.assertEqual(bridge.duration_us, 400_000_000)
            self.assertEqual(bridge.track_media_id, "id-99")
            self.assertTrue(bridge._can_seek())
            last_changed = bridge.PropertiesChanged.call_args.args[1]
            self.assertIn("Metadata", last_changed)
            self.assertEqual(bool(last_changed["CanSeek"]), True)

        # 2. Artwork helper returning no_artwork still populates duration_ms without extra meta call
        bridge2 = make_bridge()
        bridge2._maybe_schedule_local_artwork = mock.Mock(return_value=False)
        bridge2._maybe_schedule_meta = mock.Mock(return_value=False)
        with mock.patch.object(MODULE.time, "monotonic", return_value=60.0):
            bridge2._apply_state(make_state(raw_position_ms=10_000, poll_mono=60.0))
        art_req = {
            "generation": bridge2.local_artwork_generation,
            "serial": bridge2.serial,
            "description": bridge2.description,
            "title": bridge2.title,
            "artist": bridge2.artist,
            "album": bridge2.album,
            "key": key,
            "session_tag": bridge2.session_tag,
        }
        bridge2._ensure_remote_dex = mock.Mock(return_value="ok")
        bridge2._run_local_artwork_helper = mock.Mock(
            return_value=(
                "no_artwork",
                {
                    "status": "no_artwork",
                    "title": "Runaway",
                    "artist": "Kanye West",
                    "album": "MBDTF",
                    "media_id": "id-noart",
                    "duration_ms": 321_000,
                },
            )
        )
        callbacks2 = []
        with mock.patch.object(bridge2, "_local_dex_info", return_value=(Path("/tmp/d.dex"), "a" * 64)), mock.patch.object(
            MODULE.GLib, "idle_add", side_effect=lambda cb, *a: callbacks2.append((cb, a))
        ):
            bridge2._local_artwork_worker(art_req)
            cb, args = callbacks2.pop()
            cb(*args)
            self.assertEqual(bridge2.duration_us, 321_000_000)
            self.assertEqual(bridge2.track_media_id, "id-noart")
            self.assertTrue(bridge2._can_seek())


if __name__ == "__main__":
    unittest.main()
