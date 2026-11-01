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
