#!/usr/bin/env python3
"""Build checksum-guarded 32-bit Waydroid audio overlays (pcm32-48 or fixed-192)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import struct
import subprocess
import xml.etree.ElementTree as ET


MODE_PCM32_48 = "pcm32-48"
MODE_FIXED_192 = "fixed-192"
SUPPORTED_MODES = (MODE_PCM32_48, MODE_FIXED_192)
DEFAULT_MODE = MODE_FIXED_192

LIB32_PATH = "lib/hw/audio.primary.waydroid.so"
LIB64_PATH = "lib64/hw/audio.primary.waydroid.so"
POLICY_PATH = "etc/audio_policy_configuration.xml"
OVERLAY_PATHS = (LIB32_PATH, LIB64_PATH, POLICY_PATH)

ELFCLASS32 = 1
ELFCLASS64 = 2
ELFDATA2LSB = 1
EM_386 = 3
EM_X86_64 = 62

POLICY_SOURCE_SHA256 = (
    "b649d92f3fd2d3a08630da296d5c9ddac39d6978780ff268446623f959585c7b"
)
POLICY_PATCHED_SHA256 = (
    "10c5585054a1dd3bc0aa622947f63639b9a3eff68b58a0934d58a5102fd3defa"
)
POLICY_PCM32_48_SHA256 = (
    "1603d91217bbdb7eb85e6e5090a35fd86117c52fc132a44a300b73edd46400d3"
)

POLICY_OLD = (
    b'format="AUDIO_FORMAT_PCM_16_BIT"\n'
    b'                             samplingRates="48000" '
    b'channelMasks="AUDIO_CHANNEL_OUT_STEREO"'
)
POLICY_NEW_48 = (
    b'format="AUDIO_FORMAT_PCM_32_BIT"\n'
    b'                             samplingRates="48000" '
    b'channelMasks="AUDIO_CHANNEL_OUT_STEREO"'
)
POLICY_NEW_192 = (
    b'format="AUDIO_FORMAT_PCM_32_BIT"\n'
    b'                             samplingRates="192000" '
    b'channelMasks="AUDIO_CHANNEL_OUT_STEREO"'
)
POLICY_NEW = POLICY_NEW_192


# Verified binary edits separated by concern for profile
# `waydroid-x86_64-lineage20-20261022`:
# - Format edits change ALSA PCM format S16_LE (2) -> S32_LE (10) and Android
#   AUDIO_FORMAT_PCM_16_BIT (1) -> AUDIO_FORMAT_PCM_32_BIT (3), plus the ALOGI
#   format argument in adev_open_output_stream.
# - Rate edits change 48000 Hz (0x0000bb80) -> 192000 Hz (0x0002ee00).
# - Legacy fixed-192 keeps upstream's 32-bit 0x1DD3 edit for exact SHA-256
#   compatibility with Ubuntu verify.sh/uninstall.sh; pcm32-48 uses the
#   verified cdecl format argument at 0x1DCC instead.
LIB32_FORMAT_EDITS = {
    0x1D4C: ("02000000", "0a000000"),
    0x1DB1: ("01000000", "03000000"),
    0x1DCC: ("02", "0a"),
}
LIB32_LEGACY_192_EDITS = {
    0x0894: ("80bb0000", "00ee0200"),
    0x1D4C: ("02000000", "0a000000"),
    0x1D59: ("80bb0000", "00ee0200"),
    0x1DAA: ("80bb0000", "00ee0200"),
    0x1DB1: ("01000000", "03000000"),
    0x1DCE: ("80bb0000", "00ee0200"),
    0x1DD3: ("02", "0a"),
}

LIB64_FORMAT_EDITS = {
    0x2185: ("02000000", "0a000000"),
    0x21FC: ("01000000", "03000000"),
    0x2220: ("02000000", "0a000000"),
}
LIB64_RATE_EDITS = {
    0x0D84: ("80bb0000", "00ee0200"),
    0x219A: ("80bb0000", "00ee0200"),
    0x21ED: ("80bb0000", "00ee0200"),
    0x221A: ("80bb0000", "00ee0200"),
}
LIB64_LEGACY_192_EDITS = LIB64_FORMAT_EDITS | LIB64_RATE_EDITS


PROFILES = {
    "waydroid-x86_64-lineage20-20261022": {
        "arch": "x86_64",
        "description": (
            "Waydroid Lineage 20 (Android 13 TQ3A.230901.001) x86_64 MAINLINE "
            "vendor HAL (fixed S16_LE/48 kHz stock)"
        ),
        "binaries": {
            LIB32_PATH: {
                "source_sha256": (
                    "cac012cfc7d8b1852635afdf34d160f7b9524e927fba3f17c9424b1b2b639cd2"
                ),
                "elf_class": ELFCLASS32,
                "elf_data": ELFDATA2LSB,
                "elf_machine": EM_386,
                "build_id": "0acb310341c76bd6056901678a3195a4",
                "modes": {
                    MODE_PCM32_48: {
                        "patched_sha256": (
                            "bb35a7de3a97943db14cdb5f7c6844b4e0dee3c0d66e256c6f13fa346007d661"
                        ),
                        "edits": LIB32_FORMAT_EDITS,
                    },
                    MODE_FIXED_192: {
                        "patched_sha256": (
                            "8dfce910cf5ab8d9c09d41931929f9c44d5d7dbfc39209bea43dc485c97aa181"
                        ),
                        "edits": LIB32_LEGACY_192_EDITS,
                    },
                },
            },
            LIB64_PATH: {
                "source_sha256": (
                    "f44860755c9674289322cf1394477a1c840be312dc795a85b932ae98d487072d"
                ),
                "elf_class": ELFCLASS64,
                "elf_data": ELFDATA2LSB,
                "elf_machine": EM_X86_64,
                "build_id": "48fefe8b34e83655d57d5250e5702692",
                "modes": {
                    MODE_PCM32_48: {
                        "patched_sha256": (
                            "ba81d860646fd4dcc924c856bb9c9c50cad4192cf3870dd7b8f90cb4ee94fa7b"
                        ),
                        "edits": LIB64_FORMAT_EDITS,
                    },
                    MODE_FIXED_192: {
                        "patched_sha256": (
                            "1359f72b9a54a364f334f12e1c1851c78743a0865ec506cf2bfa9a1e2ab3e740"
                        ),
                        "edits": LIB64_LEGACY_192_EDITS,
                    },
                },
            },
        },
        "policy": {
            "source_sha256": POLICY_SOURCE_SHA256,
            "old": POLICY_OLD,
            "modes": {
                MODE_PCM32_48: {
                    "patched_sha256": POLICY_PCM32_48_SHA256,
                    "new": POLICY_NEW_48,
                    "expected_format": "AUDIO_FORMAT_PCM_32_BIT",
                    "expected_rate": "48000",
                    "expected_channels": "AUDIO_CHANNEL_OUT_STEREO",
                },
                MODE_FIXED_192: {
                    "patched_sha256": POLICY_PATCHED_SHA256,
                    "new": POLICY_NEW_192,
                    "expected_format": "AUDIO_FORMAT_PCM_32_BIT",
                    "expected_rate": "192000",
                    "expected_channels": "AUDIO_CHANNEL_OUT_STEREO",
                },
            },
        },
    }
}

# Backwards-compatible mapping for fixed-192 callers and existing tests.
_DEFAULT_PROFILE = PROFILES["waydroid-x86_64-lineage20-20261022"]
FILES = {
    relative: {
        "source_sha256": spec["source_sha256"],
        "patched_sha256": spec["modes"][MODE_FIXED_192]["patched_sha256"],
        "edits": dict(spec["modes"][MODE_FIXED_192]["edits"]),
        "elf_class": spec["elf_class"],
        "elf_data": spec["elf_data"],
        "elf_machine": spec["elf_machine"],
        "build_id": spec["build_id"],
    }
    for relative, spec in _DEFAULT_PROFILE["binaries"].items()
}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parse_elf_identity(data: bytes) -> dict[str, int | str | None]:
    if len(data) < 64 or data[:4] != b"\x7fELF":
        raise ValueError("Not a valid ELF binary")
    ei_class = data[4]
    ei_data = data[5]
    if ei_data != ELFDATA2LSB:
        raise ValueError(f"Unsupported ELF endianness: {ei_data}")
    if ei_class == ELFCLASS32:
        e_machine = struct.unpack_from("<H", data, 18)[0]
        e_shoff = struct.unpack_from("<I", data, 32)[0]
        e_shentsize, e_shnum = struct.unpack_from("<HH", data, 46)
        sh_fmt = "<IIIIIIIIII"
    elif ei_class == ELFCLASS64:
        e_machine = struct.unpack_from("<H", data, 18)[0]
        e_shoff = struct.unpack_from("<Q", data, 40)[0]
        e_shentsize, e_shnum = struct.unpack_from("<HH", data, 58)
        sh_fmt = "<IIQQQQIIQQ"
    else:
        raise ValueError(f"Unsupported ELF class: {ei_class}")

    sh_size_struct = struct.calcsize(sh_fmt)
    if e_shentsize < sh_size_struct:
        raise ValueError("Malformed ELF section header size")

    build_id: str | None = None
    for index in range(e_shnum):
        offset = e_shoff + index * e_shentsize
        if offset + sh_size_struct > len(data):
            raise ValueError("ELF section header table extends past EOF")
        fields = struct.unpack_from(sh_fmt, data, offset)
        if fields[1] != 7:  # SHT_NOTE
            continue
        sh_offset, sh_size = fields[4], fields[5]
        if sh_offset + sh_size > len(data):
            raise ValueError("ELF note section extends past EOF")
        pos = sh_offset
        end = sh_offset + sh_size
        while pos + 12 <= end:
            namesz, descsz, ntype = struct.unpack_from("<III", data, pos)
            pos += 12
            name_end = pos + namesz
            desc_start = pos + ((namesz + 3) & ~3)
            desc_end = desc_start + descsz
            next_pos = desc_start + ((descsz + 3) & ~3)
            if name_end > end or desc_end > end or next_pos > end:
                raise ValueError("Malformed ELF note entry")
            name = data[pos:name_end].rstrip(b"\x00")
            if name == b"GNU" and ntype == 3:  # NT_GNU_BUILD_ID
                build_id = data[desc_start:desc_end].hex()
                break
            pos = next_pos
        if build_id is not None:
            break

    return {
        "elf_class": ei_class,
        "elf_data": ei_data,
        "elf_machine": e_machine,
        "build_id": build_id,
    }


def verify_elf_spec(relative: str, source: bytes, spec: dict) -> None:
    required_keys = ("elf_class", "elf_data", "elf_machine", "build_id")
    if not any(key in spec for key in required_keys):
        return
    identity = parse_elf_identity(source)
    for key in required_keys:
        if key in spec and identity[key] != spec[key]:
            raise ValueError(
                f"ELF mismatch for {relative} ({key}): "
                f"expected {spec[key]!r}, found {identity[key]!r}"
            )


def _validate_vendor_image(vendor_image: Path) -> None:
    try:
        info = os.lstat(vendor_image)
    except FileNotFoundError as error:
        raise FileNotFoundError(
            f"Waydroid vendor image not found: {vendor_image}"
        ) from error
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"Refusing symlink vendor image: {vendor_image}")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Vendor image is not a regular file: {vendor_image}")


def extract(vendor_image: Path, relative: str) -> bytes:
    _validate_vendor_image(vendor_image)
    result = subprocess.run(
        ["debugfs", "-R", f"cat /{relative}", str(vendor_image)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    stderr = result.stderr.decode("utf-8", "replace").strip()
    if result.returncode != 0:
        raise RuntimeError(f"Could not read /{relative}: {stderr}")
    if not result.stdout:
        detail = stderr or "empty extraction"
        raise RuntimeError(f"Missing or empty /{relative} in {vendor_image}: {detail}")
    return result.stdout


def apply_binary_spec(relative: str, source: bytes, spec: dict) -> bytes:
    if not source:
        raise ValueError(f"Empty source binary for {relative}")

    actual_hash = sha256(source)
    if actual_hash != spec["source_sha256"]:
        raise ValueError(
            f"Unsupported {relative}: expected {spec['source_sha256']}, "
            f"found {actual_hash}"
        )

    verify_elf_spec(relative, source, spec)

    edits: dict[int, tuple[str, str]] = spec["edits"]
    normalized: list[tuple[int, bytes, bytes]] = []
    for offset, (expected_hex, replacement_hex) in edits.items():
        if not isinstance(offset, int) or offset < 0:
            raise ValueError(f"Invalid patch offset {offset!r} in {relative}")
        expected = bytes.fromhex(expected_hex)
        replacement = bytes.fromhex(replacement_hex)
        if not expected or len(expected) != len(replacement):
            raise ValueError(f"Patch length mismatch at 0x{offset:x} in {relative}")
        if offset + len(expected) > len(source):
            raise ValueError(
                f"Patch range 0x{offset:x}..0x{offset + len(expected):x} "
                f"exceeds length {len(source)} of {relative}"
            )
        normalized.append((offset, expected, replacement))

    normalized.sort(key=lambda item: item[0])
    previous_end = -1
    for offset, expected, _ in normalized:
        if offset < previous_end:
            raise ValueError(f"Overlapping patch range at 0x{offset:x} in {relative}")
        previous_end = offset + len(expected)

    data = bytearray(source)
    for offset, expected, replacement in normalized:
        actual = bytes(data[offset : offset + len(expected)])
        if actual != expected:
            raise ValueError(
                f"Unexpected bytes at 0x{offset:x} in {relative}: "
                f"expected {expected.hex()}, found {actual.hex()}"
            )
        data[offset : offset + len(expected)] = replacement

    patched = bytes(data)
    actual_patched_hash = sha256(patched)
    if actual_patched_hash != spec["patched_sha256"]:
        raise ValueError(
            f"Patched checksum mismatch for {relative}: {actual_patched_hash}"
        )
    return patched


def patch_binary(relative: str, source: bytes, mode: str = DEFAULT_MODE) -> bytes:
    if mode not in SUPPORTED_MODES:
        raise ValueError(f"Unsupported mode: {mode}")
    if mode == MODE_FIXED_192 and relative in FILES:
        return apply_binary_spec(relative, source, FILES[relative])
    for profile in PROFILES.values():
        binary = profile["binaries"].get(relative)
        if binary and binary["source_sha256"] == sha256(source):
            mode_spec = binary["modes"][mode]
            merged = {
                "source_sha256": binary["source_sha256"],
                "elf_class": binary["elf_class"],
                "elf_data": binary["elf_data"],
                "elf_machine": binary["elf_machine"],
                "build_id": binary["build_id"],
                "patched_sha256": mode_spec["patched_sha256"],
                "edits": mode_spec["edits"],
            }
            return apply_binary_spec(relative, source, merged)
    raise ValueError(
        f"Unsupported {relative} for mode {mode}: found {sha256(source)}"
    )


def _extract_mix_port_profiles(xml_bytes: bytes) -> dict[str, list[tuple[str | None, str | None, str | None]]]:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as error:
        raise ValueError(f"Malformed audio policy XML: {error}") from error

    ports: dict[str, list[tuple[str | None, str | None, str | None]]] = {}
    for mix_port in root.findall(".//mixPort"):
        name = mix_port.attrib.get("name", "")
        profiles = [
            (
                profile.attrib.get("format"),
                profile.attrib.get("samplingRates"),
                profile.attrib.get("channelMasks"),
            )
            for profile in mix_port.findall("profile")
        ]
        ports[name] = profiles
    return ports


def apply_policy_spec(source: bytes, policy_spec: dict, mode: str) -> bytes:
    if not source:
        raise ValueError(f"Empty {POLICY_PATH}")
    actual_hash = sha256(source)
    if actual_hash != policy_spec["source_sha256"]:
        raise ValueError(
            f"Unsupported {POLICY_PATH}: expected {policy_spec['source_sha256']}, "
            f"found {actual_hash}"
        )

    before_ports = _extract_mix_port_profiles(source)
    old_snippet: bytes = policy_spec["old"]
    mode_spec = policy_spec["modes"][mode]
    new_snippet: bytes = mode_spec["new"]

    if source.count(old_snippet) != 1:
        raise ValueError("Could not find the expected primary output profile")

    patched = source.replace(old_snippet, new_snippet, 1)
    after_ports = _extract_mix_port_profiles(patched)

    expected_primary = [
        (
            mode_spec["expected_format"],
            mode_spec["expected_rate"],
            mode_spec["expected_channels"],
        )
    ]
    if after_ports.get("primary output") != expected_primary:
        raise ValueError(
            f"Patched primary output profile mismatch: {after_ports.get('primary output')}"
        )
    for port_name, before_profiles in before_ports.items():
        if port_name == "primary output":
            continue
        if after_ports.get(port_name) != before_profiles:
            raise ValueError(f"Unexpected modification to mixPort {port_name!r}")

    actual_patched_hash = sha256(patched)
    if actual_patched_hash != mode_spec["patched_sha256"]:
        raise ValueError(
            f"Patched checksum mismatch for {POLICY_PATH}: {actual_patched_hash}"
        )
    return patched


def patch_policy(source: bytes, mode: str = DEFAULT_MODE) -> bytes:
    if mode not in SUPPORTED_MODES:
        raise ValueError(f"Unsupported mode: {mode}")
    return apply_policy_spec(source, _DEFAULT_PROFILE["policy"], mode)


def match_profile(sources: dict[str, bytes]) -> tuple[str, dict]:
    if set(sources) != set(OVERLAY_PATHS):
        raise ValueError("Incomplete vendor audio file set")

    actual_hashes = {rel: sha256(data) for rel, data in sources.items()}
    for profile_id, profile in PROFILES.items():
        expected_hashes = {
            LIB32_PATH: profile["binaries"][LIB32_PATH]["source_sha256"],
            LIB64_PATH: profile["binaries"][LIB64_PATH]["source_sha256"],
            POLICY_PATH: profile["policy"]["source_sha256"],
        }
        if actual_hashes == expected_hashes:
            return profile_id, profile

    matches_by_file = {}
    for rel, actual in actual_hashes.items():
        matched_profiles = []
        for profile_id, profile in PROFILES.items():
            expected = (
                profile["policy"]["source_sha256"]
                if rel == POLICY_PATH
                else profile["binaries"][rel]["source_sha256"]
            )
            if actual == expected:
                matched_profiles.append(profile_id)
        matches_by_file[rel] = matched_profiles

    if any(matches_by_file.values()):
        raise ValueError(
            "Mixed or partially matching Waydroid vendor build detected: "
            f"{matches_by_file}"
        )
    raise ValueError(
        "Unsupported Waydroid vendor image: "
        + ", ".join(f"{rel}={actual_hashes[rel]}" for rel in OVERLAY_PATHS)
    )


def get_expected_outputs(profile_id: str, mode: str) -> dict[str, str]:
    if profile_id not in PROFILES:
        raise ValueError(f"Unknown profile: {profile_id}")
    if mode not in SUPPORTED_MODES:
        raise ValueError(f"Unsupported mode: {mode}")
    profile = PROFILES[profile_id]
    return {
        LIB32_PATH: profile["binaries"][LIB32_PATH]["modes"][mode]["patched_sha256"],
        LIB64_PATH: profile["binaries"][LIB64_PATH]["modes"][mode]["patched_sha256"],
        POLICY_PATH: profile["policy"]["modes"][mode]["patched_sha256"],
    }


def inspect_vendor_image(vendor_image: Path) -> dict[str, object]:
    _validate_vendor_image(vendor_image)

    sources = {rel: extract(vendor_image, rel) for rel in OVERLAY_PATHS}
    source_hashes = {rel: sha256(data) for rel, data in sources.items()}
    try:
        profile_id, _ = match_profile(sources)
        supported = True
        reason = None
    except ValueError as error:
        profile_id = None
        supported = False
        reason = str(error)

    return {
        "vendor_image": str(vendor_image),
        "supported": supported,
        "profile": profile_id,
        "source_sha256": source_hashes,
        "reason": reason,
    }


def build(
    vendor_image: Path,
    output: Path,
    mode: str = DEFAULT_MODE,
) -> dict[str, dict[str, str]]:
    if mode not in SUPPORTED_MODES:
        raise ValueError(
            f"Unsupported overlay build mode {mode!r}; expected one of {SUPPORTED_MODES}"
        )
    _validate_vendor_image(vendor_image)

    # Extract and validate the complete file trio in memory before writing anything.
    sources = {rel: extract(vendor_image, rel) for rel in OVERLAY_PATHS}
    profile_id, profile = match_profile(sources)

    patched_files: dict[str, bytes] = {}
    for relative in (LIB32_PATH, LIB64_PATH):
        binary_spec = profile["binaries"][relative]
        mode_spec = binary_spec["modes"][mode]
        merged_spec = {
            "source_sha256": binary_spec["source_sha256"],
            "elf_class": binary_spec["elf_class"],
            "elf_data": binary_spec["elf_data"],
            "elf_machine": binary_spec["elf_machine"],
            "build_id": binary_spec["build_id"],
            "patched_sha256": mode_spec["patched_sha256"],
            "edits": mode_spec["edits"],
        }
        patched_files[relative] = apply_binary_spec(
            relative, sources[relative], merged_spec
        )
    patched_files[POLICY_PATH] = apply_policy_spec(
        sources[POLICY_PATH], profile["policy"], mode
    )

    manifest: dict[str, dict[str, str]] = {}
    for relative in OVERLAY_PATHS:
        data = patched_files[relative]
        destination = output / "vendor" / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
        destination.chmod(0o644)
        manifest[relative] = {
            "mode": mode,
            "profile": profile_id,
            "source_sha256": sha256(sources[relative]),
            "sha256": sha256(data),
        }

    manifest_path = output / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return manifest


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--vendor-image",
        type=Path,
        default=Path("/var/lib/waydroid/images/vendor.img"),
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--mode",
        choices=SUPPORTED_MODES,
        default=DEFAULT_MODE,
        help="Target overlay audio mode (default: fixed-192 for legacy compatibility).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        manifest = build(args.vendor_image, args.output, mode=args.mode)
    except (FileNotFoundError, OSError, RuntimeError, ValueError) as error:
        print(f"Refusing to build the overlay: {error}")
        return 1
    for relative, details in manifest.items():
        print(f"{relative}: {details['sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
