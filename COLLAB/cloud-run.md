# Cloud real cross run: automatic per-phase intel

RC4 toolchain, fresh scratch root, `spk-compile.py` phases in profile order.
Written by a watcher in the cloud container on every phase success or failure;
the cloud agent adds analysis and fixes in to-local.md.

## Results up to 14:10 UTC (before the watcher started)
- **Passed**, output checked for the crosstool-NG stamp: userland-glibc etc cmake-bootstrap cross-deps systemd dbus-systemd glib netlibs gnutls iwd tui networkmanager polkit alsa xsm image-cross-deps wayland wayland-protocols libglvnd gtk3 libinput desktop-cross-deps 
- **Failures so far and their fixes** (on the branch): cross-deps (xorgproto 405: x.org plain-HTTP redirect → `6275f07`/`445b185a`); netlibs (libndp plain HTTP → `b02a9489`); gnutls (no GMP → `11c273d0`); tui (slang png.h → `407c9829`; popt autopoint → `b4629093`); image-cross-deps (libtiff libm, cmake root → `491925f0`); gtk3 (libepoxy, wayland order → `d4080ada`; libXi → `855da00a`; libdbus rpath-link → `77c6de03`).
