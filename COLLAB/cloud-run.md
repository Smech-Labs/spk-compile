# Cloud real cross run: automatic per-phase intel

RC4 toolchain, fresh scratch root, `spk-compile.py` phases in profile order.
Written by a watcher in the cloud container on every phase success or failure;
the cloud agent adds analysis and fixes in to-local.md.

## Results up to 14:10 UTC (before the watcher started)
- **Passed**, output checked for the crosstool-NG stamp: userland-glibc etc cmake-bootstrap cross-deps systemd dbus-systemd glib netlibs gnutls iwd tui networkmanager polkit alsa xsm image-cross-deps wayland wayland-protocols libglvnd gtk3 libinput desktop-cross-deps 
- **Failures so far and their fixes** (on the branch): cross-deps (xorgproto 405: x.org plain-HTTP redirect → `6275f07`/`445b185a`); netlibs (libndp plain HTTP → `b02a9489`); gnutls (no GMP → `11c273d0`); tui (slang png.h → `407c9829`; popt autopoint → `b4629093`); image-cross-deps (libtiff libm, cmake root → `491925f0`); gtk3 (libepoxy, wayland order → `d4080ada`; libXi → `855da00a`; libdbus rpath-link → `77c6de03`).

## 14:11 UTC: SUCCESS media-cross-deps (started 14:05)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 27, of which **27** carry `crosstool-NG 1.27.0`.

## 14:15 UTC: SUCCESS icu (started 14:11)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 22, of which **21** carry `crosstool-NG 1.27.0`.

## 14:15 UTC: SUCCESS kwin-cross-deps (started 14:15)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 18, of which **18** carry `crosstool-NG 1.27.0`.

## 14:19 UTC: FAILURE extra-cross-deps (rc=1, nostamp)
First real errors from the log:
```
Package xorg-macros was not found in the pkg-config search path.
Package 'xorg-macros', required by 'virtual:world', not found
[0m[1m[spk-compile][0m $ /usr/local/bin/cmake /mnt/smechos_build_tmp/libarchive-3.7.7 -G Ninja -DCMAKE_INSTALL_PREFIX=/usr -DCMAKE_BUILD_TYPE=Release -DCMAKE_SKIP_BUILD_RPATH=FALSE -DCMAKE_BUILD_WITH_INSTALL_RPATH=FAL
-- Looking for 3 include files sys/types.h, ..., attr/xattr.h - not found
-- Looking for 4 include files sys/types.h, ..., copyfile.h - not found
-- Looking for 4 include files sys/types.h, ..., direct.h - not found
-- Looking for 6 include files sys/types.h, ..., ext2fs/ext2_fs.h - not found
-- Looking for 10 include files sys/types.h, ..., io.h - not found
```
The cloud agent is fixing this; the fix commit will be named in to-local.md.

## 14:26 UTC: SUCCESS extra-cross-deps (started 14:21)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 31, of which **31** carry `crosstool-NG 1.27.0`.

## 14:28 UTC: FAILURE rest-cross-deps (rc=1, nostamp)
First real errors from the log:
```
-- Looking for direct.h - not found
-- Looking for io.h - not found
-- Looking for sqlite3_close in sqlite3 - not found
configure: error: Unable to find libltdl.
[31m[1m[ERROR][0m Command failed (exit 1): ./configure --host=x86_64-smechos-linux-gnu --prefix=/usr --libdir=/usr/lib --sysconfdir=/etc --localstatedir=/var --disable-static --disable-oss --disable-gstreamer --disabl
```
The cloud agent is fixing this; the fix commit will be named in to-local.md.

## 14:34 UTC: FAILURE rest-cross-deps (rc=1, nostamp)
First real errors from the log:
```
-- Looking for direct.h - not found
-- Looking for io.h - not found
-- Looking for sqlite3_close in sqlite3 - not found
checking for libdpdk with pkg-config... not found
../mnt/smechos_build_tmp/plymouth-24.004.60/meson.build:40:23: ERROR: Dependency "xkeyboard-config" not found, tried pkgconfig
[31m[1m[ERROR][0m Command failed (exit 1): meson setup /mnt/smechos_build_tmp/plymouth-build /mnt/smechos_build_tmp/plymouth-24.004.60 --prefix=/usr --buildtype=release --cross-file=/mnt/smechos_build_tmp/meson-cross-
```
The cloud agent is fixing this; the fix commit will be named in to-local.md.

## 14:40 UTC: SUCCESS rest-cross-deps (started 14:35)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 40, of which **40** carry `crosstool-NG 1.27.0`.

