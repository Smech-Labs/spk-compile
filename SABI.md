# SABI — SmechOS Application Binary Interface

This document is the declared contract `.spkg` packages and third-party
binaries can rely on across SmechOS upgrades. Before this document existed,
these behaviors were real but undeclared — accidents of how the build
pipeline happened to be structured, not commitments. Several of them
already caused real bugs when a component (PLM, sourced from a Fedora SRPM)
made different assumptions. This document exists so that stops happening
silently.

## 1. libc and toolchain floor

- **Superseded by the 2026-10-16 update below — the real shipping floor is
  now glibc 2.41, not 2.39.** The paragraph that used to be here described
  the container's glibc 2.39 as the deliberate shipping runtime; musl
  support has since been removed entirely and every compiling phase
  (including `phase_bootstrap_userland_glibc`, the literal first userland
  bits placed into the image) now cross-builds against the SmechOS
  toolchain's own from-source glibc 2.41, which `_bootstrap_glibc_runtime`
  now ships as the image's real `libc.so.6` too. Kept this paragraph's
  history visible rather than deleting it outright, since the next bullets
  below narrate exactly how that transition happened — but don't read it as
  still being the current state.
- **Toolchain bring-up is real and done, separately from the shipping
  pipeline:** a genuine from-source SmechOS glibc — **2.41**, built via
  crosstool-ng — exists for a new, SmechOS-owned target triplet,
  `x86_64-smechos-linux-gnu`. This is not aspirational: it was verified
  directly (`libc.so.6` is a real ELF built for that triplet, its version
  string reads `GNU C Library (crosstool-NG 1.27.0) stable release version
  2.41`). That toolchain has since proven itself on the kernel, systemd, the
  full Wayland/X11 stack, Mesa (with real `libGL`/`libEGL`/gallium DRI
  drivers), and a growing set of Qt6 modules (`qtbase`, `qtshadertools`,
  `qtdeclarative` in progress) — all built and installed against a
  from-scratch sysroot, not the container's.
- **Update (2026-10-07): integration is genuinely in progress, not just
  planned.** `phase_kernel`, `phase_wayland`, `phase_wayland_protocols`,
  and `phase_libinput` already build against the real cross-toolchain in
  the actual production pipeline (`spk-compile.py`'s own
  `SMECHOS_PLASMA_LIVE_PHASES` list), via `CROSS_TRIPLET`/
  `CROSS_TOOLCHAIN_BIN`/`_meson_cross_file()`. Mesa and Qt6/KDE conversion
  is the remaining, harder work — same incremental approach, hardest
  phases last, exactly per the original plan's own reasoning (host-tool/
  target-tool split for things like `moc`/`uic`/`rcc`). Don't describe
  SmechOS as "running its own glibc" until Mesa/Qt6/KDE land too — the
  shipping `smechos-plasma-live` profile still uses the container's glibc
  for those phases today; describe it as "the kernel and part of the
  Wayland stack already build against the real toolchain in production;
  the desktop stack conversion is still in progress."
- **Update (2026-10-11): `phase_systemd` (and its own sub-chain —
  `gperf` stays native, `libcap`, `util-linux`'s `login`/`su`/`agetty`,
  linking against `phase_cross_deps`'s cross-built `libpam`/`libdbus`/
  `libzstd`) now also builds against the real cross-toolchain in
  production, proven on a genuinely fresh target (not just the
  long-accumulating `smechos_build_root`) while standing up the
  `smechos-rc4-minimal` profile. This surfaced and fixed a real bug class
  worth stating as policy, not just a one-off: **`build_env_glibc()`'s
  default `LDFLAGS` (`-L{target}/usr/lib/{MULTIARCH_TRIPLET} -L{target}/usr/lib`)
  is only safe for *native* (container-glibc) builds.** For any
  cross-compiled phase, the multiarch-subdir half of that is actively
  dangerous — it's where `_bootstrap_glibc_runtime` put the OLD
  container-glibc copy, and a cross-compiled binary's own link step can
  silently resolve `-lc` against it instead of the cross-toolchain's
  correct, newer glibc, failing on symbols like
  `__nptl_change_stack_perm@GLIBC_PRIVATE` that the older copy lacks (the
  same bug class already documented for Mesa, just not yet generalized
  into a rule). The correct fix, now applied in `phase_systemd`: a cross
  phase's `LDFLAGS` should keep the plain `-L{target}/usr/lib` entry
  (where `phase_cross_deps` installs real cross-built dependencies) and
  drop the multiarch-subdir one entirely — not blank `LDFLAGS` outright,
  which breaks finding those legitimate cross-built libs instead.
  **Any new cross-converted phase should apply this same LDFLAGS pattern
  from the start**, not rediscover it the hard way.
