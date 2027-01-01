# Shared distro-independent shell helpers for waydroid-apple-music installers.
# Sourced by install.sh, uninstall.sh, verify.sh, and install-fedora.sh.

# shellcheck shell=bash
# shellcheck disable=SC2034

wam_init_user_paths() {
    CONFIG_HOME=${XDG_CONFIG_HOME:-"$HOME/.config"}
    STATE_HOME=${XDG_STATE_HOME:-"$HOME/.local/state"}
    CACHE_HOME=${XDG_CACHE_HOME:-"$HOME/.cache"}
    LIB_DIR="$HOME/.local/lib/waydroid-apple-music"
    APP_CONFIG_DIR="$CONFIG_HOME/waydroid-apple-music"
    USER_UNIT_DIR="$CONFIG_HOME/systemd/user"
    PIPEWIRE_DROPIN="$CONFIG_HOME/pipewire/pipewire.conf.d/99-waydroid-apple-music-hires.conf"
}

wam_sha256_file() {
    sha256sum "$1" 2>/dev/null | awk '{print $1}'
}

wam_ensure_private_dir() {
    local dir=$1
    if [[ -L $dir ]]; then
        printf 'Refusing symlink state directory: %s\n' "$dir" >&2
        return 1
    fi
    mkdir -p "$dir"
    chmod 0700 "$dir"
}

wam_has_fedora_state() {
    [[ -d "$STATE_HOME/waydroid-apple-music/fedora" ]]
}

wam_has_ubuntu_state() {
    local root="$STATE_HOME/waydroid-apple-music"
    [[ -d $root ]] || return 1
    if [[ -f $root/installer ]] && [[ $(<"$root/installer") == ubuntu ]]; then
        return 0
    fi
    local item
    for item in \
        backups \
        features \
        service-before \
        service-owned \
        waydroid-config.json \
        wireplumber-settings.tsv; do
        [[ -e "$root/$item" ]] && return 0
    done
    return 1
}

wam_backup_user_file() {
    local backup_dir=$1 path=$2 label=$3 marker backup_file backup_hash_file status expected_backup_hash actual_backup_hash
    marker="$backup_dir/$label.status"
    backup_file="$backup_dir/$label"
    backup_hash_file="$backup_dir/$label.backup-sha256"

    if [[ -L $path ]]; then
        printf 'Refusing symlinked user file: %s\n' "$path" >&2
        return 1
    fi
    if [[ -L $marker || -L $backup_file || -L $backup_hash_file ]]; then
        printf 'Refusing symlinked backup metadata for %s in %s\n' "$label" "$backup_dir" >&2
        return 1
    fi
    if [[ -e $marker ]]; then
        status=$(<"$marker")
        case "$status" in
            present)
                if [[ ! -f $backup_file ]]; then
                    printf 'Backup file missing for %s (%s)\n' "$label" "$backup_file" >&2
                    return 1
                fi
                if [[ -f $backup_hash_file ]]; then
                    expected_backup_hash=$(<"$backup_hash_file")
                    actual_backup_hash=$(wam_sha256_file "$backup_file")
                    if [[ -z $expected_backup_hash || $actual_backup_hash != "$expected_backup_hash" ]]; then
                        printf 'Backup digest mismatch for %s (%s)\n' "$label" "$backup_file" >&2
                        return 1
                    fi
                fi
                ;;
            absent) ;;
            *)
                printf 'Invalid backup marker for %s: %s\n' "$label" "$status" >&2
                return 1
                ;;
        esac
        return 0
    fi
    if [[ -f $path ]]; then
        cp -p -- "$path" "$backup_file"
        wam_sha256_file "$backup_file" >"$backup_hash_file"
        printf 'present\n' >"$marker"
    elif [[ -e $path ]]; then
        printf 'Refusing non-regular user path: %s\n' "$path" >&2
        return 1
    else
        printf 'absent\n' >"$marker"
    fi
}

wam_record_installed_hash() {
    local backup_dir=$1 source=$2 label=$3
    wam_sha256_file "$source" >"$backup_dir/$label.installed-sha256"
}

