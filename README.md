# SmechOS RC4 build system

This repository is the public RC4 source snapshot for SmechOS, an independent Linux distribution from Smech Labs. For the published Founder Name Day Edition (FNDE) ISO and its known limitations, see the [RC4 release record][release]. Founder Patch Edition (FPE) validation can use newer phase registries; its results are not a claim about what shipped in FNDE.

## Before building

Use the builder image for the source revision you are testing, the matching [SmechOS cross-toolchain][toolchain] (`x86_64-smechos-linux-gnu`), and enough persistent storage for source archives, separate host and target build trees, the rootfs, both package repositories, and ISO staging. Record the source revision or script digest, builder image ID, toolchain version, and selected KDE versions. RC4 is on Plasma 6.8.x; do not mix Frameworks or Plasma versions in a resumed rootfs. Use a fresh target and stamp directory when switching checkouts, profiles, or incompatible inputs.

The builder needs native tools such as Python, CMake, Ninja, Meson, and the Qt host generators. Firefox also needs a coherent host Rust/Cargo pair and native tools including Node.js, NASM, and cbindgen. These are build tools, not a source of runtime files. Build target dependencies from source and resolve them in the target staging tree; if a target library is already present, correct the discovery path instead of copying a library from the builder. The RC4 `container-fallback` phase audits or prunes existing copies; its name is not evidence that the final filesystem is free of them.

## 1. Build the rootfs and packages

From the source directory in the configured builder environment:

```sh
python3 spk-compile.py --help
python3 spk-compile.py --list smechos-plasma-live
python3 spk-compile.py smechos-plasma-live --target /mnt/smechos_build_root
```

This public checkout supports `python3 spk-compile.py --preflight`; its `./build.sh` wrapper runs it automatically. Some RC4 validation checkouts do not expose the flag. In those checkouts invoke the normal build directly and follow that checkout’s `--help`. `--list PROFILE` only prints the registry; it does not build anything. To run one phase against an existing, compatible rootfs:

```sh
python3 spk-compile.py smechos-plasma-live --target /mnt/smechos_build_root --phase kde
```

`--phase` does not build prerequisites; the full profile processes phases in registry order and skips completed stamps. Some checkouts also track individual KDE packages. Keep the stamp directory with the corresponding rootfs, source cache, and build workspace. Do not treat a stamp as proof that a package or installed binary still exists.

| Default path | Purpose |
| --- | --- |
| `/mnt/smechos_build_root` | Target filesystem and staged files used by the ISO builder |
| `/mnt/smechos_build_tmp` | Build and staging workspace, including native generators and target objects |
| `/mnt/spk-compile-sources` | Source archive cache, phase stamps under `.stamps/`, and component filelists under `.spkg-manifests/` |
| `/mnt/smechos-packages` | Legacy `.tar.xz` bundle output, not the `.spkg` repository |
| `/mnt/smechos-packages-spkg` | Runtime `.spkg` files and package indexes |
| `/mnt/smechos-packages-spkg-dev` | Separate `-dev` packages and indexes; not the runtime live package set |

Bind-mount the output directories as well as the workspace and rootfs when using an ephemeral container. Otherwise a command can pass and its output vanish when the container exits. In this checkout, `bundle-spkg` writes a plain outer tar containing `control.tar.xz` and `data.tar.xz`. Verify the container layout against the SPK reader for the exact checkout; do not infer it from the `.spkg` suffix alone.

## 2. Generate the ISO separately

Only after the full rootfs build and `.spkg` bundle succeed, invoke the script again against the same target:

```sh
python3 spk-compile.py smechos-plasma-live --target /mnt/smechos_build_root --iso live
```

`--iso live` does not build missing rootfs phases. With the default target, the ISO is `/mnt/smechos-iso-output/smechos-plasma-live.iso`; bind-mount that output directory too. The builder derives it as `smechos-iso-output` alongside the target directory. `live-initramfs` is a rootfs phase and is not ISO generation.

## 3. Retrieve and test both outputs

