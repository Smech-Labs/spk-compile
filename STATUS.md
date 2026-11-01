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
| 2 | Phase `kwin-cross-deps` (lcms2, libxcvt, libepoxy, libXi, libXtst, libxkbfile) replacing the container copies in `phase_kde` | in progress | no | no | — |

## Phases still to verify on a real build

Needs a real build root and toolchain (the local agent):

- R1: run item 1 in report mode on `/mnt/smechos_build_root`.
- Item 1 in apply mode → rebuild the ISO → boot to the Plasma desktop in QEMU.
- Item 2: `--phase kwin-cross-deps`, then `--phase kde` from kwin onward
  (clear the `kde-kwin` stamps), `cross-inventory.py` before and after, then boot.

## Open items carried over from the brief (not addressed here)

- `bootstrap_cross_llvm.py` has never been run end to end on a clean machine.
- `phase_bundle_spkg_packages` attributes files to packages by mtime window.
- The Smech-Labs/calamares v3.3.14 merge is local only, and Calamares has not
  been install-tested in QEMU.
- `spk-compile-autofloor.py` isn't on main at 0e9cae3, so the exe_wrapper
  mirror item can't be checked from here.
