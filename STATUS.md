# RC4 cross-compile conversion: status

Branch `rc4-cross-live-boot`, based on `cloud/cross-compile-brief` (main
`0e9cae3` plus the brief). Legend:

- **converted**: the code change is on this branch;
- **built**: someone watched it build on a real build root;
- **boot-tested**: the ISO reached the stated point in QEMU;
- **untested**: none of the above has happened yet.

Built for real so far (by the local agent, on the maintainer's laptop with the RC4
toolchain), all with `.comment` = crosstool-NG GCC 14.2.0: **glib 2.80.5**, **kwin-cross-deps**
(lcms2, libxcvt, libXi, libXtst, libxkbfile, libepoxy, libgudev, libwacom), **desktop-cross-deps**
(openssl, bzip2, hunspell, libical, libsecret, libva, zxing-cpp). The real-root report-mode
`replace-shadowed-libs` run confirmed the R1 fixes (134 replaced, 4 ncurses kept).
Nothing has been boot-tested yet. The cloud agent has no toolchain, no build root
and no KVM (see `COLLAB/README.md`).

## Corrections to the brief (verified by reading `spk-compile.py` at 0e9cae3)

The brief's summary predates a lot of work already on `main`:

- `active_env()` → `build_env_glibc()` no longer means "native container
  gcc". Since 0e9cae3 `build_env_glibc()` sets `CC`/`CXX` to
  `x86_64-smechos-linux-gnu-gcc/g++` and calls `err()` if they are missing.
  It has no host-gcc fallback.
- A static call-graph pass (every phase function, followed transitively)
  shows nearly every compiling phase in `smechos-plasma-live` already reaches
  a cross env (`_cross_deps_env`, `_qt6_cross_env`) or a cross file
  (`_meson_cross_file`, `_cmake_cross_toolchain_file`). Exceptions, still to
  review: `rust`, `spk`, `kernel`, `grub`, `xwayland-deps`, `firefox`,
  `live-initramfs`.
- The remaining container leakage is **copied files**, not the compiler:
  1. `_bootstrap_glibc_runtime` copies the container's entire
     `/usr/lib/x86_64-linux-gnu` (minus a deny-list) into the target. This is
     where the 879 no-provenance ELF files come from.
  2. About 40 one-off "copy .so/.pc/headers from the container" blocks,
     mostly in `phase_kde`, plus `kwin-deps`, `discover`, `qt6uitools` and
     `systemd`.
  3. Because `ld.so.conf` lists the multiarch dir first, copies from (1)
     **shadow** newer cross builds that have the same SONAME. This has been
     patched five times, one library at a time.
- `phase_kde`'s own comment says the missing `kcm_kwinoptions.so` was also
  caused by a missing XInput2 header breaking the libkwin link. So the
  exe_wrapper was probably not the only cause (brief, open item 1).
- The rootfs inventory lists `/opt/google/chrome` (Chrome, not in any
  manifest). Firefox also ships `libmozinference.so` and
  `libonnxruntime.so`. Both conflict with the brief's "no cloud AI services
  or telemetry" rule. Flagged for the maintainer; not touched here.

## Items on this branch

