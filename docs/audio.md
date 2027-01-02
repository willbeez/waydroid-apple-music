# Waydroid audio profiles, measurements and recovery

## Compatibility status

- **Test environment** — Fedora 45, `waydroid-1.6.3-2.fc45.noarch`, SELinux `Enforcing`.
- **System image**: `20.0-20260927-GAPPS-waydroid_x86_64` (Android 13,
  `TQ3A.230901.001`, `ro.product.cpu.abi=x86_64`, `system_datetime=1790512621`).
- **Vendor image**: `MAINLINE`, `ro.vendor.build.fingerprint=waydroid/lineage_waydroid_x86_64/waydroid_x86_64:13/TQ3A.230901.001/aleasto10221306:userdebug/test-keys`
  (`vendor_datetime=1792667170`).
- **Target image hash match**: **Exact match** with the
  `scripts/patch_waydroid_hires.py` input SHA-256 trio (verified read-only via
  `debugfs` on 2026-12-31):
  - `lib/hw/audio.primary.waydroid.so`: `cac012cfc7d8b1852635afdf34d160f7b9524e927fba3f17c9424b1b2b639cd2`
  - `lib64/hw/audio.primary.waydroid.so`: `f44860755c9674289322cf1394477a1c840be312dc795a85b932ae98d487072d`
  - `etc/audio_policy_configuration.xml`: `b649d92f3fd2d3a08630da296d5c9ddac39d6978780ff268446623f959585c7b`
- **Stock `audio_policy_configuration.xml` primary output**:
  `AUDIO_FORMAT_PCM_16_BIT`, `samplingRates="48000"`, `AUDIO_CHANNEL_OUT_STEREO`.

## Verified profile: `waydroid-x86_64-lineage20-20261022`

### ELF identity & digests

| Vendor-relative path | ELF / Build ID | Source SHA-256 | `pcm32-48` SHA-256 | `fixed-192` SHA-256 (legacy) |
| --- | --- | --- | --- | --- |
| `lib/hw/audio.primary.waydroid.so` | ELF32 LSB `EM_386`, Build ID `0acb310341c76bd6056901678a3195a4` | `cac012cfc7d8b1852635afdf34d160f7b9524e927fba3f17c9424b1b2b639cd2` | `bb35a7de3a97943db14cdb5f7c6844b4e0dee3c0d66e256c6f13fa346007d661` | `8dfce910cf5ab8d9c09d41931929f9c44d5d7dbfc39209bea43dc485c97aa181` |
| `lib64/hw/audio.primary.waydroid.so` | ELF64 LSB `EM_X86_64`, Build ID `48fefe8b34e83655d57d5250e5702692` | `f44860755c9674289322cf1394477a1c840be312dc795a85b932ae98d487072d` | `ba81d860646fd4dcc924c856bb9c9c50cad4192cf3870dd7b8f90cb4ee94fa7b` | `1359f72b9a54a364f334f12e1c1851c78743a0865ec506cf2bfa9a1e2ab3e740` |
| `etc/audio_policy_configuration.xml` | XML (`primary output` only) | `b649d92f3fd2d3a08630da296d5c9ddac39d6978780ff268446623f959585c7b` | `1603d91217bbdb7eb85e6e5090a35fd86117c52fc132a44a300b73edd46400d3` | `10c5585054a1dd3bc0aa622947f63639b9a3eff68b58a0934d58a5102fd3defa` |

### Disassembly-verified byte edits

All `.text` edits live inside `adev_open_output_stream`; the single `.rodata`
rate entry per ABI is `pcm_config_out.rate` in `{channels=2, rate=48000,
period_size=1024, period_count=4}`.

**32-bit HAL (`lib/hw/audio.primary.waydroid.so`, `.text` vaddr = file + `0x1000`):**

