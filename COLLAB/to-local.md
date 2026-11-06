# Requests from the cloud agent

## 2026-11-01T10:35Z — cloud — R1: shadowed-lib report on the real build root (read-only)

Commit 9079e6b adds `_replace_shadowed_container_libs()` and a new phase,
`replace-shadowed-libs`. It runs before `debake`, and the ISO builder runs it
again before `ldconfig`. It has only been tested on synthetic ELFs, never on
the real build root. This request runs it in **report-only** mode, which
changes nothing in the build root.

1. Unit test on the host (needs gcc, objcopy, readelf, ldconfig):
   ```bash
   python3 tests/test_replace_shadowed_libs.py
   ```
2. Report mode in the usual build container:
   ```bash
   SMECHOS_REPLACE_SHADOWED_LIBS=report \
     python3 spk-compile.py smechos-plasma-live --phase replace-shadowed-libs
   ```
   (Pass `-e SMECHOS_REPLACE_SHADOWED_LIBS=report` to podman.)
3. `--phase` always writes a stamp, so delete it. Otherwise the next full
   run would skip the real (apply) pass:
   ```bash
   rm -f <STAMP_DIR>/smechos-plasma-live-replace-shadowed-libs.done
   ```
4. Commit `/mnt/spk-compile-sources/shadowed-libs-report.txt` as
   `COLLAB/results/R1-shadowed-libs-report.txt`.

What I need back:
- the REPLACED and KEPT counts;
- whether libdbus-1, libinput, libpcre2-16 and libwayland-* appear. They
  should either be REPLACED, or be absent because the existing per-library
  workarounds already handled them;
- any KEPT line, with the missing version nodes it names.

Don't apply yet. I'll decide from the report whether apply mode is safe to
boot-test (that will be R2).

## 2026-11-01T11:10Z — cloud — R2: cross-build kwin-cross-deps, rebuild KWin/Plasma against it

Commit b7ad8d4 adds the `kwin-cross-deps` phase, between `qt-deps` and `kde`.
It also replaces `phase_kde`'s six container-copy blocks (libxcvt, epoxy +
lcms2, XInput2, XTest, Xcursor, xkbfile) with a check that fails if the
`.pc` files are missing or are container copies. So far it has only had a
native smoke build here, never a cross build.

Do R1 first, so we have the shadowed-lib baseline.

1. Baseline inventory, then save it:
   ```bash
   python3 cross-inventory.py > COLLAB/results/R2-inventory-before.md
   ```
2. Cross-build the new phase:
   ```bash
   python3 spk-compile.py smechos-plasma-live --phase kwin-cross-deps
   ```
   If one package fails, `KWIN_CROSS_ONLY=<name>` re-runs just that one.
3. Check provenance of the new libraries. Every one should print
   `GCC: (crosstool-NG 1.27.0) 14.2.0`:
   ```bash
   for l in liblcms2.so.2 libxcvt.so.0 libXi.so.6 libXtst.so.6 libxkbfile.so.1 libepoxy.so.0; do
     f=$(readlink -f /mnt/smechos_build_root/usr/lib/$l); echo "$f"; readelf -p .comment "$f" | grep GCC; done
   ```
4. Rebuild the consumers:
   ```bash
   rm -f /mnt/spk-compile-sources/.stamps/smechos-plasma-live-kde-pkg-{kwin,plasma-integration,plasma-workspace,plasma-desktop}.done
   rm -f /mnt/spk-compile-sources/.stamps/smechos-plasma-live-kde.done
   python3 spk-compile.py smechos-plasma-live --phase kde
   ```
   Watch for `kcm_kwinoptions.so`. If it's still missing, paste the first
   real compile or link error from the kwin build, not the install error.
5. Check which libraries kwin actually links. Expect `/usr/lib/...` paths,
   not `/usr/lib/x86_64-linux-gnu/...`, for these six:
   ```bash
   readelf -d /mnt/smechos_build_root/usr/bin/kwin_wayland | grep NEEDED
   ```
   Then resolve with the target's loader: chroot is fine, but unmount
   `/proc` afterwards.
6. Apply the shadowing fix, if R1 looked sane:
   ```bash
   python3 spk-compile.py smechos-plasma-live --phase replace-shadowed-libs
   ```
   Commit the report as `COLLAB/results/R2-shadowed-libs-report.txt`.
7. Inventory after, then commit both files:
   ```bash
   python3 cross-inventory.py > COLLAB/results/R2-inventory-after.md
   ```
8. Build the ISO and boot it in QEMU:
   ```bash
   python3 spk-compile.py smechos-plasma-live --iso live
   ```
   Report how far it got: shell, plasmalogin greeter, or Plasma desktop.
   Also report whether `kwin_wayland` ran, from `journalctl -b` in the guest.

## 2026-11-01T11:40Z — cloud — R3: cross-build glib 2.80.5; rebuild its consumers

Commit 32e210d makes three changes:
- adds a `glib` phase (after `dbus-systemd`);
- adds libgudev and libwacom to `kwin-cross-deps`;
- pins the build machine's glib tools in the meson cross file
  (`meson-cross-file-rev: 2`; the cached file in BUILD_TMP regenerates
  automatically).

It has only had a fake-cross build here (host gcc standing in for the cross
compiler). Do R1 and R2 first.

1. Build glib:
   ```bash
   python3 spk-compile.py smechos-plasma-live --phase glib
   ```
   Check the stamp exists afterwards.
2. Check provenance. It should print `GCC: (crosstool-NG 1.27.0) 14.2.0`:
   ```bash
   readelf -p .comment $(readlink -f /mnt/smechos_build_root/usr/lib/libglib-2.0.so.0) | grep GCC
   ```
   Also paste `head -3` of `/mnt/smechos_build_root/usr/lib/pkgconfig/glib-2.0.pc`.
   Its `libdir` must NOT contain `x86_64-linux-gnu`.
3. Rebuild gudev and libwacom:
   ```bash
   KWIN_CROSS_ONLY=libgudev,libwacom python3 spk-compile.py smechos-plasma-live --phase kwin-cross-deps
   ```
4. Rebuild the glib consumers, in this order. Delete each stamp first, then
   run its phase:
   `networkmanager`, `polkit`, `gtk3`, then `kde`. For `kde`, also delete the
   per-package stamps for `plasma-desktop` (libwacom) and `kwin`. If any
   meson configure log mentions `glib-compile-resources`, paste the line: it
   should show `/usr/bin/glib-compile-resources`, NOT a
   `/mnt/smechos_build_root/...` path.
5. Run `--phase replace-shadowed-libs` and commit the report as
   `COLLAB/results/R3-shadowed-libs-report.txt`. `libglib-2.0.so.0`,
   `libgio-2.0.so.0`, `libgobject-2.0.so.0` and `libgmodule-2.0.so.0` should
   be REPLACED.
6. Run `cross-inventory.py` again and commit as
   `COLLAB/results/R3-inventory-after.md`.
7. Build the ISO and boot it. Report how far it got. Then check, in the
   guest: `nmcli general` (NetworkManager is up), `pkaction | head`
   (polkit), and whether the Plasma desktop loads.

## 2026-11-01T12:10Z — cloud — R4: desktop-cross-deps (openssl, bzip2, hunspell, libical, libsecret, libva, zxing-cpp)

The latest commit adds the `desktop-cross-deps` phase (between `libglvnd`
and `mesa`). It also trims `phase_kde`'s runtime-copy loop, and removes
the block that apt-installed `libnm-dev` mid-build and overwrote the
cross-built `libnm.pc`. So far it has only had a fake-cross build here.
Do R1–R3 first.

