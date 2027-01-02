import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
FEDORA_INSTALLER = ROOT / "install-fedora.sh"
UBUNTU_INSTALLER = ROOT / "install.sh"
UBUNTU_VERIFY = ROOT / "verify.sh"
UBUNTU_UNINSTALL = ROOT / "uninstall.sh"


def write_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


class FedoraInstallerHarness:
    """Isolated HOME + mocked system commands for hermetic install-fedora.sh tests."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path
        self.home = tmp_path / "home"
        self.xdg_config = tmp_path / "xdg_config"
        self.xdg_state = tmp_path / "xdg_state"
        self.xdg_cache = tmp_path / "xdg_cache"
        self.mock_bin = tmp_path / "bin"
        self.mock_var = tmp_path / "mock_var"
        self.log_file = tmp_path / "commands.log"
        self.os_release = tmp_path / "os-release"
        self.waydroid_cfg = tmp_path / "waydroid.cfg"
        self.vendor_img = tmp_path / "vendor.img"
        self.leases_file = tmp_path / "dnsmasq.leases"

        for d in (
            self.home,
            self.xdg_config,
            self.xdg_state,
            self.xdg_cache,
            self.mock_bin,
            self.mock_var,
        ):
            d.mkdir(parents=True, exist_ok=True)

        self.os_release.write_text('NAME="Fedora Linux"\nID=fedora\nVERSION_ID=45\n', encoding="utf-8")
        self.waydroid_cfg.write_text("[waydroid]\nmount_overlays = True\n", encoding="utf-8")
        self.vendor_img.write_bytes(b"synthetic-vendor-img")
        self.leases_file.write_text("1700000000 02:00:00:00:00:01 192.168.240.112 WayDroid 01\n", encoding="utf-8")

        self.state_file = self.mock_var / "mock_state.json"
        self.save_mock_state(
            {
                "service_enabled": "not-found",
                "service_active": "inactive",
                "systemctl_bus_ok": True,
                "selinux": "Enforcing",
                "waydroid_running": True,
                "vendor_supported": True,
                "audio_mode": "stock",
                "fake_wifi": "",
                "prop_width": "",
                "prop_height": "",
                "max_cached": "null",
                "packages": {
                    "com.google.android.googlequicksearchbox": 0,
                    "com.google.android.apps.messaging": 0,
                    "com.google.android.ims": 0,
                    "com.google.android.syncadapters.calendar": 0,
                    "com.google.android.projection.gearhead": 0,
                    "com.stevesoltys.seedvault": 0,
                    "com.google.android.tts": 0,
                },
                "dnf_installs_missing_adb": True,
            }
        )
        self._install_mock_commands()

    def save_mock_state(self, data: dict) -> None:
        self.state_file.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def load_mock_state(self) -> dict:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def read_log(self) -> list[str]:
        if not self.log_file.is_file():
            return []
        return self.log_file.read_text(encoding="utf-8").splitlines()

    def _install_mock_commands(self) -> None:
        state_path = str(self.state_file)
        log_path = str(self.log_file)
        mock_bin = str(self.mock_bin)

        # Wrapper python that intercepts patch_waydroid_hires.inspect_vendor_image
        # and waydroid_audio.py status/apply cleanly while delegating everything else
        # to real /usr/bin/python3.
        write_executable(
            self.mock_bin / "mock_python3",
            f"""#!/usr/bin/python3
import json, os, pathlib, subprocess, sys

STATE = pathlib.Path({state_path!r})
LOG = pathlib.Path({log_path!r})

def log(msg):
    with LOG.open("a", encoding="utf-8") as f:
        f.write(msg + "\\n")

args = sys.argv[1:]
# Intercept inline vendor compatibility check from install-fedora.sh
if len(args) >= 3 and args[0] == "-" and args[2].endswith("vendor.img"):
    st = json.loads(STATE.read_text(encoding="utf-8"))
    if st.get("vendor_supported", True):
        raise SystemExit(0)
    print("Unsupported Waydroid vendor image: synthetic mismatch", file=sys.stderr)
    raise SystemExit(1)

# Intercept waydroid_audio.py invocations
if args and args[0].endswith("waydroid_audio.py"):
    st = json.loads(STATE.read_text(encoding="utf-8"))
    sub = args[1] if len(args) > 1 else ""
    log("waydroid_audio " + " ".join(args[1:]))
    if sub == "status":
        mode = st.get("audio_mode", "stock")
        override = st.get("audio_status_override")
        if override is not None:
            payload = dict(override)
        else:
            cls = "clean_stock" if mode == "stock" else "active_mode"
            vendor_ok = st.get("vendor_supported", True)
            payload = {{
                "classification": cls,
                "mode": mode,
                "phase": "committed",
                "mount_overlays": "True",
                "mount_overlays_enabled": True,
                "overlay_files": {{}},
                "missing_owned_overlays": [],
                "unrelated_overlays": st.get("unrelated_overlays", []),
                "overlay_rw_shadows": [],
                "leftover_stage_files": [],
                "conflicts": [],
                "conflict_kind": None,
                "stale_reasons": [],
                "safe_stock_cleanup_allowed": True,
                "image_updates": {{
                    "vendor_audio_changed": False,
                    "vendor_image_changed": False,
                    "system_image_changed": False,
                }},
                "system_image": {{"present": True}},
                "vendor": {{
                    "supported": vendor_ok,
                    "profile": "synthetic-profile-v1" if vendor_ok else None,
                    "reason": None if vendor_ok else "synthetic mismatch",
                }},
                "vendor_error": None,
                "mounted": {{"mounted": True, "verified": True, "mismatches": []}},
                "warnings": st.get("audio_warnings", []),
                "recovery_hints": [],
                "last_error": None,
            }}
        if "--json" in args:
            print(json.dumps(payload))
        else:
            print(f"classification: {{payload['classification']}}")
            print(f"mode: {{payload['mode']}}")
            print(f"phase: {{payload['phase']}}")
            print(f"mount_overlays: {{payload['mount_overlays']}}")
            if payload["mounted"].get("mounted"):
                print(f"mounted_verified: {{payload['mounted']['verified']}}")
        raise SystemExit(0)
    if sub == "apply":
        idx = args.index("--mode") + 1
        target = args[idx]
        if st.get("audio_apply_fail_on_mode") == target:
            print(f"ERROR: simulated apply failure for {{target}}", file=sys.stderr)
            raise SystemExit(1)
        st["audio_mode"] = target
        if target == "stock":
            st.pop("audio_status_override", None)
        STATE.write_text(json.dumps(st), encoding="utf-8")
        if st.get("audio_restart_fail"):
            print(json.dumps({{"changed": True, "committed": True, "mode": target, "restart_error": "simulated start fail"}}))
            raise SystemExit(2)
        print(json.dumps({{"changed": True, "committed": True, "mode": target}}))
        raise SystemExit(0)

# Delegate real scripts (waydroid_config.py, waydroid_resources.py, dbus/GLib checks)
os.execv("/usr/bin/python3", ["/usr/bin/python3", *args])
""",
        )

        # sudo mock: records and runs command directly (unprivileged in test root)
        write_executable(
            self.mock_bin / "sudo",
            f"""#!/usr/bin/env bash
printf 'sudo %s\\n' "$*" >> {log_path!r}
exec "$@"
""",
        )

        # dnf mock
        write_executable(
            self.mock_bin / "dnf",
            f"""#!/usr/bin/python3
import json, pathlib, sys
STATE = pathlib.Path({state_path!r})
LOG = pathlib.Path({log_path!r})
MOCK_BIN = pathlib.Path({mock_bin!r})
with LOG.open("a", encoding="utf-8") as f:
    f.write("dnf " + " ".join(sys.argv[1:]) + "\\n")
st = json.loads(STATE.read_text(encoding="utf-8"))
if "android-tools" in sys.argv and st.get("dnf_installs_missing_adb", True):
    adb = MOCK_BIN / "adb"
    adb.write_text((MOCK_BIN / "adb.template").read_text(encoding="utf-8"), encoding="utf-8")
    adb.chmod(0o755)
raise SystemExit(0)
""",
        )

        # getenforce mock
        write_executable(
            self.mock_bin / "getenforce",
            f"""#!/usr/bin/python3
import json, pathlib
st = json.loads(pathlib.Path({state_path!r}).read_text(encoding="utf-8"))
print(st.get("selinux", "Enforcing"))
""",
        )

        # systemctl mock
        write_executable(
            self.mock_bin / "systemctl",
            f"""#!/usr/bin/python3
import json, pathlib, sys
STATE = pathlib.Path({state_path!r})
LOG = pathlib.Path({log_path!r})
args = sys.argv[1:]
st = json.loads(STATE.read_text(encoding="utf-8"))
with LOG.open("a", encoding="utf-8") as f:
    f.write("systemctl " + " ".join(args) + "\\n")
if "--user" in args and not st.get("systemctl_bus_ok", True):
    raise SystemExit(1)
if "list-units" in args:
    raise SystemExit(0)
if "daemon-reload" in args:
    rc = int(st.get("daemon_reload_rc", 0))
    raise SystemExit(rc)
if "is-enabled" in args:
    val = st.get("service_enabled", "not-found")
    print(val)
    raise SystemExit(0 if val == "enabled" else 1)
if "is-active" in args:
    val = st.get("service_active", "inactive")
    if "--quiet" not in args:
        print(val)
    raise SystemExit(0 if val == "active" else 3)
if "enable" in args:
    st["service_enabled"] = "enabled"
    if "--now" in args:
        st["service_active"] = "active"
        st["service_pid"] = int(st.get("service_pid", 1000)) + 1
    STATE.write_text(json.dumps(st), encoding="utf-8")
    raise SystemExit(0)
if "disable" in args:
    st["service_enabled"] = "disabled"
    if "--now" in args:
        st["service_active"] = "inactive"
    STATE.write_text(json.dumps(st), encoding="utf-8")
    raise SystemExit(0)
if "start" in args:
    st["service_active"] = "active"
    st["service_pid"] = int(st.get("service_pid", 1000)) + 1
    STATE.write_text(json.dumps(st), encoding="utf-8")
    raise SystemExit(0)
if "restart" in args:
    if "pipewire.service" in args or "wireplumber.service" in args:
        if st.get("pipewire_restart_fail"):
            raise SystemExit(1)
        raise SystemExit(0)
    if st.get("pipewire_restart_fail"):
        raise SystemExit(1)
    rc = int(st.get("bridge_restart_rc", 0))
    if rc != 0:
        raise SystemExit(rc)
    st["service_active"] = "active"
    st["service_pid"] = int(st.get("service_pid", 1000)) + 1
    STATE.write_text(json.dumps(st), encoding="utf-8")
    raise SystemExit(0)
raise SystemExit(0)
""",
        )

        # waydroid mock
        write_executable(
            self.mock_bin / "waydroid",
            f"""#!/usr/bin/python3
import json, pathlib, sys
STATE = pathlib.Path({state_path!r})
LOG = pathlib.Path({log_path!r})
args = sys.argv[1:]
st = json.loads(STATE.read_text(encoding="utf-8"))
with LOG.open("a", encoding="utf-8") as f:
    f.write("waydroid " + " ".join(args) + "\\n")
if args[:1] == ["status"]:
    if st.get("waydroid_running", True):
        print("Session:\\tRUNNING")
        print("Container:\\tRUNNING")
        print("IP address:\\t192.168.240.112")
    else:
        print("Session:\\tSTOPPED")
    raise SystemExit(0)
if args[:2] == ["prop", "get"] and len(args) >= 3:
    key = args[2]
    mapping = {{
        "persist.waydroid.fake_wifi": st.get("fake_wifi", ""),
        "persist.waydroid.width": st.get("prop_width", ""),
        "persist.waydroid.height": st.get("prop_height", ""),
    }}
    print(mapping.get(key, ""))
    raise SystemExit(0)
if args[:2] == ["prop", "set"] and len(args) >= 4:
    key, val = args[2], args[3]
    if key == "persist.waydroid.fake_wifi":
        st["fake_wifi"] = val
    elif key == "persist.waydroid.width":
        st["prop_width"] = val
    elif key == "persist.waydroid.height":
        st["prop_height"] = val
    STATE.write_text(json.dumps(st), encoding="utf-8")
    raise SystemExit(0)
raise SystemExit(0)
""",
        )

        adb_script = f"""#!/usr/bin/python3
import json, pathlib, sys
STATE = pathlib.Path({state_path!r})
LOG = pathlib.Path({log_path!r})
args = sys.argv[1:]
st = json.loads(STATE.read_text(encoding="utf-8"))
with LOG.open("a", encoding="utf-8") as f:
    f.write("adb " + " ".join(args) + "\\n")
if args[:1] == ["connect"]:
    print("connected")
    raise SystemExit(0)
if "-s" in args:
    i = args.index("-s")
    args = args[i+2:]
if args[:1] == ["get-state"]:
    print("device")
    raise SystemExit(0)