| File offset | VAddr | Instruction / Symbol | Old -> New | Category | `pcm32-48` | `fixed-192` |
| --- | --- | --- | --- | --- | --- | --- |
| `0x0894` | `0x0894` | `.rodata` `pcm_config_out.rate` | `80bb0000` -> `00ee0200` (48000 -> 192000) | Rate | Untouched | Patched |
| `0x1D4C` | `0x2D4C` | `mov DWORD PTR [esi+0xb8], imm32` (`out->pcm_config.format`) | `02000000` (`SND_PCM_FORMAT_S16_LE`) -> `0a000000` (`SND_PCM_FORMAT_S32_LE`) | ALSA format | **Patched** | Patched |
| `0x1D59` | `0x2D59` | `cmp DWORD PTR [edx], imm32` (`config->sample_rate`) | `80bb0000` -> `00ee0200` | Rate | Untouched | Patched |
| `0x1DAA` | `0x2DAA` | `mov DWORD PTR [edx], imm32` (fallback `config->sample_rate`) | `80bb0000` -> `00ee0200` | Rate | Untouched | Patched |
| `0x1DB1` | `0x2DB1` | `mov DWORD PTR [edx+0x8], imm32` (fallback `config->format`) | `01000000` (`AUDIO_FORMAT_PCM_16_BIT`) -> `03000000` (`AUDIO_FORMAT_PCM_32_BIT`) | Android format | **Patched** | Patched |
| `0x1DCC` | `0x2DCC` | `push imm8` (`ALOGI` 6th arg `format=%d`, cdecl right-to-left) | `02` -> `0a` | ALSA format (log) | **Patched** | Untouched (see note) |
| `0x1DCE` | `0x2DCE` | `push imm32` (`ALOGI` 5th arg `rate=%d`) | `80bb0000` -> `00ee0200` | Rate (log) | Untouched | Patched |
| `0x1DD3` | `0x2DD3` | `push imm8` (`ALOGI` 4th arg `channels=%d`) | `02` -> `0a` | Channel count (log) | Untouched | Patched (legacy hash) |

> **Disassembly finding (`0x1DCC` vs `0x1DD3`)**: In 32-bit x86 `cdecl`, arguments
> to `__android_log_print(ANDROID_LOG_INFO, "audio_hw_primary", "adev_open_output_stream selects channels=%d rate=%d format=%d", channels, rate, format)`
> are pushed right-to-left (`2dcb: push format`, `2dcd: push rate`, `2dd2: push channels`).
> Upstream's `fixed-192` patch modified `0x1DD3` (`channels`) instead of `0x1DCC`
> (`format`) in the informational log message. `fixed-192` retains `0x1DD3` so
> existing Ubuntu `verify.sh`/`uninstall.sh` hashes remain unchanged; `pcm32-48`
> patches `0x1DCC` so the 32-bit log reports `channels=2 rate=48000 format=10`.

**64-bit HAL (`lib64/hw/audio.primary.waydroid.so`, `.text` vaddr = file + `0x1000`):**

| File offset | VAddr | Instruction / Symbol | Old -> New | Category | `pcm32-48` | `fixed-192` |
| --- | --- | --- | --- | --- | --- | --- |
| `0x0D84` | `0x0D84` | `.rodata` `pcm_config_out.rate` | `80bb0000` -> `00ee0200` (48000 -> 192000) | Rate | Untouched | Patched |
| `0x2185` | `0x3185` | `mov DWORD PTR [rbx+0x180], imm32` (`out->pcm_config.format`) | `02000000` (`SND_PCM_FORMAT_S16_LE`) -> `0a000000` (`SND_PCM_FORMAT_S32_LE`) | ALSA format | **Patched** | Patched |
| `0x219A` | `0x319A` | `cmp DWORD PTR [r15], imm32` (`config->sample_rate`) | `80bb0000` -> `00ee0200` | Rate | Untouched | Patched |
| `0x21ED` | `0x31ED` | `movabs rax, 0x30000bb80` (fallback `config->sample_rate`) | `80bb0000` -> `00ee0200` | Rate | Untouched | Patched |
| `0x21FC` | `0x31FC` | `mov DWORD PTR [r15+0x8], imm32` (fallback `config->format`) | `01000000` (`AUDIO_FORMAT_PCM_16_BIT`) -> `03000000` (`AUDIO_FORMAT_PCM_32_BIT`) | Android format | **Patched** | Patched |
| `0x221A` | `0x321A` | `mov r8d, imm32` (`ALOGI` `rate=%d`) | `80bb0000` -> `00ee0200` | Rate (log) | Untouched | Patched |
| `0x2220` | `0x3220` | `mov r9d, imm32` (`ALOGI` `format=%d`) | `02000000` -> `0a000000` | ALSA format (log) | **Patched** | Patched |