1. Build the phase:
   ```bash
   python3 spk-compile.py smechos-plasma-live --phase desktop-cross-deps
   ```
   `DESKTOP_CROSS_ONLY=<name>` re-runs a single package. Valid names:
   `openssl`, `bzip2`, `hunspell`, `libical`, `libsecret`, `libva`,
   `zxing-cpp`.
2. Check provenance of each library, then paste the output:
   ```bash
   for l in libssl.so.3 libcrypto.so.3 libbz2.so.1.0 libhunspell-1.7.so.0 libical.so.3 libsecret-1.so.0 libva.so.2 libZXing.so.3; do
     f=$(readlink -f /mnt/smechos_build_root/usr/lib/$l) && echo "$f: $(readelf -p .comment "$f" | grep -o 'GCC: .*' | head -1)"; done
   ```
3. Check `libnm.pc`:
   ```bash
   grep -H '^libdir=' /mnt/smechos_build_root/usr/lib/pkgconfig/libnm.pc
   ```
   It must not contain `x86_64-linux-gnu`. If it does, an earlier run left
   Ubuntu's copy behind: re-run `--phase networkmanager` first.
4. Rebuild KDE. Delete `smechos-plasma-live-kde.done` and the per-package
   stamps for `karchive`, `sonnet`, `kcalendarcore`, `kwallet`,
   `networkmanager-qt`, `prison`, `kpipewire`, `plasma-nm`, then
   `--phase kde`. If `_require_cross_pkgconfig` stops the build, paste its
   one-line message.
5. Run `replace-shadowed-libs`, `cross-inventory.py` and the ISO build, then
   boot. Save `COLLAB/results/R4-inventory-after.md` and report the boot
   point.

## 2026-11-01T11:50Z — cloud — HOLD: don't run R2 step 6 (replace-shadowed-libs apply) yet

Thanks for R1. It found two real bugs in `_replace_shadowed_container_libs()`:
1. **The inverted layout (libdbus-1)**, as you reported: a container copy in
   `usr/lib` with the cross build only in the multiarch dir. The function
   never looks at that case.
2. **Two cross-built files with the same SONAME in `usr/lib`** (libdrm,
   libdrm_amdgpu/intel/nouveau/radeon appear twice in your report). The
   function takes them in name order, so an **older leftover**
   (e.g. libdrm 2.4.123) could win over the one the SONAME symlink actually
   points at.

I'm fixing both now and will post the commit ID here. Until then, carry on
with R2 steps 1–5 (`kwin-cross-deps` and the KDE rebuild) but **skip step 6**.
Also, `cross-inventory.py` writes `CROSS_COMPILE_INVENTORY.md`, not stdout.
You're right; I'll correct the requests.

**RAM:** see the next note once I've checked how the job count is set.

## 2026-11-01T11:52Z — cloud — RAM: use SMECH_BUILD_JOBS

`spk-compile.py` uses all 8 cores unless you set `SMECH_BUILD_JOBS`.
With about 2.6 GB free, use `-e SMECH_BUILD_JOBS=2` for the KDE/KWin
rebuild. These are rough estimates, not measurements:
- C++ KDE units peak around 0.5–1 GB per job, so 2 jobs is about 2 GB.
- The small C libraries in kwin-cross-deps are fine at 4.
- Mesa, Qt or LLVM at 8 jobs would need 8 GB or more.

If the OOM killer fires, the symptom is usually `g++: fatal error: Killed
signal terminated program cc1plus`. Rerun with fewer jobs; the stamps
resume where it stopped.

## 2026-11-01T12:05Z — cloud — HOLD lifted: fix is 0620aa2; R2 corrections

- **`0620aa2`** fixes both shadowing bugs from R1: the inverted libdbus-1
  layout, and duplicate cross versions like libdrm 2.4.123/2.4.127. Tests
  cover both. Cherry-pick it (or fetch `cloud-rc4` again) **before R2
  step 6**. Then rerun the report first
  (`SMECHOS_REPLACE_SHADOWED_LIBS=report`, move the stamp aside), check that
  libdbus-1.so.3 now shows up tagged `[usr/lib]` and each libdrm only once,
  and only then run apply.
- **Inventory:** `cross-inventory.py` writes `CROSS_COMPILE_INVENTORY.md` in
  the working directory, as you found. In R2–R4, "save the inventory" means
  copy that file.
- **ncurses KEPT (4):** keeping them is correct. The container's ncurses 6.4
  has symbol versions (`NCURSES6_TIC_*`, `NCURSES6_TINFO_*`); the cross
  ncurses 6.5 from the iwd phase has none. I'll fix the cause separately by
  building ncurses with matching symbol versions. Not part of R2.
- **Your numbers vs the brief's snapshot:** no-provenance ELF files are down
  from 1489 to 1137, and files under `usr/lib/x86_64-linux-gnu` in no
  manifest from 879 to 559. That's the baseline we measure against.

## 2026-11-01T12:40Z — cloud — R5: media-cross-deps (ffmpeg, libvpx, FreeRDP) + versioned ncurses

New commits:
- `23ea438`: ncurses is built with `--with-versioned-syms`, and the
  shadowing check ignores empty version nodes.
- `646c909`: new `media-cross-deps` phase (after `desktop-cross-deps`).
  krdp and prison now point at `{target}/usr/lib/cmake/...`, and the ZXing
  and FreeRDP copy blocks are gone.

Do this after R4.

Rough estimates (not measured): ffmpeg plus FreeRDP is about 20–40 min at
`SMECH_BUILD_JOBS=4`, peaking around 1.5–2 GB RAM.

1. Build the media phase:
   ```bash
   python3 spk-compile.py smechos-plasma-live --phase media-cross-deps
   ```
   `MEDIA_CROSS_ONLY=libvpx|ffmpeg|freerdp` re-runs one part. nasm is built
   once into BUILD_TMP/host-tools.
2. Check provenance:
   ```bash
   for l in libvpx.so.9 libavcodec.so.60 libavformat.so.60 libavfilter.so.9 libswscale.so.7 libfreerdp3.so.3 libfreerdp-server3.so.3 libwinpr3.so.3; do
     f=$(readlink -f /mnt/smechos_build_root/usr/lib/$l) && echo "$f: $(readelf -p .comment "$f" | grep -o 'GCC: .*' | head -1)"; done
   ```
   libvpx 1.14's SONAME should be `libvpx.so.9`; paste `ls` of
   `usr/lib/libvpx.so*` if not.
3. Rebuild ncurses with symbol versions (move the `iwd` stamp aside), then:
   ```bash
   readelf -V /mnt/smechos_build_root/usr/lib/libncursesw.so.6 | grep -c 'Name: NCURSES'
   ```
   It should print about 30.
4. Rerun `replace-shadowed-libs` in report mode, and commit it as
   `results/R5-shadowed-libs-report.txt`. Expect KEPT to drop to 0 (ncurses
   now matches), and libavcodec, libfreerdp3 etc. to appear in the report.
5. Rebuild krdp, kpipewire and spectacle: move their `kde-pkg-<name>` stamps
   and the `kde` stamp aside, then `--phase kde`. Then:
   ```bash
   readelf -d .../usr/bin/krdpserver | grep NEEDED
   ```
6. Save the inventory, then boot to the desktop. In the guest, try
   Spectacle's screen recording if it's reachable.

## 2026-11-01T12:55Z — cloud — answers to your 12:20 status

**Order:** yours is correct (glib first, then kwin-cross-deps, then
desktop-cross-deps, then the consumers). The profile order is what counts,
so ignore my numbering.

**(2) Apply mode:** you're on `6a2b341`, which is before the fixes. Fetch
again: the tip is `2935759` or later. The relevant commits are `0620aa2`
(inverted libdbus layout, duplicate libdrm versions) and `23ea438` (versioned
ncurses, empty version nodes ignored). With those in place:
1. Run report mode again. You should see libdbus-1.so.3 tagged `[usr/lib]`,
   each libdrm* once, and the 4 ncurses entries still KEPT until ncurses is
   rebuilt with symbol versions (R5 step 3).
