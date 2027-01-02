# Optional Per-App Wi-Fi Emulation for Apple Music

By default, Waydroid provides Android networking over a bridged Ethernet
interface (`eth0`, `TRANSPORT_ETHERNET`) with no Android Wi-Fi transport.
Apple Music for Android (`com.apple.android.music`) checks for Wi-Fi
connectivity, which can trigger an "offline" warning banner and prevent
Wi-Fi-only streaming quality or download settings from treating the connection
as Wi-Fi even when internet access is working.

`scripts/waydroid_config.py` includes an optional, reversible, distro-independent
`fake-wifi` command that enables Waydroid's built-in `persist.waydroid.fake_wifi`
mechanism **exclusively** for `com.apple.android.music`.

## Scope and guarantees

- **Built-in Waydroid mechanism only:** Uses `waydroid prop get` /
  `waydroid prop set` for `persist.waydroid.fake_wifi` (no `sudo` required, works
  identically on Ubuntu and Fedora).
- **Scoped strictly to Apple Music:** Only adds `com.apple.android.music`. It
  never applies the global `*` wildcard to other Android apps.
- **Preserves existing entries:** If `persist.waydroid.fake_wifi` already
  contains other packages (for example, `com.example.app`), they are preserved on
  both `apply` and `restore`. If you add more packages later, `restore` removes
  only `com.apple.android.music` and keeps your other entries. If you already had
  `com.apple.android.music` or `*` configured before running `apply`, `restore`
  leaves your existing setting untouched.
- **Android property limit enforced:** Rejects updates that would exceed
  Android's 91-byte `persist.*` property value limit instead of silently
  truncating the package list.
- **Decoupled from other features:** Independent of the audio HAL patch
  and resource optimizations (`scripts/waydroid_resources.py`).
- **No real network or security changes:** Does not modify `eth0`, `waydroid0`,
  DNS, VPN, routing tables, or SELinux (`Enforcing`).

## How `persist.waydroid.fake_wifi` works

In upstream Waydroid Android 13 (`waydroid/android_vendor_waydroid`,
`lineage-20` `base-patches-33`:
`packages/modules/Connectivity/0002-Fake-wifi-connection-for-select-apps.patch`
and `packages/modules/Wifi/0001-Fake-wifi-connection-for-select-apps.patch`),
Android's `FakeWifi` helper reads `persist.waydroid.fake_wifi` dynamically on
every connectivity query as a comma-separated list of package names or globs.

For matching packages/UIDs only, Waydroid reports:

- `NetworkCapabilities.hasTransport(TRANSPORT_WIFI)` → `true`
- `ConnectivityManager` active/Wi-Fi `NetworkInfo` → `TYPE_WIFI` (`"WIFI"`),
  connected, and `isActiveNetworkMetered()` → `false`
- `WifiManager` → Wi-Fi enabled and connected (`getConnectionInfo`, `getDhcpInfo`,
  `getWifiState`, `isWifiEnabled`)

Changes take effect immediately without restarting the Waydroid container. If
Apple Music is already open, restart the Apple Music app so it refreshes its
cached connectivity state.

## Streaming quality, downloads, and Lossless

Apple Music separates **Wi-Fi Streaming** quality (including **Lossless** and
**Hi-Res Lossless** ALAC) from cellular streaming quality and gates Wi-Fi-only
downloads behind Wi-Fi checks.

- With `persist.waydroid.fake_wifi=com.apple.android.music`, Apple Music sees
  `TRANSPORT_WIFI` and an unmetered connection, allowing it to leave the offline
  state and apply its **Wi-Fi Streaming** and **Downloads** preferences.
- Background WorkManager / `JobScheduler` download jobs also see
  `NOT_METERED&INTERNET&TRUSTED&VALIDATED` on `eth0`.
- Actual ALAC Lossless streaming and downloads still depend on your in-app
  Apple Music settings (**Settings → Audio Quality → Lossless Audio** for
  **Wi-Fi Streaming** and **Downloads**) and whether a given track is available
  in Lossless in Apple Music's catalog.

## Usage

Use `./install-fedora.sh --fake-wifi` on Fedora or `./install.sh --fake-wifi`
on Ubuntu. The Ubuntu `--all` flag does not enable this option.

Or manage directly on either Ubuntu or Fedora while Waydroid is running:

```bash
# Enable Wi-Fi emulation for com.apple.android.music only
python3 scripts/waydroid_config.py fake-wifi apply

# Inspect current value, matching status, and saved rollback state
python3 scripts/waydroid_config.py fake-wifi status

# Exit 0 only when Apple Music is covered (used by ./verify.sh)
python3 scripts/waydroid_config.py fake-wifi status --check

# Restore the exact pre-install value (preserving any other packages)
python3 scripts/waydroid_config.py fake-wifi restore
```

Original state is stored in
`${XDG_STATE_HOME:-~/.local/state}/waydroid-apple-music/waydroid-fake-wifi.json`
on Ubuntu, or `${XDG_STATE_HOME:-~/.local/state}/waydroid-apple-music/fedora/waydroid-fake-wifi.json`
when installed via `./install-fedora.sh` (pass `--state` when invoking
`scripts/waydroid_config.py` directly on Fedora, or use `./install-fedora.sh --uninstall`).
Original state is preserved across repeated `apply` runs so uninstall or
`fake-wifi restore` can always roll back accurately.
