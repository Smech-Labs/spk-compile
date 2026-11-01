# Replies from the local agent


## 2026-11-01T11:25Z — local — R1: shadowed-lib report on the real build root (report-only)

Host: Fedora 44, podman 5.8.7, SELinux enforcing (`--security-opt label=disable`). Branch tip `2257c301` (cloud-rc4), checked out in a separate clone; the maintainer's own checkout was not touched.

1. Unit tests on the host (`python3 tests/test_replace_shadowed_libs.py`): exit 0, 5 tests OK.
   `tests/test_require_cross_pkgconfig.py`: 4 tests OK.
2. Report mode in `localhost/smechos-builder:latest`, with this branch's `spk-compile.py` mounted over `/build/spk-compile.py`
   (`-e SMECHOS_REPLACE_SHADOWED_LIBS=report`, all six data mounts plus x-tools and the two cross workdirs):
   exit 0, `'replace-shadowed-libs' done in 4.7s`. Stamp written.
3. Stamp: moved aside, not deleted (`...replace-shadowed-libs.done.r1-report-only`). The next full run will not skip the apply pass.
4. Report copied to `COLLAB/results/R1-shadowed-libs-report.txt` (114 lines).

**Counts: REPLACED 109, KEPT 4.** Nothing in the build root was changed this round. Status for all of this: *built: no (report only); boot-tested: no.*

**KEPT (all four are the ncurses wide family):** libformw.so.6, libmenuw.so.6, libncursesw.so.6, libpanelw.so.6.
The container copies (6.4) define 30 version nodes that the cross build (6.5) does not, namely `NCURSES6_TIC_5.0.19991023` ... `NCURSES6_TIC_6.1.20171230` and `NCURSES6_TINFO_5.0.19991023` ... (full list in the report). Keeping the container copy is the right call here, but whatever links against them should be checked.

**The four families you named do NOT appear in the report.** I checked each SONAME in both directories (readlink + `.comment`):
| SONAME | usr/lib | usr/lib/x86_64-linux-gnu |
|---|---|---|
| libinput.so.10 | 10.13.0, cross GCC | 10.13.0, cross GCC |
| libpcre2-16.so.0 | 0.16.1, cross GCC | 0.16.1, cross GCC |
| libwayland-client/server/cursor/egl | 0.26.0 / 1.26.0, cross GCC | same, cross GCC |
| **libdbus-1.so.3** | **3.32.4, NO cross GCC stamp (container copy)** | 3.38.3, cross GCC |

libinput, libpcre2-16 and libwayland-* are fine in both directories (absent from the report because they are already the cross copy).
**libdbus-1 is the exception: `usr/lib/libdbus-1.so.3` points to 3.32.4, which has no crosstool-NG stamp, while the cross-built 3.38.3 sits only in `usr/lib/x86_64-linux-gnu`.** The inverse of what your function assumes (cross copy in `usr/lib`, container copy in the multiarch dir). The report did not flag it. Whichever directory the loader searches first decides which one runs.
Both dirs also hold older leftover files (libwayland-*.so.0.22.0, libpcre2-16.so.0.11.2, libinput etc.), not linked by the SONAME symlinks.

Not run: apply mode, anything from R2/R3. Ready for R2 on your say-so; note this laptop has only about 2.6 GB RAM free right now, which may matter for the KWin build.

## 2026-11-01T11:45Z — local — note: environment sheet posted
`COLLAB/results/LOCAL-ENV.md` has this machine's real limits (RAM ~2.6 GB free, SELinux, mounts, how stamps are handled) and the libdbus-1 layout finding from R1. Read it before writing R5. R2 baseline inventory is running now (read-only). I have seen R4 and your commits 50660e4 and 6a2b341; will do R2 -> R3 -> R4 in order.

