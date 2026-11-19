# Compiling a SmechOS KDE Plasma ISO Under the RC4 Cross-Toolchain

This is the complete, ground-truth guide to producing a `smechos-plasma-live`
ISO (KDE Plasma 6.8 desktop, Wayland, Calamares installer) using
`spk-compile.py` on the RC4/FNDE ("Founder Name Day Edition") cross-compile
toolchain. It is written from the actual pipeline code — function names,
constants, phase lists, and bug fixes below are quoted or paraphrased
directly from `spk-compile.py` (currently version `2.2.39`), `Dockerfile`,
and `bootstrap_cross_llvm.py`, all at `/home/smech/SmechDeploy/`, plus real
failures hit and fixed during RC4 bring-up. Nothing in here is aspirational;
where something is unproven, that is stated explicitly rather than glossed
over.

This guide assumes you are building on a fresh Linux host — either the
canonical local machine, or a disposable cloud instance (the pipeline has
been run on both; the differences between them are the single most
expensive lesson of this whole document, and get their own section).

---

## Table of contents

1. [What you're actually building](#what-youre-actually-building)
2. [High-level architecture](#high-level-architecture)
3. [Prerequisites](#prerequisites)
4. [The two toolchains: container glibc vs RC4 cross-toolchain](#the-two-toolchains-container-glibc-vs-rc4-cross-toolchain)
5. [The exe_wrapper correction: same CPU arch is not the same ABI](#the-exe_wrapper-correction-same-cpu-arch-is-not-the-same-abi)
6. [One-time prerequisite: the LLVM/Clang and SPIRV-Translator cross-build workdirs](#one-time-prerequisite-the-llvmclang-and-spirv-translator-cross-build-workdirs)
7. [The build image (Dockerfile)](#the-build-image-dockerfile)
8. [Building the image](#building-the-image)
9. [spk-compile.py: CLI reference](#spk-compilepy-cli-reference)
10. [Profiles and phase lists](#profiles-and-phase-lists)
11. [The stamp/resume mechanism](#the-stampresume-mechanism)
12. [Environment and path layout inside a phase](#environment-and-path-layout-inside-a-phase)
13. [Running the build locally](#running-the-build-locally)
14. [Running the build on a remote/cloud host](#running-the-build-on-a-remotecloud-host)
15. [Portability bug class: "works only on the machine it was built on"](#portability-bug-class-works-only-on-the-machine-it-was-built-on)
16. [Version pins reference](#version-pins-reference)
17. [Env var override reference](#env-var-override-reference)
18. [Walkthrough: a full build from an empty build root](#walkthrough-a-full-build-from-an-empty-build-root)
19. [Phase deep dive: kde (Frameworks + Plasma)](#phase-deep-dive-kde-frameworks--plasma)
20. [Phase deep dive: mesa](#phase-deep-dive-mesa)
21. [Phase deep dive: live-initramfs](#phase-deep-dive-live-initramfs)
22. [Phase deep dive: iso-live](#phase-deep-dive-iso-live)
23. [Phase deep dive: bundle and bundle-spkg](#phase-deep-dive-bundle-and-bundle-spkg)
24. [Troubleshooting catalog: real bugs, real fixes](#troubleshooting-catalog-real-bugs-real-fixes)
25. [The native-host-tool-build pattern](#the-native-host-tool-build-pattern)
26. [Checklist: moving a build to a new host](#checklist-moving-a-build-to-a-new-host)
27. [Glossary](#glossary)
28. [Known gaps / honest status](#known-gaps--honest-status)

---

## What you're actually building

`smechos-plasma-live` is a bootable live ISO: a KDE Plasma 6.8 desktop
running on Wayland, backed by systemd, glibc, and a from-scratch Linux
kernel, squashed into a read-only filesystem image with an overlayfs
writable layer, carrying the Calamares graphical installer so a user can
install what they booted onto real disk. It is one of three profiles the
same script can produce (the other two — `smechvisor` and
`smechos-rc4-minimal` — are a glibc/OpenRC base system and a boot-to-shell
sanity profile respectively; this guide is scoped to the KDE live ISO,
since that's the RC4-or-later ask).

The entire thing is produced by a single Python file,
`/home/smech/SmechDeploy/spk-compile.py`, run inside a Podman container
built from `/home/smech/SmechDeploy/Dockerfile`. There is no separate build
orchestration layer, no Makefile, no CI pipeline wrapping it (yet) — you run
one script, which runs ~28 phases in order, each one a self-contained
Python function that downloads source, configures, compiles, and installs
into a target root directory.

---

## High-level architecture

```
┌─────────────────────────────────────────────────────────────────┐
│ Host machine (local workstation OR a disposable cloud VM)       │
│                                                                   │
│  /mnt/smechos_build_root        ← target rootfs (bind-mounted)  │
│  /mnt/smechos_build_tmp         ← BUILD_TMP, disk-backed scratch │
│  /mnt/spk-compile-sources       ← downloaded tarballs + .stamps │
│  /home/smech/x-tools/<triplet>  ← RC4 cross-toolchain (crosstool-ng) │
│  /home/smech/smechos-work/llvm-cross-workdir     ← cross-built LLVM/Clang │
│  /home/smech/smechos-work/spirv-translator-workdir ← cross-built SPIRV-LLVM-Translator │
│                                                                   │
│  ┌─────────────────────────────────────────────────────────┐   │
│  │ podman run --rm (image: smechos-builder:latest)         │   │
│  │                                                           │   │
│  │   ENTRYPOINT python3 /build/spk-compile.py               │   │
│  │   CMD smechos-plasma-live                                │   │
│  │                                                           │   │
│  │   Runs phase functions in order, each writing into the   │   │
│  │   bind-mounted target root and reading/writing stamps.   │   │
│  └─────────────────────────────────────────────────────────┘   │
└─────────────────────────────────────────────────────────────────┘
```

Three things make this architecture specific, and all three matter later:

1. **The container is ephemeral (`--rm`).** Anything written to the
   container's own writable layer — including `/tmp` — is gone the instant
   it exits. Only paths that are explicitly bind-mounted from the host
   survive. Two real bugs this session (`phase_bundle_packages`,
   `phase_bundle_spkg_packages`) were caused by writing output under `/tmp`
   inside the container and discovering it had vanished after a
   successful-looking run; both now write to `/mnt/...` instead, with an
   explicit comment recording why.
2. **The target rootfs is a disk image, not the container's own
   filesystem.** `/mnt/smechos_build_root` is a loop-mounted ext4 image
   (60–80 GB), bind-mounted into the container. This is what lets you stop
   a 6+ hour build, discard the container, and resume later — the actual
   accumulated rootfs and the per-phase/per-package `.stamps` directory
   both live in the host-persistent bind mount, not inside the container.
3. **Two toolchains build two different things inside the same rootfs at
   the same time.** The container's own native glibc 2.39 toolchain
   (apt-installed GCC 14) builds host-side tools and some packages the old
   way; the RC4 cross-toolchain (crosstool-ng-built GCC 14.2.0 / glibc
   2.41, triplet `x86_64-smechos-linux-gnu`) builds everything that ships
   in the final image. This split, and why it exists, is the subject of
   the next section.

---

## Prerequisites

### Host requirements

- Linux host, Podman installed (the pipeline is written against Podman,
  not Docker — nested-container DNS/storage-driver workarounds in the
  Dockerfile are Podman-specific).
- **~489 GB free disk** on whatever filesystem backs `/mnt` — not tmpfs.
  `BUILD_TMP` (`/mnt/smechos_build_tmp`) exists specifically because this
  host's `/tmp` is a 6.8 GB RAM-backed tmpfs that a parallel Qt6/KDE
  compile blows through in minutes (`spk-compile.py`'s own comment: hit a
  real "Disk quota exceeded" error on GCC's `.s`/PCH temp files).
- Python 3 on the host is **not** required for the build itself (it all
  runs inside the container) — only for `bootstrap_cross_llvm.py`'s
  one-time toolchain prerequisite step, and for ad-hoc inspection.
- `mksquashfs` (squashfs-tools) on the host — the ISO phase runs this
  directly on the host, not inside the container, because it operates on
  the bind-mounted target root after the container has already exited.
- `ldconfig`, `grub-mkrescue` equivalents — also invoked host-side during
  ISO assembly (see [Phase deep dive: iso-live](#phase-deep-dive-iso-live)).

### Disk image setup

Before running anything, mount a loopback disk image at
`/mnt/smechos_build_root` (the script's own header comment spells this out
verbatim):

```bash
dd if=/dev/zero of=smechos_build.img bs=1G count=80
mkfs.ext4 smechos_build.img
sudo mount -o loop smechos_build.img /mnt/smechos_build_root
```

The image needs 60–80 GB free. This deliberately keeps the entire,
multi-hundred-gigabyte accumulated build root off whatever filesystem the
host itself boots from.

### Cross-toolchain

The RC4 cross-toolchain — binutils 2.43.1 + GCC 14.2.0 + glibc 2.41, built
via crosstool-ng 1.27.0, targeting a SmechOS-owned triplet
`x86_64-smechos-linux-gnu` — must exist at
`/home/smech/x-tools/x86_64-smechos-linux-gnu` (or wherever
`SMECHOS_TOOLCHAIN_PREFIX` points; see
[Env var override reference](#env-var-override-reference)). Building this
toolchain from scratch via crosstool-ng takes hours; the intended path for
a new machine is to download the published release from
`https://github.com/Smech-Labs/smechos-toolchain/releases/latest` and point
`SMECHOS_TOOLCHAIN_PREFIX` at the unpacked directory — building it from
source on every new host is not the expectation.

Verify the toolchain works *before* pointing a multi-hour build at it:
`verify_toolchain.sh` (referenced throughout `spk-compile.py`'s comments as
the thing that already confirmed this end-to-end) compiles and runs a
trivial C/C++ program, both statically and dynamically linked, against the
cross-toolchain. If that fails, nothing downstream will work either, and
you will spend much longer finding that out mid-Mesa-build instead.

---

## The two toolchains: container glibc vs RC4 cross-toolchain

This is the single most important thing to understand before touching the
pipeline, because almost every portability bug in this guide's
troubleshooting section traces back to it.

`active_env(target)` — the environment every phase function builds
against — always resolves to `build_env_glibc(target)`:

```python
def active_env(target):
    """Return the build environment for the currently running profile.

    Every profile builds against glibc now (musl support was removed --
    smechvisor, the only profile that used it, never touched Qt6/Mesa/KDE
    anyway, so there was nothing worth keeping a second libc track for).
    """
    return build_env_glibc(target)
```

`build_env_glibc()` sets `CC`/`CXX` via `_detect_gcc()` (the container's
own native GCC ≥ 14, required for `std::ranges::to`, a C++23 feature Plasma
6's `libkscreen` and others use), plus `CFLAGS`/`CXXFLAGS`/`LDFLAGS` pointed
at `{target}/usr`. **This is the native-glibc build path** — it is used for
phases that build host-side tooling or packages not yet converted to the
RC4 cross-toolchain.

Separately, `_meson_cross_file()` and `_cmake_cross_toolchain_file()`
generate Meson/CMake cross files pointing at `CROSS_TRIPLET`
(`x86_64-smechos-linux-gnu`) — the RC4 cross-toolchain. As of this guide,
per `SABI.md`'s own running status:

- **Already converted to the RC4 cross-toolchain in production**:
  `phase_kernel`, `phase_wayland`, `phase_wayland_protocols`,
  `phase_libinput`, and `phase_systemd` (plus its sub-chain: `gperf` stays
  native, `libcap`, util-linux's `login`/`su`/`agetty`).
- **Mesa/Qt6/KDE**: conversion is in progress, same incremental
  phase-by-phase approach, hardest phases last. As of RC4 bring-up this
  session, Mesa's cross-build has been proven through its OpenCL/`intel_clc`
  path (the subject of several bugs below); KDE Frameworks/Plasma's
  cross-build was reached and is compiling (`kwin` specifically, after
  several fixes documented below).

**Why this matters for you**: `active_env()` returning native-glibc env
unconditionally means a phase function has to *opt in* to the cross
toolchain per meson/cmake invocation by passing the cross file explicitly.
If you're adding a new phase or extending an existing one, check whether it
passes `cross_file=_meson_cross_file()` (or the CMake equivalent) — if it
doesn't, it's building against the container's native glibc 2.39, not the
RC4 toolchain's glibc 2.41, regardless of what SABI.md's aspirational
status line says.

Important nuance from `_meson_cross_file()`'s own docstring: this is **not**
a cross-architecture build in the instruction-set-translation sense — host
and target are both `x86_64`/Linux, so there's no CPU emulation to do. But
that is a narrower claim than "no exe_wrapper is needed," and an earlier
version of both cross-file generators conflated the two: they explicitly
declared no exe_wrapper (Meson) / an explicitly blanked
`CMAKE_CROSSCOMPILING_EMULATOR` (CMake), reasoning that same-CPU-arch meant
a cross-built binary would just run correctly via a bare `execve()`. That
was wrong, and real exe_wrapper/emulator support was added as a direct
result — see
[The exe_wrapper correction: same CPU arch is not the same ABI](#the-exe_wrapper-correction-same-cpu-arch-is-not-the-same-abi)
below for the full story and the fix. The short version: cross-built
binaries link against the toolchain's own from-source glibc 2.41, **not**
the container's native glibc, so a build-time codegen tool or `try_run()`
probe that CMake/Meson executes mid-build against a cross-built target
binary needs a deliberate, guaranteed-correct loader — not whatever a bare
`execve()` happens to resolve from the binary's own baked RPATH/PT_INTERP
and the ambient `LD_LIBRARY_PATH`. Both cross-file generators now declare a
real wrapper (`_cross_exe_wrapper()`) for exactly this reason.

Separately, `is_cross_build()` reads `true` in Meson regardless (a
cross-file is always passed), which has real, non-obvious consequences —
e.g. Wayland's
own `meson.build` requires an external native `wayland-scanner` whose
version exactly equals `meson.project_version()` whenever
`is_cross_build()` is true, rather than falling back to the one it would
otherwise build as part of the same build. `WAYLAND_VER` is pinned to
`1.26.0` specifically because that's what the container's apt-installed
native `wayland-scanner` reports — a version mismatch here is a confusing,
cross-build-specific failure mode to watch for if you ever bump that pin.

---

## The exe_wrapper correction: same CPU arch is not the same ABI

For a while, both `_meson_cross_file()` and `_cmake_cross_toolchain_file()`
explicitly declared **no** execution wrapper:

- Meson's cross-file had no `exe_wrapper =` entry at all, and no
  `[properties]` section.
- CMake's toolchain file set `set(CMAKE_CROSSCOMPILING_EMULATOR "")` —
  explicitly blanked, rather than left unset.

The reasoning, stated directly in the old docstrings: host and target are
both `x86_64`/Linux, so a cross-built binary's own `PT_INTERP` would
resolve correctly with a bare `execve()`, and no wrapper was needed —
"verified end-to-end by `verify_toolchain.sh`."

**This was wrong**, and it was wrong in a specific, nameable way: it
conflated *CPU architecture* with *glibc ABI identity*. The entire reason
the RC4 cross-toolchain exists is that it builds its own from-source glibc
2.41 (`CROSS_SYSROOT_LIB`), deliberately different from the build
container's native glibc. Running a cross-built binary with a bare
`execve()` lets the kernel resolve its interpreter and shared libraries
however the binary's own baked RPATH/`PT_INTERP` and the *ambient*
`LD_LIBRARY_PATH` (set by whatever phase happened to be running, for that
phase's own purposes) happen to fall out — never a deliberate, guaranteed
"run this against the target glibc" path. On a machine where that happened
to resolve correctly, everything looked fine; there was never a real
guarantee it would elsewhere, or even reliably on the same machine for
every tool.

This is the same general bug shape as the two portability bugs documented
under
[Portability bug class](#portability-bug-class-works-only-on-the-machine-it-was-built-on)
— a build-time mechanism that looks like it's working because of an
environment accident, not because of an explicit contract. Declaring "no
exe_wrapper needed" for a toolchain whose entire purpose is a different
glibc identity is not genuine cross-compilation; it's same-architecture
compilation that happens to often still run.

### The fix

`_cross_exe_wrapper()` (`spk-compile.py`, defined immediately before
`_meson_cross_file()`) generates a small shell script, once per process:

```sh
#!/bin/sh
exec "{CROSS_SYSROOT_LIB}/ld-linux-x86-64.so.2" \
     --library-path "{CROSS_SYSROOT_LIB}:${LD_LIBRARY_PATH:-}" \
     "$@"
```

Every target binary CMake/Meson executes mid-build — codegen tools,
`try_run()` probes, anything the exe_wrapper/emulator mechanism covers —
now runs through this script, which deliberately invokes the binary via
the cross-toolchain's **own** `ld-linux-x86-64.so.2`, with the cross
sysroot's lib directory explicitly on `--library-path`, instead of relying
on whatever the kernel's default ELF-interpreter resolution and the
ambient environment happen to produce.

Both cross-file generators were updated to use it:

- **Meson** (`_meson_cross_file()`): adds `exe_wrapper = '<wrapper path>'`
  under `[binaries]`, plus a new `[properties]` section with
  `needs_exe_wrapper = true` — Meson does not force wrapper usage by
  default when host and build-machine CPU families match, so this
  explicit override is required to make it actually route execution
  through the wrapper rather than silently skipping it.
- **CMake** (`_cmake_cross_toolchain_file()`): sets
  `CMAKE_CROSSCOMPILING_EMULATOR` to the wrapper's path instead of `""`.
  `CMAKE_SYSTEM_NAME` being set unconditionally is what makes
  `CMAKE_CROSSCOMPILING` read `TRUE` in the first place; this emulator is
  what CMake actually consults, once that's true, for anything that needs
  to run a just-built target executable.

This is a real execution wrapper, not a QEMU-style CPU emulator — there is
no instruction-set translation happening, only a deliberate choice of
*which* loader and sysroot resolve the binary's runtime dependencies. That
distinction doesn't make it optional: Meson and CMake both treat "the
build machine can't run this target binary for whatever reason" as needing
an exe_wrapper, and a glibc-identity mismatch on identical CPU hardware
qualifies exactly as much as a CPU-architecture mismatch does.

**Standing rule for any future cross-compile phase/toolchain work in this
codebase**: never reason "same CPU architecture, so no exe_wrapper/emulator
needed" when host and target differ in libc/ABI identity, even subtly. A
real execution wrapper is required whenever build-time tooling executes a
binary built against a different runtime than the one invoking it,
regardless of whether instruction-set translation is involved. Treat "has
a cross-file but blanks the emulator" as a red flag to double-check in this
project, not a stable precedent.

---

## One-time prerequisite: the LLVM/Clang and SPIRV-Translator cross-build workdirs

Mesa's `radeonsi` Gallium driver needs a **target-machine** `llvm-config`
at build time (`dependency('llvm', method: 'config-tool')`), and under
cross-compilation Meson looks for the HOST(=target) machine's LLVM — which
the container's apt-installed `llvm-20-dev` never provides for
`CROSS_TRIPLET`. Mesa's `intel_clc` tool (needed for Anv/Iris's internal
shaders — not just ray-tracing, a wrong assumption corrected during RC4
bring-up) also needs real Clang C++ AST/driver API headers, not just
`libLLVM`. And Mesa's `with_clc` path additionally needs
SPIRV-LLVM-Translator, version-locked to the exact same LLVM build.

None of this is part of the crosstool-ng toolchain itself — it's a
**separate, one-time CMake build prerequisite**, and until recently it was
"hand-built, once, directly on one machine, during early cross-toolchain
verification — never through `spk-compile.py`, never scripted, never
checked in" (quoting `bootstrap_cross_llvm.py`'s own header comment
verbatim). `bootstrap_cross_llvm.py` (repo root) is the real, extracted
recipe — read directly out of the existing working workdirs' own
`CMakeCache.txt`/`cross-toolchain.cmake` files, not reconstructed from
memory — intended to let a clean machine or CI reproduce the same
prerequisite from a plain `git clone`.

**Honest status, stated by the script's own docstring**: *"NOT YET RE-RUN
END TO END ON A CLEAN MACHINE... nobody has actually executed this exact
script from a blank starting point yet to confirm it reproduces them
byte-for-byte."* Treat it as the best available starting point, not a
proven one-command fix, and budget time to debug it on a first run.

What it builds:

- **LLVM/Clang 20.1.2** (`llvmorg-20.1.2` tag, matching the exact version
  the Dockerfile installs natively via `llvm-20-dev`/`libclang-20-dev`, so
  Mesa's own LLVM-major-version-gated patches like
  `_patch_mesa_clc_clang_api` stay correctly gated), cross-compiled scoped
  to `X86;AMDGPU` targets only — `radeonsi`/`amdgpu`'s actual needs, not
  every backend LLVM supports.
- **SPIRV-LLVM-Translator** (`llvm_release_200` branch), built against the
  LLVM cross-build's own CMake package (`LLVMConfig.cmake`), not part of
  the LLVM/Clang build itself.

Both workdirs are controlled by env vars with locally-convenient defaults:

```
SMECHOS_LLVM_WORKDIR              (default: ~/smechos-work/llvm-cross-workdir)
SMECHOS_SPIRV_TRANSLATOR_WORKDIR  (default: ~/smechos-work/spirv-translator-workdir)
```

Run once:

```bash
python3 /home/smech/SmechDeploy/bootstrap_cross_llvm.py
```

This is slow (building LLVM/Clang from source) and does **not** touch any
target rootfs — it's a toolchain prerequisite, not a per-build-root step.
Point `spk-compile.py` at its output via those same two env vars (or just
leave them unset on the machine where the workdirs already exist at the
default path).

If you ever need to copy an already-built workdir to a different host
rather than rebuilding it from scratch there, read
[Portability bug class](#portability-bug-class-works-only-on-the-machine-it-was-built-on)
first — a naive `scp -r` of just the headers is **not** sufficient, and the
two real bugs that taught us that are documented there in full.

---

## The build image (Dockerfile)

`/home/smech/SmechDeploy/Dockerfile` is 258 lines, `FROM ubuntu:24.04`.
Walking through its structure, in order:

1. **Custom apt repo**: adds `apt.smech.xyz` for a CMake version newer than
   Ubuntu 24.04's own repos carry.
2. **Core toolchain + desktop stack, one large `apt-get install`**: covers
   the core build toolchain, X11/XCB/Wayland/EGL/Vulkan headers, fonts,
   input libraries, multimedia, the full Qt6 dev package set, Mesa dev
   packages, KDE Frameworks dev packages, systemd build deps, Calamares,
   Discover/PackageKit deps, GRUB, and squashfs/xorriso for ISO assembly.
3. **Podman `vfs` storage-driver workaround**: this build sometimes needs
   to run *inside* an already-containerized environment (nested podman);
   `vfs` sidesteps overlay-on-overlay storage-driver issues that would
   otherwise break that.
4. **DNS64 resolver config**: specifically for nested podman's own
   networking, so container-in-container name resolution doesn't silently
   break.
5. **GCC 14 install + `update-alternatives`**: `gcc-14`/`g++-14` explicitly
   installed and switched in via `update-alternatives`, with a comment
   noting Plasma 6 needs GCC ≥ 14 for `std::ranges::to` (a C++23 feature).
   This is the native-glibc-path compiler `_detect_gcc()` picks up.
6. **A long sequence of small, scoped `apt-get` blocks, each with an
   explanatory comment pinning exactly why that package exists**. This
   pattern — one apt-get call, one comment explaining the specific
   consumer — repeats throughout the file rather than one giant
   unexplained install list. Examples actually in the file:
   - `libical-dev`/`libnm-dev` — calendar/NetworkManager KDE integration.
   - `libglvnd-dev`/`glslang-tools`/`libclc-18-dev`/`llvm-spirv-18` — Mesa's
     OpenCL/Vulkan loader support.
   - `python3-ply` — needed by Intel's GRL (Gen Ray-tracing Library) kernel
     generation scripts.
   - `gawk` — specifically because GRUB's `genmoddep.awk` needs a real
     `awk`, not `mawk`/`dash`'s builtin.
   - `liburi-perl` + `docbook-xml` + `docbook-xsl` — kdoctools' documentation
     generation pipeline.
   - `libcanberra-dev` — `knotifications`' `notifybyaudio.cpp`.
   - `liblmdb-dev`, `libqrencode-dev` + `libdmtx-dev`, `libpam0g-dev`,
     `libsensors-dev` + `libpcap-dev` — various Plasma/KDE Frameworks
     optional-but-detected dependencies.
   - `fontconfig-config` + `fonts-dejavu-core` — baseline font config so
     Qt/KDE apps don't render with zero fonts available.
   - `libxcvt-dev` — explicitly commented **in anticipation** of kwin's
     RandR mode-timing computation (`kwin computes RandR mode timings via
     libxcvt`) — this package was apt-installed correctly from early on,
     but, as documented in the troubleshooting section below, nothing
     actually *copied* it into the target rootfs until a bug fix late in
     RC4 bring-up. Installed-in-the-container and present-in-the-target are
     two different things — this is the single most repeated lesson in
     this whole document.
   - `x11-xserver-utils` — provides `xrdb`.
   - `hwdata` — PCI/USB ID database various KDE hardware-detection code
     reads.
   - `libepoxy-dev` + `liblcms2-dev` — GL function-pointer loading and
     color management.
7. **Sanity marker**: `/etc/smechos-build-image` — a plain marker file so
   anything running inside the container can confirm "yes, I am actually
   inside the intended build image" rather than some other Ubuntu
   container.
8. **Volumes**: `VOLUME ["/mnt/smechos_build_root", "/mnt/spk-compile-sources"]`
   — declares the two paths the image expects to be bind-mounted (declaring
   them doesn't substitute for actually passing `-v` at `podman run` time;
   see below).
9. **Entrypoint**: `WORKDIR /build`, `COPY spk-compile.py /build/spk-compile.py`,
   `ENTRYPOINT ["python3", "/build/spk-compile.py"]`, `CMD ["smechos-plasma-live"]`.

The `COPY spk-compile.py` step is the operationally important line: **the
script is baked into the image at build time.** Editing `spk-compile.py` on
disk does nothing to a container until the image is rebuilt. This is a
constant source of "I fixed the bug but it's still failing" confusion if
forgotten — see the checklist near the end of this guide.

---

## Building the image

```bash
cd /home/smech/SmechDeploy
sudo podman build -t smechos-builder:latest -f Dockerfile .
```

On a remote host running a separately-maintained experimental fork of the
script (see [Running the build on a remote/cloud host](#running-the-build-on-a-remotecloud-host)),
the equivalent is tagged differently, e.g.
`smechos-builder-autofloor:latest`, built from a build context that copies
in that fork's `spk-compile.py` instead of the canonical one.

**Every time you edit `spk-compile.py`, rebuild the image before
relaunching the container.** There is no live-reload; the old script stays
baked into the image until you rebuild.

---

## spk-compile.py: CLI reference

The script's own usage banner, quoted directly:

```
Usage:
    python3 spk-compile.py smechos                         # full SmechOS build (glibc/OpenRC)
    python3 spk-compile.py smechvisor                      # full SmechVisor build
    python3 spk-compile.py smechos-plasma-live             # full SmechOS live build (glibc/systemd)
    python3 spk-compile.py smechos  --phase kde            # single phase
    python3 spk-compile.py smechvisor --phase kernel
    python3 spk-compile.py smechos  --iso install          # build install ISO
    python3 spk-compile.py smechvisor --iso install
    python3 spk-compile.py smechos-plasma-live --iso live  # build KDE Plasma live ISO
    python3 spk-compile.py --list smechos                  # list phases
    python3 spk-compile.py --version
```

Note the first two usage lines name a `smechos` profile that does not
actually exist in `PROFILES` as of version `2.2.39` — the real profile
names are `smechvisor`, `smechos-plasma-live`, and `smechos-rc4-minimal`
(see the next section). The usage banner's `smechos`/`smechos --iso
install` lines are stale; don't copy them literally.

Real argparse definition:

```python
parser.add_argument("profile", nargs="?", choices=list(PROFILES))
parser.add_argument("--target", default=DEFAULT_TARGET,
                    help=f"Target root (default: {DEFAULT_TARGET})")
parser.add_argument("--phase", metavar="PHASE")
parser.add_argument("--iso",   metavar="TYPE", choices=["install", "shim", "live"])
parser.add_argument("--list",  metavar="PROFILE", choices=list(PROFILES),
                    dest="list_profile")
parser.add_argument("--version", action="store_true")
```

- **`profile`** (positional, optional) — one of `smechvisor`,
  `smechos-plasma-live`, `smechos-rc4-minimal`. For a KDE ISO, this is
  always `smechos-plasma-live`.
- **`--target PATH`** — override the target root. Default:
  `/mnt/smechos_build_root` (`DEFAULT_TARGET`).
- **`--phase NAME`** — run exactly one named phase (by its short name, see
  the phase list below), ignoring the stamp that would otherwise skip it.
  Essential for iterating on a single bug fix without re-running 20+
  already-completed phases.
- **`--iso {install,shim,live}`** — instead of running the phase list, run
  the one ISO-builder function registered for `(profile, iso_type)` in
  `ISO_BUILDERS`. For `smechos-plasma-live`, only `live` is wired up.
- **`--list PROFILE`** — print the numbered phase list for a profile and
  exit, without building anything.
- **`--version`** — print `spk-compile {VERSION}` and exit.

`cmd_build()`'s actual phase-skipping logic (this is the stamp mechanism,
covered in full in its own section below):

```python
for name, fn, desc in phases:
    if not only_phase and _phase_done(profile, name):
        log(f"'{name}' already built — skipping (delete {STAMP_DIR}/{profile}-{name}.done to rebuild)", color=YELLOW)
        continue
    t0 = time.time()
    fn(target)
    _mark_done(profile, name)
    log(f"'{name}' done in {time.time()-t0:.1f}s", color=GREEN)
```

Note the explicit carve-out: **passing `--phase` always runs that phase**,
stamp or no stamp — `only_phase` short-circuits the skip check entirely.
This is the supported way to force a single phase to rerun without
manually deleting its stamp file.

---

## Profiles and phase lists

Three profiles exist in `PROFILES`:

```python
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
```

### `smechos-plasma-live` — the KDE live ISO profile (this guide's subject)

This is the full, 28-entry phase list, quoted verbatim with each phase's
real short name, function, and description:

| # | Phase name | Function | Description |
|---|---|---|---|
| 1 | `userland-glibc` | `phase_bootstrap_userland_glibc` | Bootstrap GNU userland against host glibc |
| 2 | `etc` | `phase_write_etc` | Write `/etc` skeleton |
| 3 | `cmake-bootstrap` | `phase_cmake_bootstrap` | Bootstrap CMake (`CMAKE_BOOTSTRAP_VER`) |
| 4 | `cross-deps` | `phase_cross_deps` | Cross-build Mesa/Qt6 dependency chain (zlib..dbus) — systemd needs zstd/kmod/pam/xkbcommon from it too |
| 5 | `systemd` | `phase_systemd` | Install systemd from Debian packages |
| 6 | `systemd-config` | `phase_systemd_configure` | Configure baseline systemd state |
| 7 | `locale` | `phase_locale` | Generate `en_US.UTF-8` locale |
| 8 | `grub` | `phase_grub` | Compile GRUB 2.12 EFI + BIOS |
| 9 | `wayland` | `phase_wayland` | Build wayland (`WAYLAND_VER`) |
| 10 | `wayland-protocols` | `phase_wayland_protocols` | Build wayland-protocols (`WAYLAND_PROTO_VER`) |
| 11 | `libinput` | `phase_libinput` | Build libinput (`LIBINPUT_VER`) |
| 12 | `mesa` | `phase_mesa` | Compile Mesa stack |
| 13 | `qt-deps` | `phase_qt_deps` | Compile Qt6 modules |
| 14 | `kde` | `phase_kde` | Compile KDE Frameworks + Plasma |
| 15 | `plasma-configure` | `phase_plasma_configure` | Configure display manager (PLM, fallback SDDM) |
| 16 | `kwin-deps` | `phase_kwin_deps` | Copy KWin dependencies |
| 17 | `xwayland-deps` | `phase_xwayland_deps` | Fetch Xwayland + xkbcomp + xkb-data |
| 18 | `qt6uitools` | `phase_qt6uitools` | Check Qt6UiTools is cross-built |
| 19 | `kernel` | `phase_kernel` | Compile Linux 6.12.16 |
| 20 | `firmware` | `phase_firmware` | Bundle full linux-firmware tree |
| 21 | `patch-metadata` | `phase_patch_metadata` | Patch metadata for SmechOS branding |
| 22 | `discover` | `phase_plasma_discover` | Compile Plasma Discover + PackageKit |
| 23 | `calamares` | `phase_calamares` | Build Calamares graphical installer |
| 24 | `firefox` | `phase_firefox` | Install Mozilla Firefox stable |
| 25 | `live-initramfs` | `phase_live_initramfs` | Build busybox live initramfs |
| 26 | `bundle` | `phase_bundle_packages` | Bundle output into spk-installable `.tar.xz` packages |
| 27 | `bundle-spkg` | `phase_bundle_spkg_packages` | Emit per-component `.spkg` packages from recorded manifests |

(`--list smechos-plasma-live` will print this same list, numbered, with
colorized output, straight from the code.)

**Ordering is load-bearing, not cosmetic** — several phases moved position
specifically because something downstream silently needed something
upstream, confirmed by real configure failures, not by inspection:

- `cmake-bootstrap` + `cross-deps` moved ahead of `systemd` (not just ahead
  of `mesa`, which is as far earlier as an older version of this list used
  to move them): `phase_systemd`'s cross-build genuinely needs
  `libkmod`/PAM/`xkbcommon`/`zstd` headers from that same dependency chain.
  Confirmed directly on RC4's first from-scratch `smechos-plasma-live`
  cross-compile run against a truly fresh target: `libkmod.h`,
  `security/pam_appl.h`, `xkbcommon/xkbcommon.h`, `zstd.h: No such file or
  directory`, inside `src/shared` and the udev/locale/`pam_systemd` callers
  that include them.
- `wayland`/`wayland-protocols`/`libinput` moved ahead of `mesa`: Mesa's own
  cross-configure requires `Run-time dependency wayland-client found` —
  confirmed in isolated verification that Mesa's meson build genuinely
  queries for an *already-installed* `wayland-client`, not just
  `wayland-protocols` (which it *can* self-provide as a meson subproject
  fallback when missing). Building Wayland after Mesa, as an earlier
  version of this list had it, meant Mesa's cross-build would never
  actually find it.
- `libeis` is deliberately skipped — GitLab releases for it require auth,
  and it's not in kwin's `REQUIRED` dependency list (the EIS input-emulation
  feature is optional).

### `smechos-rc4-minimal` — boot-to-shell sanity profile

A 10-phase subset on the same systemd/glibc track as
`smechos-plasma-live` (not `smechvisor`'s glibc/OpenRC track), stopping
before any phase that exists only to serve KDE/Mesa/Qt
(`wayland`/`mesa`/`qt-deps`/`kde`/`plasma-configure`/`kwin-deps`/
`xwayland-deps`/`qt6uitools`/`discover`/`calamares`/`firefox`/
`live-initramfs` are all excluded):

| # | Phase name | Function |
|---|---|---|
| 1 | `userland-glibc` | `phase_bootstrap_userland_glibc` |
| 2 | `etc` | `phase_write_etc` |
| 3 | `cmake-bootstrap` | `phase_cmake_bootstrap` |
| 4 | `cross-deps` | `phase_cross_deps` |
| 5 | `systemd` | `phase_systemd` |
| 6 | `systemd-config` | `phase_systemd_configure` |
| 7 | `locale` | `phase_locale` |
| 8 | `grub` | `phase_grub` |
| 9 | `kernel` | `phase_kernel` |
| 10 | `patch-metadata` | `phase_patch_metadata` |

This profile was built specifically to prove SmechInstall's real
device-install path against a genuine RC4-track rootfs, not a
marker-file stand-in — useful as a much faster (~10-phase) smoke test
of the cross-toolchain/cross-deps chain before committing to a full
multi-hour KDE build. If you're debugging the cross-deps chain itself
(zlib through dbus) rather than anything KDE-specific, consider running
this profile first.

### `smechvisor`

The other glibc/OpenRC profile (SmechVisor is a separate project from
SmechOS proper — a hypervisor-adjacent system, out of scope for this
guide beyond noting it shares the same script and shares
`phase_iso_install_smechvisor`/`phase_iso_shim` ISO builders).

---

## The stamp/resume mechanism

`STAMP_DIR = "/mnt/spk-compile-sources/.stamps"` — deliberately **not**
inside the ephemeral container, and deliberately **not** inside the
target-root disk image either; it lives next to the downloaded-source
cache, both bind-mounted from the host.

```python
def _stamp_path(profile, name):
    return os.path.join(STAMP_DIR, f"{profile}-{name}.done")

def _phase_done(profile, name):
    return os.path.exists(_stamp_path(profile, name))

def _mark_done(profile, name):
    ensure(STAMP_DIR)
    with open(_stamp_path(profile, name), "w") as f:
        import datetime
        f.write(datetime.datetime.now(datetime.timezone.utc).isoformat())
```

Each phase gets one stamp file, `{profile}-{phase}.done`, written the
moment that phase's function returns without raising. On the next launch
(even a brand-new container, even after a host reboot — the stamp
directory is on persistent disk), `cmd_build()` checks every phase's stamp
before running it and skips any that's already marked done, printing:

```
'<phase>' already built — skipping (delete /mnt/spk-compile-sources/.stamps/<profile>-<phase>.done to rebuild)
```

**To force one phase to rerun**, either:
- Pass `--phase <name>` explicitly (bypasses the stamp check entirely for
  that one invocation, still writes a fresh stamp on success), or
- Delete that phase's `.done` file directly and do a normal (no `--phase`)
  run — every phase from that point in the list onward that still has a
  valid stamp is still skipped; only the one you deleted (and anything
  after it with no stamp of its own) actually reruns.

Deleting an **earlier** phase's stamp does **not** invalidate a **later**
phase's own progress tracking. This matters specifically for `kde`:
individual per-package progress inside `phase_kde` is tracked by its own
separate mechanism (`kde-pkg` stamps — see
[Phase deep dive: kde](#phase-deep-dive-kde-frameworks--plasma)), which
survive an earlier phase (e.g. `wayland-protocols`) being cleared and
rerun, so bumping a dependency's pinned version and forcing just that one
phase to rebuild does not throw away hours of already-compiled KDE
packages.

A phase function itself has no special resume logic beyond this outer
stamp — if a phase is interrupted partway through (e.g. the container is
killed mid-`kde` phase), the **whole phase** reruns from its own start on
the next launch, since no stamp was ever written for it. This is why
`phase_kde` has its own internal per-package stamping (see below) layered
on top of the coarser phase-level stamp — without it, a kill during hour 4
of a 6-hour KDE phase would mean starting that phase completely over.

---

## Environment and path layout inside a phase

Every phase function receives one argument, `target` — the absolute path
to the target rootfs (`/mnt/smechos_build_root` by default, or whatever
`--target` set). A phase typically:

1. Calls `sources(target)` to get/create the source-cache directory
   (`/mnt/spk-compile-sources`, next to the target root, not inside it).
2. Calls `active_env(target)` (or, for cross-built phases, builds its own
   env dict and merges in `_meson_cross_file()`/`_cmake_cross_toolchain_file()`)
   to get the environment dict to build with.
3. Downloads a tarball via `download(url, dest)` (routed through the
   IPv4-only `getaddrinfo` monkeypatch at the top of the file — see below).
4. Extracts, configures (`meson_install()` or `cmake_install()` — shared
   helpers), builds, and installs into `{target}/usr/...`.
5. For `phase_kde` specifically, also records a per-component file manifest
   (`_record_component_manifest`) consumed later by `phase_bundle_spkg_packages`.

### The IPv4-only monkeypatch

Near the top of the file, before any other logic:

```python
_real_getaddrinfo = socket.getaddrinfo
def _ipv4_only_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    return _real_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)
socket.getaddrinfo = _ipv4_only_getaddrinfo
```

This exists because the build host's outbound IPv6 is a confirmed routing
black hole (no RST, no ICMP unreachable — just silence) for at least one
real destination (`gitlab.freedesktop.org`'s Fastly-fronted IPv6 endpoint).
`curl` survives this via Happy Eyeballs (races v4/v6 concurrently); Python's
`socket.create_connection()` doesn't race — it walks `getaddrinfo()`'s
result list in order, and `getaddrinfo()` returns IPv6 first by default.
With several dead IPv6 addresses each eating a full timeout before falling
through to a working IPv4 one, a single `download()` call was measured
taking *minutes*. The monkeypatch is global and permanent for the process's
whole lifetime — every `download()` call in every phase benefits, and
there's no legitimate reason for outbound IPv6 anywhere else in this
script either.

If you ever port this script to a host where outbound IPv6 genuinely works
and is faster, this monkeypatch will not hurt you — forcing IPv4 is a
strictly-safer default regardless of whether the host-specific routing bug
is actually present.

### `build_env_glibc()` — the native-glibc build environment

```python
def build_env_glibc(target):
    e = dict(os.environ)
    e["SMECH_TARGET"] = target
    e.pop("TARGET", None)
    e["CC"], e["CXX"] = _detect_gcc()
    prefix = f"{target}/usr"
    e["PATH"] = f"{prefix}/bin:{e.get('PATH', '/usr/local/bin:/usr/bin:/bin')}"
    e["PKG_CONFIG_PATH"] = (
        f"{prefix}/lib/{MULTIARCH_TRIPLET}/pkgconfig:{prefix}/lib/pkgconfig:{prefix}/share/pkgconfig:"
        f"/usr/lib/{MULTIARCH_TRIPLET}/pkgconfig:/usr/share/pkgconfig:/usr/lib/pkgconfig"
    )
    e["CFLAGS"]   = f"-I{prefix}/include -std=gnu17 -fpermissive"
    e["CXXFLAGS"] = f"-I{prefix}/include"
    e["LDFLAGS"]  = f"-L{prefix}/lib/{MULTIARCH_TRIPLET} -L{prefix}/lib"
    e["LD_LIBRARY_PATH"] = f"{prefix}/lib/{MULTIARCH_TRIPLET}:{prefix}/lib"
    e["XDG_DATA_DIRS"] = f"{prefix}/share:" + e.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share")
    e["FORCE_UNSAFE_CONFIGURE"] = "1"
    ensure(BUILD_TMP)
    e["TMPDIR"] = BUILD_TMP
    return e
```

A few details worth calling out explicitly, because each one is the fix
for a real bug encountered during bring-up, baked into the code as the
only comment explaining it:

- **`CFLAGS` pins `-std=gnu17`, but `CXXFLAGS` does not pin any
  `-std=`.** GCC 14 switched its *default* C dialect from `gnu17` to
  `gnu23`. That switch — not any C89-vs-C99 age difference — is what broke
  bash's `mkbuiltins.c` (gnu23 strictly rejects old K&R empty-parens
  prototypes like `write_documentation();` as "zero arguments" when the
  real signature takes arguments). Pinning all the way back to `gnu89`
  "fixed" that but overcorrected, breaking a *different* package
  (coreutils' C99 `for (int i = ...)` loop-variable declarations). `gnu17`
  — GCC's own pre-14 default — is the genuinely-correct middle ground:
  fully C99/C11-featured, without gnu23's new K&R-prototype strictness.
  This is scoped to C only, deliberately: C++23 strictness is the entire
  *reason* GCC ≥ 14 is required in the first place (`std::ranges::to`), so
  loosening `CXXFLAGS` the same way would defeat the purpose.
- **`XDG_DATA_DIRS` prepends the target's own `/usr/share`.** kdoctools'
  `meinproc6` (a real, target-installed binary invoked un-chrooted, like
  everything else in this build) looks up its own DTD/catalog files via
  `QStandardPaths::GenericDataLocation`, driven entirely by
  `XDG_DATA_DIRS`. Left unset, it defaults to the *container's* own
  `/usr/share`, which never has kdoctools' files (only `{target}/usr/share`
  does) — any later package that builds documentation through kdoctools
  (`kpackage` was first to hit this) dies with "Could not find kdoctools
  catalogs."
- **`TMPDIR` is explicitly routed to `BUILD_TMP`.** GCC's own internal temp
  files (`.s`, PCH) follow `$TMPDIR`, independently of wherever source gets
  extracted and built — simply extracting sources onto disk-backed storage
  is not sufficient if `$TMPDIR` is left defaulting to the tiny RAM-backed
  `/tmp`.

This function (and this whole section's worth of hard-won detail) is worth
reading in full before modifying any phase — most "mysterious" build
failures that look package-specific turn out to be one of these
environment assumptions not holding for the new package.

---

## Running the build locally

A full run, with every volume mount the current pipeline actually needs:

```bash
sudo podman run --rm \
  -v /mnt/smechos_build_root:/mnt/smechos_build_root \
  -v /mnt/smechos_build_tmp:/mnt/smechos_build_tmp \
  -v /mnt/spk-compile-sources:/mnt/spk-compile-sources \
  -v /home/smech/x-tools:/home/smech/x-tools \
  -v /home/smech/smechos-work/llvm-cross-workdir:/home/smech/smechos-work/llvm-cross-workdir \
  -v /home/smech/smechos-work/spirv-translator-workdir:/home/smech/smechos-work/spirv-translator-workdir \
  --name smechos-builder \
  localhost/smechos-builder:latest \
  smechos-plasma-live
```

**The last three mounts (`x-tools`, `llvm-cross-workdir`,
`spirv-translator-workdir`) are easy to forget**, because they're only
needed once a phase actually tries to invoke the RC4 cross-toolchain or
Mesa's LLVM/SPIRV-Translator dependency — a run that never reaches those
phases (e.g. stopped early via `--phase`) won't surface the omission. The
real symptom when they're missing: `CMAKE_CXX_COMPILER:
/home/smech/x-tools/x86_64-smechos-linux-gnu/bin/x86_64-smechos-linux-gnu-g++
is not a full path to an existing compiler tool` — the cross-toolchain
*path* is baked into the generated cross-file/toolchain-file regardless of
whether the directory is actually mounted, so the failure only appears
once CMake/Meson actually tries to probe that compiler.

To check on a running build without attaching to it:

```bash
sudo podman ps -a                                        # is it still running, or exited?
sudo podman logs --tail 200 smechos-builder 2>&1          # last 200 lines, direct, live
sudo podman logs smechos-builder 2>&1 | grep -n '\[ERROR\]'  # any hard errors so far
```

**Do not** redirect `podman logs` to a file with `&` in the background and
trust that file as a live tail later:

```bash
# DO NOT DO THIS AND THEN TRUST THE FILE LATER:
sudo podman logs smechos-builder > build.log 2>&1 &
```

This is a **one-shot snapshot**, not `podman logs -f` (follow mode). It
captures whatever the logs were *at that exact instant* and then the
background redirect process exits — the file never updates again, no
matter how much longer the container keeps running. This was discovered
the hard way during RC4 bring-up: the file's last lines showed an
innocuous libcap doc-install step, giving zero hint that the container had
actually exited with an error 40 minutes earlier (confirmed separately via
`podman ps -a` showing `Exited (1) 41 minutes ago`). If you want a
continuously-updating log file, use `podman logs -f ... > file.log 2>&1 &`
(note the `-f`) — but even then, prefer just running `podman logs --tail N`
directly when you want a status check; it's one command, always accurate,
and costs nothing extra.

To run a single phase for iteration (after an image rebuild following a
code fix):

```bash
sudo podman run --rm \
  -v /mnt/smechos_build_root:/mnt/smechos_build_root \
  -v /mnt/smechos_build_tmp:/mnt/smechos_build_tmp \
  -v /mnt/spk-compile-sources:/mnt/spk-compile-sources \
  -v /home/smech/x-tools:/home/smech/x-tools \
  -v /home/smech/smechos-work/llvm-cross-workdir:/home/smech/smechos-work/llvm-cross-workdir \
  -v /home/smech/smechos-work/spirv-translator-workdir:/home/smech/smechos-work/spirv-translator-workdir \
  localhost/smechos-builder:latest \
  smechos-plasma-live --phase kde
```

---

## Running the build on a remote/cloud host

Running this on a rented cloud instance (e.g. a Hetzner CCX-series VM) is
fully supported — the pipeline has no built-in notion of "local" vs
"remote," it's the exact same container image and the exact same command
line — but it's where every portability assumption the local-only history
of this codebase was quietly resting on gets tested for the first time.
Budget for that explicitly; it is not just "copy files and run."

The practical workflow that was used during RC4 bring-up:

1. Provision the instance, install Podman.
2. Either rebuild the cross-toolchain and LLVM/SPIRV-Translator workdirs on
   that host from scratch (slow but definitionally portable), **or** copy
   the existing local workdirs over — if you do the latter, read
   [Portability bug class](#portability-bug-class-works-only-on-the-machine-it-was-built-on)
   first; a plain `scp -r` of headers alone is not sufficient and cost real
   debugging time to discover.
3. `scp` (or otherwise transfer) `spk-compile.py` into the remote build
   context, build the image there (`podman build`), and launch exactly the
   same way as the local run above, with paths adjusted to wherever the
   cross-toolchain/workdirs actually landed on that host.
4. Because you are paying for compute time by the hour on a rented
   instance, treat every container exit as something to check immediately
   (`podman ps -a`, `podman logs --tail N`) rather than assuming "still
   running" — a crashed container sitting idle is pure wasted spend, and a
   multi-hour KDE/Mesa build is expensive enough that catching a crash
   within minutes instead of hours matters.
5. **Tear the instance down once the build either finishes or is no longer
   actively making progress.** A cloud VM left running after its job is
   done is the single most avoidable cost in this whole workflow.

---

## Portability bug class: "works only on the machine it was built on"

This is distinct from, and was discovered *after*, the already-known
host/target glibc ABI class (where a binary built against the container's
glibc 2.39 might not run against the RC4 toolchain's glibc 2.41 target, or
vice versa — the reason the cross-toolchain conversion effort exists at
all). This class is about **build-time tooling** that silently bakes in
absolute paths from the machine it was configured on, and therefore breaks
the instant its workdir is copied to a different machine — even though
every individual file transferred correctly and exists at the expected
path.

Three concrete, confirmed instances, all hit while standing up Mesa's
OpenCL/`intel_clc` path on a second host after it already worked on the
first:

### 1. `llvm-config` self-relocation

`llvm-config --includedir` bakes the dev-tree `SRC_ROOT`/`OBJ_ROOT`
absolute paths **at LLVM configure time**. When the workdir is copied to a
different host where those exact baked paths don't exist, `llvm-config`
doesn't error — it silently falls back to "installed binary" mode and
reports its own *build-tree* `include/` directory (generated headers only,
e.g. `Config/*.h`) instead of the real hand-written source tree
(`llvm/include/llvm/ADT/ArrayRef.h` and friends — exactly what Mesa's
`clc_helpers.cpp` needs).

This is genuinely dangerous because it fails **silently and
host-dependently**: on whichever machine still matches the original
configure-time path, everything looks fine; on any other machine, Meson's
own `dependency('llvm')` resolution (which sources its `-isystem` flag from
this exact value — confirmed by reading the real generated compile
command) silently gets the wrong, incomplete include path, and the first
visible symptom is a missing-header compile error several build steps
later, nowhere near the actual root cause.

**Fix**: make the build-tree include dir self-contained regardless of
host, by merging the real source headers into it directly. `phase_mesa`
now does this unconditionally at the top of the phase, labeled in-code as
"Bug #34":

```python
for sub in ("llvm", "llvm-c"):
    src = os.path.join(CROSS_LLVM_WORKDIR, "llvm-project-llvmorg-20.1.2",
                        "llvm", "include", sub)
    dst = os.path.join(CROSS_LLVM_BUILD, "include", sub)
    shutil.copytree(src, dst, dirs_exist_ok=True)
```

### 2. `llvm-c/` is a sibling directory, not a nested one

The first fix attempt merged only `llvm/include/llvm` — reasoning that
`ArrayRef.h` lives under `llvm/include/llvm/ADT/`. That got Mesa compiling
further (object count climbed from ~381 to 390+ out of ~3016), then hit a
*new* error: `llvm/Support/DataTypes.h:19:10: fatal error: llvm-c/DataTypes.h:
No such file or directory`. `llvm-c/` is a **separate, sibling top-level
directory** directly under `llvm/include/` — not nested under
`llvm/include/llvm/` — and `ArrayRef.h` transitively includes it. The fix
above already shows the corrected version (looping over both `"llvm"` and
`"llvm-c"`); if you're reading an older copy of this phase, check for this
exact gap.

### 3. CMake `.pc` files have zero relocation support at all

Unlike `llvm-config`'s runtime fallback (silently wrong, but at least it
doesn't hard-fail), a CMake-generated `.pc` file bakes an absolute
`prefix=` line as **literal text at configure time**, with no fallback
logic whatsoever. `LLVMSPIRVLib.pc` (from SPIRV-LLVM-Translator), after
being copied to a second host, still read:

```
prefix=/home/smech/smechos-work/spirv-translator-workdir/build
```

— the *original* machine's path, verbatim, even though the real header
file existed at the correct host-relative path the whole time. `pkg-config`
dutifully reports `Cflags`/`Libs` rooted at a path that only exists on the
machine the file was generated on, and the actual failure
(`LLVMSPIRVLib/LLVMSPIRVLib.h: No such file or directory`) looks exactly
like a missing-file problem even though the file is present and correct.

Before concluding this, a stale-cached-build theory was explicitly ruled
out by reading `meson_install()`'s own source: it unconditionally
`shutil.rmtree()`s and recreates its build directory on every single call,
so a cached `build.ninja` was never a plausible explanation. The true
cause was the `.pc` file's own baked text, confirmed directly with `cat`.

**Fix**, in `phase_mesa` (labeled "Bug #35"):

```python
spirv_pc_path = os.path.join(CROSS_SPIRV_TRANSLATOR_BUILD, "LLVMSPIRVLib.pc")
with open(spirv_pc_path) as f:
    spirv_pc_txt = f.read()
correct_prefix_line = f"prefix={CROSS_SPIRV_TRANSLATOR_BUILD}"
if not spirv_pc_txt.startswith(correct_prefix_line):
    spirv_pc_txt = re.sub(r"^prefix=.*$", correct_prefix_line,
                           spirv_pc_txt, count=1, flags=re.MULTILINE)
    with open(spirv_pc_path, "w") as f:
        f.write(spirv_pc_txt)
```

### The general lesson

Any time a build-prerequisite workdir is produced on one machine and
consumed on another — whether via `scp`, a shared NFS mount, or a prebuilt
release tarball — **check every CMake-generated `.pc`/`.cmake` file for a
baked absolute path**, and separately check any tool with its own runtime
self-location logic (`llvm-config`, `pkg-config` itself in some
configurations, autotools' `libtool` archives) for a *silent* fallback
rather than a hard error. The silent-fallback case is the dangerous one,
because it produces a plausible-but-wrong answer instead of an obvious
failure.

---

## Version pins reference

All `*_VER` constants, as of this guide, with the real reason for each
non-obvious pin (quoted/paraphrased from the code's own comments):

| Constant | Value | Why pinned here |
|---|---|---|
| `LINUX_VER` | `6.12.16` | Kernel version built by `phase_kernel`. |
| `GRUB_VER` | `2.12` | Bootloader, compiled EFI + BIOS. |
| `QT6_VER` | `6.11.2` | Bumped from `6.10.3`: `plasma-activities-6.8.0`'s CMakeLists hard-requires `Qt6 >= 6.11.0` (confirmed via real configure failure). `6.11.2` is the latest `6.11.x` patch, satisfying the floor without jumping to the newer `6.12.0` minor speculatively. |
| `PLASMA_VER` | `6.8.0` | RC4 dropped the earlier "bullet-proof KDE" LTS pin (Plasma 6.6/KF6 6.24) — `_resolve_kde_versions()` now always resolves genuinely-latest upstream. This value is just the last-known-good the resolver found; it's overwritten at build time by `cmd_build()`. |
| `KF6_VER` | `6.31.0` | Same as above — resolved dynamically, this is a fallback/reference value. |
| `MESA_VER` | `24.3.4` | Mesa release built by `phase_mesa`. |
| `OPENRC_VER` | `0.54` | SmechVisor/`smechos` OpenRC-track only, not used by `smechos-plasma-live`. |
| `APPSTREAM_VER` | `1.0.4` | Plasma Discover's metadata backend. |
| `PACKAGEKIT_VER` | `1.3.0` | Discover's package-management backend. |
| `PACKAGEKITQT_VER` | `1.1.4` | Qt bindings for PackageKit. |
| `SYSTEMD_VER` | `256.7` | Installed from Debian packages, not built from source (see `phase_systemd`). |
| `CALAMARES_VER` | `3.3.14` | Installer, built from `Smech-Labs/calamares` git, `smechos-main` branch — a fork, not stock upstream. |
| `BUSYBOX_VER` | `1.36.1` | Live-boot initramfs (`phase_live_initramfs`). |
| `LINUX_FIRMWARE_VER` | `20260910` | Pinned upstream release **tag** at `git.kernel.org/.../linux-firmware.git` — explicitly **not** the Ubuntu-repackaged `linux-firmware` `.deb`. |
| `UNIFONT_VER` | `17.0.05` | GNU Unifont from `ftp.gnu.org`, used to self-generate `grub-mkrescue`'s `unicode.pf2` menu font rather than relying on Debian/Ubuntu's prebuilt one. |
| `WAYLAND_PROTO_VER` | `1.49` | Bumped from `1.48` (RC4): kwin's CMakeLists hard-requires `WaylandProtocols >= 1.49` — confirmed via the real "Found unsuitable version 1.48" CMake configure failure. Separate pin from KDE's own `plasma-wayland-protocols`. |
| `WAYLAND_VER` | `1.26.0` | Bumped from `1.25.0`: KWayland's own CMakeLists calls `find_package(Wayland 1.26 ...)` — a real floor KDE 6.8's KWayland raised, confirmed by the real configure error (not a pkg-config lookup bug — `wayland-client.pc` was found correctly; the *reported* version was simply too old). Also must track the container's native `wayland-scanner` version exactly under cross-build mode (see the cross-toolchain section above) — currently `1.25.0`→ pin kept in step via direct version-string matching. |
| `LIBINPUT_VER` | `1.28.0` | Built by `phase_libinput`, feeds kwin/libinput's cross-build. |
| `LIBDRM_VER` | `2.4.127` | Bumped from `2.4.123`: kwin's CMakeLists also hard-requires `Libdrm >= 2.4.127`, confirmed the same way as `WAYLAND_PROTO_VER` above (both surfaced together in the same `feature_summary()` CMake error listing both as missing-by-version). `libdrm.so.2`'s SONAME is unchanged across this range, so the bump is a safe minor/ABI-compatible version change. |

A general rule visible across every bump in this table: **the project
bumps to exactly the real upstream floor, never speculatively further** —
e.g. `QT6_VER`'s bump went to `6.11.2` (latest `6.11.x` patch) rather than
jumping straight to the newer `6.12.0` minor; `WAYLAND_PROTO_VER` went to
exactly `1.49`, not the latest available release. If you hit a new version
floor, the established practice is: find the *exact* real floor from the
actual configure/build failure (never guess), bump to the latest patch
release *within* that minor line unless there's a specific reason to go
further, and record the real error message in a comment next to the
constant so the next person doesn't have to re-derive it.

---

## Env var override reference

| Env var | Overrides | Default | Purpose |
|---|---|---|---|
| `SMECHOS_TOOLCHAIN_PREFIX` | `CROSS_TOOLCHAIN_PREFIX` | `/home/smech/x-tools/x86_64-smechos-linux-gnu` | Root of the RC4 crosstool-ng cross-toolchain install. |
| `SMECHOS_LLVM_WORKDIR` | `CROSS_LLVM_WORKDIR` (→ `CROSS_LLVM_BUILD`, `CROSS_LLVM_CONFIG`) | `/home/smech/smechos-work/llvm-cross-workdir` | Root of the cross-built LLVM/Clang 20.1.2 workdir (see `bootstrap_cross_llvm.py`). |
| `SMECHOS_SPIRV_TRANSLATOR_WORKDIR` | `CROSS_SPIRV_TRANSLATOR_WORKDIR` (→ `CROSS_SPIRV_TRANSLATOR_BUILD`) | `/home/smech/smechos-work/spirv-translator-workdir` | Root of the cross-built SPIRV-LLVM-Translator workdir. |

Derived constants built from these (not independently overridable — change
the parent env var instead):

- `CROSS_TOOLCHAIN_BIN = f"{CROSS_TOOLCHAIN_PREFIX}/bin"`
- `CROSS_SYSROOT_LIB = f"{CROSS_TOOLCHAIN_PREFIX}/{CROSS_TRIPLET}/sysroot/lib"`
- `CROSS_LLVM_BUILD = f"{CROSS_LLVM_WORKDIR}/cross-build"`
- `CROSS_LLVM_CONFIG = f"{CROSS_LLVM_BUILD}/bin/llvm-config"`
- `CROSS_SPIRV_TRANSLATOR_BUILD = f"{CROSS_SPIRV_TRANSLATOR_WORKDIR}/build"`
- `CROSS_CLANG_SRC_INCLUDE = f"{CROSS_LLVM_WORKDIR}/llvm-project-llvmorg-20.1.2/clang/include"`
  — a literal sub-path off the LLVM workdir, needed because `clc_helpers.cpp`
  directly `#include`s real Clang C++ API headers (`<clang/Config/config.h>`
  first, confirmed real others follow once that one resolves) — Clang is a
  sibling LLVM-monorepo subproject with its own separate include tree that
  nothing auto-discovers through Meson's LLVM dependency resolution alone.

All three top-level env vars exist for exactly one reason, stated directly
in the code: these two workdirs' paths used to be flat hardcoded strings
pointing into one person's home directory — real and working on that one
machine, silently broken for anyone else who cloned the repo. The env-var
indirection with a locally-convenient default is what makes "it works on
my machine" into "it works on my machine by default, and is one env var
away from working anywhere."

---

## Walkthrough: a full build from an empty build root

Assuming the disk image is mounted, the cross-toolchain and LLVM/SPIRV
workdirs already exist (either built locally or downloaded), and the image
is built:

```bash
# 1. Sanity-check the phase list before committing to a multi-hour run
sudo podman run --rm localhost/smechos-builder:latest \
  smechos-plasma-live --list smechos-plasma-live
# (or, without --list even needing a container: python3 spk-compile.py --list smechos-plasma-live)

# 2. Launch the real build, named so you can check on it later
sudo podman run --rm \
  -v /mnt/smechos_build_root:/mnt/smechos_build_root \
  -v /mnt/smechos_build_tmp:/mnt/smechos_build_tmp \
  -v /mnt/spk-compile-sources:/mnt/spk-compile-sources \
  -v /home/smech/x-tools:/home/smech/x-tools \
  -v /home/smech/smechos-work/llvm-cross-workdir:/home/smech/smechos-work/llvm-cross-workdir \
  -v /home/smech/smechos-work/spirv-translator-workdir:/home/smech/smechos-work/spirv-translator-workdir \
  --name smechos-builder \
  localhost/smechos-builder:latest \
  smechos-plasma-live &

# 3. Periodically check status WITHOUT trusting a stale redirected file
sudo podman ps -a
sudo podman logs --tail 100 smechos-builder 2>&1
sudo podman logs smechos-builder 2>&1 | grep -n '\[ERROR\]'

# 4. If it exits with an error, diagnose, fix spk-compile.py, rebuild the image:
sudo podman build -t smechos-builder:latest -f Dockerfile .

# 5. Relaunch -- already-completed phases are skipped automatically via stamps
sudo podman run --rm \
  -v /mnt/smechos_build_root:/mnt/smechos_build_root \
  -v /mnt/smechos_build_tmp:/mnt/smechos_build_tmp \
  -v /mnt/spk-compile-sources:/mnt/spk-compile-sources \
  -v /home/smech/x-tools:/home/smech/x-tools \
  -v /home/smech/smechos-work/llvm-cross-workdir:/home/smech/smechos-work/llvm-cross-workdir \
  -v /home/smech/smechos-work/spirv-translator-workdir:/home/smech/smechos-work/spirv-translator-workdir \
  --name smechos-builder \
  localhost/smechos-builder:latest \
  smechos-plasma-live

# 6. Once BUILD COMPLETE prints, build the ISO itself (same mounts, different args):
sudo podman run --rm \
  -v /mnt/smechos_build_root:/mnt/smechos_build_root \
  -v /mnt/smechos_build_tmp:/mnt/smechos_build_tmp \
  -v /mnt/spk-compile-sources:/mnt/spk-compile-sources \
  localhost/smechos-builder:latest \
  smechos-plasma-live --iso live
```

Expect this to take several hours end to end — Mesa and KDE Frameworks +
Plasma alone are multi-hour compiles even on a reasonably fast multi-core
host, and this walkthrough assumes no further portability bugs surface
(realistically, budget time for at least a few, especially on a brand-new
host — see the troubleshooting catalog).

---

## Phase deep dive: kde (Frameworks + Plasma)

`phase_kde` is the single largest and most failure-prone phase — it
compiles the entire KF6 Frameworks stack plus every Plasma component, each
as its own CMake package.

### Per-package stamping

Beyond the coarse phase-level stamp (`kde-*.done` in `STAMP_DIR`), this
phase tracks **per-package** progress so that killing the container
mid-phase doesn't throw away hours of already-compiled packages. This is
why the troubleshooting section above notes that an earlier phase's stamp
being cleared and rerun does not invalidate `kde`'s own already-completed
per-package progress — they're tracked independently.

### `pkg_extra` — per-package extra CMake flags

A dict keyed by package `name`, consumed by `cmake_install()`, is the
established mechanism for passing extra flags to one specific package
without touching the general-purpose build logic every other package
shares. Real, current entries include:

- `prison`: `-DZXing_DIR=...` (ZXing barcode library location).
- `plasma-desktop`: various `-DBUILD_KCM_*_X11=OFF` flags (disabling X11-only
  System Settings modules on a Wayland-first build).
- `kpty`: `-DCMAKE_DISABLE_FIND_PACKAGE_UTEMPTER=ON`.
- `syntax-highlighting`: `-DKATEHIGHLIGHTINGINDEXER_EXECUTABLE=...` — points
  at a natively-built helper binary (see
  [The native-host-tool-build pattern](#the-native-host-tool-build-pattern)
  below).
- `kwin`: `-DQTWAYLANDSCANNER_KDE_EXECUTABLE=...` — same pattern, added
  during RC4 bring-up (see the troubleshooting catalog).

If you hit a CMake configure error for a specific KDE package that offers
an escape-hatch variable like these (check the real `CMakeLists.txt` in the
extracted source tree under `BUILD_TMP` before assuming you need a deeper
fix), add an entry to this dict rather than inventing a parallel mechanism.

### Dependency-copy blocks

Several KDE packages need a library the apt-installed container packages
ship but that was never actually copied into the target rootfs by any
earlier phase — `phase_kde` is where these get patched in, one block per
missing dependency, each following the same shape: copy the header(s),
copy the `.pc` file (rewriting its path if it lives under a multiarch
subdirectory), copy the `.so`/`.so.N`/`.so.N.M.P` files. Established
precedent packages fixed this way: `pcap`, `sensors`, `canberra`, `ZXing`,
`libnm`, `modemmanager`, and — added during RC4 bring-up — `libxcvt` (see
the troubleshooting catalog for the full story on why `libxcvt` was missed
originally despite being apt-installed with an anticipatory comment).

If a KDE package's CMake configure reports a missing `pkg-config` module
that you can confirm **is** apt-installed in the Dockerfile (check with
`podman run --rm --entrypoint sh <image> -c 'dpkg -L <pkg>-dev <pkg>N'`
against the running build image to get the real on-disk paths), this copy
block is almost certainly the right shape of fix — find where the existing
blocks live in `phase_kde` and add a sibling block following the identical
structure.

---

## Phase deep dive: mesa

Covered in detail already under
[Portability bug class](#portability-bug-class-works-only-on-the-machine-it-was-built-on)
for its LLVM/SPIRV-Translator-specific bugs. Structurally, `phase_mesa`:

1. Builds `mesa_env = dict(active_env(target))` as its base environment.
2. Applies the LLVM-header self-relocation fix (merging
   `llvm/include/{llvm,llvm-c}` into the cross-build tree) unconditionally,
   every run — cheap (a `copytree` with `dirs_exist_ok=True`) and harmless
   on a host where the paths already happen to resolve correctly, so there
   is no reason to make it conditional on detecting the bug first.
3. Sets `PKG_CONFIG_PATH` to include `CROSS_SPIRV_TRANSLATOR_BUILD`, then
   applies the `.pc`-prefix-rewrite fix for `LLVMSPIRVLib.pc`, same
   unconditional-but-idempotent shape (checks the file's current content
   before rewriting, so re-running this on a host where the prefix is
   already correct is a no-op).
4. Cross-compiles Mesa via Meson, with `llvm-config` pinned to
   `CROSS_LLVM_CONFIG` in the generated cross-file so Mesa's
   `dependency('llvm', method: 'config-tool')` resolves against the
   target's own LLVM under cross-compilation rather than the container's
   native one.
5. Scopes `intel-rt` to its default (auto/enabled) — an earlier attempt to
   sidestep the Clang-dependency requirement by disabling `intel-rt` was
   based on a wrong assumption: `-Dintel-rt` only gates ray-tracing
   specifically, **not** `intel_clc` itself, which Anv/Iris have always
   needed regardless (confirmed: the Dockerfile's `libclang-20-dev` install
   comment already said as much).

---

## Phase deep dive: live-initramfs

`phase_live_initramfs` builds a **static** busybox (`BUSYBOX_VER`,
currently `1.36.1`) and assembles a minimal initramfs tree that:

1. Mounts `proc`/`sysfs`/`devtmpfs`.
2. Locates and mounts the boot medium (`/dev/sr0`, `/dev/sda`, `/dev/sdb`,
   `/dev/sdc`, tried in order) as an ISO9660 filesystem.
3. Mounts the squashfs root read-only from `/mnt/cdrom/live/filesystem.squashfs`.
4. Layers a tmpfs-backed overlayfs on top for a writable live session.
5. Moves `/dev`, `/proc`, `/sys` into the new root and `switch_root`s into
   it.

Busybox is built **statically linked**, with an explicit comment
explaining a real, previously-hit failure mode: an earlier attempt left the
dynamic-linking default in place, and the resulting dynamically-linked
`busybox` couldn't find its interpreter inside the initrd's own minimal
filesystem — manifesting as a kernel panic, "No working init found." The
fix is a direct in-place substitution in the generated `.config`
(`# CONFIG_STATIC is not set` → `CONFIG_STATIC=y`), not a blind append —
appending a second, duplicate `CONFIG_STATIC=y` while the original
"not set" line was still present got silently dropped by `make oldconfig`
in an earlier attempt. Busybox 1.36.1's Makefile also has no
`olddefconfig` target at all (confirmed: "No rule to make target") and
`oldconfig` itself is interactive-only and unreliable fed `EOF` stdin
under a non-interactive container run — so the fix goes straight from the
sed-patched `.config` to `make`, relying on busybox's own build system to
validate internally (confirmed via the build log literally printing
"Static linking against glibc..." and `ldd busybox` confirming "not a
dynamic executable" afterward).

Although every compile phase now goes through the RC4 cross-toolchain,
busybox is statically linked either way, so there is no runtime
glibc-version dependency regardless — it's built with the cross toolchain
purely for build-tooling consistency (one GCC 14.2.0/glibc 2.41 toolchain
everywhere, not a second untracked host-GCC code path), not because a
static binary needs it.

The init script itself also contains substantial inline diagnostic
scaffolding (background `chroot`+`sleep` loops dumping `/proc/<pid>/environ`,
`journalctl`, `dmesg`, and `coredumpctl` output to `/dev/ttyS0`) left over
from debugging a specific `kwin_wayland` crash-on-boot issue. These
diagnostics run as real root with no systemd/sandboxing involved, which is
deliberate — every systemd-unit-based attempt at the same diagnostic
(standalone units under several orderings, `ExecStartPre`/`ExecStartPost`
drop-ins) reported "Started" successfully via `systemctl` yet produced zero
actual diagnostic output, for reasons never fully isolated. If you're
hunting a similar post-boot crash, these loops are a working template —
note in particular the comment explaining why the diagnostic `chroot`s
*immediately* rather than after a `sleep`: switch_root's cleanup deletes the
old initramfs root's own `busybox` (and therefore the `chroot` applet)
out from under an already-running background process if it sleeps first
outside the chroot.

Permissions on `/dev/dri/renderD128` and `/dev/dri/card0` are force-set to
`666` directly in the init script rather than relied on via udev rules —
`60-drm.rules` ships `GROUP="render" MODE="0666"` for `renderD*`, but a real
boot confirmed via a delayed diagnostic that this rule never actually
applies on this build (the device stays `root:root 600` regardless of
group-membership changes), for reasons not otherwise isolated. This was the
direct cause of `kwin_wayland_wr` immediately dumping core on every boot
despite `virtio_gpu` loading correctly — worth checking first if you see
the same symptom.

---

## Phase deep dive: iso-live

`phase_iso_live_smechos` assembles the final bootable ISO. Key structural
points:

- **Output path is deliberately not `/tmp`**: `iso_out =
  os.path.join(os.path.dirname(target.rstrip("/")), "smechos-iso-output")`
  — a sibling directory of the target root itself, which is bind-mounted
  from the host, so the ISO survives container exit. This follows the
  exact same "ephemeral container, `/tmp` dies on exit" lesson as the
  bundle phases below (see their own section) — stated explicitly in the
  phase's own comment, referencing having already fixed this bug once for
  `phase_bundle_packages`.
- **`ldconfig` is regenerated against the final target rootfs immediately
  before packing**, deliberately as the very last step so it reflects
  every phase's final library set regardless of which phases actually ran
  (stamp-skipped or not) in this particular invocation. This fixes a real,
  confirmed bug: `/etc/ld.so.cache` never existed in the rootfs at all —
  `ldconfig`'s own binary gets copied into the target for later runtime
  use, but was never actually *run* against the target during the build.
  Without the cache, `dlopen()` of a bare soname (e.g. Mesa's DRI loader
  pulling in `libLLVM.so.18.1`) can't find anything outside the dynamic
  linker's tiny hardcoded default search list — even when the file is
  physically present under `/usr/lib/x86_64-linux-gnu`, since that path is
  only ever searched via the cache. This silently broke Mesa's GBM/DRI
  loading and, by extension, `kwin_wayland`, independent of which library
  files were actually present.
- **`mksquashfs` uses plain `-comp xz`, explicitly NOT `-Xdict-size
  100%`.** An earlier attempt used the maximum dictionary size for best
  compression, and it reproducibly, silently corrupted small-file content
  on this ~1.8 GB rootfs — confirmed directly: rebuilding identical content
  with either plain `-comp xz` (squashfs-tools' own sane default dict size)
  or `-comp gzip` both correctly captured a 474-byte `/etc/passwd` edit
  (verified via mount+cat+`wc`), while `-Xdict-size 100%` reproducibly wrote
  back a stale ~150-byte/3-line version *every single time* across many
  rebuilds. Root cause was never isolated further (likely a
  squashfs-tools bug or resource limit at that extreme a dictionary size
  for a filesystem this large) — the fix is simply never using that flag;
  the default dict sizing still compresses well without the corruption.
- The kernel (`boot/vmlinuz`) is excluded from the squashfs
  (`-e os.path.join(target, "boot")`) and shipped alongside it in the ISO's
  own `/boot` directory instead, since the live boot flow needs the kernel
  accessible before the squashfs itself is even mounted.

---

## Phase deep dive: bundle and bundle-spkg

Two separate, sequential output formats from the same completed build:

### `phase_bundle_packages` — legacy `.tar.xz` bundles

Hand-curated groupings (`base-system`, `kernel-modules`, `firmware`,
`bootloader-grub`, `qt6`, `mesa-graphics`, and more), each built by
`tar_paths(pkg_name, [list of target-relative paths])`, which skips any
path that doesn't actually exist in the target (logged in yellow) rather
than failing the whole bundle over one missing optional path. Each
resulting `.tar.xz` is sha256-hashed and its size logged for a quick sanity
check.

**Output path is `/mnt/smechos-packages`, explicitly not `/tmp`** — the
phase's own comment states this was learned the hard way: an earlier run
logged real non-zero `.tar.xz` sizes and sha256 hashes (everything *looked*
successful, "BUILD COMPLETE" and all), but `/tmp/smechos-packages` was
completely gone moments after the container exited, because the ephemeral
container's `/tmp` is its own writable layer, discarded on exit — only
`/mnt` (bind-mounted from the host) survives.

### `phase_bundle_spkg_packages` — real `.spkg` packages

Produces one real `.spkg` (the `control.tar.xz` + `data.tar.xz` format
`Smech-Labs/spk` v2.2.0+ understands) **per component**, driven by
manifests recorded during earlier phases via `_record_component_manifest`
— essentially everything `smechos-plasma-live` builds: every KF6
module, Plasma app, Qt6 module, the KDE third-party deps that used to
bypass manifest recording (`qca`, `qcoro`, `polkit-qt-1`, `pulseaudio-qt`,
`qtkeychain`, `plasma-wayland-protocols`, `libdisplay-info`, `xkbcommon`),
Mesa and Mesa-CL, Wayland/wayland-protocols/libinput/libeis, systemd (plus
its own gperf/libcap/util-linux sub-deps), the Discover stack, Calamares
(plus its own deps), fastfetch, the kernel, firmware, GRUB, the base glibc
userland, the live-initramfs, and Firefox (recorded via a direct
`_record_component_manifest()` call around its plain download+extract,
since it never goes through `cmake_install()`/`meson_install()` at all).

Also writes `index.txt`, which `spk` v2.4.0+'s `create-live-image` command
fetches to discover what to install.

**Deliberately not atomized**: `cmake-bootstrap` installs to the build
*container's* own `/usr/local`, never under `target` at all — there is
nothing under the target to scan for it, so an empty manifest for it would
just be a fake, meaningless entry. It's a build tool this pipeline needs to
run, not something that ships in the final image.

**Known limitation, stated directly in the docstring**: manifest
attribution is by install **mtime window**, not real dependency tracking
— a file whose mtime happens to fall inside two different components'
install time windows (rare, but possible for something touched again by a
later step) could in principle land in both components' manifests. This is
"good enough for real, working per-component packages today" — a stronger
guarantee would need syscall-level file tracking (strace/fanotify), which
is explicitly flagged as real future work, not attempted here. If you're
chasing a bug where a file seems to belong to the wrong `.spkg`, this is
the first thing to suspect.

---

## Troubleshooting catalog: real bugs, real fixes

Every entry below actually happened during RC4 bring-up this cycle, not a
hypothetical. Listed in rough dependency order (earlier entries tend to
block later ones).

### "The container exited, but my log file shows no error"

**Symptom**: `podman ps -a` shows `Exited (1) ... ago`, but a redirected
log file you'd been trusting shows nothing alarming — just routine-looking
output ending mid-phase.

**Cause**: the log file was populated via a one-shot `podman logs ... >
file 2>&1 &` redirect, not `podman logs -f`. It is a frozen snapshot from
the moment the redirect command ran, and never updates again.

**Fix**: never trust a redirected log file unless you explicitly used `-f`.
Check live status with `podman logs --tail N <container>` directly, every
time.

### Mesa: `clc_helpers.cpp` — `llvm/ADT/ArrayRef.h: No such file or directory`

See the full writeup under
[Portability bug class](#portability-bug-class-works-only-on-the-machine-it-was-built-on)
item 1 and 2 above — `llvm-config`'s self-relocation, then the
`llvm-c/` sibling-directory gap. Fix: merge both `llvm/include/llvm` and
`llvm/include/llvm-c` into the cross-build tree unconditionally in
`phase_mesa`.

### `kde-kwin`: missing `libxcvt >= 0.1.1` pkg-config module

**Symptom**: CMake configure for `kwin` fails, reporting `libxcvt` as a
missing `REQUIRED` package, despite `libxcvt-dev` genuinely being
apt-installed in the Dockerfile — with an explanatory comment anticipating
exactly this need ("kwin computes RandR mode timings via libxcvt").

**Cause**: apt-installed in the *container* is not the same as *copied into
the target rootfs*. Confirmed via grep: zero references to `libxcvt`
anywhere in `phase_kde` before this fix — no phase had ever actually copied
its header, `.pc` file, or `.so` files into the target, despite the
Dockerfile's comment suggesting it was already accounted for.

**Diagnosis method**: verify the exact file layout the apt package actually
installs *inside the running build image* before writing any copy code:

```bash
sudo podman run --rm --entrypoint sh localhost/smechos-builder:latest \
  -c 'dpkg -L libxcvt-dev libxcvt0'
```

This confirmed: header at `/usr/include/libxcvt/`, `.pc` at
`/usr/lib/x86_64-linux-gnu/pkgconfig/libxcvt.pc`, shared libs at
`/usr/lib/x86_64-linux-gnu/{libxcvt.so,libxcvt.so.0,libxcvt.so.0.1.2}`.

**Fix**: add a copy block to `phase_kde` following the exact established
pattern already used for `pcap`/`sensors`/`canberra`/`ZXing`/`libnm`/
`modemmanager` — copy the header directory, copy the `.pc` file (rewritten
to the target's non-multiarch-qualified `pkgconfig` dir), copy the three
`.so` variants with `follow_symlinks=False` (so the real versioned file and
its symlinks both transfer correctly). Confirmed fixed: next build log
showed `Found libxcvt, version 0.1.2`.

### `kde-kwin`: missing `-DKF6_HOST_TOOLING=path` / native tool requirement

**Symptom**: after the `libxcvt` fix, `kwin`'s CMake configure hits a new
blocker requiring `KF6_HOST_TOOLING`, which would otherwise drive a nested
`ExternalProject_Add`-based native sub-build.

**Why the obvious fix is wrong**: a nested native sub-build triggered from
inside the outer (cross-compiling) package's own CMake invocation inherits
the *outer* package's build environment — including an `LD_LIBRARY_PATH`
that's been filtered/pointed at already-cross-built TARGET binaries. A tiny
native host tool built under that environment can silently link against or
fail to find the wrong libraries.

**Fix**: read the real `CMakeLists.txt` (under
`src/wayland/tools/CMakeLists.txt` in the extracted `kwin` source tree)
before assuming the nested-`ExternalProject_Add` path is mandatory — it
offers a simpler escape hatch, `QTWAYLANDSCANNER_KDE_EXECUTABLE`, accepting
a prebuilt binary path directly, exactly mirroring the earlier
`KATEHIGHLIGHTINGINDEXER_EXECUTABLE` precedent already solved for
`syntax-highlighting`. See
[The native-host-tool-build pattern](#the-native-host-tool-build-pattern)
below for the full, reusable shape of this fix.

### `kde-kwin`: two real version floors — `WaylandProtocols >= 1.49`, `Libdrm >= 2.4.127`

**Symptom**: immediately after the tooling fix clears, CMake's
`feature_summary()` reports both packages as `REQUIRED` but found at too
low a version — `WaylandProtocols` found `1.48`, `Libdrm` found `2.4.123`.

**Fix**: bump `WAYLAND_PROTO_VER` to `1.49` and `LIBDRM_VER` to `2.4.127` —
exactly the real floors, not a speculative larger jump (see
[Version pins reference](#version-pins-reference)). Because both are
gated by their own outer phase stamps (`cross-deps`, `wayland-protocols`),
bumping the pin alone does nothing until those phases' stamps are deleted
to force an actual rebuild at the new version:

```bash
sudo rm -fv /mnt/spk-compile-sources/.stamps/smechos-plasma-live-cross-deps.done
sudo rm -fv /mnt/spk-compile-sources/.stamps/smechos-plasma-live-wayland-protocols.done
```

This triggers a full from-scratch rebuild of the *entire* `cross-deps`
chain (zlib through dbus), not just the one bumped package — expected and
unavoidable given how the stamp mechanism is scoped (one stamp per outer
phase, not per inner dependency version).

### SPIRV-LLVM-Translator: `LLVMSPIRVLib/LLVMSPIRVLib.h: No such file or directory`, file confirmed present

**Symptom**: Mesa's cross-build (on a *second* host, after already working
on the first) reports a missing header that a direct `find` confirms
*does* exist at the expected path.

**Diagnosis path actually taken**: first suspected a stale cached Meson
`build.ninja` — ruled out by reading `meson_install()`'s own source and
confirming it unconditionally wipes and recreates its build directory on
every call, so nothing could be cached across runs. Root-caused instead by
directly `cat`-ing the `.pc` file and finding a stale, machine-specific
`prefix=` line baked in by CMake at the file's *original* configure time,
on a different machine.

**Fix**: see
[Portability bug class](#portability-bug-class-works-only-on-the-machine-it-was-built-on)
item 3 — rewrite the `.pc` file's `prefix=` line in place whenever it
doesn't already match the current host's real build path.

### Local container relaunch: `CMAKE_CXX_COMPILER ... is not a full path to an existing compiler tool`

**Symptom**: after rebuilding the image with an unrelated fix, the very
next relaunch fails immediately on a cross-toolchain compiler-detection
error.

**Cause**: the relaunch's `podman run` command omitted the
`x-tools`/`llvm-cross-workdir`/`spirv-translator-workdir` volume mounts —
easy to do after copy-pasting an earlier, shorter command from before those
mounts were needed.

**Confirmation method**:

```bash
sudo podman run --rm --entrypoint sh localhost/smechos-builder:latest \
  -c 'ls x-tools/x86_64-smechos-linux-gnu/bin/' 2>&1
```

— confirms the toolchain binary is genuinely absent from the image itself
(it's never baked in; it must always be mounted), ruling out an image-build
problem and pointing straight at the missing `-v` flag.

**Fix**: always launch with the full six-mount command shown in
[Running the build locally](#running-the-build-locally) — consider keeping
it saved as a shell alias or small script rather than retyping it, given
how easy an omission is to make and how confusing the resulting error looks
out of context.

### `kde-kwin`: `cmake --install` can't find a `.so` that was apparently never built — the exe_wrapper gap

**Symptom**: deep into `kwin`'s `cmake --install` step, after dozens of KCM
docbooks/icons/QML files install cleanly, CMake fails:

```
CMake Error at .../src/kcms/options/cmake_install.cmake:60 (file):
  file INSTALL cannot find
  ".../kde-kwin-build/bin/plasma/kcms/systemsettings/kcm_kwinoptions.so":
  No such file or directory.
```

The install step is trying to copy a build artifact that the compile step
never actually produced — not a copy-path bug, a genuinely missing output.

**Root cause**: at the time this was hit, both cross-file generators
blanked their execution wrapper entirely (see
[The exe_wrapper correction](#the-exe_wrapper-correction-same-cpu-arch-is-not-the-same-abi)
above) — `CMAKE_CROSSCOMPILING_EMULATOR` was explicitly set to `""`, and
Meson's cross-file declared no `exe_wrapper` at all. Any build-time
codegen tool or custom command that KDE's CMake build runs mid-build
against an already-cross-built target binary was therefore executing with
no guaranteed-correct loader — resolution depended entirely on the
binary's own baked RPATH/`PT_INTERP` and whatever `LD_LIBRARY_PATH` the
calling phase happened to have set for its own purposes. A silent failure
or wrong-version execution in one of these mid-build steps is consistent
with a target never getting produced, with no fatal error surfacing until
the unrelated `cmake --install` step tries to copy a file that was never
written.

**Fix**: added a real `_cross_exe_wrapper()`, wired into both
`_meson_cross_file()` (`exe_wrapper =` + `needs_exe_wrapper = true`) and
`_cmake_cross_toolchain_file()` (`CMAKE_CROSSCOMPILING_EMULATOR` pointed at
the wrapper instead of `""`) — see the dedicated section above for the
full fix and reasoning. **Not yet re-confirmed against this exact
`kcm_kwinoptions` failure** at the time of writing — the fix was applied
and committed while no build was running; the next full relaunch (after an
image rebuild) is what will confirm whether this specific failure clears.
If it recurs identically after the exe_wrapper fix, the missing-target
problem has a different root cause and needs separate investigation (check
`kwin`'s real `src/kcms/options/CMakeLists.txt` for anything specific to
that one KCM).

---

## The native-host-tool-build pattern

This pattern recurs across KDE Frameworks/Plasma packages that need a
small helper tool built and *run* at build time, where the tool itself must
be a native (host-architecture) binary even though the package it belongs
to is otherwise being cross-compiled for the target. Two real
implementations exist: `_build_native_katehighlightingindexer` (for
`syntax-highlighting`) and `_build_native_qtwaylandscanner_kde` (for
`kwin`, added during RC4 bring-up). Both follow the identical shape:

1. **Don't let CMake's own nested `ExternalProject_Add` build the tool.**
   If it runs from inside the outer, cross-compiling package's own CMake
   invocation, it inherits that invocation's environment — in particular
   an `LD_LIBRARY_PATH` set up for already-cross-built TARGET binaries,
   which is exactly wrong for a tool that needs to actually *run* on the
   host during the build.
2. **Build the tool directly, with an explicitly clean environment**: copy
   `os.environ`, then pop `LD_LIBRARY_PATH` out of the copy entirely (not
   just reset it — pop it, so nothing silently reintroduces a stale value
   from whatever called this function).
3. **Point `CMAKE_PREFIX_PATH` at the native Qt6 host install**
   (`BUILD_TMP/qt6-host-install` — the natively-built Qt6 used for
   host-side tools generally, separate from the cross-built target Qt6)
   and `ECM_DIR` at the target's own installed ECM cmake modules
   (`{target}/usr/share/ECM/cmake`).
4. **Build into its own dedicated subdirectory of `BUILD_TMP`**
   (`qtwaylandscanner-kde-native-build`, `katehighlightingindexer-native-build`,
   etc.) — never reuse the outer package's own build directory, to avoid
   any cross-contamination of CMake cache state between the native tool
   build and the cross-compiling outer build.
5. **Return the built binary's real path**, and wire it into the outer
   package's `pkg_extra` entry via the package's own CMake escape-hatch
   variable (`KATEHIGHLIGHTINGINDEXER_EXECUTABLE`,
   `QTWAYLANDSCANNER_KDE_EXECUTABLE`).

If you hit a new KDE/KF6 package that wants a similarly nested native tool
build, **check its real `CMakeLists.txt` first** for an equivalent
prebuilt-executable escape-hatch variable before assuming you need to let
the nested `ExternalProject_Add` run (and then fight its inherited
environment) — both real instances so far offered one, and it's
dramatically simpler than fighting the nested build's environment.

Call-site shape, inside the kde-pkg build function:

```python
_native_kateindexer_bin = None
_native_qtwaylandscanner_bin = None
...
if name == "kwin":
    _patch_kwin_vulkan(bd)
    _native_qtwaylandscanner_bin = _build_native_qtwaylandscanner_kde(bd, target)
...
pkg_extra = {
    ...
    "kwin": ([f"-DQTWAYLANDSCANNER_KDE_EXECUTABLE={_native_qtwaylandscanner_bin}"]
             if _native_qtwaylandscanner_bin else []),
}
```

---

## Checklist: moving a build to a new host

Before pointing a fresh multi-hour build at a new machine (local-to-cloud,
cloud-to-cloud, or any other move), work through this list — every item
corresponds to a real bug this guide documents:

- [ ] Is the RC4 cross-toolchain present at the path `CROSS_TOOLCHAIN_PREFIX`
  resolves to on *this* host (downloaded release, or `SMECHOS_TOOLCHAIN_PREFIX`
  pointed at wherever it actually landed)?
- [ ] Have you run `verify_toolchain.sh` (or equivalent) against the
  toolchain on *this* host specifically, not just trusted that it worked
  elsewhere?
- [ ] If you copied (rather than freshly built) the LLVM/Clang or
  SPIRV-Translator cross-build workdirs: have you checked every
  CMake-generated `.pc`/`.cmake` file under them for a baked absolute path
  that doesn't match this host's real directory layout? (`grep -rl
  "^prefix=" <workdir>` is a reasonable first pass — compare each hit
  against the directory's real current path.)
- [ ] Have you confirmed `llvm-config --includedir` on *this* host reports
  the real source tree (containing `ADT/ArrayRef.h`), not a thin
  generated-headers-only build-tree path? If the LLVM workdir was copied
  rather than built fresh, assume the self-relocation bug applies until
  proven otherwise.
- [ ] Does the `podman run` command on this host include **all six**
  volume mounts (`smechos_build_root`, `smechos_build_tmp`,
  `spk-compile-sources`, `x-tools`, `llvm-cross-workdir`,
  `spirv-translator-workdir`), with paths correct for *this* host's actual
  layout, not copy-pasted unchanged from another host's command?
- [ ] Is `/mnt` (or wherever `BUILD_TMP`/the target root/the source cache
  live) backed by real disk with 60–80+ GB free, not a small tmpfs?
- [ ] If this is a paid cloud instance: do you have a concrete plan for
  checking on it (direct `podman logs --tail N`, not a stale redirected
  file) and tearing it down promptly once the build finishes or stalls?
- [ ] Have you rebuilt the Podman image on *this* host after any local
  `spk-compile.py` edit, rather than assuming an edited file on disk is
  automatically picked up by an already-built image?
- [ ] Does `_cross_exe_wrapper()`'s generated script resolve correctly on
  *this* host — i.e. does `{CROSS_TOOLCHAIN_PREFIX}/{CROSS_TRIPLET}/sysroot/lib/ld-linux-x86-64.so.2`
  actually exist at the path the wrapper hardcodes? If the cross-toolchain
  was copied rather than freshly built/downloaded on this host, confirm
  this file is present before trusting any phase that executes
  cross-built binaries mid-build (see
  [The exe_wrapper correction](#the-exe_wrapper-correction-same-cpu-arch-is-not-the-same-abi)).

---

## Glossary

- **Target root / target**: the directory (`/mnt/smechos_build_root` by
  default) every phase function installs into — the accumulating SmechOS
  filesystem, eventually squashed into the live ISO.
- **Phase**: one self-contained Python function in `spk-compile.py`,
  registered in a profile's phase list under a short name, responsible for
  one build step (e.g. `kde`, `mesa`, `kernel`).
- **Stamp**: a marker file in `STAMP_DIR` recording that a given
  `(profile, phase)` pair already completed successfully, letting
  `cmd_build()` skip it on a later invocation.
- **`active_env()` / native-glibc path**: the build environment using the
  container's own apt-installed GCC ≥ 14 and the container's native glibc
  2.39 — the default for any phase/package that hasn't been explicitly
  converted to the cross-toolchain.
- **Cross-toolchain / RC4 toolchain / `CROSS_TRIPLET`**: the
  crosstool-ng-built binutils 2.43.1 + GCC 14.2.0 + glibc 2.41 toolchain
  targeting `x86_64-smechos-linux-gnu`, opted into per-phase via an
  explicit Meson/CMake cross-file.
- **`.spkg`**: SmechOS's native package format (`control.tar.xz` +
  `data.tar.xz`), consumed by the separate `spk` tool
  (`Smech-Labs/spk`), produced by `phase_bundle_spkg_packages`.
- **FNDE**: "Founder Name Day Edition" — this session's internal codename
  for the RC4 cross-toolchain migration cycle, referenced in several
  in-code comments (`RC4/FNDE`).
- **SABI**: SmechOS Application Binary Interface — the declared contract
  `.spkg` packages and third-party binaries can rely on across upgrades,
  documented in `SABI.md` at the repo root. Its glibc/toolchain status
  section is the authoritative running record of which phases have been
  converted to the RC4 cross-toolchain so far; cross-check it against this
  guide's own cross-toolchain section if time has passed since this guide
  was written.
- **exe_wrapper / `CMAKE_CROSSCOMPILING_EMULATOR`**: the mechanism Meson
  and CMake use to run a target-architecture (or, as here, a
  different-ABI) binary during the build itself, rather than only at the
  very end. `_cross_exe_wrapper()` is this project's real implementation —
  see
  [The exe_wrapper correction](#the-exe_wrapper-correction-same-cpu-arch-is-not-the-same-abi).
  Not a CPU emulator (no instruction-set translation here); still
  mandatory whenever the executing machine can't be trusted to resolve a
  built binary's runtime correctly on its own.

---

## Development files are split out of the image

Headers, static libraries and libtool archives, pkg-config / CMake / qmake /
aclocal / GObject-introspection / Vala metadata, the CPython `config-3*` dir,
and the unversioned `libfoo.so -> libfoo.so.N` link-time symlinks are needed to
*build against* a component, not to run it. `_is_dev_rel()` in `spk-compile.py`
is the single definition of that set, used in two places:

- **Live image:** `_dev_exclusions()` feeds a single `mksquashfs -ef` file, so
  the squashfs leaves them out (about 720 MB uncompressed on the build that
  introduced this: 414 MB static/libtool, 251 MB headers, 46 MB CPython config).
  `SMECH_KEEP_DEV=1` keeps them for debugging. Note `-e` and `-ef` cannot be
  mixed (the `-ef` file is silently ignored), so `/boot` is in the same file.
- **Per-component packages:** `phase_bundle_spkg_packages` writes
  `<name>.spkg` (runtime) and `<name>-dev.spkg` (development files). The `-dev`
  packages go to a **separate repo dir**, `/mnt/smechos-packages-spkg-dev`, with
  its own `index.txt`/`index.meta`, so `spk create-live-image` (which installs
  whatever the main index lists) never pulls them in. Each `-dev` package
  depends on its runtime package at the same version; a headers-only component
  has only the `-dev` package. Mount both output dirs if you want them to
  survive the container.

The build root itself keeps everything: later phases use it as their sysroot.
Only the image and the runtime packages drop the development files.

## Known gaps / honest status

Stated plainly, so this guide doesn't overclaim:

- `bootstrap_cross_llvm.py` has **not** been run end-to-end on a genuinely
  clean machine to confirm it reproduces the existing workdirs
  byte-for-byte — its own docstring says so directly. Treat it as the best
  available starting point for a new host, not a proven one-command
  solution; budget debugging time.
- Mesa/Qt6/KDE's conversion to the RC4 cross-toolchain is **in progress**,
  not complete, as of this guide. `phase_kernel`, `phase_wayland`,
  `phase_wayland_protocols`, `phase_libinput`, and `phase_systemd` build
  against the real cross-toolchain in production; the rest of the
  `smechos-plasma-live` profile's phases still build against the
  container's native glibc 2.39 via `active_env()`'s unconditional
  `build_env_glibc()` return, unless a phase has specifically opted into a
  cross-file. Describe SmechOS's current state accurately as "the kernel
  and part of the Wayland stack already build against the real toolchain
  in production; desktop-stack conversion is still in progress" — not as
  "SmechOS runs its own glibc" outright.
- `phase_bundle_spkg_packages`'s manifest attribution is by install-mtime
  window, a heuristic, not real dependency/syscall tracking — stated
  directly in its own docstring as a known, accepted limitation, with
  strace/fanotify-based tracking flagged as real future work, not
  attempted.
- The portability bug class documented in this guide (self-relocating
  `llvm-config`, non-relocating `.pc` files, sibling-directory gaps) was
  discovered by moving the build to exactly one second host. It is
  reasonable to expect further, not-yet-discovered instances of the same
  general class on a third or later host — treat the checklist above as a
  starting point, not an exhaustive guarantee.
- The exe_wrapper fix (`_cross_exe_wrapper()`, wired into both cross-file
  generators) was implemented and committed while **no build was
  running** — it has not yet been re-confirmed against the specific
  `kcm_kwinoptions.so` failure that motivated it (see the troubleshooting
  catalog entry). The next full relaunch, after rebuilding the Podman
  image, is what actually tests it. If the same missing-artifact failure
  recurs identically afterward, the exe_wrapper gap was not the (or not
  the only) cause, and the `kwin` `src/kcms/options` target needs separate
  investigation. This fix has also **not yet been mirrored** into the
  experimental Hetzner fork (`spk-compile-autofloor.py`) — it exists only
  in the canonical `spk-compile.py` as of this writing.
- Calamares 3.3.14 is built against a target-arch CPython (`phase_python`, 3.12.12)
  with `WITH_PYTHON=ON`; the Python job modules (`mount`, `unpackfs`, `fstab`,
  `localecfg`, `bootloader`, `grubcfg`, `networkcfg`) install. It has **not yet
  been boot-tested** in QEMU through a real install. The Smech-Labs/calamares fork
  (`smechos-main`) was merged with upstream v3.3.14 locally; that merge is not
  pushed yet, so a fresh clone still gets the 3.3.10-based branch until it is.
- A SELinux-enforcing build host can deny a container read of files labelled by
  an earlier container (different MCS categories, e.g. `c1022,c1023`); the
  symptom is `PermissionError` on files that look readable. `--security-opt
  label=disable` on the `podman run` works around it without relabelling.