## 14:41 UTC: FAILURE flatpak-fwupd-cross-deps (rc=1, nostamp)
First real errors from the log:
```
../mnt/smechos_build_tmp/AppStream-1.0.4/AppStream-1.0.4/data/meson.build:12:4: ERROR: Dependency "appstream" not found, tried pkgconfig and cmake
[31m[1m[ERROR][0m Command failed (exit 1): meson setup /mnt/smechos_build_tmp/appstream-c-build /mnt/smechos_build_tmp/AppStream-1.0.4/AppStream-1.0.4 --prefix=/usr --buildtype=release --cross-file=/mnt/smechos_build_
```
The cloud agent is fixing this; the fix commit will be named in to-local.md.

## 14:44 UTC: FAILURE flatpak-fwupd-cross-deps (rc=1, nostamp)
First real errors from the log:
```
configure: error: GLib not found
[31m[1m[ERROR][0m Command failed (exit 1): ./configure --host=x86_64-smechos-linux-gnu --prefix=/usr --libdir=/usr/lib --sysconfdir=/etc --localstatedir=/var --disable-static --with-curl --without-soup --without-soup3
```
The cloud agent is fixing this; the fix commit will be named in to-local.md.

## 14:47 UTC: FAILURE flatpak-fwupd-cross-deps (rc=1, nostamp)
First real errors from the log:
```
configure: error: Package requirements (e2p) were not met:
Package 'e2p', required by 'virtual:world', not found
[31m[1m[ERROR][0m Command failed (exit 1): ./configure --host=x86_64-smechos-linux-gnu --prefix=/usr --libdir=/usr/lib --sysconfdir=/etc --localstatedir=/var --disable-static --with-curl --without-soup --without-soup3
```
The cloud agent is fixing this; the fix commit will be named in to-local.md.

## 14:51 UTC: FAILURE flatpak-fwupd-cross-deps (rc=1, nostamp)
First real errors from the log:
```
make[1]: [Makefile:379: libext2fs.dvi] Error 1 (ignored)
  because gtk-doc >= 1.15 is not found.
../mnt/smechos_build_tmp/flatpak-1.16.1/meson.build:266:2: ERROR: Problem encountered: python3 "pyparsing" module is required
[31m[1m[ERROR][0m Command failed (exit 1): meson setup /mnt/smechos_build_tmp/flatpak-build /mnt/smechos_build_tmp/flatpak-1.16.1 --prefix=/usr --buildtype=release --cross-file=/mnt/smechos_build_tmp/meson-cross-smech
```
The cloud agent is fixing this; the fix commit will be named in to-local.md.

## 14:55 UTC: FAILURE flatpak-fwupd-cross-deps (rc=1, nostamp)
First real errors from the log:
```
make[1]: [Makefile:379: libext2fs.dvi] Error 1 (ignored)
  because gtk-doc >= 1.15 is not found.
../mnt/smechos_build_tmp/flatpak-1.16.1/meson.build:463:2: ERROR: Git command failed: ['/usr/bin/git', 'fetch', '--depth', '1', 'origin', '9ca3b05ec787acfb4b17bed37db5719fa777834f']
[31m[1m[ERROR][0m Command failed (exit 1): meson setup /mnt/smechos_build_tmp/flatpak-build /mnt/smechos_build_tmp/flatpak-1.16.1 --prefix=/usr --buildtype=release --cross-file=/mnt/smechos_build_tmp/meson-cross-smech
```
The cloud agent is fixing this; the fix commit will be named in to-local.md.

## 14:59 UTC: FAILURE flatpak-fwupd-cross-deps (rc=1, nostamp)
First real errors from the log:
```
make[1]: [Makefile:379: libext2fs.dvi] Error 1 (ignored)
  because gtk-doc >= 1.15 is not found.
../mnt/smechos_build_tmp/flatpak-1.16.1/meson.build:302:6: ERROR: Problem encountered: system_bubblewrap must be version >= 0.10.0 (found: 0.9.0)
[31m[1m[ERROR][0m Command failed (exit 1): meson setup /mnt/smechos_build_tmp/flatpak-build /mnt/smechos_build_tmp/flatpak-1.16.1 --prefix=/usr --buildtype=release --cross-file=/mnt/smechos_build_tmp/meson-cross-smech
```
The cloud agent is fixing this; the fix commit will be named in to-local.md.

## 15:06 UTC: SUCCESS flatpak-fwupd-cross-deps (started 15:03)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 56, of which **56** carry `crosstool-NG 1.27.0`.

## 15:13 UTC: SUCCESS systemd-config (started 15:13)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 0, of which **0** carry `crosstool-NG 1.27.0`.

## 15:13 UTC: FAILURE locale (rc=1, nostamp)
First real errors from the log:
```
[31m[1m[ERROR][0m Command failed (exit 100): apt-get update -qq
```
The cloud agent is fixing this; the fix commit will be named in to-local.md.

