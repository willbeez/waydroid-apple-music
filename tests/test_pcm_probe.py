from array import array
import importlib.util
from pathlib import Path
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "pcm_probe", ROOT / "tools" / "pcm_probe.py"
)
PROBE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PROBE)


def pad_capture(left: array, right: array, lead: int = 1234, trail: int = 567) -> tuple[array, array]:
    return (
        array("i", [0]) * lead + left + array("i", [0]) * trail,
        array("i", [0]) * lead + right + array("i", [0]) * trail,
    )


class PcmProbeTests(unittest.TestCase):
    def test_generated_signal_has_zero_bottom_8_bits_and_wav_roundtrip(self):
        left, right, layout = PROBE.generate_signal(seed=42)
        self.assertEqual(len(left), layout["total_frames"])
        self.assertEqual(len(right), layout["total_frames"])
        # Pure PCM24 in S32 container: low 8 bits are strictly zero
        self.assertTrue(all((x & 0xFF) == 0 for x in left))
        self.assertTrue(all((x & 0xFF) == 0 for x in right))

        with tempfile.TemporaryDirectory() as td:
            wav_path = Path(td) / "probe.wav"
            PROBE.write_s32_wav(wav_path, left, right)
            rl, rr = PROBE.read_s32_audio(wav_path)
            self.assertEqual(rl, left)
            self.assertEqual(rr, right)

    def test_ideal_s32_and_float32_roundtrip_preserve_low_bits(self):
        left, right, _ = PROBE.generate_signal(seed=42)

        # Ideal S32 with leading/trailing capture offset and 0.5x (-6 dB) gain
        gl = array("i", (int(round(x * 0.5)) for x in left))
        gr = array("i", (int(round(x * 0.5)) for x in right))
        cl, cr = pad_capture(gl, gr, lead=777, trail=333)
        rep = PROBE.analyze_capture(cl, cr, seed=42, tap_description="ideal-s32")
        self.assertEqual(rep["verdict"], "preserved")
        self.assertEqual(rep["alignment"]["offset_frames"], 777)
        self.assertEqual(rep["alignment"]["drift_frames_l"], 0)
        self.assertAlmostEqual(rep["integrity"]["gain_l"], 0.5, places=4)
        self.assertGreater(rep["low_bit_recovery"]["left"]["recovery_snr_db"], 40.0)

        # Float32 roundtrip (24-bit mantissa) must also preserve PCM24 low bits
        fl = PROBE.simulate_float32_roundtrip(left, gain=0.75)
        fr = PROBE.simulate_float32_roundtrip(right, gain=0.75)
        cfl, cfr = pad_capture(fl, fr, lead=500, trail=200)
        rep_f = PROBE.analyze_capture(cfl, cfr, seed=42, tap_description="float32")
        self.assertEqual(rep_f["verdict"], "preserved")

    def test_pcm16_truncated_rounded_and_dithered_report_not_preserved(self):
        left, right, _ = PROBE.generate_signal(seed=42)

        for label, fn in [
            ("trunc16", lambda s: PROBE.simulate_truncate_pcm16(s, 1.0)),
            ("round16", lambda s: PROBE.simulate_round_pcm16(s, 1.0)),
            ("dither16", lambda s: PROBE.simulate_tpdf_dither_pcm16(s, 1.0, seed=999)),
        ]:
            with self.subTest(control=label):
                cl, cr = pad_capture(fn(left), fn(right), lead=321, trail=111)
                rep = PROBE.analyze_capture(cl, cr, seed=42, tap_description=label)
                self.assertEqual(rep["verdict"], "not_preserved")

    def test_detects_channel_swap_and_clock_drift_as_inconclusive(self):
        left, right, _ = PROBE.generate_signal(seed=42)

        # Swapped channels
        cl, cr = pad_capture(right, left, lead=200, trail=200)
        rep_swap = PROBE.analyze_capture(cl, cr, seed=42)
        self.assertEqual(rep_swap["verdict"], "inconclusive")
        self.assertTrue(rep_swap["alignment"]["channel_swapped"])

        # Dropped 2 frames in the middle -> clock drift
        mid = len(left) // 2
        dl = left[:mid] + left[mid + 2 :]
        dr = right[:mid] + right[mid + 2 :]
        cdl, cdr = pad_capture(dl, dr, lead=200, trail=200)
        rep_drift = PROBE.analyze_capture(cdl, cdr, seed=42)
        self.assertEqual(rep_drift["verdict"], "inconclusive")
        self.assertEqual(rep_drift["alignment"]["drift_frames_l"], -2)


if __name__ == "__main__":
    unittest.main()
