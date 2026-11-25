#!/bin/bash
# build-one.sh -- rebuild a single KDE package into an existing SmechOS
# build root, on any Linux distro, without rebuilding the whole distribution.
#
# Most open issues on the tracker are "package X was never added to the
# component list in spk-compile.py". The code change is one line; the
# expensive part is verifying it. This script is the cheap path: it builds
# just that package and installs it into a build root you already have.
#
# HOW IT WORKS
#
# It runs `spk-compile.py --one`, which builds the package exactly as the
# full build's kde phase does: the same SmechOS cross toolchain
# (x86_64-smechos-linux-gnu), cross environment, source patches and
# per-package CMake flags (_kde_pkg). There is no container and no Ubuntu
# image: nothing from the build machine ends up in the output.
#
# REQUIREMENTS
#
#   - the build root of a previous full build (./build.sh). An extracted ISO
#     will not do: the image ships no headers or .pc files, which a cross
#     build needs.
#   - that build's temp tree (SMECHOS_BUILD_TMP, default
#     /mnt/smechos_build_tmp): it holds the host Qt tools (qt6-host-install).
#   - the cross toolchain (SMECHOS_TOOLCHAIN_PREFIX) and root via sudo/doas.
#
# USAGE
#   ./build-one.sh <package> <version> [build-root] [--gear|--kf6]
#
#   ./build-one.sh spectacle 6.8.0
#   ./build-one.sh konsole 25.08.3 --gear
#   ./build-one.sh kpty 6.31.0 /mnt/smechos_build_root --kf6
#
# Plasma packages live under stable/plasma/<ver>/ (default). KDE Gear
# applications (Konsole, Dolphin, ...) live under stable/release-service/
# <ver>/src/ and use a completely different version series: pass --gear.
# Frameworks live under stable/frameworks/<major.minor>/: pass --kf6.
#
# The build root defaults to $SMECHOS_TARGET, else /mnt/smechos_build_root.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SPK="$HERE/spk-compile.py"

TRACK="plasma"
POS=()
for a in "$@"; do
    case "$a" in
        --gear) TRACK="gear" ;;
        --kf6)  TRACK="kf6" ;;
        -h|--help) POS=(); break ;;
        -*) echo "build-one.sh: unknown option $a" >&2; exit 1 ;;
        *)  POS+=("$a") ;;
    esac
done

if [ "${#POS[@]}" -lt 2 ]; then
    sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//'
    exit 1
fi
PKG="${POS[0]}"
VER="${POS[1]}"
ROOT="${POS[2]:-${SMECHOS_TARGET:-/mnt/smechos_build_root}}"

PY="$(command -v python3 || true)"
[ -n "$PY" ] || { echo "build-one.sh: python3 is required" >&2; exit 1; }

as_root() {
    if [ "$(id -u)" -eq 0 ]; then
        "$@"
        return
    fi
    local vars=()
    while IFS='=' read -r name _; do
        vars+=("$name=${!name}")
    done < <(env | grep -E '^SMECHOS_[A-Z0-9_]*=' || true)
    if command -v sudo >/dev/null; then
        sudo env ${vars[@]+"${vars[@]}"} "$@"
    elif command -v doas >/dev/null; then
        doas env ${vars[@]+"${vars[@]}"} "$@"
    else
        echo "build-one.sh: not root and neither sudo nor doas is installed" >&2
        exit 1
    fi
}

echo "package    : $PKG-$VER  (track: $TRACK)"
echo "build root : $ROOT"

as_root "$PY" "$SPK" --target "$ROOT" --one "$PKG" "$VER" --track "$TRACK"

echo
echo "Done. $PKG-$VER installed into $ROOT"
echo "Next: pack the ISO and boot-test it --"
echo "  SMECHOS_TARGET=$ROOT ./build.sh smechos-plasma-live --iso live"
echo "  qemu-system-x86_64 -enable-kvm -m 4096 -smp 4 -machine q35 \\"
echo "      -cdrom $(dirname "$ROOT")/smechos-iso-output/smechos-plasma-live.iso \\"
echo "      -device virtio-vga-gl -display egl-headless,gl=on -vnc :1"