wam_install_user_file_respecting_edits() {
    local backup_dir=$1 source=$2 dest=$3 label=$4 mode=$5 before_hash="" after_hash=""
    WAM_FILE_UPDATED=0
    WAM_FILE_PRESERVED=0
    wam_backup_user_file "$backup_dir" "$dest" "$label"
    if ! wam_user_file_unmodified "$backup_dir" "$dest" "$label"; then
        printf 'Leaving user-edited file alone: %s\n' "$dest"
        WAM_FILE_PRESERVED=1
        return 0
    fi
    [[ -f $dest ]] && before_hash=$(wam_sha256_file "$dest")
    install -D -m "$mode" "$source" "$dest" || return $?
    after_hash=$(wam_sha256_file "$dest")
    wam_record_installed_hash "$backup_dir" "$dest" "$label"
    if [[ $before_hash != "$after_hash" ]]; then
        WAM_FILE_UPDATED=1
    fi
}

# Returns 0 if current file is safe to install/update:
# - file is absent, OR
# - file matches recorded installed-sha256, OR
# - no installed-sha256 exists yet AND marker is 'present' with backup-sha256 matching current file.
# Returns 1 if file is a symlink, modified externally, or has incomplete ownership evidence.
wam_user_file_unmodified() {
    local backup_dir=$1 path=$2 label=$3 expected_file current_hash expected_hash marker backup_hash_file status
    expected_file="$backup_dir/$label.installed-sha256"
    marker="$backup_dir/$label.status"
    backup_hash_file="$backup_dir/$label.backup-sha256"

    if [[ -L $path ]]; then
        return 1
    fi
    [[ -f $path ]] || return 0
    current_hash=$(wam_sha256_file "$path")
    if [[ -f $expected_file ]]; then
        expected_hash=$(<"$expected_file")
        [[ -n $expected_hash && $current_hash == "$expected_hash" ]]
        return $?
    fi
    # Missing installed-sha256: allow ONLY when freshly backed up from an unmodified preexisting file.
    if [[ -f $marker && -f $backup_hash_file ]]; then
        status=$(<"$marker")
        expected_hash=$(<"$backup_hash_file")
        [[ $status == present && -n $expected_hash && $current_hash == "$expected_hash" ]]
        return $?
    fi
    return 1
}

# Restores or removes a backed-up user file only if it still matches our
# recorded installed SHA-256. Consumes resolved markers/backups once.
# Sets WAM_RESTORE_RESULT to one of:
#   none | restored | removed | skipped_missing | skipped_no_hash | skipped_changed |
#   skipped_symlink | skipped_invalid | skipped_corrupt_backup
wam_restore_user_file() {
    local backup_dir=$1 path=$2 label=$3 marker backup_file backup_hash_file expected_file
    local current_hash expected_hash status expected_backup_hash actual_backup_hash
    WAM_RESTORE_RESULT=none
    marker="$backup_dir/$label.status"
    backup_file="$backup_dir/$label"
    backup_hash_file="$backup_dir/$label.backup-sha256"
    [[ -e $marker || -L $marker ]] || return 0
    if [[ -L $marker || ! -f $marker ]]; then
        printf 'Leaving file alone because its backup marker is invalid: %s\n' "$path"
        WAM_RESTORE_RESULT=skipped_invalid
        return 0
    fi
    status=$(<"$marker")
    if [[ $status != present && $status != absent ]]; then
        printf 'Leaving file alone because its backup marker is damaged (%s): %s\n' "$status" "$path"
        WAM_RESTORE_RESULT=skipped_invalid
        return 0
    fi
    expected_file="$backup_dir/$label.installed-sha256"
    if [[ -L $path ]]; then
        printf 'Leaving symlinked user file alone: %s\n' "$path"
        WAM_RESTORE_RESULT=skipped_symlink
        return 0
    fi
    if [[ ! -f $path ]]; then
        printf 'Leaving user-removed file alone: %s\n' "$path"
        WAM_RESTORE_RESULT=skipped_missing
        return 0
    fi
    if [[ ! -f $expected_file ]]; then
        printf 'Leaving file alone because its install hash is missing: %s\n' "$path"
        WAM_RESTORE_RESULT=skipped_no_hash
        return 0
    fi
    current_hash=$(wam_sha256_file "$path")
    expected_hash=$(<"$expected_file")
    if [[ -z $expected_hash || $current_hash != "$expected_hash" ]]; then
        printf 'Leaving user-changed file alone: %s\n' "$path"
        WAM_RESTORE_RESULT=skipped_changed
        return 0
    fi
    if [[ $status == present ]]; then
        if [[ -L $backup_file || ! -f $backup_file ]]; then
            printf 'Leaving file alone because its backup copy is missing or invalid: %s\n' "$path"
            WAM_RESTORE_RESULT=skipped_corrupt_backup
            return 0
        fi
        if [[ -f $backup_hash_file ]]; then
            expected_backup_hash=$(<"$backup_hash_file")
            actual_backup_hash=$(wam_sha256_file "$backup_file")
            if [[ -z $expected_backup_hash || $actual_backup_hash != "$expected_backup_hash" ]]; then
                printf 'Leaving file alone because its backup digest does not match: %s\n' "$path"
                WAM_RESTORE_RESULT=skipped_corrupt_backup
                return 0
            fi
        fi
        install -D -m "$(stat -c '%a' "$backup_file")" "$backup_file" "$path"
        rm -f -- "$marker" "$expected_file" "$backup_file" "$backup_hash_file"
        WAM_RESTORE_RESULT=restored
    else
        rm -f -- "$path"
        rm -f -- "$marker" "$expected_file" "$backup_file" "$backup_hash_file"
        WAM_RESTORE_RESULT=removed
    fi
}

