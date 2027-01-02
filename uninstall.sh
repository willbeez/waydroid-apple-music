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

if ((EUID == 0)); then
    printf 'Do not run this whole uninstaller with sudo. Run ./uninstall.sh as your desktop user.\n' >&2
    exit 1
fi

if ! wam_has_ubuntu_state; then
    if wam_has_fedora_state; then
        printf 'Found Fedora install state at %s/waydroid-apple-music/fedora.\n' "$STATE_HOME" >&2
        printf 'Run ./install-fedora.sh --uninstall instead of ./uninstall.sh. Nothing was removed.\n' >&2
        exit 1
    fi
    printf 'No install state was found. Nothing was removed.\n'
    exit 0
fi

if [[ -f $STATE_DIR/waydroid-config.json && ! -f $WAYDROID_CONFIG ]]; then
    printf 'Waydroid config is missing. Nothing was removed; install state was kept.\n' >&2
    exit 1
fi
if [[ -f $STATE_DIR/wireplumber-settings.tsv ]]; then
    if ! command -v wpctl >/dev/null 2>&1 || ! wpctl settings >/dev/null 2>&1; then
        printf 'WirePlumber is not available. Nothing was removed; try again after audio starts.\n' >&2
        exit 1
    fi
fi
if [[ -f $FEATURE_DIR/hires-overlay ]] && ! command -v findmnt >/dev/null 2>&1; then
    printf 'findmnt is required to safely restore the Waydroid overlay. Nothing was removed.\n' >&2
    exit 1
fi

TEMP_DIR=$(mktemp -d)
trap 'rm -rf -- "$TEMP_DIR"' EXIT

restore_user_file() {
    wam_restore_user_file "$BACKUP_DIR" "$1" "$2"
}

restore_overlay_file() {
    local destination=$1 label=$2 expected_hash=$3 marker status current_hash
    local backup_file backup_hash_file expected_backup_hash actual_backup_hash
    marker="$BACKUP_DIR/$label.status"
    backup_file="$BACKUP_DIR/$label"
    backup_hash_file="$BACKUP_DIR/$label.backup-sha256"
    [[ -e $marker || -L $marker ]] || return 0
    if [[ -L $marker || ! -f $marker ]]; then
        printf 'Leaving overlay alone because backup marker is invalid: %s\n' "$destination"
        keep_state_dir=1
        return 0
    fi
    status=$(<"$marker")
    if [[ $status != present && $status != absent ]]; then
        printf 'Leaving overlay alone because backup marker is damaged (%s): %s\n' "$status" "$destination"
        keep_state_dir=1
        return 0
    fi
    if sudo test -L "$destination"; then
        printf 'Leaving symlinked overlay alone: %s\n' "$destination"
        keep_state_dir=1
        return 0
    fi
    if ! sudo test -f "$destination"; then
        printf 'Leaving externally removed overlay alone: %s\n' "$destination"
        keep_state_dir=1
        return 0
    fi
    current_hash=$(sha256sum "$destination" 2>/dev/null | awk '{print $1}')
    if [[ $current_hash != "$expected_hash" ]]; then
        printf 'Leaving externally changed overlay alone: %s\n' "$destination"
        keep_state_dir=1
        return 0
    fi
    if [[ $status == present ]]; then
        if [[ -L $backup_file || ! -f $backup_file ]]; then
            printf 'Leaving overlay alone because backup copy is missing or invalid: %s\n' "$destination"
            keep_state_dir=1
            return 0
        fi
        if [[ -f $backup_hash_file ]]; then
            expected_backup_hash=$(<"$backup_hash_file")
            actual_backup_hash=$(wam_sha256_file "$backup_file")
            if [[ -z $expected_backup_hash || $actual_backup_hash != "$expected_backup_hash" ]]; then
                printf 'Leaving overlay alone because backup digest does not match: %s\n' "$destination"
                keep_state_dir=1
                return 0
            fi
        fi
        sudo install -D -m "$(stat -c '%a' "$backup_file")" \
            "$backup_file" "$destination"
        rm -f -- "$marker" "$backup_file" "$backup_hash_file"
    else
        sudo rm -f -- "$destination"
        rm -f -- "$marker" "$backup_file" "$backup_hash_file"
    fi
}

stop_waydroid_for_overlay() {
    printf 'Stopping Waydroid before restoring its audio overlay...\n'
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

keep_state_dir=0
wam_disable_owned_service "$STATE_DIR"
((WAM_SERVICE_PENDING)) && keep_state_dir=1

wam_restore_fake_wifi "$PROJECT_DIR" "$STATE_DIR"
((WAM_FAKE_WIFI_PENDING)) && keep_state_dir=1

waydroid_changed=0
if [[ -f $FEATURE_DIR/hires-overlay ]]; then
    stop_waydroid_for_overlay
    overlay_root=/var/lib/waydroid/overlay/vendor
    sudo rm -f -- \
        "$overlay_root/lib/hw/audio.primary.waydroid.so.waydroid-apple-music.new" \
        "$overlay_root/lib64/hw/audio.primary.waydroid.so.waydroid-apple-music.new" \
        "$overlay_root/etc/audio_policy_configuration.xml.waydroid-apple-music.new"
    restore_overlay_file "$overlay_root/lib/hw/audio.primary.waydroid.so" overlay-lib32 \
        8dfce910cf5ab8d9c09d41931929f9c44d5d7dbfc39209bea43dc485c97aa181
    restore_overlay_file "$overlay_root/lib64/hw/audio.primary.waydroid.so" overlay-lib64 \
        1359f72b9a54a364f334f12e1c1851c78743a0865ec506cf2bfa9a1e2ab3e740
    restore_overlay_file "$overlay_root/etc/audio_policy_configuration.xml" overlay-policy \
        10c5585054a1dd3bc0aa622947f63639b9a3eff68b58a0934d58a5102fd3defa
    waydroid_changed=1
fi

if [[ -f $STATE_DIR/waydroid-config.json && -f $WAYDROID_CONFIG ]]; then
    /usr/bin/python3 "$PROJECT_DIR/scripts/waydroid_config.py" restore \
        --config "$WAYDROID_CONFIG" \
        --output "$TEMP_DIR/waydroid.cfg" \
        --state "$STATE_DIR/waydroid-config.json"
    sudo cp -- "$TEMP_DIR/waydroid.cfg" "$WAYDROID_CONFIG"
    waydroid_changed=1
fi

if ((waydroid_changed)); then
    sudo waydroid upgrade -o
fi

audio_changed=0
if [[ -f $FEATURE_DIR/pipewire-hires || -f $BACKUP_DIR/pipewire-hires.conf.status ]]; then
    restore_user_file "$PIPEWIRE_DROPIN" pipewire-hires.conf
    case "$WAM_RESTORE_RESULT" in
        restored|removed)
            rm -f -- "$FEATURE_DIR/pipewire-hires"
            audio_changed=1
            ;;
        skipped_*)
            keep_state_dir=1
            ;;
    esac
