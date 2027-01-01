import hashlib
import importlib.util
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "patch_waydroid_hires", ROOT / "scripts" / "patch_waydroid_hires.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

REAL_VENDOR_IMAGE = Path("/var/lib/waydroid/images/vendor.img")
HAS_REAL_VENDOR_IMAGE = REAL_VENDOR_IMAGE.is_file() and os.access(
    REAL_VENDOR_IMAGE, os.R_OK
)


def make_minimal_elf(
    elf_class: int,
    elf_machine: int,
    build_id_hex: str,
    elf_data: int = 1,
) -> bytes:
    """Build a minimal valid ELF32/ELF64 image with a GNU Build ID note section."""
    build_id = bytes.fromhex(build_id_hex)
    note_name = b"GNU\x00"
    note_payload = struct.pack("<III", len(note_name), len(build_id), 3) + note_name + build_id
    while len(note_payload) % 4:
        note_payload += b"\x00"

    if elf_class == MODULE.ELFCLASS32:
        ehdr_size = 52
        sh_offset = ehdr_size + len(note_payload)
        ehdr = bytearray(ehdr_size)
        ehdr[0:4] = b"\x7fELF"
        ehdr[4] = elf_class
        ehdr[5] = elf_data
        ehdr[6] = 1
        struct.pack_into("<H", ehdr, 18, elf_machine)
        struct.pack_into("<I", ehdr, 32, sh_offset)
        struct.pack_into("<HH", ehdr, 46, 40, 1)
        shdr = struct.pack("<IIIIIIIIII", 0, 7, 0, 0, ehdr_size, len(note_payload), 0, 0, 4, 0)
    else:
        ehdr_size = 64
        sh_offset = ehdr_size + len(note_payload)
        ehdr = bytearray(ehdr_size)
        ehdr[0:4] = b"\x7fELF"
        ehdr[4] = elf_class
        ehdr[5] = elf_data
        ehdr[6] = 1
        struct.pack_into("<H", ehdr, 18, elf_machine)
        struct.pack_into("<Q", ehdr, 40, sh_offset)
        struct.pack_into("<HH", ehdr, 58, 64, 1)
        shdr = struct.pack("<IIQQQQIIQQ", 0, 7, 0, 0, ehdr_size, len(note_payload), 0, 0, 4, 0)

    return bytes(ehdr) + note_payload + shdr