wam_capture_service_state() {
    local state_dir=$1 before_enabled before_active
    if [[ ! -e $state_dir/service-before ]]; then
        before_enabled=$(systemctl --user is-enabled waydroid-apple-mpris.service 2>/dev/null || true)
        before_active=$(systemctl --user is-active waydroid-apple-mpris.service 2>/dev/null || true)
        printf '%s\n%s\n' "${before_enabled:-not-found}" "${before_active:-inactive}" \
            >"$state_dir/service-before"
    fi
    touch "$state_dir/service-owned"
}

wam_disable_owned_service() {
    local state_dir=$1
    WAM_SERVICE_PENDING=0
    if [[ ! -f $state_dir/service-owned && ! -f $state_dir/service-before && ! -f $state_dir/features/bridge ]]; then
        return 0
    fi
    if ! systemctl --user disable --now waydroid-apple-mpris.service >/dev/null 2>&1; then
        # Ignore only if unit does not exist / is already inactive and not enabled.
        if systemctl --user is-active --quiet waydroid-apple-mpris.service 2>/dev/null || \
           systemctl --user is-enabled --quiet waydroid-apple-mpris.service 2>/dev/null; then
            printf 'Warning: failed to disable or stop waydroid-apple-mpris.service.\n' >&2
            WAM_SERVICE_PENDING=1
            return 0
        fi
    fi
    rm -f -- "$state_dir/features/bridge"
}

wam_restore_service_state() {
    local state_dir=$1 before_enabled=not-found before_active=inactive failed=0
    WAM_SERVICE_RESTORE_PENDING=0
    if [[ ! -f $state_dir/service-before ]]; then
        rm -f -- "$state_dir/service-owned"
        return 0
    fi
    before_enabled=$(sed -n '1p' "$state_dir/service-before")
    before_active=$(sed -n '2p' "$state_dir/service-before")
    if [[ $before_enabled == enabled ]]; then
        if ! systemctl --user enable waydroid-apple-mpris.service >/dev/null 2>&1; then
            printf 'Warning: failed to re-enable previous waydroid-apple-mpris.service.\n' >&2
            failed=1
        fi
    fi
    if [[ $before_active == active ]]; then
        if ! systemctl --user start waydroid-apple-mpris.service >/dev/null 2>&1; then
            printf 'Warning: failed to restart previous waydroid-apple-mpris.service.\n' >&2
            failed=1
        fi
    fi
    if ((failed)); then
        WAM_SERVICE_RESTORE_PENDING=1
    else
        rm -f -- "$state_dir/service-before" "$state_dir/service-owned"
    fi
}