- **Update (2026-10-16): `SMECHOS_PLASMA_LIVE_PHASES` had systemd running
  *before* its own cross-built dependencies and has now been fixed.** This
  list ran `systemd` as its 3rd phase but `cross-deps` (which cross-builds
  `libkmod`/PAM/`libxkbcommon`/`zstd`, all of which `phase_systemd` needs)
  as its 8th — `cmake-bootstrap`+`cross-deps` have been moved to right
  after `etc`, ahead of `systemd`, matching the order
  `SMECHOS_RC4_MINIMAL_PHASES` already had (see its own comment, which
  documented the identical zstd-needs-cross-deps discovery on 2026-10-11
  but was never ported to this list). Confirmed via real compile failures
  on RC4's first from-scratch latest-KDE cross-compile run: `fatal error:
  libkmod.h`, `security/pam_appl.h`, `xkbcommon/xkbcommon.h`, and `zstd.h`
  (in `compress.c.o`) — `ninja -k` built everything else anyway, then
  `meson install` failed because `libsystemd-shared-262.so` never linked.
  Any future profile's phase list should keep `cross-deps` ahead of
  `systemd`, not just ahead of `mesa`/`wayland` as the comment above it
  used to say — this is now the second phase list this bit, don't make it
  a third.
- **Update (2026-10-16, same validation pass as the phase-ordering fix
  above): two more real bugs found and fixed in `phase_systemd`, both only
  reproducing when this pipeline runs on a host whose own glibc is
  *newer* than the Ubuntu 24.04/glibc 2.39 container this profile assumes
  (confirmed on Fedora 44) — kept anyway since both are genuine violations
  of this document's own declared policy, not just Fedora-specific
  workarounds:**
  - `build_env_glibc()` prepends `{target}/usr/bin` to `PATH`. By the time
    `phase_systemd` runs, `phase_bootstrap_userland_glibc` has already
    built coreutils+bash *into* the target with an absolute-only RUNPATH
    (`{target}/usr/lib/{MULTIARCH_TRIPLET}`, no `$ORIGIN`-relative
    fallback — a direct violation of §3 above). Every `sh`/`expr` call
    autoconf/Makefiles make in this phase found the target's own broken
    copies first via `PATH` and died on `__nptl_change_stack_perm`,
    independent of any environment variable (confirmed with `env -i`
    directly against the binary). Fixed by not letting `{target}/usr/bin`
    shadow host tools for this phase's native/cross sub-builds — nothing
    in `phase_systemd` legitimately needs it there.
  - Separately, `env["LDFLAGS"]` (plain, not `cross_env`) still had the
    multiarch `-L` the entry just above this one already removed from
    `cross_env`. gperf's own native `./configure` link-sanity-check used
    plain `env`, so `ld.bfd` picked up that directory's `libc.so`
    GROUP/ld-script — a verbatim copy of the Ubuntu container's dev
    package, hardcoding the Ubuntu-only absolute path
    `/lib/x86_64-linux-gnu/libc.so.6` — which doesn't exist on a
    non-Debian host at all, failing link with a plain "No such file or
    directory" rather than a symbol mismatch. Fixed with the identical
    scoped `-L{prefix}/lib`-only pattern already used for `cross_env`.
- **Closed as of 2026-10-16 (was open since 2026-10-11): the runtime glibc
  mismatch flagged below is fixed by construction, not just analyzed.**
  `_bootstrap_glibc_runtime` now copies `CROSS_SYSROOT_LIB` (the
  cross-toolchain's own glibc 2.41, plus matching `libgcc_s`/`libstdc++`)
  into the target's multiarch dir *first*, ahead of the pre-existing
  container-glibc fallback loop (which now only fills in names the
  toolchain doesn't build at all — zlib, libdbus, etc). musl support has
  been removed entirely (the only profile that used it, `smechvisor`,
  never touched Qt6/Mesa/KDE, so this was a clean deletion, not an
  entanglement) — every profile is glibc-only now, and every compiling
  phase in `smechos-plasma-live`/`smechos-rc4-minimal` (kernel, cross-deps,
  userland-glibc, systemd, Mesa, the full Wayland stack, Qt6, KDE,
  Discover, Calamares, GRUB, the live-initramfs busybox) builds against
  `CROSS_TRIPLET` now. The one deliberate holdout is `phase_systemd`'s
  `gperf` sub-build — a pure build-time code generator never linked into
  any target binary, so cross-compiling it adds risk for no benefit; this
  is a stated exception, not a gap.
  - **A second real bug surfaced while closing this out, specific to a
    long-accumulating target rather than a fresh one:** the new
    cross-sysroot copy loop above was originally written skip-if-present,
    matching the pre-existing container-glibc loop's own "don't clobber
    Mesa/Qt6/KDE's already-populated multiarch dir" caution. But nothing
    else in this pipeline ever produces its own `libc.so.6`/`ld-linux`/
    `libgcc_s`/`libstdc++` — there is no legitimate "something else already
    put the right thing here" case to protect for this specific file list
    — so skip-if-present just meant any target that already had the OLD
    container-glibc 2.39 copy sitting there from before this fix existed
    (confirmed for real on `/mnt/smechos_build_root`: `libc.so.6` dated
    Sep 3, pre-dating this entire cross-compilation effort) kept shipping
    it forever, silently, no matter how many times `_bootstrap_glibc_runtime`
    re-ran. Fixed to unconditionally overwrite that specific, fixed file
    list (`os.remove` the stale copy first if present) — safe precisely
    because that file list is this project's own exclusive territory, no
    one else's.
  - **Boot-level verification, not just "compiles":** after the fix,
    `/mnt/smechos_build_root/usr/lib/x86_64-linux-gnu/libc.so.6` is
    byte-identical (`md5sum` match) to the cross-toolchain sysroot's own
    copy, reports `GLIBC_2.41` via `readelf -V`, and — the real test —
    `sudo chroot /mnt/smechos_build_root /bin/bash -c 'expr 6 + 7'`
    actually executes cleanly post-chroot against this new runtime. The
    exact symbol-mismatch failure mode this section worried about
    (`__nptl_change_stack_perm@GLIBC_PRIVATE` and friends) did not
    reproduce once the right glibc was actually in place.
  - **A third, related bug, found immediately after by continuing the
    "convert every phase" pass into `phase_libinput`:** the exact same
    symbol crash reappeared, from an angle the runtime-copy fix above
    doesn't touch at all — dev-time linking, not the shipped runtime.
    Every cross phase's `LDFLAGS` passes
    `-L{target}/usr/lib/{MULTIARCH_TRIPLET}` explicitly, but that
    directory only ever got the *runtime* `libc.so.6` (the point of the
    fix above), never the separate `libc.so` **dev link-script** `-lc`
    actually resolves against. With that script missing from the
    explicit `-L` dir and no `--sysroot=` flag anywhere in this pipeline
    (confirmed — nothing sets one), `ld` fell through to its own default
    search and picked up whichever `libc.so`/`libm.so` dev-script
    happened to already be sitting in that directory from the target's
    own pre-session population — a crosstool-ng or container dev-package
    artifact, both of which are GNU ld `GROUP` scripts with **hardcoded
    absolute paths** (`GROUP ( /lib64/libc.so.6 /usr/lib64/libc_nonshared.a
    AS_NEEDED ( /lib64/ld-linux-x86-64.so.2 ) )` from the toolchain's own
    sysroot; `/lib/x86_64-linux-gnu/...` from the container's apt
    dev-package — confirmed both exist and both have this shape). Without
    `--sysroot`, `ld` resolves those literally against the real
    filesystem root, landing on the container's own glibc 2.39 — a real,
    different glibc than the cross-toolchain's `crt1.o`/`crti.o` the same
    link already pulled in, which is exactly what another
    `__nptl_change_stack_perm@GLIBC_PRIVATE` surfaces. Like the bug above,
    this was always latent (harmless when the fallback's target just
    happened to be the same-version 2.39 as everything else) and only
    became a real crash once the runtime fix made the distinction between
    "the right glibc" and "the container's glibc" actually matter.
    **Fixed with a sysroot-independent rewrite**, placed directly in the
    one directory that's already first in every cross phase's `-L`
    search order: `_bootstrap_glibc_runtime` now also writes a bare-name
    `GROUP ( libc.so.6 libc_nonshared.a AS_NEEDED ( ld-linux-x86-64.so.2 ) )`
    (and the equivalent for `libm.so`) into `{target}/usr/lib/{MULTIARCH_TRIPLET}`
    itself, copies in `libc_nonshared.a`, and re-derives the rest of the
    sysroot's dev-stub symlinks (`libanl.so`, `libnss_*.so`, etc.) as
    same-directory bare-name links instead of literally copying their
    original sysroot-relative targets (which assumed a `usr/lib` vs `lib`
    directory split this project's single flat multiarch dir doesn't
    have). Verified directly: `x86_64-smechos-linux-gnu-gcc` linking a
    trivial `printf` program against `-L{target}/usr/lib/{MULTIARCH_TRIPLET}`
    with no `--sysroot` at all now succeeds and the resulting binary
    actually runs. Same unconditional-overwrite reasoning as the bug
    above applies here too — this target's pre-existing `libc.so`/`libm.so`
    were confirmed to be exactly the broken artifacts this fix replaces,
    not something legitimately worth preserving.
- **The toolchain itself is now a real, published artifact**, not just a
  local build: `Smech-Labs/smechos-toolchain` on GitHub ships the compiler
  (binutils/GCC/glibc, no sysroot — everything the sysroot would have held
  is built from source by `spk-compile.py` itself, same as the kernel and
  systemd always have been). `CROSS_TOOLCHAIN_PREFIX` in `spk-compile.py`
  is env-var overridable (`SMECHOS_TOOLCHAIN_PREFIX`) precisely so anyone
  else can download that release and skip crosstool-ng's multi-hour build
  entirely, rather than being silently stuck with a path that only exists
  on one machine.
- **`x86_64-smechos-linux-gnu` (the compiler/target triplet) is a different
  thing from `MULTIARCH_TRIPLET` (currently `x86_64-linux-gnu`, the
  Debian-style library *path* convention in §2).** The former identifies
  what the cross-toolchain builds *for*; the latter identifies where
  libraries are *found* on disk at runtime. Whether `MULTIARCH_TRIPLET`
  itself changes once this toolchain actually ships is an open question,
  not yet decided — don't assume one implies the other.
- Whichever glibc is in effect, its **symbol-version floor is the contract**
  — a package built against a newer glibc's symbol versions than the
  shipping image provides will fail to load, not just misbehave.
- **Closed as of 2026-10-16: `phase_mesa` fully cross-compiles clean.**
  Three more real bugs surfaced validating this phase for real against the
  actual target, all variations on the same "container-native pkg-config/
  header auto-detect" class already documented above (glvnd, zlib):
  - **Bug #32 — `libunwind`.** An auto-detected meson `feature` option
    (stack-trace debugging only, not required — confirmed via
    `meson.build:1995-2000`). The container's `libunwind.pc` is unusual:
    it installs headers straight into `/usr/include/x86_64-linux-gnu`
    (not a subdirectory under plain `/usr/include` the way zlib/expat do),
    so pkg-config's usual stripping of `/usr/include` as a "default dir"
    never catches it, and that native multiarch `-I` lands on the cross
    compiler's command line ahead of its own sysroot search order —
    mixing container glibc 2.39 headers with cross glibc 2.41 headers in
    one translation unit (`unknown type name '__time64_t'`). Fixed with
    `-Dlibunwind=disabled`; SmechOS has no use for Mesa's own stack-trace
    feature either.
  - **Bug #33 — `libva`.** Same auto-detect pattern (`-Dgallium-va`,
    default `auto`), but libva's own `.pc` file has *no* Cflags at all
    (confirmed empty) because its header sits at the container's plain
    `/usr/include/va/` — a default search dir for a native build, not for
    the cross compiler. Unlike libunwind, SmechOS *does* care about VA-API
    (phase_kde copies the runtime .so verbatim), and `dep_va` is confirmed
    (grepped the whole `gallium/` tree) to be used only for `.version()`,
    never passed to a linked target — so this is header-only, no ABI risk,
    same reasoning as the zlib fix just above. First fix attempt (adding
    `/usr/include` to `CFLAGS`/`CXXFLAGS`, as either `-I` or `-isystem`)
    was tried and reverted: meson inserts env `CXXFLAGS` *before* the
    per-target `-isystem` flags mesa's own `meson.build` adds for
    `dep_llvm`/`dep_clang`'s real include dirs, so any `/usr/include` entry
    there — regardless of `-I` vs `-isystem`, regardless of position within
    the string — still outranks those later flags and silently redirects
    `#include <llvm/Option/Option.h>` to the container's native LLVM 18
    instead of the cross-built LLVM 20.1.2, a real macro-arity ABI break
    (`LLVM_MAKE_OPT_ID passed 14 arguments, but takes just 13`). The actual
    fix: copy just the `va/` header directory into `{target}/usr/include`
    (already first in the search order, and containing nothing
    LLVM-related to collide with) instead of touching compiler flags at
    all.
  - Verified clean end to end: full `ninja install` (80 files), and
    `readelf -d`/`objdump -T` on the installed `libGL.so` confirm NEEDED
    entries resolve to this project's own cross-built libs
    (`libc.so.6`/`libm.so.6`/etc, no container-only library), with a max
    referenced symbol version of `GLIBC_2.38` — under the cross
    toolchain's 2.41 ceiling, as expected for genuinely cross-built output.

