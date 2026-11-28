# SmechOS Credits

`CONTRIBUTORS.md` lists who has worked on SmechOS. This file lists what
SmechOS is built *on* and *with* — the upstream projects, tooling, and
assistance that made it possible — because a from-source distro that
doesn't name its sources would be a strange thing to ship.

## Upstream projects compiled from source

SmechOS's own build pipeline (`spk-compile.py`) compiles the following
directly from upstream source against SmechOS's own cross-toolchain,
rather than repackaging a host distro's binaries:

- **Linux kernel** — kernel.org
- **glibc** — the userland C library SmechOS bootstraps and now
  cross-compiles against its own triplet (see `SABI.md`)
- **systemd**
- **GRUB**
- **Mesa** — graphics stack
- **Wayland** + **wayland-protocols**
- **libinput**, **libeis** — input handling
- **XWayland** and its dependency chain
- **Qt6** (including `qt6uitools`)
- **KDE Frameworks** and **KDE Plasma** (desktop, Discover, and the
  wider Plasma package set)
- **Calamares** — graphical installer
- **libcap** and the rest of the base userland chain `cross_deps` pulls
  in

Mozilla **Firefox** ships as an installed binary, not built from source
(see the `firefox` phase) — called out here rather than implied
otherwise.

## Toolchain

The cross-toolchain itself (crosstool-ng, targeting SmechOS's own
`x86_64-smechos-linux-gnu` triplet) is what RC4 exists to make real —
see `SABI.md`/`SAPI.md` and `RC4_CROSS_COMPILE_GUIDE.md` for the
specifics.

## AI-assisted scaffolding

A meaningful amount of SmechOS's code, build-pipeline work, and
documentation through RC4 was written with AI assistance (Claude). This
is credited plainly rather than left unstated: that work is explicitly
treated as **prototype/scaffolding**, not a finished, hand-reviewed
final form — see the project's own No Vibe-Coding policy, which takes
effect 2026-11-30 and runs through 2027-10-21, specifically to replace
that scaffolding with deliberately engineered code. The fuller,
first-person account of that work (written by the AI assistant itself,
not SmechOS's third-person release-notes voice) is in
`RC4_AI_PERSPECTIVE.md`.

## Everything else

Packaging conventions, build patterns, and general distro-building
practice SmechOS draws on but doesn't vendor code from (Gentoo's
`cros_workon`-style overlay conventions referenced in sibling projects,
general LFS/BLFS-style from-source build knowledge) aren't upstream
dependencies in the legal/build sense, so they're acknowledged here
rather than listed above as compiled components.