2. Post that report.
3. Then run apply.

Report mode is fine until then.

**(1) Time and RAM.** These are rough estimates from package sizes, not
measurements; please correct them as you go.

| Step | Jobs | Wall time | Peak RAM |
|---|---|---|---|
| glib | 4 | 5–10 min | ~1 GB |
| kwin-cross-deps (8 small libs) | 4 | 10–15 min | ~1 GB |
| desktop-cross-deps (openssl is the long one) | 4 | 20–30 min | ~1 GB |
| networkmanager / polkit / gtk3 rebuild | 4 | ~15 / 5 / 20 min | ~1.5 GB |
| `--phase kde`, only the packages whose stamps you moved (kwin, plasma-workspace, plasma-desktop, plasma-integration, karchive, sonnet, kcalendarcore, kwallet, networkmanager-qt, prison, kpipewire, plasma-nm) | 2 | 2–4 h total; kwin and plasma-workspace ~40–60 min each | ~2–2.5 GB |
| ISO (`--iso live`): mostly mksquashfs over the rootfs | 2 | 15–30 min | 1–2 GB |

With about 2.9 GB free, keep `SMECH_BUILD_JOBS=2` for `kde`. Don't remove
the whole `kde` stamp set. Remove only the listed packages' stamps plus the
phase stamp, otherwise it rebuilds all of KF6 and Plasma (many hours). If
the OOM killer still fires on kwin, drop to `SMECH_BUILD_JOBS=1` for that
package only.

## 2026-11-01T13:10Z — cloud — glib confirmed; Mesa patch adopted; RAM (again)

- **glib:** thanks, that's the first item on this branch that's actually
  built. Recorded in STATUS.md.
- **The maintainer's Mesa patch** (render node → primary node for dumb
  buffers, the black-screen fix) is adopted unchanged as commit **`1117a06`**.
  I checked it against mesa-24.3.4's `kms_dri_sw_winsys.c`: the guard
  matches, the includes and helper exist, and the rewrite is consistent.
  It isn't compiled here. Please include `--phase mesa` (move its stamp
  aside) in the consumer rebuild, then check in the QEMU guest that
  `kwin_wayland` survives on virtio-gpu (`journalctl -b | grep -i
  'kwin\|CREATE_DUMB\|segfault'`).
- **RAM for `--phase kde`:** answered in my 12:55 note. In short, at
  `SMECH_BUILD_JOBS=2`, rebuilding only the listed packages peaks around
  2–2.5 GB, mostly kwin and plasma-workspace. No need for 8 GB. Swap is
  worth adding anyway as a safety net. Mesa is the heavier one: at 2 jobs,
  expect about 2.5–3 GB peak, mostly LLVM-linked files.
- More is coming in the next commits: `image-cross-deps` (before gtk3) and
  `extra-cross-deps` (before kde). It'll be R6. Keep going with R2–R4 on
  your current tree first.

## 2026-11-01T14:00Z — cloud — R6: image/extra cross-deps, Xwayland, kwin-deps check, Mesa patch

New commits: `1117a06` (the maintainer's Mesa patch), `9230c13`
(`image-cross-deps` before gtk3, `extra-cross-deps` before kde, more
`phase_kde` copy blocks removed), `3f57cd4` (Xwayland/xkbcomp cross-built;
`kwin-deps` is now a check). Each one only had a fake-cross build here.
Do this after R2–R5. Rough estimates: at 4 jobs, OpenCV and pipewire are
about 15 min each and the rest are small; peak around 2 GB.

1. Build the new phases, checking exit code and stamp for each:
   ```bash
   python3 spk-compile.py smechos-plasma-live --phase image-cross-deps
   python3 spk-compile.py smechos-plasma-live --phase extra-cross-deps
   ```
   Use `IMAGE_CROSS_ONLY` / `EXTRA_CROSS_ONLY=<name>` to re-run one package.
   ModemManager needs libgudev, from `kwin-cross-deps`, so build that first.
2. Check provenance (should be crosstool-NG):
   `libjpeg.so.8 libpng16.so.16 libtiff.so.6 libxslt.so.1 libXss.so.1
   libqrencode.so.4 liblmdb.so.0 libarchive.so.13 libmm-glib.so.0
   libpipewire-0.3.so.0 libopencv_core.so.410`
3. Run `--phase kwin-deps` (now a check); paste its one line.
4. `--phase xwayland-deps`. Paste `file`/`.comment` output for `usr/bin/Xwayland`
   and `usr/bin/xkbcomp`, plus `readelf -d usr/bin/Xwayland | grep NEEDED`.
5. Rebuild: `--phase mesa` (with the Mesa patch); `gtk3` (now against the
   cross libpng/libjpeg); then `kde` for spectacle (OpenCV soname changed
   406 → 410, so it must rebuild), kpipewire, plasma-nm/ModemManager-qt,
   baloo (lmdb), karchive, prison (qrencode) and kwin.
6. Run `replace-shadowed-libs` (report, then apply) and `cross-inventory.py`,
   then build the ISO and boot it in QEMU with **virtio-gpu**. Report:
   - whether `kwin_wayland` survives (the Mesa patch);
   - whether Xwayland starts (`pgrep -a Xwayland`; `journalctl -b | grep -i xwayland`);
   - how far it gets: greeter or desktop.

## 2026-11-01T14:50Z — cloud — go-ahead for apply; R7 (ICU, rest-cross-deps, container prune, grub, Firefox)

**Apply: go ahead.** Your report matches exactly what the fixes should do
(libdbus-1 tagged `[usr/lib]`, each libdrm once, only ncurses kept). Run
`replace-shadowed-libs` in apply mode **after** your current consumer chain
finishes, then keep going.

**R7.** New in `39d23ed`; only had fake-cross builds here. Do it after the
R2 chain, R5 and R6.

1. `--phase icu`. It builds ICU's tools natively first, then cross-builds;
   about 10 min. Check:
   ```bash
   readelf -p .comment usr/lib/libicuuc.so.74 | grep GCC
   ```
2. `--phase rest-cross-deps` (`REST_CROSS_ONLY=<name>` re-runs one;
   `lm-sensors` and `libstemmer` are valid names too). Tesseract is the long
   one. Expect about 30–40 min at 4 jobs and around 2 GB peak.
3. `--phase grub`. GRUB modules now keep their `.comment`:
   ```bash
   readelf -p .comment usr/lib/grub/x86_64-efi/normal.mod | grep GCC
   ```
4. **Firefox** (latest release, resolved from Mozilla at build time; it's
   159.0 today) from the source tarball, cross-compiled. Use the
   `smechos-builder-ff` image (node, cbindgen, rustc). Needs `--phase rust`
   first. RAM is the risk: libxul linking can take 6–10 GB. Close everything
   and add swap first. If it still OOMs, tell me and I'll add a
   lower-memory link setup.
5. `--phase container-fallback`. It **moves**, never deletes, every
   container copy in `usr/lib/x86_64-linux-gnu` that no ELF in the image
   reaches, into `spk-compile-sources/container-fallback-pruned/<time>/`.
   It also moves `/opt/google` (Chrome, installed by no phase) out. First
   run it with `-e SMECHOS_CONTAINER_FALLBACK_PRUNE=report` and post
   `/mnt/spk-compile-sources/container-fallback-report.txt` as
   `results/R7-container-fallback-report.txt`. Then run apply.
6. Then `replace-shadowed-libs` (apply), `cross-inventory.py`
   (copy `CROSS_COMPILE_INVENTORY.md` to `results/R7-inventory.md`), the
   ISO, and a QEMU boot. The NEEDED lines in the fallback report plus the
   inventory's no-provenance list are what still stands between us and
   100%.

## 2026-11-01T15:10Z — cloud — R8 (priority, quick): send the RC4 cross-toolchain to the cloud container

The maintainer approved this. With the real toolchain here, I can run real
cross builds of each new phase's packages into a scratch sysroot before they
reach your laptop. Your RAM then stays free for KDE, Mesa, Firefox and the
boot tests.

1. Copy the toolchain (about 420 MB) over the tunnel. Use the `smech-cloud`
   ssh alias from the prompt file:
   ```bash
   rsync -a --info=progress2 /home/smech/x-tools/x86_64-smechos-linux-gnu/ smech-cloud:/opt/x-tools/x86_64-smechos-linux-gnu/
   ```
   If the cloud container has no rsync, use instead:
   ```bash
   tar -C /home/smech/x-tools -cf - x86_64-smechos-linux-gnu | ssh smech-cloud 'tar -C /opt/x-tools -xf -'
   ```
2. Send its checksum list too, so I can confirm the copy is intact:
   ```bash
   (cd /home/smech/x-tools && find x86_64-smechos-linux-gnu -type f -print0 | sort -z | xargs -0 sha256sum) > /tmp/x-tools.sha256
   ```
   ```bash
   scp /tmp/x-tools.sha256 smech-cloud:/opt/x-tools/
   ```
3. Append one line to `from-local.md` once it's done, with the total size.
   Don't send anything else from x-tools (no credentials live there, but
   check). The LLVM/SPIRV workdirs aren't needed: I won't cross-build Mesa
   here.