if args[:1] == ["shell"]:
    sh = args[1:]
    if sh[:2] == ["getprop", "waydroid.display_scale"]:
        print("1.5")
        raise SystemExit(0)
    if sh[:2] == ["wm", "size"]:
        print("Physical size: 1920x1080")
        raise SystemExit(0)
    if sh[:3] == ["device_config", "get", "activity_manager"]:
        print(st.get("max_cached", "null"))
        raise SystemExit(0)
    if sh[:3] == ["device_config", "put", "activity_manager"]:
        st["max_cached"] = sh[4]
        STATE.write_text(json.dumps(st), encoding="utf-8")
        raise SystemExit(0)
    if sh[:3] == ["device_config", "delete", "activity_manager"]:
        st["max_cached"] = "null"
        STATE.write_text(json.dumps(st), encoding="utf-8")
        raise SystemExit(0)
    if sh[:2] == ["pm", "path"]:
        pkg = sh[2]
        if pkg == "com.apple.android.music" or pkg in st.get("packages", {{}}):
            print(f"package:/app/{{pkg}}/base.apk")
            raise SystemExit(0)
        raise SystemExit(1)
    if sh[:2] == ["dumpsys", "package"]:
        pkg = sh[2]
        code = st.get("packages", {{}}).get(pkg)
        if code is None:
            print(f"Unable to find package: {{pkg}}")
        else:
            print(f"User 0: ceDataInode=1 installed=true hidden=false stopped=false enabled={{code}}")
        raise SystemExit(0)
    if sh[:2] == ["pm", "disable-user"]:
        pkg = sh[-1]
        st["packages"][pkg] = 3
        STATE.write_text(json.dumps(st), encoding="utf-8")
        raise SystemExit(0)
    if sh[:2] == ["pm", "default-state"]:
        pkg = sh[-1]
        st["packages"][pkg] = 0
        STATE.write_text(json.dumps(st), encoding="utf-8")
        raise SystemExit(0)
    if sh[:2] == ["pm", "enable"]:
        pkg = sh[-1]
        st["packages"][pkg] = 1
        STATE.write_text(json.dumps(st), encoding="utf-8")
        raise SystemExit(0)
    if sh[:2] == ["dumpsys", "activity"]:
        print("CUR_MAX_CACHED_PROCESSES=8 CUR_MAX_EMPTY_PROCESSES=4")
        raise SystemExit(0)
    if sh[:2] == ["cat", "/proc/sys/kernel/pid_max"]:
        val = st.get("container_pid_max", "65535")
        if val:
            print(val)
        raise SystemExit(0)
