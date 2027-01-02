# Optional Waydroid Resource Optimizations

`scripts/waydroid_resources.py` provides optional, reversible, distro-independent
resource optimizations for running Apple Music in Waydroid alongside heavy
desktop workloads (IDE, JVM, Gradle, Android Emulator).

It is completely independent of the binary audio HAL patch and does **not**
modify GMS, GSF, Play Store, Android images, Apple Music data,
PipeWire, WirePlumber, SELinux, cgroup limits, or zram.

## Available optimizations (independently controllable)

1. **Logical Waydroid display resolution (`--resolution`)**
   - Choices: `system`, `1280x720`, `1600x900`, `1920x1080`, or custom `<W>x<H>`.
   - Uses standard `waydroid prop set persist.waydroid.width` / `height`.
   - **Wayland fractional scaling note:** Waydroid multiplies logical
     `persist.waydroid.width/height` by the host `waydroid.display_scale`.
     For example, at `1.5x` GNOME fractional scaling:
     - `1280x720` logical renders as **`1920x1080`** physical pixels (Full HD).
     - `1600x900` logical renders as **`2400x1350`** physical pixels.
     - `1920x1080` logical renders as **`2880x1620`** physical pixels.
   - Takes effect after restarting the Waydroid session
     (`waydroid session stop && waydroid show-full-ui`).

2. **Android 13 ActivityManager cache limit (`--max-cached-processes`)**
   - Choices: `system`, `8` (recommended for balanced use), or `4` (aggressive
     music-only mode).
   - Uses standard `adb shell device_config put activity_manager max_cached_processes <N>`
     (applies live without restarting Waydroid).
   - Note: Android 13 waits 10 minutes after boot
     (`no_kill_cached_processes_post_boot_completed_duration_millis=600000`)
     before automatically trimming empty processes.

3. **Disable 7 curated non-essential Android packages (`--disable-optional-packages`)**
   - Requires explicit user opt-in. Checks whether each package is installed
     first and records its exact original PackageManager state (`ABSENT`,
     `DEFAULT`, `ENABLED`, `DISABLED`, `DISABLED_USER`, `DISABLED_UNTIL_USED`).
   - Curated allowlist:
     - `com.google.android.googlequicksearchbox`
     - `com.google.android.apps.messaging`
     - `com.google.android.ims`
     - `com.google.android.syncadapters.calendar`
     - `com.google.android.projection.gearhead`
     - `com.stevesoltys.seedvault`
     - `com.google.android.tts`
   - Never modifies `com.google.android.gms`, `com.google.android.gsf`,
     `com.android.vending`, `com.apple.android.music`, `com.android.systemui`,
     or `com.android.launcher3`.

## Measured effect and accounting caveats

Measured on Fedora 45 (GNOME / Wayland, `1.5x` display scaling, 120 Hz monitor,
Ryzen 5 5600G with 4 GiB carved-out iGPU VRAM), Waydroid 1.6.3, Android 13
GAPPS `x86_64`, Apple Music 7.1.0 during active/background playback with zero
AudioFlinger underruns and zero PipeWire stream errors (`ERR=0`):

| Metric | Baseline (GAPPS, `3840x1956`, `mc=32`) | Optimized (`1280x720`→`1920x1080`, `mc=4`, 7 pkgs off, bg) | Observed delta |
| --- | ---: | ---: | ---: |
| `memory.current` (`lxc.payload.waydroid`) | 2,544 MiB (2.48 GiB) | 1,825 MiB (1.78 GiB) | −719 MiB |
| `anon` | 990 MiB | 756 MiB | −234 MiB |
| `file_mapped` | 820 MiB | 586 MiB | −234 MiB |
| `kernel` | 157 MiB | 110 MiB | −47 MiB |
| Derived `working_set` estimate* | 1,951 MiB (1.90 GiB) | 1,440 MiB (1.41 GiB) | −511 MiB |
| iGPU VRAM (`dmem.current`) | 1,081 MiB | 420 MiB | −661 MiB (−61%) |
| CPU / GPU with Now Playing open | 109% (1 core) / 99% | 25% / 16% (`1280x720`→`1920x1080`) | −4.3× CPU / −6.1× GPU |

> **Important accounting note:** `working_set` (`anon + shmem + kernel - slab_reclaimable + file_mapped`)
> is a **derived analytical estimate**, not an exact measure of physical RAM
> occupancy. Real physical memory usage depends on kernel page-cache pressure,
> MGLRU/zram behavior, and shared folios across cgroups. Always inspect
> `memory.current`, `anon`, `file` (`file_mapped` vs unmapped cache), `kernel`,
> and `dmem` separately.

## Known limitations and non-goals

- **No forced 60 Hz:** Stock Waydroid's `hwcomposer.waydroid.so` mirrors the
  host Wayland monitor's refresh rate and has no native `fps`/`refresh`
  property. This tool does not alter host monitor settings or patch HWC.
- **No `multi_windows` mode:** Enabling `persist.waydroid.multi_windows` with
  default `suspend_action = freeze` caused container freezes (`Container: FROZEN`)
  and prevented playback resume in testing; `Full UI` remains the default.
- Freezing a session keeps memory allocated. Stop the session with
  `waydroid session stop` when you are finished listening.

## Usage

```bash
# Inspect current settings and cgroup v2 memory/VRAM breakdown (read-only)
python3 scripts/waydroid_resources.py status

# Apply recommended balanced profile (resolution + max_cached_processes=8)
python3 scripts/waydroid_resources.py apply \
  --resolution 1280x720 \
  --max-cached-processes 8

# Optionally disable the 7 curated non-essential packages (explicit opt-in)
python3 scripts/waydroid_resources.py apply \
  --disable-optional-packages

# Restore exact original values (leaves externally modified settings alone)
python3 scripts/waydroid_resources.py restore
```

Original values are stored in
`${XDG_STATE_HOME:-~/.local/state}/waydroid-apple-music/waydroid-resources.json`
on Ubuntu, or `${XDG_STATE_HOME:-~/.local/state}/waydroid-apple-music/fedora/waydroid-resources.json`
when installed via `./install-fedora.sh` (pass `--state` when invoking
`scripts/waydroid_resources.py` directly on Fedora, or use `./install-fedora.sh --uninstall`).
Original values are never overwritten on repeated `apply` runs.
