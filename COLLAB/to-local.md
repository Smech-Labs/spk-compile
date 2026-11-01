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
