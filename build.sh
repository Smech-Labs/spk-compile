#!/bin/bash
# build.sh -- build SmechOS on any Linux distro. No container, no Docker or
# Podman: spk-compile.py cross-builds every file in the image with the
# SmechOS cross toolchain (x86_64-smechos-linux-gnu) and takes nothing from
# the build machine except host tools. See HOST_AGNOSTIC.md.
#
# USAGE
#   ./build.sh [profile] [spk-compile options...]
#
#   ./build.sh                                   # smechos-plasma-live, all phases
#   ./build.sh smechos-plasma-live --phase kde   # one phase
#   ./build.sh smechos-plasma-live --iso live    # pack the ISO from the built root
#   ./build.sh --preflight                       # only check the build machine
#
# ENVIRONMENT (all optional)
#   SMECHOS_TOOLCHAIN_PREFIX  unpacked cross toolchain
#                             (default in spk-compile.py: ~smech/x-tools/x86_64-smechos-linux-gnu)
#   SMECHOS_TARGET            build root           (default /mnt/smechos_build_root)
#   SMECHOS_BUILD_TMP         temp tree            (default /mnt/smechos_build_tmp)
#   SMECHOS_STAMP_DIR         phase stamps         (default /mnt/spk-compile-sources/.stamps)
#   SMECHOS_PLASMA_SERIES     Plasma minor series  (default 6.8, the RC4 freeze)
#   Any other SMECHOS_* variable is passed through to spk-compile.py as well.
#
# The build needs root (it creates device nodes and mounts). When run as a
# normal user this script uses sudo, or doas if there is no sudo, and passes
# the SMECHOS_* variables through explicitly, so it works whatever the
# distro's sudo env_reset policy is.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SPK="$HERE/spk-compile.py"

if [ $# -ge 1 ] && [[ "$1" != -* ]]; then
    PROFILE="$1"; shift
else
    PROFILE="smechos-plasma-live"
fi
TARGET="${SMECHOS_TARGET:-/mnt/smechos_build_root}"

PY="$(command -v python3 || true)"
[ -n "$PY" ] || { echo "build.sh: python3 is required" >&2; exit 1; }

# Root: run directly, or through sudo/doas with SMECHOS_* passed via env(1).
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
        echo "build.sh: not root and neither sudo nor doas is installed" >&2
        exit 1
    fi
}

# --preflight on its own: just report.
for a in "$@"; do
    if [ "$a" = "--preflight" ]; then
        as_root "$PY" "$SPK" --preflight
        exit $?
    fi
done

echo "[build.sh] host: $(. /etc/os-release 2>/dev/null; echo "${PRETTY_NAME:-unknown}")"
echo "[build.sh] profile: $PROFILE  target: $TARGET  extra: $*"

echo "[build.sh] preflight"
as_root "$PY" "$SPK" --preflight

as_root mkdir -p "$TARGET"
as_root "$PY" "$SPK" "$PROFILE" --target "$TARGET" "$@"