| # | Item | Converted | Built | Boot-tested | Verified so far |
|---|---|---|---|---|---|
| 1 | `_replace_shadowed_container_libs()` + phase `replace-shadowed-libs` + ISO-time call | yes (9079e6b) | n/a | no | `tests/test_replace_shadowed_libs.py`: 5 tests on synthetic ELFs, with `ldconfig -r` resolution checked before and after. Real build root: pending (R1) |
| 2 | Phase `kwin-cross-deps` (lcms2 2.16, libxcvt 0.1.2, libXi 1.8.2, libXtst 1.2.5, libxkbfile 1.1.3, libepoxy 1.5.10). `phase_kde`'s six container-copy blocks replaced by `_require_cross_pkgconfig()` | yes (b7ad8d4) | **no** (native smoke build only, see right) | no | Options checked against the upstream tarballs. **Native** host-gcc smoke build of all six with the phase's exact flags in `smechdeploy:unstable-0e9cae3`: all rc=0, `.pc` names and libdirs as expected. `tests/test_require_cross_pkgconfig.py`: 4 tests. Cross build: pending (R2) |
| 3 | Phase `glib` (2.80.5, after `dbus-systemd`). `_meson_cross_file()` pins the build machine's glib tools in `[binaries]`. libgudev 238 + libwacom 2.13.0 added to `kwin-cross-deps`; `phase_kde`'s wacom/gudev copy blocks replaced by the check | yes (32e210d) | **glib: yes** (R3, local); gudev/wacom: no | no | Options checked against the tarballs. **Fake-cross** build in `smechdeploy:unstable-0e9cae3`: meson in cross mode with the generated cross file, but host gcc standing in for the cross compiler. glib rc=0, then libgudev and libwacom against it rc=0. Real cross build and consumer rebuilds: pending (R3) |
| 4 | Phase `desktop-cross-deps` (openssl 3.0.16, bzip2 1.0.8, hunspell 1.7.2, libical 3.0.18, libsecret 0.21.4, libva 2.22.0, zxing-cpp 2.2.1). `phase_kde`'s copy loop trimmed to ffmpeg/freerdp/opencv/mm-glib; the `kde-libnm-pc` block (apt-get of libnm-dev mid-build, and overwrote the cross-built libnm.pc) removed | yes | **no** | no | **Fake-cross** build of all seven in the image: rc=0, `.pc` names and libdirs as the check expects, libbz2 SONAME matches Debian. Real cross build: pending (R4) |
| 5 | `replace-shadowed-libs` fixes from R1: the inverted layout (libdbus-1), duplicate cross versions (libdrm), and the ABI check now ignores empty version nodes | yes (0620aa2, 23ea438) | n/a | no | Synthetic-ELF tests for each case. Checked against the real Ubuntu libncursesw.so.6 in the image (18 of 30 nodes empty). Real build root: R1 report-only ran on the old code (109 REPLACED, 4 KEPT); rerun pending |
| 6 | ncurses built with `--with-versioned-syms` (iwd phase) | yes (23ea438) | **no** | no | Native build in the image: the same 30 version nodes as Ubuntu's, apart from the per-release `6.4.current`. Cross build: pending (R5) |
| 7 | Phase `media-cross-deps`: nasm (host tool), libvpx 1.14.1, ffmpeg 6.1.6, FreeRDP 3.32.1 server. krdp/prison point at the cross CMake configs; ZXing/FreeRDP copy blocks removed. `_cmake_target_root_args()` for new CMake packages | yes (646c909) | **no** | no | **Fake-cross** in the image: all rc=0. FreeRDP built with CMake's find root restricted to staging. Real cross build: pending (R5) |
| 8 | Maintainer's Mesa patch (`_patch_mesa_kms_dumb_primary`, the virtio-gpu black-screen fix) | yes (1117a06) | **no** | no | Reviewed against mesa-24.3.4 `kms_dri_sw_winsys.c` (guard, includes, helper, transformed file). Not compiled here |
| 9 | Phases `image-cross-deps` (libjpeg-turbo, libpng, libtiff; before gtk3) and `extra-cross-deps` (libxslt, libXScrnSaver, qrencode, lmdb, libarchive, ModemManager, pipewire, OpenCV; before kde). `phase_kde`'s runtime-copy loop removed, plus 11 more copy blocks. `SMECHOS_CMAKE_FIND_ROOT=1` switch | yes (9230c13) | **no** | no | **Fake-cross** of all 11: rc=0. libjpeg.so.8 and liblmdb.so.0 SONAMEs confirmed |
| 10 | `xwayland-deps`: cross-built Xwayland 24.1.4, xkbcomp, libXfont2, libfontenc (was apt-get + copy). `kwin-deps`: check instead of copy | yes (3f57cd4) | **no** | no | **Fake-cross**: all 4 rc=0, Xwayland with glamor+GLX, xkb paths baked as intended |
| 11 | `icu` (ICU 74.2), `rest-cross-deps` (17 libs: gcrypt, canberra, pulse, pcap, sensors, tesseract, plymouth, dmtx, yaml, stemmer, sqlite, curl, ...), 15 more copy blocks removed (incl. qt-deps' openssl overwrite) | yes (39d23ed) | **no** | no | **Fake-cross** of ICU + all 17: rc=0 |
| 12 | `container-fallback`: DT_NEEDED walk; unused container copies **moved** to a backup dir (default), Chrome moved out | yes (39d23ed) | n/a | no | `tests/test_container_fallback.py` |
| 13 | grub keeps `.comment` (no `-fno-ident`, no `-R .comment`); Firefox = latest release (product-details), existing source cross build | yes (39d23ed) | **no** | no | grub-2.12 sources checked; latest = 159.0 resolved |


## Real cross run in the cloud container (RC4 toolchain, fresh scratch root)

Since 2026-11-01 the cloud container has had the real toolchain (sent over the
tunnel, SHA-256 verified). It runs the actual `spk-compile.py` phases, in
profile order, into an empty build root, so it finds what a long-lived root
hides. **Completed 2026-11-01 15:06 UTC, every phase rc=0 and stamped:**
userland-glibc, etc, cmake-bootstrap, cross-deps (82/82 libs), systemd,
dbus-systemd, glib, netlibs, gnutls, iwd (ncurses with 30 version nodes),
tui, networkmanager, polkit, alsa, xsm, wayland, wayland-protocols,
libglvnd, image-cross-deps, gtk3, libinput, desktop-cross-deps,
media-cross-deps, icu, kwin-cross-deps, extra-cross-deps, rest-cross-deps,
flatpak-fwupd-cross-deps. Not in this run: rust, spk, systemd-config,
locale, grub, mesa, qt-deps, kde and everything after it (the laptop runs
those; it has mesa, and is on its way to kde).

Provenance after the run (ELF `.comment` has "crosstool-NG"): 2366 ELF
files under usr/{bin,sbin,lib,libexec}, 1213 cross-built. 1150 of the
other 1153 are `_bootstrap_glibc_runtime`'s container copies in
usr/lib/x86_64-linux-gnu, which `replace-shadowed-libs` and
`container-fallback` (not yet run here) swap or move out. The remaining
three: `usr/sbin/ldconfig` and `usr/lib/dbus-1.0/dbus-daemon-launch-helper`
were container copies (fixed in 06612d2, see table), and
`libicudata.so.74.2` is cross-built but data-only, so it has no
`.comment`. The flatpak/ostree/fwupd stack checked one by one: flatpak,
ostree, bwrap, xdg-dbus-proxy, fwupdmgr, fwupd, libflatpak, libostree,
libfwupd, libjcat, libusb, libappstream, libxmlb, libgpgme, libfuse3,
mke2fs, libext2fs are all cross-built.
Nothing from this run has been boot-tested.

**Continued 2026-11-01 15:13–15:50 UTC, all rc=0 and stamped:**
systemd-config, locale (converted: no Ubuntu packages; en_US.UTF-8 compiled
with the toolchain's glibc 2.41 localedef, checked in a chroot), grub
(rebuilt with TARGET_CC: 539 of 543 module files cross-stamped, the rest
assembly-only or stripped by grub), replace-shadowed-libs, kernel (Linux
6.12.16, modules cross-stamped), firmware, python. Now running: the LLVM
20.1.2 bootstrap for mesa (signed release tarball, SPIRV translator pinned
to v20.1.19), then mesa. Still to build in the cloud: rust, spk, qt-deps,
kde and the later phases, then bundle-spkg.

**Completed 2026-11-02 01:32 UTC (cloud, fresh root), every phase stamped:**
after python: llvm-bootstrap (cross LLVM 20.1.2 + SPIRV translator),
mesa, qt-deps (Qt 6.11.2), kde (KF6, Plasma 6.8.2, Gear apps),
plasma-configure, kwin-deps, xwayland-deps, qt6uitools, patch-metadata,
discover, calamares, live-initramfs, container-fallback (289 container
copies moved aside), replace-shadowed-libs, debake, bundle-spkg.
Not built in the cloud (disk): rust, spk, firefox.

Provenance of the final root: 3371 of 3702 ELF files cross-stamped. The
rest are 256 vendor firmware blobs, 60 container copies still needed in the
multiarch dir (29 needed, 21 kept for dlopen, curl/nettle/hogweed for
version nodes), 12 grub assembly/stripped images, xrdb, the prebuilt spk
release binary, and the data-only libicudata.

Delivered: smechos-rc4-spkg-20261102T0133Z.zip (408 .spkg + index, 1.62 GB,
sha256 2924dd45...ee331), picked up by the local agent over the tunnel,
which builds the root, SquashFS and ISO from it and boot-tests. Nothing
from this is boot-tested yet.

Deliverable (the maintainer's request): one zip of every .spkg needed to
build a SmechOS ISO, picked up by the local agent over the tunnel, which
then builds the SquashFS and ISO and boot-tests it. bundle-spkg now also
packages every path no component manifest owns as `smechos-base-files`
(a dry run found 6032, including the cross-deps runtime libraries and
/etc), so an image made only from the packages is complete.
Cloud disk is ~14 GB free; `SMECHOS_CLEAN_BUILD_TMP=1` drops finished
build dirs. Firefox from source may not fit.

Fixes it forced, all now in `spk-compile.py`:

| Problem | Why the old root hid it | Fix |
|---|---|---|
| X.org tarballs via a plain-HTTP redirect | the redirect works, unencrypted | `download()` goes to https://xorg.freedesktop.org directly |
| libndp over plain HTTP | works, unencrypted | upstream GitHub tag over HTTPS (+ autoreconf) |
| popt over plain HTTP | works, unencrypted | Debian release tarball over HTTPS, SHA-256 from the signed .dsc (`_require_sha256`) |
| gnutls needs GMP, built only in the KDE Gear section | GMP left from an earlier run | GMP built first in phase_gnutls |
| slang auto-detected optional modules (png.h) | png files in the root | `--without-png/pcre/onig/z` |
| CMake could not find libm | sysroot outside CMAKE_FIND_ROOT_PATH | toolchain sysroot added to the find root |
| gtk3 needed epoxy, Wayland and libXi first | left from earlier runs | built in the right order |
| cross libdbus linked the container libdbus | multiarch copy present | rpath-link of the multiarch dir in both cross envs |
| OpenCV could not find zlib.h | headers in default paths | `_cross_deps_env` sets CXXFLAGS too |
| libltdl, xkeyboard-config, AppStream's native appstream.pc, ostree glibtest, e2fsprogs before ostree, pyparsing for flatpak | present in the old root or the container | built or provided in the phase |
| flatpak git-fetched bubblewrap/xdg-dbus-proxy wraps | n/a (new) | both cross-built from release tarballs; `--wrap-mode=nodownload` |
| flatpak probed the container's bwrap 0.9.0 with --version | n/a (new) | probe skipped (`_patch_flatpak_system_exe_check`); target has 0.11.0 |
| ldconfig was the container's glibc 2.39 binary | nothing checked it | from the toolchain sysroot (glibc 2.41); ISO cache made with it |
| container dbus launch helper at the Debian path | unused, unnoticed | no longer copied; leftover moved aside |

Found by the local agent on its long-lived root (a fresh root cannot hit
these): an old libpcap pcap.h shadowing the new source, and Ubuntu's
regular-file lept.pc. Both are now moved to `spk-compile-sources/stale-headers/`
before the build (`STALE_HEADER_PATHS`, leptonica branch).

Session-only workarounds (not in the script): GitHub `/archive/` tarballs are
seeded from `git archive` of the same tags, because the cloud session's proxy
blocks that endpoint.

## Phases still to verify on a real build

Needs a real build root and toolchain (the local agent):

- R1: run item 1 in report mode on `/mnt/smechos_build_root`.
- Item 1 in apply mode → rebuild the ISO → boot to the Plasma desktop in QEMU.
- R2: `--phase kwin-cross-deps` (cross), then rebuild kwin, plasma-integration,
  plasma-workspace and plasma-desktop against it, with `cross-inventory.py`
  before and after, then boot.
- R3: `--phase glib`, then the glib consumers (NetworkManager, polkit, gtk3, KDE)
  rebuilt against it, `cross-inventory.py` before and after, then boot.
- R4: `--phase desktop-cross-deps`, then KDE rebuilt against it.
- R5: `media-cross-deps`, ncurses (iwd) with versioned symbols, then krdp,
  kpipewire and spectacle rebuilt against them.
- R6: `image-cross-deps`, `extra-cross-deps`, `xwayland-deps`, `kwin-deps`, then
  the KDE consumers and Mesa (with the maintainer's patch), then boot.
- **Still copied from the build container** (recounted at 06612d2). ICU,
  pcap, lm-sensors, libcanberra, tesseract/leptonica, libpulse, plymouth,
  flatpak/ostree, libstemmer, libyaml, dmtx and the phase_kde runtime libs
  are now cross-built by their phases; those copy blocks are gone and the
  phases check with `_require_cross_pkgconfig`. Left:
  - headers or data, nothing executable: boost headers (phase_kde),
    `/usr/include/va` (phase_mesa, no-op once libva is cross-built),
    xkeyboard-config .pc + data and gsettings schemas (phase_kde, both only
    if the cross-built ones are missing), parted headers + .pc (phase_calamares).
  - build-time tools, not shipped: host glib-compile-schemas (phase_gtk3),
    native appstream.pc for AppStream's own build lookup (phase_plasma_discover).
  - bootstrap stand-ins that later phases overwrite with cross builds:
    kmod, dbus-daemon/dbus-send/dbus-uuidgen (`_bootstrap_glibc_runtime`).
  - `_bootstrap_glibc_runtime`'s fallback copy of the container's multiarch
    dir. `replace-shadowed-libs` swaps in every cross build;
    `container-fallback` moves copies nothing needs. What is left after
    that (the NEEDED list, R7 step 5) decides the final allow-list.
- **Global CMake leak:** `SMECHOS_CMAKE_FIND_ROOT=1` is implemented, off by
  default. Turn it on for a full KDE rebuild on the local machine (R7) and fix
  what breaks, then make it the default.

## Open items carried over from the brief (not addressed here)

- `bootstrap_cross_llvm.py` has never been run end to end on a clean machine.
- `phase_bundle_spkg_packages` attributes files to packages by mtime window.
- The Smech-Labs/calamares v3.3.14 merge is local only, and Calamares has not
  been install-tested in QEMU.
- `spk-compile-autofloor.py` isn't on main at 0e9cae3, so the exe_wrapper
  mirror item can't be checked from here.

## Provenance ledger (branch `provenance-ledger`)

Goal: back the last 0.19% of the cross-compile figure with evidence instead of leaving it as
exemptions. The 7 files without a compiler `.comment` (ICU data, the assembled `crti.o`/`crtn.o`
startfiles, GRUB images) cannot be proven by the `.comment` heuristic, and faking a stamp with
`objcopy` would claim provenance the files do not have. The build now records what it installed.

- **converted**: `spk-compile.py` `_record_provenance()` writes `<sources>/.provenance/<component>.jsonl`
  (path, sha256, component, `cross` flag, triplet). `_record_component_manifest(..., cross=True)` hooks
  it for the `grub` and `icu` phases (both build with the RC4 toolchain: `_cross_deps_env`,
  `TARGET_CC=<triplet>-gcc`). `_replace_startfiles_from_sysroot()` records the startfiles with the
  sha256 of the sysroot file each was copied from. No other phase is marked cross; the default is false.
- **converted**: `cross-inventory.py` reads the ledger. A file with no `.comment` counts as
  *ledger-proven* only if an entry marked cross matches its current sha256. Tampered files, entries marked
  not-cross, and files with no entry stay unproven and are listed. New figures: strict (`.comment` only,
  unchanged), evidence-backed (`.comment` or ledger), and with documented exemptions (unchanged).
  `--allow-nonroot` was added for tests.
- **verified**: `tests/test_provenance_ledger.py`, 6 tests on synthetic ELF files, plus the three existing
  test files. All pass on Fedora 45 (WSL2).
- **built**: no. There is no build root on this machine (it was lost with the Linux install), so the ledger
  has not been written by a real `grub`/`icu`/container-fallback run.
- **boot-tested**: no.
- What the ledger does not prove: that the file's *contents* were compiled by the cross gcc. It proves the
  file is byte-identical to what a cross phase installed (or to a cross sysroot file). The strict figure
  is unchanged and still reported separately.
## Upstream fonts, no Ubuntu keyboard-data fallback (uncommitted, 2026-11-14)

Goal: stop shipping Ubuntu data packages. Full context in `UBUNTU_CONTENT_AUDIT.md`.

- **converted**: `_install_dejavu_fonts()` installs DejaVu 2.37 from the upstream release
  (SHA-256 pinned, `DEJAVU_SHA256`; DejaVu publishes no signatures) into
  `usr/share/fonts/truetype/dejavu`, with the `57-dejavu-*.conf` rules in
  `usr/share/fontconfig/conf.avail`, linked from `etc/fonts/conf.d`. Recorded as component
  `dejavu-fonts`. `_bootstrap_glibc_runtime` calls it after its own manifest, and no longer copies
  the container's `/usr/share/fonts`. `/etc/fonts` is still the container's copy.
- **converted**: `_move_container_identical_files()` moves byte-identical container copies out of
  a long-lived root before the upstream install, into `spk-compile-sources/container-data-moved/`.
  It never deletes, and it honours `SMECHOS_CONTAINER_FALLBACK_PRUNE=report`.
- **converted**: `phase_kde` and `phase_xwayland_deps` call `_require_xkeyboard_config()`
  instead of copying the container's xkb-data when it's missing. The data has come from
  `rest-cross-deps` (xkeyboard-config 2.43) since 073242e, so the copy only ever ran on roots where
  that phase hadn't run.
- **verified**: `tests/test_upstream_data.py`, 9 tests. The four existing test files still pass
  (Fedora Rawhide, WSL2). `_install_dejavu_fonts()` was also run against the real tarball into a
  scratch root: 22 faces, 3 conf.d links, 9.8 MB.
- **built**: no (no build root on this machine). **boot-tested**: no. On the next boot, check
  that text renders (no tofu boxes) and `fc-list | grep -c DejaVu` reports 22.
