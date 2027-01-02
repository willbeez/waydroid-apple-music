#!/usr/bin/env python3
"""Transactional, recoverable Waydroid audio overlay mode manager."""

from __future__ import annotations

import argparse
import configparser
from contextlib import contextmanager
from dataclasses import dataclass
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Callable

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import patch_waydroid_hires as patcher  # noqa: E402


SCHEMA_VERSION = 1

MODE_STOCK = "stock"
MODE_PCM32_48 = patcher.MODE_PCM32_48
MODE_FIXED_192 = patcher.MODE_FIXED_192
ALL_MODES = (MODE_STOCK, MODE_PCM32_48, MODE_FIXED_192)
OVERLAY_MODES = patcher.SUPPORTED_MODES

PHASE_COMMITTED = "committed"
PHASE_STAGING = "staging"
PHASE_APPLYING = "applying"
PHASE_ROLLING_BACK = "rolling_back"
PHASE_FAILED_ROLLBACK = "failed_rollback"
ALL_PHASES = (
    PHASE_COMMITTED,
    PHASE_STAGING,
    PHASE_APPLYING,
    PHASE_ROLLING_BACK,
    PHASE_FAILED_ROLLBACK,
)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

STAGE_MARKER = ".waydroid-apple-music.stage."
EXPECTED_FILE_MODE = 0o644
EXPECTED_SELINUX_TYPE = "waydroid_data_t"


class AudioStateError(RuntimeError):
    """Base error for Waydroid audio switching and recovery."""


class LockContentionError(AudioStateError):
    """Raised when another writer already holds the audio state lock."""


class MountBusyError(AudioStateError):
    """Raised when Waydroid rootfs remains mounted after stop attempts."""


class ConflictError(AudioStateError):
    """Raised on foreign overrides, overlay_rw shadows, symlinks, or drift."""


class InterruptedTransactionError(AudioStateError):
    """Raised when an unfinished transaction must be recovered first."""


@dataclass(frozen=True)
class AudioPaths:
    waydroid_dir: Path = Path("/var/lib/waydroid")
    state_dir: Path = Path("/var/lib/waydroid-apple-music")

    @classmethod
    def from_root(cls, root: Path) -> AudioPaths:
        return cls(
            waydroid_dir=root / "var" / "lib" / "waydroid",
            state_dir=root / "var" / "lib" / "waydroid-apple-music",
        )

    @property
    def images_dir(self) -> Path:
        return self.waydroid_dir / "images"

    @property
    def vendor_image(self) -> Path:
        return self.images_dir / "vendor.img"

    @property
    def system_image(self) -> Path:
        return self.images_dir / "system.img"

    @property
    def config_path(self) -> Path:
        return self.waydroid_dir / "waydroid.cfg"

    @property
    def overlay_dir(self) -> Path:
        return self.waydroid_dir / "overlay"

    @property
    def overlay_vendor_dir(self) -> Path:
        return self.overlay_dir / "vendor"

    @property
    def overlay_rw_dir(self) -> Path:
        return self.waydroid_dir / "overlay_rw"

    @property
    def overlay_rw_vendor_dir(self) -> Path:
        return self.overlay_rw_dir / "vendor"

    @property
    def rootfs_dir(self) -> Path:
        return self.waydroid_dir / "rootfs"

    @property
    def rootfs_vendor_dir(self) -> Path:
        return self.rootfs_dir / "vendor"

    @property
    def state_file(self) -> Path:
        return self.state_dir / "state.json"

    @property
    def lock_file(self) -> Path:
        return self.state_dir / "lock"

    def overlay_target(self, relative: str) -> Path:
        return self.overlay_vendor_dir / relative

    def overlay_rw_target(self, relative: str) -> Path:
        return self.overlay_rw_vendor_dir / relative

    def mounted_target(self, relative: str) -> Path:
        return self.rootfs_vendor_dir / relative