raise SystemExit(0)
"""
        write_executable(self.mock_bin / "adb", adb_script)
        write_executable(self.mock_bin / "adb.template", adb_script)

        # Lightweight stubs for debugfs/findmnt/journalctl
        write_executable(self.mock_bin / "debugfs", "#!/usr/bin/env bash\nexit 0\n")
        write_executable(self.mock_bin / "findmnt", "#!/usr/bin/env bash\nexit 1\n")
        write_executable(self.mock_bin / "journalctl", "#!/usr/bin/env bash\nexit 0\n")

    def env(self, extra: dict[str, str] | None = None, *, include_system_bin: bool = True) -> dict[str, str]:
        base_path = str(self.mock_bin)
        if include_system_bin:
            base_path = f"{self.mock_bin}:/usr/bin:/bin"
        env = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg_config),
            "XDG_STATE_HOME": str(self.xdg_state),
            "XDG_CACHE_HOME": str(self.xdg_cache),
            "WAYLAND_DISPLAY": "wayland-0",
            "XDG_SESSION_TYPE": "wayland",
            "PATH": base_path,
            "WAM_OS_RELEASE": str(self.os_release),
            "WAM_PYTHON": str(self.mock_bin / "mock_python3"),
            "WAM_WAYDROID_CONFIG": str(self.waydroid_cfg),
            "WAM_VENDOR_IMAGE": str(self.vendor_img),
            "WAM_LEASES_FILE": str(self.leases_file),
        }
        if extra:
            env.update(extra)
        return env

    def run(
        self,
        args: list[str],
        *,
        script: Path = FEDORA_INSTALLER,
        extra_env: dict[str, str] | None = None,
        include_system_bin: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(script), *args],
            stdin=subprocess.DEVNULL,
            env=self.env(extra_env, include_system_bin=include_system_bin),
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )


class InstallFedoraTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.h = FedoraInstallerHarness(Path(self.tmp.name))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_artwork_dex_install_upgrade_and_restore(self):
        dex = self.h.home / '.local/lib/waydroid-apple-music/waydroid_media_artwork.dex'
        dex.parent.mkdir(parents=True)
        dex.write_bytes(b'pre-existing dex')
        self.assertEqual(self.h.run([]).returncode, 0)
        self.assertEqual(dex.read_bytes(), (ROOT / 'src/waydroid_media_artwork.dex').read_bytes())
        self.assertEqual(self.h.run([]).returncode, 0)
        self.assertEqual(self.h.run(['--uninstall']).returncode, 0)
        self.assertEqual(dex.read_bytes(), b'pre-existing dex')

    def test_artwork_dex_user_edit_survives_upgrade_and_uninstall(self):
        dex = self.h.home / '.local/lib/waydroid-apple-music/waydroid_media_artwork.dex'
        self.assertEqual(self.h.run([]).returncode, 0)
        dex.write_bytes(b'user edit')
        self.assertEqual(self.h.run([]).returncode, 0)
        self.assertEqual(dex.read_bytes(), b'user edit')
        self.assertEqual(self.h.run(['--uninstall']).returncode, 0)
        self.assertEqual(dex.read_bytes(), b'user edit')

    def test_fresh_stock_install_verify_and_repeated_uninstall(self):
        res = self.h.run([])
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertIn("Fedora setup complete (audio mode: stock)", res.stdout)

        # Clean stock install uses ZERO sudo calls and installs no 192 PipeWire drop-in
        logs = self.h.read_log()
        self.assertFalse(any(line.startswith("sudo ") for line in logs), logs)
        self.assertFalse(any("restart pipewire.service" in line for line in logs), logs)

        bridge = self.h.home / ".local/lib/waydroid-apple-music/waydroid_apple_mpris.py"
        env_file = self.h.xdg_config / "waydroid-apple-music/bridge.env"
        unit = self.h.xdg_config / "systemd/user/waydroid-apple-mpris.service"
        dropin = self.h.xdg_config / "pipewire/pipewire.conf.d/99-waydroid-apple-music-hires.conf"
        state_dir = self.h.xdg_state / "waydroid-apple-music/fedora"

        self.assertTrue(bridge.is_file())
        self.assertTrue(env_file.is_file())
        self.assertTrue(unit.is_file())
        self.assertFalse(dropin.exists())
        self.assertEqual((state_dir / "mode").read_text(encoding="utf-8").strip(), "stock")

        env_text = env_file.read_text(encoding="utf-8")
        self.assertIn("WAYDROID_APPLE_MPRIS_CATALOG_ARTWORK=0", env_text)
        self.assertIn("WAYDROID_APPLE_MPRIS_FORCE_VOLUME=0", env_text)
        self.assertIn("WAYDROID_APPLE_MPRIS_AUDIO_WATCHDOG=0", env_text)

        # --verify passes
        ver = self.h.run(["--verify"])
        self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
        self.assertIn("OK: SELinux is Enforcing", ver.stdout)
        self.assertIn("OK: no global 192 kHz PipeWire clock override (mode: stock)", ver.stdout)

        # --uninstall removes installed files & state cleanly
        un1 = self.h.run(["--uninstall"])
        self.assertEqual(un1.returncode, 0, un1.stdout + un1.stderr)
        self.assertFalse(bridge.exists())
        self.assertFalse(env_file.exists())
        self.assertFalse(unit.exists())
        self.assertFalse(state_dir.exists())

        # Repeated --uninstall is an idempotent no-op
        un2 = self.h.run(["--uninstall"])
        self.assertEqual(un2.returncode, 0)
        self.assertIn("Nothing was removed", un2.stdout)

    def test_refusals_non_fedora_no_wayland_no_bus_and_uninitialized_waydroid(self):
        # 1. Non-Fedora OS
        self.h.os_release.write_text('ID=ubuntu\nVERSION_ID="26.04"\n', encoding="utf-8")
        r = self.h.run([])
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Fedora Linux", r.stderr)
        self.h.os_release.write_text('ID=fedora\nVERSION_ID=45\n', encoding="utf-8")

        # 2. Missing Wayland session
        r = self.h.run([], extra_env={"WAYLAND_DISPLAY": "", "XDG_SESSION_TYPE": "x11"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Wayland", r.stderr)

        # 3. Missing systemd user bus
        st = self.h.load_mock_state()
        st["systemctl_bus_ok"] = False
        self.h.save_mock_state(st)
        r = self.h.run([])
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("systemd --user", r.stderr)
        st["systemctl_bus_ok"] = True
        self.h.save_mock_state(st)

        # 4. Uninitialized Waydroid -> Stage 1 guidance, nothing written
        self.h.vendor_img.unlink()
        r = self.h.run([])
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("sudo waydroid init -s GAPPS", r.stderr)
        self.assertFalse((self.h.xdg_state / "waydroid-apple-music/fedora").exists())

    def test_missing_dependency_dnf_consent_and_recheck(self):
        # Hide real /usr/bin/adb by building a minimal bin dir with essential coreutils symlinks
        # but NO adb in PATH.
        core_bin = self.h.root / "core_bin"
        core_bin.mkdir()
        for tool in ("awk", "bash", "cat", "chmod", "cp", "dirname", "flock", "grep", "head",
                     "install", "mkdir", "mktemp", "rm", "rmdir", "sed", "sha256sum",
                     "stat", "tail", "timeout", "touch", "tr"):
            src = Path("/usr/bin") / tool
            if src.exists():
                (core_bin / tool).symlink_to(src)
        (self.h.mock_bin / "adb").unlink()
        restricted_path = f"{self.h.mock_bin}:{core_bin}"

        # Without --yes (non-interactive): declines dnf and aborts cleanly
        r_decline = self.h.run([], extra_env={"PATH": restricted_path}, include_system_bin=False)
        self.assertNotEqual(r_decline.returncode, 0)
        self.assertIn("android-tools", r_decline.stdout + r_decline.stderr)

        # If dnf runs but still fails to provide adb, post-dnf recheck rejects it
        st = self.h.load_mock_state()
        st["dnf_installs_missing_adb"] = False
        self.h.save_mock_state(st)
        r_missing = self.h.run(["--yes"], extra_env={"PATH": restricted_path}, include_system_bin=False)
        self.assertNotEqual(r_missing.returncode, 0)
        self.assertIn("still missing after dnf install", r_missing.stderr)

        # With --yes and dnf installing android-tools: recheck passes and install succeeds
        st["dnf_installs_missing_adb"] = True
        self.h.save_mock_state(st)
        r_ok = self.h.run(["--yes"], extra_env={"PATH": restricted_path}, include_system_bin=False)
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        self.assertTrue(any("dnf install -y android-tools" in line for line in self.h.read_log()))

    def test_mode_switches_fixed192_consent_unmanaged_refusal_and_rollback(self):
        dropin = self.h.xdg_config / "pipewire/pipewire.conf.d/99-waydroid-apple-music-hires.conf"
        state_dir = self.h.xdg_state / "waydroid-apple-music/fedora"

        # 1. Install pcm32-48: calls waydroid_audio, no PipeWire drop-in, no audio restart
        r1 = self.h.run(["--mode", "pcm32-48"])
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        self.assertEqual((state_dir / "mode").read_text(encoding="utf-8").strip(), "pcm32-48")
        self.assertFalse(dropin.exists())
        self.assertEqual(self.h.load_mock_state()["audio_mode"], "pcm32-48")
        self.assertFalse(any("restart pipewire.service" in l for l in self.h.read_log()))

        # 2. Repeat without --mode preserves pcm32-48
        r_rep = self.h.run([])
        self.assertEqual(r_rep.returncode, 0, r_rep.stdout + r_rep.stderr)
        self.assertEqual((state_dir / "mode").read_text(encoding="utf-8").strip(), "pcm32-48")

        # 3. fixed-192 without --accept-fixed-192 refuses non-interactively
        r_refuse = self.h.run(["--mode", "fixed-192", "--yes"])
        self.assertNotEqual(r_refuse.returncode, 0)
        self.assertIn("192 kHz", r_refuse.stdout)
        self.assertFalse(dropin.exists())
        self.assertEqual(self.h.load_mock_state()["audio_mode"], "pcm32-48")

        # 4. Unmanaged existing PipeWire drop-in blocks fixed-192 before writes
        dropin.parent.mkdir(parents=True, exist_ok=True)
        dropin.write_text("# user unmanaged file\n", encoding="utf-8")
        r_unmanaged = self.h.run(["--mode", "fixed-192", "--accept-fixed-192"])
        self.assertNotEqual(r_unmanaged.returncode, 0)
        self.assertIn("unmanaged existing PipeWire override", r_unmanaged.stderr)
        self.assertEqual(self.h.load_mock_state()["audio_mode"], "pcm32-48")
        dropin.unlink()

        # 5. Coordinated rollback if PipeWire drop-in write fails (read-only parent dir)
        dropin.parent.chmod(0o555)
        try:
            r_fail = self.h.run(["--mode", "fixed-192", "--accept-fixed-192"])
            self.assertNotEqual(r_fail.returncode, 0)
            self.assertIn("rolling back Waydroid audio to pcm32-48", r_fail.stderr)
            self.assertEqual(self.h.load_mock_state()["audio_mode"], "pcm32-48")
        finally:
            dropin.parent.chmod(0o755)

        # 6. Consented fixed-192 succeeds, installs drop-in and restarts audio
        r_192 = self.h.run(["--mode", "fixed-192", "--accept-fixed-192"])
        self.assertEqual(r_192.returncode, 0, r_192.stdout + r_192.stderr)
        self.assertTrue(dropin.is_file())
        self.assertIn("default.clock.rate = 192000", dropin.read_text(encoding="utf-8"))
        self.assertEqual(self.h.load_mock_state()["audio_mode"], "fixed-192")
        self.assertTrue(any("restart pipewire.service wireplumber.service" in l for l in self.h.read_log()))
        self.assertEqual(self.h.run(["--verify"]).returncode, 0)

        # 7. Switch fixed-192 -> stock restores drop-in and returns audio to stock
        r_stock = self.h.run(["--mode", "stock", "--yes"])
        self.assertEqual(r_stock.returncode, 0, r_stock.stdout + r_stock.stderr)
        self.assertFalse(dropin.exists())
        self.assertEqual(self.h.load_mock_state()["audio_mode"], "stock")
        self.assertEqual((state_dir / "mode").read_text(encoding="utf-8").strip(), "stock")

    def test_edited_file_preserved_on_repeat_and_uninstall_keeps_unresolved_state(self):
        env_file = self.h.xdg_config / "waydroid-apple-music/bridge.env"
        state_dir = self.h.xdg_state / "waydroid-apple-music/fedora"

        self.assertEqual(self.h.run(["--mode", "pcm32-48"]).returncode, 0)

        # User edits bridge.env externally
        custom = env_file.read_text(encoding="utf-8") + "# user custom tweak\n"
        env_file.write_text(custom, encoding="utf-8")

        # Repeat install respects edited file
        rep = self.h.run(["--artwork"])
        self.assertEqual(rep.returncode, 0, rep.stdout + rep.stderr)
        self.assertIn("Leaving user-edited file alone", rep.stdout)
        self.assertEqual(env_file.read_text(encoding="utf-8"), custom)

        # Uninstall restores audio FIRST (to stock), leaves edited bridge.env alone,
        # and keeps STATE_DIR because backups are unresolved!
        un = self.h.run(["--uninstall"])
        self.assertEqual(un.returncode, 0, un.stdout + un.stderr)
        self.assertEqual(self.h.load_mock_state()["audio_mode"], "stock")
        self.assertEqual(env_file.read_text(encoding="utf-8"), custom)
        self.assertTrue(state_dir.is_dir())
        self.assertIn("kept", un.stdout)

        # Verify audio restore ran before bridge service disable
        logs = self.h.read_log()
        audio_stock_idx = max(i for i, l in enumerate(logs) if "waydroid_audio apply --mode stock" in l)
        disable_idx = max(i for i, l in enumerate(logs) if "systemctl --user disable --now" in l)
        self.assertLess(audio_stock_idx, disable_idx)

    def test_fake_wifi_and_resource_optimizations_install_verify_and_restore(self):
        r = self.h.run(
            [
                "--fake-wifi",
                "--resolution",
                "1280x720",
                "--max-cached-processes",
                "8",
                "--disable-optional-packages",
            ]
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

        st = self.h.load_mock_state()
        self.assertEqual(st["fake_wifi"], "com.apple.android.music")
        self.assertEqual(st["prop_width"], "1280")
        self.assertEqual(st["prop_height"], "720")
        self.assertEqual(st["max_cached"], "8")
        self.assertTrue(all(code == 3 for code in st["packages"].values()))

        ver = self.h.run(["--verify"])
        self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
        self.assertIn("OK: Waydroid Wi-Fi emulation is enabled for Apple Music", ver.stdout)
        self.assertIn("OK: Waydroid resource optimizations match saved state", ver.stdout)

        un = self.h.run(["--uninstall"])
        self.assertEqual(un.returncode, 0, un.stdout + un.stderr)

        st_after = self.h.load_mock_state()
        self.assertEqual(st_after["fake_wifi"], "")
        self.assertEqual(st_after["prop_width"], "")
        self.assertEqual(st_after["prop_height"], "")
        self.assertEqual(st_after["max_cached"], "null")
        self.assertTrue(all(code == 0 for code in st_after["packages"].values()))
        self.assertFalse((self.h.xdg_state / "waydroid-apple-music/fedora").exists())

    def test_partial_install_recovery_and_preexisting_file_restore(self):
        state_dir = self.h.xdg_state / "waydroid-apple-music/fedora"
        backup_dir = state_dir / "backups"
        feature_dir = state_dir / "features"
        bridge = self.h.home / ".local/lib/waydroid-apple-music/waydroid_apple_mpris.py"
        env_file = self.h.xdg_config / "waydroid-apple-music/bridge.env"

        # Pre-existing user bridge.env before installer runs
        env_file.parent.mkdir(parents=True, exist_ok=True)
        env_file.write_text("# pre-existing user env\n", encoding="utf-8")
        env_file.chmod(0o600)

        # Simulate a partial/interrupted install: overlay applied & bridge.py written,
        # but unit file and mode file not written yet.
        backup_dir.mkdir(parents=True, exist_ok=True)
        feature_dir.mkdir(parents=True, exist_ok=True)
        (feature_dir / "audio-overlay").touch()
        st = self.h.load_mock_state()
        st["audio_mode"] = "pcm32-48"
        self.h.save_mock_state(st)

        bridge.parent.mkdir(parents=True, exist_ok=True)
        bridge.write_text("# partial bridge\n", encoding="utf-8")
        (backup_dir / "bridge.py.status").write_text("absent\n", encoding="utf-8")
        import hashlib
        (backup_dir / "bridge.py.installed-sha256").write_text(
            hashlib.sha256(b"# partial bridge\n").hexdigest() + "\n",
            encoding="utf-8",
        )

        # Uninstall from partial state restores audio to stock and cleans up safely
        un = self.h.run(["--uninstall"])
        self.assertEqual(un.returncode, 0, un.stdout + un.stderr)
        self.assertEqual(self.h.load_mock_state()["audio_mode"], "stock")
        self.assertFalse(bridge.exists())
        self.assertFalse(state_dir.exists())
        self.assertEqual(env_file.read_text(encoding="utf-8"), "# pre-existing user env\n")

        # Fresh install over pre-existing bridge.env backs it up and uninstall restores it
        r = self.h.run([])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("WAYDROID_APPLE_MPRIS_CATALOG_ARTWORK=0", env_file.read_text(encoding="utf-8"))
        un2 = self.h.run(["--uninstall"])
        self.assertEqual(un2.returncode, 0, un2.stdout + un2.stderr)
        self.assertEqual(env_file.read_text(encoding="utf-8"), "# pre-existing user env\n")

    def test_ubuntu_installer_smoke_regression(self):
        # Verify Ubuntu install.sh/verify.sh/uninstall.sh remain functional via shared helpers
        # (non-interactive prompt replies for stock bridge + fake-wifi + resources).
        stdin_answers = "n\nn\nn\nn\nn\nn\nn\nn\nn\nn\nn\n"
        # Use a pty-free check: pass --fake-wifi + --resolution? Ubuntu install.sh checks [[ ! -t 0 ]]
        # unless --all or a tty is present; verify with a pseudo-terminal via python pty!
        import pty

        master, slave = pty.openpty()
        try:
            proc = subprocess.Popen(
                ["bash", str(UBUNTU_INSTALLER), "--fake-wifi"],
                stdin=slave,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self.h.env(),
                text=True,
            )
            os.close(slave)
            os.write(master, stdin_answers.encode("utf-8"))
            out, err = proc.communicate(timeout=20)
        finally:
            os.close(master)

        self.assertEqual(proc.returncode, 0, out + err)
        self.assertEqual(self.h.load_mock_state()["fake_wifi"], "com.apple.android.music")

        v = self.h.run([], script=UBUNTU_VERIFY)
        self.assertEqual(v.returncode, 0, v.stdout + v.stderr)
        self.assertIn("OK: Waydroid Wi-Fi emulation is enabled for Apple Music", v.stdout)

        u = self.h.run([], script=UBUNTU_UNINSTALL)
        self.assertEqual(u.returncode, 0, u.stdout + u.stderr)
        self.assertEqual(self.h.load_mock_state()["fake_wifi"], "")
        self.assertFalse((self.h.xdg_state / "waydroid-apple-music").exists())

    def test_stage5_shared_status_preflight_verify_stale_interrupted_and_unrelated_overlays(self):
        # 1. Start in pcm32-48 with unrelated window-decor overlay preserved
        st = self.h.load_mock_state()
        st["unrelated_overlays"] = ["vendor/lib64/hw/hwcomposer.waydroid.so"]
        st["audio_warnings"] = ["Waydroid system.img changed since the audio overlay was applied; verify mounted audio and Apple Music playback."]
        self.h.save_mock_state(st)

        r_init = self.h.run(["--mode", "pcm32-48"])
        self.assertEqual(r_init.returncode, 0, r_init.stdout + r_init.stderr)
        self.assertIn("hwcomposer.waydroid.so", r_init.stdout)

        ver_ok = self.h.run(["--verify"])
        self.assertEqual(ver_ok.returncode, 0, ver_ok.stdout + ver_ok.stderr)
        self.assertIn("OK: unrelated Waydroid overlay(s) preserved: vendor/lib64/hw/hwcomposer.waydroid.so", ver_ok.stdout)
        self.assertIn("WARN: Waydroid system.img changed", ver_ok.stdout)

        # 2. Simulate vendor update to unknown build (stale overlay)
        st = self.h.load_mock_state()
        st["audio_status_override"] = {
            "classification": "stale",
            "mode": "pcm32-48",
            "phase": "committed",
            "mount_overlays": "True",
            "mount_overlays_enabled": True,
            "overlay_files": {},
            "missing_owned_overlays": [],
            "unrelated_overlays": ["vendor/lib64/hw/hwcomposer.waydroid.so"],
            "overlay_rw_shadows": [],
            "leftover_stage_files": [],
            "conflicts": [],
            "conflict_kind": None,
            "stale_reasons": ["vendor_updated_unsupported"],
            "safe_stock_cleanup_allowed": True,
            "vendor": {"supported": False, "profile": None, "reason": "unknown vendor build"},
            "vendor_error": None,
            "mounted": {"mounted": False, "verified": None, "mismatches": []},
            "warnings": [],
            "recovery_hints": ["Restore stock safely with: sudo /usr/bin/python3 scripts/waydroid_audio.py apply --mode stock"],
        }
        self.h.save_mock_state(st)

        ver_stale = self.h.run(["--verify"])
        self.assertNotEqual(ver_stale.returncode, 0)
        self.assertIn("FAIL: audio overlay status reports stale (vendor_updated_unsupported)", ver_stale.stdout)
        self.assertIn("WARN: recovery hint:", ver_stale.stdout)

        # Repeat install (preserving pcm32-48) refuses to patch unknown vendor image
        r_refuse = self.h.run([])
        self.assertNotEqual(r_refuse.returncode, 0)
        self.assertIn("Unsupported Waydroid vendor image", r_refuse.stderr)
        self.assertIn("--mode stock", r_refuse.stderr)

        # Explicit switch to stock is allowed and cleans up stale overlays safely
        r_stock = self.h.run(["--mode", "stock"])
        self.assertEqual(r_stock.returncode, 0, r_stock.stdout + r_stock.stderr)
        self.assertIn("safe stock cleanup", r_stock.stdout)
        self.assertEqual(self.h.load_mock_state()["audio_mode"], "stock")

        # 3. Simulate interrupted transaction -> blocks both apply and verify
        st = self.h.load_mock_state()
        st["audio_status_override"] = {
            "classification": "interrupted",
            "mode": "pcm32-48",
            "phase": "failed_rollback",
            "mount_overlays": "True",
            "mount_overlays_enabled": True,
            "overlay_files": {},
            "missing_owned_overlays": [],
            "unrelated_overlays": [],
            "overlay_rw_shadows": [],
            "leftover_stage_files": [],
            "conflicts": [],
            "conflict_kind": None,
            "stale_reasons": [],
            "safe_stock_cleanup_allowed": False,
            "vendor": {"supported": True, "profile": "synthetic-profile-v1", "reason": None},
            "vendor_error": None,
            "mounted": {"mounted": False, "verified": None, "mismatches": []},
            "warnings": [],
            "recovery_hints": ["Run `sudo /usr/bin/python3 scripts/waydroid_audio.py recover`"],
        }
        self.h.save_mock_state(st)

        r_int = self.h.run(["--mode", "pcm32-48"])
        self.assertNotEqual(r_int.returncode, 0)
        self.assertIn("Interrupted Waydroid audio transaction", r_int.stderr)
        self.assertIn("waydroid_audio.py recover", r_int.stderr)

        ver_int = self.h.run(["--verify"])
        self.assertNotEqual(ver_int.returncode, 0)
        self.assertIn("FAIL: audio overlay status reports interrupted", ver_int.stdout)

        # 4. Simulate policy-only drift -> blocks apply and surfaces conflict
        st["audio_status_override"]["classification"] = "foreign_or_drift"
        st["audio_status_override"]["phase"] = "committed"
        st["audio_status_override"]["conflict_kind"] = "policy_only_drift"
        st["audio_status_override"]["conflicts"] = [
            "Managed overlay drifted or tampered at /var/lib/waydroid/overlay/vendor/etc/audio_policy_configuration.xml"
        ]
        st["audio_status_override"]["recovery_hints"] = [
            "Only vendor/etc/audio_policy_configuration.xml differs from the managed hash."
        ]
        self.h.save_mock_state(st)

        r_drift = self.h.run(["--mode", "pcm32-48"])
        self.assertNotEqual(r_drift.returncode, 0)
        self.assertIn("Conflicting or drifted Waydroid audio overlay", r_drift.stderr)
        self.assertIn("audio_policy_configuration.xml", r_drift.stderr)

    def test_b4_verify_mode_mismatch_invalid_mode_stock_preflight_and_real_producer(self):
        state_dir = self.h.xdg_state / "waydroid-apple-music/fedora"

        # 1. Install pcm32-48, then machine state reverts to stock -> --verify MUST fail!
        self.assertEqual(self.h.run(["--mode", "pcm32-48"]).returncode, 0)
        st = self.h.load_mock_state()
        st["audio_mode"] = "stock"
        self.h.save_mock_state(st)
        ver_mismatch = self.h.run(["--verify"])
        self.assertNotEqual(ver_mismatch.returncode, 0)
        self.assertIn("saved Fedora audio mode is pcm32-48", ver_mismatch.stdout)

        # 2. Invalid mode file MUST fail --verify and install (never silently default to stock)
        (state_dir / "mode").write_text("corrupted-mode\n", encoding="utf-8")
        ver_bad_mode = self.h.run(["--verify"])
        self.assertNotEqual(ver_bad_mode.returncode, 0)
        self.assertIn("mode file is invalid", ver_bad_mode.stdout)
        self.assertNotEqual(self.h.run(["--mode", "stock"]).returncode, 0)

        # 3. Fresh stock install MUST NOT bypass preflight on foreign overlay
        (state_dir / "mode").write_text("pcm32-48\n", encoding="utf-8")
        self.assertEqual(self.h.run(["--mode", "stock"]).returncode, 0)
        self.assertEqual(self.h.run(["--uninstall"]).returncode, 0)
        st = self.h.load_mock_state()
        st["audio_status_override"] = {
            "classification": "foreign_or_drift",
            "mode": "unknown",
            "visible_mode": "foreign_or_partial",
            "phase": "committed",
            "mount_overlays": "True",
            "mount_overlays_enabled": True,
            "overlay_files": {},
            "missing_owned_overlays": [],
            "unrelated_overlays": [],
            "overlay_rw_shadows": [],
            "leftover_stage_files": [],
            "conflicts": ["Foreign or legacy unmanaged overlay"],
            "conflict_kind": "foreign_overlay",
            "stale_reasons": [],
            "safe_stock_cleanup_allowed": False,
            "vendor": {"supported": True, "profile": "synthetic-profile-v1", "reason": None},
            "vendor_error": None,
            "mounted": {"mounted": False, "verified": None, "mismatches": []},
            "warnings": [],
            "recovery_hints": [],
        }
        self.h.save_mock_state(st)
        r_foreign = self.h.run([])
        self.assertNotEqual(r_foreign.returncode, 0)
        self.assertIn("Conflicting or drifted Waydroid audio overlay", r_foreign.stderr)

        # 4. Lost user state + explicit --mode stock cleans up active machine overlay
        st = self.h.load_mock_state()
        st.pop("audio_status_override", None)
        st["audio_mode"] = "pcm32-48"
        self.h.save_mock_state(st)
        # Implicit stock refuses to claim stock while machine overlay is active
        r_implicit = self.h.run([])
        self.assertNotEqual(r_implicit.returncode, 0)
        self.assertIn("Pass --mode stock explicitly", r_implicit.stderr)
        # Explicit --mode stock reconciles machine state to stock
        r_explicit_stock = self.h.run(["--mode", "stock"])
        self.assertEqual(r_explicit_stock.returncode, 0, r_explicit_stock.stdout + r_explicit_stock.stderr)
        self.assertEqual(self.h.load_mock_state()["audio_mode"], "stock")

        # 5. Real waydroid_audio.py producer + install-fedora.sh --verify consumer under unreadable root state
        real_root = self.h.root / "real_audio_root"
        wd_dir = real_root / "var" / "lib" / "waydroid"
        st_dir = real_root / "var" / "lib" / "waydroid-apple-music"
        (wd_dir / "images").mkdir(parents=True)
        (wd_dir / "overlay" / "vendor").mkdir(parents=True)
        (wd_dir / "overlay_rw" / "vendor").mkdir(parents=True)
        (wd_dir / "rootfs" / "vendor").mkdir(parents=True)
        (wd_dir / "waydroid.cfg").write_text("[waydroid]\nmount_overlays = True\n", encoding="utf-8")
        (wd_dir / "images" / "vendor.img").write_bytes(b"img")
        (wd_dir / "images" / "system.img").write_bytes(b"sys")
        st_dir.mkdir(mode=0o700, parents=True)
        os.chmod(st_dir, 0o700)

        # Wrapper python that runs REAL scripts/waydroid_audio.py status against real_root
        # while simulating an unreadable root 0700 state dir (PermissionError).
        real_py = self.h.mock_bin / "real_producer_python3"
        write_executable(
            real_py,
            f"""#!/usr/bin/python3
