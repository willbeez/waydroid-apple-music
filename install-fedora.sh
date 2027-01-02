#!/usr/bin/env bash
set -Eeuo pipefail

PROJECT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=scripts/installer_common.sh
source "$PROJECT_DIR/scripts/installer_common.sh"
wam_init_user_paths

STATE_DIR="$STATE_HOME/waydroid-apple-music/fedora"
BACKUP_DIR="$STATE_DIR/backups"
FEATURE_DIR="$STATE_DIR/features"
MODE_FILE="$STATE_DIR/mode"

OS_RELEASE_FILE=${WAM_OS_RELEASE:-/etc/os-release}
PYTHON_BIN=${WAM_PYTHON:-/usr/bin/python3}
WAYDROID_CONFIG=${WAM_WAYDROID_CONFIG:-/var/lib/waydroid/waydroid.cfg}
VENDOR_IMAGE=${WAM_VENDOR_IMAGE:-/var/lib/waydroid/images/vendor.img}

ACTION=install
REQUESTED_MODE=
ACCEPT_FIXED_192=0
NO_RESTART=0
ASSUME_YES=0
ARTWORK=0
FAKE_WIFI=0
RESOURCE_RESOLUTION=
RESOURCE_MAX_CACHED=
DISABLE_OPTIONAL_PACKAGES=0
TEMP_DIR=
MISSING_PACKAGES=()

if ((EUID == 0)); then
    printf 'Do not run this installer with sudo. Run ./install-fedora.sh as your desktop user.\n' >&2
    exit 1
fi

usage() {
    cat <<'EOF'
Usage: ./install-fedora.sh [OPTIONS]

Actions (default: install or update):
  --verify                         Verify the Fedora installation (diagnostic; no config writes,
                                   may initiate local ADB connect while Waydroid is running)
  --uninstall                      Restore audio and remove installed user files

Audio mode (first install defaults to stock; repeat preserves current mode):
  --mode <stock|pcm32-48|fixed-192>
  --accept-fixed-192               Acknowledge the shared 192 kHz PipeWire graph
                                   warning when selecting --mode fixed-192
  --no-restart                     Do not restart waydroid-container on audio switch

Optional integrations (all off by default):
  --artwork                        Enable MusicBrainz/Cover Art Archive artwork lookup
  --fake-wifi                      Enable per-app Waydroid Wi-Fi emulation for Apple Music
  --resolution <spec>              Set logical Waydroid resolution (system, 1280x720,
                                   1600x900, 1920x1080, or <W>x<H>)
  --max-cached-processes <val>     Set Android 13 max_cached_processes (system, 8, or 4)
  --disable-optional-packages      Disable 7 curated non-essential Android packages
                                   (leaves GMS, GSF, and Play Store untouched)
  -y, --yes                        Confirm missing dnf packages and consented audio restarts
  -h, --help                       Show this help message
EOF
}

while (($#)); do
    case "$1" in
        --verify)
            [[ $ACTION == install ]] || { printf 'Choose only one of --verify or --uninstall.\n' >&2; exit 2; }
            ACTION=verify
            ;;
        --uninstall)
            [[ $ACTION == install ]] || { printf 'Choose only one of --verify or --uninstall.\n' >&2; exit 2; }
            ACTION=uninstall
            ;;
        --mode)
            shift
            [[ $# -gt 0 ]] || { printf 'Missing value for --mode\n' >&2; exit 2; }
            case "$1" in
                stock|pcm32-48|fixed-192) REQUESTED_MODE=$1 ;;
                *) printf 'Unsupported --mode: %s (expected stock, pcm32-48, or fixed-192)\n' "$1" >&2; exit 2 ;;
            esac
            ;;
        --accept-fixed-192) ACCEPT_FIXED_192=1 ;;
        --no-restart) NO_RESTART=1 ;;
        -y|--yes) ASSUME_YES=1 ;;
        --artwork) ARTWORK=1 ;;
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

if [[ $ACTION != install && -n $REQUESTED_MODE ]]; then
    printf -- '--mode cannot be combined with --%s.\n' "$ACTION" >&2
    exit 2
fi

if [[ $ACTION == install ]]; then
    wam_validate_resource_flags "$PROJECT_DIR" "$RESOURCE_RESOLUTION" "$RESOURCE_MAX_CACHED"
fi

