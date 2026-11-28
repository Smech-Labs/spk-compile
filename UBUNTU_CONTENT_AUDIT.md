# Ubuntu content audit: what spk-compile.py copies from the build container

Static read of `spk-compile.py` at `ff073af` (v2.2.39), 2026-11-14. **No build
root exists on this machine**, so nothing here was checked against a real
image. Figures marked *(project docs)* come from `STATUS.md` and commit
messages, and were not re-measured.

## Bottom line

- **Compiler:** every compiling phase uses the RC4 cross toolchain.
  `build_env_glibc()` has no host-gcc fallback.
- **Executables and libraries:** the build first fills the image with the
  Ubuntu 24.04 container's libraries. The `container-fallback` and
  `replace-shadowed-libs` phases then swap in cross builds and move unused
  copies out (to a backup folder; nothing is deleted). Last measured result
  *(project docs, commit 8bbd0cc, 2026-11-06)*: **3637 of 3644 ELF files
  cross-built (99.81%)**. The other 7 are ICU data, `crti.o`/`crtn.o` and
  GRUB images, now covered by the provenance ledger.
- **Data, config and headers:** these are **still Ubuntu's**. None of it is
  executable, so the ELF figure doesn't count it. See section A below.
- The "100% cross-compiled" figure only holds if the cleanup phases ran. Any
  root built without `container-fallback` (for example with
  `SMECHOS_CONTAINER_FALLBACK_PRUNE=report`) still ships the bulk Ubuntu
  libraries.

## Phase order that matters

`userland-glibc` (calls `_bootstrap_glibc_runtime`, the bulk copy) > … >
`final-cross-deps` > `kde` > `plasma-configure` > … > `xwayland-deps` > … >
`container-fallback` > `replace-shadowed-libs` > `debake` > `bundle` > `bundle-spkg`

Most host copies are *skip-if-present*. Whether Ubuntu's copy or the
from-source one wins depends on which phase runs first.

## Fixed since the first version of this audit (2026-11-14, not committed yet)

- **Fonts:** `_bootstrap_glibc_runtime` no longer copies the container's
  `/usr/share/fonts`. `_install_dejavu_fonts()` installs the upstream DejaVu
  2.37 release (SHA-256 pinned), with all 22 faces and the `57-dejavu-*.conf`
  rules. On a long-lived root, the old Ubuntu copies in
  `truetype/dejavu` are moved to `spk-compile-sources/container-data-moved/`.
  Any other font that's still a container copy is reported, not moved.
- **Keyboard layouts:** *correction:* the first version said these were
  always Ubuntu's. They aren't. Since 2026-11-01, `rest-cross-deps` builds
  xkeyboard-config 2.43 from source before `kde`, so the copies in
  `phase_kde` and `phase_xwayland_deps` were skipped on every fresh root.
  Those two silent fallbacks are now `_require_xkeyboard_config()`, which
  fails loudly instead of copying Ubuntu's data.

## A. Ubuntu content that still ships in the image

| What | Where in the script | Notes |
|---|---|---|
| `/etc/fonts` config tree | `_bootstrap_glibc_runtime` | fontconfig 2.15.0 is cross-built later and overwrites `fonts.conf`, but Ubuntu's other `conf.d` entries stay. |
| `/etc/nsswitch.conf` | `_bootstrap_glibc_runtime` | Ubuntu's file. Small, but it's Ubuntu config. |
| `/etc/security/*` | `phase_systemd` | Fills gaps file by file. Any file linux-pam didn't install comes from Ubuntu. |
| GSettings schemas `/usr/share/glib-2.0/schemas` | `phase_kde` | Only if the dir is missing. Glib 2.80.5 is cross-built earlier, so this usually adds nothing, but a missing dir pulls in Ubuntu's whole set. |
| Headers: boost, `va/`, `X11/SM`, `X11/ICE` | `phase_kde`, `phase_mesa`, `phase_qt_deps` | Build-time only, but `bundle-spkg` packages every unowned path as `smechos-base-files`, so they probably ship. `va/` is a no-op once libva is cross-built. |
| Native `appstream.pc` | `phase_plasma_discover` | Build-time lookup for AppStream's own build. Likely shipped via `smechos-base-files`. |

