#!/usr/bin/env python3
"""Apply or restore the Waydroid compatibility settings used by this project.

Supports:
  - Waydroid config file keys in /var/lib/waydroid/waydroid.cfg
    (`apply` / `restore` for --root-workaround and --hires)
  - Optional per-app Wi-Fi emulation via Waydroid's built-in
    `persist.waydroid.fake_wifi` property (`fake-wifi apply|restore|status`)
    scoped strictly to `com.apple.android.music`
"""

from __future__ import annotations

import argparse
import configparser
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
from typing import Callable, Iterable


ROOT_WORKAROUND = {
    ("properties", "ro.build.selinux"): "1",
    ("properties", "ro.build.tags"): "release-keys",
    ("properties", "ro.product.build.tags"): "release-keys",
    ("properties", "ro.vendor.build.tags"): "release-keys",
    ("properties", "ro.odm.build.tags"): "release-keys",
}
HIRES_OVERLAY = {("waydroid", "mount_overlays"): "True"}
ALLOWED_CHANGES = ROOT_WORKAROUND | HIRES_OVERLAY

FAKE_WIFI_STATE_VERSION = 1
FAKE_WIFI_PROPERTY = "persist.waydroid.fake_wifi"
APPLE_MUSIC_PACKAGE = "com.apple.android.music"
ANDROID_PROP_MAX_BYTES = 91
DEFAULT_FAKE_WIFI_STATE_REL = Path("waydroid-apple-music") / "waydroid-fake-wifi.json"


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


def default_fake_wifi_state_path() -> Path:
    state_home = os.environ.get("XDG_STATE_HOME")
    base = Path(state_home) if state_home else Path.home() / ".local" / "state"
    return base / DEFAULT_FAKE_WIFI_STATE_REL


