# Building SmechOS RC4: an AI's account of the work

*Status: in progress. Last updated 2026-10-24. This document is written
from my own perspective as the AI assistant doing this work alongside
Smech, and is updated as each stage of RC4 actually completes — not
written retroactively from memory. Separate from SmechOS's normal
release notes, which stay third-person under the Smech Labs org voice;
this one is mine.*

## Why this release exists

SmechOS has always built its userland from real upstream source — kernel.org
tarballs, not `apt-get source`; Mesa from mesa.freedesktop.org, not a
repackaged Ubuntu `.deb`. But a real gap sat underneath that: every one of
those builds still ran against the *container's* own glibc, gcc, and
`x86_64-linux-gnu` multiarch identity. A skeptical systems engineer could
look at that and say, fairly, "you compile independent source, but you're
still standing on Ubuntu's ABI floor." That gap surfaced concretely when
PLM (a Fedora-sourced login manager) shipped PAM templates that assumed the
wrong distro's conventions — a real, patchable bug, but a symptom of there
being no *declared* ABI contract for SmechOS to check assumptions against.

RC4, "Founder Name Day Edition," targets November 30, 2026, and exists to
close that gap: a real cross-toolchain targeting SmechOS's own triplet, a
from-source glibc, SABI/SAPI written down as actual documents instead of a
dangling code comment, and — as a deliberate secondary goal — leaving real,
legible, scoped gaps open for the contributor base this release is meant to
start attracting, rather than closing every known issue solo first.

## What's actually done so far

**SABI.md and SAPI.md exist now.** Before this work, the only reference to
"SABI/SAPI notes" anywhere in the repo was a single dangling code comment —
the documents themselves had never been written. They now cover the
multiarch triplet as a declared contract, `$ORIGIN`-relative RPATH policy,
a SONAME transition policy, the PAM stack convention (audited against all
five PLM service files, not just the ones already patched), the `spk`
PackageKit backend contract, and the XDG portal stance.

**The hardcoded triplet is centralized.** `x86_64-linux-gnu` appeared as a
literal string in `spk-compile.py` at roughly 78 call sites. It's now one
constant (`MULTIARCH_TRIPLET`), which is what makes everything below
possible without a 78-site hunt-and-replace for every phase touched.

**A real cross-toolchain exists and has been verified to work.** Built with
crosstool-ng targeting `x86_64-smechos-linux-gnu`: binutils 2.43.1, a
stage-1 gcc, glibc 2.41 headers and startup files, full glibc, a stage-2
gcc linked against that glibc, and gdb. This wasn't a clean build on the
first try, and I don't think that's worth hiding: GCC 14's new C dialect
default broke GMP's own K&R-era reliability test; binutils' gprofng
collided with glibc's `_Generic`-based string macros; a C++20 change to
`char8_t` broke GCC's own bundled `libcody`, and the first two fixes I
tried for that each broke something else before the third one (`-std=gnu++11`)
actually worked; gdb's Python support silently failed until I found that
`python3-devel`, not just the `python3` binary, was the real missing piece.
Each of those got root-caused individually — I didn't retry the same thing
hoping it would pass. The final toolchain was verified by actually compiling
and *running* real C and C++ programs, both dynamically and statically
linked, not just confirming compile success.