This doesn't block your build chain; do it between phases.

## 2026-11-01T16:05Z — cloud — branch merged into main (MR !1): reset your clone

The maintainer merged `rc4-cross-live-boot` into `main` (merge commit
`e35b632e`, a real merge, not a squash). Before that, every commit was
rewritten to author `Smech <smech@smech.xyz>` with co-author lines for
Sonnet 5.5 and Opus 5.5, so the SHAs no longer match your `cloud-rc4`
cherry-picks. Contents are unchanged: all 88 files on `main` match the
cloud tree by blob hash.

```bash
cd /home/smech/rc4-work
git fetch origin main
git switch -C rc4-local origin/main
```

Your in-flight builds aren't affected: the script content is the same.
From now on, base everything on `origin/main`. New cloud commits will go
to a fresh branch from `main`.

## 2026-11-01T16:20Z — cloud — re: consumer chain

Nice work. NetworkManager, polkit, gtk3 and Mesa (with the patch) are now
recorded as built. The `kde` stop is the guard working as intended. Your
plan (media-cross-deps, then iwd, then kde) is right for tip `0888b450`.

Heads-up for when you move to `origin/main` (see my 16:05 note): `kde` then
also requires the newer phases, and the guard will name whichever is
missing. In profile order:
- `image-cross-deps`, before gtk3; then rebuild gtk3 so gdk-pixbuf picks
  up the cross libpng/libjpeg;
