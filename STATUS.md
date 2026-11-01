# RC4 cross-compile conversion: status

Branch `rc4-cross-live-boot`, based on `cloud/cross-compile-brief` (main
`0e9cae3` plus the brief). Legend:

- **converted**: the code change is on this branch;
- **built**: someone watched it build on a real build root;
- **boot-tested**: the ISO reached the stated point in QEMU;
- **untested**: none of the above has happened yet.

Nothing on this branch has been built or boot-tested yet. The cloud agent has
no toolchain, no build root and no QEMU (see `COLLAB/README.md`).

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
| 3 | Phase `glib` (2.80.5, after `dbus-systemd`). `_meson_cross_file()` pins the build machine's glib tools in `[binaries]`. libgudev 238 + libwacom 2.13.0 added to `kwin-cross-deps`; `phase_kde`'s wacom/gudev copy blocks replaced by the check | yes (32e210d) | **no** | no | Options checked against the tarballs. **Fake-cross** build in `smechdeploy:unstable-0e9cae3`: meson in cross mode with the generated cross file, but host gcc standing in for the cross compiler. glib rc=0, then libgudev and libwacom against it rc=0. Real cross build and consumer rebuilds: pending (R3) |
| 4 | Phase `desktop-cross-deps` (openssl 3.0.16, bzip2 1.0.8, hunspell 1.7.2, libical 3.0.18, libsecret 0.21.4, libva 2.22.0, zxing-cpp 2.2.1). `phase_kde`'s copy loop trimmed to ffmpeg/freerdp/opencv/mm-glib; the `kde-libnm-pc` block (apt-get of libnm-dev mid-build, and overwrote the cross-built libnm.pc) removed | yes | **no** | no | **Fake-cross** build of all seven in the image: rc=0, `.pc` names and libdirs as the check expects, libbz2 SONAME matches Debian. Real cross build: pending (R4) |
| 5 | `replace-shadowed-libs` fixes from R1: the inverted layout (libdbus-1), duplicate cross versions (libdrm), and the ABI check now ignores empty version nodes | yes (0620aa2, 23ea438) | n/a | no | Synthetic-ELF tests for each case. Checked against the real Ubuntu libncursesw.so.6 in the image (18 of 30 nodes empty). Real build root: R1 report-only ran on the old code (109 REPLACED, 4 KEPT); rerun pending |
| 6 | ncurses built with `--with-versioned-syms` (iwd phase) | yes (23ea438) | **no** | no | Native build in the image: the same 30 version nodes as Ubuntu's, apart from the per-release `6.4.current`. Cross build: pending (R5) |
| 7 | Phase `media-cross-deps`: nasm (host tool), libvpx 1.14.1, ffmpeg 6.1.6, FreeRDP 3.32.1 server. krdp/prison point at the cross CMake configs; ZXing/FreeRDP copy blocks removed. `_cmake_target_root_args()` for new CMake packages | yes (646c909) | **no** | no | **Fake-cross** in the image: all rc=0. FreeRDP built with CMake's find root restricted to staging. Real cross build: pending (R5) |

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
- Still container-copied in `phase_kde`'s runtime loop: **opencv**
  (spectacle) and **libmm-glib** (ModemManager-qt). Maintainer said
  cross-build them; next.
- **Global CMake leak:** `_cmake_cross_toolchain_file()` sets no
  `CMAKE_FIND_ROOT_PATH`, so every cross `cmake_install()` (all of KDE) can
  still find and link the container's `/usr/lib/x86_64-linux-gnu` through
  `find_library`/`find_package`. New packages pass `_cmake_target_root_args()`.
  Applying it to all of KDE needs a full rebuild on the local machine to see
  what breaks. Proposed as its own request once R2–R5 are through.
- Also still container-copied in `phase_kde` (later blocks): pipewire, libarchive,
  and the many header/.pc-only copies (e.g. canberra, qrencode/dmtx, gcrypt).

## Open items carried over from the brief (not addressed here)

- `bootstrap_cross_llvm.py` has never been run end to end on a clean machine.
- `phase_bundle_spkg_packages` attributes files to packages by mtime window.
- The Smech-Labs/calamares v3.3.14 merge is local only, and Calamares has not
  been install-tested in QEMU.
- `spk-compile-autofloor.py` isn't on main at 0e9cae3, so the exe_wrapper
  mirror item can't be checked from here.
