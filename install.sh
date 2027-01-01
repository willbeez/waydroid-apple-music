#!/usr/bin/env bash
set -Eeuo pipefail

PROJECT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=scripts/installer_common.sh
source "$PROJECT_DIR/scripts/installer_common.sh"
wam_init_user_paths
STATE_DIR="$STATE_HOME/waydroid-apple-music"
BACKUP_DIR="$STATE_DIR/backups"
FEATURE_DIR="$STATE_DIR/features"
WAYDROID_CONFIG=/var/lib/waydroid/waydroid.cfg
VENDOR_IMAGE=/var/lib/waydroid/images/vendor.img

ALL=0
ARTWORK=0
ROOT_WORKAROUND=0
FAKE_WIFI=0
HIRES=0
FORCE_VOLUME=0
BLUETOOTH_FIX=0
FOLLOW_OUTPUT=0
AUDIO_WATCHDOG=0
RESOURCE_RESOLUTION=
RESOURCE_MAX_CACHED=
DISABLE_OPTIONAL_PACKAGES=0

if ((EUID == 0)); then
    printf 'Do not run this whole installer with sudo. Run ./install.sh as your desktop user.\n' >&2
    exit 1
fi

if wam_has_fedora_state; then
    printf 'Fedora install state exists at %s/waydroid-apple-music/fedora.\n' "$STATE_HOME" >&2
    printf 'Run ./install-fedora.sh --uninstall first before running ./install.sh.\n' >&2
    exit 1
fi

usage() {
    cat <<'EOF'
Usage: ./install.sh [--all] [--fake-wifi] [--resolution <spec>] [--max-cached-processes <system|8|4>] [--disable-optional-packages]

With no flag, the installer asks before each optional change.
--all turns on the standard desktop/audio features (Wi-Fi emulation and
resource optimizations remain opt-in via their own flags or interactive
prompts).
EOF
}

while (($#)); do
    case "$1" in
        --all) ALL=1 ;;
        --fake-wifi) FAKE_WIFI=1 ;;
        --resolution)
            shift
            [[ $# -gt 0 ]] || { printf 'Missing value for --resolution\n' >&2; exit 2; }
            RESOURCE_RESOLUTION=$1
            ;;
        --max-cached-processes)
            shift
            [[ $# -gt 0 ]] || { printf 'Missing value for --max-cached-processes\n' >&2; exit 2; }
            RESOURCE_MAX_CACHED=$1
            ;;
        --disable-optional-packages) DISABLE_OPTIONAL_PACKAGES=1 ;;
        -h|--help) usage; exit 0 ;;
        *) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

ask() {
    local prompt=$1 default=$2 reply
    if [[ ! -t 0 ]]; then
        printf 'Run this installer in a terminal, or use --all.\n' >&2
        exit 2
    fi
    if [[ $default == yes ]]; then
        read -r -p "$prompt [Y/n] " reply || true
        reply=${reply:-y}
    else
        read -r -p "$prompt [y/N] " reply || true
        reply=${reply:-n}
    fi
    [[ $reply == [Yy] || $reply == [Yy][Ee][Ss] ]]
}

if ((ALL)); then
    ARTWORK=1
    ROOT_WORKAROUND=1
    HIRES=1
    FORCE_VOLUME=1
    BLUETOOTH_FIX=1
    FOLLOW_OUTPUT=1
    AUDIO_WATCHDOG=1
