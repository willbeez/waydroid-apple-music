#!/usr/bin/env python3
"""Synthetic PCM24-in-S32 precision probe and analyzer for Waydroid audio."""

from __future__ import annotations

import argparse
from array import array
import json
import math
from pathlib import Path
import random
import struct
from typing import Any


SAMPLE_RATE = 48000
CHANNELS = 2
SAMPLE_BITS = 32
CONTAINER_SCALE = float(1 << 31)
PCM16_STEP = 1 << 16  # 65536 in S32
PCM24_STEP = 1 << 8   # 256 in S32 (bottom 8 bits of S32 are zero)

# Fixed signal layout (all lengths in stereo frames at 48 kHz)
LEAD_SILENCE_FRAMES = 24000       # 0.50 s
SYNC_FRAMES = 4096                # ~0.085 s
GAP_SILENCE_FRAMES = 4800         # 0.10 s
NUM_TEST_PAIRS = 16
NUM_CONTROL_PAIRS = 8
BLOCK_FRAMES = 2048               # ~0.043 s per half-block
TRAIL_SILENCE_FRAMES = 24000      # 0.50 s

DEFAULT_SEED = 20261231


def _clamp_s32(value: int) -> int:
    if value > 0x7FFFFFFF:
        return 0x7FFFFFFF
    if value < -0x80000000:
        return -0x80000000
    return value