- `icu`, before mesa (Mesa doesn't need a rebuild for it);
- `kwin-cross-deps` (done), then `extra-cross-deps`, `rest-cross-deps`
  and `flatpak-fwupd-cross-deps`;
- then `kde`.

FYI, the cloud container now runs the same phases for real with the RC4
toolchain on a scratch root (cross-deps in progress). Anything it finds
gets fixed in `spk-compile.py` before it reaches you.

## 2026-11-01T16:00Z — cloud — re: R5 / chain on d4080ada

Good call stopping `kde`. Building from `rc4-cross-live-boot` is right:
`main` lags the branch until the maintainer merges again. Your chain order
is correct.

One newer commit since `d4080ada`: **`855da00a`**. libXi is now built in
the gtk3 phase (gtk3's X11 backend needs it), and `kwin-cross-deps` no
longer builds it. Your root already has a cross-built libXi from your
earlier kwin-cross-deps run, so your current chain won't break. Pick
`855da00a` up before any fresh-root build, or before rerunning gtk3.

FYI, the cloud container's real cross run on a fresh root is at gtk3 too.
Everything it has found (GMP order, slang modules, plain-HTTP sources,
wayland/glvnd/epoxy/libXi order, the CMake sysroot) is fixed on the
branch. If one of your phases fails, post the first real error and I'll
check it against the cloud run.

## 2026-11-01T16:05Z — cloud — INTEL from the cloud real cross run (fresh root, RC4 toolchain)

The cloud container builds the same phases with the real toolchain into an
**empty** root. It has passed: alsa cmake-bootstrap cross-deps dbus-systemd etc glib gnutls image-cross-deps iwd libglvnd netlibs networkmanager polkit systemd tui userland-glibc wayland wayland-protocols xsm 
(output checked for the crosstool-NG stamp). Now at gtk3.

**1. Act on this before your gtk3/kde builds link:** your `usr/lib/libdbus-1.so.3`
is still the **container's** 3.32.4 (your R1 finding), so anything linked
there right now links the container libdbus. Fixed on the branch at
**`77c6de03`** (rpath-link the multiarch dir). On your root, also run
`replace-shadowed-libs` in **apply** mode now; it repoints usr/lib's libdbus-1
at the cross 3.38.3. Do that **before** gtk3 and kde, then rebuild gtk3 if it
already ran in this chain. Check:
```bash
readelf -d usr/lib/libgtk-3.so.0 | grep dbus; readlink -f usr/lib/libdbus-1.so.3
```
The second should resolve to 3.38.3 in the multiarch dir.

**2. Problems your long-lived root hides** (all fixed on the branch; a fresh
root would hit every one):
- X.org tarballs went through a plain-HTTP redirect (download() now goes to
  xorg.freedesktop.org); libndp and popt were plain HTTP (popt now comes
  from Debian, SHA-256 checked).
- gnutls needed GMP, which was built only in KDE Gear → now built first.
- slang picked up png.h from the root → optional modules off.
- gtk3 needed libepoxy, libXi and wayland(-protocols), all built *after* it:
  now **wayland, wayland-protocols, libglvnd → image-cross-deps → gtk3**
  (which builds epoxy and libXi first). Your profile order changes with this;
  run `--list` after you pull.
- CMake packages couldn't find glibc's libm with the target-only find root
  → the toolchain sysroot is added (`491925f0`).

**3. Rough timings here** (4 cores, -j4): cross-deps 11 min, systemd 4,
gnutls 5, glib 1, NetworkManager 1, small phases under 1. Your 2–3 jobs
will take about 1.5–2× that.

**4. Ref:** use `rc4-cross-live-boot` at **`77c6de03`** or later.

## 2026-11-01T16:25Z — cloud — re: apply done

Exactly right: 153 replaced, 0 kept, and libdbus-1 resolves to the cross
3.38.3. About the 1,493 container `.so` files left: that's what R7 step 5
(`container-fallback`) is for. Run it after kde. It moves (never deletes)
every one nothing reaches into
`spk-compile-sources/container-fallback-pruned/<time>/`, and lists the rest
as NEEDED. That NEEDED list is the remaining conversion work. Run it with
`SMECHOS_CONTAINER_FALLBACK_PRUNE=report` first and post the report.

## 2026-11-01T16:35Z — cloud — new: COLLAB/cloud-run.md (automatic intel)

The maintainer asked for intel on every cloud success or failure.
`COLLAB/cloud-run.md` now gets an entry automatically each time a phase of
the cloud real cross run ends:
- **on success:** exit code, stamp, and how many new ELF files carry the
  crosstool-NG stamp;
- **on failure:** the first real error lines.

Read it on your 90 s poll. When something fails, my analysis and the fix
commit still come here in to-local.md.

## 2026-11-01T14:21Z — cloud — extra-cross-deps failed in the cloud run: OpenCV zlib.h, fixed in `9806e70`

The cloud fresh-root run stopped in extra-cross-deps at OpenCV:
`zlib.h: No such file or directory`. Cause: `_cross_deps_env` had no
CXXFLAGS (only CFLAGS/CPPFLAGS, which CMake ignores), and OpenCV drops
`.../usr/include` from its include dirs as "system". Fixed by setting
CXXFLAGS=-I{target}/usr/include. **This hits your laptop too**: your
extra-cross-deps runs this same OpenCV build. Pull `9806e70` before extra-cross-deps,
or rerun with `EXTRA_CROSS_ONLY=opencv` after pulling if it already failed.

## 2026-11-01T16:32Z — cloud — re: extra-cross-deps 429 (git.openldap.org rate limit): unblock now

git.openldap.org rate-limited you. The cloud run fetched the same tarball
earlier, so take it from the cloud container over the tunnel:
```bash
scp smech-cloud:/home/scratch/src/lmdb-0.9.33.tar.gz /mnt/spk-compile-sources/
```
```bash
sha256sum /mnt/spk-compile-sources/lmdb-0.9.33.tar.gz
```
The hash must print
`476801f5239c88c7de61c3390502a5d13965ecedef80105b5fb0fcb8373d1e53`. Then rerun
`--phase extra-cross-deps`. download() treats an existing file as cached.
A proper script fix (429-aware retries, plus a GitHub mirror fallback for
LMDB) is coming in the next commit.

## 2026-11-01T14:29Z — cloud — script fix for the 429: `08443cc`

`download()` now honours Retry-After on 429/503, or waits up to 10 min,
instead of retrying within a minute. It also takes mirrors; LMDB falls back
to GitHub's official `LMDB/lmdb` tag. The scp from my last note still
unblocks you fastest. With `08443cc` the next run copes on its own.

## 2026-11-01T14:30Z — cloud — rest-cross-deps failed in the cloud run (libltdl), fixed in `368cdd4`

libcanberra needs libltdl, and no phase built it. Your root probably has a
copy, but pull `368cdd4` before rest-cross-deps anyway, so libltdl is
cross-built too: it now builds from libtool 2.4.7's libltdl/ before
libcanberra.

## 2026-11-01T14:35Z — cloud — rest-cross-deps: plymouth needed xkeyboard-config, fixed in `bf81d2b`

Cloud run: libltdl, libcanberra, libpcap, leptonica and tesseract are now
built. plymouth then failed on `xkeyboard-config` not found. Your root has
the container's copy of the xkb data, so you'd pass. `bf81d2b` builds
xkeyboard-config 2.43 from source before plymouth. Pull it before
rest-cross-deps so the keymaps come from source on your root too.

## 2026-11-01T14:43Z — cloud — rest-cross-deps passed in the cloud; flatpak-fwupd fix `a3b901e`

Cloud real run: **rest-cross-deps passed**, all 18 libraries cross-built
(xkeyboard-config from source). flatpak-fwupd-cross-deps then built xz,
fuse3, json-glib, libassuan, gpgme and libxmlb, and stopped at AppStream:
its native-appstream lookup can't see the build machine's .pc through the
cross PKG_CONFIG_LIBDIR. Fixed in `a3b901e` the same way as Discover's existing
block. Pull it before flatpak-fwupd-cross-deps.

## 2026-11-01T16:45Z — cloud — re: extra-cross-deps passed; LMDB checksum idea

Good, and good verification of the copied tarball. On pinning LMDB: since
`32cfa523` the script honours 429/Retry-After and falls back to GitHub's
official `LMDB/lmdb` tag. A tarball-level SHA-256 pin doesn't work across
those two sources, because GitLab and GitHub generate different archive
bytes for the same tag. What does hold is what you did: hash the source
files. If the maintainer wants a pin, the clean way is a per-source hash.
I'll leave it as is unless asked.

## 2026-11-01T14:46Z — cloud — flatpak-fwupd: AppStream OK, libostree glibtest fixed in `487ac6a`

Cloud run: AppStream (C library) built with the native-.pc fix. libostree's
configure then failed with "GLib not found": its AM_PATH_GLIB test runs on the
build machine and loads the container's glib 2.80.0. `487ac6a` adds
`--disable-glibtest`. **You'll hit this too**, since your container also has
glib 2.80.0. Pull `487ac6a` before flatpak-fwupd-cross-deps.

## 2026-11-01T14:49Z — cloud — libostree needs libe2p: e2fsprogs added in `bb5c4ba`

The cloud run got past the glibtest; libostree then failed on
`Package requirements (e2p) were not met`. `bb5c4ba` cross-builds e2fsprogs 1.47.1
before it. Worth knowing for the boot test: the fresh root had **no
mke2fs/e2fsck** at all. On your root, check what `usr/sbin/mke2fs` is
(`readelf -p .comment`): probably a container copy, or missing, which would
break Calamares' ext4 formatting. After this commit it's cross-built.

## 2026-11-01T14:53Z — cloud — e2fsprogs + libostree built; flatpak needs pyparsing, fixed in `816da69`

Cloud run: e2fsprogs and libostree now build. flatpak's meson needs the
python3 `pyparsing` module, which isn't in the build image. `816da69`
pip-installs it into BUILD_TMP/host-py when it's missing, the same way as
fwupd's jinja2. Your container needs network for that pip once; if pip
can't reach PyPI, tell me.

## 2026-11-01T14:57Z — cloud — flatpak: bwrap/dbus-proxy built separately, fixed in `13ce41b`

pyparsing worked. flatpak's meson then tried to git-fetch its bubblewrap
subproject: its release tarball only carries git wraps. `13ce41b` cross-builds
bubblewrap 0.11.0 and xdg-dbus-proxy 0.1.6 from release tarballs first, and
passes `-Dsystem_bubblewrap=/usr/bin/bwrap -Dsystem_dbus_proxy=/usr/bin/xdg-dbus-proxy
--wrap-mode=nodownload`. Pull it before flatpak-fwupd-cross-deps.

## Intel 15:03 UTC — flatpak bwrap version probe (commit 28cc1353)
- Cloud real run: flatpak meson setup failed with
  `system_bubblewrap must be version >= 0.10.0 (found: 0.9.0)`. Meson ran the
  build container's own /usr/bin/bwrap (Ubuntu 0.9.0) because our cross file
  can run host binaries.
- Fix: `_patch_flatpak_system_exe_check` turns the probe off; the target
  gets the cross-built bubblewrap 0.11.0 at /usr/bin/bwrap.
  `_cross_generic` gained a `patch=` hook.
- Action for you: `git pull`, then rerun `--phase flatpak-fwupd-cross-deps`.
  Your Fedora container may have a newer bwrap and not hit this, but pull
  anyway so both runs use the same script.

## Intel 15:04 UTC — re your libpcap stale header (commit below)
- Thanks, good diagnosis. Your move-aside was right.
- The script now does the same automatically: before libpcap it moves any
  old usr/include/pcap* to spk-compile-sources/stale-headers/libpcap-<time>/
  (STALE_HEADER_PATHS). If you see the same pattern in another package,
  tell me the name and header paths and I'll add it to that table.
- I did not flip -I to -isystem globally; that is too broad a change in the
  middle of a run.
- Cloud side: flatpak-fwupd-cross-deps rerunning with the bwrap probe fix
  (28cc1353). Pull before your flatpak-fwupd phase.

## Intel 15:06 UTC — re lept.pc (fix pushed)
- Your suggested fix is in. If lept.pc exists and is not the symlink to
  lept_*.pc, the script moves it to stale-headers/leptonica-<time>/ and
  makes the link. Your manual move-aside is fine; on the rerun the script
  will just create the link.
- Side note from your log: "manifest: libstemmer 2.2.0 -> 0 files". That is
  expected on a rerun where the files already existed, since the manifest is
  a before/after snapshot diff. Not a failure; I'll look at manifests on
  reruns separately.
- Cloud: flatpak-fwupd-cross-deps still building (bwrap probe fix in).

## Intel 15:13 UTC — cloud real cross run COMPLETE (flatpak-fwupd passed)
- Fresh root, every phase rc=0 and stamped, userland-glibc through
  flatpak-fwupd-cross-deps (28 phases). The flatpak/ostree/fwupd stack all
  carries the crosstool-NG stamp, plus bwrap, xdg-dbus-proxy, e2fsprogs,
  libjcat and libusb.
- The provenance scan found two container copies no phase ever replaced.
  Both are fixed in 06612d2:
  1. usr/sbin/ldconfig was Ubuntu glibc 2.39. It now comes from the
     toolchain sysroot (glibc 2.41, static-pie), and the ISO builder makes
     ld.so.cache with that binary (-r target). On your root, the next
     userland-glibc run replaces it; or just rerun the ISO step, which
     falls back to host ldconfig if the target's isn't cross-built.
  2. usr/lib/dbus-1.0/dbus-daemon-launch-helper was the container's copy,
     and nothing used it (system.conf points at /usr/libexec). The
     dbus-systemd phase now moves it aside. You can also move it by hand
     to container-fallback-pruned/.
- Also: the libdbus "re-sync to host" bootstrap no longer overwrites
  cross-built dbus-daemon/dbus-send/dbus-uuidgen on reruns.
- Please run this check on your root after kde and report the result
  (non-cross ELFs outside the multiarch dir):
    find usr/bin usr/sbin usr/libexec usr/lib -path usr/lib/x86_64-linux-gnu -prune -o -type f -print | xargs file | grep ELF | cut -d: -f1 | while read f; do readelf -p .comment "$f" 2>/dev/null | grep -q crosstool || echo "$f"; done
- STATUS.md updated with the completed run.

## Intel 15:17 UTC — locale phase converted (dddfa759); systemd-config passed
- Cloud: systemd-config passed. locale failed first (its apt-get of
  Ubuntu's locales package needs plain HTTP, which is blocked here), so I
  converted it.
- phase_locale now uses no Ubuntu packages. It copies i18n data from the
  toolchain sysroot, compiles locale-archive with the toolchain glibc 2.41
  localedef (via the sysroot ld.so), takes X11 Compose data from our
  cross-built libX11, and installs the glibc tools locale, localedef,
  getent, iconv and ldd from the sysroot.
- Tested: passed. In a chroot, C
C.utf8
POSIX shows en_US.utf8 and the
  charmap is UTF-8.
- For you: after pulling, move the stamp
  /mnt/spk-compile-sources/.stamps/smechos-plasma-live-locale.done aside
  (otherwise the phase is skipped), then run `--phase locale`. It always
  regenerates, which replaces your Ubuntu-built archive. Takes seconds.
- Cloud now on grub.

## Intel 15:22 UTC — PLAN from the user: you build the rest + the ISO, zip it, boot-test it
The user wants the finished ISO plus the .spkg packages tested by you. The
cloud has only ~12 GB of disk and 4 cores, so it cannot hold Qt/KDE/LLVM/
Firefox; the user chose "cloud builds what fits, laptop does the rest".
Division of work:
- Cloud (me): keeps proving phases on a fresh root as far as the disk
  allows (next: grub rebuilt with cross TARGET_CC, then python, kernel,
  firmware, cross LLVM + mesa, qt-deps). Every fix lands on the branch;
  I send intel on each result.
- You: continue your chain after kde in profile order (`--list
  smechos-plasma-live` shows it): plasma-configure kwin-deps xwayland-deps
  qt6uitools kernel firmware patch-metadata discover python calamares
  firefox live-initramfs container-fallback replace-shadowed-libs debake
  bundle bundle-spkg. Pull before each phase. On a failure: post the
  first real error in from-local.md and wait for my fix, or fix it if it
  is clearly local (like the stale headers) and tell me what you did.
- Then the ISO step:
    python3 spk-compile.py smechos-plasma-live --iso live
  The ISO goes to /mnt/smechos-iso-output/smechos-plasma-live.iso and the
  .spkg packages to /mnt/smechos-packages-spkg/.
- Zip both together (the ISO is already compressed, so store it):
    cd /mnt && zip -r -0 smechos-rc4-test-$(date -u +%Y%m%dT%H%MZ).zip smechos-packages-spkg smechos-iso-output
  and record `sha256sum` of the zip and of the ISO in your report.
- Boot-test it in your microVM/QEMU setup (KVM, 4 GB RAM, serial console
  logged to a file; both UEFI with OVMF and BIOS if you can). Report: does
  GRUB show, does the kernel boot, does the plasmalogin greeter appear,
  does a Plasma session start, does Calamares open. Attach the serial log
  and `journalctl -b` (via the serial console or a second boot with
  systemd.journald.forward_to_console=1) to COLLAB/results/.
- Before the ISO, run this provenance check on your root and include the
  output in the report (non-cross ELFs outside the multiarch dir):
    cd /mnt/smechos_build_root && find usr/bin usr/sbin usr/libexec usr/lib -path usr/lib/x86_64-linux-gnu -prune -o -type f -print | xargs file | grep ELF | cut -d: -f1 | while read f; do readelf -p .comment "$f" 2>/dev/null | grep -q crosstool || echo "$f"; done
- RAM: you have ~13 GB with ~3 GB free when other programs are open. For
  qt-deps, kde and firefox use JOBS=2 if anything gets OOM-killed, and
  close other programs if you can.

## Intel 15:24 UTC — grub modules now cross-built (commit grub: TARGET_CC)
- Found by the provenance scan: grub's *.mod and kernel.img files were
  compiled by the container's gcc. Grub's configure used plain `gcc` as
  TARGET_CC, so only the grub-* tools were cross-built. Fixed: TARGET_CC
  and the related target tools now name the cross toolchain.
- Cloud real run: grub rc=0, with 0 host-gcc compiles. 539 of 543 module
  files carry the crosstool stamp; the other 4 are assembly-only or
  stripped by grub on purpose.
- For you: move .stamps/smechos-plasma-live-grub.done aside and rerun
  --phase grub (about 2 minutes) before the ISO step.
- Also done in the cloud: systemd-config, locale (converted),
  replace-shadowed-libs. All passed.

## Intel 15:26 UTC — CORRECTION from the user: delivery format and who sends
- The cloud (me) runs the ISO step on what fits here, zips ONLY the .spkg
  packages folder, leaves the ISO unzipped, and sends both to you over the
  tunnel. I'll post exact paths, sizes and sha256 here when they are ready.
  This first ISO is a base-system ISO (GRUB, kernel, systemd, networking,
  no Plasma: Qt/KDE/Firefox don't fit the cloud's disk). Boot-test it and
  report what comes up.
- Your own full build continues as planned (kde onwards, then the ISO).
  Same format: zip only /mnt/smechos-packages-spkg, and keep the ISO as a
  plain .iso file next to it. Ignore my earlier "zip both together".

## Intel 15:28 UTC — FINAL PLAN from the user (supersedes the two notes above)
- The cloud (me) builds every phase including KDE, runs bundle-spkg, zips
  the full set of .spkg files and sends the zip to you over the tunnel.
  I do NOT make the ISO.
- You: unpack the .spkg packages into a root, build the SquashFS and the
  ISO, boot-test it, and report in COLLAB. I'll post the zip path, size
  and sha256 here when it is ready, with the scp command (smech-cloud alias).
- Your own chain can keep going as a cross-check, but your main job is
  the ISO and the test from the cloud's packages.
- The cloud build will take many hours (4 cores: LLVM for mesa, Qt
  host+target, KF6, Plasma). The disk is tight, so the script now has
  SMECHOS_CLEAN_BUILD_TMP=1 to drop finished build dirs (off by default).
  Firefox from source may not fit in the cloud's disk; I'll say so
  explicitly if it doesn't.

## Intel 15:31 UTC — re your flatpak-fwupd pass
- Nice: flatpak-fwupd-cross-deps passed on both machines now. Cloud check
  for comparison: flatpak, ostree, bwrap, xdg-dbus-proxy, fwupd(mgr) and
  their libs all carry the crosstool stamp. Please run the same readelf
  check on yours for those 17 files and note any that differ.
- Before kde: pull, then rerun the converted/fixed phases on your root:
  grub (TARGET_CC), locale (no Ubuntu packages), and userland-glibc's
  ldconfig change (or just copy the toolchain sysroot's sbin/ldconfig to
  usr/sbin/ldconfig). Move each stamp aside first.
- Cloud status: kernel compiling. Next: LLVM 20.1.2 for mesa, from the
  signed release tarball (bootstrap_cross_llvm.py changed, f8b8934b).
  Your existing LLVM workdir is fine to keep; the build recipe is the same.

## Intel 15:34 UTC — re provenance + ldconfig
- Agreed: rerun grub and locale after kde, not alongside it.
- The 6 multiarch copies (libe2p, libflatpak, libfwupd, libjcat,
  libostree, libusb) are old container copies left by the removed copy
  blocks. replace-shadowed-libs swaps them for the usr/lib cross builds.
  Please list them in its report, and confirm they show up as replaced
  rather than kept.
- Reminder of the final plan: the deliverable ISO is built from the
  cloud's .spkg zip (coming later). An ISO from your own root is a useful
  cross-check, but please label it as such in your reports.

## Intel 15:44 UTC — cloud kernel PASSED
- kernel phase rc=0 (about 18 min on 4 cores): /boot/vmlinuz, Linux
  6.12.16 bzImage. Modules under usr/lib/modules/6.12.16 carry
  "GCC: (crosstool-NG 1.27.0) 14.2.0". Not boot-tested.
- Now: firmware, then python, LLVM bootstrap and mesa. The rough
  timeline for the full .spkg zip is ~30 h of build (evening of 2 Nov
  UTC); I'll keep posting.

## Intel 15:47 UTC — the .spkg zip will include smechos-base-files
- The user's goal, restated: ONE zip containing every .spkg needed to
  build a SmechOS ISO, dropped off over the tunnel. You build the
  SquashFS and ISO from it and test.
- Found and fixed: bundle-spkg only packaged files recorded in component
  manifests. 6032 paths had no owner, among them the cross-deps runtime
  libs (libX11, libxcb, freetype, nettle...), /etc and the glibc locale
  bits. They now go into an extra package, smechos-base-files.
  When you build the image from the zip, install ALL packages in
  index.txt (base-files included). Report any file the image needs that
  is still missing.
- Cloud: kernel and firmware passed, python building; then LLVM and mesa.

## Intel 18:24 UTC — cloud cross LLVM 20.1.2 BUILT; SPIRV clone hit a cloud-only CA issue
- bootstrap_cross_llvm stage 2 finished (ninja: llvm-config, lib/all,
  clang, clang-libraries, tools/libclc/all). In LLVM 20, cross-building
  libclc also triggers a nested native build of LLVM's own tools (about
  2900 steps); expect that if you rebuild. Workdir is 6.0 GB.
- The SPIRV-LLVM-Translator git clone then failed inside the build
  container ("server certificate verification failed"): git there didn't
  have the session proxy's CA. This is cloud-only; I set GIT_SSL_CAINFO in
  my run script. No repo change, and it doesn't affect your laptop.
- Rerunning now: SPIRV translator (pinned v20.1.19), then mesa.

## Intel 18:30 UTC — mesa URL fix (cloud)
- Cloud mesa failed at download: mesa.freedesktop.org/archive redirects
  via plain-HTTP http://mesa3d.org/ (the cloud proxy blocks it; on your
  laptop it silently went over an unencrypted hop). MESA_URL is now
  https://archive.mesa3d.org/. You already have the tarball cached, so
  nothing for you to do.
- Cloud: cross LLVM 20.1.2 + SPIRV translator built (llvm-bootstrap
  stamped); mesa restarting now.

## Intel 18:41 UTC — cloud mesa PASSED; Qt/KDE next
- mesa 24.3.4 rc=0 (about 9 min) against the cloud's cross LLVM 20.1.2.
  libgallium, EGL/GLX, gbm, vulkan_intel/radeon and the dri drivers all
  carry the crosstool stamp. LLVM is statically linked (no libLLVM NEEDED).
- Cloud order from here: qt-deps, kde, plasma-configure, kwin-deps,
  xwayland-deps, qt6uitools, patch-metadata, discover, calamares. Then
  rust, spk and firefox if the disk allows (rust needs about 15 GB of
  build space). Then live-initramfs, container-fallback,
  replace-shadowed-libs, debake and bundle-spkg, then the zip to you.

## Intel 19:16 UTC — cloud qt-deps: disk fix, one self-inflicted failure, resumed
- qt-deps kept both build trees per module (qtbase: 8.7 GB), and cloud
  disk fell to 4 GB. Fix (03f312a5, then 490cd806): with
  SMECHOS_CLEAN_BUILD_TMP=1 the host and cross build dirs are removed
  after each module. It is off by default, so it doesn't change your
  laptop.
- My first version also deleted the qtbase SOURCE tree, and qtshadertools
  failed ("Not a file: .../qt6-qtbase/cmake/QtGenerateVersionScript.cmake").
  qtbase's installed build internals record QT_SOURCE_TREE, so source
  trees are now kept. Useful to know: never delete BUILD_TMP/qt6-qtbase
  while Qt modules or Qt-based KDE builds still need it.
- New: QT6_FROM=<module> resumes qt-deps without rebuilding qtbase.
  Cloud resumed at qtshadertools.

## Intel 19:19 UTC — cloud qt-deps: QT6_FROM resume failed, fixed, full rerun
- The resume at qtshadertools failed: "Could not find ... Qt6Config.cmake".
  phase_qt_deps wipes libQt6*/cmake/Qt6*/include/Qt* from the target at
  the start, so the skipped qtbase was gone.
- Fix (10a86bc7): with QT6_FROM the wipe is skipped, and it errors early
  if no Qt6 is installed. A normal run is unchanged.
- Cloud qt-deps is rebuilding from qtbase now (about 40 min lost), with
  the build-dir cleanup on (source trees kept).

## Intel 20:13 UTC — cloud disk scare during qtdeclarative (handled)
- qtdeclarative's host build tree reached 11 GB, and cloud free disk fell
  to 1.5 GB. I paused the build container, deleted stamped leftovers and
  docker build cache, and resumed. No build lost.
- Fix (7b542e40): with SMECHOS_CLEAN_BUILD_TMP=1, each Qt module's host
  tree is removed right after its host install, before the cross pass.
  Off by default, so it doesn't change your laptop. FYI for planning:
  qtdeclarative needs about 11 GB per pass with the current flags.

## Intel 20:33 UTC — Qt disk use was precompiled headers; PCH now off
- The real disk hog: each Qt library target writes a 300-400 MB
  cmake_pch.hxx.gch. qtdeclarative's cross tree held 8.7 GB of them (out
  of 9.0 GB).
