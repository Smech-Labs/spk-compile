# Cloud session brief: finish the SmechOS cross-compile conversion

You are picking up a long-running effort. Read this first, then `RC4_CROSS_COMPILE_GUIDE.md` (the "Known gaps / honest status" section at the end is the source of truth) and `CROSS_COMPILE_INVENTORY.md`.

## Mission

Convert every `smechos-plasma-live` phase in `spk-compile.py` from the container's native glibc build to a real cross build with the RC4 toolchain, target triplet `x86_64-smechos-linux-gnu` (`CROSS_TRIPLET`, line 131), target libc glibc 2.41. The build container itself stays Ubuntu 24.04 (glibc 2.39) on purpose: it is the host, not the target. Do not change the host base image.

Finished means: a phase's ELF output carries the cross-toolchain's `.comment` stamp (`GCC: (crosstool-NG 1.27.0) 14.2.0` today), runs against the target sysroot only, and the live ISO still boots.

## Where it stands (as of 2026-10-31)

- Already built against the real cross-toolchain in production: `phase_kernel`, `phase_wayland`, `phase_wayland_protocols`, `phase_libinput`, `phase_systemd`.
- Everything else in the profile still builds through `active_env()`, which always returns `build_env_glibc()` (native container glibc 2.39), unless a phase explicitly opted into a cross file via `_meson_cross_file()` / `_cmake_cross_toolchain_file()`.
- Inventory of the current rootfs (`cross-inventory.py`, heuristic from each ELF's `.comment`): 3868 ELF files; 2356 cross-built; 23 built by another tool; 1489 with no provenance. About 920 of the no-provenance files are in no manifest at all, 879 of them under `usr/lib/x86_64-linux-gnu` (copied container libraries), plus Firefox under `/opt/firefox` (prebuilt upstream) and grub (538 files, stripped).
- `MULTIARCH_ANALYSIS.md` lists which copied container libraries are referenced (keep or replace with cross builds) and which are unreferenced.
- Calamares 3.3.14 is built against a target-arch CPython 3.12.12 but has not been boot-tested through a real install in QEMU.

## Known unverified work (do these before claiming anything is done)

1. The exe_wrapper fix (`_cross_exe_wrapper()`, wired into both cross-file generators) was committed with no build running. Its target failure is the missing `kcm_kwinoptions.so` in `kde-kwin`. It needs a full relaunch after rebuilding the image; if the same failure recurs, the exe_wrapper was not the (only) cause. It is not mirrored into `spk-compile-autofloor.py`.
2. `bootstrap_cross_llvm.py` has never been run end to end on a clean machine. Expect to debug it.
3. The portability bug class (self-relocating `llvm-config`, non-relocating CMake `.pc` files, sibling-directory gaps) was found by moving to a second host. Expect more on the next one.
4. `phase_bundle_spkg_packages` attributes files to packages by install-mtime window, not real tracking.
5. The Smech-Labs/calamares merge of upstream v3.3.14 is local only and not pushed.

## How to work

- Build in podman with `--security-opt label=disable` (SELinux hosts deny reads of files labelled by earlier containers). Mounts: `/mnt/smechos_build_root` and `/mnt/spk-compile-sources`.
- Check the phase list before a multi-hour run: `python3 spk-compile.py --list smechos-plasma-live`. Completed phases are skipped through stamps, so a relaunch resumes.
- Convert one phase at a time, smallest dependency first. After each: rebuild, run `cross-inventory.py`, confirm the provenance count moved and nothing regressed, then boot the ISO in QEMU.
- Never trust a redirected log alone ("container exited but the log shows no error" is a documented trap).
- Fix-then-patch: fix the cause in `spk-compile.py`, do not paper over with a one-off script. Keep the log in the repo's troubleshooting catalog.
- Work on a branch and open a merge request. Do not push to `main`.
- Do not recursively grep `/mnt/smechos_build_root`; it is huge.
- Never leave `/proc` mounted in the build root.

## Hard limits

- Do not commit or print credentials, tokens or keys. If a step needs one, stop and report it.
- No cloud AI services or telemetry inside anything shipped in the OS.
- Report honestly: say what was built, what was only configured, what was boot-tested, and what was not run.

## Schedule context

The SmechOS checkpoint is 2026-11-05 and RC4 is targeted for 2026-11-30. Cross-compile migration is incomplete, which is why the October checkpoint slipped. Prioritize: (1) the phases the live ISO needs to boot to the Plasma desktop, (2) the no-provenance ELF files under `usr/lib/x86_64-linux-gnu`, (3) everything else.