def _make_sync_sequence(frames: int, seed: int) -> tuple[list[int], list[int]]:
    """Generate distinct L/R sync markers with coarse (16-sample chip) + fine (1-sample) halves.

    The first half uses 16-sample-wide PRBS chips so a coarse stride-8 search is
    guaranteed to lock onto the broad triangle peak regardless of sample phase.
    The second half uses 1-sample-wide PRBS chips for exact single-sample alignment.
    """
    rng = random.Random(seed)
    amp = 6000 * PCM16_STEP  # ~-14.7 dBFS, exact PCM16 multiples
    half = frames // 2
    chip = 16
    left: list[int] = []
    right: list[int] = []
    for _ in range(half // chip):
        vl = amp if rng.random() >= 0.5 else -amp
        vr = amp if rng.random() >= 0.5 else -amp
        left.extend([vl] * chip)
        right.extend([vr] * chip)
    while len(left) < frames:
        left.append(amp if rng.random() >= 0.5 else -amp)
        right.append(amp if rng.random() >= 0.5 else -amp)
    return left, right


def _make_high16_block(frames: int, pair_index: int) -> tuple[list[int], list[int]]:
    """Generate smooth, distinct L/R high-16-bit carriers (exact multiples of 2^16)."""
    # Keep frequencies well within audio band (300 Hz .. 3500 Hz) and safe level (~-18 dBFS).
    f_l1 = 375.0 + pair_index * 70.3125
    f_l2 = 1125.0 + pair_index * 46.875
    f_r1 = 515.625 + pair_index * 62.5
    f_r2 = 1546.875 + pair_index * 54.6875
    amp = 3200.0  # ~-20 dBFS in 16-bit units

    left: list[int] = []
    right: list[int] = []
    two_pi_sr = 2.0 * math.pi / SAMPLE_RATE
    for n in range(frames):
        # Smooth Hann fade on first/last 64 frames to prevent clicks/discontinuities
        env = 1.0
        if n < 64:
            env = 0.5 * (1.0 - math.cos(math.pi * n / 64.0))
        elif n >= frames - 64:
            env = 0.5 * (1.0 - math.cos(math.pi * (frames - 1 - n) / 64.0))
        s_l = int(round(env * amp * (0.65 * math.sin(two_pi_sr * f_l1 * n) + 0.35 * math.sin(two_pi_sr * f_l2 * n))))
        s_r = int(round(env * amp * (0.65 * math.sin(two_pi_sr * f_r1 * n) + 0.35 * math.sin(two_pi_sr * f_r2 * n))))
        left.append(s_l * PCM16_STEP)
        right.append(s_r * PCM16_STEP)
    return left, right


def _make_low8_delta(frames: int, seed: int) -> tuple[list[int], list[int]]:
    """Generate distinct L/R low-8-bit (PCM24) perturbations in [-48, +48] * 256.

    When added around a +64 * 256 pedestal inside one 16-bit bin, both A (+delta)
    and B (-delta) stay strictly within [+16/256, +112/256] of a single 16-bit step,
    so BOTH truncation and round-to-nearest to PCM16 map A and B to the exact same
    16-bit integer while PCM24/S32 retains the full +/-48 LSB (24-bit) difference.
    """
    # Use bandlimited multi-sine (500..4500 Hz) with seeded phases so it survives
    # any anti-aliasing filter cleanly while remaining uncorrelated with DC or mains hum.
    rng = random.Random(seed)
    freqs_l = [562.5, 1312.5, 2437.5, 3656.25]
    freqs_r = [703.125, 1640.625, 2812.5, 4125.0]
    phases_l = [rng.uniform(0.0, 2.0 * math.pi) for _ in freqs_l]
    phases_r = [rng.uniform(0.0, 2.0 * math.pi) for _ in freqs_r]
    two_pi_sr = 2.0 * math.pi / SAMPLE_RATE

    left: list[int] = []
    right: list[int] = []
    for n in range(frames):
        env = 1.0
        if n < 64:
            env = 0.5 * (1.0 - math.cos(math.pi * n / 64.0))
        elif n >= frames - 64:
            env = 0.5 * (1.0 - math.cos(math.pi * (frames - 1 - n) / 64.0))
        vl = sum(math.sin(two_pi_sr * f * n + ph) for f, ph in zip(freqs_l, phases_l)) / len(freqs_l)
        vr = sum(math.sin(two_pi_sr * f * n + ph) for f, ph in zip(freqs_r, phases_r)) / len(freqs_r)
        dl = max(-48, min(48, int(round(env * 48.0 * vl))))
        dr = max(-48, min(48, int(round(env * 48.0 * vr))))
        left.append(dl * PCM24_STEP)
        right.append(dr * PCM24_STEP)
    return left, right


def build_layout() -> dict[str, Any]:
    cursor = 0
    layout: dict[str, Any] = {
        "sample_rate": SAMPLE_RATE,
        "channels": CHANNELS,
        "sample_format": "S32_LE",
        "effective_precision_bits": 24,
        "low_8_bits_zero": True,
    }
    layout["lead_silence"] = (cursor, LEAD_SILENCE_FRAMES)
    cursor += LEAD_SILENCE_FRAMES
    layout["preamble"] = (cursor, SYNC_FRAMES)
    cursor += SYNC_FRAMES
    layout["silence_block"] = (cursor, GAP_SILENCE_FRAMES)
    cursor += GAP_SILENCE_FRAMES

    test_pairs = []
    for _ in range(NUM_TEST_PAIRS):
        a_start = cursor
        cursor += BLOCK_FRAMES
        b_start = cursor
        cursor += BLOCK_FRAMES
        test_pairs.append((a_start, b_start, BLOCK_FRAMES))
    layout["test_pairs"] = test_pairs

    control_pairs = []
    for _ in range(NUM_CONTROL_PAIRS):
        c_start = cursor
        cursor += BLOCK_FRAMES
        d_start = cursor
        cursor += BLOCK_FRAMES
        control_pairs.append((c_start, d_start, BLOCK_FRAMES))
    layout["control_pairs"] = control_pairs

    layout["postamble"] = (cursor, SYNC_FRAMES)
    cursor += SYNC_FRAMES
    layout["trail_silence"] = (cursor, TRAIL_SILENCE_FRAMES)
    cursor += TRAIL_SILENCE_FRAMES
    layout["total_frames"] = cursor
    return layout


def generate_signal(seed: int = DEFAULT_SEED) -> tuple[array, array, dict[str, Any]]:
    """Return (left_s32, right_s32, layout) for the seeded PCM24-in-S32 probe."""
    layout = build_layout()
    total = layout["total_frames"]
    left = array("i", [0]) * total
    right = array("i", [0]) * total

    pre_start, pre_len = layout["preamble"]
    pre_l, pre_r = _make_sync_sequence(pre_len, seed ^ 0xA5A50001)
    left[pre_start : pre_start + pre_len] = array("i", pre_l)
    right[pre_start : pre_start + pre_len] = array("i", pre_r)

    pedestal = 64 * PCM24_STEP  # +0.25 of one 16-bit LSB

    for idx, (a_start, b_start, length) in enumerate(layout["test_pairs"]):
        hl, hr = _make_high16_block(length, idx)
        dl, dr = _make_low8_delta(length, seed + 1000 + idx)
        for n in range(length):
            left[a_start + n] = _clamp_s32(hl[n] + pedestal + dl[n])
            right[a_start + n] = _clamp_s32(hr[n] + pedestal + dr[n])
            left[b_start + n] = _clamp_s32(hl[n] + pedestal - dl[n])
            right[b_start + n] = _clamp_s32(hr[n] + pedestal - dr[n])

    for idx, (c_start, d_start, length) in enumerate(layout["control_pairs"]):
        hl, hr = _make_high16_block(length, NUM_TEST_PAIRS + idx)
        for n in range(length):
            left[c_start + n] = hl[n]
            right[c_start + n] = hr[n]
            left[d_start + n] = hl[n]
            right[d_start + n] = hr[n]

    post_start, post_len = layout["postamble"]
    post_l, post_r = _make_sync_sequence(post_len, seed ^ 0x5A5A0002)
    left[post_start : post_start + post_len] = array("i", post_l)
    right[post_start : post_start + post_len] = array("i", post_r)

    return left, right, layout


def interleave_s32le(left: array, right: array) -> bytes:
    if len(left) != len(right):
        raise ValueError("Channel length mismatch")
    interleaved = array("i", [0]) * (len(left) * 2)
    interleaved[0::2] = left
    interleaved[1::2] = right
    if struct.pack("<i", 1) != struct.pack("=i", 1):
        interleaved.byteswap()
    return interleaved.tobytes()


def deinterleave_s32le(raw: bytes) -> tuple[array, array]:
    if len(raw) % 8 != 0:
        raw = raw[: len(raw) - (len(raw) % 8)]
    interleaved = array("i")
    interleaved.frombytes(raw)
    if struct.pack("<i", 1) != struct.pack("=i", 1):
        interleaved.byteswap()
    return interleaved[0::2], interleaved[1::2]


def write_s32_wav(path: Path, left: array, right: array) -> None:
    """Write a standard 48 kHz stereo 32-bit PCM (WAVE_FORMAT_PCM) WAV file."""
    pcm = interleave_s32le(left, right)
    byte_rate = SAMPLE_RATE * CHANNELS * (SAMPLE_BITS // 8)
    block_align = CHANNELS * (SAMPLE_BITS // 8)
    fmt_chunk = struct.pack(
        "<4sIHHIIHH",
        b"fmt ",
        16,
        1,  # WAVE_FORMAT_PCM
        CHANNELS,
        SAMPLE_RATE,
        byte_rate,
        block_align,
        SAMPLE_BITS,
    )
    data_chunk = struct.pack("<4sI", b"data", len(pcm)) + pcm
    riff_size = 4 + len(fmt_chunk) + len(data_chunk)
    header = struct.pack("<4sI4s", b"RIFF", riff_size, b"WAVE")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + fmt_chunk + data_chunk)


def read_s32_audio(path: Path) -> tuple[array, array]:
    """Read either a 32-bit S32_LE WAV file or raw interleaved S32_LE PCM."""
    data = path.read_bytes()
    if len(data) >= 44 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        pos = 12
        bits = 32
        channels = 2
        rate = SAMPLE_RATE
        pcm_data: bytes | None = None
        while pos + 8 <= len(data):
            chunk_id = data[pos : pos + 4]
            chunk_size = struct.unpack_from("<I", data, pos + 4)[0]
            pos += 8
            body = data[pos : pos + chunk_size]
            if chunk_id == b"fmt " and len(body) >= 16:
                fmt_tag, channels, rate, _br, _ba, bits = struct.unpack_from("<HHIIHH", body, 0)
                if fmt_tag not in (1, 0xFFFE):
                    raise ValueError(f"Unsupported WAV format tag: {fmt_tag}")
            elif chunk_id == b"data":
                pcm_data = body
                break
            pos += chunk_size + (chunk_size & 1)
        if pcm_data is None:
            raise ValueError("WAV file missing data chunk")
        if channels != 2 or rate != SAMPLE_RATE:
            raise ValueError(f"Unexpected WAV geometry: {channels} ch @ {rate} Hz")
        if bits == 32:
            return deinterleave_s32le(pcm_data)
        if bits == 16:
            s16 = array("h")
            s16.frombytes(pcm_data[: len(pcm_data) - (len(pcm_data) % 4)])
            if struct.pack("<h", 1) != struct.pack("=h", 1):
                s16.byteswap()
            left = array("i", (v << 16 for v in s16[0::2]))
            right = array("i", (v << 16 for v in s16[1::2]))
            return left, right
        raise ValueError(f"Unsupported WAV bit depth: {bits}")
    return deinterleave_s32le(data)


# --- Mathematical reference controls ---

def simulate_truncate_pcm16(samples: array, gain: float = 1.0) -> array:
    out = array("i", [0]) * len(samples)
    for i, x in enumerate(samples):
        scaled = int(round(x * gain))
        out[i] = (scaled >> 16) << 16
    return out


def simulate_round_pcm16(samples: array, gain: float = 1.0) -> array:
    out = array("i", [0]) * len(samples)
    for i, x in enumerate(samples):
        scaled = (x * gain) / PCM16_STEP
        q = int(round(scaled))
        out[i] = _clamp_s32(q * PCM16_STEP)
    return out


def simulate_tpdf_dither_pcm16(samples: array, gain: float = 1.0, seed: int = 12345) -> array:
    rng = random.Random(seed)
    out = array("i", [0]) * len(samples)
    for i, x in enumerate(samples):
        # Triangular PDF dither spanning [-1, +1] of a 16-bit LSB
        dither = (rng.random() - rng.random()) * PCM16_STEP
        scaled = (x * gain + dither) / PCM16_STEP
        q = int(math.floor(scaled + 0.5))
        out[i] = _clamp_s32(q * PCM16_STEP)
    return out


def simulate_float32_roundtrip(samples: array, gain: float = 1.0) -> array:
    out = array("i", [0]) * len(samples)
    inv_scale = 1.0 / CONTAINER_SCALE
    for i, x in enumerate(samples):
        f = struct.unpack("<f", struct.pack("<f", (x * inv_scale) * gain))[0]
        out[i] = _clamp_s32(int(round(f * CONTAINER_SCALE)))
    return out


# --- Correlation & analysis ---

def _locate_marker(signal: array, marker: array, search_start: int = 0, search_end: int | None = None) -> tuple[int, float]:
    """Coarse-to-fine normalized cross-correlation to locate marker in signal."""
    n_sig = len(signal)
    n_m = len(marker)
    if search_end is None or search_end > n_sig - n_m:
        search_end = n_sig - n_m
    if search_start < 0:
        search_start = 0
    if search_end < search_start:
        return -1, 0.0

    # Coarse pass on the 16-sample-chip first half using stride 8 and 64 taps.
    half = n_m // 2
    coarse_stride = 8
    sample_stride = 32
    m_coarse = [float(marker[i]) for i in range(4, half, sample_stride)]
    m_coarse_norm = math.sqrt(sum(v * v for v in m_coarse)) or 1.0

    best_pos = search_start
    best_score = -2.0
    for pos in range(search_start, search_end + 1, coarse_stride):
        dot = 0.0
        s_sq = 0.0
        base = pos + 4
        for j, mv in enumerate(m_coarse):
            sv = float(signal[base + j * sample_stride])
            dot += sv * mv
            s_sq += sv * sv
        denom = math.sqrt(s_sq) * m_coarse_norm
        score = dot / denom if denom > 0.0 else 0.0
        if score > best_score:
            best_score = score
            best_pos = pos

    # Fine sample-exact pass +/- 24 frames using the 1-sample-chip second half.
    fine_lo = max(search_start, best_pos - 24)
    fine_hi = min(search_end, best_pos + 24)
    m_fine = [float(marker[i]) for i in range(half, n_m, 2)]
    m_fine_norm = math.sqrt(sum(v * v for v in m_fine)) or 1.0
    best_fine_pos = fine_lo
    best_fine_score = -2.0
    for pos in range(fine_lo, fine_hi + 1):
        dot = 0.0
        s_sq = 0.0
        base = pos + half
        for j, mv in enumerate(m_fine):
            sv = float(signal[base + j * 2])
            dot += sv * mv
            s_sq += sv * sv
        denom = math.sqrt(s_sq) * m_fine_norm
        score = dot / denom if denom > 0.0 else 0.0
        if score > best_fine_score:
            best_fine_score = score
            best_fine_pos = pos

    return best_fine_pos, best_fine_score


def _pearson(xs: list[float], ys: list[float]) -> float:
    n = len(xs)
    if n == 0:
        return 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    num = 0.0
    dx2 = 0.0
    dy2 = 0.0
    for x, y in zip(xs, ys):
        a = x - mx
        b = y - my
        num += a * b
        dx2 += a * a
        dy2 += b * b
    denom = math.sqrt(dx2 * dy2)
    return num / denom if denom > 0.0 else 0.0


def _rms(xs: list[float]) -> float:
    if not xs:
        return 0.0
    return math.sqrt(sum(x * x for x in xs) / len(xs))


def _evaluate_paired_low_bits(
    obs: array,
    ref: array,
    offset: int,
    layout: dict[str, Any],
    gain: float,
) -> dict[str, Any]:
    # Interior window skips 64-sample fade edges on each side.
    margin = 96
    obs_diffs: list[float] = []
    ref_diffs: list[float] = []
    for a_start, b_start, length in layout["test_pairs"]:
        for n in range(margin, length - margin):
            oa = obs[offset + a_start + n]
            ob = obs[offset + b_start + n]
            ra = ref[a_start + n]
            rb = ref[b_start + n]
            obs_diffs.append(float(oa - ob))
            ref_diffs.append(float(ra - rb) * gain)

    ctrl_diffs: list[float] = []
    for c_start, d_start, length in layout["control_pairs"]:
        for n in range(margin, length - margin):
            oc = obs[offset + c_start + n]
            od = obs[offset + d_start + n]
            ctrl_diffs.append(float(oc - od))

    corr = _pearson(obs_diffs, ref_diffs)
    ref_rms = _rms(ref_diffs)
    obs_rms = _rms(obs_diffs)
    residual = [o - r for o, r in zip(obs_diffs, ref_diffs)]
    res_rms = _rms(residual)
    ctrl_rms = _rms(ctrl_diffs)

    # Effective recovery SNR in dB (capped at 120 dB when exact bit-for-bit match)
    if ref_rms == 0.0:
        snr_db = -120.0
    elif res_rms == 0.0:
        snr_db = 120.0
    else:
        snr_db = 20.0 * math.log10(ref_rms / res_rms)

    nrmse = (res_rms / ref_rms) if ref_rms > 0.0 else float("inf")
    nonzero_low16_obs = sum(1 for x in obs[offset : offset + layout["total_frames"]] if (x & 0xFFFF) != 0)
    nonzero_low8_obs = sum(1 for x in obs[offset : offset + layout["total_frames"]] if (x & 0xFF) != 0)

    return {
        "pearson_r": round(corr, 6),
        "ref_diff_rms": round(ref_rms, 3),
        "obs_diff_rms": round(obs_rms, 3),
        "residual_rms": round(res_rms, 3),
        "control_null_diff_rms": round(ctrl_rms, 3),
        "nrmse": round(nrmse, 6),
        "recovery_snr_db": round(snr_db, 2),
        "nonzero_low16_samples": nonzero_low16_obs,
        "nonzero_low8_samples": nonzero_low8_obs,
    }


def _estimate_gain_and_carrier_snr(
    obs: array,
    ref: array,
    offset: int,
    layout: dict[str, Any],
) -> tuple[float, float]:
    num = 0.0
    den = 0.0
    margin = 96
    pairs = layout["test_pairs"] + layout["control_pairs"]
    for a_start, b_start, length in pairs:
        for base in (a_start, b_start):
            for n in range(margin, length - margin, 4):
                r = float(ref[base + n])
                o = float(obs[offset + base + n])
                num += o * r
                den += r * r
    gain = (num / den) if den > 0.0 else 0.0

    sig_sq = 0.0
    err_sq = 0.0
    for a_start, b_start, length in pairs:
        for base in (a_start, b_start):
            for n in range(margin, length - margin, 4):
                r = float(ref[base + n]) * gain
                o = float(obs[offset + base + n])
                sig_sq += r * r
                diff = o - r
                err_sq += diff * diff
    if sig_sq == 0.0:
        snr_db = -120.0
    elif err_sq == 0.0:
        snr_db = 120.0
    else:
        snr_db = 10.0 * math.log10(sig_sq / err_sq)
    return gain, snr_db


def analyze_capture(
    cap_left: array,
    cap_right: array,
    *,
    seed: int = DEFAULT_SEED,
    tap_description: str = "unspecified",
) -> dict[str, Any]:
    ref_left, ref_right, layout = generate_signal(seed=seed)
    pre_start, pre_len = layout["preamble"]
    post_start, post_len = layout["postamble"]

    marker_l = ref_left[pre_start : pre_start + pre_len]
    marker_r = ref_right[pre_start : pre_start + pre_len]
    post_marker_l = ref_left[post_start : post_start + post_len]
    post_marker_r = ref_right[post_start : post_start + post_len]

    pos_ll, score_ll = _locate_marker(cap_left, marker_l)
    pos_rr, score_rr = _locate_marker(cap_right, marker_r)
    _, score_lr = _locate_marker(cap_left, marker_r)
    _, score_rl = _locate_marker(cap_right, marker_l)

    channel_order_ok = score_ll > 0.8 and score_rr > 0.8 and score_ll > score_lr + 0.3 and score_rr > score_rl + 0.3
    channel_swapped = score_lr > 0.8 and score_rl > 0.8 and score_lr > score_ll + 0.3

    offset_l = pos_ll - pre_start
    offset_r = pos_rr - pre_start

    aligned_ok = (
        channel_order_ok
        and offset_l == offset_r
        and offset_l >= 0
        and offset_l + layout["total_frames"] <= len(cap_left)
        and offset_r + layout["total_frames"] <= len(cap_right)
    )

    result: dict[str, Any] = {
        "seed": seed,
        "tap": tap_description,
        "capture_frames": min(len(cap_left), len(cap_right)),
        "expected_frames": layout["total_frames"],
        "alignment": {
            "preamble_pos_l": pos_ll,
            "preamble_pos_r": pos_rr,
            "preamble_score_ll": round(score_ll, 4),
            "preamble_score_rr": round(score_rr, 4),
            "preamble_score_lr": round(score_lr, 4),
            "preamble_score_rl": round(score_rl, 4),
            "channel_order_ok": channel_order_ok,
            "channel_swapped": channel_swapped,
            "offset_frames": offset_l if offset_l == offset_r else None,
        },
    }

    if not aligned_ok:
        result["verdict"] = "inconclusive"
        result["verdict_reason"] = (
            "Failed to align preamble cleanly across stereo channels "
            f"(scores LL={score_ll:.3f} RR={score_rr:.3f} LR={score_lr:.3f} RL={score_rl:.3f}, "
            f"offsets L={offset_l} R={offset_r}, capture_frames={len(cap_left)})."
        )
        return result

    offset = offset_l
    expected_span = post_start - pre_start
    post_search_lo = max(0, pos_ll + expected_span - 512)
    post_search_hi = min(len(cap_left) - post_len, pos_ll + expected_span + 512)
    post_pos_l, post_score_l = _locate_marker(cap_left, post_marker_l, post_search_lo, post_search_hi)
    post_pos_r, post_score_r = _locate_marker(cap_right, post_marker_r, post_search_lo, post_search_hi)
    drift_l = (post_pos_l - pos_ll) - expected_span
    drift_r = (post_pos_r - pos_rr) - expected_span

    result["alignment"].update(
        {
            "postamble_score_l": round(post_score_l, 4),
            "postamble_score_r": round(post_score_r, 4),
            "drift_frames_l": drift_l,
            "drift_frames_r": drift_r,
        }
    )

    # Clipping & silence floor checks
    clip_threshold = 0x7FFFFF00
    clipped_l = sum(1 for x in cap_left[offset : offset + layout["total_frames"]] if abs(x) >= clip_threshold)
    clipped_r = sum(1 for x in cap_right[offset : offset + layout["total_frames"]] if abs(x) >= clip_threshold)

    sil_start, sil_len = layout["silence_block"]
    sil_rms_l = _rms([float(x) for x in cap_left[offset + sil_start + 128 : offset + sil_start + sil_len - 128]])
    sil_rms_r = _rms([float(x) for x in cap_right[offset + sil_start + 128 : offset + sil_start + sil_len - 128]])

    gain_l, carrier_snr_l = _estimate_gain_and_carrier_snr(cap_left, ref_left, offset, layout)
    gain_r, carrier_snr_r = _estimate_gain_and_carrier_snr(cap_right, ref_right, offset, layout)

    metrics_l = _evaluate_paired_low_bits(cap_left, ref_left, offset, layout, gain_l)
    metrics_r = _evaluate_paired_low_bits(cap_right, ref_right, offset, layout, gain_r)

    # Build mathematical controls at the exact measured gain on channel L
    avg_gain = 0.5 * (gain_l + gain_r)
    ctrl_trunc = _evaluate_paired_low_bits(
        simulate_truncate_pcm16(ref_left, avg_gain), ref_left, 0, layout, avg_gain
    )
    ctrl_round = _evaluate_paired_low_bits(
        simulate_round_pcm16(ref_left, avg_gain), ref_left, 0, layout, avg_gain
    )
    ctrl_dither_runs = [
        _evaluate_paired_low_bits(
            simulate_tpdf_dither_pcm16(ref_left, avg_gain, seed=seed + 500 + s),
            ref_left,
            0,
            layout,
            avg_gain,
        )
        for s in range(3)
    ]
    ctrl_dither_max_r = max(run["pearson_r"] for run in ctrl_dither_runs)
    ctrl_dither_max_snr = max(run["recovery_snr_db"] for run in ctrl_dither_runs)
    ctrl_float32 = _evaluate_paired_low_bits(
        simulate_float32_roundtrip(ref_left, avg_gain), ref_left, 0, layout, avg_gain
    )

    result["integrity"] = {
        "clipped_samples_l": clipped_l,
        "clipped_samples_r": clipped_r,
        "silence_rms_l": round(sil_rms_l, 3),
        "silence_rms_r": round(sil_rms_r, 3),
        "gain_l": round(gain_l, 6),
        "gain_r": round(gain_r, 6),
        "gain_db_l": round(20.0 * math.log10(abs(gain_l)), 2) if abs(gain_l) > 0 else -120.0,
        "gain_db_r": round(20.0 * math.log10(abs(gain_r)), 2) if abs(gain_r) > 0 else -120.0,
        "carrier_snr_db_l": round(carrier_snr_l, 2),
        "carrier_snr_db_r": round(carrier_snr_r, 2),
    }
    result["low_bit_recovery"] = {
        "left": metrics_l,
        "right": metrics_r,
    }
    result["controls_at_measured_gain"] = {
        "pcm16_truncate": {
            "pearson_r": ctrl_trunc["pearson_r"],
            "recovery_snr_db": ctrl_trunc["recovery_snr_db"],
        },
        "pcm16_round": {
            "pearson_r": ctrl_round["pearson_r"],
            "recovery_snr_db": ctrl_round["recovery_snr_db"],
        },
        "pcm16_tpdf_dither_max_of_3": {
            "pearson_r": ctrl_dither_max_r,
            "recovery_snr_db": ctrl_dither_max_snr,
        },
        "float32_roundtrip": {
            "pearson_r": ctrl_float32["pearson_r"],
            "recovery_snr_db": ctrl_float32["recovery_snr_db"],
        },
    }

    # Verdict decision
    if drift_l != 0 or drift_r != 0 or post_score_l < 0.8 or post_score_r < 0.8:
        verdict = "inconclusive"
        reason = (
            f"Clock drift or discontinuity detected (drift L={drift_l}, R={drift_r}, "
            f"postamble scores L={post_score_l:.3f}, R={post_score_r:.3f})."
        )
    elif clipped_l > 0 or clipped_r > 0:
        verdict = "inconclusive"
        reason = f"Clipping detected (L={clipped_l}, R={clipped_r})."
    elif carrier_snr_l < 40.0 or carrier_snr_r < 40.0:
        verdict = "inconclusive"
        reason = (
            f"High-16-bit carrier degraded (SNR L={carrier_snr_l:.1f} dB, "
            f"R={carrier_snr_r:.1f} dB); resampling or distortion suspected."
        )
    elif abs(gain_l) < 1e-4 or abs(gain_r) < 1e-4:
        verdict = "inconclusive"
        reason = f"Signal gain too low to evaluate (gain L={gain_l:.6f}, R={gain_r:.6f})."
    else:
        min_r = min(metrics_l["pearson_r"], metrics_r["pearson_r"])
        min_snr = min(metrics_l["recovery_snr_db"], metrics_r["recovery_snr_db"])
        dither_margin_r = min_r - ctrl_dither_max_r
        dither_margin_snr = min_snr - ctrl_dither_max_snr
        if (
            min_r >= 0.90
            and min_snr >= 10.0
            and dither_margin_r >= 0.15
            and dither_margin_snr >= 10.0
        ):
            verdict = "preserved"
            reason = (
                f"Low 8 bits recovered with strong input correlation "
                f"(min r={min_r:.4f}, min SNR={min_snr:.1f} dB; "
                f"beats TPDF-dithered PCM16 control by +{dither_margin_snr:.1f} dB)."
            )
        elif min_r <= 0.35 or (
            min_r <= max(0.50, ctrl_dither_max_r + 0.05)
            and min_snr <= max(0.5, ctrl_dither_max_snr + 3.0)
        ):
            verdict = "not_preserved"
            reason = (
                f"Low 8 bits lost or indistinguishable from PCM16 controls "
                f"(min r={min_r:.4f}, min SNR={min_snr:.1f} dB; "
                f"TPDF-dithered PCM16 control max r={ctrl_dither_max_r:.4f}, "
                f"max SNR={ctrl_dither_max_snr:.1f} dB)."
            )
        else:
            verdict = "inconclusive"
            reason = (
                f"Partial or marginal low-bit correlation "
                f"(min r={min_r:.4f}, min SNR={min_snr:.1f} dB vs dither control "
                f"max r={ctrl_dither_max_r:.4f}, max SNR={ctrl_dither_max_snr:.1f} dB)."
            )

    result["verdict"] = verdict
    result["verdict_reason"] = reason
    return result


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    gen = subparsers.add_parser("generate", help="Generate seeded 48 kHz stereo PCM24-in-S32 WAV.")
    gen.add_argument("--output", type=Path, required=True)
    gen.add_argument("--seed", type=int, default=DEFAULT_SEED)

    ana = subparsers.add_parser("analyze", help="Analyze a captured 48 kHz stereo S32 WAV/raw file.")
    ana.add_argument("--input", type=Path, required=True)
    ana.add_argument("--seed", type=int, default=DEFAULT_SEED)
    ana.add_argument("--tap", default="unspecified")
    ana.add_argument("--json", action="store_true", dest="as_json")

    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.command == "generate":
        left, right, layout = generate_signal(seed=args.seed)
        write_s32_wav(args.output, left, right)
        print(
            f"Generated {args.output} ({layout['total_frames']} frames, "
            f"{layout['total_frames'] / SAMPLE_RATE:.2f}s, S32_LE PCM24 container, seed={args.seed})"
        )
        return 0

    cap_left, cap_right = read_s32_audio(args.input)
    report = analyze_capture(cap_left, cap_right, seed=args.seed, tap_description=args.tap)
    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"verdict: {report['verdict']}")
        print(f"reason: {report['verdict_reason']}")
        if "integrity" in report:
            integ = report["integrity"]
            print(
                f"gain: L={integ['gain_l']} ({integ['gain_db_l']} dB), "
                f"R={integ['gain_r']} ({integ['gain_db_r']} dB)"
            )
            print(
                f"carrier_snr_db: L={integ['carrier_snr_db_l']}, R={integ['carrier_snr_db_r']}"
            )
        if "low_bit_recovery" in report:
            for ch in ("left", "right"):
                m = report["low_bit_recovery"][ch]
                print(
                    f"{ch}: r={m['pearson_r']}, snr={m['recovery_snr_db']} dB, "
                    f"nrmse={m['nrmse']}, null_ctrl_rms={m['control_null_diff_rms']}"
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