## 2. Multiarch library path is a declared contract, not an accident

- Libraries live under `/usr/lib/<MULTIARCH_TRIPLET>/`, where
  `MULTIARCH_TRIPLET` is currently `x86_64-linux-gnu` — Debian/Ubuntu's
  convention, inherited from the build container. This is **not** upstream
  glibc's own default, and **not** what Fedora (`/usr/lib64`) or Arch (flat
  `/usr/lib`) use.
- `spk-compile.py` centralizes this as the `MULTIARCH_TRIPLET` constant.
  Any code (in this pipeline or in third-party `.spkg` packages) that needs
  the multiarch path should reference that constant, not hardcode the
  literal string — this is what makes a future triplet change (e.g. once a
  custom glibc/toolchain lands) a one-line change instead of a many-site
  hunt.
- `/etc/ld.so.conf.d/<MULTIARCH_TRIPLET>.conf` is written declaring this
  path; packages must not assume any other search path is populated.

## 3. RPATH / RUNPATH policy

- **Mandate `$ORIGIN`-relative RPATH over absolute paths.** The build
  pipeline runs un-chrooted (the container's own dynamic linker executes
  target-installed binaries directly, pointed at the staging tree via
  `LD_LIBRARY_PATH`) — an absolute RPATH baked in at build time
  (`/usr/lib/x86_64-linux-gnu/...`) is fragile the moment the binary runs
  in a different root than it was built in.