wam_write_bridge_env() {
    local destination=$1 artwork=$2 force_volume=$3 watchdog=$4 adb_path=$5
    cat >"$destination" <<EOF
WAYDROID_APPLE_MPRIS_CATALOG_ARTWORK=$artwork
WAYDROID_APPLE_MPRIS_FORCE_VOLUME=$force_volume
WAYDROID_APPLE_MPRIS_AUDIO_WATCHDOG=$watchdog
WAYDROID_APPLE_MPRIS_WATCHDOG_GRACE=1.0
WAYDROID_APPLE_MPRIS_ADB=$adb_path
EOF
}

wam_waydroid_session_running() {
    local status_out
    status_out=$(waydroid status 2>/dev/null || true)
    grep -q 'Session:[[:space:]]*RUNNING' <<<"$status_out"
}

# Inspects the actual Waydroid container kernel.pid_max without modifying host
# or container state. Never flags a high host pid_max when the container itself
# enforces <= 65535.
# Args: <session_running: 0|1> [adb_path] [adb_serial]
# Sets: WAM_PID_MAX_STATUS (ok | warn_high | unchecked_stopped | unchecked_unavailable),
#       WAM_CONTAINER_PID_MAX, WAM_HOST_PID_MAX
wam_check_container_pid_max() {
    local running=${1:-0} adb_path=${2:-} serial=${3:-}
    local host_file=${WAM_HOST_PID_MAX_FILE:-/proc/sys/kernel/pid_max}
    local raw=""
    WAM_PID_MAX_STATUS=unchecked_unavailable
    WAM_CONTAINER_PID_MAX=""
    WAM_HOST_PID_MAX=""

    if [[ -r $host_file ]]; then
        raw=$(tr -d '\r\n[:space:]' <"$host_file" 2>/dev/null || true)
        [[ $raw =~ ^[0-9]+$ ]] && WAM_HOST_PID_MAX=$raw
    fi

    if (( ! running )); then
        WAM_PID_MAX_STATUS=unchecked_stopped
        return 0
    fi

    if [[ -n $adb_path && -x $adb_path && -n $serial ]]; then
        raw=$(timeout 5s "$adb_path" -s "$serial" shell cat /proc/sys/kernel/pid_max 2>/dev/null | tr -d '\r\n[:space:]' || true)
        if [[ $raw =~ ^[0-9]+$ ]]; then
            WAM_CONTAINER_PID_MAX=$raw
            if ((WAM_CONTAINER_PID_MAX <= 65535)); then
                WAM_PID_MAX_STATUS=ok
            else
                WAM_PID_MAX_STATUS=warn_high
            fi
            return 0
        fi
    fi

    WAM_PID_MAX_STATUS=unchecked_unavailable
    return 0
}

wam_discover_waydroid_ip() {
    local py=${WAM_PYTHON:-/usr/bin/python3}
    local script_dir="${PROJECT_DIR:-$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)}/scripts"
    local lease_args=()
    [[ -n ${WAM_LEASES_FILE:-} ]] && lease_args=(--leases-file "$WAM_LEASES_FILE")
    "$py" "$script_dir/waydroid_adb.py" discover "${lease_args[@]}" 2>/dev/null || true
}

wam_validate_resource_flags() {
    local project_dir=$1 resolution=$2 max_cached=$3
    local py=${WAM_PYTHON:-/usr/bin/python3}
    [[ -n $resolution || -n $max_cached ]] || return 0
    "$py" - "$project_dir/scripts" "$resolution" "$max_cached" <<'PY'
import sys

scripts_dir, res, mc = sys.argv[1], sys.argv[2], sys.argv[3]
sys.path.insert(0, scripts_dir)
import waydroid_resources as wr

try:
    if res:
        wr.parse_resolution(res)
    if mc:
        wr.parse_max_cached(mc)
except ValueError as err:
    print(f"Invalid resource optimization option: {err}", file=sys.stderr)
    raise SystemExit(2)
PY
}

wam_installer_command() {
    local project_dir=$1
    local name
    name=$(basename -- "${0:-}")
    case "$name" in
        install-fedora.sh|install.sh)
            printf '%q' "$project_dir/$name"
            ;;
        *)
            printf '%q' "$project_dir/install.sh"
            ;;
    esac
}