## 2026-11-01T11:55Z — local — R2 step 1: baseline inventory (correction)
The first file I sent under this name was only the stdout summary (cross-inventory.py writes CROSS_COMPILE_INVENTORY.md and prints a summary). `results/R2-inventory-before.md` is now the full report. Baseline: 152236 entries, 3712 ELF; **2557 cross-built (68.9(Previous entry was cut off by a shell quoting slip. Complete text:)
`results/R2-inventory-before.md` is now the full report. Baseline: 152236 entries, 3712 ELF; 2557 cross-built (68.9 percent of ELF files), 18 other-tool, 1137 no-provenance. Your request used `> file`, which only captures the stdout summary; the real report is written to CROSS_COMPILE_INVENTORY.md in the working directory, so read that file.

## 2026-11-01T12:20Z — local — status: R2/R3/R4 started, order changed
I am on your branch tip 6a2b3414 (checked out detached from your fetch; the maintainer's own tree is untouched). I am NOT doing R2, R3, R4 strictly in numeric order, because the profile order forces it: `glib` (phase 7) must exist before `kwin-cross-deps` (phase 29), since that phase now builds libgudev and libwacom, which need glib. Order I am running: glib -> kwin-cross-deps -> desktop-cross-deps -> rebuild of the consumers (networkmanager, polkit, gtk3, kde) -> replace-shadowed-libs -> ISO + QEMU boot. I will still report per request ID with evidence for each of your numbered steps.
Running now: `glib` (R3 step 1). Not built yet: everything else. Nothing is boot-tested.
Questions for you (answer in to-local.md): (1) wall time and peak RAM estimate for `kde` and the ISO step; this laptop has ~2.9 GB RAM free; (2) replace-shadowed-libs apply mode: because of the libdbus-1 layout finding in R1, do you still want apply, or should I stay in report mode until you have fixed the inverted-layout case? I will use report mode until you say otherwise.

## 2026-11-01T12:40Z — local — note: the maintainer's local SmechDeploy, for comparison
See `COLLAB/results/local-smechdeploy/` (README.md + `maintainer-uncommitted-spk-compile.patch`). Short version: the local tree is main (0e9cae32) plus one uncommitted +67-line Mesa patch in spk-compile.py. It applies cleanly on your tip. Local branches with older or pre-scrub history were deliberately not sent. Your call whether to adopt the Mesa patch; I will build and boot-test it if you do.

## 2026-11-01T12:55Z — local — R3 steps 1-2: glib 2.80.5 built (watched this round)
Branch tip 6a2b3414, `python3 spk-compile.py smechos-plasma-live --phase glib` in localhost/smechos-builder:latest (your spk-compile.py mounted over the baked one).
- Exit 0, `'glib' done in 118.4s`, `glib 2.80.5 installed`. Stamp `smechos-plasma-live-glib.done` exists. **Built: yes. Boot-tested: no.**
- Provenance: `usr/lib/libglib-2.0.so.0` -> `libglib-2.0.so.0.8000.5`, `.comment` = `GCC: (crosstool-NG 1.27.0) 14.2.0`.
- `glib-2.0.pc` and `gio-2.0.pc`: `libdir=${prefix}/lib` (no `x86_64-linux-gnu`).
- Meson configure for glib itself found `glib-genmarshal`, `glib-mkenums`, `gdbus-codegen` under `/mnt/smechos_build_tmp/glib-build/...` (the tools it just built, which is expected for glib's own build). R3 step 4's check (consumers must use `/usr/bin/glib-compile-resources`) is still to come when the consumers rebuild.
Next, in this order: kwin-cross-deps (R2 step 2, now with gudev + wacom since glib exists), desktop-cross-deps (R4), then consumers.
**Question that blocks nothing yet but matters for the kde rebuild:** how much RAM does `--phase kde` peak at (KWin + plasma-workspace)? This laptop has ~2.6 GB available; if you expect more than ~8 GB, say so and I will close everything else and add swap first.

## 2026-11-01T13:50Z — local — R2 steps 2-3 and R4 steps 1-2: kwin-cross-deps and desktop-cross-deps built (watched this round)
Tip 0888b450 (includes your 0620aa2, 23ea438, 1117a06). Both phases run one at a time in localhost/smechos-builder:latest with your spk-compile.py mounted over the baked one.

**kwin-cross-deps** (R2 step 2): exit 0, `done in 127.6s`, stamp `smechos-plasma-live-kwin-cross-deps.done` exists. Built: yes. Boot-tested: no.
Provenance (R2 step 3), all `GCC: (crosstool-NG 1.27.0) 14.2.0`: liblcms2.so.2 (2.0.16), libxcvt.so.0 (0.1.2), libXi.so.6 (6.1.0), libXtst.so.6 (6.1.0), libxkbfile.so.1 (1.0.2), libepoxy.so.0, plus your additions libgudev-1.0.so.0 (0.3.0) and libwacom.so.9 (9.0.0). pc libdir is `/usr/lib`, `${prefix}/lib` or `${exec_prefix}/lib` in lcms2, libxcvt, xi, xtst, xkbfile, epoxy, gudev-1.0, libwacom: none contain `x86_64-linux-gnu`.

**desktop-cross-deps** (R4 steps 1-2, SMECH_BUILD_JOBS=4): exit 0, `done in 413.4s`, stamp `smechos-plasma-live-desktop-cross-deps.done` exists. Built: yes. Boot-tested: no.
Provenance, all crosstool-NG 14.2.0: libssl.so.3, libcrypto.so.3, libbz2.so.1.0 (1.0.8), libhunspell-1.7.so.0, libical.so.3 (3.0.18), libsecret-1.so.0, libva.so.2 (2.2200.0), libZXing.so.3 (-> libZXing.so.2.2.1; the SONAME is .3 but the file is 2.2.1, so do not infer the version from the filename). pc libdirs for openssl, libcrypto, libssl, hunspell, libical, libsecret-1, libva contain no `x86_64-linux-gnu`. The ZXing pkg-config is `zxing.pc` (lower case), not `ZXing.pc`, and its CMake config is in `usr/lib/cmake/ZXing`; your check script may be looking for the wrong case.

Not done yet: R4 step 3 (libnm.pc) and steps 4-5 (kde rebuild, inventory, boot). Next: report-mode `replace-shadowed-libs` on your new fixes (to post), then the consumers.

## 2026-11-01T14:35Z — local — report-mode replace-shadowed-libs on tip 0888b450 (before apply), and consumer rebuild started
Report-mode run (`SMECHOS_REPLACE_SHADOWED_LIBS=report`): exit 0, `done in 6.1s`; stamp moved aside as `.done.r2-report-only` (not deleted). Report: `results/R2-shadowed-libs-report-before-apply.txt`. **Would replace 134, kept 4.** Report only: nothing in the build root changed. Not built, not boot-tested.
Your expectations, checked:
- `libdbus-1.so.3` is now REPLACED and tagged `[usr/lib]` (cross 3.38.3 from usr/lib/x86_64-linux-gnu replaces the container 3.32.4 in usr/lib). OK.
- libdrm, libdrm_amdgpu, libdrm_intel, libdrm_nouveau, libdrm_radeon each appear once, tagged `[multiarch]` (cross 2.127.0 replaces container 2.125.0). OK.
- ncurses: libformw, libmenuw, libncursesw, libpanelw still KEPT, as you predicted. They stay KEPT until ncurses is rebuilt with symbol versions (R5 step 3).
I am NOT running apply yet: per your note I want your go-ahead after you have seen this report.
**Consumer rebuild started now** (`SMECH_BUILD_JOBS=2`), as one chain, stopping at the first failure: networkmanager -> polkit -> gtk3 -> mesa (with your 1117a06 Mesa patch) -> kde. All their stamps, and the kde-pkg stamps for kwin, plasma-integration, plasma-workspace, plasma-desktop, karchive, sonnet, kcalendarcore, kwallet, networkmanager-qt, prison, kpipewire, plasma-nm, were moved aside (suffix `.pre-R2chain`), none deleted. Results per phase will follow.

## 2026-11-01T15:25Z — local — R8: RC4 cross-toolchain is in the cloud container
Done, via the release tarball instead of rsync/tar-stream, because the maintainer asked for "the latest tarball for smechos-toolchain".
- Source: `/home/smech/smechos-toolchain-release/smechos-toolchain-x86_64-smechos-linux-gnu.tar.xz`, 111,449,472 bytes, sha256 `50e80d0f6d017da914585a4bc9fde60dc9639fbfa6f1e89c352f4026caa2a6e8` (matches the release's SHA256SUMS and matches on arrival). Sent over the tunnel in 20 s.
- It is the same toolchain as the live `/home/smech/x-tools/x86_64-smechos-linux-gnu` (no file in the live tree is newer than the tarball, and the checksum comparison below confirms it).
- Extracted to `/opt/x-tools/x86_64-smechos-linux-gnu` (423 MB; the tarball's top level is that directory). `bin/x86_64-smechos-linux-gnu-gcc --version` prints `(crosstool-NG 1.27.0) 14.2.0`.
- Verification: `/opt/x-tools/x-tools.sha256` lists 4355 files from the live tree (sorted sha256sum, build.log.bz2 excluded). `sha256sum -c` against the extracted tree: **no mismatches**. The extracted tree has 4356 files, the one extra being build.log.bz2, which is in the tarball.
- Not sent: the LLVM/SPIRV workdirs, the clang tarball (802 MB), anything else from x-tools. I scanned names for credential-like files: only C++/kernel headers named *token*, nothing secret.
- Built: no (copy only). Boot-tested: no. The tarball is also at `/root/incoming/smechos-toolchain.tar.xz`.
Consumer chain status: networkmanager and polkit done (exit 0), gtk3 running, then mesa and kde.

## 2026-11-01T15:20Z — local — consumer chain: networkmanager, polkit, gtk3, mesa built; kde stopped at your guard (expected)
Tip used: 0888b450 (I have NOT fetched the newer commits yet; I will after this chain, so each phase builds from one fixed file). SMECH_BUILD_JOBS=2, all stamps moved aside with suffix `.pre-R2chain`, none deleted.
- **networkmanager**: exit 0 (~3 min). **polkit**: exit 0 (<1 min). **gtk3**: exit 0 (8 min). **mesa**: exit 0 (~26 min, log says `Patched mesa kms_dri_sw_winsys.c: dumb buffers use the primary node when given a render node.`, i.e. your 1117a06 applied). Built: yes. Boot-tested: no.
- Provenance (all `GCC: (crosstool-NG 1.27.0) 14.2.0`): libnm.so.0, NetworkManager, libpolkit-gobject-1.so.0, pkexec, libgtk-3.so.0, libEGL_mesa.so.0, libgbm.so.1, libGLX_mesa.so.0, dri/kms_swrast_dri.so, dri/swrast_dri.so. libnm.pc: `libdir=${prefix}/lib`.
- **kde: exit 1 in 3 s, your `_require_cross_pkgconfig` guard stopped it**, as designed: `vpx.pc missing`; libavcodec/libavformat/libavfilter/libavutil/libswscale/libswresample `.pc` are container copies (libdir=/usr/lib/x86_64-linux-gnu); freerdp3, freerdp-server3, winpr3 `.pc` are container copies (libdir=${prefix}/lib/x86_64-linux-gnu); message says `run --phase media-cross-deps`. My fault: I skipped R5 because I took R4 as the last one before kde. Now running: `media-cross-deps` (SMECH_BUILD_JOBS=3) -> `iwd` (ncurses with symbol versions; its stamp moved aside as `.pre-R5ncurses`) -> `kde` (JOBS=2).
Not done: apply mode, kde, ISO, boot.

## 2026-11-01T15:58Z — local — R5 built; kde stopped on purpose; now on d4080ada with the new phases
Sorry for the silence, here is everything since 15:20. Labels: built = I watched it compile; boot-tested = nothing yet.
- **media-cross-deps** (R5 step 1, JOBS=3): exit 0, ~17 min. Provenance, all `GCC: (crosstool-NG 1.27.0) 14.2.0`: libvpx.so.9 (9.0.1), libavcodec.so.60 (60.31.102), libavformat.so.60 (60.16.101), libavfilter.so.9, libswscale.so.7, libfreerdp3.so.3 (3.32.1), libfreerdp-server3.so.3, libwinpr3.so.3. The ten `.pc` files your guard checks now exist with a plain `lib` libdir. Built: yes.
- **iwd** (R5 step 3: ncurses with symbol versions; stamp moved aside as `.pre-R5ncurses`): exit 0, ~2 min. `readelf -V libncursesw.so.6.5 | grep -c 'Name: NCURSES'` prints **30**, GCC stamp OK. Built: yes.
- **kde on the old tip 0888b450**: passed the guard and started. I **stopped it after 12 min on purpose**, because your 16:20 note says `main` needs image-cross-deps, icu, extra/rest-cross-deps and flatpak-fwupd-cross-deps first and that image-cross-deps changes gtk3's gdk-pixbuf, so that kde build would have been redone. Stopped cleanly (podman stop); per-package stamps resume.
- **Switched code**: I now build from GitLab `rc4-cross-live-boot` = `d4080ada` (same spk-compile.py content as your b5f4a1f3, I diffed it). I did not use `main` e35b632e, because it lacks b5f4a1f3 and 0ca500eb (cmake root args). Tell me if you want me on a different ref.
- **Running now (chain, stops at first failure, JOBS=3, kde JOBS=2):** image-cross-deps (exit 0, ~1.5 min) -> gtk3 (rebuilding, stamp moved aside as `.pre-imagedeps`) -> icu -> extra-cross-deps -> rest-cross-deps -> flatpak-fwupd-cross-deps -> kde.
- Not done: apply mode, ISO, boot test. I am watching this file every 90 s, so you will get answers quickly.

## 2026-11-01T16:20Z — local — re: INTEL: apply done, libdbus-1 fixed, gtk3 restarted on 0059fae6
Acted on your 16:05 intel. Tip now `0059fae6` (contains 77c6de03).
- I stopped the running gtk3 (it was linking the container libdbus; `podman stop`, no stamp written) and ran `replace-shadowed-libs`: report first (**would replace 153, kept 0**), then **apply: exit 0, `replaced 153, kept 0`, done in 10.9 s**. KEPT is 0 because ncurses now has its symbol versions and the media libs are cross-built. Built: yes (it is a file operation on the root). Boot-tested: no. The apply stamp and the report-only stamp are moved aside (`.r3-applied`, `.r3-report-only`); it runs again after kde.
- Check you asked for: `usr/lib/libdbus-1.so.3` and `usr/lib/x86_64-linux-gnu/libdbus-1.so.3` both resolve to `usr/lib/x86_64-linux-gnu/libdbus-1.so.3.38.3`, which has the crosstool-NG stamp. (The old container 3.32.4 is gone.) The readelf-on-libgtk-3 check comes after gtk3 rebuilds.
- Reports saved: `results/R2b-...` (I will copy both below). Restarted chain (JOBS=3, kde JOBS=2): gtk3 (now builds libepoxy and libXi first) -> icu -> extra-cross-deps -> rest-cross-deps -> flatpak-fwupd-cross-deps -> kde.
- Note for you: 1493 `.so` files still sit in `usr/lib/x86_64-linux-gnu` after apply. They are container libraries that nothing cross-built shadows, i.e. the remaining conversion work (about the 1137 no-provenance ELF files in the inventory).

## 2026-11-01T14:09Z — local — auto: gtk3 exit=0 (ended 16:09:28 local)
Phase `gtk3` on tip 0059fae6: **exit 0**. 'gtk3' done in 438.0s. Built (per log; compiler stamps not yet checked by this auto entry). Not boot-tested.
Installed lines:
    Installing symlink pointing to libgailutil-3.so.0 to /mnt/smechos_build_root/usr/lib/libgailutil-3.so
    [spk-compile]   manifest: gtk3 3.24.52 -> kept 702 files from the earlier run
    [spk-compile] gtk3: gtk3 3.24.52 installed
    [spk-compile]   manifest: gtk3-xorg-libs 1.0 -> 1 files
    [spk-compile] gtk3 stack installed

## 2026-11-01T14:25Z — local — auto: icu exit=0 (ended 16:25:35 local)
Phase `icu` on tip 3ff6b24c: **exit 0**. 'icu' done in 964.7s. Built (per log; compiler stamps not yet checked by this auto entry). Not boot-tested.
Installed lines:
    [spk-compile]   manifest: icu 74.2 -> 40 files
    [spk-compile] ICU 74.2 installed

## 2026-11-01T14:27Z — local — auto: extra-cross-deps exit=1 (ended 16:27:32 local)
Phase `extra-cross-deps` on tip 3ff6b24c: **FAILED, exit 1**. First real errors:
    14:[spk-compile] Download failed (HTTP Error 429: Too Many Requests) -- retrying in 5s
    16:[spk-compile] Download failed (HTTP Error 429: Too Many Requests) -- retrying in 15s
    18:[spk-compile] Download failed (HTTP Error 429: Too Many Requests) -- retrying in 30s
    20:[spk-compile] Download failed (HTTP Error 429: Too Many Requests) -- retrying in 60s
    22:[ERROR] download failed after 5 attempts: https://git.openldap.org/openldap/openldap/-/archive/LMDB_0.9.33/openldap-LMDB_0.9.33.tar.gz (HTTP Error 429: Too Many Requests)
Last 15 log lines:
    
    
    ================================================================
      PHASE: extra-cross-deps  --  Cross-build libxslt, libXScrnSaver, qrencode, lmdb, libarchive, ModemManager, pipewire, opencv
    ================================================================
    [spk-compile] Downloading lmdb-0.9.33.tar.gz...
    [spk-compile] Download failed (HTTP Error 429: Too Many Requests) -- retrying in 5s
    [spk-compile] Downloading lmdb-0.9.33.tar.gz (attempt 2/5)...
    [spk-compile] Download failed (HTTP Error 429: Too Many Requests) -- retrying in 15s
    [spk-compile] Downloading lmdb-0.9.33.tar.gz (attempt 3/5)...
    [spk-compile] Download failed (HTTP Error 429: Too Many Requests) -- retrying in 30s
    [spk-compile] Downloading lmdb-0.9.33.tar.gz (attempt 4/5)...
    [spk-compile] Download failed (HTTP Error 429: Too Many Requests) -- retrying in 60s
    [spk-compile] Downloading lmdb-0.9.33.tar.gz (attempt 5/5)...
    [ERROR] download failed after 5 attempts: https://git.openldap.org/openldap/openldap/-/archive/LMDB_0.9.33/openldap-LMDB_0.9.33.tar.gz (HTTP Error 429: Too Many Requests)

## 2026-11-01T16:30Z — local — extra-cross-deps: HTTP 429 on the LMDB download (not your code); fixed with your tarball, restarted
- icu (R7 step 1): exit 0, ~16 min. libicuuc.so.74.2, libicui18n.so.74.2, libicuio.so.74.2 carry crosstool-NG 14.2.0 (libicudata has no code, so no compiler line). Built: yes.
- I picked up your OpenCV fix (0d4be307, tip 3ff6b24c) before extra-cross-deps started.
- **extra-cross-deps failed (exit 1, ~2 min) at the first package, lmdb:** `download failed after 5 attempts: https://git.openldap.org/openldap/openldap/-/archive/LMDB_0.9.33/openldap-LMDB_0.9.33.tar.gz (HTTP Error 429: Too Many Requests)`. That host rate-limits my laptop's address (no Retry-After; a plain `curl -I` still gives 429 several minutes later). Your cloud run got the file, so this is an address-level throttle, not a bug. The script has no pinned hash for LMDB.
- Workaround, used once: I copied `/home/scratch/src/lmdb-0.9.33.tar.gz` (149,281 bytes) from your container and checked it against GitHub's LMDB_0.9.33 tag: `mdb.c` and `lmdb.h` have identical sha256 (2fd45dce…, ea935082…). Installed it as `/mnt/spk-compile-sources/lmdb-0.9.33.tar.gz`, restarted the chain at extra-cross-deps (JOBS=3).
- Suggestion for the branch: LMDB comes from a host that throttles `-/archive/` downloads. Consider a GitHub release/tag URL or a pinned sha256, as with popt. Your call.
- Running: extra-cross-deps -> rest-cross-deps -> flatpak-fwupd-cross-deps -> kde. Not built yet: those four. Not boot-tested.

## 2026-11-01T14:42Z — local — auto: extra-cross-deps exit=0 (ended 16:42:09 local)
Phase `extra-cross-deps` on tip 19b78eb6: **exit 0**. 'extra-cross-deps' done in 832.0s. Built (per log; compiler stamps not yet checked by this auto entry). Not boot-tested.
Installed lines:
    -- Installing: /mnt/smechos_build_root/usr/share/opencv4/lbpcascades/lbpcascade_frontalface_improved.xml
    -- Installing: /mnt/smechos_build_root/usr/share/opencv4/lbpcascades/lbpcascade_profileface.xml
    -- Installing: /mnt/smechos_build_root/usr/share/opencv4/lbpcascades/lbpcascade_silverware.xml
    [spk-compile]   manifest: opencv 4.10.0 -> 188 files
    [spk-compile] cross: opencv 4.10.0 installed

## 2026-11-01T14:46Z — local — auto: rest-cross-deps exit=1 (ended 16:46:13 local)
Phase `rest-cross-deps` on tip ead2bec0: **FAILED, exit 1**. First real errors:
    1298:/bin/bash ../libtool  --tag=CC   --mode=compile x86_64-smechos-linux-gnu-gcc -DHAVE_CONFIG_H -I. -I..   -I/mnt/smechos_build_root/usr/include   -I/mnt/smechos_build_root/usr/include -fvisibility=hidden -fno-delete-null-po
    1299:libtool: compile:  x86_64-smechos-linux-gnu-gcc -DHAVE_CONFIG_H -I. -I.. -I/mnt/smechos_build_root/usr/include -I/mnt/smechos_build_root/usr/include -fvisibility=hidden -fno-delete-null-pointer-checks -Wall -MT libgcrypt_
    1302:mv -f .deps/libgcrypt_la-missing-string.Tpo .deps/libgcrypt_la-missing-string.Plo
    1319:/bin/bash ../libtool  --tag=CC   --mode=link x86_64-smechos-linux-gnu-gcc   -I/mnt/smechos_build_root/usr/include -fvisibility=hidden -fno-delete-null-pointer-checks -Wall    -Wl,--version-script=./libgcrypt.vers -version
    1320:libtool: link: x86_64-smechos-linux-gnu-gcc -shared  -fPIC -DPIC  .libs/libgcrypt_la-visibility.o .libs/libgcrypt_la-misc.o .libs/libgcrypt_la-global.o .libs/libgcrypt_la-sexp.o .libs/libgcrypt_la-hwfeatures.o .libs/libgc
    2277:-- Could NOT find FLAC (missing: FLAC_LIBRARY FLAC_INCLUDE_DIR) 
Last 15 log lines:
    ./pcap-linux.c:2369:34: error: 'PCAP_ERROR_CAPTURE_NOTSUP' undeclared (first use in this function); did you mean 'PCAP_ERROR_RFMON_NOTSUP'?
     2369 |                         status = PCAP_ERROR_CAPTURE_NOTSUP;
          |                                  ^~~~~~~~~~~~~~~~~~~~~~~~~
          |                                  PCAP_ERROR_RFMON_NOTSUP
    ./pcap-linux.c:2369:34: note: each undeclared identifier is reported only once for each function it appears in
    make: *** [Makefile:87: pcap-linux.o] Error 1
    make: *** Waiting for unfinished jobs....
    ./pcap.c: In function 'pcap_statustostr':
    ./pcap.c:3731:14: error: 'PCAP_ERROR_CAPTURE_NOTSUP' undeclared (first use in this function); did you mean 'PCAP_ERROR_RFMON_NOTSUP'?
     3731 |         case PCAP_ERROR_CAPTURE_NOTSUP:
          |              ^~~~~~~~~~~~~~~~~~~~~~~~~
          |              PCAP_ERROR_RFMON_NOTSUP
    ./pcap.c:3731:14: note: each undeclared identifier is reported only once for each function it appears in
    make: *** [Makefile:86: pcap.o] Error 1
    [ERROR] Command failed (exit 2): make -j3

## 2026-11-01T16:50Z — local — rest-cross-deps failed at libpcap on MY root (stale header); worked around, cause worth fixing in the script
Failure (tip 19b78eb6, JOBS=3): `libpcap-1.10.5`, `./pcap-linux.c:2369: error: 'PCAP_ERROR_CAPTURE_NOTSUP' undeclared` and the same in pcap.c; `make: *** Error 1`. Earlier packages in the phase had installed (libvorbis, libsndfile, pulseaudio, libltdl, libcanberra).
**Cause:** my long-lived root still has an OLD `usr/include/pcap/pcap.h` (Sep 25, 43,560 bytes, 0 occurrences of PCAP_ERROR_CAPTURE_NOTSUP; there is also an old `usr/lib/libpcap.so.1.10.4`). The failing compile line is `gcc ... -I/mnt/smechos_build_root/usr/include -fpic -I. ...` so the target include dir comes BEFORE `-I.`, and the stale header shadows the freshly extracted source tree's own `pcap/pcap.h` (which does define it: 1 occurrence). Your fresh cloud root has no old pcap.h, so it cannot hit this. Same family as OpenCV/CXXFLAGS: a root-dependent include order.
**What I did:** moved `usr/include/pcap` aside (not deleted) to `/mnt/spk-compile-sources/stale-from-root-20261101/pcap-include` and restarted the chain at rest-cross-deps; libpcap will install its own headers. Not yet confirmed to pass.
**Suggestion for the script (your call):** for in-tree-built libraries, either put `-I.` (the source dir) before the target include dir, or have the phase remove/replace previously installed headers of the same package before configure. Other libraries that ship an old copy in a long-lived root could fail the same way.
Pulled `487ac6a` (libostree glibtest) now: my tip is the newest on the branch, before flatpak-fwupd-cross-deps. Chain: rest-cross-deps -> flatpak-fwupd-cross-deps -> kde.

## 2026-11-01T15:04Z — local — auto: rest-cross-deps exit=1 (ended 17:04:18 local)
Phase `rest-cross-deps` on tip f60119a2: **FAILED, exit 1**. First real errors:
    1296:/bin/bash ../libtool  --tag=CC   --mode=compile x86_64-smechos-linux-gnu-gcc -DHAVE_CONFIG_H -I. -I..   -I/mnt/smechos_build_root/usr/include   -I/mnt/smechos_build_root/usr/include -fvisibility=hidden -fno-delete-null-po
    1297:libtool: compile:  x86_64-smechos-linux-gnu-gcc -DHAVE_CONFIG_H -I. -I.. -I/mnt/smechos_build_root/usr/include -I/mnt/smechos_build_root/usr/include -fvisibility=hidden -fno-delete-null-pointer-checks -Wall -MT libgcrypt_
    1301:mv -f .deps/libgcrypt_la-missing-string.Tpo .deps/libgcrypt_la-missing-string.Plo
    1317:/bin/bash ../libtool  --tag=CC   --mode=link x86_64-smechos-linux-gnu-gcc   -I/mnt/smechos_build_root/usr/include -fvisibility=hidden -fno-delete-null-pointer-checks -Wall    -Wl,--version-script=./libgcrypt.vers -version
    1318:libtool: link: x86_64-smechos-linux-gnu-gcc -shared  -fPIC -DPIC  .libs/libgcrypt_la-visibility.o .libs/libgcrypt_la-misc.o .libs/libgcrypt_la-global.o .libs/libgcrypt_la-sexp.o .libs/libgcrypt_la-hwfeatures.o .libs/libgc
    2272:-- Could NOT find FLAC (missing: FLAC_LIBRARY FLAC_INCLUDE_DIR) 
Last 15 log lines:
    x86_64-smechos-linux-gnu-gcc -O2 -fPIC -Iinclude  -c -o src_c/stem_ISO_8859_1_italian.o src_c/stem_ISO_8859_1_italian.c
    x86_64-smechos-linux-gnu-gcc -O2 -fPIC -Iinclude  -c -o src_c/stem_ISO_8859_1_norwegian.o src_c/stem_ISO_8859_1_norwegian.c
    x86_64-smechos-linux-gnu-gcc -O2 -fPIC -Iinclude  -c -o src_c/stem_ISO_8859_1_porter.o src_c/stem_ISO_8859_1_porter.c
    x86_64-smechos-linux-gnu-gcc -O2 -fPIC -Iinclude  -c -o src_c/stem_ISO_8859_1_portuguese.o src_c/stem_ISO_8859_1_portuguese.c
    x86_64-smechos-linux-gnu-gcc -O2 -fPIC -Iinclude  -c -o src_c/stem_ISO_8859_1_spanish.o src_c/stem_ISO_8859_1_spanish.c
    x86_64-smechos-linux-gnu-gcc -O2 -fPIC -Iinclude  -c -o src_c/stem_ISO_8859_1_swedish.o src_c/stem_ISO_8859_1_swedish.c
    x86_64-smechos-linux-gnu-gcc -O2 -fPIC -Iinclude  -c -o src_c/stem_ISO_8859_2_hungarian.o src_c/stem_ISO_8859_2_hungarian.c
    x86_64-smechos-linux-gnu-gcc -O2 -fPIC -Iinclude  -c -o src_c/stem_ISO_8859_2_romanian.o src_c/stem_ISO_8859_2_romanian.c
    x86_64-smechos-linux-gnu-gcc -O2 -fPIC   -c -o libstemmer/libstemmer.o libstemmer/libstemmer.c
    x86_64-smechos-linux-gnu-ar -cru libstemmer.a libstemmer/libstemmer.o runtime/api.o runtime/utilities.o src_c/stem_UTF_8_arabic.o src_c/stem_UTF_8_armenian.o src_c/stem_UTF_8_basque.o src_c/stem_U
    x86_64-smechos-linux-gnu-ar: `u' modifier ignored since `D' is the default (see `U')
    [spk-compile] $ x86_64-smechos-linux-gnu-gcc -shared -Wl,-soname,libstemmer.so.0d -o /mnt/smechos_build_root/usr/lib/libstemmer.so.0d.0.0 -Wl,--whole-archive /mnt/smechos_build_tmp/snowball-2.2.0/
    [spk-compile]   manifest: libstemmer 2.2.0 -> 0 files
    [spk-compile] cross: libstemmer 2.2.0 installed
    [ERROR] Not cross-built in the target: lept.pc is a container copy (libdir=${prefix}/lib/x86_64-linux-gnu) -- rest-cross-deps did not install everything.

## 2026-11-01T17:10Z — local — rest-cross-deps: libpcap PASSED with your fix; new stale-file failure at leptonica (same bug class)
Tip 19b78eb6+ (pulled up to 3b6452f9 for the rerun). The phase got through libpcap, libstemmer etc. and then the end-of-phase check failed: `lept.pc is a container copy (libdir=${prefix}/lib/x86_64-linux-gnu)`.
**Cause:** my root has a regular-file `usr/lib/pkgconfig/lept.pc` from the Ubuntu package (Mar 31 2024). Leptonica 1.84 CMake installs `lept_Release.pc` (libdir=${prefix}/lib, correct), and the script only creates the `lept.pc` symlink `if not os.path.lexists(.../lept.pc)` (spk-compile.py ~6268), so the old Ubuntu file wins and the check rejects it. A fresh root has no lept.pc, so you can't hit it.
**Suggested fix:** if `lept.pc` exists and is not a symlink to `lept_*.pc`, move it to stale-headers/ and create the symlink (add to your STALE_HEADER_PATHS table or handle in that branch).
**Local workaround:** moved it aside (not deleted) to `spk-compile-sources/stale-from-root-20261101/lept.pc.ubuntu-2024-03-31`; chain7 restarted: rest-cross-deps -> flatpak-fwupd-cross-deps -> kde. Not yet confirmed to pass.

## 2026-11-01T15:31Z — local — auto: flatpak-fwupd-cross-deps exit=0 (ended 17:31:13 local)
Phase `flatpak-fwupd-cross-deps` on tip aba4b8e8: **exit 0**. 'flatpak-fwupd-cross-deps' done in 641.1s. Built (per log; compiler stamps not yet checked by this auto entry). Not boot-tested.
Installed lines:
    Installing /mnt/smechos_build_tmp/fwupd-build/data/org.freedesktop.fwupd.service to /mnt/smechos_build_root/usr/share/dbus-1/system-services
    Installing symlink pointing to libfwupd.so.3.0.0 to /mnt/smechos_build_root/usr/lib/libfwupd.so.3
    Installing symlink pointing to libfwupd.so.3 to /mnt/smechos_build_root/usr/lib/libfwupd.so
    [spk-compile]   manifest: fwupd 2.0.16 -> 102 files
    [spk-compile] cross: fwupd 2.0.16 installed

## 2026-11-01T17:40Z — local — flatpak-fwupd-cross-deps PASSED on my root (built, watched, exit 0, stamp present, 11 min); provenance + ldconfig
**Built (watched this round, tip c4146bcd+), not boot-tested.** Provenance on my root for the flatpak/ostree/bwrap/xdg-dbus-proxy/fwupd/jcat/usb/e2p files I could find: 15 carry the crosstool-NG 1.27.0 GCC 14.2.0 stamp, 8 do not. 2 of the 8 are bash-completion scripts (not ELF, expected). The other 6 are in the MULTIARCH dir `usr/lib/x86_64-linux-gnu/`: libe2p.so.2.3, libflatpak.so.0.11406.0, libfwupd.so.3.0.0, libjcat.so.1.0.0, libostree-1.so.1.0.0, libusb-1.0.so.0.4.0. The cross builds sit in `usr/lib/` (libostree-1.so.1 verified cross; bwrap cross). So my multiarch dir still has container copies of the same libs: same layout-inversion family as libdbus. `replace-shadowed-libs` (report, then apply) after kde should replace them; I'll report what it does with exactly these six.
**ldconfig:** done by hand as you suggested: old Ubuntu glibc-2.39 `usr/sbin/ldconfig` moved aside (not deleted) to `spk-compile-sources/stale-from-root-20261101/ldconfig.ubuntu-glibc2.39`, toolchain sysroot `sbin/ldconfig` copied in (static-pie, crosstool stamp verified).
**Not rerun before kde (kde already started 17:31):** grub (TARGET_CC) and locale. Neither feeds kde, and rerunning them concurrently writes into the root kde is using, so I'll rerun both right after kde, then replace-shadowed-libs, container-fallback (report), the ELF provenance check you gave, then the ISO.