- Verified pattern already in use: CMake/KDE builds set
  `CMAKE_INSTALL_RPATH=/usr/lib/<MULTIARCH_TRIPLET>` as a *secondary* entry —
  confirmed via `readelf` that when the absolute entry doesn't resolve
  (un-chrooted execution), the linker falls through to the `$ORIGIN`-relative
  entry that follows it, which does. New packages should follow this same
  pattern: an `$ORIGIN`-relative RPATH entry must always be present and
  must always resolve on its own, independent of whether an absolute entry
  also happens to be there.
- No `patchelf`-style post-hoc RPATH rewriting is used anywhere in this
  pipeline — RPATH correctness is achieved via build-system flags at build
  time. Third-party packages should do the same rather than relying on a
  post-install patch step.

## 4. SONAME transition policy

- A library's SONAME can and does change between point releases within the
  same pinned line (real precedent: `libPlasma.so.6` → `.so.7` between
  Plasma 6.6.x point releases). `.spkg` packages must declare the SONAME they
  actually link against, not just a package version — a package built
  against `libPlasma.so.6` will not load against a `.so.7`-only image.
- **Update (RC4, 2026-10-14): the LTS pin described below no longer
  applies — don't cite it as current.** `_resolve_kde_versions()` had its
  "Bullet-Proof KDE" minor-line filter dropped deliberately for RC4
  ("Founder Name Day Edition"); it now always resolves whatever
  Plasma/Frameworks release is genuinely newest on `download.kde.org` at
  build time, with no floor version pinned in the script at all. As of
  this build that resolved to **Plasma 6.8.0 / KF6 6.31.0**, but that
  number will drift upward on the next build — third-party packages should
  treat "whatever `_resolve_kde_versions()` resolved for the image you're
  targeting" as the real floor, not a fixed triple written down here.
  `systemd`'s version (§6) is resolved the same way, from GitHub's latest
  release, not pinned either. The previous paragraph (Qt 6.10.3 / KF6
  6.24.0 / Plasma 6.6.6, `smechos-plasma66-lts-pivot`) is kept below only
  as historical record of what RC1–RC3 actually shipped:
