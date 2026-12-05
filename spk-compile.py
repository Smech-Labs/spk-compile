#!/usr/bin/env python3
"""
spk-compile -- SmechOS/SmechVisor sovereign build orchestrator (Project SmechDeployV2)

Standalone Python 3, standard library only (no pip, no venv). All build phases
are implemented inline -- no external scripts required. It runs inside the
smechos-builder container image (Dockerfile.build) with the SmechOS cross
toolchain mounted; see the note below this docstring. SmechDeploy (the old
script collection) is retired; this file IS the build system.

Profiles: smechos-plasma-live, smechvisor, smechos-rc4-minimal

Usage:
    python3 spk-compile.py smechos-plasma-live             # full SmechOS live build (glibc/systemd)
    python3 spk-compile.py smechos-plasma-live --phase kde # single phase
    python3 spk-compile.py smechos-plasma-live --iso live  # build KDE Plasma live ISO
    python3 spk-compile.py smechvisor                      # full SmechVisor build
    python3 spk-compile.py smechvisor --phase kernel
    python3 spk-compile.py smechvisor --iso install        # build install ISO
    python3 spk-compile.py smechvisor --iso shim           # build deploy shim ISO
    python3 spk-compile.py smechos-rc4-minimal             # small RC4-track rootfs for boot tests
    python3 spk-compile.py --list smechos-plasma-live      # list phases
    python3 spk-compile.py --version
"""

# Where it runs (as of 2026-10-30): inside the smechos-builder podman image
# (Dockerfile.build; the ff variant adds native tic/infocmp/gcc/make), with the
# SmechOS cross toolchain (crosstool-NG, GCC 14.2.0, glibc 2.41) mounted from
# /home/smech/x-tools, and the build root, build tmp, source cache and ISO
# output directories bind-mounted from the host.
#
# The build root (/mnt/smechos_build_root) needs ~60-80 GB free. It can be a
# plain directory on a big disk (the current setup), or a loop-mounted image
# if you want it kept off your host filesystem:
#
#   dd if=/dev/zero of=smechos_build.img bs=1G count=80
#   mkfs.ext4 smechos_build.img
#   sudo mount -o loop smechos_build.img /mnt/smechos_build_root
#
# Never leave /proc (or any other pseudo-filesystem) mounted inside the build
# root: the per-component manifest scan walks the whole tree and records
# /proc/<pid>/... as package files.

import argparse
import filecmp
import glob
import gzip
import json
import os
import re
import sys
import subprocess
import shutil
import socket
import urllib.request
import time
import textwrap
import struct
import zlib

# ── Network: force IPv4 ──────────────────────────────────────────────────────
#
# This build host's outbound IPv6 is a routing black hole, not a slow or
# flaky path -- confirmed directly with a raw TCP connect to a real
# destination address (gitlab.freedesktop.org's Fastly-fronted IPv6
# endpoint): zero response of any kind (no RST, no ICMP unreachable) for as
# long as the attempt is left running. `curl` against the exact same URL
# succeeds in under a second because it races IPv4 and IPv6 concurrently
# (Happy Eyeballs) and just uses whichever answers first; Python's
# socket.create_connection() has no such racing -- it walks getaddrinfo()'s
# result list in order and tries each sequentially, and getaddrinfo()
# returns IPv6 addresses first by default. With 4+ dead IPv6 addresses each
# eating a full per-attempt timeout before ever reaching a working IPv4
# one, a single download() call was measured taking minutes just to fall
# through to an address that actually works.
#
# This is every download in the whole pipeline (download() uses
# urllib.request under the hood) on every real build, not a one-off fluke --
# worth fixing at the root rather than re-discovering it per phase. Monkey-
# patching socket.getaddrinfo() to drop AF_INET6 results is the standard,
# well-known fix for exactly this class of problem. Global and permanent
# for this process's lifetime (not scoped to download() specifically): there
# is no legitimate need for outbound IPv6 anywhere else in this script
# either, and forcing IPv4 is a harmless, strictly-safer default even on a
# host where IPv6 happens to work fine.
_real_getaddrinfo = socket.getaddrinfo
def _ipv4_only_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    return _real_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)
socket.getaddrinfo = _ipv4_only_getaddrinfo

# ── Version & constants ───────────────────────────────────────────────────────

VERSION = "2.2.39"
DEFAULT_TARGET = "/mnt/smechos_build_root"
# Disk-backed, NOT /tmp: this host's /tmp is a 6.8G tmpfs (RAM-backed), and
# a heavy parallel Qt6/KDE compile blows straight through that -- hit real
# "Disk quota exceeded" errors on GCC's own .s/PCH temp files mid-build.
# /mnt is on the 887G root disk (about 146G free on 2026-10-30). See also
# TMPDIR in build_env_glibc() -- BUILD_TMP alone doesn't cover GCC's OWN internal
# temp files (those follow $TMPDIR, independently of where source is
# extracted/built).
BUILD_TMP  = "/mnt/smechos_build_tmp"
STAMP_DIR  = "/mnt/spk-compile-sources/.stamps"  # persistent across reboots

# Debian/Ubuntu's multiarch library path convention, inherited from the
# build container (not upstream glibc's own default, and not what Fedora
# or Arch use). Declared as a contract in SABI.md section 2, not just an
# accident of the container image -- reference this constant rather than
# hardcoding the literal string, so a future triplet change (e.g. once the
# RC4 cross-toolchain/custom-glibc work lands) is a one-line change here
# instead of a many-site hunt.
MULTIARCH_TRIPLET = "x86_64-linux-gnu"

# RC4/FNDE cross-toolchain (crosstool-ng 1.27.0, built 2026-09-30/10-01):
# binutils 2.43.1 + GCC 14.2.0 + glibc 2.41, all compiled from checksum-
# verified upstream source (see SABI.md section 1). Verified end-to-end via
# verify_toolchain.sh -- compiles and correctly *runs* C/C++, static and
# dynamic. Wired into phase_kernel, phase_wayland, phase_wayland_protocols,
# and phase_libinput so far (opt-in per meson_install() call via
# cross_file=); Mesa/Qt6/KDE conversion is still in progress, same
# incremental approach.
#
# Same reproducibility problem as CROSS_LLVM_WORKDIR below, same fix:
# env-var override with a locally-convenient default, so this machine
# keeps working unchanged with no env vars set, but that default is not a
# claim this path is universal. Building this toolchain from scratch takes
# hours (crosstool-ng compiling its own binutils/gcc/glibc); downloading
# the published release and pointing SMECHOS_TOOLCHAIN_PREFIX at the
# unpacked directory skips that entirely -- see
# https://github.com/Smech-Labs/smechos-toolchain/releases/latest.
CROSS_TRIPLET = "x86_64-smechos-linux-gnu"
CROSS_TOOLCHAIN_PREFIX = os.environ.get(
    "SMECHOS_TOOLCHAIN_PREFIX",
    f"/home/smech/x-tools/{CROSS_TRIPLET}")
CROSS_TOOLCHAIN_BIN = f"{CROSS_TOOLCHAIN_PREFIX}/bin"
# The toolchain's own from-source glibc 2.41 + matching libgcc_s/libstdc++
# runtime (verified real files, not symlinks-to-nowhere: libc.so.6,
# ld-linux-x86-64.so.2, libm/libdl/librt/libnss_*/libresolv/libnsl/libutil,
# libgcc_s.so.1, libstdc++.so.6.0.33, all present). _bootstrap_glibc_runtime
# copies this directory into the target FIRST (ahead of the container's own
# older glibc 2.39), closing the open question in SABI.md section 1: the
# whole image's runtime libc is now the same one every cross-compiled phase
# already links against, not a silently-older stand-in.
CROSS_SYSROOT_LIB = f"{CROSS_TOOLCHAIN_PREFIX}/{CROSS_TRIPLET}/sysroot/lib"

# Mesa's radeonsi driver has a hard build-time dependency on a target-machine
# llvm-config (dependency('llvm', method:'config-tool'), required whenever
# gallium-drivers includes radeonsi) -- under cross-compilation Meson looks
# for the HOST(=target) machine's LLVM, which the container's own apt-installed
# llvm-20-dev never provides for CROSS_TRIPLET. Built separately via CMake
# (not part of the crosstool-ng toolchain itself): LLVM+Clang 20.1.2 -- the
# exact version Dockerfile.build installs natively, confirmed by reading its
# own comment, so Mesa's existing LLVM-major-version-gated patches
# (_patch_mesa_clc_clang_api etc.) stay correctly gated -- cross-compiled
# with version-matched native llvm-tblgen/clang-tblgen, scoped to X86+AMDGPU
# targets only (radeonsi/amdgpu's actual needs, not all-targets).
#
# Clang is included (not just bare LLVM) because Mesa's intel_clc tool --
# needed for Anv/Iris's internal shaders (with_intel_clc = with_intel_vk or
# with_gallium_iris, true in our config regardless of ray-tracing) -- uses
# Clang's C++ AST/driver API directly (clc_helpers.cpp), not just libLLVM.
# An earlier attempt to sidestep this by disabling intel-rt was based on a
# wrong assumption: -Dintel-rt only gates ray-tracing specifically, NOT
# intel_clc itself, which Anv/Iris have always needed (see Dockerfile.build's
# libclang-20-dev install, already required for the native build). With
# Clang cross-built, intel-rt is left at its default (auto/enabled) in
# phase_mesa -- no reason left to disable it.
# Task #72: these three constants used to be flat hardcoded strings
# pointing into one person's home directory -- real, working, on this one
# machine, and silently broken for literally anyone else who cloned this
# repo. bootstrap_cross_llvm.py (repo root) is the actual, verified recipe
# that produces these two workdirs from a clean checkout -- its own
# SMECHOS_LLVM_WORKDIR / SMECHOS_SPIRV_TRANSLATOR_WORKDIR env vars are the
# same ones read here, so running that script once and exporting those two
# vars is what makes this reproducible elsewhere. The literal defaults
# below are kept only so this machine keeps working unchanged with no env
# vars set -- they are not a claim that this path is universal.
CROSS_LLVM_WORKDIR = os.environ.get(
    "SMECHOS_LLVM_WORKDIR",
    "/home/smech/smechos-work/llvm-cross-workdir")
CROSS_LLVM_BUILD = f"{CROSS_LLVM_WORKDIR}/cross-build"
CROSS_LLVM_CONFIG = f"{CROSS_LLVM_BUILD}/bin/llvm-config"

# Mesa's with_clc path (true whenever Anv/Iris are enabled, see the
# intel_clc comment above) also hard-requires SPIRV-LLVM-Translator
# version-locked to CROSS_LLVM_CONFIG's exact LLVM version -- cross-built
# separately against the CROSS_LLVM_BUILD CMake package (LLVMConfig.cmake),
# not part of the LLVM/Clang build itself. Its .pc file lives at the build
# dir root, not a standard lib/pkgconfig path.
CROSS_SPIRV_TRANSLATOR_WORKDIR = os.environ.get(
    "SMECHOS_SPIRV_TRANSLATOR_WORKDIR",
    "/home/smech/smechos-work/spirv-translator-workdir")
CROSS_SPIRV_TRANSLATOR_BUILD = f"{CROSS_SPIRV_TRANSLATOR_WORKDIR}/build"

# Bug #29: clc_helpers.cpp also directly #includes real Clang C++ API
# headers (<clang/Config/config.h> first, confirmed real others follow
# once this one resolves), not just LLVM's. Meson's own LLVM dependency
# resolution (CMake package / llvm-config based) only knows about LLVM's
# include dirs -- confirmed by reading the actual compile command, which
# already carries two correct -isystem flags for llvm/include and
# cross-build/include with no equivalent for clang anywhere. Clang is a
# sibling LLVM monorepo subproject with its own, separate include tree;
# nothing auto-discovers it. Two dirs needed: the real source headers
# (CROSS_CLANG_SRC_INCLUDE) and the CMake-generated ones like config.h
# itself, which land under CROSS_LLVM_BUILD/tools/clang/include (same
# cross-build tree as LLVM's own generated headers, just a clang/
# subdirectory of it -- not a separate constant).
CROSS_CLANG_SRC_INCLUDE = f"{CROSS_LLVM_WORKDIR}/llvm-project-llvmorg-20.1.2/clang/include"

# Source versions
LINUX_VER      = "6.12.120"
GRUB_VER       = "2.12"
# Bumped 6.10.3 -> 6.11.2 (RC4): plasma-activities-6.8.0's CMakeLists.txt
# hard-requires Qt6 >= 6.11.0 (find_package(Qt6 6.11.0 ...)), confirmed via
# the real cmake configure failure in rc4-plasma68-resume.log ("Could not
# find a configuration file for package 'Qt6' that is compatible with
# requested version '6.11.0' ... Qt6Config.cmake, version: 6.10.3"). 6.11.2
# is the latest 6.11.x patch release (not 6.12.0, which is only a few weeks
# old as of this change) -- satisfies the >=6.11.0 floor while staying on
# the same minor line KF6 6.31.0/Plasma 6.8.0 were actually developed
# against, rather than jumping to the newest available minor speculatively.
QT6_VER        = "6.11.2"
# SmechOS tracked the "bullet-proof KDE" LTS line (Kubuntu Focus +
# Techpaladin Software + KDE e.V., Plasma 6.6/Frameworks 6.24) through RC3.
# For RC4 "Founder Name Day Edition" the LTS pin was deliberately dropped --
# _resolve_kde_versions() now always resolves genuinely-latest upstream
# (Plasma 6.8.0 / Frameworks 6.31.0 as of this change), not the newest point
# release within a fixed line. PLASMA_VER/KF6_VER below are just the
# last-known-good values the resolver found; they're overwritten at build
# time by cmd_build(), same as before.
PLASMA_VER     = "6.8.0"
KF6_VER        = "6.31.0"
MESA_VER       = "24.3.4"
LIBGLVND_VER   = "1.7.0"
OPENRC_VER     = "0.54"
APPSTREAM_VER     = "1.0.4"
PACKAGEKIT_VER    = "1.3.0"
PACKAGEKITQT_VER  = "1.1.4"
SYSTEMD_VER    = "256.7"
CALAMARES_VER  = "3.3.14"
CALAMARES_GIT_URL = os.environ.get("CALAMARES_GIT_URL", "https://github.com/Smech-Labs/calamares.git")
CALAMARES_GIT_REF = os.environ.get("CALAMARES_GIT_REF", "smechos-main")
# CPython cross-built for the target by phase_python, so Calamares can be built
# with WITH_PYTHON=ON (its mount/unpackfs/fstab/localecfg/... job modules are
# `interface: python` upstream). major.minor MUST match the build container's
# python3.12 (--with-build-python requires it); the patch level may differ.
PYTHON_VER = "3.12.12"
PYTHON_URL = f"https://www.python.org/ftp/python/{PYTHON_VER}/Python-{PYTHON_VER}.tar.xz"
BUSYBOX_VER    = "1.36.1"
# Pinned upstream release tag at git.kernel.org/.../linux-firmware.git --
# NOT the Ubuntu-repackaged linux-firmware .deb. See phase_firmware().
LINUX_FIRMWARE_VER = "20260910"
# GNU Unifont, straight from ftp.gnu.org -- used to generate grub-mkrescue's
# unicode.pf2 menu font ourselves (see phase_grub()) instead of relying on
# the one Debian/Ubuntu's grub-common package ships pre-built.
UNIFONT_VER = "17.0.05"
# Bumped 1.48 -> 1.49 (RC4): kwin's CMakeLists.txt hard-requires
# WaylandProtocols >= 1.49 (confirmed via the real "Could NOT find
# WaylandProtocols: Found unsuitable version 1.48" CMake configure
# failure) -- this is the generic freedesktop wayland-protocols project,
# a separate pin from plasma-wayland-protocols (KDE's own) above.
WAYLAND_PROTO_VER = "1.49"
# RC4/FNDE: pinned to match the container's own native wayland-scanner
# (apt-installed, 1.25.0) exactly -- wayland's own meson.build (src/
# meson.build) requires an external native wayland-scanner whose version
# equals meson.project_version() whenever meson.is_cross_build() is true
# (`dependency('wayland-scanner', native: true, version: meson.project_
# version())`), rather than falling back to the one it just built as part
# of this same build (that branch is only taken when NOT cross-building).
# Since phase_wayland always passes a cross-file (even though this
# migration is same-arch, not a real cross-arch build -- see
# _meson_cross_file()'s docstring), is_cross_build() reads true regardless,
# so the pinned version here must track whatever native wayland-scanner the
# build container actually ships, confirmed directly: building 1.24.0
# against the container's real 1.25.0 wayland-scanner failed configure with
# "Found 1.25.0 but need: '1.24.0'".
WAYLAND_VER       = "1.26.0"
# Bumped from 1.25.0 (RC4/FNDE, 2026-10-19): KWayland's own CMakeLists
# calls find_package(Wayland 1.26 ...) -- a real floor KDE 6.8's KWayland
# raised, not an env/pkg-config lookup bug (confirmed: wayland-client.pc
# built fine and was found correctly via PKG_CONFIG_LIBDIR, the reported
# version itself was just genuinely below what's required). Wayland core
# keeps strict protocol/ABI stability release to release (1.26 only adds
# the new wl_pointer.warp event, nothing removed/changed) -- same
# "minor bump is safe without rebuilding already-built consumers"
# reasoning as the QT6_VER 6.11.2 bump above, so only phase_wayland's own
# stamp needs clearing to pick this up, not mesa/qt-deps/kde's.
LIBINPUT_VER      = "1.28.0"
LIBEIS_VER        = "1.4.0"

# RC4/FNDE cross-sysroot dependency chain (phase_cross_deps): every one of
# these was verified cross-building cleanly for CROSS_TRIPLET in an isolated
# workdir before being folded in here -- versions pinned to exactly what was
# verified, not "whatever's latest" at integration time.
ZLIB_VER        = "1.3.1"
ZSTD_VER        = "1.5.6"
FREETYPE_VER    = "2.13.2"
EXPAT_VER       = "2.6.2"
FONTCONFIG_VER  = "2.15.0"
LIBFFI_VER      = "3.4.6"
XORGPROTO_VER   = "2024.1"
XTRANS_VER      = "1.5.0"
LIBXAU_VER      = "1.0.11"
LIBXDMCP_VER    = "1.1.5"
XCBPROTO_VER    = "1.17.0"
LIBXCB_VER      = "1.17.0"
LIBXKBCOMMON_VER = "1.7.0"
# DejaVu fonts from upstream, replacing the build container's Ubuntu
# fonts-dejavu-core (see _install_dejavu_fonts). 2.37 is also the version
# Ubuntu 24.04 ships, so the glyphs match what earlier boot tests used.
DEJAVU_VER      = "2.37"
# DejaVu publishes no signatures: pinned from the HTTPS download of the
# project's own GitHub release asset, 2026-11-14.
DEJAVU_SHA256   = "fa9ca4d13871dd122f61258a80d01751d603b4d3ee14095d65453b4e846e17d7"
LIBX11_VER      = "1.8.10"
XCBUTIL_VER     = "0.4.1"
XCBUTILIMAGE_VER = "0.4.1"
XCBUTILKEYSYMS_VER = "0.4.1"
XCBUTILRENDERUTIL_VER = "0.3.10"
XCBUTILWM_VER   = "0.4.2"
XCBUTILCURSOR_VER = "0.1.5"
LIBXEXT_VER     = "1.3.6"
LIBXFIXES_VER   = "6.0.1"
LIBXSHMFENCE_VER = "1.3.2"
LIBXXF86VM_VER  = "1.1.5"
LIBXRENDER_VER  = "0.9.11"
LIBXRANDR_VER   = "1.5.4"
LIBPCIACCESS_VER = "0.17"
# Bumped 2.4.123 -> 2.4.127 (RC4): kwin's CMakeLists.txt hard-requires
# Libdrm >= 2.4.127 (confirmed via the real "Could NOT find Libdrm:
# Found unsuitable version 2.4.123" CMake configure failure). Same
# soname (libdrm.so.2) across this range -- a minor-version data/ABI
# bump, not a break.
LIBDRM_VER      = "2.4.127"
SPIRV_HEADERS_TAG = "vulkan-sdk-1.3.296.0"
SPIRV_TOOLS_TAG   = "vulkan-sdk-1.3.296.0"
ELFUTILS_VER    = "0.192"
HARFBUZZ_VER    = "9.0.0"
DBUS_VER        = "1.16.2"
# libxkbcommon's -Denable-x11=true registry feature hard-requires
# libxml-2.0 at build time (missed on the first integration pass --
# surfaced as a real meson ERROR, not a silent feature downgrade).
LIBXML2_VER     = "2.13.5"
# phase_libinput's meson.build hard-requires both of these (no meson option
# to disable either) -- missed on the first integration pass for the same
# reason libxml2 was: not discovered until the actual consumer (libinput)
# was built for real against this chain, surfaced as a real meson ERROR
# ("Dependency 'mtdev' not found"), not a silent feature downgrade.
MTDEV_VER       = "1.1.6"
LIBEVDEV_VER    = "1.13.5"
# systemd's own meson setup explicitly passes -Dkmod=enabled (a real,
# intentional requirement -- module loading is core systemd functionality,
# not an optional nice-to-have like the util-linux features disabled
# above), but libkmod wasn't in this chain at all -- confirmed real: meson
# failed outright with "Dependency 'libkmod' not found".
KMOD_VER        = "34"
# systemd's src/shared/acl-util.c hard-#includes <acl/libacl.h> -- real,
# load-bearing functionality (systemd-logind grants per-seat device ACLs
# on things like /dev/dri/* and /dev/input/* for the active login
# session; that's the actual mechanism that lets a desktop user touch
# their own GPU/input devices without being in a "video"/"input" group),
# not an optional extra like the compression backends above. Confirmed
# real: systemd's build failed outright with "acl/libacl.h: No such file
# or directory". libacl itself depends on libattr (extended attributes).
ATTR_VER        = "2.5.2"
ACL_VER         = "2.3.2"
# systemd's src/shared/seccomp-util.h hard-#includes <seccomp.h> for real
# unit sandboxing functionality (SystemCallFilter= and similar directives
# in .service files) -- same "load-bearing, not optional" judgment as
# acl above, not a throwaway extra like the compression backends.
SECCOMP_VER     = "2.6.0"
# Bug #22: src/shared/pam-util.h hard-#includes <security/pam_appl.h>.
# Not optional -- PLM's entire login flow (the _pam_ensure_line /
# _pam_make_optional patching done earlier this session) only means
# anything if a real libpam actually exists to read those service files.
# Modern glibc never shipped PAM itself; it's always been its own
# project (linux-pam/linux-pam), same category of gap as libcrypt but
# load-bearing rather than optional -- cross-built, not disabled.
LINUX_PAM_VER   = "1.7.3"
# Bug #23, found building linux-pam above: its own meson.build does
# `dependency('libcrypt','libxcrypt', required: false)` then, if that
# fails, falls through to `cc.find_library('crypt')` with no required:
# false guard at all -- an unconditional hard failure, confirmed via
# direct read of meson.build:250-252. Unlike systemd's libcrypt-util.c
# (bug #21, genuinely dlopen'd/optional there), pam_unix's own password
# hashing needs a real crypt() to link against -- there's no feature
# flag to disable this one. Cross-built properly, same as PAM itself.
LIBXCRYPT_VER   = "4.5.2"
# First real bug of phase_qt_deps's first ever test run: qtbase's own
# QRegularExpression (src/corelib/text/qregularexpression.cpp) is a thin
# wrapper around pcre2 directly -- not an optional backend the way
# systemd's journalctl -g pattern search was (pcre2 was correctly
# disabled there, bug #24 -- that's a different call site with a real
# feature flag and a real fallback; this one has neither). Qt has no
# alternative regex engine to fall back to, and QRegularExpression is
# used pervasively across Qt/KDE (validators, syntax highlighting, URL
# parsing) -- load-bearing, cross-built, not disabled, same judgment as
# PAM/libxcrypt above.
PCRE2_VER       = "10.49"
# phase_qt_deps's second bug: qbackingstorerhisupport.cpp's QT_CONFIG(vulkan)
# guard let it through (FEATURE_vulkan resolved ON, found via the
# container during cross-configure), but qrhi_platform.h's own, stricter
# guard on QRhiVulkanInitParams -- `QT_CONFIG(vulkan) &&
# __has_include(<vulkan/vulkan.h>)` -- correctly didn't declare it,
# because genuinely no vulkan.h/libvulkan.so exist anywhere in {target}.
# Not a Qt bug (this dual-guard is intentional upstream, just never
# exercised when vulkan.h is actually present like it normally would be).
# Mesa already cross-built real Vulkan ICD drivers earlier in this chain
# (-Dvulkan-drivers=amd,intel,virtio, phase_mesa) -- the loader itself was
# just never cross-built to go with them. Load-bearing, not optional:
# disabling Vulkan in Qt would leave Mesa's own driver investment
# unreachable from any Qt/QtQuick app. Cross-built, matching the tags both
# projects actually use (vulkan-sdk-X.Y.Z, verified real via the GitHub
# tags API before writing this, not a guessed version string).
VULKAN_SDK_TAG  = "vulkan-sdk-1.4.363.0"

# Download URLs (KDE URLs are resolved dynamically at build time — see _resolve_kde_versions)
LINUX_URL    = f"https://cdn.kernel.org/pub/linux/kernel/v6.x/linux-{LINUX_VER}.tar.xz"
GRUB_URL     = f"https://ftp.gnu.org/gnu/grub/grub-{GRUB_VER}.tar.xz"
QT6_MINOR    = ".".join(QT6_VER.split(".")[:2])
# download.qt.io is IPv4-only with no reachable NAT64 path from the build
# host; ftp.fau.de mirrors the same tree over genuine dual-stack IPv6.
QT6_BASE_URL = f"https://ftp.fau.de/qtproject/official_releases/qt/{QT6_MINOR}/{QT6_VER}/submodules"
# archive.mesa3d.org directly: mesa.freedesktop.org/archive 308-redirects via
# plain-HTTP http://mesa3d.org/ before reaching HTTPS.
MESA_URL     = f"https://archive.mesa3d.org/mesa-{MESA_VER}.tar.xz"
LIBGLVND_URL = f"https://gitlab.freedesktop.org/glvnd/libglvnd/-/archive/v{LIBGLVND_VER}/libglvnd-v{LIBGLVND_VER}.tar.gz"
WAYLAND_PROTO_URL = f"https://gitlab.freedesktop.org/wayland/wayland-protocols/-/archive/{WAYLAND_PROTO_VER}/wayland-protocols-{WAYLAND_PROTO_VER}.tar.gz"
WAYLAND_URL       = f"https://gitlab.freedesktop.org/wayland/wayland/-/archive/{WAYLAND_VER}/wayland-{WAYLAND_VER}.tar.gz"
LIBINPUT_URL      = f"https://gitlab.freedesktop.org/libinput/libinput/-/archive/{LIBINPUT_VER}/libinput-{LIBINPUT_VER}.tar.gz"
LIBEIS_URL        = f"https://gitlab.freedesktop.org/libeis/libeis/-/releases/{LIBEIS_VER}/downloads/libeis-{LIBEIS_VER}.tar.xz"
OPENRC_URL   = f"https://github.com/OpenRC/openrc/archive/refs/tags/{OPENRC_VER}.tar.gz"

# phase_cross_deps package URLs, in the exact dependency order they build.
ZLIB_URL        = f"https://zlib.net/fossils/zlib-{ZLIB_VER}.tar.gz"
ZSTD_URL        = f"https://github.com/facebook/zstd/releases/download/v{ZSTD_VER}/zstd-{ZSTD_VER}.tar.gz"
FREETYPE_URL    = f"https://download.savannah.gnu.org/releases/freetype/freetype-{FREETYPE_VER}.tar.xz"
EXPAT_URL       = f"https://github.com/libexpat/libexpat/releases/download/R_{EXPAT_VER.replace('.', '_')}/expat-{EXPAT_VER}.tar.xz"
FONTCONFIG_URL  = f"https://www.freedesktop.org/software/fontconfig/release/fontconfig-{FONTCONFIG_VER}.tar.xz"
LIBFFI_URL      = f"https://github.com/libffi/libffi/releases/download/v{LIBFFI_VER}/libffi-{LIBFFI_VER}.tar.gz"
XORGPROTO_URL   = f"https://www.x.org/releases/individual/proto/xorgproto-{XORGPROTO_VER}.tar.xz"
XTRANS_URL      = f"https://www.x.org/releases/individual/lib/xtrans-{XTRANS_VER}.tar.xz"
LIBXAU_URL      = f"https://www.x.org/releases/individual/lib/libXau-{LIBXAU_VER}.tar.xz"
LIBXDMCP_URL    = f"https://www.x.org/releases/individual/lib/libXdmcp-{LIBXDMCP_VER}.tar.xz"
XCBPROTO_URL    = f"https://xcb.freedesktop.org/dist/xcb-proto-{XCBPROTO_VER}.tar.xz"
LIBXCB_URL      = f"https://xcb.freedesktop.org/dist/libxcb-{LIBXCB_VER}.tar.xz"
LIBXKBCOMMON_URL = f"https://xkbcommon.org/download/libxkbcommon-{LIBXKBCOMMON_VER}.tar.xz"
DEJAVU_URL     = (f"https://github.com/dejavu-fonts/dejavu-fonts/releases/download/"
                   f"version_{DEJAVU_VER.replace('.', '_')}/dejavu-fonts-ttf-{DEJAVU_VER}.tar.bz2")
LIBX11_URL      = f"https://www.x.org/releases/individual/lib/libX11-{LIBX11_VER}.tar.xz"
XCBUTIL_URL     = f"https://xcb.freedesktop.org/dist/xcb-util-{XCBUTIL_VER}.tar.xz"
XCBUTILIMAGE_URL = f"https://xcb.freedesktop.org/dist/xcb-util-image-{XCBUTILIMAGE_VER}.tar.xz"
XCBUTILKEYSYMS_URL = f"https://xcb.freedesktop.org/dist/xcb-util-keysyms-{XCBUTILKEYSYMS_VER}.tar.xz"
XCBUTILRENDERUTIL_URL = f"https://xcb.freedesktop.org/dist/xcb-util-renderutil-{XCBUTILRENDERUTIL_VER}.tar.xz"
XCBUTILWM_URL   = f"https://xcb.freedesktop.org/dist/xcb-util-wm-{XCBUTILWM_VER}.tar.xz"
XCBUTILCURSOR_URL = f"https://xcb.freedesktop.org/dist/xcb-util-cursor-{XCBUTILCURSOR_VER}.tar.xz"
LIBXEXT_URL     = f"https://www.x.org/releases/individual/lib/libXext-{LIBXEXT_VER}.tar.xz"
LIBXFIXES_URL   = f"https://www.x.org/releases/individual/lib/libXfixes-{LIBXFIXES_VER}.tar.xz"
LIBXSHMFENCE_URL = f"https://www.x.org/releases/individual/lib/libxshmfence-{LIBXSHMFENCE_VER}.tar.xz"
LIBXXF86VM_URL  = f"https://www.x.org/releases/individual/lib/libXxf86vm-{LIBXXF86VM_VER}.tar.xz"
LIBXRENDER_URL  = f"https://www.x.org/releases/individual/lib/libXrender-{LIBXRENDER_VER}.tar.xz"
LIBXRANDR_URL   = f"https://www.x.org/releases/individual/lib/libXrandr-{LIBXRANDR_VER}.tar.xz"
LIBPCIACCESS_URL = f"https://xorg.freedesktop.org/archive/individual/lib/libpciaccess-{LIBPCIACCESS_VER}.tar.gz"
LIBDRM_URL      = f"https://dri.freedesktop.org/libdrm/libdrm-{LIBDRM_VER}.tar.xz"
SPIRV_HEADERS_URL = f"https://github.com/KhronosGroup/SPIRV-Headers/archive/refs/tags/{SPIRV_HEADERS_TAG}.tar.gz"
SPIRV_TOOLS_URL   = f"https://github.com/KhronosGroup/SPIRV-Tools/archive/refs/tags/{SPIRV_TOOLS_TAG}.tar.gz"
ELFUTILS_URL    = f"https://sourceware.org/elfutils/ftp/{ELFUTILS_VER}/elfutils-{ELFUTILS_VER}.tar.bz2"
HARFBUZZ_URL    = f"https://github.com/harfbuzz/harfbuzz/releases/download/{HARFBUZZ_VER}/harfbuzz-{HARFBUZZ_VER}.tar.xz"
DBUS_URL        = f"https://dbus.freedesktop.org/releases/dbus/dbus-{DBUS_VER}.tar.xz"
LIBXML2_URL     = f"https://download.gnome.org/sources/libxml2/2.13/libxml2-{LIBXML2_VER}.tar.xz"
MTDEV_URL       = f"https://bitmath.se/org/code/mtdev/mtdev-{MTDEV_VER}.tar.bz2"
LIBEVDEV_URL    = f"https://www.freedesktop.org/software/libevdev/libevdev-{LIBEVDEV_VER}.tar.xz"
KMOD_URL        = f"https://www.kernel.org/pub/linux/utils/kernel/kmod/kmod-{KMOD_VER}.tar.xz"
ATTR_URL        = f"https://download.savannah.nongnu.org/releases/attr/attr-{ATTR_VER}.tar.gz"
ACL_URL         = f"https://download.savannah.nongnu.org/releases/acl/acl-{ACL_VER}.tar.xz"
SECCOMP_URL     = f"https://github.com/seccomp/libseccomp/releases/download/v{SECCOMP_VER}/libseccomp-{SECCOMP_VER}.tar.gz"
LINUX_PAM_URL   = f"https://github.com/linux-pam/linux-pam/releases/download/v{LINUX_PAM_VER}/Linux-PAM-{LINUX_PAM_VER}.tar.xz"
LIBXCRYPT_URL   = f"https://github.com/besser82/libxcrypt/releases/download/v{LIBXCRYPT_VER}/libxcrypt-{LIBXCRYPT_VER}.tar.xz"
PCRE2_URL       = f"https://github.com/PCRE2Project/pcre2/releases/download/pcre2-{PCRE2_VER}/pcre2-{PCRE2_VER}.tar.gz"
VULKAN_HEADERS_URL = f"https://github.com/KhronosGroup/Vulkan-Headers/archive/refs/tags/{VULKAN_SDK_TAG}.tar.gz"
VULKAN_LOADER_URL  = f"https://github.com/KhronosGroup/Vulkan-Loader/archive/refs/tags/{VULKAN_SDK_TAG}.tar.gz"
# Plasma + KF6 URLs are set by _resolve_kde_versions() before each build
PLASMA_URL   = f"https://download.kde.org/stable/plasma/{PLASMA_VER}"
KF6_URL      = f"https://download.kde.org/stable/frameworks/6.31"
# KDE Gear (Konsole, Dolphin, ...) has its own release-service version series,
# independent of Plasma/KF6 -- do not conflate with PLASMA_VER.
GEAR_VER     = "25.08.3"
GEAR_URL     = f"https://download.kde.org/stable/release-service/{GEAR_VER}/src"

# ANSI
R       = "\x1b[0m"
BOLD    = "\x1b[1m"
GREEN   = "\x1b[32m"
CYAN    = "\x1b[36m"
YELLOW  = "\x1b[33m"
RED     = "\x1b[31m"
MAGENTA = "\x1b[35m"

# ── Helpers ───────────────────────────────────────────────────────────────────

def log(msg, color=CYAN):
    print(f"{color}{BOLD}[spk-compile]{R} {msg}", flush=True)

def log_phase(name, desc):
    print(f"\n{MAGENTA}{BOLD}{'='*64}{R}", flush=True)
    print(f"{MAGENTA}{BOLD}  PHASE: {name}  --  {desc}{R}", flush=True)
    print(f"{MAGENTA}{BOLD}{'='*64}{R}", flush=True)

def err(msg):
    print(f"{RED}{BOLD}[ERROR]{R} {msg}", file=sys.stderr, flush=True)
    sys.exit(1)

def _detect_gcc():
    """Resolve the BUILD-machine CC/CXX pair: the build container's own gcc
    (GCC >= 14), used only for tools that run on the build machine (meson's
    native compiles, CC_FOR_BUILD). Target code is built with the SmechOS
    cross compiler, not this one -- see build_env_glibc(). Probes for
    whatever the container calls its compiler (gcc-14 .. gcc-18, or plain
    "gcc") instead of assuming a versioned binary name exists.
    """
    for cc in ("gcc-14", "gcc-15", "gcc-16", "gcc-17", "gcc-18", "gcc"):
        path = shutil.which(cc)
        if not path:
            continue
        result = subprocess.run([cc, "-dumpversion"], capture_output=True, text=True)
        if result.returncode != 0:
            continue
        try:
            major = int(result.stdout.strip().split(".")[0])
        except ValueError:
            continue
        if major < 14:
            continue
        cxx = cc.replace("gcc", "g++")
        if not shutil.which(cxx):
            continue
        return cc, cxx
    err("No GCC >= 14 found (need C++23's std::ranges::to for Plasma 6 "
        "packages like libkscreen). Install a newer gcc/g++ package.")

def _resolve_kde_versions():
    """Query download.kde.org and return (plasma_ver, kf6_minor, kf6_ver).

    Through RC3, SmechOS pinned to the "bullet-proof KDE" LTS line (Plasma
    6.6 / Frameworks 6.24). For RC4 "Founder Name Day Edition" that pin was
    dropped deliberately -- this now always resolves whatever Plasma/
    Frameworks release is genuinely newest upstream, no minor-line filter.

    RC4 feature freeze: Plasma is held to one minor series (default 6.8),
    so the newest bugfix release of that series flows in (6.8.3, 6.8.4, ...)
    but a new minor (6.9) does not. Override with SMECHOS_PLASMA_SERIES
    (e.g. "6.9" after the freeze, or "" to take the newest of anything).
    """
    import re
    log("Resolving latest stable KDE Plasma + Frameworks from download.kde.org...")

    def _fetch(url):
        try:
            with urllib.request.urlopen(url, timeout=20) as r:
                return r.read().decode()
        except Exception as e:
            err(f"Could not reach {url}: {e}")

    # Plasma: directory listing gives x.y.z/ entries -- take the highest.
    all_plasma_vers = re.findall(r'href="([0-9]+\.[0-9]+\.[0-9]+)/"',
                                  _fetch("https://download.kde.org/stable/plasma/"))
    if not all_plasma_vers:
        err("Could not detect latest Plasma version from download.kde.org/stable/plasma/")
    plasma_series = os.environ.get("SMECHOS_PLASMA_SERIES", "6.8").strip()
    if plasma_series:
        all_plasma_vers = [v for v in all_plasma_vers
                           if v.startswith(plasma_series + ".")]
        if not all_plasma_vers:
            err(f"No Plasma {plasma_series}.x release found on download.kde.org "
                f"(SMECHOS_PLASMA_SERIES={plasma_series!r})")
    plasma_ver = sorted(all_plasma_vers, key=lambda v: [int(x) for x in v.split(".")])[-1]

    # KF6 doesn't point-release the way Plasma does -- one tarball set per
    # X.Y -- so find the highest X.Y directory, then its full version.
    all_kf6_minors = re.findall(r'href="([0-9]+\.[0-9]+)/"',
                                 _fetch("https://download.kde.org/stable/frameworks/"))
    if not all_kf6_minors:
        err("Could not detect latest KF6 version from download.kde.org/stable/frameworks/")
    kf6_minor = sorted(all_kf6_minors, key=lambda v: [int(x) for x in v.split(".")])[-1]

    kf6_listing = _fetch(f"https://download.kde.org/stable/frameworks/{kf6_minor}/")
    full = re.findall(rf'extra-cmake-modules-([0-9]+\.[0-9]+\.[0-9]+)\.tar', kf6_listing)
    kf6_ver = full[0] if full else f"{kf6_minor}.0"

    log(f"KDE Plasma {plasma_ver}  |  KDE Frameworks {kf6_ver}", color=GREEN)
    return plasma_ver, kf6_minor, kf6_ver

def _in_matching_build_image():
    """True when this process is itself running inside the Ubuntu-24.04-ABI
    build container (see Dockerfile.build in the sde-shell/SmechDeploy repo,
    and build-one.sh's identical check) rather than directly on some
    arbitrary host. Phases that would otherwise spin up a throwaway podman
    container just to get a matching-ABI toolchain (phase_xwayland_deps,
    phase_locale) can skip that and act directly once this is true.
    """
    return os.path.exists("/etc/smechos-build-image")

def nproc():
    """Parallel job count for compiler invocations. Defaults to all cores;
    override with SMECH_BUILD_JOBS to leave headroom for whatever else is
    running on the machine during a build (a GPU-heavy app, a browser,
    etc.) instead of a compile job flood starving it of RAM/CPU."""
    override = os.environ.get("SMECH_BUILD_JOBS")
    if override:
        return override
    return str(os.cpu_count() or 4)

def ensure(path):
    """Create path, escalating via sudo if a parent (e.g. a bare-mounted
    /mnt) is root-owned. Every other phase in this script does plain,
    unprivileged file I/O once a directory exists, so a sudo-created dir is
    chowned back to the invoking user rather than left root-owned -- leaving
    it root-owned would just move this same PermissionError one level
    deeper, into the first plain open()/write() call inside it.
    """
    try:
        os.makedirs(path, exist_ok=True)
    except PermissionError:
        if os.geteuid() == 0:
            raise
        subprocess.run(["sudo", "mkdir", "-p", path], check=True)
        subprocess.run(["sudo", "chown", "-R", f"{os.getuid()}:{os.getgid()}", path], check=True)

def symlink(src, dst):
    """os.symlink() with the same sudo-fallback as ensure() -- a parent
    directory can end up root-owned (e.g. created by an earlier phase's
    `sudo make install`) even when ensure() itself didn't need to escalate
    for it (os.makedirs is a no-op on an already-existing dir, so it never
    reveals whether that dir is actually writable). Hit this exact class of
    bug on phase_systemd_configure's default.target symlink.
    """
    try:
        os.symlink(src, dst)
    except PermissionError:
        if os.geteuid() == 0:
            raise
        subprocess.run(["sudo", "ln", "-sf", src, dst], check=True)
        subprocess.run(["sudo", "chown", "-h", f"{os.getuid()}:{os.getgid()}", dst], check=True)

def run(cmd, cwd=None, env=None, sudo=False, check=True):
    if sudo and os.geteuid() != 0:
        # Plain "sudo <cmd>" resets the environment by default (sudoers
        # env_reset), silently dropping whatever `env=` was passed here —
        # e.g. DESTDIR, which would otherwise make an install phase write
        # straight to the real host /usr instead of the staging root.
        # Route explicit env vars through the target-side `env` binary
        # (invoked post-privilege-escalation) so they survive regardless of
        # the sudoers env_reset/env_keep configuration.
        if env is not None:
            passthrough = {k: v for k, v in env.items() if os.environ.get(k) != v}
            cmd = ["sudo", "env"] + [f"{k}={v}" for k, v in passthrough.items()] + list(cmd)
        else:
            cmd = ["sudo"] + list(cmd)
    log(f"$ {' '.join(str(c) for c in cmd)}", color=R)
    result = subprocess.run(list(cmd), cwd=cwd, env=env)
    if check and result.returncode != 0:
        err(f"Command failed (exit {result.returncode}): {' '.join(str(c) for c in cmd)}")
    return result

def download(url, dest, retries=5, backoff=(5, 15, 30, 60, 60), mirrors=()):
    # www.x.org answers https://www.x.org/{releases,archive}/... with a 301 to
    # PLAIN http://www.x.org/archive/..., which then 301s to
    # https://xorg.freedesktop.org/archive/.... That middle hop fetched every
    # X.org tarball over unencrypted HTTP (no checksum verification follows),
    # and HTTPS-only egress proxies refuse it outright (405). Go straight to
    # the final HTTPS location.
    url = re.sub(r"^https?://www\.x\.org/(?:releases|archive)/",
                 "https://xorg.freedesktop.org/archive/", url)
    if os.path.exists(dest):
        log(f"Cached: {os.path.basename(dest)}")
        return
    ensure(os.path.dirname(dest))
    # KDE's download.kde.org (and similar Mirrorbits-fronted hosts) 302s to
    # a randomly geo/load-selected mirror per request -- most are fine, but
    # an occasional pick is unreachable from this specific IPv6-only host
    # and hangs until the OS-level TCP timeout (seen consistently as a
    # ~110s "Connection timed out"). A bare retry of the *same* URL often
    # lands on a different mirror next time (no URL rewriting needed), so
    # retry with backoff rather than failing the whole multi-hour build
    # over one bad mirror pick.
    #
    # urlretrieve has NO timeout of its own -- socket.getdefaulttimeout()
    # is None unless set globally, so a connection that stalls (SYN sent,
    # nothing ever comes back -- a routing black hole, not an active
    # refusal) hangs this call indefinitely, never reaching the retry/
    # backoff logic below at all. Confirmed directly: a real tarball URL
    # (gitlab.freedesktop.org, wayland-1.24.0.tar.gz) that `curl` fetched
    # in under a second instead hung this function for 5+ minutes with no
    # error, no retry log line, nothing -- not a slow mirror, a genuine
    # unbounded hang. A per-attempt socket timeout is what makes the
    # existing retry loop actually reachable.
    part = dest + ".part"
    last_err = None
    _prev_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(60)
    try:
        for attempt in range(1, retries + 1):
            try:
                log(f"Downloading {os.path.basename(dest)}"
                    + (f" (attempt {attempt}/{retries})" if attempt > 1 else "") + "...")
                urllib.request.urlretrieve(url, part)
                os.rename(part, dest)
                log(f"Saved: {dest}", color=GREEN)
                return
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
                last_err = e
                if os.path.exists(part):
                    os.remove(part)
                if attempt < retries:
                    delay = backoff[min(attempt - 1, len(backoff) - 1)]
                    # Rate limited (429) or briefly unavailable (503): honour
                    # Retry-After, else wait much longer than the normal
                    # backoff (git.openldap.org 429'd five quick retries).
                    if isinstance(e, urllib.error.HTTPError) and e.code in (429, 503):
                        ra = (e.headers or {}).get("Retry-After", "")
                        delay = min(int(ra), 600) if ra.isdigit() else min(120 * attempt, 600)
                    log(f"Download failed ({e}) -- retrying in {delay}s", color=YELLOW)
                    time.sleep(delay)
    finally:
        socket.setdefaulttimeout(_prev_timeout)
    for m in mirrors:
        log(f"Primary source failed; trying mirror {m}", color=YELLOW)
        try:
            download(m, dest, retries=retries, backoff=backoff)
            return
        except SystemExit:
            continue
    err(f"download failed after {retries} attempts: {url} ({last_err})")

def extract(tarball, dest, strip=1):
    ensure(dest)
    log(f"Extracting {os.path.basename(tarball)} -> {dest}")
    run(["tar", "--strip-components", str(strip), "-xf", tarball, "-C", dest])

def sources(target):
    """Source cache directory adjacent to the build root."""
    d = os.path.join(os.path.dirname(target.rstrip("/")), "spk-compile-sources")
    ensure(d)
    return d

def _stamp_path(profile, name):
    return os.path.join(STAMP_DIR, f"{profile}-{name}.done")

def _phase_done(profile, name):
    return os.path.exists(_stamp_path(profile, name))

def _mark_done(profile, name):
    ensure(STAMP_DIR)
    with open(_stamp_path(profile, name), "w") as f:
        import datetime
        f.write(datetime.datetime.now(datetime.timezone.utc).isoformat())

def build_env_glibc(target):
    e = dict(os.environ)
    e["SMECH_TARGET"] = target
    e.pop("TARGET", None)
    # CC/CXX default to the SmechOS cross compiler (crosstool-NG GCC 14), so a
    # phase that forgets to set a compiler still builds with our toolchain.
    # Fail loudly if it is missing instead of silently using the container's
    # gcc. CC_FOR_BUILD/CXX_FOR_BUILD carry the container's gcc for tools that
    # run on the build machine (see _detect_gcc()). A phase that needs the host
    # compiler for CC (meson cross builds, where CC means the build machine)
    # must say so itself: env["CC"], env["CXX"] = _detect_gcc().
    _cc = os.path.join(CROSS_TOOLCHAIN_BIN, f"{CROSS_TRIPLET}-gcc")
    _cxx = os.path.join(CROSS_TOOLCHAIN_BIN, f"{CROSS_TRIPLET}-g++")
    if not (os.path.isfile(_cc) and os.access(_cc, os.X_OK) and os.path.isfile(_cxx)):
        err(f"SmechOS cross compiler not found at {CROSS_TOOLCHAIN_BIN} "
            f"({CROSS_TRIPLET}-gcc/g++). Mount the toolchain or set "
            f"SMECHOS_TOOLCHAIN_PREFIX; refusing to fall back to the host gcc.")
    e["CC"], e["CXX"] = _cc, _cxx
    e["CC_FOR_BUILD"], e["CXX_FOR_BUILD"] = _detect_gcc()
    prefix = f"{target}/usr"
    e["PATH"] = f"{prefix}/bin:{e.get('PATH', '/usr/local/bin:/usr/bin:/bin')}"
    e["PKG_CONFIG_PATH"] = (
        f"{prefix}/lib/{MULTIARCH_TRIPLET}/pkgconfig:{prefix}/lib/pkgconfig:{prefix}/share/pkgconfig:"
        f"/usr/lib/{MULTIARCH_TRIPLET}/pkgconfig:/usr/share/pkgconfig:/usr/lib/pkgconfig"
    )
    # -std=gnu17 (C only, NOT CXXFLAGS): GCC 14 switched its DEFAULT C
    # dialect from gnu17 to gnu23, and that switch (not C89-vs-C99 age) is
    # what broke bash's mkbuiltins.c -- gnu23 strictly checks old K&R
    # empty-parens prototypes like `write_documentation();` as "zero
    # arguments". -std=gnu89 "fixed" that but overcorrected: it also
    # disallows C99 features (coreutils' `for (int i = ...)` loop-variable
    # declarations), which regressed a different package. gnu17 -- GCC's
    # own pre-14 default -- is the actually-correct middle ground: fully
    # C99/C11-featured (coreutils is fine) without gnu23's new stricter
    # K&R-prototype checking (bash is fine). Scoped to C only because
    # C++23 strictness is the entire reason GCC>=14 is required here --
    # loosening CXXFLAGS the same way would undermine that.
    e["CFLAGS"]   = f"-I{prefix}/include -std=gnu17 -fpermissive"
    e["CXXFLAGS"] = f"-I{prefix}/include"
    e["LDFLAGS"]  = f"-L{prefix}/lib/{MULTIARCH_TRIPLET} -L{prefix}/lib"
    e["LD_LIBRARY_PATH"] = f"{prefix}/lib/{MULTIARCH_TRIPLET}:{prefix}/lib"
    # kdoctools' meinproc6 (a real, target-installed but container-executed
    # binary, invoked un-chrooted like everything else in this build) looks
    # up its own DTD/catalog files via QStandardPaths::GenericDataLocation,
    # which is driven entirely by XDG_DATA_DIRS -- left unset, it defaults
    # to the container's own /usr/share, which never has kdoctools' files
    # installed (only {target}/usr/share does), so any later package that
    # builds documentation through kdoctools (kpackage was first to hit
    # this) dies with "Could not find kdoctools catalogs". Prepending the
    # target's share dir fixes the lookup without needing an actual chroot.
    e["XDG_DATA_DIRS"] = f"{prefix}/share:" + e.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share")
    e["FORCE_UNSAFE_CONFIGURE"] = "1"
    # GCC's own internal temp files (.s, PCH) follow $TMPDIR, independent of
    # BUILD_TMP -- route them off the tiny tmpfs /tmp too. See BUILD_TMP.
    ensure(BUILD_TMP)
    e["TMPDIR"] = BUILD_TMP
    return e

def active_env(target):
    """Return the build environment for the currently running profile.

    Every profile builds against glibc now (musl support was removed --
    smechvisor, the only profile that used it, never touched Qt6/Mesa/KDE
    anyway, so there was nothing worth keeping a second libc track for).
    """
    return build_env_glibc(target)

def _cross_exe_wrapper():
    """Generate (once per process) a real exe_wrapper for the RC4/FNDE
    cross-toolchain (CROSS_TRIPLET).

    Bug #41 -- this used to not exist: _meson_cross_file()/
    _cmake_cross_toolchain_file() both explicitly declared NO exe_wrapper
    (Meson) / an explicitly BLANKED CMAKE_CROSSCOMPILING_EMULATOR (CMake),
    reasoning that since host and target are both x86_64/Linux, a
    cross-built binary's own PT_INTERP would resolve correctly with a bare
    execve() and no wrapper was needed. That reasoning conflated "same CPU
    architecture" with "same ABI" -- the whole point of this toolchain is
    that target binaries link against the toolchain's own from-source
    glibc 2.41 (CROSS_SYSROOT_LIB), NOT the container's native glibc. A
    bare execve() lets the kernel pick whatever interpreter/library
    resolution happens to fall out of the binary's own baked-in RPATH/
    PT_INTERP and whatever LD_LIBRARY_PATH the calling phase's env
    happened to set for ITS OWN purposes -- never a deliberate, guaranteed
    "run this against the target glibc" path. That gap is exactly the kind
    of silent-wrong-execution bug this whole project's RC4 portability
    work has already found twice elsewhere (llvm-config self-relocation,
    SPIRV-LLVM-Translator's stale .pc prefix -- see the RC4 cross-compile
    guide's "portability bug class" section) -- a build-time codegen tool
    or test binary that CMake/Meson runs mid-build, built against the
    cross-toolchain's glibc 2.41, executed without ever explicitly routing
    through that glibc's own loader, is not genuine cross-compilation --
    it is same-arch compilation that happens to often still run, by
    accident of the two glibcs being close enough, not by guarantee.

    This wrapper makes target-binary execution explicit and deliberate
    instead of implicit: every target binary CMake/Meson runs during the
    build (codegen tools, try_run() probes, anything exe_wrapper/
    CMAKE_CROSSCOMPILING_EMULATOR covers) is invoked through the cross
    toolchain's OWN ld-linux-x86-64.so.2, with the cross sysroot's lib dir
    on its --library-path, rather than trusting whatever the kernel's
    default ELF interpreter resolution and the ambient LD_LIBRARY_PATH
    happen to produce.
    """
    path = os.path.join(BUILD_TMP, "cross-exe-wrapper.sh")
    interp = os.path.join(CROSS_SYSROOT_LIB, "ld-linux-x86-64.so.2")
    if os.path.exists(path):
        # Same staleness class as _cmake_cross_toolchain_file()'s own guard
        # (see its comment) -- this is a sibling cache file in the same
        # bind-mounted BUILD_TMP, generated from the same per-process
        # CROSS_SYSROOT_LIB, so a file left over from a differently-
        # configured earlier container (e.g. a stale /root/x-tools/...
        # interpreter path) survives here unvalidated the same way.
        with open(path) as f:
            cached_txt = f.read()
        if f'exec "{interp}"' in cached_txt and os.path.isfile(interp):
            return path
        log(f"Stale {path} (doesn't match this process's CROSS_SYSROOT_LIB "
            f"interpreter {interp}) -- regenerating.", color=YELLOW)
    ensure(BUILD_TMP)
    with open(path, "w") as f:
        f.write(textwrap.dedent(f"""\
            #!/bin/sh
            # Generated by _cross_exe_wrapper() -- do not edit by hand.
            # Deliberately runs a CROSS_TRIPLET-built binary against its
            # OWN glibc 2.41 loader/sysroot, instead of relying on the
            # kernel's implicit ELF-interpreter resolution.
            exec "{interp}" --library-path "{CROSS_SYSROOT_LIB}:${{LD_LIBRARY_PATH:-}}" "$@"
        """))
    os.chmod(path, 0o755)
    return path

# Bump when _meson_cross_file()'s content changes, so a cached file from an
# older revision in the bind-mounted BUILD_TMP is regenerated.
_MESON_CROSS_FILE_REV = "meson-cross-file-rev: 2 (host glib tools pinned)"
_HOST_GLIB_TOOLS = ("glib-compile-resources", "glib-compile-schemas", "glib-mkenums",
                    "glib-genmarshal", "gdbus-codegen", "gio-querymodules")

def _meson_cross_file():
    """Generate (once per process) a Meson cross-file pointing at the
    RC4/FNDE cross-toolchain (CROSS_TRIPLET), for meson-based phases
    (Wayland, wayland-protocols, libinput, and eventually Mesa/Qt6/KDE).

    Bug #41: a real exe_wrapper IS now declared (_cross_exe_wrapper()),
    with `needs_exe_wrapper = true` forcing Meson to actually route every
    target-binary execution through it during `meson setup`/`meson
    compile`, instead of the previous "host and target are both
    x86_64/Linux so it'll just work" assumption -- see
    _cross_exe_wrapper()'s own docstring for why that assumption was wrong
    (same CPU architecture is not the same thing as same glibc ABI). This
    IS a real execution wrapper, not a QEMU-style CPU emulator -- there is
    no instruction-set translation to do, only a deliberate choice of
    which loader/sysroot resolves the binary's runtime dependencies. This
    is genuine cross-compilation behavior: Meson and CMake both treat any
    target it can't run directly, for whatever reason, as needing an
    exe_wrapper -- a glibc-identity mismatch on the same CPU architecture
    qualifies exactly as much as a CPU-architecture mismatch does.

    llvm-config is pinned to CROSS_LLVM_CONFIG (the separately cross-built
    LLVM 20.1.2 -- see its own comment near CROSS_TRIPLET) so Mesa's
    dependency('llvm', method:'config-tool') resolves against the target's
    own LLVM under cross-compilation instead of the container's native one.
    Harmless for every other meson-based phase (Wayland, libinput, systemd),
    none of which query an llvm-config dependency at all.
    """
    path = os.path.join(BUILD_TMP, "meson-cross-smechos.ini")
    if os.path.exists(path):
        # Same staleness class as _cmake_cross_toolchain_file()/
        # _cross_exe_wrapper() (see their comments) -- BUILD_TMP survives
        # across container relaunches, but CROSS_LLVM_CONFIG is computed
        # from this process's own CROSS_LLVM_WORKDIR/CROSS_TOOLCHAIN_PREFIX,
        # so a file written by an earlier, differently-configured container
        # invocation can silently carry a dead llvm-config path forward.
        with open(path) as f:
            cached_txt = f.read()
        if (f"llvm-config = '{CROSS_LLVM_CONFIG}'" in cached_txt
                and os.path.isfile(CROSS_LLVM_CONFIG)
                and _MESON_CROSS_FILE_REV in cached_txt):
            return path
        log(f"Stale {path} (doesn't match this process's CROSS_LLVM_CONFIG "
            f"= {CROSS_LLVM_CONFIG}, or that file doesn't exist here) "
            "-- regenerating.", color=YELLOW)
    ensure(BUILD_TMP)
    wrapper = _cross_exe_wrapper()
    # Build-time glib tools: always the build machine's own. Meson's gnome
    # module (find_tool) checks the machine file's [binaries] BEFORE the
    # gio-2.0/glib-2.0 pkg-config variables, which point at the TARGET's
    # {target}/usr/bin once glib is cross-built (phase_glib) -- running
    # those target ELF tools on the build machine would be exactly the
    # implicit, unwrapped target execution _cross_exe_wrapper() exists to
    # rule out. Host glib is 2.80.x, same series as phase_glib's, so the
    # resource/schema formats match. Missing tools are simply left out.
    glib_tools = ("\n" + " " * 12).join(
        f"{t} = '{shutil.which(t)}'" for t in _HOST_GLIB_TOOLS if shutil.which(t))
    with open(path, "w") as f:
        f.write(f"# {_MESON_CROSS_FILE_REV}\n")
        f.write(textwrap.dedent(f"""\
            [binaries]
            c = '{CROSS_TRIPLET}-gcc'
            cpp = '{CROSS_TRIPLET}-g++'
            ar = '{CROSS_TRIPLET}-ar'
            strip = '{CROSS_TRIPLET}-strip'
            ranlib = '{CROSS_TRIPLET}-ranlib'
            pkg-config = 'pkg-config'
            llvm-config = '{CROSS_LLVM_CONFIG}'
            exe_wrapper = '{wrapper}'
            {glib_tools}

            [host_machine]
            system = 'linux'
            cpu_family = 'x86_64'
            cpu = 'x86_64'
            endian = 'little'

            [properties]
            needs_exe_wrapper = true
        """))
    return path

_CMAKE_TOOLCHAIN_REV = "# smechos-cmake-toolchain rev 2 (host python pinned)"


def _cmake_cross_toolchain_file():
    """Generate (once per process) a CMake toolchain file pointing at the
    RC4/FNDE cross-toolchain (CROSS_TRIPLET), for CMake-based cross phases
    (Qt6's cross pass; same content phase_cross_deps's SPIRV-Tools step
    writes inline; KDE Frameworks/Plasma's cross pass).

    Bug #41: CMAKE_CROSSCOMPILING_EMULATOR now points at the real
    _cross_exe_wrapper(), instead of being explicitly blanked. Blanking it
    was based on the same wrong same-arch-implies-same-ABI reasoning
    _meson_cross_file() used to rely on (see _cross_exe_wrapper()'s own
    docstring for the full argument) -- cross-built binaries link against
    the toolchain's own from-source glibc 2.41, not the container's
    native glibc, so any build-time codegen tool/custom command/try_run()
    probe CMake runs mid-build against a cross-built target binary needs
    a deliberate, guaranteed-correct loader, not whatever a bare
    execve() happens to resolve. Setting CMAKE_SYSTEM_NAME unconditionally
    (already the case, below) is what makes CMAKE_CROSSCOMPILING read
    TRUE in the first place -- this emulator is what CMake actually
    consults once that's true, for anything that needs to run a
    just-built target executable.
    """
    path = os.path.join(BUILD_TMP, "cmake-cross-smechos.cmake")
    if os.path.exists(path):
        # Same staleness class cmake_install() already guards against for
        # CMakeCache.txt (see its own comment): BUILD_TMP is bind-mounted
        # and persists across container relaunches, but CROSS_TOOLCHAIN_BIN
        # is computed from this *process's* CROSS_TOOLCHAIN_PREFIX (host
        # path by default, or SMECHOS_TOOLCHAIN_PREFIX override) -- a file
        # written by an earlier container invocation with a different
        # x-tools mount point/override survives here unchanged and was
        # never re-validated. Confirmed real, not hypothetical: hit this
        # exact case building plasma-login-manager against a cached file
        # that still pointed at /root/x-tools/... from some earlier
        # SMECHOS_TOOLCHAIN_PREFIX, while this container's actual mount
        # (and this process's own CROSS_TOOLCHAIN_BIN) was
        # /home/smech/x-tools/... -- "is not a full path to an existing
        # compiler tool" at cmake configure time.
        with open(path) as f:
            cached_txt = f.read()
        expected_cc = f"{CROSS_TOOLCHAIN_BIN}/{CROSS_TRIPLET}-gcc"
        if (f"set(CMAKE_C_COMPILER   {expected_cc})" in cached_txt and os.path.isfile(expected_cc)
                and _CMAKE_TOOLCHAIN_REV in cached_txt):
            return path
        log(f"Stale {path} (doesn't match this process's CROSS_TOOLCHAIN_BIN "
            f"= {CROSS_TOOLCHAIN_BIN}, or that compiler doesn't exist here) "
            "-- regenerating.", color=YELLOW)
    ensure(BUILD_TMP)
    wrapper = _cross_exe_wrapper()
    host_py = shutil.which("python3", path="/usr/bin:/bin") or "/usr/bin/python3"
    with open(path, "w") as f:
        f.write(textwrap.dedent(f"""\
            set(CMAKE_SYSTEM_NAME Linux)
            set(CMAKE_SYSTEM_PROCESSOR x86_64)
            set(CMAKE_C_COMPILER   {CROSS_TOOLCHAIN_BIN}/{CROSS_TRIPLET}-gcc)
            set(CMAKE_CXX_COMPILER {CROSS_TOOLCHAIN_BIN}/{CROSS_TRIPLET}-g++)
            set(CMAKE_AR           {CROSS_TOOLCHAIN_BIN}/{CROSS_TRIPLET}-ar)
            set(CMAKE_RANLIB       {CROSS_TOOLCHAIN_BIN}/{CROSS_TRIPLET}-ranlib)
            set(CMAKE_STRIP        {CROSS_TOOLCHAIN_BIN}/{CROSS_TRIPLET}-strip)
            set(CMAKE_CROSSCOMPILING_EMULATOR "{wrapper}")
            # Build-time scripts (breeze-icons' generate-24px-versions.py
            # needs lxml, ...) run on the build machine: never the target's
            # cross-built python3, which FindPython otherwise picks from the
            # target prefix once the python phase has run.
            set(Python3_EXECUTABLE {host_py} CACHE FILEPATH "build machine python")
            set(Python_EXECUTABLE  {host_py} CACHE FILEPATH "build machine python")
            set(PYTHON_EXECUTABLE  {host_py} CACHE FILEPATH "build machine python")
            {_CMAKE_TOOLCHAIN_REV}
        """))
    return path

def _qt6_cross_env(target):
    """Environment for phase_qt_deps's cross pass: resolve every dependency
    (freetype, fontconfig, libxcb, libxkbcommon, wayland, Mesa's libEGL/
    libGL, ...) ONLY against what phase_cross_deps/phase_wayland/phase_mesa
    already installed into {target}/usr -- same restrictive PKG_CONFIG_LIBDIR
    + PKG_CONFIG_SYSROOT_DIR pattern as _cross_deps_env() (see that
    function's own comment for why PKG_CONFIG_SYSROOT_DIR is safe here):
    every .pc file in this restricted lookup set was configured with
    --prefix=/usr, the real deploy path, same convention cross-deps used
    throughout, so sysroot-prefixing them back to {target}/usr resolves
    correctly with no container-vs-target ambiguity.
    """
    prefix = f"{target}/usr"
    e = dict(os.environ)
    e["PATH"] = f"{CROSS_TOOLCHAIN_BIN}:{e.get('PATH', '/usr/local/bin:/usr/bin:/bin')}"
    # The multiarch dir last: dbus-systemd installs libdbus-1 and dbus-1.pc
    # under lib/{MULTIARCH_TRIPLET} (plasma-workspace needs dbus-1).
    e["PKG_CONFIG_LIBDIR"] = (f"{prefix}/lib/pkgconfig:{prefix}/share/pkgconfig"
                              f":{prefix}/lib/{MULTIARCH_TRIPLET}/pkgconfig")
    e["PKG_CONFIG_PATH"] = ""
    e["PKG_CONFIG_SYSROOT_DIR"] = target
    e["CFLAGS"]   = f"-I{prefix}/include"
    e["CXXFLAGS"] = f"-I{prefix}/include"
    # rpath-link the multiarch dir too: cross-deps installs libdbus-1 there
    # (see its build_meson("dbus") comment), and without it the linker can't
    # resolve libdbus-1.so.3 as an indirect dependency (libatspi ->
    # libdbus-1): gtk3 failed on a fresh root. Long-lived roots only linked
    # because usr/lib held the CONTAINER's libdbus-1 (the R1 inverted layout).
    # ...and PulseAudio's private dir: libpulse.so.0 NEEDs
    # libpulsecommon-<ver>.so from usr/lib/pulseaudio (its RPATH), which the
    # cross linker otherwise looks for on the build machine (ktexteditor's
    # link failed with undefined pa_* symbols).
    e["LDFLAGS"]  = (f"-L{prefix}/lib -Wl,-rpath-link,{prefix}/lib"
                     f" -Wl,-rpath-link,{prefix}/lib/{MULTIARCH_TRIPLET}"
                     f" -Wl,-rpath-link,{prefix}/lib/pulseaudio")
    # Several KDE packages (kdoctools' meinproc6, kpackage's man-page gen)
    # build a target-arch tool mid-build and run it un-chrooted, right here
    # in the container, to generate docs from DocBook XML. That tool's
    # QStandardPaths lookups are driven entirely by XDG_DATA_DIRS, which
    # left unset defaults to the container's own (empty) /usr/share, never
    # {target}/usr/share where kdoctools' catalog files actually live --
    # see build_env_glibc()'s identical fix/comment for the first package
    # that hit this (kpackage itself, via _qt6_cross_env since that's the
    # env _kde_pkg() actually uses, not build_env_glibc).
    e["XDG_DATA_DIRS"] = f"{prefix}/share:" + e.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share")
    ensure(BUILD_TMP)
    e["TMPDIR"] = BUILD_TMP
    return e

def _split_staging_prefix(prefix):
    # Every caller passes prefix as exactly "<target>/usr" — the physical
    # staging location. CMAKE_INSTALL_PREFIX/--prefix must instead be the
    # *final runtime* prefix ("/usr"), with the staging root applied only at
    # install time via DESTDIR. Baking the staging path itself into
    # CMAKE_INSTALL_PREFIX/--prefix bakes the absolute build-root path into
    # RPATH/RUNPATH, compiled-in string constants, and installed unit files
    # (systemd, dbus, etc.) — those paths don't exist at boot on the real
    # target, causing "cannot open shared object file" / "No such file or
    # directory" failures at runtime.
    if not prefix.endswith("/usr"):
        raise ValueError(f"expected prefix ending in /usr, got: {prefix}")
    return prefix[: -len("/usr")]  # staging root ("target"), real prefix is always "/usr"

SPKG_MANIFEST_DIRNAME = ".spkg-manifests"

# Per-component build-provenance ledger: <sources>/.provenance/<component>.jsonl.
# One JSON line per installed file (path, sha256, component, cross flag). It lets
# cross-inventory.py prove files that cannot carry a compiler .comment (data-only
# libraries, assembled startfiles). See _record_provenance for what it does and
# does not claim.
PROVENANCE_DIRNAME = ".provenance"

def _snapshot_tree(root):
    """Set of every file's path (relative to `root`) that exists right now.
    Just directory-entry listing (os.walk), no per-file stat() calls -- cheap
    even against a rootfs with 100k+ files, since existence is all that's
    needed for the diff in _record_component_manifest."""
    paths = set()
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            paths.add(os.path.relpath(os.path.join(dirpath, fn), root))
    return paths

def _sha256_file(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _ledger_regular_elf_rels(root, rels):
    """The entries of `rels` that are regular (non-symlink) ELF files under `root`."""
    out = []
    for rel in rels:
        p = os.path.join(root, rel)
        if os.path.islink(p) or not os.path.isfile(p):
            continue
        try:
            with open(p, "rb") as f:
                if f.read(4) == b"\x7fELF":
                    out.append(rel)
        except OSError:
            pass
    return out


def _record_provenance(target, component, root, rels, cross, version="", sources_map=None,
                       note=""):
    """Record a build-provenance ledger entry (path, sha256) for each file in
    `rels` (relative to `root`) in <sources>/.provenance/<component>.jsonl.

    What an entry claims: "at install time, this exact content (sha256) was
    installed by `component`, and `cross` says whether that phase ran with the
    RC4 cross-toolchain". It is evidence about the build, NOT a compiler stamp,
    and it is only as good as the `cross=True` flag, which callers may set only
    for phases whose code shows the cross toolchain is used. `sources_map`
    (rel -> source file) also records the sha256 of the file it was copied from
    (e.g. a toolchain-sysroot startfile). Existing entries for the same path are
    replaced, so a rerun refreshes the hashes instead of leaving stale ones.
    cross-inventory.py counts an entry only if the file's current sha256 still
    matches and cross is true."""
    ledger_dir = os.path.join(sources(target), PROVENANCE_DIRNAME)
    ensure(ledger_dir)
    path = os.path.join(ledger_dir, f"{component}.jsonl")
    entries = {}
    if os.path.exists(path):
        with open(path) as f:
            for ln in f:
                ln = ln.strip()
                if ln:
                    e = json.loads(ln)
                    entries[e["path"]] = e
    n = 0
    for rel in rels:
        p = os.path.join(root, rel)
        if os.path.islink(p) or not os.path.isfile(p):
            continue
        e = {"path": rel.lstrip("/"), "sha256": _sha256_file(p), "component": component,
             "version": version, "cross": bool(cross),
             "triplet": CROSS_TRIPLET if cross else ""}
        if sources_map and rel in sources_map and os.path.isfile(sources_map[rel]):
            e["source"] = sources_map[rel]
            e["source_sha256"] = _sha256_file(sources_map[rel])
        if note:
            e["note"] = note
        entries[e["path"]] = e
        n += 1
    with open(path, "w") as f:
        for k in sorted(entries):
            f.write(json.dumps(entries[k], sort_keys=True) + "\n")
    log(f"  provenance: {component} -> {n} files hashed (cross={bool(cross)})", color=CYAN)
    return n


def _record_component_manifest(target, pkg_name, root, before_snapshot, pkg_version="0.0.0",
                              cross=False):
    """Record every file under `root` that exists now but didn't exist in
    `before_snapshot` (a _snapshot_tree(root) taken right before this
    component's install step ran) as belonging to `pkg_name`, for later
    per-component .spkg packaging.

    A real before/after diff, not an mtime-window guess -- an earlier
    version of this function filtered by "mtime >= install_time - 1s",
    which turned out to be badly wrong: CMake's install() step routinely
    preserves a file's original build/tarball timestamp rather than
    stamping "now" on it. Confirmed directly on a real build: a real,
    fully-installed package's .upd config file carried a mtime from the
    upstream tarball's original packaging date, months before this build
    ever ran. The mtime filter silently missed it, and worse, silently
    missed the package's own compiled .so file the same way in several
    cases -- kwidgetsaddons.spkg came out of a real build containing only
    a Designer plugin, not libKF6WidgetsAddons.so.6 itself, and 14 other
    packages recorded zero files despite building successfully. Existence-
    based diffing has no such blind spot: a path that's newly present
    belongs to whatever just ran, whatever timestamp it happens to carry.
    """
    manifest_dir = os.path.join(sources(target), SPKG_MANIFEST_DIRNAME)
    ensure(manifest_dir)
    after = _snapshot_tree(root)
    files = sorted(after - before_snapshot)
    # First line is "version: X" (parsed by the .spkg packaging phase),
    # rest is the sorted file list -- avoids a second lookup/guess at
    # packaging time for which KF6_VER/PLASMA_VER/QT6_VER a given
    # component's manifest corresponds to.
    manifest_path = os.path.join(manifest_dir, f"{pkg_name}.filelist")
    # Re-running a phase reinstalls files that already exist, so the diff is
    # empty. Don't let that overwrite a real manifest with an empty one
    # (found 2026-10-30: readline and ell lost their file lists on a rerun).
    if not files and os.path.exists(manifest_path):
        with open(manifest_path) as f:
            _old = [ln for ln in f.read().splitlines()[1:] if ln.strip()]
        if _old:
            log(f"  manifest: {pkg_name} {pkg_version} -> kept {len(_old)} files from the earlier run",
                color=CYAN)
            if cross:
                _record_provenance(target, pkg_name, root, _ledger_regular_elf_rels(root, _old),
                                   True, pkg_version)
            return len(_old)
    with open(manifest_path, "w") as f:
        f.write(f"version: {pkg_version}\n")
        f.write("\n".join(files) + ("\n" if files else ""))
    log(f"  manifest: {pkg_name} {pkg_version} -> {len(files)} files", color=CYAN)
    if cross:
        # `cross=True` is passed only by phases that build with the RC4 toolchain.
        _record_provenance(target, pkg_name, root, _ledger_regular_elf_rels(root, files),
                           True, pkg_version)
    return len(files)

def _record_per_binary_manifests(target, root, before_snapshot, pkg_prefix, pkg_version="0.0.0",
                                  bindir="usr/bin"):
    """Split one install's newly-installed files into one manifest per
    binary under `bindir`, instead of one bundled manifest for the whole
    upstream project.

    Worth doing specifically for a project like coreutils: one tarball,
    one ./configure && make install, but ~100 genuinely independent real
    ELF binaries (ls, cp, mv, rm, cat, ...) -- not symlinks to each
    other, not a busybox-style multicall binary. Bundling all of those
    into one coreutils.spkg means a change to `ls` forces reinstalling
    `cp`/`mv`/`rm`/everything else too; splitting them cuts that blast
    radius down to the one binary that actually changed. NOT applied to
    grep/sed/gawk/tar/gzip/xz elsewhere in this pipeline -- those really
    are one real binary plus symlinks/wrappers pointing back at itself,
    so splitting would just separate a binary from its own aliases for
    no benefit.

    Files outside `bindir` (man pages, a shared info manual covering
    every utility, locale data) can't be reliably attributed to one
    specific binary -- bucketed into a single "{pkg_prefix}-common"
    manifest instead of guessing wrong.
    """
    manifest_dir = os.path.join(sources(target), SPKG_MANIFEST_DIRNAME)
    ensure(manifest_dir)
    after = _snapshot_tree(root)
    new_files = after - before_snapshot
    bindir_prefix = bindir.rstrip("/") + "/"
    buckets = {}
    common = []
    for f in new_files:
        if f.startswith(bindir_prefix) and "/" not in f[len(bindir_prefix):]:
            buckets.setdefault(os.path.basename(f), []).append(f)
        else:
            common.append(f)
    for binname, files in buckets.items():
        pkg_name = f"{pkg_prefix}-{binname}"
        with open(os.path.join(manifest_dir, f"{pkg_name}.filelist"), "w") as f_:
            f_.write(f"version: {pkg_version}\n")
            f_.write("\n".join(sorted(files)) + "\n")
    if common:
        pkg_name = f"{pkg_prefix}-common"
        with open(os.path.join(manifest_dir, f"{pkg_name}.filelist"), "w") as f_:
            f_.write(f"version: {pkg_version}\n")
            f_.write("\n".join(sorted(common)) + "\n")
    total_pkgs = len(buckets) + (1 if common else 0)
    log(f"  manifest: {pkg_prefix} split into {len(buckets)} per-binary + "
        f"{1 if common else 0} common package(s) -> {len(new_files)} files total",
        color=CYAN)
    return total_pkgs

# Toolchain-runtime SONAMEs that must NEVER be resolved via the LD_LIBRARY_PATH
# cmake_install() hands to ninja: these are exactly the libraries the HOST
# `cmake`/`ninja` binaries themselves are dynamically linked against. The
# target rootfs's own copies of them (real files in usr/lib/{MULTIARCH_TRIPLET},
# and -- since _symlink_arch_libs() -- also plain-named symlinks directly in
# usr/lib) are a *different*, cross-built glibc (2.41) than the container's
# native one. If a directory containing any of these same-named libs ends up
# on ninja's own LD_LIBRARY_PATH, ninja's loader resolves them there instead
# of the container's real copies -- same SONAME, incompatible ABI -- and
# ninja itself breaks (confirmed: "ninja: fatal: gettimeofday: Inappropriate
# ioctl for device", a vDSO/glibc-version mismatch symptom, not a real device
# error). Target build-time tools (katehighlightingindexer etc.) that
# genuinely need the cross glibc get it from their own build-tree RPATH / the
# cross compiler's sysroot, never from this list.
_KDE_BUILDTOOL_LD_BLOCKLIST = (
    "libc.so", "libm.so", "libpthread.so", "libdl.so", "librt.so",
    "libresolv.so", "libutil.so", "libnsl.so", "libcrypt.so",
    "libstdc++.so", "libgcc_s.so", "ld-linux-x86-64.so",
    "libssl.so", "libcrypto.so",
)

def _kde_buildtool_libdir(arch_dir):
    """A filtered copy of the target's usr/lib/{MULTIARCH_TRIPLET} (arch_dir)
    AND its parent usr/lib's symlinks, for cmake_install()'s ninja
    LD_LIBRARY_PATH -- every KF6/Qt6 .so EXCEPT the toolchain-runtime libs in
    _KDE_BUILDTOOL_LD_BLOCKLIST (see its docstring for why those must stay
    out). Both dirs, not just arch_dir: KDE's ECM/GNUInstallDirs doesn't
    reliably detect this is a multiarch target under the cross toolchain
    file (no CMAKE_LIBRARY_ARCHITECTURE set there), so most KF6 packages'
    own .so lands in the plain top-level usr/lib instead of the multiarch
    dir confirmed by directly checking where karchive installed
    libKF6Archive.so* -- only usr/lib, nothing under usr/lib/{MULTIARCH_TRIPLET}
    at all. A build-time tool needing an EARLIER KF6 package (e.g. kdoctools'
    meinproc6 needing libKF6Archive.so.6) would silently fail to find it
    without also scanning here. Regenerated on every call -- cheap (symlinks
    only) and keeps up with newly-installed packages as phase_kde
    progresses, same rationale as the qca container-mirror step being
    deliberately unstamped.
    """
    out_dir = os.path.join(BUILD_TMP, "kde-buildtool-libs")
    ensure(out_dir)
    # Plain top-level dir scanned FIRST, multiarch dir as fallback: a stale
    # libxml2.so.2.9.14 sitting in the multiarch dir (an early cross-deps
    # leftover) was winning over a correct, newer libxml2.so.2.13.5 freshly
    # cross-built at the top level -- same SONAME (libxml2.so.2), so
    # whichever dir got scanned first silently decided which one every
    # build-time tool actually loads. meinproc6 was compiled against the
    # 2.13 headers but was loading the 2.9 runtime, producing a hard
    # version-mismatch ("compiled against libxml 213 using older 209") that
    # made its own internal xmllint validation step fail. The top-level dir
    # consistently had the more current library for every case checked.
    for src_dir in (os.path.dirname(arch_dir), arch_dir):
        if not os.path.isdir(src_dir):
            continue
        for fname in os.listdir(src_dir):
            if ".so" not in fname or not fname.startswith("lib"):
                continue
            if any(fname.startswith(b) for b in _KDE_BUILDTOOL_LD_BLOCKLIST):
                continue
            dest = os.path.join(out_dir, fname)
            if not os.path.lexists(dest):
                symlink(os.path.join(src_dir, fname), dest)
    return out_dir

def _clean_build_tmp(build_dir, src_dir=None):
    """SMECHOS_CLEAN_BUILD_TMP=1: after a successful install, remove the
    package's build dir (and its source dir, passed only for the final cross
    pass -- Qt builds host and target from one tree) when they are directly
    under BUILD_TMP. For machines whose disk cannot hold every KDE build dir
    at once (the cloud real run). Host-tool installs are never touched."""
    if os.environ.get("SMECHOS_CLEAN_BUILD_TMP") != "1":
        return
    root = os.path.realpath(BUILD_TMP)
    for d in (build_dir, src_dir):
        if not d:
            continue
        rd = os.path.realpath(d)
        name = os.path.basename(rd)
        if (os.path.dirname(rd) != root or "host-install" in name
                or "host_install" in name or "llvm" in name.lower()):
            continue
        shutil.rmtree(rd, ignore_errors=True)
        log(f"cleaned build tmp: {name}", color=CYAN)


def cmake_install(src_dir, prefix, extra_args=None, env=None, build_dir=None, pkg_name=None, pkg_version="0.0.0", cross=False):
    """cross=True: build against CROSS_TRIPLET via _cmake_cross_toolchain_file()
    + QT_HOST_PATH pointing at the same host_install phase_qt_deps already
    built (BUILD_TMP/qt6-host-install -- not rebuilt here, just reused).
    Opt-in per call, same incremental pattern as meson_install()'s
    cross_file= -- callers must still pass a cross-appropriate `env`
    (e.g. _qt6_cross_env(target)) for PATH/PKG_CONFIG/CFLAGS/LDFLAGS; this
    flag only adds the two -D's the toolchain file alone can't express.
    A dedicated kwarg instead of hand-adding these two args at each of
    phase_kde's ~140 call sites specifically to avoid the kind of silent
    miss that let qtbase link against the container's own harfbuzz earlier
    this session.
    """
    bd = build_dir or os.path.join(src_dir, "build")
    _cache_file = os.path.join(bd, "CMakeCache.txt")
    if os.path.isfile(_cache_file):
        # CMakeCache.txt caches CMAKE_CXX_COMPILER/CMAKE_C_COMPILER (and
        # everything cmake auto-derives from them -- CMAKE_LINKER, CMAKE_NM,
        # CMAKE_OBJCOPY, CMAKE_OBJDUMP, CMAKE_READELF, CMAKE_*_COMPILER_AR/
        # RANLIB) from whenever this build_dir was FIRST configured, and
        # cmake's incremental reconfigure never re-probes them even when a
        # completely different -DCMAKE_TOOLCHAIN_FILE= is passed on a later
        # invocation. On a long-lived build_tmp that persists across many
        # container relaunches (some pre-dating containerization entirely),
        # that cached compiler path can point at a host-side location
        # (e.g. /home/smech/x-tools/...) that doesn't exist inside THIS
        # container (/root/x-tools/...), and configure fails with "is not a
        # full path to an existing compiler tool" even though the toolchain
        # file being passed right now is completely correct (confirmed on
        # yaml-cpp-build). Detect by checking whether the cached compiler
        # path actually exists in this container; if not, the whole cache
        # (and any object files compiled against it) is unusable here --
        # wipe and reconfigure clean rather than erroring.
        _stale = True
        try:
            with open(_cache_file) as f:
                for _line in f:
                    if _line.startswith("CMAKE_CXX_COMPILER:") or _line.startswith("CMAKE_C_COMPILER:"):
                        _cached_path = _line.split("=", 1)[1].strip()
                        if _cached_path and os.path.isfile(_cached_path):
                            _stale = False
        except OSError:
            pass
        if _stale:
            shutil.rmtree(bd, ignore_errors=True)
            log(f"Stale CMakeCache.txt in {bd} (cached compiler path doesn't exist in this container) -- wiping for a clean reconfigure", color=YELLOW)
    ensure(bd)
    # Always resolve cmake/ninja from the host system PATH, never from the
    # build root — a partially-installed cmake there can't find its own modules.
    _host = "/usr/local/bin:/usr/bin:/bin"
    cmake_bin = shutil.which("cmake", path=_host) or "cmake"
    ninja_bin = shutil.which("ninja", path=_host) or "ninja"
    # Ensure build-time tools (generated executables like katehighlightingindexer,
    # kcmdesktopfilegenerator, etc.) find our Qt/KF6 libs at build time.
    # These tools have no RUNPATH so LD_LIBRARY_PATH must be set in the env.
    # host_env: what the `cmake` binary itself runs under (configure + --install
    # steps below). Deliberately WITHOUT the target-rootfs LD_LIBRARY_PATH
    # injection -- _symlink_arch_libs() (called at the top of phase_kde) plants
    # plain-named top-level symlinks (usr/lib/libc.so.6, libstdc++.so.6,
    # libm.so.6, libgcc_s.so.1, libssl.so.3, libcrypto.so.3, ...) pointing at
    # this cross-built glibc 2.41 rootfs's real multiarch libs, for the TARGET
    # linker's benefit. If that same directory is on LD_LIBRARY_PATH when the
    # HOST's own `cmake` process starts, the host's dynamic loader resolves
    # cmake's own libc.so.6/libstdc++.so.6/etc SONAMEs there instead of the
    # container's real ones -- same SONAME, incompatible glibc ABI -- and
    # cmake segfaults before it even reaches qca's CMakeLists.txt (confirmed:
    # reproduced standalone, `LD_LIBRARY_PATH=<target>/usr/lib cmake --version`
    # segfaults the same way, LD_DEBUG=libs shows it `calling init` on the
    # target's libc.so.6 symlink). Same bug class as the RUNPATH-poisoned
    # target-coreutils issue phase_systemd hit earlier.
    host_env = dict(env) if env else dict(os.environ)
    # build_env: what `ninja` (and the build-time-generated KDE tools, e.g.
    # katehighlightingindexer, it invokes as children with no RUNPATH of
    # their own) runs under -- these DO need to find the target's just-built
    # KF6/Qt6 libs at build time, so they keep the LD_LIBRARY_PATH injection.
    build_env = dict(host_env)
    prefix_arch_lib = f"{prefix}/lib/{MULTIARCH_TRIPLET}"
    # LD_LIBRARY_PATH: runtime loader path for build-time tools (no RUNPATH).
    # Deliberately NOT prefix_lib/prefix_arch_lib directly -- see
    # _kde_buildtool_libdir()'s and _KDE_BUILDTOOL_LD_BLOCKLIST's docstrings:
    # those dirs' bare libc.so.6/libstdc++.so.6/etc would poison ninja's own
    # process the same way they poisoned cmake above.
    buildtool_libdir = _kde_buildtool_libdir(prefix_arch_lib)
    existing_ldp = build_env.get("LD_LIBRARY_PATH", "")
    if buildtool_libdir not in existing_ldp:
        build_env["LD_LIBRARY_PATH"] = f"{buildtool_libdir}:{existing_ldp}" if existing_ldp else buildtool_libdir
    # LIBRARY_PATH: linker search path so arch-specific libs (libsystemd etc.) are found
    existing_lp = build_env.get("LIBRARY_PATH", "")
    if prefix_arch_lib not in existing_lp:
        build_env["LIBRARY_PATH"] = f"{prefix_arch_lib}:{existing_lp}" if existing_lp else prefix_arch_lib
    target_root = _split_staging_prefix(prefix)
    run([cmake_bin, src_dir,
         "-G", "Ninja",
         "-DCMAKE_INSTALL_PREFIX=/usr",
         "-DCMAKE_BUILD_TYPE=Release",
         # KDE's ECM/KDECMakeSettings modules default to baking the build-time
         # library search path (derived from CMAKE_PREFIX_PATH, i.e. the
         # staging root) into each installed binary's RPATH. Since
         # CMAKE_INSTALL_PREFIX is now correctly "/usr" rather than the
         # staging path, that auto-derived RPATH would otherwise still leak
         # the staging root in — same failure mode as an unfixed
         # CMAKE_INSTALL_PREFIX, just via a different mechanism. Force the
         # install RPATH to the real runtime lib dir instead.
         "-DCMAKE_SKIP_BUILD_RPATH=FALSE",
         "-DCMAKE_BUILD_WITH_INSTALL_RPATH=FALSE",
         "-DCMAKE_INSTALL_RPATH_USE_LINK_PATH=FALSE",
         f"-DCMAKE_INSTALL_RPATH=/usr/lib/{MULTIARCH_TRIPLET}",
         # This rootfs's Qt6 was built with QT_INSTALL_PLUGINS=/usr/plugins
         # (non-multiarch), not the lib/<triplet>/plugins path KDE's ECM/
         # KDECMakeSettings computes by default from CMAKE_INSTALL_LIBDIR.
         # Without this override, KDE packages install their Qt plugins
         # (KCMs, kpart, applets, ...) to a directory Qt's plugin loader
         # never scans -- they build and link fine, and are simply invisible
         # at runtime (e.g. a KCM that never appears in System Settings).
         "-DKDE_INSTALL_PLUGINDIR=/usr/plugins",
         # Same mismatch, same fix, for QML modules: this Qt6 expects its
         # standard non-multiarch QT_INSTALL_QML=/usr/qml (confirmed by
         # ecm_find_qmlmodule()/find_package(...-QMLModule) searching
         # exactly {prefix}/qml -- not the lib/<triplet>/qml path ECM's
         # KDECMakeSettings computes by default from CMAKE_INSTALL_LIBDIR).
         # Without this, Kirigami (and every other KF6 package shipping
         # QML, e.g. kdeclarative/ksvg/plasma-framework) installs its QML
         # files somewhere Qt's own module lookup never checks, so every
         # later find_package(Foo-QMLModule) for it fails outright.
         "-DKDE_INSTALL_QMLDIR=/usr/qml",
         ] + ([f"-DCMAKE_TOOLCHAIN_FILE={_cmake_cross_toolchain_file()}",
               f"-DQT_HOST_PATH={os.path.join(BUILD_TMP, 'qt6-host-install')}"]
              if cross else [])
           # SMECHOS_CMAKE_FIND_ROOT=1: root every cross package's CMake searches
           # at the target (_cmake_target_root_args), not just the packages that
           # pass it themselves. Without it find_library/find_package can still
           # resolve the build container's /usr/lib/x86_64-linux-gnu. Off by
           # default until a full KDE rebuild with it on has been watched
           # (STATUS.md); CMake does not re-root paths already under the root,
           # so the -DCMAKE_PREFIX_PATH={target}/usr callers keep working.
           + (_cmake_target_root_args(target_root)
              if cross and os.environ.get("SMECHOS_CMAKE_FIND_ROOT") == "1" else [])
           + (extra_args or []), cwd=bd, env=host_env)
    run([ninja_bin, "-j", nproc(), "-k", "0"], cwd=bd, env=build_env, check=False)
    install_env = dict(host_env)
    install_env["DESTDIR"] = target_root
    _before = _snapshot_tree(target_root) if pkg_name else None
    run([cmake_bin, "--install", bd], env=install_env, sudo=(os.geteuid() != 0))
    if pkg_name:
        _record_component_manifest(target_root, pkg_name, target_root, _before, pkg_version)
    _clean_build_tmp(bd, src_dir if cross else None)

def meson_install(src_dir, prefix, extra_args=None, env=None, build_dir=None, pkg_name=None, pkg_version="0.0.0", cross_file=None, tolerate_build_failures=None, extra_path=None):
    """cross_file: optional path to a Meson cross-file (see
    _meson_cross_file()) -- when given, the package is built with the
    RC4/FNDE cross-toolchain instead of natively. Opt-in per call so every
    existing meson_install() caller keeps building natively until it's
    deliberately converted, same incremental approach as phase_kernel/
    phase_wayland/phase_wayland_protocols/phase_libinput.

    tolerate_build_failures: optional path (relative to `prefix`) that
    MUST exist after install for the call to count as successful, used
    to opt in to tolerating *other* build failures along the way. Needed
    for systemd specifically: several of its own subdirectories register
    test-/fuzz-prefixed executables via a raw `executables += [...]`
    entry that skips the `test_template`/`fuzz_template` helper
    responsible for setting `build_by_default` from the `tests`/
    `fuzz-tests` options (confirmed directly in systemd's own
    meson.build: that key is read per-entry via `dict.get(...)`, with no
    fallback for entries that never set it, and Meson's own
    `executable()` defaults an unset `build_by_default` to true) --
    `-Dtests=false`/`-Dfuzz-tests=false` can't reach those specific
    entries, and (confirmed empirically) even a bare `ninja ... install`
    still triggers Meson's own internal full-build-first behavior, so
    there's no way to make ninja skip attempting them at all. They're
    genuine upstream gaps, not anything this pipeline's own flags caused,
    and none of the targets this project actually needs depends on them.
    Default `None` keeps every existing caller's original strict
    behavior -- this is opt-in per call, not a global policy change."""
    bd = build_dir or os.path.join(src_dir, "build")
    if os.path.exists(bd):
        shutil.rmtree(bd)
    target_root = _split_staging_prefix(prefix)
    # meson/ninja are HOST-side orchestration tools (meson probes compilers/
    # pkg-config; ninja is itself a dynamically-linked binary that has to
    # start up before it can spawn anything) -- none of them may inherit
    # LD_LIBRARY_PATH/PATH/PKG_CONFIG_PATH pointing at the target's own
    # dirs, or the host's tools try to resolve THEIR OWN shared libraries
    # (libpython, ninja's own libc dependency, etc.) against whatever
    # happens to already exist in target/usr/lib -- which can be an
    # incompatible version (hit this when target was pre-populated from an
    # existing built rootfs rather than built fresh; a from-scratch build
    # never has its own target/usr/lib/.../libc.so.6 yet by the time these
    # tools first run, which is why this was latent rather than a
    # from-scratch-build bug -- first hit as a meson/python crash, then as
    # meson's own pkg-config/cmake subprocess probes picking up stale
    # target-bundled configs, then as ninja itself crashing on startup).
    # meson_install() was originally only used for low-level meson-based C
    # libraries (Mesa, Wayland, libinput) that don't need to execute
    # target-built codegen tools mid-build the way Qt6/KDE's separate CMake
    # path does -- AppStream's -Dqt=true build broke that assumption (needs
    # moc/uic/rcc/lrelease, which only exist in our self-built target Qt6,
    # never in the container). Appending (not prepending) the target's Qt6
    # tool dirs to PATH lets meson find those specific tools as a fallback
    # without a host tool of the same name ever losing to a target one.
    # It's safe to actually *run* them despite LD_LIBRARY_PATH staying
    # stripped below: verified their RUNPATH is
    # "/usr/lib/x86_64-linux-gnu:$ORIGIN/../lib" -- the first (absolute,
    # broken when un-chrooted) entry just falls through to the second
    # ($ORIGIN-relative, i.e. real relative to the binary's own location on
    # disk) for every library, so they resolve their own Qt6 .so files
    # correctly with no extra environment at all.
    host_env = dict(env) if env else dict(os.environ)
    host_env.pop("LD_LIBRARY_PATH", None)
    host_env["PATH"] = (
        os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
        + f":{prefix}/bin:{prefix}/libexec")
    if extra_path:
        # Opt-in per call (like `cross=` elsewhere in this file): lets a
        # caller inject genuinely-native build-time tool dirs (e.g.
        # AppStream's -Dqt=true needing moc/uic/rcc/lrelease from
        # qt6-host-install) ahead of everything else, without this
        # function's own PATH rebuild above silently discarding whatever
        # the caller had already put in `env["PATH"]`.
        host_env["PATH"] = f"{extra_path}:{host_env['PATH']}"
    if cross_file:
        # Cross-compiler bin dir goes first so the bare names in the
        # cross-file's [binaries] section (e.g. x86_64-smechos-linux-gnu-gcc)
        # resolve to the RC4/FNDE toolchain, not any same-named host tool.
        host_env["PATH"] = f"{CROSS_TOOLCHAIN_BIN}:{host_env['PATH']}"
    # PKG_CONFIG_PATH (unlike PATH/LD_LIBRARY_PATH above) is safe to point at
    # the target prefix too: pkg-config only ever reads .pc text files, it
    # never dynamically links against what they describe, so this can't
    # trigger the host-tool-crash scenario the comment above warns about.
    # It has to include the target prefix, though -- packages built earlier
    # in this same phase by meson_install() itself (wayland, wayland-protocols)
    # land their .pc files only under the target staging root, never in any
    # apt-installed/host location, so later meson-based packages that
    # legitimately depend on them (e.g. xkbcommon's wayland support needing
    # wayland-client/wayland-protocols) can't find them without this.
    # RC4/FNDE: this used to unconditionally overwrite PKG_CONFIG_PATH from
    # bare os.environ, discarding anything the caller had already set on
    # `env` (e.g. phase_mesa adding CROSS_SPIRV_TRANSLATOR_BUILD, whose .pc
    # file lives outside any target/container search path at all) -- the
    # caller's own setup was silently thrown away before meson ever ran.
    # Prepend onto whatever the caller actually passed in instead.
    _caller_pkg_config_path = host_env.get(
        "PKG_CONFIG_PATH",
        f"/usr/lib/{MULTIARCH_TRIPLET}/pkgconfig:/usr/share/pkgconfig:/usr/lib/pkgconfig")
    host_env["PKG_CONFIG_PATH"] = (
        f"{prefix}/lib/{MULTIARCH_TRIPLET}/pkgconfig:{prefix}/lib/pkgconfig:{prefix}/share/pkgconfig:"
        + _caller_pkg_config_path)
    # PKG_CONFIG_SYSROOT_DIR was tried here and reverted: it globally
    # prepends the sysroot to *every* resolved .pc file's absolute paths,
    # which fixed Qt6's own .pc files (their Cflags/-I bakes in the real
    # deployment prefix "/usr", not "{target}/usr" -- unlike CMake's
    # relocatable _IMPORT_PREFIX pattern, .pc files aren't relocatable this
    # way) but broke gobject-introspection-1.0.pc, whose g_ir_scanner tool
    # variable legitimately points at the *container's* own real /usr
    # (apt-installed there on purpose, see Dockerfile.build). PKG_CONFIG_PATH
    # mixes target-only and container-only .pc files by design, and
    # PKG_CONFIG_SYSROOT_DIR can't tell those two cases apart -- see
    # _fix_target_pc_prefix() instead, which corrects the target's own .pc
    # files in place (Qt6 specifically, so far) rather than reinterpreting
    # every .pc file's paths at lookup time.
    cross_setup_args = [f"--cross-file={cross_file}"] if cross_file else []
    run(["meson", "setup", bd, src_dir,
         "--prefix=/usr", "--buildtype=release",
         ] + cross_setup_args + (extra_args or []), env=host_env)
    # No separate bare `ninja -C bd` build step before this -- harmless to
    # drop for every existing caller (Mesa, Wayland, libinput, ...). For
    # the tolerate_build_failures path specifically, see the comments
    # inline below: `ninja install` itself can't tolerate failures no
    # matter what flags you give it (it never reaches the install script
    # at all once any default-target dependency fails), so that path
    # builds and installs as two separate, directly-invoked steps instead.
    install_env = dict(host_env)
    install_env["DESTDIR"] = target_root
    _before = _snapshot_tree(target_root) if pkg_name else None
    if tolerate_build_failures:
        # `ninja -C bd install` refuses to even START the install step
        # when any target fails: the generated `install` rule is
        # `install -> meson-internal__install -> | all` (order-only dep
        # on the WHOLE default target set), and ninja won't run a target
        # whose order-only dependency itself failed to complete -- so -k
        # on the "install" invocation never actually reaches the install
        # script at all (confirmed by reading the generated build.ninja).
        # Fix: do the two steps meson normally chains for us, ourselves,
        # separately. First, build everything ninja can reach, tolerating
        # the known-broken test-/fuzz-only targets (-k <big number>,
        # check=False -- ninja's exit code is non-zero whenever *any*
        # target failed, -k or not; real success is judged by the
        # sentinel file check below).
        run(["ninja", "-C", bd, "-k", "100000"],
            env=host_env, sudo=(os.geteuid() != 0), check=False)
        # Then invoke meson's own installer directly, bypassing ninja's
        # "install" alias entirely -- so the `| all` order-only gate
        # never comes into play. --no-rebuild is exactly what the
        # generated ninja rule itself passes (confirmed in build.ninja:
        # `COMMAND = meson install --no-rebuild`), so this is the same
        # install meson would have run, just invoked without ninja's
        # build-completeness gate in front of it.
        result = run(["meson", "install", "--no-rebuild", "-C", bd],
                     env=install_env, sudo=(os.geteuid() != 0), check=False)
        sentinel = os.path.join(target_root, tolerate_build_failures)
        if not os.path.exists(sentinel):
            err(f"meson_install (tolerating build failures): expected "
                f"'{sentinel}' to exist after install, but it doesn't -- "
                f"this is a real failure, not just the known test/fuzz "
                f"gap. meson install exit code was {result.returncode}.")
        log(f"meson_install: tolerated known test/fuzz build failures; "
            f"real target '{tolerate_build_failures}' confirmed present "
            f"(meson install exit {result.returncode}).", color=YELLOW)
    else:
        run(["ninja", "-C", bd, "install"], env=install_env, sudo=(os.geteuid() != 0))
    if pkg_name:
        _record_component_manifest(target_root, pkg_name, target_root, _before, pkg_version)
    _clean_build_tmp(bd, src_dir if cross_file else None)

def _fix_target_pc_prefix(target):
    """Rewrite `prefix=/usr` to `prefix={target}/usr`, but ONLY in .pc
    files belonging to packages this pipeline itself builds into the
    target (Qt6 so far) -- deliberately an include-list, not a blanket
    sweep of every .pc file under the target rootfs.

    Tried the blanket sweep first and had to revert it: the target rootfs
    (pre-populated from an earlier build, not created fresh by this
    session -- see project memory) turns out to carry a bunch of *stray*
    .pc files left over from that prior population (glib-2.0.pc,
    libxml-2.0.pc, gobject-introspection-1.0.pc, likely more) that don't
    correspond to any real headers/binaries actually present under
    {target}/usr at all -- they're apt-package .pc files that only work,
    to the extent they ever did, by accident: their unmangled "prefix=/usr"
    happens to coincidentally match the *container's* real installation of
    the same package (installed there deliberately, see Dockerfile.build),
    not the target's. Rewriting those breaks that accidental-but-working
    resolution and points them at target paths with nothing real behind
    them (confirmed: /mnt/smechos_build_root/usr/include/glib-2.0 doesn't
    exist). Qt6's own .pc files are different -- genuinely built by this
    pipeline (phase_qt_deps -> cmake_install(), --prefix=/usr per
    _split_staging_prefix's staging convention) with real matching headers
    on disk under target, so only those get rewritten.

    Unlike CMake's exports (relocatable via _IMPORT_PREFIX computed from
    the file's own on-disk location), pkg-config .pc files have no
    equivalent mechanism; PKG_CONFIG_SYSROOT_DIR was tried as a
    lookup-time alternative (see meson_install()'s comment) but rejected
    for the same reason as the blanket sweep -- it can't distinguish
    target-built .pc files from container-only ones sharing the same
    PKG_CONFIG_PATH search either.
    """
    import re
    fixed = 0
    for pat in (f"{target}/usr/lib/*/pkgconfig/Qt6*.pc",
                f"{target}/usr/lib/pkgconfig/Qt6*.pc"):
        for pc in glob.glob(pat):
            with open(pc) as f:
                txt = f.read()
            new_txt = re.sub(r"^prefix=/usr$", f"prefix={target}/usr", txt, flags=re.MULTILINE)
            if new_txt != txt:
                with open(pc, "w") as f:
                    f.write(new_txt)
                fixed += 1
    log(f"Rewrote prefix= in {fixed} target Qt6 .pc file(s) for un-chrooted pkg-config use", color=GREEN)

# ── Phase implementations ─────────────────────────────────────────────────────


def phase_write_etc(target):
    log_phase("etc", "Write /etc skeleton")
    etc = os.path.join(target, "etc")
    ensure(etc)

    files = {
        "hostname":    "smechos\n",
        "hosts":       "127.0.0.1  localhost\n127.0.1.1  smechos\n::1  localhost\n",
        "resolv.conf": "nameserver 1.1.1.1\nnameserver 8.8.8.8\n",
        # Read by spk (see Smech-Labs/spk's load_repos()) instead of a
        # hardcoded URL baked into the binary. pkg.smech.xyz is the
        # independent repo (Cloudflare Worker + R2); GitHub Releases stays
        # as a lower-priority fallback rather than being dropped outright.
        "spk-repo-conf.yaml": (
            "repos:\n"
            "  - name: smech-pkg\n"
            "    url: https://pkg.smech.xyz\n"
            "    priority: 1\n"
            "  - name: github-releases\n"
            "    url: https://github.com/Smech-Labs/SmechDeploy/releases/download/v1.0.0-packages\n"
            "    priority: 10\n"
        ),
        "fstab":       (
            "proc     /proc     proc    defaults  0 0\n"
            "sysfs    /sys      sysfs   defaults  0 0\n"
            "devtmpfs /dev      devtmpfs defaults 0 0\n"
        ),
        "shells":      "/bin/sh\n/bin/bash\n",
        # messagebus/systemd-{network,oom,resolve,timesync}: standard system
        # service accounts the shipped dbus-daemon system config and policy
        # files reference by name -- confirmed via a real boot as the actual
        # reason the system D-Bus never comes up at all: dbus-daemon --system
        # setuid/setgid's to "messagebus" to drop root privileges, and with
        # no such user in /etc/passwd it exits(1) immediately with "Could not
        # get UID and GID for username \"messagebus\"" (the systemd-* ones
        # only produce non-fatal "Unknown username" warnings from the policy
        # parser, but are added too since they're clearly expected). This is
        # the same root-cause class as the missing "render" group below --
        # phase_write_etc's account list was never reconciled against what
        # the actual shipped systemd/dbus config expects.
        "passwd":      (
            "root:x:0:0:root:/root:/bin/bash\n"
            "smech:x:1000:1000:SmechOS User:/home/smech:/bin/bash\n"
            "sddm:x:999:999:SDDM:/var/lib/sddm:/sbin/nologin\n"
            "messagebus:x:100:100:D-Bus Message Daemon User:/nonexistent:/sbin/nologin\n"
            "systemd-network:x:101:101:systemd Network Management:/:/sbin/nologin\n"
            "systemd-oom:x:102:102:systemd Userspace OOM Killer:/:/sbin/nologin\n"
            "systemd-resolve:x:103:103:systemd Resolver:/:/sbin/nologin\n"
            "systemd-timesync:x:105:105:systemd Time Synchronization:/:/sbin/nologin\n"
            "polkitd:x:106:106:User for polkitd:/:/sbin/nologin\n"
        ),
        # render group (GID 104, matching Debian/Ubuntu's udev/systemd
        # convention): the shipped 60-drm.rules udev rule sets
        # /dev/dri/renderD* to GROUP="render" MODE="0660", but with no
        # "render" group in /etc/group that GID never resolves, so the
        # render node stays root:root 600 -- confirmed directly on a real
        # boot as the reason kwin_wayland_wr immediately dumped core: smech
        # was in "video" (grants /dev/dri/card0) but had no access at all to
        # /dev/dri/renderD128, which Mesa/EGL/GBM needs for the actual
        # rendering context.
        "group":       (
            "root:x:0:\nwheel:x:10:smech\nvideo:x:14:smech\n"
            "audio:x:29:smech\nrender:x:104:smech\n"
            "messagebus:x:100:\nsystemd-network:x:101:\nsystemd-oom:x:102:\n"
            "systemd-resolve:x:103:\nsystemd-timesync:x:105:\npolkitd:x:106:\n"
            "smech:x:1000:\nsddm:x:999:\n"
        ),
        "shadow":      "root:!:19900:0:99999:7:::\nsmech:!:19900:0:99999:7:::\n",
        "os-release":  (
            'NAME="SmechOS"\n'
            'PRETTY_NAME="SmechOS 1.0 RC4 (Founder Patch Edition)"\n'
            'ID=smechos\nVERSION_ID="1.0"\n'
            'HOME_URL="https://os.smech.xyz"\n'
            'ANSI_COLOR="1;31"\n'
        ),
        "locale.conf":  "LANG=en_US.UTF-8\n",
        "vconsole.conf":"KEYMAP=us\n",
    }
    for name, content in files.items():
        with open(os.path.join(etc, name), "w") as f:
            f.write(content)
    ensure(os.path.join(etc, "default"))
    with open(os.path.join(etc, "default", "locale"), "w") as f:
        f.write("LANG=en_US.UTF-8\n")

    for d in ["init.d", "runlevels/sysinit", "runlevels/boot",
              "runlevels/default", "runlevels/shutdown", "conf.d"]:
        ensure(os.path.join(etc, d))

    for d in ["proc", "sys", "dev", "run", "tmp", "home/smech", "root",
              "boot/efi", "usr/bin", "usr/sbin", "usr/lib", "usr/share",
              "var/log", "var/run", "lib/modules", "lib/firmware"]:
        ensure(os.path.join(target, d))
    log("/etc skeleton written.", color=GREEN)

def phase_openrc(target):
    log_phase("openrc", f"Deploy OpenRC {OPENRC_VER}")
    src     = sources(target)
    tarball = os.path.join(src, f"openrc-{OPENRC_VER}.tar.gz")
    download(OPENRC_URL, tarball)
    bd = os.path.join(BUILD_TMP, "openrc")
    shutil.rmtree(bd, ignore_errors=True)
    extract(tarball, bd)
    env = dict(os.environ)
    env.pop("CC", None)
    run(["make", f"DESTDIR={target}", "PREFIX=/usr",
         "MKNET=no", "-j", nproc()], cwd=bd, env=env)
    run(["make", f"DESTDIR={target}", "PREFIX=/usr", "install"],
        cwd=bd, env=env, sudo=(os.geteuid() != 0))

    runlevel_services = {
        "sysinit": ["devfs", "dmesg", "udev"],
        "boot":    ["modules", "localmount", "hostname", "networking"],
        "default": ["dbus", "sddm"],
        "shutdown":["mount-ro", "killprocs"],
    }
    etc = os.path.join(target, "etc")
    for level, svcs in runlevel_services.items():
        rl = os.path.join(etc, "runlevels", level)
        ensure(rl)
        for svc in svcs:
            dst = os.path.join(rl, svc)
            if not os.path.lexists(dst):
                try:
                    symlink(f"/etc/init.d/{svc}", dst)
                except FileExistsError:
                    pass
    log("OpenRC deployed.", color=GREEN)

def phase_inittab(target):
    log_phase("inittab", "Write /etc/inittab")
    with open(os.path.join(target, "etc", "inittab"), "w") as f:
        f.write(textwrap.dedent("""\
            ::sysinit:/sbin/openrc sysinit
            ::wait:/sbin/openrc boot
            ::wait:/sbin/openrc default
            tty1::respawn:/sbin/agetty --autologin smech tty1 linux
            tty2::respawn:/sbin/agetty tty2 linux
            ::ctrlaltdel:/sbin/reboot
            ::shutdown:/sbin/openrc shutdown
        """))
    log("inittab written.", color=GREEN)

def phase_kernel(target):
    """Compile Linux using the RC4/FNDE cross-toolchain (CROSS_TRIPLET), not
    the build container's native host gcc.

    The kernel build system is the right first phase to convert for exactly
    the reason Linux's own Makefile already solves the host/target split
    cleanly: HOSTCC (build-time-only tools like scripts/mod/modpost,
    Kconfig) stays the container's native compiler automatically whenever
    it's left unset, while CC for the actual kernel/module objects becomes
    $(CROSS_COMPILE)gcc once CROSS_COMPILE is set -- no manual host/target
    tool separation needed here, unlike Qt6/KDE's moc/uic/rcc problem.
    ARCH=x86_64 is technically already the uname-detected default since the
    cross triplet targets the same architecture, but is passed explicitly
    for clarity and to match standard cross-compile convention.
    """
    log_phase("kernel", f"Compile Linux {LINUX_VER} (cross: {CROSS_TRIPLET})")
    before_snapshot = _snapshot_tree(target)
    src     = sources(target)
    tarball = os.path.join(src, f"linux-{LINUX_VER}.tar.xz")
    download(LINUX_URL, tarball)
    bd = os.path.join(BUILD_TMP, f"linux-{LINUX_VER}")
    if not os.path.exists(bd):
        extract(tarball, bd)
    env = dict(os.environ)
    env.pop("CC", None)
    env.pop("CXX", None)
    env["PATH"] = f"{CROSS_TOOLCHAIN_BIN}:{env.get('PATH', '/usr/local/bin:/usr/bin:/bin')}"
    cross_args = ["ARCH=x86_64", f"CROSS_COMPILE={CROSS_TRIPLET}-"]

    run(["make", *cross_args, "defconfig"], cwd=bd, env=env)

    # Append sovereign feature set
    #
    # SQUASHFS/OVERLAY_FS: neither is in x86_64 defconfig's baseline, and
    # neither was ever explicitly forced here -- confirmed via the actual
    # compiled .config ("# CONFIG_SQUASHFS is not set", "# CONFIG_OVERLAY_FS
    # is not set") after boot-testing the live ISO hit a real kernel panic
    # ("Attempted to kill init!", Comm: switch_root): busybox's `mount -t
    # squashfs`/`mount -t overlay` in the live init script both failed
    # silently (no `set -e`), so /mnt/rootfs never became a real mountpoint,
    # and switch_root correctly refused + exited, killing PID 1. Both are
    # hard requirements for the live-boot design (squashfs holds the
    # compressed rootfs, overlay provides the writable live session layer),
    # not optional. SQUASHFS_XZ specifically because phase_iso_live_smechos
    # builds the squashfs with `-comp xz`; SQUASHFS_COMPILE_DECOMP_SINGLE
    # satisfies XZ's decompressor-backend `select`, since SQUASHFS_XZ alone
    # doesn't imply one.
    extras = textwrap.dedent("""\
        CONFIG_KVM=m
        CONFIG_KVM_INTEL=m
        CONFIG_KVM_AMD=m
        CONFIG_VFIO=m
        CONFIG_VFIO_PCI=m
        CONFIG_VHOST=m
        CONFIG_VHOST_NET=m
        CONFIG_INTEL_IOMMU=y
        CONFIG_AMD_IOMMU=y
        CONFIG_IOMMU_DEFAULT_PASSTHROUGH=y
        CONFIG_EFI=y
        CONFIG_EFI_STUB=y
        CONFIG_VIRTIO=m
        CONFIG_VIRTIO_PCI=m
        CONFIG_VIRTIO_NET=m
        CONFIG_VIRTIO_BLK=m
        CONFIG_DRM=m
        CONFIG_DRM_AMDGPU=m
        CONFIG_DRM_NOUVEAU=m
        CONFIG_DRM_I915=y
        CONFIG_DRM_RADEON=m
        CONFIG_DRM_VIRTIO_GPU=m
        CONFIG_FW_LOADER_COMPRESS=y
        CONFIG_FW_LOADER_COMPRESS_XZ=y
        CONFIG_SQUASHFS=y
        CONFIG_SQUASHFS_XZ=y
        CONFIG_SQUASHFS_FILE_DIRECT=y
        CONFIG_SQUASHFS_COMPILE_DECOMP_SINGLE=y
        CONFIG_SQUASHFS_XATTR=y
        CONFIG_OVERLAY_FS=y
        # systemd PrivateUsers (including UPower) requires user namespaces.
        CONFIG_USER_NS=y
        # Confirmed missing entirely from x86_64_defconfig's baseline (not
        # even a module) via a real kexec test tonight: a kernel built
        # without this cannot see an NVMe drive at all -- the primary/only
        # storage controller on nearly every x86_64 machine sold since
        # ~2016. =y (built-in), not =m, for the same reason SQUASHFS/
        # OVERLAY_FS above are =y: this has to be available before any
        # modprobe-capable userspace exists to find the root disk at all.
        CONFIG_BLK_DEV_NVME=y
        # Also absent from baseline, found in the same audit: without this,
        # Calamares' own "erase disk and install, with encryption" option
        # produces a system that can't boot afterward -- same class of bug
        # as the NVMe gap, just hit via a different common install path
        # instead of different common hardware. =y for the identical
        # built-in-before-modprobe-exists reason.
        CONFIG_DM_CRYPT=y
        # Many distro installers (Calamares's LVM option included) default
        # new volumes to thin-provisioned pools; without this an LVM+thin
        # root is exactly as unbootable as the unencrypted-NVMe and
        # encrypted-root cases above.
        CONFIG_DM_THIN_PROVISIONING=y
        # Wi-Fi: cfg80211/mac80211/rfkill are built in by defconfig, but no
        # driver was enabled, so no Wi-Fi hardware could ever come up. Common
        # PCIe/USB chipsets as modules; firmware is bundled by phase_firmware.
        CONFIG_MAC80211_HWSIM=m
        CONFIG_WLAN_VENDOR_INTEL=y
        CONFIG_IWLWIFI=m
        CONFIG_IWLDVM=m
        CONFIG_IWLMVM=m
        CONFIG_WLAN_VENDOR_ATH=y
        CONFIG_ATH9K=m
        CONFIG_ATH10K=m
        CONFIG_ATH10K_PCI=m
        CONFIG_ATH11K=m
        CONFIG_ATH11K_PCI=m
        CONFIG_ATH12K=m
        CONFIG_WLAN_VENDOR_REALTEK=y
        CONFIG_RTL8XXXU=m
        CONFIG_RTW88=m
        CONFIG_RTW88_PCI=m
        CONFIG_RTW88_8822BE=m
        CONFIG_RTW88_8822CE=m
        CONFIG_RTW88_8821CE=m
        CONFIG_RTW88_8723DE=m
        CONFIG_RTW89=m
        CONFIG_RTW89_PCI=m
        CONFIG_RTW89_8852AE=m
        CONFIG_RTW89_8852BE=m
        CONFIG_RTW89_8852CE=m
        CONFIG_WLAN_VENDOR_MEDIATEK=y
        CONFIG_MT76_CORE=m
        CONFIG_MT7921E=m
        CONFIG_MT7921U=m
        CONFIG_MT7925E=m
        CONFIG_WLAN_VENDOR_BROADCOM=y
        CONFIG_BRCMFMAC=m
        CONFIG_BRCMFMAC_PCIE=m
        CONFIG_BRCMFMAC_USB=m
        # Remaining in-tree Wi-Fi drivers (PCIe/USB/SDIO). Options whose
        # dependencies are missing are dropped by olddefconfig, so this
        # list is safe to keep broad.
        CONFIG_RFKILL_INPUT=y
        CONFIG_CFG80211_WEXT=y
        # IWD (the Wi-Fi daemon; wpa_supplicant is not used) does all its
        # crypto through the kernel: AF_ALG sockets, the key retention
        # service, and the asymmetric key parsers. Built in (=y) so IWD
        # works without any module being loaded first.
        CONFIG_CRYPTO_USER_API=y
        CONFIG_CRYPTO_USER_API_HASH=y
        CONFIG_CRYPTO_USER_API_SKCIPHER=y
        CONFIG_CRYPTO_USER_API_RNG=y
        CONFIG_CRYPTO_USER_API_AEAD=y
        CONFIG_CRYPTO_SHA1=y
        CONFIG_CRYPTO_MD4=y
        CONFIG_CRYPTO_DES=y
        CONFIG_CRYPTO_ARC4=y
        CONFIG_CRYPTO_CCM=y
        CONFIG_CRYPTO_GCM=y
        CONFIG_CRYPTO_DH=y
        CONFIG_CRYPTO_ECDH=y
        CONFIG_KEY_DH_OPERATIONS=y
        CONFIG_PKCS8_PRIVATE_KEY_PARSER=y
        CONFIG_ATH5K=m
        CONFIG_ATH5K_PCI=m
        CONFIG_ATH9K_HTC=m
        CONFIG_CARL9170=m
        CONFIG_ATH10K_USB=m
        CONFIG_ATH10K_SDIO=m
        CONFIG_WIL6210=m
        CONFIG_RTL8180=m
        CONFIG_RTL8187=m
        CONFIG_RTLWIFI=m
        CONFIG_RTL8192CE=m
        CONFIG_RTL8192SE=m
        CONFIG_RTL8192DE=m
        CONFIG_RTL8723AE=m
        CONFIG_RTL8723BE=m
        CONFIG_RTL8188EE=m
        CONFIG_RTL8192EE=m
        CONFIG_RTL8821AE=m
        CONFIG_RTL8192CU=m
        CONFIG_RTW88_8821CU=m
        CONFIG_RTW88_8822BU=m
        CONFIG_RTW88_8822CU=m
        CONFIG_RTW88_8723DU=m
        CONFIG_RTW89_8922AE=m
        CONFIG_WLAN_VENDOR_RALINK=y
        CONFIG_RT2X00=m
        CONFIG_RT2400PCI=m
        CONFIG_RT2500PCI=m
        CONFIG_RT61PCI=m
        CONFIG_RT2800PCI=m
        CONFIG_RT2500USB=m
        CONFIG_RT73USB=m
        CONFIG_RT2800USB=m
        CONFIG_MT7601U=m
        CONFIG_MT76x0U=m
        CONFIG_MT76x0E=m
        CONFIG_MT76x2E=m
        CONFIG_MT76x2U=m
        CONFIG_MT7603E=m
        CONFIG_MT7615E=m
        CONFIG_MT7915E=m
        CONFIG_MT7996E=m
        CONFIG_B43=m
        CONFIG_BRCMFMAC_SDIO=y
        CONFIG_WLAN_VENDOR_MARVELL=y
        CONFIG_MWIFIEX=m
        CONFIG_MWIFIEX_PCIE=m
        CONFIG_MWIFIEX_USB=m
        CONFIG_MWIFIEX_SDIO=m
        CONFIG_MWL8K=m
        CONFIG_LIBERTAS=m
        CONFIG_LIBERTAS_USB=m
        CONFIG_WLAN_VENDOR_ZYDAS=y
        CONFIG_ZD1211RW=m
        CONFIG_WLAN_VENDOR_INTERSIL=y
        CONFIG_P54_COMMON=m
        CONFIG_P54_USB=m
        CONFIG_P54_PCI=m
        CONFIG_WLAN_VENDOR_TI=y
        CONFIG_WL1251=m
        CONFIG_WL12XX=m
        CONFIG_WL18XX=m
        CONFIG_WLAN_VENDOR_ST=y
        CONFIG_CW1200=m
        CONFIG_WLAN_VENDOR_QUANTENNA=y
        CONFIG_QTNFMAC_PEARL_PCIE=m
        CONFIG_WLAN_VENDOR_RSI=y
        CONFIG_RSI_91X=m
        CONFIG_WLAN_VENDOR_SILABS=y
        CONFIG_WFX=m
        CONFIG_WLAN_VENDOR_MICROCHIP=y
        CONFIG_WILC1000_SDIO=m
        CONFIG_WLAN_VENDOR_ADMTEK=y
        CONFIG_ADM8211=m
        # Text console on the screen from the first kernel message. The image
        # had CONFIG_DRM as a module and no framebuffer console or EFI
        # framebuffer, so nothing was drawn between GRUB and the desktop (30-40 s
        # of a frozen GRUB frame) and neither kernel nor systemd text was
        # visible. SYSFB_SIMPLEFB must be off so the EFI GOP framebuffer is
        # registered as efi-framebuffer, which FB_EFI drives.
        CONFIG_VT=y
        CONFIG_VT_CONSOLE=y
        CONFIG_FB=y
        CONFIG_FB_EFI=y
        # CONFIG_SYSFB_SIMPLEFB is not set
        CONFIG_FRAMEBUFFER_CONSOLE=y
        CONFIG_FRAMEBUFFER_CONSOLE_DETECT_PRIMARY=y
        CONFIG_FONTS=y
        CONFIG_FONT_8x16=y
        CONFIG_FONT_TER16x32=y
        CONFIG_DRM_FBDEV_EMULATION=y
        # Sound: Intel HDA (laptops, NUCs, desktops) with the common codecs and
        # USB audio, built in so no module autoload is needed. Options whose
        # dependencies are missing are dropped by olddefconfig.
        CONFIG_SOUND=y
        CONFIG_SND=y
        CONFIG_SND_PCM=y
        CONFIG_SND_TIMER=y
        CONFIG_SND_PCI=y
        CONFIG_SND_HDA=y
        CONFIG_SND_HDA_INTEL=y
        CONFIG_SND_HDA_GENERIC=y
        CONFIG_SND_HDA_CODEC_REALTEK=y
        CONFIG_SND_HDA_CODEC_HDMI=y
        CONFIG_SND_HDA_CODEC_ANALOG=y
        CONFIG_SND_HDA_CODEC_SIGMATEL=y
        CONFIG_SND_HDA_CODEC_VIA=y
        CONFIG_SND_HDA_CODEC_CONEXANT=y
        CONFIG_SND_HDA_CODEC_CIRRUS=y
        CONFIG_SND_HDA_CODEC_CS8409=y
        CONFIG_SND_HDA_CODEC_CMEDIA=y
        CONFIG_SND_HDA_CODEC_SI3054=y
        CONFIG_SND_HDA_CODEC_CA0110=y
        CONFIG_SND_HDA_CODEC_CA0132=y
        CONFIG_SND_USB=y
        CONFIG_SND_USB_AUDIO=y
    """)
    with open(os.path.join(bd, ".config"), "a") as f:
        f.write(extras)
    run(["make", *cross_args, "olddefconfig"], cwd=bd, env=env)
    # -Wno-error=unused-but-set-variable: a harmless set-but-unused local in
    # drivers/gpu/drm/amd/amdgpu/amdgpu_gart.c, not a real bug, disabled
    # rather than patching source. This warning has existed forever in GCC,
    # safe unconditionally.
    #
    # -Wno-error=unterminated-string-initialization: only needed on GCC>=16,
    # which promotes unterminated ACPICA signature-array initializers
    # (include/acpi/actbl*.h) to a hard error under -Werror -- but this
    # warning was only ever *added* in GCC 15 (see gcc.gnu.org release
    # notes), and gcc -Wno-error=<X> is a hard configure-time error if
    # warning X doesn't exist in the compiler at all -- not silently
    # ignored the way -Wno-<X> would be. Inside this container the bare
    # `gcc` this build resolved (on the builder image of that time) was
    # Ubuntu 24.04's default (GCC 13), so
    # unconditionally passing this flag was breaking the very first
    # compile (scripts/mod/empty.o) with "no option
    # '-Wunterminated-string-initialization'" -- gate it on the real
    # detected version instead of assuming GCC 16. Checked against the
    # actual target compiler (CROSS_TRIPLET-gcc) now, not the container's
    # native `gcc` -- the kernel's own object files are what this flag
    # gates, and those are now built by the cross-compiler, currently
    # GCC 14.2.0, same conclusion (< 15) as the prior native-gcc check.
    gcc_ver_str = subprocess.run([f"{CROSS_TRIPLET}-gcc", "-dumpversion"],
                                  capture_output=True, text=True, check=True,
                                  env=env).stdout.strip()
    gcc_major = int(gcc_ver_str.split(".")[0])
    kcflags = "-Wno-error=unused-but-set-variable"
    if gcc_major >= 15:
        kcflags += " -Wno-error=unterminated-string-initialization"
    run(["make", *cross_args, "-j", nproc(), f"KCFLAGS={kcflags}", "bzImage", "modules"],
        cwd=bd, env=env)

    boot = os.path.join(target, "boot")
    ensure(boot)
    shutil.copy2(os.path.join(bd, "arch/x86/boot/bzImage"),
                 os.path.join(boot, "vmlinuz"))
    run(["make", *cross_args, f"INSTALL_MOD_PATH={target}", "modules_install"],
        cwd=bd, env=env, sudo=(os.geteuid() != 0))
    # modules_install alone does not reliably regenerate modules.dep/modules.alias
    # for a cross-target INSTALL_MOD_PATH -- confirmed missing entirely on a real
    # build (no modules.dep at all under target/lib/modules/<kernel-version>). Without it,
    # udev/modprobe has no alias index, so no `=m` module (e.g. CONFIG_DRM_VIRTIO_GPU=m)
    # can ever auto-load for any PCI device, built-in drivers only. Root cause of the
    # permanently black QEMU framebuffer this session -- not a display-backend issue.
    run(["depmod", "-a", "-b", target, LINUX_VER],
        cwd=bd, env=env, sudo=(os.geteuid() != 0))
    _record_component_manifest(target, "kernel", target, before_snapshot, pkg_version=LINUX_VER)
    log(f"Linux {LINUX_VER} installed.", color=GREEN)

_FW_COMPRESSED_EXTS = {".xz": "unxz -f", ".zst": "unzstd -f --rm"}

def _decompress_firmware_dir(fw_dir):
    """Decompress every compressed firmware blob in a dir in place.

    linux-firmware ships blobs compressed, but which codec depends on the
    package version -- Ubuntu 24.04's ships them as .zst (verified: all
    675 files under amdgpu/ this run), older releases used .xz. This
    kernel's config has CONFIG_FW_LOADER_COMPRESS unverified end-to-end
    (added defensively elsewhere, never build-tested this session) --
    decompressing here guarantees the firmware loads regardless of that.
    Many blobs are symlinks to a sibling compressed file (dedup for chip
    variants sharing microcode); plain unxz/unzstd refuse to follow those,
    so regular files are decompressed first, then symlinks are repointed
    at the now-decompressed target name. `shopt -s nullglob` is required
    here -- without it, a glob with zero matches (e.g. *.xz in a dir that
    turned out to be all .zst) stays literal, `[ -f "*.xz" ]` fails, and
    that failure becomes the whole command's exit status. The trailing
    `; true` matters for the same reason from the other end: the `&&`
    chain inside the loop body means the LAST glob match's test result
    is what the whole script exits with -- and the last file alphabetically
    is routinely a dedup symlink (intentionally skipped, not an error),
    which would otherwise report success as a false failure.
    """
    need_sudo = (os.geteuid() != 0)
    loop = " ".join(
        f'for f in *{ext}; do [ -f "$f" ] && [ ! -L "$f" ] && {tool} "$f"; done;'
        for ext, tool in _FW_COMPRESSED_EXTS.items()
    )
    run(["bash", "-c", f'cd "{fw_dir}" && shopt -s nullglob && {loop} true'],
        sudo=need_sudo)
    # Multi-pass symlink repointing: linux-firmware ships alias chains
    # (bare-name -> versioned-name -> another versioned name, seen on
    # iwlwifi especially) where a symlink's target is itself still an
    # unresolved compressed symlink on the first pass. Keep repointing
    # until a full pass makes no further progress, then whatever's left
    # is genuinely dangling (a superseded/alternate name the packaged
    # tree never shipped a real target for) rather than a chain we gave
    # up on too early.
    fixed = 0
    while True:
        progressed = False
        for ext in _FW_COMPRESSED_EXTS:
            for link in glob.glob(os.path.join(fw_dir, f"*{ext}")):
                if not os.path.islink(link):
                    continue
                tgt = os.readlink(link)
                newname = link[:-len(ext)]
                newtgt  = tgt[:-len(ext)] if tgt.endswith(ext) else tgt
                if os.path.exists(os.path.join(fw_dir, newtgt)):
                    run(["ln", "-sf", newtgt, newname], sudo=need_sudo)
                    run(["rm", "-f", link], sudo=need_sudo)
                    fixed += 1
                    progressed = True
        if not progressed:
            break
    broken = [p for ext in _FW_COMPRESSED_EXTS
              for p in glob.glob(os.path.join(fw_dir, f"*{ext}")) if os.path.islink(p)]
    if broken:
        # Non-fatal: these are dangling aliases already present in the
        # upstream/Ubuntu-packaged tree (e.g. a superseded chip-revision
        # name), not something this pipeline caused. Failing the whole
        # build over a handful of alternate-name symlinks for hardware
        # nobody's targeting would be disproportionate.
        log(f"{fw_dir}: {len(broken)} firmware symlink(s) still point at missing "
            f"targets (upstream alias for unshipped variant, not fatal): "
            f"{broken[:5]}", color=YELLOW)
    remaining = [p for ext in _FW_COMPRESSED_EXTS
                 for p in glob.glob(os.path.join(fw_dir, f"*{ext}"))
                 if not os.path.islink(p)]
    if remaining:
        err(f"{fw_dir}: {len(remaining)} compressed file(s) left undecompressed: "
            f"{remaining[:5]}")
    log(f"{fw_dir}: firmware decompressed ({fixed} symlinks repointed, "
        f"{len(broken)} dangling)", color=GREEN)

def phase_firmware(target):
    """Bundle the entire linux-firmware tree from its real upstream source.

    Deliberately NOT copied from the build container's own linux-firmware
    package: that package (Ubuntu's, in our container) is a faithful
    repackage of the same upstream content, but SmechOS shipping it that
    way meant every firmware blob's actual provenance traced through
    Canonical's packaging pipeline rather than the firmware project itself
    -- a real, checkable claim for anyone who reads this build script, not
    a cosmetic one. Cloning git.kernel.org's own tree at a pinned tag (see
    LINUX_FIRMWARE_VER) means the bytes in the final image come straight
    from the project that actually maintains them.

    Bundled wholesale (not filtered to one chip family) for the same
    reason as before: USB controllers, Wi-Fi (iwlwifi, ath10k/ath11k,
    rtw88/rtw89, brcm), Bluetooth, NVIDIA (nouveau + the GSP firmware the
    proprietary driver needs), and audio DSP topology (sof-audio) all load
    blobs from this tree, and a live ISO booting on unknown hardware
    doesn't get to guess which of those someone needs. Costs real disk
    space (~650-700MB uncompressed) but that's the deliberate trade, and
    it's still XZ-compressed like everything else in the squashfs.
    """
    log_phase("firmware", f"Clone upstream linux-firmware {LINUX_FIRMWARE_VER} (git.kernel.org)")
    before_snapshot = _snapshot_tree(target)
    src = sources(target)
    fw_root = os.path.join(src, f"linux-firmware-{LINUX_FIRMWARE_VER}")
    if not os.path.isdir(fw_root):
        run(["git", "clone", "--depth", "1", "--branch", LINUX_FIRMWARE_VER,
             "https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git",
             fw_root])
    dst_root = os.path.join(target, "usr", "lib", "firmware")
    if os.path.isdir(dst_root):
        shutil.rmtree(dst_root)
    shutil.copytree(fw_root, dst_root, symlinks=True,
                     ignore=shutil.ignore_patterns(".git"))
    for dirpath, _dirnames, filenames in os.walk(dst_root):
        if any(f.endswith(ext) for ext in _FW_COMPRESSED_EXTS for f in filenames):
            _decompress_firmware_dir(dirpath)
    _record_component_manifest(target, "firmware", target, before_snapshot, pkg_version=LINUX_FIRMWARE_VER)
    log(f"linux-firmware {LINUX_FIRMWARE_VER} bundled from upstream ({dst_root}).",
        color=GREEN)

def phase_grub(target):
    """Compile GRUB (cross: CROSS_TRIPLET).

    GRUB's own `--target` flag is unrelated to autoconf's host/build split --
    it picks the boot CPU GRUB targets (x86_64 EFI vs i386 BIOS), both of
    which are still x86_64 machine code either way. The real autoconf
    `--host={CROSS_TRIPLET}` is what makes this phase actually cross-build
    against the project's own toolchain/glibc instead of the container's.
    grub-mkfont is then self-exec'd below, straight off this same build
    host, same-arch as every other cross-built build-time tool this session
    (katehighlightingindexer and friends) -- expected to just work.
    """
    log_phase("grub", f"Compile GRUB {GRUB_VER} EFI + BIOS (cross: {CROSS_TRIPLET})")
    before_snapshot = _snapshot_tree(target)
    src     = sources(target)
    tarball = os.path.join(src, f"grub-{GRUB_VER}.tar.xz")
    download(GRUB_URL, tarball)
    prefix = f"{target}/usr"
    env = _cross_deps_env(target)

    for platform, tgt_arch in [("efi", "x86_64"), ("pc", "i386")]:
        bd = os.path.join(BUILD_TMP, f"grub-{platform}")
        shutil.rmtree(bd, ignore_errors=True)
        extract(tarball, bd)
        # GRUB 2.12 bug: extra_deps.lst is a required prerequisite but is
        # neither generated nor shipped in the tarball — create it empty.
        open(os.path.join(bd, "grub-core", "extra_deps.lst"), "w").close()
        # Keep the compiler's .comment stamp in GRUB's modules. They are built
        # with the cross gcc, but configure adds -fno-ident to TARGET_CFLAGS
        # and genmod.sh strips with -R .comment, so cross-inventory.py could
        # not see any provenance (538 "no-provenance" files, the second
        # largest group after the container fallback). Costs a few dozen
        # bytes per module.
        _genmod = os.path.join(bd, "grub-core", "genmod.sh.in")
        with open(_genmod) as _f:
            _txt = _f.read()
        if " -R .comment" not in _txt:
            err("grub: genmod.sh.in no longer strips .comment where expected")
        with open(_genmod, "w") as _f:
            _f.write(_txt.replace(" -R .comment", ""))
        run(["./configure",
             f"--prefix={prefix}",
             f"--host={CROSS_TRIPLET}",
             f"--with-platform={platform}",
             f"--target={tgt_arch}",
             "--disable-werror",
             "--disable-nls",
             "grub_cv_cc_fno_ident=no",
             # The modules/kernel images are built with TARGET_CC, which
             # configure looks up with the (GRUB) target prefix -- empty
             # here, so it took the build container's plain `gcc` and every
             # shipped *.mod/kernel.img said "GCC: (Ubuntu ...)". Use the
             # RC4 toolchain for them too (freestanding; -m32 for i386-pc).
             f"TARGET_CC={CROSS_TRIPLET}-gcc",
             f"TARGET_OBJCOPY={CROSS_TRIPLET}-objcopy",
             f"TARGET_STRIP={CROSS_TRIPLET}-strip",
             f"TARGET_NM={CROSS_TRIPLET}-nm",
             f"TARGET_RANLIB={CROSS_TRIPLET}-ranlib"],
            cwd=bd, env=env)
        run(["make", "-j", nproc()], cwd=bd, env=env)
        run(["make", "install"], cwd=bd, env=env, sudo=(os.geteuid() != 0))
    log(f"GRUB {GRUB_VER} installed.", color=GREEN)

    # grub-mkrescue hard-requires {prefix}/share/grub/unicode.pf2 (the boot
    # menu's font) and errors out entirely without it -- confirmed the hard
    # way: a plain from-source configure/make/install never produces this
    # file, upstream GRUB only generates it from a system font as part of a
    # packager's own build recipe (that's how Debian/Ubuntu's grub-common
    # ships a pre-built one). Generate it ourselves from GNU Unifont's own
    # upstream release using our own from-source grub-mkfont, rather than
    # reach for the Debian-packaged copy.
    unifont_url = (f"https://ftp.gnu.org/gnu/unifont/unifont-{UNIFONT_VER}/"
                   f"unifont-{UNIFONT_VER}.bdf.gz")
    bdf_gz = os.path.join(src, f"unifont-{UNIFONT_VER}.bdf.gz")
    download(unifont_url, bdf_gz)
    bdf = os.path.join(BUILD_TMP, f"unifont-{UNIFONT_VER}.bdf")
    with gzip.open(bdf_gz, "rb") as fin, open(bdf, "wb") as fout:
        shutil.copyfileobj(fin, fout)
    font_dir = os.path.join(prefix, "share", "grub")
    ensure(font_dir)
    run([os.path.join(prefix, "bin", "grub-mkfont"),
         "-o", os.path.join(font_dir, "unicode.pf2"), bdf],
        env=env, sudo=(os.geteuid() != 0))
    log(f"unicode.pf2 generated from GNU Unifont {UNIFONT_VER}.", color=GREEN)
    _record_component_manifest(target, "grub", target, before_snapshot, pkg_version=GRUB_VER,
                               cross=True)

def phase_qt_deps(target):
    """Cross-compile Qt6 against CROSS_TRIPLET, into the real target sysroot
    phase_cross_deps/phase_wayland/phase_mesa already populated.

    Unlike Mesa/Wayland/libinput (plain CC/CXX-swap via a cross-file is
    enough -- same architecture, no real host/target split needed), Qt's own
    CMake build system treats any CMAKE_TOOLCHAIN_FILE/CMAKE_SYSTEM_NAME as
    a genuine cross-compile and hard-requires QT_HOST_PATH: a *separately,
    natively* built Qt install providing that module's own build-time tools
    (moc/rcc/qmltyperegistrar/syncqt/qsb/...), which get invoked mid-build
    to generate code for the target build. Confirmed directly in isolated
    verification -- there is no way around this for Qt6 specifically.

    So each module here gets two passes: a native "host" build/install into
    a shared host_install prefix (accumulates across modules, same as the
    isolated verification's shared $HOSTINSTALL -- qtshadertools' host pass
    finds qtbase's host moc via CMAKE_PREFIX_PATH=host_install, and so on),
    then a cross build/install via DESTDIR into the real target/usr, with
    QT_HOST_PATH pointing back at that host_install.
    """
    log_phase("qt-deps", f"Compile Qt6 {QT6_VER} modules (cross: {CROSS_TRIPLET})")
    # Removed container copy (qtdeps-openssl-early) -- now cross-built: openssl: desktop-cross-deps, which runs before qt-deps.

    _require_cross_pkgconfig(target, ("libssl", "libcrypto"), "run --phase desktop-cross-deps")
    src = sources(target)
    prefix = f"{target}/usr"
    host_install = os.path.join(BUILD_TMP, "qt6-host-install")
    toolchain_file = _cmake_cross_toolchain_file()
    cross_env = _qt6_cross_env(target)
    _host_bin = "/usr/local/bin:/usr/bin:/bin"
    cmake_bin = shutil.which("cmake", path=_host_bin) or "cmake"
    ninja_bin = shutil.which("ninja", path=_host_bin) or "ninja"

    # Wipe old Qt installation so build tools don't load stale sonames --
    # except when resuming with QT6_FROM, which relies on the modules before
    # it staying installed (the wipe removed the very qtbase it skips).
    if not os.environ.get("QT6_FROM"):
        for pattern in [f"{prefix}/lib/libQt6*.so*",
                        f"{prefix}/lib/libQt6*.a",
                        f"{prefix}/lib/libQt6*.prl"]:
            for f in glob.glob(pattern):
                try: os.remove(f)
                except OSError: pass
        for d in glob.glob(f"{prefix}/lib/cmake/Qt6*"):
            shutil.rmtree(d, ignore_errors=True)
        for d in glob.glob(f"{prefix}/include/Qt*"):
            shutil.rmtree(d, ignore_errors=True)
    elif not os.path.isfile(f"{prefix}/lib/cmake/Qt6/Qt6Config.cmake"):
        err(f"QT6_FROM={os.environ['QT6_FROM']}: no Qt6 installed in the target to resume "
            f"on; run qt-deps without QT6_FROM")

    # libSM.so/libICE.so are already in {target}/usr/lib (copied in by an
    # earlier phase) but their headers never were -- same "header carries no
    # ABI" gap as kidletime's libXss/kcalendarcore's libical fixes elsewhere
    # in this pipeline. Without them, CMake's FindX11 module still resolves
    # X11_SM_FOUND/X11_ICE_FOUND=TRUE (it finds the container's own
    # /usr/include/X11/SM/SMlib.h via a plain filesystem find_path(), not
    # through the cross compiler's restricted sysroot), silently enabling
    # QT_FEATURE_xcb_sm -- then qxcbsessionmanager.cpp's real #include
    # <X11/SM/SMlib.h> fails since that header was never actually reachable
    # via {prefix}/include. Copying the real header dirs in (not disabling
    # the feature) keeps real XCB session-management support working.
    _sm_ice_hdr_stamp = "qtdeps-sm-ice-headers"
    if not _phase_done("smechos-plasma-live", _sm_ice_hdr_stamp):
        for _subdir in ("SM", "ICE"):
            _src_dir = f"/usr/include/X11/{_subdir}"
            _dst_dir = f"{prefix}/include/X11/{_subdir}"
            if os.path.isdir(_src_dir) and not os.path.isdir(_dst_dir):
                shutil.copytree(_src_dir, _dst_dir)
        _mark_done("smechos-plasma-live", _sm_ice_hdr_stamp)
        log("Copied X11/SM + X11/ICE headers into target rootfs", color=GREEN)

    # Same gap, same fix, for CUPS: libcups.so/libcupsimage.so are already in
    # {target}/usr/lib (copied in for print-manager, much later in the KDE
    # package list), but the headers never were. CMake's FindCUPS still
    # resolves CUPS_FOUND=TRUE off the container's own /usr/include/cups
    # (the same filesystem-level find_path() escape as SM/ICE above), so
    # qtbase's PrintSupport module tries to build CUPS support and fails on
    # the missing header rather than silently skipping it. A prior decision
    # here (_patch_xdg_desktop_portal_kde's comment) deliberately dropped
    # CUPS/print support rather than pay for *another* full Qt6 rebuild --
    # but this phase is already being rebuilt for the SSL fix above, so
    # fixing this now is free, not a second rebuild.
    _cups_hdr_stamp = "qtdeps-cups-headers"
    if not _phase_done("smechos-plasma-live", _cups_hdr_stamp):
        _cups_src = "/usr/include/cups"
        _cups_dst = f"{prefix}/include/cups"
        if os.path.isdir(_cups_src) and not os.path.isdir(_cups_dst):
            shutil.copytree(_cups_src, _cups_dst)
        _mark_done("smechos-plasma-live", _cups_hdr_stamp)
        log("Copied cups headers into target rootfs", color=GREEN)

    modules = [
        # FEATURE_xcb must be forced ON: it silently auto-disables unless every
        # XCB extension dev package is present at configure time (no hard build
        # failure), which breaks QX11Info/KWindowSystem's X11 backend later.
        # FEATURE_testlib must stay ON despite QT_BUILD_TESTS=OFF below: that
        # flag only controls whether Qt's *own* internal test suite gets
        # compiled, not whether the QtTest library itself is built. Several
        # KF6 packages (threadweaver first surfaced it) unconditionally
        # add_subdirectory(examples), and those examples find_package(Qt6Test)
        # with no BUILD_EXAMPLES/BUILD_TESTING gate at all -- forcing it OFF
        # here just means Qt6TestConfig.cmake never exists anywhere, breaking
        # every KF6 package structured that way.
        # FEATURE_glib=OFF: qtbase's own glib detection misses
        # glibconfig.h (a separate multiarch-subdir header from glib.h
        # itself) even though `pkg-config --cflags glib-2.0` resolves it
        # correctly on this exact container -- confirmed directly, so
        # this is a real gap in Qt's own CMake glib-finding logic, not a
        # missing package. Never surfaced before because qtbase was never
        # rebuilt from a cleared stamp until this session's atomization
        # pass. Not a real loss: this only affects Qt's optional GLib
        # main-loop integration (GTK-interop event dispatching), which
        # nothing in the Plasma/Wayland stack this profile builds
        # actually needs.
        # Bug #1 of phase_qt_deps's first real test: "unicode/ucol.h: No
        # such file or directory" building qcollator.cpp. CMakeCache.txt
        # showed exactly the same container-auto-detect pattern as every
        # "found via the container's own pkg-config/find_package, unusable
        # by the cross compiler" bug this whole project has hit --
        # ICU_INCLUDE_DIR=/usr/include and libicui18n.so resolved to the
        # Fedora host's own ICU 77.1, nothing cross-built or in {target} at
        # all (confirmed: no libicu* anywhere under target). ICU only
        # exists as a toggleable FEATURE_icu in the first place because Qt
        # ships a real non-ICU collation fallback (QCollator falls back to
        # the platform's own locale collation) -- not a hard requirement,
        # and cross-building ICU from scratch (a large, slow dependency in
        # its own right) isn't worth it for a profile that doesn't need
        # ICU-specific locale behavior.
        # Bug #4: "png.h: No such file or directory" building
        # qpnghandler.cpp -- FEATURE_system_png resolved ON via the exact
        # same container-auto-detect pattern as ICU above, but unlike ICU
        # this one needs no cross-build at all: qtbase already ships its
        # own 3rdparty/libpng copy (confirmed real, same tree already
        # building BundledLibjpeg successfully for the jpeg handler a few
        # hundred steps earlier in this same log). Force the bundled copy
        # instead of the (absent) system one.
        # FEATURE_openssl_linked forced ON: qtbase was originally cross-built
        # before phase_kde had copied libssl/libcrypto + headers into
        # {target}/usr (those only land there via phase_kde's runtime-.so
        # copy loop, which runs on karchive, long after qt-deps). With no
        # OpenSSL visible to configure at the time, Qt's auto-detect quietly
        # left FEATURE_ssl/QT_NO_SSL set (no build failure -- same
        # silent-auto-disable pattern as FEATURE_xcb above), which only
        # surfaced far downstream when kio's QSslError-using DBus glue
        # failed to compile ("QSslError::SslError has not been declared").
        # OpenSSL is now genuinely present in {target}/usr (confirmed via
        # find), so forcing this here makes qtbase actually use it instead
        # of silently building without TLS support.
        # Same container-escape pattern as FEATURE_system_png below, now
        # hitting libjpeg: qtbase's "system-jpeg" feature auto-enables off
        # the container's own JPEG_FOUND (plain find_path/find_library, not
        # cross-sysroot-restricted), then qjpeghandler.cpp's real #include
        # <jpeglib.h> fails since libjpeg was never cross-built into
        # {target}. INPUT_libjpeg=qt forces Qt's own bundled 3rdparty copy,
        # same fix shape as INPUT_libpng/FEATURE_system_png already used.
        ("qtbase",        ["-DFEATURE_testlib=ON", "-DFEATURE_fontconfig=ON",
                            "-DFEATURE_xcb=ON", "-DFEATURE_glib=OFF",
                            "-DFEATURE_icu=OFF", "-DFEATURE_system_png=OFF",
                            "-DINPUT_libjpeg=qt",
                            "-DFEATURE_ssl=ON", "-DFEATURE_openssl_linked=ON"]),
        ("qtshadertools", []),
        ("qtdeclarative", []),
        ("qtsvg",         []),
        ("qttools",       ["-DFEATURE_assistant=OFF", "-DFEATURE_designer=OFF",
                           "-DFEATURE_pixeltool=OFF", "-DFEATURE_qdoc=OFF"]),
        ("qtwayland",     []),
        ("qtmultimedia",  []),
        ("qt5compat",        []),
        ("qtspeech",         ["-DQT_FEATURE_speechd=OFF", "-DQT_FEATURE_flite=OFF"]),
        ("qtpositioning",    ["-DFEATURE_gypsy=OFF", "-DFEATURE_geoclue2=OFF"]),
    ]
    # QT6_FROM=<module>: resume at that module, skipping the ones before it
    # (already installed into host_install and {target}). qtbase's source is
    # still extracted if missing -- later modules read cmake scripts from it.
    _qt_from = os.environ.get("QT6_FROM", "")
    if _qt_from and _qt_from not in [m for m, _ in modules]:
        err(f"QT6_FROM={_qt_from} is not one of: {', '.join(m for m, _ in modules)}")
    _qt_skipping = bool(_qt_from)
    for name, extra in modules:
        fname   = f"{name}-everywhere-src-{QT6_VER}.tar.xz"
        url     = f"{QT6_BASE_URL}/{fname}"
        tarball = os.path.join(src, fname)
        if _qt_skipping and name == _qt_from:
            _qt_skipping = False
        if _qt_skipping:
            if name == "qtbase" and not os.path.isdir(os.path.join(BUILD_TMP, "qt6-qtbase", "cmake")):
                download(url, tarball)
                extract(tarball, os.path.join(BUILD_TMP, "qt6-qtbase"))
            log(f"Qt6/{name}: skipped (QT6_FROM={_qt_from})", color=YELLOW)
            continue
        download(url, tarball)
        srcdir = os.path.join(BUILD_TMP, f"qt6-{name}")
        shutil.rmtree(srcdir, ignore_errors=True)
        extract(tarball, srcdir)

        # --- native host pass: this module's own moc/rcc/etc, for QT_HOST_PATH ---
        log(f"Qt6/{name}: native host pass", color=YELLOW)
        host_bd = os.path.join(BUILD_TMP, f"qt6-{name}-host-build")
        shutil.rmtree(host_bd, ignore_errors=True)
        run([cmake_bin, "-S", srcdir, "-B", host_bd,
             "-G", "Ninja",
             f"-DCMAKE_INSTALL_PREFIX={host_install}",
             f"-DCMAKE_PREFIX_PATH={host_install}",
             "-DCMAKE_BUILD_TYPE=Release",
             "-DBUILD_WITH_PCH=OFF",   # PCH: 300-400 MB .gch per target (8.7 GB in qtdeclarative)
             "-DCMAKE_INSTALL_LIBDIR=lib",
             "-DBUILD_TESTING=OFF", "-DQT_BUILD_TESTS=OFF", "-DQT_BUILD_EXAMPLES=OFF"])
        run([ninja_bin, "-C", host_bd, f"-j{nproc()}"])
        run([ninja_bin, "-C", host_bd, "install"])
        # The host tools are in host_install now; drop the host tree before
        # the cross pass so both are never on disk at once (qtdeclarative's
        # host tree alone reached 11 GB in the cloud run).
        if os.environ.get("SMECHOS_CLEAN_BUILD_TMP") == "1":
            shutil.rmtree(host_bd, ignore_errors=True)
            log(f"cleaned build tmp: qt6-{name}-host-build (host tools installed)", color=CYAN)
        log(f"Qt6/{name} native host pass done.", color=GREEN)

        # --- cross pass: the real build, linked against the cross sysroot ---
        log(f"Qt6/{name}: cross pass", color=YELLOW)
        cross_bd = os.path.join(BUILD_TMP, f"qt6-{name}-build")
        shutil.rmtree(cross_bd, ignore_errors=True)
        run([cmake_bin, "-S", srcdir, "-B", cross_bd,
             "-G", "Ninja",
             f"-DCMAKE_TOOLCHAIN_FILE={toolchain_file}",
             f"-DQT_HOST_PATH={host_install}",
             f"-DCMAKE_PREFIX_PATH={prefix};{target}",
             f"-DCMAKE_EXE_LINKER_FLAGS=-Wl,-rpath-link,{prefix}/lib",
             f"-DCMAKE_SHARED_LINKER_FLAGS=-Wl,-rpath-link,{prefix}/lib",
             "-DCMAKE_BUILD_TYPE=Release",
             "-DBUILD_WITH_PCH=OFF",   # PCH: 300-400 MB .gch per target (8.7 GB in qtdeclarative)
             "-DCMAKE_INSTALL_PREFIX=/usr",
             "-DCMAKE_INSTALL_LIBDIR=lib",
             "-DBUILD_TESTING=OFF", "-DQT_BUILD_TESTS=OFF", "-DQT_BUILD_EXAMPLES=OFF",
             # Same KDE/ECM plugin+QML placement fix cmake_install() applies
             # for every other CMake-based phase (see its own comment) --
             # Qt6's own CMake build honors these two variable names
             # directly, so it matters here too, not just for later KF6
             # packages.
             "-DKDE_INSTALL_PLUGINDIR=/usr/plugins",
             "-DKDE_INSTALL_QMLDIR=/usr/qml",
             # Bug found linking qtdeclarative's bin/qml, qmlscene, etc:
             # real undefined references to __glDispatch* and a missing
             # libGLdispatch.so.0 -- confirmed these came from
             # /usr/lib64/libGLX.so and /usr/lib64/libOpenGL.so, the
             # CONTAINER's own glvnd install, not anything in {target}.
             # CMake's FindOpenGL module defaults to GLVND preference
             # (the split libOpenGL.so/libGLX.so pair) whenever glvnd is
             # present on the system doing the detecting -- it found the
             # container's, not realizing the target has no glvnd at all
             # (deliberately disabled for Mesa, bug #31: SmechOS only
             # ships Mesa, nothing to dispatch between). The target's
             # real cross-built libGL.so.1.2.0 is the classic single-
             # library style, confirmed present and correctly linked
             # (readelf-verified) back when the mesa chain finished.
             # OpenGL_GL_PREFERENCE=LEGACY is CMake's own real variable
             # for telling FindOpenGL to look for that instead.
             "-DOpenGL_GL_PREFERENCE=LEGACY",
             ] + extra, env=cross_env)
        run([ninja_bin, "-C", cross_bd, f"-j{nproc()}"], env=cross_env)
        before_snapshot = _snapshot_tree(target)
        run([cmake_bin, "--install", cross_bd],
            env=dict(cross_env, DESTDIR=target), sudo=(os.geteuid() != 0))
        _record_component_manifest(target, f"qt6-{name}", target, before_snapshot,
                                    pkg_version=QT6_VER)
        log(f"Qt6/{name} cross pass done.", color=GREEN)

        if name == "qtbase":
            # FEATURE_xcb silently auto-disables (no build failure) if even one
            # of ~20 XCB extension dev packages is missing at configure time.
            # A silently-disabled FEATURE_xcb only surfaces hours later as
            # kwin_wayland/KWindowSystem crashing with an undefined QX11Info
            # symbol -- verify it actually landed here instead, immediately,
            # while the fix (install the missing libxcb-*-dev package) is
            # still obvious from context.
            cache_file = os.path.join(BUILD_TMP, "qt6-qtbase-build", "CMakeCache.txt")
            with open(cache_file) as f:
                cache = f.read()
            if "FEATURE_xcb:BOOL=ON" not in cache:
                notfound = [l for l in cache.splitlines() if "X11_xcb_" in l and "NOTFOUND" in l]
                err("qtbase built with FEATURE_xcb=OFF despite being forced ON -- "
                    "an XCB extension dev package is missing on this build host. "
                    "Unresolved X11_xcb_*_LIB entries:\n  " + "\n  ".join(notfound))
            log("Verified: qtbase FEATURE_xcb=ON", color=GREEN)

        # SMECHOS_CLEAN_BUILD_TMP=1: both passes are installed (host tools in
        # host_install, target into {target}); later modules use those, not
        # the build trees. qtbase alone leaves ~9 GB of build dirs.
        # The source trees stay: qtbase's installed build internals record
        # QT_SOURCE_TREE=BUILD_TMP/qt6-qtbase, and every later module runs
        # cmake scripts from there (QtGenerateVersionScript.cmake).
        if os.environ.get("SMECHOS_CLEAN_BUILD_TMP") == "1":
            for _d in (host_bd, cross_bd):
                shutil.rmtree(_d, ignore_errors=True)
            log(f"cleaned build tmp: qt6-{name} (host + cross build dirs)", color=CYAN)

    # KF6 tools embed RUNPATH pointing to the arch-specific lib dir (e.g.
    # lib/x86_64-linux-gnu) but Qt is installed to lib/ directly.  Symlink
    # all Qt shared libs into the arch dir so dynamic linker finds them.
    arch_libdir = f"{prefix}/lib/{MULTIARCH_TRIPLET}"
    ensure(arch_libdir)
    for sopath in glob.glob(f"{prefix}/lib/libQt6*.so*"):
        dest = os.path.join(arch_libdir, os.path.basename(sopath))
        if not os.path.lexists(dest):
            symlink(sopath, dest)
    log("Qt6 arch-dir symlinks created.", color=GREEN)

    _fix_target_pc_prefix(target)

CMAKE_BOOTSTRAP_VER = "3.31.6"
CMAKE_BOOTSTRAP_URL = f"https://github.com/Kitware/CMake/releases/download/v{CMAKE_BOOTSTRAP_VER}/cmake-{CMAKE_BOOTSTRAP_VER}-linux-x86_64.tar.gz"

FASTFETCH_VER = "2.66.0"
FASTFETCH_URL = f"https://github.com/fastfetch-cli/fastfetch/archive/refs/tags/{FASTFETCH_VER}.tar.gz"

def phase_cmake_bootstrap(target):
    log_phase("cmake-bootstrap", f"Bootstrap CMake {CMAKE_BOOTSTRAP_VER} (KDE requires 3.29+)")
    src     = sources(target)
    tarball = os.path.join(src, f"cmake-{CMAKE_BOOTSTRAP_VER}-linux-x86_64.tar.gz")
    download(CMAKE_BOOTSTRAP_URL, tarball)
    extract_dir = os.path.join(BUILD_TMP, "cmake-bootstrap")
    shutil.rmtree(extract_dir, ignore_errors=True)
    ensure(extract_dir)
    run(["tar", "--strip-components", "1", "-xf", tarball, "-C", extract_dir])
    # Install cmake/cpack/ctest to /usr/local/bin so cmake_install() picks them up first
    for binary in ("cmake", "cpack", "ctest", "cmake-gui"):
        src_bin = os.path.join(extract_dir, "bin", binary)
        dst_bin = os.path.join("/usr/local/bin", binary)
        if os.path.exists(src_bin):
            run(["cp", "-f", src_bin, dst_bin], sudo=(os.geteuid() != 0))
    # Modules directory must be alongside the binary
    modules_dst = f"/usr/local/share/cmake-{CMAKE_BOOTSTRAP_VER[:4]}"
    run(["cp", "-r", os.path.join(extract_dir, "share", f"cmake-{CMAKE_BOOTSTRAP_VER[:4]}"),
         modules_dst], sudo=(os.geteuid() != 0))
    result = subprocess.run(["/usr/local/bin/cmake", "--version"], capture_output=True, text=True)
    log(f"cmake bootstrap: {result.stdout.strip().splitlines()[0]}", color=GREEN)

def _cross_deps_env(target):
    """Environment for phase_cross_deps: every package in this phase builds
    with CROSS_TRIPLET and must resolve its own deps ONLY against what this
    same phase has already installed into {target}/usr -- PKG_CONFIG_LIBDIR
    (restrictive: no host fallback at all), not PKG_CONFIG_PATH (additive,
    falls through to the container). That additive fallback is exactly how
    qtbase silently linked against the *container's* harfbuzz/libdbus
    during isolated verification this session -- a real bug that stayed
    invisible until a much later, unrelated link step finally required full
    symbol resolution. This phase exists specifically so phase_mesa (and
    eventually phase_qt_deps) have real cross-built versions of these
    already sitting in {target}/usr by the time they run, instead of
    falling through to the container the same way.
    """
    prefix = f"{target}/usr"
    e = dict(os.environ)
    e["CC"]  = f"{CROSS_TRIPLET}-gcc"
    e["CXX"] = f"{CROSS_TRIPLET}-g++"
    e["AR"]      = f"{CROSS_TRIPLET}-ar"
    e["RANLIB"]  = f"{CROSS_TRIPLET}-ranlib"
    e["STRIP"]   = f"{CROSS_TRIPLET}-strip"
    e["PATH"] = f"{CROSS_TOOLCHAIN_BIN}:{e.get('PATH', '/usr/local/bin:/usr/bin:/bin')}"
    e["PKG_CONFIG_LIBDIR"] = f"{prefix}/lib/pkgconfig:{prefix}/share/pkgconfig"
    e["PKG_CONFIG_PATH"] = ""
    # Unlike meson_install()'s broader PKG_CONFIG_SYSROOT_DIR revert
    # (reverted there because its PKG_CONFIG_PATH mixes container-only and
    # target-only .pc files, which SYSROOT_DIR can't tell apart -- see that
    # function's own comment), THIS phase's PKG_CONFIG_LIBDIR is fully
    # restricted to {target}/usr -- every .pc file resolvable here is one
    # this same phase just built, every one of them configured with
    # --prefix=/usr (the real final deploy path, not the staging path).
    # Hit this for real: libxcb's own configure asks xcb-proto's .pc file
    # for its xcbincludedir variable and got back the unprefixed
    # "/usr/share/xcb" -- correct once actually deployed, but xcb-proto's
    # files are physically sitting at {target}/usr/share/xcb on THIS build
    # host right now. Safe to turn on here specifically because there's no
    # container-vs-target ambiguity in this phase's restricted lookup set.
    e["PKG_CONFIG_SYSROOT_DIR"] = target
    e["CFLAGS"]   = f"-I{prefix}/include"
    # CXXFLAGS too (CMake ignores CPPFLAGS): OpenCV drops include dirs ending
    # in /usr/include as "system", so its C++ sources only saw the target's
    # zlib.h through this flag -- a fresh root failed without it, while the
    # fake-cross test passed only because the host gcc found /usr/include.
    e["CXXFLAGS"] = f"-I{prefix}/include"
    e["CPPFLAGS"] = f"-I{prefix}/include"
    # rpath-link the multiarch dir too: cross-deps installs libdbus-1 there
    # (see its build_meson("dbus") comment), and without it the linker can't
    # resolve libdbus-1.so.3 as an indirect dependency (libatspi ->
    # libdbus-1): gtk3 failed on a fresh root. Long-lived roots only linked
    # because usr/lib held the CONTAINER's libdbus-1 (the R1 inverted layout).
    # ...and PulseAudio's private dir: libpulse.so.0 NEEDs
    # libpulsecommon-<ver>.so from usr/lib/pulseaudio (its RPATH), which the
    # cross linker otherwise looks for on the build machine (ktexteditor's
    # link failed with undefined pa_* symbols).
    e["LDFLAGS"]  = (f"-L{prefix}/lib -Wl,-rpath-link,{prefix}/lib"
                     f" -Wl,-rpath-link,{prefix}/lib/{MULTIARCH_TRIPLET}"
                     f" -Wl,-rpath-link,{prefix}/lib/pulseaudio")
    ensure(BUILD_TMP)
    e["TMPDIR"] = BUILD_TMP
    return e

def phase_cross_deps(target):
    """Cross-build the full low-level dependency chain phase_mesa (and
    eventually phase_qt_deps) actually need, directly into {target}/usr
    with CROSS_TRIPLET -- not a side workdir. Every one of these was first
    verified cross-building cleanly in an isolated workdir before being
    folded in here; this is that same verified sequence, in the same
    dependency order, now writing into the real rootfs.

    Deliberately one consolidated phase (same precedent as phase_kde, which
    builds many KF6/Plasma packages internally rather than one phase per
    package) instead of ~30 near-identical phase list entries.
    """
    log_phase("cross-deps", "Cross-build dependency chain for Mesa/Qt6 (zlib..dbus)")
    before_snapshot = _snapshot_tree(target)
    src    = sources(target)
    prefix = f"{target}/usr"
    env    = _cross_deps_env(target)

    def fetch(url, filename=None):
        out = os.path.join(src, filename or os.path.basename(url))
        download(url, out)
        return out

    def build_autotools(name, url, configure_args=None):
        log(f"cross-deps: {name}", color=YELLOW)
        bd = os.path.join(BUILD_TMP, f"crossdeps-{name}")
        shutil.rmtree(bd, ignore_errors=True)
        extract(fetch(url), bd)
        # --libdir=/usr/lib explicitly: several of these (libffi confirmed
        # directly, hit it during this phase's own first integration test
        # run) default to /usr/lib64 on a 64-bit host's own GNUInstallDirs
        # detection -- every other package in this chain, and every -L/
        # -rpath-link flag this phase sets, consistently assumes a flat
        # /usr/lib, so a package landing in lib64 instead silently stops
        # being found by anything relying on bare -L{prefix}/lib (its own
        # .pc file still resolves correctly via pkg-config, which is why
        # this doesn't fail loudly -- it just creates exactly the kind of
        # linker-time land-mine libffi's lib64 default caused in isolated
        # verification earlier this session).
        run(["./configure", "--prefix=/usr", "--libdir=/usr/lib",
             f"--host={CROSS_TRIPLET}",
             "--disable-static"] + (configure_args or []), cwd=bd, env=env)
        run(["make", f"-j{nproc()}"], cwd=bd, env=env)
        # LDFLAGS as a `make` command-line variable, not just the inherited
        # environment -- autotools substitutes LDFLAGS into the generated
        # Makefile literally at ./configure time; an env-only LDFLAGS on
        # this later `make install` step would not override that baked-in
        # value (hit this for real with elfutils in isolated verification:
        # identical "undefined reference to ZSTD_*/gz*" failures persisted
        # across multiple attempts until LDFLAGS was passed here explicitly).
        run(["make", "install", f"DESTDIR={target}", f"LDFLAGS={env['LDFLAGS']}"],
            cwd=bd, env=env)
        # Delete .la files immediately after install, every package, no
        # exceptions. Real failure hit building libX11: libtool choked
        # trying to validate '/usr/lib/libXau.la' -- the absolute *final
        # deploy* path baked into libXau's own .la file at its configure
        # time (same "prefix=/usr baked in, not sysroot-aware" problem as
        # the earlier .pc-file issues, but .la cross-references are
        # resolved by libtool itself, which doesn't consult
        # PKG_CONFIG_SYSROOT_DIR at all -- that fix doesn't reach this).
        # Standard practice in real distro build systems (Yocto, Buildroot)
        # for exactly this fragility: .la files are a legacy libtool
        # build-time convenience, not needed at runtime (the .so's own
        # DT_NEEDED entries are what the dynamic linker actually uses) --
        # delete them rather than trying to keep libtool's cross-reference
        # bookkeeping correct across a repeatedly-rebuilt staging root.
        for _la in glob.glob(f"{target}/usr/lib/*.la"):
            os.remove(_la)

    def build_meson(name, url, extra_args=None, cross_file=None):
        log(f"cross-deps: {name}", color=YELLOW)
        bd = os.path.join(BUILD_TMP, f"crossdeps-{name}")
        shutil.rmtree(bd, ignore_errors=True)
        src_dir = os.path.join(BUILD_TMP, f"crossdeps-{name}-src")
        shutil.rmtree(src_dir, ignore_errors=True)
        extract(fetch(url), src_dir)
        meson_install(src_dir, prefix, extra_args=extra_args, env=env,
                      build_dir=bd, cross_file=cross_file or _meson_cross_file())

    # ── zlib / zstd: hand-rolled, neither uses a standard GNU ./configure ──
    log("cross-deps: zlib", color=YELLOW)
    bd = os.path.join(BUILD_TMP, "crossdeps-zlib")
    shutil.rmtree(bd, ignore_errors=True)
    extract(fetch(ZLIB_URL), bd)
    zlib_env = dict(env)
    run(["./configure", "--prefix=/usr"], cwd=bd, env=zlib_env)
    run(["make", f"-j{nproc()}"], cwd=bd, env=zlib_env)
    run(["make", "install", f"DESTDIR={target}"], cwd=bd, env=zlib_env)

    log("cross-deps: zstd", color=YELLOW)
    bd = os.path.join(BUILD_TMP, "crossdeps-zstd")
    shutil.rmtree(bd, ignore_errors=True)
    extract(fetch(ZSTD_URL), bd)
    # zstd's own Makefile phony install target is "libzstd", not
    # "libzstd.so" -- a plain `make libzstd.so` silently builds nothing
    # (not a build error, just the wrong target name), confirmed the hard
    # way in isolated verification.
    run(["make", f"-j{nproc()}", "-C", "lib", "libzstd"], cwd=bd, env=env)
    run(["make", "-C", "lib", "install", f"DESTDIR={target}", "PREFIX=/usr"],
        cwd=bd, env=env)

    # ── autotools chain, strict dependency order ──
    build_autotools("freetype", FREETYPE_URL,
                     ["--without-harfbuzz", "--without-png", "--without-bzip2"])
    build_autotools("expat", EXPAT_URL, ["--without-docbook"])
    build_autotools("fontconfig", FONTCONFIG_URL,
                     ["--disable-docs", "--enable-libxml2=no"])
    build_autotools("libffi", LIBFFI_URL)
    # libffi's own Makefile.am computes an internal MULTIOSDIR/
    # toolexeclibdir from the cross-compiler's own multilib spec for its
    # core .so install step specifically -- confirmed directly, twice, that
    # this overrides the generic --libdir=/usr/lib passed to every package
    # in this phase (every other install path -- man/doc/pkgconfig --
    # respected it; only the actual libffi.so/.la/.a did not, landing in
    # {prefix}/lib/../lib64 regardless). Same root cause hit in isolated
    # verification earlier this session; same fix -- move it into {prefix}
    # /lib after the fact, since no configure/make flag was found that
    # actually overrides libffi's own internal computation.
    _ffi_lib64 = os.path.normpath(f"{prefix}/lib/../lib64")
    if os.path.isdir(_ffi_lib64) and _ffi_lib64 != f"{prefix}/lib":
        for _f in glob.glob(f"{_ffi_lib64}/libffi*"):
            run(["mv", _f, f"{prefix}/lib/"], sudo=(os.geteuid() != 0))
        if not os.listdir(_ffi_lib64):
            os.rmdir(_ffi_lib64)
        log("cross-deps: moved libffi out of lib64 into lib", color=GREEN)
    # The move above fixes where the .so physically lives, but libffi.pc's
    # own Libs: line uses a SEPARATE "toolexeclibdir" variable (not plain
    # libdir), which libffi's own ./configure baked as "${libdir}/../lib64"
    # independent of where the file actually ended up -- confirmed real,
    # not hypothetical: `pkg-config --libs libffi` still reported
    # -L.../lib/../lib64, so anything linking against libffi via
    # pkg-config (phase_wayland's libwayland-client.so first to hit it)
    # failed with "cannot find -lffi" even after the .so was moved.
    _ffi_pc = f"{prefix}/lib/pkgconfig/libffi.pc"
    if os.path.exists(_ffi_pc):
        with open(_ffi_pc) as f:
            _ffi_pc_txt = f.read()
        _ffi_pc_fixed = _ffi_pc_txt.replace(
            "toolexeclibdir=${libdir}/../lib64", "toolexeclibdir=${libdir}")
        if _ffi_pc_fixed != _ffi_pc_txt:
            with open(_ffi_pc, "w") as f:
                f.write(_ffi_pc_fixed)
            log("cross-deps: fixed libffi.pc toolexeclibdir to match the "
                "real (moved) lib location", color=GREEN)
    build_autotools("xorgproto", XORGPROTO_URL)
    build_autotools("xtrans", XTRANS_URL)
    build_autotools("libXau", LIBXAU_URL)
    build_autotools("libXdmcp", LIBXDMCP_URL)
    build_autotools("xcb-proto", XCBPROTO_URL)
    build_autotools("libxcb", LIBXCB_URL,
                     ["--enable-xkb", "--enable-render", "--enable-shm",
                      "--enable-randr", "--enable-xfixes", "--enable-sync",
                      "--enable-xinerama"])
    build_autotools("libxml2", LIBXML2_URL,
                     ["--without-python", "--without-lzma"])
    build_meson("libxkbcommon", LIBXKBCOMMON_URL,
                extra_args=["-Denable-x11=true", "-Denable-wayland=false",
                            "-Denable-docs=false", "-Denable-tools=false",
                            "-Ddefault_library=shared",
                            # Without these, the staging prefix ({target}/usr) is
                            # baked in as the data path and KWin cannot create an
                            # xkb context at runtime ("failed to add default
                            # include path /mnt/.../usr/share/X11/xkb").
                            "-Dxkb-config-root=/usr/share/X11/xkb",
                            "-Dxkb-config-extra-path=/etc/xkb",
                            "-Dx-locale-root=/usr/share/X11/locale"])
    build_autotools("libX11", LIBX11_URL)
    build_autotools("xcb-util", XCBUTIL_URL)
    build_autotools("xcb-util-image", XCBUTILIMAGE_URL)
    build_autotools("xcb-util-keysyms", XCBUTILKEYSYMS_URL)
    build_autotools("xcb-util-renderutil", XCBUTILRENDERUTIL_URL)
    build_autotools("xcb-util-wm", XCBUTILWM_URL)
    build_autotools("xcb-util-cursor", XCBUTILCURSOR_URL)
    build_autotools("libXext", LIBXEXT_URL)
    build_autotools("libXfixes", LIBXFIXES_URL)
    build_autotools("libxshmfence", LIBXSHMFENCE_URL)
    build_autotools("libXxf86vm", LIBXXF86VM_URL)
    build_autotools("libXrender", LIBXRENDER_URL)
    build_autotools("libXrandr", LIBXRANDR_URL)
    build_autotools("libpciaccess", LIBPCIACCESS_URL)
    # libinput hard-requires both (no meson option to disable either) --
    # confirmed real, not hypothetical: `meson setup` for libinput failed
    # outright with "Dependency 'mtdev' not found" once actually run
    # against this chain for the first time.
    build_autotools("mtdev", MTDEV_URL)
    build_autotools("libevdev", LIBEVDEV_URL)
    # systemd's meson setup explicitly requests -Dkmod=enabled (real
    # module-loading support, not an optional feature) -- confirmed real,
    # not hypothetical: `meson setup` for systemd failed outright with
    # "Dependency 'libkmod' not found" once actually run against this
    # chain for the first time.
    #
    # Hand-rolled (not build_autotools), and more involved than every
    # other package in this phase, because kmod's upstream release
    # tarball is a real packaging mistake: it's a plain archive of a
    # maintainer's own git checkout, including several files that are
    # actually *symlinks into that maintainer's own system* --
    # build-aux/{compile,config.guess,config.sub,depcomp,install-sh,
    # ltmain.sh,missing,test-driver} all pointed at
    # /usr/share/automake-1.17/* (confirmed broken: that exact path
    # doesn't exist on this container), and m4/gtk-doc.m4 /
    # libkmod/docs/gtk-doc.make likewise pointed at gtk-doc files this
    # container never installs. ./configure died immediately with
    # "cannot find required auxiliary files" as a direct result. The fix
    # is to delete all of those dangling symlinks and let autoreconf
    # regenerate real ones for THIS system -- confirmed working end to
    # end. kmod's own autogen.sh is never actually invoked (it only
    # *prints* a suggested configure line unless given a special arg), so
    # it's not a shortcut here; its outline (gtkdocize, then autoreconf)
    # is just confirmation of the same two steps needed manually. gtkdocize
    # itself also isn't installed on this container -- a one-line no-op
    # stub on PATH satisfies autoreconf's automatic gtkdocize invocation
    # (triggered by GTK_DOC_CHECK appearing in configure.ac) without
    # needing the real gtk-doc-tools package for a doc-generation feature
    # this profile has no use for anyway.
    #
    # zstd/zlib compression support use the chain's own already-cross-
    # built libs; xz/openssl are genuinely optional (confirmed: dropping
    # --with-xz avoided adding liblzma as yet another new dependency for
    # a second, non-essential compression format) and left off; scdoc
    # (manpages) isn't installed either, hence --disable-manpages.
    log("cross-deps: kmod", color=YELLOW)
    _kmod_bd = os.path.join(BUILD_TMP, "crossdeps-kmod")
    shutil.rmtree(_kmod_bd, ignore_errors=True)
    extract(fetch(KMOD_URL), _kmod_bd)
    for _dangling in (
            "m4/gtk-doc.m4", "libkmod/docs/gtk-doc.make",
            "build-aux/compile", "build-aux/config.guess", "build-aux/config.sub",
            "build-aux/depcomp", "build-aux/install-sh", "build-aux/ltmain.sh",
            "build-aux/missing", "build-aux/test-driver"):
        _p = os.path.join(_kmod_bd, _dangling)
        if os.path.islink(_p):
            os.remove(_p)
    with open(os.path.join(_kmod_bd, "m4", "gtk-doc.m4"), "w") as f:
        f.write("AC_DEFUN([GTK_DOC_CHECK],[\n"
                "  AM_CONDITIONAL([ENABLE_GTK_DOC], false)\n"
                "])\n")
    ensure(os.path.join(_kmod_bd, "libkmod", "docs"))
    run(["touch", "libkmod/docs/gtk-doc.make"], cwd=_kmod_bd)
    _gtkdocize_stub_dir = os.path.join(BUILD_TMP, "kmod-stub-bin")
    ensure(_gtkdocize_stub_dir)
    _gtkdocize_stub = os.path.join(_gtkdocize_stub_dir, "gtkdocize")
    with open(_gtkdocize_stub, "w") as f:
        f.write("#!/bin/sh\nexit 0\n")
    os.chmod(_gtkdocize_stub, 0o755)
    kmod_env = dict(env)
    kmod_env["PATH"] = f"{_gtkdocize_stub_dir}:{env['PATH']}"
    run(["autoreconf", "--force", "--install", "--symlink"], cwd=_kmod_bd, env=kmod_env)
    run(["./configure", "--prefix=/usr", "--libdir=/usr/lib",
         f"--host={CROSS_TRIPLET}", "--disable-static",
         "--with-zlib", "--with-zstd", "--without-xz", "--without-openssl",
         "--disable-manpages"],
        cwd=_kmod_bd, env=env)
    run(["make", f"-j{nproc()}"], cwd=_kmod_bd, env=env)
    run(["make", "install", f"DESTDIR={target}", f"LDFLAGS={env['LDFLAGS']}"],
        cwd=_kmod_bd, env=env, sudo=(os.geteuid() != 0))
    for _la in glob.glob(f"{target}/usr/lib/*.la"):
        os.remove(_la)
    build_autotools("attr", ATTR_URL)
    build_autotools("acl", ACL_URL)
    build_autotools("seccomp", SECCOMP_URL)
    # --enable-obsolete-api=glibc installs the glibc-compatible libcrypt.so
    # name/symbol set (not just libxcrypt.so) -- that's the exact name
    # linux-pam's meson.build looks for via cc.find_library('crypt')
    # immediately below. --enable-hashes left at its 'all' default, which
    # already includes descrypt -- required for obsolete-api compat per
    # libxcrypt's own configure --help, so not worth narrowing.
    build_autotools("libxcrypt", LIBXCRYPT_URL, ["--enable-obsolete-api=glibc"])
    # Linux-PAM switched to Meson around 1.6.0 -- no ./configure exists in
    # the release tarball at all, confirmed by inspection. logind/elogind
    # are explicitly disabled below: systemd itself isn't built yet at this
    # point in the chain, so a dependency the other direction would be
    # circular; pam_unix's own password hashing doesn't need it. docs/
    # audit/selinux/nis/pwaccess are the same "genuinely optional, no
    # xmlto/docbook/libaudit/libselinux in this chain" judgment applied to
    # systemd's own sibling options earlier in this phase.
    build_meson("linux-pam", LINUX_PAM_URL, extra_args=[
        "-Ddocs=disabled",
        "-Daudit=disabled",
        "-Dselinux=disabled",
        "-Dnis=disabled",
        "-Deconf=disabled",
        "-Dlogind=disabled",
        "-Delogind=disabled",
        "-Dpwaccess=disabled",
        "-Dexamples=false",
    ])
    # --enable-jit: real runtime perf win for QRegularExpression-heavy UI
    # code (input validators, syntax highlighting) -- x86_64 fully
    # supports PCRE2's JIT compiler. Unicode support is already Qt's own
    # default (no --disable-unicode passed), confirmed via configure
    # --help before assuming it.
    # Bug (phase_qt_deps #2b, found at qtdeclarative's link step): only the
    # 8-bit variant was built by default -- real linker errors confirmed
    # `libQt6Core.so` itself needs pcre2_match_16/_compile_16/etc, the
    # 16-bit codepoint API, because QRegularExpression operates on QString
    # (UTF-16 internally), not 8-bit data. --enable-pcre2-16 is a real,
    # separate build output (libpcre2-16.so), not implied by the default
    # 8-bit build -- confirmed via ./configure --help.
    build_autotools("pcre2", PCRE2_URL, ["--enable-jit", "--enable-pcre2-16"])

    # Vulkan-Headers: header-only, a plain CMake install step. Needed first
    # so Vulkan-Loader's own `find_package(VulkanHeaders ... CONFIG)` can
    # find it via CMAKE_PREFIX_PATH=target's own prefix.
    log("cross-deps: vulkan-headers", color=YELLOW)
    # Bug #1's exact cache-collision class, again: VULKAN_HEADERS_URL and
    # VULKAN_LOADER_URL both end in the identical "vulkan-sdk-1.4.363.0.tar.gz"
    # (same tag, two different Khronos repos) -- explicit distinct
    # filenames here, not fetch()'s url-basename default, or the second
    # download silently reuses the first's cached file.
    vh_bd = os.path.join(BUILD_TMP, "crossdeps-vulkan-headers")
    shutil.rmtree(vh_bd, ignore_errors=True)
    vh_src = os.path.join(BUILD_TMP, "crossdeps-vulkan-headers-src")
    shutil.rmtree(vh_src, ignore_errors=True)
    extract(fetch(VULKAN_HEADERS_URL, filename="vulkan-headers-sdk-1.4.363.0.tar.gz"), vh_src)
    run(["cmake", "-S", vh_src, "-B", vh_bd, "-G", "Ninja",
         f"-DCMAKE_INSTALL_PREFIX={prefix}"], env=env)
    run(["ninja", "-C", vh_bd, "install"], env=env, sudo=(os.geteuid() != 0))

    # Vulkan-Loader: defaults already match this profile exactly
    # (BUILD_WSI_XCB/XLIB/XLIB_XRANDR/WAYLAND_SUPPORT all ON, DirectFB
    # OFF, confirmed via direct read of its CMakeLists.txt) -- same
    # x11+wayland platform set phase_mesa already builds for.
    log("cross-deps: vulkan-loader", color=YELLOW)
    vl_bd = os.path.join(BUILD_TMP, "crossdeps-vulkan-loader")
    shutil.rmtree(vl_bd, ignore_errors=True)
    vl_src = os.path.join(BUILD_TMP, "crossdeps-vulkan-loader-src")
    shutil.rmtree(vl_src, ignore_errors=True)
    extract(fetch(VULKAN_LOADER_URL, filename="vulkan-loader-sdk-1.4.363.0.tar.gz"), vl_src)
    run(["cmake", "-S", vl_src, "-B", vl_bd, "-G", "Ninja",
         f"-DCMAKE_TOOLCHAIN_FILE={_cmake_cross_toolchain_file()}",
         f"-DCMAKE_PREFIX_PATH={prefix}",
         f"-DCMAKE_INSTALL_PREFIX={prefix}",
         "-DBUILD_TESTS=OFF"], env=env)
    run(["ninja", "-C", vl_bd], env=env)
    run(["ninja", "-C", vl_bd, "install"], env=env, sudo=(os.geteuid() != 0))

    build_meson("libdrm", LIBDRM_URL,
                extra_args=["-Dintel=enabled", "-Dradeon=enabled",
                            "-Damdgpu=enabled", "-Dnouveau=enabled",
                            "-Dvmwgfx=enabled"])

    # ── SPIRV-Headers (header-only) + SPIRV-Tools (cmake) ──
    log("cross-deps: SPIRV-Headers", color=YELLOW)
    hdr_src = os.path.join(BUILD_TMP, "crossdeps-spirv-headers-src")
    shutil.rmtree(hdr_src, ignore_errors=True)
    extract(fetch(SPIRV_HEADERS_URL), hdr_src)
    ensure(f"{prefix}/include")
    run(["cp", "-r", os.path.join(hdr_src, "include", "spirv"), f"{prefix}/include/"],
        sudo=(os.geteuid() != 0))

    log("cross-deps: SPIRV-Tools", color=YELLOW)
    spv_src = os.path.join(BUILD_TMP, "crossdeps-spirv-tools-src")
    shutil.rmtree(spv_src, ignore_errors=True)
    # SPIRV_HEADERS_URL and SPIRV_TOOLS_URL share the same tag
    # (vulkan-sdk-1.3.296.0), and GitHub's tag-archive URLs are named
    # after the tag, not the repo -- os.path.basename(url) collides on
    # "vulkan-sdk-1.3.296.0.tar.gz" for both, so fetch()'s cache-by-
    # destination-path check silently served SPIRV-Headers' own tarball
    # here instead of downloading SPIRV-Tools (confirmed directly: the
    # cmake build only produced SPIRV-Headers' own trivial
    # spirv_headers_simple_test target, no libSPIRV-Tools, no
    # spirv-tools.pc -- every prior test run had this bug silently).
    # An explicit, disambiguated filename is the fix.
    extract(fetch(SPIRV_TOOLS_URL, filename=f"SPIRV-Tools-{SPIRV_TOOLS_TAG}.tar.gz"),
            spv_src)
    # external/ is SPIRV-Tools' git submodule mount point for spirv-headers
    # -- a GitHub archive tarball never includes it (git doesn't track
    # empty directories, and archive tarballs don't pull submodule
    # content), so it has to be created before symlinking into it.
    ensure(os.path.join(spv_src, "external"))
    os.symlink(hdr_src, os.path.join(spv_src, "external", "spirv-headers"),
               target_is_directory=True)
    spv_cross_cmake = os.path.join(BUILD_TMP, "crossdeps-spirv-tools.cmake")
    with open(spv_cross_cmake, "w") as f:
        f.write(textwrap.dedent(f"""\
            set(CMAKE_SYSTEM_NAME Linux)
            set(CMAKE_SYSTEM_PROCESSOR x86_64)
            set(CMAKE_C_COMPILER   {CROSS_TOOLCHAIN_BIN}/{CROSS_TRIPLET}-gcc)
            set(CMAKE_CXX_COMPILER {CROSS_TOOLCHAIN_BIN}/{CROSS_TRIPLET}-g++)
            set(CMAKE_AR           {CROSS_TOOLCHAIN_BIN}/{CROSS_TRIPLET}-ar)
            set(CMAKE_RANLIB       {CROSS_TOOLCHAIN_BIN}/{CROSS_TRIPLET}-ranlib)
            """))
    spv_bd = os.path.join(BUILD_TMP, "crossdeps-spirv-tools-build")
    shutil.rmtree(spv_bd, ignore_errors=True)
    run(["cmake", "-S", spv_src, "-B", spv_bd, "-G", "Ninja",
         f"-DCMAKE_TOOLCHAIN_FILE={spv_cross_cmake}",
         "-DCMAKE_BUILD_TYPE=Release",
         "-DCMAKE_INSTALL_PREFIX=/usr",
         "-DSPIRV_SKIP_TESTS=ON", "-DSPIRV_SKIP_EXECUTABLES=OFF",
         f"-DSPIRV-Headers_SOURCE_DIR={hdr_src}"], env=env)
    run(["ninja", "-C", spv_bd], env=env)
    run(["ninja", "-C", spv_bd, "install"],
        env=dict(env, DESTDIR=target), sudo=(os.geteuid() != 0))

    build_autotools("elfutils", ELFUTILS_URL,
                     ["--disable-debuginfod", "--disable-libdebuginfod"])
    build_meson("harfbuzz", HARFBUZZ_URL,
                extra_args=["-Dicu=disabled", "-Dglib=disabled",
                            "-Dgobject=disabled", "-Dtests=disabled",
                            "-Ddocs=disabled", "-Dfreetype=enabled"])
    # dbus dropped autotools entirely as of this release line -- its
    # tarball ships only meson.build/CMakeLists.txt, no configure script
    # (confirmed by inspecting the extracted source tree after
    # build_autotools's `./configure` failed with FileNotFoundError).
    #
    # -Dlibdir is NOT optional here, unlike every other build_meson() call
    # in this chain. Without it, meson's own default libdir computation
    # installs libdbus-1.so.3 into plain usr/lib/, while
    # _bootstrap_glibc_runtime (phase_bootstrap_userland_glibc, which runs
    # BEFORE this phase) already host-copied a stale libdbus-1.so.3 into
    # usr/lib/{MULTIARCH_TRIPLET}/ -- the directory /etc/ld.so.conf.d's
    # multiarch.conf actually prioritizes at runtime. The two installs
    # don't collide (different directories), so nothing here ever
    # overwrites the stale copy; the freshly cross-built dbus-daemon ends
    # up dynamically linked at runtime against the OLD host-copied
    # library instead of its own, which only defines LIBDBUS_PRIVATE_1.14.10
    # instead of the LIBDBUS_PRIVATE_1.16.2 dbus-daemon actually needs --
    # confirmed directly via a QEMU boot test (dbus.service crash-looping
    # on "version 'LIBDBUS_PRIVATE_1.16.2' not found"), and via objdump/
    # readelf showing the real on-disk split (usr/lib/libdbus-1.so.3.38.3,
    # today's date, defines 1.16.2; usr/lib/x86_64-linux-gnu/
    # libdbus-1.so.3.32.4, 2024-08-09, defines only 1.14.10). Forcing
    # dbus's own meson install into the multiarch dir makes it the single
    # source of truth there, correctly overwriting the stale host-copied
    # files in place instead of shadowing them from an untraveled path.
    build_meson("dbus", DBUS_URL,
                extra_args=["-Dx11_autolaunch=disabled", "-Dsystemd=disabled",
                            "-Dmodular_tests=disabled", "-Dinstalled_tests=false",
                            f"-Dlibdir=lib/{MULTIARCH_TRIPLET}"])

    _record_component_manifest(target, "cross-deps", target, before_snapshot)
    log("cross-deps: full chain installed into target/usr", color=GREEN)

def phase_dbus_systemd(target):
    """Rebuild dbus with systemd support, after phase_systemd.

    phase_cross_deps has to build dbus without systemd (libsystemd doesn't
    exist yet that early, and systemd's own build wants libdbus). But the
    shipped dbus.service uses --systemd-activation and Type=notify, so a
    -Dsystemd=disabled dbus-daemon exits immediately on boot with "dbus was
    compiled without systemd support" (confirmed via QEMU boot test). Once
    libsystemd is in {target}/usr, the second pass links it in.
    """
    log_phase("dbus-systemd", "Rebuild dbus with systemd support")
    before_snapshot = _snapshot_tree(target)
    src    = sources(target)
    prefix = f"{target}/usr"
    env    = _cross_deps_env(target)
    if not os.path.exists(os.path.join(prefix, "lib", "pkgconfig", "libsystemd.pc")):
        err("dbus-systemd: libsystemd.pc missing from target -- run the systemd phase first")
    out = os.path.join(src, os.path.basename(DBUS_URL))
    download(DBUS_URL, out)
    bd      = os.path.join(BUILD_TMP, "dbus-systemd")
    src_dir = os.path.join(BUILD_TMP, "dbus-systemd-src")
    shutil.rmtree(bd, ignore_errors=True)
    shutil.rmtree(src_dir, ignore_errors=True)
    extract(out, src_dir)
    meson_install(src_dir, prefix,
                  extra_args=["-Dx11_autolaunch=disabled", "-Dsystemd=enabled",
                              "-Dmodular_tests=disabled", "-Dinstalled_tests=false",
                              f"-Dlibdir=lib/{MULTIARCH_TRIPLET}"],
                  env=env, build_dir=bd, cross_file=_meson_cross_file())
    # dbus' install step chowns the setuid launch helper to the *build
    # container's* "messagebus" gid (101 there, 100 in the target's
    # /etc/group) and leaves it mode 4110. The system bus then can't exec it:
    # every bus activation fails with "Failed to execute program <service>:
    # Permission denied". Found 2026-10-26 when Calamares' kpmcore helper
    # (org.kde.kpmcore.helperinterface) never started and the installer saw
    # "no partitions to install on". Reassign to the target's messagebus gid.
    _helper = os.path.join(target, "usr", "libexec", "dbus-daemon-launch-helper")
    if os.path.exists(_helper):
        _mb_gid = None
        with open(os.path.join(target, "etc", "group")) as _gf:
            for _line in _gf:
                _parts = _line.split(":")
                if _parts[0] == "messagebus":
                    _mb_gid = int(_parts[2])
        if _mb_gid is None:
            err("dbus-systemd: no 'messagebus' group in target /etc/group")
        os.chown(_helper, 0, _mb_gid)
        os.chmod(_helper, 0o4750)
    # Earlier bootstrap code put the build container's launch helper at the
    # Debian path; nothing references it (system.conf names /usr/libexec).
    _stale_helper = os.path.join(target, "usr", "lib", "dbus-1.0", "dbus-daemon-launch-helper")
    if os.path.isfile(_stale_helper) and not _is_cross_built(_stale_helper):
        _dest = os.path.join(sources(target), "container-fallback-pruned",
                             time.strftime("%Y%m%dT%H%M%S"), "usr", "lib", "dbus-1.0")
        os.makedirs(_dest, exist_ok=True)
        shutil.move(_stale_helper, os.path.join(_dest, "dbus-daemon-launch-helper"))
        log(f"dbus-systemd: moved the container's unused launch helper aside -> {_dest}",
            color=YELLOW)
    _record_component_manifest(target, "dbus-systemd", target, before_snapshot)
    log("dbus-systemd: dbus rebuilt with systemd support", color=GREEN)

def _require_sha256(path, expected):
    """err() unless the file's SHA-256 is `expected` (lower-case hex)."""
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    if h.hexdigest() != expected:
        err(f"{os.path.basename(path)}: SHA-256 {h.hexdigest()} != expected {expected}")


def _cross_autotools_pkg(target, env, name, ver, url, args=(), tarname=None,
                         pre=None, make_args=(), install_args=()):
    """Cross-build one autotools package into {target}/usr and record its
    manifest (per package, so each manifest lists only its own files).
    Shared by the networking phases below."""
    before_snapshot = _snapshot_tree(target)
    tar = os.path.join(sources(target), tarname or os.path.basename(url))
    download(url, tar)
    sdir = os.path.join(BUILD_TMP, f"{name}-src")
    shutil.rmtree(sdir, ignore_errors=True)
    extract(tar, sdir)
    if pre:
        pre(sdir)
    run(["./configure", f"--host={CROSS_TRIPLET}", "--prefix=/usr", "--libdir=/usr/lib",
         "--sysconfdir=/etc", "--localstatedir=/var", "--disable-static", *args],
        cwd=sdir, env=env)
    run(["make", f"-j{nproc()}", *make_args], cwd=sdir, env=env)
    run(["make", "install", f"DESTDIR={target}", *install_args], cwd=sdir, env=env)
    for la in glob.glob(os.path.join(target, "usr", "lib", "*.la")):
        os.remove(la)
    _record_component_manifest(target, name, target, before_snapshot, pkg_version=ver)
    log(f"{name} {ver} installed", color=GREEN)


GLIB_VER = "2.80.5"
GLIB_URL = f"https://download.gnome.org/sources/glib/{GLIB_VER.rsplit('.', 1)[0]}/glib-{GLIB_VER}.tar.xz"
GLIB_MESON_ARGS = [
    "-Dtests=false", "-Dinstalled_tests=false", "-Dintrospection=disabled",
    "-Ddocumentation=false", "-Dman-pages=disabled", "-Dnls=disabled",
    "-Dselinux=disabled", "-Dsysprof=disabled", "-Dlibelf=disabled",
    "-Ddtrace=false", "-Dsystemtap=false", "-Doss_fuzz=disabled",
    "-Dglib_debug=disabled", "-Dxattr=true",
    # util-linux (phase_systemd) installs with --prefix={target}/usr, so its
    # mount.pc carries the staging path; with PKG_CONFIG_SYSROOT_DIR that
    # would double-prefix. GIO falls back to parsing /proc/self/mountinfo,
    # and Solid uses libmount directly, so nothing in the desktop loses it.
    "-Dlibmount=disabled",
]


def phase_glib(target):
    """Cross-build glib (glib, gobject, gio, gmodule, gthread) for the RC4
    triple. Until now every glib consumer -- NetworkManager, polkit, gtk3,
    KDE, Discover, Calamares -- built and ran against the Debian glib that
    _bootstrap_glibc_runtime copies from the build container, with
    glib-2.0.pc/gio-2.0.pc copied in from the container too (phase_kde's
    libsecret block, the staging hacks in phase_polkit/phase_gtk3).

    2.80.x on purpose: the container's own glib is 2.80.0 (Ubuntu 24.04),
    so every consumer built against those headers keeps the same ABI, and
    the build machine's glib-compile-resources/-schemas -- pinned in
    _meson_cross_file() -- write the same formats. glib 2.82+ also needs
    meson >= 1.4 and the image has 1.3.2.

    Installs into {target}/usr/lib (-Dlibdir=lib). The Debian libglib-2.0
    copy in the multiarch dir is replaced by phase replace-shadowed-libs;
    glib uses no symbol versioning, so that swap is never blocked.
    """
    log_phase("glib", f"Cross-build glib {GLIB_VER}")
    env = _cross_deps_env(target)
    prefix = f"{target}/usr"
    tar = os.path.join(sources(target), os.path.basename(GLIB_URL))
    download(GLIB_URL, tar)
    sdir = os.path.join(BUILD_TMP, "glib-src")
    bdir = os.path.join(BUILD_TMP, "glib-build")
    shutil.rmtree(sdir, ignore_errors=True)
    shutil.rmtree(bdir, ignore_errors=True)
    extract(tar, sdir)
    meson_install(sdir, prefix, extra_args=GLIB_MESON_ARGS + ["-Dlibdir=lib"],
                  env=env, build_dir=bdir, cross_file=_meson_cross_file(),
                  pkg_name="glib", pkg_version=GLIB_VER)
    _require_cross_pkgconfig(target, ("glib-2.0", "gobject-2.0", "gio-2.0",
                                      "gio-unix-2.0", "gmodule-2.0"),
                             "glib's meson install did not produce its .pc files")
    log(f"glib {GLIB_VER} installed", color=GREEN)


def phase_netlibs(target):
    """Cross-build libnl3 and libndp (NetworkManager and iw need them).
    These used to be copied out of the build container."""
    log_phase("netlibs", "Cross-build libnl3 and libndp")
    env = _cross_deps_env(target)
    _cross_autotools_pkg(target, env, "libnl", "3.9.0",
                         "https://github.com/thom311/libnl/releases/download/libnl3_9_0/libnl-3.9.0.tar.gz",
                         args=["--disable-cli"])
    # libndp.org only serves plain HTTP (its HTTPS certificate doesn't match
    # the host), so take the v1.9 tag from upstream's GitHub over HTTPS. The
    # tag archive has no configure script; generate it (as for newt).
    _cross_autotools_pkg(target, env, "libndp", "1.9",
                         "https://github.com/jpirko/libndp/archive/refs/tags/v1.9.tar.gz",
                         tarname="libndp-v1.9.tar.gz",
                         pre=lambda d: run(["autoreconf", "-fi"], cwd=d, env=env))


def phase_gnutls(target):
    """Cross-build the gnutls chain (nettle, libtasn1, libunistring, libidn2,
    p11-kit, gnutls). NetworkManager uses gnutls for certificate and key
    handling."""
    log_phase("gnutls", "Cross-build gmp, nettle, libtasn1, libunistring, libidn2, p11-kit, gnutls")
    env = _cross_deps_env(target)
    prefix = f"{target}/usr"
    # GMP first: nettle only builds libhogweed (which gnutls requires) when
    # GMP is present. It used to come only from the KDE Gear section, long
    # after this phase, so a fresh build root failed here ("Libhogweed 3.6
    # was not found"); long-lived roots still had a GMP from an earlier run.
    # Same version and flags as the Gear build, which then finds it present.
    gmp_env = dict(env)
    gmp_env["CC_FOR_BUILD"] = "gcc"
    _cross_autotools_pkg(target, gmp_env, "gmp", "6.3.0",
                         "https://ftp.gnu.org/gnu/gmp/gmp-6.3.0.tar.xz",
                         args=["--build=x86_64-pc-linux-gnu"])
    _cross_autotools_pkg(target, env, "nettle", "3.10",
                         "https://ftp.gnu.org/gnu/nettle/nettle-3.10.tar.gz",
                         args=["--disable-documentation"])
    _cross_autotools_pkg(target, env, "libtasn1", "4.19.0",
                         "https://ftp.gnu.org/gnu/libtasn1/libtasn1-4.19.0.tar.gz",
                         args=["--disable-doc"])
    _cross_autotools_pkg(target, env, "libunistring", "1.2",
                         "https://ftp.gnu.org/gnu/libunistring/libunistring-1.2.tar.xz",
                         args=["--disable-rpath"])
    _cross_autotools_pkg(target, env, "libidn2", "2.3.7",
                         "https://ftp.gnu.org/gnu/libidn/libidn2-2.3.7.tar.gz",
                         args=["--disable-doc", "--disable-rpath", "--disable-gcc-warnings"])
    # p11-kit is meson-based.
    tar = os.path.join(sources(target), "p11-kit-0.25.5.tar.xz")
    download("https://github.com/p11-glue/p11-kit/releases/download/0.25.5/p11-kit-0.25.5.tar.xz", tar)
    sdir = os.path.join(BUILD_TMP, "p11-kit-src")
    shutil.rmtree(sdir, ignore_errors=True)
    extract(tar, sdir)
    meson_install(sdir, prefix,
                  extra_args=["-Dlibdir=lib", "-Dbash_completion=disabled", "-Dsystemd=disabled",
                              "-Dman=false", "-Dtest=false", "-Dnls=false",
                              "-Dtrust_paths=/etc/ssl/certs/ca-certificates.crt"],
                  env=env, build_dir=os.path.join(BUILD_TMP, "p11-kit-build"),
                  cross_file=_meson_cross_file(), pkg_name="p11-kit", pkg_version="0.25.5")
    log("p11-kit 0.25.5 installed", color=GREEN)
    _cross_autotools_pkg(target, env, "gnutls", "3.8.6",
                         "https://www.gnupg.org/ftp/gcrypt/gnutls/v3.8/gnutls-3.8.6.tar.xz",
                         args=["--disable-doc", "--disable-tests", "--disable-guile",
                               "--disable-cxx", "--disable-libdane", "--disable-rpath",
                               "--without-tpm", "--without-tpm2", "--without-brotli",
                               "--without-zstd",
                               "--with-default-trust-store-file=/etc/ssl/certs/ca-certificates.crt"])


def phase_iwd(target):
    """Cross-build the Wi-Fi stack: ncurses, readline, ell, iwd and iw.

    SmechOS uses IWD, not wpa_supplicant. IWD does its crypto through the
    kernel (AF_ALG, keyring), so phase_kernel enables those options.
    ncurses comes first: readline's pkg-config file requires it, and the
    ncurses libraries in the root were container copies with no headers or
    .pc files.
    """
    log_phase("iwd", "Cross-build ncurses, readline, ell, iwd and iw")
    env = _cross_deps_env(target)
    # ncurses: a wide-character build (like LFS), with the native tic and
    # infocmp from the build container used to compile the terminfo database.
    _host_tic = shutil.which("tic")
    _host_infocmp = shutil.which("infocmp")
    if not _host_tic or not _host_infocmp:
        err("iwd: the build container has no native tic/infocmp for ncurses")
    _cross_autotools_pkg(target, env, "ncurses", "6.5",
                         "https://ftp.gnu.org/gnu/ncurses/ncurses-6.5.tar.gz",
                         args=["--with-build-cc=gcc", f"--with-tic-path={_host_tic}",
                               f"--with-infocmp-path={_host_infocmp}",
                               "--with-shared", "--without-normal", "--without-debug",
                               "--without-cxx-binding", "--without-ada",
                               "--without-manpages", "--without-tests",
                               "--enable-widec", "--enable-pc-files",
                               "--with-pkg-config-libdir=/usr/lib/pkgconfig",
                               "--disable-stripping",
                               # Same symbol versions as the container's Debian
                               # ncurses (NCURSESW6_*, NCURSES6_TINFO_*,
                               # NCURSES6_TIC_*): without them the cross build
                               # defined none, so replace-shadowed-libs had to keep
                               # the container copies (local agent's R1 report).
                               "--with-versioned-syms"])
    # readline asks for "ncurses"; the wide build installs "ncursesw".
    for _n in ("ncurses", "form", "panel", "menu"):
        _pc = os.path.join(target, "usr", "lib", "pkgconfig", f"{_n}.pc")
        _wpc = f"{_n}w.pc"
        if not os.path.lexists(_pc) and os.path.exists(os.path.join(os.path.dirname(_pc), _wpc)):
            os.symlink(_wpc, _pc)
    # SHLIB_LIBS: without it libreadline.so has no dependency on ncurses and
    # anything linking readline fails with undefined tputs/tgetent/...
    _cross_autotools_pkg(target, env, "readline", "8.2",
                         "https://ftp.gnu.org/gnu/readline/readline-8.2.tar.gz",
                         args=["--with-curses"], make_args=["SHLIB_LIBS=-lncursesw"])
    _cross_autotools_pkg(target, env, "ell", "0.83",
                         "https://mirrors.edge.kernel.org/pub/linux/libs/ell/ell-0.83.tar.xz")
    _cross_autotools_pkg(target, env, "iwd", "3.12",
                         "https://mirrors.edge.kernel.org/pub/linux/network/wireless/iwd-3.12.tar.xz",
                         args=["--enable-external-ell", "--enable-systemd-service",
                               "--enable-dbus-policy", "--disable-manual-pages",
                               "--with-systemd-unitdir=/usr/lib/systemd/system",
                               "--with-systemd-modloaddir=/usr/lib/modules-load.d",
                               "--with-systemd-networkdir=/usr/lib/systemd/network",
                               "--with-dbus-busdir=/usr/share/dbus-1/system-services",
                               "--with-dbus-datadir=/usr/share"])
    # iw: a plain Makefile, no configure script.
    before_snapshot = _snapshot_tree(target)
    tar = os.path.join(sources(target), "iw-6.9.tar.xz")
    download("https://www.kernel.org/pub/software/network/iw/iw-6.9.tar.xz", tar)
    sdir = os.path.join(BUILD_TMP, "iw-src")
    shutil.rmtree(sdir, ignore_errors=True)
    extract(tar, sdir)
    run(["make", f"-j{nproc()}", f"CC={CROSS_TRIPLET}-gcc", "PKG_CONFIG=pkg-config"],
        cwd=sdir, env=env)
    run(["make", "install", f"DESTDIR={target}", "PREFIX=/usr", "SBINDIR=/usr/sbin",
         "MANDIR=/usr/share/man", f"CC={CROSS_TRIPLET}-gcc"], cwd=sdir, env=env)
    _record_component_manifest(target, "iw", target, before_snapshot, pkg_version="6.9")
    log("iw 6.9 installed", color=GREEN)


def phase_tui(target):
    """Cross-build slang, popt and newt (nmtui and whiptail need them)."""
    log_phase("tui", "Cross-build slang, popt and newt")
    env = _cross_deps_env(target)
    # slang auto-detects optional modules (png, pcre, onig, zlib) from
    # whatever the root holds; newt and its users need none of them. Without
    # these flags a fresh root failed (png.h: libpng is cross-built later, by
    # image-cross-deps) while a long-lived root silently linked whatever it had.
    _cross_autotools_pkg(target, env, "slang", "2.3.3",
                         "https://www.jedsoft.org/releases/slang/slang-2.3.3.tar.bz2",
                         args=["--without-png", "--without-pcre", "--without-onig", "--without-z"],
                         make_args=["-j1"], install_args=["-j1"])
    # popt came from http://ftp.rpm.org (plain HTTP, no checksum). Its GitHub
    # tag archive has no configure, and regenerating it needs autopoint,
    # which the build image lacks. Use Debian's copy of the 1.19 release
    # tarball over HTTPS instead (identical to upstream's except popt.pdf),
    # checked against the SHA-256 in Debian's signed popt_1.19+dfsg-2.dsc.
    popt_url = "https://deb.debian.org/debian/pool/main/p/popt/popt_1.19+dfsg.orig.tar.xz"
    popt_tar = os.path.join(sources(target), os.path.basename(popt_url))
    download(popt_url, popt_tar)
    _require_sha256(popt_tar, "4cd0cd2963d0c4078f65949599d97135c15ee6c09cf3a36a9a1b2753025bb06b")
    _cross_autotools_pkg(target, env, "popt", "1.19", popt_url,
                         tarname=os.path.basename(popt_url), args=["--disable-nls"])
    # The GitHub tag has no configure script; generate it.
    _cross_autotools_pkg(target, env, "newt", "0.52.24",
                         "https://github.com/mlichvar/newt/archive/refs/tags/r0-52-24.tar.gz",
                         tarname="newt-r0-52-24.tar.gz",
                         pre=lambda d: run(["autoreconf", "-fi"], cwd=d, env=env),
                         args=["--without-python", "--without-tcl"])


def phase_networkmanager(target):
    """Cross-build NetworkManager 1.46.0 with the IWD Wi-Fi backend.

    Replaces the old copy of Ubuntu's network-manager, wpasupplicant and iw
    packages. SmechOS does not use wpa_supplicant. Needs phase_netlibs,
    phase_gnutls, phase_iwd and phase_tui first.

    Left out on purpose (each would need more cross-builds): the ppp, team,
    Bluetooth DUN, ModemManager and netplan/ifupdown plugins.
    """
    log_phase("networkmanager", "Cross-build NetworkManager with the IWD backend")
    env = _cross_deps_env(target)
    prefix = f"{target}/usr"
    ver = "1.46.0"
    tar = os.path.join(sources(target), f"NetworkManager-{ver}.tar.xz")
    download(f"https://download.gnome.org/sources/NetworkManager/1.46/NetworkManager-{ver}.tar.xz", tar)
    sdir = os.path.join(BUILD_TMP, "NetworkManager-src")
    shutil.rmtree(sdir, ignore_errors=True)
    extract(tar, sdir)

    # glib's code generators are scripts that meson runs on THIS container;
    # stage the host copies temporarily, same as phase_gtk3.
    staged = []
    for tool in ("glib-genmarshal", "gdbus-codegen", "glib-mkenums", "glib-compile-resources"):
        src_tool, dst_tool = f"/usr/bin/{tool}", os.path.join(prefix, "bin", tool)
        if os.path.isfile(src_tool) and not os.path.lexists(dst_tool):
            ensure(os.path.dirname(dst_tool))
            shutil.copy2(src_tool, dst_tool)
            os.chmod(dst_tool, 0o755)
            staged.append(dst_tool)
    try:
        meson_install(
            sdir, prefix,
            extra_args=["-Dlibdir=lib", "-Dsysconfdir=/etc", "-Dlocalstatedir=/var",
                        "-Dsystemdsystemunitdir=/usr/lib/systemd/system",
                        "-Dudev_dir=/usr/lib/udev",
                        "-Ddbus_conf_dir=/usr/share/dbus-1/system.d",
                        "-Dsystem_ca_path=/etc/ssl/certs",
                        "-Dwifi=true", "-Diwd=true", "-Dconfig_wifi_backend_default=iwd",
                        "-Dnmtui=true", "-Dcrypto=gnutls",
                        "-Dsession_tracking=systemd", "-Dsuspend_resume=systemd",
                        "-Dsystemd_journal=true",
                        "-Dpolkit=false", "-Dselinux=false", "-Dlibaudit=no",
                        "-Dppp=false", "-Dteamdctl=false", "-Dbluez5_dun=false",
                        "-Dmodem_manager=false", "-Dovs=false", "-Debpf=false",
                        "-Dconcheck=false", "-Dlibpsl=false",
                        "-Dfirewalld_zone=false", "-Dnm_cloud_setup=false",
                        "-Dintrospection=false", "-Dvapi=false", "-Ddocs=false",
                        "-Dtests=no", "-Dqt=false"],
            env=env, build_dir=os.path.join(BUILD_TMP, "NetworkManager-build"),
            cross_file=_meson_cross_file(),
            pkg_name="networkmanager", pkg_version=ver)
    finally:
        for t in staged:
            if os.path.lexists(t):
                os.remove(t)

    # Enable NetworkManager and IWD. NetworkManager talks to iwd over D-Bus.
    sysd_etc = os.path.join(target, "etc", "systemd", "system")
    for rel, tgt in (
        ("multi-user.target.wants/NetworkManager.service", "/usr/lib/systemd/system/NetworkManager.service"),
        ("dbus-org.freedesktop.nm-dispatcher.service", "/usr/lib/systemd/system/NetworkManager-dispatcher.service"),
        ("multi-user.target.wants/iwd.service", "/usr/lib/systemd/system/iwd.service"),
    ):
        link = os.path.join(sysd_etc, rel)
        if not os.path.lexists(link):
            ensure(os.path.dirname(link))
            os.symlink(tgt, link)

    # Polkit is not wired into NetworkManager yet: with auth-polkit on, it
    # can't authorize a normal user adding a connection from the Plasma applet.
    nm_conf = os.path.join(target, "etc", "NetworkManager", "conf.d", "10-smechos.conf")
    if not os.path.exists(nm_conf):
        ensure(os.path.dirname(nm_conf))
        with open(nm_conf, "w") as f:
            f.write("[main]\nauth-polkit=false\n\n[device]\nwifi.backend=iwd\n")
    log("networkmanager: built from source with the IWD backend.", color=GREEN)


def phase_polkit(target):
    """Cross-build duktape (polkit's JS rules engine) and polkit itself.

    The image had libpolkit-gobject/-agent and polkit-qt, but no polkitd:
    nothing could answer org.freedesktop.PolicyKit1. Found 2026-10-26 when
    the Calamares partition module hung forever -- kpmcore's D-Bus helper
    authorizes every caller through polkit and the call never returned, so
    the installer saw no disks. Also what NetworkManager's auth-polkit=false
    workaround, pkexec (the shipped calamares.desktop uses it) and every
    KAuth helper in Plasma are waiting for.
    """
    log_phase("polkit", "Cross-build duktape + polkit")
    before_snapshot = _snapshot_tree(target)
    src    = sources(target)
    prefix = f"{target}/usr"
    env    = _cross_deps_env(target)

    # --- duktape: one C file, no build system worth using. ---
    dv = "2.7.0"
    dk_tar = os.path.join(src, f"duktape-{dv}.tar.xz")
    download(f"https://duktape.org/duktape-{dv}.tar.xz", dk_tar)
    dk_src = os.path.join(BUILD_TMP, "duktape-src")
    shutil.rmtree(dk_src, ignore_errors=True)
    extract(dk_tar, dk_src)
    soname = "libduktape.so.207"
    realname = f"{soname}.20700"
    run([f"{CROSS_TRIPLET}-gcc", "-O2", "-fPIC", "-shared", "-DDUK_USE_FASTINT",
         f"-Wl,-soname,{soname}", "-o", os.path.join(dk_src, realname),
         os.path.join(dk_src, "src", "duktape.c"), "-lm"], env=env)
    libdir = os.path.join(prefix, "lib")
    incdir = os.path.join(prefix, "include")
    pcdir  = os.path.join(libdir, "pkgconfig")
    for d in (libdir, incdir, pcdir):
        ensure(d)
    shutil.copy2(os.path.join(dk_src, realname), os.path.join(libdir, realname))
    for ln, tgt in ((soname, realname), ("libduktape.so", soname)):
        link = os.path.join(libdir, ln)
        if os.path.lexists(link):
            os.remove(link)
        os.symlink(tgt, link)
    for h in ("duktape.h", "duk_config.h"):
        shutil.copy2(os.path.join(dk_src, "src", h), os.path.join(incdir, h))
    with open(os.path.join(pcdir, "duktape.pc"), "w") as f:
        f.write(textwrap.dedent(f"""\
            prefix=/usr
            libdir=${{prefix}}/lib
            includedir=${{prefix}}/include

            Name: duktape
            Description: Embeddable Javascript engine
            Version: {dv}
            Libs: -L${{libdir}} -lduktape
            Libs.private: -lm
            Cflags: -I${{includedir}}
        """))
    log("polkit: duktape installed", color=GREEN)

    # --- polkit ---
    # polkit's meson.build resolves glib-genmarshal / gdbus-codegen / glib-mkenums
    # through glib-2.0.pc / gio-2.0.pc variables, which point at {target}/usr/bin
    # (same situation as AppStream's glib tools in phase_kde). They are
    # architecture-independent codegen scripts run on THIS container, so stage
    # the host copies for the build and remove the ones added here afterwards.
    _staged_tools = []
    for _tool in ("glib-genmarshal", "gdbus-codegen", "glib-mkenums",
                  "glib-compile-resources", "glib-compile-schemas"):
        _src_tool = f"/usr/bin/{_tool}"
        _dst_tool = os.path.join(prefix, "bin", _tool)
        if os.path.isfile(_src_tool) and not os.path.lexists(_dst_tool):
            ensure(os.path.dirname(_dst_tool))
            shutil.copy2(_src_tool, _dst_tool)
            os.chmod(_dst_tool, 0o755)
            _staged_tools.append(_dst_tool)
    pv = "126"
    pk_tar = os.path.join(src, f"polkit-{pv}.tar.gz")
    download(f"https://github.com/polkit-org/polkit/archive/refs/tags/{pv}.tar.gz", pk_tar)
    pk_src = os.path.join(BUILD_TMP, "polkit-src")
    pk_bd  = os.path.join(BUILD_TMP, "polkit-build")
    shutil.rmtree(pk_src, ignore_errors=True)
    shutil.rmtree(pk_bd, ignore_errors=True)
    extract(pk_tar, pk_src)
    meson_install(pk_src, prefix,
                  extra_args=["-Dsession_tracking=logind", "-Dauthfw=pam",
                              "-Dpolkitd_user=polkitd",
                              "-Dintrospection=false", "-Dgtk_doc=false",
                              "-Dman=false", "-Dexamples=false", "-Dtests=false",
                              "-Dsystemdsystemunitdir=/usr/lib/systemd/system",
                              "-Dlibdir=lib"],
                  env=env, build_dir=pk_bd, cross_file=_meson_cross_file(),
                  pkg_name="polkit", pkg_version=pv)
    for _t in _staged_tools:
        os.remove(_t)

    # The polkitd account, and the rules directories (root:polkitd 0750, as
    # polkit's own meson_post_install.py sets them).
    pk_uid = pk_gid = 106
    for fname, line in (("passwd", f"polkitd:x:{pk_uid}:{pk_gid}:User for polkitd:/:/sbin/nologin\n"),
                        ("group",  f"polkitd:x:{pk_gid}:\n")):
        fpath = os.path.join(target, "etc", fname)
        with open(fpath) as f:
            have = f.read()
        if not any(l.startswith("polkitd:") for l in have.splitlines()):
            with open(fpath, "a") as f:
                f.write(line)
    for rel in ("etc/polkit-1/rules.d", "usr/share/polkit-1/rules.d"):
        d = os.path.join(target, rel)
        ensure(d)
        os.chown(d, 0, pk_gid)
        os.chmod(d, 0o750)
    for rel in ("usr/bin/pkexec", "usr/lib/polkit-1/polkit-agent-helper-1"):
        f = os.path.join(target, rel)
        if os.path.exists(f):
            os.chown(f, 0, 0)
            os.chmod(f, 0o4755)

    # polkit does not auto-authorize a root process that has no login session:
    # the Calamares installer (a root service) asks for kpmcore's helper and
    # polkit waits forever for an authentication agent that can't answer for
    # it (observed 2026-10-26: partition module stuck "Waiting for 1 module"
    # with polkitd up). Root is already fully privileged, so authorize it.
    _rules = os.path.join(target, "usr", "share", "polkit-1", "rules.d")
    ensure(_rules)
    with open(os.path.join(_rules, "49-smechos-root.rules"), "w") as f:
        f.write('polkit.addRule(function(action, subject) {\n'
                '    if (subject.user == "root")\n'
                '        return polkit.Result.YES;\n'
                '});\n')
    os.chmod(os.path.join(_rules, "49-smechos-root.rules"), 0o644)

    # PAM service polkit-agent-helper-1 authenticates non-root users through.
    pam = os.path.join(target, "etc", "pam.d", "polkit-1")
    ensure(os.path.dirname(pam))
    with open(pam, "w") as f:
        f.write("auth     required pam_unix.so\n"
                "account  required pam_unix.so\n"
                "password required pam_unix.so\n"
                "session  required pam_unix.so\n")
    _record_component_manifest(target, "polkit", target, before_snapshot, pkg_version=pv)
    log(f"polkit: {pv} installed", color=GREEN)

def phase_libglvnd(target):
    """Cross-build libglvnd: the vendor-neutral GL/EGL/GLX dispatch libraries
    (libGLdispatch, libGLX, libEGL, libOpenGL, libGL, libGLESv1_CM, libGLESv2)
    that Mesa's glvnd-enabled libraries (libEGL_mesa, libGLX_mesa) plug into.
    Installed with --prefix=/usr and DESTDIR=<target>, so no build-root path
    is baked into its .pc files or binaries."""
    log_phase("libglvnd", f"Build libglvnd {LIBGLVND_VER} (cross: {CROSS_TRIPLET})")
    before_snapshot = _snapshot_tree(target)
    src     = sources(target)
    tarball = os.path.join(src, f"libglvnd-v{LIBGLVND_VER}.tar.gz")
    download(LIBGLVND_URL, tarball)
    bd = os.path.join(BUILD_TMP, "libglvnd")
    shutil.rmtree(bd, ignore_errors=True)
    extract(tarball, bd)          # strips the tarball's top-level directory
    builddir = os.path.join(bd, "build")
    env = active_env(target)
    env["CC"], env["CXX"] = _detect_gcc()  # meson cross file: CC = build machine
    # Same native-meson-process-crash fix as phase_libinput.
    env.pop("LD_LIBRARY_PATH", None)
    env["PATH"] = f"{CROSS_TOOLCHAIN_BIN}:{env.get('PATH', '/usr/local/bin:/usr/bin:/bin')}"
    env["PKG_CONFIG_SYSROOT_DIR"] = target
    run(["meson", "setup", builddir, bd,
         "--prefix=/usr", "--libdir=lib",
         f"--cross-file={_meson_cross_file()}",
         "--buildtype=release",
         "-Dx11=enabled", "-Dglx=enabled", "-Degl=true",
         "-Dgles1=true", "-Dgles2=true", "-Dhgl=false",
         "-Dheaders=true"], env=env)
    run(["ninja", "-C", builddir], env=env)
    install_env = dict(env)
    install_env["DESTDIR"] = target
    run(["ninja", "-C", builddir, "install"], env=install_env)
    _record_component_manifest(target, "libglvnd", target, before_snapshot, pkg_version=LIBGLVND_VER)
    log(f"libglvnd {LIBGLVND_VER} installed", color=GREEN)

def phase_mesa(target):
    log_phase("mesa", f"Compile Mesa {MESA_VER}")
    # Task #72: fail loudly and early if the LLVM/Clang/SPIRV-Translator
    # cross-build prerequisites aren't present, instead of several hundred
    # ninja steps into a real build with a cryptic missing-header error
    # (that's exactly how bugs #28/#29 first surfaced). Point whoever hits
    # this at the actual fix -- run bootstrap_cross_llvm.py once -- rather
    # than a bare file-not-found.
    for _name, _path in (
        ("CROSS_LLVM_CONFIG", CROSS_LLVM_CONFIG),
        ("CROSS_CLANG_SRC_INCLUDE", CROSS_CLANG_SRC_INCLUDE),
        ("CROSS_SPIRV_TRANSLATOR_BUILD/LLVMSPIRVLib.pc",
         os.path.join(CROSS_SPIRV_TRANSLATOR_BUILD, "LLVMSPIRVLib.pc")),
    ):
        if not os.path.exists(_path):
            err(f"{_name} not found at {_path!r}. phase_mesa needs a "
                f"cross-built LLVM/Clang/SPIRV-Translator prerequisite that "
                f"spk-compile.py does not build itself -- run "
                f"bootstrap_cross_llvm.py once (see its own docstring), then "
                f"export SMECHOS_LLVM_WORKDIR / "
                f"SMECHOS_SPIRV_TRANSLATOR_WORKDIR to point at its output "
                f"before retrying.")
    src     = sources(target)
    tarball = os.path.join(src, f"mesa-{MESA_VER}.tar.xz")
    download(MESA_URL, tarball)
    bd = os.path.join(BUILD_TMP, "mesa")
    shutil.rmtree(bd, ignore_errors=True)
    extract(tarball, bd)
    _patch_mesa_c11_threads(bd)
    # _patch_mesa_clc_clang_api / _patch_mesa_ac_llvm_api rewrite Mesa's
    # intel-clc/radeonsi LLVM helper code for Clang/LLVM 22.x's API shape
    # (TextDiagnosticPrinter&, protected TargetOpts, Triple-typed
    # createTargetMachine). Verified directly against real llvmorg-20.1.2
    # headers that LLVM 20 (what Dockerfile.build actually installs -- see
    # its own comment) still has the OLD shape Mesa 24.3.4 already handles
    # unpatched, so applying these patches against LLVM 20 would break the
    # build the other way. Only apply them if the installed toolchain is
    # genuinely >= 22, so this self-corrects if the pinned LLVM version ever
    # changes without anyone remembering to touch this gate.
    #
    # RC4/FNDE: this MUST check CROSS_LLVM_CONFIG specifically, not a bare
    # "llvm-config" lookup -- under cross-compilation, Mesa's clc_helpers.cpp
    # compiles against the CROSS-built LLVM/Clang headers (20.1.2), not
    # whatever version happens to be on the ambient PATH (the container's
    # native LLVM is 22.x). Checking the wrong one here would apply the
    # LLVM-22-targeted patches against LLVM 20 headers -- exactly the
    # breakage this comment already warns about, just triggered by a stale
    # version check instead of a real version mismatch.
    _llvm_major = 0
    try:
        _llvm_ver_out = subprocess.run([CROSS_LLVM_CONFIG, "--version"],
            capture_output=True, text=True, check=True).stdout.strip()
        _llvm_major = int(_llvm_ver_out.split(".")[0])
    except (subprocess.CalledProcessError, FileNotFoundError, ValueError):
        pass
    if _llvm_major >= 22:
        _patch_mesa_clc_clang_api(bd)
        _patch_mesa_ac_llvm_api(bd)
    else:
        log(f"Skipping LLVM-22.x-specific mesa patches (llvm-config reports "
            f"major version {_llvm_major or 'unknown'})", color=YELLOW)
    # Unlike the three call sites above (genuinely still fine at LLVM 20,
    # confirmed against real llvmorg-20.1.2 headers), this one breaks
    # starting at 20 -- CompilerInstance::createDiagnostics(DiagnosticConsumer*)
    # was removed by then. But it is NOT gone yet at 18/19 -- confirmed
    # directly against the real Ubuntu 24.04 libclang-18-dev and
    # libclang-19-dev headers, both still carry the single-arg overload
    # unpatched Mesa 24.3.4 already calls. Applying this patch below that
    # threshold breaks the build the other way (no matching overload for
    # the FileSystem-taking call this patch introduces), so gate it the
    # same as the >=22 patches above rather than applying unconditionally.
    if _llvm_major >= 20:
        _patch_mesa_clc_create_diagnostics(bd)
    else:
        log(f"Skipping LLVM-20+ clc_helpers.cpp createDiagnostics patch "
            f"(llvm-config reports major version {_llvm_major or 'unknown'})",
            color=YELLOW)
    _patch_mesa_loader_wayland_timespec(bd)
    _patch_mesa_kms_dumb_primary(bd)
    # Mesa doesn't depend on anything from target/usr -- it's built early
    # (before Wayland/KDE, which DO need to link against target-installed
    # Qt6/etc.), so the -I{target}/include / -L{target}/lib CFLAGS/LDFLAGS
    # that later phases legitimately need are actively harmful here: Mesa's
    # own intel_clc build tool links against BOTH Mesa's static libs AND
    # host LLVM/libedit shared libraries in the same command, and with
    # -L{target}/lib/x86_64-linux-gnu searched first, the linker resolves
    # glibc itself from there -- RC1's older bundled libc.so, which is
    # missing GLIBC_2.42-versioned termios symbols (cfgetispeed etc.) that
    # the HOST's libedit.so.0 was built against ("undefined reference to
    # cfgetispeed@GLIBC_2.42"). Same root cause as the meson/ninja
    # env fixes above, just showing up in linker flags instead of PATH/
    # LD_LIBRARY_PATH this time. Strip the target -I/-L entirely for Mesa.
    # RC4/FNDE: Mesa now cross-compiles against CROSS_TRIPLET, with radeonsi's
    # llvm-config dependency resolved against CROSS_LLVM_CONFIG (a separately
    # cross-built LLVM 20.1.2 -- see its comment near CROSS_TRIPLET, and
    # _meson_cross_file()'s llvm-config entry). Stripping target -I/-L here
    # matters even more under cross-compilation than it did natively: Mesa's
    # cross-built binaries expect the new cross-glibc ABI, and any
    # not-yet-converted earlier phase's libraries under {target}/usr/lib/
    # {MULTIARCH_TRIPLET} are still built against the OLD (container) glibc
    # identity -- linking against those would mix two incompatible glibc
    # ABIs in one binary, worse than the original host-vs-target mismatch
    # this stripping was first added to avoid.
    mesa_env = dict(active_env(target))
    mesa_env["CC"], mesa_env["CXX"] = _detect_gcc()  # meson cross file: CC = build machine
    # Bug #34 (surfaced only on the Hetzner cloud build, confirmed by
    # directly comparing `llvm-config --includedir` on both hosts):
    # llvm-config bakes its dev-tree SRC_ROOT/OBJ_ROOT as absolute paths
    # at configure time. When CROSS_LLVM_WORKDIR is copied to a different
    # absolute path on another host, those baked paths no longer exist,
    # so llvm-config silently falls back to "installed binary" mode and
    # reports its own parent dir's build-tree include/ instead (self-
    # relocating relative to argv0). That build-tree include/ only has
    # LLVM's *generated* headers (Config/*.h, intrinsics tablegen
    # output) -- confirmed empty of the hand-written source tree
    # (llvm/ADT/ArrayRef.h etc, which clc_helpers.cpp needs). Meson's own
    # dep_llvm resolution (mesa's meson.build, not this script's
    # CXXFLAGS) adds an -isystem for whatever llvm-config reports, so
    # this is invisible on whichever host happens to still match the
    # original build-time path (confirmed: works unmodified on this
    # machine) and silently breaks on any other -- not something fixable
    # by pointing our own env vars at the right place, since meson never
    # asks them. Merging the real source headers directly into the
    # build-tree include/ dir makes it self-contained no matter which
    # mode llvm-config falls into on a given host.
    # llvm/include/llvm/ADT/ArrayRef.h (and siblings) in turn #include
    # "llvm-c/DataTypes.h" etc -- llvm-c/ is a SEPARATE top-level dir
    # under llvm/include/, a sibling of llvm/ itself, not a subdirectory
    # of it. Merging only llvm/include/llvm above left this second,
    # equally hand-written tree still missing. Same fix, same reasoning,
    # just the other sibling.
    for _sub in ("llvm", "llvm-c"):
        _llvm_src_hdr = f"{CROSS_LLVM_WORKDIR}/llvm-project-llvmorg-20.1.2/llvm/include/{_sub}"
        _llvm_build_hdr = os.path.join(CROSS_LLVM_BUILD, "include", _sub)
        if os.path.isdir(_llvm_src_hdr):
            shutil.copytree(_llvm_src_hdr, _llvm_build_hdr, dirs_exist_ok=True)
    log("Merged LLVM source headers (llvm/ + llvm-c/) into cross-build/include "
        "(llvm-config include-dir self-relocation workaround)", color=GREEN)
    # Bug #27: src/util/compress.c failed with "zlib.h: No such file or
    # directory" even though zlib was cross-built into {target}/usr/include
    # back in phase_cross_deps, and genuinely is found via pkg-config
    # (HAVE_ZLIB=1 shows up in the actual compile flags). Root cause: zlib's
    # own .pc file famously ships no Cflags line at all -- confirmed by
    # reading it -- relying entirely on zlib.h already being on the
    # compiler's default search path, which is only true for a native build
    # against the system's own /usr/include. This project doesn't use
    # --sysroot (see Dockerfile.build's own header), so the cross compiler's
    # default search path is crosstool-ng's own sysroot, not {target}. The
    # blanket CFLAGS/LDFLAGS strip above this comment was written to kill a
    # LINKER problem specifically (-L{target}/lib/{MULTIARCH_TRIPLET}
    # resolving glibc itself from the wrong, container-linked copy -- see
    # the comment above) -- a library (-L) concern, not a header (-I) one.
    # A header carries no ABI; only linked .so/.a files do. Keeping -I here
    # while leaving LDFLAGS/library paths stripped fixes the real gap
    # without reopening the real risk this stripping exists to prevent.
    mesa_env["CFLAGS"]   = f"-std=gnu17 -fpermissive -I{target}/usr/include"
    mesa_env["CXXFLAGS"] = (f"-I{target}/usr/include "
                             f"-isystem{CROSS_CLANG_SRC_INCLUDE} "
                             f"-isystem{CROSS_LLVM_BUILD}/tools/clang/include")
    # Bug #33: src/gallium/frontends/va/*.c failed with "va/va.h: No such
    # file or directory". Same header-only bug class as #27 (zlib) above,
    # different cause: libva-dev's own .pc file genuinely has no Cflags
    # either (confirmed: `pkg-config --cflags libva` -> empty), because its
    # header lives at the container's plain /usr/include/va/ -- itself a
    # default compiler search dir for a NATIVE build, but not for this
    # cross compiler. Checked src/gallium/frontends/va/meson.build and
    # targets/va/meson.build first: dep_va is used only for `.version()`
    # (a string the generated driver-name macro embeds) -- grepped the
    # whole gallium/ tree and it's never passed to a `dependencies:` kwarg
    # on any shared_library/executable, so nothing here ever links against
    # libva.so. "A header carries no ABI" holds here too, same as zlib --
    # but adding a bare CFLAGS/CXXFLAGS -I or -isystem for plain
    # /usr/include was tried and reverted: meson inserts env CXXFLAGS
    # BEFORE the per-target -isystem flags mesa's own meson.build adds for
    # dep_llvm/dep_clang's real include dirs, so ANY /usr/include entry in
    # CFLAGS/CXXFLAGS -- -I or -isystem, regardless of position within the
    # string -- still wins the search over those later flags and redirects
    # #include <llvm/Option/Option.h> to the container's native LLVM 18
    # headers instead of the cross-built LLVM 20.1.2 ones, a real
    # macro-arity ABI break ("LLVM_MAKE_OPT_ID passed 14 arguments, but
    # takes just 13"). Copying just the va/ header directory into
    # {target}/usr/include -- already first in the search order, and
    # containing nothing LLVM-related to collide with -- gets the same
    # header-only fix with no risk of shadowing anything else.
    _target_va_include = os.path.join(target, "usr", "include", "va")
    if not os.path.isdir(_target_va_include):
        shutil.copytree("/usr/include/va", _target_va_include)
    # Bug #30: once clc_helpers.cpp's headers all resolved (bugs #28/#29),
    # linking intel_clc failed outright on -lz/-lzstd/-lSPIRV-Tools* --
    # real files, confirmed sitting in plain {target}/usr/lib (NOT the old
    # MULTIARCH_TRIPLET subdir that's actually the risk -- verified via a
    # direct find before touching this). The original LDFLAGS="" here was
    # never "no target libs at all", it was "not the specific multiarch
    # subdir that still holds container-glibc-linked libraries from
    # not-yet-converted phases" (see this function's own long comment
    # above). zlib/zstd/SPIRV-Tools all cross-built clean into the plain
    # path earlier in phase_cross_deps -- same "headers carry no ABI risk,
    # but this one's libraries don't either, because they were built by
    # THIS cross toolchain, not inherited from the container" reasoning,
    # just one step further than the CFLAGS fix above.
    mesa_env["LDFLAGS"]  = f"-L{target}/usr/lib"
    mesa_env["PATH"] = f"{CROSS_TOOLCHAIN_BIN}:{os.path.dirname(CROSS_LLVM_CONFIG)}:{mesa_env.get('PATH', '/usr/local/bin:/usr/bin:/bin')}"
    # SPIRV-LLVM-Translator's .pc file lives at its build dir root (not a
    # lib/pkgconfig subdir -- CMake's default export location for this
    # project), so it needs its own explicit PKG_CONFIG_PATH entry rather
    # than reusing the target/container paths meson_install() already sets.
    mesa_env["PKG_CONFIG_PATH"] = f"{CROSS_SPIRV_TRANSLATOR_BUILD}:{mesa_env.get('PKG_CONFIG_PATH', '')}"
    # Bug #35 (Hetzner cloud build only, same "moved to a different host"
    # bug class as #34 above, different mechanism): unlike llvm-config,
    # a plain .pc file has NO relocation fallback at all -- CMake bakes
    # its `prefix=` line as a literal absolute string at configure time
    # (confirmed: LLVMSPIRVLib.pc's prefix= was still this machine's own
    # /home/smech/... path after being copied to Hetzner), so pkg-config
    # keeps reporting Cflags/Libs rooted at a path that only exists on
    # the ORIGINAL build machine, regardless of CROSS_SPIRV_TRANSLATOR_BUILD
    # pointing at the right place everywhere else. Rewrite it in place
    # whenever it doesn't already match, instead of assuming it's
    # portable just because its directory was transferred correctly.
    _spirv_pc = os.path.join(CROSS_SPIRV_TRANSLATOR_BUILD, "LLVMSPIRVLib.pc")
    if os.path.isfile(_spirv_pc):
        with open(_spirv_pc) as f:
            _spirv_pc_txt = f.read()
        _correct_prefix_line = f"prefix={CROSS_SPIRV_TRANSLATOR_BUILD}"
        if not _spirv_pc_txt.startswith(_correct_prefix_line):
            _spirv_pc_txt = re.sub(r"^prefix=.*$", _correct_prefix_line,
                                    _spirv_pc_txt, count=1, flags=re.MULTILINE)
            with open(_spirv_pc, "w") as f:
                f.write(_spirv_pc_txt)
            log(f"Rewrote stale prefix= in {_spirv_pc} to match this host",
                color=GREEN)
    meson_install(bd, f"{target}/usr",
        cross_file=_meson_cross_file(),
        extra_args=[
            "-Dgallium-drivers=radeonsi,nouveau,iris,crocus,r300,svga,virgl,zink,swrast",
            "-Dvulkan-drivers=amd,intel,virtio",
            "-Dglx=dri", "-Degl=enabled", "-Dgbm=enabled",
            "-Dopengl=true", "-Dgles1=enabled", "-Dgles2=enabled",
            "-Dshared-glapi=enabled",
            "-Dplatforms=x11,wayland",
            # glvnd: enabled (2026-10-30). Mesa builds libEGL_mesa/libGLX_mesa
            # as glvnd vendor libraries and installs its own EGL vendor file
            # (50_mesa.json); the libGL/libEGL/libGLdispatch dispatch libraries
            # come from phase_libglvnd, which must run before this phase.
            # History, bug #31: with glvnd force-enabled and no libglvnd in
            # {target}, meson found the container's libglvnd-dev via
            # pkg-config and failed with "glvnd/libglxabi.h: No such file or
            # directory"; glvnd was disabled as a workaround. That left the
            # image with two GL stacks (this non-glvnd Mesa shadowed by
            # Ubuntu's glvnd set), so the workaround is gone now that
            # libglvnd is cross-built.
            "-Dglvnd=enabled", "-Db_lto=false",
            # Bug #32: src/util/format/u_format_table.c (and others) failed
            # with "unknown type name '__time64_t'" deep in sys/types.h.
            # Root cause: libunwind (an auto-detected "feature" option, only
            # used for optional stack-trace debugging -- meson.build:1995-2000
            # confirms it's not required) was never cross-built, and meson's
            # PKG_CONFIG_PATH here still falls back to the container's native
            # pkgconfig dirs (see active_env()'s own PKG_CONFIG_PATH revert
            # comment). The container's libunwind.pc is unusual among this
            # image's packages: it installs its headers straight into
            # /usr/include/x86_64-linux-gnu (confirmed via `pkg-config --cflags
            # libunwind` -> exactly that path), not a subdirectory under plain
            # /usr/include the way zlib/expat/libelf do -- so pkg-config's
            # usual stripping of /usr/include as a "default dir" doesn't catch
            # it, and that native multiarch -I lands on the CROSS compiler's
            # command line ahead of its own sysroot search order. The result
            # mixes container glibc 2.39 headers with cross glibc 2.41 headers
            # in one translation unit. Same "container-auto-detect" bug class
            # as the glvnd bug (#31) above; SmechOS has no use for Mesa's
            # libunwind stack traces either, so disable the feature outright
            # rather than cross-building a dependency nothing needs.
            "-Dlibunwind=disabled",
            # Our cross-built LLVM is static-only (LLVM_BUILD_LLVM_DYLIB=OFF)
            # -- without this, Meson also probes for a shared libLLVM-20.so
            # that doesn't exist, and that probe's hard error (not a graceful
            # "not found") was enough to fail the whole LLVM dependency
            # resolution, independent of whether the static modules all
            # resolved correctly.
            "-Dshared-llvm=disabled",
            # intel-rt (ray tracing) previously disabled here on the theory
            # that it alone pulled in intel_clc's clang::driver C++ API
            # usage -- that premise was wrong (see the CROSS_LLVM_BUILD
            # comment near CROSS_TRIPLET): intel_clc is needed by Anv/Iris
            # unconditionally, ray tracing or not, and was already being
            # built that way in the native (pre-cross) pipeline all along.
            # With Clang now cross-built alongside LLVM specifically to
            # support intel_clc, there's no remaining reason to disable
            # ray tracing -- left at its default (auto/enabled).
        ],
        env=mesa_env,
        build_dir=os.path.join(BUILD_TMP, "mesa-build"),
        pkg_name="mesa", pkg_version=MESA_VER)
    log(f"Mesa {MESA_VER} installed.", color=GREEN)

def _patch_tar_acl(bd):
    """tar 1.35's src/xattrs.c hand-rolls three private static "at"-variant
    wrappers around libacl (its own comment: "acl-at wrappers, TODO: move to
    gnulib in future?"): acl_delete_def_file_at, acl_get_file_at, and
    acl_set_file_at. Fedora 44's libacl-devel 2.4.0 has since added *real*,
    differently-signed (extra at_flags int) functions of all three exact
    names to the public sys/acl.h -- a genuine name collision with tar's
    private helpers, not a dialect/strictness issue, so no CFLAGS change
    fixes it. (file_has_acl_at is untouched -- it's gnulib-only, never
    existed in libacl's public API, confirmed absent from sys/acl.h.)
    Rename tar's three private symbols out of the way of the now-real
    system functions of the same name.
    """
    path = os.path.join(bd, "src", "xattrs.c")
    with open(path) as f:
        txt = f.read()
    replacements = [
        ("static int acl_delete_def_file_at (int, char const *);",
         "static int tar_acl_delete_def_file_at (int, char const *);"),
        ("#define AT_FUNC_NAME acl_delete_def_file_at",
         "#define AT_FUNC_NAME tar_acl_delete_def_file_at"),
        ("if (acl_delete_def_file_at (chdir_fd, file_name))",
         "if (tar_acl_delete_def_file_at (chdir_fd, file_name))"),
        ("static acl_t acl_get_file_at (int, const char *, acl_type_t);",
         "static acl_t tar_acl_get_file_at (int, const char *, acl_type_t);"),
        ("#define AT_FUNC_NAME acl_get_file_at",
         "#define AT_FUNC_NAME tar_acl_get_file_at"),
        ("if (!(acl = acl_get_file_at (parentfd, file_name, type)))",
         "if (!(acl = tar_acl_get_file_at (parentfd, file_name, type)))"),
        ("static int acl_set_file_at (int, const char *, acl_type_t, acl_t);",
         "static int tar_acl_set_file_at (int, const char *, acl_type_t, acl_t);"),
        ("#define AT_FUNC_NAME acl_set_file_at",
         "#define AT_FUNC_NAME tar_acl_set_file_at"),
        ("if (acl_set_file_at (chdir_fd, file_name, type, acl) == -1)",
         "if (tar_acl_set_file_at (chdir_fd, file_name, type, acl) == -1)"),
    ]
    missing = [old for old, _ in replacements if old not in txt]
    if missing:
        err(f"_patch_tar_acl: expected string(s) not found in xattrs.c "
            f"(tar source changed?): {missing}")
    for old, new in replacements:
        txt = txt.replace(old, new)
    with open(path, "w") as f:
        f.write(txt)
    log("Patched tar/src/xattrs.c: renamed private acl_{delete_def,get,set}_file_at "
        "to avoid colliding with libacl 2.4.0's new functions of the same names.",
        color=GREEN)

def _patch_mesa_c11_threads(bd):
    """Mesa 24.3.4 deliberately keeps HAVE_THRD_CREATE (real glibc C11
    <threads.h>) restricted to Android in meson.build:

        if cc.has_function('thrd_create', prefix: '#include <threads.h>')
          if with_platform_android
            # Current only Android's c11 <threads.h> are verified
            pre_args += '-DHAVE_THRD_CREATE'

    That gate is intentional and correct, not a bug to route around --
    confirmed by trying exactly that first: enabling it broadly makes
    src/util/cnd_monotonic.c fail to compile, because it passes an mtx_t*
    directly to pthread_cond_wait()/pthread_cond_timedwait() (which expect
    pthread_mutex_t*), relying on Mesa's own mtx_t being a bare typedef
    alias of pthread_mutex_t -- true for Mesa's pthread-based shim, NOT
    guaranteed for glibc's real (opaque) C11 mtx_t. Mesa's own codebase
    genuinely isn't audited for that outside Android, so leave
    HAVE_THRD_CREATE/mtx_t/cnd_t/thrd_t alone entirely.

    The ACTUAL, narrower problem: on glibc >= 2.34, <stdlib.h> unconditionally
    pulls in <bits/types/once_flag.h>, which declares once_flag/call_once
    regardless of whether HAVE_THRD_CREATE is set -- so Mesa's own
    once_flag typedef + call_once() declaration (in c11/threads.h) and
    definition (in c11/impl/threads_posix.c) collide with glibc's, even
    though nothing else about C11 threads is being used. glibc's call_once
    is a real, strong exported libc symbol (confirmed via `nm -D libc.so.6`),
    so this needs guards in BOTH the header (declaration) and the impl file
    (definition), not just one -- otherwise a link-time duplicate-symbol
    error replaces the compile-time conflicting-types error. mtx_t/cnd_t/
    thrd_t stay exactly as Mesa's own pthread-based typedefs throughout;
    only the two colliding names are affected, and only when glibc's own
    guard macro proves they're already declared.
    """
    header_path = os.path.join(bd, "src", "c11", "threads.h")
    with open(header_path) as f:
        header = f.read()
    header_old = (
        "typedef pthread_once_t  once_flag;\n"
        "#  define ONCE_FLAG_INIT PTHREAD_ONCE_INIT\n"
    )
    header_new = (
        "#ifndef __once_flag_defined\n"
        "typedef pthread_once_t  once_flag;\n"
        "#  define ONCE_FLAG_INIT PTHREAD_ONCE_INIT\n"
        "#endif\n"
    )
    call_once_old = "void call_once(once_flag *, void (*)(void));\n"
    call_once_new = (
        "#ifndef __once_flag_defined\n"
        "void call_once(once_flag *, void (*)(void));\n"
        "#endif\n"
    )
    if header_old not in header or call_once_old not in header:
        err("_patch_mesa_c11_threads: expected once_flag/call_once "
            "declarations not found in c11/threads.h (mesa source changed?)")
    header = header.replace(header_old, header_new).replace(call_once_old, call_once_new)
    with open(header_path, "w") as f:
        f.write(header)

    impl_path = os.path.join(bd, "src", "c11", "impl", "threads_posix.c")
    with open(impl_path) as f:
        impl = f.read()
    impl_old = (
        "void\n"
        "call_once(once_flag *flag, void (*func)(void))\n"
        "{\n"
        "    pthread_once(flag, func);\n"
        "}\n"
    )
    impl_new = (
        "#ifndef __once_flag_defined\n"
        "void\n"
        "call_once(once_flag *flag, void (*func)(void))\n"
        "{\n"
        "    pthread_once(flag, func);\n"
        "}\n"
        "#endif\n"
    )
    if impl_old not in impl:
        err("_patch_mesa_c11_threads: expected call_once() definition not "
            "found in c11/impl/threads_posix.c (mesa source changed?)")
    with open(impl_path, "w") as f:
        f.write(impl.replace(impl_old, impl_new))
    log("Patched mesa c11/threads.h + threads_posix.c: defer to glibc's "
        "native once_flag/call_once (a real symbol collision on glibc "
        ">= 2.34) without touching mtx_t/cnd_t/thrd_t or HAVE_THRD_CREATE.",
        color=GREEN)

def _patch_mesa_clc_clang_api(bd):
    """src/compiler/clc/clc_helpers.cpp (intel-clc's internal-shader
    compiler, needed by both the Intel Vulkan driver AND iris/OpenGL --
    "-Dintel-rt=disabled" does NOT skip this, it's required regardless)
    already has #if LLVM_VERSION_MAJOR guards for several past Clang/LLVM
    API breaks, but three more calls broke again on LLVM/Clang 22.x, past
    what Mesa 24.3.4 (built against an older LLVM) anticipated:

    1. clang::driver::Driver::GetResourcesPath() was removed entirely (not
       just resignatured -- Mesa's own ">= 20" branch already calls a
       1-arg form that doesn't exist either). Traced what it actually
       computed instead of guessing: clang_path is the real path to the
       loaded libclang shared library (via dladdr), and CLANG_RESOURCE_DIR
       (already a macro Mesa's own "< 20" branch references, currently
       "../lib/clang/22") is a relative suffix joined against that
       library's parent directory -- so compute it directly with
       std::filesystem instead of calling the now-removed API, for every
       LLVM version, replacing both existing branches with one.
    2. CompilerInvocation::TargetOpts changed from a plain public
       TargetOptions value to a protected std::shared_ptr<TargetOptions>
       -- direct member access no longer compiles at all regardless of
       dereferencing, use the existing public getTargetOpts() accessor
       instead (which already dereferences it internally).
    3. Target::createTargetMachine()'s first parameter changed from
       const char* to const llvm::Triple& -- wrap the existing triple
       string in llvm::Triple(...).
    4. TextDiagnosticPrinter's constructor took DiagnosticOptions* before;
       now it takes DiagnosticOptions& -- Mesa's call still does
       &c->getDiagnosticOpts(), taking the address of a function that
       already returns a reference (producing a pointer where a
       reference is now required). Drop the &.

    None of these change what gets computed, only how -- same resource
    path, same target options object, same SPIR-V triple, same
    diagnostics options, just expressed against the current API shape.
    """
    path = os.path.join(bd, "src", "compiler", "clc", "clc_helpers.cpp")
    with open(path) as f:
        txt = f.read()

    diag_opts_old = (
        "   c->createDiagnostics(new clang::TextDiagnosticPrinter(\n"
        "                           diag_log_stream,\n"
        "                           &c->getDiagnosticOpts()));\n"
    )
    diag_opts_new = (
        "   c->createDiagnostics(new clang::TextDiagnosticPrinter(\n"
        "                           diag_log_stream,\n"
        "                           c->getDiagnosticOpts()));\n"
    )

    # A second, separate occurrence of the same DiagnosticOptions*/&
    # mismatch, in a different function -- a DiagnosticsEngine constructed
    # directly via brace-init instead of through CompilerInstance's
    # createDiagnostics() helper. Two distinct problems in this one block:
    # DiagnosticsEngine's own 2nd constructor arg now wants
    # DiagnosticOptions& too (was pointer-accepting before), and the same
    # &c->getDiagnosticOpts() pattern as above is nested inside it.
    diag_engine_old = (
        "   clang::DiagnosticsEngine diag {\n"
        "      new clang::DiagnosticIDs,\n"
        "      new clang::DiagnosticOptions,\n"
        "      new clang::TextDiagnosticPrinter(diag_log_stream,\n"
        "                                       &c->getDiagnosticOpts())\n"
        "   };\n"
    )
    diag_engine_new = (
        "   clang::DiagnosticsEngine diag {\n"
        "      new clang::DiagnosticIDs,\n"
        "      *new clang::DiagnosticOptions,\n"
        "      new clang::TextDiagnosticPrinter(diag_log_stream,\n"
        "                                       c->getDiagnosticOpts())\n"
        "   };\n"
    )

    resource_path_old = (
        "   auto tmp_res_path =\n"
        "#if LLVM_VERSION_MAJOR >= 20\n"
        "      Driver::GetResourcesPath(std::string(clang_path));\n"
        "#else\n"
        "      Driver::GetResourcesPath(std::string(clang_path), CLANG_RESOURCE_DIR);\n"
        "#endif\n"
    )
    resource_path_new = (
        "   auto tmp_res_path =\n"
        "      (fs::path(clang_path).parent_path() / CLANG_RESOURCE_DIR).string();\n"
    )

    target_opts_old = (
        "   c->setTarget(clang::TargetInfo::CreateTargetInfo(\n"
        "                   c->getDiagnostics(), c->getInvocation().TargetOpts));\n"
    )
    target_opts_new = (
        "   c->setTarget(clang::TargetInfo::CreateTargetInfo(\n"
        "                   c->getDiagnostics(), c->getInvocation().getTargetOpts()));\n"
    )

    triple_old = (
        "         auto TM = target->createTargetMachine(\n"
        "            triple, \"\", \"\", {}, std::nullopt, std::nullopt,\n"
    )
    triple_new = (
        "         auto TM = target->createTargetMachine(\n"
        "            llvm::Triple(triple), \"\", \"\", {}, std::nullopt, std::nullopt,\n"
    )

    missing = [name for name, old in [
        ("TextDiagnosticPrinter diag opts arg", diag_opts_old),
        ("DiagnosticsEngine brace-init block", diag_engine_old),
        ("GetResourcesPath block", resource_path_old),
        ("TargetOpts call", target_opts_old),
        ("createTargetMachine triple arg", triple_old),
    ] if old not in txt]
    if missing:
        err(f"_patch_mesa_clc_clang_api: expected string(s) not found in "
            f"clc_helpers.cpp (mesa source changed?): {missing}")

    txt = (txt.replace(diag_opts_old, diag_opts_new)
              .replace(diag_engine_old, diag_engine_new)
              .replace(resource_path_old, resource_path_new)
              .replace(target_opts_old, target_opts_new)
              .replace(triple_old, triple_new))
    with open(path, "w") as f:
        f.write(txt)
    log("Patched mesa clc_helpers.cpp for Clang/LLVM 22.x API changes: "
        "fixed two DiagnosticOptions pointer/reference mismatches "
        "(TextDiagnosticPrinter's arg + DiagnosticsEngine's own brace-init "
        "constructor), removed Driver::GetResourcesPath (computed the "
        "same path directly), switched to the public getTargetOpts() "
        "accessor (the field itself is now protected), wrapped the "
        "SPIR-V triple in llvm::Triple for createTargetMachine.",
        color=GREEN)

def _patch_mesa_clc_create_diagnostics(bd):
    """src/compiler/clc/clc_helpers.cpp's single-arg
    CompilerInstance::createDiagnostics(DiagnosticConsumer*) call was
    removed by LLVM 20 (confirmed directly against real llvmorg-20.1.2
    clang/Frontend/CompilerInstance.h -- the only two overloads left both
    take a llvm::vfs::FileSystem& as their first parameter, one a member
    void-returning form, one a static DiagnosticsEngine-returning form).
    Unlike the three breaks _patch_mesa_clc_clang_api fixes (all still fine
    at LLVM 20, only broken at 22+), this one is broken already at 20 --
    real compile error: "no matching function for call to
    CompilerInstance::createDiagnostics(clang::TextDiagnosticPrinter*)".

    Fix: pass a real filesystem as the new required first argument, via
    llvm::vfs::getRealFileSystem() (dereferenced -- it returns an
    IntrusiveRefCntPtr<FileSystem>), matching the member overload's
    signature. `c` has no VFS of its own configured yet at this point in
    the function (freshly constructed two lines above, no createFileManager
    call in between), so getVirtualFileSystem() would be the wrong thing to
    reach for here -- a fresh real filesystem is what every other LLVM tool
    calling this same overload this early passes.
    """
    path = os.path.join(bd, "src", "compiler", "clc", "clc_helpers.cpp")
    with open(path) as f:
        txt = f.read()
    old = (
        "   c->createDiagnostics(new clang::TextDiagnosticPrinter(\n"
        "                           diag_log_stream,\n"
    )
    new = (
        "   c->createDiagnostics(*llvm::vfs::getRealFileSystem(),\n"
        "                        new clang::TextDiagnosticPrinter(\n"
        "                           diag_log_stream,\n"
    )
    if old not in txt:
        err("_patch_mesa_clc_create_diagnostics: expected createDiagnostics "
            "call not found in clc_helpers.cpp (mesa source changed?)")
    txt = txt.replace(old, new)
    include_old = "#include <clang/Frontend/CompilerInstance.h>\n"
    include_new = (
        "#include <clang/Frontend/CompilerInstance.h>\n"
        "#include <llvm/Support/VirtualFileSystem.h>\n"
    )
    if include_old not in txt:
        err("_patch_mesa_clc_create_diagnostics: expected #include line not "
            "found in clc_helpers.cpp (mesa source changed?)")
    txt = txt.replace(include_old, include_new, 1)
    with open(path, "w") as f:
        f.write(txt)
    log("Patched mesa clc_helpers.cpp: pass a real llvm::vfs::FileSystem to "
        "createDiagnostics() (its single-arg DiagnosticConsumer* overload "
        "was removed by LLVM 20).", color=GREEN)

def _patch_mesa_ac_llvm_api(bd):
    """src/amd/llvm/ac_llvm_helper.cpp (radeonsi's LLVM-based shader
    compiler helper) hits the same class of LLVM 22.x API break as
    clc_helpers.cpp, just a different call: llvm::Module::setTargetTriple()
    used to take a std::string/StringRef, now takes a llvm::Triple
    directly. Mesa's code still converts TM->getTargetTriple() (already a
    Triple) down to a string via .getTriple() before passing it -- drop
    that conversion and pass the Triple straight through.
    """
    path = os.path.join(bd, "src", "amd", "llvm", "ac_llvm_helper.cpp")
    with open(path) as f:
        txt = f.read()
    old = "   unwrap(module)->setTargetTriple(TM->getTargetTriple().getTriple());\n"
    new = "   unwrap(module)->setTargetTriple(TM->getTargetTriple());\n"
    if old not in txt:
        err("_patch_mesa_ac_llvm_api: expected setTargetTriple() call not "
            "found in ac_llvm_helper.cpp (mesa source changed?)")
    with open(path, "w") as f:
        f.write(txt.replace(old, new))
    log("Patched mesa ac_llvm_helper.cpp: pass llvm::Triple directly to "
        "setTargetTriple() instead of converting to std::string first "
        "(LLVM 22.x API change).", color=GREEN)

def _patch_mesa_loader_wayland_timespec(bd):
    """src/loader/loader_wayland_helper.c calls timespec_sub_saturate()
    (declared in util/timespec.h) but never includes that header -- a
    genuine missing #include in Mesa's own source, not an API/environment
    issue. Presumably not exercised in Mesa's usual CI build configuration.
    Confirmed the exact include convention against two other Mesa files
    that use the same function (cnd_monotonic.c, lp_fence.c): both use
    #include "util/timespec.h".
    """
    path = os.path.join(bd, "src", "loader", "loader_wayland_helper.c")
    with open(path) as f:
        txt = f.read()
    old = (
        "#include \"util/perf/cpu_trace.h\"\n"
        "\n"
        "#include \"loader_wayland_helper.h\"\n"
    )
    new = (
        "#include \"util/perf/cpu_trace.h\"\n"
        "#include \"util/timespec.h\"\n"
        "\n"
        "#include \"loader_wayland_helper.h\"\n"
    )
    if old not in txt:
        err("_patch_mesa_loader_wayland_timespec: expected include block "
            "not found in loader_wayland_helper.c (mesa source changed?)")
    with open(path, "w") as f:
        f.write(txt.replace(old, new))
    log("Patched mesa loader_wayland_helper.c: added missing "
        "#include \"util/timespec.h\" for timespec_sub_saturate().",
        color=GREEN)

def _patch_mesa_kms_dumb_primary(bd):
    """Make the software (llvmpipe) scanout winsys work when it is handed a
    render node.

    src/gallium/winsys/sw/kms-dri/kms_dri_sw_winsys.c allocates scanout
    buffers with DRM_IOCTL_MODE_CREATE_DUMB on the fd it was given. The
    kernel refuses that on a render node ("KMS: DRM_IOCTL_MODE_CREATE_DUMB
    failed: Permission denied"), and kwin_wayland hands Mesa the render node
    (/dev/dri/renderD128). Mesa 24.3.4 then carries on with a buffer that
    has no memory behind it, and llvmpipe crashes in util_fill_rect from
    lp_rast_clear_color: kwin_wayland died with SIGSEGV on every boot of a
    virtio-gpu VM, which is a black screen. Reproduced in a VM with a small
    gbm + EGL program: the same calls succeed on /dev/dri/card0.

    The dumb-buffer and PRIME calls now use the device's primary node when
    the given fd is a render node (falling back to the fd itself if the
    primary node can't be opened); get_fd still returns the fd Mesa was given.
    """
    path = os.path.join(bd, "src", "gallium", "winsys", "sw", "kms-dri",
                        "kms_dri_sw_winsys.c")
    with open(path) as f:
        txt = f.read()
    if txt.count("kms_sw->fd") != 8:
        err("_patch_mesa_kms_dumb_primary: expected 8 uses of kms_sw->fd in "
            "kms_dri_sw_winsys.c (mesa source changed?)")
    struct_old = "   int fd;\n   struct list_head bo_list;\n};"
    destroy_old = "kms_destroy_sw_winsys(struct sw_winsys *winsys)\n{\n   FREE(winsys);\n}"
    create_old = "   ws->fd = fd;\n   list_inithead(&ws->bo_list);\n"
    for old in (struct_old, destroy_old, create_old):
        if txt.count(old) != 1:
            err("_patch_mesa_kms_dumb_primary: expected block not found in "
                "kms_dri_sw_winsys.c (mesa source changed?)")
    txt = txt.replace("kms_sw->fd", "kms_sw->dumb_fd")
    txt = txt.replace("return kms_sw->dumb_fd;", "return kms_sw->fd;")
    txt = txt.replace(struct_old,
        "   int fd;\n"
        "   /* fd for dumb buffers and PRIME: the primary node when fd is a render node */\n"
        "   int dumb_fd;\n"
        "   struct list_head bo_list;\n};")
    txt = txt.replace(destroy_old,
        "kms_destroy_sw_winsys(struct sw_winsys *winsys)\n{\n"
        "   struct kms_sw_winsys *kms_sw = kms_sw_winsys(winsys);\n"
        "   if (kms_sw->dumb_fd != kms_sw->fd)\n"
        "      close(kms_sw->dumb_fd);\n"
        "   FREE(winsys);\n}")
    txt = txt.replace(create_old,
        "   ws->fd = fd;\n"
        "   ws->dumb_fd = fd;\n"
        "   if (drmGetNodeTypeFromFd(fd) == DRM_NODE_RENDER) {\n"
        "      /* the kernel refuses CREATE_DUMB on render nodes */\n"
        "      drmDevicePtr dev = NULL;\n"
        "      if (drmGetDevice2(fd, 0, &dev) == 0) {\n"
        "         if (dev->available_nodes & (1 << DRM_NODE_PRIMARY)) {\n"
        "            int pfd = open(dev->nodes[DRM_NODE_PRIMARY], O_RDWR | O_CLOEXEC);\n"
        "            if (pfd >= 0)\n"
        "               ws->dumb_fd = pfd;\n"
        "         }\n"
        "         drmFreeDevice(&dev);\n"
        "      }\n"
        "   }\n"
        "   list_inithead(&ws->bo_list);\n")
    with open(path, "w") as f:
        f.write(txt)
    log("Patched mesa kms_dri_sw_winsys.c: dumb buffers use the primary node "
        "when given a render node.", color=GREEN)

def _patch_kwin_vulkan(bd):
    """Patch kwin Vulkan files for GCC 14 C++23: ResultValue<T> structured bindings not supported.
    Also patches std::erase_if + std::ranges::any_of which fails due to std::ref wrapping in GCC 14.
    VULKAN_HPP_NO_EXCEPTIONS without VULKAN_HPP_EXPECTED → ResultValue<T> with .result/.value fields.
    """
    patches = {
        "src/core/renderdevice.cpp": [
            # erase_if + ranges::any_of: GCC 14 std::ref wrapping rejects implicit conversions
            (
                'std::erase_if(missingExtensions, [&extensionProps](std::string_view required) {\n            return std::ranges::any_of(extensionProps, [required](const auto &ext) {\n                return required == ext.extensionName;\n            });\n        });',
                'missingExtensions.erase(\n            std::remove_if(missingExtensions.begin(), missingExtensions.end(),\n                [&extensionProps](const char *required) {\n                    const std::string_view sv{required};\n                    for (const auto &ext : extensionProps) {\n                        if (sv == std::string_view{ext.extensionName.data()}) return true;\n                    }\n                    return false;\n                }),\n            missingExtensions.end());',
            ),
            # createInstance: structured binding → ResultValue .result/.value
            (
                'auto [result, instance] = context.createInstance(instanceInfo);\n    if (result != vk::Result::eSuccess && !validationLayers.empty()) {\n        // try again without the validation layer\n        validationLayers.clear();\n        instanceInfo.setPEnabledLayerNames(validationLayers);\n        auto [result, instance] = context.createInstance(instanceInfo);\n        if (result == vk::Result::eSuccess) {\n            qCWarning(KWIN_CORE, "Vulkan validation layer is not installed");\n            return std::move(instance);\n        }\n    }\n    return std::move(instance);',
                'auto instanceRV = context.createInstance(instanceInfo);\n    if (instanceRV.result != vk::Result::eSuccess && !validationLayers.empty()) {\n        validationLayers.clear();\n        instanceInfo.setPEnabledLayerNames(validationLayers);\n        auto instanceRV2 = context.createInstance(instanceInfo);\n        if (instanceRV2.result == vk::Result::eSuccess) {\n            qCWarning(KWIN_CORE, "Vulkan validation layer is not installed");\n            return std::move(instanceRV2.value);\n        }\n    }\n    if (instanceRV.result != vk::Result::eSuccess) return vk::raii::Instance{VK_NULL_HANDLE};\n    return std::move(instanceRV.value);',
            ),
            # enumeratePhysicalDevices structured binding
            (
                'const auto [enumerateResult, physicalDevices] = instance.enumeratePhysicalDevices();\n    if (enumerateResult != vk::Result::eSuccess) {\n        qCWarning(KWIN_VULKAN) << "querying vulkan devices failed:" << vk::to_string(enumerateResult);\n        return nullptr;\n    }',
                'auto enumerateRV = instance.enumeratePhysicalDevices();\n    if (enumerateRV.result != vk::Result::eSuccess) {\n        qCWarning(KWIN_VULKAN) << "querying vulkan devices failed:" << vk::to_string(enumerateRV.result);\n        return nullptr;\n    }\n    auto physicalDevices = std::move(enumerateRV.value);',
            ),
            # enumerateDeviceExtensionProperties structured binding
            (
                'const auto [extensionPropResult, extensionProps] = physicalDevice.enumerateDeviceExtensionProperties();\n        if (extensionPropResult != vk::Result::eSuccess) {\n            continue;\n        }',
                'auto extensionPropsRV = physicalDevice.enumerateDeviceExtensionProperties();\n        if (extensionPropsRV.result != vk::Result::eSuccess) {\n            continue;\n        }\n        const auto &extensionProps = extensionPropsRV.value;',
            ),
            # createDevice structured binding
            (
                'auto [result, logicalDevice] = physicalDevice.createDevice(deviceInfo);\n        if (result != vk::Result::eSuccess) {\n            qCWarning(KWIN_VULKAN, "vkCreateDevice for %s failed: %s", deviceName, vk::to_string(vk::Result(result)).c_str());\n            continue;\n        }\n\n        auto ret = std::make_unique<VulkanDevice>(\n            physicalDevice,\n            std::move(logicalDevice),',
                'auto createDeviceRV = physicalDevice.createDevice(deviceInfo);\n        if (createDeviceRV.result != vk::Result::eSuccess) {\n            qCWarning(KWIN_VULKAN, "vkCreateDevice for %s failed: %s", deviceName, vk::to_string(createDeviceRV.result).c_str());\n            continue;\n        }\n\n        auto ret = std::make_unique<VulkanDevice>(\n            physicalDevice,\n            std::move(createDeviceRV.value),',
            ),
        ],
        "src/vulkan/vulkan_device.cpp": [
            # createCommandPool
            (
                'auto [result, cmdPool] = m_logical.createCommandPool(vk::CommandPoolCreateInfo{\n        vk::CommandPoolCreateFlagBits::eResetCommandBuffer,\n        m_queueFamilyIndex,\n    });\n    if (result != vk::Result::eSuccess) {\n        qCCritical(KWIN_VULKAN) << "creating a command pool failed:" << vk::to_string(result);\n        return;\n    }\n    m_commandPool = std::move(cmdPool);',
                'auto cmdPoolRV = m_logical.createCommandPool(vk::CommandPoolCreateInfo{\n        vk::CommandPoolCreateFlagBits::eResetCommandBuffer,\n        m_queueFamilyIndex,\n    });\n    if (cmdPoolRV.result != vk::Result::eSuccess) {\n        qCCritical(KWIN_VULKAN) << "creating a command pool failed:" << vk::to_string(cmdPoolRV.result);\n        return;\n    }\n    m_commandPool = std::move(cmdPoolRV.value);',
            ),
            # createImage (importDmabuf)
            (
                'auto [imageResult, image] = m_logical.createImage(imageInfo);\n    if (imageResult != vk::Result::eSuccess) {\n        qCWarning(KWIN_VULKAN) << "creating vulkan image failed!" << vk::to_string(imageResult);\n        return nullptr;\n    }',
                'auto imageRV = m_logical.createImage(imageInfo);\n    if (imageRV.result != vk::Result::eSuccess) {\n        qCWarning(KWIN_VULKAN) << "creating vulkan image failed!" << vk::to_string(imageRV.result);\n        return nullptr;\n    }\n    auto image = std::move(imageRV.value);',
            ),
            # getMemoryFdPropertiesKHR
            (
                'const auto [memoryFdResult, memoryFdProperties] = m_logical.getMemoryFdPropertiesKHR(vk::ExternalMemoryHandleTypeFlagBits::eDmaBufEXT, duplicatedFds[i].get());\n        if (memoryFdResult != vk::Result::eSuccess) {\n            qCWarning(KWIN_VULKAN) << "failed to get memory fd properties!" << vk::to_string(memoryFdResult);\n            return nullptr;\n        }',
                'auto memFdRV = m_logical.getMemoryFdPropertiesKHR(vk::ExternalMemoryHandleTypeFlagBits::eDmaBufEXT, duplicatedFds[i].get());\n        if (memFdRV.result != vk::Result::eSuccess) {\n            qCWarning(KWIN_VULKAN) << "failed to get memory fd properties!" << vk::to_string(memFdRV.result);\n            return nullptr;\n        }\n        const auto &memoryFdProperties = memFdRV.value;',
            ),
            # allocateMemory (dmabuf)
            (
                'auto [allocateResult, memory] = m_logical.allocateMemory(memoryInfo);\n        if (allocateResult != vk::Result::eSuccess) {\n            qCWarning(KWIN_VULKAN, "\'Allocating\' memory for dmabuf failed: %s", vk::to_string(allocateResult).c_str());\n            return nullptr;\n        }\n\n        bindInfos[i] = vk::BindImageMemoryInfo{image, memory, 0};',
                'auto allocRV = m_logical.allocateMemory(memoryInfo);\n        if (allocRV.result != vk::Result::eSuccess) {\n            qCWarning(KWIN_VULKAN, "\'Allocating\' memory for dmabuf failed: %s", vk::to_string(allocRV.result).c_str());\n            return nullptr;\n        }\n        auto memory = std::move(allocRV.value);\n\n        bindInfos[i] = vk::BindImageMemoryInfo{image, memory, 0};',
            ),
            # allocateCommandBuffers
            (
                'auto [result, buffers] = m_logical.allocateCommandBuffers(vk::CommandBufferAllocateInfo{\n        m_commandPool,\n        vk::CommandBufferLevel::ePrimary,\n        1,\n    });\n    if (result != vk::Result::eSuccess) {\n        qCWarning(KWIN_VULKAN) << "Failed to create a command buffer" << vk::to_string(result);\n        return nullptr;\n    }\n    return std::move(buffers.front());',
                'auto allocCmdRV = m_logical.allocateCommandBuffers(vk::CommandBufferAllocateInfo{\n        m_commandPool,\n        vk::CommandBufferLevel::ePrimary,\n        1,\n    });\n    if (allocCmdRV.result != vk::Result::eSuccess) {\n        qCWarning(KWIN_VULKAN) << "Failed to create a command buffer" << vk::to_string(allocCmdRV.result);\n        return nullptr;\n    }\n    return std::move(allocCmdRV.value.front());',
            ),
            # createSemaphore + importSemaphoreFdKHR (result reused after binding)
            (
                'vk::SemaphoreCreateInfo semaphoreInfo{};\n    auto [result, semaphore] = m_logical.createSemaphore(semaphoreInfo);\n    if (result != vk::Result::eSuccess) {\n        return std::nullopt;\n    }\n    vk::ImportSemaphoreFdInfoKHR importInfo{\n        semaphore,\n        vk::SemaphoreImportFlagBits::eTemporary,\n        vk::ExternalSemaphoreHandleTypeFlagBits::eSyncFd,\n        syncFd.get(),\n    };\n    result = m_logical.importSemaphoreFdKHR(importInfo);\n    if (result != vk::Result::eSuccess) {\n        return std::nullopt;\n    }',
                'vk::SemaphoreCreateInfo semaphoreInfo{};\n    auto semRV = m_logical.createSemaphore(semaphoreInfo);\n    if (semRV.result != vk::Result::eSuccess) {\n        return std::nullopt;\n    }\n    auto semaphore = std::move(semRV.value);\n    vk::ImportSemaphoreFdInfoKHR importInfo{\n        semaphore,\n        vk::SemaphoreImportFlagBits::eTemporary,\n        vk::ExternalSemaphoreHandleTypeFlagBits::eSyncFd,\n        syncFd.get(),\n    };\n    vk::Result importResult = m_logical.importSemaphoreFdKHR(importInfo);\n    if (importResult != vk::Result::eSuccess) {\n        return std::nullopt;\n    }',
            ),
            # createFence
            (
                'auto [fenceResult, fence] = m_logical.createFence(vk::FenceCreateInfo{\n        vk::FenceCreateFlags{},\n        &exportInfo,\n    });\n    if (fenceResult != vk::Result::eSuccess) {\n        return std::nullopt;\n    }',
                'auto fenceRV = m_logical.createFence(vk::FenceCreateInfo{\n        vk::FenceCreateFlags{},\n        &exportInfo,\n    });\n    if (fenceRV.result != vk::Result::eSuccess) {\n        return std::nullopt;\n    }\n    auto fence = std::move(fenceRV.value);',
            ),
            # getFenceFdKHR
            (
                'const auto [fdResult, fd] = m_logical.getFenceFdKHR(vk::FenceGetFdInfoKHR{\n        fence,\n        vk::ExternalFenceHandleTypeFlagBits::eSyncFd,\n    });\n    if (fdResult != vk::Result::eSuccess) {\n        return std::nullopt;\n    }\n    FileDescriptor ret{fd};',
                'auto fdRV = m_logical.getFenceFdKHR(vk::FenceGetFdInfoKHR{\n        fence,\n        vk::ExternalFenceHandleTypeFlagBits::eSyncFd,\n    });\n    if (fdRV.result != vk::Result::eSuccess) {\n        return std::nullopt;\n    }\n    FileDescriptor ret{fdRV.value};',
            ),
            # allocateMemory image overload
            (
                '    if (const auto typeIndex = findMemoryType(requirements.memoryRequirements.memoryTypeBits, memoryProperties)) {\n        auto [result, ret] = m_logical.allocateMemory(vk::MemoryAllocateInfo{\n            requirements.memoryRequirements.size,\n            *typeIndex,\n        });\n        if (result == vk::Result::eSuccess) {\n            return std::move(ret);\n        } else {\n            qCWarning(KWIN_VULKAN) << "Allocating memory for an image failed:" << vk::to_string(result);\n            return nullptr;\n        }\n    } else {\n        qCWarning(KWIN_VULKAN) << "could not find a suitable memory index for an image";\n        return nullptr;\n    }\n}\n\nvk::raii::DeviceMemory VulkanDevice::allocateMemory(const vk::BufferCreateInfo &bufferInfo, vk::MemoryPropertyFlags memoryProperties)\n{\n    const auto requirements = m_logical.getBufferMemoryRequirements(vk::DeviceBufferMemoryRequirements{\n        &bufferInfo,\n    });\n    if (const auto typeIndex = findMemoryType(requirements.memoryRequirements.memoryTypeBits, memoryProperties)) {\n        auto [result, ret] = m_logical.allocateMemory(vk::MemoryAllocateInfo{\n            requirements.memoryRequirements.size,\n            *typeIndex,\n        });\n        if (result == vk::Result::eSuccess) {\n            return std::move(ret);\n        } else {\n            qCWarning(KWIN_VULKAN) << "Allocating memory for a buffer failed:" << vk::to_string(result);\n            return nullptr;\n        }\n    } else {\n        qCWarning(KWIN_VULKAN) << "could not find a suitable memory index for a buffer";\n        return nullptr;\n    }\n}',
                '    if (const auto typeIndex = findMemoryType(requirements.memoryRequirements.memoryTypeBits, memoryProperties)) {\n        auto allocRV = m_logical.allocateMemory(vk::MemoryAllocateInfo{\n            requirements.memoryRequirements.size,\n            *typeIndex,\n        });\n        if (allocRV.result == vk::Result::eSuccess) {\n            return std::move(allocRV.value);\n        } else {\n            qCWarning(KWIN_VULKAN) << "Allocating memory for an image failed:" << vk::to_string(allocRV.result);\n            return nullptr;\n        }\n    } else {\n        qCWarning(KWIN_VULKAN) << "could not find a suitable memory index for an image";\n        return nullptr;\n    }\n}\n\nvk::raii::DeviceMemory VulkanDevice::allocateMemory(const vk::BufferCreateInfo &bufferInfo, vk::MemoryPropertyFlags memoryProperties)\n{\n    const auto requirements = m_logical.getBufferMemoryRequirements(vk::DeviceBufferMemoryRequirements{\n        &bufferInfo,\n    });\n    if (const auto typeIndex = findMemoryType(requirements.memoryRequirements.memoryTypeBits, memoryProperties)) {\n        auto allocRV = m_logical.allocateMemory(vk::MemoryAllocateInfo{\n            requirements.memoryRequirements.size,\n            *typeIndex,\n        });\n        if (allocRV.result == vk::Result::eSuccess) {\n            return std::move(allocRV.value);\n        } else {\n            qCWarning(KWIN_VULKAN) << "Allocating memory for a buffer failed:" << vk::to_string(allocRV.result);\n            return nullptr;\n        }\n    } else {\n        qCWarning(KWIN_VULKAN) << "could not find a suitable memory index for a buffer";\n        return nullptr;\n    }\n}',
            ),
        ],
        "src/vulkan/vulkan_texture.cpp": [
            # createBuffer (download)
            (
                'auto [bufResult, stagingBuffer] = m_device->logicalDevice().createBuffer(bufferInfo);\n    if (bufResult != vk::Result::eSuccess) {\n        return {};\n    }\n    stagingBuffer.bindMemory(stagingMemory, 0);\n\n    auto commandBuffer = m_device->createCommandBuffer();\n    commandBuffer.begin(vk::CommandBufferBeginInfo{vk::CommandBufferUsageFlagBits::eOneTimeSubmit});\n    vk::BufferImageCopy2 copyRegion{',
                'auto stagingBufRV = m_device->logicalDevice().createBuffer(bufferInfo);\n    if (stagingBufRV.result != vk::Result::eSuccess) {\n        return {};\n    }\n    auto stagingBuffer = std::move(stagingBufRV.value);\n    stagingBuffer.bindMemory(stagingMemory, 0);\n\n    auto commandBuffer = m_device->createCommandBuffer();\n    commandBuffer.begin(vk::CommandBufferBeginInfo{vk::CommandBufferUsageFlagBits::eOneTimeSubmit});\n    vk::BufferImageCopy2 copyRegion{',
            ),
            # mapMemory (download)
            (
                '// use mapMemory/unmapMemory (Vulkan 1.0) instead of mapMemory2/unmapMemory2 (Vulkan 1.4)\n    // for compatibility with lavapipe and other drivers that don\'t support 1.4\n    auto [mapResult, dataPtr] = stagingMemory.mapMemory(0, bufferSize);\n    if (mapResult != vk::Result::eSuccess) {\n        return {};\n    }\n\n    std::memcpy(result.bits(), dataPtr, bufferSize);',
                '// use mapMemory/unmapMemory (Vulkan 1.0) instead of mapMemory2/unmapMemory2 (Vulkan 1.4)\n    // for compatibility with lavapipe and other drivers that don\'t support 1.4\n    auto mapRV = stagingMemory.mapMemory(0, bufferSize);\n    if (mapRV.result != vk::Result::eSuccess) {\n        return {};\n    }\n    void *dataPtr = mapRV.value;\n\n    std::memcpy(result.bits(), dataPtr, bufferSize);',
            ),
            # createBuffer + mapMemory (update)
            (
                'auto [result, stagingBuffer] = m_device->logicalDevice().createBuffer(bufferInfo);\n    if (result != vk::Result::eSuccess) {\n        return false;\n    }\n    stagingBuffer.bindMemory(stagingMemory, 0);\n    auto [mapResult, dataPtr] = stagingMemory.mapMemory(0, vk::DeviceSize(img.sizeInBytes()));\n    if (mapResult != vk::Result::eSuccess) {\n        return false;\n    }',
                'auto updateBufRV = m_device->logicalDevice().createBuffer(bufferInfo);\n    if (updateBufRV.result != vk::Result::eSuccess) {\n        return false;\n    }\n    auto stagingBuffer = std::move(updateBufRV.value);\n    stagingBuffer.bindMemory(stagingMemory, 0);\n    auto updateMapRV = stagingMemory.mapMemory(0, vk::DeviceSize(img.sizeInBytes()));\n    if (updateMapRV.result != vk::Result::eSuccess) {\n        return false;\n    }\n    void *dataPtr = updateMapRV.value;',
            ),
            # createImage (allocate)
            (
                'auto [result, image] = device->logicalDevice().createImage(info);\n    if (result != vk::Result::eSuccess) {\n        qCWarning(KWIN_VULKAN) << "creating image failed!" << vk::to_string(result);\n        return nullptr;\n    }\n    image.bindMemory(memory, 0);',
                'auto imageRV = device->logicalDevice().createImage(info);\n    if (imageRV.result != vk::Result::eSuccess) {\n        qCWarning(KWIN_VULKAN) << "creating image failed!" << vk::to_string(imageRV.result);\n        return nullptr;\n    }\n    auto image = std::move(imageRV.value);\n    image.bindMemory(memory, 0);',
            ),
        ],
        "src/vulkan/vulkan_render_time_query.cpp": [
            # getResults structured binding
            (
                'auto [result, timestamps] = m_pool.getResults<uint64_t>(0, 2, 2 * sizeof(uint64_t), sizeof(uint64_t), vk::QueryResultFlagBits::e64 | vk::QueryResultFlagBits::eWait);\n        if (result != vk::Result::eSuccess) {\n            reset();\n            return std::nullopt;\n        }',
                'auto tsRV = m_pool.getResults<uint64_t>(0, 2, 2 * sizeof(uint64_t), sizeof(uint64_t), vk::QueryResultFlagBits::e64 | vk::QueryResultFlagBits::eWait);\n        if (tsRV.result != vk::Result::eSuccess) {\n            reset();\n            return std::nullopt;\n        }\n        const auto &timestamps = tsRV.value;',
            ),
            # createQueryPool
            (
                'auto [result, query] = device->logicalDevice().createQueryPool(vk::QueryPoolCreateInfo{\n        vk::QueryPoolCreateFlags{},\n        vk::QueryType::eTimestamp,\n        2,\n    });\n    if (result != vk::Result::eSuccess) {\n        return nullptr;\n    }\n    buffer.resetQueryPool(query, 0, 2);\n    buffer.writeTimestamp(vk::PipelineStageFlagBits::eTopOfPipe, query, 0);\n    return std::make_unique<VulkanRenderTimeQuery>(device, std::move(query));',
                'auto queryRV = device->logicalDevice().createQueryPool(vk::QueryPoolCreateInfo{\n        vk::QueryPoolCreateFlags{},\n        vk::QueryType::eTimestamp,\n        2,\n    });\n    if (queryRV.result != vk::Result::eSuccess) {\n        return nullptr;\n    }\n    auto query = std::move(queryRV.value);\n    buffer.resetQueryPool(query, 0, 2);\n    buffer.writeTimestamp(vk::PipelineStageFlagBits::eTopOfPipe, query, 0);\n    return std::make_unique<VulkanRenderTimeQuery>(device, std::move(query));',
            ),
        ],
        # PipeWire 1.2+ SyncTimeline API not in PipeWire 1.0.5
        "src/plugins/screencast/screencastbuffer.cpp": [
            (
                '    const void *syncTimelineMeta = spa_buffer_find_meta_data(pwBuffer->buffer, SPA_META_SyncTimeline, sizeof(spa_meta_sync_timeline));',
                '#if PW_CHECK_VERSION(1,2,0)\n    const void *syncTimelineMeta = spa_buffer_find_meta_data(pwBuffer->buffer, SPA_META_SyncTimeline, sizeof(spa_meta_sync_timeline));\n#else\n    const void *syncTimelineMeta = nullptr;\n#endif',
            ),
            (
                '    std::unique_ptr<SyncTimeline> synctimeline;\n    if (syncTimelineMeta) {\n        synctimeline = std::make_unique<SyncTimeline>(backend->drmDevice()->fileDescriptor());\n        const FileDescriptor &syncobjfd = synctimeline->fileDescriptor();\n        if (!syncobjfd.isValid()) {\n            buffer->drop();\n            return nullptr;\n        }\n\n        // Signal the first timeline point, so the very first recording can proceed.\n        synctimeline->signal(0);\n\n        spa_data &acquireData = spaData[attrs->planeCount];\n        acquireData.type = SPA_DATA_SyncObj;\n        acquireData.flags = SPA_DATA_FLAG_READABLE;\n        acquireData.fd = syncobjfd.get();\n\n        spa_data &releaseData = spaData[attrs->planeCount + 1];\n        releaseData.type = SPA_DATA_SyncObj;\n        releaseData.flags = SPA_DATA_FLAG_READABLE;\n        releaseData.fd = syncobjfd.get();\n    }',
                '    std::unique_ptr<SyncTimeline> synctimeline;\n#if PW_CHECK_VERSION(1,2,0)\n    if (syncTimelineMeta) {\n        synctimeline = std::make_unique<SyncTimeline>(backend->drmDevice()->fileDescriptor());\n        const FileDescriptor &syncobjfd = synctimeline->fileDescriptor();\n        if (!syncobjfd.isValid()) {\n            buffer->drop();\n            return nullptr;\n        }\n\n        // Signal the first timeline point, so the very first recording can proceed.\n        synctimeline->signal(0);\n\n        spa_data &acquireData = spaData[attrs->planeCount];\n        acquireData.type = SPA_DATA_SyncObj;\n        acquireData.flags = SPA_DATA_FLAG_READABLE;\n        acquireData.fd = syncobjfd.get();\n\n        spa_data &releaseData = spaData[attrs->planeCount + 1];\n        releaseData.type = SPA_DATA_SyncObj;\n        releaseData.flags = SPA_DATA_FLAG_READABLE;\n        releaseData.fd = syncobjfd.get();\n    }\n#endif',
            ),
        ],
        "src/plugins/screencast/screencaststream.cpp": [
            # Buffer params explicit sync block
            (
                '    // Buffer parameters for explicit sync. It requires two extra blocks to hold acquire and\n    // release syncobjs.\n    if (m_dmabufParams && m_dmabufParams->supportsSyncObj) {\n        spa_pod_builder_push_object(&pod_builder.b, &f, SPA_TYPE_OBJECT_ParamBuffers, SPA_PARAM_Buffers);\n        spa_pod_builder_add(&pod_builder.b,\n                            SPA_PARAM_BUFFERS_buffers, SPA_POD_CHOICE_RANGE_Int(3, 2, 4),\n                            SPA_PARAM_BUFFERS_dataType, SPA_POD_CHOICE_FLAGS_Int(buffertypes),\n                            SPA_PARAM_BUFFERS_blocks, SPA_POD_Int(m_dmabufParams->planeCount + 2), 0);\n        spa_pod_builder_prop(&pod_builder.b, SPA_PARAM_BUFFERS_metaType, SPA_POD_PROP_FLAG_MANDATORY);\n        spa_pod_builder_int(&pod_builder.b, 1 << SPA_META_SyncTimeline);\n        params.append((spa_pod *)spa_pod_builder_pop(&pod_builder.b, &f));\n    }',
                '    // Buffer parameters for explicit sync. It requires two extra blocks to hold acquire and\n    // release syncobjs.\n#if PW_CHECK_VERSION(1,2,0)\n    if (m_dmabufParams && m_dmabufParams->supportsSyncObj) {\n        spa_pod_builder_push_object(&pod_builder.b, &f, SPA_TYPE_OBJECT_ParamBuffers, SPA_PARAM_Buffers);\n        spa_pod_builder_add(&pod_builder.b,\n                            SPA_PARAM_BUFFERS_buffers, SPA_POD_CHOICE_RANGE_Int(3, 2, 4),\n                            SPA_PARAM_BUFFERS_dataType, SPA_POD_CHOICE_FLAGS_Int(buffertypes),\n                            SPA_PARAM_BUFFERS_blocks, SPA_POD_Int(m_dmabufParams->planeCount + 2), 0);\n        spa_pod_builder_prop(&pod_builder.b, SPA_PARAM_BUFFERS_metaType, SPA_POD_PROP_FLAG_MANDATORY);\n        spa_pod_builder_int(&pod_builder.b, 1 << SPA_META_SyncTimeline);\n        params.append((spa_pod *)spa_pod_builder_pop(&pod_builder.b, &f));\n    }\n#endif',
            ),
            # Meta params SyncTimeline block
            (
                '    if (m_dmabufParams && m_dmabufParams->supportsSyncObj) {\n        params.append(\n            (spa_pod *)spa_pod_builder_add_object(&pod_builder.b,\n                                                  SPA_TYPE_OBJECT_ParamMeta, SPA_PARAM_Meta,\n                                                  SPA_PARAM_META_type, SPA_POD_Id(SPA_META_SyncTimeline),\n                                                  SPA_PARAM_META_size, SPA_POD_Int(sizeof(struct spa_meta_sync_timeline))));\n    }',
                '#if PW_CHECK_VERSION(1,2,0)\n    if (m_dmabufParams && m_dmabufParams->supportsSyncObj) {\n        params.append(\n            (spa_pod *)spa_pod_builder_add_object(&pod_builder.b,\n                                                  SPA_TYPE_OBJECT_ParamMeta, SPA_PARAM_Meta,\n                                                  SPA_PARAM_META_type, SPA_POD_Id(SPA_META_SyncTimeline),\n                                                  SPA_PARAM_META_size, SPA_POD_Int(sizeof(struct spa_meta_sync_timeline))));\n    }\n#endif',
            ),
            # dequeueBuffer synctimeline block
            (
                '        auto dmabuf = static_cast<DmaBufScreenCastBuffer *>(pwBuffer->user_data);\n        if (dmabuf && dmabuf->synctimeline) {\n            spa_meta_sync_timeline *synctmeta =\n                static_cast<spa_meta_sync_timeline *>(spa_buffer_find_meta_data(spaBuffer,\n                                                                                SPA_META_SyncTimeline,\n                                                                                sizeof(spa_meta_sync_timeline)));\n            return dmabuf->synctimeline->isMaterialized(synctmeta->release_point);\n        }',
                '#if PW_CHECK_VERSION(1,2,0)\n        auto dmabuf = static_cast<DmaBufScreenCastBuffer *>(pwBuffer->user_data);\n        if (dmabuf && dmabuf->synctimeline) {\n            spa_meta_sync_timeline *synctmeta =\n                static_cast<spa_meta_sync_timeline *>(spa_buffer_find_meta_data(spaBuffer,\n                                                                                SPA_META_SyncTimeline,\n                                                                                sizeof(spa_meta_sync_timeline)));\n            return dmabuf->synctimeline->isMaterialized(synctmeta->release_point);\n        }\n#endif',
            ),
            # render path: synctmeta declaration + dmabuf synctimeline block
            (
                '    spa_meta_sync_timeline *synctmeta = nullptr;\n\n    Region damage;\n    if (effectiveContents & Content::Video) {\n        if (auto memfd = dynamic_cast<MemFdScreenCastBuffer *>(buffer)) {\n            damage = m_source->render(memfd->view.image(), m_damageJournal.accumulate(memfd->m_age, Region::infinite()));\n            bumpBufferAge(memfd);\n        } else if (auto dmabuf = dynamic_cast<DmaBufScreenCastBuffer *>(buffer)) {\n            if (dmabuf->synctimeline) {\n                synctmeta = static_cast<spa_meta_sync_timeline *>(spa_buffer_find_meta_data(spa_buffer,\n                                                                                            SPA_META_SyncTimeline,\n                                                                                            sizeof(spa_meta_sync_timeline)));\n                FileDescriptor syncFileFd = dmabuf->synctimeline->exportSyncFile(synctmeta->release_point);\n                EGLNativeFence fence = EGLNativeFence::importFence(backend->eglDisplayObject(), std::move(syncFileFd));\n                if (fence.waitSync() != EGL_TRUE) {\n                    qCWarning(KWIN_SCREENCAST) << objectName() << "Failed to wait on a fence, recording may be corrupted";\n                }\n            }',
                '#if PW_CHECK_VERSION(1,2,0)\n    spa_meta_sync_timeline *synctmeta = nullptr;\n#endif\n\n    Region damage;\n    if (effectiveContents & Content::Video) {\n        if (auto memfd = dynamic_cast<MemFdScreenCastBuffer *>(buffer)) {\n            damage = m_source->render(memfd->view.image(), m_damageJournal.accumulate(memfd->m_age, Region::infinite()));\n            bumpBufferAge(memfd);\n        } else if (auto dmabuf = dynamic_cast<DmaBufScreenCastBuffer *>(buffer)) {\n#if PW_CHECK_VERSION(1,2,0)\n            if (dmabuf->synctimeline) {\n                synctmeta = static_cast<spa_meta_sync_timeline *>(spa_buffer_find_meta_data(spa_buffer,\n                                                                                            SPA_META_SyncTimeline,\n                                                                                            sizeof(spa_meta_sync_timeline)));\n                FileDescriptor syncFileFd = dmabuf->synctimeline->exportSyncFile(synctmeta->release_point);\n                EGLNativeFence fence = EGLNativeFence::importFence(backend->eglDisplayObject(), std::move(syncFileFd));\n                if (fence.waitSync() != EGL_TRUE) {\n                    qCWarning(KWIN_SCREENCAST) << objectName() << "Failed to wait on a fence, recording may be corrupted";\n                }\n            }\n#endif',
            ),
            # DmaBuf sync path if(synctmeta) block
            (
                '    if (spa_data[0].type == SPA_DATA_DmaBuf) {\n        if (synctmeta) {\n            EGLNativeFence fence(backend->eglDisplayObject());\n\n            synctmeta->acquire_point = synctmeta->release_point + 1;\n            synctmeta->release_point = synctmeta->acquire_point + 1;\n\n            auto dmabuf = static_cast<DmaBufScreenCastBuffer *>(buffer);\n            dmabuf->synctimeline->moveInto(synctmeta->acquire_point, fence.takeFileDescriptor());\n        } else {\n            // Implicit sync is broken on Nvidia and with llvmpipe\n            if (context->glPlatform()->isNvidia() || context->isSoftwareRenderer()) {\n                glFinish();\n            } else {\n                glFlush();\n            }\n        }\n    }',
                '    if (spa_data[0].type == SPA_DATA_DmaBuf) {\n#if PW_CHECK_VERSION(1,2,0)\n        if (synctmeta) {\n            EGLNativeFence fence(backend->eglDisplayObject());\n\n            synctmeta->acquire_point = synctmeta->release_point + 1;\n            synctmeta->release_point = synctmeta->acquire_point + 1;\n\n            auto dmabuf = static_cast<DmaBufScreenCastBuffer *>(buffer);\n            dmabuf->synctimeline->moveInto(synctmeta->acquire_point, fence.takeFileDescriptor());\n        } else {\n#endif\n            // Implicit sync is broken on Nvidia and with llvmpipe\n            if (context->glPlatform()->isNvidia() || context->isSoftwareRenderer()) {\n                glFinish();\n            } else {\n                glFlush();\n            }\n#if PW_CHECK_VERSION(1,2,0)\n        }\n#endif\n    }',
            ),
        ],
    }
    # Fix PipeWire 1.0.5 system header: spa/pod/dynamic.h mixes positional and designated
    # initializers which is illegal in C++23 (GCC 14 -std=gnu++23 rejects it)
    _fix_spa_dynamic_header()
    # Fix systemd _sd-common.h: __STDC_VERSION__ used without defined() guard,
    # rejected by GCC 14 -Werror=undef when included from C++ code
    _fix_sd_common_header()
    for rel_path, subs in patches.items():
        fpath = os.path.join(bd, rel_path)
        if not os.path.exists(fpath):
            continue
        with open(fpath) as f:
            txt = f.read()
        for old, new in subs:
            if old in txt:
                txt = txt.replace(old, new)
        with open(fpath, "w") as f:
            f.write(txt)

def _fix_sd_common_header():
    """Fix systemd _sd-common.h: __STDC_VERSION__ used without defined() guard,
    rejected by GCC 14 -Werror=undef when included from C++ translation units."""
    hdr = "/mnt/smechos_build_root/usr/include/systemd/_sd-common.h"
    if not os.path.exists(hdr):
        return
    with open(hdr) as f:
        txt = f.read()
    old = "#  if __STDC_VERSION__ >= 199901L && !defined(__cplusplus)"
    new = "#  if defined(__STDC_VERSION__) && __STDC_VERSION__ >= 199901L && !defined(__cplusplus)"
    if old in txt:
        with open(hdr, "w") as f:
            f.write(txt.replace(old, new))

def _fix_spa_dynamic_header():
    """Fix PipeWire 1.0.5 spa/pod/dynamic.h: mixed positional/designated initializer
    rejected by GCC 14 with -std=gnu++23. Idempotent (only patches if not already patched)."""
    hdr = "/usr/include/spa-0.2/spa/pod/dynamic.h"
    if not os.path.exists(hdr):
        return
    with open(hdr) as f:
        txt = f.read()
    old = '\t\tSPA_VERSION_POD_BUILDER_CALLBACKS,\n\t\t.overflow = spa_pod_dynamic_builder_overflow'
    new = '\t\t.version = SPA_VERSION_POD_BUILDER_CALLBACKS,\n\t\t.overflow = spa_pod_dynamic_builder_overflow'
    if old in txt:
        with open(hdr, "w") as f:
            f.write(txt.replace(old, new))

def _patch_syntax_highlighting(bd):
    """Fix fish.xml: variable-length lookbehind rejected by PCRE2 at index validation time."""
    fpath = os.path.join(bd, "data/syntax/fish.xml")
    if not os.path.exists(fpath):
        return
    with open(fpath) as f:
        txt = f.read()
    old = '        <RegExpr String="(?&lt;=^|/[\'&quot;]?)&amp;simple_command;&amp;is_end_of_simple_cmd;" lookAhead="1" context="CommandPartCommand"/>'
    new = '        <RegExpr String="&amp;simple_command;&amp;is_end_of_simple_cmd;" lookAhead="1" context="CommandPartCommand"/>'
    if old in txt:
        with open(fpath, "w") as f:
            f.write(txt.replace(old, new))

def _patch_plasma_workspace(bd):
    """Patch plasma-workspace CMakeLists.txt: Qt6Location/Positioning not built, make optional."""
    cmake = os.path.join(bd, "CMakeLists.txt")
    if not os.path.exists(cmake):
        return
    with open(cmake) as f:
        txt = f.read()
    old = 'find_package(Qt6 ${QT_MIN_VERSION} CONFIG REQUIRED COMPONENTS\n                    Concurrent DBus Location Network Positioning Quick QuickWidgets\n                    ShaderTools Sql Svg Widgets)'
    new = 'find_package(Qt6 ${QT_MIN_VERSION} CONFIG REQUIRED COMPONENTS\n                    Concurrent DBus Network Quick QuickWidgets\n                    ShaderTools Sql Svg Widgets)\nfind_package(Qt6 ${QT_MIN_VERSION} CONFIG OPTIONAL_COMPONENTS Location Positioning)'
    if old in txt:
        with open(cmake, "w") as f:
            f.write(txt.replace(old, new))

def _patch_xdg_desktop_portal_kde(bd):
    """xdg-desktop-portal-kde's top-level CMakeLists.txt does
    add_subdirectory(autotests) with no BUILD_TESTING guard, so
    -DBUILD_TESTING=OFF does not stop it configuring tests that link
    Qt::Test -- which nothing else in the project find_package()s. Also
    drops the print portal (no CUPS support in our qtbase) and lowers the
    libpipewire-0.3 version floor to match what ubuntu:24.04 actually ships.
    """
    cmake = os.path.join(bd, "CMakeLists.txt")
    if not os.path.exists(cmake):
        return
    with open(cmake) as f:
        txt = f.read()
    old = "add_subdirectory(autotests)"
    new = "if(BUILD_TESTING)\n  add_subdirectory(autotests)\nendif()"
    if old in txt:
        with open(cmake, "w") as f:
            f.write(txt.replace(old, new))
    # print.cpp includes QtPrintSupport/private/qcups_p.h -- a Qt private
    # header only generated when qtbase's own PrintSupport module was
    # built with CUPS available. Our qtbase was built during phase_qt_deps,
    # long before cups (only added to the container for print-manager,
    # much later in the package list) ever existed here, so the header
    # was never generated -- not a bug in this package, a real gap
    # upstream in ours. Rebuilding qtbase now to pick up CUPS would cost
    # another full Qt6 pass (~70+ minutes) for one non-essential portal
    # (print-dialog integration for sandboxed/Flatpak apps, not core
    # desktop function) -- drop the print portal instead. Contained to
    # exactly 3 files: source list, one include + one member in
    # desktopportal.{h,cpp}.
    src_cmake = os.path.join(bd, "src", "CMakeLists.txt")
    if os.path.exists(src_cmake):
        with open(src_cmake) as f:
            s = f.read()
        s = s.replace("    print.cpp\n", "")
        s = s.replace("    print.h\n", "")
        with open(src_cmake, "w") as f:
            f.write(s)
    # Removing print.cpp from the sources list alone isn't enough: CMake's
    # AUTOMOC scans every header under the source dir for Q_OBJECT
    # regardless of whether its .cpp is actually compiled, so print.h's
    # PrintPortal class still got moc'd into mocs_compilation.cpp -- with
    # print.cpp excluded, that generated qt_static_metacall() referenced
    # PrintPortal::Print()/PreparePrint() with no implementation anywhere,
    # failing the final link with "undefined reference". Delete both files
    # outright so AUTOMOC never sees the class at all.
    for fname in ("print.cpp", "print.h"):
        fpath = os.path.join(bd, "src", fname)
        if os.path.exists(fpath):
            os.remove(fpath)
    dp_h = os.path.join(bd, "src", "desktopportal.h")
    if os.path.exists(dp_h):
        with open(dp_h) as f:
            h = f.read()
        h = h.replace("class PrintPortal;\n", "")
        h = h.replace("    PrintPortal *const m_print;\n", "")
        with open(dp_h, "w") as f:
            f.write(h)
    dp_cpp = os.path.join(bd, "src", "desktopportal.cpp")
    if os.path.exists(dp_cpp):
        with open(dp_cpp) as f:
            c = f.read()
        c = c.replace('#include "print.h"\n', "")
        c = c.replace(", m_print(new PrintPortal(this))", "")
        with open(dp_cpp, "w") as f:
            f.write(c)
    # pkg_check_modules(PipeWire REQUIRED IMPORTED_TARGET libpipewire-0.3>=1.0.9)
    # is unconditional (no feature flag) -- ubuntu:24.04's libpipewire-0.3-dev
    # is 1.0.5 (confirmed via pkg-config --modversion), one 1.0.x patch
    # release short. Same "defensive floor, not a real API requirement"
    # read as spectacle's OpenCV 4.7 pin just below: this screencast portal
    # only uses PipeWire's long-stable stream/node API (via KPipeWire, not
    # directly), nothing specific to a 1.0.9 patch bump -- lower the floor
    # to match what's actually available.
    with open(cmake) as f:
        txt = f.read()
    old_pw = "pkg_check_modules(PipeWire REQUIRED IMPORTED_TARGET libpipewire-0.3>=1.0.9)"
    new_pw = "pkg_check_modules(PipeWire REQUIRED IMPORTED_TARGET libpipewire-0.3>=1.0.5)"
    if old_pw in txt:
        with open(cmake, "w") as f:
            f.write(txt.replace(old_pw, new_pw))

def _patch_spectacle_opencv(bd):
    """spectacle's CMakeLists.txt hard-requires OpenCV >= 4.7, but
    ubuntu:24.04's libopencv-dev is 4.6.0 -- one point release short.
    Its actual OpenCV usage (ImagePlatformKWin.cpp: cv::Rect, cv::resize,
    cv::INTER_AREA/INTER_LANCZOS4 for screenshot DPI downscaling) is
    trivial core/imgproc API stable since OpenCV 2.x/3.x, nothing specific
    to 4.7 -- the version pin reads as a defensive "whatever we tested
    against" floor, not a real technical requirement, so lowering it to
    match what's actually available is safe here.
    """
    cmake = os.path.join(bd, "CMakeLists.txt")
    if not os.path.exists(cmake):
        return
    with open(cmake) as f:
        txt = f.read()
    old = "find_package(OpenCV 4.7 REQUIRED core imgproc)"
    new = "find_package(OpenCV 4.6 REQUIRED core imgproc)"
    if old in txt:
        with open(cmake, "w") as f:
            f.write(txt.replace(old, new))

def _patch_appstream_native_version(bd_src):
    """AppStream's own data/meson.build, when cross-building, does
    dependency('appstream', version: '>=' + as_version, native: true) --
    i.e. it needs a NATIVE (build-machine-arch) AppStream already
    installed, purely to run `appstreamcli news-to-metainfo` on its own
    NEWS file at build time. as_version == meson.project_version(), so
    this always demands an exact-or-newer native match of whatever
    version we're currently building (1.0.4) -- a bootstrap problem this
    container can never satisfy from apt (ubuntu:24.04 ships 1.0.2).
    Confirmed the actual feature used (the news-to-metainfo subcommand)
    already exists and works fine in apt's native 1.0.2 (`appstreamcli
    news-to-metainfo --help` succeeds) -- same "defensive self-version
    floor, not a real requirement" read as spectacle's OpenCV pin above,
    just self-referential instead of a real external dependency.
    """
    meson_build = os.path.join(bd_src, "data", "meson.build")
    if not os.path.exists(meson_build):
        return
    with open(meson_build) as f:
        txt = f.read()
    old = "dependency('appstream', version: '>=' + as_version, native: true,"
    new = "dependency('appstream', version: '>=1.0.2', native: true,"
    if old in txt:
        with open(meson_build, "w") as f:
            f.write(txt.replace(old, new))

def _patch_prison_zxing(bd):
    """prison's own CMakeLists.txt probes ZXing with
    foreach(ver 3.0 2.0 1.4.0): find_package(ZXing ${ver} CONFIG QUIET) --
    written assuming a normal search-based environment where each loop
    iteration can freshly re-discover the package. Our target's real
    installed ZXing is 2.2.1, so the FIRST iteration (3.0, major-version
    mismatch) genuinely fails -- but CMake's find_package Config mode
    resets the user-supplied ZXing_DIR cache variable (set via prison's own
    pkg_extra, -DZXing_DIR=.../cmake/ZXing, since this cross build has no
    CMAKE_LIBRARY_ARCHITECTURE and so never searches that multiarch-nested
    path on its own) to ZXing_DIR-NOTFOUND on that first failed version
    check. The cache reset persists for the REST of the same configure run,
    so the second iteration (2.0, which 2.2.1 genuinely satisfies) never
    gets to reuse that _DIR value and fails too, for an unrelated reason
    (confirmed directly: CMakeCache.txt shows ZXing_DIR-NOTFOUND after a
    standalone repro). Replacing the loop with a single direct call for the
    version we actually have sidesteps the whole interaction.
    """
    cmake = os.path.join(bd, "CMakeLists.txt")
    if not os.path.exists(cmake):
        return
    with open(cmake) as f:
        txt = f.read()
    old = ("foreach(ver 3.0 2.0 1.4.0)\n"
           "        find_package(ZXing ${ver} CONFIG QUIET)\n"
           "        if (TARGET ZXing::ZXing)\n"
           "            break()\n"
           "        endif()\n"
           "    endforeach()")
    new = "find_package(ZXing 2.0 CONFIG QUIET)"
    if old in txt:
        with open(cmake, "w") as f:
            f.write(txt.replace(old, new))

def _patch_kdeplasma_addons_corrosion(bd):
    """kdeplasma-addons' top-level CMakeLists.txt does an unconditional
    find_package(Corrosion REQUIRED) -- Corrosion (corrosion-rs) is a CMake
    package for building/linking Rust crates into a CMake project. The ONLY
    consumer anywhere in this tarball is kdeds/kameleon/qmk/kameleon-qmk-helper
    (confirmed via grep -rl corrosion_import_crate), a niche kded helper for
    QMK-firmware keyboard RGB LED accent coloring -- not core desktop
    functionality. Same root cause as union's Rust CSS parser gap: this
    pipeline has no cross-compiled Rust toolchain for the custom
    x86_64-smechos-linux-gnu glibc target. Dropping the REQUIRED keyword and
    neutralizing the one add_subdirectory() that actually calls Corrosion's
    CMake functions lets the rest of kdeplasma-addons (dict/kdeds/profiles/
    applets/runners/wallpapers/kwin/plasmacalendarplugins) build normally;
    the kameleon kded module itself (LED backend selection, non-Rust) still
    builds, just without its QMK-specific submodule. Known feature gap, not
    a build blocker -- same tracking posture as the union CSS plugin.
    """
    cmake = os.path.join(bd, "CMakeLists.txt")
    if os.path.exists(cmake):
        with open(cmake) as f:
            txt = f.read()
        old = "find_package(Corrosion REQUIRED)"
        new = "find_package(Corrosion QUIET)"
        if old in txt:
            with open(cmake, "w") as f:
                f.write(txt.replace(old, new))
    kameleon_cmake = os.path.join(bd, "kdeds", "kameleon", "CMakeLists.txt")
    if os.path.exists(kameleon_cmake):
        with open(kameleon_cmake) as f:
            txt = f.read()
        old = "add_subdirectory(qmk/kameleon-qmk-helper)"
        new = "# add_subdirectory(qmk/kameleon-qmk-helper)  # disabled: needs Corrosion/Rust, no cross Rust toolchain in this pipeline"
        if old in txt:
            with open(kameleon_cmake, "w") as f:
                f.write(txt.replace(old, new))

# plasma-login-manager (PLM / "plasmalogin") ships through this same
# _kde_pkg() machinery as of RC4's cross-toolchain pivot -- previously it
# was never built by any phase here at all (sourced out-of-band for every
# image tested earlier this session, per phase_plasma_configure's own
# docstring), which is exactly the gap that left a freshly cross-compiled
# build root with no display manager at all: neither plasmalogin nor SDDM
# (SDDM has never been built from source anywhere in this pipeline either)
# existed in the rootfs, so phase_plasma_configure's own fallback logic had
# nothing to fall back TO. These three patches are carried over verbatim
# from the Fedora SRPM already vetted and used for every prior out-of-band
# PLM build this project has shipped (see /home/smech/smechos-work/plm/ --
# not referenced by path here, embedded instead, so this phase has no
# out-of-band dependency at all once committed):
#   - 170.patch (real upstream MR !170): fixes a genuine Plasma 6.7.3
#     regression where VirtualTerminal seized the outgoing VT's VT_PROCESS
#     registration and acknowledged the switch before logind had actually
#     paused that session's devices (DRM master, input) -- the incoming
#     compositor then found the DRM device still busy and gave up on a
#     text console. Directly relevant to this project's own history of
#     DRM-master/black-screen bugs (SABI.md), not just a generic bugfix.
#   - plasmalogin-environment_file.patch: adds
#     EnvironmentFile=-/etc/sysconfig/plasmalogin to the shipped
#     plasmalogin.service.in (optional -- the leading "-" means systemd
#     doesn't care if the file is absent).
#   - plasmalogin-rpmostree-tmpfiles-hack.patch: adds a tmpfiles.d `Z` line
#     recursively fixing STATE_DIR ownership (fedora-kde/SIG#87 workaround,
#     harmless on a non-ostree system like this one, kept for parity with
#     the already-vetted build).
_PLM_PATCH_170 = r"""diff --git a/src/common/VirtualTerminal.cpp b/src/common/VirtualTerminal.cpp
index 8522128c..9d593f57 100644
--- a/src/common/VirtualTerminal.cpp
+++ b/src/common/VirtualTerminal.cpp
@@ -38,6 +38,15 @@ namespace VirtualTerminal
 {
 const char *defaultVtPath = "/dev/tty0";

+// How long to wait for a requested VT switch before concluding the outgoing
+// VT's registered owner will never acknowledge the release. A healthy owner
+// (logind) acknowledges within milliseconds; a wedged one — zombie, stopped,
+// or ignoring the signal — previously left VT_WAITACTIVE hung for ~30 seconds.
+// A fully-gone owner needs no guard: the kernel completes that switch itself.
+// Generous so a slow-but-live owner under load is not mistaken for a wedged one.
+static const int VT_SWITCH_TIMEOUT_MSEC = 5000;
+static const int VT_SWITCH_POLL_INTERVAL_MSEC = 10;
+
 QString path(int vt)
 {
     return QStringLiteral("/dev/tty%1").arg(vt);
@@ -110,14 +119,6 @@ static void fixVtMode(int fd, bool vt_auto)
         ok = false;
     }

-    // The previous VT_PROCESS owner (logind for Wayland greeters)
-    // can clear its VT mode mid-switch, leaving VT_WAITACTIVE hung.
-    // Take over so the relsig handshake completes locally.
-    if (getmodeReply.mode == VT_PROCESS) {
-        ok = handleVtSwitches(fd);
-        modeFixed = true;
-    }
-
     if (getmodeReply.mode != VT_AUTO) {
         goto out;
     }
@@ -199,6 +200,49 @@ int setUpNewVt()
     return vt;
 }

+// Outcome of a bounded VT-switch attempt. The three cases are kept distinct so
+// the caller only runs destructive remediation for a switch that was genuinely
+// requested but never completed — never for a request that failed outright or a
+// console whose state could not be read.
+enum class VtSwitchResult {
+    Completed, // the target VT became active within the bounded wait
+    RequestFailed, // VT_ACTIVATE errored, or the active-VT state was unreadable
+    TimedOut, // requested successfully, but never became active in time
+};
+
+// Requests a switch to vt and polls the active VT until it matches, the bounded
+// wait expires, or the state read fails. Polling replaces a blocking
+// VT_WAITACTIVE because this runs both in the helper child between fork and
+// exec and on the daemon's main thread, where the process-wide SIGALRM needed
+// to interrupt a blocking wait is not safe to install. fd may be any console fd.
+static VtSwitchResult activateVt(int fd, int vt)
+{
+    do {
+        errno = 0;
+
+        if (ioctl(fd, VT_ACTIVATE, vt) < 0 && errno != EINTR) {
+            qWarning("Couldn't initiate jump to VT %d: %s", vt, strerror(errno));
+            return VtSwitchResult::RequestFailed;
+        }
+    } while (errno == EINTR);
+
+    // Bounded by construction: at most TIMEOUT/INTERVAL iterations.
+    for (int waitedMsec = 0; waitedMsec < VT_SWITCH_TIMEOUT_MSEC; waitedMsec += VT_SWITCH_POLL_INTERVAL_MSEC) {
+        int active = getVtActive(fd);
+        if (active == vt) {
+            return VtSwitchResult::Completed;
+        }
+        // A failed state read cannot make progress and would only spam the log
+        // once per interval. Report it as a failed request, not a timeout, so no
+        // remediation runs against an unreadable console.
+        if (active < 0) {
+            return VtSwitchResult::RequestFailed;
+        }
+        usleep(VT_SWITCH_POLL_INTERVAL_MSEC * 1000);
+    }
+    return getVtActive(fd) == vt ? VtSwitchResult::Completed : VtSwitchResult::TimedOut;
+}
+
 void jumpToVt(int vt, bool vt_auto)
 {
     qDebug() << "Jumping to VT" << vt;
@@ -241,23 +285,50 @@ void jumpToVt(int vt, bool vt_auto)
         handleVtSwitches(fd);
     }

-    do {
-        errno = 0;
+    // A healthy previous owner — logind, acting for the outgoing session —
+    // acknowledges the VT release within milliseconds, and only after pausing
+    // the session's devices (DRM master dropped, input revoked). Waiting for
+    // the switch, and intervening only on a genuine timeout, preserves that
+    // ordering; taking over the outgoing VT up front (the previous approach)
+    // acknowledged the release before that cleanup ran, leaving the incoming
+    // compositor unable to acquire the DRM device (the Plasma 6.7.3 logout
+    // regression).
+    VtSwitchResult result = activateVt(fd, vt);
+    if (result == VtSwitchResult::TimedOut) {
+        qWarning("Switch to VT %d did not complete within %d ms", vt, VT_SWITCH_TIMEOUT_MSEC);
+    }

-        if (ioctl(fd, VT_ACTIVATE, vt) < 0) {
-            if (errno == EINTR) {
-                continue;
+    // Remediation is scoped to the session-helper path (vt_auto == false),
+    // where the ~30s boot hang lives and which runs in a forked child. The
+    // daemon call sites pass vt_auto == true: the kernel switches those
+    // automatically, and their outgoing session must survive a user switch —
+    // its VT registration is not ours to clear.
+    if (!vt_auto && result == VtSwitchResult::TimedOut) {
+        // Only clear the outgoing VT if the switch is still incomplete AND the
+        // VT still has an owner that never released it. An owner that
+        // acknowledged after the last poll keeps its registration, so its
+        // device-release handshake is not skipped.
+        vt_mode outgoingMode{};
+        if (getVtActive(activeVtFd) != vt && ioctl(activeVtFd, VT_GETMODE, &outgoingMode) == 0 && outgoingMode.mode == VT_PROCESS) {
+            qWarning("The outgoing VT's owner never released it; clearing the stale registration and retrying");
+
+            // Match logind's vt_restore in full: a VT left in VT_AUTO while
+            // still in KD_GRAPHICS cannot be switched away from, so restore
+            // KD_TEXT as well.
+            if (ioctl(activeVtFd, KDSETMODE, KD_TEXT) < 0) {
+                qWarning("Failed to restore text mode on the outgoing VT: %s", strerror(errno));
+            }
+            vt_mode autoModeRequest{};
+            autoModeRequest.mode = VT_AUTO;
+            if (ioctl(activeVtFd, VT_SETMODE, &autoModeRequest) < 0) {
+                qWarning("Failed to clear stale VT mode: %s", strerror(errno));
             }

-            qWarning("Couldn't initiate jump to VT %d: %s", vt, strerror(errno));
-            break;
-        }
-
-        if (ioctl(fd, VT_WAITACTIVE, vt) < 0 && errno != EINTR) {
-            qWarning("Couldn't finalize jump to VT %d: %s", vt, strerror(errno));
+            if (activateVt(fd, vt) != VtSwitchResult::Completed) {
+                qCritical("Switch to VT %d still incomplete after clearing the stale owner registration", vt);
+            }
         }
-
-    } while (errno == EINTR);
+    }
     close(activeVtFd);
     if (vtFd != -1) {
         close(vtFd);
"""

_PLM_PATCH_ENV_FILE = r"""diff -ur a/services/plasmalogin.service.in b/services/plasmalogin.service.in
--- a/services/plasmalogin.service.in	2026-05-14 15:05:14.221923999 -0400
+++ b/services/plasmalogin.service.in	2026-05-14 15:05:37.843115826 -0400
@@ -10,6 +10,7 @@
 [Service]
 ExecStartPre=-udevadm settle --timeout=10
 ExecStart=@CMAKE_INSTALL_FULL_BINDIR@/plasmalogin
+EnvironmentFile=-/etc/sysconfig/plasmalogin
 Restart=always

 [Install]
"""

_PLM_PATCH_TMPFILES = r"""diff --git a/services/plasmalogin-tmpfiles.conf.in b/services/plasmalogin-tmpfiles.conf.in
index 8cfd6b8..91bf536 100644
--- a/services/plasmalogin-tmpfiles.conf.in
+++ b/services/plasmalogin-tmpfiles.conf.in
@@ -1,5 +1,7 @@
 # Home dir of the plasmalogin user, also contains state.conf
 d	${STATE_DIR}	0750	plasmalogin	plasmalogin
+# Workaround for https://pagure.io/fedora-kde/SIG/issue/87
+Z	${STATE_DIR}	-	plasmalogin	plasmalogin
 # This contains X11 auth files passed to Xorg and the greeter
 d	${RUNTIME_DIR}	0711	root	root
 # Sockets for IPC
"""

def _patch_plasma_login_manager(bd):
    patch_bin = shutil.which("patch", path="/usr/local/bin:/usr/bin:/bin") or "patch"
    tmp_170 = os.path.join(BUILD_TMP, "plm-170.patch")
    with open(tmp_170, "w") as f:
        f.write(_PLM_PATCH_170)
    result = run(["patch", "-p1", "--forward", "-i", tmp_170], cwd=bd, check=False)
    if result.returncode != 0:
        # Confirmed directly against plasma-login-manager 6.8.1 (not 6.7.3,
        # the version the Fedora spec/patch set was built against): upstream
        # already removed the buggy unconditional
        # "if (getmodeReply.mode == VT_PROCESS) { ok = handleVtSwitches(fd); ..."
        # takeover block this patch's hunk #2 targets for removal -- there is
        # nothing left to remove. --forward's own "already applied" detection
        # didn't catch this cleanly because the other three hunks needed fuzz
        # (upstream's surrounding code shifted too), which throws off its
        # per-hunk reverse-match check -- so this reports as hunk #2 FAILED
        # rather than a clean skip, even though it is the same "nothing to
        # do" case --forward exists to handle. Verified directly (not
        # assumed) by reading the actual post-patch source: hunks #1/#3/#4
        # (the new bounded-wait mechanism) applied for real, and the stale
        # block hunk #2 would have removed is confirmed absent already.
        vt_cpp = os.path.join(bd, "src", "common", "VirtualTerminal.cpp")
        with open(vt_cpp) as f:
            vt_txt = f.read()
        stale_block = "if (getmodeReply.mode == VT_PROCESS) {\n        ok = handleVtSwitches(fd);"
        if stale_block in vt_txt:
            err("plasma-login-manager: 170.patch failed and the block it "
                "targets for removal is still present in "
                "src/common/VirtualTerminal.cpp -- a real conflict against "
                "this source tarball, not the known already-upstream case. "
                "Needs investigation, not a blind retry.")
        log("plasma-login-manager: 170.patch's hunk #2 (removing the old "
            "unconditional VT_PROCESS takeover) reported FAILED, but that "
            "block is confirmed already absent from this release -- the "
            "fix it exists to make is already upstream here. The patch's "
            "other hunks (the new bounded VT-switch wait) applied for "
            "real. Not treated as a build failure.", color=YELLOW)
        rej = vt_cpp + ".rej"
        if os.path.exists(rej):
            os.remove(rej)
    else:
        log("plasma-login-manager: applied 170.patch (VT-switch bounded wait)", color=GREEN)
    for label, content in (
        ("environment_file.patch (sysconfig EnvironmentFile)", _PLM_PATCH_ENV_FILE),
        ("rpmostree-tmpfiles-hack.patch (STATE_DIR ownership)", _PLM_PATCH_TMPFILES),
    ):
        tmp_patch = os.path.join(BUILD_TMP, "plm-" + label.split(" ")[0])
        with open(tmp_patch, "w") as f:
            f.write(content)
        # --forward: a hunk already matching the target state is skipped
        # rather than treated as a hard failure. Kept hard-required (no
        # try/except here) for these two: unlike 170.patch above, both add
        # genuinely new functionality with no reason to already exist
        # upstream -- a failure here means something real changed and needs
        # a real look, not a known-benign case to paper over.
        run(["patch", "-p1", "--forward", "-i", tmp_patch], cwd=bd)
        log(f"plasma-login-manager: applied {label}", color=GREEN)

def _kde_pkg(name, version, base_url, target, env, profile="smechos-plasma-live"):
    stamp = f"kde-pkg-{name}"
    if _phase_done(profile, stamp):
        log(f"kde/{name} already built — skipping", color=YELLOW)
        return
    src     = sources(target)
    fname   = f"{name}-{version}.tar.xz"
    tarball = os.path.join(src, fname)
    download(f"{base_url}/{fname}", tarball)
    bd      = os.path.join(BUILD_TMP, f"kde-{name}")
    bd_build = os.path.join(BUILD_TMP, f"kde-{name}-build")
    shutil.rmtree(bd,       ignore_errors=True)
    shutil.rmtree(bd_build, ignore_errors=True)
    extract(tarball, bd)
    # GCC 14 + Vulkan-HPP NO_EXCEPTIONS patches: std::expected structured bindings not supported
    _native_kateindexer_bin = None
    _native_qtwaylandscanner_bin = None
    if name == "kwin":
        _patch_kwin_vulkan(bd)
        _native_qtwaylandscanner_bin = _build_native_qtwaylandscanner_kde(bd, target)
    if name == "plasma-workspace":
        _patch_plasma_workspace(bd)
    if name == "syntax-highlighting":
        _patch_syntax_highlighting(bd)
        _native_kateindexer_bin = _build_native_katehighlightingindexer(bd, target)
    if name == "xdg-desktop-portal-kde":
        _patch_xdg_desktop_portal_kde(bd)
    if name == "spectacle":
        _patch_spectacle_opencv(bd)
    if name == "prison":
        _patch_prison_zxing(bd)
    if name == "kdeplasma-addons":
        _patch_kdeplasma_addons_corrosion(bd)
    if name == "plasma-login-manager":
        _patch_plasma_login_manager(bd)
    # Per-package extra cmake args for packages with optional/missing system deps
    pkg_extra = {
        # WITH_ZXING flipped ON: spectacle's main binary unconditionally
        # target_link_libraries(KF6::PrisonScanner) -- not gateable, no
        # feature flag on spectacle's side -- so prison must provide it.
        # libzxing-dev (Ubuntu universe, real ZXingConfig.cmake) makes
        # find_package(ZXing CONFIG) succeed; target rootfs gets the real
        # runtime .so copied in the same way as libical/libhunspell/etc.
        "prison":            ["-DWITH_ZXING=ON",
                              f"-DZXing_DIR={target}/usr/lib/cmake/ZXing"],
        # union's default CSS theme-input plugin (BUILD_INPUT_CSS=ON) hard-
        # requires find_package(cxx-rust-cssparser) -- a Rust crate wrapped
        # via cxx-qt/corrosion. This pipeline has no cross-compiled Rust
        # toolchain for the x86_64-smechos-linux-gnu target (a custom glibc
        # built via crosstool-ng, not one of Rust's prebuilt std targets --
        # standing one up means building Rust's std from source against this
        # sysroot, a separate project of its own, not a build-error fix).
        # BUILD_INPUT_PLASMASVG (the legacy theme format) already defaults
        # OFF too, so disabling CSS here means Union builds and
        # plasma-workspace links against it fine, but ships with no active
        # theme-input plugin -- known runtime/visual gap (Plasma 6's default
        # styling may not render correctly), not a build blocker. Tracked as
        # follow-up, same as kpipewire/krdp/kde-gtk-config above.
        "union":             ["-DBUILD_INPUT_CSS=OFF"],
        "plasma-workspace":  ["-DWITH_X11=OFF"],
        "breeze":            ["-DBUILD_QT5=OFF"],
        "plasma-integration":["-DBUILD_QT5=OFF"],      # Qt5 not installed; Qt6-only build
        "oxygen":            ["-DBUILD_QT5=OFF"],      # legacy window-deco theme; both BUILD_QT5/BUILD_QT6 default ON
        # kquickimageeditor's cv::stackBlur (its only real OpenCV call) was
        # only added to OpenCV in 4.7, genuinely absent from ubuntu:24.04's
        # 4.6.0 -- unlike spectacle's OpenCV usage (cv::Rect/resize, stable
        # since ancient versions), this one is a real version gap, not just
        # a defensive floor. WITH_OPENCV is a real cmake_dependent_option
        # (defaults ON on Linux) with a full non-OpenCV stackblur.cpp
        # fallback already in the source -- use that instead of building a
        # newer OpenCV from source just for this one optional blur effect.
        "kquickimageeditor": ["-DWITH_OPENCV=OFF"],
        # Cross-built by extra-cross-deps; without this, find_package(OpenCV)
        # falls through to the build container's own OpenCVConfig.cmake.
        "spectacle":         [f"-DOpenCV_DIR={target}/usr/lib/cmake/opencv4"],
        "plasma-desktop":    ["-DWITH_KACCOUNTS=OFF",
                              "-DBUILD_KCMS_JOYSTICK=OFF",
                              "-DBUILD_KCM_MOUSE_X11=OFF",
                              "-DBUILD_KCM_TOUCHPAD_X11=OFF",
                              "-DBUILD_KCM_KEYBOARD_X11=OFF"],
        # libical/icalss.h unconditionally #includes Berkeley DB's db.h
        # (icalbdbset.h, no WITH_BDB-style guard); db.h itself does
        # `#if DB_DBM_HSEARCH != 0` without ever defining that macro.
        # Harmless on a normal system because headers reached via -isystem
        # suppress warnings by default -- but db.h gets here via the
        # catch-all -I{target}/usr/include (not -isystem, since it's not a
        # dedicated per-dependency entry), and kcalendarcore's own
        # CMakeLists enables -Werror=undef project-wide, turning that into a
        # hard "evaluates to 0" build failure. Nothing in kcalendarcore
        # calls any BDB function -- defining the macro is the standard way
        # db.h itself expects a caller that isn't building BDB's own
        # hsearch compat shim to spell this, same effect a real -isystem
        # placement would have had for free.
        "kcalendarcore":     ["-DCMAKE_CXX_FLAGS=-DDB_DBM_HSEARCH=0"],
        # kpty's own FindUTEMPTER.cmake refuses to guess under cross-
        # compiling and explicitly tells you to set this (its error message
        # names the exact variable) -- UTEMPTER_FOUND is an optional
        # feature gate (utmp registration for pty sessions, used by
        # who/w), not a hard requirement, so disabling it outright is the
        # upstream-sanctioned path rather than cross-building libutempter.
        "kpty":              ["-DCMAKE_DISABLE_FIND_PACKAGE_UTEMPTER=ON"],
        # Skip syntax-highlighting's own ExternalProject_Add native-tool
        # sub-build entirely (see _build_native_katehighlightingindexer):
        # that nested cmake/ninja invocation runs AS A SUBPROCESS of this
        # package's own outer `ninja -C cross_bd` call, inheriting
        # build_env's filtered LD_LIBRARY_PATH farm -- which exists so
        # TARGET binaries invoked mid-build (meinproc6 etc) can find their
        # own cross-built Qt, but here poisons a genuinely NATIVE host tool
        # (qtpaths, called via ECMQueryQt.cmake) with the target's
        # incompatible-ABI libQt6Core.so, which isn't blocklisted since
        # other packages' build-time tools DO legitimately need target Qt.
        # Pre-building the native tool once, outside that poisoned ninja
        # env, and pointing KATEHIGHLIGHTINGINDEXER_EXECUTABLE straight at
        # it takes the already-upstream-supported "prebuilt tool" branch
        # in src/indexer/CMakeLists.txt, skipping the nested build (and its
        # poisoned env) entirely.
        "syntax-highlighting": ([f"-DKATEHIGHLIGHTINGINDEXER_EXECUTABLE={_native_kateindexer_bin}"]
                                 if _native_kateindexer_bin else []),
        "kwin": ([f"-DQTWAYLANDSCANNER_KDE_EXECUTABLE={_native_qtwaylandscanner_bin}"]
                 if _native_qtwaylandscanner_bin else []),
        # find_package(FreeRDP/WinPR/FreeRDP-Server 3.1 REQUIRED) are CMake
        # Config-mode finds that never search {prefix}/lib/{arch}/cmake/
        # (see the long comment above the matching header-copy stamp,
        # right before this `plasma` list) -- the files live there anyway
        # (their own baked relative-path math requires it), so hint
        # find_package() straight at each one's directory, same technique
        # as "prison"'s ZXing_DIR above.
        "krdp": [f"-DFreeRDP_DIR={target}/usr/lib/cmake/FreeRDP3",
                 f"-DWinPR_DIR={target}/usr/lib/cmake/WinPR3",
                 f"-DFreeRDP-Server_DIR={target}/usr/lib/cmake/FreeRDP-Server3"],
        # Matches the Fedora SRPM's own %conf exactly (plasma-login-manager.spec):
        # PAM_OS_CONFIGURATION=fedora selects upstream's own Fedora-flavored PAM
        # templates (data/pam/fedora/plasmalogin*) -- phase_plasma_configure's
        # PAM-patching logic downstream of this build was already written and
        # verified against exactly that template set (see its own docstring),
        # so this must stay "fedora" even though the rest of this rootfs is
        # Debian/Ubuntu ABI -- switching to data/pam/debian/plasmalogin here
        # would silently invalidate all of that already-verified patch logic.
        "plasma-login-manager": ["-DPAM_OS_CONFIGURATION:STRING=fedora",
                                  "-DSESSION_COMMAND:PATH=/etc/X11/xinit/Xsession",
                                  "-DWAYLAND_SESSION_COMMAND:PATH=/etc/plasmalogin/wayland-session"],
    }
    cmake_install(bd, f"{target}/usr",
        extra_args=[f"-DCMAKE_PREFIX_PATH={target}/usr",
                    "-DBUILD_TESTING=OFF", "-DBUILD_QCH=OFF",
                    "-DBUILD_PYTHON_BINDINGS=OFF"] + pkg_extra.get(name, []),
        env=env,
        build_dir=bd_build,
        pkg_name=name, pkg_version=version, cross=True)
    _mark_done(profile, stamp)
    log(f"{name} {version} done.", color=GREEN)

def _patch_wayland_scanner_cross(srcdir):
    """wayland's own src/meson.build hard-requires an EXTERNAL native
    wayland-scanner (matching meson.project_version() exactly, via pkg-
    config) whenever meson.is_cross_build() is true, rather than using the
    wayland-scanner it just built as part of this same build (that branch
    is only taken when NOT cross-building). Since phase_wayland always
    passes a cross-file -- even though this migration is same-arch, not a
    real cross-arch build (see _meson_cross_file()'s docstring) --
    is_cross_build() reads true regardless, forcing the external-dependency
    path unconditionally.

    The project's own meson.build already draws exactly the distinction
    needed one scope up (meson.can_run_host_binaries(), lines ~75-80, gating
    whether the just-built scanner gets registered as an override) -- this
    patch just extends that same, already-present reasoning to the one
    remaining branch that didn't have it. Confirmed real, not hypothetical:
    building against the container's actual native wayland-scanner (1.25.0,
    found via a native-machine pkg-config lookup our cross env can't cleanly
    sysroot-scope without also breaking the host/target lookup -- see
    phase_wayland's PKG_CONFIG_SYSROOT_DIR comment) resolved its reported
    "wayland_scanner" pkgconfig variable through the SAME sysroot prefix
    meant for target dependencies, pointing at a target/usr/bin/
    wayland-scanner that was never installed there (nothing ever would be --
    it's a container-side build tool, not a target deliverable).
    """
    path = os.path.join(srcdir, "src", "meson.build")
    with open(path) as f:
        txt = f.read()
    old = "if meson.is_cross_build() or not get_option('scanner')"
    new = "if (meson.is_cross_build() and not meson.can_run_host_binaries()) or not get_option('scanner')"
    if old not in txt:
        err("_patch_wayland_scanner_cross: expected wayland-scanner "
            "cross-build condition not found in src/meson.build (wayland "
            "source changed?)")
    with open(path, "w") as f:
        f.write(txt.replace(old, new))
    log("Patched wayland/src/meson.build: use the just-built wayland-scanner "
        "for this same build instead of requiring an external native one, "
        "when host binaries can run directly (true for this same-arch "
        "migration).", color=GREEN)

def phase_wayland(target):
    """Build Wayland using the RC4/FNDE cross-toolchain via a Meson
    cross-file (see _meson_cross_file()). First meson-based phase
    converted -- wayland-scanner itself still needs to run at *build* time
    (it's invoked by later phases to generate protocol headers), which
    works here precisely because target binaries execute directly on this
    host (same-architecture migration, not a real cross-arch case)."""
    log_phase("wayland", f"Build wayland {WAYLAND_VER} (cross: {CROSS_TRIPLET})")
    before_snapshot = _snapshot_tree(target)
    src     = sources(target)
    tarball = os.path.join(src, f"wayland-{WAYLAND_VER}.tar.gz")
    download(WAYLAND_URL, tarball)
    bd = os.path.join(BUILD_TMP, "wayland")
    shutil.rmtree(bd, ignore_errors=True)
    extract(tarball, bd)
    # gitlab archive nests under wayland-<ver>/
    inner = os.path.join(bd, f"wayland-{WAYLAND_VER}")
    srcdir = inner if os.path.isdir(inner) else bd
    _patch_wayland_scanner_cross(srcdir)
    builddir = os.path.join(bd, "build")
    env = os.environ.copy()
    env["PATH"] = f"{CROSS_TOOLCHAIN_BIN}:{env.get('PATH', '/usr/local/bin:/usr/bin:/bin')}"
    # Real bug, not a hypothetical: this previously pointed at the bare
    # container paths (/usr/lib/{MULTIARCH_TRIPLET}/pkgconfig, no {target}
    # prefix at all), so meson's dependency('libffi') lookup never reached
    # phase_cross_deps' actual cross-built libffi.pc -- confirmed directly,
    # libwayland's src/connection.c (wl_closure's libffi-based marshalling)
    # failed with a bare "ffi.h: No such file or directory" compile error.
    # PKG_CONFIG_SYSROOT_DIR matters here for the same reason it does in
    # _cross_deps_env()/_qt6_cross_env(): every cross-deps .pc file was
    # configured with --prefix=/usr (the real deploy path), so pkg-config
    # needs the sysroot prefix to resolve those paths back under {target}.
    prefix = f"{target}/usr"
    env["PKG_CONFIG_PATH"] = f"{prefix}/lib/pkgconfig:{prefix}/share/pkgconfig"
    env["PKG_CONFIG_SYSROOT_DIR"] = target
    run(["meson", "setup", builddir, srcdir,
         f"--prefix={target}/usr",
         f"--cross-file={_meson_cross_file()}",
         "--buildtype=release",
         "-Ddocumentation=false",
         "-Dtests=false"], env=env)
    run(["ninja", "-C", builddir], env=env)
    run(["ninja", "-C", builddir, "install"], env=env)
    result = subprocess.run(["wayland-scanner", "--version"], capture_output=True, text=True)
    _record_component_manifest(target, "wayland", target, before_snapshot, pkg_version=WAYLAND_VER)
    log(f"wayland-scanner: {result.stderr.strip() or result.stdout.strip()}", color=GREEN)

def phase_wayland_protocols(target):
    log_phase("wayland-protocols", f"Build wayland-protocols {WAYLAND_PROTO_VER} (cross: {CROSS_TRIPLET})")
    before_snapshot = _snapshot_tree(target)
    src     = sources(target)
    tarball = os.path.join(src, f"wayland-protocols-{WAYLAND_PROTO_VER}.tar.gz")
    download(WAYLAND_PROTO_URL, tarball)
    bd = os.path.join(BUILD_TMP, "wayland-protocols")
    shutil.rmtree(bd, ignore_errors=True)
    extract(tarball, bd)
    inner = os.path.join(bd, f"wayland-protocols-{WAYLAND_PROTO_VER}")
    srcdir = inner if os.path.isdir(inner) else bd
    builddir = os.path.join(bd, "build")
    env = active_env(target)
    env["CC"], env["CXX"] = _detect_gcc()  # meson cross file: CC = build machine
    # Real crash, not hypothetical: active_env()'s own LD_LIBRARY_PATH
    # points at {target}/usr/lib/{MULTIARCH_TRIPLET}, which is exactly
    # where _bootstrap_glibc_runtime now puts the cross-toolchain's real
    # glibc 2.41 (see SABI.md section 1's 2026-10-16 update). meson itself
    # runs NATIVELY here (it's the host's own python3, not a cross-built
    # binary) -- inheriting that path crashes meson's own process with a
    # segfault inside ld-linux-x86-64.so.2 (confirmed via dmesg) the moment
    # its dynamic loader resolves a 2.41 libc.so.6 for a process built
    # against the container's 2.39. meson_install() already strips this
    # exact variable for exactly this reason (see its own comment); this
    # phase hand-rolls its own meson/ninja run() calls instead of going
    # through that helper, so it needs the same fix applied directly.
    env.pop("LD_LIBRARY_PATH", None)
    env["PATH"] = f"{CROSS_TOOLCHAIN_BIN}:{env.get('PATH', '/usr/local/bin:/usr/bin:/bin')}"
    extra = f"{target}/usr/lib/{MULTIARCH_TRIPLET}/pkgconfig:{target}/usr/lib/pkgconfig:{target}/usr/share/pkgconfig"
    env["PKG_CONFIG_PATH"] = extra + ":" + env.get("PKG_CONFIG_PATH", "")
    # Without this, any .pc file found above still reports its unprefixed
    # --prefix=/usr Cflags/Libs paths (e.g. "-I/usr/include/foo") -- the
    # compiler would then look on the CONTAINER's own /usr/include, not
    # {target}/usr/include, silently resolving the wrong (wrong-glibc)
    # headers/libs for anything that happens to exist in both places. Same
    # bug class, same fix, as phase_wayland's own PKG_CONFIG_SYSROOT_DIR
    # (see its comment) -- just hadn't been triggered yet here.
    env["PKG_CONFIG_SYSROOT_DIR"] = target
    run(["meson", "setup", builddir, srcdir,
         f"--prefix={target}/usr",
         f"--cross-file={_meson_cross_file()}",
         "--buildtype=release",
         # wayland-protocols' default `tests=true` compiles a throwaway
         # test-build binary for every single protocol (700+ build steps,
         # confirmed directly -- most of this phase's real build time with
         # tests left on) purely to sanity-check the generated headers
         # compile; this phase ships the protocol XML/headers themselves,
         # not those test binaries, so there's nothing to lose by skipping
         # them.
         "-Dtests=false"], env=env)
    run(["ninja", "-C", builddir], env=env)
    run(["ninja", "-C", builddir, "install"], env=env)
    _record_component_manifest(target, "wayland-protocols", target, before_snapshot, pkg_version=WAYLAND_PROTO_VER)
    log(f"wayland-protocols {WAYLAND_PROTO_VER} installed", color=GREEN)

def phase_libinput(target):
    log_phase("libinput", f"Build libinput {LIBINPUT_VER} (cross: {CROSS_TRIPLET})")
    before_snapshot = _snapshot_tree(target)
    src     = sources(target)
    tarball = os.path.join(src, f"libinput-{LIBINPUT_VER}.tar.gz")
    download(LIBINPUT_URL, tarball)
    bd = os.path.join(BUILD_TMP, "libinput")
    shutil.rmtree(bd, ignore_errors=True)
    extract(tarball, bd)
    inner = os.path.join(bd, f"libinput-{LIBINPUT_VER}")
    srcdir = inner if os.path.isdir(inner) else bd
    builddir = os.path.join(bd, "build")
    env = active_env(target)
    env["CC"], env["CXX"] = _detect_gcc()  # meson cross file: CC = build machine
    # Same native-meson-process-crash fix as phase_wayland_protocols --
    # see its own comment for the full explanation (confirmed via dmesg:
    # meson segfaults inside ld-linux-x86-64.so.2 when active_env()'s
    # LD_LIBRARY_PATH hands its own native process the target's glibc 2.41).
    env.pop("LD_LIBRARY_PATH", None)
    env["PATH"] = f"{CROSS_TOOLCHAIN_BIN}:{env.get('PATH', '/usr/local/bin:/usr/bin:/bin')}"
    # active_env()'s own PKG_CONFIG_PATH already puts {target}/usr's
    # pkgconfig dirs first, but without SYSROOT_DIR any .pc file found
    # there still reports its unprefixed --prefix=/usr Cflags/Libs paths --
    # same bug class as phase_wayland/phase_wayland_protocols (see their
    # comments), just hadn't been triggered yet here.
    env["PKG_CONFIG_SYSROOT_DIR"] = target
    run(["meson", "setup", builddir, srcdir,
         f"--prefix={target}/usr",
         f"--cross-file={_meson_cross_file()}",
         "--buildtype=release",
         "-Ddocumentation=false",
         "-Dtests=false",
         "-Dlibwacom=false",
         "-Ddebug-gui=false"], env=env)
    run(["ninja", "-C", builddir], env=env)
    run(["ninja", "-C", builddir, "install"], env=env)
    _record_component_manifest(target, "libinput", target, before_snapshot, pkg_version=LIBINPUT_VER)
    log(f"libinput {LIBINPUT_VER} installed", color=GREEN)

def phase_libeis(target):
    log_phase("libeis", f"Build libeis {LIBEIS_VER} (remote input emulation for kwin) (cross: {CROSS_TRIPLET})")
    before_snapshot = _snapshot_tree(target)
    src     = sources(target)
    tarball = os.path.join(src, f"libeis-{LIBEIS_VER}.tar.xz")
    download(LIBEIS_URL, tarball)
    bd = os.path.join(BUILD_TMP, "libeis")
    shutil.rmtree(bd, ignore_errors=True)
    extract(tarball, bd)
    inner = os.path.join(bd, f"libeis-{LIBEIS_VER}")
    srcdir = inner if os.path.isdir(inner) else bd
    builddir = os.path.join(bd, "build")
    env = active_env(target)
    env["CC"], env["CXX"] = _detect_gcc()  # meson cross file: CC = build machine
    # Same native-meson-process-crash fix as phase_wayland_protocols/
    # phase_libinput -- see phase_wayland_protocols's comment.
    env.pop("LD_LIBRARY_PATH", None)
    env["PATH"] = f"{CROSS_TOOLCHAIN_BIN}:{env.get('PATH', '/usr/local/bin:/usr/bin:/bin')}"
    env["PKG_CONFIG_SYSROOT_DIR"] = target
    run(["meson", "setup", builddir, srcdir,
         f"--prefix={target}/usr",
         f"--cross-file={_meson_cross_file()}",
         "--buildtype=release",
         "-Dtests=disabled",
         "-Ddocumentation=disabled"], env=env)
    run(["ninja", "-C", builddir], env=env)
    run(["ninja", "-C", builddir, "install"], env=env)
    _record_component_manifest(target, "libeis", target, before_snapshot, pkg_version=LIBEIS_VER)
    log(f"libeis {LIBEIS_VER} installed", color=GREEN)
    log(f"wayland-protocols {WAYLAND_PROTO_VER} installed to {target}/usr", color=GREEN)

def _symlink_arch_libs(target):
    """Create top-level lib/ symlinks for all arch-specific shared libs (.so and .so.*).
    The linker gets -L lib/ but DT_NEEDED entries reference SONAMEs like libKF6Service.so.6
    which live in lib/x86_64-linux-gnu/. Without these symlinks the linker can't resolve
    transitive deps and --no-undefined fails."""
    arch_dir = os.path.join(target, f"usr/lib/{MULTIARCH_TRIPLET}")
    top_dir  = os.path.join(target, "usr/lib")
    if not os.path.isdir(arch_dir):
        return
    for fname in os.listdir(arch_dir):
        if ".so" in fname and fname.startswith("lib"):
            dest = os.path.join(top_dir, fname)
            if not os.path.lexists(dest):
                symlink(os.path.join(MULTIARCH_TRIPLET, fname), dest)

def _build_xkbregistry(target, profile="smechos-plasma-live"):
    """Rebuild libxkbcommon 1.6.0 with xkbregistry enabled (not in Ubuntu packages)."""
    stamp = "xkbcommon-with-registry"
    if _phase_done(profile, stamp):
        log("xkbcommon/xkbregistry already built — skipping", color=YELLOW)
        return
    src = sources(target)
    ver = "1.6.0"
    fname = f"libxkbcommon-{ver}.tar.xz"
    tarball = os.path.join(src, fname)
    download(f"https://xkbcommon.org/download/{fname}", tarball)
    bd = os.path.join(BUILD_TMP, "xkbcommon")
    shutil.rmtree(bd, ignore_errors=True)
    extract(tarball, bd)
    prefix = os.path.join(target, "usr")
    meson_install(bd, prefix, extra_args=[
        "-Denable-docs=false",
        "-Denable-xkbregistry=true",
        "-Denable-x11=true",
        "-Denable-wayland=true",
        "-Dxkb-config-root=/usr/share/X11/xkb",
        "-Dxkb-config-extra-path=/etc/xkb",
        "-Dx-locale-root=/usr/share/X11/locale",
    ], env=_qt6_cross_env(target), pkg_name="xkbcommon", pkg_version=ver,
       cross_file=_meson_cross_file())
    _mark_done(profile, stamp)
    log(f"xkbcommon {ver} (with xkbregistry) done.", color=GREEN)

def _build_native_katehighlightingindexer(bd, target):
    """syntax-highlighting's src/indexer/CMakeLists.txt cross-builds its own
    katehighlightingindexer tool via a nested ExternalProject_Add when
    CMAKE_CROSSCOMPILING is set -- that nested cmake+ninja invocation is a
    genuinely NATIVE host sub-build (CMAKE_PREFIX_PATH points at
    qt6-host-install, no toolchain file), but it runs as a direct subprocess
    of THIS package's own outer `ninja -C cross_bd`, inheriting
    cmake_install()'s build_env -- whose filtered LD_LIBRARY_PATH farm
    (_kde_buildtool_libdir) exists specifically so already-built TARGET
    binaries invoked mid-build (meinproc6 etc) can find their own
    cross-built Qt. That same farm poisons this native qtpaths call with
    the target's incompatible-ABI libQt6Core.so (not blocklisted, since
    other packages' build-time tools genuinely need target Qt there),
    causing "Qt6 qtpaths call failed: 101" during the nested configure.

    The same CMakeLists.txt also supports an explicit escape hatch:
    `if (CMAKE_CROSSCOMPILING AND KATEHIGHLIGHTINGINDEXER_EXECUTABLE)` just
    imports a prebuilt binary directly, skipping the nested build (and its
    poisoned env) entirely. Building that one native target here, with a
    clean host env controlled directly by this script, is simpler than
    trying to scrub env for a command nested inside someone else's ninja
    invocation.
    """
    host_install = os.path.join(BUILD_TMP, "qt6-host-install")
    native_bd = os.path.join(BUILD_TMP, "kate-indexer-native-build")
    shutil.rmtree(native_bd, ignore_errors=True)
    _host_bin = "/usr/local/bin:/usr/bin:/bin"
    cmake_bin = shutil.which("cmake", path=_host_bin) or "cmake"
    ninja_bin = shutil.which("ninja", path=_host_bin) or "ninja"
    clean_env = dict(os.environ)
    clean_env.pop("LD_LIBRARY_PATH", None)
    run([cmake_bin, "-S", bd, "-B", native_bd, "-G", "Ninja",
         "-DKSYNTAXHIGHLIGHTING_USE_GUI=OFF",
         f"-DECM_DIR={target}/usr/share/ECM/cmake",
         f"-DCMAKE_PREFIX_PATH={host_install}",
         f"-DCMAKE_INSTALL_PREFIX={native_bd}",
         "-DQT_MAJOR_VERSION=6"], env=clean_env)
    run([ninja_bin, "-C", native_bd, "katehighlightingindexer", f"-j{nproc()}"], env=clean_env)
    binpath = os.path.join(native_bd, "bin", "katehighlightingindexer")
    if not os.path.isfile(binpath):
        err(f"native katehighlightingindexer build did not produce {binpath}")
    log(f"Built native katehighlightingindexer at {binpath}", color=GREEN)
    return binpath

def _build_native_qtwaylandscanner_kde(bd, target):
    """kwin's src/wayland/tools/CMakeLists.txt builds its own small
    qtwaylandscanner_kde code-generator tool, needed at BUILD time to
    generate the rest of kwin's wayland protocol bindings. Same bug
    class/fix as _build_native_katehighlightingindexer above: under
    cross-compilation this CMakeLists.txt either wants a prebuilt
    QTWAYLANDSCANNER_KDE_EXECUTABLE (the explicit escape hatch it
    supports -- its alternative, -DKF6_HOST_TOOLING=path, drives a
    nested ExternalProject_Add native sub-build that would inherit
    THIS package's own outer ninja invocation's poisoned-for-native-
    tools build env, the exact same problem the katehighlightingindexer
    fix above exists to avoid). Building the tool directly here, with a
    clean host env this script controls, sidesteps that nested build
    entirely. Confirmed the file's own standalone project() branch
    (`if (${CMAKE_CURRENT_SOURCE_DIR} STREQUAL ${CMAKE_SOURCE_DIR})`) is
    exactly the "configure this subdirectory directly" path meant for
    this use.
    """
    host_install = os.path.join(BUILD_TMP, "qt6-host-install")
    native_bd = os.path.join(BUILD_TMP, "qtwaylandscanner-kde-native-build")
    shutil.rmtree(native_bd, ignore_errors=True)
    _host_bin = "/usr/local/bin:/usr/bin:/bin"
    cmake_bin = shutil.which("cmake", path=_host_bin) or "cmake"
    ninja_bin = shutil.which("ninja", path=_host_bin) or "ninja"
    clean_env = dict(os.environ)
    clean_env.pop("LD_LIBRARY_PATH", None)
    src_dir = os.path.join(bd, "src", "wayland", "tools")
    run([cmake_bin, "-S", src_dir, "-B", native_bd, "-G", "Ninja",
         f"-DECM_DIR={target}/usr/share/ECM/cmake",
         f"-DCMAKE_PREFIX_PATH={host_install}",
         f"-DCMAKE_INSTALL_PREFIX={native_bd}"], env=clean_env)
    run([ninja_bin, "-C", native_bd, "qtwaylandscanner_kde", f"-j{nproc()}"], env=clean_env)
    binpath = os.path.join(native_bd, "qtwaylandscanner_kde")
    if not os.path.isfile(binpath):
        err(f"native qtwaylandscanner_kde build did not produce {binpath}")
    log(f"Built native qtwaylandscanner_kde at {binpath}", color=GREEN)
    return binpath

def _require_cross_pkgconfig(target, names, hint):
    """err() unless every pkg-config module in `names` is a cross-built one in
    {target}/usr/{lib,share}/pkgconfig. A Debian/Ubuntu .pc copied from the
    build container is recognised by its libdir pointing at the multiarch
    dir (libdir=${prefix}/lib/x86_64-linux-gnu): those are exactly what made
    kwin link the container's libraries after its own cross conversion. Every
    cross build in this script configures --libdir=/usr/lib (or -Dlibdir=lib)
    instead."""
    bad = []
    for n in names:
        pc = next((p for p in (os.path.join(target, "usr", "lib", "pkgconfig", f"{n}.pc"),
                               os.path.join(target, "usr", "share", "pkgconfig", f"{n}.pc"))
                   if os.path.isfile(p)), None)
        if pc is None:
            bad.append(f"{n}.pc missing")
            continue
        with open(pc) as f:
            libdir = next((l.split("=", 1)[1].strip() for l in f if l.startswith("libdir=")), "")
        if MULTIARCH_TRIPLET in libdir:
            bad.append(f"{n}.pc is a container copy (libdir={libdir})")
    if bad:
        err("Not cross-built in the target: " + "; ".join(bad) + f" -- {hint}.")


LIBEPOXY_CROSS = ("libepoxy", "1.5.10",
                  "https://download.gnome.org/sources/libepoxy/1.5/libepoxy-1.5.10.tar.xz",
                  "meson", ["-Ddocs=false", "-Dtests=false", "-Dglx=yes", "-Degl=yes", "-Dx11=true"])

# (name, version, url, build system, extra args). Dependency order: libXi
# needs libX11/libXext/libXfixes (cross-deps); libXtst needs libXi; libepoxy
# needs the GL/EGL headers libglvnd + mesa installed.
KWIN_CROSS_DEPS = [
    ("lcms2", "2.16",
     "https://github.com/mm2/Little-CMS/releases/download/lcms2.16/lcms2-2.16.tar.gz",
     "autotools", []),
    ("libxcvt", "0.1.2",
     "https://www.x.org/releases/individual/lib/libxcvt-0.1.2.tar.xz",
     "meson", []),
    ("libXtst", "1.2.5",
     "https://www.x.org/releases/individual/lib/libXtst-1.2.5.tar.xz",
     "autotools", ["--disable-specs"]),
    ("libxkbfile", "1.1.3",
     "https://www.x.org/releases/individual/lib/libxkbfile-1.1.3.tar.xz",
     "meson", []),
    # gudev needs glib (phase glib) + libudev (phase systemd); libwacom needs
    # gudev + libevdev (cross-deps). udev-dir is explicit so libwacom does
    # not have to find udev.pc.
    ("libgudev", "238",
     "https://download.gnome.org/sources/libgudev/238/libgudev-238.tar.xz",
     "meson", ["-Dtests=disabled", "-Dintrospection=disabled", "-Dvapi=disabled",
               "-Dgtk_doc=false"]),
    ("libwacom", "2.13.0",
     "https://github.com/linuxwacom/libwacom/releases/download/libwacom-2.13.0/libwacom-2.13.0.tar.xz",
     "meson", ["-Dtests=disabled", "-Ddocumentation=disabled", "-Dudev-dir=/usr/lib/udev"]),
]


def phase_kwin_cross_deps(target):
    """Cross-build the X11 / colour-management libraries KWin and Plasma were
    still getting from the build container: lcms2, libxcvt, libXi, libXtst,
    libxkbfile and libepoxy. phase_kde used to copy each one's headers, .pc
    and sometimes .so from the container, one stamp-guarded block per bug
    report. It now calls _require_cross_pkgconfig() and fails if they are
    missing or are container copies.

    Every package installs with --libdir=/usr/lib, so a container copy of the
    same SONAME may still sit in usr/lib/x86_64-linux-gnu from
    _bootstrap_glibc_runtime. That's the case phase replace-shadowed-libs
    (and the ISO builder) resolve; no per-library copy-in is needed here.

    KWIN_CROSS_ONLY=lcms2,libXi limits a run to the named packages.
    """
    log_phase("kwin-cross-deps", "Cross-build lcms2, libxcvt, libXtst, libxkbfile, libgudev, libwacom")
    env = _cross_deps_env(target)
    prefix = f"{target}/usr"
    only = {n for n in os.environ.get("KWIN_CROSS_ONLY", "").split(",") if n}
    for name, ver, url, kind, args in KWIN_CROSS_DEPS:
        if only and name not in only:
            continue
        if kind == "autotools":
            _cross_autotools_pkg(target, env, name, ver, url, args=args)
            continue
        tar = os.path.join(sources(target), os.path.basename(url))
        download(url, tar)
        sdir = os.path.join(BUILD_TMP, f"{name}-src")
        bdir = os.path.join(BUILD_TMP, f"{name}-build")
        shutil.rmtree(sdir, ignore_errors=True)
        shutil.rmtree(bdir, ignore_errors=True)
        extract(tar, sdir)
        meson_install(sdir, prefix, extra_args=args + ["-Dlibdir=lib"],
                      env=env, build_dir=bdir, cross_file=_meson_cross_file(),
                      pkg_name=name, pkg_version=ver)
        log(f"kwin-cross-deps: {name} {ver} installed", color=GREEN)
    if not only:
        _require_cross_pkgconfig(target, ("lcms2", "libxcvt", "xi", "xtst", "xkbfile", "epoxy",
                                          "gudev-1.0", "libwacom"),
                                 "kwin-cross-deps (and gtk3, for libepoxy) did not install everything")


OPENSSL_VER = "3.0.16"
OPENSSL_URL = f"https://github.com/openssl/openssl/releases/download/openssl-{OPENSSL_VER}/openssl-{OPENSSL_VER}.tar.gz"
BZIP2_VER = "1.0.8"
BZIP2_URL = f"https://sourceware.org/pub/bzip2/bzip2-{BZIP2_VER}.tar.gz"


def _cross_openssl(target, env):
    """OpenSSL 3.0 LTS (same series and sonames, libssl.so.3/libcrypto.so.3,
    as the container's 3.0.13 that phase_kde used to copy in). Configure
    reads CC/AR/RANLIB from _cross_deps_env. install_sw + install_ssldirs
    skip the man pages."""
    before = _snapshot_tree(target)
    tar = os.path.join(sources(target), os.path.basename(OPENSSL_URL))
    download(OPENSSL_URL, tar)
    sdir = os.path.join(BUILD_TMP, "openssl-src")
    shutil.rmtree(sdir, ignore_errors=True)
    extract(tar, sdir)
    run(["./Configure", "linux-x86_64", "--prefix=/usr", "--libdir=lib",
         "--openssldir=/etc/ssl", "shared", "no-tests"], cwd=sdir, env=env)
    run(["make", f"-j{nproc()}"], cwd=sdir, env=env)
    run(["make", f"DESTDIR={target}", "install_sw", "install_ssldirs"], cwd=sdir, env=env)
    _record_component_manifest(target, "openssl", target, before, pkg_version=OPENSSL_VER)
    log(f"desktop-cross-deps: openssl {OPENSSL_VER} installed", color=GREEN)


def _cross_bzip2(target, env):
    """bzip2 has no configure and no .pc: build the shared library with its
    own Makefile-libbz2_so (SONAME libbz2.so.1.0, same as Debian's), install
    by hand, and write a bzip2.pc so _require_cross_pkgconfig() can check it."""
    before = _snapshot_tree(target)
    tar = os.path.join(sources(target), os.path.basename(BZIP2_URL))
    download(BZIP2_URL, tar)
    sdir = os.path.join(BUILD_TMP, "bzip2-src")
    shutil.rmtree(sdir, ignore_errors=True)
    extract(tar, sdir)
    run(["make", "-f", "Makefile-libbz2_so", f"CC={env['CC']}",
         "CFLAGS=-fpic -fPIC -Wall -Winline -O2 -g -D_FILE_OFFSET_BITS=64"], cwd=sdir, env=env)
    libdir = os.path.join(target, "usr", "lib")
    ensure(libdir)
    real = f"libbz2.so.{BZIP2_VER}"
    shutil.copy2(os.path.join(sdir, real), os.path.join(libdir, real))
    for link in ("libbz2.so.1.0", "libbz2.so.1", "libbz2.so"):
        p = os.path.join(libdir, link)
        if os.path.lexists(p):
            os.remove(p)
        os.symlink(real, p)
    ensure(os.path.join(target, "usr", "include"))
    shutil.copy2(os.path.join(sdir, "bzlib.h"), os.path.join(target, "usr", "include", "bzlib.h"))
    pcdir = os.path.join(libdir, "pkgconfig")
    ensure(pcdir)
    with open(os.path.join(pcdir, "bzip2.pc"), "w") as f:
        f.write(f"prefix=/usr\nexec_prefix=${{prefix}}\nlibdir=${{exec_prefix}}/lib\n"
                f"includedir=${{prefix}}/include\n\nName: bzip2\n"
                f"Description: Lossless, block-sorting data compression library\n"
                f"Version: {BZIP2_VER}\nLibs: -L${{libdir}} -lbz2\nCflags: -I${{includedir}}\n")
    _record_component_manifest(target, "bzip2", target, before, pkg_version=BZIP2_VER)
    log(f"desktop-cross-deps: bzip2 {BZIP2_VER} installed", color=GREEN)


# (name, version, url, build system, extra args), after openssl + bzip2.
DESKTOP_CROSS_DEPS = [
    ("hunspell", "1.7.2",
     "https://github.com/hunspell/hunspell/releases/download/v1.7.2/hunspell-1.7.2.tar.gz",
     "autotools", ["--disable-nls", "--without-ui", "--without-readline"]),
    ("libical", "3.0.18",
     "https://github.com/libical/libical/releases/download/v3.0.18/libical-3.0.18.tar.gz",
     "cmake", ["-DICAL_GLIB=False", "-DGOBJECT_INTROSPECTION=False", "-DICAL_GLIB_VAPI=False",
               "-DICAL_BUILD_DOCS=False", "-DLIBICAL_BUILD_TESTING=False", "-DSHARED_ONLY=True"]),
    ("libsecret", "0.21.4",
     "https://download.gnome.org/sources/libsecret/0.21/libsecret-0.21.4.tar.xz",
     "meson", ["-Dcrypto=gnutls", "-Dgtk_doc=false", "-Dintrospection=false", "-Dvapi=false",
               "-Dmanpage=false", "-Dbash_completion=disabled", "-Dtpm2=false", "-Dpam=false"]),
    ("libva", "2.22.0",
     "https://github.com/intel/libva/releases/download/2.22.0/libva-2.22.0.tar.bz2",
     "meson", ["-Dwith_x11=yes", "-Dwith_glx=no", "-Dwith_wayland=yes", "-Denable_docs=false"]),
    ("zxing-cpp", "2.2.1",
     "https://github.com/zxing-cpp/zxing-cpp/archive/refs/tags/v2.2.1.tar.gz",
     "cmake", ["-DBUILD_EXAMPLES=OFF", "-DBUILD_BLACKBOX_TESTS=OFF", "-DBUILD_UNIT_TESTS=OFF",
               "-DBUILD_PYTHON_MODULE=OFF", "-DBUILD_C_API=OFF",
               "-DBUILD_READERS=ON", "-DBUILD_WRITERS=ON"]),
]


def phase_desktop_cross_deps(target):
    """Cross-build the libraries phase_kde's runtime-copy loop used to take
    from the build container: openssl, bzip2 (karchive), hunspell (sonnet),
    libical (kcalendarcore), libsecret (kwallet / plasma), libva (kpipewire,
    ffmpeg consumers) and zxing-cpp (prison). libnm (NetworkManager phase)
    and libxcb-xtest (cross-deps' libxcb, XTest is on by default) were
    already cross-built, and are dropped from that loop too.

    Placed before mesa/qt-deps so the Qt and Mesa builds find these instead
    of the container headers they copied in until now. Still copied from
    the container (STATUS.md): ffmpeg, freerdp/winpr, opencv, libmm-glib.

    DESKTOP_CROSS_ONLY=libva,zxing-cpp (or openssl, bzip2) limits a run.
    """
    log_phase("desktop-cross-deps",
              "Cross-build openssl, bzip2, hunspell, libical, libsecret, libva, zxing-cpp")
    env = _cross_deps_env(target)
    prefix = f"{target}/usr"
    only = {n for n in os.environ.get("DESKTOP_CROSS_ONLY", "").split(",") if n}
    if not only or "openssl" in only:
        _cross_openssl(target, env)
    if not only or "bzip2" in only:
        _cross_bzip2(target, env)
    for name, ver, url, kind, args in DESKTOP_CROSS_DEPS:
        if only and name not in only:
            continue
        if kind == "autotools":
            _cross_autotools_pkg(target, env, name, ver, url, args=args,
                                 tarname=f"{name}-{ver}.tar.gz" if url.endswith(".tar.gz") else None)
            continue
        tar = os.path.join(sources(target), f"{name}-{ver}" + url[url.index(".tar"):])
        download(url, tar)
        sdir = os.path.join(BUILD_TMP, f"{name}-src")
        bdir = os.path.join(BUILD_TMP, f"{name}-build")
        shutil.rmtree(sdir, ignore_errors=True)
        shutil.rmtree(bdir, ignore_errors=True)
        extract(tar, sdir)
        if kind == "meson":
            meson_install(sdir, prefix, extra_args=args + ["-Dlibdir=lib"], env=env,
                          build_dir=bdir, cross_file=_meson_cross_file(),
                          pkg_name=name, pkg_version=ver)
        else:
            cmake_install(sdir, prefix, extra_args=args + _cmake_target_root_args(target)
                          + ["-DCMAKE_INSTALL_LIBDIR=lib"],
                          env=env, build_dir=bdir, pkg_name=name, pkg_version=ver, cross=True)
        log(f"desktop-cross-deps: {name} {ver} installed", color=GREEN)
    if not only:
        _require_cross_pkgconfig(target, DESKTOP_CROSS_PC, "desktop-cross-deps did not install everything")


# What phase_kde now requires to be cross-built instead of copying it.
DESKTOP_CROSS_PC = ("libssl", "libcrypto", "bzip2", "hunspell", "libical", "libsecret-1",
                    "libva", "zxing", "libnm", "xcb-xtest")


def _cmake_target_root_args(target):
    """CMake args that root every find_library/find_path/find_package search
    at the target, for the packages that pass them. _cmake_cross_toolchain_file()
    sets no CMAKE_FIND_ROOT_PATH, so without these a cross build's CMake
    happily finds the BUILD CONTAINER's /usr/lib/x86_64-linux-gnu (ICU,
    zlib, ...) and the cross linker links it. Programs stay host-side
    (build tools like perl/python). Not yet applied to every cmake_install()
    caller -- see STATUS.md."""
    # Two roots: the target, and the toolchain's own sysroot, where glibc's
    # libm/libpthread/... dev files actually live (libtiff's FindCMath does
    # find_library(m) and found nothing with the target alone; the target's
    # copy sits in the multiarch dir, which CMake doesn't search).
    sysroot = f"{CROSS_TOOLCHAIN_PREFIX}/{CROSS_TRIPLET}/sysroot"
    return [f"-DCMAKE_FIND_ROOT_PATH={target};{sysroot}",
            "-DCMAKE_FIND_ROOT_PATH_MODE_LIBRARY=ONLY",
            "-DCMAKE_FIND_ROOT_PATH_MODE_INCLUDE=ONLY",
            "-DCMAKE_FIND_ROOT_PATH_MODE_PACKAGE=ONLY",
            "-DCMAKE_FIND_ROOT_PATH_MODE_PROGRAM=NEVER"]


NASM_VER = "2.16.03"
NASM_URL = f"https://www.nasm.us/pub/nasm/releasebuilds/{NASM_VER}/nasm-{NASM_VER}.tar.xz"
LIBVPX_VER = "1.14.1"
LIBVPX_URL = f"https://github.com/webmproject/libvpx/archive/refs/tags/v{LIBVPX_VER}.tar.gz"
FFMPEG_VER = "6.1.6"
FFMPEG_URL = f"https://ffmpeg.org/releases/ffmpeg-{FFMPEG_VER}.tar.xz"
FREERDP_VER = "3.32.1"
FREERDP_URL = f"https://pub.freerdp.com/releases/freerdp-{FREERDP_VER}.tar.gz"

# Server-side FreeRDP for krdp only: every optional dependency is set
# explicitly so nothing is auto-detected from wherever CMake happens to look.
FREERDP_CMAKE_ARGS = [
    "-DWITH_SERVER=ON", "-DWITH_SERVER_CHANNELS=ON", "-DWITH_CHANNELS=ON",
    "-DWITH_CLIENT=OFF", "-DWITH_CLIENT_SDL=OFF", "-DWITH_CLIENT_CHANNELS=OFF",
    "-DWITH_SAMPLE=OFF", "-DWITH_PROXY=OFF", "-DWITH_SHADOW=OFF",
    "-DWITH_PLATFORM_SERVER=OFF", "-DWITH_WINPR_TOOLS=ON",
    "-DWITH_MANPAGES=OFF", "-DWITH_DOCUMENTATION=OFF", "-DBUILD_TESTING=OFF",
    "-DWITH_X11=OFF", "-DWITH_WAYLAND=OFF", "-DWITH_CUPS=OFF", "-DWITH_PCSC=OFF",
    "-DWITH_PKCS11=OFF", "-DWITH_KRB5=OFF", "-DWITH_FUSE=OFF", "-DWITH_ALSA=OFF",
    "-DWITH_PULSE=OFF", "-DWITH_OSS=OFF", "-DWITH_SNDIO=OFF",
    "-DWITH_FFMPEG=OFF", "-DWITH_DSP_FFMPEG=OFF", "-DWITH_VIDEO_FFMPEG=OFF",
    "-DWITH_SWSCALE=OFF", "-DWITH_CAIRO=OFF", "-DWITH_OPENH264=OFF", "-DWITH_JPEG=OFF",
    "-DWITH_AAD=OFF", "-DWITH_JSON_DISABLED=ON", "-DWITH_UNICODE_BUILTIN=ON",
    "-DWITH_LIBSYSTEMD=OFF", "-DWITH_SMARTCARD_EMULATE=OFF", "-DCHANNEL_URBDRC=OFF",
    "-DWITH_FAAD2=OFF", "-DWITH_FAAC=OFF", "-DWITH_SOXR=OFF", "-DWITH_GSM=OFF",
    "-DWITH_LAME=OFF", "-DWITH_OPUS=OFF", "-DWITH_URIPARSER=OFF", "-DWITH_OPENCL=OFF",
    "-DWITH_CCACHE=OFF", "-DWITH_CLANG_FORMAT=OFF", "-DUSE_VERSION_FROM_GIT_TAG=OFF",
]


def _host_nasm():
    """nasm for ffmpeg/libvpx x86 assembly. It runs on the build machine, so it
    is built natively with the container's gcc into BUILD_TMP/host-tools
    (once) instead of changing the build image."""
    tools = os.path.join(BUILD_TMP, "host-tools")
    nasm = os.path.join(tools, "bin", "nasm")
    if os.access(nasm, os.X_OK):
        out = subprocess.run([nasm, "-v"], capture_output=True, text=True).stdout
        if NASM_VER in out:
            return nasm
    tar = os.path.join(BUILD_TMP, os.path.basename(NASM_URL))
    download(NASM_URL, tar)
    sdir = os.path.join(BUILD_TMP, "host-nasm-src")
    shutil.rmtree(sdir, ignore_errors=True)
    extract(tar, sdir)
    henv = {k: v for k, v in os.environ.items()
            if k not in ("CFLAGS", "CXXFLAGS", "CPPFLAGS", "LDFLAGS", "PKG_CONFIG_LIBDIR",
                         "PKG_CONFIG_PATH", "PKG_CONFIG_SYSROOT_DIR")}
    henv["CC"], _ = _detect_gcc()
    run(["./configure", f"--prefix={tools}"], cwd=sdir, env=henv)
    run(["make", f"-j{nproc()}", "nasm", "ndisasm"], cwd=sdir, env=henv)
    ensure(os.path.join(tools, "bin"))
    shutil.copy2(os.path.join(sdir, "nasm"), nasm)
    return nasm


def _fetch_extract(target, name, ver, url):
    tar = os.path.join(sources(target), f"{name}-{ver}" + url[url.index(".tar"):])
    download(url, tar)
    # <name>-<version>: some builds derive their version from the source
    # directory's name when they are not in a git checkout (plymouth's
    # scripts/generate-version.sh) -- "<name>-src" would make it "src".
    sdir = os.path.join(BUILD_TMP, f"{name}-{ver}")
    shutil.rmtree(sdir, ignore_errors=True)
    extract(tar, sdir)
    return sdir


def phase_media_cross_deps(target):
    """Cross-build the media/remote-desktop libraries phase_kde copied from the
    build container: ffmpeg (libavcodec/-format/-filter/-util, libswscale,
    libswresample; kpipewire, krdp, spectacle recording) with libvpx for its
    VP8/VP9 software encoder, and server-side FreeRDP/WinPR 3 for krdp.

    Same release series as the container's copies, so KDE's ABI does not move:
    ffmpeg 6.1.x (libavcodec.so.60) and FreeRDP 3.32.1. ffmpeg runs with
    --disable-autodetect and only VAAPI, libdrm, zlib, bzip2 and libvpx
    enabled. No H.264 software encoder yet (Ubuntu's ffmpeg links x264);
    kpipewire falls back to VP8/VP9 or VAAPI H.264.

    MEDIA_CROSS_ONLY=libvpx,ffmpeg,freerdp limits a run.
    """
    log_phase("media-cross-deps", f"Cross-build libvpx {LIBVPX_VER}, ffmpeg {FFMPEG_VER}, FreeRDP {FREERDP_VER}")
    env = _cross_deps_env(target)
    prefix = f"{target}/usr"
    only = {n for n in os.environ.get("MEDIA_CROSS_ONLY", "").split(",") if n}
    nasm = _host_nasm()
    aenv = dict(env)
    aenv["PATH"] = f"{os.path.dirname(nasm)}:{aenv['PATH']}"

    if not only or "libvpx" in only:
        before = _snapshot_tree(target)
        sdir = _fetch_extract(target, "libvpx", LIBVPX_VER, LIBVPX_URL)
        venv = dict(aenv)
        venv["CROSS"] = f"{CROSS_TRIPLET}-"
        run(["./configure", "--target=x86_64-linux-gcc", "--prefix=/usr", "--libdir=/usr/lib",
             "--enable-shared", "--disable-static", "--enable-pic", "--as=nasm",
             "--enable-vp8", "--enable-vp9", "--disable-examples", "--disable-tools",
             "--disable-docs", "--disable-unit-tests"], cwd=sdir, env=venv)
        run(["make", f"-j{nproc()}"], cwd=sdir, env=venv)
        run(["make", "install", f"DESTDIR={target}"], cwd=sdir, env=venv)
        _record_component_manifest(target, "libvpx", target, before, pkg_version=LIBVPX_VER)
        log(f"media-cross-deps: libvpx {LIBVPX_VER} installed", color=GREEN)

    if not only or "ffmpeg" in only:
        before = _snapshot_tree(target)
        sdir = _fetch_extract(target, "ffmpeg", FFMPEG_VER, FFMPEG_URL)
        run(["./configure", "--prefix=/usr", "--libdir=/usr/lib", "--shlibdir=/usr/lib",
             "--incdir=/usr/include", "--enable-cross-compile",
             f"--cross-prefix={CROSS_TRIPLET}-", "--arch=x86_64", "--target-os=linux",
             "--pkg-config=pkg-config", f"--x86asmexe={nasm}",
             f"--extra-cflags=-I{prefix}/include",
             f"--extra-ldflags=-L{prefix}/lib -Wl,-rpath-link,{prefix}/lib",
             "--enable-shared", "--disable-static", "--enable-pic",
             "--disable-programs", "--disable-doc", "--disable-autodetect",
             "--enable-pthreads", "--enable-zlib", "--enable-bzlib",
             "--enable-libdrm", "--enable-vaapi", "--enable-libvpx"], cwd=sdir, env=aenv)
        run(["make", f"-j{nproc()}"], cwd=sdir, env=aenv)
        run(["make", "install", f"DESTDIR={target}"], cwd=sdir, env=aenv)
        _record_component_manifest(target, "ffmpeg", target, before, pkg_version=FFMPEG_VER)
        log(f"media-cross-deps: ffmpeg {FFMPEG_VER} installed", color=GREEN)

    if not only or "freerdp" in only:
        sdir = _fetch_extract(target, "freerdp", FREERDP_VER, FREERDP_URL)
        bdir = os.path.join(BUILD_TMP, "freerdp-build")
        shutil.rmtree(bdir, ignore_errors=True)
        cmake_install(sdir, prefix, extra_args=FREERDP_CMAKE_ARGS + _cmake_target_root_args(target)
                      + ["-DCMAKE_INSTALL_LIBDIR=lib"], env=env, build_dir=bdir,
                      pkg_name="freerdp", pkg_version=FREERDP_VER, cross=True)
        log(f"media-cross-deps: FreeRDP {FREERDP_VER} installed", color=GREEN)

    if not only:
        _require_cross_pkgconfig(target, MEDIA_CROSS_PC, "media-cross-deps did not install everything")


MEDIA_CROSS_PC = ("vpx", "libavcodec", "libavformat", "libavfilter", "libavutil",
                  "libswscale", "libswresample", "freerdp3", "freerdp-server3", "winpr3")


def _cross_generic(target, env, name, ver, url, kind, args, root_args=True, tarname=None,
                   patch=None):
    """One package via autotools/meson/cmake into {target}/usr with the cross
    env, CMake searches rooted at the target (_cmake_target_root_args).
    patch: optional callable(sdir) run on the fresh source tree (meson/cmake)."""
    prefix = f"{target}/usr"
    if kind == "autotools":
        _cross_autotools_pkg(target, env, name, ver, url, args=args, tarname=tarname)
        return
    sdir = _fetch_extract(target, name, ver, url)
    if patch:
        patch(sdir)
    bdir = os.path.join(BUILD_TMP, f"{name}-build")
    shutil.rmtree(bdir, ignore_errors=True)
    if kind == "meson":
        meson_install(sdir, prefix, extra_args=args + ["-Dlibdir=lib"], env=env,
                      build_dir=bdir, cross_file=_meson_cross_file(),
                      pkg_name=name, pkg_version=ver)
    else:
        cmake_install(sdir, prefix, extra_args=args
                      + (_cmake_target_root_args(target) if root_args else [])
                      + ["-DCMAKE_INSTALL_LIBDIR=lib"],
                      env=env, build_dir=bdir, pkg_name=name, pkg_version=ver, cross=True)
    log(f"cross: {name} {ver} installed", color=GREEN)


IMAGE_CROSS_DEPS = [
    # WITH_JPEG8: keeps Ubuntu's SONAME libjpeg.so.8 (libjpeg-turbo8).
    ("libjpeg-turbo", "3.0.4",
     "https://github.com/libjpeg-turbo/libjpeg-turbo/releases/download/3.0.4/libjpeg-turbo-3.0.4.tar.gz",
     "cmake", ["-DENABLE_STATIC=OFF", "-DWITH_JPEG8=ON", "-DWITH_TURBOJPEG=ON",
               "-DWITH_JAVA=OFF", "-DWITH_FUZZ=OFF", "-DREQUIRE_SIMD=ON"]),
    ("libpng", "1.6.44", "https://download.sourceforge.net/libpng/libpng-1.6.44.tar.xz",
     "autotools", []),
    ("tiff", "4.7.0", "https://download.osgeo.org/libtiff/tiff-4.7.0.tar.xz",
     "cmake", ["-Djpeg=ON", "-Dzlib=ON", "-Djbig=OFF", "-Dlerc=OFF", "-Dlibdeflate=OFF",
               "-Dlzma=OFF", "-Dwebp=OFF", "-Dzstd=OFF", "-Djpeg12=OFF", "-Dcxx=ON",
               "-Dtiff-tools=OFF", "-Dtiff-tests=OFF", "-Dtiff-contrib=OFF", "-Dtiff-docs=OFF",
               "-Dtiff-opengl=OFF"]),
]


def phase_image_cross_deps(target):
    """Cross-build libjpeg-turbo, libpng and libtiff. gdk-pixbuf (gtk3 phase),
    KDE's image plugins and Gear apps used the container's (phase_kde's
    gear-image-headers block copied their headers and .pc files in), so this
    runs before gtk3. IMAGE_CROSS_ONLY=<name> limits a run."""
    log_phase("image-cross-deps", "Cross-build libjpeg-turbo, libpng, libtiff")
    env = _cross_deps_env(target)
    only = {n for n in os.environ.get("IMAGE_CROSS_ONLY", "").split(",") if n}
    nasm = _host_nasm()
    for name, ver, url, kind, args in IMAGE_CROSS_DEPS:
        if only and name not in only:
            continue
        if name == "libjpeg-turbo":
            args = args + [f"-DCMAKE_ASM_NASM_COMPILER={nasm}"]
        _cross_generic(target, env, name, ver, url, kind, args)
    if not only:
        _require_cross_pkgconfig(target, IMAGE_CROSS_PC, "image-cross-deps did not install everything")


IMAGE_CROSS_PC = ("libjpeg", "libturbojpeg", "libpng16", "libtiff-4")

LMDB_VER = "0.9.33"
LMDB_URL = f"https://git.openldap.org/openldap/openldap/-/archive/LMDB_{LMDB_VER}/openldap-LMDB_{LMDB_VER}.tar.gz"

# pipewire: every 'auto' feature off (--auto-features=disabled), then only
# what the desktop uses: the daemon, SPA with ALSA and the audio/video
# conversion plugins, D-Bus, systemd/logind, udev and the ALSA plugin.
# No session manager here (wireplumber is a separate package).
PIPEWIRE_MESON_ARGS = [
    "--auto-features=disabled",
    "-Dspa-plugins=enabled", "-Dalsa=enabled", "-Daudioconvert=enabled",
    "-Daudiomixer=enabled", "-Dcontrol=enabled", "-Dsupport=enabled",
    "-Dvideoconvert=enabled", "-Ddbus=enabled", "-Dsystemd=enabled",
    "-Dlogind=enabled", "-Dudev=enabled", "-Dpipewire-alsa=enabled",
    "-Dsystemd-user-service=enabled", "-Dsession-managers=[]",
    "-Dexamples=disabled", "-Dtests=disabled", "-Dpipewire-jack=disabled",
    "-Dpipewire-v4l2=disabled", "-Dflatpak=disabled", "-Daudiotestsrc=disabled",
    "-Dvideotestsrc=disabled", "-Ddocs=disabled", "-Dman=disabled",
    "-Dudevrulesdir=/usr/lib/udev/rules.d",
    "-Dsystemd-user-unit-dir=/usr/lib/systemd/user",
]

OPENCV_CMAKE_ARGS = [
    "-DBUILD_LIST=core,imgproc", "-DBUILD_SHARED_LIBS=ON", "-DBUILD_TESTS=OFF",
    "-DBUILD_PERF_TESTS=OFF", "-DBUILD_EXAMPLES=OFF", "-DBUILD_opencv_apps=OFF",
    "-DBUILD_DOCS=OFF", "-DBUILD_JAVA=OFF", "-DBUILD_opencv_python3=OFF",
    # IPP and ADE download prebuilt binaries at configure time: keep them out.
    "-DWITH_IPP=OFF", "-DWITH_ADE=OFF", "-DWITH_ITT=OFF", "-DWITH_OPENCL=OFF",
    "-DWITH_CUDA=OFF", "-DWITH_VA=OFF", "-DWITH_GTK=OFF", "-DWITH_QT=OFF",
    "-DWITH_FFMPEG=OFF", "-DWITH_GSTREAMER=OFF", "-DWITH_V4L=OFF", "-DWITH_1394=OFF",
    "-DWITH_EIGEN=OFF", "-DWITH_LAPACK=OFF", "-DWITH_PROTOBUF=OFF", "-DWITH_TBB=OFF",
    "-DWITH_OPENMP=OFF", "-DWITH_JPEG=OFF", "-DWITH_PNG=OFF", "-DWITH_TIFF=OFF",
    "-DWITH_WEBP=OFF", "-DWITH_OPENJPEG=OFF", "-DWITH_JASPER=OFF", "-DWITH_OPENEXR=OFF",
    "-DBUILD_ZLIB=OFF", "-DOPENCV_GENERATE_PKGCONFIG=ON", "-DOPENCV_ENABLE_NONFREE=OFF",
]

EXTRA_CROSS_DEPS = [
    ("libxslt", "1.1.42", "https://download.gnome.org/sources/libxslt/1.1/libxslt-1.1.42.tar.xz",
     "autotools", ["--without-python", "--without-crypto", "--without-debugger"]),
    ("libXScrnSaver", "1.2.4", "https://www.x.org/releases/individual/lib/libXScrnSaver-1.2.4.tar.xz",
     "autotools", []),
    ("libqrencode", "4.1.1", "https://github.com/fukuchi/libqrencode/archive/refs/tags/v4.1.1.tar.gz",
     "cmake", ["-DBUILD_SHARED_LIBS=ON", "-DWITH_TOOLS=OFF", "-DWITH_TESTS=OFF",
               "-DWITHOUT_PNG=ON"]),
    ("libarchive", "3.7.7", "https://www.libarchive.org/downloads/libarchive-3.7.7.tar.xz",
     "cmake", ["-DENABLE_TEST=OFF", "-DENABLE_TAR=OFF", "-DENABLE_CPIO=OFF", "-DENABLE_CAT=OFF",
               "-DENABLE_UNZIP=OFF", "-DENABLE_OPENSSL=ON", "-DENABLE_ZLIB=ON",
               "-DENABLE_BZip2=ON", "-DENABLE_LZMA=ON", "-DENABLE_ZSTD=ON", "-DENABLE_LZ4=OFF",
               "-DENABLE_EXPAT=OFF", "-DENABLE_LIBXML2=OFF", "-DENABLE_ICONV=ON",
               "-DENABLE_ACL=ON", "-DENABLE_XATTR=ON", "-DENABLE_LIBB2=OFF",
               "-DENABLE_NETTLE=OFF", "-DENABLE_MBEDTLS=OFF", "-DENABLE_PCREPOSIX=OFF",
               "-DENABLE_PCRE2POSIX=OFF", "-DENABLE_LZO=OFF", "-DENABLE_CNG=OFF",
               "-DENABLE_WERROR=OFF"]),
    ("ModemManager", "1.22.0",
     "https://gitlab.freedesktop.org/mobile-broadband/ModemManager/-/archive/1.22.0/ModemManager-1.22.0.tar.gz",
     "meson", ["-Dmbim=false", "-Dqmi=false", "-Dqrtr=false", "-Dpolkit=no",
               "-Dintrospection=false", "-Dvapi=false", "-Dman=false", "-Dgtk_doc=false",
               "-Dbash_completion=false", "-Dtests=false", "-Dexamples=false",
               "-Dudev=true", "-Dudevdir=/usr/lib/udev",
               "-Dsystemdsystemunitdir=/usr/lib/systemd/system",
               "-Dsystemd_suspend_resume=true", "-Dsystemd_journal=true"]),
    ("pipewire", "1.2.7", "https://gitlab.freedesktop.org/pipewire/pipewire/-/archive/1.2.7/pipewire-1.2.7.tar.gz",
     "meson", PIPEWIRE_MESON_ARGS),
    ("opencv", "4.10.0", "https://github.com/opencv/opencv/archive/refs/tags/4.10.0.tar.gz",
     "cmake", OPENCV_CMAKE_ARGS),
]


def _cross_lmdb(target, env):
    """LMDB's own Makefile builds liblmdb.so with no SONAME; Ubuntu ships
    liblmdb.so.0 (baloo links it). Build with that SONAME, install by hand and
    write lmdb.pc as Ubuntu does."""
    before = _snapshot_tree(target)
    # git.openldap.org rate-limits (HTTP 429, seen on the laptop): fall back to
    # the official GitHub mirror of the same tag (same libraries/liblmdb layout).
    tar = os.path.join(sources(target), f"lmdb-{LMDB_VER}" + LMDB_URL[LMDB_URL.index(".tar"):])
    download(LMDB_URL, tar,
             mirrors=(f"https://github.com/LMDB/lmdb/archive/refs/tags/LMDB_{LMDB_VER}.tar.gz",))
    sdir = _fetch_extract(target, "lmdb", LMDB_VER, LMDB_URL)
    mdir = os.path.join(sdir, "libraries", "liblmdb")
    run(["make", f"-j{nproc()}", f"CC={env['CC']}", f"AR={env['AR']}",
         "XCFLAGS=-fPIC", "LDFLAGS=-Wl,-soname,liblmdb.so.0", "liblmdb.so"], cwd=mdir, env=env)
    libdir = os.path.join(target, "usr", "lib")
    real = f"liblmdb.so.0.0.0"
    shutil.copy2(os.path.join(mdir, "liblmdb.so"), os.path.join(libdir, real))
    for link in ("liblmdb.so.0", "liblmdb.so"):
        p = os.path.join(libdir, link)
        if os.path.lexists(p):
            os.remove(p)
        os.symlink(real, p)
    shutil.copy2(os.path.join(mdir, "lmdb.h"), os.path.join(target, "usr", "include", "lmdb.h"))
    with open(os.path.join(libdir, "pkgconfig", "lmdb.pc"), "w") as f:
        f.write(f"prefix=/usr\nexec_prefix=${{prefix}}\nlibdir=${{exec_prefix}}/lib\n"
                f"includedir=${{prefix}}/include\n\nName: liblmdb\n"
                f"Description: Lightning Memory-Mapped Database\nVersion: {LMDB_VER}\n"
                f"Libs: -L${{libdir}} -llmdb\nCflags: -I${{includedir}}\n")
    _record_component_manifest(target, "lmdb", target, before, pkg_version=LMDB_VER)
    log(f"cross: lmdb {LMDB_VER} installed", color=GREEN)


def phase_extra_cross_deps(target):
    """Cross-build the rest of what phase_kde copied from the build container:
    libxslt (+libexslt), libXScrnSaver, qrencode, LMDB (baloo), libarchive,
    ModemManager (libmm-glib for ModemManager-qt; it used to apt-get
    modemmanager-dev mid-build), pipewire (kpipewire, xdg-desktop-portal-kde)
    and OpenCV core+imgproc (spectacle; 4.10 satisfies its >= 4.7 pin).
    EXTRA_CROSS_ONLY=<name>[,...] limits a run (lmdb is one of the names)."""
    log_phase("extra-cross-deps", "Cross-build libxslt, libXScrnSaver, qrencode, lmdb, libarchive, "
              "ModemManager, pipewire, opencv")
    env = _cross_deps_env(target)
    only = {n for n in os.environ.get("EXTRA_CROSS_ONLY", "").split(",") if n}
    if not only or "lmdb" in only:
        _cross_lmdb(target, env)
    for name, ver, url, kind, args in EXTRA_CROSS_DEPS:
        if only and name not in only:
            continue
        _cross_generic(target, env, name, ver, url, kind, args)
    if not only:
        _require_cross_pkgconfig(target, EXTRA_CROSS_PC, "extra-cross-deps did not install everything")


EXTRA_CROSS_PC = ("libxslt", "libexslt", "xscrnsaver", "libqrencode", "lmdb", "libarchive",
                  "ModemManager", "mm-glib", "libpipewire-0.3", "libspa-0.2", "opencv4")


WIREPLUMBER_VER = "0.5.8"
WIREPLUMBER_URL = ("https://gitlab.freedesktop.org/pipewire/wireplumber/-/archive/"
                   f"{WIREPLUMBER_VER}/wireplumber-{WIREPLUMBER_VER}.tar.gz")
ALSA_UCM_VER = "1.2.14"
ALSA_UCM_URL = ("https://www.alsa-project.org/files/pub/lib/"
                f"alsa-ucm-conf-{ALSA_UCM_VER}.tar.bz2")

# Pinned by upstream WirePlumber's subprojects/lua.wrap. Preload Meson's
# packagecache and forbid implicit network downloads during cross-build.
WIREPLUMBER_LUA_INPUTS = (
    ("lua-5.4.4.tar.gz", "https://www.lua.org/ftp/lua-5.4.4.tar.gz",
     "164c7849653b80ae67bec4b7473b884bf5cc8d2dca05653475ec2ed27b9ebf61"),
    ("lua_5.4.4-1_patch.zip", "https://wrapdb.mesonbuild.com/v2/lua_5.4.4-1/get_patch",
     "e61cd965c629d6543176f41a9f1cb9050edfd1566cf00ce768ff211086e40bdc"),
)


def _stage_wireplumber_lua(src, target=None, inputs=None):
    """Verify Lua wrap inputs and stage them before Meson runs offline."""
    items = WIREPLUMBER_LUA_INPUTS if inputs is None else inputs
    wrap = os.path.join(src, "subprojects", "lua.wrap")
    if not os.path.isfile(wrap):
        raise FileNotFoundError(f"WirePlumber Lua wrap missing: {wrap}")
    with open(wrap) as f:
        text = f.read()
    cache = os.path.join(src, "subprojects", "packagecache")
    ensure(cache)
    for name, url, expected in items:
        if name not in text or expected not in text:
            raise ValueError(f"WirePlumber Lua wrap changed: {name}")
        persistent = os.path.join(sources(target), "wireplumber-lua", name) if target else os.path.join(cache, name)
        download(url, persistent)
        actual = _sha256_file(persistent)
        if actual != expected:
            raise ValueError(f"WirePlumber Lua source checksum mismatch: {name}")
        if target:
            shutil.copy2(persistent, os.path.join(cache, name))


def _install_alsa_ucm_conf(target):
    """Install upstream configuration (no executables) under the target root."""
    before = _snapshot_tree(target)
    src = _fetch_extract(target, "alsa-ucm-conf", ALSA_UCM_VER, ALSA_UCM_URL)
    dest = os.path.join(target, "usr", "share", "alsa")
    ensure(dest)
    for dirname in ("ucm", "ucm2"):
        source = os.path.join(src, dirname)
        if os.path.isdir(source):
            shutil.copytree(source, os.path.join(dest, dirname), dirs_exist_ok=True,
                            symlinks=True)
    if not os.path.isdir(os.path.join(dest, "ucm2")):
        raise FileNotFoundError("alsa-ucm-conf did not provide ucm2")
    _record_component_manifest(target, "alsa-ucm-conf", target, before,
                               pkg_version=ALSA_UCM_VER)


def _build_speaker_test(target):
    """Cross-build only alsa-utils' speaker-test for the sound acceptance probe."""
    version = "1.2.14"
    src = _fetch_extract(target, "alsa-utils", version,
                         f"https://www.alsa-project.org/files/pub/utils/alsa-utils-{version}.tar.bz2")
    env = _cross_deps_env(target)
    before = _snapshot_tree(target)
    before.discard(os.path.join("usr", "bin", "speaker-test"))
    run(["./configure", f"--host={CROSS_TRIPLET}", "--prefix=/usr", "--libdir=/usr/lib",
         "--disable-alsatest", "--disable-alsamixer", "--disable-alsaconf",
         "--disable-alsaloop", "--disable-bat", "--disable-nhlt",
         "--disable-xmlto", "--disable-rst2man", "--disable-nls"], cwd=src, env=env)
    run(["make", "-C", "speaker-test", f"-j{os.cpu_count() or 2}"], cwd=src, env=env)
    run(["make", "-C", "speaker-test", "install-exec", f"DESTDIR={target}"], cwd=src, env=env)
    binary = os.path.join(target, "usr", "bin", "speaker-test")
    if not os.path.isfile(binary):
        raise FileNotFoundError(f"alsa-utils did not install {binary}")
    _record_component_manifest(target, "alsa-utils-speaker-test", target, before,
                               pkg_version=version, cross=True)


def phase_sound(target):
    """Cross-build WirePlumber after PipeWire and install ALSA UCM data."""
    log_phase("sound", "Cross-build WirePlumber and install ALSA UCM configuration")
    before = _snapshot_tree(target)
    env = _cross_deps_env(target)
    _cross_generic(target, env, "wireplumber", WIREPLUMBER_VER,
                   WIREPLUMBER_URL, "meson", [
                       "-Dsystem-lua=false", "-Dintrospection=disabled",
                       "-Ddoc=disabled", "-Dtests=false", "-Dwrap_mode=nodownload", "-Dsystemd=enabled",
                       "-Dsystemd-user-service=true",
                       "-Dsystemd-user-unit-dir=/usr/lib/systemd/user",
                   ], patch=lambda src: _stage_wireplumber_lua(src, target))
    unit_dir = os.path.join(target, "usr", "lib", "systemd", "user")
    unit = os.path.join(unit_dir, "wireplumber.service")
    socket = os.path.join(unit_dir, "pipewire.socket")
    pulse_socket = os.path.join(unit_dir, "pipewire-pulse.socket")
    if not os.path.isfile(unit) or not os.path.isfile(os.path.join(target, "usr", "bin", "wpctl")):
        raise FileNotFoundError("cross-built WirePlumber service or wpctl missing from target")
    if not os.path.isfile(socket) or not os.path.isfile(pulse_socket) or not os.path.isfile(os.path.join(target, "usr", "bin", "pipewire-pulse")):
        raise FileNotFoundError("cross-built PipeWire or PulseAudio compatibility socket missing from target")
    # meson_install already recorded the WirePlumber files; its before/after
    # snapshot misses paths replaced on a resumed target. Reclaim those paths
    # and add the service activation link without overwriting the binary list.
    manifest = os.path.join(sources(target), SPKG_MANIFEST_DIRNAME,
                            "wireplumber.filelist")
    if os.path.isfile(manifest):
        with open(manifest) as f:
            before.difference_update(f.read().splitlines()[1:])
    wants = os.path.join(unit_dir, "pipewire.service.wants")
    ensure(wants)
    link = os.path.join(wants, "wireplumber.service")
    if not os.path.lexists(link):
        os.symlink("../wireplumber.service", link)
    _record_component_manifest(target, "wireplumber", target, before,
                               pkg_version=WIREPLUMBER_VER, cross=True)
    before = _snapshot_tree(target)
    manifest = os.path.join(sources(target), SPKG_MANIFEST_DIRNAME, "pipewire.filelist")
    if os.path.isfile(manifest):
        with open(manifest) as f:
            before.difference_update(f.read().splitlines()[1:])
    sockets_wants = os.path.join(unit_dir, "sockets.target.wants")
    ensure(sockets_wants)
    for name in ("pipewire.socket", "pipewire-pulse.socket"):
        socket_link = os.path.join(sockets_wants, name)
        if not os.path.lexists(socket_link):
            os.symlink("../" + name, socket_link)
    _record_component_manifest(target, "pipewire", target, before,
                               pkg_version="1.2.7", cross=True)
    _install_alsa_ucm_conf(target)
    _build_speaker_test(target)


ICU_VER = "74.2"
ICU_URL = "https://github.com/unicode-org/icu/releases/download/release-74-2/icu4c-74_2-src.tgz"


def _host_env():
    """Plain build-machine environment (container gcc, no cross flags)."""
    e = {k: v for k, v in os.environ.items()
         if k not in ("CFLAGS", "CXXFLAGS", "CPPFLAGS", "LDFLAGS", "PKG_CONFIG_LIBDIR",
                      "PKG_CONFIG_PATH", "PKG_CONFIG_SYSROOT_DIR")}
    e["CC"], e["CXX"] = _detect_gcc()
    return e


def phase_icu(target):
    """Cross-build ICU 74.2 -- Ubuntu 24.04's version, so libicuuc.so.74 and
    friends keep their SONAMEs and nothing already linked against the
    container's copy (Qt, KWin, libxml2 users) has to be rebuilt. ICU's cross
    build needs a native build of its own tools first (--with-cross-build);
    that one lives in BUILD_TMP and is never installed. phase_kde copied the
    container's unicode/ headers and icu-*.pc files until now."""
    log_phase("icu", f"Cross-build ICU {ICU_VER}")
    before = _snapshot_tree(target)
    env = _cross_deps_env(target)
    tar = os.path.join(sources(target), os.path.basename(ICU_URL))
    download(ICU_URL, tar)
    sdir = os.path.join(BUILD_TMP, "icu-src")
    shutil.rmtree(sdir, ignore_errors=True)
    extract(tar, sdir)
    native = os.path.join(BUILD_TMP, "icu-native")
    shutil.rmtree(native, ignore_errors=True)
    ensure(native)
    common = ["--disable-tests", "--disable-samples", "--disable-extras"]
    run([os.path.join(sdir, "source", "configure")] + common, cwd=native, env=_host_env())
    run(["make", f"-j{nproc()}"], cwd=native, env=_host_env())
    cross = os.path.join(BUILD_TMP, "icu-cross")
    shutil.rmtree(cross, ignore_errors=True)
    ensure(cross)
    run([os.path.join(sdir, "source", "configure"), f"--host={CROSS_TRIPLET}",
         f"--with-cross-build={native}", "--prefix=/usr", "--libdir=/usr/lib",
         "--disable-static"] + common, cwd=cross, env=env)
    run(["make", f"-j{nproc()}"], cwd=cross, env=env)
    run(["make", "install", f"DESTDIR={target}"], cwd=cross, env=env)
    _record_component_manifest(target, "icu", target, before, pkg_version=ICU_VER, cross=True)
    _require_cross_pkgconfig(target, ("icu-uc", "icu-i18n", "icu-io"), "ICU install incomplete")
    log(f"ICU {ICU_VER} installed", color=GREEN)


REST_CROSS_DEPS = [
    # kwallet
    ("libgpg-error", "1.50", "https://gnupg.org/ftp/gcrypt/libgpg-error/libgpg-error-1.50.tar.bz2",
     "autotools", ["--disable-doc", "--disable-tests", "--disable-nls", "--disable-languages"]),
    ("libgcrypt", "1.11.0", "https://gnupg.org/ftp/gcrypt/libgcrypt/libgcrypt-1.11.0.tar.bz2",
     "autotools", ["--disable-doc"]),
    # libcanberra (KNotifications sounds) needs vorbisfile
    ("libogg", "1.3.5", "https://github.com/xiph/ogg/releases/download/v1.3.5/libogg-1.3.5.tar.xz",
     "autotools", []),
    ("libvorbis", "1.3.7", "https://github.com/xiph/vorbis/releases/download/v1.3.7/libvorbis-1.3.7.tar.xz",
     "autotools", []),
    # libpulse's common library needs libsndfile
    ("libsndfile", "1.2.2", "https://github.com/libsndfile/libsndfile/releases/download/1.2.2/libsndfile-1.2.2.tar.xz",
     "cmake", ["-DBUILD_SHARED_LIBS=ON", "-DBUILD_PROGRAMS=OFF", "-DBUILD_EXAMPLES=OFF",
               "-DBUILD_TESTING=OFF", "-DENABLE_EXTERNAL_LIBS=OFF", "-DENABLE_MPEG=OFF",
               "-DINSTALL_MANPAGES=OFF", "-DENABLE_CPACK=OFF"]),
    ("pulseaudio", "17.0", "https://www.freedesktop.org/software/pulseaudio/releases/pulseaudio-17.0.tar.xz",
     "meson", ["--auto-features=disabled", "-Ddaemon=false", "-Dclient=true", "-Ddoxygen=false",
               "-Dman=false", "-Dtests=false", "-Ddatabase=simple", "-Dglib=enabled",
               "-Ddbus=enabled", "-Dbashcompletiondir=no", "-Dzshcompletiondir=no"]),
    # libltdl (libtool's dlopen wrapper): libcanberra's configure requires it
    # ("Unable to find libltdl" on a fresh root; the build image's libltdl-dev
    # hid it in the fake-cross test). Built from libtool's own libltdl/ subdir.
    ("libltdl", "2.4.7", "https://ftp.gnu.org/gnu/libtool/libtool-2.4.7.tar.xz",
     "libltdl", ["--enable-ltdl-install"]),
    ("libcanberra", "0.30", "https://0pointer.de/lennart/projects/libcanberra/libcanberra-0.30.tar.xz",
     "autotools", ["--disable-oss", "--disable-gstreamer", "--disable-gtk", "--disable-gtk3",
                   "--disable-tdb", "--disable-lynx", "--enable-alsa", "--enable-pulse",
                   "--enable-null", "--with-builtin=dso"]),
    # ksystemstats
    ("libpcap", "1.10.5", "https://www.tcpdump.org/release/libpcap-1.10.5.tar.xz",
     "autotools", ["--with-pcap=linux", "--without-libnl", "--disable-dbus", "--disable-rdma",
                   "--disable-bluetooth", "--disable-usb"]),
    # spectacle OCR
    ("leptonica", "1.84.1", "https://github.com/DanBloomberg/leptonica/releases/download/1.84.1/leptonica-1.84.1.tar.gz",
     "cmake", ["-DBUILD_SHARED_LIBS=ON", "-DSW_BUILD=OFF", "-DBUILD_PROG=OFF", "-DENABLE_GIF=OFF",
               "-DENABLE_WEBP=OFF", "-DENABLE_OPENJPEG=OFF", "-DENABLE_PNG=ON", "-DENABLE_JPEG=ON",
               "-DENABLE_TIFF=ON", "-DENABLE_ZLIB=ON"]),
    ("tesseract", "5.4.1", "https://github.com/tesseract-ocr/tesseract/archive/refs/tags/5.4.1.tar.gz",
     "cmake", ["-DBUILD_SHARED_LIBS=ON", "-DBUILD_TRAINING_TOOLS=OFF", "-DBUILD_TESTS=OFF",
               "-DGRAPHICS_DISABLED=ON", "-DDISABLE_CURL=ON", "-DDISABLE_ARCHIVE=OFF",
               "-DDISABLE_TIFF=OFF", "-DENABLE_NATIVE=OFF", "-DOPENMP_BUILD=OFF", "-DSW_BUILD=OFF",
               "-DENABLE_LTO=OFF"]),
    # xkeyboard-config (keymap data + xkeyboard-config.pc): plymouth requires
    # the .pc. It used to arrive only as a copy of the build container's
    # /usr/share/X11/xkb (phase_kde, xwayland-deps), after this phase, so a
    # fresh root failed here; built from source, those copy steps find it
    # present and skip.
    ("xkeyboard-config", "2.43",
     "https://www.x.org/releases/individual/data/xkeyboard-config/xkeyboard-config-2.43.tar.xz",
     "meson", []),
    # plymouth KCM: library + daemon, NO systemd units (the live boot path is
    # not changed here)
    ("plymouth", "24.004.60", "https://www.freedesktop.org/software/plymouth/releases/plymouth-24.004.60.tar.xz",
     "meson", ["-Dgtk=disabled", "-Ddocs=false", "-Dudev=enabled", "-Dpango=enabled",
               "-Dfreetype=enabled", "-Ddrm=true", "-Dsystemd-integration=false",
               "-Dupstart-monitoring=false", "-Drelease-file=/etc/os-release"]),
    # prison
    ("libdmtx", "0.7.8", "https://github.com/dmtx/libdmtx/archive/refs/tags/v0.7.8.tar.gz",
     "cmake", ["-DDMTX_SHARED=ON", "-DDMTX_STATIC=OFF", "-DBUILD_TESTING=OFF"]),
    # Discover (AppStream)
    ("yaml", "0.2.5", "https://github.com/yaml/libyaml/releases/download/0.2.5/yaml-0.2.5.tar.gz",
     "autotools", []),
    ("sqlite", "3.46.1", "https://www.sqlite.org/2024/sqlite-autoconf-3460100.tar.gz",
     "autotools", ["--enable-threadsafe"]),
    ("curl", "8.10.1", "https://curl.se/download/curl-8.10.1.tar.xz",
     "autotools", ["--with-openssl", "--without-libpsl", "--without-nghttp2", "--without-brotli",
                   "--without-libssh2", "--without-librtmp", "--disable-ldap", "--disable-ldaps",
                   "--disable-manual", "--with-ca-bundle=/etc/ssl/certs/ca-certificates.crt",
                   "--with-ca-path=/etc/ssl/certs"]),
]

LMSENSORS_VER = "3.6.0"
LMSENSORS_URL = "https://github.com/lm-sensors/lm-sensors/archive/refs/tags/V3-6-0.tar.gz"
SNOWBALL_VER = "2.2.0"
SNOWBALL_URL = "https://github.com/snowballstem/snowball/archive/refs/tags/v2.2.0.tar.gz"


def _cross_lmsensors(target, env):
    before = _snapshot_tree(target)
    sdir = _fetch_extract(target, "lm-sensors", LMSENSORS_VER, LMSENSORS_URL)
    mk = ["PREFIX=/usr", "LIBDIR=/usr/lib", f"CC={env['CC']}", f"AR={env['AR']}",
          "BUILD_STATIC_LIB=0", "PROG_EXTRA=", "MANDIR=/usr/share/man"]
    run(["make", f"-j{nproc()}", "user"] + mk, cwd=sdir, env=env)
    run(["make", "user_install", f"DESTDIR={target}"] + mk, cwd=sdir, env=env)
    _record_component_manifest(target, "lm-sensors", target, before, pkg_version=LMSENSORS_VER)
    log(f"cross: lm-sensors {LMSENSORS_VER} installed", color=GREEN)


def _cross_libstemmer(target, env):
    """snowball: the `snowball` code generator runs on the build machine, so
    build it natively first; then compile libstemmer with the cross compiler
    and link it as libstemmer.so.0d (Ubuntu's SONAME; upstream only builds a
    static archive)."""
    before = _snapshot_tree(target)
    sdir = _fetch_extract(target, "snowball", SNOWBALL_VER, SNOWBALL_URL)
    run(["make", f"-j{nproc()}", "snowball"], cwd=sdir, env=_host_env())
    run(["make", f"-j{nproc()}", f"CC={env['CC']}", f"AR={env['AR']}",
         "CFLAGS=-O2 -fPIC", "libstemmer.a"], cwd=sdir, env=env)
    libdir = os.path.join(target, "usr", "lib")
    real = "libstemmer.so.0d.0.0"
    run([env["CC"], "-shared", "-Wl,-soname,libstemmer.so.0d", "-o", os.path.join(libdir, real),
         "-Wl,--whole-archive", os.path.join(sdir, "libstemmer.a"), "-Wl,--no-whole-archive"],
        cwd=sdir, env=env)
    for link in ("libstemmer.so.0d", "libstemmer.so"):
        p = os.path.join(libdir, link)
        if os.path.lexists(p):
            os.remove(p)
        os.symlink(real, p)
    shutil.copy2(os.path.join(sdir, "include", "libstemmer.h"),
                 os.path.join(target, "usr", "include", "libstemmer.h"))
    _record_component_manifest(target, "libstemmer", target, before, pkg_version=SNOWBALL_VER)
    log(f"cross: libstemmer {SNOWBALL_VER} installed", color=GREEN)


# Packages whose own build puts the cross env's -I{target}/usr/include ahead
# of the source tree's -I. -- an older copy of their headers already in a
# long-lived target root then shadows the fresh tree's (libpcap 1.10.4's
# pcap.h lacks PCAP_ERROR_CAPTURE_NOTSUP, which 1.10.5's pcap.c uses; seen
# on the local agent's root). Moved aside before the build; it reinstalls them.
STALE_HEADER_PATHS = {
    "libpcap": ("usr/include/pcap", "usr/include/pcap.h", "usr/include/pcap-bpf.h",
                "usr/include/pcap-namedb.h"),
}


def _move_stale_headers(target, name, rel_paths):
    """Move previously installed headers of `name` out of the target (never
    deleted) into spk-compile-sources/stale-headers/<name>-<time>/."""
    dest = os.path.join(sources(target), "stale-headers",
                        f"{name}-{time.strftime('%Y%m%dT%H%M%S')}")
    for rel in rel_paths:
        src = os.path.join(target, rel)
        if os.path.lexists(src):
            os.makedirs(os.path.join(dest, os.path.dirname(rel)), exist_ok=True)
            shutil.move(src, os.path.join(dest, rel))
            log(f"{name}: moved previously installed {rel} aside -> {dest}", color=YELLOW)


def phase_rest_cross_deps(target):
    """Cross-build the remaining libraries phase_kde and phase_plasma_discover
    copied from the build container: libgpg-error + libgcrypt (kwallet),
    libogg/libvorbis/libcanberra (notification sounds), libsndfile + the
    pulseaudio client libraries (plasma-pa, pulseaudio-qt), libpcap and
    lm-sensors (ksystemstats), leptonica + tesseract (spectacle OCR),
    plymouth (its KCM; no systemd units installed), libdmtx (prison), and
    libyaml, libstemmer, sqlite and curl (Discover/AppStream).
    REST_CROSS_ONLY=<name>[,...] limits a run (lm-sensors, libstemmer too)."""
    log_phase("rest-cross-deps", "Cross-build gcrypt, canberra, pulse, pcap, sensors, tesseract, "
              "plymouth, dmtx, yaml, stemmer, sqlite, curl")
    env = _cross_deps_env(target)
    only = {n for n in os.environ.get("REST_CROSS_ONLY", "").split(",") if n}
    for name, ver, url, kind, args in REST_CROSS_DEPS:
        if only and name not in only:
            continue
        if name == "libgcrypt":
            # gpg-error.m4 looks for gpgrt-config in $prefix/bin and $PATH (the
            # build machine's); point it at the target's copy, which derives
            # its prefix from its own location.
            args = args + [f"GPGRT_CONFIG={target}/usr/bin/gpgrt-config",
                           f"--with-libgpg-error-prefix={target}/usr"]
        if kind == "libltdl":
            before = _snapshot_tree(target)
            sdir = os.path.join(_fetch_extract(target, name, ver, url), "libltdl")
            run(["./configure", f"--host={CROSS_TRIPLET}", "--prefix=/usr", "--libdir=/usr/lib",
                 "--disable-static", *args], cwd=sdir, env=env)
            run(["make", f"-j{nproc()}"], cwd=sdir, env=env)
            run(["make", "install", f"DESTDIR={target}"], cwd=sdir, env=env)
            for la in glob.glob(os.path.join(target, "usr", "lib", "*.la")):
                os.remove(la)
            _record_component_manifest(target, name, target, before, pkg_version=ver)
            log(f"cross: {name} {ver} installed", color=GREEN)
            continue
        if name in STALE_HEADER_PATHS:
            _move_stale_headers(target, name, STALE_HEADER_PATHS[name])
        _cross_generic(target, env, name, ver, url, kind, args)
        if name == "leptonica":
            # leptonica 1.84's CMake install names the file lept_<BUILD_TYPE>.pc
            # (lept_Release.pc); consumers and Ubuntu use lept.pc.
            pcdir = os.path.join(target, "usr", "lib", "pkgconfig")
            got = sorted(glob.glob(os.path.join(pcdir, "lept_*.pc")))
            lept = os.path.join(pcdir, "lept.pc")
            if got:
                want = os.path.basename(got[0])
                if os.path.lexists(lept) and not (os.path.islink(lept)
                                                  and os.readlink(lept) == want):
                    # A long-lived root can hold Ubuntu's lept.pc (multiarch
                    # libdir) as a regular file; it would win over ours.
                    _move_stale_headers(target, name, ("usr/lib/pkgconfig/lept.pc",))
                if not os.path.lexists(lept):
                    os.symlink(want, lept)
    if not only or "lm-sensors" in only:
        _cross_lmsensors(target, env)
    if not only or "libstemmer" in only:
        _cross_libstemmer(target, env)
    if not only:
        _require_cross_pkgconfig(target, REST_CROSS_PC, "rest-cross-deps did not install everything")
        for so in ("libsensors.so.5", "libstemmer.so.0d", "libdmtx.so.0", "libltdl.so.7"):
            p = os.path.realpath(os.path.join(target, "usr", "lib", so))
            if not os.path.isfile(p) or not _is_cross_built(p):
                err(f"rest-cross-deps: {so} missing or not cross-built")


REST_CROSS_PC = ("gpg-error", "libgcrypt", "ogg", "vorbis", "vorbisfile", "sndfile", "libpulse",
                 "xkeyboard-config",
                 "libpulse-simple", "libpulse-mainloop-glib", "libcanberra", "libpcap", "lept",
                 "tesseract", "ply-boot-client", "ply-splash-core", "ply-splash-graphics",
                 "yaml-0.1", "sqlite3", "libcurl")


FLATPAK_FWUPD_CROSS = [
    # xz again, cleanly: userland-glibc installs it with --prefix={target}/usr
    # (no DESTDIR), so its liblzma.pc carries the staging path, which
    # PKG_CONFIG_SYSROOT_DIR then doubles. ostree and libxmlb need liblzma.pc.
    ("xz", "5.6.3", "https://github.com/tukaani-project/xz/releases/download/v5.6.3/xz-5.6.3.tar.xz",
     "autotools", ["--disable-xzdec", "--disable-lzmadec", "--disable-doc", "--disable-nls"]),
    ("fuse", "3.16.2", "https://github.com/libfuse/libfuse/releases/download/fuse-3.16.2/fuse-3.16.2.tar.gz",
     "meson", ["-Dutils=true", "-Dexamples=false", "-Dtests=false", "-Duseroot=false",
               "-Dudevrulesdir=/usr/lib/udev/rules.d", "-Dinitscriptdir="]),
    ("json-glib", "1.10.6", "https://download.gnome.org/sources/json-glib/1.10/json-glib-1.10.6.tar.xz",
     "meson", ["-Dintrospection=disabled", "-Ddocumentation=disabled", "-Dgtk_doc=disabled",
               "-Dman=false", "-Dtests=false", "-Dnls=disabled", "-Dconformance=false",
               "-Dinstalled_tests=false"]),
    ("libassuan", "3.0.1", "https://gnupg.org/ftp/gcrypt/libassuan/libassuan-3.0.1.tar.bz2",
     "autotools", ["--disable-doc"]),
    ("gpgme", "1.24.1", "https://gnupg.org/ftp/gcrypt/gpgme/gpgme-1.24.1.tar.bz2",
     "autotools", ["--enable-languages=cl", "--disable-gpg-test", "--disable-gpgsm-test",
                   "--disable-gpgconf-test", "--disable-g13-test", "--disable-glibtest"]),
    ("libxmlb", "0.3.21", "https://github.com/hughsie/libxmlb/releases/download/0.3.21/libxmlb-0.3.21.tar.xz",
     "meson", ["-Dgtkdoc=false", "-Dintrospection=false", "-Dtests=false", "-Dstemmer=true",
               "-Dcli=false", "-Dlzma=enabled", "-Dzstd=enabled"]),
    # AppStream: the C library flatpak needs. phase_plasma_discover rebuilds the
    # same version later with its Qt bindings, over the top of this one.
    ("AppStream", APPSTREAM_VER,
     f"https://www.freedesktop.org/software/appstream/releases/AppStream-{APPSTREAM_VER}.tar.xz",
     "meson", ["-Dqt=false", "-Dgir=false", "-Ddocs=false", "-Dapidocs=false",
               "-Dinstall-docs=false", "-Dcompose=false", "-Dvapi=false", "-Dsystemd=true",
               "-Dstemming=true", "-Dsvg-support=false", "-Dzstd-support=true"]),
    # e2fsprogs: libostree hard-requires libe2p (no configure switch), and the
    # image had no cross-built mke2fs/e2fsck at all (Calamares formats ext4).
    # libuuid/libblkid stay util-linux's (e2fsprogs' private copies would
    # install the same SONAMEs over them).
    ("e2fsprogs", "1.47.1",
     "https://mirrors.edge.kernel.org/pub/linux/kernel/people/tytso/e2fsprogs/v1.47.1/e2fsprogs-1.47.1.tar.xz",
     "autotools", ["--enable-elf-shlibs", "--disable-fsck", "--disable-uuidd", "--disable-nls",
                   "--disable-fuse2fs", "BUILD_CC=gcc"]),
    ("libostree", "2025.6", "https://github.com/ostreedev/ostree/releases/download/v2025.6/libostree-2025.6.tar.xz",
     "autotools", ["--with-curl", "--without-soup", "--without-soup3", "--with-openssl",
                   "--with-gpgme", "--with-libarchive", "--with-libsystemd",
                   "--without-libmount", "--without-selinux", "--without-avahi",
                   "--without-dracut", "--without-mkinitcpio", "--without-composefs",
                   "--disable-man", "--disable-gtk-doc", "--disable-introspection",
                   "--disable-installed-tests",
                   # AM_PATH_GLIB_2_0 would compile a test against the cross
                   # glib headers and RUN it on the build machine, where it
                   # loads the container's glib 2.80.0 and reports a version
                   # mismatch ("GLib not found"). Meaningless in a cross build.
                   "--disable-glibtest"]),
    # bubblewrap + xdg-dbus-proxy: flatpak's release tarball carries them only
    # as git wraps (pinned commits fetched during meson setup -- failed in the
    # real cross run, and an unpinned network fetch mid-build anyway). Build
    # the same versions the wraps pin from their release tarballs, and point
    # flatpak at them (system_bubblewrap / system_dbus_proxy).
    ("bubblewrap", "0.11.0",
     "https://github.com/containers/bubblewrap/releases/download/v0.11.0/bubblewrap-0.11.0.tar.xz",
     "meson", ["-Dbash_completion=disabled", "-Dzsh_completion=disabled", "-Dman=disabled",
               "-Dselinux=disabled", "-Dtests=false"]),
    ("xdg-dbus-proxy", "0.1.6",
     "https://github.com/flatpak/xdg-dbus-proxy/releases/download/0.1.6/xdg-dbus-proxy-0.1.6.tar.xz",
     "meson", ["-Dman=disabled", "-Dtests=false", "-Dinstalled_tests=false"]),
    ("flatpak", "1.16.1", "https://github.com/flatpak/flatpak/releases/download/1.16.1/flatpak-1.16.1.tar.xz",
     "meson", ["-Dgir=disabled", "-Dgtkdoc=disabled", "-Ddocbook_docs=disabled", "-Dman=disabled",
               "-Ddconf=disabled", "-Dmalcontent=disabled", "-Dselinux_module=disabled",
               "-Dlibzstd=enabled", "-Dsystemd=enabled", "-Dseccomp=enabled",
               "-Dsystem_helper=enabled", "-Dxauth=enabled", "-Dwayland_security_context=enabled",
               "-Dhttp_backend=curl", "-Dtests=false", "-Dinstalled_tests=false",
               # Otherwise meson looks for fusermount3 on the BUILD machine's
               # PATH; the cross-built one is {target}/usr/bin/fusermount3.
               "-Dsystem_fusermount=/usr/bin/fusermount3",
               "-Dsystem_bubblewrap=/usr/bin/bwrap",
               "-Dsystem_dbus_proxy=/usr/bin/xdg-dbus-proxy",
               # Never fetch subprojects mid-build; fail instead.
               "--wrap-mode=nodownload"]),
    ("libusb", "1.0.27", "https://github.com/libusb/libusb/releases/download/v1.0.27/libusb-1.0.27.tar.bz2",
     "autotools", []),
    ("libjcat", "0.2.3", "https://github.com/hughsie/libjcat/releases/download/0.2.3/libjcat-0.2.3.tar.xz",
     "meson", ["-Dgtkdoc=false", "-Dintrospection=false", "-Dvapi=false", "-Dtests=false",
               "-Dman=false", "-Dcli=false", "-Dgpg=true", "-Dpkcs7=true", "-Ded25519=true"]),
    # fwupd: daemon + library; only what the desktop uses (LVFS metadata,
    # polkit, systemd, libarchive, gnutls); no Python splash generator, no
    # docs/tests/completions.
    ("fwupd", "2.0.16", "https://github.com/fwupd/fwupd/releases/download/2.0.16/fwupd-2.0.16.tar.xz",
     "meson", ["--auto-features=disabled", "-Dsystemd=enabled", "-Dpolkit=enabled",
               "-Dlibarchive=enabled", "-Dgnutls=enabled", "-Dhsi=enabled", "-Dlibdrm=enabled",
               "-Dlvfs=true", "-Dplugin_uefi_capsule_splash=false", "-Defi_binary=false",
               "-Dman=false", "-Dtests=false", "-Dbash_completion=false", "-Dfish_completion=false",
               "-Dfirmware-packager=false", "-Ddocs=disabled", "-Dintrospection=disabled"]),
]

FLATPAK_FWUPD_PC = ("liblzma", "fuse3", "json-glib-1.0", "libassuan", "gpgme", "xmlb", "e2p",
                    "appstream", "ostree-1", "flatpak", "libusb-1.0", "jcat", "fwupd")


def _host_python_module(mod, pip_names):
    """Make a pure-Python build-tool module importable for the build machine's
    python3 (fwupd's meson needs jinja2): install it into BUILD_TMP/host-py
    with pip when the container doesn't have it. Returns a PYTHONPATH entry
    (or "" when already importable)."""
    if subprocess.run(["python3", "-c", f"import {mod}"], capture_output=True).returncode == 0:
        return ""
    d = os.path.join(BUILD_TMP, "host-py")
    if subprocess.run(["python3", "-c", f"import sys; sys.path.insert(0, '{d}'); import {mod}"],
                      capture_output=True).returncode != 0:
        run(["python3", "-m", "pip", "install", "--quiet", "--target", d] + pip_names)
    return d


# Last container-copied runtime libraries and tools, now cross-built so the
# image has no non-cross ELF code left outside the documented exemptions
# (see cross-inventory.py): libXt + libXmu + xrdb (kcminit forks xrdb; the
# container's xrdb pulled the container libXmuu in), libcups only (print-
# manager, plasma-print-queue, libkcups; the container libcups pulled in
# Avahi and Kerberos/GSSAPI), and libparted (Calamares' welcome modules; the
# container libparted pulled in device-mapper and SELinux).
FINAL_CROSS_DEPS = [
    ("libXt", "1.3.0", "https://www.x.org/releases/individual/lib/libXt-1.3.0.tar.xz",
     ["--disable-specs", "--without-xmlto", "--without-fop", "--without-xsltproc"]),
    ("libXmu", "1.2.1", "https://www.x.org/releases/individual/lib/libXmu-1.2.1.tar.xz",
     ["--disable-docs", "--without-xmlto", "--without-fop", "--without-xsltproc"]),
    ("xrdb", "1.2.2", "https://www.x.org/releases/individual/app/xrdb-1.2.2.tar.xz",
     ["--with-cpp=/usr/bin/cpp"]),
    ("cups", "2.4.12",
     "https://github.com/OpenPrinting/cups/releases/download/v2.4.12/cups-2.4.12-source.tar.gz",
     ["--with-components=libcups", "--with-tls=gnutls", "--disable-gssapi",
      "--without-dnssd", "--disable-pam", "--disable-systemd", "--disable-libusb",
      "--disable-dbus", "--without-languages"]),
    ("parted", "3.6", "https://ftp.gnu.org/gnu/parted/parted-3.6.tar.xz",
     ["--disable-device-mapper", "--without-readline", "--disable-nls"]),
]


def phase_final_cross_deps(target):
    """Cross-build libXt, libXmu, xrdb, libcups and libparted (FINAL_CROSS_DEPS).
    FINAL_CROSS_ONLY=<name>[,...] limits a run. The container copies they
    replace are swapped out by replace-shadowed-libs / container-fallback."""
    log_phase("final-cross-deps", "Cross-build libXt, libXmu, xrdb, libcups, libparted")
    env = _cross_deps_env(target)
    only = {n for n in os.environ.get("FINAL_CROSS_ONLY", "").split(",") if n}
    for name, ver, url, args in FINAL_CROSS_DEPS:
        if only and name not in only:
            continue
        _cross_autotools_pkg(target, env, name, ver, url, args=args)
    # xrdb replaces the host copy phase_plasma_configure used to put in usr/bin.
    xrdb = os.path.join(target, "usr", "bin", "xrdb")
    if (not only or "xrdb" in only) and not (os.path.isfile(xrdb) and _is_cross_built(xrdb)):
        err("xrdb was not installed as a cross build into usr/bin")


LIBSOLV_VER = "0.7.41"
LIBSOLV_URL = f"https://github.com/openSUSE/libsolv/archive/refs/tags/{LIBSOLV_VER}.tar.gz"
LIBSOLV_CMAKE_ARGS = [
    "-DCMAKE_BUILD_TYPE=Release", "-DENABLE_STATIC=OFF", "-DDISABLE_SHARED=OFF",
    "-DENABLE_RPMMD=ON", "-DENABLE_RPMDB=OFF", "-DENABLE_COMPS=OFF",
    "-DENABLE_LZMA_COMPRESSION=ON", "-DENABLE_ZSTD_COMPRESSION=ON",
    "-DENABLE_BZIP2_COMPRESSION=OFF", "-DENABLE_ZCHUNK_COMPRESSION=OFF",
    "-DWITH_LIBXML2=OFF", "-DCMAKE_INSTALL_LIBDIR=lib",
]
# Packages that depend on another package even before their binary links it.
# spk's resolver is libsolv (same as DNF); the DT_NEEDED walk in the .spkg
# packaging phase adds the edge on its own once spk links libsolv.so.
EXPLICIT_SPKG_DEPS = {"spk": {"libsolv"}}


def phase_libsolv(target):
    """Cross-build libsolv for the SmechOS triple. It is the dependency solver
    behind DNF, and spk (and the Testnux 'nux' experiment) use it for
    resolution. Installs libsolv/libsolvext, the solv headers and solv.pc."""
    log_phase("libsolv", "Cross-build libsolv (dependency solver for spk)")
    before = _snapshot_tree(target)
    env = _cross_deps_env(target)
    src = sources(target)
    tar = os.path.join(src, f"libsolv-{LIBSOLV_VER}.tar.gz")
    download(LIBSOLV_URL, tar)
    sdir = os.path.join(BUILD_TMP, "libsolv-src")
    shutil.rmtree(sdir, ignore_errors=True)
    extract(tar, sdir)
    bdir = os.path.join(BUILD_TMP, "libsolv-build")
    shutil.rmtree(bdir, ignore_errors=True)
    try:
        cmake_install(sdir, f"{target}/usr",
                      extra_args=LIBSOLV_CMAKE_ARGS + _cmake_target_root_args(target),
                      env=env, build_dir=bdir, pkg_name="libsolv",
                      pkg_version=LIBSOLV_VER, cross=True)
    except SystemExit:
        # cmake_install's build step leaves libsolv.so.1 but not the unversioned
        # libsolv.so / libsolvext.so symlinks its own install rules then look
        # for. Recreate them in the build tree and finish the install.
        run(["ninja", "-C", bdir], env=env)
        for _n, _d in (("libsolv", "src"), ("libsolvext", "ext")):
            _so, _v1 = (os.path.join(bdir, _d, f"{_n}.so"),
                        os.path.join(bdir, _d, f"{_n}.so.1"))
            if os.path.isfile(_v1) and not os.path.lexists(_so):
                os.symlink(f"{_n}.so.1", _so)
        # DESTDIR is mandatory: CMAKE_INSTALL_PREFIX is /usr, and without it
        # this lands in the BUILD HOST's /usr.
        run(["cmake", "--install", bdir], env={**env, "DESTDIR": target})
    lib = os.path.join(target, "usr", "lib", "libsolv.so")
    if not os.path.exists(lib):
        err("libsolv.so was not installed into usr/lib")
    _record_component_manifest(target, "libsolv", target, before, pkg_version=LIBSOLV_VER)
    log(f"libsolv {LIBSOLV_VER} installed", color=GREEN)


def phase_flatpak_fwupd_cross_deps(target):
    """Cross-build Flatpak and fwupd with everything they need: xz (clean
    liblzma.pc), fuse3, json-glib, libassuan, gpgme, libxmlb, AppStream (C
    library), libostree, flatpak (bundled bubblewrap and xdg-dbus-proxy),
    libusb, libjcat and fwupd. phase_kde copied the container's libflatpak/
    libostree with their headers and .pc files for flatpak-kcm; Discover's
    flatpak backend and its AppStream build relied on a libxmlb no phase
    built. FLATPAK_FWUPD_ONLY=<name>[,...] limits a run."""
    log_phase("flatpak-fwupd-cross-deps", "Cross-build ostree, flatpak, fwupd and their dependencies")
    env = _cross_deps_env(target)
    prefix = f"{target}/usr"
    only = {n for n in os.environ.get("FLATPAK_FWUPD_ONLY", "").split(",") if n}
    gpgrt = [f"GPGRT_CONFIG={target}/usr/bin/gpgrt-config"]
    for name, ver, url, kind, args in FLATPAK_FWUPD_CROSS:
        if only and name not in only:
            continue
        if name == "e2fsprogs":
            # install-libs as well: headers, e2p.pc and the static helpers
            # libostree's configure looks for.
            _cross_autotools_pkg(target, env, name, ver, url, args=args,
                                 install_args=["install-libs"])
            continue
        if name in ("libassuan", "gpgme", "libostree"):
            # gpg-error.m4/libassuan.m4/gpgme.m4 look for gpgrt-config on the
            # build machine; point them at the target's (see libgcrypt).
            args = args + gpgrt
        if name == "AppStream":
            # The release tarball nests an AppStream-<ver>/ directory.
            sdir = _fetch_extract(target, name, ver, url)
            inner = os.path.join(sdir, f"AppStream-{ver}")
            _patch_appstream_native_version(inner if os.path.isdir(inner) else sdir)
            # AppStream's data/ step needs a NATIVE appstream (dependency(...,
            # native: true)) and the cross env's PKG_CONFIG_LIBDIR hides the
            # build machine's. Same fix as phase_plasma_discover's
            # kde-discover-native-appstream-pc block: put the native .pc where
            # the lookup can see it; this very install overwrites it with the
            # cross-built appstream.pc moments later.
            _as_pc = os.path.join(target, "usr", "lib", "pkgconfig", "appstream.pc")
            _native_pc = f"/usr/lib/{MULTIARCH_TRIPLET}/pkgconfig/appstream.pc"
            if not os.path.isfile(_as_pc) and os.path.isfile(_native_pc):
                ensure(os.path.dirname(_as_pc))
                shutil.copy2(_native_pc, _as_pc)
            meson_install(inner if os.path.isdir(inner) else sdir, prefix,
                          extra_args=args + ["-Dlibdir=lib"], env=env,
                          build_dir=os.path.join(BUILD_TMP, "appstream-c-build"),
                          cross_file=_meson_cross_file(), pkg_name="appstream", pkg_version=ver)
            continue
        e = env
        # Build-time Python modules some meson builds import on the build
        # machine: fwupd's code generators (jinja2), flatpak's
        # variant-schema-compiler (pyparsing). Installed into BUILD_TMP only
        # if the container lacks them.
        host_py = {"fwupd": [("jinja2", ["jinja2", "markupsafe"])],
                   "flatpak": [("pyparsing", ["pyparsing"])]}.get(name, [])
        paths = [p for p in (_host_python_module(m, pkgs) for m, pkgs in host_py) if p]
        if paths:
            e = dict(env)
            e["PYTHONPATH"] = ":".join(sorted(set(paths))) + (
                ":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        _cross_generic(target, e, name, ver, url, kind, args,
                       patch=_patch_flatpak_system_exe_check if name == "flatpak" else None)
    if not only:
        _require_cross_pkgconfig(target, FLATPAK_FWUPD_PC, "flatpak-fwupd-cross-deps incomplete")


def _patch_flatpak_system_exe_check(sdir):
    """flatpak's meson.build runs -Dsystem_bubblewrap/-Dsystem_dbus_proxy with
    --version whenever it can run host binaries. Our cross file can (same
    arch), so it ran the BUILD CONTAINER's /usr/bin/bwrap (Ubuntu 0.9.0) and
    refused it, although the target gets the cross-built 0.11.0 at that path.
    Skip the probe; the version is guaranteed by the bubblewrap entry above."""
    mb = os.path.join(sdir, "meson.build")
    s = open(mb).read()
    old = "    if can_run_host_binaries\n      result = run_command(\n        value, '--version',"
    if old not in s:
        err("flatpak meson.build: system executable --version probe not found; recheck patch")
    open(mb, "w").write(s.replace(old, "    if false\n      result = run_command(\n        value, '--version',", 1))
    log("flatpak: skipped host --version probe of system bwrap/xdg-dbus-proxy", color=GREEN)


def phase_kde(target):
    log_phase("kde", f"Compile KDE Frameworks {KF6_VER} + Plasma {PLASMA_VER}")
    _symlink_arch_libs(target)
    _build_xkbregistry(target)
    # ECM's ecm_find_qmlmodule() (used by kdeclarative and many later
    # Plasma/KF6 packages to REQUIRE one another's QML modules at configure
    # time) resolves KDE_INSTALL_FULL_QMLDIR's absolute path ("/usr/qml",
    # from -DKDE_INSTALL_QMLDIR=/usr/qml below) via a plain CMake
    # find_file() -- this toolchain sets no CMAKE_SYSROOT/
    # CMAKE_FIND_ROOT_PATH, so that absolute path is checked against the
    # CONTAINER's own literal "/usr/qml" (which never exists -- this
    # profile's own QML modules only ever get installed into
    # {target}/usr/qml via DESTDIR), not the target rootfs, even though the
    # real qmldir file is confirmed sitting at {target}/usr/qml/... the
    # whole time. A symlink fixes every ecm_find_qmlmodule() call at once
    # instead of patching each consuming package -- same shape as
    # phase_cmake_bootstrap's own container-root install, and just as
    # unconditional/non-stamped since --rm means the container's own
    # filesystem (unlike {target}) never persists between runs.
    if os.path.isdir(f"{target}/usr/qml") and not os.path.exists("/usr/qml"):
        run(["ln", "-s", f"{target}/usr/qml", "/usr/qml"], sudo=(os.geteuid() != 0))
        log(f"Symlinked /usr/qml -> {target}/usr/qml (container-root fix for ecm_find_qmlmodule)", color=GREEN)
    _profile = "smechos-plasma-live"
    # Some -dev packages this session needed (see Dockerfile.build) back a
    # library the target rootfs never shipped at all, unlike the far more
    # common case of "runtime .so already present, only headers missing".
    # kcalendarcore hard-requires LibIcal >= 3.0; sonnet hard-requires at
    # least one spell-check backend, and hunspell was picked since none
    # were present. Both need their real, ABI-matched runtime .so copied
    # into the target once -- same as phase_xwayland_deps already does for
    # binaries the target rootfs never had either.
    # phase_kde used to copy ~25 runtime libraries out of the build container
    # here. All of them are cross-built now: desktop-cross-deps (openssl,
    # bzip2, hunspell, libical, libsecret, libva, zxing-cpp), media-cross-deps
    # (ffmpeg, FreeRDP), extra-cross-deps (libmm-glib, opencv, ...); libnm by
    # the networkmanager phase, libxcb-xtest by cross-deps. Fail if not.
    _require_cross_pkgconfig(target, DESKTOP_CROSS_PC, "run --phase desktop-cross-deps")
    _require_cross_pkgconfig(target, MEDIA_CROSS_PC, "run --phase media-cross-deps")
    _require_cross_pkgconfig(target, EXTRA_CROSS_PC + IMAGE_CROSS_PC,
                             "run --phase extra-cross-deps / image-cross-deps")
    _require_cross_pkgconfig(target, ("polkit-gobject-1", "polkit-agent-1"), "run --phase polkit")
    _require_cross_pkgconfig(target, REST_CROSS_PC + ("icu-uc", "icu-i18n"),
                             "run --phase rest-cross-deps / icu")
    _require_cross_pkgconfig(target, FLATPAK_FWUPD_PC, "run --phase flatpak-fwupd-cross-deps")
    _symlink_arch_libs(target)

    # Removed container copy (kde-bzip2-openssl-headers) -- now cross-built: openssl + bzip2: desktop-cross-deps.

    # Removed container copy (kde-xss-header) -- now cross-built: libXScrnSaver: extra-cross-deps.

    # Removed container copy (kde-libical-header) -- now cross-built: libical: desktop-cross-deps.

    # Removed container copy (kde-libxslt-header) -- now cross-built: libxslt/libexslt: extra-cross-deps.

    # kactivitymanagerd's src/utils/range.h (and Activities.cpp) #include
    # <boost/range/adaptor/filtered.hpp> -- libboost-dev IS installed in
    # the image (Dockerfile:74, Dockerfile.build:300, with an explicit
    # anticipatory comment at Dockerfile.build:33 naming this exact
    # package), but that's irrelevant here: Boost is header-only, so
    # there's no .so to cross-link against and no find_package(Boost)
    # CMake-cache lookup redirecting anything -- the ONLY include path
    # _qt6_cross_env() puts on the compile line is -I{target}/usr/include
    # (CXXFLAGS), and the container-native /usr/include/boost was never
    # copied there, same gap as libical/libxslt/canberra above. Confirmed
    # directly: the failing g++ invocation's -isystem/-I flags reference
    # only {target}/usr/include and the Qt6/KF6 cross prefixes, nothing
    # under the container's own /usr/include. Header-only (no ABI/.so
    # surface at all for the parts kactivitymanagerd uses), so a straight
    # copytree is the complete fix, not just a stopgap.
    _boost_hdr_stamp = "kde-boost-header"
    if not _phase_done(_profile, _boost_hdr_stamp):
        _target_boost_include = os.path.join(target, "usr", "include", "boost")
        if not os.path.isdir(_target_boost_include):
            shutil.copytree("/usr/include/boost", _target_boost_include)
        _mark_done(_profile, _boost_hdr_stamp)
        log("Copied boost/ headers into target rootfs", color=GREEN)

    # Removed container copy (kde-pcap-sensors-header) -- now cross-built: libpcap + lm-sensors: rest-cross-deps.

    # KWin/Plasma's X11 and colour-management libraries are cross-built by
    # the kwin-cross-deps phase (and libXcursor by gtk3). Until RC4 this spot
    # copied each one's headers, .pc file and sometimes .so out of the build
    # container (eight stamp-guarded blocks, one per bug hit: libxcvt, epoxy +
    # lcms2 headers, XInput2, XTest, Xcursor, xkbfile, libwacom, gudev). Those container .pc
    # files point at usr/lib/x86_64-linux-gnu, so kwin linked the container's
    # libraries even after cross-converting. Fail loudly instead of copying.
    _require_cross_pkgconfig(target, ("libxcvt", "epoxy", "lcms2", "xi", "xtst",
                                      "xcursor", "xkbfile", "gudev-1.0", "libwacom"),
                             "run --phase kwin-cross-deps (and gtk3 for xcursor)")
    # plasma-desktop's ConfigureChecks.cmake:5 looks up pkg-config variable
    # xkb_base from xkeyboard-config.pc to locate XKB layout data, and the
    # /usr/share/X11/xkb data it points at is needed for a working keyboard
    # layout at runtime too. Both come from the from-source xkeyboard-config
    # in rest-cross-deps; until 2026-11-14 a missing copy fell back to the
    # build container's Ubuntu xkb-data here (stamp
    # kde-plasma-desktop-xkeyboard-config, now unused).
    _require_xkeyboard_config(target, "kde")

    # Removed container copy (kde-kwin-icu-headers) -- now cross-built: ICU: icu phase.

    # Removed container copy (kde-canberra-header) -- now cross-built: libcanberra: rest-cross-deps.

    # prison's ZXing (config, header, .pc) is cross-built by desktop-cross-deps;
    # its pkg_extra points ZXing_DIR at {target}/usr/lib/cmake/ZXing.

    # Removed container copy (kde-qrencode-dmtx-headers) -- now cross-built: qrencode: extra-cross-deps; libdmtx: rest-cross-deps.

    # networkmanager-qt's pkg_search_module(libnm) used to be satisfied here by
    # apt-installing libnm-dev INTO THE BUILD CONTAINER mid-build and
    # overwriting the cross-built libnm.pc with Ubuntu's, so NetworkManager-qt
    # linked the container's libnm. The networkmanager phase cross-builds
    # libnm (-Dlibdir=lib); _require_cross_pkgconfig() above checks it.

    # Removed container copy (kde-modemmanager-pc) -- now cross-built: ModemManager/libmm-glib: extra-cross-deps (this block apt-got modemmanager-dev mid-build and overwrote ModemManager.pc).

    # Removed container copy (kde-lmdb-header) -- now cross-built: lmdb: extra-cross-deps.

    # Removed container copy (kde-libsecret-pc) -- now cross-built: libsecret: desktop-cross-deps; glib: glib phase; libgcrypt/gpg-error: rest-cross-deps; libselinux is not used (SELinux is disabled everywhere).

    # Removed container copy (kde-polkit-gobject-pc) -- now cross-built: polkit: polkit phase (checked by _require_cross_pkgconfig above).

    # Removed container copy (kde-polkit-agent-pc) -- now cross-built: polkit: polkit phase.

    # Removed container copy (kde-gio-unix-header) -- now cross-built: gio-unix headers: glib phase.

    # qca-qt6 2.3.12 -- kwallet's crypto backend. The mirroring workaround
    # just below assumes this is already built into the target rootfs (a
    # leftover assumption from whatever seeded an earlier dev machine's
    # rootfs); a genuinely from-scratch target has nothing here yet, so
    # build it first, same cmake_install() pattern as qtkeychain/
    # pulseaudio-qt above. QCA's own CMakeLists picks the Qt6 flavor
    # (libqca-qt6.so, Qca-qt6/ headers) automatically once it finds our
    # target's Qt6 via CMAKE_PREFIX_PATH.
    _qca_stamp = "qca-2.3.12"
    if not _phase_done(_profile, _qca_stamp):
        env = _qt6_cross_env(target)
        _qca_ver = "2.3.12"
        _qca_url = f"https://download.kde.org/stable/qca/{_qca_ver}/qca-{_qca_ver}.tar.xz"
        _qca_tb  = os.path.join(sources(target), f"qca-{_qca_ver}.tar.xz")
        download(_qca_url, _qca_tb)
        _qca_bd  = os.path.join(BUILD_TMP, "qca")
        shutil.rmtree(_qca_bd, ignore_errors=True)
        extract(_qca_tb, _qca_bd)
        cmake_install(_qca_bd, f"{target}/usr",
            extra_args=[f"-DCMAKE_PREFIX_PATH={target}/usr",
                        "-DBUILD_WITH_QT6=ON",
                        "-DBUILD_TESTS=OFF", "-DBUILD_TESTING=OFF",
                        "-DBUILD_TOOLS=OFF",
                        # Both default to "auto" and got auto-enabled via the
                        # CONTAINER's own native openssl-dev/libsasl2-dev
                        # (same container-auto-detect bug class as mesa's
                        # -Dlibunwind=disabled above) -- but their headers
                        # (openssl/evp.h, sasl/sasl.h) aren't in the target
                        # rootfs yet, so the cross compiler can't find them:
                        # "fatal error: openssl/evp.h: No such file or
                        # directory" / "sasl/sasl.h: No such file or
                        # directory". qca-gnupg (already on) + qca-softstore
                        # + qca-logger give kwallet a working crypto backend
                        # without either.
                        "-DWITH_ossl_PLUGIN=no",
                        "-DWITH_cyrus-sasl_PLUGIN=no"],
            env=env, pkg_name="qca", pkg_version=_qca_ver, cross=True)
        _mark_done(_profile, _qca_stamp)
        log(f"qca-qt6 {_qca_ver} done.", color=GREEN)
    else:
        log("qca-qt6 already built — skipping", color=YELLOW)

    # qca-qt6 (built just above, or pre-existing in the target rootfs from
    # some earlier seeding) exports a Qca-qt6Targets.cmake that,
    # unlike every ECM-based KF6 package, hardcodes an absolute non-
    # relocatable `_IMPORT_PREFIX "/usr"` for both its .so
    # (IMPORTED_LOCATION) and its headers (INTERFACE_INCLUDE_DIRECTORIES),
    # instead of the standard CMake pattern computed relative to the
    # Targets.cmake file's own on-disk location. Running un-chrooted, that
    # literal "/usr/..." resolves against the *container's* real root, not
    # the target rootfs, so any later package that find_package()s Qca-qt6
    # (kwallet was first) dies with "the imported target ... references
    # the file ... but this file does not exist." Mirroring the real files
    # into the container's own real /usr at the same absolute paths is the
    # only fix available short of an actual chroot -- same idea as the
    # container-side libical/libhunspell copies above, just the other
    # direction (target -> container, since this specific package's own
    # export is what's broken, not a container-side gap).
    #
    # NOT stamped, deliberately: `podman run --rm` starts a brand-new,
    # ephemeral container on every single invocation of this pipeline, so
    # anything written to the container's own real filesystem (as opposed
    # to the bind-mounted /mnt) never survives to the next run. A prior
    # version of this fix stamped it via the normal (persistent, /mnt-
    # backed) _phase_done/_mark_done mechanism, which marked it "done"
    # forever after the first run's container -- every subsequent run then
    # saw a fresh container with none of the mirrored files, but skipped
    # rewriting them anyway, and this exact error came right back. Just
    # always redo it; it's a handful of file copies, not a rebuild.
    qca_so_glob = os.path.join(target, "usr", "lib", "libqca-qt6.so*")
    qca_so_files = glob.glob(qca_so_glob)
    qca_include = os.path.join(target, "usr", "include", "Qca-qt6")
    if not qca_so_files or not os.path.isdir(qca_include):
        err(f"qca-qt6 not found under {target}/usr (expected {qca_so_glob} and "
            f"{qca_include}) -- can't mirror it into the container for the "
            "Qca-qt6Targets.cmake absolute-path workaround.")
    for f in qca_so_files:
        # A container that persists between runs (the cloud real run) still
        # has the previous copies; copy2 of a symlink onto an existing path
        # raises FileExistsError.
        _dst = os.path.join("/usr/lib", os.path.basename(f))
        if os.path.lexists(_dst):
            os.remove(_dst)
        shutil.copy2(f, _dst, follow_symlinks=False)
    dest_include = "/usr/include/Qca-qt6"
    if os.path.isdir(dest_include):
        shutil.rmtree(dest_include)
    shutil.copytree(qca_include, dest_include)
    log(f"Mirrored qca-qt6 ({len(qca_so_files)} .so file(s) + headers) "
        "into the container's real /usr", color=GREEN)
    # Purge stale KF6/KDE cmake configs installed by Ubuntu packages into the
    # build root's multiarch cmake path — they carry wrong versions (e.g. 6.6.0)
    # that cmake prefers over our freshly built KF6_VER ones.
    if not _phase_done(_profile, "kde-cmake-purge"):
        multiarch_cmake = os.path.join(target, f"usr/lib/{MULTIARCH_TRIPLET}/cmake")
        if os.path.isdir(multiarch_cmake):
            for entry in os.listdir(multiarch_cmake):
                if any(entry.startswith(p) for p in ("KF6", "KDE", "KDecoration", "Plasma", "KWin")):
                    shutil.rmtree(os.path.join(multiarch_cmake, entry), ignore_errors=True)
            log("Purged stale KF6/KDE cmake configs from multiarch path", color=YELLOW)
        _mark_done(_profile, "kde-cmake-purge")
    env = _qt6_cross_env(target)

    # kguiaddons (Tier 0, built via the kf6 loop below) hard-requires
    # PlasmaWaylandProtocols >= 1.15.0 via find_package(), which is neither
    # an apt package nor built anywhere else in this pipeline -- just XML
    # Wayland protocol definitions + a CMake export, no C++ compilation.
    # Needs extra-cmake-modules already installed to configure, so build
    # that first (idempotent -- _kde_pkg skips it via its own stamp when
    # the kf6 loop below reaches it again).
    _kde_pkg("extra-cmake-modules", KF6_VER, KF6_URL, target, env)
    # Bumped 1.22.0 -> 1.23.0 (RC4/FNDE, 2026-10-19): libkscreen's kwayland
    # backend (waylandoutputdevicemode.cpp) calls
    # kde_output_device_mode_v2.release, a request plasma-wayland-protocols'
    # own kde-output-device-v2.xml only adds at since="26" -- confirmed by
    # downloading 1.23.0's real XML directly, that request is entirely
    # absent from 1.22.0's copy (not a flags/env issue, wayland-scanner
    # correctly generated a header from whatever protocol version it was
    # given, that header just never had this symbol to give). Real version
    # floor KDE 6.8's libkscreen raised, same bug class as the WAYLAND_VER
    # bump above.
    _pwp_stamp = "plasma-wayland-protocols-1.23.0"
    if not _phase_done(_profile, _pwp_stamp):
        _pwp_ver = "1.23.0"
        _pwp_url = f"https://download.kde.org/stable/plasma-wayland-protocols/plasma-wayland-protocols-{_pwp_ver}.tar.xz"
        _pwp_tb  = os.path.join(sources(target), f"plasma-wayland-protocols-{_pwp_ver}.tar.xz")
        download(_pwp_url, _pwp_tb)
        _pwp_bd  = os.path.join(BUILD_TMP, "plasma-wayland-protocols")
        shutil.rmtree(_pwp_bd, ignore_errors=True)
        extract(_pwp_tb, _pwp_bd)
        cmake_install(_pwp_bd, f"{target}/usr",
            extra_args=[f"-DCMAKE_PREFIX_PATH={target}/usr"],
            env=env, pkg_name="plasma-wayland-protocols", pkg_version=_pwp_ver, cross=True)
        _mark_done(_profile, _pwp_stamp)
        log(f"plasma-wayland-protocols {_pwp_ver} done.", color=GREEN)
    else:
        log("plasma-wayland-protocols already built — skipping", color=YELLOW)

    kf6 = [
        # Tier 0 — no KF6 deps
        "extra-cmake-modules",
        "karchive", "kcodecs", "kcoreaddons", "kdbusaddons",
        "kguiaddons", "ki18n", "kitemmodels", "kitemviews",
        "kunitconversion",      # required by plasma5support
        "kwidgetsaddons", "kwindowsystem",
        # kidletime moved up from its original Tier 8 spot: it only needs
        # kcoreaddons, but baloo (Tier 6) hard-requires KF6::IdleTime via
        # find_package(KF6 ... COMPONENTS IdleTime) -- built this late it
        # failed baloo's configure with "Missing required components: IdleTime".
        "kidletime",
        "threadweaver",         # KF6ThreadWeaver: job-queue threading helper, no KF6 deps
        "kplotting",            # KF6Plotting: 2D plotting widgets, no KF6 deps
        # oxygen-icons has its own release schedule, well behind KF6_VER --
        # built separately below, not through this KF6_URL/KF6_VER loop.
        "ktexttemplate",        # KF6TextTemplate: Django-style templating, Qt6-only deps
        "kdnssd",               # KF6DNSSD: zeroconf/mDNS service discovery
        "kcalendarcore",        # KF6CalendarCore: iCal data model, Qt6-only deps
        # kmime is released via Gear (release-service), not the Frameworks
        # train -- confirmed absent from download.kde.org/stable/frameworks/
        # 6.24/ entirely; its real tarball is kmime-{GEAR_VER}.tar.xz. Built
        # separately below, same as oxygen-icons/kirigami-addons.
        "bluez-qt",             # KF6BluezQt: Bluetooth stack; required by bluedevil
        "kimageformats",        # extra QImage plugins (karchive, kcoreaddons)
        # Tier 1 — depend on Tier 0
        "kconfig", "kdoctools",   # kdoctools: docbook/man page generator; required by plasma-desktop
        "kcontacts",            # KF6Contacts: vCard/address-book data model (kcodecs, kconfig)
        "kuserfeedback",        # KF6UserFeedback: opt-in telemetry framework (kconfig, kitemmodels)
        # Tier 2 — depend on kconfig
        "kcolorscheme", "kauth",
        "kpeople",              # KF6People: contact aggregation (kcontacts, kitemmodels)
        # Tier 3 — depend on kauth/kcolorscheme
        "kconfigwidgets",
        # Tier 4 — knotifications must precede kjobwidgets
        "kcompletion", "kglobalaccel", "kcrash", "knotifications",
        "kjobwidgets", "sonnet", "kpackage", "kservice",
        # Tier 5 — breeze-icons required by kiconthemes
        "breeze-icons", "kiconthemes", "kxmlgui", "solid",
        # Tier 6
        "kbookmarks", "kio", "kfilemetadata",
        "baloo",                # KF6Baloo: file indexer/desktop search (kfilemetadata, kio, kservice)
        "kdav",                 # KF6DAV: WebDAV client library (kio)
        "syndication",          # KF6Syndication: RSS/Atom parsing (kcodecs, kcoreaddons, kio)
        # Tier 7
        "ktextwidgets", "knotifyconfig", "kparts", "kwallet",
        # Tier 8 — kirigami must precede ksvg (KirigamiPlatform dep)
        "kirigami", "kdeclarative", "ksvg",
        "kstatusnotifieritem",  # kidletime moved to Tier 0 above
        "qqc2-desktop-style",  # QQC2 desktop style; required by plasma-desktop
        # frameworkintegration moved after knewstuff below: it hard-requires
        # KF6NewStuffCore (find_package(KF6 ... COMPONENTS NewStuffCore)),
        # which knewstuff wasn't providing yet at this position in the list --
        # failed with "Could not find a package configuration file provided
        # by KF6NewStuffCore".
        # Tier 9 — kcmutils required by kwin/plasma; kholidays required by knighttime; attica required by knewstuff
        "kcmutils", "kholidays", "attica", "knewstuff", "krunner",
        "frameworkintegration", # Qt platform theme plugin: KDE file dialogs/theming in Qt apps (kiconthemes, kirigami, knotifications, knewstuff)
        # Tier 10 — required by plasma-workspace / plasma-nm
        "prison",              # KF6Prison: barcode/QR generator (required by plasma-workspace)
        "syntax-highlighting",  # KF6SyntaxHighlighting: required by ktexteditor
        "ktexteditor",         # KF6TextEditor: text editor component (required by plasma-workspace)
        "kded",                # KF6KDED: KDE daemon infrastructure (required by plasma-workspace)
        "kpty",                # KF6Pty: pseudo-terminal support. Hard requirement
                               # of konsole and kwrited -- no terminal emulator can
                               # be built without it.
        "kdesu",                # KF6Su: framework-level privilege escalation (kpty, kservice, kiconthemes)
        "networkmanager-qt",   # KF6NetworkManagerQt: REQUIRED by plasma-workspace on Linux
        "modemmanager-qt",     # KF6ModemManagerQt: required by plasma-nm for mobile broadband
        "kquickcharts",        # KF6QuickCharts: required by plasma-pa (volume applet charts)
        "purpose",             # KF6Purpose: sharing/intent framework (required by Discover)
    ]
    for mod in kf6:
        _kde_pkg(mod, KF6_VER, KF6_URL, target, env)

    # oxygen-icons — legacy icon theme shipped alongside breeze-icons, but
    # unlike everything else in `kf6` it is not part of the Frameworks
    # release train at all: it ships flat at its own dedicated download path
    # with its own far-slower version numbering (still 6.2.0 as of the
    # 6.24/6.6.6 LTS line) -- confirmed via the actual directory listing at
    # download.kde.org/stable/oxygen-icons/, same pattern as kirigami-addons
    # and pulseaudio-qt below.
    _kde_pkg("oxygen-icons", "6.2.0",
             "https://download.kde.org/stable/oxygen-icons",
             target, env)

    # kmime (KF6Mime: MIME/RFC822 message parsing) -- released via Gear
    # (release-service), not Frameworks; see the comment left in the kf6
    # list above. Depends only on kcodecs/kconfig, both already built above.
    _kde_pkg("kmime", GEAR_VER, GEAR_URL, target, env)

    # Removed container copy (kde-spectacle-tesseract-leptonica-headers) -- now cross-built: tesseract + leptonica: rest-cross-deps.

    # Removed container copy (kde-spectacle-libarchive-headers) -- now cross-built: libarchive: extra-cross-deps.

    # HWY (Google Highway, SIMD dispatch library) -- kquickimageeditor
    # 0.7.0 added a real new feature (src/annotations/stackblur.cpp, a
    # runtime-dispatched SIMD stack-blur for the annotation editor) that
    # unconditionally does find_package(HWY 1.3.0 REQUIRED) -- confirmed
    # by reading the actual source: it uses hwy::AlignedVector,
    # HWY_EXPORT_T/HWY_DYNAMIC_POINTER_T dynamic dispatch, hwy::IsAligned,
    # etc, not just a probe. The CMakeLists.txt even carries an explicit
    # "Overriding REQUIRED_HWY_VERSION is not officially supported"
    # comment, unlike the genuinely-defensive floors patched down
    # elsewhere in this phase (xdg-desktop-portal-kde's pipewire,
    # spectacle's own opencv) -- so lowering the floor here is NOT the
    # same kind of safe move; this is a real API-level requirement.
    # Ubuntu 24.04's libhwy-dev is only 1.0.7 (too old, confirmed via
    # apt-cache policy). Unlike libei (krdp, skipped above) or gtk+-3.0
    # (kde-gtk-config, skipped above), HWY has zero external dependencies
    # -- it's a standalone header+compiled SIMD library, pure C++, no
    # system integration -- so building it from source is proportionate
    # here where it wasn't there. Built once via the same cmake_install()
    # cross pattern as qca-qt6/qcoro/pulseaudio-qt above; tests/examples/
    # contrib (which would want system gtest) are disabled since only the
    # core `hwy::hwy` target kquickimageeditor links against is needed.
    _hwy_stamp = "hwy-1.3.0"
    if not _phase_done(_profile, _hwy_stamp):
        env = _qt6_cross_env(target)
        _hwy_ver = "1.3.0"
        _hwy_url = f"https://github.com/google/highway/archive/refs/tags/{_hwy_ver}.tar.gz"
        _hwy_tb  = os.path.join(sources(target), f"highway-{_hwy_ver}.tar.gz")
        download(_hwy_url, _hwy_tb)
        _hwy_bd  = os.path.join(BUILD_TMP, "highway")
        shutil.rmtree(_hwy_bd, ignore_errors=True)
        extract(_hwy_tb, _hwy_bd)
        cmake_install(_hwy_bd, f"{target}/usr",
            extra_args=[f"-DCMAKE_PREFIX_PATH={target}/usr",
                        "-DBUILD_TESTING=OFF",
                        "-DHWY_ENABLE_TESTS=OFF",
                        "-DHWY_ENABLE_EXAMPLES=OFF",
                        "-DHWY_ENABLE_CONTRIB=OFF",
                        "-DHWY_ENABLE_INSTALL=ON"],
            env=env, pkg_name="hwy", pkg_version=_hwy_ver, cross=True)
        _mark_done(_profile, _hwy_stamp)
        log(f"HWY (Highway) {_hwy_ver} done.", color=GREEN)
    else:
        log("HWY (Highway) already built — skipping", color=YELLOW)

    # kquickimageeditor -- required by spectacle (screenshot tool) for its
    # image-editing capability. Own release schedule, own dedicated flat
    # download path, same pattern as kirigami-addons/oxygen-icons/kmime
    # above. Bumped 0.6.2.1 -> 0.7.0.1: spectacle in genuinely-latest
    # Plasma 6.8.0 now does find_package(KQuickImageEditor 0.7 REQUIRED),
    # confirmed via the real configure error ("compatible with requested
    # version 0.7" vs the installed 0.6.2) -- 0.7.0.1 is the current
    # release on download.kde.org/stable/kquickimageeditor/. NOTE:
    # _kde_pkg()'s stamp is keyed only on package name (kde-pkg-
    # kquickimageeditor), not version, so the stale 0.6.2.1 stamp from
    # the old pin had to be deleted manually on both build machines to
    # force this rebuild -- bumping the version string alone would have
    # silently kept skipping as "already built". Needs HWY (built just
    # above) for its SIMD stack-blur annotation feature.
    _kde_pkg("kquickimageeditor", "0.7.0.1",
             "https://download.kde.org/stable/kquickimageeditor",
             target, env)

    # libdisplay-info 0.3.0 -- kwin hard-requires >= 0.2.0 via pkg-config;
    # Ubuntu 24.04 only packages 0.1.1 (too old), so build from source like
    # layer-shell-qt above. Not a KDE project (freedesktop.org/emersion),
    # plain meson, no Qt dependency -- installs straight into the target
    # since kwin (built into the target) links against it at runtime.
    _ldi_stamp = "libdisplay-info-0.3.0"
    if not _phase_done(_profile, _ldi_stamp):
        _ldi_ver = "0.3.0"
        _ldi_url = (f"https://gitlab.freedesktop.org/emersion/libdisplay-info/"
                    f"-/archive/{_ldi_ver}/libdisplay-info-{_ldi_ver}.tar.gz")
        _ldi_tb  = os.path.join(sources(target), f"libdisplay-info-{_ldi_ver}.tar.gz")
        download(_ldi_url, _ldi_tb)
        _ldi_bd  = os.path.join(BUILD_TMP, "libdisplay-info")
        shutil.rmtree(_ldi_bd, ignore_errors=True)
        extract(_ldi_tb, _ldi_bd)
        meson_install(_ldi_bd, f"{target}/usr", env=env,
            pkg_name="libdisplay-info", pkg_version=_ldi_ver,
            cross_file=_meson_cross_file())
        _mark_done(_profile, _ldi_stamp)
        log(f"libdisplay-info {_ldi_ver} done.", color=GREEN)
    else:
        log("libdisplay-info already built — skipping", color=YELLOW)

    # QCoro6 -- plasma-workspace hard-requires it (find_package(QCoro6)) for
    # C++20 coroutine support wrapping Qt's async APIs. Not a KDE project
    # (github.com/qcoro/qcoro, formerly danvratil/qcoro), not in apt at
    # all. Its own qcoro_find_qt() macro auto-detects Qt6 over Qt5, no
    # explicit flag needed -- only trims examples/tests to keep it lean.
    _qcoro_stamp = "qcoro-0.13.0"
    if not _phase_done(_profile, _qcoro_stamp):
        _qcoro_ver = "0.13.0"
        _qcoro_url = f"https://github.com/qcoro/qcoro/archive/refs/tags/v{_qcoro_ver}.tar.gz"
        _qcoro_tb  = os.path.join(sources(target), f"qcoro-{_qcoro_ver}.tar.gz")
        download(_qcoro_url, _qcoro_tb)
        _qcoro_bd  = os.path.join(BUILD_TMP, "qcoro")
        shutil.rmtree(_qcoro_bd, ignore_errors=True)
        extract(_qcoro_tb, _qcoro_bd)
        cmake_install(_qcoro_bd, f"{target}/usr",
            extra_args=[f"-DCMAKE_PREFIX_PATH={target}/usr",
                        "-DQCORO_BUILD_EXAMPLES=OFF",
                        "-DQCORO_BUILD_TESTING=OFF",
                        # Qt6WebSockets was never built as part of our
                        # custom Qt6 (not needed by anything else in this
                        # pipeline) -- QCoro defaults this component ON,
                        # which then hard-fails Qt6's own find_package()
                        # for a component that plain doesn't exist here.
                        "-DQCORO_WITH_QTWEBSOCKETS=OFF"],
            env=env, pkg_name="qcoro", pkg_version=_qcoro_ver, cross=True)
        _mark_done(_profile, _qcoro_stamp)
        log(f"QCoro {_qcoro_ver} done.", color=GREEN)
    else:
        log("QCoro already built — skipping", color=YELLOW)

    # polkit-qt-1 (PolkitQt6-1) -- plasma-workspace's region/language KCM
    # talks to its localegen helper over this. KDE project, own release
    # schedule (download.kde.org/stable/polkit-qt-1/), defaults to Qt5
    # unless QT_MAJOR_VERSION=6 is passed explicitly -- Ubuntu only
    # packages the Qt5 build (libpolkit-qt5-1-dev), no Qt6 apt package
    # exists at all.
    _pqt_stamp = "polkit-qt-1-0.201.1"
    if not _phase_done(_profile, _pqt_stamp):
        _pqt_ver = "0.201.1"
        _pqt_url = f"https://download.kde.org/stable/polkit-qt-1/polkit-qt-1-{_pqt_ver}.tar.xz"
        _pqt_tb  = os.path.join(sources(target), f"polkit-qt-1-{_pqt_ver}.tar.xz")
        download(_pqt_url, _pqt_tb)
        _pqt_bd  = os.path.join(BUILD_TMP, "polkit-qt-1")
        shutil.rmtree(_pqt_bd, ignore_errors=True)
        extract(_pqt_tb, _pqt_bd)
        cmake_install(_pqt_bd, f"{target}/usr",
            extra_args=[f"-DCMAKE_PREFIX_PATH={target}/usr",
                        "-DQT_MAJOR_VERSION=6",
                        "-DBUILD_EXAMPLES=OFF", "-DBUILD_TEST=OFF"],
            env=env, pkg_name="polkit-qt-1", pkg_version=_pqt_ver, cross=True)
        _mark_done(_profile, _pqt_stamp)
        log(f"polkit-qt-1 {_pqt_ver} done.", color=GREEN)
    else:
        log("polkit-qt-1 already built — skipping", color=YELLOW)

    plasma = [
        # plasma-activities must precede libplasma
        "plasma-activities", "plasma-activities-stats",
        # kactivitymanagerd is the *daemon* behind plasma-activities' client
        # libs. plasmashell hard-aborts shell load if it is not running
        # ("Aborting shell load: The activity manager daemon ... is not
        # running"), leaving a black screen with only a cursor -- so it is
        # mandatory, not optional. Ships in the Plasma release alongside the
        # libs, and must stay version-matched to them.
        "kactivitymanagerd",
        # libplasma (was plasma-framework in KF5) ships with Plasma release.
        # Must precede milou below: milou's own CMakeLists find_package()s
        # "Plasma" (provided by libplasma) directly, failed with "Could not
        # find a package configuration file provided by Plasma" when milou
        # was built first.
        "libplasma",
        # milou provides the org.kde.milou QML module that KWin's Overview
        # effect imports. Without it the effect fails at runtime with
        # 'module "org.kde.milou" is not installed' -- a visible desktop
        # feature breaking, not an optional extra.
        "milou",
        # kdecoration provides KDecoration3; kwayland requires wayland >= 1.24 (now built)
        # libkscreen provides KF6Screen required by kscreenlocker; must come first
        # knighttime and kscreenlocker are required by kwin
        "kdecoration", "kwayland", "libkscreen",
        # layer-shell-qt must be built from source (via this same loop, at
        # PLASMA_VER) before kscreenlocker: the apt/system package build
        # (was 6.6.5) is ABI-incompatible with our self-built Qt 6.10.3's
        # private API. The fix is building from source against our own Qt,
        # not any particular version number -- confirmed layer-shell-qt-
        # {PLASMA_VER}.tar.xz is published for every Plasma point release,
        # so this stays correct across the 6.7.2 -> 6.6.6 LTS pin.
        "layer-shell-qt",
        "knighttime", "kscreenlocker",
        "libksysguard",        # KSysGuard libs: required by ksystemstats and optional in plasma-workspace
        # kglobalacceld: separate repo/package from the KF6 kglobalaccel
        # library built above (KDE/kglobalacceld on GitHub, released with
        # Plasma at PLASMA_VER, not with Frameworks) -- it's the actual
        # global-shortcut daemon binary. kwin hard-requires it via
        # find_package(KGlobalAccelD), which the kglobalaccel library alone
        # never provides.
        "kglobalacceld",
        # union: Plasma 6's QML styling/theming engine. The old "no release
        # tarball exists" note below this list (now removed) was true for the
        # 6.6.6 LTS pin this pipeline used to track, but plasma-workspace at
        # genuinely-latest 6.8.0 hard-requires it (find_package(Union 6.8.0)
        # in its CMakeLists.txt, confirmed by the actual configure failure).
        # Checked download.kde.org/stable/plasma/6.8.0/ directly: union-6.8.0.tar.xz
        # is now published there, same PLASMA_URL/PLASMA_VER pattern as every
        # other entry in this list, so no special-case URL/version needed.
        "union",
        "kwin", "plasma-workspace", "plasma5support", "plasma-desktop",
        "plasma-nm", "plasma-pa", "powerdevil", "breeze",
        "systemsettings", "plasma-integration", "kdeplasma-addons",
        "ksystemstats", "kscreen",
        # plasma-login-manager (PLM / "plasmalogin"): SmechOS's actual
        # display manager (phase_plasma_configure, below). Needs
        # plasma-workspace (LibKWorkspace, LibKLookAndFeel), layer-shell-qt,
        # and libkscreen (KF6Screen) -- all already built above in this same
        # list, so it goes last. Previously never built by any phase at all
        # (sourced out-of-band every time before this) -- that gap is what
        # left RC4's first genuinely cross-compiled rootfs with no display
        # manager and no path to a desktop. See _patch_plasma_login_manager()
        # for the three patches applied (one real upstream DRM-master/VT-
        # switch fix, two cosmetic Fedora-packaging ones).
        "plasma-login-manager",
        # --- Tier 11: standalone apps/KCMs that plug into an already-built
        # plasma-workspace/systemsettings. Order among these mostly does not
        # matter -- their real dependencies (kio, kcmutils, kwallet, ...) are
        # all Tier 0-10 above -- except where noted.
        "kde-cli-tools",        # kdesu, kioclient6, KDE URL/mime helpers
        "polkit-kde-agent-1",   # PolicyKit auth agent; no prompts at all without it
        "kwrited",              # writes to ptys (kpty); "wall"-style message daemon
        "kwallet-pam",          # unlocks kwallet automatically at login (PAM module)
        "ksshaskpass",          # SSH passphrase prompt via kwallet
        "kmenuedit",            # application-menu editor
        # kinfocenter deliberately NOT built: hard-requires find_package(Qt6
        # COMPONENTS Graphs) (CMakeLists.txt:29/20) for its benchmark/sensor
        # graph widgets. Qt Graphs is not one of phase_qt_deps' own Qt6
        # submodules, and building it standalone here hit a genuine Qt-
        # internal plumbing gap, not a simple missing-header/lib copy:
        # its native "host" pass fails with 'Unknown CMake command
        # "qt_internal_add_shaders"' -- that function is exported by
        # qtshadertools' PRIVATE CMake API, which the shared host_install
        # prefix (built as a minimal moc/rcc/etc. tool install for the
        # OTHER Qt6 modules) never exposes. Standing up real Qt-internal
        # private-API plumbing for one standalone module is a project of
        # its own, not a build-error fix -- and kinfocenter is just the
        # standalone "About this System" info page (#8), nothing else
        # depends on it. Same tracked-gap posture as kde-gtk-config/
        # flatpak-kcm/wacomtablet below.
        "plasma-systemmonitor", # system monitor (needs libksysguard/ksystemstats above)
        "drkonqi",              # crash handler; crashes are currently silent
        "print-manager",        # printing configuration (needs libcups2-dev)
        "bluedevil",            # Bluetooth applet/KCM (needs bluez-qt above)
        # kpipewire must precede xdg-desktop-portal-kde: the portal's own
        # CMakeLists.txt does find_package(KPipeWire) with TYPE REQUIRED (no
        # feature flag), so KPipeWire's own CMake config must already exist
        # in the target by the time xdg-desktop-portal-kde configures.
        # libpipewire-0.3-dev is now installed (see Dockerfile) -- confirmed
        # via `dpkg -l` it was never present at all before, which is also
        # why both of these were previously tracked as known-skip gaps
        # further down this list's "Known to need system deps" section.
        "kpipewire",
        # krdp (Plasma's RDP remote-desktop *server* backend) deliberately
        # NOT built: its CMakeLists.txt does an unconditional
        # pkg_check_modules(Libei REQUIRED IMPORTED_TARGET libei-1.0>=1.6)
        # -- no feature flag gates it, confirmed by reading the file
        # directly, unlike kquickimageeditor's OpenCV gap which had a real
        # WITH_OPENCV fallback. Ubuntu 24.04's libei-dev candidate is only
        # 1.2.1 (confirmed via apt-cache policy), well under the 1.6 floor,
        # and there's no newer apt package to reach for -- cross-building
        # libei 1.6+ (its own meson project, pulling in libeis/liboeffis)
        # from source just for this one optional RDP server backend is a
        # project of its own, not a build-error fix. Nothing else in this
        # list depends on krdp. Same tracked-gap posture as kinfocenter's
        # Qt6Graphs gap above and kde-gtk-config/flatpak-kcm/wacomtablet
        # below.
        "xdg-desktop-portal-kde",  # portal backend; fixes portal errors + screen sharing (#11)
        # kwayland-integration deliberately NOT built: it's an unported
        # KF5/Qt5-only legacy package -- its CMakeLists.txt hard-requires
        # find_package(Qt5 ...) with no Qt6 option at all, confirmed true
        # even in upstream's current master branch (checked invent.kde.org
        # directly), not just our 6.6.6 pin. Plasma 6's own Qt6/QtWayland
        # stack plus layer-shell-qt (already built above) supersede what
        # this plugin did for Qt5-based apps; SmechOS never builds Qt5 at
        # all, so this package simply cannot be built here, by design.
        "qqc2-breeze-style",    # Breeze QQC2 style (needs kirigami/kiconthemes above)
        "plasma-browser-integration",  # native-messaging host for the KDE browser extension
        "plasma-welcome", "plasma-setup",  # first-run onboarding
        "plasma-workspace-wallpapers",     # extra wallpaper set, data-only
        # kgamma deliberately NOT built: genuinely removed from the Plasma
        # release tarballs by 6.8.0 -- confirmed via a real directory
        # listing of download.kde.org/stable/plasma/6.8.0/, no
        # kgamma-6.8.0.tar.xz exists there at all (the download step's
        # retries all 404, not a transient mirror issue). Standalone
        # gamma-correction KCM functionality was folded into kwin's own
        # display/color settings upstream during the 6.x cycle; this list
        # was written against an earlier Plasma 6 version where kgamma
        # still shipped separately, and the LTS-version pin removal (now
        # tracking genuinely-latest upstream) is what surfaced the gap.
        "plasma-firewall", "plasma-disks", "plasma-vault", "plasma-thunderbolt",
        "sddm-kcm", "plymouth-kcm",
        # Theme/decoration assets -- effectively data-only, safe this late
        "aurorae", "oxygen", "oxygen-sounds", "ocean-sound-theme",
        # breeze-grub deliberately NOT built: unlike every other package in
        # this list it ships no CMakeLists.txt at all -- it's just static
        # assets (background images, a font, mkfont.sh) meant to be copied
        # into place directly, not built. _kde_pkg()'s cmake_install() path
        # can't handle that, and it's a purely cosmetic GRUB boot-splash
        # theme (not required for a working desktop), so it's skipped
        # rather than writing one-off copy logic for it.
        "breeze-gtk", "breeze-plymouth",
        "plasma-sdk",           # developer tools (cuttlefish, kwin scripting console, ...)
        # --- Known to need system deps this container does not currently
        # provide -- listed for completeness (audit #14 Tier 3) but expect
        # the build to fail until Dockerfile.build grows the matching -dev
        # package. Not blockers for RC3; tracked as follow-up.
        # (kpipewire/krdp moved up above, next to xdg-desktop-portal-kde,
        # now that libpipewire-0.3-dev is installed -- no longer in this
        # tracked-gap bucket.)
        # kde-gtk-config deliberately NOT built: past the GSettingSchemas/
        # gsettings-desktop-schemas gap (now fixed, see the header-copy
        # stamp above), its real blocker is pkg_check_modules(REQUIRED
        # gtk+-3.0), confirmed via `cat gtk+-3.0.pc` to pull in a wide
        # transitive chain (gdk-3.0, atk, atk-bridge-2.0, cairo, cairo-
        # gobject, gdk-pixbuf-2.0, pango/pangoft2, fribidi, gio-unix-2.0)
        # none of which anything else in this pipeline needs -- wiring up
        # a whole second GUI toolkit's header/lib/.pc set just for this
        # one GTK-theme-sync KCM is a project of its own, not a build-
        # error fix. Known feature gap (Plasma theme won't auto-sync to
        # GTK3 apps), same tracked-gap posture as krdp/kinfocenter above.
        "flatpak-kcm",          # needs libflatpak-dev
        # wacomtablet deliberately NOT built: genuinely removed from the
        # Plasma release tarballs by 6.8.0, same as kgamma above -- no
        # wacomtablet-6.8.0.tar.xz exists on download.kde.org/stable/
        # plasma/6.8.0/ at all (confirmed via a real directory listing;
        # the download step's 5 retries all 404, not a mirror blip).
        # libwacom-dev is still installed in the Dockerfile (harmless,
        # and wacom tablet *driver* support -- xserver-xorg-input-wacom --
        # is unaffected either way), there's just no KCM tarball left to
        # consume it against in this release.
        # union now built for real above (moved next to kglobalacceld, right
        # before kwin/plasma-workspace which hard-require it) -- see the
        # comment there for why this changed from the old "no tarball" note.
        "spectacle",            # screenshot tool (#13): needs OpenCV >= 4.7,
                                 # kpipewire above for screen-recording, and
                                 # KF6Prison built with PrisonScanner (WITH_ZXING=ON
                                 # + zxing-cpp) for the QR/barcode reader -- the
                                 # prison entry above builds -DWITH_ZXING=OFF.
    ]
    # kirigami-addons has its own release schedule; tarballs sit flat in the dir
    _kde_pkg("kirigami-addons", "1.12.1",
             "https://download.kde.org/stable/kirigami-addons",
             target, env)

    # Removed container copy (kde-libpulse-pc) -- now cross-built: libpulse: rest-cross-deps.

    # pulseaudio-qt — required by plasma-pa; own versioning, not part of KF6/Plasma tarballs
    _paq_stamp = "pulseaudio-qt-1.8.1"
    if not _phase_done("smechos-plasma-live", _paq_stamp):
        _paq_ver = "1.8.1"
        _paq_tb  = os.path.join(sources(target), f"pulseaudio-qt-{_paq_ver}.tar.xz")
        download(f"https://download.kde.org/stable/pulseaudio-qt/pulseaudio-qt-{_paq_ver}.tar.xz", _paq_tb)
        _paq_bd  = os.path.join(BUILD_TMP, "pulseaudio-qt")
        shutil.rmtree(_paq_bd, ignore_errors=True)
        extract(_paq_tb, _paq_bd)
        cmake_install(_paq_bd, f"{target}/usr",
            extra_args=[f"-DCMAKE_PREFIX_PATH={target}/usr",
                        "-DBUILD_TESTING=OFF"],
            env=env, pkg_name="pulseaudio-qt", pkg_version=_paq_ver, cross=True)
        _mark_done("smechos-plasma-live", _paq_stamp)
        log(f"pulseaudio-qt {_paq_ver} done.", color=GREEN)
    else:
        log("pulseaudio-qt already built — skipping", color=YELLOW)

    # qtkeychain 0.16.0 — required by plasma-nm for secure credential storage.
    # This build genuinely completed (verified via journalctl: full ninja
    # build + "cmake --install" placing Qt6KeychainConfig.cmake under
    # {target}/usr/lib/cmake/Qt6Keychain/) back on 2026-10-17, yet
    # plasma-nm's configure failed now with that exact file missing from the
    # target rootfs -- confirmed via `find` that the whole
    # usr/lib/cmake/Qt6Keychain directory no longer exists, while the .so
    # and headers installed in the same pass are still present. Root cause
    # of the disappearance not isolated (persistent /mnt/smechos_build_root
    # across many container runs over 2+ days; no code path here deletes
    # lib/cmake/* ), but the stamp trusting "built once" instead of "still
    # installed" is what let it bite silently. Guard on the actual
    # find_package() target file, not just the stamp, so this self-heals
    # regardless of cause.
    _qtkeychain_stamp = "qtkeychain-0.16.0"
    _qtkeychain_cfg = os.path.join(target, "usr", "lib", "cmake", "Qt6Keychain", "Qt6KeychainConfig.cmake")
    if not (_phase_done("smechos-plasma-live", _qtkeychain_stamp) and os.path.isfile(_qtkeychain_cfg)):
        _qk_ver = "0.16.0"
        _qk_url = f"https://github.com/frankosterfeld/qtkeychain/archive/refs/tags/{_qk_ver}.tar.gz"
        _qk_tb  = os.path.join(sources(target), f"qtkeychain-{_qk_ver}.tar.gz")
        download(_qk_url, _qk_tb)
        _qk_bd  = os.path.join(BUILD_TMP, "qtkeychain")
        shutil.rmtree(_qk_bd, ignore_errors=True)
        extract(_qk_tb, _qk_bd)
        cmake_install(_qk_bd, f"{target}/usr",
            extra_args=[f"-DCMAKE_PREFIX_PATH={target}/usr",
                        "-DBUILD_TESTING=OFF",
                        "-DBUILD_WITH_QT6=ON",
                        "-DLIBSECRET_SUPPORT=OFF"],  # avoid libsecret dep
            env=env, pkg_name="qtkeychain", pkg_version=_qk_ver, cross=True)
        _mark_done("smechos-plasma-live", _qtkeychain_stamp)
        log(f"qtkeychain {_qk_ver} done.", color=GREEN)
    else:
        log("qtkeychain already built — skipping", color=YELLOW)

    # Removed container copy (kde-pipewire-headers) -- now cross-built: pipewire: extra-cross-deps.

    # Removed container copy (kde-kpipewire-ffmpeg-libva-headers-v4) -- now cross-built: ffmpeg/libva: media-cross-deps and desktop-cross-deps.

    # krdp's FreeRDP/WinPR (libs, headers, CMake configs, .pc, winpr tools) are
    # cross-built by media-cross-deps; krdp's pkg_extra points at
    # {target}/usr/lib/cmake/{FreeRDP3,WinPR3,FreeRDP-Server3}.

    # Removed container copy (kde-plymouth-kcm-headers) -- now cross-built: plymouth: rest-cross-deps.

    # kde-gtk-config's own bundled cmake/modules/FindGSettingSchemas.cmake
    # does find_path(GLIB_SCHEMAS_DIR org.gnome.desktop.interface.gschema.xml
    # HINTS ${PC_GLIB2_PREFIX}/share PATH_SUFFIXES glib-2.0/schemas) --
    # PC_GLIB2_PREFIX resolves to the target sysroot's /usr (via
    # PKG_CONFIG_SYSROOT_DIR rewriting glib-2.0.pc's prefix var, same as
    # every other pkg-config lookup in this pipeline), but
    # gsettings-desktop-schemas (already installed in the Dockerfile) was
    # never copied there -- same gap pattern, just a pure data/XML package
    # with no .so/.pc of its own to also copy.
    _gschemas_stamp = "kde-gtk-config-gsettings-schemas"
    if not _phase_done(_profile, _gschemas_stamp):
        _dst_schemas = os.path.join(target, "usr", "share", "glib-2.0", "schemas")
        if not os.path.isdir(_dst_schemas):
            shutil.copytree("/usr/share/glib-2.0/schemas", _dst_schemas)
        _mark_done(_profile, _gschemas_stamp)
        log("Copied GSettings desktop schemas into target rootfs", color=GREEN)

    # Removed container copy (kde-flatpak-kcm-flatpak-ostree-headers) -- now cross-built: flatpak-fwupd-cross-deps.

    for mod in plasma:
        _kde_pkg(mod, PLASMA_VER, PLASMA_URL, target, env)

    # KDE Gear apps -- separate version series from Plasma/KF6 (see GEAR_VER above)
    gear = [
        "konsole",   # terminal emulator (#9); needs kpty above, plus kdoctools
                     # for its handbook -- see the kdoctools DocBook catalog
                     # note on _kde_pkg's XDG_DATA_DIRS/XML_CATALOG_FILES handling.
        # Tier 1 apps: every hard dependency is already in the target. Each is
        # built non-fatally below, so one failing app doesn't block the others.
        "baloo-widgets", "kio-extras", "dolphin", "ark", "kate", "kcalc",
        "kdialog", "kfind", "filelight", "kwalletmanager", "kcharselect",
        "gwenview",  # also needs exiv2, built just before this loop
    ]

    # exiv2: gwenview's metadata library, not in the target yet.
    _exiv2_stamp = "exiv2-0.28.3"
    if not _phase_done(_profile, _exiv2_stamp):
        try:
            _ex_ver = "0.28.3"
            _ex_tb = os.path.join(sources(target), f"exiv2-{_ex_ver}.tar.gz")
            download(f"https://github.com/Exiv2/exiv2/archive/refs/tags/v{_ex_ver}.tar.gz", _ex_tb)
            _ex_bd = os.path.join(BUILD_TMP, "exiv2")
            shutil.rmtree(_ex_bd, ignore_errors=True)
            extract(_ex_tb, _ex_bd)
            cmake_install(_ex_bd, f"{target}/usr",
                extra_args=[f"-DCMAKE_PREFIX_PATH={target}/usr",
                            "-DEXIV2_ENABLE_NLS=OFF", "-DEXIV2_BUILD_SAMPLES=OFF",
                            "-DEXIV2_BUILD_UNIT_TESTS=OFF", "-DEXIV2_BUILD_EXIV2_COMMAND=OFF",
                            "-DEXIV2_ENABLE_INIH=OFF", "-DEXIV2_ENABLE_BROTLI=OFF",
                            "-DEXIV2_ENABLE_VIDEO=OFF", "-DEXIV2_ENABLE_WEBREADY=OFF"],
                env=env, build_dir=os.path.join(BUILD_TMP, "exiv2-build"),
                pkg_name="exiv2", pkg_version=_ex_ver, cross=True)
            _mark_done(_profile, _exiv2_stamp)
        except SystemExit:
            log("exiv2 failed to build; gwenview will be skipped.", color=YELLOW)

    # Third-party libraries the failed Tier 1 apps need: kcalc wants
    # GMP/MPFR/MPC, kio-extras wants libproxy, gwenview wants kImageAnnotator
    # (which needs kColorPicker). Each is stamped and non-fatal.
    def _gear_lib(name, ver, builder):
        stamp = f"gear-lib-{name}-{ver}"
        if _phase_done(_profile, stamp):
            return
        try:
            log(f"gear-lib: {name} {ver}", color=YELLOW)
            _before = _snapshot_tree(target)
            builder()
            _record_component_manifest(target, name, target, _before, pkg_version=ver)
            _mark_done(_profile, stamp)
        except SystemExit:
            log(f"gear-lib: {name} {ver} failed to build; apps needing it will be skipped.",
                color=YELLOW)

    def _autotools_lib(name, url, extra=None, extra_env=None):
        lenv = dict(_cross_deps_env(target))
        lenv.update(extra_env or {})
        tb = os.path.join(sources(target), os.path.basename(url))
        download(url, tb)
        bd = os.path.join(BUILD_TMP, f"gearlib-{name}")
        shutil.rmtree(bd, ignore_errors=True)
        extract(tb, bd)
        run(["./configure", "--prefix=/usr", "--libdir=/usr/lib",
             f"--host={CROSS_TRIPLET}", "--disable-static"] + (extra or []),
            cwd=bd, env=lenv)
        run(["make", f"-j{nproc()}"], cwd=bd, env=lenv)
        run(["make", "install", f"DESTDIR={target}", f"LDFLAGS={lenv['LDFLAGS']}"],
            cwd=bd, env=lenv)
        for _la in glob.glob(f"{target}/usr/lib/lib*{name}*.la"):
            os.remove(_la)

    _gear_lib("gmp", "6.3.0", lambda: _autotools_lib(
        "gmp", "https://ftp.gnu.org/gnu/gmp/gmp-6.3.0.tar.xz",
        extra=["--build=x86_64-pc-linux-gnu"], extra_env={"CC_FOR_BUILD": "gcc"}))
    _gear_lib("mpfr", "4.2.1", lambda: _autotools_lib(
        "mpfr", "https://ftp.gnu.org/gnu/mpfr/mpfr-4.2.1.tar.xz"))
    _gear_lib("mpc", "1.3.1", lambda: _autotools_lib(
        "mpc", "https://ftp.gnu.org/gnu/mpc/mpc-1.3.1.tar.gz"))

    def _libproxy():
        lenv = dict(_cross_deps_env(target))
        tb = os.path.join(sources(target), "libproxy-0.5.9.tar.gz")
        download("https://github.com/libproxy/libproxy/archive/refs/tags/0.5.9.tar.gz", tb)
        src_dir = os.path.join(BUILD_TMP, "gearlib-libproxy-src")
        shutil.rmtree(src_dir, ignore_errors=True)
        extract(tb, src_dir)
        meson_install(src_dir, f"{target}/usr",
            extra_args=["-Ddocs=false", "-Dtests=false", "-Dconfig-gnome=false",
                        "-Dconfig-kde=false", "-Dconfig-xdp=false",
                        "-Dconfig-windows=false", "-Dconfig-osx=false",
                        "-Dconfig-sysconfig=false", "-Dpacrunner-duktape=false",
                        "-Dvapi=false", "-Dcurl=false", "-Dintrospection=false"],
            env=lenv, build_dir=os.path.join(BUILD_TMP, "gearlib-libproxy-build"),
            cross_file=_meson_cross_file())
        # libproxy.so links libpxbackend, installed under usr/lib/libproxy/
        # (found at runtime via RPATH). The cross linker only searches
        # usr/lib, so consumers like kio-extras fail with undefined px_manager_*.
        _pxb = os.path.join(target, "usr", "lib", "libpxbackend-1.0.so")
        if not os.path.lexists(_pxb):
            os.symlink("libproxy/libpxbackend-1.0.so", _pxb)
    _gear_lib("libproxy", "0.5.9", _libproxy)

    def _ksnip_lib(name, ver):
        tb = os.path.join(sources(target), f"{name}-{ver}.tar.gz")
        download(f"https://github.com/ksnip/{name}/archive/refs/tags/v{ver}.tar.gz", tb)
        bd = os.path.join(BUILD_TMP, f"gearlib-{name}")
        shutil.rmtree(bd, ignore_errors=True)
        extract(tb, bd)
        if name == "kImageAnnotator":
            # Translations need Qt6LinguistTools, which the cross Qt doesn't
            # provide; they're optional, so skip that subdirectory.
            with open(os.path.join(bd, "translations", "CMakeLists.txt"), "w") as f:
                f.write("# translations skipped: Qt6LinguistTools unavailable in the cross Qt\n")
        cmake_install(bd, f"{target}/usr",
            extra_args=[f"-DCMAKE_PREFIX_PATH={target}/usr", "-DBUILD_WITH_QT6=ON",
                        "-DBUILD_EXAMPLE=OFF"],
            env=env, build_dir=os.path.join(BUILD_TMP, f"gearlib-{name}-build"),
            pkg_name=name, pkg_version=ver, cross=True)
    _gear_lib("kColorPicker", "0.3.1", lambda: _ksnip_lib("kColorPicker", "0.3.1"))
    _gear_lib("kImageAnnotator", "0.7.1", lambda: _ksnip_lib("kImageAnnotator", "0.7.1"))

    # Removed container copy (gear-image-headers) -- now cross-built: jpeg/png/tiff: image-cross-deps.

    _gear_failed = []
    for mod in gear:
        try:
            _kde_pkg(mod, GEAR_VER, GEAR_URL, target, env)
        except SystemExit:
            _gear_failed.append(mod)
            log(f"KDE Gear app '{mod}' failed to build; continuing.", color=YELLOW)
    if _gear_failed:
        log(f"KDE Gear apps that failed: {', '.join(_gear_failed)}", color=YELLOW)

def _pam_ensure_line(pam_file, marker_re, line):
    """Idempotently append `line` to a PAM service file unless a line already
    matches marker_re. Used to patch upstream-shipped PAM templates that are
    missing a module this rootfs actually needs (see phase_plasma_configure).
    """
    import re
    with open(pam_file) as f:
        content = f.read()
    if re.search(marker_re, content, re.MULTILINE):
        return False
    with open(pam_file, "a") as f:
        if not content.endswith("\n"):
            f.write("\n")
        f.write(line + "\n")
    return True

def _pam_make_optional(pam_file, marker_re):
    """Idempotently prefix a matching, currently-hard-required PAM line with
    "-" (PAM's own syntax for "ignore this module's result") so a module
    failure no longer fails the whole stack. Used the same way distros
    patch upstream-shipped PAM templates whose hard requirements don't fit
    a given system (see phase_plasma_configure) -- this project's own
    postlogin/system-auth stubs and pam_gnome_keyring/pam_kwallet lines
    already use the same "-" convention, just pre-written by upstream.
    """
    import re
    with open(pam_file) as f:
        content = f.read()
    new_content, n = re.subn(marker_re, r"-\g<0>", content, flags=re.MULTILINE)
    if n == 0:
        return False
    with open(pam_file, "w") as f:
        f.write(new_content)
    return True

def _merge_qt_plugin_trees(target):
    """Merge /usr/lib/x86_64-linux-gnu/plugins/* into /usr/plugins/*.

    Root-caused via a real boot, once every fix in _bootstrap_glibc_runtime
    and phase_systemd got autologin's session to genuinely launch
    kwin_wayland for the first time in this whole project: kwin_wayland
    segfaulted deterministically (confirmed via addr2line against the
    actual libQt6Gui.so.6.10.3, same file offset on every crash) inside
    QStyleHintsPrivate::update(QPlatformTheme const*) dereferencing a null
    theme pointer -- Qt6Gui doesn't null-check it, so a missing platform
    theme plugin is fatal, not just cosmetic.

    The plugin (KDEPlasmaPlatformTheme6.so, confirmed present via `find`)
    was never missing -- it was just in the wrong tree. This build has TWO
    separate, fully-populated Qt plugin directory trees that were never
    reconciled: qtbase's own build (phase_qt_deps) installs to
    /usr/plugins/<category>/ (Qt6's compiled-in QLibraryInfo::PluginsPath
    default when CMAKE_INSTALL_PREFIX=/usr without Debian's multiarch
    patches), while KDE Frameworks/Plasma components built via ECM
    (extra-cmake-modules) install to the multiarch-conventional
    /usr/lib/x86_64-linux-gnu/plugins/<category>/ instead. Qt's runtime
    plugin loader only ever scans the first tree (confirmed via
    QT_DEBUG_PLUGINS=1: it checks ".../platforms" under /usr/lib/x86_64-
    linux-gnu directly, then falls through to statically-registered
    plugins for anything else -- it never scans .../plugins/<category> at
    all), so everything ECM ever installs (platformthemes, styles,
    kiconthemes6, kwin's own kcms, plasma, kf6, ...) is invisible to Qt at
    runtime. Confirmed via `find`: /usr/plugins/platformthemes only had
    libqxdgdesktopportal.so; the real fix (an ECM install-path
    reconfiguration to make phase_qt_deps and every KDE/ECM phase agree on
    one plugin root) is out of scope for a live-boot fix -- this merges
    the trees together after the fact instead, category by category,
    non-destructively (never overwrites a file already present in
    /usr/plugins, matching the "host runtime, documented" skip-if-exists
    convention used throughout this pipeline).
    """
    # ECM installs into usr/lib/<multiarch>/plugins in some builds and plain
    # usr/lib/plugins in others (the latter holds KDEPlasmaPlatformTheme6.so
    # and the styles); merge both.
    qt_plugins_dir = os.path.join(target, "usr", "plugins")
    if not os.path.isdir(qt_plugins_dir):
        return
    merged = 0
    for ecm_plugins_dir in (os.path.join(target, "usr", "lib", MULTIARCH_TRIPLET, "plugins"),
                            os.path.join(target, "usr", "lib", "plugins")):
        if not os.path.isdir(ecm_plugins_dir):
            continue
        for category in os.listdir(ecm_plugins_dir):
            src_category_dir = os.path.join(ecm_plugins_dir, category)
            if not os.path.isdir(src_category_dir) or os.path.islink(src_category_dir):
                continue
            dst_category_dir = os.path.join(qt_plugins_dir, category)
            for root, dirs, files in os.walk(src_category_dir):
                rel = os.path.relpath(root, src_category_dir)
                dst_root = dst_category_dir if rel == "." else os.path.join(dst_category_dir, rel)
                ensure(dst_root)
                for name in files:
                    src_path = os.path.join(root, name)
                    dst_path = os.path.join(dst_root, name)
                    if os.path.exists(dst_path) or os.path.islink(dst_path):
                        continue
                    shutil.copy2(src_path, dst_path)
                    shutil.copystat(src_path, dst_path)
                    merged += 1
    log(f"Qt/KDE plugin trees merged ({merged} file(s) copied into "
        "/usr/plugins so Qt's runtime loader can actually see them).",
        color=GREEN)

PLYMOUTH_START_UNIT = """[Unit]
Description=Show Plymouth Boot Screen
DefaultDependencies=no
After=systemd-udev-trigger.service systemd-vconsole-setup.service
Before=sysinit.target
ConditionKernelCommandLine=splash
ConditionKernelCommandLine=!plymouth.enable=0
ConditionVirtualization=!container

[Service]
Type=forking
ExecStartPre=-/usr/bin/mkdir -p /run/plymouth
ExecStart=/usr/sbin/plymouthd --mode=boot --pid-file=/run/plymouth/pid --attach-to-session
ExecStartPost=-/usr/bin/plymouth show-splash
RemainAfterExit=yes
KillMode=none
SendSIGKILL=no

[Install]
WantedBy=sysinit.target
"""

# Plymouth owns the DRM device while the splash runs. kwin cannot become DRM
# master until plymouthd has let go, so the display manager is ordered after
# plymouth-quit (see PLYMOUTH_DM_DROPIN) or kwin fails with EBUSY on card0.
# The ConditionKernelCommandLine=splash guard was deliberately removed (fix4):
# keeping it caused Plymouth to hold DRM master forever on the debug entry
# (which has no 'splash' on the cmdline), so the real user session's
# kwin_wayland could not TakeDevice(card0) and started with a black screen.
# ExecStart uses '-' (ignore failure), so this unit is harmless when
# plymouthd was never started (no splash).
PLYMOUTH_QUIT_UNIT = """[Unit]
Description=Terminate Plymouth Boot Screen
After=rc-local.service plymouth-start.service systemd-user-sessions.service
Before=plasmalogin.service getty@tty1.service
DefaultDependencies=no
ConditionKernelCommandLine=!plymouth.enable=0

[Service]
Type=oneshot
ExecStart=-/usr/bin/plymouth quit
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
"""

PLYMOUTH_DM_DROPIN = """[Unit]
After=plymouth-quit.service
"""

PLYMOUTH_CONF = """[Daemon]
Theme=smechos
ShowDelay=0
DeviceTimeout=8
"""


def phase_plymouth_splash(target):
    """Install the SmechOS boot splash on top of the cross-built plymouth.

    plymouth (library + daemon, for the KDE KCM) was already cross-built by
    rest-cross-deps but shipped no boot units, no theme and no config. This
    adds the 'smechos' script theme (white logo fading in on navy, thin
    progress bar), plymouthd.conf, plymouth-start/-quit units that only run
    when the kernel command line has 'splash' (so the debug entries stay
    text mode), and an ordering drop-in so plasmalogin starts after
    plymouth-quit. The assets live in config/branding/plymouth/.
    """
    log_phase("plymouth-splash", "Install the SmechOS Plymouth boot splash")
    if not os.path.isfile(os.path.join(target, "usr", "sbin", "plymouthd")):
        err("plymouthd is not installed; run the rest-cross-deps phase first")
    repo_root = os.path.dirname(os.path.abspath(__file__))
    assets = os.path.join(repo_root, "config", "branding", "plymouth")
    theme = os.path.join(target, "usr", "share", "plymouth", "themes", "smechos")
    ensure(theme)
    for name in ("smechos.plymouth", "smechos.script", "logo.png", "bar-bg.png", "bar-fg.png"):
        src = os.path.join(assets, name)
        if not os.path.isfile(src):
            err(f"missing splash asset {src}")
        shutil.copy2(src, os.path.join(theme, name))
    etc_plymouth = os.path.join(target, "etc", "plymouth")
    ensure(etc_plymouth)
    with open(os.path.join(etc_plymouth, "plymouthd.conf"), "w") as f:
        f.write(PLYMOUTH_CONF)
    unit_dir = os.path.join(target, "usr", "lib", "systemd", "system")
    ensure(unit_dir)
    for name, body in (("plymouth-start.service", PLYMOUTH_START_UNIT),
                       ("plymouth-quit.service", PLYMOUTH_QUIT_UNIT)):
        with open(os.path.join(unit_dir, name), "w") as f:
            f.write(body)
    for wants, name in (("sysinit.target.wants", "plymouth-start.service"),
                        ("multi-user.target.wants", "plymouth-quit.service")):
        wdir = os.path.join(target, "etc", "systemd", "system", wants)
        ensure(wdir)
        link = os.path.join(wdir, name)
        if not os.path.lexists(link):
            symlink(f"/usr/lib/systemd/system/{name}", link)
    dropin = os.path.join(target, "etc", "systemd", "system", "plasmalogin.service.d")
    ensure(dropin)
    with open(os.path.join(dropin, "plymouth.conf"), "w") as f:
        f.write(PLYMOUTH_DM_DROPIN)
    log("plymouth: theme 'smechos' installed, units enabled", color=GREEN)


def phase_plasma_configure(target):
    """Configure the display manager: PLM (plasmalogin) if built, else SDDM.

    This profile's actual shipping display manager is PLM
    ("plasma-login-manager", sourced from a Fedora SRPM -- original
    reference copy at /home/smech/smechos-work/plm/src). As of the RC4
    cross-toolchain pivot it IS now built by a real phase: the `plasma`
    list inside phase_kde includes "plasma-login-manager" (built via the
    same _kde_pkg() machinery as every other KF6/Plasma component, patches
    embedded in _patch_plasma_login_manager() rather than referencing the
    host path above). That closes a real gap found during RC4 boot
    testing: every PLM-equipped image built before this fix got its
    plasmalogin binary from an out-of-band copy, which a genuinely fresh
    cross-compiled build root never had -- the result was a rootfs with
    NEITHER plasmalogin nor SDDM (SDDM has never been built by any phase
    here either) installed at all, so neither branch below had anything to
    configure and the live ISO booted to a bare console with no display
    manager whatsoever. This function's own logic (configure PLM if
    present, else fall back to SDDM config) is unchanged and still
    correct -- it was the upstream supply, not this function, that was
    missing.

    PLM's PAM template is Fedora/authselect-flavored (references
    "postlogin", pam_passwdqc, system-auth) despite this rootfs being
    Debian/Ubuntu ABI throughout -- that mismatch is the root cause behind
    several of the fixes below, not something introduced here.

    PAM audit status across PLM's five shipped service files (see
    SABI.md section 5 for the declared policy this follows), as of the
    RC4/SABI-SAPI formalization pass:
      - postlogin, system-auth, password-auth: stubbed unconditionally
        below (comment-only, zero real lines) so their "include" directives
        stop hard-aborting the PAM stack. Low-risk, mirrors an
        already-boot-verified pattern.
      - plasmalogin-autologin: actively patched below (pam_systemd.so,
        a real account-phase line) -- this is the only service file
        actually exercised by a real boot so far, since SmechOS currently
        autologins straight to desktop.
      - plasmalogin-greeter: audited, NOT patched. Its shipped account
        phase already has a real line ("account required pam_permit.so"),
        used above as the model for autologin's own fix -- no gap found.
      - plasmalogin (plain, interactive/password-based login): NOT
        verified via any real boot in this project -- only autologin has
        actually been tested end-to-end. password-auth is now stubbed
        proactively since that's the file this service includes instead of
        system-auth, but the rest of its stack is unaudited. Treat
        interactive login as an open verification gap, not a confirmed-
        working path, until it's actually boot-tested.
      - systemd-user, systemd-run0: not audited in this pass.
    """
    log_phase("plasma-configure", "Configure display manager (PLM, fallback SDDM)")
    _merge_qt_plugin_trees(target)
    etc = os.path.join(target, "etc")

    # plasma-login-manager is built with WAYLAND_SESSION_COMMAND=
    # /etc/plasmalogin/wayland-session (see the cmake options above), but
    # only installs that script under usr/share/plasmalogin/scripts/. The
    # Fedora spec copies it into /etc; without it plasmalogin-helper
    # exec()s a missing file and no greeter or user session ever starts.
    _wl_src = os.path.join(target, "usr", "share", "plasmalogin", "scripts", "wayland-session")
    _wl_dst = os.path.join(etc, "plasmalogin", "wayland-session")
    if os.path.exists(_wl_src) and not os.path.exists(_wl_dst):
        ensure(os.path.dirname(_wl_dst))
        shutil.copy2(_wl_src, _wl_dst)
        os.chmod(_wl_dst, 0o755)
        log("Installed /etc/plasmalogin/wayland-session.", color=GREEN)

    # Host-copied libs in usr/lib/<multiarch> shadow newer cross-built ones in
    # usr/lib because ld.so.conf lists the multiarch dir first. kwin needs
    # LIBINPUT_1.26+ and Qt6Core needs PCRE2_10.47+; both are only in the
    # cross-built copies. Found by scanning symbol versions across the
    # kwin/plasma dependency closure.
    _multi = os.path.join(target, "usr", "lib", MULTIARCH_TRIPLET)
    # Copy the file in, not a symlink: the ISO phase runs ldconfig, which
    # re-points each soname link at the highest-versioned file in that dir.
    for _so in ("libinput.so.10", "libpcre2-16.so.0",
                "libwayland-client.so.0", "libwayland-server.so.0",
                "libwayland-cursor.so.0", "libwayland-egl.so.1"):
        _new = os.path.realpath(os.path.join(target, "usr", "lib", _so))
        _old = os.path.join(_multi, _so)
        _dst = os.path.join(_multi, os.path.basename(_new))
        if os.path.isfile(_new) and os.path.isdir(_multi):
            if not os.path.isfile(_dst) or not filecmp.cmp(_new, _dst, shallow=False):
                shutil.copy2(_new, _dst)
            if os.path.lexists(_old):
                os.remove(_old)
            os.symlink(os.path.basename(_new), _old)
            log(f"Installed cross-built {os.path.basename(_new)} into the multiarch dir.", color=GREEN)

    # GL/EGL/GBM at runtime is the cross-built glvnd stack: phase_libglvnd
    # (dispatch libraries) plus phase_mesa with -Dglvnd=enabled (libEGL_mesa,
    # libGLX_mesa, libgallium, libgbm and gbm/dri_gbm.so). Mesa installs its own
    # EGL vendor file (share/glvnd/egl_vendor.d/50_mesa.json), so nothing is
    # copied from the host here any more. Before 2026-10-30 this block copied
    # Ubuntu's gbm/dri_gbm.so and wrote the vendor file by hand, because the
    # image ran Ubuntu's Mesa and mixing in the cross-built libgbm crashed kwin.

    # A leftover /etc/systemd/user/dbus.service symlink to a nonexistent
    # dbus-daemon.service overrides the real user unit, so the user session
    # can't start a session bus and startplasma-login-wayland waits forever.
    _user_dbus = os.path.join(etc, "systemd", "user", "dbus.service")
    if os.path.islink(_user_dbus) and not os.path.exists(_user_dbus):
        os.remove(_user_dbus)
        log("Removed dangling /etc/systemd/user/dbus.service symlink.", color=GREEN)

    # /etc/environment: never written anywhere in this pipeline -- every
    # boot log throughout this whole session shows "pam_env(...:setcred):
    # Unable to open env file: /etc/environment" as a warning, which
    # looked cosmetic right up until the kwin_wayland Qt6Gui crash was
    # actually root-caused. Confirmed via `strings` on kwin_wayland: it
    # has its own KWin::QPA::Integration::createPlatformTheme(const
    # QString&), which reads QT_QPA_PLATFORMTHEME to decide which named
    # QPlatformTheme plugin to request -- the shipped theme plugin itself
    # registers under the key "kde" (confirmed via `strings` on
    # KDEPlasmaPlatformTheme6.so: "KdePlatformThemePlugin" immediately
    # followed by "kde"), and dlopens fine on its own (confirmed via a
    # direct dlopen() test through the target's own ld.so). With
    # QT_QPA_PLATFORMTHEME never set (pam_env's normal mechanism for
    # loading this file into every session's environment had nothing to
    # load), KWin's Integration::createPlatformTheme() has no name to ask
    # for, QPlatformThemeFactory::create() returns null, and
    # QStyleHintsPrivate::update(QPlatformTheme const*) -- called with
    # that null pointer -- doesn't check before dereferencing it. This is
    # the actual root cause behind the deterministic SIGSEGV crash-loop
    # (same file offset in libQt6Gui.so.6.10.3 on every single crash).
    etc_environment = os.path.join(etc, "environment")
    if not os.path.exists(etc_environment):
        with open(etc_environment, "w") as f:
            f.write("QT_QPA_PLATFORMTHEME=kde\n")
        log("/etc/environment created (QT_QPA_PLATFORMTHEME=kde).", color=GREEN)
    # libinput was built with the staging prefix baked in, so it looks for its
    # device quirks under {target}/usr/share/libinput, which doesn't exist on
    # the running system. LIBINPUT_QUIRKS_DIR overrides it.
    with open(etc_environment) as f:
        _env_text = f.read()
    if "LIBINPUT_QUIRKS_DIR" not in _env_text:
        with open(etc_environment, "a") as f:
            f.write(("" if _env_text.endswith("\n") else "\n")
                    + "LIBINPUT_QUIRKS_DIR=/usr/share/libinput\n")
        log("/etc/environment: added LIBINPUT_QUIRKS_DIR.", color=GREEN)

    # QT_PLUGIN_PATH for the systemd --user manager specifically: kwin_wayland
    # and plasmashell are launched directly by plasma_session as plain child
    # processes and inherit a working environment from it, but every OTHER
    # session component started independently as its own systemd --user unit
    # (plasma-kactivitymanagerd.service, plasma-polkit-agent.service,
    # plasma-powerdevil.service, the plasma-setup first-boot wizard, ...) does
    # not go through that inheritance chain at all -- confirmed via a real
    # boot: every one of them logged 'qt.qpa.plugin: Could not find the Qt
    # platform plugin "wayland" in ""' and aborted (kactivitymanagerd and
    # polkit's agent both core-dumped on the resulting null QPlatformTheme,
    # same crash *class* as the one _merge_qt_plugin_trees above already
    # root-caused for kwin_wayland, just hitting a second, independent
    # process/unit that fix's environment change never reached). /etc/
    # environment (written above) is only consulted by PAM's own login path,
    # not by systemd --user's unit environment -- the actual mechanism for
    # that is environment.d (systemd 233+), read by the
    # 30-systemd-environment-d-generator user-environment-generator BEFORE
    # any unit starts. Confirmed fixed via the same real boot re-run: zero
    # "Could not find the Qt platform plugin" lines anywhere afterward.
    # QML2_IMPORT_PATH is the exact same gap, one layer up: this Qt build's
    # QML plugins (e.g. libqtquickcontrols2plugin.so) install under
    # /usr/qml/<Module>/ for the identical -prefix=/usr reason /usr/plugins
    # exists above, and the plasma-setup first-boot wizard (started via its
    # own XDG-autostart-generated systemd --user unit, not a plasma_session
    # direct child) hit the QML equivalent of the same crash: 'module
    # "QtQuick.Controls" plugin "qtquickcontrols2plugin" not found'.
    environment_d_dir = os.path.join(target, "usr", "lib", "environment.d")
    qt_plugin_path_conf = os.path.join(environment_d_dir, "50-qt-plugin-path.conf")
    if not os.path.exists(qt_plugin_path_conf):
        ensure(environment_d_dir)
        with open(qt_plugin_path_conf, "w") as f:
            f.write("QT_PLUGIN_PATH=/usr/plugins\n")
            f.write("QML2_IMPORT_PATH=/usr/qml\n")
        log("usr/lib/environment.d/50-qt-plugin-path.conf created "
            "(QT_PLUGIN_PATH=/usr/plugins, QML2_IMPORT_PATH=/usr/qml, for "
            "systemd --user units).", color=GREEN)

    # The systemd --user manager reads environment.d, not /etc/environment, so
    # kwin/plasmashell in the user session need these here too: the platform
    # theme name (null theme crashes libQt6Gui), and xkbcommon/libinput data
    # dirs that were baked in with the staging prefix.
    session_env_conf = os.path.join(environment_d_dir, "60-smechos-session.conf")
    if not os.path.exists(session_env_conf):
        ensure(environment_d_dir)
        with open(session_env_conf, "w") as f:
            f.write("QT_QPA_PLATFORMTHEME=kde\n"
                    "XKB_CONFIG_ROOT=/usr/share/X11/xkb\n"
                    "LIBINPUT_QUIRKS_DIR=/usr/share/libinput\n")
        log("usr/lib/environment.d/60-smechos-session.conf created.", color=GREEN)

    # xrdb: never installed anywhere in this pipeline (confirmed: not even
    # in this build container before x11-xserver-utils was added to its own
    # apt list -- only a bash-completion script referencing it existed).
    # kcminit_startup's X resource-merge step forks it unconditionally, even
    # in a pure-Wayland session -- root-caused via a real boot with strace
    # attached to the actual hung process: the forked child execve()s an
    # EMPTY path (["", "-quiet", "-merge", "/tmp/kcminit.XXXXXX"]) and dies
    # with ENOENT because nothing ever resolved xrdb's location. (This
    # specific failure is fire-and-forget and not itself what stalls
    # plasma-kcminit.service for its full 90s timeout -- that stall is a
    # separate, still-open issue: kcminit then opens its own raw X11
    # connection to Xwayland and blocks forever in poll() waiting on a
    # server reply that never arrives within the capture window. Fixing
    # xrdb's absence is correct regardless and removes one real, confirmed
    # failure from the boot log even though it doesn't fully explain the
    # timeout on its own.)
    xrdb_dst = os.path.join(target, "usr", "bin", "xrdb")
    if not os.path.exists(xrdb_dst):
        xrdb_src = "/usr/bin/xrdb"
        if os.path.exists(xrdb_src):
            ensure(os.path.dirname(xrdb_dst))
            shutil.copy2(xrdb_src, xrdb_dst)
            shutil.copystat(xrdb_src, xrdb_dst)
            log("xrdb copied from host (kcminit forks it unconditionally "
                "for its X resource-merge step).", color=GREEN)

    # plasma-setup's own sysusers.d line has no "video"/"render" group
    # membership -- same root cause already fixed for the "smech" user
    # above (see the "group" file entry's own comment: smech was in
    # "video" but not "render", confirmed via a real boot as why
    # kwin_wayland_wr dumped core), just for a SECOND, separate account
    # this project's own /etc/group static list never covered. Root-caused
    # via a real boot + gdb: the live autologin session actually runs as
    # "plasma-setup" (KDE's own first-run onboarding account, created
    # dynamically by systemd-sysusers from plasma-workspace's own shipped
    # /usr/lib/sysusers.d/plasma-setup-sysuser.conf -- a plain "u ..." line
    # with zero supplementary groups), not "smech" -- so the earlier fix
    # never applied to it. `id` inside the live guest confirmed
    # "groups=983(plasma-setup)" only; `/dev/dri/card0` is root:video
    # 0660, so kwin_wayland's own DRM backend setup ("kwin_core: Failed to
    # open drm node") failed outright, which is what actually caused the
    # segfault crash-loop everything else in this investigation traced
    # back to. sysusers.d's own "m <user> <group>" directive (documented
    # systemd mechanism for supplementary group membership, distinct from
    # the "u" user-creation line) is the correct place to add this --
    # appended to the same shipped conf file rather than duplicated
    # elsewhere, idempotent against a re-run finding it already patched.
    plasma_setup_sysusers = os.path.join(
        target, "usr", "lib", "sysusers.d", "plasma-setup-sysuser.conf")
    if os.path.exists(plasma_setup_sysusers):
        with open(plasma_setup_sysusers) as f:
            sysusers_content = f.read()
        needed_lines = []
        for group in ("video", "render"):
            marker = f"m plasma-setup {group}"
            if marker not in sysusers_content:
                needed_lines.append(marker)
        if needed_lines:
            with open(plasma_setup_sysusers, "a") as f:
                if not sysusers_content.endswith("\n"):
                    f.write("\n")
                for line in needed_lines:
                    f.write(line + "\n")
            log(f"plasma-setup-sysuser.conf: added {len(needed_lines)} "
                "supplementary group membership(s) (video/render).",
                color=GREEN)

    # --- plasma-setup must not take over autologin on the live image ------
    # plasma-setup.service runs plasma-setup-bootutil unless /etc/plasma-setup-done
    # exists; its only live-image guard is dracut's rd.live.image, which this
    # image does not use (boot=live). On the first real boot it therefore
    # wrote /etc/plasmalogin.conf.d/99-plasma-setup.conf (User=plasma-setup),
    # overriding the smech autologin below: two autologin sessions raced for
    # VT1 and /dev/dri/card0 ("Device or resource busy" in kwin_wayland, black
    # screen, "plasmalogin-helper exited with 3"). The flag file is the
    # supported switch; smech's autologin config stays the only one.
    setup_done = os.path.join(etc, "plasma-setup-done")
    if not os.path.exists(setup_done):
        with open(setup_done, "w") as f:
            f.write("SmechOS: first-run wizard disabled, autologin user is smech.\n")
        log("etc/plasma-setup-done created (first-run wizard off; smech autologin only).",
            color=GREEN)

    # --- shared MIME database ----------------------------------------------
    # shared-mime-info installs the XML packages but nothing ran
    # update-mime-database, so there was no mime.cache and every KDE process
    # logged "kf.service.sycoca: Service type not found" for each MIME type.
    # The cache is a data file (same bytes on any architecture), so the build
    # machine's update-mime-database is fine; it is not shipped.
    mime_dir = os.path.join(target, "usr", "share", "mime")
    if os.path.isdir(os.path.join(mime_dir, "packages")):
        umd = shutil.which("update-mime-database")
        if umd:
            run([umd, mime_dir], check=False)
            if os.path.exists(os.path.join(mime_dir, "mime.cache")):
                log("usr/share/mime/mime.cache generated.", color=GREEN)
            else:
                log("update-mime-database ran but mime.cache is missing.", color=YELLOW)
        else:
            log("update-mime-database not found on the build machine: "
                "usr/share/mime/mime.cache NOT generated.", color=YELLOW)

    # --- default cursor theme ----------------------------------------------
    # kwin logged 'Failed to load cursor theme "default"': no
    # usr/share/icons/default/index.theme. Inherit the Breeze cursors that
    # are already installed.
    cursor_idx = os.path.join(target, "usr", "share", "icons", "default", "index.theme")
    if os.path.isdir(os.path.join(target, "usr", "share", "icons", "breeze_cursors")) \
            and not os.path.exists(cursor_idx):
        ensure(os.path.dirname(cursor_idx))
        with open(cursor_idx, "w") as f:
            f.write("[Icon Theme]\nInherits=breeze_cursors\n")
        log("usr/share/icons/default/index.theme created (Inherits=breeze_cursors).",
            color=GREEN)

    # --- the autologin user's home directory --------------------------------
    # plasmalogin-helper logged 'chdir( /home/smech ) failed for user "smech"'
    # and exited 3 (Auth: plasmalogin-helper exited with 3), so autologin never
    # started a session. The base /etc phase only makes home/smech as an empty
    # root-owned directory, and the .spkg packages carry files, not empty
    # directories, so a root assembled from the packages has no /home/smech at
    # all. Create it owned by uid/gid 1000 (smech in /etc/passwd), mode 0700,
    # with a marker file so the directory (and its owner) also survives packaging.
    home_smech = os.path.join(target, "home", "smech")
    ensure(home_smech)
    marker = os.path.join(home_smech, ".smechos-home")
    if not os.path.exists(marker):
        with open(marker, "w") as f:
            f.write("keeps /home/smech in the packages; see phase_plasma_configure\n")
    try:
        for path in (home_smech, marker):
            os.chown(path, 1000, 1000)
        os.chmod(home_smech, 0o700)
        log("home/smech created (1000:1000, 0700).", color=GREEN)
    except PermissionError:
        log("home/smech created but not chowned (not running as root).", color=YELLOW)

    plasmalogin_bin = os.path.join(target, "usr", "bin", "plasmalogin")

    if os.path.exists(plasmalogin_bin):
        # --- Autologin config -------------------------------------------
        # Group name is "Autologin" (lowercase "login") per mainconfig.kcfg
        # -- KConfig group names are case-sensitive, and a wrong-case group
        # here means autologinUser() silently returns empty and the daemon
        # skips autologin with no error logged at all. Both the daemon's own
        # config object (/etc/plasmalogin.conf, read by MainConfigLoader) and
        # the frontend settings config object (/usr/lib/plasmalogin/
        # defaults.conf, a *different* KSharedConfig, read by
        # plasmaloginsettingsdefaults.cpp) need this written identically --
        # they are two separate config objects in PLM's own source, not one
        # cascading file.
        autologin_conf = "[Autologin]\nUser=smech\nSession=plasma\nRelogin=false\n"
        with open(os.path.join(etc, "plasmalogin.conf"), "w") as f:
            f.write(autologin_conf)
        defaults_dir = os.path.join(target, "usr", "lib", "plasmalogin")
        ensure(defaults_dir)
        with open(os.path.join(defaults_dir, "defaults.conf"), "w") as f:
            f.write(autologin_conf)

        # --- postlogin: guarantee it exists ------------------------------
        # plasmalogin-autologin's PAM file (as shipped) has "auth include
        # postlogin" / "session include postlogin". If that file is missing
        # -- true for this rootfs, which has no authselect-style postlogin
        # at all -- the include is a hard PAM_ABORT for that stack position,
        # so pam_authenticate() returns PAM_AUTH_ERR ("Autologin failed!")
        # even though pam_permit.so earlier in the same stack already
        # unconditionally succeeded. A comment-only stub is sufficient: an
        # include with zero lines in the target file contributes nothing to
        # the combined result, it just needs to exist.
        pam_dir = os.path.join(etc, "pam.d")
        ensure(pam_dir)
        postlogin = os.path.join(pam_dir, "postlogin")
        if not os.path.exists(postlogin):
            with open(postlogin, "w") as f:
                f.write("# Intentionally minimal -- see phase_plasma_configure "
                         "in spk-compile.py for why this needs to exist at all.\n")

        # --- system-auth: guarantee it exists -----------------------------
        # Same missing-include problem as postlogin above, for a second
        # authselect-style filename: plasmalogin-autologin's account/
        # password/session stacks each end in "include system-auth" (plain
        # "plasmalogin" uses "password-auth" instead -- not stubbed here
        # since that service isn't on the live autologin path this rootfs
        # actually boots through). Same fix: a comment-only stub is enough
        # for an include to stop hard-aborting the stack.
        system_auth = os.path.join(pam_dir, "system-auth")
        # A system-auth left over from an older rootfs can reference
        # pam_passwdqc.so, which this rootfs never ships; PAM then marks the
        # whole service faulty and plasmalogin-helper exits "Module is unknown".
        _stale_system_auth = False
        if os.path.exists(system_auth):
            with open(system_auth) as f:
                _stale_system_auth = ("pam_passwdqc.so" in f.read() and not glob.glob(
                    os.path.join(target, "usr", "lib*", "**", "pam_passwdqc.so"),
                    recursive=True))
        if not os.path.exists(system_auth) or _stale_system_auth:
            with open(system_auth, "w") as f:
                f.write("# Intentionally minimal -- see phase_plasma_configure "
                         "in spk-compile.py for why this needs to exist at all.\n")

        # --- password-auth: guarantee it exists ---------------------------
        # Third authselect-style filename in the same missing-include family
        # as postlogin/system-auth above. Plain "plasmalogin" (interactive,
        # password-based login -- NOT the autologin path this rootfs
        # actually boots through today) includes "password-auth" instead of
        # "system-auth" in its auth/account/password stacks. Never actually
        # exercised via a real boot in this project (only autologin has
        # been), but stubbing it now closes the gap before it's hit for the
        # first time -- e.g. once Calamares commits a real password-based
        # user account and someone logs in without autologin. Same
        # comment-only-stub treatment as the two files above: an include
        # with zero lines contributes nothing but stops the hard PAM_ABORT.
        password_auth = os.path.join(pam_dir, "password-auth")
        if not os.path.exists(password_auth):
            with open(password_auth, "w") as f:
                f.write("# Intentionally minimal -- see phase_plasma_configure "
                         "in spk-compile.py for why this needs to exist at all.\n")

        # --- plasmalogin-autologin: add pam_systemd.so -------------------
        # Even with auth fixed, the shipped session stack (ending in
        # "session include system-auth", whose own session stack is just
        # pam_limits/pam_env/pam_unix) never loads pam_systemd.so. Without
        # it no logind session gets registered, so no systemd --user
        # manager comes up, and startplasma falls back to a bare
        # dbus-run-session with no working session bus -- kwin_wayland
        # never starts. Observed effect: kwin_wayland to plasmashell gap
        # went from 3 minutes (kcminit/ksmserver each hard-timeout at 90s)
        # to ~7 seconds once this was added.
        autologin_pam = os.path.join(target, "usr", "lib", "pam.d", "plasmalogin-autologin")
        if os.path.exists(autologin_pam):
            _pam_ensure_line(autologin_pam, r"^session\s+optional\s+pam_systemd\.so",
                              "session    optional    pam_systemd.so")

            # --- plasmalogin-autologin: soften pam_selinux.so ------------
            # phase_systemd no longer copies pam_selinux.so from the host
            # container at all (see that phase's own comment) -- now that
            # linux-pam is cross-built from source (bug #22) instead of
            # container-provided, a host-container-linked pam_selinux.so
            # would be a real dlopen() ABI mismatch against this target's
            # from-scratch glibc, not a safe no-op. Softening its session
            # line with "-" means a missing/failed-to-load module no longer
            # fails the whole stack, matching the already-stubbed postlogin/
            # system-auth convention elsewhere in this same function.
            # NOT YET VERIFIED VIA A REAL BOOT -- same open-gap category as
            # plasmalogin itself per SABI.md section 5; the exact control
            # syntax PLM's shipped template uses for this line was not
            # re-confirmed here (no live copy of the file was available to
            # grep while making this fix), so the regex below matches on
            # "pam_selinux.so" regardless of the control-field syntax
            # preceding it rather than a guessed literal string.
            # The shipped lines are "-session required pam_selinux.so ...":
            # the "-" only silences the missing-module log message, a
            # required entry whose module can't load still fails the stack
            # with PAM_MODULE_UNKNOWN ("[PAM] openSession: Module is
            # unknown", confirmed via a real boot). There is no SELinux
            # here, so drop the lines outright.
            with open(autologin_pam) as _f:
                _pam_text = _f.read()
            _pam_new = re.sub(r"^-?session\s+\S+\s+pam_selinux\.so.*\n", "",
                              _pam_text, flags=re.MULTILINE)
            if _pam_new != _pam_text:
                with open(autologin_pam, "w") as _f:
                    _f.write(_pam_new)
                log("plasmalogin-autologin: removed pam_selinux.so lines.", color=GREEN)

            # --- plasmalogin-autologin: give the account phase a real
            # terminal entry ---------------------------------------------
            # Root-caused via a real boot, across two fix attempts: the
            # account phase ("account required pam_nologin.so" + "account
            # include system-auth") failed with "[PAM] acctMgmt: Permission
            # denied" / "Autologin failed!" even after nsswitch.conf was
            # added (ruling out a getpwuid() lookup failure) AND after
            # making pam_nologin.so itself non-fatal via "-" (ruling out
            # pam_nologin specifically) -- the identical failure persisted
            # either way. The actual cause: system-auth is this project's
            # own comment-only stub (see above), contributing zero account
            # lines, so once pam_nologin.so is ignored the account phase
            # has NO real entries left at all -- and Linux-PAM treats a
            # stack with zero applicable lines for a management group as a
            # service error, not automatic success. plasmalogin-greeter's
            # own shipped account phase is a single real line ("account
            # required pam_permit.so") and its greeter session opens fine
            # every boot -- mirroring that gives autologin's account phase
            # a real, always-succeeding entry instead of an empty one.
            _pam_ensure_line(autologin_pam, r"^account\s+required\s+pam_permit\.so",
                              "account    required    pam_permit.so")

        # --- enable plasmalogin.service -----------------------------------
        # PLM's own install already ships /usr/lib/systemd/system/
        # plasmalogin.service (Alias=display-manager.service) -- only the
        # enable symlink is needed, not a hand-written unit (unlike the
        # SDDM fallback below, which has no shipped unit to enable).
        unit = os.path.join(target, "usr", "lib", "systemd", "system", "plasmalogin.service")
        if os.path.exists(unit):
            # symlink() is a plain os.symlink() with no path rewriting --
            # the target must be the path as it will exist in the *booted*
            # OS (/usr/lib/...), never `unit` itself, which is prefixed with
            # this build's host-side `target` directory and would dangle on
            # every real boot. Found by directly inspecting the resulting
            # symlinks on a real rootfs: both of the below were absent
            # entirely (not even dangling -- ensure()'s directory creation
            # ran, but the symlink call itself apparently never had, despite
            # `systemctl status` separately reporting "enabled" via preset
            # inference rather than a real .wants symlink).
            unit_guest_path = "/usr/lib/systemd/system/plasmalogin.service"
            gfx_wants = os.path.join(etc, "systemd", "system", "graphical.target.wants")
            ensure(gfx_wants)
            link = os.path.join(gfx_wants, "plasmalogin.service")
            if not os.path.lexists(link):
                symlink(unit_guest_path, link)
            # The graphical.target.wants symlink alone only covers
            # WantedBy=graphical.target -- it does NOT cover the unit's
            # separate Alias=display-manager.service (per its own [Install]
            # section, see comment above). A real `systemctl enable` creates
            # both symlinks; this code only ever created the first one.
            # Root-caused by diffing against RC2's actual shipped image
            # (/etc/systemd/system/display-manager.service -> .../plasmalogin
            # .service, confirmed present there, confirmed absent here) --
            # graphical.target itself never resolves which display manager
            # to start without this alias, which is consistent with
            # plasmalogin.service showing "loaded, enabled" but staying
            # "inactive (dead)" through boot on a real test.
            dm_link = os.path.join(etc, "systemd", "system", "display-manager.service")
            if not os.path.lexists(dm_link):
                symlink(unit_guest_path, dm_link)
        else:
            log("plasmalogin binary present but no systemd unit shipped with it "
                "-- service not enabled.", color=YELLOW)

        log("PLM (plasmalogin) configured.", color=GREEN)
        return

    # --- SDDM fallback (used only if plasmalogin was never built) --------
    log("plasmalogin not found -- falling back to SDDM config.", color=YELLOW)
    sddm_dir = os.path.join(etc, "sddm.conf.d")
    ensure(sddm_dir)
    with open(os.path.join(sddm_dir, "autologin.conf"), "w") as f:
        f.write("[Autologin]\nUser=smech\nSession=plasma\n")
    with open(os.path.join(etc, "sddm.conf"), "w") as f:
        f.write("[Theme]\nCurrent=breeze\n\n[General]\nDisplayServer=wayland\n")

    sddm_bin = os.path.join(target, "usr", "bin", "sddm")
    if os.path.exists(sddm_bin):
        sddm_unit_path = os.path.join(etc, "systemd", "system", "sddm.service")
        ensure(os.path.dirname(sddm_unit_path))
        with open(sddm_unit_path, "w") as f:
            f.write(textwrap.dedent("""\
                [Unit]
                Description=Simple Desktop Display Manager
                After=systemd-user-sessions.service

                [Service]
                ExecStart=/usr/bin/sddm
                Restart=always

                [Install]
                Alias=display-manager.service
            """))
        # sddm_unit_path is host-prefixed (under `target`); symlinks need
        # the guest-real path instead (see the matching PLM comment above).
        sddm_unit_guest_path = "/etc/systemd/system/sddm.service"
        gfx_wants = os.path.join(etc, "systemd", "system", "graphical.target.wants")
        ensure(gfx_wants)
        link = os.path.join(gfx_wants, "sddm.service")
        if not os.path.lexists(link):
            symlink(sddm_unit_guest_path, link)
        # Same Alias=display-manager.service gap as the PLM path above --
        # fixed here too for consistency, even though PLM is the active
        # path in every build so far.
        dm_link = os.path.join(etc, "systemd", "system", "display-manager.service")
        if not os.path.lexists(dm_link):
            symlink(sddm_unit_guest_path, dm_link)
    log("SDDM configured (fallback).", color=GREEN)

def phase_kwin_deps(target):
    """Check KWin's core runtime libraries are the cross builds.

    This phase used to copy the build container's libdrm, libxkbcommon,
    libinput, libevdev and libmtdev into usr/lib wherever that file name was
    still free -- a no-op once the cross builds exist (cross-deps, phase
    libinput), but a silent container fallback whenever one of them had
    landed elsewhere. Now it fails instead.
    """
    log_phase("kwin-deps", "Check KWin runtime libraries are cross-built")
    bad = []
    for so in ("libdrm.so.2", "libxkbcommon.so.0", "libinput.so.10",
               "libevdev.so.2", "libmtdev.so.1"):
        p = os.path.realpath(os.path.join(target, "usr", "lib", so))
        if not os.path.isfile(p) or not _is_cross_built(p):
            bad.append(so)
    if bad:
        err("kwin-deps: not cross-built in usr/lib: " + ", ".join(bad)
            + " -- run cross-deps / libinput first")
    log("KWin runtime libraries are cross-built.", color=GREEN)

XWAYLAND_CROSS = [
    ("libfontenc", "1.1.8", "https://www.x.org/releases/individual/lib/libfontenc-1.1.8.tar.xz",
     "autotools", ["--with-fontrootdir=/usr/share/fonts/X11"]),
    ("libXfont2", "2.0.7", "https://www.x.org/releases/individual/lib/libXfont2-2.0.7.tar.xz",
     "autotools", ["--disable-devel-docs", "--without-xmlto", "--without-fop",
                   "--disable-selective-werror"]),
    ("xkbcomp", "1.4.7", "https://www.x.org/releases/individual/app/xkbcomp-1.4.7.tar.xz",
     "autotools", ["--with-xkb-config-root=/usr/share/X11/xkb"]),
    ("xwayland", "24.1.4", "https://www.x.org/releases/individual/xserver/xwayland-24.1.4.tar.xz",
     "meson", ["-Dxvfb=false", "-Dglamor=true", "-Dglx=true", "-Ddri3=true", "-Ddrm=true",
               "-Dsecure-rpc=false", "-Dxdmcp=false", "-Dxdm-auth-1=false",
               "-Dlibdecor=false", "-Dxwayland_ei=false", "-Dlibunwind=false",
               "-Dxselinux=false", "-Dsystemd_notify=true", "-Dsha1=libcrypto",
               "-Dipv6=true", "-Dinput_thread=true", "-Dmitshm=true",
               "-Ddocs=false", "-Ddevel-docs=false", "-Ddocs-pdf=false",
               "-Dxkb_dir=/usr/share/X11/xkb", "-Dxkb_output_dir=/var/lib/xkb",
               "-Dxkb_bin_dir=/usr/bin"]),
]


def phase_xwayland_deps(target):
    """Cross-build Xwayland and xkbcomp (with libfontenc + libXfont2), and
    install the xkb keymap data.

    Until RC4 this phase apt-installed Ubuntu's xwayland/x11-xkb-utils/
    libdecor-0-0 (in the build container, or in a throwaway podman Ubuntu
    container on other hosts) and copied the binaries plus libXfont2,
    libfontenc, libxkbfile and libdecor into the multiarch dir. Why each piece
    matters is unchanged (see the RC4 guide): without Xwayland kcminit and
    ksmserver block 90 s each ("cursor on a black screen"); without a working
    xkbcomp Xwayland crash-loops on the keymap compile and kwin gives up.
    libdecor was only a DT_NEEDED of Ubuntu's build; this one is built with
    -Dlibdecor=false (rootful decorations are not used by kwin).

    xkb_dir/xkb_bin_dir are baked into Xwayland, so they name where xkbcomp
    and the data land. The keymap data is the from-source xkeyboard-config
    built by rest-cross-deps; until 2026-11-14 a missing copy fell back to
    the build container's Ubuntu xkb-data here.

    XWAYLAND_ONLY=<name>[,...] limits a run.
    """
    log_phase("xwayland-deps", "Cross-build Xwayland, xkbcomp, libXfont2, libfontenc")
    env = _cross_deps_env(target)
    only = {n for n in os.environ.get("XWAYLAND_ONLY", "").split(",") if n}
    for name, ver, url, kind, args in XWAYLAND_CROSS:
        if only and name not in only:
            continue
        _cross_generic(target, env, name, ver, url, kind, args)
    _require_xkeyboard_config(target, "xwayland-deps")
    for b in ("Xwayland", "xkbcomp"):
        p = os.path.join(target, "usr", "bin", b)
        if not os.path.isfile(p) or not _is_cross_built(p):
            err(f"xwayland-deps: {p} missing or not cross-built")
    log("Xwayland + xkbcomp cross-built; xkb data present.", color=GREEN)


def phase_qt6uitools(target):
    log_phase("qt6uitools", "Ensure Qt6UITools present")
    if os.path.exists(os.path.join(target, "usr", "lib", "libQt6UiTools.so")):
        log("Qt6UITools already present.", color=GREEN)
        return
    for candidate in [f"/usr/lib/{MULTIARCH_TRIPLET}/libQt6UiTools.so",
                      "/usr/lib/libQt6UiTools.so"]:
        if os.path.exists(candidate):
            shutil.copy2(candidate, os.path.join(target, "usr", "lib"))
            log("Qt6UITools copied from host.", color=GREEN)
            return
    log("Qt6UITools not found -- will arrive with qtbase.", color=YELLOW)

def phase_patch_metadata(target):
    log_phase("patch-metadata", "Patch KDE metadata for SmechOS branding")
    import fnmatch
    release_file = os.path.join(target, "etc", "os-release")
    if os.path.exists(release_file):
        overrides = {
            "NAME":         "SmechOS",
            "PRETTY_NAME":  "SmechOS 1.0 RC4 (Founder Patch Edition)",
            "HOME_URL":     "https://os.smech.xyz",
            "LOGO":         "smechos-logo",
        }
        with open(release_file) as f:
            lines = f.readlines()
        done = set()
        new_lines = []
        for line in lines:
            key = line.split("=", 1)[0].strip()
            if key in overrides:
                new_lines.append(f'{key}="{overrides[key]}"\n')
                done.add(key)
            else:
                new_lines.append(line)
        for k, v in overrides.items():
            if k not in done:
                new_lines.append(f'{k}="{v}"\n')
        with open(release_file, "w") as f:
            f.writelines(new_lines)
    log("Metadata patched.", color=GREEN)

    # Logo: drop your downloaded SmechOS logo into config/branding/ under
    # either/both of these names before running this phase --
    #   config/branding/smechos-logo.svg  (preferred, scales cleanly)
    #   config/branding/smechos-logo.png  (256x256 recommended fallback)
    # This picks up whichever is present and installs it to the standard
    # icon-theme paths KDE's kinfocenter (About This System) and the LOGO=
    # os-release field above both resolve against.
    repo_root = os.path.dirname(os.path.abspath(__file__))
    branding_src = os.path.join(repo_root, "config", "branding")
    svg_src = os.path.join(branding_src, "smechos-logo.svg")
    png_src = os.path.join(branding_src, "smechos-logo.png")

    if os.path.exists(svg_src):
        dest_dir = os.path.join(target, "usr", "share", "icons", "hicolor", "scalable", "apps")
        ensure(dest_dir)
        shutil.copy2(svg_src, os.path.join(dest_dir, "smechos-logo.svg"))
        log("Installed smechos-logo.svg to hicolor scalable icon theme.", color=GREEN)
    if os.path.exists(png_src):
        dest_dir = os.path.join(target, "usr", "share", "icons", "hicolor", "256x256", "apps")
        ensure(dest_dir)
        shutil.copy2(png_src, os.path.join(dest_dir, "smechos-logo.png"))
        # Also drop a copy in pixmaps -- the simplest, most broadly-checked
        # fallback path for tools that don't walk the full hicolor theme.
        pixmaps_dir = os.path.join(target, "usr", "share", "pixmaps")
        ensure(pixmaps_dir)
        shutil.copy2(png_src, os.path.join(pixmaps_dir, "smechos-logo.png"))
        log("Installed smechos-logo.png to hicolor + pixmaps.", color=GREEN)
    if not os.path.exists(svg_src) and not os.path.exists(png_src):
        log(f"No logo found in {branding_src} -- LOGO= field is set in "
            f"os-release but has nothing to point at yet. Drop "
            f"smechos-logo.svg or smechos-logo.png there and re-run this "
            f"phase.", color=YELLOW)

    _phase_fastfetch(target)

def _phase_fastfetch(target):
    log_phase("fastfetch", f"Compile fastfetch {FASTFETCH_VER} + SmechOS branding config (cross: {CROSS_TRIPLET})")
    src    = sources(target)
    prefix = f"{target}/usr"

    tarball = os.path.join(src, f"fastfetch-{FASTFETCH_VER}.tar.gz")
    download(FASTFETCH_URL, tarball)
    bd = os.path.join(BUILD_TMP, "fastfetch")
    shutil.rmtree(bd, ignore_errors=True)
    # extract() already strips the tarball's own top-level directory
    # (default strip=1), so the real source (CMakeLists.txt etc.) lands
    # directly in bd -- there's no separate "fastfetch-{VER}" subdirectory
    # to descend into on top of that.
    extract(tarball, bd)
    # fastfetch needs only libc/libm, so it gets no install RPATH at all (the
    # default /usr/lib/<triplet> would point it at the old container-copy dir).
    cmake_install(bd, prefix, extra_args=["-DCMAKE_SKIP_INSTALL_RPATH=ON"],
                  env=_qt6_cross_env(target),
                  pkg_name="fastfetch", pkg_version=FASTFETCH_VER, cross=True)

    # System-wide default config: fastfetch checks /etc/xdg/fastfetch first
    # when no per-user config exists, so this is what a fresh SmechOS user
    # sees by default without needing to run `fastfetch --gen-config` first.
    cfg_dir = os.path.join(target, "etc", "xdg", "fastfetch")
    ensure(cfg_dir)
    # The SmechOS ASCII logo (config/branding/smechos-logo.txt, color 1 = $1) is
    # installed next to the config and used as a file logo. Without it, fall
    # back to fastfetch's automatic logo for the os-release LOGO= name.
    logo_txt = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "config", "branding", "smechos-logo.txt")
    if os.path.isfile(logo_txt):
        shutil.copy2(logo_txt, os.path.join(cfg_dir, "smechos-logo.txt"))
        logo_cfg = {"type": "file", "source": "/etc/xdg/fastfetch/smechos-logo.txt",
                    "color": {"1": "blue"}, "padding": {"top": 1, "left": 1, "right": 2}}
    else:
        log(f"No {logo_txt} -- fastfetch will use its automatic logo.", color=YELLOW)
        logo_cfg = {"type": "auto", "source": "smechos-logo",
                    "padding": {"top": 1, "left": 1, "right": 2}}
    fastfetch_config = {
        "$schema": "https://github.com/fastfetch-cli/fastfetch/raw/dev/doc/json_schema.json",
        "logo": logo_cfg,
        "display": {"separator": " -> "},
        "modules": [
            "title",
            "separator",
            {"type": "os", "key": "OS"},
            {"type": "kernel", "key": "Kernel"},
            {"type": "command", "key": "Packages",
             "text": "spk list 2>/dev/null | sed -n 's/.*Installed packages (\\([0-9]*\\)).*/\\1 (spk)/p'"},
            {"type": "de", "key": "DE"},
            {"type": "wm", "key": "WM"},
            {"type": "shell", "key": "Shell"},
            {"type": "terminal", "key": "Terminal"},
            {"type": "cpu", "key": "CPU"},
            {"type": "gpu", "key": "GPU"},
            {"type": "memory", "key": "Memory"},
            {"type": "disk", "key": "Disk"},
            "break",
            "colors"
        ]
    }
    with open(os.path.join(cfg_dir, "config.jsonc"), "w") as f:
        json.dump(fastfetch_config, f, indent=2)
    log("fastfetch installed with SmechOS-branded default config.", color=GREEN)

def phase_plasma_discover(target):
    log_phase("discover", f"Compile Plasma Discover + PackageKit + SPK backend (cross: {CROSS_TRIPLET})")
    _require_cross_built_spk(target)
    _require_cross_pkgconfig(target, ("yaml-0.1", "sqlite3", "libcurl"), "run --phase rest-cross-deps")
    src    = sources(target)
    env    = _qt6_cross_env(target)
    prefix = f"{target}/usr"
    _profile = "smechos-plasma-live"

    # Same ecm_find_qmlmodule() container-root fix as phase_kde (see its own
    # comment for the full root-cause explanation) -- Discover's own
    # CMakeLists calls ecm_find_qmlmodule(org.kde.kitemmodels REQUIRED), and
    # this phase can now start in a brand-new container on resume (once kde's
    # phase-level stamp is already done, the top-level pipeline never calls
    # phase_kde() again), so phase_kde's own copy of this fix never runs for
    # this phase's container. Needs its own copy, same unconditional/
    # non-stamped shape (--rm means this never persists between runs).
    if os.path.isdir(f"{target}/usr/qml") and not os.path.exists("/usr/qml"):
        run(["ln", "-s", f"{target}/usr/qml", "/usr/qml"], sudo=(os.geteuid() != 0))
        log(f"Symlinked /usr/qml -> {target}/usr/qml (container-root fix for ecm_find_qmlmodule)", color=GREEN)

    # Removed container copy (kde-discover-libcurl-pc-header) -- now cross-built: curl: rest-cross-deps.

    # Removed container copy (kde-discover-libyaml-headers) -- now cross-built: libyaml: rest-cross-deps.

    # Removed container copy (kde-discover-libstemmer-header) -- now cross-built: libstemmer: rest-cross-deps.

    # glib-mkenums/glib-compile-resources/glib-compile-schemas -- AppStream's
    # meson.build resolves these via gobject-2.0.pc/gio-2.0.pc's own
    # pkgconfig variables, which (since this profile's glib was built from
    # source into {target}/usr, not apt-installed) resolve to
    # {target}/usr/bin/... specifically -- confirmed via the exact configure
    # errors ("Program /mnt/.../usr/bin/glib-mkenums found: NO", then the
    # same for glib-compile-resources once that one was fixed). These are
    # build-time codegen tools that run directly on THIS container (never
    # cross-executed on target hardware), so the host's own copies are
    # correct as-is -- glib-mkenums is a pure architecture-independent
    # Python script; glib-compile-resources/glib-compile-schemas are native
    # x86_64 ELF binaries dynamically linked against the container's own
    # libc/libglib, which matches this container's own architecture, so
    # that's fine too. glib-compile-schemas copied preemptively alongside
    # (same tool family, same gap, likely needed next).
    _glib_tools_stamp = "kde-discover-glib-build-tools"
    if not _phase_done(_profile, _glib_tools_stamp):
        _dst_bindir = os.path.join(target, "usr", "bin")
        ensure(_dst_bindir)
        for _tool in ("glib-mkenums", "glib-compile-resources", "glib-compile-schemas"):
            _src_tool = f"/usr/bin/{_tool}"
            _dst_tool = os.path.join(_dst_bindir, _tool)
            if os.path.isfile(_src_tool) and not os.path.isfile(_dst_tool):
                shutil.copy2(_src_tool, _dst_tool)
                os.chmod(_dst_tool, 0o755)
        _mark_done(_profile, _glib_tools_stamp)
        log("Copied glib-mkenums/glib-compile-resources/glib-compile-schemas into target rootfs", color=GREEN)

    # AppStream
    url     = f"https://www.freedesktop.org/software/appstream/releases/AppStream-{APPSTREAM_VER}.tar.xz"
    tarball = os.path.join(src, f"AppStream-{APPSTREAM_VER}.tar.xz")
    download(url, tarball)
    bd = os.path.join(BUILD_TMP, "appstream")
    shutil.rmtree(bd, ignore_errors=True)
    extract(tarball, bd)
    # Tarball has leading ./ so strip-components 1 leaves AppStream-VER/ as subdir
    bd_src = os.path.join(bd, f"AppStream-{APPSTREAM_VER}")
    # Remove Qt test subdir — QtTest is not in our build root and the tests aren't needed
    qt_tests_dir = os.path.join(bd_src, "qt", "tests")
    if os.path.isdir(qt_tests_dir):
        qt_meson = os.path.join(bd_src, "qt", "meson.build")
        with open(qt_meson) as f: content = f.read()
        content = content.replace("subdir('tests/')", "# subdir('tests/')  # disabled: no QtTest")
        content = content.replace("subdir('tests')", "# subdir('tests')  # disabled: no QtTest")
        with open(qt_meson, "w") as f: f.write(content)
    _patch_appstream_native_version(bd_src)
    # Native appstream.pc (for the native-appstream check _patch_
    # appstream_native_version above makes satisfiable) lives at this
    # container's normal arch-specific pkgconfig path, but _qt6_cross_env's
    # PKG_CONFIG_LIBDIR applies globally -- to EVERY pkg-config lookup,
    # not just target/host ones -- so meson's native: true probe can't
    # see it there either. Same copy-into-target-plain-pkgconfig-dir fix
    # as every other .pc gap in this phase (confirmed: appstream.pc's own
    # Requires: glib-2.0/gio-2.0/gobject-2.0 are already satisfied in
    # target from earlier phases).
    _native_appstream_pc_stamp = "kde-discover-native-appstream-pc"
    if not _phase_done(_profile, _native_appstream_pc_stamp):
        _dst_pc = os.path.join(target, "usr", "lib", "pkgconfig", "appstream.pc")
        if not os.path.isfile(_dst_pc):
            shutil.copy2(f"/usr/lib/{MULTIARCH_TRIPLET}/pkgconfig/appstream.pc", _dst_pc)
        _mark_done(_profile, _native_appstream_pc_stamp)
        log("Copied native appstream.pc into target rootfs", color=GREEN)
    # -Dgir=false: AppStream's meson.build unconditionally does
    # dependency('gobject-introspection-1.0', ...) when gir is enabled
    # (the default). Building a working cross g-ir-scanner (which has to
    # introspect the actual compiled TARGET binary, not just probe a .pc
    # file) is a different order of problem than every other fix in this
    # phase -- disproportionate for data this pipeline's own packages
    # never consume (GIR/typelib is for language bindings only), same
    # judgment call as skipping krdp/kde-gtk-config above.
    #
    # -Dqt=true needs moc/uic/rcc/lrelease -- genuinely NATIVE (build-
    # machine) programs, never target-cross-compiled ones (they generate
    # C++ source at build time; CMake-based KDE/Qt packages get this for
    # free via -DQT_HOST_PATH, which cmake_install() always threads
    # through for cross=True builds, but Meson's Qt module has no
    # equivalent built-in QT_HOST_PATH concept -- it only probes a few
    # generic PATH names (moc6/moc-qt6/moc, confirmed via the real
    # configure error) plus the TARGET's own (nonexistent as real
    # executables) libexec/bin paths. Fix: point PATH at the real native
    # tools already built by phase_qt_deps's host pass, confirmed at
    # qt6-host-install/{libexec/{moc,uic,rcc}, bin/lrelease}. Passed via
    # meson_install()'s extra_path= (its own PATH rebuild would otherwise
    # silently discard anything set directly on env["PATH"] -- see that
    # function's own comment). Scoped to just this one call since no
    # other meson-based package in this profile needs Qt build tools.
    _qt_host_tool_dirs = (f"{os.path.join(BUILD_TMP, 'qt6-host-install', 'libexec')}:"
                           f"{os.path.join(BUILD_TMP, 'qt6-host-install', 'bin')}")
    meson_install(bd_src, prefix,
        extra_args=["-Ddocs=false", "-Dapidocs=false",
                    "-Dcompose=false", "-Dqt=true", "-Dgir=false"],
        env=env, pkg_name="appstream", pkg_version=APPSTREAM_VER,
        cross_file=_meson_cross_file(), extra_path=_qt_host_tool_dirs)

    # AppStreamQtConfig.cmake's generated PACKAGE_PREFIX_DIR computation
    # (get_filename_component(... "${CMAKE_CURRENT_LIST_DIR}/../../../../"
    # ABSOLUTE)) assumes the config lands 4 directory levels below the
    # install prefix (e.g. a multiarch lib/<triplet>/cmake/Name layout).
    # This profile installs it the plain 3-levels-deep way instead (usr/
    # lib/cmake/AppStreamQt), so the extra ".." walks one directory too far
    # up (to the target root, not .../usr) and every consumer (Discover's
    # libdiscover/*) fails with "Imported target AppStreamQt includes
    # non-existent path .../include/" at configure time. Correct the
    # literal traversal depth in the installed file to match where it
    # actually lives. Deliberately NOT stamp-gated: AppStream's own build
    # dir gets wiped and meson_install() reruns unconditionally every time
    # this phase runs (no stamp on AppStream itself), regenerating this
    # exact same broken file each time -- a one-time stamped patch here
    # would silently stop re-applying after the first successful run and
    # the very next restart hit this same error again (confirmed in
    # practice). Same unconditional shape as the /usr/qml symlink fix above.
    _asqt_cfg = os.path.join(prefix, "lib", "cmake", "AppStreamQt", "AppStreamQtConfig.cmake")
    if os.path.isfile(_asqt_cfg):
        with open(_asqt_cfg) as f:
            _asqt_txt = f.read()
        _asqt_fixed_txt = _asqt_txt.replace(
            '"${CMAKE_CURRENT_LIST_DIR}/../../../../" ABSOLUTE)',
            '"${CMAKE_CURRENT_LIST_DIR}/../../../" ABSOLUTE)')
        if _asqt_fixed_txt != _asqt_txt:
            with open(_asqt_cfg, "w") as f:
                f.write(_asqt_fixed_txt)
            log("Fixed AppStreamQtConfig.cmake's PACKAGE_PREFIX_DIR depth", color=GREEN)

    # Removed container copy (kde-discover-sqlite3-header) -- now cross-built: sqlite: rest-cross-deps.

    # PackageKit needs gmodule-2.0 (dlopens its backend .so via GModule).
    # glib's own cross-build only generated gmodule-no-export-2.0.pc --
    # meson's export-dynamic linker-flag probe for the plain gmodule-2.0.pc
    # variant doesn't resolve correctly when cross-compiling, so that .pc
    # never got written. The no-export .pc is otherwise identical content
    # (same lib, same Requires); synthesize the missing gmodule-2.0.pc from
    # it, restoring the --export-dynamic flag so plugin-exported symbols
    # stay visible to GModule-loaded backends at runtime.
    _gmodule_pc_stamp = "kde-discover-gmodule-pc"
    if not _phase_done(_profile, _gmodule_pc_stamp):
        _no_export_pc = os.path.join(prefix, "lib", "pkgconfig", "gmodule-no-export-2.0.pc")
        _export_pc = os.path.join(prefix, "lib", "pkgconfig", "gmodule-2.0.pc")
        if os.path.exists(_no_export_pc) and not os.path.exists(_export_pc):
            with open(_no_export_pc) as f:
                _pc_txt = f.read()
            _pc_txt = _pc_txt.replace("Name: GModule", "Name: GModule")
            _pc_txt = _pc_txt.replace(
                "Libs: -L${libdir} -lgmodule-2.0 -pthread",
                "Libs: -L${libdir} -Wl,--export-dynamic -lgmodule-2.0 -pthread")
            with open(_export_pc, "w") as f:
                f.write(_pc_txt)
        _mark_done(_profile, _gmodule_pc_stamp)

    # PackageKit
    url     = f"https://www.freedesktop.org/software/PackageKit/releases/PackageKit-{PACKAGEKIT_VER}.tar.xz"
    tarball = os.path.join(src, f"PackageKit-{PACKAGEKIT_VER}.tar.xz")
    download(url, tarball)
    bd = os.path.join(BUILD_TMP, "packagekit")
    shutil.rmtree(bd, ignore_errors=True)
    extract(tarball, bd)
    # -Dgobject_introspection=false: same reasoning as AppStream's
    # -Dgir=false above -- PackageKit also defaults this option to true.
    # -Dbash_completion=false: dependency("bash-completion") just resolves
    # an install directory via a pkgconfig variable -- no bash shell ships
    # in this profile's target, nothing in the pipeline consumes completion
    # scripts, not worth adding a host package for.
    meson_install(bd, prefix,
        extra_args=["-Ddaemon_tests=false", "-Dlocal_checkout=false",
                    "-Dgstreamer_plugin=false", "-Dgtk_module=false",
                    "-Dgobject_introspection=false", "-Dbash_completion=false"],
        env=env, pkg_name="packagekit", pkg_version=PACKAGEKIT_VER,
        cross_file=_meson_cross_file())

    # packagekit-qt (Qt6 bindings for PackageKit — required by Discover)
    _pf = "smechos-plasma-live"
    pkqt_stamp = f"packagekitqt-{PACKAGEKITQT_VER}"
    if not _phase_done(_pf, pkqt_stamp):
        pkqt_url     = f"https://github.com/PackageKit/packagekit-qt/archive/refs/tags/v{PACKAGEKITQT_VER}.tar.gz"
        pkqt_tarball = os.path.join(src, f"packagekit-qt-{PACKAGEKITQT_VER}.tar.gz")
        download(pkqt_url, pkqt_tarball)
        pkqt_bd = os.path.join(BUILD_TMP, "packagekit-qt")
        shutil.rmtree(pkqt_bd, ignore_errors=True)
        extract(pkqt_tarball, pkqt_bd)
        cmake_install(pkqt_bd, prefix,
            extra_args=[f"-DCMAKE_PREFIX_PATH={prefix}"],
            env=env, pkg_name="packagekit-qt", pkg_version=PACKAGEKITQT_VER, cross=True)
        _mark_done(_pf, pkqt_stamp)

    # The spk phase cross-builds SPK before Discover and owns usr/bin/spk.
    # Never replace it with a prebuilt GitHub release binary here.

    # SPK PackageKit script backend
    backend_dir = os.path.join(target, "usr", "lib", "packagekit-backend")
    ensure(backend_dir)
    with open(os.path.join(backend_dir, "pk-backend-spk.py"), "w") as f:
        f.write(textwrap.dedent("""\
            #!/usr/bin/env python3
            import subprocess, sys
            proc = subprocess.Popen(["spk", "packagekit-backend"],
                stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr)
            sys.exit(proc.wait())
        """))
    os.chmod(os.path.join(backend_dir, "pk-backend-spk.py"), 0o755)

    pk_conf = os.path.join(target, "etc", "PackageKit")
    ensure(pk_conf)
    with open(os.path.join(pk_conf, "PackageKit.conf"), "w") as f:
        f.write("[Daemon]\nDefaultBackend=spk\n")

    # Plasma Discover
    url     = f"https://download.kde.org/stable/plasma/{PLASMA_VER}/discover-{PLASMA_VER}.tar.xz"
    tarball = os.path.join(src, f"discover-{PLASMA_VER}.tar.xz")
    download(url, tarball)
    bd = os.path.join(BUILD_TMP, "discover")
    shutil.rmtree(bd, ignore_errors=True)
    extract(tarball, bd)
    cmake_install(bd, prefix,
        extra_args=["-DWITH_KCM=OFF", "-DWITH_SNAP=OFF",
                    "-DWITH_FLATPAK=ON", "-DWITH_FWUPD=ON",
                    "-DWITH_PACKAGEKIT=ON",
                    "-DCMAKE_INSTALL_LIBDIR=lib",
                    "-DBUILD_TESTING=OFF",
                    f"-DCMAKE_PREFIX_PATH={prefix}"],
        env=env, build_dir=os.path.join(BUILD_TMP, "discover-build"),
        pkg_name="plasma-discover", pkg_version=PLASMA_VER, cross=True)
    log("Plasma Discover + PackageKit + Flatpak + fwupd installed.", color=GREEN)

# ── Package bundling ─────────────────────────────────────────────────────────

def phase_bundle_packages(target):
    """Bundle compiled output into .tar.xz packages consumable by spk install."""
    log_phase("bundle", "Bundle compiled output into spk-installable .tar.xz packages")
    # NOT /tmp: this build always runs inside an ephemeral `podman run --rm`
    # container (see the whole session's workflow) whose /tmp is the
    # container's own writable layer, discarded the instant it exits --
    # only /mnt (bind-mounted from the host) survives. A prior run
    # confirmed this the hard way: the bundle step logged real non-zero
    # .tar.xz sizes and sha256 hashes, but /tmp/smechos-packages was
    # completely gone moments after the container exited -- every package
    # silently lost despite "BUILD COMPLETE".
    out = "/mnt/smechos-packages"
    shutil.rmtree(out, ignore_errors=True)
    ensure(out)

    import hashlib

    def tar_paths(pkg_name, paths, prefix=None):
        """Create pkg_name.tar.xz from a list of (src_glob_or_dir, archive_path) tuples."""
        out_file = os.path.join(out, f"{pkg_name}.tar.xz")
        args = ["tar", "-cJf", out_file]
        # Build a list of existing paths relative to target
        includes = []
        for rel in paths:
            full = os.path.join(target, rel.lstrip("/"))
            if os.path.exists(full):
                includes.append(rel.lstrip("/"))
            else:
                log(f"  {pkg_name}: skipping missing path {rel}", color=YELLOW)
        if not includes:
            log(f"  {pkg_name}: no files found, skipping", color=YELLOW)
            return
        run(["tar", "-cJf", out_file, "-C", target] + includes)
        size  = os.path.getsize(out_file) // 1_048_576
        h     = hashlib.sha256()
        with open(out_file, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        log(f"  {pkg_name}.tar.xz  {size} MB  sha256:{h.hexdigest()[:16]}…", color=GREEN)

    tar_paths("base-system", [
        "usr/bin/bash", "usr/bin/sh", "bin",
        "usr/bin/coreutils", "usr/bin/grep", "usr/bin/sed", "usr/bin/gawk",
        "usr/bin/tar", "usr/bin/gzip", "usr/bin/xz", "usr/bin/find",
        "usr/lib/libc.so", "usr/lib/libm.so",
        "etc/passwd", "etc/group", "etc/shells", "etc/hostname",
        "etc/hosts", "etc/resolv.conf", "etc/fstab", "etc/os-release",
        "etc/spk-repo-conf.yaml",
    ])

    tar_paths("kernel-modules", [
        "boot/vmlinuz", "boot/System.map", "lib/modules",
    ])

    tar_paths("firmware", [
        "lib/firmware",
    ])

    tar_paths("bootloader-grub", [
        "usr/lib/grub", "usr/bin/grub-install", "usr/bin/grub-mkconfig",
        "usr/bin/grub-mkimage", "usr/bin/grub-probe",
        "usr/share/grub", "boot/grub",
    ])

    tar_paths("qt6", [
        "usr/lib/libQt6Core.so.6", "usr/lib/libQt6Gui.so.6",
        "usr/lib/libQt6Widgets.so.6", "usr/lib/libQt6Network.so.6",
        "usr/lib/libQt6DBus.so.6", "usr/lib/libQt6Qml.so.6",
        "usr/lib/libQt6Quick.so.6", "usr/lib/libQt6Svg.so.6",
        "usr/lib/libQt6WaylandClient.so.6", "usr/lib/libQt6Multimedia.so.6",
        "usr/lib/qt6", "usr/plugins", "usr/qml",
    ])

    # dri/gallium-pipe are only installed under the arch-qualified dir --
    # confirmed via find, unlike the individual libGL/libEGL/etc SONAMEs
    # above which _symlink_arch_libs() mirrors to bare usr/lib/ too.
    tar_paths("mesa-graphics", [
        "usr/lib/libGL.so.1", "usr/lib/libEGL.so.1",
        "usr/lib/libgbm.so.1", "usr/lib/libglapi.so.0",
        "usr/lib/libvulkan.so.1",
        f"usr/lib/{MULTIARCH_TRIPLET}/dri", f"usr/lib/{MULTIARCH_TRIPLET}/gallium-pipe",
        "usr/share/vulkan", "usr/share/glvnd",
    ])

    # Real names verified directly against actual build output (not the
    # approximate/guessed names this manifest originally had -- e.g. there
    # is no "KF6Core", KDE Frameworks names each split module explicitly:
    # KF6CoreAddons, KF6ConfigCore/ConfigGui, KF6KIOCore/KIOWidgets/etc.
    tar_paths("kde-frameworks", [
        "usr/lib/libKF6CoreAddons.so.6", "usr/lib/libKF6ConfigCore.so.6",
        "usr/lib/libKF6ConfigGui.so.6",
        "usr/lib/libKF6ConfigWidgets.so.6", "usr/lib/libKF6I18n.so.6",
        "usr/lib/libKF6IconThemes.so.6", "usr/lib/libKF6KIOCore.so.6",
        "usr/lib/libKF6KIOWidgets.so.6", "usr/lib/libKF6KIOGui.so.6",
        "usr/lib/libKF6KIOFileWidgets.so.6",
        "usr/lib/libKF6Parts.so.6", "usr/lib/libKF6Service.so.6",
        "usr/lib/libKF6Solid.so.6", "usr/lib/libKF6WindowSystem.so.6",
        "usr/lib/libKF6XmlGui.so.6",
        "usr/share/kf6", "usr/share/locale",
    ])

    # kwin_x11 deliberately not listed: SmechOS is Wayland-only by design
    # (see project memory on the Plasma 6.6 LTS pivot -- X11 *session*
    # support doesn't matter here, only XWayland app compatibility does,
    # handled separately by phase_xwayland_deps). libPlasma/libPlasmaQuick
    # are capitalized this way in the real build output.
    #
    # Re-verified against actual build output post-BUILD-COMPLETE (the
    # previous version of this manifest silently skipped 3 of 11 paths --
    # never caught because a skip only logs a warning, not a hard error):
    #   - libPlasma's real current SONAME is .so.7 (confirmed via
    #     usr/lib/x86_64-linux-gnu/libPlasma.so.7 -> libPlasma.so.6.6.6,
    #     the real, root-owned, freshly-built symlink) -- ".so.6" doesn't
    #     exist as a bare SONAME file at all, only full point-release
    #     filenames like libPlasma.so.6.6.6 do. A STALE, wrongly-versioned
    #     bare usr/lib/libPlasma.so.7 -> libPlasma.so.6.7.2 symlink also
    #     exists (smech-owned, older, from earlier session cruft) --
    #     deliberately using the arch-qualified path here to bypass it.
    #   - kwin has no usr/lib/kwin at all; its real plugin dir is
    #     usr/lib/x86_64-linux-gnu/plugins/kwin.
    #   - plasma-desktop is not a literal directory/binary in modern
    #     Plasma 6 -- its functionality is plasmashell plus a long list of
    #     individually-named plasma-apply-*/plasma-open-settings/etc.
    #     binaries (already living in usr/bin, not separately bundled
    #     here) and KCM .so's scattered directly under
    #     usr/lib/x86_64-linux-gnu/ by name -- no single path to include,
    #     so the entry is dropped rather than pointing at something fake.
    tar_paths("plasma", [
        "usr/bin/plasmashell", "usr/bin/kwin_wayland",
        "usr/bin/sddm", "usr/bin/startplasma-wayland",
        "usr/bin/krunner", "usr/bin/kscreen-doctor",
        f"usr/lib/{MULTIARCH_TRIPLET}/libPlasma.so.7",
        "usr/lib/libPlasmaQuick.so.7",
        f"usr/lib/{MULTIARCH_TRIPLET}/plugins/kwin",
        "usr/share/plasma", "usr/share/sddm",
        "usr/share/applications/org.kde.plasmashell.desktop",
        "etc/sddm.conf.d",
    ])

    tar_paths("plasma-discover", [
        "usr/bin/plasma-discover",
        "usr/lib/plasma-discover",
        "usr/share/applications/org.kde.discover.desktop",
    ])

    # packagekitd installs to usr/libexec, not usr/bin (confirmed via find --
    # meson's default libexecdir). usr/lib/x86_64-linux-gnu/packagekit-backend
    # holds PackageKit's own compiled stub/test backends (dummy, apt, test_*)
    # -- irrelevant to SmechOS (the "apt" one would try to exec apt-get,
    # which doesn't exist on target) but harmless to leave in place.
    # usr/lib/packagekit-backend (bare, NOT arch-qualified -- a genuinely
    # different directory) is where the actual pk-backend-spk.py script
    # backend lives, confirmed via DefaultBackend=spk in PackageKit.conf --
    # this manifest previously omitted it entirely, meaning the one backend
    # that actually matters was never shipped. usr/bin/spk is the real spk
    # binary that pk-backend-spk.py execs into ("spk packagekit-backend") --
    # without it the script backend fails immediately at runtime.
    tar_paths("packagekit-spk", [
        "usr/libexec/packagekitd",
        f"usr/lib/{MULTIARCH_TRIPLET}/packagekit-backend",
        "usr/lib/packagekit-backend",
        "usr/bin/spk",
        "usr/share/dbus-1/system-services/org.freedesktop.PackageKit.service",
        "etc/PackageKit",
    ])

    log(f"All packages written to {out}", color=GREEN)
    log("Upload these to the GitHub Release and set RELEASE_BASE_URL in spk.", color=YELLOW)

# Development-only files: headers, static libs, libtool archives, pkg-config /
# CMake / qmake / aclocal / GObject-introspection / Vala metadata, the CPython
# config dir, and the unversioned `libfoo.so -> libfoo.so.N` link that only the
# linker uses. They are needed to BUILD against a component, never to run it,
# so the live image and the runtime .spkg packages leave them out and the
# `<name>-dev` packages carry them. (SMECH_KEEP_DEV=1 keeps them in the image.)
_DEV_DIR_NAMES = {"pkgconfig", "cmake", "mkspecs", "aclocal", "gir-1.0", "vala"}

def _is_dev_rel(rel, target, is_dir=False):
    parts = rel.strip("/").split("/")
    if parts[:2] == ["usr", "include"] or parts[:3] == ["usr", "local", "include"]:
        return True
    if parts[:3] == ["usr", "share", "ECM"]:
        return True
    names = parts if is_dir else parts[:-1]
    if parts[0] == "usr" and any(n in _DEV_DIR_NAMES for n in names):
        return True
    if any(n.startswith("config-3") for n in names) and any(n.startswith("python3") for n in names):
        return True
    if is_dir:
        return False
    name = parts[-1]
    if name.endswith((".a", ".la")):
        return True
    p = os.path.join(target, rel)
    if name.endswith(".so") and os.path.islink(p):
        return os.path.basename(os.readlink(p)).startswith(name + ".")
    return False

def _dev_exclusions(target):
    """Absolute paths for mksquashfs -ef: whole dev directories where possible
    (cheap), individual dev files elsewhere."""
    out = []
    for dirpath, dirnames, filenames in os.walk(target):
        rel_dir = os.path.relpath(dirpath, target)
        keep = []
        for d in sorted(dirnames):
            rel = d if rel_dir == "." else f"{rel_dir}/{d}"
            if _is_dev_rel(rel, target, is_dir=True) and not os.path.islink(os.path.join(dirpath, d)):
                out.append(os.path.join(dirpath, d))
            else:
                keep.append(d)
        dirnames[:] = keep
        for fn in sorted(filenames):
            rel = fn if rel_dir == "." else f"{rel_dir}/{fn}"
            if _is_dev_rel(rel, target):
                out.append(os.path.join(dirpath, fn))
    return out

BASE_FILES_PKG = "smechos-base-files"
# Never packaged: pseudo/runtime filesystems, scratch, the spk database
# bundle-spkg regenerates itself.
_BASE_FILES_SKIP = ("proc", "sys", "dev", "run", "tmp", "var/tmp", "var/lib/spk/installed")


def _write_base_files_manifest(target, manifest_dir):
    """Record every path in the target that no component manifest owns as
    one more component, smechos-base-files, so the .spkg set is complete:
    an image made only from the packages gets /etc, the FHS links, glibc's
    runtime/locale/ldconfig, generated caches and anything else written
    outside cmake/meson/_record_component_manifest. Regenerated each run."""
    own = os.path.join(manifest_dir, f"{BASE_FILES_PKG}.filelist")
    if os.path.exists(own):
        os.remove(own)
    owned = set()
    for fn in os.listdir(manifest_dir):
        if fn.endswith(".filelist"):
            with open(os.path.join(manifest_dir, fn)) as f:
                lines = f.read().splitlines()
            owned.update(l for l in lines[1:] if l)
    unowned = []
    for dirpath, dirnames, filenames in os.walk(target):
        rel_dir = os.path.relpath(dirpath, target)
        rel_dir = "" if rel_dir == "." else rel_dir
        keep = []
        for d in sorted(dirnames):
            rel = f"{rel_dir}/{d}" if rel_dir else d
            if rel in _BASE_FILES_SKIP:
                continue
            if os.path.islink(os.path.join(dirpath, d)):
                if rel not in owned:
                    unowned.append(rel)       # e.g. bin -> usr/bin
                continue
            keep.append(d)
        dirnames[:] = keep
        for fn in sorted(filenames):
            rel = f"{rel_dir}/{fn}" if rel_dir else fn
            if rel not in owned:
                unowned.append(rel)
    with open(own, "w") as f:
        f.write(f"version: {time.strftime('%Y.%m.%d')}\n")
        f.write("\n".join(unowned) + ("\n" if unowned else ""))
    log(f"{BASE_FILES_PKG}: {len(unowned)} path(s) no component manifest owns "
        f"-> packaged as {BASE_FILES_PKG}", color=GREEN)
    return unowned


def phase_bundle_spkg_packages(target):
    """Emit one real .spkg (control.tar.xz + data.tar.xz, the format
    Smech-Labs/spk v2.2.0+ understands) per component recorded by
    _record_component_manifest. As of this pass, that's essentially
    everything the smechos-plasma-live profile builds: every KF6 module,
    Plasma app, and Qt6 module (via cmake_install()/meson_install()'s
    pkg_name=/pkg_version=); the KDE third-party deps that used to bypass
    that (qca, qcoro, polkit-qt-1, pulseaudio-qt, qtkeychain,
    plasma-wayland-protocols, libdisplay-info, xkbcommon); Mesa and
    Mesa-CL; Wayland, wayland-protocols, libinput, libeis; systemd (plus
    its own gperf/libcap/util-linux deps and vendored runtime libs as
    their own small packages); the Discover stack (AppStream, PackageKit,
    packagekit-qt, Plasma Discover); Calamares (plus yaml-cpp,
    extra-cmake-modules, kpmcore); fastfetch; the kernel; firmware; GRUB;
    the base glibc userland (bash/coreutils/grep/sed/gawk/findutils/tar/
    gzip/xz, each its own package, plus the FHS/glibc-runtime bootstrap
    itself); the live-initramfs; and Firefox (via a direct
    _record_component_manifest() call around its plain download+extract,
    since it never goes through cmake_install()/meson_install() at all).
    Also writes index.txt, which spk v2.4.0+'s `create-live-image` fetches
    to discover what to install.

    Deliberately NOT atomized: `cmake-bootstrap` installs to the build
    container's own /usr/local, never under `target` at all -- there is
    nothing to scan for it, an empty manifest would just be a fake entry.
    It's a build tool this pipeline needs to run, not something that ships
    in the image.

    Manifest attribution is by install mtime window (see
    _record_component_manifest), not real dependency tracking -- a file
    whose mtime happens to fall inside two components' install windows
    (rare, but possible for something touched again by a later step)
    could in principle land in both manifests. Good enough for real,
    working per-component packages today; a stronger guarantee would
    need syscall-level file tracking (strace/fanotify), which is real
    future work, not attempted here.
    """
    from scripts.spkg_index import write_pinned_index
    log_phase("bundle-spkg", "Emit per-component .spkg packages from recorded manifests")
    manifest_dir = os.path.join(sources(target), SPKG_MANIFEST_DIRNAME)
    if not os.path.isdir(manifest_dir):
        err(f"No manifests found at {manifest_dir} -- the kde/qt-deps phases must "
            f"run (not just be skipped via an existing stamp) to record any "
            f"per-component manifests.")

    # /mnt, not /tmp -- this build runs inside an ephemeral `podman run --rm`
    # container whose /tmp is discarded on exit (see phase_bundle_packages's
    # comment above, learned the hard way).
    out = "/mnt/smechos-packages-spkg"
    ensure(out)
    _write_base_files_manifest(target, manifest_dir)

    count, skipped = 0, 0
    index_entries = []
    # SPKG_ONLY=name1,name2 limits the run to those components (the index is
    # merged, not replaced), so a few new packages don't need a full repackage.
    _spkg_only = {n for n in os.environ.get("SPKG_ONLY", "").split(",") if n}
    meta_stanzas = {}

    # Real dependencies: map every shared library a package ships to that
    # package, read each ELF's NEEDED entries, and depend on the providers.
    # spk refuses dependency cycles, so edges that would close one are dropped
    # (package granularity makes cycles easy to create, e.g. two KF6 packages
    # that each use a library from the other).
    _all_files = {}
    _versions = {}
    for _fn in sorted(os.listdir(manifest_dir)):
        if _fn.endswith(".filelist"):
            with open(os.path.join(manifest_dir, _fn)) as _f:
                _ls = _f.read().splitlines()
            if _ls and _ls[0].startswith("version:"):
                _all_files[_fn[: -len(".filelist")]] = [l for l in _ls[1:] if l]
                _versions[_fn[: -len(".filelist")]] = _ls[0].split(":", 1)[1].strip()
    _provides = {}
    for _pn, _fl in _all_files.items():
        for _rel in _fl:
            _b = os.path.basename(_rel)
            if ".so" in _b:
                _provides.setdefault(_b, _pn)
    _raw_deps = {_pn: set() for _pn in _all_files}
    for _pn, _fl in _all_files.items():
        for _rel in _fl:
            _p = os.path.join(target, _rel)
            if os.path.islink(_p) or not os.path.isfile(_p):
                continue
            if ".so" not in _rel and not _rel.startswith(("usr/bin/", "usr/sbin/", "usr/libexec/", "usr/lib/libexec/")):
                continue
            with open(_p, "rb") as _f:
                if _f.read(4) != b"\x7fELF":
                    continue
            _out = subprocess.run(["readelf", "-d", _p], capture_output=True, text=True).stdout
            for _so in re.findall(r"Shared library: \[(.+?)\]", _out):
                _dep = _provides.get(_so)
                if _dep and _dep != _pn:
                    _raw_deps[_pn].add(_dep)
    for _pn, _extra in EXPLICIT_SPKG_DEPS.items():
        if _pn in _raw_deps:
            _raw_deps[_pn].update(d for d in _extra if d in _all_files and d != _pn)
    _spkg_deps = {_pn: set() for _pn in _all_files}

    def _reaches(_src, _dst):
        _seen, _stack = set(), [_src]
        while _stack:
            _cur = _stack.pop()
            if _cur == _dst:
                return True
            if _cur in _seen:
                continue
            _seen.add(_cur)
            _stack.extend(_spkg_deps[_cur])
        return False

    _dropped = 0
    for _pn in sorted(_raw_deps):
        for _dep in sorted(_raw_deps[_pn]):
            if _reaches(_dep, _pn):
                _dropped += 1
            else:
                _spkg_deps[_pn].add(_dep)
    log(f"spkg dependency graph: {sum(len(v) for v in _spkg_deps.values())} edge(s), "
        f"{_dropped} dropped to avoid cycles.", color=GREEN)

    # Register every component in the image's own spk database (one text file
    # per package at var/lib/spk/installed/<name>, same format spk writes on
    # install), so `spk list`, `spk remove` and fastfetch's package count see
    # what is on the image. Only files that exist on disk are recorded.
    _db_dir = os.path.join(target, "var", "lib", "spk", "installed")
    shutil.rmtree(_db_dir, ignore_errors=True)
    ensure(_db_dir)
    _registered = 0
    for _pn in sorted(_all_files):
        _present = [r for r in _all_files[_pn] if os.path.lexists(os.path.join(target, r))]
        if not _present:
            continue
        with open(os.path.join(_db_dir, _pn), "w") as _f:
            _f.write(f"version: {_versions[_pn]}\narchitecture: x86_64\n"
                     f"depends: {', '.join(sorted(_spkg_deps[_pn]))}\n"
                     f"provides: \nconflicts: \nfiles:\n")
            _f.write("\n".join(_present) + "\n")
        _registered += 1
    log(f"Registered {_registered} component(s) in {_db_dir}.", color=GREEN)
    if os.environ.get("SPKG_REGISTER_ONLY") == "1":
        log("SPKG_REGISTER_ONLY=1 -- skipping .spkg packaging.", color=YELLOW)
        return

    # Development files go to a SEPARATE repo dir (own index.txt/index.meta), so
    # `spk create-live-image` -- which installs whatever the main index lists --
    # never pulls them into the live image. Each -dev package depends on its
    # runtime package; a headers-only component has only the -dev package.
    out_dev = out + "-dev"
    ensure(out_dev)
    dev_entries = []
    dev_meta = {}
    import hashlib

    def _emit_spkg(pkg_name, version, files, dest, _dep_str, desc):
        stage = os.path.join(BUILD_TMP, f"spkg-stage-{pkg_name}")
        shutil.rmtree(stage, ignore_errors=True)
        control_dir = os.path.join(stage, "control")
        payload_dir = os.path.join(stage, "payload")
        ensure(control_dir)
        ensure(payload_dir)

        missing = 0
        for rel in files:
            src_path = os.path.join(target, rel)
            dst_path = os.path.join(payload_dir, rel)
            if not os.path.exists(src_path) and not os.path.islink(src_path):
                missing += 1
                continue
            ensure(os.path.dirname(dst_path))
            if os.path.islink(src_path):
                symlink(os.readlink(src_path), dst_path)
            else:
                shutil.copy2(src_path, dst_path)
        if missing:
            log(f"{pkg_name}: {missing} manifest file(s) no longer exist on disk "
                f"(overwritten/removed by a later phase) -- packaged anyway, "
                f"skipping those entries.", color=YELLOW)

        # Control metadata is written after the payload so it can carry the
        # installed size; sha256sums covers every regular payload file.
        _size = 0
        _sums = []
        for _root, _dirs, _fnames in os.walk(payload_dir):
            for _fn in sorted(_fnames):
                _fp = os.path.join(_root, _fn)
                if os.path.islink(_fp):
                    continue
                _size += os.path.getsize(_fp)
                _h = hashlib.sha256()
                with open(_fp, "rb") as _f:
                    for _chunk in iter(lambda: _f.read(1 << 20), b""):
                        _h.update(_chunk)
                _sums.append(f"{_h.hexdigest()}  {os.path.relpath(_fp, payload_dir)}")
        with open(os.path.join(control_dir, "sha256sums"), "w") as f:
            f.write("\n".join(sorted(_sums, key=lambda s: s.split('  ', 1)[1])) + "\n")
        with open(os.path.join(control_dir, "control"), "w") as f:
            f.write(f"name: {pkg_name}\n")
            f.write(f"version: {version}\n")
            f.write("architecture: x86_64\n")
            f.write("maintainer: Smech Labs <smech@smech.xyz>\n")
            f.write(f"installed-size: {(_size + 1023) // 1024}\n")
            f.write("homepage: https://smech.xyz\n")
            f.write(f"depends: {_dep_str}\n")
            f.write(f"description: {desc}\n")
        run(["tar", "-cJf", os.path.join(stage, "control.tar.xz"), "-C", control_dir, "."])
        run(["tar", "-cJf", os.path.join(stage, "data.tar.xz"), "-C", payload_dir, "."])
        spkg_path = os.path.join(dest, f"{pkg_name}.spkg")
        run(["tar", "-cf", spkg_path, "-C", stage, "control.tar.xz", "data.tar.xz"])
        shutil.rmtree(stage, ignore_errors=True)

        size_kb = os.path.getsize(spkg_path) / 1024
        log(f"  {pkg_name}.spkg  {version}  {size_kb:.0f} KB  ({len(files)} files)",
            color=GREEN)

    for fname in sorted(os.listdir(manifest_dir)):
        if not fname.endswith(".filelist"):
            continue
        pkg_name = fname[: -len(".filelist")]
        if _spkg_only and pkg_name not in _spkg_only and f"{pkg_name}-dev" not in _spkg_only:
            continue
        with open(os.path.join(manifest_dir, fname)) as f:
            lines = f.read().splitlines()
        if not lines or not lines[0].startswith("version:"):
            log(f"Skipping {pkg_name}: manifest missing version header", color=YELLOW)
            skipped += 1
            continue
        version = lines[0].split(":", 1)[1].strip()
        files = [l for l in lines[1:] if l]
        if not files:
            log(f"Skipping {pkg_name}: manifest recorded zero files", color=YELLOW)
            skipped += 1
            continue

        _rt = [f for f in files if not _is_dev_rel(f, target)]
        _dv = [f for f in files if _is_dev_rel(f, target)]
        # Versioned (>= the provider's version in this build) so spk's
        # solver can refuse a mismatched mix; older spk strips the "(...)".
        _dep_str = ", ".join(f"{d} (>= {_versions.get(d, '0')})"
                             for d in sorted(_spkg_deps.get(pkg_name, ())))
        if _rt and (not _spkg_only or pkg_name in _spkg_only):
            _emit_spkg(pkg_name, version, _rt, out, _dep_str,
                       f"SmechOS component: {pkg_name}")
            meta_stanzas[pkg_name] = (f"name: {pkg_name}\nversion: {version}\n"
                                      f"depends: {_dep_str}\nprovides: \nconflicts: \n")
            count += 1
            index_entries.append((pkg_name, version))
        if _dv and (not _spkg_only or pkg_name in _spkg_only or f"{pkg_name}-dev" in _spkg_only):
            _dev_dep = f"{pkg_name} (>= {version})" if _rt else ""
            _emit_spkg(f"{pkg_name}-dev", version, _dv, out_dev, _dev_dep,
                       f"Development files for {pkg_name} (headers, static libs, pkg-config/CMake metadata)")
            dev_meta[f"{pkg_name}-dev"] = (f"name: {pkg_name}-dev\nversion: {version}\n"
                                           f"depends: {_dev_dep}\nprovides: \nconflicts: \n")
            count += 1
            dev_entries.append((f"{pkg_name}-dev", version))

    # Package discovery didn't exist at all before this: spk could only
    # ever fetch a name it was already told to look for (hardcoded into
    # its own binary). `spk create-live-image` needs to know what a repo
    # actually has without that hardcoding -- one line per package,
    # "name version", is deliberately as close to the control file's own
    # fields as possible rather than a new format to keep in sync.
    index_path = os.path.join(out, "index.txt")
    if _spkg_only and os.path.exists(index_path):
        # A filtered run only processed some components: merge into the
        # existing index instead of replacing it.
        merged = {}
        with open(index_path) as f:
            for line in f.read().splitlines():
                parts = line.split(None, 1)
                if len(parts) == 2:
                    merged[parts[0]] = parts[1]
        merged.update(dict(index_entries))
        index_entries = list(merged.items())
    with open(index_path, "w") as f:
        for name, version in sorted(index_entries):
            f.write(f"{name} {version}\n")
    log(f"Wrote index.txt ({len(index_entries)} entries) to {out}.", color=GREEN)

    # index.meta: Debian "Packages"-style stanzas that let spk's solver see
    # every candidate's dependencies before downloading anything.
    meta_path = os.path.join(out, "index.meta")
    if _spkg_only and os.path.exists(meta_path):
        with open(meta_path) as f:
            for stanza in f.read().split("\n\n"):
                m = re.search(r"^name: (.+)$", stanza, re.M)
                if m and m.group(1) not in meta_stanzas:
                    meta_stanzas[m.group(1)] = stanza.strip("\n") + "\n"
    write_pinned_index(meta_path, meta_stanzas)
    log(f"Wrote index.meta ({len(meta_stanzas)} stanzas) to {out}.", color=GREEN)

    # Same index files for the -dev repo (merged on filtered runs, like above).
    _di = os.path.join(out_dev, "index.txt")
    _dm = os.path.join(out_dev, "index.meta")
    if _spkg_only and os.path.exists(_di):
        _merged = {}
        with open(_di) as f:
            for line in f.read().splitlines():
                parts = line.split(None, 1)
                if len(parts) == 2:
                    _merged[parts[0]] = parts[1]
        _merged.update(dict(dev_entries))
        dev_entries = list(_merged.items())
    with open(_di, "w") as f:
        for name, version in sorted(dev_entries):
            f.write(f"{name} {version}\n")
    if _spkg_only and os.path.exists(_dm):
        with open(_dm) as f:
            for stanza in f.read().split("\n\n"):
                m = re.search(r"^name: (.+)$", stanza, re.M)
                if m and m.group(1) not in dev_meta:
                    dev_meta[m.group(1)] = stanza.strip("\n") + "\n"
    write_pinned_index(_dm, dev_meta)
    log(f"Wrote {len(dev_entries)} -dev package(s) + index to {out_dev}.", color=GREEN)

    log(f"{count} .spkg packages written to {out} ({skipped} manifest(s) skipped).",
        color=GREEN)
    log("Upload these to pkg.smech.xyz (or a GitHub Release) for spk to fetch.",
        color=YELLOW)

# ── Plasma Live phases ────────────────────────────────────────────────────────

def _host_glibc_version():
    """Real glibc version string of the build container, e.g. "2.39" --
    parsed from `ldd --version`'s first line (glibc's own ldd always prints
    "ldd (...) X.Y" there), not guessed or hardcoded."""
    try:
        out = subprocess.run(["ldd", "--version"], capture_output=True,
                              text=True, check=True).stdout.splitlines()[0]
        return out.strip().split()[-1]
    except Exception:
        return "0.0.0"

# ── Upstream data packages (replace Ubuntu's xkb-data / fonts-dejavu-core) ──

UPSTREAM_DATA_STAMPS = "upstream-data"   # stamp "profile": shared by every profile
CONTAINER_DATA_MOVED_DIRNAME = "container-data-moved"


def _move_container_identical_files(target, rel_dir, container_dir=None):
    """Move every file under {target}/{rel_dir} that is a byte-identical copy
    of the build container's file at the same path (container_dir, default
    "/" + rel_dir) into <sources>/container-data-moved/<UTC>/{rel_dir}/.
    A symlink counts as a copy when the container has a symlink with the same
    target. Returns the moved paths, relative to {target}/{rel_dir}.

    Used before installing an upstream data package into a long-lived build
    root, so files that only the Ubuntu package had don't survive next to the
    upstream ones. Never deletes (same rule as the container-fallback prunes)
    and honours SMECHOS_CONTAINER_FALLBACK_PRUNE=report (lists, moves nothing).
    Directories left empty afterwards are removed."""
    root = os.path.join(target, rel_dir)
    cont = container_dir or os.path.join("/", rel_dir)
    if not os.path.isdir(root) or os.path.islink(root) or not os.path.isdir(cont):
        return []
    hits = []
    for dp, dns, fns in os.walk(root):
        # os.walk does not descend into symlinked dirs; they show up in dns.
        for name in fns + [d for d in dns if os.path.islink(os.path.join(dp, d))]:
            p = os.path.join(dp, name)
            rel = os.path.relpath(p, root)
            c = os.path.join(cont, rel)
            if os.path.islink(p):
                same = os.path.islink(c) and os.readlink(c) == os.readlink(p)
            else:
                same = (os.path.isfile(c) and not os.path.islink(c)
                        and filecmp.cmp(p, c, shallow=False))
            if same:
                hits.append(rel)
    hits.sort()
    if not hits:
        return []
    if os.environ.get("SMECHOS_CONTAINER_FALLBACK_PRUNE", "apply") == "report":
        log(f"{rel_dir}: {len(hits)} file(s) are build-container copies "
            f"(report mode, not moved): {hits[:5]}", color=YELLOW)
        return hits
    import datetime
    dst_root = os.path.join(sources(target), CONTAINER_DATA_MOVED_DIRNAME,
                            datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
                            rel_dir)
    for rel in hits:
        dst = os.path.join(dst_root, rel)
        ensure(os.path.dirname(dst))
        shutil.move(os.path.join(root, rel), dst)
    for dp, _dns, _fns in sorted(os.walk(root, topdown=False), key=lambda w: -len(w[0])):
        if dp != root and not os.listdir(dp):
            os.rmdir(dp)
    log(f"{rel_dir}: moved {len(hits)} build-container cop(y/ies) to {dst_root}",
        color=YELLOW)
    return hits


def _require_xkeyboard_config(target, who):
    """err() unless the from-source xkeyboard-config (built by rest-cross-deps,
    ahead of plymouth) is in the image: the keymap data under
    usr/share/X11/xkb and usr/share/pkgconfig/xkeyboard-config.pc.

    phase_kde (plasma-desktop reads xkb_base from the .pc) and
    phase_xwayland_deps (xkbcomp compiles keymaps from the data; without it
    Xwayland crash-loops and kwin gives up) used to copy the build
    container's Ubuntu xkb-data whenever it was missing. Since the
    rest-cross-deps build (2026-11-01) that copy was skipped on every fresh
    root, but it stayed as a silent fallback for a root where rest-cross-deps
    had not run. Fail loudly instead, same as _require_cross_pkgconfig."""
    xkb = os.path.join(target, "usr", "share", "X11", "xkb")
    need = (os.path.join(xkb, "rules", "evdev"), os.path.join(xkb, "symbols", "us"),
            os.path.join(target, "usr", "share", "pkgconfig", "xkeyboard-config.pc"))
    missing = [p for p in need if not os.path.exists(p)]
    if missing:
        err(f"{who}: xkeyboard-config is not installed ({missing[0]} missing); "
            f"run --phase rest-cross-deps (REST_CROSS_ONLY=xkeyboard-config) first")


DEJAVU_FONT_DIR = os.path.join("usr", "share", "fonts", "truetype", "dejavu")


def _install_dejavu_fonts(target):
    """Install the DejaVu fonts from the upstream 2.37 release into
    {target}/usr/share/fonts/truetype/dejavu (Debian's path, kept so existing
    font references and caches still resolve), with upstream's
    57-dejavu-*.conf fontconfig rules in usr/share/fontconfig/conf.avail,
    linked from etc/fonts/conf.d. Replaces the copy of the build container's
    Ubuntu fonts-dejavu-core (a subset of the same release) that
    _bootstrap_glibc_runtime made until 2026-11-14. All 22 faces are
    installed (9.8 MB), not only Ubuntu's core subset.

    Why fonts at all: without one, every glyph on screen renders as a tofu
    box and fontconfig logs "Cannot load default config file" (root-caused on
    a real boot; see _bootstrap_glibc_runtime).

    The .ttf files are the DejaVu project's own release build (generated from
    its .sfd sources with fontforge). Same trade as linux-firmware: the bytes
    come from the project that makes them, not from a distribution's
    repackage. Rebuilding them here would add fontforge and its Python stack
    to the build for equivalent output. The 20-unhint-small-* rules are
    opt-in upstream and are not installed."""
    stamp = f"dejavu-{DEJAVU_VER}"
    font_dir = os.path.join(target, DEJAVU_FONT_DIR)
    if (_phase_done(UPSTREAM_DATA_STAMPS, stamp)
            and os.path.isfile(os.path.join(font_dir, "DejaVuSans.ttf"))):
        log(f"DejaVu {DEJAVU_VER} (upstream) already installed.", color=GREEN)
        return
    before = _snapshot_tree(target)
    _move_container_identical_files(target, DEJAVU_FONT_DIR)
    tar = os.path.join(sources(target), f"dejavu-fonts-ttf-{DEJAVU_VER}.tar.bz2")
    download(DEJAVU_URL, tar)
    _require_sha256(tar, DEJAVU_SHA256)
    sdir = os.path.join(BUILD_TMP, "dejavu-fonts-src")
    shutil.rmtree(sdir, ignore_errors=True)
    extract(tar, sdir)
    ttfs = sorted(glob.glob(os.path.join(sdir, "ttf", "*.ttf")))
    if not ttfs:
        err(f"dejavu: no .ttf files in {tar}")
    ensure(font_dir)
    for f in ttfs:
        shutil.copyfile(f, os.path.join(font_dir, os.path.basename(f)))
        os.chmod(os.path.join(font_dir, os.path.basename(f)), 0o644)
    avail = os.path.join(target, "usr", "share", "fontconfig", "conf.avail")
    confd = os.path.join(target, "etc", "fonts", "conf.d")
    ensure(avail)
    ensure(confd)
    confs = sorted(glob.glob(os.path.join(sdir, "fontconfig", "57-dejavu-*.conf")))
    for f in confs:
        name = os.path.basename(f)
        shutil.copyfile(f, os.path.join(avail, name))
        os.chmod(os.path.join(avail, name), 0o644)
        link = os.path.join(confd, name)
        if os.path.lexists(link):
            os.remove(link)
        symlink(f"/usr/share/fontconfig/conf.avail/{name}", link)
    shutil.rmtree(sdir, ignore_errors=True)
    _record_component_manifest(target, "dejavu-fonts", target, before, pkg_version=DEJAVU_VER)
    # Anything else under usr/share/fonts that is still byte-identical to the
    # container (a font some other Ubuntu package pulled in) is reported, not
    # moved: it may be the only font for a script DejaVu does not cover.
    others = []
    fonts_root = os.path.join(target, "usr", "share", "fonts")
    if os.path.isdir("/usr/share/fonts"):
        for dp, _dns, fns in os.walk(fonts_root):
            for name in fns:
                p = os.path.join(dp, name)
                rel = os.path.relpath(p, fonts_root)
                c = os.path.join("/usr/share/fonts", rel)
                if (not rel.startswith("truetype/dejavu/") and os.path.isfile(c)
                        and not os.path.islink(p) and filecmp.cmp(p, c, shallow=False)):
                    others.append(rel)
    if others:
        log(f"usr/share/fonts: {len(others)} other file(s) are still build-container "
            f"copies (left in place): {sorted(others)[:5]}", color=YELLOW)
    _mark_done(UPSTREAM_DATA_STAMPS, stamp)
    log(f"DejaVu {DEJAVU_VER}: {len(ttfs)} fonts + {len(confs)} fontconfig rules "
        f"installed from the upstream release.", color=GREEN)


def _bootstrap_glibc_runtime(target):
    """Copy the real runtime glibc + dynamic linker into the target rootfs,
    and lay down the FHS/usrmerge compatibility symlinks.

    Root cause of a real, boot-blocking bug: every phase in this profile
    builds its own tools with --prefix={target}/usr, which puts real
    content under {target}/usr/{bin,sbin,lib} -- but nothing ever created
    the top-level {target}/{bin,sbin,lib,lib64} compatibility symlinks
    Debian/Ubuntu's usrmerge layout requires, and nothing ever copied
    glibc's own runtime (ld-linux-x86-64.so.2, libc.so.6) into the target
    at all. Every phase up to now ran its build tools UN-chrooted, using
    the container's own real /lib64/ld-linux-x86-64.so.2 to execute
    intermediate tools, so this was completely invisible until the first
    actual boot attempt: chroot/switch_root failed on EVERY binary with
    "No such file or directory" -- not because the files were missing, but
    because /bin, /sbin didn't exist as paths at all, and every
    dynamically-linked ELF's hardcoded interpreter path
    (/lib64/ld-linux-x86-64.so.2) resolved to nothing, which is fatal for
    PID 1 and panics the kernel ("Attempted to kill init!").

    Fixed by matching the container's own real layout exactly (verified via
    `readelf -l` on target-built binaries: they expect
    /lib64/ld-linux-x86-64.so.2, which the container's own ld-linux
    resolves via /lib64/ld-linux-x86-64.so.2 -> ../lib/x86_64-linux-gnu/...
    and /lib -> usr/lib): the same relative symlink chain is recreated
    here, and every file from the container's own /usr/lib/x86_64-linux-gnu
    is copied in with existing files preserved -- KDE/Qt6/etc already
    populate parts of that same multiarch directory, and none of that
    should be clobbered by this base-runtime fill-in.

    Update (2026-10-16): the open question SABI.md section 1 flagged on
    2026-10-11 -- every cross-converted phase links against the
    cross-toolchain's own from-source glibc 2.41, but the shipped image's
    real /usr/lib/.../libc.so.6 was still the container's older 2.39,
    never actually boot-tested -- is now closed by construction: the
    cross-toolchain's own sysroot (CROSS_SYSROOT_LIB) is copied in FIRST,
    ahead of the container fallback below, so the shipped runtime and
    every cross-built binary's link-time expectations are the same glibc.
    The container's multiarch dir remains the source for everything that
    toolchain doesn't build (zlib, libdbus, etc) -- see SABI.md section 1.
    """
    before_snapshot = _snapshot_tree(target)
    # {target}/lib is routinely a real, already-populated directory by this
    # point (phase_kernel drops modules at lib/modules, phase_firmware at
    # lib/firmware) rather than empty -- merge its content into usr/lib
    # first so the eventual symlink doesn't silently orphan it, matching
    # the container's own real layout where /lib/modules and /lib/firmware
    # both resolve through /lib -> usr/lib to usr/lib/modules and
    # usr/lib/firmware.
    def _merge_dir_into(src_dir, dst_dir):
        """Recursively move src_dir's content into dst_dir. A directory on
        both sides merges (recurse); a file/symlink on both sides is a real
        conflict worth stopping for, not silently picking a winner."""
        ensure(dst_dir)
        for name in os.listdir(src_dir):
            src_path = os.path.join(src_dir, name)
            dst_path = os.path.join(dst_dir, name)
            if os.path.isdir(src_path) and not os.path.islink(src_path) and \
               os.path.isdir(dst_path) and not os.path.islink(dst_path):
                _merge_dir_into(src_path, dst_path)
                os.rmdir(src_path)
            elif os.path.exists(dst_path) or os.path.islink(dst_path):
                err(f"_bootstrap_glibc_runtime: {dst_path} already exists -- "
                    f"refusing to silently clobber it by merging {src_path}")
            else:
                shutil.move(src_path, dst_path)

    real_lib = os.path.join(target, "lib")
    usr_lib = os.path.join(target, "usr", "lib")
    if os.path.isdir(real_lib) and not os.path.islink(real_lib):
        # {target}/lib is routinely a real, already-populated directory by
        # this point (phase_kernel drops modules at lib/modules,
        # phase_firmware historically touched lib/firmware) rather than
        # empty -- merge its content into usr/lib first so the eventual
        # symlink doesn't silently orphan it, matching the container's own
        # real layout where /lib/modules and /lib/firmware both resolve
        # through /lib -> usr/lib to usr/lib/modules and usr/lib/firmware.
        _merge_dir_into(real_lib, usr_lib)
        os.rmdir(real_lib)

    for link_name, link_target in (("bin", "usr/bin"), ("sbin", "usr/sbin"),
                                    ("lib", "usr/lib")):
        link_path = os.path.join(target, link_name)
        if not os.path.islink(link_path) and not os.path.exists(link_path):
            symlink(link_target, link_path)
    lib64_dir = os.path.join(target, "lib64")
    ensure(lib64_dir)
    interp_link = os.path.join(lib64_dir, "ld-linux-x86-64.so.2")
    if not os.path.islink(interp_link) and not os.path.exists(interp_link):
        symlink(f"../lib/{MULTIARCH_TRIPLET}/ld-linux-x86-64.so.2", interp_link)

    dst_multiarch = os.path.join(target, "usr", "lib", MULTIARCH_TRIPLET)
    ensure(dst_multiarch)
    copied = 0

    # Real runtime libc first: the cross-toolchain's own from-source glibc
    # 2.41 + matching libgcc_s/libstdc++ (CROSS_SYSROOT_LIB -- see its own
    # comment). Every cross-converted phase already links against this
    # exact glibc; shipping anything else as /usr/lib/.../libc.so.6 would
    # mean those binaries run against a runtime they were never built for.
    #
    # Deliberately UNCONDITIONAL overwrite, not skip-if-present: this ran
    # skip-if-present originally, which is correct for a fresh target but
    # silently a no-op on any target built before this function existed --
    # confirmed for real on /mnt/smechos_build_root, where a stale
    # container-glibc 2.39 libc.so.6 from Sep 3 (pre-dating this whole
    # cross-compilation effort) was still sitting at dst_path and so got
    # skipped, leaving every freshly cross-built, glibc-2.41-linked binary
    # (bash, coreutils, ...) shipped alongside a runtime libc they were
    # never built against. This project is the only thing that ever builds
    # these specific filenames (nothing else in the pipeline produces its
    # own libc.so.6/ld-linux/libgcc_s/libstdc++), so there is no real
    # "someone else already put the right thing here" case to protect --
    # the cross-toolchain sysroot is always authoritative for this exact
    # file list, on a fresh target or a long-accumulating one alike.
    cross_copied = 0
    for name in os.listdir(CROSS_SYSROOT_LIB):
        src_path = os.path.join(CROSS_SYSROOT_LIB, name)
        dst_path = os.path.join(dst_multiarch, name)
        if os.path.exists(dst_path) or os.path.islink(dst_path):
            os.remove(dst_path)
        if os.path.islink(src_path):
            symlink(os.readlink(src_path), dst_path)
            cross_copied += 1
        elif os.path.isfile(src_path):
            shutil.copy2(src_path, dst_path)
            cross_copied += 1
    log(f"glibc 2.41 runtime (cross-toolchain sysroot): {cross_copied} "
        f"files/links copied into {dst_multiarch}.", color=GREEN)
    copied += cross_copied

    # Dev-time link files for -lc/-lm, not just the runtime .so's above --
    # real bug, found by reproduction: every cross-compiled phase's LDFLAGS
    # passes -L{target}/usr/lib/{MULTIARCH_TRIPLET} explicitly, but that
    # dir only had libc.so.6 (the RUNTIME shared object) copied into it,
    # never the separate "libc.so" dev link-script `-lc` actually resolves
    # against. Without it there (and with no --sysroot= flag anywhere in
    # this pipeline, confirmed), ld fell through to its own internal
    # default search, found the TOOLCHAIN's own sysroot copy of that
    # script instead -- but that script is a crosstool-ng artifact with
    # literal hardcoded ABSOLUTE paths ("GROUP ( /lib64/libc.so.6
    # /usr/lib64/libc_nonshared.a AS_NEEDED ( /lib64/ld-linux-x86-64.so.2
    # ) )"), which resolve against the REAL container filesystem root with
    # no --sysroot in effect, landing on the CONTAINER's own glibc 2.39 at
    # /lib/x86_64-linux-gnu/libc.so.6. That's a real, different glibc than
    # the cross-toolchain's crt1.o/crti.o the same link already pulled in,
    # and the mismatch is exactly what surfaces as "undefined reference to
    # `__nptl_change_stack_perm@GLIBC_PRIVATE'" (confirmed directly on
    # phase_libinput). This was always latent -- it only became visible
    # once the runtime glibc fix above made the target's copy genuinely
    # 2.41 instead of a same-version-as-host 2.39 copy, at which point the
    # long-silent fallback-through-the-broken-script path stopped being a
    # same-version no-op. Fixed the same way as every other "ld resolved a
    # script's absolute path against the wrong root" bug this project has
    # hit (see SABI.md section 1's 2026-10-11 entry): a sysroot-independent
    # rewrite, in the one place that's already first in every cross
    # phase's own -L search order.
    sysroot_usr_lib = f"{CROSS_TOOLCHAIN_PREFIX}/{CROSS_TRIPLET}/sysroot/usr/lib"
    _devlink_scripts = {
        "libc.so": "GROUP ( libc.so.6 libc_nonshared.a AS_NEEDED ( ld-linux-x86-64.so.2 ) )\n",
        "libm.so": "GROUP ( libm.so.6 AS_NEEDED ( libmvec.so.1 ) )\n",
    }
    # Unconditional overwrite here too, same reasoning as the runtime
    # glibc loop above: confirmed for real that {target}'s pre-existing
    # libc.so/libm.so (from this target's earlier, pre-session population)
    # were the CONTAINER's own Ubuntu dev-package versions -- which hardcode
    # /lib/x86_64-linux-gnu/... absolute paths, the container's OWN flavor
    # of the exact same "resolves against the real root without --sysroot"
    # bug this rewrite exists to fix, not a working, legitimately-different
    # file worth preserving. Skip-if-present here would silently keep
    # shipping the broken version forever, exactly like the runtime-glibc
    # bug above.
    devlink_copied = 0
    for name, rewritten in _devlink_scripts.items():
        dst_path = os.path.join(dst_multiarch, name)
        if os.path.exists(dst_path) or os.path.islink(dst_path):
            os.remove(dst_path)
        with open(dst_path, "w") as f:
            f.write(rewritten)
        devlink_copied += 1
    # libc_nonshared.a is a real static archive (not script/symlink-based)
    # the rewritten libc.so GROUP above references by bare name -- has to
    # physically exist in this same dir for that bare-name resolution to
    # find it.
    nonshared = os.path.join(sysroot_usr_lib, "libc_nonshared.a")
    nonshared_dst = os.path.join(dst_multiarch, "libc_nonshared.a")
    if os.path.isfile(nonshared):
        if os.path.exists(nonshared_dst):
            os.remove(nonshared_dst)
        shutil.copy2(nonshared, nonshared_dst)
        devlink_copied += 1
    # The rest of the sysroot's usr/lib dev stubs are plain relative
    # symlinks one level up from where this loop looks (sysroot's usr/lib
    # and lib are siblings, e.g. "libanl.so -> ../../lib/libanl.so.1") --
    # but in {target}/usr/lib/{MULTIARCH_TRIPLET}, the real runtime file
    # the cross_copied loop above just placed lives in this SAME
    # directory, not two levels up, so the correct symlink here is a bare,
    # same-directory one instead of a literal copy of the original's
    # relative target.
    for name in os.listdir(sysroot_usr_lib):
        src_path = os.path.join(sysroot_usr_lib, name)
        dst_path = os.path.join(dst_multiarch, name)
        if not os.path.islink(src_path):
            continue
        if os.path.exists(dst_path) or os.path.islink(dst_path):
            os.remove(dst_path)
        real_name = os.path.basename(os.readlink(src_path))
        symlink(real_name, dst_path)
        devlink_copied += 1
    log(f"glibc dev-link files (cross-toolchain sysroot, sysroot-independent "
        f"rewrite): {devlink_copied} files/links added to {dst_multiarch}.",
        color=GREEN)
    copied += devlink_copied

    # Everything else (zlib, libdbus, and anything not yet built by this
    # toolchain) still comes from the build container -- see this
    # function's own docstring. The skip-if-present check above means this
    # loop never overwrites the glibc/libgcc_s/libstdc++ files just copied.
    host_multiarch = f"/usr/lib/{MULTIARCH_TRIPLET}"
    # Families nothing in the image links against (multiarch-reach.py found
    # no DT_NEEDED path to them, and the live ISO was boot-tested in QEMU
    # without them: batch 1 and batch 2, 2026-10-29). Not copied in, so a
    # from-scratch rebuild doesn't bring ~500 MB of container-only
    # sanitizer/LLVM/science/HPC libraries back.
    unneeded_container_libs = re.compile(
        r"^lib(asan|tsan|lsan|ubsan|hwasan|LLVM|clang|amd|opencv|vtk|gdal|"
        r"boost|hdf|proj|geos|xerces|gdcm|spatialite|mysqlclient|flite|"
        r"gfortran|OpenEXR|poppler|"
        r"mpi|mlx|rdmacm|ucm|ucp|ucs|uct|tbb|tcl8|tk8|vala|sphinxad|fftw|"
        r"superlu|qhull|gphoto|sz\.|raw1394|sass|yajl|zvbi-chains|tiffxx|"
        r"vpf|XNVCtrl)")
    skipped_unneeded = 0
    for name in os.listdir(host_multiarch):
        src_path = os.path.join(host_multiarch, name)
        dst_path = os.path.join(dst_multiarch, name)
        if os.path.exists(dst_path) or os.path.islink(dst_path):
            continue
        if unneeded_container_libs.match(name):
            skipped_unneeded += 1
            continue
        if os.path.islink(src_path):
            symlink(os.readlink(src_path), dst_path)
            copied += 1
        elif os.path.isfile(src_path):
            shutil.copy2(src_path, dst_path)
            copied += 1

    # Some of the symlinks just copied point OUTSIDE this directory into
    # other host lib trees this loop never visits -- e.g. Mesa's
    # libLLVM.so.18.1 -> ../llvm-18/lib/libLLVM.so.1. Copying only the
    # symlink without its real target leaves it dangling. Confirmed
    # directly as the root cause of kwin_wayland silently exiting clean
    # (no crash, no journal entry, no core dump) on every single boot:
    # Mesa's DRI/GBM loader could never dlopen libLLVM.so.18.1 since the
    # 123MB real file it pointed to didn't exist anywhere in the target,
    # so KWin could never create a GBM device and just gave up quietly.
    # ldconfig -r (see phase_iso_live_smechos) even actively made this
    # worse on a rebuild: it prunes symlinks it finds dangling, so a
    # rebuild without this fix would delete the broken symlink outright
    # rather than leave a clue behind.
    for name in os.listdir(dst_multiarch):
        dst_path = os.path.join(dst_multiarch, name)
        if not os.path.islink(dst_path):
            continue
        real_target = os.path.realpath(dst_path)
        if os.path.exists(real_target):
            continue
        host_real_target = os.path.realpath(os.path.join(host_multiarch, name))
        if not os.path.isfile(host_real_target):
            continue
        rel = os.path.relpath(host_real_target, "/")
        target_real_path = os.path.join(target, rel)
        ensure(os.path.dirname(target_real_path))
        shutil.copy2(host_real_target, target_real_path)
        shutil.copystat(host_real_target, target_real_path)
        copied += 1
        log(f"  resolved dangling symlink target: {name} -> /{rel}",
            color=YELLOW)

    log(f"glibc runtime bootstrapped ({cross_copied} from the cross-toolchain's "
        f"own glibc 2.41, {copied - cross_copied} more from the host container "
        f"for everything that toolchain doesn't build -- {copied} total "
        f"files/links added to {dst_multiarch}, existing target-built libs "
        f"preserved); {skipped_unneeded} unneeded container libs skipped.",
        color=GREEN)

    # modprobe/insmod/rmmod/depmod/lsmod are all the same kmod multi-call
    # binary on the container -- copy that one file and recreate the same
    # symlinks, rather than build kmod from source. Same "host runtime,
    # documented" category as glibc itself above: this is a low-level
    # system tool, not something SmechOS differentiates on, and its
    # complete absence (not just missing symlinks -- the binary itself was
    # never installed anywhere in the target) is what left every
    # modprobe-invoking chroot call and every modprobe@*.service unit
    # failing with "No such file or directory" even after the FHS symlinks
    # were fixed.
    kmod_dst = os.path.join(target, "usr", "bin", "kmod")
    if not os.path.exists(kmod_dst):
        # On a genuinely fresh target (never built before -- previously
        # latent, since this rootfs was always reused/pre-populated from
        # an earlier run until this session's first truly clean build),
        # usr/bin/usr/sbin don't exist yet at all: the FHS symlinks above
        # only point bin/sbin AT usr/bin/usr/sbin, they don't create the
        # real directories those symlinks resolve to.
        ensure(os.path.dirname(kmod_dst))
        ensure(os.path.join(target, "usr", "sbin"))
        shutil.copy2("/usr/bin/kmod", kmod_dst)
        shutil.copystat("/usr/bin/kmod", kmod_dst)
        for applet in ("modprobe", "insmod", "rmmod", "depmod", "lsmod"):
            link_path = os.path.join(target, "usr", "sbin", applet)
            if not os.path.islink(link_path) and not os.path.exists(link_path):
                symlink("../bin/kmod", link_path)
        log("kmod (modprobe/insmod/rmmod/depmod/lsmod) copied from host.",
            color=GREEN)

    # ldconfig: Ubuntu ships /usr/sbin/ldconfig as a dpkg-trigger wrapper
    # script around the real binary at /sbin/ldconfig.real -- the wrapper's
    # entire purpose is deferring to dpkg's trigger queue, which doesn't
    # exist in this target at all, so take the real binary directly under
    # the plain name instead of reproducing dpkg-specific wrapper logic.
    # Taken from the RC4 toolchain's own sysroot: crosstool-NG built that
    # glibc 2.41 (static-pie, matches the image's libc and ld.so.cache
    # format). It used to be the build container's Ubuntu glibc 2.39 copy,
    # which no later phase ever replaced -- an existing non-cross copy is
    # now replaced too.
    ldconfig_dst = os.path.join(target, "usr", "sbin", "ldconfig")
    ldconfig_src = f"{CROSS_TOOLCHAIN_PREFIX}/{CROSS_TRIPLET}/sysroot/sbin/ldconfig"
    if not os.path.isfile(ldconfig_src):
        err(f"cross toolchain has no {ldconfig_src}; cannot provide ldconfig")
    if not (os.path.isfile(ldconfig_dst) and _is_cross_built(ldconfig_dst)):
        ensure(os.path.dirname(ldconfig_dst))
        shutil.copy2(ldconfig_src, ldconfig_dst + ".new")
        os.replace(ldconfig_dst + ".new", ldconfig_dst)
        log("ldconfig installed from the cross toolchain's glibc 2.41 sysroot.",
            color=GREEN)

    # dbus-daemon: never built from source or apt-get-installed anywhere in
    # this pipeline -- the system message bus config/policy files (system.d,
    # system-services, etc.) and the "messagebus" service account both
    # existed, but the actual daemon binary that reads them was never
    # copied into the target at all. Root-caused via a real boot: systemd
    # reported "Unit dbus-daemon.service could not be found" / "dbus-broker
    # .service could not be found", and nothing in the rootfs owned
    # /usr/bin/dbus-daemon. Without a running system bus, essentially
    # nothing past early boot works (systemd-logind, udev's dbus hooks,
    # and the entire Plasma session all depend on it) -- same "host
    # runtime, documented" category as kmod/ldconfig above. dbus-send and
    # dbus-uuidgen are pulled in too (both genuinely used: dbus-uuidgen by
    # dbus-daemon's own machine-id-less-boot fallback, dbus-send by a
    # handful of session-startup scripts), plus the setuid launch helper
    # at-console policies rely on. All four are dynamically linked purely
    # against libs already covered by the host_multiarch copy above.
    dbus_daemon_dst = os.path.join(target, "usr", "bin", "dbus-daemon")
    if not os.path.exists(dbus_daemon_dst):
        ensure(os.path.dirname(dbus_daemon_dst))
        for bin_name in ("dbus-daemon", "dbus-send", "dbus-uuidgen"):
            src_path = f"/usr/bin/{bin_name}"
            dst_path = os.path.join(target, "usr", "bin", bin_name)
            shutil.copy2(src_path, dst_path)
            shutil.copystat(src_path, dst_path)
        # No launch helper: the dbus-systemd phase cross-builds it at
        # /usr/libexec/dbus-daemon-launch-helper, the <servicehelper> path
        # the shipped system.conf names. (The container's copy used to go to
        # the Debian path /usr/lib/dbus-1.0/, which nothing referenced.)
        log("dbus-daemon (+ dbus-send, dbus-uuidgen) copied from host as "
            "bootstrap stand-ins; the dbus-systemd phase replaces them with "
            "cross builds.", color=GREEN)

        # The binary alone doesn't get the bus running -- systemd needs the
        # unit files too. Confirmed via a real boot: "Unit dbus-daemon
        # .service could not be found" / "dbus-broker.service could not be
        # found" persisted even after the binary copy above, because no
        # unit referencing it existed anywhere in the target. Debian/Ubuntu
        # activate the system bus via dbus.socket (ListenStream=/run/dbus/
        # system_bus_socket), which pulls in dbus.service on first
        # connection -- copy both real host units and recreate the same
        # static enablement symlink the container itself has
        # (sockets.target.wants/dbus.socket -> ../dbus.socket).
        sysd_dir = os.path.join(target, "usr", "lib", "systemd", "system")
        ensure(sysd_dir)
        for unit in ("dbus.service", "dbus.socket"):
            src_path = f"/usr/lib/systemd/system/{unit}"
            dst_path = os.path.join(sysd_dir, unit)
            if os.path.exists(src_path) and not os.path.exists(dst_path):
                shutil.copy2(src_path, dst_path)
                shutil.copystat(src_path, dst_path)
        sockets_wants = os.path.join(sysd_dir, "sockets.target.wants")
        ensure(sockets_wants)
        dbus_socket_link = os.path.join(sockets_wants, "dbus.socket")
        if not os.path.islink(dbus_socket_link) and not os.path.exists(dbus_socket_link):
            symlink("../dbus.socket", dbus_socket_link)
        log("dbus.service/dbus.socket units copied and socket-activation "
            "enabled.", color=GREEN)

    # The SYSTEM bus units above are a separate package (dbus-daemon) from
    # dbus-user-session, which ships the USER-manager equivalents at
    # usr/lib/systemd/**user**/dbus.{service,socket} -- neither was ever
    # copied. Root-caused via a real boot with a custom diagnostic: every
    # plasma-workspace systemd --user target (plasma-login-wayland.target,
    # plasma-workspace-wayland.target, plasma-core.target, and so on down
    # to plasma-plasmashell.service itself) stayed "inactive (dead)"
    # forever despite kwin_wayland/ksplashqml/kcminit_startup all launching
    # fine as plain child processes -- without a user dbus.socket, systemd
    # --user has no session bus to activate the Type=dbus-gated units
    # (plasmashell's own unit is BusName=org.kde.plasmashell) against, so
    # the whole target chain silently never starts and the desktop never
    # renders, with no crash, no journal entry, and no error anywhere to
    # find -- the same silent-failure shape as the missing libLLVM payload
    # earlier in this same build, just one layer up the stack.
    user_sysd_dir = os.path.join(target, "usr", "lib", "systemd", "user")
    user_dbus_dst = os.path.join(user_sysd_dir, "dbus.socket")
    if not os.path.exists(user_dbus_dst):
        ensure(user_sysd_dir)
        for unit in ("dbus.service", "dbus.socket"):
            src_path = f"/usr/lib/systemd/user/{unit}"
            dst_path = os.path.join(user_sysd_dir, unit)
            if os.path.exists(src_path) and not os.path.exists(dst_path):
                shutil.copy2(src_path, dst_path)
                shutil.copystat(src_path, dst_path)
        user_sockets_wants = os.path.join(user_sysd_dir, "sockets.target.wants")
        ensure(user_sockets_wants)
        user_dbus_socket_link = os.path.join(user_sockets_wants, "dbus.socket")
        if not os.path.islink(user_dbus_socket_link) and not os.path.exists(user_dbus_socket_link):
            symlink("../dbus.socket", user_dbus_socket_link)
        log("user dbus.service/dbus.socket units copied and socket-activation "
            "enabled -- required for any systemd --user Type=dbus unit "
            "(plasmashell included) to ever be reachable.", color=GREEN)

    # dbus-daemon's own top-level bus policy files: never copied even
    # though the binary, units, and the interface/service XML fragments
    # OTHER packages drop into usr/share/dbus-1/{interfaces,services,
    # system-services,system.d} were all already present -- system.conf
    # and session.conf themselves only ship in the dbus package itself, and
    # nothing in this pipeline ever installs that package. Root-caused via
    # a real boot, after the PAM fixes above got far enough to reach it:
    # "Failed to open /usr/share/dbus-1/system.conf: No such file or
    # directory", crash-looping dbus.service into start-limit-hit and
    # leaving plasmalogin's "Not connected to D-Bus server" /
    # pam_systemd's CreateSession failure right behind it. Deliberately
    # guarded independently of the dbus_daemon_dst check above (not nested
    # inside it): that check is already satisfied on any rootfs that
    # previously got this far, which would otherwise silently skip this
    # fix forever on an existing build.
    dbus_share_dir = os.path.join(target, "usr", "share", "dbus-1")
    ensure(dbus_share_dir)
    for conf_name in ("system.conf", "session.conf"):
        src_path = f"/usr/share/dbus-1/{conf_name}"
        dst_path = os.path.join(dbus_share_dir, conf_name)
        if os.path.exists(src_path) and not os.path.exists(dst_path):
            shutil.copy2(src_path, dst_path)
            shutil.copystat(src_path, dst_path)
    # Both config files reference <includedir ignore_missing="yes"> for
    # /etc/dbus-1/{system.d,session.d} -- optional per their own config,
    # but creating the real empty dirs avoids relying on that at all.
    for override_dir in ("system.d", "session.d"):
        ensure(os.path.join(target, "etc", "dbus-1", override_dir))
    log("dbus-1 system.conf/session.conf policy files copied from host.",
        color=GREEN)

    # dbus-run-session: the original dbus-daemon copy above only pulled in
    # dbus-daemon/dbus-send/dbus-uuidgen -- missed this one, even though
    # it's what actually starts a per-user SESSION bus (as opposed to the
    # system bus dbus-daemon itself provides). Root-caused via a real
    # boot, once every fix above got autologin's PAM session to genuinely
    # open: the session launch still failed ("Auth: plasmalogin-helper
    # exited with 127") because /usr/share/plasmalogin/scripts/wayland-
    # session hands off to /usr/lib/x86_64-linux-gnu/libexec/plasma-dbus-
    # run-session-if-needed, whose whole job -- when $DBUS_SESSION_BUS_
    # ADDRESS is unset, which it always is this early in a fresh autologin
    # session -- is `exec dbus-run-session "$@"`. Independently guarded
    # (not nested in the dbus_daemon_dst check above) for the same reason
    # as the system.conf/session.conf fix: that check is already satisfied
    # on any rootfs that got this far.
    dbus_run_session_dst = os.path.join(target, "usr", "bin", "dbus-run-session")
    if not os.path.exists(dbus_run_session_dst):
        src_path = "/usr/bin/dbus-run-session"
        if os.path.exists(src_path):
            ensure(os.path.dirname(dbus_run_session_dst))
            shutil.copy2(src_path, dbus_run_session_dst)
            shutil.copystat(src_path, dbus_run_session_dst)
            log("dbus-run-session copied from host.", color=GREEN)

    # libdbus-1.so.3: force-synced to the host container's current build,
    # not just copied-if-missing like the rest of host_multiarch above.
    # Root-caused via a chroot simulation of the exact autologin launch
    # chain (su itself is broken on this rootfs -- see the "Critical
    # error" note on the CALAMARES DIRECT LAUNCH TEST diag section -- so
    # setpriv was used instead to reproduce plasmalogin-helper's own raw
    # uid-switch): "dbus-run-session: /lib/x86_64-linux-gnu/libdbus-1.so.3:
    # version 'LIBDBUS_PRIVATE_1.16.2' not found (required by
    # dbus-run-session)" -- this is what "Auth: plasmalogin-helper exited
    # with 1" actually was. The target's libdbus-1.so.3 was version 3.32.4,
    # copied in by the plain host_multiarch loop back when the *container's
    # own* dbus package was that old; since then the container's dbus
    # package (and therefore dbus-daemon/dbus-send/dbus-uuidgen/
    # dbus-run-session copied above) moved on to 3.38.3, but
    # host_multiarch's "skip if the destination already exists" rule left
    # the stale 3.32.4 .so in place forever, out of sync with its own
    # sibling binaries. dbus-daemon itself never showed this because it
    # only calls libdbus's public API, not the private symbol version
    # dbus-run-session's small wrapper happens to need. Fixed by comparing
    # versioned filenames and replacing the whole set (old file removed,
    # not left alongside) whenever the host's version differs -- the
    # SONAME symlink (libdbus-1.so.3) stays ABI-stable for every other
    # consumer already linked against it.
    # BUG (found via a real boot of the RC4 Plasma 6.8 ISO, 2026-10-20):
    # this block used to trigger on "no file in target named EXACTLY like
    # host's current versioned filename", which is also true for a
    # perfectly good, newer from-source libdbus-1.so.3 that phase_cross_deps
    # already installed (DBUS_VER=1.16.2) -- its real filename never
    # matches host's distro package's versioned name, so the stale-removal
    # loop just below deleted the CORRECT from-source library and replaced
    # it with the host container's OLDER one (1.14.10 at the time this was
    # hit), while dbus-daemon/dbus-send/dbus-uuidgen/dbus-run-session
    # stayed the real 1.16.2 build from a later phase_cross_deps re-run --
    # leaving every dbus binary requiring LIBDBUS_PRIVATE_1.16.2 linked
    # against a library that only provides up to 1.14.10. dbus.service
    # crash-looped into start-limit-hit on every boot as a result, which
    # cascades into no session bus, no logind, and no Plasma session ever
    # starting (confirmed directly: "could not be found" on a login prompt
    # with no desktop). The one-line fix: only treat this as "target has
    # no libdbus yet" by checking for the actual SONAME symlink every
    # consumer links against (libdbus-1.so.3), not a host-specific
    # versioned filename target was never going to have in the first
    # place once dbus started being built from source.
    host_libdbus_dir = f"/usr/lib/{MULTIARCH_TRIPLET}"
    target_libdbus_dir = os.path.join(target, "usr", "lib", MULTIARCH_TRIPLET)
    target_libdbus_soname = os.path.join(target_libdbus_dir, "libdbus-1.so.3")
    host_libdbus_versioned = None
    for name in sorted(os.listdir(host_libdbus_dir)):
        if (name.startswith("libdbus-1.so.")
                and name[len("libdbus-1.so."):].split(".")[0].isdigit()
                and name != "libdbus-1.so.3"):
            host_libdbus_versioned = name
            break
    if host_libdbus_versioned:
        host_libdbus_path = os.path.join(host_libdbus_dir, host_libdbus_versioned)
        target_libdbus_path = os.path.join(target_libdbus_dir, host_libdbus_versioned)
        cross_libdbus = os.path.join(target, "usr", "lib", "libdbus-1.so.3")
        if (not os.path.exists(target_libdbus_soname)
                and not (os.path.exists(cross_libdbus) and _is_cross_built(cross_libdbus))):
            # (Skipped once the dbus-systemd phase's cross-built libdbus is
            # in usr/lib: a rerun after the container copy was pruned must
            # not bring it -- or the binaries below -- back.)
            for stale_name in list(os.listdir(target_libdbus_dir)):
                if stale_name.startswith("libdbus-1.so.") and stale_name != host_libdbus_versioned:
                    stale_path = os.path.join(target_libdbus_dir, stale_name)
                    if os.path.isfile(stale_path) and not os.path.islink(stale_path):
                        os.remove(stale_path)
            shutil.copy2(host_libdbus_path, target_libdbus_path)
            shutil.copystat(host_libdbus_path, target_libdbus_path)
            for link_name in ("libdbus-1.so", "libdbus-1.so.3"):
                link_path = os.path.join(target_libdbus_dir, link_name)
                if os.path.islink(link_path) or os.path.exists(link_path):
                    os.remove(link_path)
                symlink(host_libdbus_versioned, link_path)
            log(f"libdbus-1.so synced to host version ({host_libdbus_versioned}).",
                color=GREEN)

            # dbus-daemon/dbus-send/dbus-uuidgen/the launch helper are the
            # SAME kind of stale artifact libdbus-1.so.3 just was -- copied
            # once by the dbus_daemon_dst-guarded block above, back when
            # the container's dbus package was the same old build libdbus
            # just got replaced from. Verified via a real chroot test right
            # after the libdbus-only fix: dbus-run-session got further, but
            # the dbus-daemon it spawns for the session bus then failed
            # the exact same way ("version 'LIBDBUS_PRIVATE_1.14.10' not
            # found (required by dbus-daemon)") -- confirming dbus-daemon
            # itself was still the old build, just linked against a
            # DIFFERENT private symbol than dbus-run-session needed,
            # because it was never covered by that first guard once
            # dbus-daemon already existed on a rootfs reused across builds.
            # Whenever libdbus genuinely changes version (the branch this
            # comment lives in), force-refresh the whole toolset together
            # so it's never split across two host dbus package versions.
            for bin_name in ("dbus-daemon", "dbus-send", "dbus-uuidgen"):
                src_path = f"/usr/bin/{bin_name}"
                dst_path = os.path.join(target, "usr", "bin", bin_name)
                if os.path.isfile(dst_path) and _is_cross_built(dst_path):
                    continue
                if os.path.exists(src_path):
                    shutil.copy2(src_path, dst_path)
                    shutil.copystat(src_path, dst_path)
            log("dbus-daemon/dbus-send/dbus-uuidgen "
                "re-synced to host to match the new libdbus-1.so.",
                color=GREEN)

    # /bin/sh: nothing in this profile ever builds a POSIX sh or symlinks
    # bash as one. Pulling in dash (Ubuntu's /bin/sh) as a whole separate
    # from-source package just for this is disproportionate -- bash's own
    # POSIX/sh compatibility mode (activated automatically when invoked as
    # "sh") is sufficient for every #!/bin/sh script and chroot/switch_root
    # call this system actually makes.
    sh_link = os.path.join(target, "usr", "bin", "sh")
    if not os.path.islink(sh_link) and not os.path.exists(sh_link):
        symlink("bash", sh_link)

    # /etc/nsswitch.conf: never written anywhere in this pipeline, even
    # though libnss_files.so.2 (copied by the host_multiarch loop above)
    # and a real /etc/passwd/shadow with the "smech" user both exist.
    # Root-caused via a real boot, after the dbus fix above got far enough
    # to reach it: plasmalogin-autologin's account phase (just "account
    # required pam_nologin.so") failed with "[PAM] acctMgmt: Permission
    # denied" -- pam_nologin's own logic needs getpwuid() to tell root
    # from non-root before it can decide anything, and with no
    # nsswitch.conf glibc's NSS has no configured passwd source, so the
    # lookup fails and pam_nologin denies defensively. The host
    # container's own /etc/nsswitch.conf is a plain "files"-only config
    # (no "systemd" source) -- deliberately taking it as-is rather than
    # writing something that also references nss-systemd, since this
    # target's systemd build was never verified to expose that NSS
    # module correctly and "files" alone is already sufficient for every
    # local lookup (passwd/group/shadow) this system does.
    nsswitch_dst = os.path.join(target, "etc", "nsswitch.conf")
    if not os.path.exists(nsswitch_dst):
        shutil.copy2("/etc/nsswitch.conf", nsswitch_dst)
        shutil.copystat("/etc/nsswitch.conf", nsswitch_dst)
        log("/etc/nsswitch.conf copied from host.", color=GREEN)

    # fontconfig + at least one real font: never installed anywhere in this
    # pipeline -- neither /etc/fonts nor /usr/share/fonts existed at all.
    # Root-caused via a real boot, once the desktop finally rendered for the
    # first time this whole session (libLLVM + dbus user units + Qt plugin
    # paths + libdecor all fixed): every piece of text on screen rendered as
    # a tofu box (missing-glyph placeholder), and ksplashqml/plasma-setup
    # both logged "Fontconfig error: Cannot load default config file: No
    # such file: (null)" -- fontconfig had zero knowledge of any installed
    # font at all, so nothing could substitute a real glyph for anything.
    # DejaVu is the traditional baseline Linux default (small, broad Latin
    # coverage) -- installed here rather than left to a later KDE-specific
    # phase since this is a generic, distro-wide gap. The fonts themselves
    # now come from the upstream DejaVu release (_install_dejavu_fonts,
    # called below, after this function's own manifest so the two don't
    # both claim the font files); until 2026-11-14 the container's whole
    # /usr/share/fonts (Ubuntu's fonts-dejavu-core) was copied here.
    # /etc/fonts is still the container's copy; the cross-built fontconfig
    # later overwrites fonts.conf and its own conf.d entries.
    fonts_etc_dst = os.path.join(target, "etc", "fonts")
    if not os.path.exists(fonts_etc_dst):
        fonts_etc_src = "/etc/fonts"
        if os.path.isdir(fonts_etc_src):
            shutil.copytree(fonts_etc_src, fonts_etc_dst)
            log("/etc/fonts (fontconfig config) copied from host.", color=GREEN)

    _record_component_manifest(target, "glibc-runtime", target, before_snapshot,
                                pkg_version=_host_glibc_version())
    _install_dejavu_fonts(target)

# ── Container-copy shadowing (cross-built vs container libs, same soname) ────

def _elf_comment_strings(path):
    """Compiler strings from an ELF64 file's .comment section, [] when it has
    none (stripped), or None when the file is not ELF64. Same parser and same
    meaning as cross-inventory.py's elf_comment(), so this script and the
    inventory agree on what "cross-built" means."""
    try:
        with open(path, "rb") as f:
            head = f.read(64)
            if len(head) < 64 or head[:4] != b"\x7fELF" or head[4] != 2:
                return None
            e_shoff, = struct.unpack_from("<Q", head, 0x28)
            e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", head, 0x3A)
            if not e_shoff or not e_shnum or e_shstrndx >= e_shnum:
                return []
            f.seek(e_shoff)
            raw = f.read(e_shentsize * e_shnum)
            if len(raw) < e_shentsize * e_shnum:
                return []
            sh = [struct.unpack_from("<IIQQQQ", raw, i * e_shentsize) for i in range(e_shnum)]
            f.seek(sh[e_shstrndx][4])
            names = f.read(sh[e_shstrndx][5])
            for name_off, _t, _fl, _a, off, size in sh:
                if names[name_off:names.find(b"\0", name_off)] == b".comment":
                    f.seek(off)
                    data = f.read(min(size, 1 << 16))
                    return sorted({s.decode("latin-1") for s in data.split(b"\0") if s})
            return []
    except OSError:
        return None


def _is_cross_built(path):
    strs = _elf_comment_strings(path)
    return bool(strs) and any("crosstool-NG" in s or "smechos" in s.lower() for s in strs)


def _readelf_bin():
    cross = os.path.join(CROSS_TOOLCHAIN_BIN, f"{CROSS_TRIPLET}-readelf")
    return cross if os.access(cross, os.X_OK) else (shutil.which("readelf") or "readelf")


def _elf_soname_and_verdefs(path):
    """(SONAME or None, set of non-BASE version-definition names) via readelf.
    Version definitions are what a consumer's symbol-version requirements
    (e.g. LIBDBUS_PRIVATE_1.16.2, PCRE2_10.47) are checked against at load
    time, so they are the cheap, reliable ABI-compatibility signal here."""
    out = subprocess.run([_readelf_bin(), "-W", "-d", "-V", path],
                         capture_output=True, text=True).stdout
    soname = None
    m = re.search(r"\(SONAME\)\s+Library soname: \[([^\]]+)\]", out)
    if m:
        soname = m.group(1)
    verdefs = set()
    in_verdef = False
    for line in out.splitlines():
        if line.startswith("Version definition section"):
            in_verdef = True
            continue
        if in_verdef and (line.startswith("Version needs section")
                          or line.startswith("Version symbols section")):
            in_verdef = False
        if in_verdef:
            mm = re.search(r"Flags:\s*(\S+).*Name:\s*(\S+)", line)
            if mm and mm.group(1) != "BASE":
                verdefs.add(mm.group(2))
    return soname, verdefs


def _elf_nonempty_verdefs(path):
    """Version-definition names that at least one defined dynamic symbol
    carries. An empty node (Debian's libncursesw has NCURSES6_TINFO_6.4.current
    with no symbols, because those live in its separate libtinfo) cannot be
    required by any consumer: a binary's version needs only name the versions
    of symbols it actually uses."""
    out = subprocess.run([_readelf_bin(), "-W", "--dyn-syms", path],
                         capture_output=True, text=True).stdout
    used = set()
    for line in out.splitlines():
        f = line.split()
        if len(f) >= 8 and f[6] != "UND":
            m = re.search(r"@@?([^@\s]+)$", f[7])
            if m:
                used.add(m.group(1))
    return used


def _replace_shadowed_container_libs(target, apply=None):
    """Make every cross-built shared library win over a container copy that
    carries the same SONAME.

    Root cause this closes, as a class instead of per library: the
    userland-glibc phase (_bootstrap_glibc_runtime) fills
    {target}/usr/lib/{MULTIARCH_TRIPLET} with the build container's own
    libraries, and most cross builds install into plain {target}/usr/lib.
    /etc/ld.so.conf.d/{MULTIARCH_TRIPLET}.conf lists the multiarch dir first,
    so for any SONAME present in both places the container copy is what the
    target loads at runtime. That has been patched five separate times so
    far, one library at a time: dbus (-Dlibdir override in phase_cross_deps,
    "LIBDBUS_PRIVATE_1.16.2 not found" on boot), libinput / libpcre2-16 /
    libwayland-* (copy-in block in phase_plasma_configure), and libpython3
    (phase_python). Every new cross-converted library repeats the same trap
    silently, because the cross build *succeeds*; only the booted image is
    wrong.

    For each regular lib*.so.* file in {target}/usr/lib that is cross-built
    (same .comment test as cross-inventory.py) and whose SONAME also exists in
    the multiarch dir as a NON-cross-built file:
      * if the container copy defines a symbol-version node the cross build
        does not, it is kept and reported (replacing it would break whatever
        container-copied consumer needs that node -- a real ABI downgrade,
        not a shadowing bug);
      * otherwise every container file for that SONAME in the multiarch dir
        is removed (ldconfig re-points a SONAME link at the highest-numbered
        file in a directory, so leaving an older/newer container file next to
        ours would undo this on the next ldconfig run), the cross-built file
        is copied in (a copy, not a symlink, for that same ldconfig reason),
        and the SONAME link plus any dangling dev link is pointed at it.

    apply=None reads SMECHOS_REPLACE_SHADOWED_LIBS: "0" disables the whole
    step, "report" only writes the report. Default: apply. The report always
    lands in spk-compile-sources/shadowed-libs-report.txt next to the build
    root (persistent across container runs, unlike BUILD_TMP's contents).
    Returns (replaced, kept) lists of (soname, cross_path, container_path,
    detail) tuples.
    """
    mode = os.environ.get("SMECHOS_REPLACE_SHADOWED_LIBS", "1").strip().lower()
    if apply is None:
        if mode in ("0", "no", "off", "false"):
            log("Shadowed container-lib replacement disabled "
                "(SMECHOS_REPLACE_SHADOWED_LIBS=0).", color=YELLOW)
            return [], []
        apply = mode != "report"
    top = os.path.join(target, "usr", "lib")
    multi = os.path.join(top, MULTIARCH_TRIPLET)
    replaced, kept = [], []
    if not (os.path.isdir(top) and os.path.isdir(multi)):
        return replaced, kept

    def _vkey(name):
        return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", name)]

    def _cross_by_soname(d):
        """SONAME -> the cross-built file in d that counts: the one d's own
        SONAME link resolves to, else the highest-versioned one. Several
        cross builds of one library can sit side by side after a version
        bump (libdrm 2.4.123 next to 2.4.127, seen on the real build root);
        taking them in name order let the older one win."""
        groups = {}
        for name in os.listdir(d):
            path = os.path.join(d, name)
            if not (name.startswith("lib") and ".so." in name) or os.path.islink(path) \
                    or not os.path.isfile(path) or not _is_cross_built(path):
                continue
            soname, vd = _elf_soname_and_verdefs(path)
            if soname:
                groups.setdefault(soname, []).append((path, vd))
        chosen = {}
        for soname, files in groups.items():
            link = os.path.join(d, soname)
            cur = os.path.realpath(link) if os.path.lexists(link) else None
            pick = next((f for f in files if f[0] == cur), None) \
                or max(files, key=lambda f: _vkey(os.path.basename(f[0])))
            chosen[soname] = pick
        return chosen

    _req_cache = {}

    def soname_of(path):
        return _elf_soname_and_verdefs(path)[0]

    def _required_version_nodes(root, soname):
        """Version nodes of `soname` that any ELF file under root requires.
        Built once per run (one readelf -V per ELF file), only when a
        container copy defines a node the cross build lacks."""
        if "map" not in _req_cache:
            m = {}
            for dp, _dn, fn in os.walk(root):
                rel = os.path.relpath(dp, root)
                if rel.startswith(("usr/lib/firmware", "lib/firmware", "proc", "sys")):
                    continue
                for n in fn:
                    p = os.path.join(dp, n)
                    if os.path.islink(p) or not os.path.isfile(p):
                        continue
                    try:
                        with open(p, "rb") as f:
                            if f.read(4) != b"\x7fELF":
                                continue
                    except OSError:
                        continue
                    for lib, nodes in _elf_verneeds(p).items():
                        m.setdefault(lib, set()).update(nodes)
            _req_cache["map"] = m
        return _req_cache["map"].get(soname, set())

    def _abi_missing(old_real, new_vd):
        # *_PRIVATE_<version> nodes (LIBDBUS_PRIVATE_1.14.10 vs 1.16.2) are
        # renamed every release by design and only the library's own
        # package's binaries bind to them -- exactly the dbus case this
        # function exists for, so they never count as an ABI downgrade.
        # Same for *_INTERNAL_<version> (NETTLE_INTERNAL_8_8 vs 8_9,
        # HOGWEED_INTERNAL_6_8 vs 6_9): nettle and hogweed rename them every
        # release and only libnettle/libhogweed themselves bind to them.
        # Treating them as a downgrade kept the container nettle 3.9.1 ahead
        # of the cross-built 3.10 on the loader path, and the cross-built
        # libgnutls then failed with "undefined symbol:
        # nettle_sha3_256_shake_output" (NetworkManager would not start).
        _s, old_vd = _elf_soname_and_verdefs(old_real)
        old_vd &= _elf_nonempty_verdefs(old_real)
        missing = sorted(v for v in old_vd - new_vd
                         if "PRIVATE" not in v.upper() and "INTERNAL" not in v.upper())
        if not missing:
            return missing
        # Only a node that some file in the root actually requires is an ABI
        # downgrade. The cross libcurl is built without version nodes while
        # the container's has CURL_OPENSSL_4, and no binary in the image binds
        # to that node, so keeping the container libcurl (and the whole
        # kerberos/ldap/ssh/nghttp2 chain it drags in) protected nothing.
        required = _required_version_nodes(target, soname_of(old_real))
        return [v for v in missing if v in required]

    def _victims(d, soname):
        """Every container file in d for this SONAME: the SONAME entry and its
        versioned real files (soname.*), plus symlinks to them."""
        out = []
        link = os.path.join(d, soname)
        for cand in [link] + glob.glob(glob.escape(link) + ".*"):
            if not os.path.lexists(cand):
                continue
            if os.path.islink(cand):
                tgt = os.path.realpath(cand)
                if not os.path.isfile(tgt) or not _is_cross_built(tgt):
                    out.append(cand)
            elif os.path.isfile(cand) and not _is_cross_built(cand) \
                    and _elf_soname_and_verdefs(cand)[0] == soname:
                out.append(cand)
        return out

    def _repoint_dangling(d, removed, link_target):
        for other in os.listdir(d):
            p = os.path.join(d, other)
            if os.path.islink(p) and os.path.basename(os.readlink(p)) in removed \
                    and not os.path.exists(p):
                os.remove(p)
                os.symlink(link_target, p)

    def _consider(soname, new, new_vd, shadow_dir, direction):
        old_link = os.path.join(shadow_dir, soname)
        if not os.path.lexists(old_link):
            return None
        old_real = os.path.realpath(old_link)
        if not os.path.isfile(old_real) or os.path.samefile(old_real, new) \
                or _is_cross_built(old_real):
            return None
        missing = _abi_missing(old_real, new_vd)
        if missing:
            kept.append((soname, new, old_real,
                         f"[{direction}] container copy defines version node(s) the cross "
                         "build lacks: " + ", ".join(missing)))
            return None
        victims = _victims(shadow_dir, soname)
        replaced.append((soname, new, old_real, f"[{direction}] removed: "
                         + ", ".join(sorted(os.path.basename(v) for v in victims))))
        return victims

    # Direction 1 (the common one): cross build in usr/lib, container copy in
    # the multiarch dir, which ld.so.conf searches first. Copy the cross
    # build in (a copy, not a symlink: ldconfig re-points a SONAME link at
    # the highest-numbered file in a directory).
    for soname, (new, new_vd) in sorted(_cross_by_soname(top).items()):
        victims = _consider(soname, new, new_vd, multi, "multiarch")
        if victims is None or not apply:
            continue
        removed = {os.path.basename(v) for v in victims}
        for v in victims:
            os.remove(v)
        name = os.path.basename(new)
        shutil.copy2(new, os.path.join(multi, name))
        if name != soname:
            os.symlink(name, os.path.join(multi, soname))
        _repoint_dangling(multi, removed, name)

    # Direction 2 (inverted, libdbus-1 on the real build root): the cross
    # build lives only in the multiarch dir and usr/lib still holds a
    # container copy. The runtime loader already prefers the multiarch dir,
    # but every link step's -L{target}/usr/lib picks up the container copy.
    # Point usr/lib's SONAME at the cross build instead.
    for soname, (new, new_vd) in sorted(_cross_by_soname(multi).items()):
        victims = _consider(soname, new, new_vd, top, "usr/lib")
        if victims is None or not apply:
            continue
        removed = {os.path.basename(v) for v in victims}
        for v in victims:
            os.remove(v)
        rel = f"{MULTIARCH_TRIPLET}/{os.path.basename(new)}"
        os.symlink(rel, os.path.join(top, soname))
        _repoint_dangling(top, removed, rel)

    report = os.path.join(sources(target), "shadowed-libs-report.txt")
    with open(report, "w") as f:
        f.write(f"# _replace_shadowed_container_libs ({'applied' if apply else 'report only'})\n")
        for tag, rows in (("REPLACED", replaced), ("KEPT", kept)):
            for soname, new, old, detail in rows:
                f.write(f"{tag}\t{soname}\t{os.path.relpath(new, target)}\t"
                        f"{os.path.relpath(old, target)}\t{detail}\n")
    verb = "replaced" if apply else "would replace"
    log(f"Shadowed container libs: {verb} {len(replaced)}, kept {len(kept)} "
        f"(ABI risk) -- report: {report}", color=GREEN if not kept else YELLOW)
    for soname, _n, _o, detail in kept:
        log(f"  kept container {soname}: {detail}", color=YELLOW)
    return replaced, kept


def _elf_verneeds(path):
    """{library SONAME: set of version-node names} this ELF file *requires*,
    from its .gnu.version_r section (readelf -V). A node only matters for the
    ABI check if some file in the root actually binds to it."""
    out = subprocess.run([_readelf_bin(), "-W", "-V", path],
                         capture_output=True, text=True).stdout
    needs, cur, in_needs = {}, None, False
    for line in out.splitlines():
        if line.startswith("Version needs section"):
            in_needs = True
            continue
        if in_needs and line.startswith("Version") and "needs" not in line:
            in_needs = False
        if not in_needs:
            continue
        m = re.search(r"File:\s*(\S+)\s+Cnt:", line)
        if m:
            cur = needs.setdefault(m.group(1), set())
            continue
        m = re.search(r"Name:\s*(\S+)\s+Flags:", line)
        if m and cur is not None:
            cur.add(m.group(1))
    return needs


def _elf_needed(path):
    """DT_NEEDED entries of an ELF file (empty for non-ELF or on error)."""
    out = subprocess.run([_readelf_bin(), "-W", "-d", path], capture_output=True, text=True).stdout
    return re.findall(r"\(NEEDED\)\s+Shared library: \[([^\]]+)\]", out)


# Container libraries that are loaded with dlopen() rather than DT_NEEDED, so
# a DT_NEEDED walk can't see that they are used. Never pruned.
# Only plugin-style families that cross-built code really dlopen() belong here.
# GStreamer (libgst*), libva-glx, OpenCL and SASL used to be on this list and
# kept an island of container libraries (Kerberos, LDAP, Avahi, hwloc, munge,
# ...) in the image although nothing cross-built links or loads them: Qt's
# multimedia backend is FFmpeg, libva is Wayland/DRM only, and there is no
# OpenCL ICD loader consumer.
_DLOPEN_KEEP = re.compile(r"^lib(nss_|pam|gio|gdk_pixbuf|EGL_|GLX_|vulkan|drm_|"
                          r"cuda|nvidia|asound_module|pulsecommon)")


def _container_fallback_audit(target, apply=None):
    """Which build-container copies in usr/lib/x86_64-linux-gnu are actually
    used, and prune the rest.

    _bootstrap_glibc_runtime copies the container's whole multiarch dir early,
    so every phase can still link and run while the cross conversion is
    incomplete. That leaves hundreds of container ELF files in the image that
    nothing uses (the inventory's ~560 "not in any manifest" files) and hides
    which ones ARE still needed. This walks DT_NEEDED from every ELF in the
    image (outside the multiarch copies themselves), resolving each SONAME the
    way the loader would (usr/lib, the multiarch dir, the ELF's own directory
    for $ORIGIN-style bundles like /opt/firefox), and follows container
    libraries transitively.

    Result, written to spk-compile-sources/container-fallback-report.txt:
      NEEDED  <soname>  <file>  -- a container copy something really uses:
              the remaining cross-conversion work list
      PRUNE   <soname>  <file>  -- a container copy nothing reaches
      KEEP    ...               -- loaded with dlopen() (_DLOPEN_KEEP)

    apply=None reads SMECHOS_CONTAINER_FALLBACK_PRUNE: "report" only writes
    the report; anything else (the default) applies. Applying never deletes:
    the PRUNE files are MOVED to spk-compile-sources/container-fallback-pruned/
    <UTC timestamp>/ (symlinks to them are dropped), so a library that turns
    out to be dlopen()ed -- invisible to this walk -- can be put back from
    there after a boot test. Returns (needed, prune, keep) as filename lists.
    """
    if apply is None:
        apply = os.environ.get("SMECHOS_CONTAINER_FALLBACK_PRUNE", "apply") != "report"
    top = os.path.join(target, "usr", "lib")
    multi = os.path.join(top, MULTIARCH_TRIPLET)
    if not os.path.isdir(multi):
        return [], [], []
    # Container copies: regular, non-cross ELF libraries directly in multi.
    container = {}
    for name in os.listdir(multi):
        p = os.path.join(multi, name)
        if name.startswith("lib") and ".so" in name and os.path.isfile(p) and not os.path.islink(p):
            if _elf_comment_strings(p) is not None and not _is_cross_built(p):
                container[os.path.realpath(p)] = name
    if not container:
        return [], [], []

    def resolve(soname, origin_dir):
        for d in (origin_dir, top, multi):
            c = os.path.join(d, soname)
            if os.path.exists(c):
                return os.path.realpath(c)
        return None

    skip_dirs = {os.path.join(target, d) for d in ("proc", "sys", "dev", "run", "tmp", "boot")}
    skip_dirs.add(os.path.join(target, "usr", "lib", "firmware"))
    used, queue = set(), []
    for root, dirs, files in os.walk(target):
        if root in skip_dirs:
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if os.path.join(root, d) not in skip_dirs]
        for f in files:
            p = os.path.join(root, f)
            if os.path.islink(p) or not os.path.isfile(p) or os.path.realpath(p) in container:
                continue
            try:
                with open(p, "rb") as fh:
                    if fh.read(4) != b"\x7fELF":
                        continue
            except OSError:
                continue
            for so in _elf_needed(p):
                r = resolve(so, root)
                if r in container and r not in used:
                    used.add(r)
                    queue.append(r)
    while queue:
        lib = queue.pop()
        for so in _elf_needed(lib):
            r = resolve(so, os.path.dirname(lib))
            if r in container and r not in used:
                used.add(r)
                queue.append(r)

    needed = sorted(container[p] for p in used)
    keep = sorted(n for p, n in container.items() if p not in used and _DLOPEN_KEEP.match(n))
    prune = sorted(n for p, n in container.items() if p not in used and not _DLOPEN_KEEP.match(n))
    backup = None
    if apply and prune:
        import datetime
        backup = os.path.join(sources(target), "container-fallback-pruned",
                              datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
        ensure(backup)
        doomed = {os.path.join(multi, n) for n in prune}
        for n in os.listdir(multi):
            p = os.path.join(multi, n)
            if os.path.islink(p) and os.path.realpath(p) in doomed:
                os.remove(p)
        for p in doomed:
            shutil.move(p, os.path.join(backup, os.path.basename(p)))
        for n in os.listdir(top):  # top-level links made by _symlink_arch_libs
            p = os.path.join(top, n)
            if os.path.islink(p) and not os.path.exists(p):
                os.remove(p)
    report = os.path.join(sources(target), "container-fallback-report.txt")
    with open(report, "w") as f:
        if backup:
            f.write(f"# pruned files moved to {backup}\n")
        f.write(f"# _container_fallback_audit ({'applied' if apply else 'report only'}): "
                f"{len(needed)} needed, {len(prune)} prune, {len(keep)} keep (dlopen)\n")
        for tag, rows in (("NEEDED", needed), ("KEEP", keep), ("PRUNE", prune)):
            for n in rows:
                f.write(f"{tag}\t{n}\n")
    log(f"Container fallback: {len(needed)} copies still needed (cross-build these next), "
        f"{len(prune)} {'pruned' if apply else 'prunable'}, {len(keep)} kept for dlopen -- "
        f"report: {report}", color=YELLOW if needed else GREEN)
    return needed, prune, keep


def _replace_startfiles_from_sysroot(target):
    """The container's crt1.o/crti.o/crtn.o/Scrt1.o/Mcrt1.o/gcrt1.o/grcrt1.o/
    rcrt1.o (glibc 2.39, in usr/lib/MULTIARCH) are the only ELF objects left
    that a plain `ELF .comment` check calls non-cross. Replace each with the
    toolchain sysroot's own copy (glibc 2.41, crosstool-NG stamp); a file the
    sysroot does not have is moved aside. Nothing at runtime loads them;
    they only matter to something linking on the target."""
    multi = os.path.join(target, "usr", "lib", MULTIARCH_TRIPLET)
    sysroot_lib = os.path.join(CROSS_TOOLCHAIN_PREFIX, CROSS_TRIPLET, "sysroot", "usr", "lib")
    if not os.path.isdir(multi) or not os.path.isdir(sysroot_lib):
        return
    done = []
    copied = {}
    for name in sorted(os.listdir(multi)):
        if not re.fullmatch(r"[A-Za-z]*crt[1in]\.o", name):
            continue
        dst = os.path.join(multi, name)
        if os.path.islink(dst) or _is_cross_built(dst):
            continue
        src = os.path.join(sysroot_lib, name)
        # crti.o/crtn.o are assembled from .S and carry no compiler .comment at
        # all, so they are copied from the sysroot whether or not they are
        # "cross-stamped": what matters is that they are the toolchain's own.
        if os.path.isfile(src):
            os.remove(dst)
            shutil.copy2(src, dst)
            done.append(name)
            copied[os.path.join("usr", "lib", MULTIARCH_TRIPLET, name)] = src
    if done:
        log(f"Container startfiles replaced from the toolchain sysroot: {', '.join(done)}",
            color=GREEN)
        # Byte-identical copies of the cross sysroot's own files: record both hashes.
        _record_provenance(target, "toolchain-startfiles", target, sorted(copied), True,
                           sources_map=copied,
                           note="copied from the RC4 cross sysroot by container-fallback")


# Build-machine tools that phases copy into the target so a LATER phase can
# run them, but that must not ship (the cross-built equivalents are in usr/bin).
_BUILD_ONLY_HOST_TOOLS = (
    "usr/lib/%s/glib-2.0/glib-compile-schemas" % MULTIARCH_TRIPLET,
    "usr/lib/%s/glib-2.0/glib-compile-resources" % MULTIARCH_TRIPLET,
    "usr/lib/%s/glib-2.0/gdbus-codegen" % MULTIARCH_TRIPLET,
)


# Non-cross ELF files that are not libraries in the multiarch top level (so
# _container_fallback_audit does not see them) and that nothing in the image
# references: libpmix2's private tree (it alone pulled libevent, hwloc and
# munge in), the preloadable libintl shim, and the prebuilt psutil extension
# bundled under drkonqi's gdb scripts (not built by any phase; drkonqi's
# backtrace helper falls back without it).
_UNREFERENCED_CONTAINER_PATHS = (
    "usr/lib/%s/pmix2" % MULTIARCH_TRIPLET,
    "usr/lib/%s/preloadable_libintl.so" % MULTIARCH_TRIPLET,
    "usr/share/drkonqi/gdb/python/psutil/_psutil_linux.abi3.so",
)


def _move_unreferenced_container_files(target):
    """Move _UNREFERENCED_CONTAINER_PATHS out of the image (only entries that
    contain at least one non-cross ELF file) into
    spk-compile-sources/unowned-moved-out/<UTC>/. Reversible, like every
    other fallback prune."""
    if os.environ.get("SMECHOS_CONTAINER_FALLBACK_PRUNE", "apply") == "report":
        return
    import datetime
    dst = os.path.join(sources(target), "unowned-moved-out",
                       datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    moved = []
    for rel in _UNREFERENCED_CONTAINER_PATHS:
        p = os.path.join(target, rel)
        if not os.path.lexists(p):
            continue
        elfs = []
        if os.path.isdir(p) and not os.path.islink(p):
            for dp, _dn, fn in os.walk(p):
                elfs += [os.path.join(dp, f) for f in fn]
        else:
            elfs = [p]
        non_cross = []
        for f in elfs:
            try:
                with open(f, "rb") as fh:
                    if fh.read(4) != b"\x7fELF":
                        continue
            except OSError:
                continue
            if not _is_cross_built(f):
                non_cross.append(f)
        if not non_cross:
            continue
        ensure(dst)
        shutil.move(p, os.path.join(dst, rel.replace("/", "__")))
        moved.append(rel)
    if moved:
        log(f"Unreferenced container files moved out of the image: {', '.join(moved)}",
            color=GREEN)


def _move_build_only_host_tools(target):
    """Move the container's glib-compile-* host tools (see _BUILD_ONLY_HOST_TOOLS)
    out of the image, only if a cross-built copy of the same tool exists in
    usr/bin, into spk-compile-sources/build-only-host-tools-moved/ (never
    deleted, like the other fallback prunes)."""
    if os.environ.get("SMECHOS_CONTAINER_FALLBACK_PRUNE", "apply") == "report":
        return
    moved = []
    for rel in _BUILD_ONLY_HOST_TOOLS:
        p = os.path.join(target, rel)
        if not os.path.isfile(p) or os.path.islink(p) or _is_cross_built(p):
            continue
        cross_twin = os.path.join(target, "usr", "bin", os.path.basename(rel))
        if not (os.path.isfile(cross_twin) and _is_cross_built(cross_twin)):
            continue
        dst = os.path.join(sources(target), "build-only-host-tools-moved")
        ensure(dst)
        shutil.move(p, os.path.join(dst, os.path.basename(rel)))
        moved.append(os.path.basename(rel))
    if moved:
        log(f"Build-only host tools moved out of the image: {', '.join(moved)}", color=GREEN)


def phase_container_fallback(target):
    """Phase wrapper for _container_fallback_audit(): runs after every
    library-producing phase and before replace-shadowed-libs.

    Also moves /opt/google (Google Chrome) out of the image, into the same
    kind of backup folder: no phase installs it (a leftover of an earlier
    experiment in long-lived build roots), it is proprietary and can't be
    cross-built, and it conflicts with the no-telemetry rule."""
    log_phase("container-fallback", "Audit/prune build-container library copies")
    # Order matters: let every cross build replace its shadowing container copy
    # FIRST, so the DT_NEEDED walk below no longer sees (for example) the
    # container libcurl and the Kerberos/LDAP/ssh/nghttp2/psl/rtmp/sasl chain
    # it drags in, and prunes them.
    _replace_shadowed_container_libs(target)
    _replace_startfiles_from_sysroot(target)
    _move_build_only_host_tools(target)
    _move_unreferenced_container_files(target)
    _container_fallback_audit(target)
    chrome = os.path.join(target, "opt", "google")
    if os.path.isdir(chrome) and os.environ.get("SMECHOS_CONTAINER_FALLBACK_PRUNE", "apply") != "report":
        import datetime
        dst = os.path.join(sources(target), "unowned-moved-out",
                           datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
        ensure(dst)
        shutil.move(chrome, os.path.join(dst, "opt-google"))
        log(f"Moved unowned /opt/google (Chrome) out of the image to {dst}", color=YELLOW)


def phase_replace_shadowed_libs(target):
    """Phase wrapper: run _replace_shadowed_container_libs() after every
    library-producing phase and before debake/bundle, so the .tar.xz/.spkg
    bundles and the ISO all carry the cross-built copies. The ISO builder
    calls it again right before ldconfig, because a single re-run phase
    (--phase kde, say) can bring a shadowed pair back after this ran."""
    log_phase("replace-shadowed-libs",
              "Let cross-built libs replace container copies with the same SONAME")
    _replace_shadowed_container_libs(target)

def phase_bootstrap_userland_glibc(target):
    """Cross-compile GNU userland against CROSS_TRIPLET (used by every
    glibc-track profile).

    Previously built with the host's own native gcc straight into the
    target -- this was the literal root cause of the RUNPATH-poisoning bug
    class SABI.md section 1's 2026-10-16 updates document: the resulting
    bash/coreutils carried an absolute, host-multiarch RUNPATH, which then
    shadowed host `sh`/`expr` for every later phase sharing this same
    {target}/usr/bin on PATH. Now built the same way phase_cross_deps'
    own packages are (_cross_deps_env -- same CC/CXX/AR/STRIP triplet
    prefix, same restricted PKG_CONFIG_LIBDIR), so the very first thing
    this profile puts in {target}/usr/bin is already consistent with the
    cross-toolchain's own glibc 2.41 that _bootstrap_glibc_runtime now
    ships as the image's real runtime libc, instead of being the odd
    native-built exception every later phase had to defend against.
    """
    log_phase("userland-glibc", f"Cross-compile GNU userland (cross: {CROSS_TRIPLET})")
    _bootstrap_glibc_runtime(target)
    src  = sources(target)
    env  = _cross_deps_env(target)
    env["FORCE_UNSAFE_CONFIGURE"] = "1"
    # Same GCC-14 strictness fix build_env_glibc() already carries (see its
    # own comment): bash's bundled lib/termcap/tparam.c and builtins/
    # mkbuiltins-generated code predate -Wimplicit-function-declaration
    # being a hard error, and gnu23 (GCC 14's new default C dialect) is
    # stricter than bash 5.2.37 expects. _cross_deps_env()'s own CFLAGS
    # has no -std override at all (its other callers are newer, C23-clean
    # packages), so it must be added here too, scoped to C only.
    env["CFLAGS"] = env["CFLAGS"] + " -std=gnu17 -fpermissive"
    pfix = f"{target}/usr"
    pkgs = [
        ("bash",      "5.2.37",
         "https://ftp.gnu.org/gnu/bash/bash-5.2.37.tar.gz",
         ["--without-bash-malloc", "--disable-nls"]),
        ("coreutils", "9.5",
         "https://ftp.gnu.org/gnu/coreutils/coreutils-9.5.tar.xz", ["--disable-nls"]),
        ("grep",      "3.11",
         "https://ftp.gnu.org/gnu/grep/grep-3.11.tar.xz", []),
        ("sed",       "4.9",
         "https://ftp.gnu.org/gnu/sed/sed-4.9.tar.xz", []),
        ("gawk",      "5.3.1",
         "https://ftp.gnu.org/gnu/gawk/gawk-5.3.1.tar.xz", []),
        ("findutils", "4.10.0",
         "https://ftp.gnu.org/gnu/findutils/findutils-4.10.0.tar.xz", []),
        ("tar",       "1.35",
         "https://ftp.gnu.org/gnu/tar/tar-1.35.tar.xz", []),
        ("gzip",      "1.13",
         "https://ftp.gnu.org/gnu/gzip/gzip-1.13.tar.xz", []),
        ("xz",        "5.6.3",
         "https://github.com/tukaani-project/xz/releases/download/v5.6.3/xz-5.6.3.tar.xz",
         ["--disable-xzdec", "--disable-lzmadec"]),
    ]
    for name, ver, url, flags in pkgs:
        before_snapshot = _snapshot_tree(target)
        tarball = os.path.join(src, os.path.basename(url))
        download(url, tarball)
        bd = os.path.join(BUILD_TMP, name)
        shutil.rmtree(bd, ignore_errors=True)
        extract(tarball, bd)
        if name == "tar":
            _patch_tar_acl(bd)
        run(["./configure", f"--prefix={pfix}", f"--host={CROSS_TRIPLET}"] + flags,
            cwd=bd, env=env)
        run(["make", "-j", nproc()], cwd=bd, env=env)
        run(["make", "install"], cwd=bd, env=env, sudo=(os.geteuid() != 0))
        if name in ("coreutils", "findutils"):
            # Real independent binaries per tarball (~100 for coreutils,
            # a handful for findutils) -- split per-binary instead of one
            # bundled package, see _record_per_binary_manifests.
            _record_per_binary_manifests(target, target, before_snapshot,
                                          pkg_prefix=name, pkg_version=ver)
        else:
            _record_component_manifest(target, name, target, before_snapshot, pkg_version=ver)
        log(f"{name} {ver} installed.", color=GREEN)

def _resolve_systemd_version():
    """Resolve latest systemd release from GitHub."""
    import re
    log("Resolving latest systemd version from GitHub...")
    try:
        with urllib.request.urlopen(
                "https://api.github.com/repos/systemd/systemd/releases/latest",
                timeout=15) as r:
            data = r.read().decode()
        ver = re.search(r'"tag_name"\s*:\s*"v([0-9.]+)"', data)
        if ver:
            log(f"systemd {ver.group(1)}", color=GREEN)
            return ver.group(1)
    except Exception:
        pass
    log("Could not resolve systemd version, using fallback 261.1", color=YELLOW)
    return "261.1"

def phase_systemd(target):
    """Compile systemd from source (with libcap + util-linux deps), now
    cross-compiled with the RC4/FNDE toolchain (CROSS_TRIPLET) -- except
    gperf, deliberately left native: it's a pure build-time code generator
    invoked by systemd's own build to emit hash-table C source, never
    linked into any target binary, so its own ABI is irrelevant and
    cross-compiling it would only add risk for no benefit."""
    systemd_ver = _resolve_systemd_version()
    log_phase("systemd", f"Compile systemd {systemd_ver} from source (cross: {CROSS_TRIPLET})")
    src    = sources(target)
    env    = build_env_glibc(target)
    prefix = f"{target}/usr"
    # Real mechanism, confirmed by direct reproduction (readelf + a clean
    # `env -i` invocation, not just an env-var guess): build_env_glibc()
    # prepends "{prefix}/bin" to PATH ahead of the host's own bin dirs. By
    # this point in the pipeline, phase_bootstrap_userland_glibc has
    # already built a full coreutils+bash INTO {target}/usr/bin, and those
    # binaries carry an **absolute** RUNPATH of
    # "{prefix}/usr/lib/{MULTIARCH_TRIPLET}" baked in at build time -- no
    # $ORIGIN-relative fallback entry, unlike the CMake/KDE convention
    # SABI.md section 3 actually mandates. That directory is where
    # _bootstrap_glibc_runtime put the OLD container-glibc copy, so every
    # time this phase's `./configure`/Makefiles shell out to `sh` or
    # `expr` (autoconf-generated scripts and libcap/util-linux's own
    # Makefiles both do this constantly), they run the TARGET's own
    # coreutils build instead of the host's -- confirmed by running
    # {target}/usr/bin/expr directly under `env -i` (no LD_LIBRARY_PATH at
    # all): it still dies identically on "undefined symbol:
    # __nptl_change_stack_perm, version GLIBC_PRIVATE", because RUNPATH is
    # baked into the ELF and completely bypasses the environment. An
    # LD_LIBRARY_PATH-only fix (tried first) cannot touch this at all.
    # Nothing in this phase's native/cross sub-builds (gperf, libcap,
    # util-linux) legitimately needs {target}/usr/bin on PATH -- strip it
    # so `sh`/`expr`/etc. resolve to the host's own copies instead, which
    # are actually linked against a libc that has the symbols they need.
    env["PATH"] = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    # Confirmed real, not just the LDFLAGS fix below applying only to
    # cross_env: gperf's own `./configure` (plain `env`, genuinely native,
    # no cross compiler involved) failed its basic "does the C compiler
    # work" link-time sanity check, because `env["LDFLAGS"]` still had the
    # multiarch -L too. `ld.bfd` picked up that directory's `libc.so`
    # GROUP/ld-script -- a verbatim copy of the Ubuntu container's own
    # dev-package ld-script, which hardcodes the absolute Ubuntu path
    # `/lib/x86_64-linux-gnu/libc.so.6` -- and this Fedora host has no
    # such directory at all, so the link failed outright with "cannot
    # find /lib/x86_64-linux-gnu/libc.so.6: No such file or directory"
    # (confirmed in config.log). A completely vanilla host `gcc` would
    # never go looking there; only explicitly handing it the multiarch
    # -L makes it prefer that ld-script over its own correct default.
    # Same scoped fix as cross_env's LDFLAGS just below: drop only the
    # multiarch -L, keep plain -L{prefix}/lib.
    env["LDFLAGS"] = f"-L{prefix}/lib"
    # RC4/FNDE bugfix, second pass: the first pass here just stopped
    # *overriding* LD_LIBRARY_PATH on `env` with a narrower value -- but
    # that silently fell back to build_env_glibc()'s own base value
    # ({prefix}/lib/{MULTIARCH_TRIPLET}:{prefix}/lib), which is the exact
    # dangerous multiarch dir this whole fix exists to avoid, so nothing
    # actually improved (confirmed: segfault reproduced identically after
    # that first pass, then root-caused by hand via a minimal bisection --
    # not LDFLAGS/CFLAGS/CC/TMPDIR/etc., specifically LD_LIBRARY_PATH, and
    # specifically only inside a forked subshell `( ... )` like autoconf's
    # `as_fn_return () { (exit $1); }` -- a plain direct exec of /bin/sh
    # or /bin/bash under the same LD_LIBRARY_PATH does NOT crash, which is
    # why an earlier spot-check with a trivial `sh -c "echo hi"` looked
    # clean and was misleading). gperf is native, build-time-only, and
    # (per this function's own docstring) never linked into any target
    # binary -- it has no legitimate reason to need LD_LIBRARY_PATH
    # pointed at target libs at all, so pop it off `env` entirely before
    # deriving cross_env, and only cross_env (libcap/util-linux's cross
    # sub-builds, which do genuinely need {prefix}/lib for cross-built
    # libpam/libdbus) gets it back.
    #
    # RC4/FNDE bugfix, third pass: giving cross_env LD_LIBRARY_PATH=
    # {prefix}/lib "back" (previous comment's plan) just moved the exact
    # same segfault onto libcap's own native `make` (confirmed: identical
    # crash, now inside libcap's -j8 parallel build instead of gperf's
    # configure). cross_env's documented need for {prefix}/lib was always
    # about *linking* (libpam/libdbus via -L, i.e. LDFLAGS, set two lines
    # below) -- LD_LIBRARY_PATH is a *runtime* loader variable, consulted
    # only when something dynamically-linked is actually *executed*
    # against it, which was never confirmed as an actual requirement
    # anywhere in this phase (libcap/util-linux/systemd's own cross
    # sub-builds), just carried along out of unverified caution the last
    # two passes at this bug never questioned. Dropping it entirely, same
    # as gperf's `env` -- if a later cross-built tool genuinely needs it
    # at runtime, that'll surface as its own specific, diagnosable
    # failure rather than this blanket poisoning.
    env.pop("LD_LIBRARY_PATH", None)
    cross_env = dict(env)
    cross_env["CC"] = f"{CROSS_TRIPLET}-gcc"
    cross_env["CXX"] = f"{CROSS_TRIPLET}-g++"
    cross_env["PATH"] = f"{CROSS_TOOLCHAIN_BIN}:{cross_env.get('PATH', '/usr/local/bin:/usr/bin:/bin')}"
    # Same bug class already fixed for Mesa (see phase_mesa's long comment
    # on "Strip the target -I/-L entirely"): build_env_glibc()'s LDFLAGS
    # points -L at {target}/usr/lib/{MULTIARCH_TRIPLET}, which still holds
    # the OLD container-glibc copy from _bootstrap_glibc_runtime. libcap's
    # own "empty" feature-probe link (its Make.Rules just passes $(LDFLAGS)
    # straight through) picked that dir's libc.so ld-script up ahead of the
    # cross-gcc's own correct default --sysroot, pulling in the absolute
    # host path /lib/x86_64-linux-gnu/libc.so.6 and failing on a genuinely
    # newer-glibc-only symbol (__nptl_change_stack_perm@GLIBC_PRIVATE) the
    # older copy doesn't have. The cross compiler's own sysroot already
    # resolves -lc correctly without any -L override.
    #
    # First cut just blanked LDFLAGS entirely -- too broad: util-linux (a
    # sub-build of this same phase, via meson subproject) genuinely needs
    # -L{prefix}/lib to find cross-built libpam/libpam_misc, which
    # phase_cross_deps installs to plain {prefix}/lib, NOT the dangerous
    # multiarch subdir ("cannot find -lpam" confirmed once the blanket
    # strip was in place, even though the .so files are really there).
    # Keep the plain-lib path, drop only the multiarch one.
    cross_env["LDFLAGS"] = f"-L{prefix}/lib"

    # ── gperf (build-time only -- stays NATIVE, see docstring) ────────────────
    before_snapshot = _snapshot_tree(target)
    gperf_ver = "3.1"
    gperf_url = f"https://ftp.gnu.org/gnu/gperf/gperf-{gperf_ver}.tar.gz"
    tarball   = os.path.join(src, f"gperf-{gperf_ver}.tar.gz")
    download(gperf_url, tarball)
    bd = os.path.join(BUILD_TMP, "gperf")
    shutil.rmtree(bd, ignore_errors=True)
    extract(tarball, bd)
    run(["./configure", f"--prefix={prefix}"], cwd=bd, env=env)
    run(["make", "-j", nproc()], cwd=bd, env=env)
    run(["make", "install"], cwd=bd, env=env, sudo=(os.geteuid() != 0))
    _record_component_manifest(target, "gperf", target, before_snapshot, pkg_version=gperf_ver)
    log("gperf installed.", color=GREEN)

    # ── libcap (POSIX capabilities library) ───────────────────────────────────
    before_snapshot = _snapshot_tree(target)
    libcap_ver = "2.73"
    libcap_url = (f"https://mirrors.edge.kernel.org/pub/linux/libs/security/"
                  f"linux-privs/libcap2/libcap-{libcap_ver}.tar.xz")
    tarball = os.path.join(src, f"libcap-{libcap_ver}.tar.xz")
    download(libcap_url, tarball)
    bd = os.path.join(BUILD_TMP, "libcap")
    shutil.rmtree(bd, ignore_errors=True)
    extract(tarball, bd)
    cap_env = dict(cross_env)
    cap_env["prefix"] = prefix
    # libcap's own Make.Rules has "CC := $(CROSS_COMPILE)gcc" -- an
    # immediate (":=") assignment, which GNU Make evaluates at parse time
    # using whatever CROSS_COMPILE already is, then overrides any later
    # environment CC. Setting env["CC"] alone (as the pre-cross phase did)
    # is silently ignored; CROSS_COMPILE must be passed as a make
    # command-line variable instead, exactly like phase_kernel's
    # cross_args convention.
    cross_compile_arg = f"CROSS_COMPILE={CROSS_TRIPLET}-"
    # libcap's own Make.Rules auto-detects PAM_CAP via a bare shell test
    # against the CONTAINER's own unprefixed /usr/include/security/
    # pam_modules.h (`PAM_CAP ?= $(shell if [ -f /usr/include/security/
    # pam_modules.h ]; ...)`) -- no sysroot/cross-awareness at all, and
    # the container does have libpam dev headers installed, so this
    # silently auto-enables building pam_cap.so with the CROSS compiler
    # against headers that only exist on the container, not under
    # {target}. Confirmed real: failed with a bare "security/pam_modules.h:
    # No such file or directory". SABI.md section 5's own already-declared
    # policy is that PAM modules are container-provided, not cross-built,
    # so PAM_CAP=no here isn't a workaround -- it's the correct value for
    # a policy this project already committed to.
    run(["make", cross_compile_arg, "-j", nproc(), f"prefix={prefix}", "lib=lib",
         "GOLANG=no", "PYTHON=no", "PAM_CAP=no"], cwd=bd, env=cap_env)
    run(["make", cross_compile_arg, "install", f"prefix={prefix}", "lib=lib",
         "GOLANG=no", "PYTHON=no", "PAM_CAP=no"], cwd=bd, env=cap_env,
        sudo=(os.geteuid() != 0))
    _record_component_manifest(target, "libcap", target, before_snapshot, pkg_version=libcap_ver)
    log("libcap installed.", color=GREEN)

    # ── util-linux (provides libmount + libblkid required by systemd) ─────────
    before_snapshot = _snapshot_tree(target)
    ul_ver = "2.40.4"
    ul_url = (f"https://mirrors.edge.kernel.org/pub/linux/utils/util-linux/"
              f"v2.40/util-linux-{ul_ver}.tar.xz")
    tarball = os.path.join(src, f"util-linux-{ul_ver}.tar.xz")
    download(ul_url, tarball)
    bd = os.path.join(BUILD_TMP, "util-linux")
    shutil.rmtree(bd, ignore_errors=True)
    extract(tarball, bd)
    # NOTE: this used to pass --disable-all-programs, built only for the
    # libmount/libblkid/libuuid libraries systemd links against at build
    # time. That silently left mount/umount/losetup/etc entirely absent
    # from the target -- invisible until the first real boot, where
    # systemd's own generated .mount units (dev-hugepages.mount, tmp.mount,
    # proc-sys-fs-binfmt_misc.mount, ...) failed with "Unable to locate
    # executable '/usr/bin/mount'". Building the full default program set
    # instead of hand-picking flags (util-linux has ~30 of them) is the
    # safer choice here: worth the extra build time to not silently miss
    # another one.
    run(["./configure", f"--prefix={prefix}",
         f"--host={CROSS_TRIPLET}",
         "--enable-libmount", "--enable-libblkid",
         "--enable-libuuid",
         # liblastlog2 defaults to enabled (part of util-linux's own
         # "build everything" default state) and hard-requires sqlite3,
         # which isn't in phase_cross_deps's chain -- confirmed real:
         # configure died outright with "liblastlog2 selected, but
         # required sqlite3 library not available". It replaces the
         # traditional flat-file /var/log/lastlog with a sqlite3-backed
         # one; login-tracking isn't a feature this profile needs, and
         # pam_lastlog2 is disabled by the same flag, so this doesn't
         # silently lose anything this profile's PAM stack (SABI.md
         # section 5) actually uses.
         "--disable-liblastlog2",
         # util-linux's own `--with-systemd` default ("check") auto-
         # detects libsystemd via a bare `pkg-config --exists` text check,
         # which succeeds against the CONTAINER's libsystemd.pc regardless
         # of whether the cross-compiler can actually see those headers --
         # it can't (a crosstool-ng cross-gcc has its own sysroot, not the
         # container's /usr/include). Confirmed real: configure reported
         # "checking for libsystemd... yes", then the actual build died
         # with "systemd/sd-journal.h: No such file or directory". Also
         # genuinely unavailable for a structural reason, not just this
         # header-visibility issue: libsystemd itself hasn't been cross-
         # built into {target}/usr yet at this point -- it's built LATER
         # in this same phase_systemd(), after util-linux. Journal-based
         # login records (login-utils/lslogins' only use of this) are an
         # optional nice-to-have, not a feature this profile depends on.
         "--without-systemd",
         # Same bug class as --without-systemd above: `--with-tinfo=auto`
         # detected the CONTAINER's tinfo.pc (confirmed present via
         # `pkg-config --exists tinfo`) and reported "checking for
         # tinfo... yes", but ncurses/tinfo isn't cross-built into
         # {target}/usr at all -- confirmed real: the actual link step for
         # hexdump failed with "cannot find -ltinfo". Unlike the earlier
         # --disable-all-programs lesson (silently dropped whole programs,
         # discovered only at boot), this is a single optional library
         # feature (hexdump's color-highlighted output) on one program,
         # not a program disappearing -- a much narrower, safe scope
         # decision, same as --disable-nls/--without-python above.
         # Update 2026-10-30: ncurses 6.5 (wide build, with tinfo) is now
         # cross-built by phase_iwd, but that phase runs after systemd, so
         # this option stays off.
         "--without-tinfo",
         "--without-python", "--disable-nls"], cwd=bd, env=cross_env)
    run(["make", "-j", nproc()], cwd=bd, env=cross_env)
    run(["make", "install"], cwd=bd, env=cross_env, sudo=(os.geteuid() != 0))
    _record_component_manifest(target, "util-linux", target, before_snapshot, pkg_version=ul_ver)
    log("util-linux (full program set + libmount/libblkid/libuuid) installed.",
        color=GREEN)

    # ── systemd ───────────────────────────────────────────────────────────────
    sd_url  = (f"https://github.com/systemd/systemd/archive/refs/tags/"
               f"v{systemd_ver}.tar.gz")
    tarball = os.path.join(src, f"systemd-{systemd_ver}.tar.gz")
    download(sd_url, tarball)
    bd = os.path.join(BUILD_TMP, "systemd")
    shutil.rmtree(bd, ignore_errors=True)
    extract(tarball, bd)
    meson_install(bd, prefix,
        extra_args=[
            # PAM was disabled here originally; flipped to enabled after a
            # real boot showed plasmalogin's greeter session failing PAM
            # auth with "PAM unable to dlopen(pam_systemd.so): ... No such
            # file or directory" -- systemd never built or installed its
            # own pam_systemd.so with PAM support off, even though
            # libpam0g-dev is already present in this image for kwallet-pam
            # (see Dockerfile.build). No new build dependency needed, just
            # this flag.
            "-Dpam=enabled",
            # Bug #25: ninja got to step 1752/2577 before failing on
            # test-bus-marshal.c.o with "dbus/dbus-arch-deps.h: No such
            # file or directory" -- a TEST binary (TEST_CODE=1, confirmed
            # in the actual compile invocation) pulling in the container's
            # own unprefixed /usr/include/dbus-1.0, /usr/include/glib-2.0,
            # and /usr/include/sysprof-6, used only to cross-validate
            # sd-bus's wire format against the real reference dbus library.
            # Same container-leak pattern as bug class #1, but chasing each
            # test's own leaked dependency one at a time would be a bad use
            # of time -- these ~1800 test binaries can't even run on this
            # host anyway (they're built with the cross compiler, nothing
            # here executes them), same reasoning already applied to
            # wayland-protocols's -Dtests=false earlier in this chain.
            # meson_options.txt's own 'tests' option is a combo
            # ['true','unsafe','false'], not a plain feature -- 'false' is
            # the real value, not 'disabled'.
            "-Dtests=false",
            # Separate option from 'tests' above (confirmed in
            # meson_options.txt: defaults to true independently) --
            # fuzz-unit-file/fuzz-manager-serialize/fuzz-execute-serialize
            # etc. failed to LINK ("undefined reference to
            # test_setup_logging", ninja step ~905/2576) because they pull
            # in test-tables.c-style helpers that 'tests=false' already
            # stripped out elsewhere. Same reasoning as 'tests=false':
            # these are oss-fuzz/libFuzzer harnesses, never meant to run
            # except under a fuzzing engine, cross-built but unexecutable
            # on this host regardless.
            "-Dfuzz-tests=false",
            "-Daudit=disabled",
            "-Dselinux=disabled",
            "-Dlibcryptsetup=disabled",
            "-Dlibcryptsetup-plugins=disabled",
            "-Dgcrypt=disabled",
            # OpenSSL defaulted to "auto" (no explicit flag existed for it
            # at all before this) and got auto-detected via the same
            # container-fallback path as every other "found via pkg-config,
            # unusable by the cross compiler" bug this session -- confirmed
            # real: "openssl/bio.h: No such file or directory" pulled in via
            # src/shared/tpm2-util.h -> crypto-util.h. Unlike acl/seccomp,
            # OpenSSL is a genuinely large library to cross-build correctly
            # (not a same-afternoon job); its sibling crypto backend
            # (gcrypt, immediately above) is already disabled, and TPM2
            # disk-unlock sealing (openssl's only consumer here) is an
            # optional feature this profile doesn't need -- disabling both
            # is the consistent call, not a shortcut.
            "-Dopenssl=disabled",
            "-Dtpm2=disabled",
            # Same container-leak pattern, gnutls this time (systemd's
            # alternative TLS backend to openssl, used by resolved's
            # DNS-over-TLS and journal-remote): "gnutls/gnutls.h: No such
            # file or directory" once the build got far enough (ninja
            # step 419/2576 on the smechos-rc4-minimal profile) to reach
            # it. Not in this chain either -- same call as openssl.
            # Update 2026-10-30: gnutls 3.8.6 is now cross-built by
            # phase_gnutls, but that phase runs after systemd, so this
            # stays disabled.
            "-Dgnutls=disabled",
            # Same pattern again: "pwquality.h: No such file or
            # directory" (ninja step 494/2576). Password-quality checking
            # for homed/useradd -- optional, not in this chain either.
            "-Dpwquality=disabled",
            # Same auto-detect-via-container pattern, next one: "archive.h:
            # No such file or directory" from src/shared/libarchive-util.c.
            # libarchive backs sysext/confext/portable-image extraction --
            # none of which this live/desktop profile uses -- and pulling
            # it in would reintroduce the exact xz/bzip2 dependency this
            # chain already deliberately dropped (libarchive needs at
            # least one real compression backend to be useful). Disabled
            # for the same reason as those.
            "-Dlibarchive=disabled",
            # Bug #21: "crypt.h: No such file or directory" from
            # src/shared/libcrypt-util.c. Not a link-time dependency --
            # it's dlopen()'d at runtime (dlopen_libcrypt(), same file) --
            # but meson still gates the #include behind HAVE_LIBCRYPT,
            # which it sets by probing for a real libcrypt/libxcrypt dev
            # package. Modern glibc dropped crypt()/libcrypt entirely (the
            # replacement is the separate libxcrypt project), and this
            # from-scratch cross glibc doesn't ship it either. Its only
            # callers are firstboot/sysusers initial-password hashing and
            # homed's password-quality checks -- optional profile features,
            # same call as openssl/tpm2/libarchive above, not a shortcut.
            "-Dlibcrypt=disabled",
            # Bug #24, same "found via the container's own pkg-config,
            # unusable by the cross compiler" pattern as bug class #1:
            # meson's `dependency('libpcre2-8', required: get_option(...))`
            # auto-detected the container's own unprefixed pcre2-8.pc and
            # reported HAVE_PCRE2=1, but the cross sysroot has no pcre2.h,
            # so the actual compile failed. Only consumers are journalctl's
            # `-g PATTERN` regex grep and unit-file condition matching
            # (src/core/load-fragment.c) -- a convenience feature, not
            # boot-critical, same call as openssl/tpm2/libarchive above.
            "-Dpcre2=disabled",
            "-Dp11kit=disabled",
            "-Dapparmor=disabled",
            "-Dmicrohttpd=disabled",
            "-Dlibcurl=disabled",
            "-Dlibidn2=disabled",
            "-Dqrencode=disabled",
            "-Dpolkit=disabled",
            "-Delfutils=disabled",
            # Same recurring pattern as the util-linux/kmod fixes earlier
            # this session: "xz" defaults to auto, meson's configure-time
            # pkg-config check found the CONTAINER's liblzma (not cross-
            # built, not under {target}), and the real compile then failed
            # outright on "lzma.h: No such file or directory" in
            # src/basic/compress.c. journal/coredump xz compression is
            # optional (zstd, already cross-built and left enabled by
            # default, covers the same need); not worth adding liblzma as
            # yet another new chain dependency for it.
            "-Dxz=disabled",
            # Same story as xz immediately above, just the next compression
            # backend systemd's src/basic/compress.c tries in turn once xz
            # was off -- "lz4.h: No such file or directory", lz4 not in
            # this chain either. zstd (kept enabled) already covers the
            # same need; pinning default-compression explicitly avoids any
            # "auto" ambiguity now that both alternatives are off.
            "-Dlz4=disabled",
            # Same story again -- src/basic/compress.c unconditionally
            # handles exactly five compression backends (confirmed by
            # reading the file directly: XZ, LZ4, ZSTD, ZLIB, BZIP2, each
            # gated behind its own #if HAVE_X around both the #include and
            # the function bodies), and bzip2 is the third one not in this
            # chain -- "bzlib.h: No such file or directory" once xz and
            # lz4 were both out of the way. zstd and zlib (both already
            # cross-built, both left enabled) are the only two backends
            # this chain actually needs.
            "-Dbzip2=disabled",
            "-Ddefault-compression=zstd",
            "-Dkmod=enabled",
            "-Dukify=disabled",
            "-Dbootloader=disabled",
            "-Ddns-over-tls=false",
            "-Ddefault-dnssec=no",
            "-Dfallback-hostname=smechos",
            "-Dmode=release",
        ],
        env=cross_env, build_dir=os.path.join(BUILD_TMP, "systemd-build"),
        pkg_name="systemd", pkg_version=systemd_ver,
        cross_file=_meson_cross_file(),
        # See meson_install()'s own docstring for why this is needed:
        # several of systemd's own test-/fuzz-prefixed executables skip
        # the build_by_default-setting template helper in their
        # subdirectory's meson.build, so they're attempted (and fail to
        # link against test-only helpers tests=false already stripped)
        # regardless of -Dtests=false/-Dfuzz-tests=false. None of this
        # project's real targets depend on them -- verify the real
        # binary that matters instead of trusting ninja's bare exit code.
        tolerate_build_failures="usr/lib/systemd/systemd")
    log(f"systemd {systemd_ver} installed.", color=GREEN)
    before_snapshot = _snapshot_tree(target)

    # Bug #26: all five host-container-copy blocks that used to live here
    # (liblz4, libkmod, libacl, libseccomp, libarchive) are now stale,
    # confirmed by reading each one against what's actually true in this
    # chain today, for two different reasons rather than one:
    #   - lz4 and libarchive are flatly disabled for this build now
    #     (-Dlz4=disabled or folded into -Ddefault-compression=zstd, and
    #     -Dlibarchive=disabled) -- not needed at all, let alone from the
    #     container.
    #   - kmod, acl, and seccomp are no longer container-provided at all --
    #     all three are cross-built from source earlier in phase_cross_deps
    #     now (bugs #13, #17, #18), landing at their correct target paths
    #     already. This code was still trying to copy a SECOND, wrong-ABI
    #     (container-glibc-linked) copy from
    #     /usr/lib/{MULTIARCH_TRIPLET}/*.so* into a *different* directory
    #     than where the real cross-built ones live -- redundant even when
    #     it worked, and now hard-failing outright because the container
    #     doesn't have these under that path at all. Confirmed real:
    #     "No liblz4.so* found in the build container" on a run that had
    #     already gotten through the entire rest of phase_systemd clean.
    #     Removed rather than patched -- there's nothing left for this
    #     block to correctly do.
    arch_libdir = os.path.join(target, "usr", "lib", MULTIARCH_TRIPLET)
    ensure(arch_libdir)

    # PAM module search path mismatch: this rootfs's actual PAM implementation
    # looks for modules in /usr/lib/security (confirmed by pam_cap.so and
    # pam_lastlog2.so already living there, installed by other packages) --
    # NOT the Debian-multiarch path (/usr/lib/x86_64-linux-gnu/security/)
    # systemd's own meson build defaults pam_systemd.so/pam_systemd_loadkey.so
    # into. Root-caused via a real boot: plasmalogin's greeter session failed
    # PAM auth with "PAM unable to dlopen(pam_systemd.so): ... No such file
    # or directory" even though the .so genuinely existed on disk, just at
    # the wrong path for what this PAM actually searches.
    pam_multiarch_dir = os.path.join(arch_libdir, "security")
    pam_legacy_dir = os.path.join(target, "usr", "lib", "security")
    ensure(pam_legacy_dir)
    for pam_mod in ("pam_systemd.so", "pam_systemd_loadkey.so"):
        src_path = os.path.join(pam_multiarch_dir, pam_mod)
        dst_path = os.path.join(pam_legacy_dir, pam_mod)
        if os.path.exists(src_path) and not os.path.lexists(dst_path):
            symlink(f"/usr/lib/{MULTIARCH_TRIPLET}/security/{pam_mod}", dst_path)
    log("pam_systemd.so linked into /usr/lib/security (where this PAM actually looks).",
        color=GREEN)

    # Base libpam-modules: never built from source or apt-get-installed
    # anywhere in this pipeline -- same gap as pam_systemd above, just for
    # the standard modules (pam_unix, pam_nologin, etc.) every PAM service
    # file on this system references. Root-caused via a real boot:
    # plasmalogin-greeter's PAM auth failed with "authenticate: Module is
    # unknown" for pam_nologin.so specifically, and a full audit of every
    # PAM config PLM ships (/usr/lib/pam.d/{plasmalogin,plasmalogin-
    # autologin,plasmalogin-greeter,systemd-user,systemd-run0}) showed none
    # of their non-optional (no "-" prefix) modules existed anywhere in the
    # target -- only pam_cap.so/pam_lastlog2.so (from other packages) and
    # now pam_systemd.so lived in /usr/lib/security at all. These come from
    # the host container's own libpam-modules/libpam-modules-bin packages
    # (confirmed present via `dpkg -L` on the container), same "host
    # runtime, documented" category as kmod/ldconfig/dbus-daemon: copied
    # whole rather than built, since this project doesn't differentiate on
    # base PAM module implementations. pam_selinux_permit.so is deliberately
    # excluded -- confirmed via a real `dpkg -L libpam-modules` on the
    # container that Debian doesn't ship it at all (it's a separate
    # Fedora/authselect-only module name; Debian's nearest equivalent,
    # pam_sepermit.so, isn't referenced by any of PLM's shipped configs).
    # pam_selinux.so is deliberately NOT in this list, unlike when this
    # comment was first written. It genuinely IS part of Debian's
    # libpam-modules and was required (non-optional) in plasmalogin-
    # autologin's session stack -- the reasoning at the time was that with
    # SELinux disabled at the kernel level, its is_selinux_enabled() check
    # makes it a safe no-op, it just needs to dlopen successfully. That
    # reasoning assumed this host-copy's whole premise: container glibc ==
    # target glibc, which RC4's cross-toolchain pivot ended. This copy's
    # source, /usr/lib/{MULTIARCH_TRIPLET}/security on the container, is
    # linked against the CONTAINER's own glibc -- a real dlopen() ABI
    # mismatch risk against this from-scratch target glibc now, the same
    # category of failure already hit with Mesa's intel_clc this session
    # (GLIBC_PRIVATE symbol versioning). Since linux-pam itself is now
    # cross-built from source (bug #22), every *other* module in this list
    # (pam_unix, pam_nologin, pam_env, pam_permit, pam_deny, pam_keyinit,
    # pam_loginuid, pam_namespace, pam_umask) already exists at dst_path by
    # the time this runs, so the `not os.path.lexists(dst_path)` guard
    # below already skips them -- pam_selinux.so was the one real gap,
    # since Linux-PAM upstream doesn't ship it at all (it's SELinux
    # userspace's own module). Correct fix isn't copying a wrong-ABI file;
    # it's not needing the module at all. See the _pam_make_optional call
    # in phase_plasma_configure for the other half of this fix -- not yet
    # verified via a real boot, same open-verification-gap category as the
    # rest of plasmalogin-autologin's PAM stack per SABI.md section 5.
    host_pam_multiarch_dir = f"/usr/lib/{MULTIARCH_TRIPLET}/security"
    base_pam_mods = ("pam_unix.so", "pam_nologin.so", "pam_env.so",
                      "pam_permit.so", "pam_deny.so", "pam_keyinit.so",
                      "pam_loginuid.so", "pam_namespace.so", "pam_umask.so")
    base_pam_copied = 0
    for pam_mod in base_pam_mods:
        src_path = os.path.join(host_pam_multiarch_dir, pam_mod)
        dst_path = os.path.join(pam_legacy_dir, pam_mod)
        if os.path.exists(src_path) and not os.path.lexists(dst_path):
            shutil.copy2(src_path, dst_path)
            shutil.copystat(src_path, dst_path)
            base_pam_copied += 1
    log(f"{base_pam_copied} base libpam-modules module(s) copied from host into "
        "/usr/lib/security.", color=GREEN)

    # /etc/security/*: same missing-base-config gap as nsswitch.conf (see
    # _bootstrap_glibc_runtime), just for the whole directory instead of
    # one file. Originally only pam_env.conf was copied here (confirmed
    # via "pam_env(plasmalogin-greeter:setcred): Unable to open env file"),
    # but a later boot -- once the account-phase fix above let autologin's
    # session actually try to open -- showed the real blocker was
    # "pam_namespace(plasmalogin-autologin:session): Error opening config
    # file /etc/security/namespace.conf" from "session required
    # pam_namespace.so" (a hard requirement, unlike optional/"-"-prefixed
    # lines), which aborted pam_open_session() entirely ("Cannot make/
    # remove an entry for the specified session" / "Session started
    # false"). Copying the whole directory wholesale rather than
    # cherry-picking namespace.conf too avoids a third round of "missing
    # /etc/security/X" discoveries for limits.conf/access.conf/time.conf/
    # etc, none of which this pipeline has any reason to differ from the
    # host's own defaults for.
    host_security_dir = "/etc/security"
    target_security_dir = os.path.join(target, "etc", "security")
    ensure(target_security_dir)
    security_copied = 0
    for root, dirs, files in os.walk(host_security_dir):
        rel = os.path.relpath(root, host_security_dir)
        dst_root = target_security_dir if rel == "." else os.path.join(target_security_dir, rel)
        ensure(dst_root)
        for name in files:
            src_path = os.path.join(root, name)
            dst_path = os.path.join(dst_root, name)
            if os.path.exists(dst_path) or os.path.islink(dst_path):
                continue
            shutil.copy2(src_path, dst_path)
            shutil.copystat(src_path, dst_path)
            security_copied += 1
    log(f"{security_copied} /etc/security file(s) copied from host.", color=GREEN)

    # Vendored host runtime libs systemd links against (liblz4/libkmod/
    # libacl/libseccomp/libarchive) -- their own small package, since they're
    # copied in after systemd's own meson_install() already closed out
    # systemd's manifest, same "kde-*-runtime" pattern used in phase_kde.
    _record_component_manifest(target, "systemd-runtime-libs", target, before_snapshot)

def phase_systemd_configure(target):
    """Configure baseline systemd state (graphical target, machine-id, hostname).

    Display-manager service enablement (SDDM/PLM) deliberately does NOT live
    here: this phase runs right after "systemd" in the phase list, before
    "kde" has built anything -- neither sddm nor plasmalogin exists on disk
    yet at this point in a fresh build, so an os.path.exists() check here was
    dead code on every from-scratch run. That logic lives in
    phase_plasma_configure instead, which runs after "kde".
    """
    log_phase("systemd-config", "Configure baseline systemd state")
    ensure(os.path.join(target, "etc", "systemd", "system"))

    # default.target → graphical.target
    default_link = os.path.join(target, "etc", "systemd", "system", "default.target")
    graphical    = "/lib/systemd/system/graphical.target"
    if not os.path.lexists(default_link):
        symlink(graphical, default_link)

    # Mask systemd-firstboot.service: this is the real root cause behind a
    # boot hang confirmed directly via `systemctl list-jobs` on a live test
    # -- of 16 queued jobs (graphical.target, sysinit.target, dbus.socket,
    # plasmalogin.service, all of it), every single one sat in "start
    # waiting" except systemd-firstboot.service itself, stuck in "start
    # running" forever. It's the standard first-boot setup wizard (machine
    # -id, hostname, locale, root password prompts) and it hangs waiting
    # for interactive TTY input that never arrives in this quiet/headless
    # live-boot environment -- with so much of the transaction ordered
    # behind it, one stuck unit silently blocks the entire boot. A live ISO
    # has no real "first boot" to configure (every boot IS one), so this
    # unit should never run here at all. This also retroactively explains
    # the "zero trace in a real boot log" mystery documented above for
    # every previous plasmalogin-adjacent standalone-unit attempt: nothing
    # ordered anywhere near sysinit.target could ever have run either,
    # regardless of how it was ordered, because the whole queue was jammed
    # behind firstboot the entire time.
    firstboot_mask = os.path.join(target, "etc", "systemd", "system", "systemd-firstboot.service")
    if not os.path.lexists(firstboot_mask):
        symlink("/dev/null", firstboot_mask)

    # Explicit GPU module load, independent of udev's own module auto-loading.
    # This systemd build compiles with -Dkmod=enabled (meson confirms
    # "Run-time dependency libkmod found"), but readelf shows no binary in the
    # final install actually links libkmod.so -- systemd 261's udev "kmod"
    # builtin apparently isn't wired the way older systemd versions were
    # (a stale libsystemd-shared-255.so left over from an earlier build DOES
    # link libkmod, 261 does not), so udev's own MODALIAS-triggered autoload
    # can't be trusted here. depmod (see phase_kernel) still populates a real
    # modules.dep/modules.alias, and standalone /usr/sbin/modprobe reads that
    # directly with zero dependency on systemd's own kmod linkage -- so call
    # it explicitly instead of relying on an auto-load path that may be inert.
    #
    # This is a drop-in on plasmalogin.service itself, NOT a standalone unit.
    # Three different standalone-unit strategies (DefaultDependencies=no +
    # Before=sysinit.target; the same with WantedBy=graphical.target +
    # Before=display-manager.service; both with output forced to console)
    # all passed `systemctl is-enabled`/`systemd-analyze verify` cleanly yet
    # produced zero trace in a real boot log across many boot-tested
    # rebuilds -- no Starting/Finished status line, not even a raw `echo
    # >/dev/console` from inside the unit's own ExecStart. Root cause never
    # isolated. plasmalogin.service is proven to run every single boot
    # (visible "Starting/Started Plasma Login Manager" every time), so
    # piggybacking on its own ExecStartPre via a drop-in sidesteps whatever
    # was silently dropping the standalone unit's job from the transaction.
    plasmalogin_dropin_dir = os.path.join(target, "etc", "systemd", "system",
                                           "plasmalogin.service.d")
    ensure(plasmalogin_dropin_dir)
    # Load only the DRM driver that matches the display hardware present
    # (udev autoload is unreliable in this image, so this is explicit). The
    # old code modprobed amdgpu, i915, nouveau, radeon, virtio_pci and
    # virtio_gpu on every boot; on a live USB that read tens of MB of unused
    # modules off the stick. Used by the live initrd and by plasmalogin.
    libexec_dir = os.path.join(target, "usr", "libexec")
    ensure(libexec_dir)
    with open(os.path.join(libexec_dir, "smechos-load-gpu"), "w") as f:
        f.write('#!/bin/sh\n# Load only the DRM driver that matches the display hardware present.\n# (udev autoload has proven unreliable in this image, so this is explicit, but\n# loading all six drivers on every boot read tens of MB of unused modules\n# off the boot medium.)\nfor d in /sys/bus/pci/devices/*; do\n    [ -r "$d/class" ] || continue\n    read -r class < "$d/class"\n    case "$class" in 0x03*) ;; *) continue ;; esac\n    read -r vendor < "$d/vendor"\n    case "$vendor" in\n        0x8086) modprobe i915 ;;\n        0x1002) modprobe amdgpu; modprobe radeon ;;\n        0x10de) modprobe nouveau ;;\n        0x1af4) modprobe virtio_pci; modprobe virtio_gpu ;;\n    esac\ndone\nexit 0\n')
    os.chmod(os.path.join(libexec_dir, "smechos-load-gpu"), 0o755)
    with open(os.path.join(plasmalogin_dropin_dir, "10-smechos-gpu-modules.conf"), "w") as f:
        f.write(textwrap.dedent("""            [Service]
            ExecStartPre=-/usr/libexec/smechos-load-gpu
            [Unit]
            After=plymouth-quit.service
        """))

    # machine-id placeholder
    mid = os.path.join(target, "etc", "machine-id")
    if not os.path.exists(mid):
        with open(mid, "w") as f:
            f.write("uninitialized\n")

    # hostname
    hn = os.path.join(target, "etc", "hostname")
    if not os.path.exists(hn):
        with open(hn, "w") as f:
            f.write("smechos\n")

    log("Baseline systemd config applied.", color=GREEN)

def phase_locale(target):
    """Generate a real en_US.UTF-8 locale and install it into the rootfs.

    /etc/locale.conf has always correctly said LANG=en_US.UTF-8 (see
    phase_write_etc), but that locale was never actually *compiled* --
    /usr/share/i18n (locale source data) and /usr/lib/locale (the compiled
    archive) didn't exist at all, so every Qt/KDE process fell back to the
    "C" locale (issue #5: "No UTF-8 locale generated"). glibc's setlocale()
    doesn't error loudly on this -- callers get "C" silently -- but Qt
    checks explicitly and logs "Qt depends on a UTF-8 locale, but has
    failed to switch to one." QML/Kirigami text rendering doesn't route
    through the affected codepath and looks fine either way, which is why
    this was easy to miss: KWin's own window-decoration text (drawn via
    classic QPainter, not QML) is the one place it visibly breaks, as
    tofu-box glyphs in every window titlebar.

    en_US.UTF-8 (not just C.UTF-8) specifically because C.UTF-8 has no X11
    Compose file in any distro, so it doesn't actually establish Compose
    file lookups don't fail -- see "couldn't find a Compose file for locale
    C.UTF-8" in the same issue's downstream symptom.

    Locale sources and localedef come from the RC4 toolchain's glibc 2.41
    (crosstool-NG), the X11 Compose data from the cross-built libX11.
    Verify with a real chroot, not an
    LD_LIBRARY_PATH-substituted container run: glibc's locale loader treats
    /usr/lib/locale/locale-archive as an absolute host path via a plain
    openat(), so without an actual chroot it silently resolves against the
    container's own root instead of target's, and looks broken when it
    isn't (or vice versa).
    """
    log_phase("locale", "Generate en_US.UTF-8 locale")
    # RC4: no Ubuntu packages. The RC4 toolchain's own glibc 2.41 (built by
    # crosstool-NG, the same glibc _bootstrap_glibc_runtime ships) provides
    # the locale sources (usr/share/i18n) and localedef; the X11 locale and
    # Compose data come from the cross-built libX11 (cross-deps). This used
    # to apt-get Ubuntu's locales + libx11-data and copy them out, a binary
    # package source and, in the cloud session, plain HTTP that is blocked.
    sysroot = f"{CROSS_TOOLCHAIN_PREFIX}/{CROSS_TRIPLET}/sysroot"
    i18n_src = os.path.join(sysroot, "usr", "share", "i18n")
    for need in (os.path.join(i18n_src, "locales", "en_US"),
                 os.path.join(i18n_src, "charmaps", "UTF-8.gz"),
                 os.path.join(sysroot, "usr", "bin", "localedef")):
        if not os.path.exists(need):
            err(f"locale: cross toolchain sysroot lacks {need}")
    x11_compose = os.path.join(target, "usr", "share", "X11", "locale", "en_US.UTF-8", "Compose")
    if not os.path.isfile(x11_compose):
        err("locale: no X11 Compose data for en_US.UTF-8 in the target -- run --phase "
            "cross-deps (libX11 installs usr/share/X11/locale)")

    # Locale sources, so the installed system can compile more locales.
    i18n_dst = os.path.join(target, "usr", "share", "i18n")
    shutil.rmtree(i18n_dst, ignore_errors=True)
    shutil.copytree(i18n_src, i18n_dst, symlinks=True)

    # glibc's user tools, all cross-built with it: locale/localedef (also
    # what Calamares' locale step needs), getent, iconv, ldd.
    for tool in ("locale", "localedef", "getent", "iconv", "ldd"):
        src_t = os.path.join(sysroot, "usr", "bin", tool)
        dst_t = os.path.join(target, "usr", "bin", tool)
        if os.path.isfile(src_t):
            ensure(os.path.dirname(dst_t))
            shutil.copy2(src_t, dst_t + ".new")
            os.chmod(dst_t + ".new", 0o755)
            os.replace(dst_t + ".new", dst_t)

    # Compile en_US.UTF-8 with the toolchain's localedef, run through the
    # sysroot's own dynamic linker (it is a target binary; same arch).
    # Always regenerated (about a second), so an archive left by the old
    # Ubuntu-package path on a long-lived root is replaced too.
    locale_dir = os.path.join(target, "usr", "lib", "locale")
    shutil.rmtree(locale_dir, ignore_errors=True)
    ensure(locale_dir)
    ld_so = os.path.join(sysroot, "lib64", "ld-linux-x86-64.so.2")
    libpath = ":".join(os.path.join(sysroot, d) for d in ("lib64", "lib", "usr/lib64", "usr/lib"))
    env = dict(os.environ, I18NPATH=i18n_src)
    run([ld_so, "--library-path", libpath, os.path.join(sysroot, "usr", "bin", "localedef"),
         f"--prefix={target}", "-i", "en_US", "-f", "UTF-8", "en_US.UTF-8"], env=env)
    if not os.path.isfile(os.path.join(locale_dir, "locale-archive")):
        err("locale: localedef produced no locale-archive")
    log("en_US.UTF-8 locale compiled with the cross toolchain's glibc 2.41 localedef.",
        color=GREEN)

def phase_python(target):
    """Cross-build CPython (PYTHON_VER) for the target, with the RC4 cross-toolchain.

    Why this exists: Calamares' stock job modules (mount, unpackfs, fstab,
    localecfg, grubcfg, bootloader, networkcfg, ...) are `interface: python`
    upstream, so a Calamares built with WITH_PYTHON=OFF shows its UI but
    cannot install anything. phase_calamares now builds with WITH_PYTHON=ON
    against the Python installed here.

    Cross-build shape: --build differs from --host so configure enters real
    cross mode; a same-major.minor build python (the container's python3.12)
    does the freezing/regen steps (--with-build-python); no target binary is
    ever run during the build. Only what Calamares' modules need is built
    (stdlib + whatever optional extension modules the target's installed
    -dev headers allow); ensurepip/pip are deliberately not installed.
    """
    log_phase("python", f"Cross-build CPython {PYTHON_VER} (cross: {CROSS_TRIPLET})")
    before_snapshot = _snapshot_tree(target)
    prefix = f"{target}/usr"
    env    = _cross_deps_env(target)
    mm     = PYTHON_VER.rsplit(".", 1)[0]           # "3.12"

    build_py = shutil.which(f"python{mm}")
    if not build_py:
        err(f"phase_python: no python{mm} in the build container (needed for "
            f"--with-build-python; must match PYTHON_VER's major.minor)")
    _bp_ver = subprocess.check_output(
        [build_py, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
        text=True).strip()
    if _bp_ver != mm:
        err(f"phase_python: build python is {_bp_ver}, need {mm}")

    tb = os.path.join(sources(target), os.path.basename(PYTHON_URL))
    download(PYTHON_URL, tb)
    bd = os.path.join(BUILD_TMP, "python-cross")
    shutil.rmtree(bd, ignore_errors=True)
    extract(tb, bd)

    # Answers for the checks configure cannot run when cross-compiling.
    site = os.path.join(BUILD_TMP, "python-cross.config.site")
    with open(site, "w") as f:
        f.write("ac_cv_file__dev_ptmx=yes\n"
                "ac_cv_file__dev_ptc=no\n"
                "ac_cv_buggy_getaddrinfo=no\n")
    env["CONFIG_SITE"] = site

    # The base rootfs carries leftover Debian libpython3.12 files (symlinks in
    # /usr/lib pointing into the multiarch dir, plus the multiarch copies).
    # The multiarch dir wins in ld.so.conf order, so a stale 3.12.x there would
    # shadow the one built here (same soname, mismatched stdlib). Remove them
    # and the half-populated /usr/lib/python{mm} before installing our own.
    for _stale in (glob.glob(f"{prefix}/lib/libpython3*") +
                   glob.glob(f"{prefix}/lib/x86_64-linux-gnu/libpython3*")):
        if os.path.islink(_stale) or os.path.isfile(_stale):
            os.remove(_stale)
        elif os.path.isdir(_stale):
            shutil.rmtree(_stale)
    shutil.rmtree(f"{prefix}/lib/python{mm}", ignore_errors=True)

    run(["./configure", "--prefix=/usr", "--libdir=/usr/lib",
         f"--host={CROSS_TRIPLET}", "--build=x86_64-pc-linux-gnu",
         f"--with-build-python={build_py}",
         "--enable-shared", "--without-ensurepip", "--with-system-expat",
         f"--with-openssl={prefix}"],
        cwd=bd, env=env)
    run(["make", f"-j{nproc()}"], cwd=bd, env=env)
    run(["make", "install", f"DESTDIR={target}"], cwd=bd, env=env)

    # Install trims: test suites, IDLE/Tk/turtle demos, 2to3 -- none of it is
    # used by the installer, and the live ISO is size-conscious.
    pyroot = f"{prefix}/lib/python{mm}"
    for _junk in ("test", "idlelib", "tkinter", "turtledemo", "lib2to3"):
        shutil.rmtree(os.path.join(pyroot, _junk), ignore_errors=True)
    for _t in glob.glob(f"{pyroot}/**/test", recursive=True) + \
              glob.glob(f"{pyroot}/**/tests", recursive=True):
        shutil.rmtree(_t, ignore_errors=True)
    for _so in glob.glob(f"{pyroot}/lib-dynload/_test*.so") + \
               glob.glob(f"{pyroot}/lib-dynload/xxlimited*.so"):
        os.remove(_so)

    # Hard-fail if the modules the job modules (subprocess/os/shutil/json/
    # gettext/re/...) really depend on were not built.
    _need = ("_posixsubprocess", "select", "_struct", "math", "_json",
             "_socket", "zlib", "binascii", "_datetime")
    _missing = [m for m in _need
                if not glob.glob(f"{pyroot}/lib-dynload/{m}.*.so")]
    if _missing:
        err(f"phase_python: required extension modules not built: {_missing}")

    # Smoke test: run the cross-built interpreter through the same explicit
    # loader/sysroot wrapper the Meson/CMake cross files use (never a bare
    # execve of a CROSS_TRIPLET binary), against the target's own stdlib.
    _tenv = dict(os.environ)
    _tenv["PYTHONHOME"] = prefix
    _tenv["LD_LIBRARY_PATH"] = f"{prefix}/lib"
    run([_cross_exe_wrapper(), f"{prefix}/bin/python{mm}", "-c",
         "import sys, os, re, json, gettext, shutil, subprocess, tempfile; "
         "print('cross-built python OK', sys.version)"],
        env=_tenv)

    _record_component_manifest(target, "python", target, before_snapshot,
                               pkg_version=PYTHON_VER)

def _install_dosfstools_from_container(target):
    """Copy mkfs.fat/fsck.fat/fatlabel (and the vfat/dos aliases) from the build
    container (the Dockerfile installs dosfstools). They link only against libc,
    and the target's glibc (2.41) is newer than the container's."""
    sbin = os.path.join(target, "usr", "sbin")
    ensure(sbin)
    got = 0
    for name in ("mkfs.fat", "fsck.fat", "fatlabel"):
        for d in ("/usr/sbin", "/sbin", "/usr/bin"):
            src = os.path.join(d, name)
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(sbin, name))
                got += 1
                break
        else:
            log(f"dosfstools: {name} not found in the container -- skipping", color=YELLOW)
    for alias, real in (("mkfs.vfat", "mkfs.fat"), ("mkdosfs", "mkfs.fat"),
                        ("fsck.vfat", "fsck.fat"), ("dosfsck", "fsck.fat"),
                        ("dosfslabel", "fatlabel")):
        link = os.path.join(sbin, alias)
        if os.path.lexists(link):
            os.remove(link)
        os.symlink(real, link)
    if not got:
        log("dosfstools: nothing installed -- Calamares cannot format the ESP", color=RED)
    else:
        log(f"dosfstools: {got} tool(s) installed from the container", color=GREEN)


def _install_kirigami_polyfill_stub(target):
    """Install a minimal org.kde.kirigami.private.polyfill QML module (see
    phase_calamares). It exports one trivial type: a qmldir with no types at
    all is not accepted as an installed module by Qt's import resolver."""
    d = os.path.join(target, "usr", "qml", "org", "kde", "kirigami", "private", "polyfill")
    ensure(d)
    with open(os.path.join(d, "qmldir"), "w") as f:
        f.write("module org.kde.kirigami.private.polyfill\n"
                "PolyfillStub 1.0 PolyfillStub.qml\n")
    with open(os.path.join(d, "PolyfillStub.qml"), "w") as f:
        f.write("import QtQuick\nQtObject {}\n")
    os.chmod(os.path.join(d, "qmldir"), 0o644)
    os.chmod(os.path.join(d, "PolyfillStub.qml"), 0o644)
    log("kirigami: polyfill stub module installed", color=GREEN)


TZDATA_VER = "2026f"


def _install_polkit_live_shim(target):
    """Build the live-session polkit shim and the KPMcore helper wrapper.

    Why: KPMcore's helper authorizes every D-Bus call with
    PolkitQt1::Authority::checkAuthorization() and then waits in a QEventLoop
    for the answer. polkit-qt delivers that answer through GLib's main loop,
    which needs a Qt built with GLib support; this image's Qt has none (no
    QEventDispatcherGlib in libQt6Core). The answer never arrives, the helper
    never replies, and Calamares' partition module waits forever ("Waiting
    for 1 module"). Found 2026-11-30 by decoding the D-Bus traffic: RunCommand
    goes out, the helper starts, no reply ever comes.

    The shim (config/polkit-live/polkit-live-shim.c) answers
    polkit_authority_check_authorization() itself, from a helper thread. The
    wrapper below preloads it ONLY when the kernel command line has boot=live
    -- the live installer session, where the live user already has
    passwordless root -- so installed systems keep real polkit.

    Proper fix: build Qt with -glib; then delete the shim and wrapper.
    Compiled with the container's gcc (glibc older than the target's 2.41)."""
    shim_src = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "config", "polkit-live", "polkit-live-shim.c")
    if not os.path.isfile(shim_src):
        log(f"polkit shim source missing: {shim_src}", color=RED)
        return
    libdir = os.path.join(target, "usr", "lib")
    ensure(libdir)
    shim_out = os.path.join(libdir, "libsmechos-polkit-live.so")
    run(["gcc", "-shared", "-fPIC", "-O2", "-Wall", "-o", shim_out, shim_src, "-ldl", "-lpthread"])
    run(["strip", shim_out])
    os.chmod(shim_out, 0o755)

    libexec = os.path.join(target, "usr", "libexec")
    ensure(libexec)
    wrapper = os.path.join(libexec, "kpmcore-helper-wrapper")
    with open(wrapper, "w") as f:
        f.write(r'''#!/bin/sh
# Live installer session only: preload the polkit shim (see
# config/polkit-live/polkit-live-shim.c for why). Installed systems (no
# boot=live) keep real polkit.
if grep -q 'boot=live' /proc/cmdline 2>/dev/null; then
    export LD_PRELOAD=/usr/lib/libsmechos-polkit-live.so
fi
exec /usr/lib/libexec/kpmcore_externalcommand "$@"
''')
    os.chmod(wrapper, 0o755)

    svc = os.path.join(target, "usr", "share", "dbus-1", "system-services",
                       "org.kde.kpmcore.helperinterface.service")
    if os.path.isfile(svc):
        with open(svc) as f:
            text = f.read()
        text = re.sub(r"(?m)^Exec=.*kpmcore_externalcommand.*$",
                      "Exec=/usr/libexec/kpmcore-helper-wrapper", text)
        with open(svc, "w") as f:
            f.write(text)
        log("kpmcore: helper D-Bus service now starts through the live polkit wrapper", color=GREEN)
    else:
        log(f"kpmcore helper service file not found: {svc}", color=YELLOW)


def _install_calamares_live_fixes(target):
    """Live-session installer fixes (2026-11-30, found by booting the ISO in QEMU).

    1. The shipped menu entry ran `sh -c "pkexec calamares"`. pkexec strips the
       environment, so Calamares exited without ever showing a window. Point the
       entry at the launcher script, which copies the live session's environment
       first (the same script the calamares=1 boot entry uses).
    2. polkit: let the live user run pkexec for the installer without a password.
    3. The KPMcore helper polkit shim (see _install_polkit_live_shim)."""
    desk = os.path.join(target, "usr", "share", "applications", "calamares.desktop")
    if os.path.isfile(desk):
        with open(desk) as f:
            text = f.read()
        text = re.sub(r'(?m)^Exec=.*$', "Exec=pkexec /usr/libexec/smechos-calamares-launch", text)
        with open(desk, "w") as f:
            f.write(text)
        log("calamares: menu entry now starts the installer through the launcher script", color=GREEN)
    else:
        log(f"calamares.desktop not found: {desk}", color=YELLOW)

    rules = os.path.join(target, "usr", "share", "polkit-1", "rules.d")
    ensure(rules)
    rf = os.path.join(rules, "49-smechos-live-installer.rules")
    with open(rf, "w") as f:
        f.write('// Live session: the live user may start the installer through pkexec\n'
                '// without a password.\n'
                'polkit.addRule(function(action, subject) {\n'
                '    if (subject.user == "smech" &&\n'
                '        (action.id.indexOf("com.github.calamares.") === 0 ||\n'
                '         action.id == "org.freedesktop.policykit.exec")) {\n'
                '        return polkit.Result.YES;\n'
                '    }\n'
                '});\n')
    os.chmod(rf, 0o644)
    _install_polkit_live_shim(target)


def _install_tzdata(target):
    """Install the IANA time zone database, compiled from source with zic.

    The image had no /usr/share/zoneinfo at all (and no /etc/localtime):
    Calamares' Location page reads zone.tab when it opens, got an empty list
    and dereferenced it -- the installer segfaulted on the step after
    Welcome. It also left KDE's date and time settings and timedatectl with no
    zones. Default zone is UTC; the installer sets the real one."""
    src = sources(target)
    tarball = os.path.join(src, f"tzdata{TZDATA_VER}.tar.gz")
    download(f"https://data.iana.org/time-zones/releases/tzdata{TZDATA_VER}.tar.gz", tarball)
    bd = os.path.join(BUILD_TMP, "tzdata")
    shutil.rmtree(bd, ignore_errors=True)
    ensure(bd)
    run(["tar", "-xzf", tarball, "-C", bd])
    zi = os.path.join(target, "usr", "share", "zoneinfo")
    shutil.rmtree(zi, ignore_errors=True)
    ensure(zi)
    names = ("africa", "antarctica", "asia", "australasia", "europe", "northamerica",
             "southamerica", "etcetera", "factory", "backward")
    files = [n for n in names if os.path.isfile(os.path.join(bd, n))]
    run(["zic", "-b", "fat", "-d", zi, "-L", "/dev/null"] + files, cwd=bd)
    for n in ("zone.tab", "zone1970.tab", "iso3166.tab", "leapseconds"):
        if os.path.isfile(os.path.join(bd, n)):
            shutil.copy2(os.path.join(bd, n), os.path.join(zi, n))
    etc = os.path.join(target, "etc")
    ensure(etc)
    lt = os.path.join(etc, "localtime")
    if os.path.lexists(lt):
        os.remove(lt)
    os.symlink("../usr/share/zoneinfo/Etc/UTC", lt)
    with open(os.path.join(etc, "timezone"), "w") as f:
        f.write("Etc/UTC\n")
    log(f"tzdata {TZDATA_VER} installed (default zone Etc/UTC)", color=GREEN)


def _install_installer_userland(target):
    """What Calamares needs inside the image, found 2026-11-30 by installing in QEMU.

    - rsync: unpackfs copies the unsquashed tree with it (exit 127 without).
    - shadow utilities: the users module runs `chroot <target> useradd/groupadd/
      usermod/chpasswd`; /etc/login.defs, /etc/default/useradd, PAM stacks for
      chpasswd/passwd, /etc/skel and /etc/sudoers.d must exist too.
    - groups: users.conf has `users` as must_exist; lp/network/storage/plugdev/
      autologin are the other groups it adds the new user to.
    - /etc/default and /etc/X11/xorg.conf.d: the keyboard module writes there.
    Every tool listed above is cross-built by its own phase; nothing is copied
    from the build container."""
    _require_cross_built_tools(target, [
        "usr/bin/rsync", "usr/bin/unsquashfs", "usr/sbin/mkfs.fat", "usr/sbin/fsck.fat",
        "usr/sbin/useradd", "usr/sbin/groupadd", "usr/sbin/groupmod", "usr/sbin/groupdel",
        "usr/sbin/usermod", "usr/sbin/userdel", "usr/sbin/chpasswd", "usr/bin/passwd",
        "usr/bin/gpasswd", "usr/bin/chage", "usr/bin/chsh", "usr/bin/chfn"])
    for b in ("passwd", "chfn", "chsh", "gpasswd", "chage"):
        p = os.path.join(target, "usr", "bin", b)
        if os.path.isfile(p):
            os.chmod(p, 0o4755)
    etc = os.path.join(target, "etc")
    for d in ("default", "X11/xorg.conf.d", "skel"):
        ensure(os.path.join(etc, d))
    sd = os.path.join(etc, "sudoers.d")
    ensure(sd)
    os.chmod(sd, 0o750)
    with open(os.path.join(etc, "login.defs"), "w") as f:
        f.write("# SmechOS: minimal login.defs for the shadow utilities\n"
                "MAIL_DIR /var/mail\nPASS_MAX_DAYS 99999\nPASS_MIN_DAYS 0\nPASS_WARN_AGE 7\n"
                "UID_MIN 1000\nUID_MAX 60000\nSYS_UID_MIN 100\nSYS_UID_MAX 999\n"
                "GID_MIN 1000\nGID_MAX 60000\nSYS_GID_MIN 100\nSYS_GID_MAX 999\n"
                "CREATE_HOME no\nUSERGROUPS_ENAB yes\nHOME_MODE 0700\nUMASK 022\nENCRYPT_METHOD SHA512\n")
    pam = ("auth     sufficient pam_rootok.so\nauth     required   pam_unix.so\n"
           "account  required   pam_permit.so\npassword required   pam_unix.so sha512 shadow\n"
           "session  required   pam_permit.so\n")
    for s in ("chpasswd", "passwd", "chgpasswd", "newusers", "chsh", "chfn"):
        with open(os.path.join(etc, "pam.d", s), "w") as f:
            f.write(pam)
    with open(os.path.join(etc, "skel", ".bashrc"), "w") as f:
        f.write("# ~/.bashrc: SmechOS default\n[ -z \"$PS1\" ] && return\nalias ls='ls --color=auto'\nPS1='\\u@\\h:\\w\\$ '\n")
    with open(os.path.join(etc, "skel", ".profile"), "w") as f:
        f.write("# ~/.profile: SmechOS default\n[ -n \"$BASH_VERSION\" ] && [ -f \"$HOME/.bashrc\" ] && . \"$HOME/.bashrc\"\n")
    grp = os.path.join(etc, "group")
    if os.path.isfile(grp):
        with open(grp) as f:
            have = {l.split(":")[0] for l in f if l.strip()}
        gsh = os.path.join(etc, "gshadow")
        for n, g in (("lp", 7), ("users", 100), ("network", 101), ("storage", 102),
                     ("plugdev", 103), ("autologin", 104), ("netdev", 105)):
            if n not in have:
                with open(grp, "a") as f:
                    f.write(f"{n}:x:{g}:\n")
                if os.path.isfile(gsh):
                    with open(gsh, "a") as f:
                        f.write(f"{n}:!::\n")
    # the stock users.conf names new installs "derp-<cpu>"; use the distro name
    uc = os.path.join(etc, "calamares", "modules", "users.conf")
    if os.path.isfile(uc):
        with open(uc) as f:
            text = f.read()
        with open(uc, "w") as f:
            f.write(re.sub(r'(?m)^(\s*template:\s*)"[^"]*"', r'\1"smechos"', text))
    # /var/run must be a symlink to /run. It was an empty directory, which
    # systemd reports as "tainted: var-run-bad" and which broke iwd: its D-Bus
    # library connects to /var/run/dbus/system_bus_socket, so iwd exited with
    # "Failed to initialize D-Bus" and restarted until its start limit.
    for sub, dest in (("var/run", "../run"), ("var/lock", "../run/lock")):
        p = os.path.join(target, sub)
        if os.path.isdir(p) and not os.path.islink(p):
            shutil.rmtree(p)
        if not os.path.lexists(p):
            ensure(os.path.dirname(p))
            os.symlink(dest, p)
    log("installer userland installed (cross-built rsync, unsquashfs, dosfstools and shadow utilities; nothing copied)",
        color=GREEN)


# --- FPE workstream A: cross-build what RC4 copied from the build container ----
# Every source below is checksum-pinned. Nothing here is copied from the build
# container; each tool is compiled by the SmechOS cross toolchain against the
# target's own libraries (zlib, xz, zstd, attr, acl, libkmod, PAM, libxcrypt).
RSYNC_VER = "3.4.1"
RSYNC_SHA256 = "2924bcb3a1ed8b551fc101f740b9f0fe0a202b115027647cf69850d65fd88c52"
SQUASHFS_TOOLS_VER = "4.6.1"
SQUASHFS_TOOLS_SHA256 = "9c4974e07c61547dae14af4ed1f358b7d04618ae194e54d6be72ee126f0d2f53"
DOSFSTOOLS_VER = "4.2"
DOSFSTOOLS_SHA256 = "64926eebf90092dca21b14259a5301b7b98e7b1943e8a201c7d726084809b527"
SHADOW_VER = "4.16.0"
SHADOW_SHA256 = "b78e3921a95d53282a38e90628880624736bf6235e36eea50c50835f59a3530b"
PCIUTILS_VER = "3.15.0"
PCIUTILS_SHA256 = "985cf8afa04e097fe47981feb134ecf4ec2ce8167e65b09e194a16880ebe7271"
HWDATA_VER = "0.390"
HWDATA_SHA256 = "f10684093d2a7780de8a96d3dd8a2dd544ed6136dd359197750c42bb08ce526f"
LIBUSB_VER = "1.0.27"
LIBUSB_SHA256 = "ffaa41d741a8a3bee244ac8e54a72ea05bf2879663c098c82fc5757853441575"
USBUTILS_VER = "020"
USBUTILS_SHA256 = "20287d68fcd9ebb50a05ba0645a4af7583bd8dfc7307215ba121e4bc6d057aa1"
WIRELESS_REGDB_VER = "2026.09.03"
WIRELESS_REGDB_SHA256 = "b22e0901227b820cd1c280abe681a15b773a5103a5e10dc442e94ebb34cbf58d"


def _fpe_env(target):
    """Cross environment for the FPE phases: the target's headers and libs."""
    env = _cross_deps_env(target)
    env["CPPFLAGS"] = f"-I{target}/usr/include"
    env["LDFLAGS"] = f"-L{target}/usr/lib -Wl,-rpath-link={target}/usr/lib"
    return env


def _fpe_tool(env, var):
    """The cross tool for a make variable (CC, AR, RANLIB, ...)."""
    return env.get(var) or f"{CROSS_TRIPLET}-{var.lower()}"


def _fpe_source(target, name, url, sha256, tarname=None):
    """Download, verify against the pinned SHA-256, and unpack one source tree."""
    tar = os.path.join(sources(target), tarname or os.path.basename(url))
    download(url, tar)
    _require_sha256(tar, sha256)
    sdir = os.path.join(BUILD_TMP, f"{name}-src")
    shutil.rmtree(sdir, ignore_errors=True)
    extract(tar, sdir)
    return sdir


def _fpe_finish(target, name, ver, before):
    for la in glob.glob(os.path.join(target, "usr", "lib", "*.la")):
        os.remove(la)
    _record_component_manifest(target, name, target, before, pkg_version=ver)
    log(f"{name} {ver} installed (cross-built from checksum-pinned source)", color=GREEN)


def phase_rsync(target):
    """Cross-build rsync. Calamares' unpackfs copies the unsquashed tree with
    `rsync -aHAXr`, so ACL and xattr support are required (the target's own
    libacl/libattr). Bundled popt and zlib keep the dependency list short."""
    log_phase("rsync", f"Cross-build rsync {RSYNC_VER}")
    before = _snapshot_tree(target)
    env = _fpe_env(target)
    sdir = _fpe_source(target, "rsync",
                       f"https://download.samba.org/pub/rsync/src/rsync-{RSYNC_VER}.tar.gz",
                       RSYNC_SHA256)
    run(["./configure", f"--host={CROSS_TRIPLET}", "--prefix=/usr", "--sysconfdir=/etc",
         "--localstatedir=/var", "--disable-md2man", "--disable-xxhash", "--disable-lz4",
         "--disable-zstd", "--disable-openssl", "--disable-locale",
         "--with-included-popt", "--with-included-zlib"], cwd=sdir, env=env)
    run(["make", f"-j{nproc()}"], cwd=sdir, env=env)
    run(["make", "install", f"DESTDIR={target}"], cwd=sdir, env=env)
    _fpe_finish(target, "rsync", RSYNC_VER, before)


def phase_squashfs_tools(target):
    """Cross-build squashfs-tools (unsquashfs, mksquashfs). Calamares' unpackfs
    needs unsquashfs; the live image is compressed with xz, so xz is mandatory.
    gzip and zstd are enabled because their libraries are already cross-built;
    lzo and lz4 are not, so they stay off."""
    log_phase("squashfs-tools", f"Cross-build squashfs-tools {SQUASHFS_TOOLS_VER}")
    before = _snapshot_tree(target)
    env = _fpe_env(target)
    sdir = _fpe_source(target, "squashfs-tools",
                       f"https://github.com/plougher/squashfs-tools/archive/refs/tags/{SQUASHFS_TOOLS_VER}.tar.gz",
                       SQUASHFS_TOOLS_SHA256, tarname=f"squashfs-tools-{SQUASHFS_TOOLS_VER}.tar.gz")
    mk = ["make", f"-j{nproc()}", "-C", os.path.join(sdir, "squashfs-tools"),
          f"CC={_fpe_tool(env, 'CC')}",
          "GZIP_SUPPORT=1", "XZ_SUPPORT=1", "ZSTD_SUPPORT=1", "LZO_SUPPORT=0", "LZ4_SUPPORT=0",
          "XATTR_SUPPORT=1", "COMP_DEFAULT=xz",
          f"EXTRA_CFLAGS=-I{target}/usr/include",
          f"EXTRA_LDFLAGS=-L{target}/usr/lib -Wl,-rpath-link={target}/usr/lib"]
    run(mk, cwd=sdir, env=env)
    run(mk + ["install", f"INSTALL_PREFIX={target}/usr"], cwd=sdir, env=env)
    _fpe_finish(target, "squashfs-tools", SQUASHFS_TOOLS_VER, before)


def phase_dosfstools(target):
    """Cross-build dosfstools (mkfs.fat, fsck.fat, fatlabel). The installer
    formats the EFI system partition with mkfs.fat."""
    log_phase("dosfstools", f"Cross-build dosfstools {DOSFSTOOLS_VER}")
    before = _snapshot_tree(target)
    env = _fpe_env(target)
    sdir = _fpe_source(target, "dosfstools",
                       f"https://github.com/dosfstools/dosfstools/releases/download/v{DOSFSTOOLS_VER}/dosfstools-{DOSFSTOOLS_VER}.tar.gz",
                       DOSFSTOOLS_SHA256)
    run(["./configure", f"--host={CROSS_TRIPLET}", "--prefix=/usr", "--sbindir=/usr/sbin",
         "--enable-compat-symlinks", "--without-udev"], cwd=sdir, env=env)
    run(["make", f"-j{nproc()}"], cwd=sdir, env=env)
    run(["make", "install", f"DESTDIR={target}"], cwd=sdir, env=env)
    _fpe_finish(target, "dosfstools", DOSFSTOOLS_VER, before)


def phase_shadow(target):
    """Cross-build the shadow utilities (useradd, groupadd, usermod, chpasswd,
    passwd, ...). Built WITHOUT SELinux and audit (SmechOS uses neither), which
    removes four libraries RC4 used to copy (libaudit, libselinux, libsemanage,
    libsepol); libbsd and libmd drop out too. PAM and libxcrypt are the
    target's own cross-built copies."""
    log_phase("shadow", f"Cross-build shadow {SHADOW_VER}")
    before = _snapshot_tree(target)
    env = _fpe_env(target)
    sdir = _fpe_source(target, "shadow",
                       f"https://github.com/shadow-maint/shadow/releases/download/{SHADOW_VER}/shadow-{SHADOW_VER}.tar.xz",
                       SHADOW_SHA256)
    run(["./configure", f"--host={CROSS_TRIPLET}", "--prefix=/usr", "--bindir=/usr/bin",
         "--sbindir=/usr/sbin", "--sysconfdir=/etc", "--disable-static", "--disable-man",
         "--with-libpam", "--without-selinux", "--without-audit", "--without-libbsd",
         "--without-acl", "--without-attr", "--without-tcb", "--without-su",
         "--without-nscd", "--without-sssd"], cwd=sdir, env=env)
    run(["make", f"-j{nproc()}"], cwd=sdir, env=env)
    run(["make", "install", f"DESTDIR={target}"], cwd=sdir, env=env)
    for b in ("passwd", "chfn", "chsh", "gpasswd", "chage", "newgrp"):
        p = os.path.join(target, "usr", "bin", b)
        if os.path.isfile(p):
            os.chmod(p, 0o4755)
    _fpe_finish(target, "shadow", SHADOW_VER, before)


def phase_hwdata(target):
    """Install hwdata's pci.ids, usb.ids and pnp.ids (data only, from the
    pinned upstream release). lspci and lsusb read them from /usr/share/hwdata."""
    log_phase("hwdata", f"Install hwdata {HWDATA_VER} (PCI/USB/PNP ID databases)")
    before = _snapshot_tree(target)
    sdir = _fpe_source(target, "hwdata",
                       f"https://github.com/vcrhonek/hwdata/archive/refs/tags/v{HWDATA_VER}.tar.gz",
                       HWDATA_SHA256, tarname=f"hwdata-{HWDATA_VER}.tar.gz")
    dst = os.path.join(target, "usr", "share", "hwdata")
    ensure(dst)
    for f in ("pci.ids", "usb.ids", "pnp.ids"):
        shutil.copy2(os.path.join(sdir, f), os.path.join(dst, f))
    _record_component_manifest(target, "hwdata", target, before, pkg_version=HWDATA_VER)
    log(f"hwdata {HWDATA_VER} installed", color=GREEN)


def phase_pciutils(target):
    """Cross-build pciutils (lspci, setpci). libkmod is the target's own, so
    `lspci -k` can show kernel modules; IDs come from hwdata."""
    log_phase("pciutils", f"Cross-build pciutils {PCIUTILS_VER}")
    before = _snapshot_tree(target)
    env = _fpe_env(target)
    sdir = _fpe_source(target, "pciutils",
                       f"https://mirrors.edge.kernel.org/pub/software/utils/pciutils/pciutils-{PCIUTILS_VER}.tar.gz",
                       PCIUTILS_SHA256)
    have_kmod = os.path.exists(os.path.join(target, "usr", "lib", "pkgconfig", "libkmod.pc")) or \
        os.path.exists(os.path.join(target, "usr", "lib", "libkmod.so"))
    args = [f"CC={_fpe_tool(env, 'CC')}", f"AR={CROSS_TRIPLET}-ar", f"RANLIB={CROSS_TRIPLET}-ranlib",
            "HOST=x86_64-linux", "PREFIX=/usr", "SBINDIR=/usr/bin", "SHARED=yes",
            "ZLIB=no", "DNS=no", f"LIBKMOD={'yes' if have_kmod else 'no'}", "HWDB=no",
            "IDSDIR=/usr/share/hwdata", "STRIP="]
    run(["make", f"-j{nproc()}"] + args, cwd=sdir, env=env)
    run(["make", "install", "install-lib", f"DESTDIR={target}"] + args, cwd=sdir, env=env)
    # the ID database comes from hwdata; drop pciutils' own pci.ids copy if it installed one
    for stale in glob.glob(os.path.join(target, "usr", "share", "hwdata", "pci.ids.gz")):
        os.remove(stale)
    _fpe_finish(target, "pciutils", PCIUTILS_VER, before)


def phase_libusb(target):
    """Cross-build libusb (needed by usbutils/lsusb)."""
    log_phase("libusb", f"Cross-build libusb {LIBUSB_VER}")
    before = _snapshot_tree(target)
    env = _fpe_env(target)
    sdir = _fpe_source(target, "libusb",
                       f"https://github.com/libusb/libusb/releases/download/v{LIBUSB_VER}/libusb-{LIBUSB_VER}.tar.bz2",
                       LIBUSB_SHA256)
    run(["./configure", f"--host={CROSS_TRIPLET}", "--prefix=/usr", "--libdir=/usr/lib",
         "--disable-static", "--disable-udev"], cwd=sdir, env=env)
    run(["make", f"-j{nproc()}"], cwd=sdir, env=env)
    run(["make", "install", f"DESTDIR={target}"], cwd=sdir, env=env)
    _fpe_finish(target, "libusb", LIBUSB_VER, before)


def phase_usbutils(target):
    """Cross-build usbutils (lsusb). IDs come from hwdata."""
    log_phase("usbutils", f"Cross-build usbutils {USBUTILS_VER}")
    _meson_cross_pkg(
        target, "usbutils", USBUTILS_VER,
        f"https://mirrors.edge.kernel.org/pub/linux/utils/usb/usbutils/usbutils-{USBUTILS_VER}.tar.xz",
        [])  # usbutils 020 has no meson options; it reads usb.ids from /usr/share/hwdata


def phase_wireless_regdb(target):
    """Install the wireless regulatory database (regulatory.db and its
    signature, as signed and published by the wireless-regdb maintainers).
    The kernel loads them from /usr/lib/firmware; without them cfg80211 falls
    back to the restrictive world domain and some channels stay unusable."""
    log_phase("wireless-regdb", f"Install wireless-regdb {WIRELESS_REGDB_VER}")
    before = _snapshot_tree(target)
    sdir = _fpe_source(target, "wireless-regdb",
                       f"https://mirrors.edge.kernel.org/pub/software/network/wireless-regdb/wireless-regdb-{WIRELESS_REGDB_VER}.tar.xz",
                       WIRELESS_REGDB_SHA256)
    dst = os.path.join(target, "usr", "lib", "firmware")
    ensure(dst)
    for f in ("regulatory.db", "regulatory.db.p7s"):
        shutil.copy2(os.path.join(sdir, f), os.path.join(dst, f))
    _record_component_manifest(target, "wireless-regdb", target, before, pkg_version=WIRELESS_REGDB_VER)
    log(f"wireless-regdb {WIRELESS_REGDB_VER} installed", color=GREEN)


def _require_cross_built_tools(target, rels):
    """The installer userland must be cross-built. If a tool is missing, say
    which phase produces it and stop; there is no fallback copy."""
    missing = [r for r in rels if not os.path.exists(os.path.join(target, r))]
    if missing:
        err("installer userland is missing cross-built tools: " + ", ".join(missing) +
            " (run the rsync, squashfs-tools, dosfstools and shadow phases first)")

SUDO_VER = "1.9.16p2"
GUDEV_VER = "238"
UPOWER_VER = "1.90.6"


def phase_sudo(target):
    """Cross-build classic sudo (PAM) with the SmechOS toolchain.

    The image shipped no sudo at all. Classic sudo (not sudo-rs) is the
    project's choice. It links the target's own PAM and OpenSSL; the cross
    configure needs sudo_cv_uid_t_len because it cannot run a test program.
    `make install` is told not to chown (we are not root in the build tree);
    the setuid bit and ownership are applied explicitly below."""
    log_phase("sudo", f"Cross-build sudo {SUDO_VER} (cross: {CROSS_TRIPLET})")
    before = _snapshot_tree(target)
    env = _cross_deps_env(target)
    env["CPPFLAGS"] = f"-I{target}/usr/include"
    env["LDFLAGS"] = f"-L{target}/usr/lib -Wl,-rpath-link={target}/usr/lib"
    env["sudo_cv_uid_t_len"] = "10"
    tar = os.path.join(sources(target), f"sudo-{SUDO_VER}.tar.gz")
    download(f"https://www.sudo.ws/dist/sudo-{SUDO_VER}.tar.gz", tar)
    sdir = os.path.join(BUILD_TMP, "sudo-src")
    shutil.rmtree(sdir, ignore_errors=True)
    extract(tar, sdir)
    run(["./configure", f"--host={CROSS_TRIPLET}", "--prefix=/usr", "--sysconfdir=/etc",
         "--libexecdir=/usr/libexec", "--with-pam", "--with-secure-path", "--with-env-editor",
         "--disable-nls", "--without-sendmail", "--with-rundir=/run/sudo",
         "--with-vardir=/var/lib/sudo", "--with-logging=syslog"], cwd=sdir, env=env)
    run(["make", f"-j{nproc()}"], cwd=sdir, env=env)
    run(["make", "install", f"DESTDIR={target}", "INSTALL_OWNER="], cwd=sdir, env=env)
    for la in glob.glob(os.path.join(target, "usr", "libexec", "sudo", "*.la")):
        os.remove(la)
    os.chmod(os.path.join(target, "usr", "bin", "sudo"), 0o4755)
    etc = os.path.join(target, "etc")
    ensure(os.path.join(etc, "sudoers.d"))
    os.chmod(os.path.join(etc, "sudoers.d"), 0o750)
    live_sudoers = os.path.join(etc, "sudoers.d", "90-live-smech")
    with open(live_sudoers, "w") as f:
        f.write("smech ALL=(ALL) NOPASSWD: ALL\n")
    os.chmod(live_sudoers, 0o440)
    with open(os.path.join(etc, "sudoers"), "w") as f:
        f.write('# SmechOS sudoers. Edit with visudo.\n'
                'Defaults secure_path="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"\n'
                'root ALL=(ALL:ALL) ALL\n%wheel ALL=(ALL:ALL) ALL\n@includedir /etc/sudoers.d\n')
    os.chmod(os.path.join(etc, "sudoers"), 0o440)
    ensure(os.path.join(etc, "pam.d"))
    with open(os.path.join(etc, "pam.d", "sudo"), "w") as f:
        f.write("#%PAM-1.0\nauth     required pam_unix.so\naccount  required pam_unix.so\n"
                "password required pam_unix.so sha512 shadow\nsession  required pam_limits.so\n"
                "session  required pam_unix.so\n")
    _record_component_manifest(target, "sudo", target, before, pkg_version=SUDO_VER)
    log(f"sudo {SUDO_VER} installed (setuid, wheel group allowed)", color=GREEN)


def _meson_cross_pkg(target, name, ver, url, args, tarname=None):
    """Cross-build one small meson package into {target}/usr with the SmechOS
    meson cross file, resolving dependencies only against the target tree."""
    before = _snapshot_tree(target)
    env = _cross_deps_env(target)
    env["PKG_CONFIG_SYSROOT_DIR"] = target
    tar = os.path.join(sources(target), tarname or os.path.basename(url))
    download(url, tar)
    sdir = os.path.join(BUILD_TMP, f"{name}-src")
    shutil.rmtree(sdir, ignore_errors=True)
    extract(tar, sdir)
    run(["meson", "setup", "build", "--cross-file", _meson_cross_file(), "--prefix=/usr",
         "--libdir=lib", "--buildtype=release", *args], cwd=sdir, env=env)
    run(["ninja", "-C", "build"], cwd=sdir, env=env)
    denv = dict(env)
    denv["DESTDIR"] = target
    run(["ninja", "-C", "build", "install"], cwd=sdir, env=denv)
    # meson prefixes some data paths with the pkg-config sysroot; fold them back
    stray = os.path.join(target, target.lstrip("/"))
    if os.path.isdir(stray):
        for dp, _dn, fns in os.walk(stray):
            for fn in fns:
                src_f = os.path.join(dp, fn)
                dst_f = os.path.join(target, os.path.relpath(src_f, stray))
                ensure(os.path.dirname(dst_f))
                shutil.move(src_f, dst_f)
        shutil.rmtree(os.path.join(target, target.lstrip("/").split("/")[0]), ignore_errors=True)
    for la in glob.glob(os.path.join(target, "usr", "lib", "*.la")):
        os.remove(la)
    _record_component_manifest(target, name, target, before, pkg_version=ver)
    log(f"{name} {ver} installed", color=GREEN)


def phase_upower(target):
    """libgudev + UPower. PowerDevil (KDE power management) asks UPower for
    battery and power state; without it the log shows 'The name
    org.freedesktop.UPower was not provided by any .service files' and
    Plasma's power menu is incomplete. UPower needs libgudev, which was
    missing from the target too."""
    log_phase("upower", f"Cross-build libgudev {GUDEV_VER} and UPower {UPOWER_VER} (cross: {CROSS_TRIPLET})")
    _meson_cross_pkg(target, "libgudev", GUDEV_VER,
                     f"https://download.gnome.org/sources/libgudev/{GUDEV_VER}/libgudev-{GUDEV_VER}.tar.xz",
                     ["-Dintrospection=disabled", "-Dgtk_doc=false", "-Dtests=disabled", "-Dvapi=disabled"])
    _meson_cross_pkg(target, "upower", UPOWER_VER,
                     f"https://gitlab.freedesktop.org/upower/upower/-/archive/v{UPOWER_VER}/upower-v{UPOWER_VER}.tar.gz",
                     ["--sysconfdir=/etc", "--localstatedir=/var", "-Dintrospection=disabled",
                      "-Dgtk-doc=false", "-Dman=false", "-Dpolkit=disabled", "-Dos_backend=linux",
                      "-Dsystemdsystemunitdir=/usr/lib/systemd/system",
                      "-Dudevrulesdir=/usr/lib/udev/rules.d"],
                     tarname=f"upower-{UPOWER_VER}.tar.gz")
    ensure(os.path.join(target, "var", "lib", "upower"))
    # Remove the old live-image override when rebuilding an existing target.
    override = os.path.join(target, "etc", "systemd", "system",
                            "upower.service.d", "10-smechos.conf")
    if os.path.isfile(override):
        os.remove(override)

XDG_DESKTOP_PORTAL_VER = "1.22.1"


def phase_xdg_desktop_portal(target):
    """Build the generic portal frontend used by KDE applications."""
    log_phase("xdg-desktop-portal",
              f"Cross-build xdg-desktop-portal {XDG_DESKTOP_PORTAL_VER}")
    _meson_cross_pkg(
        target,
        "xdg-desktop-portal",
        XDG_DESKTOP_PORTAL_VER,
        f"https://github.com/flatpak/xdg-desktop-portal/archive/refs/tags/{XDG_DESKTOP_PORTAL_VER}.tar.gz",
        ["-Dtests=disabled", "-Ddocumentation=disabled",
         "-Dman-pages=disabled", "-Dflatpak-interfaces=disabled",
         "-Dgeoclue=disabled", "-Dgudev=disabled", "-Dsystemd=enabled",
         "-Dsandboxed-image-validation=disabled",
         "-Dsandboxed-sound-validation=disabled"],
        tarname=f"xdg-desktop-portal-{XDG_DESKTOP_PORTAL_VER}.tar.gz")


def phase_calamares(target):
    """Build Calamares graphical installer and its deps (yaml-cpp, kpmcore)."""
    log_phase("calamares", f"Build Calamares {CALAMARES_VER} graphical installer (cross: {CROSS_TRIPLET})")
    src    = sources(target)
    env    = _qt6_cross_env(target)
    prefix = f"{target}/usr"

    # libparted -- Calamares' welcome module (partman_devices.c) does a
    # plain find_package(LIBPARTED) and, once found, hard #includes
    # <parted/parted.h> (no WITHOUT_LIBPARTED fallback once the library is
    # detected). kpmcore (KDE Partition Manager, built below) links against
    # it too. The runtime .so already made it into target from an earlier
    # phase; only the header dir + .pc never did (same restrictive-
    # PKG_CONFIG_LIBDIR-style gap as every other libcurl/libyaml/sqlite3 fix
    # this profile has needed).
    _parted_hdr = os.path.join(target, "usr", "include", "parted")
    if not os.path.isdir(_parted_hdr):
        shutil.copytree("/usr/include/parted", _parted_hdr)
    for _pc_name in ("libparted.pc", "libparted-fs-resize.pc"):
        _dst_pc = os.path.join(prefix, "lib", "pkgconfig", _pc_name)
        if not os.path.isfile(_dst_pc):
            shutil.copy2(f"/usr/lib/{MULTIARCH_TRIPLET}/pkgconfig/{_pc_name}", _dst_pc)
    log("Copied libparted header + .pc into target rootfs", color=GREEN)

    # yaml-cpp 0.8.0
    yaml_ver = "0.8.0"
    yaml_url = f"https://github.com/jbeder/yaml-cpp/archive/refs/tags/{yaml_ver}.tar.gz"
    tarball  = os.path.join(src, f"yaml-cpp-{yaml_ver}.tar.gz")
    download(yaml_url, tarball)
    bd = os.path.join(BUILD_TMP, "yaml-cpp")
    shutil.rmtree(bd, ignore_errors=True)
    extract(tarball, bd)
    cmake_install(bd, prefix,
        extra_args=["-DYAML_BUILD_SHARED_LIBS=ON", "-DYAML_CPP_BUILD_TESTS=OFF",
                    f"-DCMAKE_PREFIX_PATH={prefix}"],
        env=env, build_dir=os.path.join(BUILD_TMP, "yaml-cpp-build"),
        pkg_name="yaml-cpp", pkg_version=yaml_ver, cross=True)

    # extra-cmake-modules (ECM) — needed by kpmcore + calamares
    # (already built once in phase_kde too; rebuilt here since this phase
    # can run standalone. Uses KF6_URL rather than a second hardcoded
    # frameworks path -- that was stale at the old "6.27" bleeding-edge
    # line and would 404 against the LTS-pinned 6.24 line.)
    ecm_ver = KF6_VER
    ecm_url = f"{KF6_URL}/extra-cmake-modules-{ecm_ver}.tar.xz"
    tarball = os.path.join(src, f"extra-cmake-modules-{ecm_ver}.tar.xz")
    download(ecm_url, tarball)
    bd = os.path.join(BUILD_TMP, "ecm")
    shutil.rmtree(bd, ignore_errors=True)
    extract(tarball, bd)
    cmake_install(bd, prefix,
        extra_args=[f"-DCMAKE_PREFIX_PATH={prefix}", "-DBUILD_TESTING=OFF"],
        env=env, build_dir=os.path.join(BUILD_TMP, "ecm-build"),
        pkg_name="extra-cmake-modules", pkg_version=ecm_ver, cross=True)

    # kpmcore 24.08.3 (KDE Partition Manager library)
    kpm_ver = "24.08.3"
    kpm_url = (f"https://download.kde.org/stable/release-service/{kpm_ver}"
               f"/src/kpmcore-{kpm_ver}.tar.xz")
    tarball = os.path.join(src, f"kpmcore-{kpm_ver}.tar.xz")
    download(kpm_url, tarball)
    bd = os.path.join(BUILD_TMP, "kpmcore")
    shutil.rmtree(bd, ignore_errors=True)
    extract(tarball, bd)
    cmake_install(bd, prefix,
        extra_args=[f"-DCMAKE_PREFIX_PATH={prefix}", "-DBUILD_TESTING=OFF"],
        env=env, build_dir=os.path.join(BUILD_TMP, "kpmcore-build"),
        pkg_name="kpmcore", pkg_version=kpm_ver, cross=True)

    # Calamares -- built from the Smech-Labs fork (smechos-main, based on
    # upstream v3.3.14, the newest release) instead of the upstream release tarball, so
    # SmechOS-specific job modules/frontends land here once added.
    bd = os.path.join(BUILD_TMP, "calamares")
    if os.path.isdir(os.path.join(bd, ".git")):
        run(["git", "fetch", "origin", CALAMARES_GIT_REF], cwd=bd)
        run(["git", "checkout", CALAMARES_GIT_REF], cwd=bd)
        run(["git", "reset", "--hard", f"origin/{CALAMARES_GIT_REF}"], cwd=bd)
    else:
        shutil.rmtree(bd, ignore_errors=True)
        run(["git", "clone", "--branch", CALAMARES_GIT_REF, "--depth", "1",
             CALAMARES_GIT_URL, bd])
    cmake_install(bd, prefix,
        extra_args=[f"-DCMAKE_PREFIX_PATH={prefix}",
                    # WITH_PYTHON=ON against the target-arch CPython that
                    # phase_python cross-builds into {target}/usr. An earlier
                    # version of this phase had WITH_PYTHON=OFF, because with
                    # no target Python CMake picked up the HOST container's
                    # /usr/include/python3.12, whose pyconfig.h can't find its
                    # multiarch stub under this cross toolchain (breaking
                    # python/Api.cpp + PythonJob.cpp, so libcalamares.so never
                    # linked). That "fix" was wrong in a second way: the stock
                    # mount/unpackfs/fstab/localecfg/... job modules ARE
                    # `interface: python` upstream, so the installer UI
                    # started but could not actually install anything.
                    # Python_EXECUTABLE stays the host interpreter (only used
                    # by build-time helper scripts); headers/library are the
                    # target's. pybind11 is bundled, so no Boost.Python.
                    "-DWITH_PYTHON=ON", "-DWITH_PYBIND11=ON",
                    f"-DPython_EXECUTABLE={shutil.which('python3.12') or '/usr/bin/python3'}",
                    f"-DPython_INCLUDE_DIR={prefix}/include/python{PYTHON_VER.rsplit('.', 1)[0]}",
                    f"-DPython_LIBRARY={prefix}/lib/libpython{PYTHON_VER.rsplit('.', 1)[0]}.so",
                    "-DWITH_QT6=ON",
                    "-DBUILD_TESTING=OFF", "-DINSTALL_CONFIG=ON"],
        env=env, build_dir=os.path.join(BUILD_TMP, "calamares-build"),
        pkg_name="calamares", pkg_version=CALAMARES_VER, cross=True)

    # Calamares settings.conf
    cal_etc = os.path.join(target, "etc", "calamares")
    ensure(cal_etc)
    with open(os.path.join(cal_etc, "settings.conf"), "w") as f:
        f.write(textwrap.dedent("""\
            modules-search: [ local, /usr/lib/calamares/modules ]
            instances:
              - id: kernel
                module: shellprocess
                config: shellprocess_kernel.conf
              - id: bootloader
                module: shellprocess
                config: shellprocess_bootloader.conf
              - id: livecleanup
                module: shellprocess
                config: shellprocess_livecleanup.conf
              - id: autologin
                module: shellprocess
                config: shellprocess_autologin.conf
              - id: finalize
                module: shellprocess
                config: shellprocess_finalize.conf
            sequence:
              - show:
                - welcome
                - locale
                - keyboard
                - partition
                - users
                - summary
              - exec:
                - partition
                - mount
                - unpackfs
                - machineid
                - fstab
                - locale
                - keyboard
                - localecfg
                - shellprocess@livecleanup
                - users
                - shellprocess@autologin
                - networkcfg
                - shellprocess@kernel
                - shellprocess@bootloader
                - shellprocess@finalize
                - umount
              - show:
                - finished
            branding: smechos
            prompt-install: true
            dont-chroot: false
        """))

    # Per-module Calamares configuration.
    #
    # settings.conf's `sequence:` names 15 modules, but building Calamares
    # itself installs none of their .conf files: CMakeAddModuleSubdirectory's
    # config-file install() only fires for the *module.desc* (job-module)
    # branch, gated on -DINSTALL_CONFIG, and even then it installs to
    # /usr/share/calamares/modules -- for CMakeLists.txt (C++/Qt-plugin)
    # modules, which is what welcome/locale/keyboard/partition/users/summary
    # are, the glob'd .conf is synced only into the *build directory* (for
    # `calamares -d`), never installed anywhere at all. Every real distro's
    # Calamares packaging supplies its own /etc/calamares/modules/*.conf --
    # upstream's tarball is not meant to be usable un-configured. Without
    # these, the ModuleManager fails to instantiate the modules named in
    # `sequence:` and Calamares does not present a working UI when launched.
    #
    # Copied from the still-on-disk extracted source (`bd`) rather than
    # hand-written, since these are exactly the same stock per-module
    # defaults every Calamares-based distro ships unless it has a reason to
    # deviate -- verified sane for SmechOS specifically: users.conf's
    # `sudoersGroup: wheel` matches the "wheel" (not Debian's "sudo") group
    # SmechOS's own rootfs already uses; bootloader.conf's grubInstall/
    # grubMkconfig/grubCfg defaults match our self-built GRUB 2.12 at
    # /boot/grub/grub.cfg; efi.mountPoint "/boot/efi" matches our grub-efi
    # build. summary/localecfg/networkcfg ship no .conf upstream either --
    # they're genuinely configless, not another instance of this gap.
    modules_etc = os.path.join(cal_etc, "modules")
    ensure(modules_etc)
    for mod in ("welcome", "locale", "keyboard", "partition", "users", "mount",
                "unpackfs", "machineid", "fstab", "grubcfg", "bootloader", "umount",
                "finished"):
        src_conf = os.path.join(bd, "src", "modules", mod, f"{mod}.conf")
        if os.path.isfile(src_conf):
            shutil.copy2(src_conf, os.path.join(modules_etc, f"{mod}.conf"))
        else:
            log(f"No stock {mod}.conf found in Calamares source — skipping", color=YELLOW)

    # unpackfs.conf's stock content is a dummy example (copies CHANGES and a
    # slideshow dir) -- point it at what phase_live_iso() actually produces:
    # a single squashfs holding the whole target rootfs, unsquashed to /.
    # Source path matches the live-initramfs init script (phase_live_initramfs),
    # which now bind-persists /mnt/cdrom into the switched-to root at the
    # same path specifically so this is still readable once the live desktop
    # session (and thus Calamares) is running.
    with open(os.path.join(modules_etc, "unpackfs.conf"), "w") as f:
        f.write(textwrap.dedent("""\
            ---
            unpack:
                -   source: "/mnt/cdrom/live/filesystem.squashfs"
                    sourcefs: "squashfs"
                    destination: ""
        """))

    # ---- RC4 installer fixes (2026-11-29; found by booting the ISO in QEMU) ----
    #
    # (a) welcome.conf: the stock file copied above enables Calamares' sample
    #     debug checks ("false", "slow-true", "snark") and the internet/power
    #     checks. None belong in a release; keep only what the installer needs.
    with open(os.path.join(modules_etc, "welcome.conf"), "w") as f:
        f.write(textwrap.dedent("""\
            ---
            showSupportUrl:         true
            showKnownIssuesUrl:     true
            showReleaseNotesUrl:    false
            showDonateUrl:          https://kde.org/community/donations/
            requirements:
                requiredStorage:    5.5
                requiredRam:        1.0
                internetCheckUrl:   http://example.com
                check:
                    - storage
                    - ram
                    - root
                    - screen
                required:
                    - ram
            geoip:
                style:    "none"
                url:      "https://geoip.kde.org/v1/ubiquity"
                selector: "CountryCode"
        """))
    # (b) locale.conf: no geoip lookup (the live image has no CA bundle; the
    #     request fails with an SSL handshake error and only adds delay).
    _loc_conf = os.path.join(modules_etc, "locale.conf")
    if os.path.isfile(_loc_conf):
        with open(_loc_conf) as f:
            _t = f.read()
        _t = re.sub(r'(?m)^(\s*style:\s*)"json"', r'\1"none"', _t)
        with open(_loc_conf, "w") as f:
            f.write(_t)
    # (c) The image ships neither grub-mkconfig's 10_linux/00_header scripts
    #     nor /etc/default/grub, no initramfs tooling, and no /boot at all (the
    #     kernel only exists on the ISO), so Calamares' grubcfg + bootloader
    #     modules cannot produce a bootable system. Replace them with two
    #     explicit steps: copy the kernel from the live medium (not chrooted),
    #     then grub-install + write grub.cfg inside the target. No initramfs is
    #     needed: the kernel has ext4/nvme/ahci built in and resolves
    #     root=PARTUUID= itself.
    with open(os.path.join(modules_etc, "shellprocess_kernel.conf"), "w") as f:
        f.write('---\ndontChroot: true\ntimeout: 300\nscript:\n'
                '  - "/usr/libexec/smechos-install-kernel ${ROOT}"\n')
    with open(os.path.join(modules_etc, "shellprocess_bootloader.conf"), "w") as f:
        f.write('---\ndontChroot: false\ntimeout: 600\nscript:\n'
                '  - "/usr/libexec/smechos-install-bootloader"\n')
    with open(os.path.join(modules_etc, "shellprocess_livecleanup.conf"), "w") as f:
        f.write('---\ndontChroot: false\ntimeout: 120\nscript:\n'
                '  - "/usr/libexec/smechos-live-cleanup"\n')
    with open(os.path.join(modules_etc, "shellprocess_autologin.conf"), "w") as f:
        f.write('---\ndontChroot: false\ntimeout: 60\nscript:\n'
                '  - "/usr/libexec/smechos-set-autologin"\n')
    with open(os.path.join(modules_etc, "shellprocess_finalize.conf"), "w") as f:
        f.write('---\ndontChroot: false\ntimeout: 120\nscript:\n'
                '  - "/usr/libexec/smechos-remove-installer"\n')
    _libexec = os.path.join(target, "usr", "libexec")
    ensure(_libexec)
    with open(os.path.join(_libexec, "smechos-remove-installer"), "w") as f:
        f.write(r'''#!/bin/sh
# Last Calamares step (runs chrooted in the target, after the bootloader step).
# The installed system is a copy of the live image, which contains the
# installer and its glue. A finished install should not carry them.
rm -rf /usr/share/calamares /usr/lib/calamares /etc/calamares
rm -f /usr/bin/calamares /usr/share/applications/calamares.desktop \
      /usr/share/polkit-1/actions/*calamares*.policy
rm -f /usr/libexec/smechos-calamares-launch \
      /etc/systemd/system/smechos-calamares.service \
      /etc/systemd/system/graphical.target.wants/smechos-calamares.service
rm -f /usr/libexec/smechos-install-kernel /usr/libexec/smechos-install-bootloader \
      /usr/libexec/smechos-live-cleanup /usr/libexec/smechos-set-autologin
rm -f "$0"
exit 0
''')
    os.chmod(os.path.join(_libexec, "smechos-remove-installer"), 0o755)
    with open(os.path.join(_libexec, "smechos-live-cleanup"), "w") as f:
        f.write(r'''#!/bin/sh
# Calamares step (runs chrooted in the target, before the users module).
# The squashfs the system is copied from contains the live session's user
# ("smech", uid 1000), its home, and live-only privileges. None of that should
# end up on an installed system, and removing it first lets the installer
# create any account name, including "smech".
if grep -q '^smech:' /etc/passwd; then
    /usr/sbin/userdel -r smech >/dev/null 2>&1 || /usr/sbin/userdel smech >/dev/null 2>&1
fi
rm -rf /home/smech /var/mail/smech /var/spool/mail/smech
# live-only polkit rule: lets the live user run pkexec without a password
rm -f /etc/polkit-1/rules.d/49-smechos-live-installer.rules \
      /usr/share/polkit-1/rules.d/49-smechos-live-installer.rules
rm -f /etc/sudoers.d/*smech* 2>/dev/null
# the live autologin points at the user that was just removed; the autologin
# step recreates it for the new user
rm -f /etc/plasmalogin.conf
exit 0
''')
    os.chmod(os.path.join(_libexec, "smechos-live-cleanup"), 0o755)
    with open(os.path.join(_libexec, "smechos-set-autologin"), "w") as f:
        f.write(r'''#!/bin/sh
# Calamares step (runs chrooted in the target, after the users module).
# Point the display manager's autologin at the first regular account.
U=$(awk -F: '$3 >= 1000 && $3 < 60000 && $1 != "nobody" { print $1; exit }' /etc/passwd)
[ -n "$U" ] || exit 0
printf '[Autologin]\nUser=%s\nSession=plasma\nRelogin=false\n' "$U" > /etc/plasmalogin.conf
exit 0
''')
    os.chmod(os.path.join(_libexec, "smechos-set-autologin"), 0o755)
    with open(os.path.join(_libexec, "smechos-install-kernel"), "w") as f:
        f.write(r'''#!/bin/sh
# Runs on the live system (not chrooted): put the kernel into the target's /boot.
ROOT="$1"
KV=$(ls "$ROOT/usr/lib/modules" | head -1)
mkdir -p "$ROOT/boot"
for src in /mnt/cdrom/boot/vmlinuz /run/live/medium/boot/vmlinuz /cdrom/boot/vmlinuz; do
    if [ -f "$src" ]; then cp "$src" "$ROOT/boot/vmlinuz-$KV"; break; fi
done
[ -s "$ROOT/boot/vmlinuz-$KV" ] || { echo "smechos-install-kernel: no kernel found on live medium" >&2; exit 1; }
echo "smechos-install-kernel: installed /boot/vmlinuz-$KV"
''')
    os.chmod(os.path.join(_libexec, "smechos-install-kernel"), 0o755)
    with open(os.path.join(_libexec, "smechos-install-bootloader"), "w") as f:
        f.write(r'''#!/bin/sh
# Runs inside the target chroot: install GRUB and write grub.cfg (see the
# note in spk-compile.py phase_calamares for why there is no grub-mkconfig).
exec >>/var/log/smechos-install-bootloader.log 2>&1
set -x
KV=$(ls /usr/lib/modules | head -1)
ROOTDEV=$(findmnt -no SOURCE / 2>/dev/null)
[ -b "$ROOTDEV" ] || ROOTDEV=$(awk '$2=="/" && $1 ~ /^\/dev\// {d=$1} END{print d}' /proc/mounts)
PARTUUID=$(blkid -s PARTUUID -o value "$ROOTDEV")
FSUUID=$(blkid -s UUID -o value "$ROOTDEV")
echo "root device: $ROOTDEV partuuid=$PARTUUID uuid=$FSUUID kernel=$KV"
[ -n "$PARTUUID" ] || exit 1
mkdir -p /boot/grub
if [ -d /sys/firmware/efi ]; then
    grub-install --target=x86_64-efi --efi-directory=/boot/efi --bootloader-id=SmechOS --removable --no-nvram || exit 1
else
    DISK=$(lsblk -no PKNAME "$ROOTDEV" | head -1)
    grub-install --target=i386-pc "/dev/$DISK" || exit 1
fi
# Optional GRUB theme: used if the image ships one under /boot/grub/themes.
THEME_BLOCK=""
THEME=$(ls /boot/grub/themes/*/theme.txt 2>/dev/null | head -1)
if [ -n "$THEME" ] && [ -f /boot/grub/fonts/unicode.pf2 ]; then
    THEME_BLOCK="if loadfont /boot/grub/fonts/unicode.pf2 ; then
    insmod all_video
    insmod gfxterm
    insmod png
    set gfxmode=auto
    set gfxpayload=keep
    terminal_output gfxterm
    set theme=$THEME
fi"
fi
cat > /boot/grub/grub.cfg <<EOF2
set default=0
set timeout=5
insmod part_gpt
insmod ext2
search --no-floppy --fs-uuid --set=root $FSUUID
$THEME_BLOCK
menuentry "SmechOS" {
    linux /boot/vmlinuz-$KV root=PARTUUID=$PARTUUID rw rootwait loglevel=3 plymouth.enable=0 systemd.show_status=1 modprobe.blacklist=virtio_gpu i915.enable_psr=0 i915.enable_fbc=0 systemd.mask=NetworkManager-wait-online.service
}
EOF2
echo "smechos-install-bootloader: done"
''')
    os.chmod(os.path.join(_libexec, "smechos-install-bootloader"), 0o755)
    # (d) mkfs.fat: the installer formats the EFI System Partition as FAT32,
    #     but the image had no dosfstools at all.
    _install_dosfstools_from_container(target)
    # (e) Kirigami Addons 1.12's BottomDrawer/AbstractMaximizeComponent import
    #     org.kde.kirigami.private.polyfill ("until we depend on Qt 6.9");
    #     that module is not in the Kirigami we ship, and Qt 6.11 already has
    #     what it polyfills, so a trivial module is enough. Without it Plasma
    #     Welcome shows "Error loading page" (module ... is not installed).
    _install_kirigami_polyfill_stub(target)
    # (f) live-session installer launch + KPMcore helper polkit shim
    _install_calamares_live_fixes(target)
    # (g) unsquashfs for the unpackfs step; the time zone database for the Location page
    _install_tzdata(target)
    # (h) rsync + shadow utilities + groups for the unpack and users steps
    _install_installer_userland(target)

    # SmechOS branding for Calamares
    brand_dir = os.path.join(target, "usr", "share", "calamares", "branding", "smechos")
    ensure(brand_dir)
    with open(os.path.join(brand_dir, "branding.desc"), "w") as f:
        f.write(textwrap.dedent("""\
            componentName: smechos
            strings:
              productName: SmechOS
              shortProductName: SmechOS
              version: "1.0 RC4"
              shortVersion: "RC4"
              versionedName: SmechOS 1.0 RC4
              bootloaderEntryName: SmechOS
              productUrl: https://os.smech.xyz
              supportUrl: https://github.com/Smech-Labs
              knownIssuesUrl: https://github.com/Smech-Labs/smechos-site/issues
              releaseNotesUrl: https://os.smech.xyz
            images:
              productLogo: smechos.png
              productIcon: smechos.png
              productWelcome: show.png
            slideshow: show.qml
            slideshowAPI: 2
            style:
              SidebarBackground:        "#1e1e2e"
              SidebarText:              "#cdd6f4"
              SidebarTextCurrent:       "#1e1e2e"
              SidebarBackgroundCurrent: "#89b4fa"
        """))

    # branding.desc references smechos.png/show.png/show.qml, but nothing
    # ever created them -- confirmed via a real boot test: `calamares` binary
    # itself launches fine (dbus/render-node/messagebus fixes all hold), but
    # immediately bails FATAL: "Slideshow file .../show.qml does not exist or
    # is not a valid QML file." _write_minimal_png is the real-asset-missing
    # fallback (pure Python stdlib PNG writer, no new build dependency) --
    # same "copy real asset if present, otherwise don't block the build"
    # pattern phase_patch_metadata already uses for smechos-logo.svg/png
    # (config/branding/), not a new convention.
    def _write_minimal_png(path, size=256, rgb=(30, 30, 46)):
        w = h = size
        raw = bytearray()
        for _ in range(h):
            raw.append(0)
            raw.extend(bytes(rgb) * w)
        def chunk(tag, data):
            c = tag + data
            return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c))
        png = b"\x89PNG\r\n\x1a\n"
        png += chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
        png += chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        png += chunk(b"IEND", b"")
        with open(path, "wb") as f:
            f.write(png)

    repo_root = os.path.dirname(os.path.abspath(__file__))
    branding_src = os.path.join(repo_root, "config", "branding")
    mascot_src = os.path.join(branding_src, "smechos-mascot.png")
    slideshow_bg_src = os.path.join(branding_src, "smechos-slideshow-bg.png")

    if os.path.exists(mascot_src):
        shutil.copy2(mascot_src, os.path.join(brand_dir, "smechos.png"))
        shutil.copy2(mascot_src, os.path.join(brand_dir, "mascot.png"))
    else:
        _write_minimal_png(os.path.join(brand_dir, "smechos.png"), rgb=(137, 180, 250))
        _write_minimal_png(os.path.join(brand_dir, "mascot.png"), rgb=(137, 180, 250))
        log(f"No {mascot_src} -- using a generated placeholder for the icon "
            f"and slideshow mascot.", color=YELLOW)

    if os.path.exists(slideshow_bg_src):
        shutil.copy2(slideshow_bg_src, os.path.join(brand_dir, "show.png"))
        shutil.copy2(slideshow_bg_src, os.path.join(brand_dir, "slideshow-bg.png"))
    else:
        _write_minimal_png(os.path.join(brand_dir, "show.png"), rgb=(30, 30, 46))
        _write_minimal_png(os.path.join(brand_dir, "slideshow-bg.png"), rgb=(30, 30, 46))
        log(f"No {slideshow_bg_src} -- using a generated placeholder for the "
            f"welcome image and slideshow background.", color=YELLOW)

    # Real install slideshow, replacing the placeholder stub above's
    # sibling content. This project's own branding.desc sets no
    # slideshowAPI (unlike Calamares' own default example), which means
    # API 1 applies: a Presentation's `activatedInCalamares` property goes
    # true while this page is showing, and a Timer bound to it drives
    # goToNextSlide() -- confirmed directly against Calamares' own default
    # branding component's show.qml (calamares.slideshow 1.0's real API),
    # not guessed. Six slides: the SmechOS mascot (see config/branding/
    # smechos-mascot.png) "speaking" over a crop of the real Lesobinaska
    # FNDE wallpaper (branding/lesobinaska-fnde/wallpaper.png -- that
    # directory's own README documents it as a manual, hand-applied
    # desktop-wallpaper easter egg, deliberately not wired into this file;
    # reusing the art for the *install slideshow* is a separate, new
    # integration point, not a change to that existing decision). Speech
    # bubble is a plain rounded Rectangle, not a Canvas-drawn tail shape --
    # fewer QML module dependencies, same visual idea proven first as a
    # Pillow mockup before writing this.
    #
    # NOTE (2026-10-27): the Firefox slide below now says Firefox is compiled
    # from source; that is only true once Firefox-from-source lands (task #73),
    # so it was written for the finished RC4. Until then phase_firefox
    # downloads Mozilla's tarball. The original reasoning follows.
    # The Firefox slide says plainly that it's Mozilla's own build, not
    # SmechOS's -- phase_firefox (this file) genuinely just downloads the
    # official linux64 tarball today, confirmed by reading it. Compiling
    # Firefox from source is a real, large undertaking (Rust/cargo,
    # Mozilla's own ./mach bootstrap, SpiderMonkey, hours even natively)
    # that doesn't belong in tonight's scope -- the install slideshow
    # should not claim it's already true.
    # (title, spoken line) pairs, one Slide per entry. Slide MUST be a
    # direct child of Presentation -- confirmed against Calamares' own
    # default branding component's show.qml -- Presentation scans its own
    # children for Slide-typed items to build slide navigation, so an
    # earlier draft of this that wrapped each Slide in a Loader/Component
    # for reuse would have shown zero real slides. Generated as an
    # explicit block per slide instead, from this plain data list, so the
    # content stays easy to read/edit without duplicating QML by hand.
    slideshow_slides = [
        ("Welcome", "Hi! I'm building SmechOS from real source -- nothing repackaged here."),
        ("The Toolchain", "Even my own toolchain is ours. glibc, compiled from scratch, just for me."),
        ("spk", "spk handles it all: installs, upgrades, and compiling straight from source."),
        ("Desktop", "KDE Plasma, Dolphin, Konsole and Discover -- all built for SmechOS from source."),
        ("Open Standards", "No black boxes. Open standards, start to finish -- hardware and software."),
        ("Firefox", "Firefox is compiled from source here too -- no prebuilt Mozilla binary."),
        ("Almost There", "Thanks for installing SmechOS! os.smech.xyz"),
    ]
    _slide_tpl = textwrap.dedent("""\
                Slide {
                    Image {
                        anchors.fill: parent
                        source: "slideshow-bg.png"
                        fillMode: Image.PreserveAspectCrop
                    }

                    Rectangle {
                        anchors.left: parent.left
                        anchors.right: parent.right
                        anchors.bottom: parent.bottom
                        height: parent.height * 0.42
                        gradient: Gradient {
                            GradientStop { position: 0.0; color: "#00000000" }
                            GradientStop { position: 1.0; color: "#aa0a0814" }
                        }
                    }

                    Text {
                        id: titleText__N__
                        text: "__TITLE__"
                        color: "#deb46e"
                        font.pixelSize: 26
                        font.bold: true
                        x: 40
                        y: 36
                    }
                    Rectangle {
                        x: 40
                        y: titleText__N__.y + titleText__N__.height + 4
                        width: titleText__N__.paintedWidth
                        height: 3
                        color: "#deb46e"
                    }

                    Image {
                        id: mascotImage__N__
                        source: "mascot.png"
                        x: 40
                        y: parent.height - height - 18
                        width: 170
                        height: 170
                        fillMode: Image.PreserveAspectFit
                    }

                    Rectangle {
                        radius: 22
                        color: "#f5ecd7"
                        x: mascotImage__N__.x + mascotImage__N__.width - 10
                        y: parent.height - mascotImage__N__.height + 10
                        width: Math.min(parent.width - x - 40, bubbleText__N__.paintedWidth + 48)
                        height: bubbleText__N__.paintedHeight + 36

                        Text {
                            id: bubbleText__N__
                            text: "__LINE__"
                            color: "#1a162a"
                            font.pixelSize: 17
                            wrapMode: Text.WordWrap
                            anchors.fill: parent
                            anchors.margins: 18
                            anchors.leftMargin: 24
                        }
                    }

                    Text {
                        text: "SmechOS -- Founder Name Day Edition"
                        color: "#c8c8d2"
                        font.pixelSize: 11
                        x: 40
                        y: parent.height - 24
                    }
                }
    """)
    _qml_slides = "\n".join(
        textwrap.indent(
            _slide_tpl.replace("__N__", str(_i))
                       .replace("__TITLE__", _title)
                       .replace("__LINE__", _line),
            "        ")
        for _i, (_title, _line) in enumerate(slideshow_slides)
    )

    # Finished pictures win over the text-built slides above: when
    # config/branding/slides/slide-N.png exist (made by render-slideshow.py),
    # every slide is just that image. SMECH_SLIDES_DIR points the build at a
    # different set.
    _slides_png_dir = os.environ.get("SMECH_SLIDES_DIR") or os.path.join(branding_src, "slides")
    _slide_pngs = []
    if os.path.isdir(_slides_png_dir):
        _slide_pngs = sorted(
            (fn for fn in os.listdir(_slides_png_dir) if re.fullmatch(r"slide-\d+\.png", fn)),
            key=lambda fn: int(fn[len("slide-"):-len(".png")]))
    if _slide_pngs:
        for _fn in _slide_pngs:
            shutil.copy2(os.path.join(_slides_png_dir, _fn), os.path.join(brand_dir, _fn))
        _qml_slides = "\n".join(
            textwrap.indent(textwrap.dedent(f"""\
                Slide {{
                    Image {{
                        anchors.fill: parent
                        source: "{_fn}"
                        fillMode: Image.PreserveAspectFit
                    }}
                }}
            """), "        ")
            for _fn in _slide_pngs
        )
        log(f"Calamares slideshow: {len(_slide_pngs)} image slide(s) from {_slides_png_dir}",
            color=GREEN)

    with open(os.path.join(brand_dir, "show.qml"), "w") as f:
        f.write(textwrap.dedent("""\
            import QtQuick 2.0
            import calamares.slideshow 1.0

            Presentation
            {
                id: presentation

                function nextSlide() {
                    presentation.goToNextSlide();
                }

                Timer {
                    id: advanceTimer
                    interval: 7000
                    running: presentation.activatedInCalamares
                    repeat: true
                    onTriggered: nextSlide()
                }

SLIDE_PLACEHOLDER
                function onActivate() {
                    presentation.currentSlide = 0;
                }

                function onLeave() {
                }
            }
        """).replace("SLIDE_PLACEHOLDER\n", _qml_slides))

    # Auto-launch Calamares when booted from the "Install SmechOS
    # (Calamares)" GRUB entry. That menuentry has always passed
    # calamares=1 on the kernel command line, but nothing anywhere in this
    # codebase ever read it -- confirmed via a real boot test: selecting
    # that entry just landed on the normal live desktop with no installer
    # in sight. Standard live-CD pattern: an XDG autostart entry that
    # unconditionally runs every Plasma session, gated by a plain
    # /proc/cmdline grep so it's a no-op on the regular "Live" entries.
    #
    # Boot test of Calamares 3.3.14 (2026-10-26): the autostart ran it as
    # the live user, and Calamares' welcome page then reported "not running
    # with administrator rights" and "no partitions to install on" (it can't
    # enumerate disks unprivileged). The image has no polkit/pkexec/sudo
    # (the shipped calamares.desktop's `pkexec calamares` can't work either),
    # so launch it from a root system unit instead, pointed at the live
    # user's Wayland socket. A root Qt client can connect to another user's
    # XDG_RUNTIME_DIR socket directly; no session bus is needed for the
    # installer itself.
    autostart_dir = os.path.join(target, "etc", "xdg", "autostart")
    stale_autostart = os.path.join(autostart_dir, "smechos-calamares-autostart.desktop")
    if os.path.lexists(stale_autostart):
        os.remove(stale_autostart)
    sysd_dir = os.path.join(target, "etc", "systemd", "system")
    ensure(sysd_dir)
    # The installer crashes (SIGSEGV in module init) under a bare systemd
    # environment -- confirmed 2026-10-26: same binary runs fine with the
    # live session's environment. The launcher copies the environment of the
    # live user's plasmashell (which also tells it the Wayland socket, which
    # was wayland-1 here, not wayland-0).
    _libexec = os.path.join(target, "usr", "libexec")
    ensure(_libexec)
    _launcher = os.path.join(_libexec, "smechos-calamares-launch")
    with open(_launcher, "w") as f:
        f.write('#!/usr/bin/python3\n"""Start Calamares as root inside the live user\'s Plasma session.\n\nCalamares crashes (SIGSEGV during module init) when started with a bare\nsystemd environment, so the live session\'s environment is copied from its\nplasmashell process. Runs from smechos-calamares.service (calamares=1 only).\n"""\nimport os\nimport sys\nimport time\n\nUID = 1000          # the live user\nDEADLINE = 300      # seconds to wait for the session\n\n\ndef session_env():\n    for pid in os.listdir("/proc"):\n        if not pid.isdigit():\n            continue\n        try:\n            if os.stat(f"/proc/{pid}").st_uid != UID:\n                continue\n            with open(f"/proc/{pid}/comm") as f:\n                if f.read().strip() != "plasmashell":\n                    continue\n            with open(f"/proc/{pid}/environ", "rb") as f:\n                raw = f.read()\n        except OSError:\n            continue\n        env = {}\n        for kv in raw.split(b"\\0"):\n            if b"=" in kv:\n                k, v = kv.split(b"=", 1)\n                env[k.decode(errors="replace")] = v.decode(errors="replace")\n        rd = env.get("XDG_RUNTIME_DIR", f"/run/user/{UID}")\n        sock = env.get("WAYLAND_DISPLAY", "")\n        if sock and os.path.exists(os.path.join(rd, sock)):\n            return env\n    return None\n\n\nend = time.time() + DEADLINE\nenv = None\nwhile time.time() < end:\n    env = session_env()\n    if env:\n        break\n    time.sleep(1)\nif not env:\n    print("smechos-calamares-launch: no live Plasma session after "\n          f"{DEADLINE}s", file=sys.stderr)\n    sys.exit(1)\ntime.sleep(5)       # let plasmashell finish drawing before a window maps\nos.environ.update(env)\n# Calamares runs `chroot <target> useradd ...`, resolved through PATH; the\n# session PATH has no sbin directories, so useradd/groupadd were not found.\nos.environ[\"PATH\"] = \"/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\"\nos.execv("/usr/bin/calamares", ["calamares"])\n')
    os.chmod(_launcher, 0o755)
    with open(os.path.join(sysd_dir, "smechos-calamares.service"), "w") as f:
        f.write(textwrap.dedent("""\
            [Unit]
            Description=SmechOS installer (Calamares), booted with calamares=1
            ConditionKernelCommandLine=calamares=1
            After=plasmalogin.service
            Wants=plasmalogin.service

            [Service]
            Type=simple
            ExecStart=/usr/libexec/smechos-calamares-launch
            Restart=on-failure
            RestartSec=3

            [Install]
            WantedBy=graphical.target
        """))
    # Live session: don't screen-lock a passwordless live user (it locked
    # itself after a few idle minutes during the 2026-10-26 boot test).
    with open(os.path.join(target, "etc", "xdg", "kscreenlockerrc"), "w") as f:
        f.write("[Daemon]\nAutolock=false\nLockOnResume=false\n")
    _gfx_wants = os.path.join(sysd_dir, "graphical.target.wants")
    ensure(_gfx_wants)
    _cal_link = os.path.join(_gfx_wants, "smechos-calamares.service")
    if os.path.lexists(_cal_link):
        os.remove(_cal_link)
    os.symlink("/etc/systemd/system/smechos-calamares.service", _cal_link)
    log("Calamares installed.", color=GREEN)

def phase_spk(target):
    """Build spk from source for the SmechOS triple with the SmechOS Rust std.

    The image used to download a prebuilt spk binary from the GitHub release,
    built with an unknown toolchain and glibc. This builds the tagged source
    with the same Rust target and cross gcc as the rest of the system, so it
    links against SmechOS's own glibc. A prebuilt release binary is never
    substituted if this cross-build fails.
    """
    log_phase("spk", "Build spk from source for the SmechOS triple")
    # Fail before downloading anything if the disposable build image lacks the
    # host-side Rust build tools (the previous Azure run died here after rust).
    missing = [tool for tool in ("rustc", "cargo") if not shutil.which(tool)]
    if missing:
        err(f"spk: host build tools missing: {', '.join(missing)}; rebuild the builder image with Rust 1.99.1")
    before_snapshot = _snapshot_tree(target)
    before_snapshot.discard(os.path.join("usr", "bin", "spk"))
    src = sources(target)
    ver = "2.6.1"
    # PR #3 is merged, but v2.6.1 has not been tagged or published by Smech.
    # Pin its immutable merge commit until the human cuts a release tag.
    source_ref = "f28352020f258fc2acb7ddb0e143353d68de2ece"
    tar = os.path.join(src, f"spk-{ver}-{source_ref}.tar.gz")
    download(f"https://github.com/Smech-Labs/spk/archive/{source_ref}.tar.gz", tar)
    sdir = os.path.join(BUILD_TMP, "spk-src")
    shutil.rmtree(sdir, ignore_errors=True)
    extract(tar, sdir)

    wrapper, spec_dir = _ensure_smechos_rust_std()
    tc = CROSS_TOOLCHAIN_BIN
    tv = CROSS_TRIPLET.upper().replace("-", "_")
    env = dict(os.environ)
    env["RUSTC"] = wrapper
    env["RUSTC_BOOTSTRAP"] = "1"
    env["RUST_TARGET_PATH"] = spec_dir
    env["CARGO_TARGET_DIR"] = os.path.join(BUILD_TMP, "spk-target")
    env["PATH"] = f"{tc}:{env.get('PATH', '/usr/local/bin:/usr/bin:/bin')}"
    env[f"CARGO_TARGET_{tv}_LINKER"] = f"{tc}/{CROSS_TRIPLET}-gcc"
    # spk links libsolv (a hard dependency since the libsolv-backed solver):
    # the libsolv phase runs before this one and installs libsolv.so and
    # libsolvext.so into the target's usr/lib.
    env["RUSTFLAGS"] = (env.get("RUSTFLAGS", "") + f" -L native={target}/usr/lib").strip()
    run(["cargo", "build", "--release", "--locked", "-Zjson-target-spec",
         "--target", CROSS_TRIPLET], cwd=sdir, env=env)
    built = os.path.join(BUILD_TMP, "spk-target", CROSS_TRIPLET, "release", "spk")
    if not os.path.isfile(built):
        raise SystemExit(f"spk build produced no binary at {built}")
    dst = os.path.join(target, "usr", "bin", "spk")
    ensure(os.path.dirname(dst))
    shutil.copy2(built, dst)
    os.chmod(dst, 0o755)
    _record_component_manifest(target, "spk", target, before_snapshot, pkg_version=ver, cross=True)
    log(f"spk {ver} built from source for {CROSS_TRIPLET}", color=GREEN)


def _require_cross_built_spk(target):
    """Reject Discover packaging if SPK is absent or not the measured cross build."""
    binary = os.path.join(target, "usr", "bin", "spk")
    manifest = os.path.join(sources(target), SPKG_MANIFEST_DIRNAME, "spk.filelist")
    ledger = os.path.join(sources(target), PROVENANCE_DIRNAME, "spk.jsonl")
    if not os.path.isfile(binary) or not os.path.isfile(manifest) or not os.path.isfile(ledger):
        err("discover: missing cross-built SPK 2.6.1; run --phase spk first")
    with open(manifest) as f:
        lines = f.read().splitlines()
    if "version: 2.6.1" not in lines or "usr/bin/spk" not in lines:
        err("discover: SPK manifest is missing the 2.6.1 binary")
    with open(ledger) as f:
        records = [json.loads(line) for line in f if line.strip()]
    if not any(r.get("path") == "usr/bin/spk" and r.get("cross") is True
               and r.get("version") == "2.6.1" and r.get("triplet") == CROSS_TRIPLET
               and r.get("sha256") == _sha256_file(binary) for r in records):
        err("discover: SPK provenance does not match the cross-built 2.6.1 binary")


def phase_alsa(target):
    """Cross-build alsa-lib for the SmechOS triple.

    The image carried only a copied-in libasound.so from the build container,
    with no alsa.pc or headers, so Firefox's configure (which asks pkg-config
    for alsa) could not find it. Building it from source gives the headers
    and pkg-config file and replaces the copied library.
    """
    log_phase("alsa", "Cross-build alsa-lib")
    before_snapshot = _snapshot_tree(target)
    src = sources(target)
    env = _cross_deps_env(target)
    ver = "1.2.14"
    tar = os.path.join(src, f"alsa-lib-{ver}.tar.bz2")
    download(f"https://www.alsa-project.org/files/pub/lib/alsa-lib-{ver}.tar.bz2", tar)
    sdir = os.path.join(BUILD_TMP, "alsa-lib-src")
    shutil.rmtree(sdir, ignore_errors=True)
    extract(tar, sdir)
    run(["./configure", f"--host={CROSS_TRIPLET}", "--prefix=/usr", "--libdir=/usr/lib",
         "--disable-static", "--disable-python", "--without-debug"], cwd=sdir, env=env)
    run(["make", f"-j{os.cpu_count() or 4}"], cwd=sdir, env=env)
    run(["make", "install", f"DESTDIR={target}"], cwd=sdir, env=env)
    _record_component_manifest(target, "alsa-lib", target, before_snapshot, pkg_version=ver)
    log(f"alsa-lib {ver} installed", color=GREEN)


def phase_xsm(target):
    """Cross-build libICE and libSM for the SmechOS triple.

    Only copied-in libICE.so/libSM.so existed (no ice.pc or sm.pc), so
    Firefox's configure, which asks pkg-config for both, could not find them.
    """
    log_phase("xsm", "Cross-build libICE and libSM")
    before_snapshot = _snapshot_tree(target)
    src = sources(target)
    env = _cross_deps_env(target)
    for name, ver in (("libICE", "1.1.2"), ("libSM", "1.2.5")):
        tar = os.path.join(src, f"{name}-{ver}.tar.xz")
        download(f"https://www.x.org/releases/individual/lib/{name}-{ver}.tar.xz", tar)
        sdir = os.path.join(BUILD_TMP, f"{name}-src")
        shutil.rmtree(sdir, ignore_errors=True)
        extract(tar, sdir)
        run(["./configure", f"--host={CROSS_TRIPLET}", "--prefix=/usr", "--libdir=/usr/lib",
             "--disable-static", "--disable-docs", "--without-xmlto", "--without-fop"],
            cwd=sdir, env=env)
        run(["make", f"-j{os.cpu_count() or 4}"], cwd=sdir, env=env)
        run(["make", "install", f"DESTDIR={target}"], cwd=sdir, env=env)
        _record_component_manifest(target, name, target, before_snapshot, pkg_version=ver)
        log(f"{name} {ver} installed", color=GREEN)


def phase_gtk3(target):
    """Cross-build the GTK3 stack (and what it needs) with the RC4 toolchain.

    Firefox's Linux build needs gtk+-3.0 headers and libraries in the target
    sysroot. The image only had Ubuntu's GTK3 runtime .so files copied in from
    the build container, and no pkg-config files or headers at all, so there
    was nothing a cross build could configure against. Building the stack from
    source fixes that and replaces those copied libraries (pixman, cairo,
    pango, gdk-pixbuf, atk/at-spi2, gtk3) with ones built against SmechOS's
    own glibc.
    """
    log_phase("gtk3", "Cross-build GTK3 stack (pixman, cairo, pango, gdk-pixbuf, at-spi2, gtk3)")
    before_snapshot = _snapshot_tree(target)
    src    = sources(target)
    prefix = f"{target}/usr"
    env    = _cross_deps_env(target)

    # libepoxy first: gtk3 requires it, and without it meson silently falls
    # back to git-cloning libepoxy from GitHub mid-build (a fresh root failed
    # there; long-lived roots had an old copy). Needs libglvnd's GL/EGL headers
    # (libglvnd now runs before this phase). kwin-cross-deps used to build it.
    if not os.environ.get("GTK3_ONLY"):
        _cross_generic(target, env, *LIBEPOXY_CROSS)

    # --- Xorg client libraries GTK3's X11 backend needs and the image lacks. ---
    _only = {n for n in os.environ.get("GTK3_ONLY", "").split(",") if n}
    # libXi too: gtk3's X11 backend requires it (a fresh root failed at
    # "Dependency xi not found"); it used to come only from kwin-cross-deps,
    # which runs much later.
    for name, ver in (("libXcomposite", "0.4.6"), ("libXdamage", "1.1.6"), ("libXcursor", "1.2.3"),
                      ("libXi", "1.8.2")):
        if _only and "xlibs" not in _only:
            break
        tar = os.path.join(src, f"{name}-{ver}.tar.xz")
        download(f"https://www.x.org/releases/individual/lib/{name}-{ver}.tar.xz", tar)
        sdir = os.path.join(BUILD_TMP, f"{name}-src")
        shutil.rmtree(sdir, ignore_errors=True)
        extract(tar, sdir)
        run(["./configure", f"--host={CROSS_TRIPLET}", "--prefix=/usr", "--libdir=/usr/lib",
             "--disable-static", "--disable-docs", "--disable-specs"], cwd=sdir, env=env)
        run(["make", f"-j{os.cpu_count() or 4}"], cwd=sdir, env=env)
        run(["make", "install", f"DESTDIR={target}"], cwd=sdir, env=env)
        log(f"gtk3: {name} {ver} installed", color=GREEN)

    # glib's code generators are architecture-independent scripts that the
    # meson builds below run on THIS container; their pkg-config variables
    # point into {target}/usr/bin, so stage the host copies temporarily.
    _staged_tools = []
    for _tool in ("glib-genmarshal", "gdbus-codegen", "glib-mkenums",
                  "glib-compile-resources", "glib-compile-schemas",
                  "gdk-pixbuf-csource"):
        _src_tool = f"/usr/bin/{_tool}"
        _dst_tool = os.path.join(prefix, "bin", _tool)
        if os.path.isfile(_src_tool) and not os.path.lexists(_dst_tool):
            ensure(os.path.dirname(_dst_tool))
            shutil.copy2(_src_tool, _dst_tool)
            os.chmod(_dst_tool, 0o755)
            _staged_tools.append(_dst_tool)

    # gio-2.0.pc (a Debian-built copy) names glib-compile-schemas under the
    # multiarch libdir, where only a container host would have it.
    _schemas_dst = os.path.join(prefix, "lib", "x86_64-linux-gnu", "glib-2.0", "glib-compile-schemas")
    _schemas_dir_new = not os.path.isdir(os.path.dirname(_schemas_dst))
    if not os.path.lexists(_schemas_dst) and os.path.isfile("/usr/bin/glib-compile-schemas"):
        ensure(os.path.dirname(_schemas_dst))
        shutil.copy2("/usr/bin/glib-compile-schemas", _schemas_dst)
        os.chmod(_schemas_dst, 0o755)
        _staged_tools.append(_schemas_dst)

    # Some meson builds (gtk3's gio-2.0 tool lookups) take the generator paths
    # straight from glib-2.0.pc / gio-2.0.pc, which may point at the Debian
    # multiarch directory inside {target}. Stage a host copy wherever such a
    # path is missing; removed with the rest below.
    for _pcname in ("gio-2.0.pc", "glib-2.0.pc"):
        for _pcdir in ("lib/pkgconfig", "lib/x86_64-linux-gnu/pkgconfig"):
            _pc = os.path.join(prefix, _pcdir, _pcname)
            if not os.path.isfile(_pc):
                continue
            with open(_pc) as _f:
                for _line in _f:
                    _m = re.match(r"\w+=(" + re.escape(target) + r"/\S+)\s*$", _line)
                    if not _m or os.path.lexists(_m.group(1)):
                        continue
                    _base = os.path.basename(_m.group(1))
                    for _cand in (f"/usr/bin/{_base}", f"/usr/lib/x86_64-linux-gnu/glib-2.0/{_base}"):
                        if os.path.isfile(_cand):
                            ensure(os.path.dirname(_m.group(1)))
                            shutil.copy2(_cand, _m.group(1))
                            os.chmod(_m.group(1), 0o755)
                            _staged_tools.append(_m.group(1))
                            break

    # (name, version, url, meson args), in dependency order.
    pkgs = [
        ("pixman", "0.43.4", "https://cairographics.org/releases/pixman-0.43.4.tar.gz",
         ["-Dtests=disabled", "-Ddemos=disabled", "-Dgtk=disabled", "-Dlibpng=disabled"]),
        ("fribidi", "1.0.16",
         "https://github.com/fribidi/fribidi/releases/download/v1.0.16/fribidi-1.0.16.tar.xz",
         ["-Ddocs=false", "-Dtests=false", "-Dbin=false"]),
        ("cairo", "1.18.2", "https://cairographics.org/releases/cairo-1.18.2.tar.xz",
         ["-Dtests=disabled", "-Dxlib=enabled", "-Dxcb=enabled", "-Dfontconfig=enabled",
          "-Dfreetype=enabled", "-Dpng=enabled", "-Dglib=enabled", "-Dzlib=enabled"]),
        ("pango", "1.54.0", "https://download.gnome.org/sources/pango/1.54/pango-1.54.0.tar.xz",
         ["-Dintrospection=disabled", "-Dbuild-testsuite=false", "-Dbuild-examples=false",
          "-Dxft=disabled", "-Dfontconfig=enabled", "-Dcairo=enabled"]),
        # gdk-pixbuf's meson.build requires shared-mime-info as a pkg-config dependency.
        ("shared-mime-info", "2.4",
         "https://gitlab.freedesktop.org/xdg/shared-mime-info/-/archive/2.4/shared-mime-info-2.4.tar.gz",
         ["-Dupdate-mimedb=false", "-Dbuild-translations=false"]),
        ("gdk-pixbuf", "2.42.12",
         "https://download.gnome.org/sources/gdk-pixbuf/2.42/gdk-pixbuf-2.42.12.tar.xz",
         ["-Dintrospection=disabled", "-Dman=false", "-Dgtk_doc=false", "-Dtests=false",
          "-Dinstalled_tests=false", "-Dpng=enabled", "-Djpeg=enabled", "-Dtiff=disabled",
          "-Dothers=disabled", "-Dbuiltin_loaders=png,jpeg"]),
        ("at-spi2-core", "2.54.0",
         "https://download.gnome.org/sources/at-spi2-core/2.54/at-spi2-core-2.54.0.tar.xz",
         ["-Dintrospection=disabled", "-Ddocs=false", "-Dx11=disabled", "-Duse_systemd=false"]),
        ("gtk3", "3.24.52", "https://download.gnome.org/sources/gtk/3.24/gtk-3.24.52.tar.xz",
         ["-Dintrospection=false", "-Dx11_backend=true", "-Dwayland_backend=true",
          "-Dbroadway_backend=false", "-Dprint_backends=file", "-Dcloudproviders=false",
          "-Dcolord=no", "-Dtracker3=false", "-Dprofiler=false", "-Ddemos=false",
          "-Dexamples=false", "-Dtests=false", "-Dgtk_doc=false", "-Dman=false",
          "-Dxinerama=no"]),
    ]
    only = {n for n in os.environ.get("GTK3_ONLY", "").split(",") if n}
    for name, ver, url, margs in pkgs:
        if only and name not in only:
            continue
        tar = os.path.join(src, os.path.basename(url))
        download(url, tar)
        sdir = os.path.join(BUILD_TMP, f"{name}-src")
        bdir = os.path.join(BUILD_TMP, f"{name}-build")
        shutil.rmtree(sdir, ignore_errors=True)
        shutil.rmtree(bdir, ignore_errors=True)
        extract(tar, sdir)
        meson_install(sdir, prefix, extra_args=margs + ["-Dlibdir=lib"],
                      env=env, build_dir=bdir, cross_file=_meson_cross_file(),
                      pkg_name=name, pkg_version=ver)
        log(f"gtk3: {name} {ver} installed", color=GREEN)

    for _t in _staged_tools:
        os.remove(_t)
    if _schemas_dir_new:
        try:
            os.rmdir(os.path.dirname(_schemas_dst))
        except OSError:
            pass
    _record_component_manifest(target, "gtk3-xorg-libs", target, before_snapshot, pkg_version="1.0")
    log("gtk3 stack installed", color=GREEN)

def phase_rust(target):
    """Build rustc, cargo and the Rust standard library from source for
    {CROSS_TRIPLET}, with the crosstool-NG toolchain.

    The generic x86_64-unknown-linux-gnu toolchain from rustup was not what
    SmechOS wants: Rust is built for the OS's own triple, against its own
    glibc, like everything else in RC4. config/rust/x86_64-smechos-linux-gnu.json
    defines that target (vendor "smechos"); RUST_TARGET_PATH points bootstrap at
    it. Stage 0 is the compiler pinned in the source's src/stage0, which
    bootstrap downloads and hash-checks itself; it is a build tool and is not
    installed. The result (rustc, cargo, librustc_driver, libstd and the
    rustlib tree) lands in {target}/usr.

    LLVM is built from the source tarball (no CI download); it is only the
    X86 backend. Needs the memory of a normal LLVM build: expect hours.
    """
    import hashlib
    log_phase("rust", f"Cross-build rustc + cargo + std for {CROSS_TRIPLET}")
    before_snapshot = _snapshot_tree(target)
    src = sources(target)
    rv  = "1.99.1"
    tar = os.path.join(src, f"rustc-{rv}-src.tar.xz")
    url = f"https://static.rust-lang.org/dist/rustc-{rv}-src.tar.xz"
    download(url, tar)
    download(url + ".sha256", tar + ".sha256")
    with open(tar + ".sha256") as f:
        want = f.read().split()[0]
    h = hashlib.sha256()
    with open(tar, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    if h.hexdigest() != want:
        raise SystemExit(f"rustc source checksum mismatch: {h.hexdigest()} != {want}")

    rs_src = os.path.join(BUILD_TMP, "rust-src")
    shutil.rmtree(rs_src, ignore_errors=True)
    extract(tar, rs_src)

    spec_dir = os.path.join(BUILD_TMP, "rust-targets")
    ensure(spec_dir)
    shutil.copy2(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "config", "rust", f"{CROSS_TRIPLET}.json"), spec_dir)

    triple = CROSS_TRIPLET
    tc = CROSS_TOOLCHAIN_BIN
    jobs = os.environ.get("RUST_JOBS", "6")
    with open(os.path.join(rs_src, "bootstrap.toml"), "w") as f:
        f.write(textwrap.dedent(f"""\
            [build]
            build = "x86_64-unknown-linux-gnu"
            host = ["{triple}"]
            target = ["{triple}"]
            jobs = {jobs}
            extended = true
            tools = ["cargo"]
            docs = false
            compiler-docs = false
            vendor = true
            locked-deps = true
            submodules = false

            [llvm]
            download-ci-llvm = false
            ninja = true
            targets = "X86"
            experimental-targets = ""
            static-libstdcpp = true

            [rust]
            channel = "stable"
            rpath = false
            debug = false
            codegen-backends = ["llvm"]
            dist-src = false

            [install]
            prefix = "/usr"
            sysconfdir = "/etc"

            [target.{triple}]
            cc = "{tc}/{triple}-gcc"
            cxx = "{tc}/{triple}-g++"
            ar = "{tc}/{triple}-ar"
            ranlib = "{tc}/{triple}-ranlib"
            linker = "{tc}/{triple}-gcc"
        """))

    env = dict(os.environ)
    env["RUST_TARGET_PATH"] = spec_dir
    env["RUSTC_BOOTSTRAP"] = "1"
    env["PATH"] = f"{tc}:{env.get('PATH', '/usr/local/bin:/usr/bin:/bin')}"
    env["DESTDIR"] = target
    # cargo's openssl-sys must link the SmechOS sysroot's OpenSSL, not the host's
    tv = triple.upper().replace("-", "_")
    env[f"{tv}_OPENSSL_DIR"] = f"{target}/usr"
    env[f"{tv}_OPENSSL_LIB_DIR"] = f"{target}/usr/lib/x86_64-linux-gnu"
    env[f"{tv}_OPENSSL_INCLUDE_DIR"] = f"{target}/usr/include"
    log(f"rust: building {rv} for {triple} with {jobs} jobs (LLVM first)")
    run(["python3", "x.py", "install", "--stage", "2", "-j", jobs], cwd=rs_src, env=env)

    _record_component_manifest(target, "rust", target, before_snapshot, pkg_version=rv)
    log(f"rust {rv} installed for {triple}", color=GREEN)

def _ensure_smechos_rust_std():
    """Make the build container's rustc able to target the SmechOS triple.

    Copies the target spec, creates the rustc wrapper (adds -Zunstable-options
    for the custom target) and builds std for the triple with the container's
    own rustc via -Zbuild-std. Used by Firefox and spk. Returns (wrapper path,
    target spec directory).
    """
    spec_dir = os.path.join(BUILD_TMP, "rust-targets")
    ensure(spec_dir)
    shutil.copy2(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "config", "rust", f"{CROSS_TRIPLET}.json"), spec_dir)

    # rustc refuses a custom JSON target without -Zunstable-options, and
    # Firefox's configure and cargo both call rustc without it. Wrap rustc so
    # the flag is added whenever the SmechOS triple is requested.
    real_rustc = shutil.which("rustc")
    wrapper = os.path.join(BUILD_TMP, "rustc-smechos")
    with open(wrapper, "w") as f:
        f.write("#!/bin/sh\n"
                f"for a in \"$@\"; do\n"
                f"  case \"$a\" in *{CROSS_TRIPLET}*) exec {real_rustc} -Zunstable-options \"$@\" ;; esac\n"
                "done\n"
                f"exec {real_rustc} \"$@\"\n")
    os.chmod(wrapper, 0o755)

    # The container's rustc builds the target code, so it needs a standard
    # library for the SmechOS triple in its own sysroot. rustc refuses std
    # crates compiled by a different rustc build (E0514, even for the same
    # release), so the std that phase_rust built with its own source-built
    # rustc cannot be copied in. Rebuild it from the same Rust source with the
    # container's rustc via -Zbuild-std; it is still the SmechOS triple.
    sysroot = subprocess.check_output(["rustc", "--print", "sysroot"], text=True).strip()
    dst = os.path.join(sysroot, "lib", "rustlib", CROSS_TRIPLET, "lib")
    rs_lib = os.path.join(BUILD_TMP, "rust-src", "library")
    if not os.path.isdir(rs_lib):
        raise SystemExit(f"Rust source not found ({rs_lib}); run the rust phase first")
    src_link = os.path.join(sysroot, "lib", "rustlib", "src", "rust")
    ensure(src_link)
    shutil.rmtree(os.path.join(src_link, "library"), ignore_errors=True)
    shutil.copytree(rs_lib, os.path.join(src_link, "library"), symlinks=True)
    stub = os.path.join(BUILD_TMP, "std-stub")
    shutil.rmtree(stub, ignore_errors=True)
    ensure(os.path.join(stub, "src"))
    with open(os.path.join(stub, "Cargo.toml"), "w") as f:
        f.write('[package]\nname = "std-stub"\nversion = "0.0.0"\nedition = "2021"\n'
                '[lib]\npath = "src/lib.rs"\n')
    with open(os.path.join(stub, "src", "lib.rs"), "w") as f:
        f.write("pub fn f() {}\n")
    std_env = dict(os.environ)
    std_env["RUSTC_BOOTSTRAP"] = "1"
    std_env["RUSTC"] = wrapper
    std_env["CARGO_TARGET_DIR"] = os.path.join(BUILD_TMP, "std-target")
    # Select the target by NAME (via RUST_TARGET_PATH), not by .json path: a path
    # makes rustc record the triple with a hash suffix, and then the crates no
    # longer match the plain name that Firefox's configure and cargo ask for.
    std_env["RUST_TARGET_PATH"] = spec_dir
    run(["cargo", "build", "--release", "-Zbuild-std=std,panic_abort", "-Zjson-target-spec",
         "--target", CROSS_TRIPLET], cwd=stub, env=std_env)
    deps = os.path.join(BUILD_TMP, "std-target", CROSS_TRIPLET, "release", "deps")
    shutil.rmtree(os.path.join(sysroot, "lib", "rustlib", CROSS_TRIPLET), ignore_errors=True)
    ensure(dst)
    for f in glob.glob(os.path.join(deps, "lib*.rlib")) + glob.glob(os.path.join(deps, "lib*.rmeta")):
        if "std_stub" in os.path.basename(f):
            continue
        shutil.copy2(f, dst)

    return wrapper, spec_dir


def _latest_firefox_version(fallback="159.0"):
    """The current Firefox release (not ESR), from Mozilla's product-details
    feed; FIREFOX_VER overrides it, and `fallback` is used when the feed
    can't be reached (offline rebuilds)."""
    try:
        with urllib.request.urlopen(
                "https://product-details.mozilla.org/1.0/firefox_versions.json", timeout=15) as r:
            ver = json.loads(r.read().decode())["LATEST_FIREFOX_VERSION"]
        if re.fullmatch(r"\d+\.\d+(\.\d+)?", ver):
            log(f"Latest Firefox release: {ver}", color=GREEN)
            return ver
    except Exception:
        pass
    log(f"Could not resolve the latest Firefox release; using {fallback}", color=YELLOW)
    return fallback


def _apply_firefox_branding(ff_src):
    """Create the Smech Browser branding directory from Mozilla's template."""
    official = os.path.join(ff_src, "browser", "branding", "official")
    branded = os.path.join(ff_src, "browser", "branding", "smechos")
    if not os.path.isdir(official):
        raise SystemExit("Firefox source has no official branding template")
    shutil.copytree(official, branded)

    for root, _dirs, files in os.walk(branded):
        for name in files:
            path = os.path.join(root, name)
            try:
                with open(path, encoding="utf-8") as f:
                    text = f.read()
            except (UnicodeDecodeError, OSError):
                continue
            text = text.replace("Firefox", "Smech Browser")
            text = text.replace("firefox", "smech-browser")
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)

    logo = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "config", "branding", "smechos-logo.png")
    if os.path.isfile(logo):
        for name in ("about-logo.png", "default16.png", "default32.png",
                     "default48.png", "default64.png", "default128.png",
                     "mozicon50.png", "mozicon128.png"):
            destination = os.path.join(branded, "content", name)
            if os.path.exists(destination):
                shutil.copy2(logo, destination)
            else:
                destination = os.path.join(branded, name)
                if os.path.exists(destination):
                    shutil.copy2(logo, destination)

    distribution = os.path.join(ff_src, "browser", "distribution")
    ensure(distribution)
    with open(os.path.join(distribution, "distribution.ini"), "w",
              encoding="utf-8") as f:
        f.write('[Global]\n\ndefault="smechos"\n\n[Preferences]\n'
                'browser.startup.homepage="https://os.smech.xyz"\n')


def _firefox_build_from_source(target):
    """Build Firefox from the release source tarball, cross-compiled for
    CROSS_TRIPLET, and return the path of the packaged .tar.xz.

    Needs, in this order: phase_gtk3 (gtk+-3.0 and friends in the sysroot),
    phase_rust (the Rust standard library for the SmechOS triple), and the
    smechos-builder-ff image (rustc, cbindgen, nasm, node as build tools).
    C and C++ are compiled with the crosstool-NG GCC against the target
    sysroot; host tools (nsinstall, build-time generators) use the container
    compiler. The packaged result is cached under the sources directory, so a
    re-run of the phase does not rebuild it. SMECH_FIREFOX_CONFIGURE_ONLY=1
    stops after `mach configure`, which is how cross-build problems are
    found without a multi-hour compile.
    """
    ver     = os.environ.get("FIREFOX_VER") or _latest_firefox_version()
    src     = sources(target)
    cached  = os.path.join(src, f"firefox-{ver}-{CROSS_TRIPLET}.tar.xz")
    if os.path.isfile(cached):
        log(f"Firefox {ver}: reusing cached build {cached}")
        return cached

    prefix  = f"{target}/usr"
    rustlib = os.path.join(prefix, "lib", "rustlib", CROSS_TRIPLET)
    if not os.path.isdir(rustlib):
        raise SystemExit(f"Firefox needs the Rust standard library for {CROSS_TRIPLET} "
                         f"({rustlib}); run the rust phase first")
    if not os.path.isfile(os.path.join(prefix, "lib", "pkgconfig", "gtk+-3.0.pc")):
        raise SystemExit("Firefox needs gtk+-3.0 in the sysroot; run the gtk3 phase first")

    tarball = os.path.join(src, f"firefox-{ver}.source.tar.xz")
    download(f"https://archive.mozilla.org/pub/firefox/releases/{ver}/source/firefox-{ver}.source.tar.xz",
             tarball)
    ff_src = os.path.join(BUILD_TMP, "firefox-src")
    objdir = os.path.join(BUILD_TMP, "firefox-obj")
    shutil.rmtree(ff_src, ignore_errors=True)
    extract(tarball, ff_src)
    _apply_firefox_branding(ff_src)

    # Firefox picks its Rust target from `rustc --print target-list`, which has
    # no entry for a custom JSON target, so it would fall back to the generic
    # x86_64-unknown-linux-gnu. Teach rust.configure about the SmechOS triple so
    # the Rust code (Stylo, WebRender, ...) is built for it too.
    rc = os.path.join(ff_src, "build", "moz.configure", "rust.configure")
    txt = open(rc).read()
    anchor = ("def rust_target_triple(rustc, target, rust_supported_targets, arm_target):\n"
              "    rustc_target = detect_rustc_target(target, arm_target, rust_supported_targets)\n")
    if anchor not in txt:
        raise SystemExit("Firefox rust.configure changed; update the SmechOS triple patch")
    txt = txt.replace(anchor, anchor.replace(
        "    rustc_target = detect_rustc_target(target, arm_target, rust_supported_targets)\n",
        f"    rustc_target = detect_rustc_target(target, arm_target, rust_supported_targets)\n"
        f"    if target.alias == \"{CROSS_TRIPLET}\":\n"
        f"        rustc_target = \"{CROSS_TRIPLET}\"\n"), 1)
    open(rc, "w").write(txt)

    wrapper, spec_dir = _ensure_smechos_rust_std()

    tc   = CROSS_TOOLCHAIN_BIN
    jobs = os.environ.get("FIREFOX_JOBS", "6")
    mozconfig = os.path.join(ff_src, "mozconfig.smechos")
    with open(mozconfig, "w") as f:
        f.write(textwrap.dedent(f"""\
            export CROSS_COMPILE=1
            ac_add_options --target={CROSS_TRIPLET}
            ac_add_options --host=x86_64-pc-linux-gnu
            # No --with-sysroot: the build root has no glibc headers/libs (they
            # live in crosstool's own default sysroot, like every other phase).
            # Headers from the build root come in through -isystem instead.
            export CFLAGS="-isystem {prefix}/include -isystem {prefix}/include/x86_64-linux-gnu"
            export CXXFLAGS="-isystem {prefix}/include -isystem {prefix}/include/x86_64-linux-gnu"
            export CC="{tc}/{CROSS_TRIPLET}-gcc"
            export CXX="{tc}/{CROSS_TRIPLET}-g++"
            export AR="{tc}/{CROSS_TRIPLET}-ar"
            export RANLIB="{tc}/{CROSS_TRIPLET}-ranlib"
            export STRIP="{tc}/{CROSS_TRIPLET}-strip"
            export HOST_CC=gcc
            export HOST_CXX=g++
            ac_add_options --enable-application=browser
            ac_add_options --with-branding=browser/branding/smechos
            ac_add_options --enable-release
            ac_add_options --enable-optimize
            ac_add_options --disable-debug
            ac_add_options --disable-debug-symbols
            ac_add_options --disable-tests
            ac_add_options --disable-crashreporter
            ac_add_options --disable-updater
            ac_add_options --disable-bootstrap
            ac_add_options --without-wasm-sandboxed-libraries
            ac_add_options --enable-linker=bfd
            ac_add_options --with-libclang-path=/usr/lib/llvm-18/lib
            ac_add_options --with-clang-path=/usr/bin/clang-18
            mk_add_options MOZ_OBJDIR={objdir}
            mk_add_options MOZ_MAKE_FLAGS=-j{jobs}
        """))

    env = dict(os.environ)
    env["MOZCONFIG"] = mozconfig
    env["RUSTC"] = wrapper
    env["RUST_TARGET_PATH"] = spec_dir
    env["RUSTC_BOOTSTRAP"] = "1"
    env["PATH"] = f"{tc}:{env.get('PATH', '/usr/local/bin:/usr/bin:/bin')}"
    env["PKG_CONFIG_SYSROOT_DIR"] = target
    env["PKG_CONFIG_LIBDIR"] = ":".join(f"{prefix}/{d}" for d in (
        "lib/pkgconfig", "share/pkgconfig", "lib/x86_64-linux-gnu/pkgconfig"))
    env["PKG_CONFIG_PATH"] = ""

    run(["./mach", "--no-interactive", "configure"], cwd=ff_src, env=env)
    if os.environ.get("SMECH_FIREFOX_CONFIGURE_ONLY") == "1":
        raise SystemExit("SMECH_FIREFOX_CONFIGURE_ONLY=1: stopping after configure")
    run(["./mach", "--no-interactive", "build"], cwd=ff_src, env=env)
    run(["./mach", "--no-interactive", "package"], cwd=ff_src, env=env)

    built = sorted(glob.glob(os.path.join(objdir, "dist", "firefox-*.tar.*")))
    if not built:
        raise SystemExit(f"mach package produced no tarball under {objdir}/dist")
    shutil.copy2(built[-1], cached)
    return cached

def phase_firefox(target):
    """Build Firefox from source (cross-compiled; see _firefox_build_from_source)
    and install it into /opt/firefox. SMECH_FIREFOX_BINARY=1 falls back to
    downloading the official Mozilla Firefox linux64 tarball instead.

    The notes below describe that official tarball, whose layout the packaged
    source build reproduces: Install the official Mozilla Firefox linux64 tarball
    into /opt/firefox. Unlike Chrome's Debian-repackaged .deb, upstream
    Firefox ships no system .desktop entry or apt/cron artifacts to strip --
    confirmed via the real tarball listing (firefox-154.0.tar.xz): a single
    top-level firefox/ dir containing the `firefox` binary directly, plus
    browser/chrome/icons/default/default{16,32,48,64,128}.png icons. Both
    facts (binary location, icon paths) drive the symlink/.desktop below."""
    log_phase("firefox", "Build Firefox from source (cross-compiled)")
    before_snapshot = _snapshot_tree(target)
    src = sources(target)
    # download.mozilla.org 302-redirects to the real versioned tarball --
    # urlretrieve follows redirects automatically, and extract()'s `tar -xf`
    # auto-detects the compression format, so the exact upstream extension
    # (tar.xz today) doesn't need to be hardcoded here.
    if os.environ.get("SMECH_FIREFOX_BINARY") == "1":
        # Escape hatch: Mozilla's prebuilt tarball (not built from source).
        url = "https://download.mozilla.org/?product=firefox-latest&os=linux64&lang=en-US"
        tarball = os.path.join(src, "firefox-latest-linux64.tar.xz")
        download(url, tarball)
    else:
        tarball = _firefox_build_from_source(target)
    log("Extracting Firefox tarball...")
    opt_dir = os.path.join(target, "opt", "firefox")
    shutil.rmtree(opt_dir, ignore_errors=True)
    extract(tarball, opt_dir)  # strip=1 drops the tarball's own firefox/ top dir

    bin_link = os.path.join(target, "usr", "bin", "firefox")
    ensure(os.path.dirname(bin_link))
    if os.path.lexists(bin_link):
        os.remove(bin_link)
    symlink("/opt/firefox/firefox", bin_link)

    desktop_dir = os.path.join(target, "usr", "share", "applications")
    ensure(desktop_dir)
    with open(os.path.join(desktop_dir, "firefox.desktop"), "w") as f:
        f.write(textwrap.dedent("""\
            [Desktop Entry]
            Type=Application
            Name=Firefox
            GenericName=Web Browser
            Comment=Browse the World Wide Web
            Exec=/usr/bin/firefox %u
            Icon=/usr/share/icons/hicolor/256x256/apps/smechos-browser.png
            Terminal=false
            MimeType=text/html;text/xml;application/xhtml+xml;application/xml;application/rss+xml;application/rdf+xml;image/gif;image/jpeg;image/png;x-scheme-handler/http;x-scheme-handler/https;
            StartupNotify=true
            Categories=Network;WebBrowser;
            """))
    icon_src = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "config", "branding", "smechos-logo.png")
    icon_dir = os.path.join(target, "usr", "share", "icons", "hicolor",
                            "256x256", "apps")
    ensure(icon_dir)
    if os.path.isfile(icon_src):
        shutil.copy2(icon_src, os.path.join(icon_dir, "smechos-browser.png"))

    # Firefox ships its real version in application.ini's [App] section --
    # the download URL only ever says "latest", so this is the one place
    # the actual version string (e.g. "131.0") is available at all.
    ff_version = "0.0.0"
    app_ini = os.path.join(opt_dir, "application.ini")
    if os.path.isfile(app_ini):
        with open(app_ini) as f:
            for line in f:
                if line.startswith("Version="):
                    ff_version = line.strip().split("=", 1)[1]
                    break
    _record_component_manifest(target, "firefox", target, before_snapshot, pkg_version=ff_version)
    log(f"Mozilla Firefox {ff_version} installed.", color=GREEN)

def phase_live_initramfs(target):
    """Build a static busybox initramfs for live boot (squashfs + overlayfs)."""
    log_phase("live-initramfs", f"Build busybox {BUSYBOX_VER} live initramfs")
    before_snapshot = _snapshot_tree(target)
    src = sources(target)

    # Busybox static
    bb_url  = f"https://busybox.net/downloads/busybox-{BUSYBOX_VER}.tar.bz2"
    tarball = os.path.join(src, f"busybox-{BUSYBOX_VER}.tar.bz2")
    download(bb_url, tarball)
    bd = os.path.join(BUILD_TMP, "busybox")
    shutil.rmtree(bd, ignore_errors=True)
    extract(tarball, bd)
    # Statically linked, so there's no runtime glibc-version dependency
    # either way -- but every compile phase goes through the cross
    # toolchain now, so busybox does too, for build-tooling consistency
    # (same GCC 14.2.0/glibc 2.41 toolchain as everything else, not a
    # second untracked host-GCC code path).
    env = dict(os.environ)
    env.pop("CC",     None)
    env.pop("LDFLAGS",None)
    env["PATH"] = f"{CROSS_TOOLCHAIN_BIN}:{env['PATH']}"
    env["ARCH"] = "x86_64"
    env["CROSS_COMPILE"] = f"{CROSS_TRIPLET}-"
    run(["make", "defconfig"], cwd=bd, env=env)
    cfg = os.path.join(bd, ".config")
    with open(cfg) as f: cfg_text = f.read()
    cfg_text = cfg_text.replace("CONFIG_TC=y", "# CONFIG_TC is not set")
    # In-place substitution of the real "not set" line, not a blind append:
    # appending a second, duplicate CONFIG_STATIC=y entry while the original
    # "# CONFIG_STATIC is not set" line was still present got silently
    # dropped by `make oldconfig` (verified directly -- confirmed by
    # `ldd busybox` reporting real shared-lib dependencies afterward,
    # tracing back to the actual kernel panic "No working init found": the
    # dynamically-linked busybox couldn't find its interpreter inside the
    # initrd's own minimal filesystem, so /init could never exec at all).
    # No explicit config-sync step needed at all: unlike Linux's kbuild,
    # busybox 1.36.1's Makefile has no `olddefconfig` target (confirmed --
    # "No rule to make target"), and `oldconfig` is interactive-only and
    # unreliable fed EOF stdin under a non-interactive container run. Going
    # straight from the sed-fixed .config to `make` works: busybox's build
    # system regenerates/validates the config internally as part of the
    # normal build dependency chain. Re-verified end to end -- the build
    # log itself prints "Static linking against glibc..." and the resulting
    # `busybox` binary is confirmed by `ldd` to be "not a dynamic executable".
    cfg_text = cfg_text.replace("# CONFIG_STATIC is not set", "CONFIG_STATIC=y")
    with open(cfg, "w") as f: f.write(cfg_text)
    run(["make", "-j", nproc()], cwd=bd, env=env)

    # Assemble initramfs tree
    init_tree = os.path.join(BUILD_TMP, "live-initramfs")
    shutil.rmtree(init_tree, ignore_errors=True)
    for d in ["bin", "dev", "proc", "sys",
              "mnt/cdrom", "mnt/squashfs", "mnt/overlay", "mnt/rootfs"]:
        ensure(os.path.join(init_tree, d))

    shutil.copy2(os.path.join(bd, "busybox"), os.path.join(init_tree, "bin", "busybox"))
    os.chmod(os.path.join(init_tree, "bin", "busybox"), 0o755)
    for applet in ["sh", "mount", "umount", "mkdir", "ln", "switch_root", "mdev", "chroot", "sleep", "chmod"]:
        link = os.path.join(init_tree, "bin", applet)
        if not os.path.lexists(link):
            symlink("busybox", link)

    # Live init script
    init_script = os.path.join(init_tree, "init")
    with open(init_script, "w") as f:
        f.write(textwrap.dedent("""\
            #!/bin/sh
            mount -t proc  proc  /proc
            mount -t sysfs sysfs /sys
            mount -t devtmpfs devtmpfs /dev 2>/dev/null || mdev -s

            # Find and mount the boot medium (CD-ROM or USB). USB sticks can take a moment
            # to appear, so retry for up to ~20 seconds instead of failing on the first pass.
            found=0
            for try in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
                for dev in /dev/sr0 /dev/sda /dev/sdb /dev/sdc /dev/sdd /dev/sde /dev/sdf; do
                    [ -b "$dev" ] || continue
                    if mount -t iso9660 -o ro "$dev" /mnt/cdrom 2>/dev/null; then
                        [ -f /mnt/cdrom/live/filesystem.squashfs ] && { found=1; break; }
                        umount /mnt/cdrom 2>/dev/null
                    fi
                done
                [ "$found" = 1 ] && break
                sleep 1
            done

            # Mount squashfs read-only base
            mount -t squashfs -o ro /mnt/cdrom/live/filesystem.squashfs /mnt/squashfs

            # overlayfs: tmpfs on top for a writable live session
            mount -t tmpfs tmpfs /mnt/overlay
            mkdir -p /mnt/overlay/upper /mnt/overlay/work
            mount -t overlay overlay \
                -o lowerdir=/mnt/squashfs,upperdir=/mnt/overlay/upper,workdir=/mnt/overlay/work \
                /mnt/rootfs

            # Move mounts into new root
            mkdir -p /mnt/rootfs/dev /mnt/rootfs/proc /mnt/rootfs/sys
            mount --move /dev  /mnt/rootfs/dev
            mount --move /proc /mnt/rootfs/proc
            mount --move /sys  /mnt/rootfs/sys

            # Load the DRM driver for the GPU that is actually present, here in the
            # initramfs (see usr/libexec/smechos-load-gpu in the rootfs).
            chroot /mnt/rootfs /usr/libexec/smechos-load-gpu

            # udev does not apply 60-drm.rules in this build, so open up the DRM nodes
            # directly (kwin_wayland needs them).
            chroot /mnt/rootfs /bin/sh -c 'for n in /dev/dri/card* /dev/dri/renderD*; do [ -e "$n" ] && chmod 666 "$n"; done'

            # Keep the boot medium reachable after switch_root: Calamares' unpackfs reads
            # /mnt/cdrom/live/filesystem.squashfs from inside the live desktop.
            mkdir -p /mnt/rootfs/mnt/cdrom
            mount --move /mnt/cdrom /mnt/rootfs/mnt/cdrom

            exec switch_root /mnt/rootfs /sbin/init
        """))
    os.chmod(init_script, 0o755)

    # Pack initramfs: find | cpio | gzip
    initrd_path = os.path.join(target, "boot", "live-initrd.img")
    ensure(os.path.dirname(initrd_path))
    log("Packing live initramfs...")
    find_proc = subprocess.Popen(
        ["find", ".", "-print0"], cwd=init_tree, stdout=subprocess.PIPE)
    cpio_proc = subprocess.Popen(
        ["cpio", "--null", "--create", "--format=newc"],
        cwd=init_tree, stdin=find_proc.stdout, stdout=subprocess.PIPE)
    find_proc.stdout.close()
    with open(initrd_path, "wb") as out_f:
        gzip_proc = subprocess.Popen(["gzip", "-9"], stdin=cpio_proc.stdout, stdout=out_f)
    cpio_proc.stdout.close()
    gzip_proc.wait(); find_proc.wait(); cpio_proc.wait()
    _record_component_manifest(target, "live-initramfs", target, before_snapshot, pkg_version=BUSYBOX_VER)
    log(f"Live initramfs: {initrd_path}", color=GREEN)

# ── SmechVisor phases ─────────────────────────────────────────────────────────

def phase_install_smechvisord(target):
    log_phase("smechvisord", "Install smechvisord daemon")
    url  = ("https://github.com/Smech-Labs/smechvisord/releases/download/"
            "v0.1.0-alpha/smechvisord")
    dest = os.path.join(target, "usr", "bin", "smechvisord")
    ensure(os.path.dirname(dest))
    download(url, dest)
    os.chmod(dest, 0o755)

    init = os.path.join(target, "etc", "init.d", "smechvisord")
    ensure(os.path.dirname(init))
    with open(init, "w") as f:
        f.write(textwrap.dedent("""\
            #!/sbin/openrc-run
            name="smechvisord"
            command="/usr/bin/smechvisord"
            command_background=true
            pidfile="/run/smechvisord.pid"
            environment="SMECHVISORD_BIND=0.0.0.0:8080"
            environment="SMECHVISORD_WEB_DIR=/usr/share/smechvisord/web"
            depend() { need localmount net.lo; }
        """))
    os.chmod(init, 0o755)
    log("smechvisord installed.", color=GREEN)


# ── ISO builders ──────────────────────────────────────────────────────────────

def _grub_mkrescue(iso_path, work_dir, grub_cfg, files, label, target):
    ensure(work_dir)
    grub_dir = os.path.join(work_dir, "boot", "grub")
    ensure(grub_dir)
    with open(os.path.join(grub_dir, "grub.cfg"), "w") as f:
        f.write(grub_cfg)
    for src_path, rel_dst in files:
        dst = os.path.join(work_dir, rel_dst)
        ensure(os.path.dirname(dst))
        if os.path.isfile(src_path):
            shutil.copy2(src_path, dst)
        elif os.path.isdir(src_path):
            shutil.copytree(src_path, dst, dirs_exist_ok=True)
        else:
            log(f"Warning: {src_path} not found, skipping from ISO", color=YELLOW)

    # Prefer the GRUB phase_grub() built from real upstream source into the
    # target rootfs, over the container's own distro-packaged grub-mkrescue.
    # Using the system binary here was a real bug, not a style choice: it
    # meant every boot ISO's actual bootloader (bootx64.efi, core.img, every
    # .mod file) was verbatim Debian/Ubuntu grub-pc-bin/grub-efi-amd64-bin
    # content, while phase_grub's from-source build sat unused in
    # {target}/usr doing nothing except serving the *installed* system's own
    # update-grub later. This script was configured with --prefix={target}/usr
    # for both the "pc" and "efi" platforms into the SAME prefix, so its
    # baked-in pkglibdir already resolves to {target}/usr/lib/grub/{i386-pc,
    # x86_64-efi} with no extra -d/--directory flag needed.
    source_built = os.path.join(target, "usr", "bin", "grub-mkrescue")
    if os.path.isfile(source_built):
        mkrescue = source_built
    else:
        mkrescue = shutil.which("grub-mkrescue") or shutil.which("grub2-mkrescue")
        if mkrescue:
            log(f"WARNING: {source_built} not found -- falling back to the "
                f"distro-packaged {mkrescue}. The resulting ISO's bootloader "
                f"will be Debian/Ubuntu binaries, not SmechOS's own build.",
                color=YELLOW)
    if not mkrescue:
        err("grub-mkrescue not found (neither the from-source build nor a "
            "system fallback). Run phase_grub first, or install grub-pc-bin.")
    run([mkrescue, "-o", iso_path, work_dir, "--", "-volid", label])

    import hashlib
    h = hashlib.sha256()
    with open(iso_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    mb = os.path.getsize(iso_path) // 1_048_576
    log(f"ISO: {iso_path} ({mb} MB)", color=GREEN)
    log(f"SHA-256: {h.hexdigest()}", color=GREEN)

def phase_iso_install_smechvisor(target):
    log_phase("iso-smechvisor", "Build SmechVisor install ISO")
    work = os.path.join(BUILD_TMP, "iso-smechvisor")
    shutil.rmtree(work, ignore_errors=True)
    _grub_mkrescue("/tmp/smechvisor-install.iso", work,
        textwrap.dedent("""\
            set timeout=5
            set default=0
            menuentry "Install SmechVisor" {
                linux /boot/vmlinuz quiet loglevel=3
                initrd /boot/initrd.img
            }
        """),
        [(os.path.join(target, "boot", "vmlinuz"), "boot/vmlinuz")],
        "SMECHVISOR_INSTALL", target)

def phase_iso_shim(target):
    log_phase("iso-shim", "Build SmechVisor deploy shim ISO")
    # The shim binary is built separately as the smechvisor-shim Rust crate
    shim_crate = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "repo-packs-smechvisor-shim"
    )
    shim_bin = os.path.join(shim_crate, "target", "release", "smechvisor-shim")
    if not os.path.exists(shim_bin):
        log("Building smechvisor-shim Rust crate...")
        run(["cargo", "build", "--release"], cwd=shim_crate)

    work = os.path.join(BUILD_TMP, "iso-shim")
    shutil.rmtree(work, ignore_errors=True)
    shim_dir = os.path.join(work, "shim")
    ensure(shim_dir)

    init = os.path.join(shim_dir, "smechvisor-shim-init")
    with open(init, "w") as f:
        f.write(textwrap.dedent("""\
            #!/bin/sh
            mount -t proc  none /proc
            mount -t sysfs none /sys
            mount -t devtmpfs none /dev
            mkdir -p /dev/pts /dev/shm /mnt/target
            echo "nameserver 1.1.1.1" > /etc/resolv.conf
            dhcpcd -t 20 2>/dev/null &
            exec /shim/smechvisor-shim
        """))
    os.chmod(init, 0o755)

    _grub_mkrescue("/tmp/smechvisor-deploy-shim.iso", work,
        textwrap.dedent("""\
            set timeout=0
            set default=0
            menuentry "SmechVisor Deploy Shim" {
                linux /boot/vmlinuz init=/shim/smechvisor-shim-init quiet
                initrd /boot/initrd.img
            }
        """),
        [
            (os.path.join(target, "boot", "vmlinuz"), "boot/vmlinuz"),
            (shim_bin, "shim/smechvisor-shim"),
        ],
        "SMECHVISOR_SHIM", target)

def _debake_tree(target):
    """Remove the build-root path that ended up inside runtime files.

    Many phases install with --prefix={target}/usr, so the staging path is
    compiled into binaries (RPATHs, default data and locale dirs, helper
    paths) and into scripts (shebangs, prefix variables). The path does not
    exist on the installed system, so e.g. libxkbcommon could not find its
    keymaps and KWin exited. Fixing every build to use --prefix=/usr with
    DESTDIR is the real cure; until then this pass cleans the result.

    ELF files: the path is replaced by the same number of slashes, so every
    string keeps its offset (tail-merged string literals stay valid) and
    "////...//usr/share/X11/xkb" still resolves to /usr/share/X11/xkb.
    Text files: the path is simply removed.
    Build-time metadata (pkg-config, CMake, qmake, headers, SBOMs) keeps the
    path on purpose: later cross-builds resolve libraries through it.
    Idempotent.
    """
    prefix = target.rstrip("/").encode()
    slashes = b"/" * len(prefix)
    skip_dirs = ("usr/include", "usr/lib/pkgconfig", "usr/share/pkgconfig", "usr/lib/cmake",
                 "usr/share/cmake", "usr/mkspecs", "usr/sbom", "usr/share/doc", "usr/share/man",
                 "usr/share/info", "usr/lib/debug", "lib/modules", "usr/lib/modules",
                 "lib/firmware", "usr/lib/firmware", "var/lib", "proc", "sys", "dev", "mnt")
    skip_suffix = (".pc", ".cmake", ".la", ".prl", ".pri", ".spdx", ".h", ".hpp", ".a", ".o")
    elf_n = txt_n = 0
    for d, dirs, files in os.walk(target):
        rd = os.path.relpath(d, target)
        if rd.startswith(skip_dirs):
            dirs[:] = []
            continue
        for f in files:
            if f.endswith(skip_suffix):
                continue
            path = os.path.join(d, f)
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            try:
                if os.path.getsize(path) > 200_000_000:
                    continue
                with open(path, "rb") as fh:
                    data = fh.read()
            except OSError:
                continue
            if prefix not in data:
                continue
            is_elf = data[:4] == b"\x7fELF"
            if is_elf:
                new = data.replace(prefix, slashes)
            elif b"\x00" not in data[:4096]:
                new = data.replace(prefix, b"")
            else:
                continue
            mode = os.stat(path).st_mode
            os.chmod(path, mode | 0o200)
            with open(path, "r+b") as fh:
                fh.write(new)
                fh.truncate(len(new))
            os.chmod(path, mode)
            if is_elf:
                elf_n += 1
            else:
                txt_n += 1
    log(f"debake: removed the build path from {elf_n} binaries and {txt_n} text files.",
        color=GREEN)


def phase_debake(target):
    """Strip the build-root path out of runtime files (see _debake_tree)."""
    log_phase("debake", "Remove the build path baked into runtime binaries and scripts")
    _debake_tree(target)


def phase_iso_live_smechos(target):
    """Build a SmechOS KDE Plasma live ISO (squashfs + overlayfs + Calamares)."""
    log_phase("iso-live", "Build SmechOS KDE Plasma live ISO")
    _debake_tree(target)
    # NOT /tmp: this build always runs inside an ephemeral `podman run --rm`
    # container whose /tmp is discarded the instant it exits -- same bug
    # class already fixed once for phase_bundle_packages's output path.
    iso_out = os.path.join(os.path.dirname(target.rstrip("/")), "smechos-iso-output")
    ensure(iso_out)
    squashfs_path = os.path.join(iso_out, "smechos-filesystem.squashfs")
    iso_path      = os.path.join(iso_out, "smechos-plasma-live.iso")
    work          = os.path.join(BUILD_TMP, "iso-live")
    shutil.rmtree(work, ignore_errors=True)

    live_dir = os.path.join(work, "live")
    ensure(live_dir)

    # Regenerate the dynamic linker cache against the final target rootfs.
    # Confirmed directly (real boot + a custom kwin_wayland wrapper that
    # captured its stdout/stderr): /etc/ld.so.cache never existed in this
    # rootfs at all -- ldconfig's own binary gets copied into the target for
    # later runtime use (see phase_bootstrap_userland_glibc) but was never
    # actually RUN against the target during the build. Without the cache,
    # dlopen() of a bare soname (e.g. Mesa's DRI loader pulling in
    # libLLVM.so.18.1) can't find anything outside the dynamic linker's tiny
    # hardcoded default search list, even when the file is physically
    # present under /usr/lib/x86_64-linux-gnu -- that path is only ever
    # searched via the cache. This is what silently broke Mesa's GBM/DRI
    # loading and, by extension, kwin_wayland, independent of whatever
    # library files are actually present. Do this last, right before
    # packing, so it reflects every phase's final library set regardless of
    # which phases actually ran (stamp-skipped or not).
    # Re-run right before the cache is built: a phase re-run after
    # replace-shadowed-libs (e.g. --phase kde) can bring a shadowed pair back.
    _replace_shadowed_container_libs(target)
    ld_so_conf = os.path.join(target, "etc", "ld.so.conf")
    ld_so_conf_d = os.path.join(target, "etc", "ld.so.conf.d")
    ensure(ld_so_conf_d)
    if not os.path.exists(ld_so_conf):
        with open(ld_so_conf, "w") as f:
            f.write("include /etc/ld.so.conf.d/*.conf\n")
    multiarch_conf = os.path.join(ld_so_conf_d, f"{MULTIARCH_TRIPLET}.conf")
    if not os.path.exists(multiarch_conf):
        with open(multiarch_conf, "w") as f:
            f.write(f"/usr/local/lib\n/usr/lib/{MULTIARCH_TRIPLET}\n/lib/{MULTIARCH_TRIPLET}\n")
    # The image's own ldconfig (static-pie, cross toolchain glibc 2.41) runs
    # on the build machine too, so the cache is made by the same version
    # that maintains it at runtime. Host ldconfig only as a fallback.
    ldconfig = os.path.join(target, "usr", "sbin", "ldconfig")
    if not (os.path.isfile(ldconfig) and _is_cross_built(ldconfig)):
        ldconfig = shutil.which("ldconfig")
        if not ldconfig:
            err("ldconfig not found -- needed to seed the target's ld.so.cache.")
        log(f"target ldconfig missing or not cross-built; using host {ldconfig}", color=YELLOW)
    run([ldconfig, "-r", target], check=False)
    log("Regenerated ld.so.cache against the final target rootfs.", color=GREEN)

    # The build chowns files back to the invoking user, so /var, /bin, /dev
    # and much of /etc end up as uid 1000 in the image. systemd-tmpfiles then
    # refuses "unsafe path transitions" (e.g. /var owned by a user, /var/lib
    # by root) and never creates /var/lib/plasmalogin, which kills the greeter.
    # Everything outside /home belongs to root in the shipped image.
    _build_uid = os.stat(os.path.join(target, "home", "smech")).st_uid \
        if os.path.isdir(os.path.join(target, "home", "smech")) else os.getuid()
    if _build_uid != 0:
        run(["find", target, "-xdev", "-uid", str(_build_uid),
             "-not", "-path", f"{target}/home", "-not", "-path", f"{target}/home/*",
             "-exec", "chown", "-h", "root:root", "{}", "+"], check=False)
        log("Reset build-user-owned files outside /home to root:root.", color=GREEN)

    # Squashfs the target root (exclude /boot — kernel lives separately in the ISO)
    log("Creating squashfs of root filesystem (this takes a while)...")
    if os.path.exists(squashfs_path):
        os.remove(squashfs_path)
    mksquashfs = shutil.which("mksquashfs")
    if not mksquashfs:
        err("mksquashfs not found. Install squashfs-tools.")
    # -Xdict-size 100% (once used for maximum XZ compression) silently
    # corrupts small-file content on this ~1.8GB rootfs -- confirmed directly:
    # rebuilding identical content with plain "-comp xz" (squashfs-tools'
    # sane default dict size) or "-comp gzip" both correctly captured
    # /etc/passwd edits (474 bytes, verified via mount+cat+wc), while
    # "-Xdict-size 100%" reproducibly wrote back a stale 3-line/~150-byte
    # version every single time across many rebuilds. Root cause not
    # isolated further (likely a squashfs-tools bug or resource limit at
    # that extreme a dictionary size for a filesystem this large), but the
    # fix is simply not to use it -- default XZ dict sizing still compresses
    # well and doesn't corrupt data.
    # One exclude FILE for everything: with squashfs-tools, `-ef` is silently
    # ignored when `-e` is also given (verified), so /boot goes in the file too.
    _sq_excludes = [os.path.join(target, "boot")]
    if os.environ.get("SMECH_KEEP_DEV") != "1":
        _dev_list = _dev_exclusions(target)
        _sq_excludes += _dev_list
        log(f"Leaving {len(_dev_list)} development path(s) out of the image "
            f"(headers, static libs, pkg-config/CMake metadata; see _is_dev_rel). "
            f"They ship in the -dev packages.", color=GREEN)
    _ef = os.path.join(BUILD_TMP, "squashfs-excludes.txt")
    with open(_ef, "w") as f:
        f.write("\n".join(_sq_excludes) + "\n")
    run([mksquashfs, target, squashfs_path,
         "-comp", "xz",
         "-ef", _ef,
         "-noappend"])
    shutil.copy2(squashfs_path, os.path.join(live_dir, "filesystem.squashfs"))

    grub_cfg = textwrap.dedent("""\
        set timeout=10
        set default=0

        menuentry "SmechOS KDE Plasma (Live)" {
            linux  /boot/vmlinuz boot=live modprobe.blacklist=virtio_gpu plymouth.enable=0 systemd.show_status=1 loglevel=3 i915.enable_psr=0 i915.enable_fbc=0
            initrd /boot/live-initrd.img
        }
        menuentry "SmechOS KDE Plasma (Live, nomodeset)" {
            linux  /boot/vmlinuz boot=live modprobe.blacklist=virtio_gpu nomodeset plymouth.enable=0 systemd.show_status=1 loglevel=3
            initrd /boot/live-initrd.img
        }
        menuentry "Install SmechOS (Calamares)" {
            linux  /boot/vmlinuz boot=live modprobe.blacklist=virtio_gpu calamares=1 plymouth.enable=0 systemd.show_status=1 loglevel=3 i915.enable_psr=0 i915.enable_fbc=0
            initrd /boot/live-initrd.img
        }
        menuentry "SmechOS KDE Plasma (Live, debug console)" {
            linux  /boot/vmlinuz boot=live modprobe.blacklist=virtio_gpu console=ttyS0,115200n8 console=tty0 loglevel=7 systemd.log_level=debug i915.enable_psr=0 i915.enable_fbc=0
            initrd /boot/live-initrd.img
        }
    """)

    _grub_mkrescue(iso_path, work, grub_cfg,
        [
            (os.path.join(target, "boot", "vmlinuz"),       "boot/vmlinuz"),
            (os.path.join(target, "boot", "live-initrd.img"), "boot/live-initrd.img"),
        ],
        "SMECHOS_LIVE", target)
    log(f"SmechOS Plasma Live ISO ready: {iso_path}", color=GREEN)

# ── Build profiles ────────────────────────────────────────────────────────────

SMECHVISOR_PHASES = [
    # musl was dropped (2026-10-16): smechvisor never touched Qt6/Mesa/KDE,
    # so there was no real reason to carry a second libc track just for
    # this profile's kernel+grub+smechvisord -- glibc + the same cross
    # toolchain everything else uses now. See SABI.md.
    ("userland-glibc", phase_bootstrap_userland_glibc, "Bootstrap GNU userland against glibc (cross)"),
    ("etc",         phase_write_etc,            "Write /etc skeleton"),
    ("openrc",      phase_openrc,               "Deploy OpenRC"),
    ("inittab",     phase_inittab,              "Write inittab"),
    ("kernel",      phase_kernel,               f"Compile Linux {LINUX_VER}"),
    ("grub",        phase_grub,                 "Compile GRUB 2.12 EFI + BIOS"),
    ("smechvisord", phase_install_smechvisord,  "Install smechvisord + OpenRC service"),
]

SMECHOS_PLASMA_LIVE_PHASES = [
    ("userland-glibc",  phase_bootstrap_userland_glibc, "Bootstrap GNU userland against glibc (cross)"),
    ("etc",             phase_write_etc,                 "Write /etc skeleton"),
    # cmake-bootstrap + cross-deps moved ahead of systemd (not just ahead of
    # mesa, which is as far earlier as this list used to move them):
    # phase_systemd's cross-build genuinely needs libkmod/PAM/xkbcommon/zstd
    # from this same dependency chain too -- confirmed directly on RC4's
    # first from-scratch smechos-plasma-live cross-compile run against a
    # truly fresh target ("libkmod.h", "security/pam_appl.h",
    # "xkbcommon/xkbcommon.h", "zstd.h: No such file or directory", all
    # inside src/shared and the udev/locale/pam_systemd callers that include
    # it). SMECHOS_RC4_MINIMAL_PHASES already orders this correctly (see its
    # own comment, right above that list) -- this list just never got the
    # same fix ported over, and that gap is exactly what broke RC4's
    # Plasma 6.8 systemd phase. CMake-bootstrap moved with it since
    # cross-deps' own SPIRV-Tools sub-build needs real cmake.
    ("cmake-bootstrap",    phase_cmake_bootstrap,        f"Bootstrap CMake {CMAKE_BOOTSTRAP_VER}"),
    ("cross-deps",         phase_cross_deps,             "Cross-build Mesa/Qt6 dependency chain (zlib..dbus) -- systemd needs zstd/kmod/pam/xkbcommon from it too"),
    ("systemd",         phase_systemd,                   "Cross-build systemd (with libcap and util-linux)"),
    ("dbus-systemd",    phase_dbus_systemd,              "Rebuild dbus with systemd support"),
    ("glib",           phase_glib,                      f"Cross-build glib {GLIB_VER}"),
    ("netlibs",        phase_netlibs,                   "Cross-build libnl3 and libndp"),
    ("gnutls",         phase_gnutls,                    "Cross-build the gnutls chain"),
    ("iwd",            phase_iwd,                       "Cross-build ncurses, readline, ell, iwd and iw"),
    ("tui",            phase_tui,                       "Cross-build slang, popt and newt"),
    ("networkmanager", phase_networkmanager,            "Cross-build NetworkManager with the IWD backend"),
    ("polkit",          phase_polkit,                    "Cross-build duktape + polkit"),
    ("rust",            phase_rust,                      "Cross-build rustc + cargo + std for the SmechOS triple"),
    ("libsolv",            phase_libsolv,                "Cross-build libsolv (dependency solver for spk)"),
    ("spk",             phase_spk,                       "Build spk from source for the SmechOS triple"),
    ("alsa",            phase_alsa,                      "Cross-build alsa-lib"),
    ("xsm",             phase_xsm,                       "Cross-build libICE and libSM"),
    # wayland + wayland-protocols before gtk3 too: gtk3 is built with its
    # Wayland backend (wayland-client, wayland-protocols); they only need
    # cross-deps' expat/libffi/libxml2. Mesa (later) still finds them.
    ("wayland",            phase_wayland,                f"Build wayland {WAYLAND_VER}"),
    ("wayland-protocols",  phase_wayland_protocols,      f"Build wayland-protocols {WAYLAND_PROTO_VER}"),
    # libglvnd before gtk3: libepoxy (built at the start of phase_gtk3, which
    # gtk3 needs) requires its GL/EGL headers. It only needs cross-deps' X libs.
    ("libglvnd",       phase_libglvnd,                  "Cross-build libglvnd (GL/EGL/GLX dispatch)"),
    ("image-cross-deps", phase_image_cross_deps,        "Cross-build libjpeg-turbo, libpng, libtiff"),
    ("gtk3",            phase_gtk3,                      "Cross-build GTK3 stack (cairo, pango, gtk3)"),
    ("systemd-config",  phase_systemd_configure,         "Configure baseline systemd state"),
    ("locale",          phase_locale,                    "Generate en_US.UTF-8 locale"),
    ("grub",            phase_grub,                      "Compile GRUB 2.12 EFI + BIOS"),
    # wayland/wayland-protocols/libinput moved ahead of mesa: Mesa's own
    # cross-configure requires `Run-time dependency wayland-client found`
    # (confirmed directly in isolated verification -- Mesa's meson build
    # genuinely queries for an already-installed wayland-client, not just
    # wayland-protocols, which it *can* self-provide as a meson subproject
    # fallback when missing). Building Wayland after Mesa, as this list
    # previously had it, meant Mesa's cross-build would never actually find
    # it.
    ("libinput",           phase_libinput,               f"Build libinput {LIBINPUT_VER}"),
    ("desktop-cross-deps", phase_desktop_cross_deps,     "Cross-build openssl, bzip2, hunspell, libical, libsecret, libva, zxing-cpp"),
    ("media-cross-deps",   phase_media_cross_deps,       "Cross-build libvpx, ffmpeg 6.1, FreeRDP 3 (server)"),
    ("icu",                phase_icu,                    f"Cross-build ICU {ICU_VER}"),
    ("mesa",            phase_mesa,                      "Compile Mesa stack"),
    ("qt-deps",         phase_qt_deps,                   "Compile Qt6 modules"),
    # libeis skipped: gitlab releases require auth; not in kwin's REQUIRED list (EIS feature optional)
    ("kwin-cross-deps",    phase_kwin_cross_deps,        "Cross-build lcms2, libxcvt, libXtst, libxkbfile, libgudev, libwacom"),
    ("extra-cross-deps",   phase_extra_cross_deps,       "Cross-build libxslt, XScrnSaver, qrencode, lmdb, libarchive, ModemManager, pipewire, opencv"),
    ("sound",              phase_sound,                  "Cross-build WirePlumber and install ALSA UCM configuration"),
    ("rest-cross-deps",    phase_rest_cross_deps,        "Cross-build gcrypt, canberra, pulse, pcap, sensors, tesseract, plymouth, dmtx, yaml, stemmer, sqlite, curl"),
    ("flatpak-fwupd-cross-deps", phase_flatpak_fwupd_cross_deps, "Cross-build ostree, flatpak, fwupd (+ xz, fuse3, json-glib, gpgme, libxmlb, AppStream, libusb, libjcat)"),
    ("xdg-desktop-portal", phase_xdg_desktop_portal,      f"Cross-build xdg-desktop-portal {XDG_DESKTOP_PORTAL_VER}"),
    ("final-cross-deps",   phase_final_cross_deps,       "Cross-build libXt, libXmu, xrdb, libcups (libcups only), libparted"),
    ("kde",                phase_kde,                    "Compile KDE Frameworks + Plasma"),
    ("plasma-configure",phase_plasma_configure,          "Configure display manager (PLM, fallback SDDM)"),
    ("plymouth-splash",phase_plymouth_splash,            "Install the SmechOS Plymouth boot splash"),
    ("kwin-deps",       phase_kwin_deps,                 "Check KWin runtime libs are cross-built"),
    ("xwayland-deps",   phase_xwayland_deps,             "Cross-build Xwayland + xkbcomp (+ xkb data)"),
    ("qt6uitools",      phase_qt6uitools,                "Ensure Qt6UITools present"),
    ("kernel",          phase_kernel,                    f"Compile Linux {LINUX_VER}"),
    ("firmware",        phase_firmware,                  "Bundle full linux-firmware tree"),
    ("patch-metadata",  phase_patch_metadata,            "Patch metadata for SmechOS branding"),
    ("discover",        phase_plasma_discover,           "Compile Plasma Discover + PackageKit"),
    ("python",          phase_python,                    f"Cross-build CPython {PYTHON_VER} (Calamares job modules)"),
    ("sudo",            phase_sudo,                      "Cross-build sudo (PAM)"),
    ("upower",          phase_upower,                    "Cross-build libgudev + UPower"),
    ("rsync",           phase_rsync,                     f"Cross-build rsync {RSYNC_VER}"),
    ("squashfs-tools",  phase_squashfs_tools,            f"Cross-build squashfs-tools {SQUASHFS_TOOLS_VER}"),
    ("dosfstools",      phase_dosfstools,                f"Cross-build dosfstools {DOSFSTOOLS_VER}"),
    ("shadow",          phase_shadow,                    f"Cross-build shadow {SHADOW_VER} (no SELinux/audit)"),
    ("hwdata",          phase_hwdata,                    f"Install hwdata {HWDATA_VER} (PCI/USB IDs)"),
    ("pciutils",        phase_pciutils,                  f"Cross-build pciutils {PCIUTILS_VER} (lspci)"),
    ("libusb",          phase_libusb,                    f"Cross-build libusb {LIBUSB_VER}"),
    ("usbutils",        phase_usbutils,                  f"Cross-build usbutils {USBUTILS_VER} (lsusb)"),
    ("wireless-regdb",  phase_wireless_regdb,            f"Install wireless-regdb {WIRELESS_REGDB_VER}"),
    ("calamares",       phase_calamares,                 "Build Calamares graphical installer"),
    ("firefox",         phase_firefox,                   "Build Firefox from source (cross-compiled)"),
    ("live-initramfs",  phase_live_initramfs,            "Build busybox live initramfs"),
    ("container-fallback", phase_container_fallback,     "Audit/prune unused build-container library copies"),
    ("replace-shadowed-libs", phase_replace_shadowed_libs, "Let cross-built libs replace same-SONAME container copies"),
    ("debake",          phase_debake,                    "Remove the build path baked into runtime files"),
    ("bundle",          phase_bundle_packages,           "Bundle output into spk-installable .tar.xz packages"),
    ("bundle-spkg",     phase_bundle_spkg_packages,      "Emit per-component .spkg packages from recorded manifests"),
]

# A boot-to-shell base system, no desktop at all: the same systemd/glibc
# track smechos-plasma-live is on (not SMECHVISOR_PHASES' glibc/OpenRC
# track), just stopping before any phase that exists only to serve KDE/Mesa/Qt
# (wayland, mesa, qt-deps, kde, plasma-configure, kwin-deps, xwayland-deps,
# qt6uitools, discover, calamares, firefox, live-initramfs).
#
# cmake-bootstrap + cross-deps ARE included even though cross-deps' own
# docstring only mentions Mesa/Qt6: phase_systemd's cross-build genuinely
# needs zstd from that same chain too (confirmed directly -- "zstd.h: No
# such file or directory" on a truly fresh target, since the code's own
# comment on -Dzstd already said "already cross-built" without zstd ever
# actually having a path to get there in this profile). The full
# cross-deps phase builds far more than systemd needs (X11/Wayland/Vulkan
# libs included), but reusing the one already-proven dependency chain is
# lower-risk than inventing an untested minimal-only meson-flag branch in
# shared phase_systemd code.
#
# Originally built to prove SmechInstall's real device-install path against a
# genuine RC4-track rootfs, not a marker-file stand-in. SmechInstall has since
# been abandoned; this stays as the small RC4-track rootfs for boot tests.
SMECHOS_RC4_MINIMAL_PHASES = [
    ("userland-glibc",  phase_bootstrap_userland_glibc, "Bootstrap GNU userland against glibc (cross)"),
    ("etc",             phase_write_etc,                 "Write /etc skeleton"),
    ("cmake-bootstrap",  phase_cmake_bootstrap,          f"Bootstrap CMake {CMAKE_BOOTSTRAP_VER}"),
    ("cross-deps",       phase_cross_deps,               "Cross-build Mesa/Qt6 dependency chain (zlib..dbus) -- systemd needs zstd from it"),
    ("systemd",         phase_systemd,                   "Cross-build systemd (with libcap and util-linux)"),
    ("systemd-config",  phase_systemd_configure,         "Configure baseline systemd state"),
    ("locale",          phase_locale,                    "Generate en_US.UTF-8 locale"),
    ("grub",            phase_grub,                      "Compile GRUB 2.12 EFI + BIOS"),
    ("kernel",          phase_kernel,                    f"Compile Linux {LINUX_VER}"),
    ("patch-metadata",  phase_patch_metadata,            "Patch metadata for SmechOS branding"),
]

PROFILES = {
    "smechvisor":          SMECHVISOR_PHASES,
    "smechos-plasma-live": SMECHOS_PLASMA_LIVE_PHASES,
    "smechos-rc4-minimal": SMECHOS_RC4_MINIMAL_PHASES,
}

ISO_BUILDERS = {
    ("smechvisor",          "install"): phase_iso_install_smechvisor,
    ("smechvisor",          "shim"):    phase_iso_shim,
    ("smechos-plasma-live", "live"):    phase_iso_live_smechos,
}

# ── CLI ───────────────────────────────────────────────────────────────────────

def cmd_list(profile):
    phases = PROFILES[profile]
    print(f"\n{BOLD}Phases for '{profile}':{R}\n")
    for i, (name, _, desc) in enumerate(phases, 1):
        print(f"  {GREEN}{i:2}. {name:<22}{R} {desc}")
    print()

def cmd_build(profile, target, only_phase=None):
    global PLASMA_VER, KF6_VER, PLASMA_URL, KF6_URL
    # Always resolve KDE versions from the mirror so the build never uses EoL releases
    _plasma_ver, _kf6_minor, _kf6_ver = _resolve_kde_versions()
    PLASMA_VER = _plasma_ver
    KF6_VER    = _kf6_ver
    PLASMA_URL = f"https://download.kde.org/stable/plasma/{PLASMA_VER}"
    KF6_URL    = f"https://download.kde.org/stable/frameworks/{_kf6_minor}"

    phases = PROFILES[profile]
    ensure(BUILD_TMP)
    if only_phase:
        matches = [(n, fn, d) for n, fn, d in phases if n == only_phase]
        if not matches:
            err(f"Unknown phase '{only_phase}' for '{profile}'. "
                f"Valid: {[n for n,_,_ in phases]}")
        phases = matches

    start = time.time()
    print(f"\n{MAGENTA}{BOLD}{'='*64}{R}")
    print(f"{MAGENTA}{BOLD}  spk-compile v{VERSION}  |  {profile}  |  target: {target}{R}")
    print(f"{MAGENTA}{BOLD}  KDE Plasma {PLASMA_VER}  |  KF6 {KF6_VER}{R}")
    print(f"{MAGENTA}{BOLD}{'='*64}{R}\n")

    for name, fn, desc in phases:
        if not only_phase and _phase_done(profile, name):
            log(f"'{name}' already built — skipping (delete {STAMP_DIR}/{profile}-{name}.done to rebuild)", color=YELLOW)
            continue
        t0 = time.time()
        fn(target)
        _mark_done(profile, name)
        log(f"'{name}' done in {time.time()-t0:.1f}s", color=GREEN)

    log(f"BUILD COMPLETE: {profile} in {time.time()-start:.0f}s", color=GREEN)

def cmd_iso(profile, iso_type, target):
    key = (profile, iso_type)
    if key not in ISO_BUILDERS:
        err(f"No ISO builder for '{profile} --iso {iso_type}'. "
            f"Valid: {[f'{p}/{t}' for p,t in ISO_BUILDERS]}")
    ensure(BUILD_TMP)
    ISO_BUILDERS[key](target)

def main():
    parser = argparse.ArgumentParser(
        prog="spk-compile",
        description="SmechOS/SmechVisor sovereign build orchestrator (Project SmechDeployV2)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
            Examples:
              python3 spk-compile.py smechvisor
              python3 spk-compile.py smechos-plasma-live
              python3 spk-compile.py smechos-plasma-live --phase kde
              python3 spk-compile.py smechvisor --iso shim
              python3 spk-compile.py smechos-plasma-live --iso live
              python3 spk-compile.py --list smechos-plasma-live
        """))

    parser.add_argument("profile", nargs="?", choices=list(PROFILES))
    parser.add_argument("--target", default=DEFAULT_TARGET,
                        help=f"Target root (default: {DEFAULT_TARGET})")
    parser.add_argument("--phase", metavar="PHASE")
    parser.add_argument("--iso",   metavar="TYPE", choices=["install", "shim", "live"])
    parser.add_argument("--list",  metavar="PROFILE", choices=list(PROFILES),
                        dest="list_profile")
    parser.add_argument("--version", action="store_true")

    args = parser.parse_args()

    if args.version:
        print(f"spk-compile {VERSION}")
        sys.exit(0)
    if args.list_profile:
        cmd_list(args.list_profile)
        sys.exit(0)
    if not args.profile:
        parser.print_help()
        sys.exit(1)
    if args.iso:
        cmd_iso(args.profile, args.iso, args.target)
    else:
        cmd_build(args.profile, args.target, only_phase=args.phase)

if __name__ == "__main__":
    main()