class SystemOps:
    """System-facing operations abstracted for hermetic testing."""

    def __init__(self, paths: AudioPaths) -> None:
        self.paths = paths

    def run(
        self,
        cmd: list[str],
        *,
        timeout: int = 30,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )

    def is_rootfs_mounted(self) -> bool:
        rootfs = str(self.paths.rootfs_dir)
        prefix = rootfs.rstrip("/") + "/"
        try:
            result = self.run(["findmnt", "-rn", "-o", "TARGET"])
        except FileNotFoundError as error:
            raise MountBusyError(
                "findmnt was not found; install util-linux-core to inspect Waydroid mounts."
            ) from error
        if result.returncode != 0:
            raise MountBusyError(
                f"findmnt failed (rc={result.returncode}): {result.stderr.strip()}"
            )
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if not lines:
            raise MountBusyError(
                "findmnt returned an empty mount table; refusing to assume rootfs is unmounted."
            )
        for target in lines:
            if target == rootfs or target.startswith(prefix):
                return True
        return False

    def is_container_active(self) -> bool:
        result = self.run(["systemctl", "is-active", "waydroid-container.service"])
        return result.returncode == 0 and result.stdout.strip() == "active"

    def stop_waydroid(self) -> None:
        # Try stopping the active desktop user session first if invoked via sudo.
        sudo_user = os.environ.get("SUDO_USER", "").strip()
        if sudo_user and os.geteuid() == 0:
            self.run(["runuser", "-u", sudo_user, "--", "waydroid", "session", "stop"])
        elif os.geteuid() != 0:
            self.run(["waydroid", "session", "stop"])

        for _ in range(40):
            if not self.is_rootfs_mounted():
                break
            time.sleep(0.25)

        if self.is_rootfs_mounted() or self.is_container_active():
            stop_res = self.run(["systemctl", "stop", "waydroid-container.service"])
            if stop_res.returncode != 0:
                raise MountBusyError(
                    "Failed to stop waydroid-container.service: "
                    f"{stop_res.stderr.strip()}"
                )
            for _ in range(20):
                if not self.is_rootfs_mounted():
                    break
                time.sleep(0.25)

    def start_container(self) -> None:
        res = self.run(["systemctl", "start", "waydroid-container.service"])
        if res.returncode != 0:
            raise AudioStateError(
                f"Failed to start waydroid-container.service: {res.stderr.strip()}"
            )

    def selinux_enforcing_or_enabled(self) -> bool:
        if not shutil.which("getenforce"):
            return False
        res = self.run(["getenforce"])
        return res.returncode == 0 and res.stdout.strip() in (
            "Enforcing",
            "Permissive",
        )

    def restorecon(self, path: Path) -> None:
        if not self.selinux_enforcing_or_enabled():
            return
        # Only relabel real system paths under /var/lib/waydroid.
        if not str(path).startswith("/var/lib/waydroid"):
            return
        restorecon_bin = shutil.which("restorecon") or "/usr/sbin/restorecon"
        if not Path(restorecon_bin).exists():
            return
        res = self.run([restorecon_bin, "-F", str(path)])
        if res.returncode != 0:
            raise AudioStateError(
                f"restorecon failed on {path}: {res.stderr.strip()}"
            )

    def verify_selinux_label(self, path: Path) -> None:
        if not self.selinux_enforcing_or_enabled():
            return
        if not str(path).startswith("/var/lib/waydroid"):
            return
        try:
            raw = os.getxattr(path, "security.selinux")
        except OSError as error:
            raise AudioStateError(
                f"Could not read SELinux label on {path}: {error}"
            ) from error
        context = raw.rstrip(b"\x00").decode("utf-8", "replace")
        parts = context.split(":")
        if len(parts) < 3 or parts[2] != EXPECTED_SELINUX_TYPE:
            raise AudioStateError(
                f"Unexpected SELinux context on {path}: {context!r} "
                f"(expected type {EXPECTED_SELINUX_TYPE!r})"
            )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_staged_file_at(
    stage_path: Path,
    content: bytes,
    *,
    mode: int,
    chown_root: bool = False,
) -> Path:
    """Create an exclusive, no-follow staged file at an exact path with descriptor-based perms."""
    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(stage_path, open_flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            os.fchmod(handle.fileno(), mode)
            if chown_root and os.geteuid() == 0:
                os.fchown(handle.fileno(), 0, 0)
        return stage_path
    except BaseException:
        try:
            stage_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _allocate_stage_path(destination: Path, stage_prefix: str = STAGE_MARKER) -> Path:
    for _ in range(16):
        token = secrets.token_hex(8)
        stage_name = f".{destination.name}{stage_prefix}{os.getpid()}.{token}"
        candidate = destination.parent / stage_name
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
    raise AudioStateError(f"Could not allocate unique staging filename for {destination}")


def _write_staged_file(
    destination: Path,
    content: bytes,
    *,
    mode: int,
    stage_prefix: str = STAGE_MARKER,
    chown_root: bool = False,
) -> Path:
    """Create a unique, exclusive, no-follow staged file with descriptor-based perms."""
    last_error: OSError | None = None
    for _ in range(16):
        token = secrets.token_hex(8)
        stage_name = f".{destination.name}{stage_prefix}{os.getpid()}.{token}"
        stage_path = destination.parent / stage_name
        try:
            return _write_staged_file_at(
                stage_path,
                content,
                mode=mode,
                chown_root=chown_root,
            )
        except FileExistsError as error:
            last_error = error
            continue
    raise AudioStateError(
        f"Could not allocate unique staging file for {destination}: {last_error}"
    )


def _atomic_write_bytes(
    destination: Path,
    content: bytes,
    *,
    mode: int,
    stage_prefix: str = STAGE_MARKER,
    chown_root: bool = False,
    stage_path: Path | None = None,
    on_before_rename: Callable[[Path, Path], None] | None = None,
) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if stage_path is not None:
        _write_staged_file_at(
            stage_path,
            content,
            mode=mode,
            chown_root=chown_root,
        )
    else:
        stage_path = _write_staged_file(
            destination,
            content,
            mode=mode,
            stage_prefix=stage_prefix,
            chown_root=chown_root,
        )
    try:
        if on_before_rename is not None:
            on_before_rename(stage_path, destination)
        os.replace(stage_path, destination)
        _fsync_dir(destination.parent)
    except BaseException:
        try:
            stage_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _assert_no_symlinks(
    base: Path,
    target: Path,
    *,
    expected_owner_uid: int | None = None,
    check_parent_dirs: bool = False,
    require_regular_if_exists: bool = False,
    check_target_owner_and_mode: bool = False,
) -> None:
    """Reject symlinks and (optionally) unsafe ownership/permissions from base to target."""
    try:
        base_info = os.lstat(base)
    except FileNotFoundError:
        base_info = None
    if base_info is not None:
        if stat.S_ISLNK(base_info.st_mode):
            raise ConflictError(f"Refusing symlink path: {base}")
        if check_parent_dirs:
            if not stat.S_ISDIR(base_info.st_mode):
                raise ConflictError(f"Expected directory path: {base}")
            if expected_owner_uid is not None and base_info.st_uid != expected_owner_uid:
                raise ConflictError(
                    f"Directory {base} owned by uid {base_info.st_uid}, "
                    f"expected {expected_owner_uid}"
                )
            if stat.S_IMODE(base_info.st_mode) & 0o022:
                raise ConflictError(
                    f"Directory {base} has unsafe writable permissions "
                    f"{oct(stat.S_IMODE(base_info.st_mode))}"
                )
    try:
        rel_parts = target.relative_to(base).parts
    except ValueError as error:
        raise ConflictError(f"Path {target} escapes base {base}") from error
    current = base
    for idx, part in enumerate(rel_parts):
        current = current / part
        is_last = idx == len(rel_parts) - 1
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            break
        if stat.S_ISLNK(info.st_mode):
            raise ConflictError(f"Refusing symlink path: {current}")
        if not is_last:
            if not stat.S_ISDIR(info.st_mode):
                raise ConflictError(f"Expected directory component: {current}")
            if check_parent_dirs:
                if expected_owner_uid is not None and info.st_uid != expected_owner_uid:
                    raise ConflictError(
                        f"Parent directory {current} owned by uid {info.st_uid}, "
                        f"expected {expected_owner_uid}"
                    )
                if stat.S_IMODE(info.st_mode) & 0o022:
                    raise ConflictError(
                        f"Parent directory {current} has unsafe writable permissions "
                        f"{oct(stat.S_IMODE(info.st_mode))}"
                    )
        else:
            if require_regular_if_exists and not stat.S_ISREG(info.st_mode):
                raise ConflictError(f"Expected regular file at {current}")
            if check_target_owner_and_mode:
                if expected_owner_uid is not None and info.st_uid != expected_owner_uid:
                    raise ConflictError(
                        f"Path {current} owned by uid {info.st_uid}, "
                        f"expected {expected_owner_uid}"
                    )
                if stat.S_IMODE(info.st_mode) & 0o022:
                    raise ConflictError(
                        f"Path {current} has unsafe writable permissions "
                        f"{oct(stat.S_IMODE(info.st_mode))}"
                    )


def read_cfg_key(config_path: Path, section: str, key: str) -> tuple[bool, str | None]:
    """Read a single INI key using Waydroid's ConfigParser semantics."""
    if not config_path.is_file():
        return False, None
    parser = configparser.ConfigParser(interpolation=None)
    try:
        with config_path.open("r", encoding="utf-8") as handle:
            parser.read_file(handle)
    except configparser.Error as error:
        raise ConflictError(
            f"Malformed or ambiguous Waydroid config {config_path}: {error}"
        ) from error
    if not parser.has_section(section):
        return False, None
    if not parser.has_option(section, key):
        return False, None
    return True, parser.get(section, key).strip()


def render_cfg_key_update(
    original_text: str,
    section: str,
    key: str,
    new_value: str | None,
) -> str:
    """Surgically set or remove a single INI key while preserving all other lines."""
    lines = original_text.splitlines(keepends=True)
    section_lower = section.lower()
    key_lower = key.lower()
    in_section = False
    section_found = False
    section_insert_index: int | None = None
    key_pattern = re.compile(r"^(\s*)" + re.escape(key) + r"(\s*=\s*)(.*?)(\r?\n?)$", re.IGNORECASE)

    output: list[str] = []
    replaced = False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if in_section and not replaced and new_value is not None:
                output.append(f"{key} = {new_value}\n")
                replaced = True
            current = stripped[1:-1].strip().lower()
            in_section = current == section_lower
            if in_section:
                section_found = True
            output.append(line)
            continue

        if in_section and stripped and not stripped.startswith(("#", ";")):
            match = key_pattern.match(line)
            if match:
                if new_value is None:
                    replaced = True
                    continue
                eol = match.group(4) or "\n"
                output.append(f"{match.group(1)}{key}{match.group(2)}{new_value}{eol}")
                replaced = True
                continue
        output.append(line)
        if in_section:
            section_insert_index = len(output)

    if not replaced and new_value is not None:
        if section_found:
            idx = section_insert_index if section_insert_index is not None else len(output)
            if idx > 0 and not output[idx - 1].endswith("\n"):
                output[idx - 1] += "\n"
            output.insert(idx, f"{key} = {new_value}\n")
        else:
            if output and not output[-1].endswith("\n"):
                output[-1] += "\n"
            if output and output[-1].strip():
                output.append("\n")
            output.append(f"[{section}]\n")
            output.append(f"{key} = {new_value}\n")

    return "".join(output)


def _is_mount_overlays_enabled(present: bool, value: str | None) -> bool:
    """Match Waydroid's tools/config/load.py default ('True') and exact 'True' check."""
    if not present:
        return True
    return value == "True"


class WaydroidAudioManager:
    """Manages recoverable Waydroid audio overlay modes under protected state."""

    def __init__(
        self,
        paths: AudioPaths | None = None,
        ops: SystemOps | None = None,
        *,
        expected_owner_uid: int = 0,
        require_root: bool = True,
        fault_hook: Callable[[str], None] | None = None,
        vendor_builder: Callable[[Path, Path, str], dict[str, dict[str, str]]] | None = None,
        vendor_inspector: Callable[[Path], dict[str, object]] | None = None,
    ) -> None:
        self.paths = paths or AudioPaths()
        self.ops = ops or SystemOps(self.paths)
        self.expected_owner_uid = expected_owner_uid
        self.require_root = require_root
        self.fault_hook = fault_hook
        self.vendor_builder = vendor_builder or patcher.build
        self.vendor_inspector = vendor_inspector or patcher.inspect_vendor_image

    def _trigger_fault(self, point: str) -> None:
        if self.fault_hook is not None:
            self.fault_hook(point)

    def _require_privileged(self) -> None:
        if self.require_root and os.geteuid() != 0:
            raise PermissionError(
                "This operation modifies /var/lib/waydroid and must be run as root (sudo)."
            )

    def _ensure_state_dir(self) -> None:
        state_dir = self.paths.state_dir
        try:
            info = os.lstat(state_dir)
        except FileNotFoundError:
            parent = state_dir.parent
            if parent.is_symlink():
                raise ConflictError(f"Refusing symlink state parent: {parent}")
            state_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
            info = os.lstat(state_dir)
        if stat.S_ISLNK(info.st_mode):
            raise ConflictError(f"Refusing symlink state directory: {state_dir}")
        if not stat.S_ISDIR(info.st_mode):
            raise ConflictError(f"State path is not a directory: {state_dir}")
        if info.st_uid != self.expected_owner_uid:
            raise ConflictError(
                f"State directory {state_dir} owned by uid {info.st_uid}, "
                f"expected {self.expected_owner_uid}"
            )
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise ConflictError(
                f"State directory {state_dir} has unsafe permissions "
                f"{oct(stat.S_IMODE(info.st_mode))}"
            )

    def _validate_existing_state_dir_readonly(self) -> bool:
        state_dir = self.paths.state_dir
        if not state_dir.exists():
            return False
        if state_dir.is_symlink():
            raise ConflictError(f"Refusing symlink state directory: {state_dir}")
        info = os.lstat(state_dir)
        if not stat.S_ISDIR(info.st_mode):
            raise ConflictError(f"State path is not a directory: {state_dir}")
        if info.st_uid != self.expected_owner_uid:
            raise ConflictError(
                f"State directory {state_dir} owned by uid {info.st_uid}, "
                f"expected {self.expected_owner_uid}"
            )
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise ConflictError(
                f"State directory {state_dir} has unsafe permissions "
                f"{oct(stat.S_IMODE(info.st_mode))}"
            )
        if not os.access(state_dir, os.R_OK | os.X_OK):
            raise PermissionError(f"State directory {state_dir} is not readable")
        return True

    @contextmanager
    def _write_lock(self):
        self._ensure_state_dir()
        lock_path = self.paths.lock_file
        open_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(lock_path, open_flags, 0o600)
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise ConflictError(f"Refusing symlink lock file: {lock_path}") from error
            raise
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ConflictError(f"Lock path is not a regular file: {lock_path}")
            if info.st_uid != self.expected_owner_uid:
                raise ConflictError(
                    f"Lock file {lock_path} owned by uid {info.st_uid}, "
                    f"expected {self.expected_owner_uid}"
                )
            if stat.S_IMODE(info.st_mode) & 0o077:
                raise ConflictError(
                    f"Lock file {lock_path} has unsafe permissions "
                    f"{oct(stat.S_IMODE(info.st_mode))}"
                )
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise LockContentionError(
                    "Another waydroid_audio operation is currently in progress."
                ) from error
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    @staticmethod
    def _validate_installed_block(block: object, label: str) -> None:
        if block is None:
            return
        if not isinstance(block, dict):
            raise ConflictError(f"Corrupted audio state: {label} must be an object.")
        mode = block.get("mode")
        if mode not in OVERLAY_MODES:
            raise ConflictError(f"Corrupted audio state: invalid {label}.mode {mode!r}.")
        files = block.get("files")
        if not isinstance(files, dict) or set(files.keys()) != set(patcher.OVERLAY_PATHS):
            raise ConflictError(
                f"Corrupted audio state: {label}.files must contain exact managed overlay paths."
            )
        hashes: dict[str, str] = {}
        for rel in patcher.OVERLAY_PATHS:
            meta = files.get(rel)
            sha_val = meta.get("sha256") if isinstance(meta, dict) else None
            if not isinstance(sha_val, str) or not SHA256_RE.match(sha_val):
                raise ConflictError(
                    f"Corrupted audio state: invalid sha256 for {label}.files[{rel!r}]."
                )
            hashes[rel] = sha_val
        profile = block.get("profile")
        if isinstance(profile, str) and profile in patcher.PROFILES:
            expected = patcher.get_expected_outputs(profile, mode)
            if hashes != expected:
                raise ConflictError(
                    f"Corrupted audio state: {label} hashes do not match built-in profile {profile!r} ({mode})."
                )

    def _validate_state_schema(self, data: object) -> dict:
        if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
            raise ConflictError("Unsupported or corrupted audio state schema.")
        if data.get("owner_uid") != self.expected_owner_uid:
            raise ConflictError(
                f"Audio state owner_uid mismatch: {data.get('owner_uid')!r}"
            )
        if data.get("phase") not in ALL_PHASES:
            raise ConflictError(f"Corrupted audio state: invalid phase {data.get('phase')!r}.")
        if data.get("current_mode") not in ALL_MODES:
            raise ConflictError(
                f"Corrupted audio state: invalid current_mode {data.get('current_mode')!r}."
            )
        for key in ("previous_mode", "target_mode"):
            if key in data and data[key] is not None and data[key] not in ALL_MODES:
                raise ConflictError(
                    f"Corrupted audio state: invalid {key} {data[key]!r}."
                )
        self._validate_installed_block(data.get("installed"), "installed")
        self._validate_installed_block(data.get("previous_installed"), "previous_installed")
        pending = data.get("pending_target_hashes")
        if pending is not None:
            if not isinstance(pending, dict) or set(pending.keys()) != set(patcher.OVERLAY_PATHS):
                raise ConflictError(
                    "Corrupted audio state: pending_target_hashes must contain exact managed overlay paths."
                )
            for rel, sha_val in pending.items():
                if not isinstance(sha_val, str) or not SHA256_RE.match(sha_val):
                    raise ConflictError(
                        f"Corrupted audio state: invalid pending_target_hashes[{rel!r}]."
                    )
            pending_profile = data.get("pending_profile")
            target_mode = data.get("target_mode")
            if (
                isinstance(pending_profile, str)
                and pending_profile in patcher.PROFILES
                and target_mode in OVERLAY_MODES
            ):
                if pending != patcher.get_expected_outputs(pending_profile, target_mode):
                    raise ConflictError(
                        f"Corrupted audio state: pending_target_hashes do not match built-in profile {pending_profile!r}."
                    )
        stage_files = data.get("pending_stage_files")
        if stage_files is not None:
            if not isinstance(stage_files, list) or not all(
                isinstance(item, str) for item in stage_files
            ):
                raise ConflictError(
                    "Corrupted audio state: pending_stage_files must be a list of paths."
                )
            for item in stage_files:
                self._validate_stage_path_entry(item)
        tx_cfg = data.get("pending_config_transition")
        if tx_cfg is not None:
            if not isinstance(tx_cfg, dict) or tx_cfg.get("action") not in ("enable", "disable"):
                raise ConflictError(
                    "Corrupted audio state: invalid pending_config_transition."
                )
        return data

    def _allowed_stage_prefixes(self) -> dict[Path, str]:
        mapping = {
            self.paths.overlay_target(rel).parent: f".{self.paths.overlay_target(rel).name}{STAGE_MARKER}"
            for rel in patcher.OVERLAY_PATHS
        }
        mapping[self.paths.config_path.parent] = f".{self.paths.config_path.name}{STAGE_MARKER}"
        return mapping

    def _validate_stage_path_entry(self, entry: str) -> Path:
        candidate = Path(entry)
        if not candidate.is_absolute() or ".." in candidate.parts:
            raise ConflictError(
                f"Corrupted audio state: invalid staging path {entry!r}."
            )
        allowed = self._allowed_stage_prefixes()
        prefix = allowed.get(candidate.parent)
        if not prefix or not candidate.name.startswith(prefix):
            raise ConflictError(
                f"Corrupted audio state: staging path {entry!r} is outside allowed targets."
            )
        return candidate

    def _load_state(self) -> dict | None:
        state_file = self.paths.state_file
        open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(state_file, open_flags)
        except FileNotFoundError:
            return None
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise ConflictError(f"Refusing symlink state file: {state_file}") from error
            raise
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ConflictError(f"State file is not a regular file: {state_file}")
            if info.st_uid != self.expected_owner_uid:
                raise ConflictError(
                    f"State file {state_file} owned by uid {info.st_uid}, "
                    f"expected {self.expected_owner_uid}"
                )
            if stat.S_IMODE(info.st_mode) & 0o077:
                raise ConflictError(
                    f"State file {state_file} has unsafe permissions "
                    f"{oct(stat.S_IMODE(info.st_mode))}"
                )
            with os.fdopen(fd, "r", encoding="utf-8") as handle:
                fd = -1
                try:
                    data = json.load(handle)
                except json.JSONDecodeError as error:
                    raise ConflictError(
                        f"Corrupted audio state JSON in {state_file}: {error}"
                    ) from error
        finally:
            if fd >= 0:
                os.close(fd)
        return self._validate_state_schema(data)

    def _save_state(self, state: dict) -> None:
        encoded = (json.dumps(state, indent=2, sort_keys=True) + "\n").encode("utf-8")
        _atomic_write_bytes(
            self.paths.state_file,
            encoded,
            mode=0o600,
            stage_prefix=".tmp.",
            chown_root=True,
        )

    def _check_waydroid_paths_safe(self) -> None:
        if not self.paths.waydroid_dir.exists():
            raise FileNotFoundError(
                f"Waydroid directory not found: {self.paths.waydroid_dir}"
            )
        if self.paths.waydroid_dir.is_symlink():
            raise ConflictError(f"Refusing symlink: {self.paths.waydroid_dir}")
        for target in (
            self.paths.config_path,
            self.paths.vendor_image,
            self.paths.system_image,
        ):
            _assert_no_symlinks(
                self.paths.waydroid_dir,
                target,
                expected_owner_uid=self.expected_owner_uid,
                check_parent_dirs=True,
                require_regular_if_exists=True,
                check_target_owner_and_mode=True,
            )
        for target in (
            self.paths.overlay_dir,
            self.paths.overlay_vendor_dir,
            self.paths.overlay_rw_dir,
            self.paths.overlay_rw_vendor_dir,
        ):
            _assert_no_symlinks(
                self.paths.waydroid_dir,
                target,
                expected_owner_uid=self.expected_owner_uid,
                check_parent_dirs=True,
                check_target_owner_and_mode=True,
            )
        for target in (
            *(self.paths.overlay_target(rel) for rel in patcher.OVERLAY_PATHS),
            *(self.paths.overlay_rw_target(rel) for rel in patcher.OVERLAY_PATHS),
        ):
            _assert_no_symlinks(
                self.paths.waydroid_dir,
                target,
                expected_owner_uid=self.expected_owner_uid,
                check_parent_dirs=True,
                require_regular_if_exists=True,
            )

    def _find_overlay_rw_shadows(self) -> list[str]:
        shadows: list[str] = []
        for rel in patcher.OVERLAY_PATHS:
            candidate = self.paths.overlay_rw_target(rel)
            if candidate.exists() or candidate.is_symlink():
                shadows.append(rel)
                continue
            # Also check overlayfs whiteout markers (.wh.<name>)
            whiteout = candidate.parent / f".wh.{candidate.name}"
            if whiteout.exists() or whiteout.is_symlink():
                shadows.append(f"{rel} (whiteout)")
        return shadows

    def _check_images_path_config(self) -> tuple[bool, str | None, str | None]:
        """Verify waydroid.cfg images_path resolves to the default managed images_dir."""
        if not self.paths.config_path.is_file():
            return False, None, f"Waydroid config not found: {self.paths.config_path}"
        present, raw_val = read_cfg_key(self.paths.config_path, "waydroid", "images_path")
        if not present:
            return True, None, None
        val = (raw_val or "").strip()
        if not val:
            return (
                False,
                raw_val,
                "waydroid.cfg specifies an empty images_path; refusing to guess which vendor.img Waydroid mounts.",
            )
        configured = Path(val)
        if not configured.is_absolute() or ".." in configured.parts:
            return (
                False,
                val,
                f"waydroid.cfg specifies an ambiguous images_path={val!r}; refusing to apply audio overlays.",
            )
        expected = os.path.normpath(str(self.paths.images_dir))
        actual = os.path.normpath(val)
        if actual != expected:
            return (
                False,
                val,
                f"waydroid.cfg uses non-default images_path={val!r} (expected {expected!r}); "
                "refusing to validate or patch the default vendor.img while Waydroid mounts another directory.",
            )
        return True, val, None

    def _find_unrelated_overlays(self, tracked_stage_files: set[Path] | None = None) -> list[str]:
        managed_lower = {
            self.paths.overlay_target(rel) for rel in patcher.OVERLAY_PATHS
        }
        if tracked_stage_files:
            managed_lower = managed_lower | tracked_stage_files
        managed_upper = set()
        for rel in patcher.OVERLAY_PATHS:
            target = self.paths.overlay_rw_target(rel)
            managed_upper.add(target)
            managed_upper.add(target.parent / f".wh.{target.name}")

        unrelated: list[str] = []

        def _on_walk_error(err: OSError) -> None:
            raise ConflictError(
                f"Failed to traverse overlay directory {err.filename}: {err}"
            ) from err

        def _scan_root(root: Path, managed: set[Path], prefix: str) -> None:
            if not root.exists():
                return
            if root.is_symlink():
                raise ConflictError(f"Refusing symlink overlay root: {root}")
            for dirpath, dirnames, filenames in os.walk(
                root, topdown=True, onerror=_on_walk_error, followlinks=False
            ):
                base = Path(dirpath)
                for dname in list(dirnames):
                    full_dir = base / dname
                    if full_dir.is_symlink():
                        rel_str = str(full_dir.relative_to(root))
                        unrelated.append(f"{prefix}{rel_str}")
                for fname in filenames:
                    full = base / fname
                    if full in managed:
                        continue
                    rel_str = str(full.relative_to(root))
                    unrelated.append(f"{prefix}{rel_str}")

        _scan_root(self.paths.overlay_dir, managed_lower, "")
        _scan_root(self.paths.overlay_rw_dir, managed_upper, "overlay_rw/")
        return sorted(unrelated)

    def _find_tracked_stage_files(self, state: dict | None) -> list[Path]:
        if not state:
            return []
        raw_list = state.get("pending_stage_files") or []
        found: list[Path] = []
        for entry in raw_list:
            path = self._validate_stage_path_entry(entry)
            if path.exists() or path.is_symlink():
                found.append(path)
        return found

    def _find_untracked_exact_stage_debris(self) -> list[Path]:
        """Find unjournaled files matching our exact managed .<target>.waydroid-apple-music.stage.* prefix."""
        debris: list[Path] = []
        for parent, prefix in self._allowed_stage_prefixes().items():
            if not parent.is_dir():
                continue
            for entry in parent.iterdir():
                if entry.name.startswith(prefix):
                    debris.append(entry)
        return sorted(debris)

    def _find_leftover_stage_files(self, state: dict | None = None) -> list[Path]:
        if state is not None:
            tracked = self._find_tracked_stage_files(state)
            if state.get("phase") != PHASE_COMMITTED:
                # Include both journaled staging files and any exact-prefix debris from an open tx.
                seen = set(tracked)
                for item in self._find_untracked_exact_stage_debris():
                    if item not in seen:
                        tracked.append(item)
                        seen.add(item)
                return tracked
            return tracked
        return self._find_untracked_exact_stage_debris()

    def _vendor_identity(self) -> dict[str, object]:
        img = self.paths.vendor_image
        if not img.is_file():
            raise FileNotFoundError(f"Waydroid vendor image not found: {img}")
        st = img.stat()
        _, vendor_dt = read_cfg_key(self.paths.config_path, "waydroid", "vendor_datetime")
        inspected = self.vendor_inspector(img)
        return {
            "path": str(img),
            "size": st.st_size,
            "mtime_ns": st.st_mtime_ns,
            "vendor_datetime": vendor_dt,
            "supported": inspected["supported"],
            "profile": inspected["profile"],
            "source_sha256": inspected["source_sha256"],
            "reason": inspected["reason"],
        }

    def _system_identity(self) -> dict[str, object]:
        img = self.paths.system_image
        _, sys_dt = read_cfg_key(self.paths.config_path, "waydroid", "system_datetime")
        if not img.is_file():
            return {
                "path": str(img),
                "present": False,
                "size": None,
                "mtime_ns": None,
                "system_datetime": sys_dt,
            }
        st = img.stat()
        return {
            "path": str(img),
            "present": True,
            "size": st.st_size,
            "mtime_ns": st.st_mtime_ns,
            "system_datetime": sys_dt,
        }

    def _inspect_owned_overlays(self, state: dict | None) -> dict[str, list[str]]:
        """Classify on-disk audio overlay files against recorded state."""
        missing_owned: list[str] = []
        drifted_owned: list[str] = []
        drifted_rel: list[str] = []
        foreign_unmanaged: list[str] = []
        foreign_rel: list[str] = []

        installed = (state or {}).get("installed")
        expected_files = (installed or {}).get("files", {}) if installed else {}

        for rel in patcher.OVERLAY_PATHS:
            target = self.paths.overlay_target(rel)
            if not expected_files:
                if target.exists():
                    actual = _sha256_file(target)
                    foreign_rel.append(rel)
                    foreign_unmanaged.append(
                        f"Foreign or legacy unmanaged overlay at {target} (sha256={actual})"
                    )
            else:
                expected_sha = expected_files.get(rel, {}).get("sha256")
                if not target.exists():
                    missing_owned.append(rel)
                else:
                    actual = _sha256_file(target)
                    if actual != expected_sha:
                        drifted_rel.append(rel)
                        drifted_owned.append(
                            f"Managed overlay drifted or tampered at {target}: "
                            f"expected {expected_sha}, found {actual}"
                        )
        return {
            "missing_owned": missing_owned,
            "drifted_owned": drifted_owned,
            "drifted_rel": drifted_rel,
            "foreign_unmanaged": foreign_unmanaged,
            "foreign_rel": foreign_rel,
        }

    def _check_owned_overlays(self, state: dict | None) -> list[str]:
        """Verify on-disk overlay files match our state (or are absent if unmanaged)."""
        inspection = self._inspect_owned_overlays(state)
        conflicts: list[str] = []
        conflicts.extend(inspection["foreign_unmanaged"])
        for rel in inspection["missing_owned"]:
            conflicts.append(f"Managed overlay missing on disk: {self.paths.overlay_target(rel)}")
        conflicts.extend(inspection["drifted_owned"])
        return conflicts

    def _compare_image_updates(
        self,
        state: dict | None,
        vendor_info: dict[str, object] | None,
        system_info: dict[str, object],
    ) -> dict[str, object]:
        """Compare recorded system/vendor image metadata against current images."""
        if not state or state.get("current_mode") not in OVERLAY_MODES:
            return {
                "vendor_audio_changed": False,
                "vendor_image_changed": False,
                "system_image_changed": False,
            }

        installed_vendor = state.get("vendor_image") or {}
        installed_sources = installed_vendor.get("source_sha256")
        current_sources = (vendor_info or {}).get("source_sha256")

        vendor_audio_changed = vendor_info is None or (
            bool(installed_sources) and current_sources != installed_sources
        )
        vendor_meta_changed = False
        if vendor_info is not None and installed_vendor:
            for field in ("size", "mtime_ns", "vendor_datetime"):
                prev = installed_vendor.get(field)
                curr = vendor_info.get(field)
                if prev is not None and curr is not None and prev != curr:
                    vendor_meta_changed = True
                    break

        installed_system = state.get("system_image") or {}
        system_image_changed = False
        if installed_system.get("present"):
            if not system_info.get("present"):
                system_image_changed = True
            else:
                for field in ("size", "mtime_ns", "system_datetime"):
                    prev = installed_system.get(field)
                    curr = system_info.get(field)
                    if prev is not None and curr is not None and prev != curr:
                        system_image_changed = True
                        break

        return {
            "vendor_audio_changed": vendor_audio_changed,
            "vendor_image_changed": vendor_audio_changed or vendor_meta_changed,
            "system_image_changed": system_image_changed,
        }

    def _build_initial_originals(self) -> dict:
        files_orig = {}
        for rel in patcher.OVERLAY_PATHS:
            target = self.paths.overlay_target(rel)
            files_orig[rel] = {
                "present": target.exists(),
                "sha256": _sha256_file(target) if target.exists() else None,
                "mode": stat.S_IMODE(target.stat().st_mode) if target.exists() else None,
                "backup_name": None,
            }
        present, value = read_cfg_key(self.paths.config_path, "waydroid", "mount_overlays")
        return {
            "files": files_orig,
            "config": {
                "section": "waydroid",
                "key": "mount_overlays",
                "present": present,
                "value": value,
                "applied": None,
            },
        }

    def _cleanup_empty_overlay_dirs(self) -> None:
        stop_at = self.paths.overlay_vendor_dir
        for rel in patcher.OVERLAY_PATHS:
            current = self.paths.overlay_target(rel).parent
            while current != stop_at and current.is_relative_to(stop_at):
                try:
                    current.rmdir()
                except OSError:
                    break
                current = current.parent

    def _write_cfg_mount_overlays(
        self,
        state: dict,
        new_value: str | None,
    ) -> None:
        cfg_path = self.paths.config_path
        updated = render_cfg_key_update(
            cfg_path.read_text(encoding="utf-8"),
            "waydroid",
            "mount_overlays",
            new_value,
        )
        cfg_mode = stat.S_IMODE(cfg_path.stat().st_mode)
        stage_path = _allocate_stage_path(cfg_path, STAGE_MARKER)
        pending_stages = list(state.get("pending_stage_files") or [])
        pending_stages.append(str(stage_path))
        state["pending_stage_files"] = pending_stages
        self._save_state(state)
        _atomic_write_bytes(
            cfg_path,
            updated.encode("utf-8"),
            mode=cfg_mode,
            chown_root=True,
            stage_path=stage_path,
            on_before_rename=lambda stage, _dst: self.ops.restorecon(stage),
        )
        self.ops.verify_selinux_label(cfg_path)

    def _apply_config_mount_overlays(self, state: dict, enable: bool) -> str | None:
        cfg_meta = state["originals"]["config"]
        cfg_path = self.paths.config_path
        if not cfg_path.is_file():
            raise FileNotFoundError(f"Waydroid config not found: {cfg_path}")

        current_present, current_value = read_cfg_key(
            cfg_path, "waydroid", "mount_overlays"
        )
        if enable:
            if _is_mount_overlays_enabled(current_present, current_value):
                # Already enabled by Waydroid default or explicit 'True'; leave config untouched.
                return None
            unrelated = self._find_unrelated_overlays(
                set(self._find_tracked_stage_files(state))
            )
            if unrelated:
                raise ConflictError(
                    "Refusing to set mount_overlays = True because unrelated "
                    f"dormant overlay files exist: {unrelated}"
                )
            # Persist intended config transition BEFORE renaming waydroid.cfg so a crash
            # or failed SELinux label check never loses ownership of the change.
            state["pending_config_transition"] = {
                "section": "waydroid",
                "key": "mount_overlays",
                "action": "enable",
                "before_present": current_present,
                "before_value": current_value,
                "intended_value": "True",
            }
            self._save_state(state)
            self._write_cfg_mount_overlays(state, "True")
            cfg_meta["applied"] = "True"
            return None
        else:
            applied = cfg_meta.get("applied")
            if applied is None:
                return None
            if current_value != applied:
                # User modified mount_overlays externally; leave it alone.
                cfg_meta["applied"] = None
                return None
            restore_val = cfg_meta["value"] if cfg_meta["present"] else None
            if not _is_mount_overlays_enabled(bool(cfg_meta["present"]), restore_val):
                unrelated = self._find_unrelated_overlays(
                    set(self._find_tracked_stage_files(state))
                )
                if unrelated:
                    # Preserve mount_overlays = True when third-party overlays
                    # (such as experimental window decorations) are present.
                    cfg_meta["applied"] = None
                    return (
                        "Preserved mount_overlays = True because unrelated "
                        f"overlay(s) exist: {', '.join(unrelated)}"
                    )
            state["pending_config_transition"] = {
                "section": "waydroid",
                "key": "mount_overlays",
                "action": "disable",
                "before_present": current_present,
                "before_value": current_value,
                "intended_value": restore_val,
            }
            self._save_state(state)
            self._write_cfg_mount_overlays(state, restore_val)
            cfg_meta["applied"] = None
            return None

    def _reconcile_config_on_rollback(self, state: dict, target_enabled: bool) -> None:
        cfg_path = self.paths.config_path
        if not cfg_path.is_file():
            return
        cfg_meta = state["originals"]["config"]
        tx_cfg = state.get("pending_config_transition")
        current_present, current_value = read_cfg_key(
            cfg_path, "waydroid", "mount_overlays"
        )
        unrelated = self._find_unrelated_overlays(
            set(self._find_tracked_stage_files(state))
        )

        if not target_enabled:
            if tx_cfg and tx_cfg.get("action") == "enable":
                before_present = bool(tx_cfg.get("before_present"))
                before_value = tx_cfg.get("before_value")
                intended_value = tx_cfg.get("intended_value")
                if current_present == before_present and current_value == before_value:
                    # Crash happened before config rename; original value is still intact.
                    cfg_meta["applied"] = None
                    return
                if current_present and current_value == intended_value:
                    restore_val = before_value if before_present else None
                    if not _is_mount_overlays_enabled(before_present, restore_val) and unrelated:
                        cfg_meta["applied"] = None
                        return
                    self._write_cfg_mount_overlays(state, restore_val)
                    cfg_meta["applied"] = None
                    return
                # External edit occurred; preserve it and relinquish ownership.
                cfg_meta["applied"] = None
                return
            if tx_cfg and tx_cfg.get("action") == "disable":
                intended_value = tx_cfg.get("intended_value")
                before_present = bool(tx_cfg.get("before_present"))
                before_value = tx_cfg.get("before_value")
                if (intended_value is None and not current_present) or (
                    current_present and current_value == intended_value
                ):
                    cfg_meta["applied"] = None
                    return
                if current_present == before_present and current_value == before_value:
                    if not _is_mount_overlays_enabled(intended_value is not None, intended_value) and unrelated:
                        cfg_meta["applied"] = None
                        return
                    self._write_cfg_mount_overlays(state, intended_value)
                    cfg_meta["applied"] = None
                    return
                cfg_meta["applied"] = None
                return
            self._apply_config_mount_overlays(state, enable=False)
        else:
            if tx_cfg and tx_cfg.get("action") == "disable":
                intended_value = tx_cfg.get("intended_value")
                if not _is_mount_overlays_enabled(current_present, current_value):
                    if (intended_value is None and not current_present) or (
                        current_present and current_value == intended_value
                    ):
                        self._write_cfg_mount_overlays(state, "True")
                        cfg_meta["applied"] = "True"
                    return
                return
            self._apply_config_mount_overlays(state, enable=True)

    def _restorecon_tree_to_overlay_root(self, leaf_dir: Path) -> None:
        stop_at = self.paths.overlay_vendor_dir
        dirs: list[Path] = []
        current = leaf_dir
        while current != stop_at and current.is_relative_to(stop_at):
            dirs.append(current)
            current = current.parent
        for directory in reversed(dirs):
            self.ops.restorecon(directory)

    def _stage_and_apply_overlay_files(
        self,
        built_files: dict[str, bytes],
        expected_hashes: dict[str, str],
        state: dict,
    ) -> None:
        staged: dict[str, Path] = {}
        for rel in patcher.OVERLAY_PATHS:
            dest = self.paths.overlay_target(rel)
            dest.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            self._restorecon_tree_to_overlay_root(dest.parent)
            staged[rel] = _allocate_stage_path(dest, STAGE_MARKER)

        state["phase"] = PHASE_STAGING
        state["pending_stage_files"] = [str(staged[rel]) for rel in patcher.OVERLAY_PATHS]
        self._save_state(state)

        for rel in patcher.OVERLAY_PATHS:
            stage_path = staged[rel]
            _write_staged_file_at(
                stage_path,
                built_files[rel],
                mode=EXPECTED_FILE_MODE,
                chown_root=True,
            )
            self.ops.restorecon(stage_path)

            actual_stage_sha = _sha256_file(stage_path)
            if actual_stage_sha != expected_hashes[rel]:
                raise AudioStateError(
                    f"Staged file verification failed for {rel}: "
                    f"expected {expected_hashes[rel]}, found {actual_stage_sha}"
                )
            st_info = os.lstat(stage_path)
            if not stat.S_ISREG(st_info.st_mode) or stat.S_IMODE(st_info.st_mode) != EXPECTED_FILE_MODE:
                raise AudioStateError(f"Staged file permissions mismatch for {rel}")
            self.ops.verify_selinux_label(stage_path)

        self._trigger_fault("after_staging")

        state["phase"] = PHASE_APPLYING
        self._save_state(state)

        if self.ops.is_rootfs_mounted():
            raise MountBusyError(
                "Waydroid rootfs became mounted before overlay commit; aborting."
            )

        for index, rel in enumerate(patcher.OVERLAY_PATHS, start=1):
            dest = self.paths.overlay_target(rel)
            os.replace(staged[rel], dest)
            _fsync_dir(dest.parent)
            self._trigger_fault(f"after_rename_{index}")

        self._apply_config_mount_overlays(state, enable=True)
        self._trigger_fault("after_config")

        # Verify complete final set on disk before committing or restarting.
        for rel in patcher.OVERLAY_PATHS:
            dest = self.paths.overlay_target(rel)
            if not dest.is_file():
                raise AudioStateError(f"Final overlay missing after apply: {dest}")
            actual = _sha256_file(dest)
            if actual != expected_hashes[rel]:
                raise AudioStateError(
                    f"Final overlay hash mismatch for {rel}: "
                    f"expected {expected_hashes[rel]}, found {actual}"
                )
            if stat.S_IMODE(dest.stat().st_mode) != EXPECTED_FILE_MODE:
                raise AudioStateError(f"Final overlay mode mismatch for {rel}")
            self.ops.verify_selinux_label(dest)

    def _remove_owned_overlays(self, state: dict) -> list[str]:
        notes: list[str] = []
        state["phase"] = PHASE_APPLYING
        self._save_state(state)

        if self.ops.is_rootfs_mounted():
            raise MountBusyError(
                "Waydroid rootfs became mounted before overlay removal; aborting."
            )

        for index, rel in enumerate(patcher.OVERLAY_PATHS, start=1):
            dest = self.paths.overlay_target(rel)
            if dest.exists():
                dest.unlink()
                _fsync_dir(dest.parent)
            self._trigger_fault(f"after_remove_{index}")

        self._cleanup_empty_overlay_dirs()
        cfg_note = self._apply_config_mount_overlays(state, enable=False)
        if cfg_note:
            notes.append(cfg_note)

        for rel in patcher.OVERLAY_PATHS:
            dest = self.paths.overlay_target(rel)
            if dest.exists():
                raise AudioStateError(f"Overlay still present after stock restore: {dest}")
        return notes

    def _build_overlay_in_memory(self, mode: str) -> tuple[dict[str, bytes], dict[str, str], str]:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            manifest = self.vendor_builder(self.paths.vendor_image, out_dir, mode)
            built_files: dict[str, bytes] = {}
            expected_hashes: dict[str, str] = {}
            profile_id = ""
            for rel in patcher.OVERLAY_PATHS:
                built_files[rel] = (out_dir / "vendor" / rel).read_bytes()
                expected_hashes[rel] = manifest[rel]["sha256"]
                profile_id = manifest[rel]["profile"]
            return built_files, expected_hashes, profile_id

    def _cleanup_staging_files(self, state: dict | None = None) -> None:
        for leftover in self._find_leftover_stage_files(state):
            try:
                info = os.lstat(leftover)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise ConflictError(
                    f"Refusing to remove non-regular staging path: {leftover}"
                )
            leftover.unlink(missing_ok=True)
            _fsync_dir(leftover.parent)

    def _preflight_rollback_destinations(self, state: dict) -> None:
        """Verify all managed destinations before any rollback mutation."""
        self._check_waydroid_paths_safe()
        shadows = self._find_overlay_rw_shadows()
        if shadows:
            raise ConflictError(
                f"Cannot safely roll back while overlay_rw shadow(s) exist: {shadows}"
            )

        prev_installed = state.get("previous_installed")
        installed = state.get("installed")
        pending_hashes = state.get("pending_target_hashes") or {}

        for rel in patcher.OVERLAY_PATHS:
            dest = self.paths.overlay_target(rel)
            try:
                info = os.lstat(dest)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise ConflictError(
                    f"Cannot safely roll back {dest}: path is not a regular file."
                )
            allowed_for_path: set[str] = set()
            if isinstance(pending_hashes.get(rel), str):
                allowed_for_path.add(pending_hashes[rel])
            for block in (prev_installed, installed):
                if isinstance(block, dict):
                    meta = (block.get("files") or {}).get(rel)
                    if isinstance(meta, dict) and isinstance(meta.get("sha256"), str):
                        allowed_for_path.add(meta["sha256"])
            actual = _sha256_file(dest)
            if not allowed_for_path or actual not in allowed_for_path:
                raise ConflictError(
                    f"Cannot safely roll back {dest}: unexpected hash {actual} "
                    f"(allowed for {rel}: {sorted(allowed_for_path)}). "
                    "Inspect or remove this conflicting file manually before retrying recovery."
                )

    def _rollback(self, state: dict, reason: str) -> None:
        state["phase"] = PHASE_ROLLING_BACK
        state["last_error"] = reason
        self._save_state(state)

        prev_mode = state.get("previous_mode", MODE_STOCK)

        try:
            self._trigger_fault("during_rollback")
            if self.ops.is_rootfs_mounted():
                raise MountBusyError(
                    "Waydroid rootfs became mounted during recovery; aborting."
                )
            # Preflight ALL three destinations, paths, and overlay_rw shadows BEFORE
            # deleting or overwriting any file on disk.
            self._preflight_rollback_destinations(state)
            self._cleanup_staging_files(state)

            restore_prev_overlay = False
            fallback_reason: str | None = None
            if prev_mode != MODE_STOCK:
                ref_vendor = state.get("previous_vendor_image") or state.get("vendor_image") or {}
                installed_vendor_sources = ref_vendor.get("source_sha256")
                images_ok, _, images_err = self._check_images_path_config()
                if not images_ok:
                    current_vendor = None
                    fallback_reason = (
                        f"{images_err}; removed owned overlays to stock instead of restoring old HAL"
                    )
                else:
                    try:
                        current_vendor = self._vendor_identity()
                    except Exception as vendor_err:
                        current_vendor = None
                        fallback_reason = (
                            f"vendor.img unreadable during recovery ({vendor_err}); "
                            "removed owned overlays to stock instead of restoring old HAL"
                        )
                if current_vendor is not None:
                    if not current_vendor["supported"]:
                        fallback_reason = (
                            "vendor.img is no longer a supported profile; "
                            "removed owned overlays to stock instead of restoring old HAL"
                        )
                    elif (
                        installed_vendor_sources
                        and current_vendor["source_sha256"] != installed_vendor_sources
                    ):
                        fallback_reason = (
                            "vendor.img changed since transaction started; "
                            "removed owned overlays to stock instead of restoring old HAL onto a different image"
                        )
                    else:
                        restore_prev_overlay = True

            if not restore_prev_overlay:
                for rel in patcher.OVERLAY_PATHS:
                    dest = self.paths.overlay_target(rel)
                    if dest.exists():
                        dest.unlink()
                        _fsync_dir(dest.parent)
                self._cleanup_empty_overlay_dirs()
                self._reconcile_config_on_rollback(state, target_enabled=False)
                state["current_mode"] = MODE_STOCK
                state["target_mode"] = MODE_STOCK
                state["profile"] = None
                state["installed"] = None
                if fallback_reason:
                    state["last_error"] = fallback_reason
            else:
                built_files, expected_hashes, profile_id = self._build_overlay_in_memory(
                    prev_mode
                )
                for rel in patcher.OVERLAY_PATHS:
                    dest = self.paths.overlay_target(rel)
                    dest.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                    self._restorecon_tree_to_overlay_root(dest.parent)
                    _atomic_write_bytes(
                        dest,
                        built_files[rel],
                        mode=EXPECTED_FILE_MODE,
                        chown_root=True,
                        on_before_rename=lambda stage, _dst: self.ops.restorecon(stage),
                    )
                    if _sha256_file(dest) != expected_hashes[rel]:
                        raise AudioStateError(f"Rollback hash mismatch for {rel}")
                    self.ops.verify_selinux_label(dest)
                self._reconcile_config_on_rollback(state, target_enabled=True)
                state["current_mode"] = prev_mode
                state["target_mode"] = prev_mode
                state["profile"] = profile_id
                state["installed"] = {
                    "mode": prev_mode,
                    "profile": profile_id,
                    "files": {
                        rel: {"sha256": expected_hashes[rel], "mode": EXPECTED_FILE_MODE}
                        for rel in patcher.OVERLAY_PATHS
                    },
                }

            state["phase"] = PHASE_COMMITTED
            state.pop("pending_target_hashes", None)
            state.pop("pending_profile", None)
            state.pop("pending_stage_files", None)
            state.pop("pending_config_transition", None)
            state.pop("previous_installed", None)
            state.pop("previous_vendor_image", None)
            self._save_state(state)
        except Exception as rollback_error:
            state["phase"] = PHASE_FAILED_ROLLBACK
            state["last_error"] = (
                f"Primary error: {reason}; rollback error: {rollback_error}"
            )
            self._save_state(state)
            raise AudioStateError(state["last_error"]) from rollback_error

    def _detect_visible_overlay_mode(
        self,
        overlay_files_present: dict[str, str | None],
        vendor_info: dict[str, object] | None,
    ) -> tuple[str, str | None, dict[str, str] | None]:
        """Identify overlay mode from publicly readable files and built-in profiles."""
        present_values = list(overlay_files_present.values())
        if all(val is None for val in present_values):
            return MODE_STOCK, None, None
        if not all(val is not None for val in present_values):
            return "foreign_or_partial", None, None

        candidate_profiles: list[str] = []
        vendor_profile = (vendor_info or {}).get("profile")
        if isinstance(vendor_profile, str) and vendor_profile in patcher.PROFILES:
            candidate_profiles.append(vendor_profile)
        for profile_id in patcher.PROFILES:
            if profile_id not in candidate_profiles:
                candidate_profiles.append(profile_id)

        for profile_id in candidate_profiles:
            for mode in OVERLAY_MODES:
                expected = patcher.get_expected_outputs(profile_id, mode)
                if overlay_files_present == expected:
                    return mode, profile_id, expected
        return "foreign_or_partial", None, None

    def _verify_effective_mounted(self, expected_mode: str, expected_hashes: dict[str, str] | None) -> dict[str, object]:
        try:
            mounted = self.ops.is_rootfs_mounted()
        except MountBusyError as error:
            return {
                "mounted": None,
                "verified": None,
                "mismatches": [],
                "error": str(error),
            }
        if not mounted:
            return {"mounted": False, "verified": None, "mismatches": []}
        mismatches: list[str] = []
        has_complete_expected = (
            isinstance(expected_hashes, dict)
            and set(expected_hashes.keys()) == set(patcher.OVERLAY_PATHS)
            and all(isinstance(expected_hashes[rel], str) for rel in patcher.OVERLAY_PATHS)
        )
        for rel in patcher.OVERLAY_PATHS:
            mounted_path = self.paths.mounted_target(rel)
            if not mounted_path.is_file():
                mismatches.append(f"Mounted file missing: {mounted_path}")
                continue
            if has_complete_expected:
                actual = _sha256_file(mounted_path)
                if actual != expected_hashes[rel]:  # type: ignore[index]
                    mismatches.append(
                        f"Mounted {rel} mismatch for {expected_mode}: "
                        f"expected {expected_hashes[rel]}, found {actual}"  # type: ignore[index]
                    )
        if mismatches:
            return {
                "mounted": True,
                "verified": False,
                "mismatches": mismatches,
            }
        if not has_complete_expected:
            return {
                "mounted": True,
                "verified": None,
                "mismatches": [],
                "reason": "expected hashes unavailable",
            }
        return {
            "mounted": True,
            "verified": True,
            "mismatches": [],
        }

    def status(self) -> dict[str, object]:
        self._check_waydroid_paths_safe()
        shadows = self._find_overlay_rw_shadows()
        cfg_present, cfg_value = read_cfg_key(
            self.paths.config_path, "waydroid", "mount_overlays"
        )
        mount_overlays_enabled = _is_mount_overlays_enabled(cfg_present, cfg_value)
        images_path_ok, configured_images_path, images_path_error = (
            self._check_images_path_config()
        )

        vendor_info: dict[str, object] | None = None
        vendor_error: str | None = None
        if not images_path_ok:
            vendor_error = images_path_error
        else:
            try:
                vendor_info = self._vendor_identity()
            except Exception as error:
                vendor_error = str(error)

        system_info = self._system_identity()

        state: dict | None = None
        state_unreadable = False
        try:
            if self._validate_existing_state_dir_readonly():
                state = self._load_state()
        except PermissionError:
            state_unreadable = True

        leftover_paths = self._find_leftover_stage_files(
            state if not state_unreadable else None
        )
        leftovers = [str(p) for p in leftover_paths]
        unrelated_overlays = self._find_unrelated_overlays(set(leftover_paths))

        overlay_files_present = {
            rel: (_sha256_file(self.paths.overlay_target(rel)) if self.paths.overlay_target(rel).is_file() else None)
            for rel in patcher.OVERLAY_PATHS
        }
        visible_mode, visible_profile, visible_expected_hashes = (
            self._detect_visible_overlay_mode(overlay_files_present, vendor_info)
        )

        inspection = (
            self._inspect_owned_overlays(state)
            if not state_unreadable
            else {
                "missing_owned": [],
                "drifted_owned": [],
                "drifted_rel": [],
                "foreign_unmanaged": [],
                "foreign_rel": [],
            }
        )
        missing_owned = inspection["missing_owned"]
        drifted_owned = inspection["drifted_owned"]
        drifted_rel = inspection["drifted_rel"]
        foreign_unmanaged = inspection["foreign_unmanaged"]
        foreign_rel = inspection["foreign_rel"]

        conflicts: list[str] = []
        if shadows:
            conflicts.append(f"overlay_rw shadow(s) present: {shadows}")
        if leftovers:
            conflicts.append(f"leftover staging file(s): {leftovers}")
        conflicts.extend(foreign_unmanaged)
        conflicts.extend(drifted_owned)

        image_updates = self._compare_image_updates(state, vendor_info, system_info)
        stale_reasons: list[str] = []
        conflict_kind: str | None = None
        warnings: list[str] = []
        recovery_hints: list[str] = []
        safe_stock_cleanup_allowed = False

        if shadows:
            conflict_kind = "overlay_rw_shadow"
        elif foreign_rel:
            conflict_kind = (
                "foreign_policy_only"
                if foreign_rel == [patcher.POLICY_PATH]
                else "foreign_overlay"
            )
        elif drifted_rel:
            conflict_kind = (
                "policy_only_drift"
                if drifted_rel == [patcher.POLICY_PATH]
                else "hal_or_mixed_drift"
            )

        # Classify overall state cleanly.
        if leftovers or (state and state.get("phase") != PHASE_COMMITTED):
            classification = "interrupted"
            effective_mode = (state or {}).get("current_mode", "unknown") if not state_unreadable else "unknown"
            recovery_hints.append(
                "Run `sudo /usr/bin/python3 scripts/waydroid_audio.py recover` to clean up the interrupted transaction."
            )
        elif shadows or foreign_unmanaged or drifted_owned:
            classification = "foreign_or_drift"
            effective_mode = (state or {}).get("current_mode", "unknown") if not state_unreadable else "unknown"
            if conflict_kind == "policy_only_drift":
                recovery_hints.append(
                    "Only vendor/etc/audio_policy_configuration.xml differs from the managed hash. "
                    "Inspect or remove that conflicting file before re-applying or switching to stock."
                )
            elif conflict_kind == "overlay_rw_shadow":
                recovery_hints.append(
                    "Remove the conflicting audio file(s) under /var/lib/waydroid/overlay_rw/vendor while Waydroid is stopped."
                )
            else:
                recovery_hints.append(
                    "Inspect and remove or back up the conflicting audio file(s) under /var/lib/waydroid/overlay/vendor; "
                    "unrelated third-party overlays will be preserved."
                )
        elif state_unreadable:
            classification = "root_state_unreadable"
            effective_mode = "unknown"
            recovery_hints.append(
                "Run `sudo /usr/bin/python3 scripts/waydroid_audio.py status` for full protected state inspection."
            )
        elif state and state.get("current_mode") in OVERLAY_MODES:
            effective_mode = state["current_mode"]
            if image_updates["vendor_audio_changed"]:
                if vendor_info is None:
                    stale_reasons.append("vendor_unreadable")
                elif vendor_info.get("supported"):
                    stale_reasons.append("vendor_updated_supported")
                else:
                    stale_reasons.append("vendor_updated_unsupported")
            if missing_owned:
                if len(missing_owned) == len(patcher.OVERLAY_PATHS):
                    stale_reasons.append("owned_overlay_removed")
                else:
                    stale_reasons.append("owned_overlay_partially_removed")

            if stale_reasons:
                classification = "stale"
                safe_stock_cleanup_allowed = True
                if "vendor_updated_unsupported" in stale_reasons:
                    recovery_hints.append(
                        "Waydroid vendor.img was updated to an unsupported build; old audio overlays are stale and will not be repatched automatically. "
                        "Restore stock safely with: sudo /usr/bin/python3 scripts/waydroid_audio.py apply --mode stock"
                    )
                elif "vendor_updated_supported" in stale_reasons:
                    recovery_hints.append(
                        "Waydroid vendor.img was updated to a different supported build. "
                        "Switch to stock first (`apply --mode stock`) or explicitly re-apply the target mode after verifying compatibility."
                    )
                elif "vendor_unreadable" in stale_reasons:
                    recovery_hints.append(
                        "Waydroid vendor.img is missing or unreadable. Safely remove stale overlays with: "
                        "sudo /usr/bin/python3 scripts/waydroid_audio.py apply --mode stock"
                    )
                if "owned_overlay_removed" in stale_reasons or "owned_overlay_partially_removed" in stale_reasons:
                    recovery_hints.append(
                        f"Managed audio overlay file(s) missing on disk ({missing_owned}). "
                        "Reconcile safely to stock with: sudo /usr/bin/python3 scripts/waydroid_audio.py apply --mode stock"
                    )
            elif not mount_overlays_enabled:
                classification = "inactive_overlay"
                safe_stock_cleanup_allowed = True
                recovery_hints.append(
                    "Managed audio overlays exist on disk, but mount_overlays is disabled in waydroid.cfg. "
                    "Re-apply your target mode or switch to stock (`apply --mode stock`)."
                )
            else:
                classification = "active_mode"
                safe_stock_cleanup_allowed = True
        else:
            effective_mode = MODE_STOCK
            classification = "clean_stock"
            safe_stock_cleanup_allowed = True

        if image_updates["system_image_changed"]:
            warnings.append(
                "Waydroid system.img changed since the audio overlay was applied; "
                "verify mounted audio and Apple Music playback."
            )
        if image_updates["vendor_image_changed"] and not image_updates["vendor_audio_changed"]:
            warnings.append(
                "Waydroid vendor.img metadata changed (audio HAL/policy source hashes still match); "
                "verify mounted audio after restarting Waydroid."
            )

        expected_mounted_hashes: dict[str, str] | None = None
        if classification == "active_mode" and state and state.get("installed"):
            expected_mounted_hashes = {
                rel: meta["sha256"]
                for rel, meta in state["installed"]["files"].items()
            }
        elif classification == "clean_stock" and vendor_info:
            expected_mounted_hashes = vendor_info["source_sha256"]  # type: ignore[assignment]
        elif classification == "root_state_unreadable":
            if visible_mode == MODE_STOCK and vendor_info:
                expected_mounted_hashes = vendor_info["source_sha256"]  # type: ignore[assignment]
            elif visible_mode in OVERLAY_MODES and mount_overlays_enabled and visible_expected_hashes:
                expected_mounted_hashes = visible_expected_hashes

        mounted_check = self._verify_effective_mounted(
            effective_mode if effective_mode != "unknown" else visible_mode,
            expected_mounted_hashes,
        )
        if mounted_check["mounted"] and mounted_check["verified"] is False:
            recovery_hints.append(
                "Running Waydroid container mounts audio files that do not match the expected mode; "
                "restart Waydroid (`waydroid session stop && sudo systemctl restart waydroid-container`) before relaunching Apple Music."
            )

        return {
            "classification": classification,
            "mode": effective_mode,
            "visible_mode": visible_mode,
            "visible_profile": visible_profile,
            "phase": (state or {}).get("phase", PHASE_COMMITTED) if not state_unreadable else "unreadable",
            "mount_overlays": cfg_value if cfg_present else "True (default)",
            "mount_overlays_enabled": mount_overlays_enabled,
            "images_path": configured_images_path or str(self.paths.images_dir),
            "images_path_supported": images_path_ok,
            "overlay_files": overlay_files_present,
            "missing_owned_overlays": missing_owned,
            "unrelated_overlays": unrelated_overlays,
            "overlay_rw_shadows": shadows,
            "leftover_stage_files": leftovers,
            "conflicts": conflicts,
            "conflict_kind": conflict_kind,
            "stale_reasons": stale_reasons,
            "safe_stock_cleanup_allowed": safe_stock_cleanup_allowed,
            "image_updates": image_updates,
            "system_image": system_info,
            "vendor": vendor_info,
            "vendor_error": vendor_error,
            "mounted": mounted_check,
            "warnings": warnings,
            "recovery_hints": recovery_hints,
            "last_error": (state or {}).get("last_error") if not state_unreadable else None,
        }

    def apply(self, mode: str, *, restart_container: bool = True) -> dict[str, object]:
        self._require_privileged()
        if mode not in ALL_MODES:
            raise ValueError(f"Unsupported mode {mode!r}; expected one of {ALL_MODES}")

        with self._write_lock():
            self._check_waydroid_paths_safe()
            state = self._load_state()
            if state and state.get("phase") != PHASE_COMMITTED:
                raise InterruptedTransactionError(
                    f"Audio state is in phase {state.get('phase')!r} "
                    f"({state.get('last_error') or 'interrupted write'}). "
                    "Run `waydroid_audio.py recover` before applying a new mode."
                )

            leftovers = self._find_leftover_stage_files(state)
            if leftovers:
                raise InterruptedTransactionError(
                    f"Leftover staging files found: {[str(p) for p in leftovers]}. "
                    "Run `waydroid_audio.py recover` first."
                )

            shadows = self._find_overlay_rw_shadows()
            if shadows:
                raise ConflictError(
                    f"Refusing to modify audio overlays while overlay_rw shadows exist: {shadows}"
                )

            inspection = self._inspect_owned_overlays(state)
            hard_conflicts = (
                inspection["foreign_unmanaged"] + inspection["drifted_owned"]
            )
            if hard_conflicts:
                raise ConflictError(
                    "; ".join(hard_conflicts)
                    + ". Inspect or remove the conflicting audio file(s) manually; unrelated third-party overlays are not modified."
                )
            if mode in OVERLAY_MODES and inspection["missing_owned"]:
                raise ConflictError(
                    f"Managed audio overlay file(s) are missing on disk ({inspection['missing_owned']}). "
                    "Refusing automatic repatch over partial overlay state; run "
                    "`sudo /usr/bin/python3 scripts/waydroid_audio.py apply --mode stock` first."
                )

            # Build and validate inputs BEFORE stopping Waydroid.
            built_files: dict[str, bytes] | None = None
            expected_hashes: dict[str, str] | None = None
            profile_id: str | None = None
            vendor_before: dict[str, object] | None = None
            system_before = self._system_identity()

            if mode in OVERLAY_MODES:
                images_ok, _, images_err = self._check_images_path_config()
                if not images_ok:
                    raise ValueError(images_err or "Unsupported Waydroid images_path")
                vendor_before = self._vendor_identity()
                if not vendor_before["supported"]:
                    hint = (
                        " Run `sudo /usr/bin/python3 scripts/waydroid_audio.py apply --mode stock` "
                        "to remove stale overlays safely."
                        if state and state.get("current_mode") in OVERLAY_MODES
                        else " Stock mode remains available."
                    )
                    raise ValueError(
                        f"Unsupported vendor image for {mode}: {vendor_before['reason']}.{hint}"
                    )
                built_files, expected_hashes, profile_id = self._build_overlay_in_memory(
                    mode
                )
            else:
                images_ok, _, _ = self._check_images_path_config()
                if images_ok and self.paths.vendor_image.is_file():
                    try:
                        vendor_before = self._vendor_identity()
                    except Exception:
                        vendor_before = None

            current_mode = (state or {}).get("current_mode", MODE_STOCK)
            if current_mode == mode:
                # Idempotent no-op if already cleanly in the requested mode.
                if mode == MODE_STOCK:
                    return {
                        "changed": False,
                        "mode": MODE_STOCK,
                        "status": self.status(),
                    }
                installed_vendor_sources = (
                    (state or {}).get("vendor_image") or {}
                ).get("source_sha256")
                vendor_matches = (
                    not installed_vendor_sources
                    or (vendor_before or {}).get("source_sha256") == installed_vendor_sources
                )
                if (
                    state
                    and state.get("installed")
                    and vendor_matches
                    and {
                        rel: meta["sha256"]
                        for rel, meta in state["installed"]["files"].items()
                    }
                    == expected_hashes
                ):
                    cfg_present, cfg_val = read_cfg_key(
                        self.paths.config_path, "waydroid", "mount_overlays"
                    )
                    if _is_mount_overlays_enabled(cfg_present, cfg_val):
                        return {
                            "changed": False,
                            "mode": mode,
                            "profile": profile_id,
                            "status": self.status(),
                        }

            # Check unrelated dormant overlays BEFORE stopping Waydroid if we
            # would need to flip mount_overlays = True.
            if mode in OVERLAY_MODES:
                cfg_present, cfg_val = read_cfg_key(
                    self.paths.config_path, "waydroid", "mount_overlays"
                )
                if not _is_mount_overlays_enabled(cfg_present, cfg_val):
                    unrelated = self._find_unrelated_overlays()
                    if unrelated:
                        raise ConflictError(
                            "Refusing to enable mount_overlays because unrelated "
                            f"dormant overlay files exist: {unrelated}"
                        )

            was_container_active = self.ops.is_container_active()
            if self.ops.is_rootfs_mounted() or was_container_active:
                self.ops.stop_waydroid()
            if self.ops.is_rootfs_mounted():
                raise MountBusyError(
                    "Waydroid rootfs is still mounted after stop attempt; "
                    "no audio files were changed."
                )

            # Recheck inputs after stopping Waydroid to close TOCTOU window.
            self._check_waydroid_paths_safe()
            if self._find_overlay_rw_shadows():
                raise ConflictError("overlay_rw shadow appeared during stop")
            recheck_inspection = self._inspect_owned_overlays(state)
            recheck_hard = (
                recheck_inspection["foreign_unmanaged"]
                + recheck_inspection["drifted_owned"]
            )
            if recheck_hard:
                raise ConflictError("; ".join(recheck_hard))
            if mode in OVERLAY_MODES and recheck_inspection["missing_owned"]:
                raise ConflictError(
                    f"Managed audio overlay file(s) disappeared during stop: {recheck_inspection['missing_owned']}"
                )

            if mode in OVERLAY_MODES:
                images_ok_after, _, images_err_after = self._check_images_path_config()
                if not images_ok_after:
                    raise ConflictError(
                        images_err_after or "Waydroid images_path changed while stopping Waydroid."
                    )
                vendor_after = self._vendor_identity()
                if vendor_after["source_sha256"] != vendor_before["source_sha256"]:  # type: ignore[index]
                    raise ConflictError(
                        "Waydroid vendor.img changed while stopping Waydroid; aborting."
                    )
                system_before = self._system_identity()

            # Initialize or update persistent journal while preserving first originals.
            if state is None:
                state = {
                    "schema_version": SCHEMA_VERSION,
                    "owner_uid": self.expected_owner_uid,
                    "phase": PHASE_COMMITTED,
                    "current_mode": MODE_STOCK,
                    "previous_mode": MODE_STOCK,
                    "target_mode": mode,
                    "profile": None,
                    "vendor_image": vendor_before,
                    "system_image": system_before,
                    "originals": self._build_initial_originals(),
                    "installed": None,
                    "last_error": None,
                }
            else:
                prev_mode = state.get("current_mode", MODE_STOCK)
                state["previous_mode"] = prev_mode
                state["target_mode"] = mode
                state["previous_installed"] = state.get("installed")
                state["previous_vendor_image"] = state.get("vendor_image")
                if prev_mode == MODE_STOCK and mode in OVERLAY_MODES:
                    # Refresh baseline when starting a new ownership period from stock.
                    state["originals"] = self._build_initial_originals()
                if vendor_before is not None:
                    state["vendor_image"] = vendor_before
                state["system_image"] = system_before

            if expected_hashes is not None:
                state["pending_target_hashes"] = dict(expected_hashes)
                state["pending_profile"] = profile_id
            else:
                state.pop("pending_target_hashes", None)
                state.pop("pending_profile", None)

            notes: list[str] = []
            try:
                if mode in OVERLAY_MODES:
                    assert built_files is not None and expected_hashes is not None
                    self._stage_and_apply_overlay_files(
                        built_files, expected_hashes, state
                    )
                    state["current_mode"] = mode
                    state["profile"] = profile_id
                    state["installed"] = {
                        "mode": mode,
                        "profile": profile_id,
                        "files": {
                            rel: {
                                "sha256": expected_hashes[rel],
                                "mode": EXPECTED_FILE_MODE,
                            }
                            for rel in patcher.OVERLAY_PATHS
                        },
                    }
                else:
                    notes.extend(self._remove_owned_overlays(state))
                    state["current_mode"] = MODE_STOCK
                    state["profile"] = None
                    state["installed"] = None

                state["phase"] = PHASE_COMMITTED
                state["last_error"] = None
                state.pop("pending_target_hashes", None)
                state.pop("pending_profile", None)
                state.pop("pending_stage_files", None)
                state.pop("pending_config_transition", None)
                state.pop("previous_installed", None)
                state.pop("previous_vendor_image", None)
                self._save_state(state)
            except Exception as apply_error:
                self._rollback(state, str(apply_error))
                if restart_container and was_container_active and state.get("phase") == PHASE_COMMITTED:
                    try:
                        self.ops.start_container()
                    except AudioStateError:
                        pass
                raise AudioStateError(
                    f"Applying mode {mode!r} failed ({apply_error}); "
                    f"rolled back cleanly to {state['current_mode']!r}."
                ) from apply_error

            restart_error: str | None = None
            if restart_container and was_container_active:
                try:
                    self.ops.start_container()
                except AudioStateError as err:
                    restart_error = str(err)

            result: dict[str, object] = {
                "changed": True,
                "committed": True,
                "mode": state["current_mode"],
                "profile": state["profile"],
                "restart_error": restart_error,
                "status": self.status(),
            }
            if notes:
                result["notes"] = notes
            return result

    def recover(self, *, restart_container: bool = False) -> dict[str, object]:
        self._require_privileged()

        with self._write_lock():
            self._check_waydroid_paths_safe()
            state = self._load_state()
            leftovers = self._find_leftover_stage_files(state)

            if state is None and not leftovers:
                return {
                    "recovered": False,
                    "message": "No interrupted audio transaction found.",
                    "status": self.status(),
                }

            if state is not None and state.get("phase") == PHASE_COMMITTED and not leftovers:
                return {
                    "recovered": False,
                    "message": "Audio state is already committed and clean.",
                    "status": self.status(),
                }

            was_container_active = self.ops.is_container_active()
            if self.ops.is_rootfs_mounted() or was_container_active:
                self.ops.stop_waydroid()
            if self.ops.is_rootfs_mounted():
                raise MountBusyError(
                    "Waydroid rootfs is still mounted; cannot recover safely."
                )

            # Post-stop safety checks matching apply().
            self._check_waydroid_paths_safe()
            shadows = self._find_overlay_rw_shadows()
            if shadows:
                raise ConflictError(
                    f"Cannot safely recover while overlay_rw shadow(s) exist: {shadows}"
                )

            if state is None or state.get("phase") == PHASE_COMMITTED:
                # Only remove tracked/exact leftover staging debris; never roll back a committed mode.
                self._cleanup_staging_files(state)
                if state is not None and "pending_stage_files" in state:
                    state.pop("pending_stage_files", None)
                    self._save_state(state)
                return {
                    "recovered": True,
                    "mode": (state or {}).get("current_mode", MODE_STOCK),
                    "status": self.status(),
                }

            self._rollback(
                state,
                state.get("last_error") or f"interrupted in phase {state.get('phase')}",
            )

            if restart_container and was_container_active:
                self.ops.start_container()

            return {
                "recovered": True,
                "mode": state["current_mode"],
                "status": self.status(),
            }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    status_parser = subparsers.add_parser(
        "status", help="Inspect Waydroid audio overlay and vendor compatibility."
    )
    status_parser.add_argument("--json", action="store_true", dest="as_json")

    apply_parser = subparsers.add_parser(
        "apply", help="Switch Waydroid audio mode transactionally (requires root)."
    )
    apply_parser.add_argument("--mode", choices=ALL_MODES, required=True)
    apply_parser.add_argument(
        "--no-restart",
        action="store_true",
        help="Do not restart waydroid-container.service after applying.",
    )
    apply_parser.add_argument("--json", action="store_true", dest="as_json")

    recover_parser = subparsers.add_parser(
        "recover", help="Recover an interrupted audio mode transaction (requires root)."
    )
    recover_parser.add_argument("--restart", action="store_true")
    recover_parser.add_argument("--json", action="store_true", dest="as_json")

    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    manager = WaydroidAudioManager()
    try:
        if args.command == "status":
            result = manager.status()
        elif args.command == "apply":
            result = manager.apply(args.mode, restart_container=not args.no_restart)
        else:
            result = manager.recover(restart_container=args.restart)
    except (AudioStateError, FileNotFoundError, OSError, PermissionError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1

    if getattr(args, "as_json", False):
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        if args.command == "status":
            print(f"classification: {result['classification']}")
            print(f"mode: {result['mode']}")
            print(f"phase: {result['phase']}")
            print(f"mount_overlays: {result['mount_overlays']}")
            if result["vendor"]:
                print(f"vendor_profile: {result['vendor']['profile']}")
                print(f"vendor_supported: {result['vendor']['supported']}")
            elif result["vendor_error"]:
                print(f"vendor_error: {result['vendor_error']}")
            if result["stale_reasons"]:
                print(f"stale_reasons: {', '.join(result['stale_reasons'])}")
            if result["conflict_kind"]:
                print(f"conflict_kind: {result['conflict_kind']}")
            if result["unrelated_overlays"]:
                print(f"unrelated_overlays: {', '.join(result['unrelated_overlays'])}")
            for conflict in result["conflicts"]:
                print(f"conflict: {conflict}")
            for warning in result["warnings"]:
                print(f"warning: {warning}")
            for hint in result["recovery_hints"]:
                print(f"recovery_hint: {hint}")
            mounted = result["mounted"]
            if mounted["mounted"]:
                print(f"mounted_verified: {mounted['verified']}")
                for mismatch in mounted["mismatches"]:
                    print(f"mounted_mismatch: {mismatch}")
        else:
            print(json.dumps(result, indent=2, sort_keys=True))
    if args.command == "apply" and result.get("restart_error"):
        print(
            f"WARNING: audio mode {result['mode']!r} was durably committed, "
            f"but restarting waydroid-container failed: {result['restart_error']}",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