*Correction:* `cups/` and `parted/` headers and `libparted*.pc` were listed
here before. libcups and libparted are cross-built in `final-cross-deps`.
That phase runs before `calamares`, so the parted copy is skipped. qt-deps
copies the Ubuntu cups headers first, and the libcups install later
overwrites the same files.

## B. Ubuntu binaries copied in, then replaced (verify on a real root)

| What | Copied by | Replaced by |
|---|---|---|
| Container `/usr/lib/x86_64-linux-gnu` (minus a deny list) | `_bootstrap_glibc_runtime` (~9824) | `replace-shadowed-libs` (cross build with the same SONAME) and `container-fallback` (moves unreferenced copies). *(project docs)* 60 were still needed on 2026-11-02; curl/nettle/hogweed were replaced on 2026-11-06. |
| `kmod` + modprobe/insmod symlinks | `_bootstrap_glibc_runtime` (~9912) | kmod 34 from source (`KMOD_VER`) |
| `dbus-daemon`, `dbus-send`, `dbus-uuidgen`, `dbus-run-session`, `libdbus-1`, dbus units and `system.conf`/`session.conf` | `_bootstrap_glibc_runtime` (~9960–10190) | dbus 1.16.2 from source in `dbus-systemd` |
| Base PAM modules (`pam_unix` etc.) | `phase_systemd` (~11476) | Cross-built linux-pam. The host copy only fills missing names. |
| `xrdb` | `phase_plasma_configure` (~8148) | `final-cross-deps` runs first, so the host copy is skipped |
| `libQt6UiTools.so` | `phase_qt6uitools` (removed 2026-11-19) | Cross-built by qttools in `qt-deps`; the phase now fails instead of copying |
| `glib-compile-*`, `glib-mkenums`, `gdbus-codegen` | `phase_gtk3`, `phase_networkmanager`, `phase_plasma_discover` | gtk3/NM remove theirs after the build. Discover's are moved out by `_move_build_only_host_tools` only if a cross twin exists. |
| Chrome in `/opt/google` | none (old leftover) | Moved out by `container-fallback` |

## C. Not Ubuntu copies, but worth knowing

- `phase_kde` (~7020) writes the cross-built qca-qt6 **into the container's
  own `/usr`**, as a CMake workaround. This doesn't affect the image, but it
  changes the build container's state.
- The image deliberately mirrors Debian/Ubuntu ABI: the `x86_64-linux-gnu`
  multiarch dir, matching SONAMEs (libbz2, libjpeg.so.8, ICU 74, libstemmer
  `.0d`) and versioned ncurses symbols. That's compatibility, not copying.
- `SMECH_FIREFOX_BINARY=1` switches Firefox to Mozilla's prebuilt tarball.
  The default builds it from source.
- `_grub_mkrescue` falls back to the container's `grub-mkrescue` (Ubuntu
  GRUB in the ISO's bootloader) if the from-source one is missing. It only
  logs a warning.

## Suggested next steps

1. ~~Build xkeyboard-config and fonts-dejavu from upstream tarballs.~~ Done
   (see "Fixed" above). xkeyboard-config was already built from source.
2. Write `/etc/nsswitch.conf` and the needed `/etc/security` files from the
   script, instead of copying them.
3. Turn the "skip if present" host copies in section B into `err()` once the
   cross build is guaranteed to run first, so a phase-order regression fails
   loudly instead of shipping Ubuntu binaries.
4. Make `_grub_mkrescue`'s fallback an error, not a warning.
5. Extend `cross-inventory.py` to flag non-ELF files whose bytes match the
   container (sha256 against `dpkg -L` + the files on disk). That would turn
   section A into a measured list.
6. On the next real build: run `cross-inventory.py` after `bundle-spkg` and
   record the figure in `STATUS.md`.
