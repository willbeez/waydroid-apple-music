#!/usr/bin/env python3
"""Optional, reversible Waydroid resource optimizations for Apple Music.

Distro-independent and decoupled from the binary audio HAL patch. Manages only:
  1. Logical Waydroid display resolution (persist.waydroid.width / height)
  2. Android 13 ActivityManager cache limit (device_config max_cached_processes)
  3. Disabling a curated allowlist of 7 non-essential Android packages via
     `pm disable-user --user 0` (only with explicit consent)

Never modifies GMS, GSF, Play Store, Android images, Apple Music auth,
audio overlays, PipeWire, WirePlumber, SELinux, cgroup, or zram.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
from typing import Callable, Iterable

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import waydroid_adb  # noqa: E402


STATE_VERSION = 1
DEFAULT_STATE_REL = Path("waydroid-apple-music") / "waydroid-resources.json"
DEFAULT_LEASES_FILE = Path("/var/lib/misc/dnsmasq.waydroid0.leases")
DEFAULT_CGROUP_DIR = Path("/sys/fs/cgroup/lxc.payload.waydroid")

RESOLUTION_PRESETS: dict[str, tuple[int, int] | None] = {
    "system": None,
    "1280x720": (1280, 720),
    "1600x900": (1600, 900),
    "1920x1080": (1920, 1080),
}
MIN_WIDTH, MAX_WIDTH = 640, 7680
MIN_HEIGHT, MAX_HEIGHT = 480, 4320

MAX_CACHED_CHOICES = ("system", "8", "4")

# Curated 7 non-essential packages verified safe for Apple Music playback/auth.
OPTIONAL_PACKAGES: tuple[str, ...] = (
    "com.google.android.googlequicksearchbox",
    "com.google.android.apps.messaging",
    "com.google.android.ims",
    "com.google.android.syncadapters.calendar",
    "com.google.android.projection.gearhead",
    "com.stevesoltys.seedvault",
    "com.google.android.tts",
)

# Never allow disabling auth, Play Store, core UI, media, or Apple Music.
PROTECTED_PACKAGES: frozenset[str] = frozenset(
    {
        "android",
        "com.android.launcher3",
        "com.android.providers.media.module",
        "com.android.systemui",
        "com.android.vending",
        "com.apple.android.music",
        "com.google.android.gms",
        "com.google.android.gsf",
    }
)

# Android PackageManager enabled integer codes (User 0).
PM_CODE_TO_STATE: dict[int, str] = {
    0: "DEFAULT",
    1: "ENABLED",
    2: "DISABLED",
    3: "DISABLED_USER",
    4: "DISABLED_UNTIL_USED",
}
VALID_PACKAGE_STATES: frozenset[str] = frozenset(PM_CODE_TO_STATE.values()) | {
    "ABSENT"
}
DISABLED_PACKAGE_STATES: frozenset[str] = frozenset(
    {"DISABLED", "DISABLED_USER", "DISABLED_UNTIL_USED"}
)


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str = ""


Runner = Callable[[list[str], float], CommandResult]


def default_runner(cmd: list[str], timeout: float = 10.0) -> CommandResult:
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return CommandResult(
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
        )
    except FileNotFoundError as exc:
        return CommandResult(returncode=127, stdout="", stderr=str(exc))
    except subprocess.TimeoutExpired as exc:
        return CommandResult(
            returncode=124,
            stdout=exc.stdout or "",
            stderr=f"Command timed out after {timeout}s: {' '.join(cmd)}",
        )


def default_state_path() -> Path:
    state_home = os.environ.get("XDG_STATE_HOME")
    base = Path(state_home) if state_home else Path.home() / ".local" / "state"
    return base / DEFAULT_STATE_REL


def parse_resolution(spec: str) -> tuple[str, tuple[int, int] | None]:
    """Parse 'system', a preset, or a custom '<width>x<height>' value."""
    normalized = spec.strip().lower()
    if normalized in RESOLUTION_PRESETS:
        return normalized, RESOLUTION_PRESETS[normalized]
    match = re.fullmatch(r"(\d{3,4})x(\d{3,4})", normalized)
    if not match:
        raise ValueError(
            f"Invalid resolution {spec!r}. Use 'system', '1280x720', "
            "'1600x900', '1920x1080', or '<width>x<height>'."
        )
    width, height = int(match.group(1)), int(match.group(2))
    if not (MIN_WIDTH <= width <= MAX_WIDTH and MIN_HEIGHT <= height <= MAX_HEIGHT):
        raise ValueError(
            f"Resolution {width}x{height} out of supported range "
            f"({MIN_WIDTH}..{MAX_WIDTH} x {MIN_HEIGHT}..{MAX_HEIGHT})."
        )
    return f"{width}x{height}", (width, height)


def parse_max_cached(spec: str) -> str:
    normalized = spec.strip().lower()
    if normalized not in MAX_CACHED_CHOICES:
        raise ValueError(
            f"Invalid max_cached_processes {spec!r}. Allowed: "
            + ", ".join(MAX_CACHED_CHOICES)
        )
    return normalized


def validate_package_selection(packages: Iterable[str]) -> list[str]:
    selected: list[str] = []
    seen: set[str] = set()
    allowed = set(OPTIONAL_PACKAGES)
    for raw in packages:
        pkg = raw.strip()
        if not pkg or pkg in seen:
            continue
        if pkg in PROTECTED_PACKAGES:
            raise ValueError(f"Refusing to modify protected package: {pkg}")
        if pkg not in allowed:
            raise ValueError(
                f"Unsupported package {pkg!r}. Allowed optional packages: "
                + ", ".join(OPTIONAL_PACKAGES)
            )
        seen.add(pkg)
        selected.append(pkg)
    return selected


def effective_resolution(
    width: int, height: int, scale: float | None
) -> tuple[int, int] | None:
    if scale is None or scale <= 0:
        return None
    return (round(width * scale), round(height * scale))


def parse_dumpsys_package_state(dumpsys_output: str) -> str:
    """Extract User 0 PackageManager enabled state from `dumpsys package <pkg>`."""
    if not dumpsys_output.strip():
        raise ValueError("Empty dumpsys package output; cannot determine package state")
    if "Unable to find package:" in dumpsys_output:
        return "ABSENT"
    user_block = re.search(
        r"User 0:[^\n]*?\benabled=(\d+)\b", dumpsys_output
    )
    if user_block:
        code = int(user_block.group(1))
        if code in PM_CODE_TO_STATE:
            return PM_CODE_TO_STATE[code]
    raise ValueError("Could not parse User 0 enabled state from dumpsys package")


def parse_cgroup_memory(cgroup_dir: Path = DEFAULT_CGROUP_DIR) -> dict | None:
    """Read cgroup v2 memory.current, memory.stat, and dmem (read-only)."""
    current_path = cgroup_dir / "memory.current"
    stat_path = cgroup_dir / "memory.stat"
    if not current_path.is_file() or not stat_path.is_file():
        return None
    try:
        mem_current = int(current_path.read_text(encoding="utf-8").strip())
        mem_peak = (
            int((cgroup_dir / "memory.peak").read_text(encoding="utf-8").strip())
            if (cgroup_dir / "memory.peak").is_file()
            else None
        )
        mem_swap = (
            int(
                (cgroup_dir / "memory.swap.current")
                .read_text(encoding="utf-8")
                .strip()
            )
            if (cgroup_dir / "memory.swap.current").is_file()
            else None
        )
        stat: dict[str, int] = {}
        for line in stat_path.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1].isdigit():
                stat[parts[0]] = int(parts[1])
    except (OSError, ValueError):
        return None

    anon = stat.get("anon", 0)
    file_total = stat.get("file", 0)
    file_mapped = stat.get("file_mapped", 0)
    shmem = stat.get("shmem", 0)
    kernel = stat.get("kernel", 0)
    slab_reclaimable = stat.get("slab_reclaimable", 0)
    unmapped_file = max(0, file_total - file_mapped - shmem)

    # Derived indicators; explicitly NOT equal to exact physical RAM.
    non_reclaimable_est = anon + shmem + max(0, kernel - slab_reclaimable)
    working_set_est = non_reclaimable_est + file_mapped

    dmem_current = _read_dmem_sum(cgroup_dir / "dmem.current")
    dmem_peak = _read_dmem_sum(cgroup_dir / "dmem.peak")

    return {
        "memory_current_bytes": mem_current,
        "memory_peak_bytes": mem_peak,
        "memory_swap_current_bytes": mem_swap,
        "anon_bytes": anon,
        "file_bytes": file_total,
        "file_mapped_bytes": file_mapped,
        "shmem_bytes": shmem,
        "unmapped_file_estimate_bytes": unmapped_file,
        "kernel_bytes": kernel,
        "slab_reclaimable_bytes": slab_reclaimable,
        "non_reclaimable_estimate_bytes": non_reclaimable_est,
        "working_set_estimate_bytes": working_set_est,
        "dmem_vram_current_bytes": dmem_current,
        "dmem_vram_peak_bytes": dmem_peak,
    }


def _read_dmem_sum(path: Path) -> int | None:
    if not path.is_file():
        return None
    try:
        total = 0
        found = False
        for line in path.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1].isdigit():
                total += int(parts[1])
                found = True
        return total if found else None
    except OSError:
        return None


class WaydroidBackend:
    """Thin wrapper over standard `waydroid` and `adb` CLI tools."""

    def __init__(
        self,
        *,
        waydroid_bin: str = "waydroid",
        adb_bin: str | None = None,
        adb_serial: str | None = None,
        leases_file: Path = DEFAULT_LEASES_FILE,
        runner: Runner = default_runner,
    ) -> None:
        self.waydroid_bin = waydroid_bin
        self.adb_bin = adb_bin or shutil.which("adb") or "adb"
        self.adb_serial = adb_serial
        self.leases_file = leases_file
        self.runner = runner
        self._pinned_serial: str | None = adb_serial

    def waydroid_session_running(self) -> bool:
        res = self.runner([self.waydroid_bin, "status"], 5.0)
        if res.returncode != 0:
            return False
        running, _, _ = waydroid_adb.parse_waydroid_status(res.stdout)
        return running

    def _waydroid_ip(self) -> str | None:
        def _status_runner(cmd: list[str], timeout: float) -> tuple[int, str]:
            res = self.runner(cmd, timeout)
            return res.returncode, res.stdout

        return waydroid_adb.resolve_waydroid_ip(
            waydroid_bin=self.waydroid_bin,
            leases_file=self.leases_file,
            status_runner=_status_runner,
            timeout=5.0,
        )

    def ensure_adb(self) -> str:
        if self._pinned_serial:
            # Verify pinned target is still ready; NEVER substitute another serial mid-operation.
            if self.adb_serial is None:
                # For dynamically discovered serials, verify Waydroid's IP has not changed.
                live_ip = self._waydroid_ip()
                if not live_ip or f"{live_ip}:5555" != self._pinned_serial:
                    raise RuntimeError(
                        f"Waydroid target changed or stopped during operation "
                        f"(pinned {self._pinned_serial}, live IP {live_ip!r}); aborting."
                    )
            state = self.runner(
                [self.adb_bin, "-s", self._pinned_serial, "get-state"], 3.0
            )
            if state.returncode == 0 and state.stdout.strip() == "device":
                return self._pinned_serial
            if self.adb_serial is not None:
                # Explicit --serial: try connecting only to that exact serial, never another.
                self.runner([self.adb_bin, "connect", self._pinned_serial], 5.0)
                state = self.runner(
                    [self.adb_bin, "-s", self._pinned_serial, "get-state"], 3.0
                )
                if state.returncode == 0 and state.stdout.strip() == "device":
                    return self._pinned_serial
            raise RuntimeError(
                f"Pinned ADB device {self._pinned_serial} is offline or unauthorized; aborting."
            )

        ip = self._waydroid_ip()
        if not ip:
            raise RuntimeError(
                "Waydroid is not running or its IPv4 address is ambiguous/unavailable. Start Waydroid first."
            )
        serial = f"{ip}:5555"
        state = self.runner([self.adb_bin, "-s", serial, "get-state"], 3.0)
        if state.returncode != 0 or state.stdout.strip() != "device":
            self.runner([self.adb_bin, "connect", serial], 5.0)
            state = self.runner([self.adb_bin, "-s", serial, "get-state"], 3.0)
        if state.returncode != 0 or state.stdout.strip() != "device":
            raise RuntimeError(
                f"ADB device {serial} is not ready (approve USB debugging in Waydroid)."
            )
        self._pinned_serial = serial
        return serial

    def adb_shell(self, *args: str, timeout: float = 8.0) -> CommandResult:
        serial = self.ensure_adb()
        return self.runner([self.adb_bin, "-s", serial, "shell", *args], timeout)

    def get_waydroid_prop(self, name: str) -> str | None:
        res = self.runner([self.waydroid_bin, "prop", "get", name], 5.0)
        if res.returncode != 0:
            raise RuntimeError(
                f"Failed to read Waydroid property {name}: {res.stderr.strip() or res.stdout.strip()}"
            )
        value = res.stdout.strip()
        return value if value else None

    def set_waydroid_prop(self, name: str, value: str | None) -> None:
        if not self.waydroid_session_running():
            raise RuntimeError(
                f"Waydroid session stopped before updating {name}."
            )
        target = "" if value is None else value
        res = self.runner([self.waydroid_bin, "prop", "set", name, target], 10.0)
        if res.returncode != 0:
            raise RuntimeError(
                f"Failed to set Waydroid property {name}={target!r}: "
                f"{res.stderr.strip() or res.stdout.strip()}"
            )
        readback = self.get_waydroid_prop(name)
        if readback != value:
            raise RuntimeError(
                f"Verification failed for Waydroid property {name}: "
                f"expected {value!r}, got {readback!r}"
            )

    def get_display_scale(self) -> float | None:
        try:
            res = self.adb_shell("getprop", "waydroid.display_scale", timeout=4.0)
            if res.returncode == 0 and res.stdout.strip():
                return float(res.stdout.strip())
        except (RuntimeError, ValueError):
            pass
        return None

    def get_wm_size(self) -> str | None:
        try:
            res = self.adb_shell("wm", "size", timeout=4.0)
            if res.returncode == 0 and res.stdout.strip():
                return "; ".join(
                    line.strip() for line in res.stdout.splitlines() if line.strip()
                )
        except RuntimeError:
            pass
        return None

    def get_max_cached_processes(self) -> str | None:
        res = self.adb_shell(
            "device_config", "get", "activity_manager", "max_cached_processes"
        )
        if res.returncode != 0:
            raise RuntimeError(
                f"Failed to read device_config max_cached_processes: {res.stderr.strip()}"
            )
        value = res.stdout.strip()
        if not value or value.lower() == "null":
            return None
        return value

    def set_max_cached_processes(self, value: str | None) -> None:
        if value is None:
            res = self.adb_shell(
                "device_config", "delete", "activity_manager", "max_cached_processes"
            )
        else:
            res = self.adb_shell(
                "device_config",
                "put",
                "activity_manager",
                "max_cached_processes",
                value,
            )
        if res.returncode != 0:
            raise RuntimeError(
                f"Failed to update device_config max_cached_processes={value!r}: "
                f"{res.stderr.strip() or res.stdout.strip()}"
            )
        readback = self.get_max_cached_processes()
        if readback != value:
            raise RuntimeError(
                f"Verification failed for device_config max_cached_processes: "
                f"expected {value!r}, got {readback!r}"
            )

    def get_activity_manager_cached_summary(self) -> dict[str, str]:
        summary: dict[str, str] = {}
        try:
            res = self.adb_shell("dumpsys", "activity", "settings", timeout=6.0)
            if res.returncode != 0:
                return summary
            for key in (
                "CUR_MAX_CACHED_PROCESSES",
                "CUR_MAX_EMPTY_PROCESSES",
                "no_kill_cached_processes_post_boot_completed_duration_millis",
            ):
                match = re.search(rf"\b{key}=(\S+)", res.stdout)
                if match:
                    summary[key] = match.group(1)
        except RuntimeError:
            pass
        return summary

    def get_package_state(self, package: str) -> str:
        path_res = self.adb_shell("pm", "path", package, timeout=5.0)
        if path_res.returncode == 124:
            raise RuntimeError(f"Timed out querying pm path for {package}")
        if path_res.returncode != 0 and path_res.stderr.strip():
            raise RuntimeError(
                f"Failed to query pm path for {package}: {path_res.stderr.strip()}"
            )
        dump_res = self.adb_shell("dumpsys", "package", package, timeout=8.0)
        if dump_res.returncode != 0:
            raise RuntimeError(
                f"Failed to inspect package {package}: "
                f"{dump_res.stderr.strip() or f'exit {dump_res.returncode}'}"
            )
        if "Unable to find package:" in dump_res.stdout:
            return "ABSENT"
        if path_res.returncode != 0 or "package:" not in path_res.stdout:
            raise RuntimeError(
                f"Package {package} state is unavailable (pm path rc={path_res.returncode}, "
                "dumpsys did not confirm absence)"
            )
        return parse_dumpsys_package_state(dump_res.stdout)

    def set_package_state(self, package: str, target_state: str) -> None:
        if package in PROTECTED_PACKAGES:
            raise ValueError(f"Refusing to modify protected package: {package}")
        cmd_map = {
            "DEFAULT": ("pm", "default-state", "--user", "0", package),
            "ENABLED": ("pm", "enable", "--user", "0", package),
            "DISABLED": ("pm", "disable", "--user", "0", package),
            "DISABLED_USER": ("pm", "disable-user", "--user", "0", package),
            "DISABLED_UNTIL_USED": (
                "pm",
                "disable-until-used",
                "--user",
                "0",
                package,
            ),
        }
        if target_state not in cmd_map:
            raise ValueError(f"Unsupported package state: {target_state}")
        res = self.adb_shell(*cmd_map[target_state], timeout=8.0)
        if res.returncode != 0:
            raise RuntimeError(
                f"Failed to set {package} to {target_state}: "
                f"{res.stderr.strip() or res.stdout.strip()}"
            )
        readback = self.get_package_state(package)
        if readback != target_state:
            raise RuntimeError(
                f"Verification failed for package {package}: "
                f"expected {target_state!r}, got {readback!r}"
            )


def empty_state() -> dict:
    return {
        "version": STATE_VERSION,
        "resolution": {},
        "activity_manager": {},
        "packages": {},
    }


def load_state(path: Path) -> dict:
    if not path.is_file():
        return empty_state()
    data = json.loads(path.read_text(encoding="utf-8"))
    validate_state(data)
    return data


def validate_state(state: dict) -> None:
    if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
        raise ValueError("Unsupported or damaged resource optimization state file")
    for section in ("resolution", "activity_manager", "packages"):
        if section not in state or not isinstance(state[section], dict):
            raise ValueError(f"Missing or invalid state section: {section}")
    for key in state["resolution"]:
        if key not in ("persist.waydroid.width", "persist.waydroid.height"):
            raise ValueError(f"Unexpected resolution state key: {key}")
    for key in state["activity_manager"]:
        if key != "max_cached_processes":
            raise ValueError(f"Unexpected activity_manager state key: {key}")
    for pkg, entry in state["packages"].items():
        if pkg in PROTECTED_PACKAGES or pkg not in OPTIONAL_PACKAGES:
            raise ValueError(f"Unexpected package state entry: {pkg}")
        orig = entry.get("original", {})
        if orig.get("state") not in VALID_PACKAGE_STATES:
            raise ValueError(f"Invalid saved original package state for {pkg}")


def save_state(path: Path, state: dict) -> None:
    validate_state(state)
    path.parent.mkdir(parents=True, exist_ok=True)
    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    encoded = (json.dumps(state, indent=2, sort_keys=True) + "\n").encode("utf-8")
    for _ in range(16):
        tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(8)}"
        try:
            fd = os.open(tmp_path, open_flags, 0o600)
        except FileExistsError:
            continue
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
                os.fchmod(handle.fileno(), 0o600)
            os.replace(tmp_path, path)
            return
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
    raise RuntimeError(f"Could not allocate unique temp file for {path}")


def _record_prop_original_if_new(
    section: dict, key: str, current_value: str | None
) -> None:
    if key not in section:
        section[key] = {
            "original": {
                "present": current_value is not None,
                "value": current_value,
            },
            "applied": None,
        }


def apply_optimizations(
    backend: WaydroidBackend,
    state_path: Path,
    *,
    resolution: str | None = None,
    max_cached_processes: str | None = None,
    disable_packages: Iterable[str] | None = None,
) -> dict:
    """Apply selected optimizations idempotently without overwriting originals."""
    if (
        resolution is None
        and max_cached_processes is None
        and not disable_packages
    ):
        raise ValueError(
            "No optimization selected. Pass --resolution, "
            "--max-cached-processes, and/or --disable-optional-packages."
        )

    parsed_res = parse_resolution(resolution) if resolution is not None else None
    parsed_mc = (
        parse_max_cached(max_cached_processes)
        if max_cached_processes is not None
        else None
    )
    selected_pkgs = (
        validate_package_selection(disable_packages) if disable_packages else []
    )

    if not backend.waydroid_session_running():
        raise RuntimeError(
            "Waydroid session is not running; start Waydroid before applying resource optimizations."
        )

    state = load_state(state_path)
    state_dirty = False
    report: dict = {
        "changed": False,
        "restart_recommended": False,
        "resolution": None,
        "max_cached_processes": None,
        "packages": {},
        "warnings": [],
    }

    try:
        # 1. Resolution (Waydroid props)
        if parsed_res is not None:
            res_label, dims = parsed_res
            scale = backend.get_display_scale()
            target_w = None if dims is None else str(dims[0])
            target_h = None if dims is None else str(dims[1])

            res_section = state["resolution"]
            res_changed = False
            for prop_name, target_val in (
                ("persist.waydroid.width", target_w),
                ("persist.waydroid.height", target_h),
            ):
                current = backend.get_waydroid_prop(prop_name)
                _record_prop_original_if_new(res_section, prop_name, current)
                state_dirty = True
                target_entry = {
                    "present": target_val is not None,
                    "value": target_val,
                }
                if current != target_val:
                    # Persist original and pending target BEFORE mutating Android property.
                    res_section[prop_name]["pending"] = target_entry
                    save_state(state_path, state)
                    backend.set_waydroid_prop(prop_name, target_val)
                    res_changed = True
                res_section[prop_name]["applied"] = target_entry
                res_section[prop_name].pop("pending", None)
                save_state(state_path, state)

            eff = effective_resolution(dims[0], dims[1], scale) if dims else None
            if dims and scale and abs(scale - 1.0) > 1e-3 and eff:
                report["warnings"].append(
                    f"Wayland display_scale is {scale:g}x: logical {dims[0]}x{dims[1]} "
                    f"renders as ~{eff[0]}x{eff[1]} physical pixels."
                )
            if res_changed:
                report["changed"] = True
                report["restart_recommended"] = True
            report["resolution"] = {
                "requested": res_label,
                "width": target_w,
                "height": target_h,
                "display_scale": scale,
                "effective_physical": f"{eff[0]}x{eff[1]}" if eff else None,
                "changed": res_changed,
            }

        # 2. Android 13 max_cached_processes (device_config)
        if parsed_mc is not None:
            target_mc = None if parsed_mc == "system" else parsed_mc
            am_section = state["activity_manager"]
            current_mc = backend.get_max_cached_processes()
            _record_prop_original_if_new(
                am_section, "max_cached_processes", current_mc
            )
            state_dirty = True
            mc_changed = current_mc != target_mc
            target_mc_entry = {
                "present": target_mc is not None,
                "value": target_mc,
            }
            if mc_changed:
                am_section["max_cached_processes"]["pending"] = target_mc_entry
                save_state(state_path, state)
                backend.set_max_cached_processes(target_mc)
                report["changed"] = True
            am_section["max_cached_processes"]["applied"] = target_mc_entry
            am_section["max_cached_processes"].pop("pending", None)
            save_state(state_path, state)
            report["max_cached_processes"] = {
                "requested": parsed_mc,
                "applied": target_mc,
                "changed": mc_changed,
            }

        # 3. Curated optional packages (only with explicit user selection)
        if selected_pkgs:
            pkg_section = state["packages"]
            for pkg in selected_pkgs:
                current_state = backend.get_package_state(pkg)
                if pkg not in pkg_section:
                    pkg_section[pkg] = {
                        "original": {"state": current_state},
                        "applied": None,
                    }
                elif (
                    pkg_section[pkg]["original"]["state"] == "ABSENT"
                    and current_state != "ABSENT"
                ):
                    # Package appeared after an update; snapshot its real state before first mutation.
                    pkg_section[pkg]["original"]["state"] = current_state
                state_dirty = True
                if current_state == "ABSENT":
                    pkg_section[pkg]["applied"] = {"state": "ABSENT"}
                    pkg_section[pkg].pop("pending", None)
                    save_state(state_path, state)
                    report["packages"][pkg] = {
                        "status": "skipped_absent",
                        "original": pkg_section[pkg]["original"]["state"],
                    }
                    continue
                if current_state in DISABLED_PACKAGE_STATES:
                    pkg_section[pkg]["applied"] = {"state": current_state}
                    pkg_section[pkg].pop("pending", None)
                    save_state(state_path, state)
                    report["packages"][pkg] = {
                        "status": "already_disabled",
                        "state": current_state,
                        "original": pkg_section[pkg]["original"]["state"],
                    }
                    continue
                # Persist original and pending target BEFORE disabling package.
                pkg_section[pkg]["pending"] = {"state": "DISABLED_USER"}
                save_state(state_path, state)
                backend.set_package_state(pkg, "DISABLED_USER")
                pkg_section[pkg]["applied"] = {"state": "DISABLED_USER"}
                pkg_section[pkg].pop("pending", None)
                save_state(state_path, state)
                report["changed"] = True
                report["packages"][pkg] = {
                    "status": "disabled",
                    "state": "DISABLED_USER",
                    "original": pkg_section[pkg]["original"]["state"],
                }
    finally:
        if state_dirty:
            save_state(state_path, state)

    return report


def _persist_restore_progress(state_path: Path, state: dict, remove_state: bool) -> None:
    has_remaining = any(
        state[s] for s in ("resolution", "activity_manager", "packages")
    )
    if remove_state and not has_remaining:
        state_path.unlink(missing_ok=True)
    else:
        save_state(state_path, state)


def _owned_recorded_values(entry: dict, field: str) -> set[str | None]:
    owned: set[str | None] = set()
    for key in ("applied", "pending"):
        block = entry.get(key)
        if isinstance(block, dict):
            owned.add(block.get(field))
    return owned


def restore_optimizations(
    backend: WaydroidBackend,
    state_path: Path,
    *,
    force: bool = False,
    remove_state: bool = True,
) -> dict:
    """Restore original values saved in state_path without clobbering user edits."""
    if not state_path.is_file():
        return {
            "found": False,
            "restored": [],
            "skipped_user_changed": [],
            "restart_recommended": False,
        }

    state = load_state(state_path)
    if not backend.waydroid_session_running():
        raise RuntimeError(
            "Waydroid session is not running; start Waydroid before restoring resource optimizations."
        )

    restored: list[str] = []
    skipped: list[str] = []
    restart_recommended = False

    # 1. Restore resolution properties (persist progress after each item)
    for prop_name, entry in list(state["resolution"].items()):
        owned_vals = _owned_recorded_values(entry, "value")
        orig_val = entry["original"]["value"] if entry["original"]["present"] else None
        current = backend.get_waydroid_prop(prop_name)
        if current == orig_val:
            # Already at original value -> resolved (safe across retries after partial restore).
            restored.append(prop_name)
            del state["resolution"][prop_name]
            _persist_restore_progress(state_path, state, remove_state)
            continue
        if not force and current not in owned_vals:
            skipped.append(prop_name)
            continue
        backend.set_waydroid_prop(prop_name, orig_val)
        restart_recommended = True
        restored.append(prop_name)
        del state["resolution"][prop_name]
        _persist_restore_progress(state_path, state, remove_state)

    # 2. Restore max_cached_processes
    for key, entry in list(state["activity_manager"].items()):
        owned_vals = _owned_recorded_values(entry, "value")
        orig_val = entry["original"]["value"] if entry["original"]["present"] else None
        current = backend.get_max_cached_processes()
        if current == orig_val:
            restored.append(f"activity_manager.{key}")
            del state["activity_manager"][key]
            _persist_restore_progress(state_path, state, remove_state)
            continue
        if not force and current not in owned_vals:
            skipped.append(f"activity_manager.{key}")
            continue
        backend.set_max_cached_processes(orig_val)
        restored.append(f"activity_manager.{key}")
        del state["activity_manager"][key]
        _persist_restore_progress(state_path, state, remove_state)

    # 3. Restore packages to their exact original PackageManager state
    for pkg, entry in list(state["packages"].items()):
        orig_state = entry["original"]["state"]
        applied_state = entry["applied"]["state"] if isinstance(entry.get("applied"), dict) else None
        owned_states = _owned_recorded_values(entry, "state")
        current_state = backend.get_package_state(pkg)
        if current_state == "ABSENT":
            restored.append(pkg)
            del state["packages"][pkg]
            _persist_restore_progress(state_path, state, remove_state)
            continue
        if orig_state == "ABSENT":
            if applied_state == "ABSENT" and not entry.get("pending"):
                restored.append(pkg)
                del state["packages"][pkg]
                _persist_restore_progress(state_path, state, remove_state)
            else:
                # Package was absent originally but somehow disabled; do not silently drop.
                skipped.append(pkg)
            continue
        if current_state == orig_state:
            restored.append(pkg)
            del state["packages"][pkg]
            _persist_restore_progress(state_path, state, remove_state)
            continue
        if not force and current_state not in owned_states:
            skipped.append(pkg)
            continue
        backend.set_package_state(pkg, orig_state)
        restored.append(pkg)
        del state["packages"][pkg]
        _persist_restore_progress(state_path, state, remove_state)

    _persist_restore_progress(state_path, state, remove_state)

    return {
        "found": True,
        "restored": restored,
        "skipped_user_changed": skipped,
        "restart_recommended": restart_recommended,
    }


def collect_status(
    backend: WaydroidBackend,
    state_path: Path,
    cgroup_dir: Path = DEFAULT_CGROUP_DIR,
) -> dict:
    """Collect read-only diagnostics for Waydroid resources and saved state."""
    session_running = backend.waydroid_session_running()
    state = load_state(state_path) if state_path.is_file() else None
    memory = parse_cgroup_memory(cgroup_dir)

    info: dict = {
        "session_running": session_running,
        "state_file": str(state_path),
        "state_present": state is not None,
        "resolution": {},
        "activity_manager": {},
        "packages": {},
        "memory": memory,
        "mismatches": [],
    }

    if not session_running:
        return info

    width = backend.get_waydroid_prop("persist.waydroid.width")
    height = backend.get_waydroid_prop("persist.waydroid.height")
    scale = backend.get_display_scale()
    eff = None
    if width and height and width.isdigit() and height.isdigit():
        eff = effective_resolution(int(width), int(height), scale)
    info["resolution"] = {
        "persist_width": width,
        "persist_height": height,
        "wm_size": backend.get_wm_size(),
        "display_scale": scale,
        "effective_physical": f"{eff[0]}x{eff[1]}" if eff else None,
    }

    mc_override = backend.get_max_cached_processes()
    info["activity_manager"] = {
        "device_config_max_cached_processes": mc_override,
        **backend.get_activity_manager_cached_summary(),
    }

    for pkg in OPTIONAL_PACKAGES:
        try:
            info["packages"][pkg] = backend.get_package_state(pkg)
        except RuntimeError:
            info["packages"][pkg] = "UNKNOWN"

    if state is not None:
        for prop_name, entry in state["resolution"].items():
            actual = width if prop_name.endswith(".width") else height
            if isinstance(entry.get("pending"), dict):
                info["mismatches"].append(
                    f"{prop_name}: incomplete apply (pending {entry['pending'].get('value')!r}, got {actual!r})"
                )
                continue
            if not isinstance(entry.get("applied"), dict):
                info["mismatches"].append(
                    f"{prop_name}: incomplete saved state (applied missing, got {actual!r})"
                )
                continue
            expected = entry["applied"].get("value")
            if actual != expected:
                info["mismatches"].append(
                    f"{prop_name}: expected {expected!r}, got {actual!r}"
                )
        if "max_cached_processes" in state["activity_manager"]:
            entry = state["activity_manager"]["max_cached_processes"]
            if isinstance(entry.get("pending"), dict):
                info["mismatches"].append(
                    f"max_cached_processes: incomplete apply (pending {entry['pending'].get('value')!r}, got {mc_override!r})"
                )
            elif not isinstance(entry.get("applied"), dict):
                info["mismatches"].append(
                    f"max_cached_processes: incomplete saved state (applied missing, got {mc_override!r})"
                )
            else:
                expected = entry["applied"].get("value")
                if mc_override != expected:
                    info["mismatches"].append(
                        f"max_cached_processes: expected {expected!r}, got {mc_override!r}"
                    )
        for pkg, entry in state["packages"].items():
            actual = info["packages"].get(pkg)
            if isinstance(entry.get("pending"), dict):
                info["mismatches"].append(
                    f"{pkg}: incomplete apply (pending {entry['pending'].get('state')!r}, got {actual!r})"
                )
                continue
            if not isinstance(entry.get("applied"), dict):
                info["mismatches"].append(
                    f"{pkg}: incomplete saved state (applied missing, got {actual!r})"
                )
                continue
            expected = entry["applied"].get("state")
            if actual != expected:
                info["mismatches"].append(
                    f"{pkg}: expected {expected!r}, got {actual!r}"
                )

    return info


def _mib(num_bytes: int | None) -> str:
    if num_bytes is None:
        return "n/a"
    return f"{num_bytes / (1024 * 1024):.1f} MiB"


def format_status_text(info: dict) -> str:
    lines: list[str] = []
    lines.append(
        f"Waydroid session: {'RUNNING' if info['session_running'] else 'STOPPED'}"
    )
    lines.append(
        f"State file: {info['state_file']} "
        f"({'present' if info['state_present'] else 'absent'})"
    )
    if info["session_running"]:
        res = info["resolution"]
        w = res.get("persist_width") or "system"
        h = res.get("persist_height") or "system"
        scale = res.get("display_scale")
        eff = res.get("effective_physical")
        res_line = f"Resolution props: {w} x {h}"
        if scale is not None:
            res_line += f" (display_scale={scale:g}x"
            if eff:
                res_line += f", effective ~{eff}"
            res_line += ")"
        lines.append(res_line)
        if res.get("wm_size"):
            lines.append(f"Android wm size: {res['wm_size']}")

        am = info["activity_manager"]
        mc = am.get("device_config_max_cached_processes") or "system"
        cur_mc = am.get("CUR_MAX_CACHED_PROCESSES", "?")
        cur_emp = am.get("CUR_MAX_EMPTY_PROCESSES", "?")
        lines.append(
            f"max_cached_processes: override={mc} "
            f"(CUR_MAX_CACHED={cur_mc}, CUR_MAX_EMPTY={cur_emp})"
        )

        lines.append("Optional packages:")
        for pkg, st in info["packages"].items():
            lines.append(f"  - {pkg}: {st}")

    mem = info.get("memory")
    if mem:
        lines.append("Container cgroup v2 memory (lxc.payload.waydroid):")
        lines.append(
            f"  memory.current: {_mib(mem['memory_current_bytes'])} "
            f"(peak {_mib(mem['memory_peak_bytes'])}, "
            f"swap {_mib(mem['memory_swap_current_bytes'])})"
        )
        lines.append(
            f"  anon: {_mib(mem['anon_bytes'])} | "
            f"file: {_mib(mem['file_bytes'])} "
            f"(mapped {_mib(mem['file_mapped_bytes'])}, "
            f"shmem {_mib(mem['shmem_bytes'])}, "
            f"unmapped ~{_mib(mem['unmapped_file_estimate_bytes'])}) | "
            f"kernel: {_mib(mem['kernel_bytes'])} "
            f"(slab_reclaimable {_mib(mem['slab_reclaimable_bytes'])})"
        )
        lines.append(
            f"  derived estimates (NOT exact physical RAM): "
            f"non-reclaimable ~{_mib(mem['non_reclaimable_estimate_bytes'])}, "
            f"working_set ~{_mib(mem['working_set_estimate_bytes'])}"
        )
        if mem["dmem_vram_current_bytes"] is not None:
            lines.append(
                f"  iGPU VRAM (dmem): {_mib(mem['dmem_vram_current_bytes'])} "
                f"(peak {_mib(mem['dmem_vram_peak_bytes'])})"
            )

    if info["mismatches"]:
        lines.append("State mismatches:")
        for msg in info["mismatches"]:
            lines.append(f"  ! {msg}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage optional, reversible Waydroid resource optimizations."
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=default_state_path(),
        help="Path to JSON state file storing original values.",
    )
    parser.add_argument(
        "--adb",
        default=None,
        help="Explicit path to adb binary.",
    )
    parser.add_argument(
        "--serial",
        default=None,
        help="Explicit ADB serial (e.g. 192.168.240.112:5555).",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_apply = sub.add_parser("apply", help="Apply selected optimizations.")
    p_apply.add_argument(
        "--resolution",
        default=None,
        help="Target logical resolution: system, 1280x720, 1600x900, 1920x1080, or <W>x<H>.",
    )
    p_apply.add_argument(
        "--max-cached-processes",
        default=None,
        choices=MAX_CACHED_CHOICES,
        help="Android 13 ActivityManager cache limit: system, 8 (recommended), or 4 (aggressive).",
    )
    p_apply.add_argument(
        "--disable-optional-packages",
        action="store_true",
        help="Disable the 7 curated non-essential Android packages (requires explicit flag).",
    )
    p_apply.add_argument(
        "--package",
        action="append",
        dest="packages",
        default=None,
        help="Disable specific package(s) from the 7-package allowlist (repeatable).",
    )
    p_apply.add_argument("--json", action="store_true", dest="as_json")

    p_restore = sub.add_parser(
        "restore", help="Restore saved original configuration."
    )
    p_restore.add_argument(
        "--force",
        action="store_true",
        help="Restore even if live values were changed externally.",
    )
    p_restore.add_argument("--json", action="store_true", dest="as_json")

    p_status = sub.add_parser(
        "status", help="Inspect current Waydroid resource settings and memory."
    )
    p_status.add_argument(
        "--check",
        action="store_true",
        help="Exit non-zero if live settings diverge from saved state.",
    )
    p_status.add_argument("--json", action="store_true", dest="as_json")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    backend = WaydroidBackend(adb_bin=args.adb, adb_serial=args.serial)

    try:
        if args.command == "apply":
            pkgs: list[str] = []
            if args.disable_optional_packages:
                pkgs.extend(OPTIONAL_PACKAGES)
            if args.packages:
                pkgs.extend(args.packages)
            result = apply_optimizations(
                backend,
                args.state,
                resolution=args.resolution,
                max_cached_processes=args.max_cached_processes,
                disable_packages=pkgs or None,
            )
            if args.as_json:
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                if result["resolution"]:
                    r = result["resolution"]
                    print(f"Resolution set to {r['requested']}.")
                if result["max_cached_processes"]:
                    m = result["max_cached_processes"]
                    print(f"max_cached_processes set to {m['requested']}.")
                if result["packages"]:
                    for pkg, pinfo in result["packages"].items():
                        print(f"Package {pkg}: {pinfo['status']} (original: {pinfo['original']}).")
                for warning in result["warnings"]:
                    print(f"Note: {warning}")
                if result["restart_recommended"]:
                    print(
                        "Restart the Waydroid session (waydroid session stop && waydroid show-full-ui) "
                        "for resolution changes to take effect."
                    )
            return 0

        if args.command == "restore":
            result = restore_optimizations(
                backend, args.state, force=args.force
            )
            if args.as_json:
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                if not result["found"]:
                    print("No saved resource optimization state found.")
                else:
                    if result["restored"]:
                        print("Restored: " + ", ".join(result["restored"]))
                    if result["skipped_user_changed"]:
                        print(
                            "Left user-changed settings alone: "
                            + ", ".join(result["skipped_user_changed"])
                        )
                    if result["restart_recommended"]:
                        print(
                            "Restart the Waydroid session for restored resolution settings to take effect."
                        )
            return 0

        info = collect_status(backend, args.state)
        if args.as_json:
            print(json.dumps(info, indent=2, sort_keys=True))
        else:
            print(format_status_text(info))
        if args.check:
            if info["state_present"] and not info["session_running"]:
                print(
                    "Waydroid session is stopped; could not verify saved resource optimizations.",
                    file=sys.stderr,
                )
                return 3
            if info["mismatches"]:
                return 1
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Waydroid resource operation failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