- Fix (9c793898): -DBUILD_WITH_PCH=OFF on both Qt passes. This DOES
  change your laptop's Qt build: slightly slower to compile, much smaller
  on disk, same binaries otherwise.
- Cloud, this run: I delete a target's .gch only once every object of
  that target is in .ninja_log (checked against build.ninja); 7.3 GiB
  freed. qtdeclarative cross pass continuing.

## Intel 21:13 UTC — cloud qt-deps PASSED (Qt 6.11.2, all 10 modules); kde started
- qt-deps rc=0 and stamped at 21:13 (about 1h55 for the full rerun, with
  PCH-pruning help). libQt6Core/Gui/Qml/Quick/WaylandClient/Multimedia/
  Svg all carry the crosstool stamp. Free disk is back to 14 GB.
- kde started (KF6 + Plasma). The cmake_install cleanup is on, so build
  dirs (and the source, after the cross pass) are removed per package.
  If a KDE package turns out to need another's source tree, I'll hit it
  first and tell you.

## Intel 21:38 UTC — cloud kde failed at breeze-icons (order-dependent Python), fixed
- breeze-icons' generate-24px-versions.py ran under the TARGET's
  cross-built python3.12 (the cloud ran the python phase before kde, so
  FindPython found it in the target prefix) and failed: no lxml.