class PatcherSyntheticTests(unittest.TestCase):
    def test_binary_patch_checks_both_hashes(self):
        relative = "test.bin"
        source = b"0123456789"
        expected = b"0123AB6789"
        MODULE.FILES[relative] = {
            "source_sha256": hashlib.sha256(source).hexdigest(),
            "patched_sha256": hashlib.sha256(expected).hexdigest(),
            "edits": {4: ("3435", "4142")},
        }
        try:
            self.assertEqual(MODULE.patch_binary(relative, source), expected)
            with self.assertRaises(ValueError):
                MODULE.patch_binary(relative, b"wrong")
        finally:
            del MODULE.FILES[relative]

    def test_apply_binary_spec_rejects_range_overlap_length_and_bytes(self):
        source = b"0123456789"
        base_hash = hashlib.sha256(source).hexdigest()

        bad_specs = [
            # Out-of-range offset
            {
                "source_sha256": base_hash,
                "patched_sha256": base_hash,
                "edits": {9: ("3930", "4142")},
            },
            # Negative offset
            {
                "source_sha256": base_hash,
                "patched_sha256": base_hash,
                "edits": {-1: ("30", "41")},
            },
            # Overlapping ranges
            {
                "source_sha256": base_hash,
                "patched_sha256": base_hash,
                "edits": {2: ("3233", "4142"), 3: ("3334", "4344")},
            },
            # Length mismatch
            {
                "source_sha256": base_hash,
                "patched_sha256": base_hash,
                "edits": {2: ("3233", "41")},
            },
            # Unexpected source bytes
            {
                "source_sha256": base_hash,
                "patched_sha256": base_hash,
                "edits": {2: ("ffff", "4142")},
            },
            # Wrong patched output hash
            {
                "source_sha256": base_hash,
                "patched_sha256": "0" * 64,
                "edits": {2: ("32", "41")},
            },
        ]
        for spec in bad_specs:
            with self.assertRaises(ValueError):
                MODULE.apply_binary_spec("synthetic.so", source, spec)

    def test_elf_identity_validation(self):
        elf32 = make_minimal_elf(MODULE.ELFCLASS32, MODULE.EM_386, "0011223344556677")
        elf64 = make_minimal_elf(MODULE.ELFCLASS64, MODULE.EM_X86_64, "8899aabbccddeeff")
        self.assertEqual(
            MODULE.parse_elf_identity(elf32),
            {
                "elf_class": MODULE.ELFCLASS32,
                "elf_data": MODULE.ELFDATA2LSB,
                "elf_machine": MODULE.EM_386,
                "build_id": "0011223344556677",
            },
        )
        self.assertEqual(
            MODULE.parse_elf_identity(elf64),
            {
                "elf_class": MODULE.ELFCLASS64,
                "elf_data": MODULE.ELFDATA2LSB,
                "elf_machine": MODULE.EM_X86_64,
                "build_id": "8899aabbccddeeff",
            },
        )

        # Reject wrong machine or wrong build ID
        spec = {
            "source_sha256": hashlib.sha256(elf64).hexdigest(),
            "patched_sha256": hashlib.sha256(elf64).hexdigest(),
            "elf_class": MODULE.ELFCLASS64,
            "elf_data": MODULE.ELFDATA2LSB,
            "elf_machine": MODULE.EM_386,
            "build_id": "8899aabbccddeeff",
            "edits": {},
        }
        with self.assertRaises(ValueError):
            MODULE.apply_binary_spec("lib64/test.so", elf64, spec)

        spec["elf_machine"] = MODULE.EM_X86_64
        spec["build_id"] = "deadbeef"
        with self.assertRaises(ValueError):
            MODULE.apply_binary_spec("lib64/test.so", elf64, spec)

    def test_extract_rejects_empty_stdout_even_on_zero_exit(self):
        fake = subprocess.CompletedProcess(
            args=["debugfs"],
            returncode=0,
            stdout=b"",
            stderr=b"/missing: File not found by ext2_lookup\n",
        )
        with tempfile.TemporaryDirectory() as td:
            fake_img = Path(td) / "fake.img"
            fake_img.write_bytes(b"img")
            with mock.patch.object(MODULE.subprocess, "run", return_value=fake):
                with self.assertRaises(RuntimeError):
                    MODULE.extract(fake_img, "missing")

    def test_extract_and_inspect_reject_symlink_and_non_regular_vendor_image(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            target = td_path / "real.img"
            target.write_bytes(b"img")
            link = td_path / "vendor.img"
            link.symlink_to(target)
            with self.assertRaises(ValueError):
                MODULE.extract(link, MODULE.LIB64_PATH)
            with self.assertRaises(ValueError):
                MODULE.inspect_vendor_image(link)
            with self.assertRaises(ValueError):
                MODULE.build(link, td_path / "out", mode=MODULE.MODE_PCM32_48)
            # Directory instead of regular file
            dir_img = td_path / "dir.img"
            dir_img.mkdir()
            with self.assertRaises(ValueError):
                MODULE.extract(dir_img, MODULE.LIB64_PATH)

    def test_policy_rejects_unknown_input_and_bad_mode(self):
        with self.assertRaises(ValueError):
            MODULE.patch_policy(b"not a supported policy")
        with self.assertRaises(ValueError):
            MODULE.patch_policy(b"anything", mode="stock")

    def test_apply_policy_spec_synthetic_xml_modes(self):
        xml_source = (
            b'<?xml version="1.0" encoding="UTF-8"?>\n'
            b"<audioPolicyConfiguration>\n"
            b"  <modules><module name=\"primary\">\n"
            b"    <mixPorts>\n"
            b'      <mixPort name="primary output" role="source">\n'
            b'        <profile name="" format="AUDIO_FORMAT_PCM_16_BIT"\n'
            b'                             samplingRates="48000" '
            b'channelMasks="AUDIO_CHANNEL_OUT_STEREO"/>\n'
            b"      </mixPort>\n"
            b'      <mixPort name="primary input" role="sink">\n'
            b'        <profile name="" format="AUDIO_FORMAT_PCM_16_BIT"\n'
            b'                             samplingRates="48000" '
            b'channelMasks="AUDIO_CHANNEL_IN_MONO"/>\n'
            b"      </mixPort>\n"
            b"    </mixPorts>\n"
            b"  </module></modules>\n"
            b"</audioPolicyConfiguration>\n"
        )
        xml_48 = xml_source.replace(MODULE.POLICY_OLD, MODULE.POLICY_NEW_48, 1)
        xml_192 = xml_source.replace(MODULE.POLICY_OLD, MODULE.POLICY_NEW_192, 1)
        spec = {
            "source_sha256": hashlib.sha256(xml_source).hexdigest(),
            "old": MODULE.POLICY_OLD,
            "modes": {
                MODULE.MODE_PCM32_48: {
                    "patched_sha256": hashlib.sha256(xml_48).hexdigest(),
                    "new": MODULE.POLICY_NEW_48,
                    "expected_format": "AUDIO_FORMAT_PCM_32_BIT",
                    "expected_rate": "48000",
                    "expected_channels": "AUDIO_CHANNEL_OUT_STEREO",
                },
                MODULE.MODE_FIXED_192: {
                    "patched_sha256": hashlib.sha256(xml_192).hexdigest(),
                    "new": MODULE.POLICY_NEW_192,
                    "expected_format": "AUDIO_FORMAT_PCM_32_BIT",
                    "expected_rate": "192000",
                    "expected_channels": "AUDIO_CHANNEL_OUT_STEREO",
                },
            },
        }
        out48 = MODULE.apply_policy_spec(xml_source, spec, MODULE.MODE_PCM32_48)
        self.assertEqual(out48, xml_48)
        out192 = MODULE.apply_policy_spec(xml_source, spec, MODULE.MODE_FIXED_192)
        self.assertEqual(out192, xml_192)

    def test_build_rejects_mixed_build_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_img = td_path / "vendor.img"
            fake_img.write_bytes(b"img")
            out_dir = td_path / "out"

            def fake_extract(_img, rel):
                if rel == MODULE.LIB32_PATH:
                    return b"unknown-32"
                if rel == MODULE.LIB64_PATH:
                    return b"unknown-64"
                return b"<audioPolicyConfiguration/>"

            with mock.patch.object(MODULE, "extract", side_effect=fake_extract):
                with self.assertRaises(ValueError):
                    MODULE.build(fake_img, out_dir, mode=MODULE.MODE_PCM32_48)
            self.assertFalse(out_dir.exists())

    def test_build_rejects_stock_mode(self):
        with tempfile.TemporaryDirectory() as td:
            fake_img = Path(td) / "vendor.img"
            fake_img.write_bytes(b"img")
            with self.assertRaises(ValueError):
                MODULE.build(fake_img, Path(td) / "out", mode="stock")

    def test_cli_default_mode_is_fixed_192(self):
        args = MODULE.parse_args(["--output", "/tmp/out"])
        self.assertEqual(args.mode, MODULE.MODE_FIXED_192)
        args48 = MODULE.parse_args(["--output", "/tmp/out", "--mode", "pcm32-48"])
        self.assertEqual(args48.mode, MODULE.MODE_PCM32_48)


@unittest.skipUnless(
    HAS_REAL_VENDOR_IMAGE,
    "Local /var/lib/waydroid/images/vendor.img not present",
)
class PatcherRealVendorImageTests(unittest.TestCase):
    def test_inspect_vendor_image_matches_profile(self):
        info = MODULE.inspect_vendor_image(REAL_VENDOR_IMAGE)
        self.assertTrue(info["supported"])
        self.assertEqual(info["profile"], "waydroid-x86_64-lineage20-20261022")

    def test_pcm32_48_real_file_diffs_and_untouched_rates(self):
        src32 = MODULE.extract(REAL_VENDOR_IMAGE, MODULE.LIB32_PATH)
        src64 = MODULE.extract(REAL_VENDOR_IMAGE, MODULE.LIB64_PATH)

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            manifest = MODULE.build(
                REAL_VENDOR_IMAGE, out_dir, mode=MODULE.MODE_PCM32_48
            )
            self.assertEqual(
                manifest[MODULE.LIB32_PATH]["sha256"],
                "bb35a7de3a97943db14cdb5f7c6844b4e0dee3c0d66e256c6f13fa346007d661",
            )
            self.assertEqual(
                manifest[MODULE.LIB64_PATH]["sha256"],
                "ba81d860646fd4dcc924c856bb9c9c50cad4192cf3870dd7b8f90cb4ee94fa7b",
            )
            self.assertEqual(
                manifest[MODULE.POLICY_PATH]["sha256"],
                "1603d91217bbdb7eb85e6e5090a35fd86117c52fc132a44a300b73edd46400d3",
            )

            patched32 = (out_dir / "vendor" / MODULE.LIB32_PATH).read_bytes()
            patched64 = (out_dir / "vendor" / MODULE.LIB64_PATH).read_bytes()
            patched_xml = (out_dir / "vendor" / MODULE.POLICY_PATH).read_bytes()

            # Exact byte diffs: 3 bytes per ABI, no rate or channel changes.
            diff32 = [i for i, (a, b) in enumerate(zip(src32, patched32)) if a != b]
            diff64 = [i for i, (a, b) in enumerate(zip(src64, patched64)) if a != b]
            self.assertEqual(diff32, [0x1D4C, 0x1DB1, 0x1DCC])
            self.assertEqual(diff64, [0x2185, 0x21FC, 0x2220])

            # All 4 rate offsets per ABI stay at 48000 Hz (0x80bb0000).
            for off in (0x0894, 0x1D59, 0x1DAA, 0x1DCE):
                self.assertEqual(patched32[off : off + 4], bytes.fromhex("80bb0000"))
            self.assertEqual(patched32[0x1DD3], 0x02)  # channels=2 untouched
            for off in (0x0D84, 0x219A, 0x21ED, 0x221A):
                self.assertEqual(patched64[off : off + 4], bytes.fromhex("80bb0000"))

            # Parsed XML verification.
            root = ET.fromstring(patched_xml)
            ports = {
                mp.attrib["name"]: [
                    (
                        p.attrib.get("format"),
                        p.attrib.get("samplingRates"),
                        p.attrib.get("channelMasks"),
                    )
                    for p in mp.findall("profile")
                ]
                for mp in root.findall(".//mixPort")
            }
            self.assertEqual(
                ports["primary output"],
                [("AUDIO_FORMAT_PCM_32_BIT", "48000", "AUDIO_CHANNEL_OUT_STEREO")],
            )
            self.assertEqual(
                ports["primary input"],
                [
                    (
                        "AUDIO_FORMAT_PCM_16_BIT",
                        "8000,11025,12000,16000,22050,24000,32000,44100,48000",
                        "AUDIO_CHANNEL_IN_MONO",
                    )
                ],
            )

            # Manifest records mode, profile, source_sha256, and sha256.
            loaded = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(loaded[MODULE.LIB64_PATH]["mode"], MODULE.MODE_PCM32_48)
            self.assertEqual(
                loaded[MODULE.LIB64_PATH]["profile"],
                "waydroid-x86_64-lineage20-20261022",
            )

    def test_legacy_fixed_192_hashes_preserved_by_default(self):
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out192"
            rc = MODULE.main(
                ["--vendor-image", str(REAL_VENDOR_IMAGE), "--output", str(out_dir)]
            )
            self.assertEqual(rc, 0)
            manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(
                manifest[MODULE.LIB32_PATH]["sha256"],
                "8dfce910cf5ab8d9c09d41931929f9c44d5d7dbfc39209bea43dc485c97aa181",
            )
            self.assertEqual(
                manifest[MODULE.LIB64_PATH]["sha256"],
                "1359f72b9a54a364f334f12e1c1851c78743a0865ec506cf2bfa9a1e2ab3e740",
            )
            self.assertEqual(
                manifest[MODULE.POLICY_PATH]["sha256"],
                "10c5585054a1dd3bc0aa622947f63639b9a3eff68b58a0934d58a5102fd3defa",
            )


if __name__ == "__main__":
    unittest.main()