else
    ask "Look up album artwork with MusicBrainz and Cover Art Archive?" no && ARTWORK=1
    ask "Apply the tested release-keys workaround for Apple's rooted-device warning?" no && ROOT_WORKAROUND=1
    if (( ! FAKE_WIFI )) && ask "Enable Waydroid Wi-Fi emulation (persist.waydroid.fake_wifi) for Apple Music only?" no; then
        FAKE_WIFI=1
    fi
    ask "Install the experimental 32-bit/192 kHz Waydroid audio path?" no && HIRES=1
    ask "Disable Waydroid's safe-volume cap and keep Android music at 15/15?" no && FORCE_VOLUME=1
    ask "Stop automatic Bluetooth phone-call mode for the whole Linux session?" no && BLUETOOTH_FIX=1
    ask "Make movable Linux audio streams follow the current output device?" no && FOLLOW_OUTPUT=1
    ask "Restart Waydroid automatically if its output stream disappears?" no && AUDIO_WATCHDOG=1
    if [[ -z $RESOURCE_RESOLUTION ]] && ask "Set a lower Waydroid logical resolution to reduce GPU/VRAM load?" no; then
        printf 'Enter resolution (system, 1280x720, 1600x900, 1920x1080, or <W>x<H>) [1280x720]: '
        read -r RESOURCE_RESOLUTION || true
        RESOURCE_RESOLUTION=${RESOURCE_RESOLUTION:-1280x720}
    fi
    if [[ -z $RESOURCE_MAX_CACHED ]] && ask "Limit Android 13 max_cached_processes to reduce cached app RAM?" no; then
        printf 'Choose limit (system, 8 recommended, or 4 aggressive) [8]: '
        read -r RESOURCE_MAX_CACHED || true
        RESOURCE_MAX_CACHED=${RESOURCE_MAX_CACHED:-8}
    fi
    if (( ! DISABLE_OPTIONAL_PACKAGES )) && ask "Disable 7 curated non-essential Android packages (leaves GMS/GSF/Play Store untouched)?" no; then
        DISABLE_OPTIONAL_PACKAGES=1
    fi
fi

if ! command -v waydroid >/dev/null 2>&1; then
    printf 'Waydroid is not installed. Install it first: https://docs.waydro.id/usage/install-on-desktops\n' >&2
    exit 1
fi

wam_validate_resource_flags "$PROJECT_DIR" "$RESOURCE_RESOLUTION" "$RESOURCE_MAX_CACHED"

packages=()
command -v adb >/dev/null 2>&1 || packages+=(adb)
if ((BLUETOOTH_FIX || FOLLOW_OUTPUT)); then
    command -v wpctl >/dev/null 2>&1 || packages+=(wireplumber)
fi
if ((AUDIO_WATCHDOG)); then
    command -v pw-mon >/dev/null 2>&1 || packages+=(pipewire-bin)
fi
if ((HIRES)); then
    command -v debugfs >/dev/null 2>&1 || packages+=(e2fsprogs)
    command -v findmnt >/dev/null 2>&1 || packages+=(util-linux)
fi
if ! /usr/bin/python3 -c 'import dbus; from gi.repository import GLib' >/dev/null 2>&1; then
    packages+=(python3-dbus python3-gi)
fi