fi

if [[ -f $STATE_DIR/wireplumber-settings.tsv ]]; then
    while IFS=$'\t' read -r key previous_saved previous_value applied; do
        [[ -n $key ]] || continue
        output=$(wpctl settings "$key" 2>/dev/null || true)
        current_saved=$(sed -n 's/.*Saved: \([^)]*\).*/\1/p' <<<"$output")
        current_saved=${current_saved:-__UNSET__}
        current_value=$(sed -n 's/^Value: \([^[:space:]]*\).*/\1/p' <<<"$output")
        if [[ $current_saved != "$applied" || $current_value != "$applied" ]]; then
            printf 'Leaving user-changed WirePlumber setting alone: %s\n' "$key"
            continue
        fi
        if [[ $previous_saved == __UNSET__ ]]; then
            wpctl settings --delete "$key"
            wpctl settings "$key" "$previous_value"
        else
            wpctl settings --save "$key" "$previous_saved"
            if [[ $previous_value != "$previous_saved" ]]; then
                wpctl settings "$key" "$previous_value"
            fi
        fi
    done <"$STATE_DIR/wireplumber-settings.tsv"
fi

if ((audio_changed)); then
    systemctl --user restart pipewire.service wireplumber.service
fi

restore_user_file "$LIB_DIR/waydroid_apple_mpris.py" bridge.py
[[ $WAM_RESTORE_RESULT == skipped_* ]] && keep_state_dir=1
restore_user_file "$LIB_DIR/waydroid_adb.py" waydroid_adb.py
[[ $WAM_RESTORE_RESULT == skipped_* ]] && keep_state_dir=1
restore_user_file "$LIB_DIR/waydroid_media_artwork.dex" waydroid_media_artwork.dex
[[ $WAM_RESTORE_RESULT == skipped_* ]] && keep_state_dir=1
restore_user_file "$APP_CONFIG_DIR/bridge.env" bridge.env
[[ $WAM_RESTORE_RESULT == skipped_* ]] && keep_state_dir=1
restore_user_file "$USER_UNIT_DIR/waydroid-apple-mpris.service" service
[[ $WAM_RESTORE_RESULT == skipped_* ]] && keep_state_dir=1
if ! systemctl --user daemon-reload >/dev/null 2>&1; then
    printf 'Warning: systemctl --user daemon-reload failed.\n' >&2
    keep_state_dir=1
fi

wam_restore_service_state "$STATE_DIR"
((WAM_SERVICE_RESTORE_PENDING)) && keep_state_dir=1

wam_restore_resources "$PROJECT_DIR" "$STATE_DIR"
((WAM_RESOURCES_PENDING)) && keep_state_dir=1

if ((keep_state_dir)); then
    printf 'Removed installed services/files where safe; kept %s for unresolved backups or pending Waydroid restoration.\n' "$STATE_DIR"
else
    # Remove only known Ubuntu state files and empty directories; never delete sibling Fedora state.
    rm -f -- \
        "$STATE_DIR/installer" \
        "$STATE_DIR/service-before" \
        "$STATE_DIR/service-owned" \
        "$STATE_DIR/waydroid-config.json" \
        "$STATE_DIR/wireplumber-settings.tsv" \
        "$STATE_DIR/waydroid-fake-wifi.json" \
        "$STATE_DIR/waydroid-resources.json" \
        "$STATE_DIR/pending-fake-wifi" \
        "$STATE_DIR/pending-waydroid-resources" \
        "$FEATURE_DIR/bridge" \
        "$FEATURE_DIR/root-workaround" \
        "$FEATURE_DIR/hires-overlay" \
        "$FEATURE_DIR/pipewire-hires" \
        "$FEATURE_DIR/bluetooth-fix" \
        "$FEATURE_DIR/follow-output" \
        "$FEATURE_DIR/fake-wifi" \
        "$FEATURE_DIR/waydroid-resources"
    rmdir -- "$BACKUP_DIR" "$FEATURE_DIR" "$STATE_DIR" 2>/dev/null || true
fi
rm -rf -- "$CACHE_HOME/waydroid-apple-music"
rmdir -- "$LIB_DIR" "$APP_CONFIG_DIR" 2>/dev/null || true

if ((keep_state_dir)); then
    printf 'Removal incomplete. Re-run ./uninstall.sh after resolving pending items.\n'
else
    printf 'Removed this project and restored the settings it replaced.\n'
fi