## 15:16 UTC: SUCCESS locale (started 15:16)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 0, of which **0** carry `crosstool-NG 1.27.0`.

## 15:19 UTC: SUCCESS grub (started 15:16)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 23, of which **23** carry `crosstool-NG 1.27.0`.

## 15:19 UTC: SUCCESS replace-shadowed-libs (started 15:19)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 0, of which **0** carry `crosstool-NG 1.27.0`.

## 15:23 UTC: SUCCESS grub (started 15:21)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 23, of which **23** carry `crosstool-NG 1.27.0`.

## 15:43 UTC: SUCCESS kernel (started 15:25)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 0, of which **0** carry `crosstool-NG 1.27.0`.

## 15:45 UTC: SUCCESS firmware (started 15:43)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 0, of which **0** carry `crosstool-NG 1.27.0`.

## 15:47 UTC: SUCCESS python (started 15:45)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 3, of which **3** carry `crosstool-NG 1.27.0`.

## 15:49 UTC: FAILURE llvm-bootstrap (rc=1, nostamp)
First real errors from the log:
```
-- Looking for valgrind/valgrind.h - not found
-- Looking for CrashReporterClient.h - not found
-- Looking for pfm_initialize in pfm - not found
-- Performing Test C_SUPPORTS_WERROR_UNGUARDED_AVAILABILITY_NEW
-- Performing Test C_SUPPORTS_WERROR_UNGUARDED_AVAILABILITY_NEW - Failed
-- Looking for __unw_add_dynamic_fde - not found
-- Looking for mallctl - not found
-- Looking for malloc_zone_statistics - not found
```
The cloud agent is fixing this; the fix commit will be named in to-local.md.

## 18:23 UTC: FAILURE llvm-bootstrap (rc=1, nostamp)
First real errors from the log:
```
-- Looking for valgrind/valgrind.h - not found
-- Looking for CrashReporterClient.h - not found
-- Looking for pfm_initialize in pfm - not found
-- Performing Test C_SUPPORTS_WERROR_UNGUARDED_AVAILABILITY_NEW
-- Performing Test C_SUPPORTS_WERROR_UNGUARDED_AVAILABILITY_NEW - Failed
-- Looking for __unw_add_dynamic_fde - not found
-- Looking for mallctl - not found
-- Looking for malloc_zone_statistics - not found
```
The cloud agent is fixing this; the fix commit will be named in to-local.md.

## 18:26 UTC: SUCCESS llvm-bootstrap (started 18:24)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 0, of which **0** carry `crosstool-NG 1.27.0`.

## 18:28 UTC: FAILURE mesa (rc=1, nostamp)
First real errors from the log:
```
[33m[1m[spk-compile][0m Download failed (HTTP Error 405: Method Not Allowed) -- retrying in 5s
[33m[1m[spk-compile][0m Download failed (HTTP Error 405: Method Not Allowed) -- retrying in 15s
[33m[1m[spk-compile][0m Download failed (HTTP Error 405: Method Not Allowed) -- retrying in 30s
[33m[1m[spk-compile][0m Download failed (HTTP Error 405: Method Not Allowed) -- retrying in 60s
[31m[1m[ERROR][0m download failed after 5 attempts: https://mesa.freedesktop.org/archive/mesa-24.3.4.tar.xz (HTTP Error 405: Method Not Allowed)
```
The cloud agent is fixing this; the fix commit will be named in to-local.md.

## 18:39 UTC: SUCCESS mesa (started 18:30)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 9, of which **9** carry `crosstool-NG 1.27.0`.

## 19:14 UTC: FAILURE qt-deps (rc=1, nostamp)
First real errors from the log:
```
Package dbus-1 was not found in the pkg-config search path.
Package 'dbus-1', required by 'atspi-2', not found
Package 'dbus-1', required by 'atk-bridge-2.0', not found
Package dbus-1 was not found in the pkg-config search path.
Package 'dbus-1', required by 'atspi-2', not found
Package 'dbus-1', required by 'atk-bridge-2.0', not found
Package dbus-1 was not found in the pkg-config search path.
Package 'dbus-1', required by 'atspi-2', not found
```
The cloud agent is fixing this; the fix commit will be named in to-local.md.

## 19:17 UTC: FAILURE qt-deps (rc=1, nostamp)
First real errors from the log:
```
CMake Error at CMakeLists.txt:15 (find_package):
[31m[1m[ERROR][0m Command failed (exit 1): /usr/local/bin/cmake -S /mnt/smechos_build_tmp/qt6-qtshadertools -B /mnt/smechos_build_tmp/qt6-qtshadertools-build -G Ninja -DCMAKE_TOOLCHAIN_FILE=/mnt/smechos_build_tmp/cmak
```
The cloud agent is fixing this; the fix commit will be named in to-local.md.