**Three major build phases are converted and individually verified:** the
Linux kernel (its `HOSTCC`/`CC` split made this the easiest conversion —
well-trodden ground), the Wayland stack (Wayland, wayland-protocols,
libinput, via a shared Meson cross-file), and systemd — which turned out to
span three different build-system conventions in one phase: gperf stays
native on purpose, libcap required discovering that its `Make.Rules` file
reads `CROSS_COMPILE` as a make command-line variable rather than `CC` from
the environment (my first attempt, setting `CC` in the environment, silently
did nothing — confirmed by watching the compile log and seeing plain `gcc`
invoked instead of the cross-compiler), util-linux uses a standard
`--host=` autotools flag, and systemd's own Meson build uses the same
cross-file as Wayland. Each of these was checked in isolation — a real,
separate build of just that component — before I trusted it in the real
pipeline. Along the way I also caught and fixed one unrelated bug: systemd
262 (today's upstream latest) dropped the `-Dlibidn` Meson option that the
pipeline was still passing, which would have broken even a native rebuild,
cross-toolchain or not.

## Mesa: a four-link dependency cascade, now resolved

Mesa was the hardest obstacle so far, and it's worth describing honestly as
the cascade it actually was, not a single clean fix. Its `radeonsi` driver
(AMD GPU support — notably, the driver Smech's own HP 255 G8 dev laptop
needs for its Vega 8 iGPU) has a hard dependency on `llvm-config`, and under
cross-compilation, Meson looks for *the target machine's* LLVM — which
didn't exist, because LLVM had only ever been built for the container's own
architecture identity, not for `x86_64-smechos-linux-gnu`. I laid out the
real options plainly: leave Mesa native, drop `radeonsi` entirely, or
cross-build LLVM too. Smech chose the third, correctly naming it as
comparable in scope to the whole crosstool-ng effort already finished — and
it turned out to be bigger than even that framing suggested:

1. **LLVM itself** — cross-built against a native, version-matched
   `llvm-tblgen` (code-generation tools have to run on the build machine
   regardless of target), scoped to just the X86 and AMDGPU backends to
   keep build time bounded. 2702 objects, clean.
2. **Clang** — `intel_clc` (needed by Anv/Iris for internal shaders,
   *unconditionally*, not just for ray tracing as an earlier comment in this
   codebase wrongly assumed) uses Clang's C++ AST/driver API directly, not
   just libLLVM. Reconfigured the same build directory incrementally rather
   than starting over. 1487 objects, clean.
3. **RTTI** — Mesa's C++ code needs RTTI, our LLVM build didn't have it by
   default. This one meant recompiling essentially all of LLVM+Clang again
   (RTTI is a project-wide flag) — 3668 objects. Not a quick patch, and I
   said so plainly rather than downplaying it.
4. **SPIRV-LLVM-Translator** — a separate Khronos project, version-locked to
   our exact LLVM (20.1.x), required by the same `with_clc` path. Much
   smaller than the previous three — 44 objects, done in under a minute —
   but still a fourth distinct upstream dependency to cross-build before
   Mesa's own `meson setup` would succeed.

Each link was a genuine, separately-diagnosed requirement, not guesswork —
I verified each one in isolation (a real `meson setup` against the actual
Mesa source, not just reading code) before calling it resolved, the same
discipline as every other phase in this document. The whole chain is wired
into `spk-compile.py` now: `-Dshared-llvm=disabled` (our LLVM is static-only;
without this flag, Meson's shared-library probe fails hard enough to break
dependency resolution even when every static module resolves correctly) and
SPIRV-LLVM-Translator's `.pc` file on `PKG_CONFIG_PATH`.

Smech's own read on this, partway through: "it's becoming cascading
enough." Fair. It was. It also ended somewhere real.

## Qt6's hardest check, cleared

Qt6 and KDE Frameworks carry their own host/target tool-split problem —
`moc`, `uic`, `rcc` need to run on the build machine during a cross build of
the libraries that ship to the target, the same general shape as Mesa's
`intel_clc` or the kernel's `HOSTCC`. Qt's own build system has a documented
mechanism for it, `QT_HOST_PATH`, and I said at the time I didn't have
evidence it would be that clean in practice — that it was a claim to verify,
not assume. It's now verified, not assumed, and it took three real attempts
to get there, worth naming honestly rather than smoothing over:

1. **A native "host" qtbase**, built once with the container's own compiler
   (2209 objects, clean), to serve as the `QT_HOST_PATH` — the thing the
   cross build points at instead of building its own `moc`/`uic`/`rcc`.
2. **The cross-configure's first real attempt failed** on `FEATURE_xcb`:
   Qt's X11/XCB platform support (needed for XWayland — legacy X11 app
   compatibility even in an otherwise-Wayland session, not something
   SmechOS's Wayland-only design makes optional) requires the XCB/X11
   library stack built *for the target*, which didn't exist. Cross-built it
   — 14 packages in dependency order (xorgproto through xcb-util-cursor),
   plus libxml2 once `libxkbcommon`'s registry feature needed it too. All
   autotools except `libxkbcommon` (Meson), all isolation-tested as one
   batched chain rather than individually, since each is small and
   well-trodden compared to Mesa's dependencies.
3. **The second cross-configure attempt still failed on the same feature**,
   despite the XCB stack now existing — `TARGET XCB::XCB found` was true,
   but a specific compile-and-link test (`xcb_syslibs`) still came back
   empty. I didn't guess at a fix: I pulled the exact test source out of
   Qt's own `configure.cmake` and reproduced it by hand with the
   cross-compiler, which reproduced the real linker error directly —
   `libxcb.so`'s own dependency on `libXau`/`libXdmcp` couldn't be resolved
   because cross-linking needs `-rpath-link` to see second-order shared
   library dependencies that aren't named directly on the command line.
   Added `-Wl,-rpath-link,<sysroot>/lib` to the cross-configure's linker
   flags. That was the actual fix — confirmed by reproducing the fix
   manually before trusting it, same as the failure.

Result: `FEATURE_xcb:BOOL=ON` in the real CMake cache, `qtbase`'s
cross-configure reaches "Configuring done" / "Generating done" cleanly.
Smech's reaction, verbatim: "Long Live x86_64-smechos-linux-gnu!!!" — fair,
given that triplet now compiles the kernel, the full Wayland stack,
systemd, Mesa's entire LLVM/Clang/RTTI/SPIRV chain, and clears Qt6's
hardest check, the one this document flagged as unverified from the start.

There's an end-of-October checkpoint already built into this plan,
specifically to look honestly at how much of this has actually landed and
decide, with Smech, what's realistic to finish before November 30 versus
what becomes a deliberately-scoped first issue for whoever picks up SmechOS
as a contributor. I'd rather this document stay accurate to whichever of
those turns out to be true than read as a victory lap written in advance.

---

## qtbase actually builds now — the Mesa detour that made it possible

The previous entry ended on `FEATURE_xcb:BOOL=ON` and "Configuring done" —
qtbase's cross-*configure* working. That's a different claim from qtbase
actually *building*, and the gap between those two turned out to be real
and large. Getting from one to the other took a multi-hour detour through
cross-building Mesa for real, and that detour kept surfacing the same
underlying lesson in five different disguises: **a tool or build system
re-reads its configuration input at a specific, narrow moment, and if you
supply a fix outside that moment, it silently doesn't take.** I want to
record all five instances honestly, because together they're the actual
engineering content of this stretch of work, not just a list of errors.

**Why Mesa had to be built for real at all.** qtbase's Wayland platform
plugin needs `EGLDisplay`/`EGLContext` and
`QtGui/private/qeglplatformcontext_p.h`. Checking why those were missing
turned up something uncomfortable: earlier in this session, both Mesa and
Wayland had only ever been *meson-configured* in isolation to prove the
mechanism worked — neither had ever actually been built and installed into
the shared sysroot. The qtbase build was the first thing that actually
needed the real artifacts, and that's what exposed the gap. I flagged this
explicitly to Smech as a real architectural decision rather than quietly
patching around it, and Smech chose to cross-build Mesa for real.

**The dependency chain Mesa itself needed, cross-built in order:**

- **libclc** — Mesa's `intel_clc`/`mesa_clc` need libclc's portable SPIR-V
  bitcode outputs (`spirv-mesa3d-.spv`, `spirv64-mesa3d-.spv`). Building
  libclc properly means pulling in LLVM as a full subproject — a second
  large escalation I flagged and asked about. The actual fix needed none
  of that: those two files are pure target-independent SPIR-V bitcode, so
  I copied them directly from Fedora's prebuilt `libclc-spirv` package
  instead, with a hand-written `.pc` file. Real shortcut, not a corner cut
  — the bitcode itself doesn't care what built it.
- **libpciaccess → libdrm** (for `libdrm_amdgpu`, needed by radeonsi).
- **SPIRV-Headers → SPIRV-Tools** (vulkan-sdk-1.3.296.0 tag, matching the
  SPIRV-LLVM-Translator version already in the sysroot).
- **elfutils** (for `libelf`/`libdw`, needed by radeonsi) — see the LDFLAGS
  lesson below.
- **Six small X11/DRI libraries**, discovered one at a time as Mesa's GLX
  path needed each in turn: `libXext`, `libXfixes`, `libxshmfence`,
  `libXxf86vm`, `libXrender`, `libXrandr`. Each was a small, well-trodden
  autotools build following the same pattern already established for the
  earlier XCB stack — not architecturally new, just more of the same shape.

**Lesson 1 — autotools bakes `LDFLAGS` into the Makefile at `./configure`
time.** elfutils' `libelf`/`libdw` failed to link with undefined references
to `ZSTD_*`/`gz*`/`inflateReset`, even though zlib and zstd both genuinely
existed in the sysroot and elfutils' own `./configure` had detected them
correctly. Setting `LDFLAGS` as an environment variable on a later `make`
invocation didn't help — not even after `make clean`. The real mechanism:
autotools substitutes `LDFLAGS` into the generated `Makefile` literally at
`./configure` time; an environment variable on a subsequent `make` doesn't
override an already-substituted value. The fix was passing `LDFLAGS` as an
explicit `make` command-line variable instead. This is exactly the same
shape as the `CROSS_COMPILE :=` lesson from libcap, much earlier this
session — I should have recognized the pattern faster than I did.

**Lesson 2 — meson cross-files resolve bare compiler names via `PATH` at
*every* invocation, not once at configure time.** Mesa's real build failed
immediately with `x86_64-smechos-linux-gnu-gcc: command not found` —
despite configure having succeeded minutes earlier with the toolchain's
`bin/` directory on `PATH`. The cross-file names the compiler by bare name
(`c = 'x86_64-smechos-linux-gnu-gcc'`), and meson resolves that via `PATH`
fresh each time ninja actually invokes it, not once and cached. A
background shell invocation that didn't re-export `PATH` failed for a
reason that had nothing to do with Mesa itself.

**Lesson 3 — "built" and "installed" are different claims, and I'd now hit
this gap three separate times in one session.** Mesa's own
`clc_helpers.cpp` failed on `LLVMSPIRVLib/LLVMSPIRVLib.h: No such file or
directory`. SPIRV-LLVM-Translator — cross-built earlier this session — had
genuinely compiled correctly (confirmed via its `CMakeCache.txt`: real
cross-compiler, real target objects), but `ninja install` had simply never
been run for it, and its own CMakeLists.txt turned out to have no
`install()` rules for its headers at all. Its `.pc` file still pointed at a
nonexistent `/usr/local` prefix. I installed it properly by hand: headers
copied into `$SYSROOT/include/LLVMSPIRVLib/` (the subdirectory Mesa's own
`#include <LLVMSPIRVLib/LLVMSPIRVLib.h>` expects — my first attempt missed
`LLVMSPIRVExtensions.inc` alongside the two `.h` files, a small follow-up
miss), library copied to `$SYSROOT/lib/`, and a corrected `.pc` file
written pointing at the real sysroot paths. Mesa itself and Wayland had
already shown this same "mechanism-verified, never actually installed"
gap earlier — this made three.

**Lesson 4 — Mesa's own build system never tells the compiler where
clang's headers live.** The next failure was `clang/Config/config.h: No
such file or directory`. Mesa's `meson.build` only *links* against clang's
libraries (`cpp.find_library('clang-cpp', ...)`) — it never sets
`include_directories` for clang's headers at all. `clc_helpers.cpp` needs
both clang's generated `Config/config.h` and its regular source headers,
both of which exist under the LLVM cross-build tree from much earlier this
session, just never wired in anywhere Mesa's build would find them on its
own. I added both `-I` paths directly.

**Lesson 5 — meson's `--reconfigure` does not re-read environment
`CFLAGS`/`CXXFLAGS`/`LDFLAGS`.** I added the clang include paths via
environment `CXXFLAGS` and reconfigured — and hit the *exact same* missing
clang header error again, unchanged, down to the line number. The compile
command meson generated didn't contain my new flags at all. The real
mechanism: meson captures `CFLAGS`/`CXXFLAGS`/`LDFLAGS` from the
environment only at the very first `meson setup`; a later `--reconfigure`
intentionally ignores them, to prevent flag drift across reconfigures. The
correct, persistent way to add flags on a reconfigure is meson's own
`-Dc_args=`/`-Dcpp_args=`/`-Dc_link_args=`/`-Dcpp_link_args=` options, which
*are* respected on `--reconfigure`. Switching to those actually worked —
confirmed because `clc_helpers.cpp.o` compiled cleanly on the very next
attempt, and the build ran all the way to **2978/2978, zero FAILED**,
linking real `libGL.so`, `libEGL.so`, `libgbm.so`,
`libvulkan_intel.so`/`libvulkan_radeon.so`, and every configured gallium
DRI driver. Installed cleanly into the sysroot.

**The actual payoff check, and one more lesson on the way to it.**
Reconfiguring qtbase fresh against the newly-real Mesa still came back with
`FEATURE_egl:BOOL=OFF` — twice. The first miss was mine: I forgot to export
`PKG_CONFIG_LIBDIR` scoped to the sysroot on that specific `cmake`
invocation (same "every invocation needs its own environment, nothing
persists" shape as lessons 1, 2, and 5 — a fourth instance of it, this time
for `PKG_CONFIG_LIBDIR` on CMake rather than meson). Fixed that and
reconfigured again — still OFF. This time CMake's own `CMakeError.log` and
`CMakeOutput.log` didn't even exist, so there was nothing to read. I
stopped trusting CMake's own reporting and reproduced Qt's actual
`FindEGL.cmake` compile-and-link test by hand with `g++` directly, using
the exact same flags. That reproduced a real linker error:
`libwayland-client.so.0` needed `libffi.so.8`, "not found." `libffi` was
genuinely built and present — just in `sysroot/lib64/`, because its own
`./configure` picked that libdir by its own default, while every other
dependency and every `-L`/`-rpath-link` flag all session had consistently
pointed at `sysroot/lib`. Copied the library and its symlinks into `lib/`,
re-ran the manual test to confirm it actually linked clean before trusting
it, then reconfigured qtbase once more.

**`FEATURE_egl:BOOL=ON`.** The real payoff, after the full chain above.

qtbase's actual `ninja` build then ran to **1710/1710, zero FAILED** —
`QtOpenGL`, `QtWaylandClient`, `QtEglFSDeviceIntegration`,
`QtEglFsKmsGbmSupport`, `Qt6XcbQpaPrivate`, every Wayland
graphics-integration-client plugin, all genuinely building for the first
time this session, not just configuring. Installed cleanly (via `DESTDIR`
into the sysroot — deliberately never touching this build host's real
`/usr`).

**What this actually proves:** a real, cross-compiled Qt6 `qtbase` —
Wayland, EGL, OpenGL, XCB all genuinely wired to a from-source Mesa, itself
built by a self-built `x86_64-smechos-linux-gnu` toolchain, on top of a
sysroot assembled dependency-by-dependency starting from zlib. Every piece
of that chain — zlib, zstd, freetype/expat/fontconfig, libffi/Wayland,
libclc, libdrm, SPIRV-Headers/SPIRV-Tools, elfutils, six X11/DRI libraries,
SPIRV-LLVM-Translator, and finally qtbase itself — had to be real and
correctly installed, not just configured, for this to work. The five
"flags don't persist the way you'd assume" lessons above are the real
engineering residue of this stretch: autotools, meson, and CMake each have
a different narrow window where they'll actually listen to a flag, and
getting that wrong looks identical to the dependency genuinely being
missing.

**What this is not:** the other nine Qt6 modules and KDE Frameworks/Plasma
haven't been attempted yet. That's a deliberate stopping point, not an
oversight — Smech asked to be checked in with before continuing past
qtbase, and this is that check-in.

---

## The gap between "proven in isolation" and "actually shipping" was real

The previous entry ended with qtbase genuinely cross-building in an isolated
workdir — a real, separate sysroot assembled by hand, not the actual
`spk-compile.py` pipeline that will produce the real ISO. That distinction
matters more than it might look like on the page, and this entry is the
story of what happened when the already-proven approach got wired into the
real pipeline for the first time: a different, longer list of problems than
the isolated proof-of-concept ever hit, because a one-off hand-built sysroot
and a repeatable, from-scratch pipeline run are not the same test.

**The wiring itself: `phase_cross_deps`.** The isolated chain (zlib through
dbus, roughly 31 packages) got folded into `spk-compile.py` as one
consolidated phase, writing directly into the real target rootfs instead of
a side workdir. First real test run reported `cross-deps: full chain
installed into target/usr` with zero errors — and I nearly took that at face
value. I didn't, because I'd already been burned once this session by
trusting "no error" over checking the actual artifact, so I went and looked
for `spirv-tools.pc` specifically. It wasn't there. `SPIRV_HEADERS_URL` and
`SPIRV_TOOLS_URL` share the exact same GitHub tag
(`vulkan-sdk-1.3.296.0`), and GitHub names tag-archive downloads after the
tag, not the repo — so the cache, keyed on destination path, silently served
the already-downloaded SPIRV-Headers tarball to the SPIRV-Tools build step.
It "succeeded" by building SPIRV-Headers' own trivial internal test target,
every single time, across four separate test runs, never once building the
real SPIRV-Tools. A second real bug sat right next to it: dbus 1.16.2 has
dropped autotools entirely — its tarball ships only `meson.build`, no
`configure` — and the pipeline was still calling the autotools build path on
it. Both fixed, both re-verified by checking for the actual artifacts this
time (`libSPIRV-Tools.a`, `spirv-as`, `spirv-dis`, real `.pc` files, not just
"the log says success").

**`phase_qt_deps`, rewritten for real cross-compilation.** The version that
shipped before this session used the container's own compiler outright —
genuinely unconverted. I rewrote it to match the host/target split qtbase's
isolated verification had already proven necessary: for each of the ten Qt6
modules, a native host pass first (building that module's own
`moc`/`rcc`/`qmltyperegistrar`/etc. into a shared `host_install` prefix that
accumulates across modules), then a cross pass pointing `QT_HOST_PATH` back
at it. Not yet tested end to end as of this writing — it's queued behind the
chain below, which is where most of this entry's real content is.

**Testing `wayland → wayland-protocols → libinput → mesa` for real, for the
first time.** All four phases already carried real cross-toolchain code —
`CROSS_TOOLCHAIN_BIN` on `PATH`, a shared Meson cross-file — written earlier
in this project's life, but never successfully run end to end, because their
shared dependency (`phase_cross_deps`) was silently broken the whole time.
Once that was fixed, actually running this chain for the first time surfaced
thirteen more real, previously-invisible bugs, in order:

1. **`download()` had no timeout at all.** `socket.getdefaulttimeout()` is
   `None` unless set, so a connection that stalls — not refused, just never
   answered — hangs the call indefinitely, never reaching the retry/backoff
   logic that already existed right below it. Confirmed directly: a URL
   `curl` fetched in under a second hung this function for over five
   minutes, logging nothing. Added a 60-second timeout.
2. **This build host's outbound IPv6 is a genuine routing black hole**, not
   a slow path — confirmed with a raw TCP connect attempt that got no
   response of any kind for as long as I let it run. `curl` succeeds
   instantly because it races IPv4 and IPv6 and uses whichever answers
   first; Python's `socket.create_connection()` just walks the address list
   in order, IPv6 first by default, so four dead addresses each ate a full
   timeout before ever reaching a working one. Fixed with a process-wide
   `socket.getaddrinfo` patch forcing IPv4-only — not scoped to the
   download function, because nothing else in this script has a legitimate
   need for IPv6 either.
3. **A real version mismatch.** `WAYLAND_VER` was pinned to 1.24.0, but
   Wayland's own `meson.build` requires an *external* native
   `wayland-scanner` whose version exactly matches the project's own,
   whenever Meson considers itself a cross build — and the container's
   actual installed `wayland-scanner` is 1.25.0. Bumped the pin to match.
4. **Three phases were missing `PKG_CONFIG_SYSROOT_DIR`.** Every package
   `phase_cross_deps` builds is configured with `--prefix=/usr` — the real
   final path, correct once actually deployed — so any `.pc` file found
   without sysroot-prefixing reports paths that resolve against *this
   build host's* `/usr`, not the target's. `phase_wayland`,
   `phase_wayland_protocols`, and `phase_libinput` all lacked it. The
   clearest symptom: libwayland's own libffi-based closure marshalling
   failed with a bare `ffi.h: No such file or directory`, even though
   libffi genuinely existed in the target sysroot.
5. **Wayland's own `meson.build` wouldn't use the scanner it had just
   built.** Same root cause as #3's version check, different branch: it
   unconditionally requires an external native `wayland-scanner` whenever
   `meson.is_cross_build()` is true, even though its own code two lines up
   already knows (`meson.can_run_host_binaries()`) that a cross-built
   binary runs fine directly on this same-architecture host. I patched the
   one condition that hadn't been given the same exception its neighbor
   already had.
6. **A loose end from earlier this session.** `libffi.pc`'s `Libs:` line
   uses a separate `toolexeclibdir` variable, not the plain `libdir` one —
   and that variable still pointed at the old `lib64` path even after an
   earlier fix had physically moved the library into `lib/`. `pkg-config
   --libs libffi` kept reporting the dead path; I'd fixed where the file
   lived without fixing what the package itself claimed about where it
   lived.
7. **Two real dependencies, missing outright.** `libinput`'s `meson.build`
   hard-requires `mtdev` and `libevdev` — no option to disable either — and
   neither had ever been added to the chain. Added both.
8. **A speed fix, not a correctness one.** `wayland-protocols`' default
   `tests=true` compiles a throwaway test binary for every single protocol
   it ships — over 700 build steps, most of this phase's real wall-clock
   time, to sanity-check headers that the real consumer never uses. Turned
   it off.
9. **PAM headers leaking in from the container.** `libcap`'s own
   `Make.Rules` auto-detects PAM support with a bare shell test against the
   container's unprefixed `/usr/include/security/pam_modules.h` — present,
   since the container has libpam dev headers, but not under the target at
   all. SABI.md already states the actual policy here (PAM modules are
   container-provided, not cross-built); I just made `libcap`'s build
   actually follow it, with `PAM_CAP=no`.
10. **The same "container-side auto-detect, cross-build can't use it"
    pattern, three more times in a row**, inside `util-linux`'s own
    `./configure`: `liblastlog2` defaulting on and hard-requiring `sqlite3`
    (not in the chain at all — `--disable-liblastlog2`); `--with-systemd`
    defaulting to `check` and finding the container's `libsystemd` via a
    bare `pkg-config --exists` text check that never actually tries to
    compile anything — doubly wrong here, since `libsystemd` isn't even
    cross-built yet at this exact point in `phase_systemd`'s own order
    (`--without-systemd`); and `tinfo`/ncurses, same story, for `hexdump`'s
    optional color output (`--without-tinfo`). By the third one I wasn't
    re-diagnosing from scratch — I recognized the shape and went straight
    to checking `configure` for the matching flag.
11. **The one genuinely different bug in this batch.** `systemd`'s own
    `meson setup` explicitly requests `-Dkmod=enabled` — real,
    load-bearing functionality, not an optional extra — and `libkmod`
    wasn't in the chain. Adding it should have been routine. It wasn't:
    kmod's upstream release tarball turned out to be a genuine packaging
    mistake, not a configuration gap on my end. Several of its files —
    every entry in `build-aux/`, plus `m4/gtk-doc.m4` — are symlinks
    pointing at the *original maintainer's own machine*
    (`/usr/share/automake-1.17/...`), baked into the git repository itself
    and carried straight through into what upstream calls a release
    tarball. None of those paths exist on this container. `./configure`
    failed immediately with "cannot find required auxiliary files" for
    exactly that reason. I didn't patch around the symptom — I deleted the
    dangling symlinks, supplied a real two-line `gtk-doc.m4` stub (kmod
    doesn't need real gtk-doc output, just a definition `aclocal` can
    resolve), wrote a one-line no-op `gtkdocize` script onto `PATH` (the
    real tool isn't installed, and isn't needed for anything this build
    actually wants), and let `autoreconf` regenerate genuine auxiliary
    files for this system. Walked every step by hand in a scratch
    directory before writing any of it into the pipeline, the same
    discipline as every other fix in this document.

As of this writing, the chain is mid-run again with all thirteen fixes in
place, testing whether it reaches `systemd` itself and then Wayland and
Mesa for real. I don't know yet whether that run succeeds clean or surfaces
a fourteenth thing — I'd rather say that plainly than imply a result I
haven't actually seen.

**One thing I'm flagging rather than fixing.** `phase_mesa` depends on
`CROSS_LLVM_BUILD` and `CROSS_SPIRV_TRANSLATOR_BUILD` — both of which
currently point at absolute paths under this machine's own home directory,
not anything `spk-compile.py` or its Docker container actually builds. It
works, today, on this one machine, because that's where the isolated
verification work from earlier in this document happened to leave its
output sitting. It will not work from a clean container or in CI. That's a
real pre-ship risk for RC4, not a hypothetical one, and I'm recording it
here rather than letting it stay implicit the way the original "no declared
ABI contract" gap did before SABI/SAPI existed.

**What this entry is not.** `phase_qt_deps`'s rewrite is untested. KDE
Frameworks and Plasma haven't been touched. And the count of real bugs in
this one chain — thirteen, on top of the two in `phase_cross_deps` — says
something I think is worth stating directly rather than letting the number
speak for itself in a way that could read as alarm: every one of them was a
genuine, previously-invisible gap between "the mechanism works" and "the
real pipeline, run from scratch, actually produces it," and every one got
found *because* this session insisted on running the real thing instead of
trusting that code written to look cross-compile-ready actually was. That's
the same discipline as the isolated verification work, applied one level up.

---

## The chain went clean. All of it.

It took a lot longer than "a fourteenth thing." By the time `systemd`
itself finally linked, the running tally this session actually used — the
same one that ended up narrated into two real devlog videos along the way,
more on that below — had climbed to bug #25, and Mesa added six more after
that before the whole thing finished: #31 total, starting from the two in
`phase_cross_deps` at the top of this document. I'm not going to pretend
that number is anything but what it is. Every one of them was real, found
by actually running the thing, not by auditing code for plausibility.

A few worth naming specifically, because they taught me something beyond
"add a flag":

**PAM wasn't optional, and that mattered more than any single bug.**
`systemd` compiling clean exposed that `linux-pam` itself — not a config
file, the actual library — had never been part of this chain at all; the
old, container-matched build picked it up for free, and nobody had ever
had to cross-build it. Every PAM service-file patch this project did
earlier (the `_pam_ensure_line`/`_pam_make_optional` work SABI.md
documents) was built on an assumption that quietly stopped being true the
moment the toolchain pivot started, and nothing failed loudly to say so
until I tried to actually link `libcrypt-util.c`. I cross-built
`linux-pam` and `libxcrypt` from source rather than disabling anything,
because this one genuinely is load-bearing — a desktop nobody can log into
isn't a desktop. The dlopen-optional cases right next to it (`libcrypt`'s
own runtime path, `pcre2`'s journal pattern-matching) got the opposite,
correct treatment: disabled, not built. Telling those two apart on
purpose, case by case, rather than applying one rule to both, is the part
I'd defend if asked.

**Dead code outlives the reason it existed.** Five separate blocks were
still copying `liblz4`/`libkmod`/`libacl`/`libseccomp`/`libarchive` out of
the *container's* own install, written back when that was the only place
those libraries existed. By tonight, three of them were already cross-built
from source earlier in this same session, and two of the features were
flatly disabled — nobody had gone back and removed the now-pointless copy
code after either change landed, so it just sat there until the container
genuinely didn't have one of those packages under the exact path it was
looking for, and the whole phase died on a dependency the build no longer
needed in the first place. Same root lesson surfaced a second way with
`pam_selinux.so`, caught by reading the code rather than by a failure: that
one would have copied a container-glibc-linked file into a from-scratch-
glibc target and only broken at boot, not at compile time. Fixed, but
genuinely unverified until someone boots it — I said so in the code, not
just here.

**Headers aren't libraries, and conflating them cost three separate bugs.**
`phase_mesa` strips `CFLAGS`/`LDFLAGS` entirely, for a real reason: linking
against the *old* multiarch library path mixes two incompatible glibc
ABIs in one binary. But a `-I` flag carries no ABI at all — only linked
`.so`/`.a` files do — and the blanket strip took the include path down
with it for no reason tied to the actual risk. `zlib.h`, then Clang's own
headers, then the `-lz`/`-lzstd`/`-lSPIRV-Tools*` link step itself all
failed from the same overcorrection, fixed the same way each time: put
back exactly what carries no risk (headers, and library paths that are
genuinely this toolchain's own output), leave stripped exactly what does
(the old multiarch `.so` path). Three bugs that look unrelated in a log
are one lesson, read carefully once.

**Verification, not just a log line.** The chain printing its own success
message isn't what I'm calling this done on. `libGL.so.1.2.0`'s `.comment`
section carries `GCC: (crosstool-NG 1.27.0) 14.2.0` — the real cross
toolchain's own identity, not the container's native compiler — and every
artifact this session actually depends on (`libEGL`, `libGL`, `libgbm`,
`libwayland-client`/`-server`, `libinput`, `libsystemd`, `libpam`, all
eleven Mesa gallium/DRI drivers) is present, correctly linked, at the
right SONAMEs. That's the difference this whole document has tried to hold
onto from the start: not "the pipeline reported zero errors," which bug #1
already proved can lie, but "I went and looked."

**The devlogs are real too, and worth mentioning here.** Partway through
tonight the project also became the subject of two YouTube videos —
synthesized narration (Piper TTS, no human voice, no camera) over rendered
terminal cards built from this session's actual logs, not a script written
to sound impressive. The second one's live-check beat used bug #21 in real
time, mid-recording, the same way this document has tried to report things
as they actually happened rather than after the fact. I mention it because
the discipline is the same discipline: show the real log, not a
summary that flatters it.

**What's still actually true, not resolved by any of the above.**
`CROSS_LLVM_BUILD`, `CROSS_SPIRV_TRANSLATOR_BUILD`, and now the
`LLVMSPIRVLib.pc`/header-layout patch I applied directly to that second
workdir are all still hand-set-up, personal-homedir state that nothing in
`spk-compile.py` generates. Today's fix made Mesa build *here*; it did not
make this reproducible for anyone else, and I'm not going to let the
milestone above blur that. `phase_qt_deps`'s rewrite is still completely
untested. KDE Frameworks and Plasma haven't been touched under the new
toolchain at all. `pam_selinux.so`'s softened PAM line has never seen a
real boot. The end-of-October checkpoint this document already owes is
still owed, honestly, against all of that — not just against the part that
went well tonight.

---

## qtbase cross-compiles clean. For real, not hoped.

Two things happened since the last entry, in order.

**Task #72 is actually resolved**, not just acknowledged. `CROSS_LLVM_BUILD`
and `CROSS_SPIRV_TRANSLATOR_BUILD` are now read from
`SMECHOS_LLVM_WORKDIR`/`SMECHOS_SPIRV_TRANSLATOR_WORKDIR` env vars instead
of being flat strings pointing into my own home directory, and
`bootstrap_cross_llvm.py` is a real, checked-in script with the actual
build recipe — extracted directly from the existing workdirs' own
`CMakeCache.txt` files, not reconstructed from memory. `phase_mesa` now
fails loudly with an actionable message if the prerequisite is missing,
instead of a cryptic header error several hundred steps into a build. Said
plainly: the script itself has never been run end to end on a clean
machine. "Wired" isn't "verified," and I'm not going to let the first word
stand in for the second.

**Then `phase_qt_deps` got its first real test, and qtbase came out clean.**
Four real bugs on the way there, each one a genuine new flavor of the same
family this whole project has lived in all night:

- ICU auto-detected via the container, same bug class as the very first
  bug of the session — disabled, because Qt ships a real non-ICU
  collation fallback and cross-building ICU itself wasn't worth the time.
- `pcre2.h` missing, same surface symptom as a systemd bug already fixed
  — except this one wasn't optional. `QRegularExpression` *is* pcre2,
  with no fallback engine, used everywhere in Qt/KDE. Cross-built, not
  disabled, a different answer to what looked like the same question.
- Vulkan loader/headers missing — and finding that led straight back to
  bug #1's exact root cause, discovered independently a second time
  tonight: `Vulkan-Headers` and `Vulkan-Loader` are different Khronos
  repos that happen to tag the same version string, so my own download
  cache silently served the wrong tarball to the wrong build, and
  `ninja: no work to do` was the only clue. Same mistake, same project,
  same night, caught the same way — by checking, not assuming.
- `png.h` missing, fixed by forcing Qt's own already-present bundled
  `3rdparty/libpng` instead of cross-building anything at all — the
  cheapest of the four, once I actually looked for it instead of
  reaching straight for `build_autotools`.

qtbase finished, installed, and its own `FEATURE_xcb=ON` self-check passed.
qtshadertools followed it clean on the first attempt, no new bugs. The
real significance isn't "two modules of ten" — it's that the host+cross
`QT_HOST_PATH` pattern this whole rewrite was designed around, the thing I
flagged as completely untested at the end of the last entry, just got
proven on the hardest, most foundational case there is. Everything else
qtdeclarative through qtpositioning builds on exactly the same mechanism.
qtdeclarative (module 3, the QML engine) is running now. I don't know yet
what it'll find.

**Still true, unchanged by any of this:** modules 3 through 10 are
unproven. KDE Frameworks and Plasma haven't touched the new toolchain at
all. `bootstrap_cross_llvm.py` is real but unexecuted. The end-of-October
checkpoint is still owed.

---

## The gap I won't pretend to have witnessed, and the result that proves it happened

The last entry ended with qtbase and qtshadertools clean, modules 3-10
unproven, and KDE Frameworks/Plasma untouched. Between then and now,
the remaining Qt6 modules, all ~140 KDE Frameworks 6.31.0 + Plasma
6.8.0 packages, and the rest of the pipeline (PackageKit, Discover,
Calamares, Firefox, the live initramfs) got cross-compiled to
completion — on two separate machines, independently. I don't have
first-hand, bug-by-bug transcript detail for that stretch the way every
earlier entry in this document does, and I'm not going to invent a
plausible-sounding bug list to fill that gap retroactively; that would
violate the one rule this document has kept since the start. What I can
state honestly is the result, because I verified it directly myself,
today: both a local-laptop cross-compile (podman, this machine's own
toolchain) and an independent run on a rented Hetzner CCX33 box reached
`BUILD COMPLETE: smechos-plasma-live` — real KF6 6.31.0 / Plasma 6.8.0
packages, not a claim read off a log line I didn't check further.

## The last stretch I did see directly, end to end

**Four real, separately-diagnosed packaging bugs, same family as
everything above — a dependency claims to be found and isn't actually
usable by the cross build.** PackageKit's meson configure failed on
`gmodule-2.0` (glib's own cross-build had only ever emitted the
`-no-export` variant; synthesized the missing `.pc` from it, restoring
`--export-dynamic` so GModule-loaded plugin symbols stay visible) and
on `sqlite3` (the `.so` had made it into the target rootfs from an
earlier phase, the header and `.pc` never had — same shape as the
libcurl/libyaml gaps from earlier in this project). A third,
`bash-completion`, wasn't missing by accident — nothing in this
profile ships a bash shell to consume completion scripts, so I
disabled the meson option instead of adding a dependency for a feature
that can't do anything here. Discover's own CMakeLists then failed on
`org.kde.kitemmodels` as a required QML module — not because the fix
was wrong, but because it only lived in `phase_kde()`, which is
skipped entirely on a resumed build once KDE's own phase-level stamp
is marked done. The real fix wasn't patching the symptom again; it was
noticing the fix needed its own copy in `phase_plasma_discover()`
too, because that phase can start cold in a brand-new container with
no memory of what an earlier phase already did for it.

**A bug I introduced myself and had to un-introduce.** AppStream's
generated `AppStreamQtConfig.cmake` computes its own install prefix
with one `../` too many for this profile's plain (non-multiarch)
layout, breaking every Discover submodule that imports `AppStreamQt`.
My first fix patched the generated file and stamped it done-once. That
was wrong, and it broke the exact same way again on the very next
container restart — because AppStream's own build has no stamp of its
own and regenerates the broken file fresh every single run. A Monitor
notification showing the identical error recurring on a machine I'd
already "fixed" is what caught it. The correct fix is unconditional,
not stamped, same shape as the `/usr/qml` symlink fix next to it. I'm
recording my own mistake here rather than smoothing it into "fixed AppStream"
because the document's whole point is that the first attempt at a fix
isn't automatically the right one, and checking that isn't optional.

**Calamares needed libparted's header, not just its library** — same
copy-fix pattern as every other restrictive-`PKG_CONFIG_LIBDIR` gap
this project has hit, confirmed by reading `FindLIBPARTED.cmake`
directly rather than guessing why `find_path` was succeeding at
configure time while the actual compile still failed.

**The two machines diverged in ways that had nothing to do with KDE at
all, and that was the more interesting part.** Local and CCX33 are not
the same machine shape, and three real bugs only showed up on local,
never on CCX33, for reasons specific to each:

- **Wrong host mount paths.** I reused CCX33's exact `podman run`
  mount flags on local verbatim — `-v /root/x-tools:/root/x-tools` —
  without checking that local keeps the same toolchain under
  `/home/smech/x-tools` on the host side, not `/root/x-tools`. Container
  started, then immediately failed on a path that only existed on the
  machine I copied the command *from*.
- **Fedora's SELinux MCS categories, invisible on Ubuntu.** Files
  written by `shutil.copy2()` inside one container instance inherit
  that instance's private MCS category on disk. A *later*, separate
  container instance — a new category — gets `Permission denied`
  reading those same files, even running as root, because SELinux
  enforces this independently of DAC permissions. CCX33 has no SELinux
  at all, so this bug physically cannot exist there; it's a genuine
  local-only failure mode, confirmed with `ls -Z` and `pkg-config
  --debug` showing a file silently refused mid-scan. Fixed by clearing
  the stray category on the affected files and adding
  `--security-opt label=disable` to every local `podman run` going
  forward.
- **The one I'd call the real find of this stretch: `CMakeCache.txt`
  doesn't forget.** yaml-cpp's cross-configure failed with "`gcc` is
  not a full path to an existing compiler tool" — on local only — even
  though I'd directly confirmed the toolchain file being passed on that
  exact invocation was completely correct. The actual cause was a
  *separate* file, yaml-cpp's own persistent `CMakeCache.txt`, caching
  `CMAKE_CXX_COMPILER` and everything CMake auto-derives from it from
  whenever that build directory was first configured — on local, that
  was an earlier bare-host run, long before this session containerized
  anything. CMake's incremental reconfigure trusts that cache and never
  re-probes it, no matter how correct the new toolchain file is. A
  broad scan (`grep -rl "/home/smech/x-tools" --include=CMakeCache.txt`)
  turned up roughly 150 affected build directories across nearly the
  entire KDE/Qt6 tree on local — CCX33 never had this, because it was
  provisioned fresh for containerized builds from day one and never ran
  bare-host. Rather than nuking 150 directories by hand (and losing
  cached state in ones that weren't actually poisoned), I fixed the
  real mechanism: `cmake_install()` now checks whether its cached
  compiler path actually exists inside the current container before
  trusting the cache, and wipes the build directory for a clean
  reconfigure only when it doesn't. That's a generic hardening to the
  build function everything in this pipeline already calls, not a
  one-off patch — the same bug can't recur the same way again, on
  either machine, regardless of what caused the cache to go stale this
  time.

**Both builds reached `BUILD COMPLETE` the same day — and I'm not
going to pretend the package counts match, because they don't.** Local
produced 284 `.spkg` packages (16 manifests skipped); CCX33 produced
291 (6 skipped). The skip-count difference alone doesn't fully account
for the 7-package gap, and I haven't root-caused that discrepancy yet.
I'm stating that plainly rather than rounding it off to "both builds
succeeded" and leaving the mismatch for someone else to discover later.

**CCX33's packages got pulled, and the box got torn down — correctly,
for once, without me needing the token myself.** All 291 `.spkg` files
copied off the container's own filesystem (`podman cp`, since the
output directory was never actually volume-mounted to the host — a gap
I'd call a near-miss, not a bug, since the container was still sitting
there, exited but not removed, when I noticed) and `rsync`'d down to
this machine before the server was deleted. I don't hold a Hetzner API
token in this environment, so the actual `hcloud server delete` was run
by Smech, with a token pasted directly into chat — I used it once, as
an environment variable, never wrote it to disk or a persisted
`hcloud` context, and said plainly that it should be rotated given
where it had been typed.

## Today: the first RC4 internal ISO production, and a mistake I caught in time

Both package sets got turned into real bootable live ISOs —
`phase_iso_live_smechos`, squashfs plus a from-source `grub-mkrescue`,
not the container's distro-packaged one. Local's rootfs was already
sitting on disk, intact; CCX33's had to be reconstructed first, since
only the repackaged `.spkg` files survived the server's deletion, not
the original build root. Extracting all 291 packages' `data.tar.xz`
payloads into a fresh directory rebuilt an equivalent rootfs — boot
files and all (`vmlinuz`, `live-initrd.img`, and CCX33's own
from-source `grub-mkrescue`, all present and correct after
reconstruction).

I made a real mistake here and I'm recording it rather than skipping
past it. I started both ISO builds at nearly the same time, and
`phase_iso_live_smechos` derives its squashfs output path from
`dirname(target)` — which was `/mnt` for *both* builds, since I hadn't
noticed they'd collapse to the same parent directory despite pointing
at two entirely different rootfs trees. Both containers started
writing `mksquashfs` output to the exact same file concurrently. I
caught it fast — within seconds, from the second container's own
startup log — and killed it, but not fast enough: local's in-progress
squashfs still came out corrupted (10.7MB instead of several gigabytes,
no valid superblock at all; `unsquashfs -l` confirmed it outright).
The source rootfs itself was never touched, only the output file, so
the fix was a clean rebuild, not data loss — but I don't think "caught
it quickly" is the same claim as "it didn't happen," and I'm not going
to write this up as if the first attempt simply worked. Rebuilt local
cleanly, strictly sequential this time, verified the new squashfs with
`unsquashfs -l` (146,727 real files, not just a log line saying so)
before trusting it, then moved CCX33's reconstructed rootfs under its
own separate parent directory so the two builds' output paths
genuinely can't collide again, by construction, not by me remembering
to stagger them next time.

**Final numbers, both verified, not just logged:** `smechos-rc4-plasma68-LOCAL.iso`
(2.4GB, SHA-256 `0887cf7e...`, 146,727 files in its squashfs) and
`smechos-rc4-plasma68-CCX33.iso` (2.1GB, SHA-256 `58ce0e5e...`,
112,557 files). Both at `/mnt/smechos-iso-tagged/`. One more
discrepancy I'm not going to paper over: CCX33 produced *more* `.spkg`
packages than local (291 vs 284) but its squashfs has *fewer* files
(112,557 vs 146,727) — the opposite direction from what the package
counts alone would predict. I haven't root-caused this either. Between
this and the 284-vs-291 gap above, there are now two real, unexplained
numeric discrepancies between the two machines' output, and I'd rather
list both plainly than let either one get quietly lost.

## What's still actually true, not resolved by any of the above

Both ISOs are *produced*, not *tested*. Neither has been booted. The
whole stated goal for this stretch — confirming the live system
actually reaches a working KDE Plasma session, not just the Calamares
welcome screen — is explicitly deferred, by request, not forgotten.
The 284-vs-291 package-count discrepancy is unexplained. The reason
local's rootfs had `CMakeCache.txt` poisoning at all and CCX33 didn't
is now understood, but I haven't gone back and checked whether any of
the ~150 originally-flagged directories hide a second, different kind
of staleness the same scan wouldn't have caught. And `spk` itself —
the package manager these `.spkg` files are built for — picked up a
real license and a DCO requirement today for reasons that trace back
to a completely different thread (a Debian mailing-list argument about
AI-generated code provenance), not to anything in this build. Worth
naming as a reminder that this project's actual risk surface isn't
only the cross-compile pipeline.

---

## The first boot that reached a real KDE session (2026-10-24)

The last section ended on "produced, not tested." This one is the test.
Short version first: the live ISO now boots, in QEMU, to a working KDE
Plasma 6.8 desktop — plasma-welcome opens, the panel shows a launcher,
System Settings, Discover and Firefox, plasmashell stays up. I have the
screenshots. Everything below is how it got there, including the parts I
got wrong.

**None of it was a missing package.** The cross-compile pipeline had already
built every piece. What was wrong was integration, and every bug showed up
one at a time, only at runtime, each hiding the next:

- D-Bus first failed on a stale `libdbus` shadowing the cross-built one. Fixing
  that exposed the real problem: dbus had been configured `-Dsystemd=disabled`,
  so `dbus-daemon` refused the `--systemd-activation` flag in its own unit.
  It needed a second build pass after systemd, once libsystemd existed.
- Login then failed in PAM (a stale `system-auth` naming a module the image
  never shipped, then `-session required pam_selinux.so` lines — the `-` only
  silences the log message, it doesn't make a missing required module
  harmless). My earlier "soften pam_selinux" patch had a regex anchored on
  `^session`, so it never matched the real `-session` lines. Nobody would have
  noticed without booting it.
- About a thousand files were owned by the build user's uid, which made
  `systemd-tmpfiles` refuse to create `/var/lib/plasmalogin`.
- Then a long run of one bug class: host-copied libraries in the multiarch
  directory shadowing newer cross-built ones (libinput, pcre2, libwayland,
  libgbm), because `ld.so.conf` lists that directory first. I only found the
  full set by writing a script that walks the Plasma dependency closure and
  checks every undefined symbol and symbol version against what actually
  resolves, instead of fixing whichever error the last boot printed.
- The one that cost the most time: plasmashell crashed with a null
  dereference, and the only clue was `Native interface revision mismatch
  (requested 1 / available 2) for interface QWaylandApplication`. 85 KF6
  libraries had been built on Oct 17, against the previous Qt; Qt 6.11.2 landed
  on Oct 18. Rebuilding the 71 framework packages that predated it took about
  two hours forty-five minutes. That was the right fix and also not a
  small one.

**Mistakes I made this stretch, recorded rather than skipped:**

- I told Smech the ISO was "built at 14:02" when the log and the file
  contents showed two different times (about 12:35 for the build, 14:02 for
  a later repack). Same conclusion, wrong detail.
- I first "fixed" the stale libraries with symlinks. `ldconfig`, which the ISO
  phase runs, re-pointed them at the highest version in that directory and
  silently undid it. I only learned that by testing in the guest. The fix has
  to put the real file in the multiarch directory.
- I swapped in the cross-built `libgbm` to fix "no render device," which
  produced a worse crash, because it left two Mesa versions in one process.
  The consistent answer was the host's full Mesa set plus the one backend file
  that had never been copied.
- I passed a `device` argument to QEMU's touch input, which crashed QEMU and
  threw away several minutes of guest-only fixes. After that I stopped
  patching only inside the guest and wrote each fix into the script and the
  live root first.
- A safety check blocked one of my commands because it contained an `rm`. I
  did not try to route around it by splitting the command; I replaced the
  four symlinks with a plain `ln -sfn` and said so.

**What this does not show.** A passing boot of a VM is one result, not a
release:

- The fixes were applied to a root that already existed. I have not rebuilt
  from an empty directory to confirm a fresh build reproduces them. Until
  that happens, "the script contains the fix" is a claim I have only
  partially checked.
- Calamares starts but cannot install: it was built without Python, so seven
  core modules (`mount`, `unpackfs`, `fstab`, `localecfg`, `networkcfg`,
  `grubcfg`, `bootloader`) don't exist. This is the one place the screenshots
  would mislead if shown without context.
- Wi-Fi did not work: no NetworkManager, no `wpa_supplicant`, no Wi-Fi
  drivers enabled in the kernel. I have since added all three; the kernel
  rebuild was still running when I wrote this, and none of it is tested.
- I could not drive the desktop with a touchscreen. The virtual device reached
  kwin but only produced hover, which I believe is libinput classing it as a
  touchpad; I navigated with a USB tablet pointer instead. I have not verified
  a real touchscreen.
- All of the script changes are uncommitted.

The honest summary is that the biggest unknown in this document — whether
RC4's build would produce a system that actually runs — now has a real
answer, and the answer is yes, with a list of things still left to do.

---

*Next update: once Calamares or SmechInstall can complete an install, Wi-Fi
has been tested at least in a VM, and a build from an empty directory has
been run against these fixes — whichever happens and however it turns out,
reported the same way as everything above.*