wam_apply_fake_wifi() {
    local project_dir=$1 state_dir=$2 feature_dir=$3
    local state_file="$state_dir/waydroid-fake-wifi.json"
    local py=${WAM_PYTHON:-/usr/bin/python3}
    local installer_cmd
    installer_cmd=$(wam_installer_command "$project_dir")
    WAM_FAKE_WIFI_DEFERRED=0
    if wam_waydroid_session_running; then
        if "$py" "$project_dir/scripts/waydroid_config.py" \
            fake-wifi apply \
            --state "$state_file"; then
            touch "$feature_dir/fake-wifi"
            rm -f -- "$state_dir/pending-fake-wifi"
            return 0
        fi
        printf 'ERROR: Waydroid Wi-Fi emulation failed.\n' >&2
        printf 'After resolving the error while Waydroid is running, run:\n' >&2
        printf '  %s --fake-wifi\n' "$installer_cmd" >&2
        return 1
    fi
    WAM_FAKE_WIFI_DEFERRED=1
    printf 'fake-wifi\n' >"$state_dir/pending-fake-wifi"
    printf 'Deferred: Waydroid is currently stopped; skipping live Wi-Fi emulation for now.\n'
    printf 'After starting Waydroid, run:\n'
    printf '  %s --fake-wifi\n' "$installer_cmd"
    return 0
}

# Sets WAM_FAKE_WIFI_PENDING=1 if restoration could not finish and state must be kept.
wam_restore_fake_wifi() {
    local project_dir=$1 state_dir=$2
    local state_file="$state_dir/waydroid-fake-wifi.json"
    local py=${WAM_PYTHON:-/usr/bin/python3}
    WAM_FAKE_WIFI_PENDING=0
    rm -f -- "$state_dir/pending-fake-wifi"
    [[ -f $state_file ]] || return 0
    if ! "$py" "$project_dir/scripts/waydroid_config.py" \
        fake-wifi restore \
        --state "$state_file"; then
        printf 'Warning: could not restore Waydroid Wi-Fi emulation (is Waydroid running?).\n' >&2
        printf 'Keeping %s so you can run:\n' "$state_file" >&2
        printf '  python3 %q fake-wifi restore --state %q\n' \
            "$project_dir/scripts/waydroid_config.py" \
            "$state_file" >&2
        WAM_FAKE_WIFI_PENDING=1
    elif [[ -f $state_file ]]; then
        WAM_FAKE_WIFI_PENDING=1
    fi
}