import json, os, pathlib, sys
from unittest import mock

args = sys.argv[1:]
if args and args[0].endswith("waydroid_audio.py") and len(args) > 1 and args[1] == "status":
    sys.path.insert(0, {str(ROOT / 'scripts')!r})
    import waydroid_audio as AUDIO
    paths = AUDIO.AudioPaths.from_root(pathlib.Path({str(real_root)!r}))
    class FakeOps(AUDIO.SystemOps):
        def is_rootfs_mounted(self):
            return False
    mgr = AUDIO.WaydroidAudioManager(
        paths=paths,
        ops=FakeOps(paths),
        expected_owner_uid=os.geteuid(),
        require_root=False,
        vendor_inspector=lambda _p: {{
            "vendor_image": str(paths.vendor_image),
            "supported": True,
            "profile": "waydroid-x86_64-lineage20-20261022",
            "source_sha256": {{
                "lib/hw/audio.primary.waydroid.so": "a" * 64,
                "lib64/hw/audio.primary.waydroid.so": "b" * 64,
                "etc/audio_policy_configuration.xml": "c" * 64,
            }},
            "reason": None,
        }},
    )
    with mock.patch.object(
        mgr, "_validate_existing_state_dir_readonly", side_effect=PermissionError("root 0700")
    ):
        res = mgr.status()
    print(json.dumps(res))
    raise SystemExit(0)