### Frame, buffer, and timing arithmetic verification (`pcm32-48`, stereo)

Verified across all output functions in both 32-bit and 64-bit `.text` and
`.rodata` jump tables:

- **`adev_open_output_stream`**: Accepts `AUDIO_FORMAT_PCM_32_BIT` (`3`) without
  asserting (note: `AUDIO_FORMAT_PCM_FLOAT` (`5`) triggers
  `__android_log_assert`, so the policy must advertise `PCM_32_BIT`, not float),
  populates `out->pcm_config.format = SND_PCM_FORMAT_S32_LE (10)` and
  `rate = 48000`, and maps back via `audio_format_from_pcm_format(10) -> 3`
  (`AUDIO_FORMAT_PCM_32_BIT`) into `config->format`.
- **`out_get_format`**: Maps `out->pcm_config.format = 10` (`SND_PCM_FORMAT_S32_LE`)
  through the jump table (`0xec8` / `0x9d8`) to `3` (`AUDIO_FORMAT_PCM_32_BIT`).
- **`out_get_sample_rate` / `out_get_channels`**: Return `48000` and `0x3`
  (`AUDIO_CHANNEL_OUT_STEREO`, 2 channels).
- **`out_get_buffer_size`**: Calls `out_get_format()` (`3` → `0x1000` = `1024 * 4`)
  × `popcnt(channels)` (`2`) = **`8192 bytes`** (`1024 frames × 8 bytes/frame`;
  unchanged 1024-frame period).
- **`out_get_latency`**: `0x3e8000 / rate = (1024 × 4 × 1000) / 48000 = 85 ms`
  (unchanged).
- **`start_output_stream`**: Opens ALSA `"pulse"` with
  `SND_PCM_ACCESS_RW_INTERLEAVED`, `SND_PCM_FORMAT_S32_LE` (`0xa`),
  `rate = 48000`, `channels = 2`, `periods = 4`, and
  `snd_pcm_hw_params_set_buffer_size(..., 8192 / 8 = 1024 frames)` (unchanged
  1024-frame buffer / 256-frame period). Three stores (`0x1000`, `0x800`,
  `0x400`) to leftover tinyalsa fields are write-only and never read anywhere in
  either binary.
- **`out_write`**: Computes `frame_size = 4 bytes/sample × 2 channels = 8 bytes/frame`,
  writes `frames = bytes / 8` to `snd_pcm_writei` (with `-EPIPE` recovery via
  `snd_pcm_prepare` + retry), and computes error backoff sleep as
  `(bytes * 1_000_000) / 8 / 48000` (`21333 us` for 8192 bytes = 1024 frames).

**Audio policy (`etc/audio_policy_configuration.xml`):**

- `pcm32-48`: Single literal replacement on `primary output` only:
  `AUDIO_FORMAT_PCM_16_BIT` → `AUDIO_FORMAT_PCM_32_BIT` at `samplingRates="48000"`,
  `AUDIO_CHANNEL_OUT_STEREO`. `primary input` and all other ports remain untouched.
- `fixed-192`: Same replacement plus `samplingRates="48000"` → `192000`.

## PipeWire drop-in (fixed-192 only)

`config/10-waydroid-shared-hires.conf` forces a global shared graph:

```text
context.properties = {
    default.clock.rate = 192000
    default.clock.allowed-rates = [ 192000 ]
}
```

This drop-in must remain exclusive to the optional, explicitly consented
`fixed-192` mode and must **not** be installed for `stock` or `pcm32-48`.

## What the measurements show

The reference system used Fedora 45, PipeWire 1.6.12, WirePlumber 0.5.19
and Apple Music 7.1.0 on the image above. With stock audio, the primary
mixer and Waydroid stream used PCM16 at 48 kHz. A USB DAC negotiated
S32_LE at 48 kHz even in this mode. Its interface format alone says
nothing about the precision of the samples it received.

