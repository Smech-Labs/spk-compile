# Host-agnostic build (RC4)

Goal: `spk-compile.py` builds SmechOS on any Linux distro. Every file in the
image is cross-built by a phase, comes from the SmechOS cross-toolchain
sysroot, or comes from an upstream source release. Nothing is copied from
the build machine into the image.

## Why

Until now the build ran in the Ubuntu 24.04 `smechos-builder` container and
copied files from it into the image. `_bootstrap_glibc_runtime` alone copied
1,701 files from 341 Ubuntu source packages. 105 of those SONAMEs were shipped
twice: Ubuntu's copy in `/usr/lib/x86_64-linux-gnu`, ours in `/usr/lib`.

## Stages

| Stage | What | Status |
|---|---|---|
| 0 | Map copied files to Ubuntu packages; DT_NEEDED reachability (`tools/harvest-reach.py`) | done: 1,701 files, 247 reachable |
| 1 | Host detection, `--preflight` (tools, cross-toolchain, root) | done |
| 2 | Remove the bulk libdir copy and every stand-in (kmod, dbus, PAM, nsswitch.conf, /etc/fonts, /etc/security); cross-build what no phase built (`base-libs`: lz4, brotli, graphite2) | done in code, build test running |
| 3 | Headers and data from our builds or upstream (X11/SM/ICE, cups, VA-API, parted verified from phases; Boost headers and gsettings-desktop-schemas from upstream); `final-cross-deps` moved before `qt-deps` | done in code, build test running |

Remaining build-machine use is build-time only: the host tools that
`--preflight` checks, and GLib code generators staged while a package builds
(moved out again by `container-fallback`).

## Running on any distro

```
sudo -E SMECHOS_TOOLCHAIN_PREFIX=/path/to/x-tools/x86_64-smechos-linux-gnu \
  python3 spk-compile.py --preflight
sudo -E ... python3 spk-compile.py smechos-plasma-live --target /path/to/root
```

`SMECHOS_BUILD_TMP` and `SMECHOS_STAMP_DIR` move the temp tree and phase
stamps, so two builds can run side by side.

## Testing

- Container (Ubuntu 24.04 image, no harvest): passed userland-glibc, etc,
  cmake-bootstrap, cross-deps, base-libs; continuing.
- Bare Fedora 46 host, no container, as root: preflight OK; bash cross-built
  and the userland phase is continuing.

Merge-readiness: a fresh build passes on a non-Ubuntu host and the image boots.
