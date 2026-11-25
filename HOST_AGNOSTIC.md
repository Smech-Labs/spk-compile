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

GLib build tools (gdbus-codegen, glib-mkenums, glib-genmarshal,
glib-compile-resources, glib-compile-schemas, gio-querymodules) come from the
`glib-tools` phase: glib 2.80.5 cross-built into its own prefix under
`SMECHOS_BUILD_TMP/glib-tools`, outside the image. The build machine's glib
tools are never used. (Fedora 46's own gdbus-codegen wrote
`g_variant_builder_init_static()` calls, a glib 2.84 API, and NetworkManager
failed to compile against the target's glib 2.80.5.)

gdk-pixbuf-csource is not a glib tool. It is built with gdk-pixbuf in the
`gtk3` phase, for the target. The phase copies the target ELF to
`SMECHOS_BUILD_TMP/gdk-pixbuf-tools/real` and writes a wrapper in
`SMECHOS_BUILD_TMP/gdk-pixbuf-tools/bin` that runs it through the cross
toolchain's loader (`--library-path`, never `LD_LIBRARY_PATH`), like the glib
ELF tools. The wrapper replaces the ELF in the staging root only while
at-spi2-core and gtk3 build, then the ELF is put back. The build machine's
`/usr/bin/gdk-pixbuf-csource` is never used. A `--help` run checks the
wrapper before use.

Remaining build-machine use is build-time only: the host tools that
`--preflight` checks.

## Cross LLVM prerequisite (phase `cross-llvm`)

Mesa's OpenCL support needs a cross-built LLVM/Clang 20.1.2 and a
SPIRV-LLVM-Translator. They are built by `bootstrap_cross_llvm.py`, which
the `cross-llvm` phase runs for you. It sits right before `mesa`.

- If `cross-build/bin/llvm-config`, the clang source headers and
  `LLVMSPIRVLib.pc` all exist, the phase builds nothing.
- Otherwise it runs the bootstrap script with the same Python, into
  `SMECHOS_LLVM_WORKDIR` and `SMECHOS_SPIRV_TRANSLATOR_WORKDIR`
  (same defaults as `phase_mesa`). It passes those paths and
  `SMECHOS_TOOLCHAIN_PREFIX` to the script explicitly, so both agree.
- It is slow (hours). The phase stamp stops a finished run from repeating.
  While the script runs, `.bootstrap-running` exists in the LLVM workdir. If
  the run dies, the next run sees it and resumes (the script is incremental)
  instead of trusting half-built output.
- Afterwards `llvm-config --version` must report 20.1.2, or the phase fails.
- It needs the cross toolchain and host `cmake`, `ninja`, `curl`, `tar`, `git`.
- `SMECHOS_LLVM_NINJA_TARGETS` is passed through. A full `all` build of the
  static LLVM tools needs a lot of disk; see the script for the target list
  the cloud run uses.

Not verified: the bootstrap script itself has not been run end to end on a
clean machine (see its docstring). The tests fake it.

## Running on any distro

```
SMECHOS_TOOLCHAIN_PREFIX=/path/to/x-tools/x86_64-smechos-linux-gnu ./build.sh --preflight
SMECHOS_TOOLCHAIN_PREFIX=/path/to/x-tools/x86_64-smechos-linux-gnu ./build.sh
SMECHOS_TARGET=/path/to/root ./build.sh smechos-plasma-live --iso live
```

`build.sh` needs no container: it runs `spk-compile.py` directly, as root
(through `sudo` or `doas` when needed), and passes every `SMECHOS_*`
variable through explicitly, so it does not depend on the distro's sudo
`env_reset` policy. `SMECHOS_BUILD_TMP` and `SMECHOS_STAMP_DIR` move the temp
tree and phase stamps, so two builds can run side by side.

`build-one.sh <package> <version> [root] [--gear|--kf6]` rebuilds one KDE
package into an existing build root through `spk-compile.py --one`, with the
same cross environment, patches and per-package flags as the full `kde`
phase. It replaced the old `ubuntu:24.04` container path. `--one` keeps its
own stamps (`build-one-kde-pkg-<name>`), so the full build's stamps are not
touched.

The `Dockerfile` (Ubuntu 24.04 builder image) stays in the repository only
for byte-for-byte comparison builds; nothing requires it.

## Testing

- Container (Ubuntu 24.04 image, no harvest): passed userland-glibc, etc,
  cmake-bootstrap, cross-deps, base-libs; continuing.
- Bare Fedora 46 host, no container, as root: preflight OK; bash cross-built
  and the userland phase is continuing.

Merge-readiness: a fresh build passes on a non-Ubuntu host and the image boots.