os.execv("/usr/bin/python3", ["/usr/bin/python3", *args])
""",
        )

        # Saved mode is stock, visible overlay is stock, root journal is unreadable -> exit 3 (INCOMPLETE, not 0!)
        ver_incomplete = self.h.run(
            ["--verify"], extra_env={"WAM_PYTHON": str(real_py)}
        )
        self.assertEqual(ver_incomplete.returncode, 3, ver_incomplete.stdout + ver_incomplete.stderr)
        self.assertIn("INCOMPLETE:", ver_incomplete.stdout)
        self.assertIn("sudo", ver_incomplete.stdout)

        # Saved mode is pcm32-48, visible overlay is stock -> FAIL (exit 1, not incomplete!)
        (state_dir / "mode").write_text("pcm32-48\n", encoding="utf-8")
        ver_real_mismatch = self.h.run(
            ["--verify"], extra_env={"WAM_PYTHON": str(real_py)}
        )
        self.assertEqual(ver_real_mismatch.returncode, 1, ver_real_mismatch.stdout + ver_real_mismatch.stderr)
        self.assertIn("visible overlay on disk is stock", ver_real_mismatch.stdout)

    def test_b8_pending_removal_converges_and_partial_install_preserves_preexisting_service(self):
        state_dir = self.h.xdg_state / "waydroid-apple-music/fedora"
        env_file = self.h.xdg_config / "waydroid-apple-music/bridge.env"

        # Pre-existing original bridge.env (tests both present & absent originals on retry!)
        env_file.parent.mkdir(parents=True, exist_ok=True)
        env_file.write_text("# original user bridge.env\n", encoding="utf-8")

        # 1. Install with fake-wifi, then uninstall while Waydroid is STOPPED
        self.assertEqual(self.h.run(["--fake-wifi"]).returncode, 0)
        st = self.h.load_mock_state()
        st["waydroid_running"] = False
        self.h.save_mock_state(st)

        un1 = self.h.run(["--uninstall"])
        self.assertEqual(un1.returncode, 0, un1.stdout + un1.stderr)
        self.assertIn("Fedora removal incomplete", un1.stdout)
        self.assertTrue(state_dir.is_dir())
        # Original bridge.env already restored and its marker consumed
        self.assertEqual(env_file.read_text(encoding="utf-8"), "# original user bridge.env\n")

        # 2. Start Waydroid and retry --uninstall -> MUST converge and remove state_dir!
        st = self.h.load_mock_state()
        st["waydroid_running"] = True
        self.h.save_mock_state(st)
        un2 = self.h.run(["--uninstall"])
        self.assertEqual(un2.returncode, 0, un2.stdout + un2.stderr)
        self.assertIn("Fedora removal complete", un2.stdout)
        self.assertFalse(state_dir.exists())
        self.assertEqual(self.h.load_mock_state()["fake_wifi"], "")
        self.assertEqual(env_file.read_text(encoding="utf-8"), "# original user bridge.env\n")

        # 3. Partial install that created only directories before audio failure MUST NOT disable
        # an unrelated pre-existing active bridge service!
        st = self.h.load_mock_state()
        st["service_enabled"] = "enabled"
        st["service_active"] = "active"
        self.h.save_mock_state(st)
        (state_dir / "backups").mkdir(parents=True, exist_ok=True)
        (state_dir / "features").mkdir(parents=True, exist_ok=True)
        un_partial = self.h.run(["--uninstall"])
        self.assertEqual(un_partial.returncode, 0, un_partial.stdout + un_partial.stderr)
        st_after = self.h.load_mock_state()
        self.assertEqual(st_after["service_enabled"], "enabled")
        self.assertEqual(st_after["service_active"], "active")

    def test_r3_rejects_symlinks_missing_hash_damaged_marker_and_corrupt_backup(self):
        state_dir = self.h.xdg_state / "waydroid-apple-music/fedora"
        backup_dir = state_dir / "backups"
        env_file = self.h.xdg_config / "waydroid-apple-music/bridge.env"

        # 1. Symlinked user file is refused during install
        outside = self.h.root / "outside-env"
        outside.write_text("# outside\n", encoding="utf-8")
        env_file.parent.mkdir(parents=True, exist_ok=True)
        env_file.symlink_to(outside)
        r_sym = self.h.run([])
        self.assertNotEqual(r_sym.returncode, 0)
        self.assertIn("Refusing symlinked user file", r_sym.stderr)
        env_file.unlink()

        # 2. Fresh install over preexisting file records private 0700 state and backup digest
        env_file.write_text("# original-env\n", encoding="utf-8")
        self.assertEqual(self.h.run([]).returncode, 0)
        self.assertEqual(stat.S_IMODE(state_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(backup_dir.stat().st_mode), 0o700)
        self.assertTrue((backup_dir / "bridge.env.backup-sha256").is_file())

        # 3. Missing installed-sha256 refuses overwrite on repeat install
        (backup_dir / "bridge.env.installed-sha256").unlink()
        env_before = env_file.read_text(encoding="utf-8")
        r_rep = self.h.run(["--artwork"])
        self.assertEqual(r_rep.returncode, 0, r_rep.stdout + r_rep.stderr)
        self.assertIn("Leaving user-edited file alone", r_rep.stdout)
        self.assertEqual(env_file.read_text(encoding="utf-8"), env_before)

        # 4. Damaged marker refuses restore and keeps state
        (backup_dir / "bridge.env.status").write_text("corrupted\n", encoding="utf-8")
        un_dmg = self.h.run(["--uninstall"])
        self.assertIn("backup marker is damaged", un_dmg.stdout)
        self.assertTrue(state_dir.is_dir())

        # 5. Tampered backup file fails backup digest check and refuses restore
        import hashlib
        (backup_dir / "bridge.env.status").write_text("present\n", encoding="utf-8")
        (backup_dir / "bridge.env.installed-sha256").write_text(
            hashlib.sha256(env_file.read_bytes()).hexdigest() + "\n",
            encoding="utf-8",
        )
        (backup_dir / "bridge.env").write_text("# tampered-backup\n", encoding="utf-8")
        un_tamper = self.h.run(["--uninstall"])
        self.assertIn("backup digest does not match", un_tamper.stdout)
        self.assertTrue(state_dir.is_dir())

    def test_b7_fedora_ubuntu_ownership_cross_refusal_and_legacy_compat(self):
        fedora_state = self.h.xdg_state / "waydroid-apple-music/fedora"
        ubuntu_state = self.h.xdg_state / "waydroid-apple-music"

        # 1. Install Fedora pcm32-48 -> Ubuntu uninstall.sh MUST refuse and preserve Fedora state & service!
        self.assertEqual(self.h.run(["--mode", "pcm32-48"]).returncode, 0)
        wrong_un = self.h.run([], script=UBUNTU_UNINSTALL)
        self.assertNotEqual(wrong_un.returncode, 0)
        self.assertIn("install-fedora.sh --uninstall", wrong_un.stderr)
        self.assertTrue(fedora_state.is_dir())
        self.assertEqual(self.h.load_mock_state()["audio_mode"], "pcm32-48")
        self.assertEqual(self.h.load_mock_state()["service_active"], "active")

        # 2. Fedora installed -> Ubuntu install.sh MUST refuse cross-install
        cross_ub = self.h.run(["--all"], script=UBUNTU_INSTALLER)
        self.assertNotEqual(cross_ub.returncode, 0)
        self.assertIn("Fedora install state exists", cross_ub.stderr)

        # Clean up Fedora
        self.assertEqual(self.h.run(["--uninstall"]).returncode, 0)
        self.assertFalse(fedora_state.exists())

        # 3. Legacy Ubuntu state (no 'installer' marker) blocks Fedora install and is removed by uninstall.sh
        (ubuntu_state / "backups").mkdir(parents=True, exist_ok=True)
        (ubuntu_state / "features").mkdir(parents=True, exist_ok=True)
        cross_fed = self.h.run([])
        self.assertNotEqual(cross_fed.returncode, 0)
        self.assertIn("Ubuntu install state exists", cross_fed.stderr)

        # Even if a sibling fedora/ directory exists, Ubuntu uninstall.sh preserves fedora/
        fedora_state.mkdir(parents=True, exist_ok=True)
        (fedora_state / "mode").write_text("stock\n", encoding="utf-8")
        ub_un = self.h.run([], script=UBUNTU_UNINSTALL)
        self.assertEqual(ub_un.returncode, 0, ub_un.stdout + ub_un.stderr)
        self.assertFalse((ubuntu_state / "backups").exists())
        self.assertTrue((fedora_state / "mode").is_file())

    def test_int1_standalone_fake_wifi_or_resources_not_ubuntu_state(self):
        fedora_state = self.h.xdg_state / "waydroid-apple-music/fedora"
        state_root = self.h.xdg_state / "waydroid-apple-music"
        fake_wifi = state_root / "waydroid-fake-wifi.json"
        resources = state_root / "waydroid-resources.json"
        state_root.mkdir(parents=True, exist_ok=True)

        fake_wifi_payload = '{"version": 1, "property": "persist.waydroid.fake_wifi", "added_package": true}\n'
        resources_payload = '{"version": 1, "resolution": {}}\n'

        # 1. Standalone fake-wifi + resources states alone MUST NOT be classified as Ubuntu.
        fake_wifi.write_text(fake_wifi_payload, encoding="utf-8")
        resources.write_text(resources_payload, encoding="utf-8")

        un_standalone = self.h.run([], script=UBUNTU_UNINSTALL)
        self.assertEqual(un_standalone.returncode, 0, un_standalone.stdout + un_standalone.stderr)
        self.assertIn("Nothing was removed.", un_standalone.stdout)
        self.assertTrue(fake_wifi.is_file())
        self.assertTrue(resources.is_file())

        fed_install = self.h.run([])
        self.assertEqual(fed_install.returncode, 0, fed_install.stderr + fed_install.stdout)
        self.assertTrue(fedora_state.is_dir())
        self.assertEqual(fake_wifi.read_text(encoding="utf-8"), fake_wifi_payload)
        self.assertEqual(resources.read_text(encoding="utf-8"), resources_payload)

        # 2. Mixed state (standalone files + fedora/): Ubuntu uninstall.sh still refuses.
        un_mixed = self.h.run([], script=UBUNTU_UNINSTALL)
        self.assertNotEqual(un_mixed.returncode, 0)
        self.assertIn("install-fedora.sh --uninstall", un_mixed.stderr)
        self.assertTrue(fake_wifi.is_file())
        self.assertTrue(resources.is_file())

        # Fedora uninstall removes only fedora/ and preserves standalone files.
        fed_un = self.h.run(["--uninstall"])
        self.assertEqual(fed_un.returncode, 0, fed_un.stderr + fed_un.stdout)
        self.assertFalse(fedora_state.exists())
        self.assertEqual(fake_wifi.read_text(encoding="utf-8"), fake_wifi_payload)
        self.assertEqual(resources.read_text(encoding="utf-8"), resources_payload)

        # 3. Mixed state (standalone files + real Ubuntu marker): Fedora install MUST refuse.
        (state_root / "installer").write_text("ubuntu\n", encoding="utf-8")
        fed_blocked = self.h.run([])
        self.assertNotEqual(fed_blocked.returncode, 0)
        self.assertIn("Ubuntu install state exists", fed_blocked.stderr)
        (state_root / "installer").unlink()

        # 4. Mixed state (standalone files + legacy Ubuntu backups/): Fedora install MUST refuse.
        (state_root / "backups").mkdir()
        fed_blocked_legacy = self.h.run([])
        self.assertNotEqual(fed_blocked_legacy.returncode, 0)
        self.assertIn("Ubuntu install state exists", fed_blocked_legacy.stderr)

    def test_b5_container_restart_fail_compensation_drift_pending_restart_and_lock(self):
        state_dir = self.h.xdg_state / "waydroid-apple-music/fedora"
        dropin = self.h.xdg_config / "pipewire/pipewire.conf.d/99-waydroid-apple-music-hires.conf"

        # 1. Container restart failure (rc=2 from waydroid_audio) still records ownership & mode,
        # so subsequent --uninstall restores stock!
        st = self.h.load_mock_state()
        st["audio_restart_fail"] = True
        self.h.save_mock_state(st)
        r_rf = self.h.run(["--mode", "pcm32-48"])
        self.assertNotEqual(r_rf.returncode, 0)
        self.assertIn("Fedora setup incomplete", r_rf.stderr)
        self.assertTrue((state_dir / "features/audio-overlay").is_file())
        self.assertEqual((state_dir / "mode").read_text(encoding="utf-8").strip(), "pcm32-48")

        st["audio_restart_fail"] = False
        self.h.save_mock_state(st)
        un_rf = self.h.run(["--uninstall"])
        self.assertEqual(un_rf.returncode, 0, un_rf.stdout + un_rf.stderr)
        self.assertEqual(self.h.load_mock_state()["audio_mode"], "stock")

        # 2. Failed PipeWire drop-in + failed compensating rollback retains ownership & pending-audio-transition
        self.assertEqual(self.h.run(["--mode", "pcm32-48"]).returncode, 0)
        st = self.h.load_mock_state()
        st["audio_apply_fail_on_mode"] = "pcm32-48"
        self.h.save_mock_state(st)
        dropin.parent.mkdir(parents=True, exist_ok=True)
        dropin.parent.chmod(0o555)
        try:
            r_comp_fail = self.h.run(["--mode", "fixed-192", "--accept-fixed-192"])
            self.assertNotEqual(r_comp_fail.returncode, 0)
            self.assertIn("compensating Waydroid audio rollback", r_comp_fail.stderr)
            self.assertTrue((state_dir / "pending-audio-transition").is_file())
            self.assertTrue((state_dir / "features/audio-overlay").is_file())
        finally:
            dropin.parent.chmod(0o755)
            st = self.h.load_mock_state()
            st.pop("audio_apply_fail_on_mode", None)
            self.h.save_mock_state(st)

        # 3. Leaving fixed-192 with user-edited drop-in refuses BEFORE switching machine audio!
        self.assertEqual(self.h.run(["--mode", "fixed-192", "--accept-fixed-192"]).returncode, 0)
        dropin.write_text("# user edited drop-in\n", encoding="utf-8")
        r_leave = self.h.run(["--mode", "stock"])
        self.assertNotEqual(r_leave.returncode, 0)
        self.assertIn("Refusing to leave fixed-192", r_leave.stderr)
        self.assertEqual(self.h.load_mock_state()["audio_mode"], "fixed-192")
        self.assertEqual((state_dir / "mode").read_text(encoding="utf-8").strip(), "fixed-192")

        # 4. Failed user PipeWire restart is recorded as pending and retried on identical rerun
        dropin.unlink()
        (state_dir / "backups/pipewire-hires.conf.status").unlink(missing_ok=True)
        (state_dir / "features/pipewire-hires").unlink(missing_ok=True)
        st = self.h.load_mock_state()
        st["pipewire_restart_fail"] = True
        self.h.save_mock_state(st)
        r_pw_fail = self.h.run(["--mode", "fixed-192", "--accept-fixed-192"])
        self.assertNotEqual(r_pw_fail.returncode, 0)
        self.assertTrue((state_dir / "pending-pipewire-restart").is_file())
        ver_pend = self.h.run(["--verify"])
        self.assertEqual(ver_pend.returncode, 3, ver_pend.stdout + ver_pend.stderr)
        self.assertIn("restart is still pending", ver_pend.stdout)

        # Identical rerun retries PipeWire restart and clears pending marker!
        st["pipewire_restart_fail"] = False
        self.h.save_mock_state(st)
        r_pw_retry = self.h.run(["--mode", "fixed-192", "--accept-fixed-192"])
        self.assertEqual(r_pw_retry.returncode, 0, r_pw_retry.stdout + r_pw_retry.stderr)
        self.assertFalse((state_dir / "pending-pipewire-restart").exists())

        # 5. Concurrent invocation fails cleanly via flock
        import fcntl
        lock_file = state_dir / "install.lock"
        fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            r_conc = self.h.run(["--accept-fixed-192"])
            self.assertNotEqual(r_conc.returncode, 0)
            self.assertIn("already in progress", r_conc.stderr)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_d1_r5_d5_bridge_restart_privacy_warnings_audit_unavailable_and_printf(self):
        env_file = self.h.xdg_config / "waydroid-apple-music/bridge.env"

        # 1. D5: --mode combined with --verify uses printf -- cleanly
        r_bad = self.h.run(["--verify", "--mode", "stock"])
        self.assertEqual(r_bad.returncode, 2)
        self.assertIn("--mode cannot be combined with --verify.", r_bad.stderr)
        self.assertNotIn("invalid option", r_bad.stderr)

        # 2. D1: Updating active bridge (turning off artwork) restarts waydroid-apple-mpris.service
        self.assertEqual(self.h.run(["--artwork"]).returncode, 0)
        self.assertIn("WAYDROID_APPLE_MPRIS_CATALOG_ARTWORK=1", env_file.read_text(encoding="utf-8"))
        self.h.log_file.write_text("", encoding="utf-8")
        r_off = self.h.run([])
        self.assertEqual(r_off.returncode, 0, r_off.stdout + r_off.stderr)
        self.assertIn("WAYDROID_APPLE_MPRIS_CATALOG_ARTWORK=0", env_file.read_text(encoding="utf-8"))
        self.assertTrue(
            any("systemctl --user restart waydroid-apple-mpris.service" in l for l in self.h.read_log()),
            self.h.read_log(),
        )

        # 3. D1: Preserved user-edited bridge.env missing notification fallback key emits privacy warning
        env_file.write_text(
            f"WAYDROID_APPLE_MPRIS_CATALOG_ARTWORK=1\nWAYDROID_APPLE_MPRIS_ADB={self.h.mock_bin / 'adb'}\n",
            encoding="utf-8",
        )
        r_warn = self.h.run([])
        self.assertEqual(r_warn.returncode, 0, r_warn.stdout + r_warn.stderr)
        self.assertIn("does not set WAYDROID_APPLE_MPRIS_NOTIFICATION_FALLBACK", r_warn.stderr)
        self.assertIn("keeps a different WAYDROID_APPLE_MPRIS_CATALOG_ARTWORK", r_warn.stderr)

        # 4. R5: Distinguish unreadable system journal (rc=1 OR rc=0 + stderr hint), empty entries,
        #    clean audit log with zero Waydroid denials, and actual Waydroid AVC denials
        write_executable(self.h.mock_bin / "journalctl", "#!/usr/bin/env bash\nexit 1\n")
        ver = self.h.run(["--verify"])
        self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
        self.assertIn("audit journal is unreadable without privileges", ver.stdout)

        # Real unprivileged systemd journalctl exits 0 with "-- No entries --" and stderr hint
        write_executable(
            self.h.mock_bin / "journalctl",
            "#!/usr/bin/env bash\n"
            "echo '-- No entries --'\n"
            "echo 'Hint: You are currently not seeing messages from other users and the system.' >&2\n"
            "exit 0\n",
        )
        ver_hint = self.h.run(["--verify"])
        self.assertEqual(ver_hint.returncode, 0, ver_hint.stdout + ver_hint.stderr)
        self.assertIn("audit journal is unreadable without privileges", ver_hint.stdout)
        self.assertNotIn("no Waydroid SELinux AVC denials found", ver_hint.stdout)

        # Accessible journalctl with no audit entries visible must warn rather than claim OK
        write_executable(
            self.h.mock_bin / "journalctl",
            "#!/usr/bin/env bash\necho '-- No entries --'\nexit 0\n",
        )
        ver_empty = self.h.run(["--verify"])
        self.assertEqual(ver_empty.returncode, 0, ver_empty.stdout + ver_empty.stderr)
        self.assertIn("no audit entries visible in journalctl", ver_empty.stdout)
        self.assertNotIn("no Waydroid SELinux AVC denials found", ver_empty.stdout)

        # Accessible journalctl with real audit entries and zero Waydroid denials reports OK
        write_executable(
            self.h.mock_bin / "journalctl",
            "#!/usr/bin/env bash\necho 'audit: BPF prog-id=100 op=LOAD'\nexit 0\n",
        )
        ver_clean = self.h.run(["--verify"])
        self.assertEqual(ver_clean.returncode, 0, ver_clean.stdout + ver_clean.stderr)
        self.assertIn("OK: no Waydroid SELinux AVC denials found", ver_clean.stdout)

        # Waydroid AVC denial in audit log triggers explicit warning
        write_executable(
            self.h.mock_bin / "journalctl",
            "#!/usr/bin/env bash\necho 'audit: avc: denied { read } for comm=\"waydroid\"'\nexit 0\n",
        )
        ver_avc = self.h.run(["--verify"])
        self.assertEqual(ver_avc.returncode, 0, ver_avc.stdout + ver_avc.stderr)
        self.assertIn("detected 1 recent Waydroid SELinux AVC denial(s)", ver_avc.stdout)

    def test_d2_validates_flags_before_writes_and_separates_deferred_from_failure(self):
        state_dir = self.h.xdg_state / "waydroid-apple-music/fedora"

        # 1. Invalid resource flags rejected BEFORE creating any state or writing files
        r_bad_res = self.h.run(["--resolution", "100x100"])
        self.assertEqual(r_bad_res.returncode, 2)
        self.assertIn("Invalid resource optimization option", r_bad_res.stderr)
        self.assertFalse(state_dir.exists())

        r_bad_mc = self.h.run(["--max-cached-processes", "99"])
        self.assertEqual(r_bad_mc.returncode, 2)
        self.assertFalse(state_dir.exists())

        # 2. Waydroid stopped -> deferred work persists pending markers and --verify reports INCOMPLETE (rc=3)
        st = self.h.load_mock_state()
        st["waydroid_running"] = False
        self.h.save_mock_state(st)
        r_def = self.h.run(["--fake-wifi", "--max-cached-processes", "8"])
        self.assertEqual(r_def.returncode, 0, r_def.stdout + r_def.stderr)
        self.assertIn("Deferred:", r_def.stdout)
        self.assertIn("deferred live Waydroid steps", r_def.stdout)
        self.assertTrue((state_dir / "pending-fake-wifi").is_file())
        self.assertTrue((state_dir / "pending-waydroid-resources").is_file())

        # Starting Waydroid without applying deferred options -> --verify MUST report INCOMPLETE (rc=3)!
        st = self.h.load_mock_state()
        st["waydroid_running"] = True
        self.h.save_mock_state(st)
        ver_def = self.h.run(["--verify"])
        self.assertEqual(ver_def.returncode, 3, ver_def.stdout + ver_def.stderr)
        self.assertIn("(--fake-wifi) is still deferred", ver_def.stdout)
        self.assertIn("resource optimizations are still deferred", ver_def.stdout)
        self.assertIn("INCOMPLETE:", ver_def.stdout)

        # Re-running with Waydroid running applies both, clears pending markers, and --verify returns 0!
        r_applied = self.h.run(["--fake-wifi", "--max-cached-processes", "8"])
        self.assertEqual(r_applied.returncode, 0, r_applied.stdout + r_applied.stderr)
        self.assertFalse((state_dir / "pending-fake-wifi").exists())
        self.assertFalse((state_dir / "pending-waydroid-resources").exists())
        ver_ok = self.h.run(["--verify"])
        self.assertEqual(ver_ok.returncode, 0, ver_ok.stdout + ver_ok.stderr)

        # 3. Actual helper failure while Waydroid is running -> installer fails (rc=1, not swallowed!)
        st = self.h.load_mock_state()
        st["waydroid_running"] = True
        st["fake_wifi"] = ",".join(f"com.example.pkg{i:02d}" for i in range(5))  # >91 bytes with Apple Music
        self.h.save_mock_state(st)
        r_fail = self.h.run(["--fake-wifi"])
        self.assertEqual(r_fail.returncode, 1, r_fail.stdout + r_fail.stderr)
        self.assertIn("ERROR: Waydroid Wi-Fi emulation failed.", r_fail.stderr)
        self.assertIn("Fedora setup incomplete", r_fail.stderr)

    def test_d2_existing_json_does_not_hide_pending_and_partial_apply_preserves_remaining(self):
        state_dir = self.h.xdg_state / "waydroid-apple-music/fedora"
        res_marker = state_dir / "pending-waydroid-resources"
        wifi_marker = state_dir / "pending-fake-wifi"

        # 1. Apply initial live settings so both JSON state files already exist
        r_init = self.h.run(["--fake-wifi", "--max-cached-processes", "8"])
        self.assertEqual(r_init.returncode, 0, r_init.stdout + r_init.stderr)
        self.assertTrue((state_dir / "waydroid-resources.json").is_file())
        self.assertTrue((state_dir / "waydroid-fake-wifi.json").is_file())
        self.assertEqual(self.h.load_mock_state()["max_cached"], "8")

        # 2. Stop Waydroid and defer new resource requests across two invocations + fake-wifi
        st = self.h.load_mock_state()
        st["waydroid_running"] = False
        self.h.save_mock_state(st)

        r_def1 = self.h.run(["--max-cached-processes", "4", "--resolution", "1280x720"])
        self.assertEqual(r_def1.returncode, 0, r_def1.stdout + r_def1.stderr)
        self.assertTrue(res_marker.is_file())

        r_def2 = self.h.run(["--disable-optional-packages", "--fake-wifi"])
        self.assertEqual(r_def2.returncode, 0, r_def2.stdout + r_def2.stderr)
        self.assertTrue(wifi_marker.is_file())
        self.assertEqual(
            res_marker.read_text(encoding="utf-8").splitlines(),
            ["--resolution", "1280x720", "--max-cached-processes", "4", "--disable-optional-packages"],
        )

        # 3. Start Waydroid WITHOUT applying deferred changes:
        #    existing JSON MUST NOT hide pending markers, so --verify MUST return 3!
        st = self.h.load_mock_state()
        st["waydroid_running"] = True
        self.h.save_mock_state(st)

        ver_pending = self.h.run(["--verify"])
        self.assertEqual(ver_pending.returncode, 3, ver_pending.stdout + ver_pending.stderr)
        self.assertIn("(--fake-wifi) is still deferred", ver_pending.stdout)
        self.assertIn("resource optimizations are still deferred", ver_pending.stdout)
        self.assertIn("--resolution 1280x720", ver_pending.stdout)
        self.assertIn("--max-cached-processes 4", ver_pending.stdout)
        self.assertEqual(self.h.load_mock_state()["max_cached"], "8")

        # 4. Partial apply resolves ONLY --max-cached-processes, keeping --resolution & --disable-optional-packages
        r_partial = self.h.run(["--max-cached-processes", "4"])
        self.assertEqual(r_partial.returncode, 0, r_partial.stdout + r_partial.stderr)
        self.assertEqual(self.h.load_mock_state()["max_cached"], "4")
        self.assertEqual(self.h.load_mock_state()["prop_width"], "")
        self.assertTrue(res_marker.is_file())
        self.assertEqual(
            res_marker.read_text(encoding="utf-8").splitlines(),
            ["--resolution", "1280x720", "--disable-optional-packages"],
        )
        ver_partial = self.h.run(["--verify"])
        self.assertEqual(ver_partial.returncode, 3, ver_partial.stdout + ver_partial.stderr)
        self.assertIn("--resolution 1280x720", ver_partial.stdout)
        self.assertNotIn("--max-cached-processes", ver_partial.stdout)

        # 5. Resolve --resolution next; --disable-optional-packages and --fake-wifi still remain pending
        r_res = self.h.run(["--resolution", "1280x720"])
        self.assertEqual(r_res.returncode, 0, r_res.stdout + r_res.stderr)
        self.assertEqual(self.h.load_mock_state()["prop_width"], "1280")
        self.assertEqual(
            res_marker.read_text(encoding="utf-8").splitlines(),
            ["--disable-optional-packages"],
        )
        ver_partial2 = self.h.run(["--verify"])
        self.assertEqual(ver_partial2.returncode, 3, ver_partial2.stdout + ver_partial2.stderr)

        # 6. Resolve remaining deferred requests -> both markers removed and --verify returns 0!
        r_final = self.h.run(["--disable-optional-packages", "--fake-wifi"])
        self.assertEqual(r_final.returncode, 0, r_final.stdout + r_final.stderr)
        self.assertFalse(res_marker.exists())
        self.assertFalse(wifi_marker.exists())
        ver_ok = self.h.run(["--verify"])
        self.assertEqual(ver_ok.returncode, 0, ver_ok.stdout + ver_ok.stderr)

        # 7. Uninstall restores saved state cleanly
        r_un = self.h.run(["--uninstall"])
        self.assertEqual(r_un.returncode, 0, r_un.stdout + r_un.stderr)
        self.assertFalse(state_dir.exists())

    def test_d2_printed_deferred_retry_commands_clear_pending_and_pass_verify(self):
        state_dir = self.h.xdg_state / "waydroid-apple-music/fedora"
        res_marker = state_dir / "pending-waydroid-resources"
        wifi_marker = state_dir / "pending-fake-wifi"

        def extract_command_after(text: str, marker: str) -> str:
            lines = text.splitlines()
            for idx, line in enumerate(lines):
                if line.strip() == marker and idx + 1 < len(lines):
                    return lines[idx + 1].strip()
            self.fail(f"Missing retry command after {marker!r} in:\n{text}")

        # 1. Waydroid stopped -> defer resources across two calls and fake-wifi
        st = self.h.load_mock_state()
        st["waydroid_running"] = False
        self.h.save_mock_state(st)

        r_def1 = self.h.run(["--max-cached-processes", "4", "--resolution", "1280x720"])
        self.assertEqual(r_def1.returncode, 0, r_def1.stdout + r_def1.stderr)
        r_def2 = self.h.run(["--disable-optional-packages", "--fake-wifi"])
        self.assertEqual(r_def2.returncode, 0, r_def2.stdout + r_def2.stderr)

        wifi_cmd = extract_command_after(r_def2.stdout, "After starting Waydroid, run:")
        res_cmd = extract_command_after(r_def2.stdout, "After starting Waydroid and approving ADB, run:")

        self.assertIn("install-fedora.sh", wifi_cmd)
        self.assertNotIn("waydroid_config.py", wifi_cmd)
        self.assertIn("--fake-wifi", wifi_cmd)

        self.assertIn("install-fedora.sh", res_cmd)
        self.assertNotIn("waydroid_resources.py", res_cmd)
        self.assertIn("--resolution 1280x720", res_cmd)
        self.assertIn("--max-cached-processes 4", res_cmd)
        self.assertIn("--disable-optional-packages", res_cmd)

        self.assertTrue(wifi_marker.is_file())
        self.assertTrue(res_marker.is_file())

        # 2. Start Waydroid; verify must report INCOMPLETE (rc=3) before running printed commands
        st = self.h.load_mock_state()
        st["waydroid_running"] = True
        self.h.save_mock_state(st)

        ver_before = self.h.run(["--verify"])
        self.assertEqual(ver_before.returncode, 3, ver_before.stdout + ver_before.stderr)

        # 3. Execute the exact printed commands from an unrelated working directory
        unrelated_cwd = self.h.root / "other_cwd"
        unrelated_cwd.mkdir(parents=True, exist_ok=True)

        for cmd in (wifi_cmd, res_cmd):
            r_retry = subprocess.run(
                ["bash", "-c", cmd],
                cwd=str(unrelated_cwd),
                stdin=subprocess.DEVNULL,
                env=self.h.env(),
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(r_retry.returncode, 0, f"cmd={cmd}\n{r_retry.stdout}\n{r_retry.stderr}")

        # 4. Settings applied, both pending markers cleared, and --verify returns 0
        final_state = self.h.load_mock_state()
        self.assertIn("com.apple.android.music", final_state["fake_wifi"])
        self.assertEqual(final_state["max_cached"], "4")
        self.assertEqual(final_state["prop_width"], "1280")
        self.assertFalse(wifi_marker.exists())
        self.assertFalse(res_marker.exists())

        ver_after = self.h.run(["--verify"])
        self.assertEqual(ver_after.returncode, 0, ver_after.stdout + ver_after.stderr)

        # 5. Failure diagnostic for fake-wifi also points to install-fedora.sh, not waydroid_config.py
        st = self.h.load_mock_state()
        st["fake_wifi"] = ",".join(f"com.example.pkg{i:02d}" for i in range(5))
        self.h.save_mock_state(st)
        r_fail = self.h.run(["--fake-wifi"])
        self.assertEqual(r_fail.returncode, 1, r_fail.stdout + r_fail.stderr)
        fail_wifi_cmd = extract_command_after(
            r_fail.stderr,
            "After resolving the error while Waydroid is running, run:",
        )
        self.assertIn("install-fedora.sh", fail_wifi_cmd)
        self.assertIn("--fake-wifi", fail_wifi_cmd)
        self.assertNotIn("waydroid_config.py", fail_wifi_cmd)

        # 6. Verify Ubuntu installer path selects install.sh when sourced by install.sh
        r_ubuntu = subprocess.run(
            [
                "bash",
                "-c",
                f"source {str(ROOT / 'scripts/installer_common.sh')!r}; wam_installer_command {str(ROOT)!r}",
                str(UBUNTU_INSTALLER),
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(r_ubuntu.returncode, 0, r_ubuntu.stderr)
        self.assertTrue(r_ubuntu.stdout.strip().endswith("/install.sh"), r_ubuntu.stdout)

        # 7. Clean uninstall
        r_un = self.h.run(["--uninstall"])
        self.assertEqual(r_un.returncode, 0, r_un.stdout + r_un.stderr)
        self.assertFalse(state_dir.exists())

    def test_n2_leaving_fixed192_after_manual_dropin_removal_converges_and_restarts_pipewire(self):
        state_dir = self.h.xdg_state / "waydroid-apple-music/fedora"
        dropin = self.h.xdg_config / "pipewire/pipewire.conf.d/99-waydroid-apple-music-hires.conf"

        # 1. Install fixed-192, edit drop-in, attempt switch to stock -> refused with manual removal instruction
        self.assertEqual(self.h.run(["--mode", "fixed-192", "--accept-fixed-192"]).returncode, 0)
        dropin.write_text("# user edited drop-in\n", encoding="utf-8")
        r_refuse = self.h.run(["--mode", "stock"])
        self.assertNotEqual(r_refuse.returncode, 0)
        self.assertIn("Move or remove it manually before switching to stock", r_refuse.stderr)
        self.assertEqual(self.h.load_mock_state()["audio_mode"], "fixed-192")

        # 2. User obeys instruction and removes ONLY the drop-in file (leaving backup metadata intact),
        #    then re-runs --mode stock -> MUST succeed, update MODE_FILE, clear pending state, and restart PipeWire!
        dropin.unlink()
        self.h.log_file.write_text("", encoding="utf-8")
        r_stock = self.h.run(["--mode", "stock", "--yes"])
        self.assertEqual(r_stock.returncode, 0, r_stock.stdout + r_stock.stderr)
        self.assertEqual(self.h.load_mock_state()["audio_mode"], "stock")
        self.assertEqual((state_dir / "mode").read_text(encoding="utf-8").strip(), "stock")
        self.assertFalse((state_dir / "pending-audio-transition").exists())
        self.assertFalse((state_dir / "features/pipewire-hires").exists())
        self.assertFalse((state_dir / "backups/pipewire-hires.conf.status").exists())
        self.assertTrue(
            any("systemctl --user restart pipewire.service wireplumber.service" in l for l in self.h.read_log()),
            self.h.read_log(),
        )
        ver = self.h.run(["--verify"])
        self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)

        # 3. Manual removal of drop-in before --uninstall also converges cleanly and removes state_dir
        self.assertEqual(self.h.run(["--mode", "fixed-192", "--accept-fixed-192"]).returncode, 0)
        dropin.unlink()
        un = self.h.run(["--uninstall", "--yes"])
        self.assertEqual(un.returncode, 0, un.stdout + un.stderr)
        self.assertIn("Fedora removal complete", un.stdout)
        self.assertFalse(state_dir.exists())

        # 4. If original status was 'present' (not 'absent') and drop-in is missing, preflight refuses BEFORE sudo
        self.assertEqual(self.h.run(["--mode", "fixed-192", "--accept-fixed-192"]).returncode, 0)
        (state_dir / "backups/pipewire-hires.conf.status").write_text("present\n", encoding="utf-8")
        dropin.unlink()
        r_present_missing = self.h.run(["--mode", "stock"])
        self.assertNotEqual(r_present_missing.returncode, 0)
        self.assertIn("original status is present", r_present_missing.stderr)
        self.assertEqual(self.h.load_mock_state()["audio_mode"], "fixed-192")

    def test_n3_installed_bridge_outside_repo_loads_installed_waydroid_adb_and_uninstalls(self):
        lib_dir = self.h.home / ".local/lib/waydroid-apple-music"
        installed_bridge = lib_dir / "waydroid_apple_mpris.py"
        installed_adb = lib_dir / "waydroid_adb.py"

        # 1. Fedora install copies both waydroid_apple_mpris.py and waydroid_adb.py outside repo
        self.assertEqual(self.h.run([]).returncode, 0)
        self.assertTrue(installed_bridge.is_file())
        self.assertTrue(installed_adb.is_file())

        # 2. Execute the INSTALLED bridge in an isolated subprocess (no repo paths in sys.path)
        leases = self.h.root / "isolated.leases"
        leases.write_text("100 aa:bb 192.168.240.112 WayDroid 01\n", encoding="utf-8")
        probe = f"""