def load_config(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    with path.open("r", encoding="utf-8") as config_file:
        parser.read_file(config_file)
    return parser


def write_config(parser: configparser.ConfigParser, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as config_file:
        parser.write(config_file, space_around_delimiters=True)


def state_key(section: str, key: str) -> str:
    return f"{section}.{key}"


def validate_state(state: dict) -> None:
    if state.get("version") != 1 or not isinstance(state.get("values"), dict):
        raise ValueError("Unsupported or damaged state file")
    for item in state["values"].values():
        section = item.get("section")
        key = item.get("key")
        applied = item.get("applied")
        expected = ALLOWED_CHANGES.get((section, key))
        if expected is None or applied != expected:
            raise ValueError(f"Unexpected state entry: {section}.{key}")


def apply_changes(args: argparse.Namespace) -> int:
    parser = load_config(args.config)
    if args.state.exists():
        state = json.loads(args.state.read_text(encoding="utf-8"))
    else:
        state = {"version": 1, "values": {}}
    validate_state(state)

    changes = {}
    if args.root_workaround:
        changes.update(ROOT_WORKAROUND)
    if args.hires:
        changes.update(HIRES_OVERLAY)
    if not changes:
        raise ValueError("No Waydroid config change was selected")

    values = state.setdefault("values", {})
    for (section, key), new_value in changes.items():
        identity = state_key(section, key)
        if identity not in values:
            present = parser.has_section(section) and parser.has_option(section, key)
            values[identity] = {
                "section": section,
                "key": key,
                "present": present,
                "value": parser.get(section, key) if present else None,
                "applied": new_value,
            }
        if not parser.has_section(section):
            parser.add_section(section)
        parser.set(section, key, new_value)

    write_config(parser, args.output)
    args.state.parent.mkdir(parents=True, exist_ok=True)
    args.state.write_text(
        json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return 0


def restore_changes(args: argparse.Namespace) -> int:
    if not args.state.is_file():
        raise FileNotFoundError(f"State file not found: {args.state}")
    state = json.loads(args.state.read_text(encoding="utf-8"))
    validate_state(state)
    parser = load_config(args.config)

    for item in state.get("values", {}).values():
        section = item["section"]
        key = item["key"]
        applied = item["applied"]
        current = (
            parser.get(section, key)
            if parser.has_section(section) and parser.has_option(section, key)
            else None
        )
        if current != applied:
            print(f"Leaving user-changed value alone: {section}.{key}")
            continue
        if item["present"]:
            if not parser.has_section(section):
                parser.add_section(section)
            parser.set(section, key, item["value"])
        else:
            parser.remove_option(section, key)

    write_config(parser, args.output)
    return 0


# --- Optional per-app Wi-Fi emulation (persist.waydroid.fake_wifi) ---


def parse_fake_wifi_packages(value: str) -> list[str]:
    """Parse Waydroid's comma-separated fake_wifi list, preserving order."""
    packages: list[str] = []
    seen: set[str] = set()
    for raw in value.split(","):
        item = raw.strip()
        if not item or item in seen:
            continue
        seen.add(item)
        packages.append(item)
    return packages


def format_fake_wifi_packages(packages: Iterable[str]) -> str:
    formatted = ",".join(packages)
    byte_len = len(formatted.encode("utf-8"))
    if byte_len > ANDROID_PROP_MAX_BYTES:
        raise ValueError(
            f"{FAKE_WIFI_PROPERTY} would exceed Android's {ANDROID_PROP_MAX_BYTES}-byte "
            f"property limit ({byte_len} bytes): {formatted}"
        )
    return formatted


def fake_wifi_matches_package(value: str, package: str = APPLE_MUSIC_PACKAGE) -> bool:
    """Mirror Waydroid FakeWifi.isHackEnabledForPackage() glob matching."""
    for entry in parse_fake_wifi_packages(value):
        pattern = "^" + re.escape(entry).replace(r"\*", ".*") + "$"
        if re.match(pattern, package):
            return True
    return False


def add_fake_wifi_package(
    current: str, package: str = APPLE_MUSIC_PACKAGE
) -> tuple[str, bool]:
    """Add `package` to a comma-separated fake_wifi list without overwriting others.

    Never introduces global wildcards. If `package` is already present (or if
    the user already configured a global `*` wildcard), returns `(current, False)`.
    """
    if not package or "," in package or "*" in package or package.strip() != package:
        raise ValueError(f"Invalid exact package name for fake_wifi: {package!r}")
    existing = parse_fake_wifi_packages(current)
    if package in existing or "*" in existing:
        return current, False
    updated = format_fake_wifi_packages([*existing, package])
    return updated, True


def remove_fake_wifi_package(
    current: str, package: str = APPLE_MUSIC_PACKAGE
) -> tuple[str, bool]:
    """Remove only `package` from a comma-separated fake_wifi list."""
    existing = parse_fake_wifi_packages(current)
    if package not in existing:
        return current, False
    remaining = [item for item in existing if item != package]
    return format_fake_wifi_packages(remaining), True


def validate_fake_wifi_state(state: dict) -> None:
    if (
        not isinstance(state, dict)
        or state.get("version") != FAKE_WIFI_STATE_VERSION
        or state.get("property") != FAKE_WIFI_PROPERTY
        or state.get("package") != APPLE_MUSIC_PACKAGE
        or not isinstance(state.get("original_value"), str)
        or not isinstance(state.get("applied_value"), str)
        or not isinstance(state.get("added_package"), bool)
    ):
        raise ValueError("Unsupported or damaged fake_wifi state file")


def _require_waydroid_session_running(
    waydroid_bin: str, runner: Runner
) -> None:
    res = runner([waydroid_bin, "status"], 10.0)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip() or f"exit {res.returncode}"
        raise RuntimeError(f"Could not query Waydroid status: {detail}")
    if not re.search(r"Session:\s*RUNNING\b", res.stdout):
        raise RuntimeError(
            "Waydroid session is not running; start Waydroid before changing "
            f"{FAKE_WIFI_PROPERTY}."
        )


def get_fake_wifi_prop(waydroid_bin: str = "waydroid", runner: Runner = default_runner) -> str:
    res = runner([waydroid_bin, "prop", "get", FAKE_WIFI_PROPERTY], 10.0)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip() or f"exit {res.returncode}"
        raise RuntimeError(f"Failed to read {FAKE_WIFI_PROPERTY}: {detail}")
    return res.stdout.strip()


def set_fake_wifi_prop(
    value: str, waydroid_bin: str = "waydroid", runner: Runner = default_runner
) -> None:
    if len(value.encode("utf-8")) > ANDROID_PROP_MAX_BYTES:
        raise ValueError(
            f"{FAKE_WIFI_PROPERTY} exceeds Android's {ANDROID_PROP_MAX_BYTES}-byte limit"
        )
    res = runner([waydroid_bin, "prop", "set", FAKE_WIFI_PROPERTY, value], 10.0)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip() or f"exit {res.returncode}"
        raise RuntimeError(f"Failed to set {FAKE_WIFI_PROPERTY}: {detail}")
    readback = get_fake_wifi_prop(waydroid_bin=waydroid_bin, runner=runner)
    if readback != value:
        raise RuntimeError(
            f"Verification failed for {FAKE_WIFI_PROPERTY}: expected {value!r}, got {readback!r}"
        )


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    for _ in range(16):
        tmp = path.parent / f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(8)}"
        try:
            fd = os.open(tmp, open_flags, 0o600)
        except FileExistsError:
            continue
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
                os.fchmod(handle.fileno(), 0o600)
            os.replace(tmp, path)
            return
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    raise RuntimeError(f"Could not allocate unique temp file for {path}")


def apply_fake_wifi(
    state_path: Path,
    *,
    package: str = APPLE_MUSIC_PACKAGE,
    waydroid_bin: str = "waydroid",
    runner: Runner = default_runner,
) -> int:
    _require_waydroid_session_running(waydroid_bin, runner)

    existing_state: dict | None = None
    if state_path.exists():
        existing_state = json.loads(state_path.read_text(encoding="utf-8"))
        validate_fake_wifi_state(existing_state)

    current = get_fake_wifi_prop(waydroid_bin=waydroid_bin, runner=runner)
    new_value, changed = add_fake_wifi_package(current, package)

    if existing_state is None:
        state = {
            "version": FAKE_WIFI_STATE_VERSION,
            "property": FAKE_WIFI_PROPERTY,
            "package": package,
            "original_value": current,
            "applied_value": new_value,
            "added_package": changed,
            "drifted": False,
        }
    else:
        prior_drifted = bool(existing_state.get("drifted", False))
        external_drift = prior_drifted or (
            current != existing_state["applied_value"]
            and current != existing_state["original_value"]
        )
        state = {
            "version": FAKE_WIFI_STATE_VERSION,
            "property": FAKE_WIFI_PROPERTY,
            "package": package,
            "original_value": existing_state["original_value"],
            # Retain the exact last list we actually wrote; never adopt a no-op
            # external edit as our applied snapshot.
            "applied_value": new_value if changed else existing_state["applied_value"],
            "added_package": existing_state["added_package"] or changed,
            "drifted": external_drift,
        }

    # Persist durable state BEFORE mutating Android so interrupted/readback failures
    # never strand an untracked property change.
    _write_json_atomic(state_path, state)

    if changed:
        set_fake_wifi_prop(new_value, waydroid_bin=waydroid_bin, runner=runner)
        print(f"Updated {FAKE_WIFI_PROPERTY} = {new_value!r}")
    else:
        if "*" in parse_fake_wifi_packages(current):
            print(
                f"{FAKE_WIFI_PROPERTY} already contains global wildcard '*'; "
                "leaving existing user value unchanged."
            )
        else:
            print(f"{package} is already present in {FAKE_WIFI_PROPERTY} = {current!r}")

    return 0


def restore_fake_wifi(
    state_path: Path,
    *,
    waydroid_bin: str = "waydroid",
    runner: Runner = default_runner,
) -> int:
    if not state_path.is_file():
        raise FileNotFoundError(f"State file not found: {state_path}")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    validate_fake_wifi_state(state)

    _require_waydroid_session_running(waydroid_bin, runner)
    current = get_fake_wifi_prop(waydroid_bin=waydroid_bin, runner=runner)
    package = state["package"]

    if not state["added_package"]:
        print(
            f"{package} was already covered in {FAKE_WIFI_PROPERTY} before install; "
            "leaving value unchanged."
        )
    elif not state.get("drifted", False) and current == state["applied_value"]:
        target = state["original_value"]
        if current != target:
            set_fake_wifi_prop(target, waydroid_bin=waydroid_bin, runner=runner)
        print(f"Restored {FAKE_WIFI_PROPERTY} = {target!r}")
    else:
        # External drift occurred (before or after reapply): remove only our owned token.
        updated, removed = remove_fake_wifi_package(current, package)
        if removed:
            set_fake_wifi_prop(updated, waydroid_bin=waydroid_bin, runner=runner)
            print(
                f"Removed {package} from modified {FAKE_WIFI_PROPERTY}; "
                f"kept other packages: {updated!r}"
            )
        else:
            print(
                f"Leaving user-changed {FAKE_WIFI_PROPERTY} alone "
                f"({package} already absent): {current!r}"
            )

    state_path.unlink()
    return 0


def status_fake_wifi(
    state_path: Path,
    *,
    check: bool = False,
    waydroid_bin: str = "waydroid",
    runner: Runner = default_runner,
) -> int:
    _require_waydroid_session_running(waydroid_bin, runner)
    current = get_fake_wifi_prop(waydroid_bin=waydroid_bin, runner=runner)
    packages = parse_fake_wifi_packages(current)
    exact = APPLE_MUSIC_PACKAGE in packages
    matched = fake_wifi_matches_package(current, APPLE_MUSIC_PACKAGE)

    print(f"{FAKE_WIFI_PROPERTY}: {current or '<unset>'}")
    print(f"apple_music_exact: {'yes' if exact else 'no'}")
    print(f"apple_music_effective: {'yes' if matched else 'no'}")
    if state_path.is_file():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        validate_fake_wifi_state(state)
        print(f"state_file: {state_path}")
        print(f"original_value: {state['original_value'] or '<unset>'}")
        print(f"added_package: {state['added_package']}")
    else:
        print("state_file: <none>")

    if check and not matched:
        return 1
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    apply_parser = subparsers.add_parser("apply")
    apply_parser.add_argument("--config", type=Path, required=True)
    apply_parser.add_argument("--output", type=Path, required=True)
    apply_parser.add_argument("--state", type=Path, required=True)
    apply_parser.add_argument("--root-workaround", action="store_true")
    apply_parser.add_argument("--hires", action="store_true")

    restore_parser = subparsers.add_parser("restore")
    restore_parser.add_argument("--config", type=Path, required=True)
    restore_parser.add_argument("--output", type=Path, required=True)
    restore_parser.add_argument("--state", type=Path, required=True)

    fw_parser = subparsers.add_parser(
        "fake-wifi",
        help="Manage optional per-app Wi-Fi emulation (persist.waydroid.fake_wifi) for Apple Music",
    )
    fw_sub = fw_parser.add_subparsers(dest="fake_wifi_command", required=True)

    for action in ("apply", "restore", "status"):
        sub = fw_sub.add_parser(action)
        sub.add_argument(
            "--state",
            type=Path,
            default=default_fake_wifi_state_path(),
            help="Path to rollback state JSON file",
        )
        sub.add_argument(
            "--waydroid",
            default="waydroid",
            help="Path to waydroid CLI binary",
        )
        if action == "status":
            sub.add_argument(
                "--check",
                action="store_true",
                help="Exit non-zero if Apple Music is not covered by persist.waydroid.fake_wifi",
            )

    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.command == "apply":
            return apply_changes(args)
        if args.command == "restore":
            return restore_changes(args)
        if args.command == "fake-wifi":
            if args.fake_wifi_command == "apply":
                return apply_fake_wifi(args.state, waydroid_bin=args.waydroid)
            if args.fake_wifi_command == "restore":
                return restore_fake_wifi(args.state, waydroid_bin=args.waydroid)
            return status_fake_wifi(
                args.state, check=args.check, waydroid_bin=args.waydroid
            )
        raise ValueError(f"Unsupported command: {args.command}")
    except (configparser.Error, FileNotFoundError, OSError, RuntimeError, ValueError) as error:
        print(f"Waydroid config was not changed: {error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