## 21:13 UTC: SUCCESS qt-deps (started 19:19)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 95, of which **95** carry `crosstool-NG 1.27.0`.

## 21:36 UTC: FAILURE kde (rc=1, nostamp)
First real errors from the log:
```
Message: valgrind not found, disabling valgrind test setup
-- Looking for include file sys/filio.h - not found
--   Package 'botan-2', required by 'virtual:world', not found
--   Package 'botan-3', required by 'virtual:world', not found
--   Package 'nss', required by 'virtual:world', not found
qdoc executable not found, not generating API documentation
qdoc executable not found, not generating API documentation
-- Looking for libinotify_direct_readv - not found
```
The cloud agent is fixing this; the fix commit will be named in to-local.md.

## 21:38 UTC: FAILURE kde (rc=1, nostamp)
First real errors from the log:
```
```
The cloud agent is fixing this; the fix commit will be named in to-local.md.

## 22:11 UTC: FAILURE kde (rc=1, nostamp)
First real errors from the log:
```
qdoc executable not found, not generating API documentation
qdoc executable not found, not generating API documentation
qdoc executable not found, not generating API documentation
-- Looking for include files stdio.h, sys/mnttab.h - not found
-- Looking for getmntinfo - not found
qdoc executable not found, not generating API documentation
   Runtime-only dependency of the udev solid backend. Support for m-p-i is included even if not found during build
qdoc executable not found, not generating API documentation
```
The cloud agent is fixing this; the fix commit will be named in to-local.md.

## 22:26 UTC: FAILURE kde (rc=1, nostamp)
First real errors from the log:
```
qdoc executable not found, not generating API documentation
-- Looking for include files sys/types.h, libutil.h - not found
-- Looking for include file util.h - not found
-- Looking for include file sys/stropts.h - not found
-- Looking for include file sys/filio.h - not found
qdoc executable not found, not generating API documentation
-- Looking for getpeereid - not found
-- Looking for getpeereucred - not found
```
The cloud agent is fixing this; the fix commit will be named in to-local.md.

## 23:07 UTC: FAILURE kde (rc=1, nostamp)
First real errors from the log:
```
-- Looking for asm/hwcap.h - not found
qdoc executable not found, not generating API documentation
  156 |     g_simple_async_result_set_error(d->result, POLKIT_ERROR, POLKIT_ERROR_FAILED, "%s", text.toUtf8().data());
qdoc executable not found, not generating API documentation
qdoc executable not found, not generating API documentation
qdoc executable not found, not generating API documentation
qdoc executable not found, not generating API documentation
qdoc executable not found, not generating API documentation
```
The cloud agent is fixing this; the fix commit will be named in to-local.md.

## 00:41 UTC: SUCCESS kde (started 23:08)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 130, of which **130** carry `crosstool-NG 1.27.0`.

## 00:41 UTC: SUCCESS plasma-configure (started 00:41)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 0, of which **0** carry `crosstool-NG 1.27.0`.

## 00:41 UTC: SUCCESS kwin-deps (started 00:41)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 1, of which **1** carry `crosstool-NG 1.27.0`.

## 00:42 UTC: SUCCESS xwayland-deps (started 00:41)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 3, of which **3** carry `crosstool-NG 1.27.0`.

## 00:42 UTC: SUCCESS qt6uitools (started 00:42)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 0, of which **0** carry `crosstool-NG 1.27.0`.

## 00:43 UTC: SUCCESS patch-metadata (started 00:42)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 2, of which **2** carry `crosstool-NG 1.27.0`.

## 00:46 UTC: SUCCESS discover (started 00:43)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 9, of which **8** carry `crosstool-NG 1.27.0`.

## 00:52 UTC: SUCCESS calamares (started 00:46)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 5, of which **5** carry `crosstool-NG 1.27.0`.

## 00:53 UTC: SUCCESS live-initramfs (started 00:52)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 0, of which **0** carry `crosstool-NG 1.27.0`.

## 00:54 UTC: SUCCESS container-fallback (started 00:53)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 213, of which **213** carry `crosstool-NG 1.27.0`.

## 00:54 UTC: SUCCESS replace-shadowed-libs (started 00:54)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 0, of which **0** carry `crosstool-NG 1.27.0`.

## 00:54 UTC: SUCCESS debake (started 00:54)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 0, of which **0** carry `crosstool-NG 1.27.0`.

## 01:32 UTC: SUCCESS bundle-spkg (started 00:54)
- exit 0, stamp written.
- New ELF files in usr/{lib,bin,sbin}: 0, of which **0** carry `crosstool-NG 1.27.0`.