1. Collect the runtime `.spkg` files and indexes, any separate development repository included in the test scope, and the ISO from the same run. Produce a SHA-256 manifest and verify it after transfer. Keep the build log and source/toolchain identifiers with the artifacts. Do not tear down the worker before retrieval and verification.
2. Verify package index pins against package bytes, then test the packages using the matching SPK in a disposable root. Check ownership and file provenance separately from whether the build passed.
3. Boot the ISO with UEFI/OVMF, verify the live desktop, and install to a disposable disk. Boot from that disk without the ISO. Check login, installed `sudo`, networking and IWD, package operations, locale, portals, power, and audio where claimed. A successful build or an ISO file on disk does not prove any of these checks passed.
4. For a release, repeat relevant checks on physical hardware and verify the release signature separately from local checksums. Report what was built, what was retrieved, and what was boot-tested as separate results.

## Complete phase registry

These tables follow the exact order of this public checkout. A listed phase is not proof that its output shipped or passed on a particular machine.

### `smechos-plasma-live` (59 phases)

| # | Phase | Purpose |
| ---: | --- | --- |
| 1 | `userland-glibc` | Bootstrap GNU userland against glibc (cross) |
| 2 | `etc` | Write /etc skeleton |
| 3 | `cmake-bootstrap` | Bootstrap CMake 3.31.6 |
| 4 | `cross-deps` | Cross-build Mesa/Qt6 dependency chain (zlib..dbus) -- systemd needs zstd/kmod/pam/xkbcommon from it too |
| 5 | `base-libs` | Cross-build former container-harvest libraries (lz4, brotli, graphite2) |
| 6 | `systemd` | Cross-build systemd (with libcap and util-linux) |
| 7 | `dbus-systemd` | Rebuild dbus with systemd support |
| 8 | `glib` | Cross-build glib 2.80.5 |
| 9 | `glib-tools` | Cross-build glib 2.80.5 build tools (gdbus-codegen, glib-compile-*, ...) |
| 10 | `netlibs` | Cross-build libnl3 and libndp |
| 11 | `gnutls` | Cross-build the gnutls chain |
| 12 | `iwd` | Cross-build ncurses, readline, ell, iwd and iw |
| 13 | `tui` | Cross-build slang, popt and newt |
| 14 | `networkmanager` | Cross-build NetworkManager with the IWD backend |
| 15 | `polkit` | Cross-build duktape + polkit |
| 16 | `rust` | Cross-build rustc + cargo + std for the SmechOS triple |
| 17 | `libsolv` | Cross-build libsolv (dependency solver for spk) |
| 18 | `spk` | Build spk from source for the SmechOS triple |
| 19 | `alsa` | Cross-build alsa-lib |
| 20 | `xsm` | Cross-build libICE and libSM |
| 21 | `wayland` | Build wayland 1.26.0 |
| 22 | `wayland-protocols` | Build wayland-protocols 1.49 |
| 23 | `libglvnd` | Cross-build libglvnd (GL/EGL/GLX dispatch) |
| 24 | `image-cross-deps` | Cross-build libjpeg-turbo, libpng, libtiff |
| 25 | `gtk3` | Cross-build GTK3 stack (cairo, pango, gtk3) |
| 26 | `systemd-config` | Configure baseline systemd state |
| 27 | `locale` | Generate en_US.UTF-8 locale |
| 28 | `grub` | Compile GRUB 2.12 EFI + BIOS |
| 29 | `libinput` | Build libinput 1.28.0 |
| 30 | `desktop-cross-deps` | Cross-build openssl, bzip2, hunspell, libical, libsecret, libva, zxing-cpp |
| 31 | `media-cross-deps` | Cross-build libvpx, ffmpeg 6.1, FreeRDP 3 (server) |
| 32 | `icu` | Cross-build ICU 74.2 |
| 33 | `cross-llvm` | Cross-build LLVM/Clang 20.1.2 + SPIRV-LLVM-Translator (hours, one time; no-op when present) |
| 34 | `mesa` | Compile Mesa stack |
| 35 | `final-cross-deps` | Cross-build libXt, libXmu, xrdb, libcups (libcups only), libparted |
| 36 | `qt-deps` | Compile Qt6 modules |
| 37 | `kwin-cross-deps` | Cross-build lcms2, libxcvt, libXtst, libxkbfile, libgudev, libwacom |
| 38 | `extra-cross-deps` | Cross-build libxslt, XScrnSaver, qrencode, lmdb, libarchive, ModemManager, pipewire, opencv |
| 39 | `rest-cross-deps` | Cross-build gcrypt, canberra, pulse, pcap, sensors, tesseract, plymouth, dmtx, yaml, stemmer, sqlite, curl |
| 40 | `flatpak-fwupd-cross-deps` | Cross-build ostree, flatpak, fwupd (+ xz, fuse3, json-glib, gpgme, libxmlb, AppStream, libusb, libjcat) |
| 41 | `kde` | Compile KDE Frameworks + Plasma |
| 42 | `plasma-configure` | Configure display manager (PLM, fallback SDDM) |
| 43 | `plymouth-splash` | Install the SmechOS Plymouth boot splash |
| 44 | `kwin-deps` | Check KWin runtime libs are cross-built |
| 45 | `xwayland-deps` | Cross-build Xwayland + xkbcomp (+ xkb data) |
| 46 | `qt6uitools` | Check Qt6UiTools is cross-built |
| 47 | `kernel` | Compile Linux 6.12.16 |
| 48 | `firmware` | Bundle full linux-firmware tree |
| 49 | `patch-metadata` | Patch metadata for SmechOS branding |
| 50 | `discover` | Compile Plasma Discover + PackageKit |
| 51 | `python` | Cross-build CPython 3.12.12 (Calamares job modules) |
| 52 | `calamares` | Build Calamares graphical installer |
| 53 | `firefox` | Build Firefox from source (cross-compiled) |
| 54 | `live-initramfs` | Build busybox live initramfs |
| 55 | `container-fallback` | Audit/prune unused build-container library copies |
| 56 | `replace-shadowed-libs` | Let cross-built libs replace same-SONAME container copies |
| 57 | `debake` | Remove the build path baked into runtime files |
| 58 | `bundle` | Bundle output into spk-installable .tar.xz packages |
| 59 | `bundle-spkg` | Emit per-component .spkg packages from recorded manifests |