import importlib.util, pathlib, subprocess, sys
from unittest import mock

# Ensure repository paths are NOT on sys.path
sys.path = [p for p in sys.path if {str(ROOT)!r} not in p]

spec = importlib.util.spec_from_file_location("installed_mpris", {str(installed_bridge)!r})
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

adb_file = pathlib.Path(mod._waydroid_adb.__file__).resolve()
assert adb_file == pathlib.Path({str(installed_adb)!r}).resolve(), adb_file

b = object.__new__(mod.WaydroidAppleMusic)
with mock.patch.object(mod, "LEASES_FILE", {str(leases)!r}):
    # Waydroid 1.6.3 UNKNOWN with retained lease MUST fail closed (None)
    b._run = lambda args, timeout=5: subprocess.CompletedProcess(
        args, 0, "Session:\\tRUNNING\\nIP address:\\tUNKNOWN\\n", ""
    )
    assert b._waydroid_ip() is None

    # Multiple IPs in status MUST fail closed (None)
    b._run = lambda args, timeout=5: subprocess.CompletedProcess(
        args, 0, "Session:\\tRUNNING\\nIP address:\\t192.168.240.112\\nIP address:\\t192.168.240.113\\n", ""
    )
    assert b._waydroid_ip() is None

    # Valid running status matching single lease succeeds
    b._run = lambda args, timeout=5: subprocess.CompletedProcess(
        args, 0, "Session:\\tRUNNING\\nIP address:\\t192.168.240.112\\n", ""
    )
    assert b._waydroid_ip() == "192.168.240.112"