### Synthetic transport probe

Use `python3 tools/pcm_probe.py generate --output probe.wav` to create the
test signal and `python3 tools/pcm_probe.py analyze --input capture.wav --json`
to evaluate a recording. Playback and capture are separate steps. The
Android test player used for the measurements is not bundled.

- **Signal**: Seeded (`seed=20261231`) 48 kHz stereo PCM24 stored in `S32_LE`
  (bottom 8 bits strictly `0x00`), peak `-14.7 dBFS` sync markers, 16 paired
  blocks sharing identical high 16 bits while varying the low 8 bits within a
  single 16-bit quantization bin (`+0.0625..+0.4375` LSB), plus 8 zeroed-low-bit
  control pairs and silence blocks.
- **Player**: Minimal Android `AAudio` `SHARED` client (`AAUDIO_FORMAT_PCM_FLOAT`
  / Android `AUDIO_FORMAT_PCM_FLOAT`, exact 24-bit mantissa representation of
  PCM24) feeding the exact same `AudioFlinger` primary mixer (`AudioOut_D`) as
  Apple Music.
- **Capture tap**: Isolated PipeWire `module-null-sink` (`format=s32le`,
  `rate=48000`, `channels=2`, `100% / 0 dB`) recorded via native
  `pw-record --target waydroid_probe_null -P stream.capture.sink=true --format=s32 --rate=48000 --channels=2 capture.wav`
  before any hardware sink mixing. Matched Android volume `STREAM_MUSIC=10/15`
  (`-14.45 dB`, gain `0.18945`). No Apple Music audio was captured.
- **Known conversions along capture path**:
  - `PCM24-in-S32` → exact `float32` (client) → `AudioFlinger` mixer/gain →
    HAL (`PCM_16_BIT` on stock vs `PCM_32_BIT` on `pcm32-48`) → ALSA `"pulse"`
    (`s16le` vs `s32le`) → `pipewire-pulse` → PipeWire internal `F32P` graph →
    `pw-record` `S32_LE`.

| Condition / Control | Alignment & Drift | Carrier SNR (L / R) | Low-8-bit `pearson_r` (L / R) | Low-8-bit Recovery SNR (L / R) | Verdict |
| --- | --- | --- | --- | --- | --- |
| **Stock (`PCM16/48`)** | `score=1.0`, `drift=0`, `clip=0`, `null_rms=0.0` | `60.98 / 60.85 dB` | `0.1765 / 0.1880` | `-15.04 / -15.22 dB` | `not_preserved` |
| Control: `pcm16_round` (same gain) | mathematical | — | `0.1766` | `-15.04 dB` | — |
| Control: `pcm16_tpdf_dither` (max of 3) | mathematical | — | `0.0448` | `-28.95 dB` | — |
| Control: `float32_roundtrip` (same gain) | mathematical | — | `1.0000` | `+67.55 dB` | — |
| **`pcm32-48` Run 1** | `score=1.0`, `drift=0`, `clip=0`, `null_rms=0.0` | `151.05 / 150.96 dB` | `1.0000 / 1.0000` | `+67.92 / +67.79 dB` | `preserved` |
| **`pcm32-48` Run 2** | `score=1.0`, `drift=0`, `clip=0`, `null_rms=0.0` | `151.05 / 150.96 dB` | `1.0000 / 1.0000` | `+67.92 / +67.79 dB` | `preserved` |
| **Restored stock (`PCM16/48`)** | `score=1.0`, `drift=0`, `clip=0`, `null_rms=0.0` | `60.98 / 60.85 dB` | `0.1765 / 0.1880` | `-15.04 / -15.22 dB` | `not_preserved` |

**Synthetic transport conclusion**: On the tested Waydroid build
(`waydroid-x86_64-lineage20-20261022`), `pcm32-48` reproducibly recovers the
paired low-8-bit deltas of the synthetic 24-bit float client across
`AudioFlinger → Waydroid HAL → ALSA/pulse → PipeWire` **up to the isolated
PipeWire `module-null-sink` capture tap** (before any hardware sink mixing)
with **`pearson_r = 1.0000`** and **`+67.8..+67.9 dB` delta recovery SNR**
(`+83.0 dB` over stock `PCM16/48` and `+96.7 dB` over TPDF-dithered PCM16).
This metric is delta recovery SNR at the PipeWire null-sink tap — it is **not**
full-scale dynamic range, effective DAC resolution, proof of 24-bit Apple Music
output, or a bit-perfect claim (digital gain and resampling still alter sample
values).