### `smechos-rc4-minimal` (11 phases)

Headless RC4 rootfs for boot tests; no ISO action is registered.

| # | Phase | Purpose |
| ---: | --- | --- |
| 1 | `userland-glibc` | Bootstrap GNU userland against glibc (cross) |
| 2 | `etc` | Write /etc skeleton |
| 3 | `cmake-bootstrap` | Bootstrap CMake 3.31.6 |
| 4 | `cross-deps` | Cross-build Mesa/Qt6 dependency chain (zlib..dbus) -- systemd needs zstd from it |
| 5 | `base-libs` | Cross-build former container-harvest libraries (lz4, brotli, graphite2) |
| 6 | `systemd` | Cross-build systemd (with libcap and util-linux) |
| 7 | `systemd-config` | Configure baseline systemd state |
| 8 | `locale` | Generate en_US.UTF-8 locale |
| 9 | `grub` | Compile GRUB 2.12 EFI + BIOS |
| 10 | `kernel` | Compile Linux 6.12.16 |
| 11 | `patch-metadata` | Patch metadata for SmechOS branding |

### `smechvisor` (7 phases)

Separate product. Its `--iso install` and `--iso shim` actions are not SmechOS RC4 phases.

| # | Phase | Purpose |
| ---: | --- | --- |
| 1 | `userland-glibc` | Bootstrap GNU userland against glibc (cross) |
| 2 | `etc` | Write /etc skeleton |
| 3 | `openrc` | Deploy OpenRC |
| 4 | `inittab` | Write inittab |
| 5 | `kernel` | Compile Linux 6.12.16 |
| 6 | `grub` | Compile GRUB 2.12 EFI + BIOS |
| 7 | `smechvisord` | Install smechvisord + OpenRC service |

## Rebuild one KDE component

[`build-one.sh`](build-one.sh) uses the matching build root and Qt host tools from a previous build; an extracted ISO is not a development sysroot. Pass the correct release for the component and its upstream track: the default is Plasma, `--kf6` selects Frameworks, and `--gear` selects KDE Gear. Confirm the checkout’s full CLI with `python3 spk-compile.py --help`.

## Further reading

- [RC4 cross-compilation guide](RC4_CROSS_COMPILE_GUIDE.md), [host independence](HOST_AGNOSTIC.md), and [cross-compile inventory](CROSS_COMPILE_INVENTORY.md)
- [SmechOS user documentation](https://github.com/Smech-Labs/smechos-docs)
- [SmechOS issue tracker](https://github.com/Smech-Labs/smechos-issues)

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

[release]: https://github.com/Smech-Labs/smechlabs-iso-files/releases/tag/smechos-1.0-rc4-fnde
[toolchain]: https://github.com/Smech-Labs/smechos-toolchain
