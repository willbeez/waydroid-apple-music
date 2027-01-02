import contextlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "waydroid_resources", ROOT / "scripts" / "waydroid_resources.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)


class FakeBackend:
    """In-memory fake WaydroidBackend for deterministic offline testing."""

    def __init__(
        self,
        *,
        props: dict[str, str | None] | None = None,
        display_scale: float | None = 1.5,
        wm_size: str = "Physical size: 3840x1956",
        max_cached: str | None = None,
        packages: dict[str, str] | None = None,
        session_running: bool = True,
    ) -> None:
        self.props: dict[str, str | None] = dict(props or {})
        self.display_scale = display_scale
        self.wm_size = wm_size
        self.max_cached = max_cached
        self.packages: dict[str, str] = dict(packages or {})
        self.session_running = session_running
        self.calls: list[tuple] = []

    def waydroid_session_running(self) -> bool:
        return self.session_running

    def get_waydroid_prop(self, name: str) -> str | None:
        return self.props.get(name)

    def set_waydroid_prop(self, name: str, value: str | None) -> None:
        self.calls.append(("set_prop", name, value))
        self.props[name] = value

    def get_display_scale(self) -> float | None:
        return self.display_scale

    def get_wm_size(self) -> str | None:
        return self.wm_size

    def get_max_cached_processes(self) -> str | None:
        return self.max_cached

    def set_max_cached_processes(self, value: str | None) -> None:
        self.calls.append(("set_max_cached", value))
        self.max_cached = value

    def get_activity_manager_cached_summary(self) -> dict[str, str]:
        cur = self.max_cached or "32"
        return {
            "CUR_MAX_CACHED_PROCESSES": cur,
            "CUR_MAX_EMPTY_PROCESSES": str(int(cur) // 2),
        }

    def get_package_state(self, package: str) -> str:
        return self.packages.get(package, "ABSENT")

    def set_package_state(self, package: str, target_state: str) -> None:
        if package in MODULE.PROTECTED_PACKAGES:
            raise ValueError(f"Refusing to modify protected package: {package}")
        self.calls.append(("set_pkg", package, target_state))
        self.packages[package] = target_state


class WaydroidResourcesTests(unittest.TestCase):
    def test_parse_resolution_presets_and_custom(self):
        self.assertEqual(MODULE.parse_resolution("system"), ("system", None))
        self.assertEqual(MODULE.parse_resolution("1280x720"), ("1280x720", (1280, 720)))
        self.assertEqual(MODULE.parse_resolution("1600x900"), ("1600x900", (1600, 900)))
        self.assertEqual(MODULE.parse_resolution("1920x1080"), ("1920x1080", (1920, 1080)))
        self.assertEqual(MODULE.parse_resolution("1440X900"), ("1440x900", (1440, 900)))
        with self.assertRaises(ValueError):
            MODULE.parse_resolution("320x200")
        with self.assertRaises(ValueError):
            MODULE.parse_resolution("bad-value")

    def test_wayland_effective_resolution(self):
        self.assertEqual(MODULE.effective_resolution(1280, 720, 1.5), (1920, 1080))
        self.assertEqual(MODULE.effective_resolution(1600, 900, 1.5), (2400, 1350))
        self.assertIsNone(MODULE.effective_resolution(1280, 720, None))

    def test_parse_dumpsys_package_states(self):
        for code, expected in (
            (0, "DEFAULT"),
            (1, "ENABLED"),
            (2, "DISABLED"),
            (3, "DISABLED_USER"),
            (4, "DISABLED_UNTIL_USED"),
        ):
            out = f"  User 0: ceDataInode=1 installed=true enabled={code} instant=false\n"
            self.assertEqual(MODULE.parse_dumpsys_package_state(out), expected)
        with self.assertRaises(ValueError):
            MODULE.parse_dumpsys_package_state("")
        # User 10 only (no User 0) MUST raise ValueError, never fall back to another user!
        with self.assertRaises(ValueError):
            MODULE.parse_dumpsys_package_state(
                "  User 10: ceDataInode=2 installed=true enabled=1\n"
            )
        self.assertEqual(
            MODULE.parse_dumpsys_package_state("Unable to find package: foo"), "ABSENT"
        )

    def test_protected_packages_rejected(self):
        for pkg in (
            "com.google.android.gms",
            "com.google.android.gsf",
            "com.android.vending",
            "com.apple.android.music",
        ):
            with self.assertRaises(ValueError):
                MODULE.validate_package_selection([pkg])
        with self.assertRaises(ValueError):
            MODULE.validate_package_selection(["com.example.unknown"])

    def test_apply_reapply_preserves_original_and_restores_exact_states(self):
        backend = FakeBackend(
            props={
                "persist.waydroid.width": None,
                "persist.waydroid.height": None,
            },
            display_scale=1.5,
            max_cached=None,
            packages={
                "com.google.android.googlequicksearchbox": "DEFAULT",
                "com.google.android.apps.messaging": "ENABLED",
                "com.google.android.ims": "DISABLED",
                "com.google.android.syncadapters.calendar": "DISABLED_USER",
                "com.google.android.projection.gearhead": "ABSENT",
                "com.stevesoltys.seedvault": "DEFAULT",
                "com.google.android.tts": "DEFAULT",
            },
        )
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "resources.json"

            # First apply: 1600x900, max_cached=8, all 7 optional packages
            r1 = MODULE.apply_optimizations(
                backend,
                state_path,
                resolution="1600x900",
                max_cached_processes="8",
                disable_packages=MODULE.OPTIONAL_PACKAGES,
            )
            self.assertTrue(r1["changed"])
            self.assertTrue(r1["restart_recommended"])
            self.assertEqual(r1["resolution"]["effective_physical"], "2400x1350")
            self.assertTrue(any("1.5x" in w for w in r1["warnings"]))
            self.assertEqual(backend.props["persist.waydroid.width"], "1600")
            self.assertEqual(backend.props["persist.waydroid.height"], "900")
            self.assertEqual(backend.max_cached, "8")
            self.assertEqual(
                r1["packages"]["com.google.android.projection.gearhead"]["status"],
                "skipped_absent",
            )
            self.assertEqual(
                r1["packages"]["com.google.android.ims"]["status"],
                "already_disabled",
            )
            self.assertEqual(
                backend.packages["com.google.android.googlequicksearchbox"],
                "DISABLED_USER",
            )
            self.assertEqual(
                backend.packages["com.google.android.apps.messaging"],
                "DISABLED_USER",
            )
            # Already-disabled package keeps DISABLED (not overwritten to DISABLED_USER)
            self.assertEqual(backend.packages["com.google.android.ims"], "DISABLED")

            # Second apply with new targets: must NOT overwrite original values
            r2 = MODULE.apply_optimizations(
                backend,
                state_path,
                resolution="1280x720",
                max_cached_processes="4",
                disable_packages=MODULE.OPTIONAL_PACKAGES,
            )
            self.assertEqual(r2["resolution"]["effective_physical"], "1920x1080")
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertFalse(saved["resolution"]["persist.waydroid.width"]["original"]["present"])
            self.assertIsNone(saved["resolution"]["persist.waydroid.width"]["original"]["value"])
            self.assertEqual(saved["resolution"]["persist.waydroid.width"]["applied"]["value"], "1280")
            self.assertFalse(saved["activity_manager"]["max_cached_processes"]["original"]["present"])
            self.assertEqual(saved["activity_manager"]["max_cached_processes"]["applied"]["value"], "4")
            self.assertEqual(
                saved["packages"]["com.google.android.googlequicksearchbox"]["original"]["state"],
                "DEFAULT",
            )
            self.assertEqual(
                saved["packages"]["com.google.android.apps.messaging"]["original"]["state"],
                "ENABLED",
            )
            self.assertEqual(
                saved["packages"]["com.google.android.ims"]["original"]["state"],
                "DISABLED",
            )
            self.assertEqual(
                saved["packages"]["com.google.android.syncadapters.calendar"]["original"]["state"],
                "DISABLED_USER",
            )
            self.assertEqual(
                saved["packages"]["com.google.android.projection.gearhead"]["original"]["state"],
                "ABSENT",
            )

            # Third apply with identical values is a no-op (idempotent)
            calls_before = len(backend.calls)
            r3 = MODULE.apply_optimizations(
                backend,
                state_path,
                resolution="1280x720",
                max_cached_processes="4",
                disable_packages=MODULE.OPTIONAL_PACKAGES,
            )
            self.assertFalse(r3["changed"])
            self.assertEqual(len(backend.calls), calls_before)

            # Restore restores every exact original state
            rest = MODULE.restore_optimizations(backend, state_path)
            self.assertTrue(rest["found"])
            self.assertEqual(rest["skipped_user_changed"], [])
            self.assertTrue(rest["restart_recommended"])
            self.assertIsNone(backend.props["persist.waydroid.width"])
            self.assertIsNone(backend.props["persist.waydroid.height"])
            self.assertIsNone(backend.max_cached)
            self.assertEqual(
                backend.packages["com.google.android.googlequicksearchbox"], "DEFAULT"
            )
            self.assertEqual(
                backend.packages["com.google.android.apps.messaging"], "ENABLED"
            )
            self.assertEqual(backend.packages["com.google.android.ims"], "DISABLED")
            self.assertEqual(
                backend.packages["com.google.android.syncadapters.calendar"],
                "DISABLED_USER",
            )
            self.assertFalse(state_path.exists())

    def test_restore_leaves_user_modified_values_alone(self):
        backend = FakeBackend(
            props={"persist.waydroid.width": "1920", "persist.waydroid.height": "1080"},
            max_cached="16",
            packages={"com.google.android.tts": "DEFAULT"},
        )
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "resources.json"
            MODULE.apply_optimizations(
                backend,
                state_path,
                resolution="1280x720",
                max_cached_processes="8",
                disable_packages=["com.google.android.tts"],
            )
            # Simulate user changing width and re-enabling tts manually
            backend.props["persist.waydroid.width"] = "1600"
            backend.packages["com.google.android.tts"] = "ENABLED"

            rest = MODULE.restore_optimizations(backend, state_path)
            self.assertIn("persist.waydroid.width", rest["skipped_user_changed"])
            self.assertIn("com.google.android.tts", rest["skipped_user_changed"])
            # Unmodified settings are restored to original non-null values
            self.assertEqual(backend.props["persist.waydroid.height"], "1080")
            self.assertEqual(backend.max_cached, "16")
            # User-modified settings remain untouched
            self.assertEqual(backend.props["persist.waydroid.width"], "1600")
            self.assertEqual(backend.packages["com.google.android.tts"], "ENABLED")
            # State file is kept because skipped entries remain
            self.assertTrue(state_path.exists())

    def test_parse_cgroup_memory_and_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cg = base / "cg"
            cg.mkdir()
            (cg / "memory.current").write_text("1913344000\n", encoding="utf-8")
            (cg / "memory.peak").write_text("2100000000\n", encoding="utf-8")
            (cg / "memory.swap.current").write_text("0\n", encoding="utf-8")
            (cg / "memory.stat").write_text(
                "anon 792616960\n"
                "file 1004642304\n"
                "file_mapped 614256640\n"
                "shmem 9633792\n"
                "kernel 115134464\n"
                "slab_reclaimable 27204176\n",
                encoding="utf-8",
            )
            (cg / "dmem.current").write_text("drm/0000:06:00.0/vram 440819712\n", encoding="utf-8")
            (cg / "dmem.peak").write_text("drm/0000:06:00.0/vram 1168424960\n", encoding="utf-8")

            backend = FakeBackend(
                props={"persist.waydroid.width": "1280", "persist.waydroid.height": "720"},
                display_scale=1.5,
                max_cached="8",
                packages={p: "DEFAULT" for p in MODULE.OPTIONAL_PACKAGES},
            )
            info = MODULE.collect_status(backend, base / "missing.json", cgroup_dir=cg)
            self.assertTrue(info["session_running"])
            self.assertEqual(info["resolution"]["effective_physical"], "1920x1080")
            self.assertEqual(info["memory"]["dmem_vram_current_bytes"], 440819712)
            text = MODULE.format_status_text(info)
            self.assertIn("NOT exact physical RAM", text)
            self.assertIn("effective ~1920x1080", text)

    def test_validate_state_rejects_protected_package_tampering(self):
        bad_state = {
            "version": 1,
            "resolution": {},
            "activity_manager": {},
            "packages": {
                "com.google.android.gms": {
                    "original": {"state": "DEFAULT"},
                    "applied": {"state": "DISABLED_USER"},
                }
            },
        }
        with self.assertRaises(ValueError):
            MODULE.validate_state(bad_state)

    def test_b10_absent_to_enabled_partial_restore_retry_timeout_and_stopped_checks(self):
        pkg = MODULE.OPTIONAL_PACKAGES[0]

        # 1. Absent -> appears as ENABLED -> reapply snapshots ENABLED -> restore re-enables it!
        backend = FakeBackend(packages={pkg: "ABSENT"})
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "resources.json"
            MODULE.apply_optimizations(backend, state_path, disable_packages=[pkg])
            backend.packages[pkg] = "ENABLED"
            MODULE.apply_optimizations(backend, state_path, disable_packages=[pkg])
            self.assertEqual(backend.packages[pkg], "DISABLED_USER")
            rest = MODULE.restore_optimizations(backend, state_path)
            self.assertEqual(backend.packages[pkg], "ENABLED")
            self.assertEqual(rest["skipped_user_changed"], [])
            self.assertFalse(state_path.exists())

        # 2. Partial restore failure persists progress & retry treats already-original as resolved
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "resources.json"
            backend2 = FakeBackend(
                props={"persist.waydroid.width": None, "persist.waydroid.height": None},
                max_cached=None,
                packages={pkg: "DEFAULT"},
            )
            MODULE.apply_optimizations(
                backend2,
                state_path,
                resolution="1280x720",
                max_cached_processes="8",
                disable_packages=[pkg],
            )
            orig_set_mc = backend2.set_max_cached_processes
            fail_once = [True]

            def flaky_set_mc(val):
                if fail_once[0]:
                    fail_once[0] = False
                    raise RuntimeError("simulated mid-restore disconnect")
                orig_set_mc(val)

            backend2.set_max_cached_processes = flaky_set_mc
            with self.assertRaises(RuntimeError):
                MODULE.restore_optimizations(backend2, state_path)
            # Resolution props were already restored AND persisted out of state!
            saved_mid = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_mid["resolution"], {})
            self.assertIn("max_cached_processes", saved_mid["activity_manager"])

            # Retry converges completely with zero false skipped_user_changed!
            rest2 = MODULE.restore_optimizations(backend2, state_path)
            self.assertEqual(rest2["skipped_user_changed"], [])
            self.assertFalse(state_path.exists())
            self.assertIsNone(backend2.max_cached)
            self.assertEqual(backend2.packages[pkg], "DEFAULT")

        # 3. Stopped session refuses restore AND makes status --check return non-zero (3)
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "resources.json"
            backend3 = FakeBackend(max_cached=None)
            MODULE.apply_optimizations(backend3, state_path, max_cached_processes="8")
            backend3.session_running = False
            with self.assertRaises(RuntimeError):
                MODULE.restore_optimizations(backend3, state_path)
            self.assertTrue(state_path.is_file())

        # 4. pm path timeout is UNAVAILABLE (raises RuntimeError), NOT ABSENT
        def timeout_runner(cmd: list[str], _t: float) -> MODULE.CommandResult:
            if cmd[1:] == ["status"]:
                return MODULE.CommandResult(0, "Session:\tRUNNING\nIP address:\t192.168.240.112\n")
            if "get-state" in cmd:
                return MODULE.CommandResult(0, "device\n")
            if "pm" in cmd:
                return MODULE.CommandResult(124, "", "Command timed out")
            return MODULE.CommandResult(0, "")

        with tempfile.TemporaryDirectory() as tmp:
            leases = Path(tmp) / "leases"
            leases.write_text("100 aa:bb 192.168.240.112 WayDroid 01\n", encoding="utf-8")
            real_b = MODULE.WaydroidBackend(adb_bin="adb", leases_file=leases, runner=timeout_runner)
            with self.assertRaises(RuntimeError):
                real_b.get_package_state(pkg)

    def test_n1_interrupted_apply_journals_pending_target_status_no_crash_and_restores_without_force(self):
        pkg = MODULE.OPTIONAL_PACKAGES[0]

        # 1. max_cached_processes mutates Android then fails readback -> pending recorded,
        #    collect_status() reports mismatch without TypeError, restore() reverts without --force
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "resources.json"
            backend = FakeBackend(max_cached=None)
            orig_set_mc = backend.set_max_cached_processes

            def mutate_mc_then_fail(val):
                backend.max_cached = val
                raise RuntimeError("simulated readback timeout")

            backend.set_max_cached_processes = mutate_mc_then_fail
            with self.assertRaises(RuntimeError):
                MODULE.apply_optimizations(backend, state_path, max_cached_processes="8")

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(
                saved["activity_manager"]["max_cached_processes"]["pending"],
                {"present": True, "value": "8"},
            )
            self.assertIsNone(saved["activity_manager"]["max_cached_processes"]["applied"])

            status = MODULE.collect_status(backend, state_path)
            self.assertTrue(any("incomplete apply" in m for m in status["mismatches"]), status["mismatches"])

            backend.set_max_cached_processes = orig_set_mc
            rest = MODULE.restore_optimizations(backend, state_path)
            self.assertEqual(rest["skipped_user_changed"], [])
            self.assertEqual(rest["restored"], ["activity_manager.max_cached_processes"])
            self.assertIsNone(backend.max_cached)
            self.assertFalse(state_path.exists())

        # 2. Package disable mutates Android then fails readback -> restore() re-enables without --force;
        #    external change to a different value is STILL preserved!
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "resources.json"
            backend2 = FakeBackend(
                props={"persist.waydroid.width": None, "persist.waydroid.height": None},
                packages={pkg: "DEFAULT"},
            )
            orig_set_pkg = backend2.set_package_state

            def mutate_pkg_then_fail(p, st):
                backend2.packages[p] = st
                raise RuntimeError("simulated package readback failure")

            backend2.set_package_state = mutate_pkg_then_fail
            with self.assertRaises(RuntimeError):
                MODULE.apply_optimizations(backend2, state_path, disable_packages=[pkg])

            status2 = MODULE.collect_status(backend2, state_path)
            self.assertTrue(any(pkg in m and "incomplete apply" in m for m in status2["mismatches"]))

            # External edit to a different state (DISABLED_UNTIL_USED) must be preserved
            backend2.set_package_state = orig_set_pkg
            backend2.packages[pkg] = "DISABLED_UNTIL_USED"
            rest_ext = MODULE.restore_optimizations(backend2, state_path)
            self.assertEqual(rest_ext["skipped_user_changed"], [pkg])
            self.assertEqual(backend2.packages[pkg], "DISABLED_UNTIL_USED")

            # When live state matches our pending target (DISABLED_USER), restore reverts cleanly
            backend2.packages[pkg] = "DISABLED_USER"
            rest_ok = MODULE.restore_optimizations(backend2, state_path)
            self.assertEqual(rest_ok["skipped_user_changed"], [])
            self.assertEqual(backend2.packages[pkg], "DEFAULT")
            self.assertFalse(state_path.exists())

        # 3. Resolution prop mutates Android then fails readback -> restore() reverts without --force
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "resources.json"
            backend3 = FakeBackend(
                props={"persist.waydroid.width": None, "persist.waydroid.height": None},
            )
            orig_set_prop = backend3.set_waydroid_prop

            def mutate_prop_then_fail(name, val):
                backend3.props[name] = val
                raise RuntimeError("simulated prop readback timeout")

            backend3.set_waydroid_prop = mutate_prop_then_fail
            with self.assertRaises(RuntimeError):
                MODULE.apply_optimizations(backend3, state_path, resolution="1280x720")

            backend3.set_waydroid_prop = orig_set_prop
            rest3 = MODULE.restore_optimizations(backend3, state_path)
            self.assertEqual(rest3["skipped_user_changed"], [])
            self.assertIsNone(backend3.props["persist.waydroid.width"])
            self.assertFalse(state_path.exists())

        # 4. Legacy/damaged state with applied=None and no pending key does not crash collect_status
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "resources.json"
            state_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "resolution": {},
                        "activity_manager": {
                            "max_cached_processes": {
                                "original": {"present": False, "value": None},
                                "applied": None,
                            }
                        },
                        "packages": {},
                    }
                ),
                encoding="utf-8",
            )
            backend4 = FakeBackend(max_cached="8")
            st4 = MODULE.collect_status(backend4, state_path)
            self.assertTrue(any("incomplete saved state" in m for m in st4["mismatches"]))

    def test_n1_interrupted_apply_retry_clears_pending_passes_status_and_restores_without_force(self):
        pkg = MODULE.OPTIONAL_PACKAGES[0]

        # 1. Package disable: interrupted after Android mutation -> retry sees live DISABLED_USER,
        #    commits applied, clears pending, status --check passes, and restore reverts without --force.
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "resources.json"
            backend = FakeBackend(packages={pkg: "DEFAULT"})
            orig_set_pkg = backend.set_package_state

            def interrupt_pkg(p, st):
                backend.packages[p] = st
                raise RuntimeError("simulated package readback failure")

            backend.set_package_state = interrupt_pkg
            with self.assertRaises(RuntimeError):
                MODULE.apply_optimizations(backend, state_path, disable_packages=[pkg])

            st_interrupted = MODULE.collect_status(backend, state_path)
            self.assertTrue(
                any(pkg in m and "incomplete apply" in m for m in st_interrupted["mismatches"]),
                st_interrupted["mismatches"],
            )

            # Successful retry after readback recovers
            backend.set_package_state = orig_set_pkg
            retry = MODULE.apply_optimizations(backend, state_path, disable_packages=[pkg])
            self.assertEqual(retry["packages"][pkg]["status"], "already_disabled")
            self.assertEqual(retry["packages"][pkg]["original"], "DEFAULT")

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            entry = saved["packages"][pkg]
            self.assertNotIn("pending", entry)
            self.assertEqual(entry["applied"], {"state": "DISABLED_USER"})
            self.assertEqual(entry["original"], {"state": "DEFAULT"})

            with (
                mock.patch.object(MODULE, "WaydroidBackend", return_value=backend),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                rc = MODULE.main(["--state", str(state_path), "status", "--check"])
            self.assertEqual(rc, 0)

            # Subsequent restore without --force reverts to DEFAULT and removes state file
            rest = MODULE.restore_optimizations(backend, state_path)
            self.assertEqual(rest["skipped_user_changed"], [])
            self.assertEqual(rest["restored"], [pkg])
            self.assertEqual(backend.packages[pkg], "DEFAULT")
            self.assertFalse(state_path.exists())

        # 2. Resolution & max_cached_processes: interrupted apply -> retry -> status --check -> restore
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "resources.json"
            backend = FakeBackend(
                props={"persist.waydroid.width": None, "persist.waydroid.height": None},
                max_cached=None,
            )
            orig_set_prop = backend.set_waydroid_prop
            orig_set_mc = backend.set_max_cached_processes

            def interrupt_prop(name, val):
                backend.props[name] = val
                raise RuntimeError("simulated prop readback timeout")

            backend.set_waydroid_prop = interrupt_prop
            with self.assertRaises(RuntimeError):
                MODULE.apply_optimizations(
                    backend, state_path, resolution="1280x720", max_cached_processes="8"
                )

            backend.set_waydroid_prop = orig_set_prop

            def interrupt_mc(val):
                backend.max_cached = val
                raise RuntimeError("simulated mc readback timeout")

            backend.set_max_cached_processes = interrupt_mc
            with self.assertRaises(RuntimeError):
                MODULE.apply_optimizations(
                    backend, state_path, resolution="1280x720", max_cached_processes="8"
                )

            # Retry completes both cleanly
            backend.set_max_cached_processes = orig_set_mc
            MODULE.apply_optimizations(
                backend, state_path, resolution="1280x720", max_cached_processes="8"
            )
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            for prop in ("persist.waydroid.width", "persist.waydroid.height"):
                self.assertNotIn("pending", saved["resolution"][prop])
                self.assertIsNotNone(saved["resolution"][prop]["applied"])
            self.assertNotIn("pending", saved["activity_manager"]["max_cached_processes"])
            self.assertEqual(
                saved["activity_manager"]["max_cached_processes"]["applied"],
                {"present": True, "value": "8"},
            )

            with (
                mock.patch.object(MODULE, "WaydroidBackend", return_value=backend),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                rc = MODULE.main(["--state", str(state_path), "status", "--check"])
            self.assertEqual(rc, 0)

            rest = MODULE.restore_optimizations(backend, state_path)
            self.assertEqual(rest["skipped_user_changed"], [])
            self.assertIsNone(backend.props["persist.waydroid.width"])
            self.assertIsNone(backend.props["persist.waydroid.height"])
            self.assertIsNone(backend.max_cached)
            self.assertFalse(state_path.exists())


if __name__ == "__main__":
    unittest.main()