"""
        sub = subprocess.run(
            ["/usr/bin/python3", "-B", "-c", probe],
            cwd="/tmp",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(sub.returncode, 0, sub.stdout + sub.stderr)

        # 3. Missing installed waydroid_adb.py causes --verify to fail
        installed_adb.unlink()
        ver_missing = self.h.run(["--verify"])
        self.assertNotEqual(ver_missing.returncode, 0)
        self.assertIn("bridge code is missing", ver_missing.stdout)

        # 4. Re-install restores waydroid_adb.py and restarts active service; --uninstall removes both and lib_dir
        self.h.log_file.write_text("", encoding="utf-8")
        self.assertEqual(self.h.run([]).returncode, 0)
        self.assertTrue(installed_adb.is_file())
        self.assertTrue(
            any("systemctl --user restart waydroid-apple-mpris.service" in l for l in self.h.read_log()),
            self.h.read_log(),
        )
        self.assertEqual(self.h.run(["--uninstall"]).returncode, 0)
        self.assertFalse(installed_adb.exists())
        self.assertFalse(lib_dir.exists())

        # 5. Ubuntu install.sh / verify.sh / uninstall.sh also installs and removes waydroid_adb.py cleanly
        import pty

        master, slave = pty.openpty()
        try:
            proc = subprocess.Popen(
                ["bash", str(UBUNTU_INSTALLER)],
                stdin=slave,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self.h.env(),
                text=True,
            )
            os.close(slave)
            os.write(master, ("n\n" * 12).encode("utf-8"))
            out, err = proc.communicate(timeout=20)
        finally:
            os.close(master)
        self.assertEqual(proc.returncode, 0, out + err)
        self.assertTrue(installed_adb.is_file())
        installed_dex = lib_dir / 'waydroid_media_artwork.dex'
        self.assertEqual(installed_dex.read_bytes(), (ROOT / 'src/waydroid_media_artwork.dex').read_bytes())
        ub_ver = self.h.run([], script=UBUNTU_VERIFY)
        self.assertEqual(ub_ver.returncode, 0, ub_ver.stdout + ub_ver.stderr)
        installed_dex.unlink()
        self.assertNotEqual(self.h.run([], script=UBUNTU_VERIFY).returncode, 0)
        installed_dex.write_bytes((ROOT / 'src/waydroid_media_artwork.dex').read_bytes())
        ub_un = self.h.run([], script=UBUNTU_UNINSTALL)
        self.assertEqual(ub_un.returncode, 0, ub_un.stdout + ub_un.stderr)
        self.assertFalse(installed_adb.exists())
        self.assertFalse(installed_dex.exists())
        self.assertFalse(lib_dir.exists())

    def test_int2_systemd_unit_disables_bytecode_and_uninstall_leaves_foreign_files(self):
        lib_dir = self.h.home / ".local/lib/waydroid-apple-music"
        unit_file = self.h.xdg_config / "systemd/user/waydroid-apple-mpris.service"
        installed_bridge = lib_dir / "waydroid_apple_mpris.py"
        installed_adb = lib_dir / "waydroid_adb.py"

        self.assertEqual(self.h.run([]).returncode, 0)
        unit_text = unit_file.read_text(encoding="utf-8")
        self.assertIn("Environment=PYTHONDONTWRITEBYTECODE=1", unit_text)
        self.assertIn(
            "ExecStart=/usr/bin/python3 -B %h/.local/lib/waydroid-apple-music/waydroid_apple_mpris.py",
            unit_text,
        )

        # Simulate importing installed bridge under the unit's PYTHONDONTWRITEBYTECODE=1 env
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        sub = subprocess.run(
            [
                "/usr/bin/python3",
                "-c",
                f"import importlib.util; s=importlib.util.spec_from_file_location('m', {str(installed_bridge)!r}); "
                "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); assert m._waydroid_adb is not None",
            ],
            cwd="/tmp",
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(sub.returncode, 0, sub.stdout + sub.stderr)
        self.assertFalse((lib_dir / "__pycache__").exists())

        # Uninstall MUST NOT delete unrelated foreign files inside lib_dir
        foreign = lib_dir / "foreign.txt"
        foreign.write_text("keep me\n", encoding="utf-8")
        un1 = self.h.run(["--uninstall"])
        self.assertEqual(un1.returncode, 0, un1.stdout + un1.stderr)
        self.assertFalse(installed_bridge.exists())
        self.assertFalse(installed_adb.exists())
        self.assertTrue(foreign.is_file())
        self.assertEqual(foreign.read_text(encoding="utf-8"), "keep me\n")

        # Without foreign files, clean install + uninstall removes lib_dir completely
        foreign.unlink()
        self.assertEqual(self.h.run([]).returncode, 0)
        self.assertEqual(self.h.run(["--uninstall"]).returncode, 0)
        self.assertFalse(lib_dir.exists())

    def _seed_pre_dex_install(self, distro: str) -> None:
        """Reproduce the legacy managed files and receipts even in a source tarball."""
        import hashlib

        h = self.h
        lib = h.home / ".local/lib/waydroid-apple-music"
        state = h.xdg_state / "waydroid-apple-music"
        env = (
            "WAYDROID_APPLE_MPRIS_CATALOG_ARTWORK=0\n"
            "WAYDROID_APPLE_MPRIS_FORCE_VOLUME=0\n"
            "WAYDROID_APPLE_MPRIS_AUDIO_WATCHDOG=0\n"
            "WAYDROID_APPLE_MPRIS_WATCHDOG_GRACE=1.0\n"
            f"WAYDROID_APPLE_MPRIS_ADB={h.mock_bin / 'adb'}\n"
        )
        if distro == "fedora":
            state /= "fedora"
            env += "WAYDROID_APPLE_MPRIS_NOTIFICATION_FALLBACK=0\n"
        backups = state / "backups"
        backups.mkdir(parents=True)
        (state / "features").mkdir()
        (state / "features/bridge").touch()
        (state / "installer").write_text(distro + "\n")
        (state / "service-before").write_text("not-found\ninactive\n")
        (state / "service-owned").touch()
        if distro == "fedora":
            (state / "mode").write_text("stock\n")
            (state / "install.lock").touch()

        unit = "waydroid-apple-mpris.service"
        # Only the previous bridge's digest matters. The mock service never executes it.
        files = (
            ("bridge.py", lib / "waydroid_apple_mpris.py", b"# previous bridge\n", 0o755),
            ("waydroid_adb.py", lib / "waydroid_adb.py", (ROOT / "scripts/waydroid_adb.py").read_bytes(), 0o644),
            ("service", h.xdg_config / "systemd/user" / unit, (ROOT / "systemd" / unit).read_bytes(), 0o644),
            ("bridge.env", h.xdg_config / "waydroid-apple-music/bridge.env", env.encode(), 0o600),
        )
        for label, path, data, mode in files:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(mode)
            (backups / f"{label}.status").write_text("absent\n")
            (backups / f"{label}.installed-sha256").write_text(hashlib.sha256(data).hexdigest() + "\n")
        mock_state = h.load_mock_state()
        mock_state.update(service_enabled="enabled", service_active="active", service_pid=1001)
        h.save_mock_state(mock_state)

    def _run_ubuntu_pty(
        self,
        script: Path,
        answers: str = "n\n" * 12,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[int, str, str]:
        import pty

        master, slave = pty.openpty()
        try:
            proc = subprocess.Popen(
                ["bash", str(script)],
                stdin=slave,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self.h.env(extra_env),
                text=True,
            )
            os.close(slave)
            os.write(master, answers.encode("utf-8"))
            out, err = proc.communicate(timeout=20)
        finally:
            os.close(master)
        return proc.returncode, out, err

    def test_review17_ubuntu_upgrade_preserves_env_and_modified_dex_and_hashes(self):
        import hashlib

        lib_dir = self.h.home / ".local/lib/waydroid-apple-music"
        env_file = self.h.xdg_config / "waydroid-apple-music/bridge.env"
        state_dir = self.h.xdg_state / "waydroid-apple-music"
        backup_dir = state_dir / "backups"
        dex_file = lib_dir / "waydroid_media_artwork.dex"

        self._seed_pre_dex_install("ubuntu")
        self.assertTrue(env_file.is_file())
        self.assertFalse(dex_file.exists())
        old_env_hash = (backup_dir / "bridge.env.installed-sha256").read_text(encoding="utf-8").strip()

        # 2. User explicitly sets LOCAL_ARTWORK=0 and privacy setting in bridge.env
        user_env = (
            env_file.read_text(encoding="utf-8")
            + "WAYDROID_APPLE_MPRIS_LOCAL_ARTWORK=0\n"
            + "WAYDROID_APPLE_MPRIS_NOTIFICATION_FALLBACK=0\n"
        )
        env_file.write_text(user_env, encoding="utf-8")

        # 3. Upgrade to HEAD: bridge.env MUST be preserved, new DEX & bridge installed
        rc, out, err = self._run_ubuntu_pty(UBUNTU_INSTALLER)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("Leaving user-edited file alone", out)
        self.assertEqual(env_file.read_text(encoding="utf-8"), user_env)
        self.assertEqual(
            (backup_dir / "bridge.env.installed-sha256").read_text(encoding="utf-8").strip(),
            old_env_hash,
        )
        self.assertEqual(dex_file.read_bytes(), (ROOT / "src/waydroid_media_artwork.dex").read_bytes())
        expected_dex_hash = hashlib.sha256((ROOT / "src/waydroid_media_artwork.dex").read_bytes()).hexdigest()
        self.assertEqual(
            (backup_dir / "waydroid_media_artwork.dex.installed-sha256").read_text(encoding="utf-8").strip(),
            expected_dex_hash,
        )

        # 4. User modifies installed DEX; repeat install MUST NOT overwrite it and MUST NOT claim full upgrade
        dex_file.write_bytes(b"user-custom-incompatible-dex")
        rc, out, err = self._run_ubuntu_pty(UBUNTU_INSTALLER)
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("Leaving user-edited file alone", out)
        self.assertIn("Upgrade incomplete", err)
        self.assertNotIn("Installed. Start Apple Music", out)
        self.assertEqual(dex_file.read_bytes(), b"user-custom-incompatible-dex")
        self.assertEqual(
            (backup_dir / "waydroid_media_artwork.dex.installed-sha256").read_text(encoding="utf-8").strip(),
            expected_dex_hash,
        )
        self.assertEqual(env_file.read_text(encoding="utf-8"), user_env)

        # 5. Uninstall MUST leave both user-edited bridge.env and user-edited DEX intact
        un = self.h.run([], script=UBUNTU_UNINSTALL)
        self.assertEqual(un.returncode, 0, un.stdout + un.stderr)
        self.assertEqual(env_file.read_text(encoding="utf-8"), user_env)
        self.assertEqual(dex_file.read_bytes(), b"user-custom-incompatible-dex")
        self.assertFalse((lib_dir / "waydroid_apple_mpris.py").exists())
        self.assertTrue(state_dir.is_dir())
        self.assertIn("Removal incomplete", un.stdout)

    def test_review17_ubuntu_hash_not_updated_on_write_failure_and_clean_lifecycle(self):
        lib_dir = self.h.home / ".local/lib/waydroid-apple-music"
        state_dir = self.h.xdg_state / "waydroid-apple-music"
        backup_dir = state_dir / "backups"
        dex_file = lib_dir / "waydroid_media_artwork.dex"

        # 1. Clean fresh install
        rc, out, err = self._run_ubuntu_pty(UBUNTU_INSTALLER)
        self.assertEqual(rc, 0, out + err)
        orig_dex_hash = (backup_dir / "waydroid_media_artwork.dex.installed-sha256").read_text(encoding="utf-8").strip()

        # 2. Simulate write failure when updating an unmodified file by making install fail
        #    via a read-only destination directory after resetting installed hash to match synthetic file.
        #    Replace DEX with a new content and record its hash as "installed" (so it looks unmodified),
        #    then make lib_dir read-only so `install` cannot write the new version.
        import hashlib

        synthetic = b"previous-clean-version-dex"
        dex_file.write_bytes(synthetic)
        prev_hash = hashlib.sha256(synthetic).hexdigest()
        (backup_dir / "waydroid_media_artwork.dex.installed-sha256").write_text(prev_hash + "\n", encoding="utf-8")
        # Make DEX read-only and lib_dir read-only so `install` fails
        dex_file.chmod(0o444)
        lib_dir.chmod(0o555)
        try:
            rc_fail, out_fail, err_fail = self._run_ubuntu_pty(UBUNTU_INSTALLER)
            self.assertNotEqual(rc_fail, 0, out_fail + err_fail)
            self.assertEqual(
                (backup_dir / "waydroid_media_artwork.dex.installed-sha256").read_text(encoding="utf-8").strip(),
                prev_hash,
            )
            self.assertEqual(dex_file.read_bytes(), synthetic)
        finally:
            lib_dir.chmod(0o755)
            dex_file.chmod(0o644)

        # 3. Clean rerun succeeds and updates hash to HEAD
        rc_ok, out_ok, err_ok = self._run_ubuntu_pty(UBUNTU_INSTALLER)
        self.assertEqual(rc_ok, 0, out_ok + err_ok)
        self.assertEqual(
            (backup_dir / "waydroid_media_artwork.dex.installed-sha256").read_text(encoding="utf-8").strip(),
            orig_dex_hash,
        )

        # 4. Clean uninstall removes all managed files and state
        un = self.h.run([], script=UBUNTU_UNINSTALL)
        self.assertEqual(un.returncode, 0, un.stdout + un.stderr)
        self.assertFalse(dex_file.exists())
        self.assertFalse(lib_dir.exists())
        self.assertFalse(state_dir.exists())

    def test_review18_fedora_interrupted_upgrade_persists_restart_and_clean_rerun_preserves_pid(self):
        lib_dir = self.h.home / ".local/lib/waydroid-apple-music"
        state_dir = self.h.xdg_state / "waydroid-apple-music/fedora"
        marker = state_dir / "pending-bridge-restart"
        dex_file = lib_dir / "waydroid_media_artwork.dex"

        self._seed_pre_dex_install("fedora")
        self.assertEqual(self.h.load_mock_state()["service_active"], "active")
        self.assertFalse(dex_file.exists())
        pid_after_base = self.h.load_mock_state()["service_pid"]

        # 2. Simulate daemon-reload failing with rc=70 during upgrade to HEAD
        st = self.h.load_mock_state()
        st["daemon_reload_rc"] = 70
        self.h.save_mock_state(st)
        self.h.log_file.write_text("", encoding="utf-8")

        r_fail = self.h.run([])
        self.assertEqual(r_fail.returncode, 70, r_fail.stdout + r_fail.stderr)
        self.assertTrue(dex_file.is_file())
        self.assertEqual(dex_file.read_bytes(), (ROOT / "src/waydroid_media_artwork.dex").read_bytes())
        self.assertTrue(marker.is_file())
        self.assertFalse(
            any("systemctl --user restart waydroid-apple-mpris.service" in l for l in self.h.read_log()),
            self.h.read_log(),
        )
        self.assertEqual(self.h.load_mock_state()["service_pid"], pid_after_base)

        # 3. Restore normal systemctl; --verify reports incomplete (rc=3) until restart completes
        st = self.h.load_mock_state()
        st["daemon_reload_rc"] = 0
        self.h.save_mock_state(st)
        ver_pending = self.h.run(["--verify"])
        self.assertEqual(ver_pending.returncode, 3, ver_pending.stdout + ver_pending.stderr)
        self.assertIn("MPRIS bridge restart is still pending", ver_pending.stdout)

        # 4. Simulate restart failure: marker MUST remain until activation succeeds
        st = self.h.load_mock_state()
        st["bridge_restart_rc"] = 1
        self.h.save_mock_state(st)
        r_restart_fail = self.h.run([])
        self.assertNotEqual(r_restart_fail.returncode, 0)
        self.assertTrue(marker.is_file())
        self.assertEqual(self.h.load_mock_state()["service_pid"], pid_after_base)

        # 5. Restore restart; retry MUST restart service, advance PID, and clear marker
        st = self.h.load_mock_state()
        st["bridge_restart_rc"] = 0
        self.h.save_mock_state(st)
        self.h.log_file.write_text("", encoding="utf-8")

        r_retry = self.h.run([])
        self.assertEqual(r_retry.returncode, 0, r_retry.stdout + r_retry.stderr)
        self.assertTrue(
            any("systemctl --user restart waydroid-apple-mpris.service" in l for l in self.h.read_log()),
            self.h.read_log(),
        )
        self.assertFalse(marker.exists())
        pid_after_retry = self.h.load_mock_state()["service_pid"]
        self.assertGreater(pid_after_retry, pid_after_base)

        # 6. Clean rerun with no changes MUST NOT restart service and MUST preserve PID
        self.h.log_file.write_text("", encoding="utf-8")
        r_clean = self.h.run([])
        self.assertEqual(r_clean.returncode, 0, r_clean.stdout + r_clean.stderr)
        self.assertFalse(
            any("systemctl --user restart waydroid-apple-mpris.service" in l for l in self.h.read_log()),
            self.h.read_log(),
        )
        self.assertEqual(self.h.load_mock_state()["service_pid"], pid_after_retry)
        self.assertFalse(marker.exists())

        # 7. --verify passes cleanly, and --uninstall removes everything
        ver_ok = self.h.run(["--verify"])
        self.assertEqual(ver_ok.returncode, 0, ver_ok.stdout + ver_ok.stderr)
        un = self.h.run(["--uninstall"])
        self.assertEqual(un.returncode, 0, un.stdout + un.stderr)
        self.assertFalse(state_dir.exists())
        self.assertFalse(lib_dir.exists())

    def test_verify_container_pid_max_diagnostics_fedora_and_ubuntu(self):
        host_pid_max_file = Path(self.tmp.name) / "host_pid_max"
        host_pid_max_file.write_text("4194304\n", encoding="utf-8")
        extra_env = {"WAM_HOST_PID_MAX_FILE": str(host_pid_max_file)}

        # --- Fedora verify ---
        self.assertEqual(self.h.run([]).returncode, 0)

        # 1. High host pid_max (4194304) with safe container pid_max (65535) -> OK, no warning
        st = self.h.load_mock_state()
        st["container_pid_max"] = "65535"
        st["waydroid_running"] = True
        self.h.save_mock_state(st)
        vf_ok = self.h.run(["--verify"], extra_env=extra_env)
        self.assertEqual(vf_ok.returncode, 0, vf_ok.stdout + vf_ok.stderr)
        self.assertIn("OK: Waydroid container kernel.pid_max is 65535", vf_ok.stdout)
        self.assertNotIn("WARN: Waydroid container kernel.pid_max", vf_ok.stdout)

        # 2. High container pid_max (4194304) -> WARN about 32-bit Android services
        st["container_pid_max"] = "4194304"
        self.h.save_mock_state(st)
        vf_warn = self.h.run(["--verify"], extra_env=extra_env)
        self.assertEqual(vf_warn.returncode, 0, vf_warn.stdout + vf_warn.stderr)
        self.assertIn("WARN: Waydroid container kernel.pid_max is 4194304 (> 65535)", vf_warn.stdout)
        self.assertIn("32-bit Android services", vf_warn.stdout)

        # 3. Running container, but pid_max unreadable -> explicit not-performed warning
        st["container_pid_max"] = ""
        self.h.save_mock_state(st)
        vf_unavail = self.h.run(["--verify"], extra_env=extra_env)
        self.assertEqual(vf_unavail.returncode, 0, vf_unavail.stdout + vf_unavail.stderr)
        self.assertIn("check was not performed (container pid_max unavailable", vf_unavail.stdout)

        # 4. Stopped container -> explicit not-performed warning
        st["waydroid_running"] = False
        self.h.save_mock_state(st)
        vf_stop = self.h.run(["--verify"], extra_env=extra_env)
        self.assertEqual(vf_stop.returncode, 0, vf_stop.stdout + vf_stop.stderr)
        self.assertIn("check was not performed (Waydroid is stopped)", vf_stop.stdout)

        self.assertEqual(self.h.run(["--uninstall"]).returncode, 0)

        # --- Ubuntu verify.sh ---
        rc, out, err = self._run_ubuntu_pty(UBUNTU_INSTALLER)
        self.assertEqual(rc, 0, out + err)

        st = self.h.load_mock_state()
        st["waydroid_running"] = True
        st["container_pid_max"] = "65535"
        self.h.save_mock_state(st)
        vu_ok = self.h.run([], script=UBUNTU_VERIFY, extra_env=extra_env)
        self.assertEqual(vu_ok.returncode, 0, vu_ok.stdout + vu_ok.stderr)
        self.assertIn("OK: Waydroid container kernel.pid_max is 65535", vu_ok.stdout)
        self.assertNotIn("WARN: Waydroid container kernel.pid_max", vu_ok.stdout)

        st["container_pid_max"] = "4194304"
        self.h.save_mock_state(st)
        vu_warn = self.h.run([], script=UBUNTU_VERIFY, extra_env=extra_env)
        self.assertEqual(vu_warn.returncode, 0, vu_warn.stdout + vu_warn.stderr)
        self.assertIn("WARN: Waydroid container kernel.pid_max is 4194304 (> 65535)", vu_warn.stdout)
        self.assertIn("32-bit Android services", vu_warn.stdout)

        st["waydroid_running"] = False
        self.h.save_mock_state(st)
        vu_stop = self.h.run([], script=UBUNTU_VERIFY, extra_env=extra_env)
        self.assertEqual(vu_stop.returncode, 0, vu_stop.stdout + vu_stop.stderr)
        self.assertIn("check was not performed (Waydroid is stopped)", vu_stop.stdout)

        self.assertEqual(self.h.run([], script=UBUNTU_UNINSTALL).returncode, 0)


if __name__ == "__main__":
    unittest.main()
