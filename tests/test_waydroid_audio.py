import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

SPEC = importlib.util.spec_from_file_location(
    "waydroid_audio", SCRIPTS_DIR / "waydroid_audio.py"
)
AUDIO = importlib.util.module_from_spec(SPEC)
sys.modules["waydroid_audio"] = AUDIO
SPEC.loader.exec_module(AUDIO)

import patch_waydroid_hires as patcher  # noqa: E402


SYNTHETIC_SOURCES = {
    patcher.LIB32_PATH: b"synthetic-32-stock-payload",
    patcher.LIB64_PATH: b"synthetic-64-stock-payload",
    patcher.POLICY_PATH: b"synthetic-policy-stock-payload",
}
SYNTHETIC_OUTPUTS = {
    AUDIO.MODE_PCM32_48: {
        patcher.LIB32_PATH: b"synthetic-32-pcm32-48-payload",
        patcher.LIB64_PATH: b"synthetic-64-pcm32-48-payload",
        patcher.POLICY_PATH: b"synthetic-policy-pcm32-48-payload",
    },
    AUDIO.MODE_FIXED_192: {
        patcher.LIB32_PATH: b"synthetic-32-fixed-192-payload",
        patcher.LIB64_PATH: b"synthetic-64-fixed-192-payload",
        patcher.POLICY_PATH: b"synthetic-policy-fixed-192-payload",
    },
}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakeSystemOps(AUDIO.SystemOps):
    def __init__(
        self,
        paths: AUDIO.AudioPaths,
        *,
        mounted: bool = False,
        stuck_mounted: bool = False,
        container_active: bool = True,
    ) -> None:
        super().__init__(paths)
        self.mounted = mounted
        self.stuck_mounted = stuck_mounted
        self.container_active = container_active
        self.stop_calls = 0
        self.start_calls = 0
        self.restorecon_paths: list[Path] = []

    def is_rootfs_mounted(self) -> bool:
        return self.mounted

    def is_container_active(self) -> bool:
        return self.container_active

    def stop_waydroid(self) -> None:
        self.stop_calls += 1
        if not self.stuck_mounted:
            self.mounted = False
            self.container_active = False

    def start_container(self) -> None:
        self.start_calls += 1
        self.container_active = True

    def selinux_enforcing_or_enabled(self) -> bool:
        return False

    def restorecon(self, path: Path) -> None:
        self.restorecon_paths.append(path)

    def verify_selinux_label(self, path: Path) -> None:
        return


class WaydroidAudioTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.paths = AUDIO.AudioPaths.from_root(self.root)
        self.paths.waydroid_dir.mkdir(parents=True)
        (self.paths.waydroid_dir / "images").mkdir(parents=True)
        self.paths.overlay_vendor_dir.mkdir(parents=True)
        self.paths.overlay_rw_vendor_dir.mkdir(parents=True)
        self.paths.rootfs_vendor_dir.mkdir(parents=True)
        self.paths.vendor_image.write_bytes(b"fake-vendor-image-v1")
        self.paths.system_image.write_bytes(b"fake-system-image-v1")
        self.write_cfg(
            "# Header comment\n"
            "[waydroid]\n"
            "arch = x86_64\n"
            "system_datetime = 1000\n"
            "vendor_datetime = 2000\n"
            "mount_overlays = True\n"
            "\n"
            "[properties]\n"
        )
        self.vendor_supported = True
        self.vendor_profile = "synthetic-profile-v1"
        self.vendor_sources = dict(SYNTHETIC_SOURCES)
        self.vendor_outputs = {
            mode: dict(files) for mode, files in SYNTHETIC_OUTPUTS.items()
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write_cfg(self, content: str) -> None:
        self.paths.config_path.write_text(content, encoding="utf-8")

    def fake_inspector(self, vendor_image: Path) -> dict[str, object]:
        return {
            "vendor_image": str(vendor_image),
            "supported": self.vendor_supported,
            "profile": self.vendor_profile if self.vendor_supported else None,
            "source_sha256": {rel: sha(data) for rel, data in self.vendor_sources.items()},
            "reason": None if self.vendor_supported else "Unsupported test image",
        }

    def fake_builder(
        self, vendor_image: Path, output: Path, mode: str
    ) -> dict[str, dict[str, str]]:
        if not self.vendor_supported:
            raise ValueError("Unsupported test image")
        manifest = {}
        for rel, payload in self.vendor_outputs[mode].items():
            dest = output / "vendor" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(payload)
            dest.chmod(0o644)
            manifest[rel] = {
                "mode": mode,
                "profile": self.vendor_profile,
                "source_sha256": sha(self.vendor_sources[rel]),
                "sha256": sha(payload),
            }
        return manifest

    def make_manager(
        self,
        *,
        ops: FakeSystemOps | None = None,
        fault_hook=None,
    ) -> tuple[AUDIO.WaydroidAudioManager, FakeSystemOps]:
        fake_ops = ops or FakeSystemOps(self.paths)
        mgr = AUDIO.WaydroidAudioManager(
            paths=self.paths,
            ops=fake_ops,
            expected_owner_uid=os.geteuid(),
            require_root=False,
            fault_hook=fault_hook,
            vendor_builder=self.fake_builder,
            vendor_inspector=self.fake_inspector,
        )
        return mgr, fake_ops

    def test_stock_to_pcm32_repeat_switch_192_and_back_to_stock(self):
        mgr, ops = self.make_manager()
        cfg_before = self.paths.config_path.read_text(encoding="utf-8")

        st0 = mgr.status()
        self.assertEqual(st0["classification"], "clean_stock")
        self.assertEqual(st0["mode"], AUDIO.MODE_STOCK)

        # Stock -> pcm32-48
        r1 = mgr.apply(AUDIO.MODE_PCM32_48)
        self.assertTrue(r1["changed"])
        self.assertEqual(r1["mode"], AUDIO.MODE_PCM32_48)
        self.assertEqual(ops.stop_calls, 1)
        self.assertEqual(ops.start_calls, 1)
        self.assertEqual(self.paths.config_path.read_text(encoding="utf-8"), cfg_before)
        for rel, payload in SYNTHETIC_OUTPUTS[AUDIO.MODE_PCM32_48].items():
            target = self.paths.overlay_target(rel)
            self.assertEqual(target.read_bytes(), payload)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o644)

        # Repeat pcm32-48 is an idempotent no-op
        r2 = mgr.apply(AUDIO.MODE_PCM32_48)
        self.assertFalse(r2["changed"])
        self.assertEqual(ops.stop_calls, 1)

        # Switch pcm32-48 -> fixed-192
        r3 = mgr.apply(AUDIO.MODE_FIXED_192)
        self.assertTrue(r3["changed"])
        self.assertEqual(r3["mode"], AUDIO.MODE_FIXED_192)
        for rel, payload in SYNTHETIC_OUTPUTS[AUDIO.MODE_FIXED_192].items():
            self.assertEqual(self.paths.overlay_target(rel).read_bytes(), payload)

        # Originals must still reflect the very first stock state
        saved = json.loads(self.paths.state_file.read_text(encoding="utf-8"))
        for rel in patcher.OVERLAY_PATHS:
            self.assertFalse(saved["originals"]["files"][rel]["present"])
        self.assertTrue(saved["originals"]["config"]["present"])
        self.assertEqual(saved["originals"]["config"]["value"], "True")
        self.assertIsNone(saved["originals"]["config"]["applied"])

        # Switch fixed-192 -> stock removes owned overlays cleanly
        r4 = mgr.apply(AUDIO.MODE_STOCK)
        self.assertTrue(r4["changed"])
        self.assertEqual(r4["mode"], AUDIO.MODE_STOCK)
        for rel in patcher.OVERLAY_PATHS:
            self.assertFalse(self.paths.overlay_target(rel).exists())
        self.assertEqual(mgr.status()["classification"], "clean_stock")

    def test_surgical_config_update_and_dormant_overlay_refusal(self):
        self.write_cfg(
            "# Keep this comment!\n"
            "[waydroid]\n"
            "arch = x86_64\n"
            "mount_overlays = False\n"
            "\n"
            "[properties]\n"
            "foo = bar\n"
        )
        # Dormant unrelated overlay blocks flipping mount_overlays = True
        dormant = self.paths.overlay_vendor_dir / "etc" / "unrelated.conf"
        dormant.parent.mkdir(parents=True, exist_ok=True)
        dormant.write_text("dormant\n", encoding="utf-8")

        mgr, ops = self.make_manager()
        with self.assertRaises(AUDIO.ConflictError):
            mgr.apply(AUDIO.MODE_PCM32_48)
        self.assertEqual(ops.stop_calls, 0)

        # Remove dormant file; surgical edit preserves comments and other sections
        dormant.unlink()
        mgr.apply(AUDIO.MODE_PCM32_48)
        cfg_after = self.paths.config_path.read_text(encoding="utf-8")
        self.assertIn("# Keep this comment!\n", cfg_after)
        self.assertIn("mount_overlays = True\n", cfg_after)
        self.assertIn("foo = bar\n", cfg_after)

        # Returning to stock restores mount_overlays = False
        mgr.apply(AUDIO.MODE_STOCK)
        cfg_restored = self.paths.config_path.read_text(encoding="utf-8")
        self.assertIn("# Keep this comment!\n", cfg_restored)
        self.assertIn("mount_overlays = False\n", cfg_restored)

    def test_lock_contention_fails_cleanly(self):
        mgr, _ = self.make_manager()
        mgr._ensure_state_dir()
        fd = os.open(self.paths.lock_file, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(AUDIO.LockContentionError):
                mgr.apply(AUDIO.MODE_PCM32_48)
            with self.assertRaises(AUDIO.LockContentionError):
                mgr.recover()
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_mount_busy_aborts_without_mutation(self):
        ops = FakeSystemOps(self.paths, mounted=True, stuck_mounted=True)
        mgr, _ = self.make_manager(ops=ops)
        with self.assertRaises(AUDIO.MountBusyError):
            mgr.apply(AUDIO.MODE_PCM32_48)
        self.assertFalse(self.paths.state_file.exists())
        for rel in patcher.OVERLAY_PATHS:
            self.assertFalse(self.paths.overlay_target(rel).exists())

    def test_partial_failure_after_each_rename_rolls_back_to_stock(self):
        for fault_point in ("after_staging", "after_rename_1", "after_rename_2", "after_rename_3", "after_config"):
            with self.subTest(fault_point=fault_point):
                def fail_at(point, target=fault_point):
                    if point == target:
                        raise RuntimeError(f"injected failure at {point}")

                mgr, ops = self.make_manager(fault_hook=fail_at)
                with self.assertRaises(AUDIO.AudioStateError):
                    mgr.apply(AUDIO.MODE_PCM32_48)

                # Rolled back to clean stock; container restarted after verified safe rollback
                self.assertEqual(ops.start_calls, 1)
                st = mgr.status()
                self.assertEqual(st["classification"], "clean_stock")
                self.assertEqual(st["phase"], AUDIO.PHASE_COMMITTED)
                self.assertEqual(st["leftover_stage_files"], [])
                for rel in patcher.OVERLAY_PATHS:
                    self.assertFalse(self.paths.overlay_target(rel).exists())

    def test_partial_failure_after_each_rename_rolls_back_to_previous_overlay_mode(self):
        mgr_setup, _ = self.make_manager()
        mgr_setup.apply(AUDIO.MODE_PCM32_48)

        for fault_point in ("after_rename_1", "after_rename_2", "after_rename_3"):
            with self.subTest(fault_point=fault_point):
                def fail_at(point, target=fault_point):
                    if point == target:
                        raise RuntimeError(f"injected failure at {point}")

                mgr, ops = self.make_manager(fault_hook=fail_at)
                with self.assertRaises(AUDIO.AudioStateError):
                    mgr.apply(AUDIO.MODE_FIXED_192)

                self.assertEqual(ops.start_calls, 1)
                st = mgr.status()
                self.assertEqual(st["classification"], "active_mode")
                self.assertEqual(st["mode"], AUDIO.MODE_PCM32_48)
                self.assertEqual(st["phase"], AUDIO.PHASE_COMMITTED)
                for rel, payload in SYNTHETIC_OUTPUTS[AUDIO.MODE_PCM32_48].items():
                    self.assertEqual(self.paths.overlay_target(rel).read_bytes(), payload)

    def test_failed_rollback_blocks_apply_and_second_rollback_recovers(self):
        def fail_apply_and_first_rollback(point):
            if point in ("after_rename_2", "during_rollback"):
                raise RuntimeError(f"injected failure at {point}")

        mgr_bad, _ = self.make_manager(fault_hook=fail_apply_and_first_rollback)
        with self.assertRaises(AUDIO.AudioStateError):
            mgr_bad.apply(AUDIO.MODE_PCM32_48)

        # State must be unresolved (failed_rollback), blocking any new apply!
        st_failed = mgr_bad.status()
        self.assertEqual(st_failed["classification"], "interrupted")
        self.assertEqual(st_failed["phase"], AUDIO.PHASE_FAILED_ROLLBACK)

        mgr_clean, _ = self.make_manager()
        with self.assertRaises(AUDIO.InterruptedTransactionError):
            mgr_clean.apply(AUDIO.MODE_PCM32_48)

        # Second rollback via recover() succeeds cleanly!
        rec = mgr_clean.recover()
        self.assertTrue(rec["recovered"])
        self.assertEqual(rec["mode"], AUDIO.MODE_STOCK)
        self.assertEqual(mgr_clean.status()["classification"], "clean_stock")
        for rel in patcher.OVERLAY_PATHS:
            self.assertFalse(self.paths.overlay_target(rel).exists())

        # Subsequent apply succeeds after recovery
        r_after = mgr_clean.apply(AUDIO.MODE_PCM32_48)
        self.assertTrue(r_after["changed"])
        self.assertEqual(r_after["mode"], AUDIO.MODE_PCM32_48)

    def test_foreign_overlay_overlay_rw_shadow_symlink_and_tampering_refused(self):
        mgr, _ = self.make_manager()

        # 1. Pre-existing unmanaged overlay
        foreign = self.paths.overlay_target(patcher.LIB64_PATH)
        foreign.parent.mkdir(parents=True, exist_ok=True)
        foreign.write_bytes(b"foreign-binary")
        self.assertEqual(mgr.status()["classification"], "foreign_or_drift")
        with self.assertRaises(AUDIO.ConflictError):
            mgr.apply(AUDIO.MODE_PCM32_48)
        foreign.unlink()

        # 2. Shadow in overlay_rw
        shadow = self.paths.overlay_rw_target(patcher.POLICY_PATH)
        shadow.parent.mkdir(parents=True, exist_ok=True)
        shadow.write_bytes(b"rw-shadow")
        self.assertEqual(mgr.status()["classification"], "foreign_or_drift")
        with self.assertRaises(AUDIO.ConflictError):
            mgr.apply(AUDIO.MODE_PCM32_48)
        shadow.unlink()

        # 3. Symlink at overlay target
        evil = self.root / "outside"
        evil.write_bytes(b"secret")
        foreign.symlink_to(evil)
        with self.assertRaises(AUDIO.ConflictError):
            mgr.apply(AUDIO.MODE_PCM32_48)
        foreign.unlink()

        # 4. Install cleanly, then tamper with installed overlay
        mgr.apply(AUDIO.MODE_PCM32_48)
        self.paths.overlay_target(patcher.LIB32_PATH).write_bytes(b"tampered!")
        self.assertEqual(mgr.status()["classification"], "foreign_or_drift")
        with self.assertRaises(AUDIO.ConflictError):
            mgr.apply(AUDIO.MODE_STOCK)

    def test_unknown_vendor_refused_for_overlay_but_allows_safe_stock_removal(self):
        mgr, _ = self.make_manager()
        mgr.apply(AUDIO.MODE_PCM32_48)

        # Simulate Waydroid vendor.img upgrade to an unknown build
        self.vendor_supported = False
        self.vendor_sources = {
            rel: data + b"-v2" for rel, data in SYNTHETIC_SOURCES.items()
        }
        self.assertEqual(mgr.status()["classification"], "stale")

        with self.assertRaises(ValueError):
            mgr.apply(AUDIO.MODE_FIXED_192)

        # Safe removal of matching owned overlays to stock must still succeed!
        res = mgr.apply(AUDIO.MODE_STOCK)
        self.assertTrue(res["changed"])
        self.assertEqual(res["mode"], AUDIO.MODE_STOCK)
        self.assertEqual(mgr.status()["classification"], "clean_stock")

    def test_effective_mounted_files_verification(self):
        ops = FakeSystemOps(self.paths, mounted=False, container_active=True)
        mgr, _ = self.make_manager(ops=ops)
        mgr.apply(AUDIO.MODE_PCM32_48)

        # Simulate Waydroid mounting rootfs/vendor with matching files
        ops.mounted = True
        for rel, payload in SYNTHETIC_OUTPUTS[AUDIO.MODE_PCM32_48].items():
            mpath = self.paths.mounted_target(rel)
            mpath.parent.mkdir(parents=True, exist_ok=True)
            mpath.write_bytes(payload)

        st_ok = mgr.status()
        self.assertTrue(st_ok["mounted"]["mounted"])
        self.assertTrue(st_ok["mounted"]["verified"])
        self.assertEqual(st_ok["mounted"]["mismatches"], [])

        # Simulate mismatch in mounted effective view (e.g. stale container)
        self.paths.mounted_target(patcher.POLICY_PATH).write_bytes(b"old-stock-policy")
        st_bad = mgr.status()
        self.assertTrue(st_bad["mounted"]["mounted"])
        self.assertFalse(st_bad["mounted"]["verified"])
        self.assertEqual(len(st_bad["mounted"]["mismatches"]), 1)
        self.assertTrue(any("restart Waydroid" in h for h in st_bad["recovery_hints"]))

    def test_stage5_removed_and_partially_removed_overlays_reconcile_only_to_stock(self):
        mgr, _ = self.make_manager()
        mgr.apply(AUDIO.MODE_PCM32_48)

        # 1. Partially removed overlay (1 of 3 managed files deleted externally)
        self.paths.overlay_target(patcher.POLICY_PATH).unlink()
        st_partial = mgr.status()
        self.assertEqual(st_partial["classification"], "stale")
        self.assertIn("owned_overlay_partially_removed", st_partial["stale_reasons"])
        self.assertTrue(st_partial["safe_stock_cleanup_allowed"])
        self.assertEqual(st_partial["missing_owned_overlays"], [patcher.POLICY_PATH])

        # Must refuse automatic repatch onto partial state
        with self.assertRaises(AUDIO.ConflictError):
            mgr.apply(AUDIO.MODE_PCM32_48)

        # Safe stock cleanup removes remaining owned files even if vendor also became unknown
        self.vendor_supported = False
        self.vendor_sources = {rel: data + b"-unknown" for rel, data in SYNTHETIC_SOURCES.items()}
        r_stock = mgr.apply(AUDIO.MODE_STOCK)
        self.assertTrue(r_stock["changed"])
        self.assertEqual(r_stock["mode"], AUDIO.MODE_STOCK)
        for rel in patcher.OVERLAY_PATHS:
            self.assertFalse(self.paths.overlay_target(rel).exists())
        self.assertEqual(mgr.status()["classification"], "clean_stock")

        # 2. All 3 owned overlay files removed externally
        self.vendor_supported = True
        self.vendor_sources = dict(SYNTHETIC_SOURCES)
        mgr.apply(AUDIO.MODE_PCM32_48)
        for rel in patcher.OVERLAY_PATHS:
            self.paths.overlay_target(rel).unlink()
        st_removed = mgr.status()
        self.assertEqual(st_removed["classification"], "stale")
        self.assertIn("owned_overlay_removed", st_removed["stale_reasons"])
        self.assertTrue(st_removed["safe_stock_cleanup_allowed"])
        with self.assertRaises(AUDIO.ConflictError):
            mgr.apply(AUDIO.MODE_PCM32_48)
        r_reconcile = mgr.apply(AUDIO.MODE_STOCK)
        self.assertTrue(r_reconcile["changed"])
        self.assertEqual(mgr.status()["classification"], "clean_stock")

    def test_stage5_policy_only_drift_and_inactive_overlay_diagnostics(self):
        mgr, _ = self.make_manager()
        mgr.apply(AUDIO.MODE_PCM32_48)

        # Changed policy alone (HAL binaries untouched)
        self.paths.overlay_target(patcher.POLICY_PATH).write_bytes(b"externally-edited-policy")
        st_policy = mgr.status()
        self.assertEqual(st_policy["classification"], "foreign_or_drift")
        self.assertEqual(st_policy["conflict_kind"], "policy_only_drift")
        self.assertFalse(st_policy["safe_stock_cleanup_allowed"])
        self.assertTrue(
            any("audio_policy_configuration.xml" in h for h in st_policy["recovery_hints"])
        )
        with self.assertRaises(AUDIO.ConflictError):
            mgr.apply(AUDIO.MODE_STOCK)
        with self.assertRaises(AUDIO.ConflictError):
            mgr.apply(AUDIO.MODE_PCM32_48)

        # Restore policy to managed bytes, then disable mount_overlays externally
        self.paths.overlay_target(patcher.POLICY_PATH).write_bytes(
            SYNTHETIC_OUTPUTS[AUDIO.MODE_PCM32_48][patcher.POLICY_PATH]
        )
        self.write_cfg(
            "[waydroid]\n"
            "arch = x86_64\n"
            "system_datetime = 1000\n"
            "vendor_datetime = 2000\n"
            "mount_overlays = False\n"
        )
        st_inactive = mgr.status()
        self.assertEqual(st_inactive["classification"], "inactive_overlay")
        self.assertTrue(st_inactive["safe_stock_cleanup_allowed"])
        self.assertTrue(any("mount_overlays" in h for h in st_inactive["recovery_hints"]))

        # Re-applying pcm32-48 re-enables mount_overlays cleanly
        r_re = mgr.apply(AUDIO.MODE_PCM32_48)
        self.assertTrue(r_re["changed"])
        self.assertEqual(mgr.status()["classification"], "active_mode")

    def test_stage5_system_and_vendor_image_updates(self):
        mgr, _ = self.make_manager()
        mgr.apply(AUDIO.MODE_PCM32_48)

        # 1. system.img changes while vendor.img audio sources remain unchanged
        self.paths.system_image.write_bytes(b"fake-system-image-v2-larger")
        self.write_cfg(
            "[waydroid]\n"
            "arch = x86_64\n"
            "system_datetime = 1500\n"
            "vendor_datetime = 2000\n"
            "mount_overlays = True\n"
        )
        st_sys = mgr.status()
        self.assertEqual(st_sys["classification"], "active_mode")
        self.assertTrue(st_sys["image_updates"]["system_image_changed"])
        self.assertFalse(st_sys["image_updates"]["vendor_audio_changed"])
        self.assertTrue(any("system.img changed" in w for w in st_sys["warnings"]))

        # 2. vendor.img updates to a newer supported profile
        self.vendor_profile = "synthetic-profile-v2"
        self.vendor_sources = {rel: data + b"-v2" for rel, data in SYNTHETIC_SOURCES.items()}
        self.vendor_outputs = {
            mode: {rel: data + b"-v2" for rel, data in files.items()}
            for mode, files in SYNTHETIC_OUTPUTS.items()
        }
        st_v2 = mgr.status()
        self.assertEqual(st_v2["classification"], "stale")
        self.assertIn("vendor_updated_supported", st_v2["stale_reasons"])

        # Explicit apply rebuilds from the new supported vendor image
        r_v2 = mgr.apply(AUDIO.MODE_PCM32_48)
        self.assertTrue(r_v2["changed"])
        self.assertEqual(r_v2["profile"], "synthetic-profile-v2")
        self.assertEqual(mgr.status()["classification"], "active_mode")
        self.assertFalse(mgr.status()["image_updates"]["system_image_changed"])

    def test_stage5_recover_never_restores_old_hal_onto_different_vendor_image(self):
        mgr_setup, _ = self.make_manager()
        mgr_setup.apply(AUDIO.MODE_PCM32_48)

        # Interrupt switch pcm32-48 -> fixed-192 AND fail first rollback
        def fail_switch_and_rollback(point):
            if point in ("after_rename_2", "during_rollback"):
                raise RuntimeError(f"injected failure at {point}")

        mgr_bad, _ = self.make_manager(fault_hook=fail_switch_and_rollback)
        with self.assertRaises(AUDIO.AudioStateError):
            mgr_bad.apply(AUDIO.MODE_FIXED_192)
        self.assertEqual(mgr_bad.status()["classification"], "interrupted")

        # Now vendor.img updates to an unknown build BEFORE recover() runs!
        self.vendor_supported = False
        self.vendor_sources = {rel: data + b"-new-ota" for rel, data in SYNTHETIC_SOURCES.items()}

        mgr_rec, _ = self.make_manager()
        rec = mgr_rec.recover()
        self.assertTrue(rec["recovered"])
        self.assertEqual(rec["mode"], AUDIO.MODE_STOCK)
        self.assertEqual(mgr_rec.status()["classification"], "clean_stock")
        for rel in patcher.OVERLAY_PATHS:
            self.assertFalse(self.paths.overlay_target(rel).exists())

        # Also verify recover() refuses to delete an unexpected foreign file during fallback
        self.vendor_supported = True
        self.vendor_sources = dict(SYNTHETIC_SOURCES)
        mgr_setup.apply(AUDIO.MODE_PCM32_48)
        with self.assertRaises(AUDIO.AudioStateError):
            mgr_bad.apply(AUDIO.MODE_FIXED_192)
        self.vendor_supported = False
        self.vendor_sources = {rel: data + b"-new-ota2" for rel, data in SYNTHETIC_SOURCES.items()}
        self.paths.overlay_target(patcher.LIB32_PATH).write_bytes(b"unknown-foreign-hal")
        with self.assertRaises(AUDIO.AudioStateError):
            mgr_rec.recover()
        self.assertEqual(
            self.paths.overlay_target(patcher.LIB32_PATH).read_bytes(),
            b"unknown-foreign-hal",
        )

    def test_stage5_preserves_third_party_overlays_including_window_decorations(self):
        decor_path = (
            self.paths.overlay_vendor_dir / "lib64" / "hw" / "hwcomposer.waydroid.so"
        )
        decor_bytes = b"unrelated-hwcomposer-fixture"

        # Case A: mount_overlays = True and third-party hwcomposer overlay already installed
        decor_path.parent.mkdir(parents=True, exist_ok=True)
        decor_path.write_bytes(decor_bytes)

        mgr, _ = self.make_manager()
        st0 = mgr.status()
        self.assertEqual(st0["classification"], "clean_stock")
        self.assertIn("vendor/lib64/hw/hwcomposer.waydroid.so", st0["unrelated_overlays"])

        mgr.apply(AUDIO.MODE_PCM32_48)
        self.assertEqual(decor_path.read_bytes(), decor_bytes)
        mgr.apply(AUDIO.MODE_FIXED_192)
        self.assertEqual(decor_path.read_bytes(), decor_bytes)
        mgr.apply(AUDIO.MODE_STOCK)
        self.assertEqual(decor_path.read_bytes(), decor_bytes)
        self.assertEqual(
            AUDIO.read_cfg_key(self.paths.config_path, "waydroid", "mount_overlays"),
            (True, "True"),
        )

        # Case B: mount_overlays started False, audio enabled it, THEN user added
        # experimental window decorations -> returning audio to stock MUST preserve
        # both hwcomposer.waydroid.so AND mount_overlays = True!
        decor_path.unlink()
        self.paths.state_file.unlink()
        self.write_cfg(
            "[waydroid]\n"
            "arch = x86_64\n"
            "mount_overlays = False\n"
        )
        mgr_b, _ = self.make_manager()
        mgr_b.apply(AUDIO.MODE_PCM32_48)
        self.assertEqual(
            AUDIO.read_cfg_key(self.paths.config_path, "waydroid", "mount_overlays"),
            (True, "True"),
        )

        decor_path.parent.mkdir(parents=True, exist_ok=True)
        decor_path.write_bytes(decor_bytes)

        res_stock = mgr_b.apply(AUDIO.MODE_STOCK)
        self.assertTrue(res_stock["changed"])
        self.assertEqual(decor_path.read_bytes(), decor_bytes)
        self.assertEqual(
            AUDIO.read_cfg_key(self.paths.config_path, "waydroid", "mount_overlays"),
            (True, "True"),
        )
        self.assertTrue(
            any("Preserved mount_overlays = True" in n for n in res_stock.get("notes", []))
        )
        for rel in patcher.OVERLAY_PATHS:
            self.assertFalse(self.paths.overlay_target(rel).exists())

    def test_b6_refuses_unsafe_state_dir_symlink_images_writable_parents_and_bad_journal(self):
        # 1. Overly permissive existing state_dir is refused (not silently chmodded)
        self.paths.state_dir.mkdir(mode=0o755, parents=True)
        os.chmod(self.paths.state_dir, 0o755)
        mgr, _ = self.make_manager()
        with self.assertRaises(AUDIO.ConflictError):
            mgr.apply(AUDIO.MODE_PCM32_48)
        self.assertEqual(stat.S_IMODE(os.lstat(self.paths.state_dir).st_mode), 0o755)
        os.chmod(self.paths.state_dir, 0o700)

        # 2. Symlink lock file is refused
        outside = self.root / "outside-lock"
        outside.write_text("x", encoding="utf-8")
        self.paths.lock_file.symlink_to(outside)
        with self.assertRaises(AUDIO.ConflictError):
            mgr.apply(AUDIO.MODE_PCM32_48)
        self.paths.lock_file.unlink()

        # 3. Symlink vendor.img is refused by path safety checks
        real_vendor = self.root / "real_vendor.img"
        real_vendor.write_bytes(b"real")
        self.paths.vendor_image.unlink()
        self.paths.vendor_image.symlink_to(real_vendor)
        with self.assertRaises(AUDIO.ConflictError):
            mgr.status()
        with self.assertRaises(AUDIO.ConflictError):
            mgr.apply(AUDIO.MODE_PCM32_48)
        self.paths.vendor_image.unlink()
        self.paths.vendor_image.write_bytes(b"fake-vendor-image-v1")

        # 4. World-writable overlay parent directory is refused
        os.chmod(self.paths.overlay_vendor_dir, 0o777)
        try:
            with self.assertRaises(AUDIO.ConflictError):
                mgr.apply(AUDIO.MODE_PCM32_48)
        finally:
            os.chmod(self.paths.overlay_vendor_dir, 0o755)

        # 5. Unsafe state file permissions and corrupted/tampered built-in profile hashes are refused
        mgr.apply(AUDIO.MODE_PCM32_48)
        os.chmod(self.paths.state_file, 0o644)
        with self.assertRaises(AUDIO.ConflictError):
            mgr.status()
        os.chmod(self.paths.state_file, 0o600)

        data = json.loads(self.paths.state_file.read_text(encoding="utf-8"))
        data["installed"]["profile"] = "waydroid-x86_64-lineage20-20261022"
        data["installed"]["files"][patcher.LIB64_PATH]["sha256"] = "0" * 64
        self.paths.state_file.write_text(json.dumps(data), encoding="utf-8")
        os.chmod(self.paths.state_file, 0o600)
        with self.assertRaises(AUDIO.ConflictError):
            mgr.status()

    def test_r2_findmnt_failure_or_empty_output_fails_closed_and_remount_near_commit_aborts(self):
        # 1. findmnt rc=1 or empty stdout must raise MountBusyError (never treat as unmounted)
        ops_real = AUDIO.SystemOps(self.paths)
        from unittest import mock

        for fake_res in (
            AUDIO.subprocess.CompletedProcess(["findmnt"], 1, "", ""),
            AUDIO.subprocess.CompletedProcess(["findmnt"], 0, "\n", ""),
        ):
            with mock.patch.object(ops_real, "run", return_value=fake_res):
                with self.assertRaises(AUDIO.MountBusyError):
                    ops_real.is_rootfs_mounted()

        # 2. Rootfs becoming mounted right before rename aborts and rolls back cleanly
        ops = FakeSystemOps(self.paths, mounted=False, container_active=False)

        def remount_after_staging(point: str) -> None:
            if point == "after_staging":
                ops.mounted = True

        mgr, _ = self.make_manager(ops=ops, fault_hook=remount_after_staging)
        with self.assertRaises(AUDIO.AudioStateError):
            mgr.apply(AUDIO.MODE_PCM32_48)
        # Because rootfs became mounted, rollback also refuses while mounted -> failed_rollback
        self.assertEqual(mgr.status()["phase"], AUDIO.PHASE_FAILED_ROLLBACK)
        for rel in patcher.OVERLAY_PATHS:
            self.assertFalse(self.paths.overlay_target(rel).exists())

    def test_b3_images_path_and_waydroid_mount_overlays_semantics(self):
        # 1. Non-default images_path is rejected for overlay apply, even if default vendor.img is valid
        self.write_cfg(
            "[waydroid]\n"
            "mount_overlays = True\n"
            "images_path = /usr/share/waydroid-extra/images\n"
        )
        mgr, _ = self.make_manager()
        st = mgr.status()
        self.assertFalse(st["images_path_supported"])
        self.assertIsNone(st["vendor"])
        self.assertIn("non-default images_path", st["vendor_error"])
        with self.assertRaises(ValueError):
            mgr.apply(AUDIO.MODE_PCM32_48)

        # 2. If an overlay was already active and images_path later changed, stock cleanup still works
        self.write_cfg("[waydroid]\nmount_overlays = True\n")
        mgr.apply(AUDIO.MODE_PCM32_48)
        self.write_cfg(
            "[waydroid]\n"
            "mount_overlays = True\n"
            "images_path = /custom/images\n"
        )
        st_stale = mgr.status()
        self.assertEqual(st_stale["classification"], "stale")
        self.assertTrue(st_stale["safe_stock_cleanup_allowed"])
        res_stock = mgr.apply(AUDIO.MODE_STOCK)
        self.assertTrue(res_stock["changed"])
        self.assertEqual(res_stock["mode"], AUDIO.MODE_STOCK)

        # 3. Omitted mount_overlays defaults to True in Waydroid (no config edit needed)
        self.write_cfg("[waydroid]\narch = x86_64\n")
        cfg_omitted = self.paths.config_path.read_text(encoding="utf-8")
        self.assertTrue(mgr.status()["mount_overlays_enabled"])
        mgr.apply(AUDIO.MODE_PCM32_48)
        self.assertEqual(self.paths.config_path.read_text(encoding="utf-8"), cfg_omitted)
        self.assertEqual(mgr.status()["classification"], "active_mode")
        mgr.apply(AUDIO.MODE_STOCK)

        # 4. Noncanonical mount_overlays values ('yes', 'true', '1', 'on') are NOT enabled in Waydroid
        for noncanonical in ("yes", "true", "1", "on"):
            with self.subTest(value=noncanonical):
                self.write_cfg(f"[waydroid]\nmount_overlays = {noncanonical}\n")
                self.assertFalse(mgr.status()["mount_overlays_enabled"])
                mgr.apply(AUDIO.MODE_PCM32_48)
                self.assertEqual(
                    AUDIO.read_cfg_key(self.paths.config_path, "waydroid", "mount_overlays"),
                    (True, "True"),
                )
                mgr.apply(AUDIO.MODE_STOCK)
                self.assertEqual(
                    AUDIO.read_cfg_key(self.paths.config_path, "waydroid", "mount_overlays"),
                    (True, noncanonical),
                )

    def test_d3_upper_overlay_rw_and_dir_symlinks_inventoried(self):
        # 1. Upper-only non-audio file in overlay_rw blocks enabling mount_overlays
        self.write_cfg("[waydroid]\nmount_overlays = False\n")
        upper_file = self.paths.overlay_rw_dir / "system" / "etc" / "custom.conf"
        upper_file.parent.mkdir(parents=True, exist_ok=True)
        upper_file.write_text("upper-only\n", encoding="utf-8")

        mgr, _ = self.make_manager()
        st = mgr.status()
        self.assertIn("overlay_rw/system/etc/custom.conf", st["unrelated_overlays"])
        with self.assertRaises(AUDIO.ConflictError):
            mgr.apply(AUDIO.MODE_PCM32_48)

        # 2. Remove upper file, apply pcm32-48, then add upper-only file -> stock preserves mount_overlays = True
        upper_file.unlink()
        mgr.apply(AUDIO.MODE_PCM32_48)
        upper_file.write_text("upper-after\n", encoding="utf-8")
        res = mgr.apply(AUDIO.MODE_STOCK)
        self.assertEqual(
            AUDIO.read_cfg_key(self.paths.config_path, "waydroid", "mount_overlays"),
            (True, "True"),
        )
        self.assertTrue(any("Preserved mount_overlays = True" in n for n in res.get("notes", [])))
        upper_file.unlink()

        # 3. Directory symlink in lower overlay is detected as unrelated overlay
        self.paths.state_file.unlink()
        self.write_cfg("[waydroid]\nmount_overlays = False\n")
        target_dir = self.root / "external_dir"
        target_dir.mkdir()
        dir_link = self.paths.overlay_dir / "system" / "custom_link_dir"
        dir_link.parent.mkdir(parents=True, exist_ok=True)
        dir_link.symlink_to(target_dir)
        st_link = mgr.status()
        self.assertIn("system/custom_link_dir", st_link["unrelated_overlays"])
        with self.assertRaises(AUDIO.ConflictError):
            mgr.apply(AUDIO.MODE_PCM32_48)
        dir_link.unlink()

    def test_b1_recovery_preflights_both_directions_and_ignores_unrelated_stage_substring(self):
        # 1. Previous-mode rollback refuses to overwrite foreign bytes
        mgr, _ = self.make_manager()
        mgr.apply(AUDIO.MODE_PCM32_48)

        def interrupt_rename_1(point: str) -> None:
            if point == "after_rename_1":
                raise KeyboardInterrupt("simulated SIGINT")

        mgr_int, _ = self.make_manager(fault_hook=interrupt_rename_1)
        with self.assertRaises(KeyboardInterrupt):
            mgr_int.apply(AUDIO.MODE_FIXED_192)

        lib32 = self.paths.overlay_target(patcher.LIB32_PATH)
        lib32.write_bytes(b"foreign-hal-bytes")
        mgr_rec, _ = self.make_manager()
        with self.assertRaises(AUDIO.AudioStateError):
            mgr_rec.recover()
        self.assertEqual(lib32.read_bytes(), b"foreign-hal-bytes")

        # 2. Stock fallback with conflict in the LAST file (policy) leaves earlier files untouched
        lib32.write_bytes(SYNTHETIC_OUTPUTS[AUDIO.MODE_FIXED_192][patcher.LIB32_PATH])
        lib64 = self.paths.overlay_target(patcher.LIB64_PATH)
        policy = self.paths.overlay_target(patcher.POLICY_PATH)
        policy.write_bytes(b"foreign-policy-bytes")
        self.vendor_supported = False
        self.vendor_sources = {rel: data + b"-ota" for rel, data in SYNTHETIC_SOURCES.items()}
        with self.assertRaises(AUDIO.AudioStateError):
            mgr_rec.recover()
        # Neither lib32 nor lib64 was deleted before detecting the policy conflict!
        self.assertTrue(lib32.is_file())
        self.assertTrue(lib64.is_file())
        self.assertEqual(policy.read_bytes(), b"foreign-policy-bytes")

        # 3. Per-path hash check: swapping lib32 hash into policy path is rejected
        policy.write_bytes(SYNTHETIC_OUTPUTS[AUDIO.MODE_PCM32_48][patcher.LIB32_PATH])
        with self.assertRaises(AUDIO.AudioStateError):
            mgr_rec.recover()
        self.assertTrue(lib32.is_file())
        self.assertTrue(lib64.is_file())

        # Restore valid policy bytes and recover cleanly to stock
        policy.write_bytes(SYNTHETIC_OUTPUTS[AUDIO.MODE_PCM32_48][patcher.POLICY_PATH])
        rec_ok = mgr_rec.recover()
        self.assertTrue(rec_ok["recovered"])
        self.assertEqual(rec_ok["mode"], AUDIO.MODE_STOCK)

        # 4. Unrelated file containing STAGE_MARKER beside committed pcm32-48 is untouched
        self.vendor_supported = True
        self.vendor_sources = dict(SYNTHETIC_SOURCES)
        mgr.apply(AUDIO.MODE_PCM32_48)
        unrelated_stage = self.paths.overlay_target(patcher.LIB32_PATH).parent / (
            "other" + AUDIO.STAGE_MARKER + "123"
        )
        unrelated_stage.write_text("external-third-party-file", encoding="utf-8")

        st = mgr.status()
        self.assertEqual(st["classification"], "active_mode")
        self.assertEqual(st["leftover_stage_files"], [])
        self.assertIn(
            "vendor/lib/hw/other.waydroid-apple-music.stage.123",
            st["unrelated_overlays"],
        )
        rec_noop = mgr.recover()
        self.assertFalse(rec_noop["recovered"])
        self.assertEqual(unrelated_stage.read_text(encoding="utf-8"), "external-third-party-file")
        self.assertEqual(mgr.status()["mode"], AUDIO.MODE_PCM32_48)

        # 5. Post-stop overlay_rw shadow blocks recovery
        with self.assertRaises(KeyboardInterrupt):
            mgr_int.apply(AUDIO.MODE_FIXED_192)
        shadow = self.paths.overlay_rw_target(patcher.LIB64_PATH)
        shadow.parent.mkdir(parents=True, exist_ok=True)
        shadow.write_bytes(b"rw-shadow")
        with self.assertRaises(AUDIO.ConflictError):
            mgr_rec.recover()
        shadow.unlink()

    def test_b2_multiprocess_crash_after_config_and_baseline_refresh(self):
        import subprocess

        # 1. Fresh child process crashes with os._exit(99) at after_config while mount_overlays = False;
        # a SECOND fresh child process runs recover() from disk and restores mount_overlays = False.
        self.write_cfg("[waydroid]\nmount_overlays = False\n")
        helper_code = f"""
import hashlib, os, sys
from pathlib import Path
sys.path.insert(0, {str(SCRIPTS_DIR)!r})
sys.path.insert(0, {str(ROOT / 'tests')!r})
import waydroid_audio as AUDIO
import test_waydroid_audio as T

root = Path(sys.argv[1])
action = sys.argv[2]
paths = AUDIO.AudioPaths.from_root(root)
ops = T.FakeSystemOps(paths)

def inspector(img):
    return {{
        "vendor_image": str(img),
        "supported": True,
        "profile": "synthetic-profile-v1",
        "source_sha256": {{rel: T.sha(data) for rel, data in T.SYNTHETIC_SOURCES.items()}},
        "reason": None,
    }}

def builder(img, out, mode):
    manifest = {{}}
    for rel, payload in T.SYNTHETIC_OUTPUTS[mode].items():
        d = out / "vendor" / rel
        d.parent.mkdir(parents=True, exist_ok=True)
        d.write_bytes(payload)
        d.chmod(0o644)
        manifest[rel] = {{
            "mode": mode,
            "profile": "synthetic-profile-v1",
            "source_sha256": T.sha(T.SYNTHETIC_SOURCES[rel]),
            "sha256": T.sha(payload),
        }}
    return manifest

if action == "crash_after_config":
    def hook(point):
        if point == "after_config":
            os._exit(99)
    mgr = AUDIO.WaydroidAudioManager(
        paths=paths, ops=ops, expected_owner_uid=os.geteuid(),
        require_root=False, fault_hook=hook,
        vendor_builder=builder, vendor_inspector=inspector,
    )
    mgr.apply(AUDIO.MODE_PCM32_48)
elif action == "recover":
    mgr = AUDIO.WaydroidAudioManager(
        paths=paths, ops=ops, expected_owner_uid=os.geteuid(),
        require_root=False, vendor_builder=builder, vendor_inspector=inspector,
    )
    res = mgr.recover()
    assert res["recovered"] is True, res
    assert res["mode"] == AUDIO.MODE_STOCK, res
"""
        proc1 = subprocess.run(
            [sys.executable, "-B", "-c", helper_code, str(self.root), "crash_after_config"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc1.returncode, 99, proc1.stderr)
        # Config was flipped to True before the hard crash
        self.assertEqual(
            AUDIO.read_cfg_key(self.paths.config_path, "waydroid", "mount_overlays"),
            (True, "True"),
        )

        # Second completely fresh process recovers from disk and restores mount_overlays = False
        proc2 = subprocess.run(
            [sys.executable, "-B", "-c", helper_code, str(self.root), "recover"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
        self.assertEqual(
            AUDIO.read_cfg_key(self.paths.config_path, "waydroid", "mount_overlays"),
            (True, "False"),
        )

        # 2. Failed SELinux label verification on waydroid.cfg restores mount_overlays = False
        class FailCfgLabelOps(FakeSystemOps):
            def verify_selinux_label(self, path: Path) -> None:
                if path == self.paths.config_path:
                    raise AUDIO.AudioStateError("simulated SELinux label failure on cfg")

        mgr_lbl, _ = self.make_manager(ops=FailCfgLabelOps(self.paths))
        with self.assertRaises(AUDIO.AudioStateError):
            mgr_lbl.apply(AUDIO.MODE_PCM32_48)
        # Rollback also failed cfg label check -> failed_rollback, then recover with working SELinux restores False!
        mgr_ok, _ = self.make_manager()
        rec_lbl = mgr_ok.recover()
        self.assertTrue(rec_lbl["recovered"])
        self.assertEqual(
            AUDIO.read_cfg_key(self.paths.config_path, "waydroid", "mount_overlays"),
            (True, "False"),
        )

        # 3. Baseline refreshes when starting a new ownership period from stock
        self.write_cfg("[waydroid]\nmount_overlays = True\n")
        mgr_ok.apply(AUDIO.MODE_PCM32_48)
        mgr_ok.apply(AUDIO.MODE_STOCK)
        # Now user changes mount_overlays to False while in stock
        self.write_cfg("[waydroid]\nmount_overlays = False\n")
        mgr_ok.apply(AUDIO.MODE_PCM32_48)
        self.assertEqual(
            AUDIO.read_cfg_key(self.paths.config_path, "waydroid", "mount_overlays"),
            (True, "True"),
        )
        mgr_ok.apply(AUDIO.MODE_STOCK)
        self.assertEqual(
            AUDIO.read_cfg_key(self.paths.config_path, "waydroid", "mount_overlays"),
            (True, "False"),
        )

        # 4. External edit between crash and recovery is preserved
        def crash_cfg(point: str) -> None:
            if point == "after_config":
                raise KeyboardInterrupt("crash")

        mgr_c, _ = self.make_manager(fault_hook=crash_cfg)
        with self.assertRaises(KeyboardInterrupt):
            mgr_c.apply(AUDIO.MODE_PCM32_48)
        # External user edits mount_overlays to custom value before recovery
        self.write_cfg("[waydroid]\nmount_overlays = CustomUserValue\n")
        mgr_ok.recover()
        self.assertEqual(
            AUDIO.read_cfg_key(self.paths.config_path, "waydroid", "mount_overlays"),
            (True, "CustomUserValue"),
        )

    def test_b4_mounted_verification_returns_unknown_without_expected_hashes_and_unreadable_state(self):
        from unittest import mock

        ops = FakeSystemOps(self.paths, mounted=True, container_active=True)
        mgr, _ = self.make_manager(ops=ops)

        # Create mounted files
        for rel in patcher.OVERLAY_PATHS:
            mp = self.paths.mounted_target(rel)
            mp.parent.mkdir(parents=True, exist_ok=True)
            mp.write_bytes(SYNTHETIC_SOURCES[rel])

        # 1. clean_stock when vendor extraction fails -> mounted.verified MUST be None (unknown), NOT True!
        with mock.patch.object(mgr, "_vendor_identity", side_effect=RuntimeError("debugfs missing")):
            st = mgr.status()
        self.assertEqual(st["classification"], "clean_stock")
        self.assertTrue(st["mounted"]["mounted"])
        self.assertIsNone(st["mounted"]["verified"])

        # 2. root_state_unreadable with unrecognized overlay bytes -> visible_mode='foreign_or_partial', verified=None
        for rel in patcher.OVERLAY_PATHS:
            dest = self.paths.overlay_target(rel)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"unrecognized-overlay-" + rel.encode("utf-8"))
        with mock.patch.object(
            mgr, "_validate_existing_state_dir_readonly", side_effect=PermissionError("0700 root")
        ):
            st_unr = mgr.status()
        self.assertEqual(st_unr["classification"], "root_state_unreadable")
        self.assertEqual(st_unr["visible_mode"], "foreign_or_partial")
        self.assertTrue(st_unr["mounted"]["mounted"])
        self.assertIsNone(st_unr["mounted"]["verified"])

        # 3. root_state_unreadable with matching public built-in profile hashes checks mounted bytes!
        expected_pub = patcher.get_expected_outputs(
            "waydroid-x86_64-lineage20-20261022", AUDIO.MODE_PCM32_48
        )
        with mock.patch.object(
            mgr, "_validate_existing_state_dir_readonly", side_effect=PermissionError("0700 root")
        ), mock.patch.object(
            AUDIO,
            "_sha256_file",
            side_effect=lambda p: (
                expected_pub[str(p.relative_to(self.paths.overlay_vendor_dir))]
                if p.is_relative_to(self.paths.overlay_vendor_dir)
                else "0" * 64  # stale mounted bytes
            ),
        ):
            st_stale_mounted = mgr.status()
        self.assertEqual(st_stale_mounted["classification"], "root_state_unreadable")
        self.assertEqual(st_stale_mounted["visible_mode"], AUDIO.MODE_PCM32_48)
        self.assertTrue(st_stale_mounted["mounted"]["mounted"])
        self.assertFalse(st_stale_mounted["mounted"]["verified"])

    def test_b5_commit_reconciles_container_restart_failure_and_no_restart(self):
        # 1. Container start failure AFTER durable commit returns committed=True + restart_error
        class FailStartOps(FakeSystemOps):
            def start_container(self) -> None:
                self.start_calls += 1
                raise AUDIO.AudioStateError("simulated container start failure")

        ops_fail = FailStartOps(self.paths, mounted=False, container_active=True)
        mgr, _ = self.make_manager(ops=ops_fail)
        res = mgr.apply(AUDIO.MODE_PCM32_48)
        self.assertTrue(res["committed"])
        self.assertEqual(res["mode"], AUDIO.MODE_PCM32_48)
        self.assertIn("simulated container start failure", res["restart_error"])
        self.assertEqual(mgr.status()["classification"], "active_mode")

        # 2. Failed rollback does NOT restart container
        def fail_apply_and_rb(point: str) -> None:
            if point in ("after_rename_1", "during_rollback"):
                raise RuntimeError("injected")

        ops_ok = FakeSystemOps(self.paths, mounted=False, container_active=True)
        mgr_bad, _ = self.make_manager(ops=ops_ok, fault_hook=fail_apply_and_rb)
        with self.assertRaises(AUDIO.AudioStateError):
            mgr_bad.apply(AUDIO.MODE_FIXED_192)
        self.assertEqual(ops_ok.start_calls, 0)
        self.assertEqual(mgr_bad.status()["phase"], AUDIO.PHASE_FAILED_ROLLBACK)

        # 3. restart_container=False (--no-restart) never calls start_container
        mgr_clean, ops_nr = self.make_manager()
        mgr_clean.recover()
        res_nr = mgr_clean.apply(AUDIO.MODE_STOCK, restart_container=False)
        self.assertTrue(res_nr["committed"])
        self.assertEqual(ops_nr.start_calls, 0)


if __name__ == "__main__":
    unittest.main()