# Mode: "add" (merge deferred args into marker) or "resolve" (remove applied args from marker).
wam_update_pending_resources() {
    local mode=$1 marker=$2
    shift 2
    local py=${WAM_PYTHON:-/usr/bin/python3}
    "$py" - "$mode" "$marker" "$@" <<'PY'
import os
import sys
import tempfile
from pathlib import Path

mode = sys.argv[1]
marker = Path(sys.argv[2])
incoming = sys.argv[3:]

VALUE_FLAGS = {"--resolution", "--max-cached-processes"}
BOOL_FLAGS = {"--disable-optional-packages"}
MULTI_VALUE_FLAGS = {"--package"}


def parse_tokens(tokens):
    values = {}
    bools = set()
    packages = []
    unknown = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in VALUE_FLAGS and i + 1 < len(tokens):
            values[tok] = tokens[i + 1]
            i += 2
        elif tok in BOOL_FLAGS:
            bools.add(tok)
            i += 1
        elif tok in MULTI_VALUE_FLAGS and i + 1 < len(tokens):
            pkg = tokens[i + 1]
            if pkg not in packages:
                packages.append(pkg)
            i += 2
        else:
            if tok:
                unknown.append(tok)
            i += 1
    return values, bools, packages, unknown


def serialize(values, bools, packages, unknown):
    out = []
    for flag in ("--resolution", "--max-cached-processes"):
        if flag in values:
            out.extend([flag, values[flag]])
    if "--disable-optional-packages" in bools:
        out.append("--disable-optional-packages")
    for pkg in packages:
        out.extend(["--package", pkg])
    out.extend(unknown)
    return out


existing_tokens = []
if marker.is_file():
    existing_tokens = [
        line.strip()
        for line in marker.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

cur_vals, cur_bools, cur_pkgs, cur_unknown = parse_tokens(existing_tokens)
inc_vals, inc_bools, inc_pkgs, inc_unknown = parse_tokens(incoming)

if mode == "add":
    cur_vals.update(inc_vals)
    cur_bools.update(inc_bools)
    for pkg in inc_pkgs:
        if pkg not in cur_pkgs:
            cur_pkgs.append(pkg)
    for tok in inc_unknown:
        if tok not in cur_unknown:
            cur_unknown.append(tok)
elif mode == "resolve":
    for flag in inc_vals:
        cur_vals.pop(flag, None)
    for flag in inc_bools:
        cur_bools.discard(flag)
    if "--disable-optional-packages" in inc_bools:
        cur_pkgs.clear()
    elif inc_pkgs:
        cur_pkgs = [p for p in cur_pkgs if p not in inc_pkgs]
else:
    raise SystemExit(f"Unsupported pending resource mode: {mode}")

remaining = serialize(cur_vals, cur_bools, cur_pkgs, cur_unknown)
if remaining:
    marker.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=marker.parent,
            prefix=f".{marker.name}.tmp.",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write("\n".join(remaining) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, marker)
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
else:
    marker.unlink(missing_ok=True)
PY
}

wam_apply_resources() {
    local project_dir=$1 state_dir=$2 feature_dir=$3 adb_path=$4
    shift 4
    local state_file="$state_dir/waydroid-resources.json"
    local py=${WAM_PYTHON:-/usr/bin/python3}
    local installer_cmd
    installer_cmd=$(wam_installer_command "$project_dir")
    WAM_RESOURCES_DEFERRED=0
    (($#)) || return 0
    if wam_waydroid_session_running; then
        if "$py" "$project_dir/scripts/waydroid_resources.py" \
            --state "$state_file" \
            --adb "$adb_path" \
            apply "$@"; then
            touch "$feature_dir/waydroid-resources"
            if [[ -f $state_dir/pending-waydroid-resources ]]; then
                wam_update_pending_resources resolve "$state_dir/pending-waydroid-resources" "$@"
            fi
            return 0
        fi
        printf 'ERROR: Waydroid resource optimizations failed.\n' >&2
        printf 'After resolving the error while Waydroid is running with ADB approved, run:\n' >&2
        printf '  %s' "$installer_cmd" >&2
        printf ' %q' "$@" >&2
        printf '\n' >&2
        return 1
    fi
    WAM_RESOURCES_DEFERRED=1
    wam_update_pending_resources add "$state_dir/pending-waydroid-resources" "$@"
    local pending_args=("$@")
    if [[ -f $state_dir/pending-waydroid-resources ]]; then
        mapfile -t pending_args <"$state_dir/pending-waydroid-resources"
    fi
    printf 'Deferred: Waydroid is currently stopped; skipping live resource optimizations for now.\n'
    printf 'After starting Waydroid and approving ADB, run:\n'
    printf '  %s' "$installer_cmd"
    printf ' %q' "${pending_args[@]}"
    printf '\n'
    return 0
}

# Sets WAM_RESOURCES_PENDING=1 if restoration could not finish and state must be kept.
wam_restore_resources() {
    local project_dir=$1 state_dir=$2 adb_path=${3:-}
    local state_file="$state_dir/waydroid-resources.json"
    local adb_args=()
    local py=${WAM_PYTHON:-/usr/bin/python3}
    WAM_RESOURCES_PENDING=0
    rm -f -- "$state_dir/pending-waydroid-resources"
    [[ -f $state_file ]] || return 0
    [[ -n $adb_path ]] && adb_args=(--adb "$adb_path")
    if ! "$py" "$project_dir/scripts/waydroid_resources.py" \
        --state "$state_file" \
        "${adb_args[@]}" \
        restore; then
        printf 'Warning: could not restore Waydroid resource optimizations (is Waydroid running with ADB approved?).\n' >&2
        printf 'Keeping %s so you can run:\n' "$state_file" >&2
        printf '  python3 %q --state %q restore\n' \
            "$project_dir/scripts/waydroid_resources.py" \
            "$state_file" >&2
        WAM_RESOURCES_PENDING=1
    elif [[ -f $state_file ]]; then
        WAM_RESOURCES_PENDING=1
    fi
}
