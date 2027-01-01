# Fedora installation and recovery

Use a Wayland desktop with a working systemd user session. Keep SELinux
enforcing. Start with a working [Waydroid installation](https://docs.waydro.id/usage/install-on-desktops)
and check playback in Apple Music before changing audio settings.

## Packages

Run `./install-fedora.sh` as your desktop user. The installer checks Fedora
and `dnf`, lists missing dependencies and asks before installing them with
`sudo`. You still need to initialize Waydroid yourself.

| Purpose | Fedora packages |
| --- | --- |
| Android and the desktop bridge | `waydroid`, `android-tools`, `python3-dbus`, `python3-gobject-base` |
| Audio overlay inspection and switching | `e2fsprogs` for `debugfs`, `util-linux-core` for `findmnt` |
| Additional diagnostics | `pipewire-utils`, `pulseaudio-utils`, `libselinux-utils` |

## Install and switch modes

Run one command at a time from the repository root. Save work in Android
first. An audio switch can stop the session and restart the container.

```bash
./install-fedora.sh                     # First install uses stock audio
./install-fedora.sh --mode pcm32-48     # Supported vendor image only
./install-fedora.sh --mode stock        # Remove the managed audio overlay
```

Omitting `--mode` on update reuses the saved mode. Pass `--artwork` again
if you want catalog lookup in a regenerated configuration. Local artwork
works independently. Fedora leaves the notification fallback, automatic
recovery, forced volume and global WirePlumber routing changes off by default.

For an explicitly fixed 192 kHz graph, use
`./install-fedora.sh --mode fixed-192 --accept-fixed-192`. This restarts
the user's PipeWire and WirePlumber services and affects **every application**
on that graph. Other rates may be resampled. Interactive confirmation is
available if you omit `--accept-fixed-192`. The `--yes` option can approve
dependency installation and audio service restarts, but cannot acknowledge
the 192 kHz warning. `--no-restart` controls the Waydroid container restart
only. See [audio compatibility and recovery](audio.md) before switching.

## Verify and troubleshoot

Start Waydroid, play a track, then run `./install-fedora.sh --verify`.
Verification can initiate a local ADB connection. It reports failures and
prints `INCOMPLETE` (exit 3) when checks remain pending without other failures.
Read the messages even when the command succeeds.

- **No media controls** — Check the Android debugging prompt and
  `systemctl --user status waydroid-apple-mpris.service`. If multiple Android
  players are active, select Apple Music and resume playback in the app.
- **Deferred settings** — Start Waydroid, approve ADB and repeat the printed
  command for [Wi-Fi emulation](fake-wifi.md) or [resource settings](resources.md).
- **Pending restart** — Rerun the installer after resolving the reported
  service error. Recheck the unit and the actual audio mode.
- **Protected journal** — Run `sudo /usr/bin/python3 scripts/waydroid_audio.py status`
  to inspect the root-owned transaction. A visible overlay alone cannot
  establish ownership. For an interrupted transaction follow the
  [recovery table](audio.md#shared-status-classifications-and-recovery-actions).
- **SELinux** — An unreadable audit log leaves the check inconclusive.
  Inspect recent AVCs with `sudo ausearch -m avc -ts recent` if available.
  Keep enforcement enabled.

## Audio hangs after standby

On the tested Android 13 x86_64 image the audio service runs as a 32-bit
process. Some Bionic mutexes store the owning thread ID in 16 bits. When
container thread IDs exceed 65,535, a new audio thread can fail to unlock a
mutex on resume. AudioFlinger can then report both `Standby: yes` and
`Blocked in write: yes`. This was reproduced with stock audio and PCM32/48.

Both verifiers read the **container's** effective `kernel.pid_max` through
authorized ADB. A high limit signals exposure, not proof of a hang. A stopped
or unreachable container leaves this check incomplete. Save any work and
restart the container to recover temporarily. See
[Waydroid PR #2485](https://github.com/waydroid/waydroid/pull/2485) for the
proposed container-only fix. These installers leave LXC and host PID settings
alone.

## Remove

Run `./install-fedora.sh --uninstall`. Keep Waydroid available to restore
live settings. The uninstaller handles owned audio first, then optional
settings and desktop files. It retains unresolved backups when it encounters
edits or missing ownership information. Inspect the reported paths before
retrying. Installed RPMs, Android images and app data stay in place.