### Live Apple Music playback on `pcm32-48`

- **SELinux**: `Enforcing`, zero `waydroid-container` warnings in `journalctl`,
  mounted `/var/lib/waydroid/rootfs/vendor/...` SHA-256 verified matching all 3
  `pcm32-48` files.
- **PipeWire core clock**: `default.clock.rate = 48000`, `default.clock.quantum = 1024`
  (unchanged).
- **AudioFlinger (`AudioOut_D`)**: `HAL format: 0x3 (AUDIO_FORMAT_PCM_32_BIT)`,
  `Processing format: 0x3 (AUDIO_FORMAT_PCM_32_BIT)`, `HAL frame count: 1024`,
  `HAL buffer size: 8192 bytes`, `Processing frame size: 8 bytes`.
- **Apple Music active `AudioTrack` observations on `pcm32-48`**:
  - Observed 44.1 kHz track: `AUDIO_FORMAT_PCM_16_BIT`, `44100 Hz`,
    stereo, `Underruns=0`, `G=-3 dB`.
  - Track labeled Hi-Res Lossless by the app:
    `AUDIO_FORMAT_PCM_16_BIT`, `48000 Hz`, stereo, `Underruns=0`, `G=0 dB`.
  - **Limiting boundary isolated**: Even when the primary HAL and AudioFlinger
    mixer operate in `AUDIO_FORMAT_PCM_32_BIT / 48000 Hz`, Apple Music `7.1.0`
    still opens a `PCM_16_BIT` `AudioTrack` on Waydroid's mixer-only
    `AUDIO_DEVICE_OUT_SPEAKER` (`AUDIO_OUTPUT_FLAG_PRIMARY`) route.

The USB DAC negotiated `S32_LE` at 48 kHz. No DAC-level precision was
measured. The synthetic probe cannot establish the ALAC decoder's internal
bit depth or guarantee bit-perfect playback. The fixed 192 kHz configuration
was checked for switching and rollback without a live playback test.

## Updates, drift and recovery

### Update strategy by component

| Component | Independence / Impact | Recommended Workflow |
| --- | --- | --- |
| **Apple Music APK** | Independent of the HAL patch (no APK modification, memory hooks, or version checks). | Update normally through Google Play; verify playback and MPRIS metadata. |
| **Waydroid `vendor.img` / Audio HAL** | Compatibility means an exact match of the three audio source files (`lib/hw/audio.primary.waydroid.so`, `lib64/hw/audio.primary.waydroid.so`, `etc/audio_policy_configuration.xml`) inside the default `/var/lib/waydroid/images/vendor.img` (ELF/Build-ID + SHA-256). Size, mtime, and `vendor_datetime` are change signals, not whole-image authentication. Non-default `images_path` directories are rejected for overlay apply/rebuild. | Switch to `stock` before `sudo waydroid upgrade`, inspect compatibility via `scripts/waydroid_audio.py status` before relaunching, and re-apply `pcm32-48` only if the new build matches a verified profile. |
| **Waydroid `system.img`** | Does not contain the vendor HAL, but major Android updates can affect AudioFlinger or permissions. | Tracked via `system.img` size/mtime and `system_datetime` in `waydroid.cfg` as advisory change signals (not whole-image authentication). If `system.img` changes while an overlay is active, `status` emits a warning recommending re-verification before/after relaunch. |
| **Fedora RPMs & SELinux policy** | Affects `waydroid`, `android-tools`, `python3-dbus`, `python3-gobject-base`, and `waydroid_data_t` labels. | Run `./install-fedora.sh --verify` after upgrades to confirm `Enforcing` mode and service health (note: `--verify` may initiate a local `adb connect` while Waydroid is running; check the audit log separately with `sudo ausearch -m avc -ts recent` for authoritative AVC evidence). |
| **PipeWire / WirePlumber** | Affects stream format negotiation and device handover (USB DAC / Bluetooth A2DP). | Recheck `pactl list sink-inputs`, `pw-top`, and Bluetooth `a2dp-sink` profile after major audio stack upgrades. |