ask() {
    local prompt=$1 default=$2 reply
    if [[ ! -t 0 ]]; then
        return 1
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

confirm_or_yes() {
    local prompt=$1 default=${2:-yes}
    if ((ASSUME_YES)); then
        return 0
    fi
    ask "$prompt" "$default"
}

check_fedora_host() {
    local os_id="" os_like=""
    if [[ -r $OS_RELEASE_FILE ]]; then
        os_id=$(sed -n 's/^ID=//p' "$OS_RELEASE_FILE" | head -n 1 | tr -d '"')
        os_like=$(sed -n 's/^ID_LIKE=//p' "$OS_RELEASE_FILE" | head -n 1 | tr -d '"')
    fi
    if [[ $os_id != fedora && " $os_like " != *" fedora "* ]]; then
        printf 'This installer targets Fedora Linux (detected ID=%s). For Ubuntu, use ./install.sh.\n' \
            "${os_id:-unknown}" >&2
        exit 1
    fi
    if ! command -v dnf >/dev/null 2>&1; then
        printf 'dnf was not found in PATH. This installer requires Fedora with dnf.\n' >&2
        exit 1
    fi
}

check_selinux_status() {
    local mode
    if ! command -v getenforce >/dev/null 2>&1; then
        printf 'WARN: getenforce not found; cannot verify SELinux mode.\n' >&2
        return 0
    fi
    mode=$(getenforce 2>/dev/null || true)
    if [[ $mode == Enforcing ]]; then
        printf 'SELinux: Enforcing\n'
    else
        printf 'WARN: SELinux is %s (recommended: Enforcing; this installer never weakens SELinux).\n' \
            "${mode:-unknown}" >&2
    fi
}

check_wayland_session() {
    if [[ -z ${WAYLAND_DISPLAY:-} && ${XDG_SESSION_TYPE:-} != wayland ]]; then
        printf 'A Wayland desktop session is required for Waydroid on Fedora GNOME.\n' >&2
        printf 'Set WAYLAND_DISPLAY / log into a Wayland session and try again.\n' >&2
        exit 1
    fi
}

check_systemd_user_bus() {
    if ! command -v systemctl >/dev/null 2>&1 || ! systemctl --user list-units --no-legend >/dev/null 2>&1; then
        printf 'systemd --user bus is unavailable. Run this inside your active Fedora desktop session.\n' >&2
        exit 1
    fi
}

collect_missing_packages() {
    local need_overlay_tools=$1
    MISSING_PACKAGES=()
    command -v waydroid >/dev/null 2>&1 || MISSING_PACKAGES+=(waydroid)
    command -v adb >/dev/null 2>&1 || MISSING_PACKAGES+=(android-tools)
    if ! "$PYTHON_BIN" -c 'import dbus' >/dev/null 2>&1; then
        MISSING_PACKAGES+=(python3-dbus)
    fi
    if ! "$PYTHON_BIN" -c 'from gi.repository import GLib' >/dev/null 2>&1; then
        MISSING_PACKAGES+=(python3-gobject-base)
    fi
    if ((need_overlay_tools)); then
        command -v debugfs >/dev/null 2>&1 || MISSING_PACKAGES+=(e2fsprogs)
        command -v findmnt >/dev/null 2>&1 || MISSING_PACKAGES+=(util-linux-core)
    fi
}

ensure_fedora_dependencies() {
    local need_overlay_tools=$1
    collect_missing_packages "$need_overlay_tools"
    if ((${#MISSING_PACKAGES[@]} == 0)); then
        return 0
    fi
    printf 'Missing Fedora package(s): %s\n' "${MISSING_PACKAGES[*]}"
    if confirm_or_yes "Install missing Fedora packages via dnf (${MISSING_PACKAGES[*]})?" yes; then
        sudo dnf install -y "${MISSING_PACKAGES[@]}"
    else
        printf 'Cannot continue without: %s\n' "${MISSING_PACKAGES[*]}" >&2
        exit 1
    fi

    # Recheck every required command and Python module after dnf completes.
    collect_missing_packages "$need_overlay_tools"
    if ((${#MISSING_PACKAGES[@]} > 0)); then
        printf 'Required dependencies are still missing after dnf install: %s\n' \
            "${MISSING_PACKAGES[*]}" >&2
        exit 1
    fi
}

check_waydroid_initialized() {
    local effective_vendor_image=$VENDOR_IMAGE
    if [[ -f $WAYDROID_CONFIG ]]; then
        local configured_images_path=""
        configured_images_path=$("$PYTHON_BIN" - "$WAYDROID_CONFIG" <<'PY' 2>/dev/null || true
import configparser
import sys

parser = configparser.ConfigParser(interpolation=None)
parser.read(sys.argv[1], encoding="utf-8")
if parser.has_section("waydroid") and parser.has_option("waydroid", "images_path"):
    val = parser.get("waydroid", "images_path").strip()
    if val:
        print(val)
PY
        )
        if [[ -n $configured_images_path && $VENDOR_IMAGE == /var/lib/waydroid/images/vendor.img ]]; then
            effective_vendor_image="$configured_images_path/vendor.img"
        fi
    fi
    if [[ ! -f $WAYDROID_CONFIG || ! -f $effective_vendor_image ]]; then
        cat >&2 <<'EOF'
Waydroid is not initialized yet (/var/lib/waydroid/waydroid.cfg or vendor.img missing).

Initialize stock Waydroid first (Stage 1):
  sudo systemctl enable --now waydroid-container
  sudo waydroid init -s GAPPS -c https://ota.waydro.id/system -v https://ota.waydro.id/vendor
  waydroid show-full-ui

Install Apple Music from Google Play, verify stock playback, then re-run ./install-fedora.sh.
EOF
        exit 1
    fi
}

read_saved_mode() {
    local saved=""
    if [[ ! -f $MODE_FILE ]]; then
        return 1
    fi
    saved=$(tr -d '[:space:]' <"$MODE_FILE")
    case "$saved" in
        stock|pcm32-48|fixed-192)
            printf '%s\n' "$saved"
            return 0
            ;;
        *)
            printf 'Invalid saved Fedora audio mode in %s: %s\n' "$MODE_FILE" "${saved:-<empty>}" >&2
            return 2
            ;;
    esac
}

preflight_audio_status() {
    local target_mode=$1 explicit_mode=$2 status_json=""
    PREFLIGHT_NEEDS_MACHINE_STOCK=0
    if [[ ! -f $PROJECT_DIR/scripts/waydroid_audio.py ]]; then
        if [[ $target_mode != stock ]]; then
            printf 'Audio overlay tools (scripts/waydroid_audio.py) are not present in this checkout.\n' >&2
            exit 1
        fi
        return 0
    fi
    if ! status_json=$("$PYTHON_BIN" "$PROJECT_DIR/scripts/waydroid_audio.py" status --json 2>&1); then
        printf 'Could not inspect Waydroid audio state: %s\n' "$status_json" >&2
        exit 1
    fi

    local preflight_rc=0
    WAM_AUDIO_STATUS_JSON="$status_json" "$PYTHON_BIN" - "$target_mode" "$explicit_mode" <<'PY' || preflight_rc=$?
import json
import os
import sys

target_mode = sys.argv[1]
explicit_mode = sys.argv[2]
data = json.loads(os.environ["WAM_AUDIO_STATUS_JSON"])
classification = data.get("classification", "unknown")
mode = data.get("mode", "unknown")
visible_mode = data.get("visible_mode")
conflicts = data.get("conflicts") or []
stale_reasons = data.get("stale_reasons") or []
warnings = data.get("warnings") or []
hints = data.get("recovery_hints") or []
unrelated = data.get("unrelated_overlays") or []
vendor = data.get("vendor")
vendor_error = data.get("vendor_error")

for warning in warnings:
    print(f"WARN: {warning}", file=sys.stderr)
if unrelated:
    print(
        f"INFO: Unrelated Waydroid overlay(s) will be preserved: {', '.join(unrelated)}"
    )

def fail(message: str) -> None:
    print(message, file=sys.stderr)
    for conflict in conflicts:
        print(f"  conflict: {conflict}", file=sys.stderr)
    for hint in hints:
        print(f"  recovery: {hint}", file=sys.stderr)
    raise SystemExit(1)

if classification == "interrupted":
    fail("Interrupted Waydroid audio transaction detected; recover it before continuing.")

if classification == "foreign_or_drift":
    fail("Conflicting or drifted Waydroid audio overlay detected; refusing to overwrite or delete unknown files.")

if classification == "root_state_unreadable":
    if target_mode == "stock":
        if visible_mode == "foreign_or_partial":
            fail("Unrecognized or partial Waydroid audio overlay detected on disk; refusing to treat as stock.")
        if visible_mode in ("pcm32-48", "fixed-192"):
            if explicit_mode == "stock":
                raise SystemExit(10)
            fail(
                f"Existing Waydroid audio overlay ({visible_mode}) is present on the machine. "
                "Pass --mode stock explicitly to restore stock or --mode "
                f"{visible_mode} to keep it."
            )
    elif visible_mode == "foreign_or_partial":
        fail("Unrecognized or partial Waydroid audio overlay detected on disk; inspect with sudo waydroid_audio.py status.")

if classification in ("active_mode", "inactive_overlay", "stale"):
    if target_mode == "stock":
        if explicit_mode == "stock":
            if classification == "stale":
                print(
                    f"INFO: Stale audio overlay detected ({', '.join(stale_reasons) or 'vendor changed'}); "
                    "proceeding with safe stock cleanup."
                )
            raise SystemExit(10)
        fail(
            f"Machine Waydroid audio state is {classification} (mode: {mode}), not stock. "
            "Pass --mode stock explicitly to restore stock."
        )
    if classification == "stale":
        if (
            "owned_overlay_removed" in stale_reasons
            or "owned_overlay_partially_removed" in stale_reasons
        ):
            fail(
                "Managed audio overlay files are missing or partially removed; "
                "refusing automatic repatch. Run ./install-fedora.sh --mode stock first."
            )
        if not vendor or not vendor.get("supported"):
            reason = (vendor or {}).get("reason") or vendor_error or "unsupported vendor image"
            fail(
                f"Unsupported Waydroid vendor image for {target_mode}: {reason}. "
                "Run ./install-fedora.sh --mode stock to remove stale overlays safely."
            )

if target_mode != "stock":
    if not vendor or not vendor.get("supported"):
        reason = (vendor or {}).get("reason") or vendor_error or "unsupported vendor image"
        fail(
            f"Unsupported Waydroid vendor image for {target_mode}: {reason}. "
            "Refusing to apply an audio overlay to an unverified Waydroid image. Stock mode remains available."
        )
PY
    if ((preflight_rc == 10)); then
        PREFLIGHT_NEEDS_MACHINE_STOCK=1
        return 0
    elif ((preflight_rc != 0)); then
        exit "$preflight_rc"
    fi
}

restart_user_audio_with_consent() {
    local reason=$1
    if ((ASSUME_YES || ACCEPT_FIXED_192)); then
        if systemctl --user restart pipewire.service wireplumber.service; then
            rm -f -- "$STATE_DIR/pending-pipewire-restart"
            return 0
        fi
        printf 'WARN: failed to restart PipeWire/WirePlumber (%s); keeping pending restart marker.\n' "$reason" >&2
        touch "$STATE_DIR/pending-pipewire-restart"
        return 1
    fi
    if ask "Restart user PipeWire and WirePlumber now ($reason)?" yes; then
        if systemctl --user restart pipewire.service wireplumber.service; then
            rm -f -- "$STATE_DIR/pending-pipewire-restart"
            return 0
        fi
        printf 'WARN: failed to restart PipeWire/WirePlumber (%s); keeping pending restart marker.\n' "$reason" >&2
        touch "$STATE_DIR/pending-pipewire-restart"
        return 1
    else
        printf 'Skipped PipeWire/WirePlumber restart. Run manually when ready:\n'
        printf '  systemctl --user restart pipewire.service wireplumber.service\n'
        touch "$STATE_DIR/pending-pipewire-restart"
        return 0
    fi
}

acquire_fedora_lock() {
    if ! command -v flock >/dev/null 2>&1; then
        return 0
    fi
    wam_ensure_private_dir "$STATE_DIR"
    exec 9>"$STATE_DIR/install.lock"
    if ! flock -n 9; then
        printf 'Another install-fedora.sh operation is already in progress.\n' >&2
        exit 1
    fi
}

install_user_file_respecting_edits() {
    wam_install_user_file_respecting_edits "$BACKUP_DIR" "$1" "$2" "$3" "$4"
}

restore_pipewire_dropin_for_exit() {
    local marker="$BACKUP_DIR/pipewire-hires.conf.status"
    if [[ ! -e $PIPEWIRE_DROPIN && ! -L $PIPEWIRE_DROPIN ]]; then
        if [[ -f $marker && ! -L $marker ]] && [[ $(<"$marker") == absent ]]; then
            rm -f -- \
                "$marker" \
                "$BACKUP_DIR/pipewire-hires.conf" \
                "$BACKUP_DIR/pipewire-hires.conf.backup-sha256" \
                "$BACKUP_DIR/pipewire-hires.conf.installed-sha256"
            WAM_RESTORE_RESULT=removed
            return 0
        fi
        if [[ ! -e $marker && ! -L $marker ]]; then
            WAM_RESTORE_RESULT=removed
            return 0
        fi
    fi
    wam_restore_user_file "$BACKUP_DIR" "$PIPEWIRE_DROPIN" pipewire-hires.conf
}

run_verify() {
    local failures=0 incomplete=0 saved_mode="" mode_rc=0 adb_path="" ip="" selinux_mode="" avc_count=0
    ok() { printf 'OK: %s\n' "$*"; }
    warn() { printf 'WARN: %s\n' "$*"; }
    fail() { printf 'FAIL: %s\n' "$*"; failures=$((failures + 1)); }

    if command -v getenforce >/dev/null 2>&1; then
        selinux_mode=$(getenforce 2>/dev/null || true)
        if [[ $selinux_mode == Enforcing ]]; then
            ok "SELinux is Enforcing"
        else
            warn "SELinux is ${selinux_mode:-unknown} (expected Enforcing)"
        fi
    else
        warn "getenforce is not available"
    fi

    if command -v journalctl >/dev/null 2>&1; then
        local audit_out="" audit_err="" audit_rc=0 audit_err_file=""
        audit_err_file=$(mktemp)
        audit_out=$(journalctl --since "24 hours ago" -t audit --no-pager 2>"$audit_err_file") || audit_rc=$?
        audit_err=$(<"$audit_err_file")
        rm -f -- "$audit_err_file"
        if ((audit_rc != 0)) || grep -qiE \
            'not seeing messages from other users and the system|permission denied|insufficient permissions|failed to open system journal|no journal files were opened due to insufficient permissions' \
            <<<"$audit_err"; then
            warn "audit journal is unreadable without privileges; check AVC denials separately with: sudo ausearch -m avc -ts recent"
        else
            avc_count=$(grep -c 'avc:.*denied.*waydroid' <<<"$audit_out" || true)
            if ((avc_count > 0)); then
                warn "detected $avc_count recent Waydroid SELinux AVC denial(s) in journalctl"
            elif [[ -z $audit_out || $audit_out == *"-- No entries --"* ]]; then
                warn "no audit entries visible in journalctl (-t audit); verify AVC denials separately with: sudo ausearch -m avc -ts recent"
            else
                ok "no Waydroid SELinux AVC denials found in recent journalctl audit log"
            fi
        fi
    else
        warn "journalctl is unavailable; cannot inspect SELinux audit log"
    fi

    if [[ -d $STATE_DIR ]]; then
        if saved_mode=$(read_saved_mode); then
            ok "Fedora install state present (selected audio mode: $saved_mode)"
        else
            mode_rc=$?
            saved_mode=""
            if ((mode_rc == 1)); then
                fail "Fedora audio mode file is missing: $MODE_FILE"
            else
                fail "Fedora audio mode file is invalid: $MODE_FILE"
            fi
        fi
    else
        warn "Fedora install state not found at $STATE_DIR"
    fi

    if systemctl --user is-active --quiet waydroid-apple-mpris.service 2>/dev/null; then
        ok "media-control bridge is running"
    else
        fail "media-control bridge is not running"
    fi

    if [[ -f $LIB_DIR/waydroid_apple_mpris.py && -f $LIB_DIR/waydroid_adb.py && -f $LIB_DIR/waydroid_media_artwork.dex ]]; then
        ok "bridge code is installed"
    else
        fail "bridge code is missing"
    fi

    if [[ -f $APP_CONFIG_DIR/bridge.env ]]; then
        adb_path=$(sed -n 's/^WAYDROID_APPLE_MPRIS_ADB=//p' "$APP_CONFIG_DIR/bridge.env" | tail -n 1)
        ok "bridge config is present"
    else
        adb_path=$(command -v adb 2>/dev/null || true)
        warn "bridge config is missing"
    fi

    if [[ -n ${adb_path:-} && -x $adb_path ]]; then
        ok "adb is available at $adb_path"
    else
        fail "adb is missing"
    fi

    if [[ $saved_mode == fixed-192 ]]; then
        if [[ -f $PIPEWIRE_DROPIN ]] && grep -q 'default.clock.rate = 192000' "$PIPEWIRE_DROPIN"; then
            ok "PipeWire drop-in requests a shared 192 kHz graph (fixed-192)"
        else
            fail "192 kHz PipeWire drop-in is missing for fixed-192 mode"
        fi
    elif [[ -n $saved_mode ]]; then
        if [[ -f $PIPEWIRE_DROPIN ]]; then
            fail "unexpected PipeWire 192 kHz drop-in present while mode is $saved_mode: $PIPEWIRE_DROPIN"
        else
            ok "no global 192 kHz PipeWire clock override (mode: $saved_mode)"
        fi
    fi

    if [[ -f $PROJECT_DIR/scripts/waydroid_audio.py ]]; then
        local audio_status_json="" audio_verify_rc=0
        if audio_status_json=$("$PYTHON_BIN" "$PROJECT_DIR/scripts/waydroid_audio.py" status --json 2>&1); then
            WAM_AUDIO_STATUS_JSON="$audio_status_json" "$PYTHON_BIN" - \
                "$PYTHON_BIN" "$PROJECT_DIR/scripts/waydroid_audio.py" "$saved_mode" <<'PY' || audio_verify_rc=$?
import json
import os
import sys

python_bin, script_path, saved_mode = sys.argv[1], sys.argv[2], sys.argv[3]
data = json.loads(os.environ["WAM_AUDIO_STATUS_JSON"])
failures = 0
incomplete = 0

classification = data.get("classification", "unknown")
mode = data.get("mode", "unknown")
visible_mode = data.get("visible_mode")
mount_overlays_enabled = data.get("mount_overlays_enabled")
conflicts = data.get("conflicts") or []
stale_reasons = data.get("stale_reasons") or []
warnings = data.get("warnings") or []
hints = data.get("recovery_hints") or []
unrelated = data.get("unrelated_overlays") or []
mounted = data.get("mounted") or {}

if classification == "clean_stock":
    if saved_mode and saved_mode != "stock":
        print(
            f"FAIL: saved Fedora audio mode is {saved_mode}, "
            "but Waydroid audio status reports clean_stock"
        )
        failures += 1
    else:
        print(f"OK: audio overlay status: {classification} (mode: {mode})")
elif classification == "active_mode":
    if saved_mode and mode != saved_mode:
        print(
            f"FAIL: saved Fedora audio mode is {saved_mode}, "
            f"but Waydroid audio status reports active_mode ({mode})"
        )
        failures += 1
    else:
        print(f"OK: audio overlay status: {classification} (mode: {mode})")
elif classification == "root_state_unreadable":
    incomplete += 1
    print(
        f"WARN: root audio journal requires sudo for full verification "
        f"(run: sudo {python_bin} {script_path} status)"
    )
    if conflicts or data.get("overlay_rw_shadows") or data.get("leftover_stage_files"):
        print("FAIL: audio overlay conflicts or leftover staging files detected")
        failures += 1
    if visible_mode == "foreign_or_partial":
        print("FAIL: unrecognized or partial audio overlay files detected on disk")
        failures += 1
    elif saved_mode:
        if saved_mode == "stock" and visible_mode not in (None, "stock"):
            print(
                f"FAIL: saved Fedora audio mode is stock, "
                f"but visible overlay matches {visible_mode}"
            )
            failures += 1
        elif saved_mode in ("pcm32-48", "fixed-192"):
            if visible_mode != saved_mode:
                print(
                    f"FAIL: saved Fedora audio mode is {saved_mode}, "
                    f"but visible overlay on disk is {visible_mode or 'unknown'}"
                )
                failures += 1
            elif mount_overlays_enabled is False:
                print(
                    f"FAIL: mount_overlays is disabled in waydroid.cfg while saved mode is {saved_mode}"
                )
                failures += 1
            else:
                print(f"OK: visible audio overlay files match {saved_mode} (journal check still requires sudo)")
else:
    detail = f" ({', '.join(stale_reasons)})" if stale_reasons else ""
    print(f"FAIL: audio overlay status reports {classification}{detail}")
    failures += 1

for conflict in conflicts:
    print(f"FAIL: audio conflict: {conflict}")
for warning in warnings:
    print(f"WARN: {warning}")
if unrelated:
    print(f"OK: unrelated Waydroid overlay(s) preserved: {', '.join(unrelated)}")

if mounted.get("mounted") is True:
    if mounted.get("verified") is False:
        print("FAIL: mounted Waydroid audio files do not match expected mode (restart Waydroid)")
        for mismatch in mounted.get("mismatches") or []:
            print(f"FAIL: {mismatch}")
        failures += 1
    elif mounted.get("verified") is True:
        print("OK: mounted Waydroid audio files verified")
    else:
        incomplete += 1
        reason = mounted.get("reason") or "expected hashes unavailable"
        print(f"WARN: mounted Waydroid audio hashes could not be verified ({reason})")
elif mounted.get("error"):
    incomplete += 1
    print(f"WARN: could not verify mounted Waydroid audio view: {mounted['error']}")

if failures > 0 or incomplete > 0:
    for hint in hints:
        print(f"WARN: recovery hint: {hint}")

if failures > 0:
    raise SystemExit(min(failures, 99))
if incomplete > 0:
    raise SystemExit(100)
raise SystemExit(0)
PY
            if ((audio_verify_rc == 100)); then
                incomplete=$((incomplete + 1))
            elif ((audio_verify_rc > 0)); then
                failures=$((failures + audio_verify_rc))
            fi
        else
            fail "could not inspect Waydroid audio status: $audio_status_json"
        fi
    fi

    local pid_max_adb="" pid_max_serial="" pid_max_running=0
    if wam_waydroid_session_running; then
        pid_max_running=1
        if [[ -f $FEATURE_DIR/fake-wifi || -f $STATE_DIR/waydroid-fake-wifi.json ]]; then
            if "$PYTHON_BIN" "$PROJECT_DIR/scripts/waydroid_config.py" \
                fake-wifi status \
                --state "$STATE_DIR/waydroid-fake-wifi.json" \
                --check >/dev/null 2>&1; then
                ok "Waydroid Wi-Fi emulation is enabled for Apple Music"
            else
                fail "Waydroid Wi-Fi emulation is not active for Apple Music"
            fi
        fi

        ip=$(wam_discover_waydroid_ip)
        if [[ -n ${ip:-} && -n ${adb_path:-} && -x $adb_path ]]; then
            local adb_state="" pm_path_out=""
            timeout 5s "$adb_path" connect "$ip:5555" >/dev/null 2>&1 || true
            adb_state=$(timeout 5s "$adb_path" -s "$ip:5555" get-state 2>/dev/null || true)
            if [[ $adb_state == device ]]; then
                ok "local ADB connection is authorized ($ip:5555)"
                pid_max_adb=$adb_path
                pid_max_serial="$ip:5555"
                pm_path_out=$(timeout 8s "$adb_path" -s "$ip:5555" shell pm path com.apple.android.music 2>/dev/null || true)
                if grep -q '^package:' <<<"$pm_path_out"; then
                    ok "Apple Music is installed in Waydroid"
                else
                    warn "Apple Music was not found in Waydroid"
                fi
                if [[ -f $FEATURE_DIR/waydroid-resources || -f $STATE_DIR/waydroid-resources.json ]]; then
                    if "$PYTHON_BIN" "$PROJECT_DIR/scripts/waydroid_resources.py" \
                        --state "$STATE_DIR/waydroid-resources.json" \
                        --adb "$adb_path" \
                        --serial "$ip:5555" \
                        status --check >/dev/null 2>&1; then
                        ok "Waydroid resource optimizations match saved state"
                    else
                        fail "Waydroid resource optimizations diverge from saved state"
                    fi
                fi
            else
                warn "ADB is waiting for approval inside Waydroid"
            fi
        else
            warn "Waydroid is running, but its ADB address was not found"
        fi
    else
        warn "Waydroid is stopped; start Waydroid to check ADB, Apple Music, and live features"
    fi

    wam_check_container_pid_max "$pid_max_running" "$pid_max_adb" "$pid_max_serial"
    case "$WAM_PID_MAX_STATUS" in
        ok)
            ok "Waydroid container kernel.pid_max is $WAM_CONTAINER_PID_MAX (safe for 32-bit Android services)"
            ;;
        warn_high)
            warn "Waydroid container kernel.pid_max is $WAM_CONTAINER_PID_MAX (> 65535); 32-bit Android services (including android.hardware.audio.service) may abort or hang after standby/PID churn (see docs/fedora.md)"
            ;;
        unchecked_stopped)
            warn "Waydroid container kernel.pid_max check was not performed (Waydroid is stopped)"
            ;;
        *)
            warn "Waydroid container kernel.pid_max check was not performed (container pid_max unavailable without authorized ADB)"
            ;;
    esac

    if [[ -f $STATE_DIR/pending-audio-transition ]]; then
        fail "incomplete audio mode transition recorded in $STATE_DIR/pending-audio-transition"
    fi
    if [[ -f $STATE_DIR/pending-pipewire-restart ]]; then
        warn "PipeWire/WirePlumber restart is still pending (re-run installer or restart pipewire.service wireplumber.service)"
        incomplete=$((incomplete + 1))
    fi
    if [[ -f $STATE_DIR/pending-bridge-restart ]]; then
        warn "MPRIS bridge restart is still pending (re-run ./install-fedora.sh or restart waydroid-apple-mpris.service)"
        incomplete=$((incomplete + 1))
    fi
    if [[ -f $STATE_DIR/pending-fake-wifi ]]; then
        warn "Waydroid Wi-Fi emulation (--fake-wifi) is still deferred; start Waydroid and re-run ./install-fedora.sh --fake-wifi"
        incomplete=$((incomplete + 1))
    fi
    if [[ -f $STATE_DIR/pending-waydroid-resources ]]; then
        local pending_res_summary=""
        pending_res_summary=$(tr '\n' ' ' <"$STATE_DIR/pending-waydroid-resources" | sed 's/[[:space:]]*$//')
        if [[ -n $pending_res_summary ]]; then
            warn "Waydroid resource optimizations are still deferred ($pending_res_summary); start Waydroid and re-run ./install-fedora.sh with your resource flags"
        else
            warn "Waydroid resource optimizations are still deferred; start Waydroid and re-run ./install-fedora.sh with your resource flags"
        fi
        incomplete=$((incomplete + 1))
    fi

    if ((failures > 0)); then
        return "$failures"
    fi
    if ((incomplete > 0)); then
        printf 'INCOMPLETE: verification has pending or unverified checks (see WARN lines above; for root audio journal run: sudo %s %s status)\n' \
            "$PYTHON_BIN" "$PROJECT_DIR/scripts/waydroid_audio.py"
        return 3
    fi
    return 0
}

run_uninstall() {
    if [[ ! -d $STATE_DIR ]]; then
        printf 'No Fedora install state was found. Nothing was removed.\n'
        return 0
    fi

    acquire_fedora_lock

    local saved_mode=stock mode_rc=0 keep_state_dir=0 audio_args=() pipewire_restored=0 adb_path=""
    if ! saved_mode=$(read_saved_mode); then
        mode_rc=$?
        if ((mode_rc == 2)); then
            printf 'Refusing to guess audio mode from invalid %s.\n' "$MODE_FILE" >&2
            exit 1
        fi
        saved_mode=stock
    fi
    ((NO_RESTART)) && audio_args+=(--no-restart)

    # 1. Restore audio first (machine overlay, then user PipeWire drop-in).
    if [[ -f $FEATURE_DIR/audio-overlay || -f $STATE_DIR/pending-audio-transition || $saved_mode != stock ]]; then
        if ! command -v findmnt >/dev/null 2>&1; then
            printf 'findmnt is required to safely restore the Waydroid audio overlay. Nothing was removed.\n' >&2
            exit 1
        fi
        if [[ ! -f $PROJECT_DIR/scripts/waydroid_audio.py ]]; then
            printf 'scripts/waydroid_audio.py is missing; cannot restore Waydroid audio overlay safely.\n' >&2
            exit 1
        fi
        local audio_rc=0
        sudo "$PYTHON_BIN" "$PROJECT_DIR/scripts/waydroid_audio.py" \
            apply --mode stock "${audio_args[@]}" || audio_rc=$?
        if ((audio_rc == 2)); then
            printf 'WARN: Waydroid audio restored to stock, but container restart failed.\n' >&2
            rm -f -- "$FEATURE_DIR/audio-overlay" "$STATE_DIR/pending-audio-transition"
            printf 'stock\n' >"$MODE_FILE"
        elif ((audio_rc != 0)); then
            exit "$audio_rc"
        else
            rm -f -- "$FEATURE_DIR/audio-overlay" "$STATE_DIR/pending-audio-transition"
            printf 'stock\n' >"$MODE_FILE"
        fi
    fi

    if [[ -f $FEATURE_DIR/pipewire-hires || -f $BACKUP_DIR/pipewire-hires.conf.status ]]; then
        restore_pipewire_dropin_for_exit
        case "$WAM_RESTORE_RESULT" in
            restored|removed)
                rm -f -- "$FEATURE_DIR/pipewire-hires"
                pipewire_restored=1
                ;;
            skipped_*)
                keep_state_dir=1
                ;;
        esac
    fi

    if ((pipewire_restored)) || [[ -f $STATE_DIR/pending-pipewire-restart ]]; then
        if ! restart_user_audio_with_consent "restored PipeWire drop-in"; then
            keep_state_dir=1
        fi
        [[ -f $STATE_DIR/pending-pipewire-restart ]] && keep_state_dir=1
    fi

    # 2. Restore optional Waydroid settings (fake-wifi and resource optimizations).
    wam_restore_fake_wifi "$PROJECT_DIR" "$STATE_DIR"
    ((WAM_FAKE_WIFI_PENDING)) && keep_state_dir=1

    adb_path=$(command -v adb 2>/dev/null || true)
    wam_restore_resources "$PROJECT_DIR" "$STATE_DIR" "$adb_path"
    ((WAM_RESOURCES_PENDING)) && keep_state_dir=1

    # 3. Stop owned bridge service and restore prior user files / unit state.
    wam_disable_owned_service "$STATE_DIR"
    if ((WAM_SERVICE_PENDING)); then
        keep_state_dir=1
    else
        rm -f -- "$STATE_DIR/pending-bridge-restart"
    fi

    wam_restore_user_file "$BACKUP_DIR" "$LIB_DIR/waydroid_apple_mpris.py" bridge.py
    [[ $WAM_RESTORE_RESULT == skipped_* ]] && keep_state_dir=1
    wam_restore_user_file "$BACKUP_DIR" "$LIB_DIR/waydroid_adb.py" waydroid_adb.py
    [[ $WAM_RESTORE_RESULT == skipped_* ]] && keep_state_dir=1
    wam_restore_user_file "$BACKUP_DIR" "$LIB_DIR/waydroid_media_artwork.dex" waydroid_media_artwork.dex
    [[ $WAM_RESTORE_RESULT == skipped_* ]] && keep_state_dir=1
    wam_restore_user_file "$BACKUP_DIR" "$APP_CONFIG_DIR/bridge.env" bridge.env
    [[ $WAM_RESTORE_RESULT == skipped_* ]] && keep_state_dir=1
    wam_restore_user_file "$BACKUP_DIR" "$USER_UNIT_DIR/waydroid-apple-mpris.service" service
    [[ $WAM_RESTORE_RESULT == skipped_* ]] && keep_state_dir=1

    if ! systemctl --user daemon-reload >/dev/null 2>&1; then
        printf 'Warning: systemctl --user daemon-reload failed.\n' >&2
        keep_state_dir=1
    fi
    wam_restore_service_state "$STATE_DIR"
    ((WAM_SERVICE_RESTORE_PENDING)) && keep_state_dir=1

    # 4. Clean cache and resolved state; leave RPMs, Waydroid, and app data intact.
    rm -rf -- "$CACHE_HOME/waydroid-apple-music"
    rmdir -- "$LIB_DIR" "$APP_CONFIG_DIR" 2>/dev/null || true
    if ((keep_state_dir)); then
        printf 'Removed installed files where safe; kept %s for unresolved backups or pending Waydroid restore.\n' \
            "$STATE_DIR"
        printf 'Fedora removal incomplete. Re-run ./install-fedora.sh --uninstall after resolving pending items.\n'
    else
        case "$STATE_DIR" in
            */waydroid-apple-music/fedora) rm -rf -- "$STATE_DIR" ;;
            *) printf 'Refusing to remove unexpected state path: %s\n' "$STATE_DIR" >&2; exit 1 ;;
        esac
        rmdir -- "$STATE_HOME/waydroid-apple-music" 2>/dev/null || true
        printf 'Fedora removal complete. System packages, Waydroid, and Apple Music data were left intact.\n'
    fi
}

