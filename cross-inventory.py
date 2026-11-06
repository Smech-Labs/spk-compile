#!/usr/bin/env python3
"""cross-inventory.py -- read-only inventory of what in a SmechOS build root
was NOT produced by the RC4 cross-toolchain.

Usage (needs root to read the root-owned build root):
    sudo python3 -I cross-inventory.py                       # writes CROSS_COMPILE_INVENTORY.md
    sudo python3 -I cross-inventory.py --root /mnt/smechos_build_root --out report.md

What it classifies, per ELF file, from the compiler string in its .comment
section (the cross-toolchain stamps "GCC: (crosstool-NG 1.27.0) 14.2.0"):
  cross-built   .comment names crosstool-NG
  other-tool    .comment names some other compiler (Debian/Ubuntu GCC, clang, rustc, ...)
  no-provenance no .comment (stripped; Debian packages are typically built this way)

It also cross-checks every file against the per-component manifests recorded
by the build (SPKG_MANIFEST_DIRNAME) so "no-provenance" files can be told apart
into "attributed to a recorded component" and "not in any manifest".

HEURISTIC, not proof: a stripped binary built by us would land in no-provenance,
and a Debian binary rebuilt with crosstool-NG would be cross-built. Treat the
report as a work list to verify, not as an audit result.
"""
import argparse
import collections
import os
import re
import struct
import sys

SPKG_MANIFEST_DIRNAME = ".spkg-manifests"
DEFAULT_ROOT = "/mnt/smechos_build_root"
DEFAULT_SOURCES = "/mnt/spk-compile-sources"
FIRMWARE_PREFIXES = ("usr/lib/firmware/", "lib/firmware/")


def load_manifests(sources_dir):
    """path (relative, no leading slash) -> sorted list of component names."""
    owners = collections.defaultdict(list)
    mdir = os.path.join(sources_dir, SPKG_MANIFEST_DIRNAME)
    if not os.path.isdir(mdir):
        return owners
    for fn in sorted(os.listdir(mdir)):
        if not fn.endswith(".filelist"):
            continue
        comp = fn[:-len(".filelist")]
        with open(os.path.join(mdir, fn), errors="replace") as f:
            for line in f:
                line = line.rstrip("\n")
                if not line or line.startswith("version:"):
                    continue
                owners[line.lstrip("/")].append(comp)
    return owners


def elf_comment(path):
    """Return ('elf', [compiler strings]) for an ELF64 file, ('elf', None) when it
    has no readable .comment, or (None, None) when the file is not ELF64."""
    try:
        with open(path, "rb") as f:
            head = f.read(64)
            if len(head) < 64 or head[:4] != b"\x7fELF" or head[4] != 2:
                return None, None
            e_shoff, = struct.unpack_from("<Q", head, 0x28)
            e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", head, 0x3A)
            if not e_shoff or not e_shnum or e_shstrndx >= e_shnum:
                return "elf", None
            f.seek(e_shoff)
            raw = f.read(e_shentsize * e_shnum)
            if len(raw) < e_shentsize * e_shnum:
                return "elf", None
            sh = [struct.unpack_from("<IIQQQQ", raw, i * e_shentsize) for i in range(e_shnum)]
            stroff, strsz = sh[e_shstrndx][4], sh[e_shstrndx][5]
            f.seek(stroff)
            names = f.read(strsz)
            for name_off, _type, _flags, _addr, off, size in sh:
                end = names.find(b"\0", name_off)
                if names[name_off:end] == b".comment":
                    f.seek(off)
                    data = f.read(min(size, 1 << 16))
                    strs = sorted({s.decode("latin-1") for s in data.split(b"\0") if s})
                    return "elf", strs or None
            return "elf", None
    except OSError:
        return None, None


def classify(strs):
    if not strs:
        return "no-provenance"
    if any("crosstool-NG" in s or "smechos" in s.lower() for s in strs):
        return "cross-built"
    return "other-tool"