if ((${#packages[@]})); then
    if ! command -v apt-get >/dev/null 2>&1; then
        printf 'Missing commands or Python packages. Install: %s\n' "${packages[*]}" >&2
        exit 1
    fi
    if ((ALL)) || ask "Install the missing Ubuntu packages (${packages[*]})?" yes; then
        sudo apt-get install -y "${packages[@]}"
    else
        printf 'Cannot continue without: %s\n' "${packages[*]}" >&2
        exit 1
    fi
fi

if ((BLUETOOTH_FIX || FOLLOW_OUTPUT)); then
    wp_keys=()
    ((BLUETOOTH_FIX)) && wp_keys+=(bluetooth.autoswitch-to-headset-profile)
    if ((FOLLOW_OUTPUT)); then
        wp_keys+=(linking.follow-default-target linking.allow-moving-streams)
    fi
    for key in "${wp_keys[@]}"; do
        if ! wpctl settings "$key" >/dev/null 2>&1; then
            printf 'WirePlumber 0.5 with the %s setting is required. Project files were not installed.\n' "$key" >&2
            exit 1
        fi
    done
fi

ADB_PATH=$(command -v adb)
mkdir -p "$LIB_DIR" "$APP_CONFIG_DIR" "$USER_UNIT_DIR" "$FEATURE_DIR"
wam_ensure_private_dir "$STATE_DIR"
wam_ensure_private_dir "$BACKUP_DIR"
printf 'ubuntu\n' >"$STATE_DIR/installer"
TEMP_DIR=$(mktemp -d)
trap 'rm -rf -- "$TEMP_DIR"' EXIT

if ((HIRES)); then
    if [[ ! -f $VENDOR_IMAGE ]]; then
        printf 'Waydroid vendor image not found: %s\n' "$VENDOR_IMAGE" >&2
        exit 1
    fi
    if ! /usr/bin/python3 "$PROJECT_DIR/scripts/patch_waydroid_hires.py" \
        --vendor-image "$VENDOR_IMAGE" \
        --output "$TEMP_DIR/hires"; then
        if [[ -e $FEATURE_DIR/hires-overlay ]]; then
            printf '\nThe Waydroid image no longer matches the installed high-rate overlay.\n' >&2
            printf 'Run ./uninstall.sh before starting Waydroid. This avoids loading a stale audio overlay.\n' >&2
        fi
        exit 1
    fi
fi

backup_user_file() {
    wam_backup_user_file "$BACKUP_DIR" "$1" "$2"
}

record_installed_hash() {
    wam_record_installed_hash "$BACKUP_DIR" "$1" "$2"
}

backup_overlay_file() {
    local destination=$1 label=$2 marker
    marker="$BACKUP_DIR/$label.status"
    [[ -e $marker ]] && return
    if sudo test -L "$destination"; then
        printf 'Refusing symlinked Waydroid overlay path: %s\n' "$destination" >&2
        exit 1
    fi
    if sudo test -f "$destination"; then
        sudo cp --preserve=mode,timestamps -- "$destination" "$BACKUP_DIR/$label"
        sudo chown "$(id -u):$(id -g)" "$BACKUP_DIR/$label"
        wam_sha256_file "$BACKUP_DIR/$label" >"$BACKUP_DIR/$label.backup-sha256"
        printf 'present\n' >"$marker"
    else
        printf 'absent\n' >"$marker"
    fi
}

save_wp_setting() {
    local key=$1 applied=$2 output previous_saved previous_value settings_file
    settings_file="$STATE_DIR/wireplumber-settings.tsv"
    if ! grep -Fq -- "$key"$'\t' "$settings_file" 2>/dev/null; then
        output=$(wpctl settings "$key")
        previous_saved=$(sed -n 's/.*Saved: \([^)]*\).*/\1/p' <<<"$output")
        previous_saved=${previous_saved:-__UNSET__}
        previous_value=$(sed -n 's/^Value: \([^[:space:]]*\).*/\1/p' <<<"$output")
        if [[ -z $previous_value ]]; then
            printf 'Could not read WirePlumber setting: %s\n' "$key" >&2
            exit 1
        fi
        printf '%s\t%s\t%s\t%s\n' \
            "$key" "$previous_saved" "$previous_value" "$applied" \
            >>"$settings_file"
    fi
    wpctl settings --save "$key" "$applied"
}

stop_waydroid_for_overlay() {
    printf 'Stopping Waydroid before changing its audio overlay...\n'
    waydroid session stop >/dev/null 2>&1 || true
    for _ in {1..40}; do
        if ! waydroid_rootfs_mounted; then
            return
        fi
        sleep 0.25
    done
    sudo systemctl stop waydroid-container.service
    if waydroid_rootfs_mounted; then
        printf 'Waydroid rootfs is still mounted. The overlay was not changed.\n' >&2
        exit 1
    fi
}

waydroid_rootfs_mounted() {
    findmnt -rn -o TARGET | awk '
        $0 == "/var/lib/waydroid/rootfs" ||
        index($0, "/var/lib/waydroid/rootfs/") == 1 { found = 1 }
        END { exit !found }
    '
}

install_managed_component() {
    local source=$1 dest=$2 label=$3 mode=$4
    wam_install_user_file_respecting_edits "$BACKUP_DIR" "$source" "$dest" "$label" "$mode"
    if ((WAM_FILE_PRESERVED)); then
        if [[ ! -f $dest ]] || [[ $(wam_sha256_file "$dest") != "$(wam_sha256_file "$source")" ]]; then
            printf 'WARN: preserved user-modified component differs from this version and may be incompatible: %s\n' "$dest" >&2
            preserved_incompatible_components+=("$dest")
        fi
    fi
}

wam_capture_service_state "$STATE_DIR"

preserved_incompatible_components=()
install_managed_component "$PROJECT_DIR/src/waydroid_apple_mpris.py" "$LIB_DIR/waydroid_apple_mpris.py" bridge.py 0755
install_managed_component "$PROJECT_DIR/scripts/waydroid_adb.py" "$LIB_DIR/waydroid_adb.py" waydroid_adb.py 0644
install_managed_component "$PROJECT_DIR/src/waydroid_media_artwork.dex" "$LIB_DIR/waydroid_media_artwork.dex" waydroid_media_artwork.dex 0644
install_managed_component "$PROJECT_DIR/systemd/waydroid-apple-mpris.service" "$USER_UNIT_DIR/waydroid-apple-mpris.service" service 0644

wam_write_bridge_env "$TEMP_DIR/bridge.env" "$ARTWORK" "$FORCE_VOLUME" "$AUDIO_WATCHDOG" "$ADB_PATH"
wam_install_user_file_respecting_edits "$BACKUP_DIR" "$TEMP_DIR/bridge.env" "$APP_CONFIG_DIR/bridge.env" bridge.env 0600
if ((WAM_FILE_PRESERVED)) && [[ -f $APP_CONFIG_DIR/bridge.env ]]; then
    if ! grep -q "^WAYDROID_APPLE_MPRIS_CATALOG_ARTWORK=${ARTWORK}$" "$APP_CONFIG_DIR/bridge.env"; then
        printf 'WARN: preserved %s keeps a different WAYDROID_APPLE_MPRIS_CATALOG_ARTWORK setting than requested (%s).\n' \
            "$APP_CONFIG_DIR/bridge.env" "$ARTWORK" >&2
    fi
    if ! grep -q "^WAYDROID_APPLE_MPRIS_FORCE_VOLUME=${FORCE_VOLUME}$" "$APP_CONFIG_DIR/bridge.env"; then
        printf 'WARN: preserved %s keeps a different WAYDROID_APPLE_MPRIS_FORCE_VOLUME setting than requested (%s).\n' \
            "$APP_CONFIG_DIR/bridge.env" "$FORCE_VOLUME" >&2
    fi
    if ! grep -q "^WAYDROID_APPLE_MPRIS_AUDIO_WATCHDOG=${AUDIO_WATCHDOG}$" "$APP_CONFIG_DIR/bridge.env"; then
        printf 'WARN: preserved %s keeps a different WAYDROID_APPLE_MPRIS_AUDIO_WATCHDOG setting than requested (%s).\n' \
            "$APP_CONFIG_DIR/bridge.env" "$AUDIO_WATCHDOG" >&2
    fi
fi
touch "$FEATURE_DIR/bridge"

waydroid_changed=0
config_args=()
if ((ROOT_WORKAROUND)); then
    config_args+=(--root-workaround)
fi
if ((HIRES)); then
    config_args+=(--hires)
fi

if ((${#config_args[@]})); then
    if [[ ! -f $WAYDROID_CONFIG ]]; then
        printf 'Waydroid config not found: %s\n' "$WAYDROID_CONFIG" >&2
        exit 1
    fi
    /usr/bin/python3 "$PROJECT_DIR/scripts/waydroid_config.py" apply \
        --config "$WAYDROID_CONFIG" \
        --output "$TEMP_DIR/waydroid.cfg" \
        --state "$STATE_DIR/waydroid-config.json" \
        "${config_args[@]}"
    sudo cp -- "$TEMP_DIR/waydroid.cfg" "$WAYDROID_CONFIG"
    if ((ROOT_WORKAROUND)); then
        touch "$FEATURE_DIR/root-workaround"
    fi
    waydroid_changed=1
fi

if ((HIRES)); then
    stop_waydroid_for_overlay
    overlay_root=/var/lib/waydroid/overlay/vendor
    overlay32="$overlay_root/lib/hw/audio.primary.waydroid.so"
    overlay64="$overlay_root/lib64/hw/audio.primary.waydroid.so"
    overlay_policy="$overlay_root/etc/audio_policy_configuration.xml"
    backup_overlay_file "$overlay32" overlay-lib32
    backup_overlay_file "$overlay64" overlay-lib64
    backup_overlay_file "$overlay_policy" overlay-policy
    touch "$FEATURE_DIR/hires-overlay"

    # Verify staged fixed-192 hashes before invoking privileged installs.
    if [[ $(wam_sha256_file "$TEMP_DIR/hires/vendor/lib/hw/audio.primary.waydroid.so") != 8dfce910cf5ab8d9c09d41931929f9c44d5d7dbfc39209bea43dc485c97aa181 || \
          $(wam_sha256_file "$TEMP_DIR/hires/vendor/lib64/hw/audio.primary.waydroid.so") != 1359f72b9a54a364f334f12e1c1851c78743a0865ec506cf2bfa9a1e2ab3e740 || \
          $(wam_sha256_file "$TEMP_DIR/hires/vendor/etc/audio_policy_configuration.xml") != 10c5585054a1dd3bc0aa622947f63639b9a3eff68b58a0934d58a5102fd3defa ]]; then
        printf 'Staged high-rate overlay checksum verification failed; refusing privileged copy.\n' >&2
        exit 1
    fi

    # Stage each file beside its destination. The final renames are atomic, so
    # an interrupted copy cannot leave a truncated audio HAL in the overlay.
    sudo install -D -m 0644 \
        "$TEMP_DIR/hires/vendor/lib/hw/audio.primary.waydroid.so" \
        "$overlay32.waydroid-apple-music.new"
    sudo install -D -m 0644 \
        "$TEMP_DIR/hires/vendor/lib64/hw/audio.primary.waydroid.so" \
        "$overlay64.waydroid-apple-music.new"
    sudo install -D -m 0644 \
        "$TEMP_DIR/hires/vendor/etc/audio_policy_configuration.xml" \
        "$overlay_policy.waydroid-apple-music.new"
    sudo mv -f -- "$overlay32.waydroid-apple-music.new" "$overlay32"
    sudo mv -f -- "$overlay64.waydroid-apple-music.new" "$overlay64"
    sudo mv -f -- "$overlay_policy.waydroid-apple-music.new" "$overlay_policy"
    backup_user_file "$PIPEWIRE_DROPIN" pipewire-hires.conf
    record_installed_hash \
        "$PROJECT_DIR/config/10-waydroid-shared-hires.conf" pipewire-hires.conf
    touch "$FEATURE_DIR/pipewire-hires"
    install -D -m 0644 \
        "$PROJECT_DIR/config/10-waydroid-shared-hires.conf" \
        "$PIPEWIRE_DROPIN"
    waydroid_changed=1
fi

if ((waydroid_changed)); then
    sudo waydroid upgrade -o
fi

if ((HIRES)); then
    systemctl --user restart pipewire.service wireplumber.service
fi

if ((BLUETOOTH_FIX)); then
    save_wp_setting bluetooth.autoswitch-to-headset-profile false
    touch "$FEATURE_DIR/bluetooth-fix"
fi
if ((FOLLOW_OUTPUT)); then
    save_wp_setting linking.follow-default-target true
    save_wp_setting linking.allow-moving-streams true
    touch "$FEATURE_DIR/follow-output"
fi

optional_failed=0
optional_deferred=0
if ((FAKE_WIFI)); then
    if ! wam_apply_fake_wifi "$PROJECT_DIR" "$STATE_DIR" "$FEATURE_DIR"; then
        optional_failed=1
    fi
    ((WAM_FAKE_WIFI_DEFERRED)) && optional_deferred=1
fi

resource_args=()
[[ -n $RESOURCE_RESOLUTION ]] && resource_args+=(--resolution "$RESOURCE_RESOLUTION")
[[ -n $RESOURCE_MAX_CACHED ]] && resource_args+=(--max-cached-processes "$RESOURCE_MAX_CACHED")
((DISABLE_OPTIONAL_PACKAGES)) && resource_args+=(--disable-optional-packages)

if ((${#resource_args[@]})); then
    if ! wam_apply_resources "$PROJECT_DIR" "$STATE_DIR" "$FEATURE_DIR" "$ADB_PATH" "${resource_args[@]}"; then
        optional_failed=1
    fi
    ((WAM_RESOURCES_DEFERRED)) && optional_deferred=1
fi

systemctl --user daemon-reload
if systemctl --user is-active --quiet waydroid-apple-mpris.service 2>/dev/null; then
    systemctl --user enable waydroid-apple-mpris.service >/dev/null
    systemctl --user restart waydroid-apple-mpris.service
else
    systemctl --user enable --now waydroid-apple-mpris.service
fi

if ((optional_failed)); then
    printf '\nInstall incomplete: one or more optional Waydroid integration steps failed (see ERROR above).\n' >&2
    exit 1
fi

if ((${#preserved_incompatible_components[@]})); then
    printf '\nUpgrade incomplete: preserved user-modified component(s) differ from this version and may be incompatible:\n' >&2
    for comp in "${preserved_incompatible_components[@]}"; do
        printf '  %s\n' "$comp" >&2
    done
    printf 'Back up or remove those file(s) and re-run ./install.sh to complete the upgrade.\n' >&2
    exit 1
fi

if ((optional_deferred)); then
    printf '\nInstalled with deferred live Waydroid steps (see above).\n'
else
    printf '\nInstalled. Start Apple Music in Waydroid and accept the one-time ADB prompt.\n'
fi
printf 'Run ./verify.sh to check the setup. Run ./uninstall.sh to undo it.\n'