run_install() {
    check_fedora_host
    check_wayland_session
    check_selinux_status
    check_systemd_user_bus

    if wam_has_ubuntu_state; then
        printf 'Ubuntu install state exists at %s/waydroid-apple-music.\n' "$STATE_HOME" >&2
        printf 'Run ./uninstall.sh first before installing with ./install-fedora.sh.\n' >&2
        exit 1
    fi

    local prev_mode=stock target_mode need_overlay_tools=0
    if [[ -f $MODE_FILE ]]; then
        if ! prev_mode=$(read_saved_mode); then
            exit 1
        fi
    fi
    if [[ -n $REQUESTED_MODE ]]; then
        target_mode=$REQUESTED_MODE
    elif [[ -f $MODE_FILE ]]; then
        target_mode=$prev_mode
    else
        target_mode=stock
    fi

    if [[ $target_mode != stock || $prev_mode != stock || -f $FEATURE_DIR/audio-overlay ]]; then
        need_overlay_tools=1
    fi

    # Require explicit informed opt-in for fixed-192 BEFORE any writes or dnf prompts.
    if [[ $target_mode == fixed-192 ]]; then
        cat <<'EOF'
WARNING: --mode fixed-192 installs a user PipeWire drop-in forcing a shared
192 kHz graph (default.clock.rate = 192000). Other Linux desktop applications
will be resampled to 192 kHz, and user PipeWire/WirePlumber will be restarted.
For 48 kHz shared PipeWire with 32-bit transport, use --mode pcm32-48 instead.
EOF
        if ((! ACCEPT_FIXED_192)); then
            if ! ask "Proceed with fixed-192 mode and its shared 192 kHz PipeWire graph?" no; then
                printf 'Cancelled fixed-192 installation. No files were changed.\n' >&2
                exit 1
            fi
        fi

        # Refuse symlinked, unmanaged, or user-edited PipeWire 192 override before mutating anything.
        if [[ -L $PIPEWIRE_DROPIN ]]; then
            printf 'Refusing symlinked PipeWire override: %s\n' "$PIPEWIRE_DROPIN" >&2
            exit 1
        fi
        if [[ -f $PIPEWIRE_DROPIN && ! -f $BACKUP_DIR/pipewire-hires.conf.status ]]; then
            printf 'Refusing to overwrite unmanaged existing PipeWire override: %s\n' "$PIPEWIRE_DROPIN" >&2
            printf 'Move or remove it manually before selecting --mode fixed-192.\n' >&2
            exit 1
        fi
        if [[ -f $PIPEWIRE_DROPIN && -f $BACKUP_DIR/pipewire-hires.conf.status ]]; then
            if ! wam_user_file_unmodified "$BACKUP_DIR" "$PIPEWIRE_DROPIN" pipewire-hires.conf; then
                printf 'Refusing to overwrite user-edited PipeWire override: %s\n' "$PIPEWIRE_DROPIN" >&2
                exit 1
            fi
        fi
    elif [[ -f $FEATURE_DIR/pipewire-hires || -f $BACKUP_DIR/pipewire-hires.conf.status ]]; then
        # Leaving fixed-192: check drop-in drift BEFORE switching machine audio mode.
        if [[ -e $PIPEWIRE_DROPIN || -L $PIPEWIRE_DROPIN ]]; then
            if ! wam_user_file_unmodified "$BACKUP_DIR" "$PIPEWIRE_DROPIN" pipewire-hires.conf; then
                printf 'Refusing to leave fixed-192 while user-edited PipeWire override exists: %s\n' "$PIPEWIRE_DROPIN" >&2
                printf 'Move or remove it manually before switching to %s.\n' "$target_mode" >&2
                exit 1
            fi
        elif [[ -L $BACKUP_DIR/pipewire-hires.conf.status ]]; then
            printf 'Refusing to leave fixed-192 because PipeWire backup marker is a symlink: %s\n' \
                "$BACKUP_DIR/pipewire-hires.conf.status" >&2
            exit 1
        elif [[ -f $BACKUP_DIR/pipewire-hires.conf.status ]]; then
            local pw_orig_status=""
            pw_orig_status=$(<"$BACKUP_DIR/pipewire-hires.conf.status")
            if [[ $pw_orig_status != absent ]]; then
                printf 'Refusing to leave fixed-192 while PipeWire drop-in is missing and original status is %s: %s\n' \
                    "$pw_orig_status" "$PIPEWIRE_DROPIN" >&2
                exit 1
            fi
        fi
    fi

    ensure_fedora_dependencies "$need_overlay_tools"
    check_waydroid_initialized

    PREFLIGHT_NEEDS_MACHINE_STOCK=0
    preflight_audio_status "$target_mode" "$REQUESTED_MODE"
    if ((PREFLIGHT_NEEDS_MACHINE_STOCK && !need_overlay_tools)); then
        need_overlay_tools=1
        ensure_fedora_dependencies 1
    fi

    local adb_path audio_args=() pipewire_changed=0 container_restart_failed=0
    adb_path=$(command -v adb)
    ((NO_RESTART)) && audio_args+=(--no-restart)

    acquire_fedora_lock
    mkdir -p "$LIB_DIR" "$APP_CONFIG_DIR" "$USER_UNIT_DIR" "$FEATURE_DIR"
    wam_ensure_private_dir "$STATE_DIR"
    wam_ensure_private_dir "$BACKUP_DIR"
    printf 'fedora\n' >"$STATE_DIR/installer"
    TEMP_DIR=$(mktemp -d)
    trap '[[ -z ${TEMP_DIR:-} ]] || rm -rf -- "$TEMP_DIR"' EXIT

    # 1. Audio mode switch (persist ownership before sudo, reconcile commit vs restart).
    local had_audio_overlay=0
    [[ -f $FEATURE_DIR/audio-overlay ]] && had_audio_overlay=1
    if [[ $target_mode != stock || $prev_mode != stock || $had_audio_overlay -eq 1 || $PREFLIGHT_NEEDS_MACHINE_STOCK -eq 1 ]]; then
        printf 'prev=%s\ntarget=%s\n' "$prev_mode" "$target_mode" >"$STATE_DIR/pending-audio-transition"
        if [[ $target_mode != stock ]]; then
            touch "$FEATURE_DIR/audio-overlay"
        fi
        local audio_apply_rc=0
        sudo "$PYTHON_BIN" "$PROJECT_DIR/scripts/waydroid_audio.py" \
            apply --mode "$target_mode" "${audio_args[@]}" || audio_apply_rc=$?
        if ((audio_apply_rc == 2)); then
            # Machine overlay was durably committed; only container restart failed.
            container_restart_failed=1
            if [[ $target_mode == stock ]]; then
                rm -f -- "$FEATURE_DIR/audio-overlay"
            fi
        elif ((audio_apply_rc != 0)); then
            if (( ! had_audio_overlay )) && [[ $prev_mode == stock ]]; then
                rm -f -- "$FEATURE_DIR/audio-overlay"
            fi
            rm -f -- "$STATE_DIR/pending-audio-transition"
            exit "$audio_apply_rc"
        else
            if [[ $target_mode == stock ]]; then
                rm -f -- "$FEATURE_DIR/audio-overlay"
            fi
        fi
    fi

    if [[ $target_mode == fixed-192 ]]; then
        local src_dropin="$PROJECT_DIR/config/10-waydroid-shared-hires.conf"
        local src_dropin_hash cur_dropin_hash=""
        src_dropin_hash=$(wam_sha256_file "$src_dropin")
        [[ -f $PIPEWIRE_DROPIN ]] && cur_dropin_hash=$(wam_sha256_file "$PIPEWIRE_DROPIN")
        local had_pipewire_backup=0
        [[ -e $BACKUP_DIR/pipewire-hires.conf.status ]] && had_pipewire_backup=1
        if ! (
            wam_backup_user_file "$BACKUP_DIR" "$PIPEWIRE_DROPIN" pipewire-hires.conf &&
            install -D -m 0644 "$src_dropin" "$PIPEWIRE_DROPIN" &&
            wam_record_installed_hash "$BACKUP_DIR" "$src_dropin" pipewire-hires.conf &&
            touch "$FEATURE_DIR/pipewire-hires"
        ); then
            printf 'Failed to install fixed-192 PipeWire drop-in; rolling back Waydroid audio to %s...\n' \
                "$prev_mode" >&2
            # Undo ONLY a newly written matching drop-in if it was created by this attempt.
            if [[ -f $PIPEWIRE_DROPIN && ! -L $PIPEWIRE_DROPIN ]] && \
               [[ $(wam_sha256_file "$PIPEWIRE_DROPIN") == "$src_dropin_hash" ]]; then
                if (( ! had_pipewire_backup )); then
                    rm -f -- "$PIPEWIRE_DROPIN"
                fi
            fi
            if (( ! had_pipewire_backup )); then
                rm -f -- \
                    "$BACKUP_DIR/pipewire-hires.conf" \
                    "$BACKUP_DIR/pipewire-hires.conf.status" \
                    "$BACKUP_DIR/pipewire-hires.conf.backup-sha256" \
                    "$BACKUP_DIR/pipewire-hires.conf.installed-sha256" \
                    "$FEATURE_DIR/pipewire-hires"
            fi
            local comp_rc=0
            sudo "$PYTHON_BIN" "$PROJECT_DIR/scripts/waydroid_audio.py" \
                apply --mode "$prev_mode" "${audio_args[@]}" || comp_rc=$?
            if ((comp_rc == 0 || comp_rc == 2)); then
                if [[ $prev_mode == stock ]]; then
                    rm -f -- "$FEATURE_DIR/audio-overlay"
                fi
                rm -f -- "$STATE_DIR/pending-audio-transition"
            else
                printf 'ERROR: compensating Waydroid audio rollback to %s failed (rc=%d); keeping ownership state.\n' \
                    "$prev_mode" "$comp_rc" >&2
            fi
            exit 1
        fi
        if [[ $cur_dropin_hash != "$src_dropin_hash" ]]; then
            pipewire_changed=1
        fi
    elif [[ -f $FEATURE_DIR/pipewire-hires || -f $BACKUP_DIR/pipewire-hires.conf.status ]]; then
        restore_pipewire_dropin_for_exit
        if [[ $WAM_RESTORE_RESULT == restored || $WAM_RESTORE_RESULT == removed ]]; then
            rm -f -- "$FEATURE_DIR/pipewire-hires"
            pipewire_changed=1
        elif [[ $WAM_RESTORE_RESULT == skipped_* ]]; then
            printf 'ERROR: could not restore PipeWire drop-in (%s); leaving pending transition recorded.\n' \
                "$WAM_RESTORE_RESULT" >&2
            exit 1
        fi
    fi

    printf '%s\n' "$target_mode" >"$MODE_FILE"
    rm -f -- "$STATE_DIR/pending-audio-transition"

    local pipewire_restart_failed=0
    if ((pipewire_changed)) || [[ -f $STATE_DIR/pending-pipewire-restart ]]; then
        touch "$STATE_DIR/pending-pipewire-restart"
        if ! restart_user_audio_with_consent "PipeWire 192 kHz drop-in updated"; then
            pipewire_restart_failed=1
        fi
    fi

    # 2. Install MPRIS bridge, env, and user systemd unit (defaults off for optional flags).
    local bridge_changed=0
    wam_capture_service_state "$STATE_DIR"
    install_user_file_respecting_edits \
        "$PROJECT_DIR/src/waydroid_apple_mpris.py" \
        "$LIB_DIR/waydroid_apple_mpris.py" \
        bridge.py \
        0755
    ((WAM_FILE_UPDATED)) && { bridge_changed=1; touch "$STATE_DIR/pending-bridge-restart"; }
    install_user_file_respecting_edits \
        "$PROJECT_DIR/scripts/waydroid_adb.py" \
        "$LIB_DIR/waydroid_adb.py" \
        waydroid_adb.py \
        0644
    ((WAM_FILE_UPDATED)) && { bridge_changed=1; touch "$STATE_DIR/pending-bridge-restart"; }
    install_user_file_respecting_edits \
        "$PROJECT_DIR/src/waydroid_media_artwork.dex" \
        "$LIB_DIR/waydroid_media_artwork.dex" \
        waydroid_media_artwork.dex \
        0644
    ((WAM_FILE_UPDATED)) && { bridge_changed=1; touch "$STATE_DIR/pending-bridge-restart"; }
    install_user_file_respecting_edits \
        "$PROJECT_DIR/systemd/waydroid-apple-mpris.service" \
        "$USER_UNIT_DIR/waydroid-apple-mpris.service" \
        service \
        0644
    ((WAM_FILE_UPDATED)) && { bridge_changed=1; touch "$STATE_DIR/pending-bridge-restart"; }

    wam_write_bridge_env "$TEMP_DIR/bridge.env" "$ARTWORK" 0 0 "$adb_path"
    printf 'WAYDROID_APPLE_MPRIS_NOTIFICATION_FALLBACK=0\n' >>"$TEMP_DIR/bridge.env"
    install_user_file_respecting_edits \
        "$TEMP_DIR/bridge.env" \
        "$APP_CONFIG_DIR/bridge.env" \
        bridge.env \
        0600
    ((WAM_FILE_UPDATED)) && { bridge_changed=1; touch "$STATE_DIR/pending-bridge-restart"; }
    if ((WAM_FILE_PRESERVED)) && [[ -f $APP_CONFIG_DIR/bridge.env ]]; then
        if ! grep -q '^WAYDROID_APPLE_MPRIS_NOTIFICATION_FALLBACK=' "$APP_CONFIG_DIR/bridge.env"; then
            printf 'WARN: preserved %s does not set WAYDROID_APPLE_MPRIS_NOTIFICATION_FALLBACK (defaults to 1/unredacted notifications).\n' \
                "$APP_CONFIG_DIR/bridge.env" >&2
        fi
        if ! grep -q "^WAYDROID_APPLE_MPRIS_CATALOG_ARTWORK=${ARTWORK}$" "$APP_CONFIG_DIR/bridge.env"; then
            printf 'WARN: preserved %s keeps a different WAYDROID_APPLE_MPRIS_CATALOG_ARTWORK setting than requested (%s).\n' \
                "$APP_CONFIG_DIR/bridge.env" "$ARTWORK" >&2
        fi
    fi
    touch "$FEATURE_DIR/bridge"

    # 3. Optional integrations (explicit opt-in only; separate deferred work from failure).
    local optional_failed=0 optional_deferred=0
    if ((FAKE_WIFI)); then
        if ! wam_apply_fake_wifi "$PROJECT_DIR" "$STATE_DIR" "$FEATURE_DIR"; then
            optional_failed=1
        fi
        ((WAM_FAKE_WIFI_DEFERRED)) && optional_deferred=1
    fi

    local resource_args=()
    [[ -n $RESOURCE_RESOLUTION ]] && resource_args+=(--resolution "$RESOURCE_RESOLUTION")
    [[ -n $RESOURCE_MAX_CACHED ]] && resource_args+=(--max-cached-processes "$RESOURCE_MAX_CACHED")
    ((DISABLE_OPTIONAL_PACKAGES)) && resource_args+=(--disable-optional-packages)
    if ((${#resource_args[@]})); then
        if ! wam_apply_resources "$PROJECT_DIR" "$STATE_DIR" "$FEATURE_DIR" "$adb_path" "${resource_args[@]}"; then
            optional_failed=1
        fi
        ((WAM_RESOURCES_DEFERRED)) && optional_deferred=1
    fi

    systemctl --user daemon-reload
    if systemctl --user is-active --quiet waydroid-apple-mpris.service 2>/dev/null; then
        systemctl --user enable waydroid-apple-mpris.service >/dev/null
        if ((bridge_changed)) || [[ -f $STATE_DIR/pending-bridge-restart ]]; then
            systemctl --user restart waydroid-apple-mpris.service
        fi
    else
        systemctl --user enable --now waydroid-apple-mpris.service
    fi
    if ! systemctl --user is-active --quiet waydroid-apple-mpris.service; then
        printf 'waydroid-apple-mpris.service failed to start. Check: systemctl --user status waydroid-apple-mpris.service\n' >&2
        exit 1
    fi
    rm -f -- "$STATE_DIR/pending-bridge-restart"

    if ((container_restart_failed || pipewire_restart_failed || optional_failed)); then
        printf '\nFedora setup incomplete (audio mode: %s): one or more requested steps failed.\n' "$target_mode" >&2
        if ((container_restart_failed)); then
            printf '  Run: sudo systemctl start waydroid-container.service\n' >&2
        fi
        if ((pipewire_restart_failed)); then
            printf '  Run: systemctl --user restart pipewire.service wireplumber.service\n' >&2
        fi
        if ((optional_failed)); then
            printf '  See ERROR messages above for failed optional Waydroid integration(s).\n' >&2
        fi
        exit 1
    fi

    if ((optional_deferred)); then
        printf '\nFedora setup complete (audio mode: %s) with deferred live Waydroid steps (see above).\n' "$target_mode"
    else
        printf '\nFedora setup complete (audio mode: %s).\n' "$target_mode"
    fi
    printf 'Run ./install-fedora.sh --verify to inspect the setup, or --uninstall to undo it.\n'
}

case "$ACTION" in
    install) run_install ;;
    verify) run_verify ;;
    uninstall) run_uninstall ;;
esac