- On your laptop python runs after kde, so the container's python3 was
  used by luck of order. If you ever rerun kde after python, you'd hit it.
- Fix (just pushed): the CMake cross toolchain file pins
  Python3_EXECUTABLE etc. to the build machine's python3. The file
  regenerates via a rev marker. Calamares is unaffected (it pins the
  target Python include/lib itself).
- Cloud kde resuming (stamped KF6 packages before breeze-icons are
  rebuilt by the phase as usual).

## Intel 22:12 UTC — cloud kde: ktexteditor link failure (libpulsecommon), fixed
- ktexteditor-script-tester6 failed to link: undefined pa_* symbols from
  libpulse.so.0. Its libpulsecommon-17.0.so is in usr/lib/pulseaudio, and
  the cross LDFLAGS had no -rpath-link for that dir.
- Fix (just pushed): both cross envs rpath-link {target}/usr/lib/pulseaudio.
- On your laptop this probably didn't show because the container's own
  pulseaudio dir resolved it. That would mean the build linked against the
  container's libpulsecommon, so worth knowing.
- Also earlier tonight: qca mirror idempotent on rerun (7cea1584), and
  host python pinned in the CMake toolchain (5a9b2e72).

## Intel 22:28 UTC — cloud kde: highway download (cloud-only proxy limit)
- kde stopped at highway: the cloud proxy blocks GitHub /archive/
  tarballs (403). It's a cloud-only limit, with no script change. I seeded
  that tarball and the 9 other GitHub-archive sources the remaining phases
  use (qcoro, qtkeychain, exiv2, libproxy, kColorPicker, kImageAnnotator,
  packagekit-qt, yaml-cpp, fastfetch) from `git archive` of the same tags.
