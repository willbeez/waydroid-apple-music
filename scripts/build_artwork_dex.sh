#!/usr/bin/env bash
set -Eeuo pipefail

# Reproducibly build src/waydroid_media_artwork.dex from
# src/android/MediaSessionArtworkHelper.java using pinned Android SDK tools.
#
# End users never need to run this script: the prebuilt compact DEX is shipped
# in src/waydroid_media_artwork.dex and installed alongside the MPRIS bridge.
#
# Pinned toolchain baseline (verified reproducible):
#   - javac release target: 11 (verified with OpenJDK javac 21.0.13.1)
#   - Android SDK platform: android-33 (android.jar)
#   - Android Build-Tools d8: 33.0.1 (--min-api 28 --release)

PROJECT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
SOURCE_FILE="$PROJECT_DIR/src/android/MediaSessionArtworkHelper.java"
OUTPUT_DEX="$PROJECT_DIR/src/waydroid_media_artwork.dex"

PINNED_ANDROID_API=33
PINNED_BUILD_TOOLS=33.0.1
PINNED_MIN_API=28
PINNED_JAVA_RELEASE=11

ANDROID_SDK_ROOT=${ANDROID_SDK_ROOT:-${ANDROID_HOME:-"$HOME/dev/Android/sdk"}}
ANDROID_JAR=${ANDROID_JAR:-"$ANDROID_SDK_ROOT/platforms/android-${PINNED_ANDROID_API}/android.jar"}
D8_BIN=${D8_BIN:-"$ANDROID_SDK_ROOT/build-tools/${PINNED_BUILD_TOOLS}/d8"}
JAVAC_BIN=${JAVAC_BIN:-$(command -v javac || true)}

CHECK_ONLY=0
while (($#)); do
    case "$1" in
        --check) CHECK_ONLY=1 ;;
        -h|--help)
            cat <<EOF
Usage: $0 [--check]

Builds $OUTPUT_DEX reproducibly from $SOURCE_FILE.
With --check, builds into a temporary directory and verifies byte-for-byte
equality with the committed DEX without modifying the working tree.

Pinned toolchain:
  javac --release $PINNED_JAVA_RELEASE
  android.jar: platforms/android-$PINNED_ANDROID_API/android.jar
  d8: build-tools/$PINNED_BUILD_TOOLS/d8 (--min-api $PINNED_MIN_API --release)
EOF
            exit 0
            ;;
        *)
            printf 'Unknown option: %s\n' "$1" >&2
            exit 2
            ;;
    esac
    shift
done

if [[ ! -f $SOURCE_FILE ]]; then
    printf 'Source file not found: %s\n' "$SOURCE_FILE" >&2
    exit 1
fi
if [[ -z $JAVAC_BIN || ! -x $JAVAC_BIN ]]; then
    printf 'javac is required to rebuild the DEX helper.\n' >&2
    exit 1
fi
if [[ ! -f $ANDROID_JAR ]]; then
    printf 'Pinned Android SDK platform jar not found: %s\n' "$ANDROID_JAR" >&2
    printf 'Set ANDROID_SDK_ROOT (expected platforms/android-%s/android.jar).\n' "$PINNED_ANDROID_API" >&2
    exit 1
fi
if [[ ! -x $D8_BIN ]]; then
    printf 'Pinned d8 tool not found: %s\n' "$D8_BIN" >&2
    printf 'Set ANDROID_SDK_ROOT (expected build-tools/%s/d8).\n' "$PINNED_BUILD_TOOLS" >&2
    exit 1
fi

TEMP_DIR=$(mktemp -d)
trap 'rm -rf -- "$TEMP_DIR"' EXIT

build_once() {
    local run_dir=$1
    mkdir -p "$run_dir/classes" "$run_dir/dex"
    "$JAVAC_BIN" \
        -encoding UTF-8 \
        --release "$PINNED_JAVA_RELEASE" \
        -Xlint:all \
        -Werror \
        -cp "$ANDROID_JAR" \
        -d "$run_dir/classes" \
        "$SOURCE_FILE"

    local class_files=()
    while IFS= read -r -d '' f; do
        class_files+=("$f")
    done < <(find "$run_dir/classes" -type f -name '*.class' -print0 | sort -z)

    if ((${#class_files[@]} == 0)); then
        printf 'No compiled class files produced.\n' >&2
        exit 1
    fi

    "$D8_BIN" \
        --release \
        --min-api "$PINNED_MIN_API" \
        --lib "$ANDROID_JAR" \
        --output "$run_dir/dex" \
        "${class_files[@]}"
}

build_once "$TEMP_DIR/run1"
build_once "$TEMP_DIR/run2"

DEX1="$TEMP_DIR/run1/dex/classes.dex"
DEX2="$TEMP_DIR/run2/dex/classes.dex"
HASH1=$(sha256sum "$DEX1" | awk '{print $1}')
HASH2=$(sha256sum "$DEX2" | awk '{print $1}')

if [[ $HASH1 != "$HASH2" ]]; then
    printf 'Reproducibility check failed: run1=%s run2=%s\n' "$HASH1" "$HASH2" >&2
    exit 1
fi

SIZE=$(stat -c '%s' "$DEX1")
printf 'Toolchain:\n'
printf '  javac: %s\n' "$("$JAVAC_BIN" -version 2>&1)"
printf '  d8 (%s): %s\n' "$PINNED_BUILD_TOOLS" "$("$D8_BIN" --version 2>&1 | head -n 1)"
printf '  android.jar: android-%s\n' "$PINNED_ANDROID_API"
printf 'Built DEX: %s bytes, SHA-256: %s (reproducibility verified)\n' "$SIZE" "$HASH1"

if ((CHECK_ONLY)); then
    if [[ ! -f $OUTPUT_DEX ]]; then
        printf 'Committed DEX missing: %s\n' "$OUTPUT_DEX" >&2
        exit 1
    fi
    EXISTING_HASH=$(sha256sum "$OUTPUT_DEX" | awk '{print $1}')
    if [[ $EXISTING_HASH != "$HASH1" ]]; then
        printf 'Committed DEX mismatch: committed=%s rebuilt=%s\n' "$EXISTING_HASH" "$HASH1" >&2
        exit 1
    fi
    printf 'OK: committed %s matches reproducible build.\n' "$OUTPUT_DEX"
else
    install -m 0644 "$DEX1" "$OUTPUT_DEX"
    printf 'Wrote %s\n' "$OUTPUT_DEX"
fi
