import configparser
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "waydroid_config", ROOT / "scripts" / "waydroid_config.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class WaydroidConfigTests(unittest.TestCase):
    def read_config(self, path):
        parser = configparser.ConfigParser(interpolation=None)
        parser.optionxform = str
        parser.read(path)
        return parser

    def test_apply_and_restore_only_owned_values(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            original = base / "waydroid.cfg"
            applied = base / "applied.cfg"
            restored = base / "restored.cfg"
            state = base / "state.json"
            original.write_text(
                "[waydroid]\narch = x86_64\nmount_overlays = False\n\n"
                "[properties]\nro.build.tags = test-keys\ncustom.value = keep\n",
                encoding="utf-8",
            )
            args = SimpleNamespace(
                config=original,
                output=applied,
                state=state,
                root_workaround=True,
                hires=True,
            )
            self.assertEqual(MODULE.apply_changes(args), 0)
            config = self.read_config(applied)
            self.assertEqual(config["properties"]["ro.build.tags"], "release-keys")
            self.assertEqual(config["properties"]["ro.build.selinux"], "1")
            self.assertEqual(config["waydroid"]["mount_overlays"], "True")

            config["properties"]["ro.build.tags"] = "user-choice"
            with applied.open("w", encoding="utf-8") as config_file:
                config.write(config_file)
            restore_args = SimpleNamespace(
                config=applied, output=restored, state=state
            )
            self.assertEqual(MODULE.restore_changes(restore_args), 0)
            config = self.read_config(restored)
            self.assertEqual(config["properties"]["ro.build.tags"], "user-choice")
            self.assertNotIn("ro.build.selinux", config["properties"])
            self.assertEqual(config["properties"]["custom.value"], "keep")
            self.assertEqual(config["waydroid"]["mount_overlays"], "False")

    def test_reapply_keeps_first_backup_value(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            first = base / "first.cfg"
            second = base / "second.cfg"
            state = base / "state.json"
            first.write_text(
                "[properties]\nro.build.tags = test-keys\n", encoding="utf-8"
            )
            args = SimpleNamespace(
                config=first,
                output=second,
                state=state,
                root_workaround=True,
                hires=False,
            )
            MODULE.apply_changes(args)
            args.config = second
            args.output = first
            MODULE.apply_changes(args)
            saved = json.loads(state.read_text(encoding="utf-8"))
            item = saved["values"]["properties.ro.build.tags"]
            self.assertEqual(item["value"], "test-keys")

    def test_restore_rejects_unexpected_state_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            config = base / "waydroid.cfg"
            state = base / "state.json"
            output = base / "output.cfg"
            config.write_text("[waydroid]\narch = x86_64\n", encoding="utf-8")
            state.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "values": {
                            "waydroid.arch": {
                                "section": "waydroid",
                                "key": "arch",
                                "present": True,
                                "value": "x86_64",
                                "applied": "anything",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            args = SimpleNamespace(config=config, output=output, state=state)
            with self.assertRaises(ValueError):
                MODULE.restore_changes(args)

    def test_mixed_case_option_does_not_create_duplicate(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            source = base / "waydroid.cfg"
            output = base / "output.cfg"
            state = base / "state.json"
            source.write_text(
                "[waydroid]\nMount_Overlays = False\n", encoding="utf-8"
            )
            args = SimpleNamespace(
                config=source,
                output=output,
                state=state,
                root_workaround=False,
                hires=True,
            )
            MODULE.apply_changes(args)
            parser = configparser.ConfigParser()
            parser.read(output)
            self.assertEqual(parser["waydroid"]["mount_overlays"], "True")
            self.assertEqual(len(parser["waydroid"]), 1)


class FakeWaydroidRunner:
    def __init__(self, initial_value: str = "", running: bool = True):
        self.value = initial_value
        self.running = running
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str], timeout: float = 10.0):
        self.calls.append(list(cmd))
        if cmd[1:] == ["status"]:
            state = "RUNNING" if self.running else "STOPPED"
            return MODULE.CommandResult(0, f"Session:\t{state}\nContainer:\t{state}\n")
        if cmd[1:4] == ["prop", "get", MODULE.FAKE_WIFI_PROPERTY]:
            return MODULE.CommandResult(0, f"{self.value}\n" if self.value else "")
        if cmd[1:4] == ["prop", "set", MODULE.FAKE_WIFI_PROPERTY]:
            self.value = cmd[4]
            return MODULE.CommandResult(0, "")
        return MODULE.CommandResult(1, "", f"unexpected cmd: {cmd}")


class FakeWifiTests(unittest.TestCase):
    def test_parse_add_and_remove_preserve_other_packages(self):
        self.assertEqual(
            MODULE.parse_fake_wifi_packages(" com.a , , com.b, com.a "),
            ["com.a", "com.b"],
        )
        new_val, changed = MODULE.add_fake_wifi_package("")
        self.assertTrue(changed)
        self.assertEqual(new_val, "com.apple.android.music")

        new_val, changed = MODULE.add_fake_wifi_package("com.foo.app, com.bar.app")
        self.assertTrue(changed)
        self.assertEqual(new_val, "com.foo.app,com.bar.app,com.apple.android.music")

        # Idempotent when already present
        same_val, changed = MODULE.add_fake_wifi_package(new_val)
        self.assertFalse(changed)
        self.assertEqual(same_val, new_val)

        # Never replaces or appends to existing global wildcard
        wild_val, changed = MODULE.add_fake_wifi_package("*")
        self.assertFalse(changed)
        self.assertEqual(wild_val, "*")

        # Remove strips only Apple Music and keeps other packages
        removed_val, removed = MODULE.remove_fake_wifi_package(
            "com.foo.app,com.apple.android.music,com.bar.app"
        )
        self.assertTrue(removed)
        self.assertEqual(removed_val, "com.foo.app,com.bar.app")

    def test_rejects_android_91_byte_property_overflow(self):
        long_existing = ",".join(f"com.example.pkg{i:02d}" for i in range(5))
        self.assertGreater(
            len(f"{long_existing},{MODULE.APPLE_MUSIC_PACKAGE}".encode("utf-8")), 91
        )
        with self.assertRaises(ValueError):
            MODULE.add_fake_wifi_package(long_existing)

    def test_apply_idempotent_and_exact_restore_from_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "waydroid-fake-wifi.json"
            runner = FakeWaydroidRunner(initial_value="")

            self.assertEqual(MODULE.apply_fake_wifi(state, runner=runner), 0)
            self.assertEqual(runner.value, "com.apple.android.music")
            self.assertEqual(MODULE.status_fake_wifi(state, check=True, runner=runner), 0)

            # Second apply is idempotent and keeps original_value=""
            self.assertEqual(MODULE.apply_fake_wifi(state, runner=runner), 0)
            saved = json.loads(state.read_text(encoding="utf-8"))
            self.assertEqual(saved["original_value"], "")
            self.assertTrue(saved["added_package"])

            # Restore returns exact empty value and removes state file
            self.assertEqual(MODULE.restore_fake_wifi(state, runner=runner), 0)
            self.assertEqual(runner.value, "")
            self.assertFalse(state.exists())
            self.assertEqual(MODULE.status_fake_wifi(state, check=True, runner=runner), 1)

    def test_apply_and_restore_preserve_preexisting_and_later_packages(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "waydroid-fake-wifi.json"
            runner = FakeWaydroidRunner(initial_value="com.example.one")

            self.assertEqual(MODULE.apply_fake_wifi(state, runner=runner), 0)
            self.assertEqual(runner.value, "com.example.one,com.apple.android.music")

            # Simulate user adding another package later
            runner.value = "com.example.one,com.apple.android.music,com.example.two"
            self.assertEqual(MODULE.restore_fake_wifi(state, runner=runner), 0)
            self.assertEqual(runner.value, "com.example.one,com.example.two")
            self.assertFalse(state.exists())

    def test_restore_leaves_preexisting_apple_music_or_wildcard_untouched(self):
        for initial in ("com.apple.android.music", "*"):
            with tempfile.TemporaryDirectory() as directory:
                state = Path(directory) / "waydroid-fake-wifi.json"
                runner = FakeWaydroidRunner(initial_value=initial)
                self.assertEqual(MODULE.apply_fake_wifi(state, runner=runner), 0)
                saved = json.loads(state.read_text(encoding="utf-8"))
                self.assertFalse(saved["added_package"])
                self.assertEqual(MODULE.restore_fake_wifi(state, runner=runner), 0)
                self.assertEqual(runner.value, initial)
                self.assertFalse(state.exists())

    def test_fails_cleanly_when_waydroid_session_stopped(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "waydroid-fake-wifi.json"
            runner = FakeWaydroidRunner(running=False)
            with self.assertRaises(RuntimeError):
                MODULE.apply_fake_wifi(state, runner=runner)
            self.assertFalse(state.exists())

    def test_rejects_corrupted_fake_wifi_state(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "waydroid-fake-wifi.json"
            state.write_text(json.dumps({"version": 1, "package": "*"}), encoding="utf-8")
            runner = FakeWaydroidRunner()
            with self.assertRaises(ValueError):
                MODULE.restore_fake_wifi(state, runner=runner)

    def test_b9_reapply_after_external_add_removal_or_wildcard_preserves_other_packages(self):
        # 1. Start empty -> apply -> external append com.other -> reapply (no-op) -> restore keeps com.other
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "waydroid-fake-wifi.json"
            runner = FakeWaydroidRunner(initial_value="")
            self.assertEqual(MODULE.apply_fake_wifi(state, runner=runner), 0)
            runner.value = "com.apple.android.music,com.other"
            self.assertEqual(MODULE.apply_fake_wifi(state, runner=runner), 0)
            self.assertEqual(MODULE.restore_fake_wifi(state, runner=runner), 0)
            self.assertEqual(runner.value, "com.other")
            self.assertFalse(state.exists())

        # 2. User replaces list with com.other (removing Apple Music) -> reapply adds it back -> restore keeps com.other
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "waydroid-fake-wifi.json"
            runner = FakeWaydroidRunner(initial_value="com.initial")
            self.assertEqual(MODULE.apply_fake_wifi(state, runner=runner), 0)
            runner.value = "com.other"
            self.assertEqual(MODULE.apply_fake_wifi(state, runner=runner), 0)
            self.assertEqual(runner.value, "com.other,com.apple.android.music")
            self.assertEqual(MODULE.restore_fake_wifi(state, runner=runner), 0)
            self.assertEqual(runner.value, "com.other")

        # 3. Pre-existing wildcard -> user later changes to com.other -> reapply adds Apple Music -> restore keeps com.other
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "waydroid-fake-wifi.json"
            runner = FakeWaydroidRunner(initial_value="*")
            self.assertEqual(MODULE.apply_fake_wifi(state, runner=runner), 0)
            runner.value = "com.other"
            self.assertEqual(MODULE.apply_fake_wifi(state, runner=runner), 0)
            self.assertEqual(runner.value, "com.other,com.apple.android.music")
            self.assertEqual(MODULE.restore_fake_wifi(state, runner=runner), 0)
            self.assertEqual(runner.value, "com.other")

        # 4. State is saved BEFORE mutating Android property (private 0600 file)
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "waydroid-fake-wifi.json"

            class FailReadbackRunner(FakeWaydroidRunner):
                def __call__(self, cmd, timeout=10.0):
                    if cmd[1:4] == ["prop", "set", MODULE.FAKE_WIFI_PROPERTY]:
                        self.value = cmd[4]
                        return MODULE.CommandResult(0, "")
                    if cmd[1:4] == ["prop", "get", MODULE.FAKE_WIFI_PROPERTY] and self.value:
                        return MODULE.CommandResult(1, "", "readback failure")
                    return super().__call__(cmd, timeout)

            runner = FailReadbackRunner(initial_value="")
            with self.assertRaises(RuntimeError):
                MODULE.apply_fake_wifi(state, runner=runner)
            self.assertTrue(state.is_file())
            self.assertEqual(state.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