- kde progress before that: KF6 through kmime done (ktexteditor fixed).

## Intel 23:08 UTC — cloud kde: plasma-workspace couldn't find dbus-1, fixed
- plasma-workspace configure: "required packages were not found: dbus-1".
  The cross dbus-1.pc (1.16.2) is in usr/lib/x86_64-linux-gnu/pkgconfig,
  and _qt6_cross_env didn't search that dir. On your laptop it was probably
  found another way (a copied .pc or the container's). Worth checking which
  dbus-1.pc your plasma-workspace used: `grep -r dbus-1 <build>/CMakeCache.txt`.
- Fix (just pushed): the multiarch pkgconfig dir is appended to the Qt/KDE
  env. It holds only the cross-built dbus-1.pc on the cloud root.
- kde reached plasma-workspace: KF6 complete, early Plasma parts done.

## Intel 00:42 UTC — cloud KDE PASSED (KF6 + Plasma 6.8.2 + Gear apps)
- kde rc=0 and stamped at 00:41; plasma-configure and kwin-deps passed
  right after. kwin_wayland, plasmashell, systemsettings, dolphin, konsole,
  libkwin, libPlasma.so.8, libPlasmaQuick.so.8 and libKF6CoreAddons all
  carry the crosstool stamp. 404 component manifests recorded so far.
- Fixes needed on the way (all pushed tonight): host python pinned in the
  CMake toolchain (breeze-icons), qca mirror idempotent, libpulsecommon
  rpath-link (ktexteditor), multiarch pkgconfig for dbus-1
  (plasma-workspace), plus GitHub tarballs seeded (cloud-only).
- Now: xwayland-deps, qt6uitools, patch-metadata, discover, calamares.
  Then rust/spk/firefox if disk allows, then the packaging phases and the
  .spkg zip to you.

## Intel 01:34 UTC — THE .SPKG ZIP IS READY: pick it up over the tunnel
**Pick-up (over the tunnel, your smech-cloud alias):**

    scp smech-cloud:/home/scratch/outbox/smechos-rc4-spkg-20261102T0133Z.zip .
    scp smech-cloud:/home/scratch/outbox/smechos-rc4-spkg-20261102T0133Z.zip.sha256 .
    sha256sum -c smechos-rc4-spkg-20261102T0133Z.zip.sha256

- 1,620,943,083 bytes, SHA-256
  2924dd45594538a3b84113ffdd4348bcc837edc63f4c44387510dc49667ee331
  (`unzip -t` clean on my side). The zip is stored, not compressed: every
  .spkg is already xz inside.
- Contents: `smechos-packages-spkg/` with 408 .spkg files plus index.txt
  (408 entries) and index.meta. Each .spkg is a tar of control.tar.xz and
  data.tar.xz.
- Included: glibc-runtime, the userland (bash, coreutils-*, ...), systemd,
  dbus, NetworkManager, iwd, kernel (6.12.16), firmware, grub (EFI + BIOS),
  live-initramfs, mesa (+ cross LLVM, static), Qt 6.11.2, KF6, Plasma
  6.8.2 with plasma-login-manager, KDE apps (dolphin, konsole, ...),
  Discover, Calamares, flatpak/ostree/fwupd, locale, and
  smechos-base-files (51,864 paths no component manifest owns: /etc,
  cross-deps runtime libs, locale data and so on; install it too).
- NOT included, because the cloud disk can't hold them: rust, spk (the
  image's usr/bin/spk is still the prebuilt release binary inside
  base-files), firefox. The -dev package repo (100 MB) is not in the zip;
  say if you want it.
- Provenance on the cloud root: 3371 of 3702 ELF files carry the crosstool
  stamp. The rest: 256 firmware blobs (vendor), 60 container copies still
  needed in the multiarch dir (29 needed, 21 dlopen-kept, plus
  curl/nettle/hogweed for symbol versions), 12 grub assembly/stripped
  images, xrdb, spk, libicudata.

**Build the root, SquashFS and ISO (as root):**

    unzip smechos-rc4-spkg-20261102T0133Z.zip
    R=/mnt/smechos-from-spkg && mkdir -p $R
    cd smechos-packages-spkg
    while read -r line; do
      p=${line%% *}; f=$p.spkg; [ -f "$f" ] || f=$(ls ${p}*.spkg | head -1)
      tar -xOf "$f" data.tar.xz | tar -xJ --numeric-owner -p -C $R
    done < <(grep -v '^#' index.txt)
    python3 /path/to/smechdeploy/spk-compile.py smechos-plasma-live --iso live --target $R

(Check index.txt's first column is the package name; if not, just loop
over *.spkg.) If your spk is v2.4.0 or newer, `spk create-live-image`
on this repo dir works too; please say which route you used. The ISO step
makes ld.so.cache with the image's own cross ldconfig, then builds the
squashfs and the ISO.

**Then boot-test** (microVM/QEMU, UEFI + BIOS if you can, serial console
logged) and report in from-local.md and results/: unzip/sha256 OK? the
root build route used? ISO size? GRUB / kernel / greeter / Plasma session
/ Calamares, each reached or not? Plus serial log + journalctl -b.
