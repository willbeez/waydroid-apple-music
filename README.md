# Apple Music on Waydroid

Play music in the Android app and control it from your Linux desktop.
See the current track and its cover, use your keyboard's media keys, or
drag the seek bar in a compatible player widget. Apple Music can stay in
the background.

The desktop bridge works with stock Waydroid audio. Covers come from the
local Android media session by default. You can try other audio formats,
reduce Waydroid's resource use or enable per-app Wi-Fi emulation separately.

[Quick start](#quick-start) · [Update or remove](#update-or-remove) ·
[Audio modes](#audio-modes) · [Troubleshooting](#troubleshooting) ·
[Contributing](#contributing)

## Quick start

You'll need Fedora Workstation or Ubuntu with a Wayland desktop, systemd
user services, PipeWire, WirePlumber and Git. GNOME is the tested desktop.
Other MPRIS clients may expose different controls.

1. Set up [Waydroid](https://docs.waydro.id/usage/install-on-desktops) with
   Google Apps. Install Apple Music from Google Play, sign in with your own
   subscription and play a track. The reference image runs Android 13 x86_64.
2. Open a terminal as your **regular desktop user**. Run the commands for
   your distribution. The installer uses `sudo` for system changes such as
   installing missing ADB or Python D-Bus and GLib packages.
3. Open Apple Music again and approve the Android debugging prompt for
   your trusted Linux account. ADB grants broad access to the container.
   Start playback and look for Apple Music in your desktop media controls.

### Fedora

```bash
git clone https://github.com/willbeez/waydroid-apple-music.git
cd waydroid-apple-music
./install-fedora.sh
```

The first install uses stock audio. Keep SELinux enforcing. After starting
playback, run `./install-fedora.sh --verify`. See the [Fedora guide](docs/fedora.md)
for packages, mode switching and recovery.

### Ubuntu

```bash
git clone https://github.com/willbeez/waydroid-apple-music.git
cd waydroid-apple-music
./install.sh
```

For a first install, answer **no** to all optional changes. This installs
the bridge with local covers and leaves audio settings alone. The artwork
prompt is for online lookup. Run `./verify.sh` after starting playback.
For session-only metadata, disable the Ubuntu notification fallback as
described under [Privacy and controls](#privacy-and-controls).

## Update or remove

Keep the checkout. Run these commands from its root, using the same
installer and desktop account throughout.

| Task | Fedora | Ubuntu |
| --- | --- | --- |
| Update this project | `git pull --ff-only`, then `./install-fedora.sh` | `git pull --ff-only`, then `./install.sh` |
| Check the setup | `./install-fedora.sh --verify` | `./verify.sh` |
| Remove the integration | `./install-fedora.sh --uninstall` | `./uninstall.sh` |

Repeat any desired optional flags or choices on update. Fedora remembers
the audio mode. Leave Waydroid running for settings that require Android.
Removal keeps Waydroid, Apple Music, app data and installed system packages.

**Before a Waydroid image update**, return Fedora to stock with
`./install-fedora.sh --mode stock`. On Ubuntu, uninstall the high-rate
setup with `./uninstall.sh`. Check the new image before reapplying an
overlay. Apple Music itself can be updated through Google Play.

## How it works

The installers share file backup, service and settings helpers. A Python
systemd user service connects to Waydroid over local ADB and publishes
`org.mpris.MediaPlayer2.WaydroidAppleMusic` on the session bus. The
resolver checks Waydroid's address and refuses ambiguous targets. Media
commands and metadata use the selected device. Audio goes directly from
Waydroid to the Linux audio stack, independently of the bridge.

### Audio modes

| Fedora `--mode` | Waydroid output on the tested image | Shared PipeWire clock |
| --- | --- | --- |
| `stock` | Original HAL, PCM16 at 48 kHz | Unchanged |
| `pcm32-48` | PCM32 at 48 kHz | Unchanged |
| `fixed-192` | PCM32 at 192 kHz | Forced to 192 kHz for the entire user session |

Start with `stock`. For a wider transport on a supported build, try
`./install-fedora.sh --mode pcm32-48`. A synthetic signal retained detail
below 16 bits at a PipeWire capture point. **Apple Music 7.1.0 still opened
a 16-bit AudioTrack at 44.1 or 48 kHz** on that route. Mixing, gain and
resampling can change samples. These measurements establish neither
24-bit Apple Music output nor bit-perfect playback.

`./install-fedora.sh --mode fixed-192` requires confirmation. Its PipeWire
drop-in affects **all applications on the shared graph**, can resample
other streams and requires an audio service restart. Ubuntu offers this
legacy high-rate path interactively. The three-mode selector is Fedora-only.

Both overlay modes require exact matches for the two local HAL libraries
and audio policy file. No Waydroid binaries are distributed. See
[audio profiles, measurements and recovery](docs/audio.md) for supported
hashes, the synthetic probe and update checks.

### Installer options

Run `./install-fedora.sh --help` or `./install.sh --help` for the full list.
Both accept the following options independently.

| Option | When to use it |
| --- | --- |
| `--fake-wifi` | Apple Music treats Ethernet as offline or restricts downloads. [Wi-Fi emulation](docs/fake-wifi.md) can make a metered connection appear unmetered to the app. |
| `--resolution 1280x720` | Reduce logical display size. Wayland scaling still applies. |
| `--max-cached-processes 8` | Limit cached Android processes. Also accepts `4` or `system`. |
| `--disable-optional-packages` | Disable up to seven Android packages. Review the [package list and resource trade-offs](docs/resources.md) first. |

For example, run `./install-fedora.sh --resolution 1280x720 --max-cached-processes 8`
or `./install.sh --fake-wifi`. If a setting is deferred, start Waydroid
and repeat the command printed by the installer.

Ubuntu also offers output following and Bluetooth profile settings that
affect the whole desktop, an automatic Waydroid restart watchdog, and a
build-property workaround for older rooted-device warnings. **Treat
`./install.sh --all` with care.** It enables those options, online artwork,
192 kHz audio and forced 15/15 Android volume, bypassing the safe-volume
cap. Lower the output volume first. Removal cannot restore the previous
Android volume or cap. Wi-Fi and resource changes still require explicit flags.

### Privacy and controls

The bridge reads Android media sessions and updates position locally between
polls. A bundled DEX helper runs on demand via ADB to read artwork, duration
and track identity and to seek in the matching Apple Music session. It
requires no APK installation or persistent Android service. The bridge
checks the transferred DEX against its installed copy. It publishes local
covers from a private cache under `$XDG_CACHE_HOME/waydroid-apple-music/session-artwork`
(default `~/.cache` as the cache root, up to 200 files and 20 MiB).

Edit `~/.config/waydroid-apple-music/bridge.env` (or the equivalent under
`$XDG_CONFIG_HOME`) and run `systemctl --user restart waydroid-apple-mpris.service`.

- `WAYDROID_APPLE_MPRIS_LOCAL_ARTWORK=0` disables local covers. The helper
  can still supply metadata and seeking.
- `WAYDROID_APPLE_MPRIS_NOTIFICATION_FALLBACK=0` prevents broad, unredacted
  notification reads. This is the Fedora default. Ubuntu enables fallback
  when session metadata is incomplete.
- `WAYDROID_APPLE_MPRIS_CATALOG_ARTWORK=1` enables external lookup, also
  available via Fedora's `--artwork` or the Ubuntu prompt. This sends title,
  artist and album to MusicBrainz and retrieves covers from the Cover Art
  Archive. Review the [service terms](THIRD_PARTY.md) before enabling it.

### State and rollback

Keep the backups under `~/.local/state/waydroid-apple-music` (or
`$XDG_STATE_HOME/waydroid-apple-music`). Fedora uses the `fedora/` subdirectory
and a separate root-owned audio journal in `/var/lib/waydroid-apple-music/`.
The installers guard against mixing their state. Changed files can prevent
a complete upgrade or removal. Inspect reported conflicts and keep the
saved state until recovery finishes. The Fedora audio manager refuses
unknown or conflicting overlays and never automatically patches a new image.

### Troubleshooting

- **Missing player or stale controls** — Start playback in the Android app,
  check ADB approval and run the verifier. Inspect the bridge with
  `journalctl --user -u waydroid-apple-mpris.service -n 50`.
- **Missing cover or seek bar** — Client support, session metadata and
  Android's internal APIs vary. Seeking requires a matching track and a
  session that supports it. The bridge confirms seeks against playback
  state before announcing them over MPRIS.
- **Silence after a pause** — A [32-bit Bionic thread ID limit](docs/fedora.md#audio-hangs-after-standby)
  can stall the audio service even on stock audio. Both verifiers check
  the container's PID limit. See [Waydroid PR #2485](https://github.com/waydroid/waydroid/pull/2485)
  for the proposed upstream fix.

### Contributing

Run these checks from the repository root with Python 3, D-Bus and GLib
bindings, Bash and ShellCheck. A JDK and `dbus-run-session` enable additional
tests. Tests that inspect a local Waydroid vendor image require read access.

```bash
/usr/bin/python3 -m compileall -q src scripts tests tools
/usr/bin/python3 -m unittest discover -s tests -v
for script in scripts/*.sh ./*.sh; do bash -n "$script" || exit 1; done
shellcheck -x scripts/*.sh ./*.sh
git diff --check
```

The [Java source](src/android/MediaSessionArtworkHelper.java) and prebuilt
DEX ship together. To reproduce it, point `ANDROID_SDK_ROOT` at an SDK with
Android 33 and Build Tools 33.0.1. Use JDK 21 (Java 11 target) and run
`scripts/build_artwork_dex.sh --check`. Omit `--check` to rebuild after
a source change. Users installing the bridge need no Android SDK.

Include a regression test with fixes. For device reports, name the distro,
image, audio mode and steps to reproduce. Remove personal data from logs.
Live coverage has focused on Fedora. A complete Ubuntu desktop run and a
real Waydroid OTA upgrade remain unverified.

[MIT license](LICENSE) · [Third-party software](THIRD_PARTY.md).
This independent project is unaffiliated with Apple or Waydroid. Apple and
Apple Music are trademarks of Apple Inc.