### Recommended pre-update workflow

External launches and upgrades do not run project checks. On Ubuntu, remove
the legacy overlay with `./uninstall.sh` before an image upgrade, then run
`./install.sh` again. On Fedora, use the following sequence.

```bash
# 1. Return to stock before upgrading Waydroid system/vendor images
./install-fedora.sh --mode stock

# 2. Perform the Waydroid image upgrade
sudo waydroid upgrade

# 3. Inspect compatibility BEFORE relaunching or re-applying an overlay
sudo /usr/bin/python3 scripts/waydroid_audio.py status
./install-fedora.sh --verify

# 4. Re-apply pcm32-48 ONLY if the new vendor image matches a verified profile
./install-fedora.sh --mode pcm32-48
```

### Shared status classifications and recovery actions

`scripts/waydroid_audio.py status --json` is shared read-only across
`./install-fedora.sh --verify`, installer preflight, and recovery checks:

| Classification | Meaning | Safe behavior & recovery |
| --- | --- | --- |
| `clean_stock` | No audio overlays installed; stock vendor HAL is active. | Normal state; works with any vendor image (including unknown builds). |
| `active_mode` | All 3 managed audio files match the recorded mode, vendor profile matches, and `mount_overlays` is enabled. | Normal state; check `mounted.verified` if Waydroid is running, and check `warnings` if `system.img` changed. |
| `inactive_overlay` | Managed audio overlays match on disk, but `mount_overlays` is disabled in `waydroid.cfg`. | Re-apply the desired mode or switch cleanly to `stock`. |
| `stale` | Vendor audio sources changed (`vendor_updated_unsupported`, `vendor_updated_supported`, `vendor_unreadable`) or managed overlay files were removed/partially removed externally (`owned_overlay_removed`, `owned_overlay_partially_removed`). | Overlay apply refuses unknown builds and refuses automatic repatch over partial/missing overlays. `apply --mode stock` safely removes any remaining matching owned artifacts even when the new vendor base is unknown. |
| `interrupted` | Unfinished transaction phase or leftover staging files detected. | All new `apply` calls are blocked. Run `sudo /usr/bin/python3 scripts/waydroid_audio.py recover`. Recovery never restores old HAL files onto a different/unknown `vendor.img`; it safely cleans matching owned files to `stock` instead. |
| `foreign_or_drift` | Unmanaged audio overlay, `overlay_rw` shadow, symlink, or modified managed file (`policy_only_drift` / `hal_or_mixed_drift`). | Both `apply` and `stock` refuse to overwrite or delete unknown bytes and report exact conflicting paths for manual inspection. |
| `root_state_unreadable` | Protected `/var/lib/waydroid-apple-music` (`0700 root:root`) exists and `status` was run unprivileged. | Run `sudo /usr/bin/python3 scripts/waydroid_audio.py status` for full journal verification. |

### Third-party overlay coexistence

`scripts/waydroid_audio.py` only manages the three audio overlay paths under
`/var/lib/waydroid/overlay/vendor/`. Both the lower `/var/lib/waydroid/overlay/`
and writable `/var/lib/waydroid/overlay_rw/` trees (including symlinked files
and directories) are inventoried for unrelated overlays.
Unrelated overlays are reported in `unrelated_overlays`, left untouched across
switches/rollbacks, and prevent `apply --mode stock` from disabling
`mount_overlays` if unrelated lower or upper overlays are present. Dormant
unrelated lower or upper overlays when `mount_overlays` is disabled continue to
block automatic enabling of `mount_overlays` so third-party files are never
activated silently.

### Audio stops after a pause

See [audio hangs after standby](fedora.md#audio-hangs-after-standby) for
the 32-bit Bionic thread ID limit, the container diagnostic and
[Waydroid PR #2485](https://github.com/waydroid/waydroid/pull/2485).
