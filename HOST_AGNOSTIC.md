# Host-agnostic build (RC4)

Goal: `spk-compile.py` builds SmechOS on any Linux distro. Every file in the
image is cross-built by a phase. Nothing is copied from the build machine.

## Why

Until now the build ran in the Ubuntu 24.04 `smechos-builder` container and
copied files from it into the image. `_bootstrap_glibc_runtime` alone copied
1,701 files from 341 Ubuntu source packages. 105 of those SONAMEs were shipped
twice: Ubuntu's copy in `/usr/lib/x86_64-linux-gnu`, ours in `/usr/lib`.

## Stages

| Stage | What | Status |
|---|---|---|
| 0 | Map the copied files to Ubuntu packages, then check what is reachable via DT_NEEDED (`tools/harvest-reach.py`) | done: 1,701 files, 247 reachable, 66 packages |
| 1 | Host detection, `--preflight`, `host_harvest_path()` guard on every copy | done |
| 2 | Remove the bulk copy; cross-build what no phase builds (`base-libs`); seal pkg-config in every phase; replace the remaining copies (kmod, PAM, nsswitch.conf, headers, GLib schemas, libdbus) | in progress |
| 3 | Fonts, GRUB, firmware and headers from upstream source; provenance check before the ISO step fails on any file no phase installed | not started |

## Testing

- Stage 1: `--preflight` passes in `smechos-builder` with the old pkg-config
  path; on Fedora 46 it lists the missing host tools and the build refuses.
- Stage 2/3: needs a full build into a fresh target root; each configure or
  link failure names a library that only worked because of the copy.

Merge only when a fresh build passes on a non-Ubuntu host and the image boots.
