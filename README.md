# spk-compile

The build system for **SmechOS** — an independent Linux distribution built
from scratch by Smech Labs.

SmechOS is **not** a fork or derivative of ChromiumOS, Ubuntu, Fedora, Debian
or any other distribution, and is not affiliated with, endorsed by or
sponsored by any of those projects or their vendors. `spk-compile.py`
downloads upstream sources and compiles them into a bootable image: a
systemd/glibc base, a custom kernel, KDE Plasma as the desktop, and `spk` as
the package manager.

Bug reports live in **[smechos-issues](https://github.com/Smech-Labs/smechos-issues)**.

This README is split into two halves: **[RC3](#rc3--architecture-reference-stable)**,
the current shipped release (stable — won't drift), and **[RC4](#rc4--founder-name-day-edition-living-document)**,
the in-progress next release (a living section, updated as the work
changes). General build-system usage (below) applies to both.

---

## Contents

| File | Purpose |
|---|---|
| `spk-compile.py` | The whole build system: phases, package lists, patches |
| `build.sh` | Full build on **any Linux distro**, no container |
| `build-one.sh` | Rebuild a **single** KDE package into an existing build root |
| `HOST_AGNOSTIC.md` | How the build stays independent of the build machine |
| `Dockerfile`, `Dockerfile.build` | Legacy Ubuntu 24.04 builder image; optional, `build.sh` no longer uses it |

---

## Start here if you're picking up an issue

Most open issues are of the form *"package X was never added to the component
list"*. The code change is genuinely one line. The expensive part is
**verifying** it, and you do not need a full distribution build for that.

```bash
./build-one.sh spectacle 6.8.0
```

That cross-compiles just the one package, exactly the way the full build's
`kde` phase does, and installs it into your build root. Minutes, not hours.

Requirements: any Linux distro, root via `sudo` or `doas`, the SmechOS cross
toolchain (`SMECHOS_TOOLCHAIN_PREFIX`), and the build root plus temp tree of
a previous full build (see below). No Docker or Podman.

### KDE Gear vs Plasma — the trap

KDE ships on independent release tracks with **different version
numbers**, and guessing wrong gives a confusing 404:

| Track | Examples | Version style | Flag |
|---|---|---|---|
| Plasma | `kwin`, `spectacle`, `kinfocenter` | `6.8.0` | *(default)* |
| KDE Gear | `konsole`, `dolphin`, `ark` | `25.08.3` | `--gear` |
| Frameworks | `kpty`, `kio`, `kcoreaddons` | `6.31.0` | `--kf6` |

```bash
./build-one.sh konsole 25.08.3 --gear
```

---

## Getting a build root

`build-one.sh` builds into the root left behind by a full build
(`/mnt/smechos_build_root` by default, or `$SMECHOS_TARGET`), and needs that
build's temp tree (`/mnt/smechos_build_tmp`, or `$SMECHOS_BUILD_TMP`), which
holds the host Qt tools. An extracted ISO will not do: the image ships no
headers or `.pc` files, and a cross build needs both.

Make one with a full build (long — several hours):

```bash
./build.sh
```

---

## Why there is no build container any more

Through RC3 the image reused Ubuntu 24.04's glibc 2.39, so the build had to
run inside an `ubuntu:24.04` container: only there did the image's own build
tools (`qtpaths`, `moc`, `msgfmt`) run, and only there did headers and
libraries agree.

RC4 removed that dependency. Every file in the image is cross-built with the
SmechOS cross toolchain (`x86_64-smechos-linux-gnu`, crosstool-ng, its own
glibc 2.41) or taken from an upstream source release. The build machine only
provides host tools, which `spk-compile.py --preflight` checks; Qt's
build-time tools (`moc`, `uic`, `rcc`) come from a host Qt that the build
compiles itself (`qt6-host-install`). Nothing is copied from the build
machine into the image, so any distro works. `HOST_AGNOSTIC.md` has the
details and the test status.

If you hit a failure that looks like a glibc mismatch, you're more likely
looking at a genuine cross-toolchain issue (wrong sysroot, missing `--host=`
flag, a host path leaking into a `.pc` file), not a host-distro problem.

### RUNPATH leaks

CMake can bake the staging path into `RUNPATH`:

```
RUNPATH: [/usr/lib/x86_64-linux-gnu:/mnt/smechos_build_root/usr/lib/...]
```

Binaries still work (the real path is first, dead entries are skipped) but it
ships a build-machine path inside the ISO. If you install packages by hand,
check it:

```bash
readelf -d <binary> | grep -i runpath
```

---

## Repacking and testing

```bash
./build.sh smechos-plasma-live --iso live
# or by hand, from any rootfs:
sudo mksquashfs ./rootfs iso-build/live/filesystem.squashfs -comp xz -noappend
grub2-mkrescue -o smechos.iso iso-build -- -volid SMECHOS_LIVE
```

Boot it. **The virtio flags matter:**

```bash
qemu-system-x86_64 -enable-kvm -m 4096 -smp 4 -machine q35 \
    -cdrom smechos.iso \
    -device virtio-vga-gl -display egl-headless,gl=on -vnc :1
```

- `virtio-vga-gl` (not `virtio-vga`) is required for virgl. Without it the
  guest reports `[drm] features: -virgl` and falls back to llvmpipe, which
  currently segfaults in a loop and gives you a black screen that looks like
  a total failure but is not (see issue #2).
- `-vnc :1` then `vncviewer localhost:5901` to interact. QEMU's own
  `screendump` returns `Error: no surface` under virgl, because the scanout
  is a host GL dmabuf with no CPU-side copy — capture over VNC instead.
- Add `-serial file:boot.log -append "console=ttyS0,115200n8"` (with
  `-kernel`/`-initrd`) to capture boot output as text.

Check the result:

```bash
journalctl -b | grep -iE 'segfault|error|failed'
```

---

## Structure of `spk-compile.py`

Phases run in order and are stamped, so completed work is skipped on re-run.
Run one phase with `--phase <name>`, which bypasses the stamp check.

```bash
./build.sh smechos-plasma-live --phase mesa
python3 spk-compile.py --list smechos-plasma-live
```

Component lists live near the bottom: `kf6` (Frameworks), `plasma` (Plasma),
and the phase list `SMECHOS_PLASMA_LIVE_PHASES`. **Most package-missing bugs
are fixed by adding one string to one of these lists.**

---

## Building the full ISO

`build-one.sh` (above) is for verifying a single package. The **whole**
ISO — all phases, several hours end to end — is one command on any Linux
distro:

```bash
./build.sh                                  # smechos-plasma-live, all phases
```

`build.sh` runs `spk-compile.py --preflight` first, then the build as root
(through `sudo` or `doas` if you are not root), passing every `SMECHOS_*`
variable through. Point `SMECHOS_TOOLCHAIN_PREFIX` at the unpacked cross
toolchain if it is not in the default location.

Two persistent directories matter: `spk-compile-sources` (next to the build
root) caches every downloaded tarball, so a re-run after a failure doesn't
re-download anything already fetched, and the build root is the rootfs being
assembled — it's what eventually gets squashed into the ISO. Losing either
one means starting that phase over, not the whole build.

**This only builds the rootfs — it does not produce an ISO.** Packing is a
separate `spk-compile.py` invocation (`cmd_iso()`, triggered by
`--iso live`, runs *instead of* the phase list, not after it). Phase
completion is stamp-file-persisted, so this second run doesn't redo any of
the first one's work:

```bash
./build.sh smechos-plasma-live --iso live
```

The finished ISO lands in `smechos-iso-output/smechos-plasma-live.iso`, next
to the build root.

**The build runs as root, so the ISO output directory is root-owned.** If you
hash/sign it as a regular user afterward, `chown` the directory first —
otherwise `sha256sum ... | tee` and `gpg` fail to write their output files:

```bash
sudo chown -R $(whoami):$(whoami) /mnt/smechos-iso-output
cd /mnt/smechos-iso-output
sha256sum smechos-plasma-live.iso > smechos-plasma-live.iso.sha256
gpg --detach-sign --armor smechos-plasma-live.iso
```

### If a phase fails on a missing dependency

Two different things can be missing:

1. **A host tool** (a compiler, `bison`, `xorriso`, a Perl or Python module).
   `./build.sh --preflight` lists every host tool the build runs and what it
   is for. Install the missing one with your distro's package manager and
   re-run.
2. **A library the target needs** (`Could NOT find X` /
   `Dependency "y" not found` during a cross configure). The image never
   takes libraries from the build machine, so this is never fixed by
   installing a `-dev` package. Cross-build it in the matching
   `*-cross-deps` phase instead — see `phase_rest_cross_deps()` and
   `_cross_generic()` in `spk-compile.py` for the pattern to copy.

Re-run afterward. Already-completed phases and packages are skipped via
stamp files under `spk-compile-sources/.stamps/`, so you only pay for the
phase that just failed.

### Current phase list (`smechos-plasma-live`, 27 phases)

Reordered and extended for RC4 — notably `cmake-bootstrap` moved much
earlier (RC4's cross-built packages need real `cmake` sooner than Plasma
alone did), `cross-deps` is new, `wayland`/`wayland-protocols`/`libinput`
now run *before* `mesa` (Mesa's cross-configure actually requires an
already-installed `wayland-client`, confirmed directly — it can only
self-provide `wayland-protocols` as a fallback, not `wayland-client`), and
`bundle-spkg` is new at the end. Don't trust an older copy of this table —
check `SMECHOS_PLASMA_LIVE_PHASES` in `spk-compile.py` itself if in doubt.

| # | Phase | What it does |
|---|---|---|
| 1 | `userland-glibc` | Bootstrap GNU userland against host glibc |
| 2 | `etc` | Write `/etc` skeleton |
| 3 | `systemd` | Install systemd from Debian packages |
| 4 | `systemd-config` | Configure baseline systemd state |
| 5 | `locale` | Generate `en_US.UTF-8` locale |
| 6 | `grub` | Compile GRUB 2.12 EFI + BIOS |
| 7 | `cmake-bootstrap` | Bootstrap CMake |
| 8 | `cross-deps` | Cross-build the Mesa/Qt6 dependency chain (zlib..dbus) |
| 9 | `wayland` | Build Wayland |
| 10 | `wayland-protocols` | Build wayland-protocols |
| 11 | `libinput` | Build libinput |
| 12 | `mesa` | Compile Mesa stack |
| 13 | `qt-deps` | Compile Qt6 modules (host + cross pass per module) |
| 14 | `kde` | Compile KDE Frameworks + Plasma |
| 15 | `plasma-configure` | Configure display manager (PLM, fallback SDDM) |
| 16 | `kwin-deps` | Copy KWin runtime dependencies |
| 17 | `xwayland-deps` | Fetch Xwayland + xkbcomp + xkb-data |
| 18 | `qt6uitools` | Check Qt6UiTools is cross-built (no host copy) |
| 19 | `kernel` | Compile Linux 6.12.16 |
| 20 | `firmware` | Bundle GPU firmware (amdgpu + i915 + radeon) |
| 21 | `patch-metadata` | Patch metadata for SmechOS branding |
| 22 | `discover` | Compile Plasma Discover + PackageKit |
| 23 | `calamares` | Build the Calamares graphical installer |
| 24 | `firefox` | Install Mozilla Firefox stable |
| 25 | `live-initramfs` | Build the busybox live initramfs |
| — | `bundle` | Bundle output into spk-installable `.tar.xz` packages |
| — | `bundle-spkg` | Emit per-component `.spkg` packages from recorded manifests |

Run one phase in isolation:

```bash
./build.sh smechos-plasma-live --phase kde
```

---
---

# RC3 — architecture reference (stable)

**This half of the README is stable, shipped, and won't drift** — unlike
the RC4 half below. If something here looks wrong, it's a documentation
bug, not normal staleness.

## What shipped

- **Desktop**: KDE Plasma 6.6.6 LTS, KDE Frameworks 6.24.0 (the
  Bullet-Proof KDE Initiative LTS line — the only Plasma 6.x release with
  real, whole-stack long-term support, not just a shell-only backport).
- **Kernel**: Linux 6.12.16.
- **Package manager**: `spk` 2.1.0, with [pkg.smech.xyz](https://pkg.smech.xyz)
  support.
- **Released**: 2026-09-30. A cosmetic-only patch, the **Founder
  Anniversary Edition** (new wallpaper, GRUB theme, a couple of hidden
  easter eggs — zero code changes, same binaries as RC3), shipped
  2026-10-06.

## RC3 build architecture

RC3's entire pipeline runs via plain `subprocess.run` calls against the
**build container's own toolchain** — there is no chroot, no `--sysroot`,
no cross-compiler. The container's glibc (Ubuntu 24.04, glibc 2.39) is
deliberately matched to the target rootfs's own glibc version, so the
container's native `gcc`/`cmake`/`moc`/etc. can be pointed at the target
tree via `-I`/`-L`/`LD_LIBRARY_PATH` and just work — see "Why builds happen
in a container" above for the full reasoning and the exact failure mode
(`GLIBC_PRIVATE` symbol versioning) that this works around.

This was a real, deliberate architectural choice, not a shortcut — see the
RC4 half below for why it's now being replaced for parts of the pipeline.

## The RC3 boot-chain bug chain (why RC3 took as long as it did)

RC2's ISO built successfully but never reached a working desktop. RC3's
entire scope was root-causing and fixing every layer of that, confirmed via
a real, visually-verified boot each time — not guessed at:

1. **Mesa/GBM was silently broken system-wide** — missing the actual
   `libLLVM.so.1` payload behind a symlink Mesa's DRI loader depends on.
   `kwin_wayland` failed to create a GBM device and exited clean every
   boot, with no crash, no journal entry, no core dump.
2. **The dynamic linker cache was never regenerated** against the built
   rootfs — the same class of dlopen-by-soname failure, independently.
3. **The graphical session was invisible to systemd** —
   `/usr/lib/systemd/user/dbus.{service,socket}` didn't exist in the
   image, so `plasma-workspace-wayland.target` sat permanently inactive
   even though `kwin_wayland` itself ran fine.
4. **Independently-started session components crashed on launch**
   (`kactivitymanagerd`, the PolicyKit agent, Powerdevil, the first-boot
   wizard) with `Could not find the Qt platform plugin "wayland"` —
   `QT_PLUGIN_PATH`/`QML2_IMPORT_PATH` were never propagated into the
   systemd `--user` environment.
5. **`xrdb` was missing entirely**, breaking `kcminit`'s X-resource-merge
   step.
6. **Xwayland couldn't start at all** — `error while loading shared
   libraries: libdecor-0.so.0` — which is why `kcminit`/`ksmserver` each
   blocked for a full 90-second systemd timeout waiting on an X11
   handshake that could never arrive.
7. **Fontconfig didn't exist in the image at all** — every piece of
   desktop text rendered as a tofu box, even after everything above was
   fixed.

All seven are permanently fixed in `spk-compile.py` itself, not patched
onto the ISO after the fact.

## RC3 known issues (live, shipped, affects real downloads today)

- **Black-screen session handoff** — on first boot, the setup wizard runs
  as a separate system user (`plasma-setup`) with its own `kwin_wayland`.
  When you click "Finish," the real user's (`smech`) desktop session is
  meant to take over — instead the screen goes solid black and stays that
  way. This is **not an RC4-only risk**: it's present in RC3's actual
  shipped binaries (confirmed directly — found by testing the Founder
  Anniversary Edition ISO, which is RC3's real, checksum-verified binaries
  with only a cosmetic patch layered on, no code touched). Reproduced
  identically on QEMU and real AMD Vega hardware via a real kexec boot —
  two unrelated GPU backends hitting the same symptom points at a
  session-handoff logic bug, not a driver issue. Root cause not yet found;
  real diagnostic evidence gathered so far is in
  [`BUG_BRIEF_black_screen_handoff.md`](BUG_BRIEF_black_screen_handoff.md).
  Since RC4's KDE/Plasma isn't cross-compiled yet, this almost certainly
  carries forward into RC4 too once it is — see the RC4 half below.

## RC3 downloads & verification

ISOs and checksums: [smechos-site downloads page](https://os.smech.xyz/downloads.html),
release notes on [smechlabs-iso-files](https://github.com/Smech-Labs/smechlabs-iso-files/releases).

---
---

# RC4 — "Founder Name Day Edition" (living document)

**This half of the README describes a moving target, target date
2026-11-30 — unlike the RC3 half above.** Where this conflicts with
`spk-compile.py` itself, the code is correct and this is stale — check
`SMECHOS_PLASMA_LIVE_PHASES` and the relevant `phase_*()` functions
directly if anything here looks suspicious.

## RC4 scope

RC4 opens a new release family (Lesobinaska, following RC1–RC3 + the
Anniversary Edition's Peritos family) built on SmechOS's **own**
cross-toolchain and from-source glibc, instead of inheriting the build
container's. Three real pieces of scope, not a version bump:

1. A real cross-toolchain (crosstool-ng) targeting a new triplet,
   `x86_64-smechos-linux-gnu`, with SmechOS's own from-source glibc.
2. Formalized `SABI.md`/`SAPI.md` — a declared ABI/API contract (multiarch
   path convention, `$ORIGIN`-relative RPATH policy, SONAME-transition
   policy, the `spk` PackageKit backend contract) instead of tribal
   knowledge scattered across code comments.
3. Progress toward `spk`/APT feature parity (unscoped as of this writing —
   needs its own investigation pass before it can be estimated).

Deliberately **not** chasing the newest Plasma/KDE release — still pinned
to the Plasma 6.6/Frameworks 6.24 LTS line for now; see the "Plasma 6.6 LTS
pivot" reasoning if considering a version bump, which trades stability for
a real integration cost each time it's reopened.

## What's actually cross-compiling right now

As of this writing, `CROSS_TRIPLET = "x86_64-smechos-linux-gnu"` and the
following phases genuinely cross-compile (not just run in a
glibc-matched container — see the cross-toolchain note earlier in this
README):

- **`cross-deps`** — the Mesa/Qt6 dependency chain (zlib..dbus), cross-built
  so later phases stop silently falling back to the container's own copies
  via `PKG_CONFIG_PATH`'s additive host fallback (a real, confirmed-silent
  failure mode, not hypothetical).
- **`qt-deps`** — all 10 Qt6 modules (qtbase, qtshadertools, qtdeclarative,
  qtsvg, qttools, qtwayland, qtmultimedia, qt5compat, qtspeech,
  qtpositioning) confirmed cross-compiling clean, host+cross two-pass per
  module (`QT_HOST_PATH` for build-time tools like `moc`/`uic`/`rcc`, a
  separate cross pass for the actual target libraries). Two real bugs
  found and fixed to get here:
  - `pcre2` needed `--enable-pcre2-16` — only the 8-bit codepoint variant
    builds by default, but `QString`/`QRegularExpression` need the 16-bit
    (UTF-16) API.
  - CMake's `FindOpenGL` defaulted to GLVND mode and linked the
    *container's* own split `libOpenGL.so`/`libGLX.so`, not the
    cross-built target's single-library Mesa `libGL.so` — fixed with
    `-DOpenGL_GL_PREFERENCE=LEGACY` on every cross-compiled module.
- **`kernel`** — cross-compiles via the same toolchain. Also picked up
  three real config fixes this cycle, found via an actual kexec test on
  real hardware, not guessed: `CONFIG_BLK_DEV_NVME` was entirely absent
  (not even a module) — meaning a from-this-kernel install would never
  boot on the NVMe-based storage nearly every modern x86_64 machine ships
  with. `CONFIG_DM_CRYPT` and `CONFIG_DM_THIN_PROVISIONING` were missing
  too — the same class of bug for Calamares' encrypted-install and
  LVM-thin-pool install paths specifically.

**Not yet cross-compiling / status unclear as of this writing**: `kde`
(KDE Frameworks + Plasma) — check the phase's own recent history before
assuming either way.

## RC4 known open issues

- **Black-screen session handoff** — see the RC3 half's "RC3 known
  issues" section above; this is an **RC3 bug inherited into RC4**, not an
  RC4-originated one — it lives in session-handoff logic that predates
  RC4's cross-toolchain work and RC4's own KDE/Plasma isn't even
  cross-compiled yet, so it can't be the cause. Fixing it benefits both
  releases. Full evidence: [`BUG_BRIEF_black_screen_handoff.md`](BUG_BRIEF_black_screen_handoff.md).

## RC4 contributor entry points

RC4 is deliberately meant to be the point where SmechOS opens to outside
contributors — see the [co-maintainer call](https://github.com/Smech-Labs/spk-compile/issues/3)
for current open areas (PLM build integration, `spk`/APT parity, real
hardware boot-testing, and others).

## RC4 checkpoint

An honest status review against this scope is planned before 2026-11-30
gets treated as fixed — if that hasn't happened yet by the time you're
reading this, that's the thing to push on, not guessing at new scope.

---
---

## Contributing

See [CONTRIBUTING.md](https://github.com/Smech-Labs/.github/blob/main/CONTRIBUTING.md).
Issues: [smechos-issues](https://github.com/Smech-Labs/smechos-issues) —
several are labelled `good first issue`.

## License

MIT — see [LICENSE](LICENSE), except:

- `iso-builder/` is GPL-2.0-or-later, as described in [iso-builder/NOTICE.md](iso-builder/NOTICE.md).
- The KDE icons in `config/branding/logos/` (plasma, dolphin, konsole,
  discover) are LGPL-3.0 (Breeze: LGPL-3.0-or-later; Dolphin:
  LGPL-3.0-only OR LicenseRef-KDE-Accepted-LGPL).
- `config/branding/logos/firefox.png` is the Mozilla-trademarked Firefox logo, shown
  only to name the application; it is not covered by the MIT license.
- Images and artwork are MIT too, except the Breeze icons above and the Firefox logo. Origins are
  listed in [config/branding/PROVENANCE.md](config/branding/PROVENANCE.md)
  and [branding/PROVENANCE.md](branding/PROVENANCE.md).