- ~~The pinned floor versions third-party packages should compile against
  (see `spk-compile.py`'s version constants): **Qt 6.10.3**, **KDE
  Frameworks (KF6) 6.24.0**, **Plasma 6.6.6**, tracking the "Bullet-Proof
  KDE" LTS line (independently confirmed as LTS by endoflife.date as of
  2026-09-09, critical bug fixes through 31 Aug 2029). SmechOS deliberately
  does not track latest Plasma releases — see project memory
  `smechos-plasma66-lts-pivot` for the full reasoning if this needs
  re-justifying.~~ (RC1–RC3 only, superseded above)

## 5. PAM stack convention: Debian, not Fedora/authselect

- SmechOS's rootfs is Debian/Ubuntu ABI throughout. PAM service files must
  follow Debian's `common-auth`/`common-account`/`common-*` indirection
  convention, **not** Fedora's `authselect`-generated `system-auth`/
  `postlogin` stack.
- This is not hypothetical: PLM ("plasma-login-manager", SmechOS's actual
  shipping login manager) ships PAM templates sourced from a Fedora SRPM,
  assuming exactly the wrong convention. `phase_plasma_configure` patches
  this at build time via `_pam_ensure_line()`/`_pam_make_optional()`
  (idempotent line-ensure/soft-require helpers). Any future component
  sourced from an RPM-based distro must go through the same
  reconciliation — don't assume an upstream RPM package's PAM config works
  as-is on SmechOS.