# Files that cannot carry a compiler .comment for a documented reason. They are
# reported separately: the strict figure counts only .comment-proven cross
# builds, the "with exemptions" figure adds these, and each reason is listed
# with its file count so nothing is hidden.
EXEMPTIONS = (
    (re.compile(r"^usr/lib/(x86_64-linux-gnu/)?libicudata\.so\."), "data-only",
     "ICU data library: it holds the ICU data tables and no executable code, "
     "so there is no compiler output to stamp (built by the cross ICU phase)"),
    (re.compile(r"^usr/lib/(x86_64-linux-gnu/)?(crti|crtn)\.o$"), "assembler-only startfiles",
     "toolchain startfiles assembled from .S, no compiler .comment; copied "
     "from the cross sysroot by container-fallback"),
    (re.compile(r"^usr/lib/grub/"), "grub boot images and modules",
     "GRUB's own build strips .comment from its boot images and modules by "
     "design; built by the grub phase with the cross toolchain"),
)


def exemption(rel):
    for rx, key, why in EXEMPTIONS:
        if rx.search(rel):
            return key, why
    return None, None


def stem(rel):
    base = os.path.basename(rel)
    base = re.sub(r"\.so(\.\d+)*$", "", base)
    return base


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", default=DEFAULT_ROOT)
    ap.add_argument("--sources", default=DEFAULT_SOURCES)
    ap.add_argument("--out", default="CROSS_COMPILE_INVENTORY.md")
    a = ap.parse_args()

    if os.geteuid() != 0:
        sys.exit("needs root to read the build root (re-run with sudo)")
    owners = load_manifests(a.sources)

    counts = collections.Counter()
    exempt = collections.defaultdict(list)
    exempt_why = {}
    nonelf_unattrib = collections.Counter()
    by_class = collections.defaultdict(lambda: collections.defaultdict(list))
    other_strings = collections.Counter()
    noprov_by_comp = collections.Counter()
    noprov_unattrib_prefix = collections.Counter()

    for dirpath, dirnames, filenames in os.walk(a.root):
        dirnames.sort()
        for fn in sorted(filenames):
            p = os.path.join(dirpath, fn)
            rel = os.path.relpath(p, a.root)
            counts["entries"] += 1
            if os.path.islink(p):
                counts["symlinks"] += 1
                continue
            if rel.startswith(FIRMWARE_PREFIXES):
                # Vendor firmware blobs (some are ELF-shaped) are never built by us.
                counts["firmware files (excluded)"] += 1
                continue
            kind, strs = elf_comment(p)
            if kind is None:
                counts["non-elf"] += 1
                if rel not in owners:
                    top = "/".join(rel.split("/")[:3])
                    nonelf_unattrib[top] += 1
                else:
                    counts["non-elf attributed"] += 1
                continue
            cls = classify(strs)
            counts["elf"] += 1
            ex_key, ex_why = exemption(rel) if cls != "cross-built" else (None, None)
            if ex_key:
                counts["elf exempt (documented)"] += 1
                exempt[ex_key].append(rel)
                exempt_why[ex_key] = ex_why
                continue
            counts["elf " + cls] += 1
            by_class[cls][stem(rel)].append(rel)
            if cls == "no-provenance":
                if rel in owners:
                    for c in owners[rel]:
                        noprov_by_comp[c] += 1
                else:
                    noprov_by_comp["(not in any manifest)"] += 1
                    noprov_unattrib_prefix["/".join(rel.split("/")[:3])] += 1
            if cls == "other-tool":
                other_strings.update(strs)

    def group_rows(cls, limit):
        rows = []
        for st, rels in sorted(by_class[cls].items(), key=lambda kv: (-len(kv[1]), kv[0])):
            comps = sorted({c for r in rels for c in owners.get(r, [])})
            rows.append((st, len(rels), rels[0], ", ".join(comps) or "(not in any manifest)"))
        return rows[:limit], len(rows)

    with open(a.out, "w") as o:
        w = o.write
        w("# Cross-compile inventory\n\n")
        w("Generated by `cross-inventory.py` (read-only). **Heuristic**: provenance is read from "
          "each ELF's `.comment` section; the RC4 cross-toolchain stamps "
          "`GCC: (crosstool-NG 1.27.0) 14.2.0`. Stripped binaries (typical of Debian packages) "
          "carry no `.comment` and land in *no-provenance*. Treat this as a work list to verify, "
          "not an audit result.\n\n")
        w(f"Root: `{a.root}`; manifests: `{os.path.join(a.sources, SPKG_MANIFEST_DIRNAME)}` "
          f"({len({c for v in owners.values() for c in v})} components, {len(owners)} files).\n\n")
        w("## Summary\n\n| What | Count |\n|---|---:|\n")
        for k in ("entries", "symlinks", "firmware files (excluded)", "non-elf",
                  "non-elf attributed", "elf",
                  "elf cross-built", "elf exempt (documented)", "elf other-tool",
                  "elf no-provenance"):
            w(f"| {k} | {counts[k]} |\n")
        w("\n")
        total = counts["elf"] or 1
        strict = 100.0 * counts["elf cross-built"] / total
        with_ex = 100.0 * (counts["elf cross-built"] + counts["elf exempt (documented)"]) / total
        w("## Cross-compile figure\n\n"
          f"- **Strict** (`.comment` names crosstool-NG): {counts['elf cross-built']} of "
          f"{counts['elf']} ELF files = **{strict:.2f}%**\n"
          f"- **With documented exemptions**: {counts['elf cross-built'] + counts['elf exempt (documented)']} "
          f"of {counts['elf']} = **{with_ex:.2f}%**\n"
          f"- Not cross-built and not exempt: {counts['elf other-tool'] + counts['elf no-provenance']}\n\n")
        if exempt:
            w("### Documented exemptions\n\n| Reason | Files | Why |\n|---|---:|---|\n")
            for key, rels in sorted(exempt.items()):
                w(f"| {key} | {len(rels)} | {exempt_why[key]} |\n")
            w("\n")

        w("## No-provenance ELF files, by recorded component\n\n"
          "Where the unaccounted-for binaries sit. A recorded component here (e.g. a "
          "prebuilt or stripped upstream) is a known item; `(not in any manifest)` is "
          "the gap the buildd work should close.\n\n| Component | Files |\n|---|---:|\n")
        for c, n in noprov_by_comp.most_common(25):
            w(f"| `{c}` | {n} |\n")
        w("\n### Not in any manifest, by path prefix\n\n| Prefix | Files |\n|---|---:|\n")
        for pre, n in noprov_unattrib_prefix.most_common(25):
            w(f"| `{pre}` | {n} |\n")
        w("\n")

        for cls, title, note in (
            ("no-provenance", "ELF files with no compiler provenance",
             "Most likely built outside the cross-toolchain (e.g. copied from the build "
             "container or a Debian package). Each group is a candidate to rebuild or "
             "to account for."),
            ("other-tool", "ELF files built by another compiler",
             "A compiler string that is not crosstool-NG."),
        ):
            rows, total = group_rows(cls, 80)
            w(f"## {title}\n\n{note} {total} groups; first {len(rows)} by file count.\n\n")
            if cls == "other-tool" and other_strings:
                w("Compiler strings seen: " +
                  "; ".join(f"`{s}` x{n}" for s, n in other_strings.most_common(8)) + "\n\n")
            w("| Group | Files | Example | Recorded component(s) |\n|---|---:|---|---|\n")
            for st, n, ex, comps in rows:
                w(f"| `{st}` | {n} | `{ex}` | {comps} |\n")
            w("\n")

        w("## Non-ELF files not in any manifest (by path prefix)\n\n"
          "Scripts, data, configs and links placed outside any recorded component. "
          "Top 40 prefixes.\n\n| Prefix | Files |\n|---|---:|\n")
        for pre, n in nonelf_unattrib.most_common(40):
            w(f"| `{pre}` | {n} |\n")
        w("\n")

    uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if uid and gid:
        os.chown(a.out, int(uid), int(gid))
    print(f"wrote {a.out}")
    for k in ("entries", "elf", "elf cross-built", "elf exempt (documented)", "elf other-tool",
              "elf no-provenance"):
        print(f"  {k}: {counts[k]}")
    tot = counts["elf"] or 1
    print(f"  strict cross-built: {100.0 * counts['elf cross-built'] / tot:.2f}%")
    print(f"  with documented exemptions: "
          f"{100.0 * (counts['elf cross-built'] + counts['elf exempt (documented)']) / tot:.2f}%")


if __name__ == "__main__":
    main()