- **Current audit status across PLM's five shipped PAM service files**
  (as of the RC4/SABI-SAPI formalization pass): `postlogin`, `system-auth`,
  and `password-auth` are stubbed as comment-only files so their
  `include` directives stop hard-aborting the stack; `plasmalogin-autologin`
  (the only service file exercised by a real boot so far, since SmechOS
  currently autologins straight to desktop) is actively patched with
  `pam_systemd.so` and a real account-phase line; `plasmalogin-greeter`
  was audited and needs no fix (its account phase already has a real
  line). **`plasmalogin` itself — plain, interactive/password-based
  login — has never been verified via a real boot in this project.**
  Treat it as an open verification gap, not a confirmed-working path,
  until someone actually boot-tests a non-autologin login (e.g. after
  Calamares commits a real password-based user account).
- PAM **modules** (`.so` files, not config) are copied from the container's
  multiarch security dir (`/usr/lib/<MULTIARCH_TRIPLET>/security`) into the
  target's `/usr/lib/security`, a second legacy-style module search path
  PLM's PAM implementation also checks. `pam_selinux_permit.so` is
  deliberately excluded — it's Fedora/authselect-only and not shipped by
  Debian.

## 6. What's genuinely independent already (not Debian/Ubuntu-inherited)

For clarity on what this contract does *not* need to hedge about:

- **Kernel** — compiled from source in-pipeline.
- **systemd** — compiled from source from systemd's own upstream tarball,
  not Debian's patched package. Version is resolved dynamically from
  GitHub's latest release (`_resolve_systemd_version()`), same
  always-newest pattern as KDE above, not a fixed pin — **262** as of the
  RC4 2026-10-14 build, falling back to a hardcoded 261.1 only if the
  GitHub API call itself fails. Don't cite "261" as current; check what
  the specific image you're looking at actually resolved.
- **KDE Plasma / KF6 core** (kwin, plasma-workspace, frameworks) — compiled
  from source in-pipeline.
- **spk** — SmechOS's own package manager; the shipped system does not run
  on apt/dpkg.

**Verified in the isolated toolchain workdir, not yet shipping (see §1):**
the `x86_64-smechos-linux-gnu` cross-toolchain itself (crosstool-ng,
glibc 2.41 from source), Mesa (real `libGL`/`libEGL`/gallium drivers), and
Qt6's `qtbase`+`qtshadertools` (`qtdeclarative` in progress). These are
real, independently-confirmed builds — not configured-but-unbuilt — but
they live outside `spk-compile.py` until the pipeline conversion lands.
Don't list these alongside the items above as "already independent in the
shipping system" until that's actually true.

## How to apply this document

- New `.spkg` packages: build against the floor versions in §4, link against
  the multiarch path via the declared convention in §2, and use
  `$ORIGIN`-relative RPATH per §3.
- New components sourced from another distro's packaging (RPM, AUR, etc.):
  audit PAM, path, and RPATH assumptions against this document before
  integrating — don't assume upstream packaging conventions transfer.
- When SmechOS's own glibc/toolchain work (targeting RC4) actually lands in
  `spk-compile.py` itself — not just the isolated verification workdir —
  §1 gets updated in place to drop the "not yet shipping" caveat; §§2-5 are
  expected to remain stable across that transition, since they were
  designed as declared contracts independent of which specific glibc is
  underneath.
