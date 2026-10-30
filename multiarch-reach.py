#!/usr/bin/env python3
"""multiarch-reach.py -- which of the container-copied libraries in the build
root's usr/lib/x86_64-linux-gnu does anything actually link against?

_bootstrap_glibc_runtime copies the build container's whole
/usr/lib/x86_64-linux-gnu into the target as a fallback for everything the
cross-toolchain doesn't build. This tool reads DT_NEEDED across the whole root
and reports which of those copied top-level libraries are reachable from
anything else (transitively), and which are not referenced by any ELF.

    sudo python3 -I multiarch-reach.py [--root /mnt/smechos_build_root] [--out MULTIARCH_ANALYSIS.md]

Read-only. LIMITS (so nobody deletes on this alone): DT_NEEDED misses libraries
loaded with dlopen() (NSS, PAM modules, GIO/GDK/Qt plugins, Mesa/VA drivers),
and it only judges top-level lib*.so* files; subdirectories (security/, gconv/,
dri/, ...) are listed with sizes but never called unreferenced.
"""
import argparse
import collections
import os
import re
import subprocess
import sys

MULTI = "usr/lib/x86_64-linux-gnu"
NEEDED_RE = re.compile(r"\(NEEDED\)\s+Shared library: \[(.+?)\]")
# Families dlopen()ed by name at runtime: never call these removable from NEEDED alone.
DLOPEN_FAMILIES = ("libnss_", "libresolv", "libthread_db", "libanl", "libutil", "libcrypt",
                   "libgcc_s", "libstdc++", "libm.", "libc.", "libdl", "libpthread", "librt",
                   "libpam", "libselinux", "libaudit", "libsystemd", "libudev")


def is_elf(p):
    try:
        with open(p, "rb") as f:
            return f.read(4) == b"\x7fELF"
    except OSError:
        return False


def needed(p, cache):
    if p in cache:
        return cache[p]
    out = subprocess.run(["readelf", "-d", "-W", p], capture_output=True, text=True).stdout
    cache[p] = NEEDED_RE.findall(out)
    return cache[p]


def real(root, rel):
    """Resolve a root-relative path through symlinks, staying inside root."""
    p = os.path.join(root, rel)
    for _ in range(16):
        if not os.path.islink(p):
            return p
        t = os.readlink(p)
        p = os.path.normpath(os.path.join(root, t.lstrip("/")) if t.startswith("/")
                             else os.path.join(os.path.dirname(p), t))
    return p


def du(p):
    if os.path.isfile(p) and not os.path.islink(p):
        return os.path.getsize(p)
    n = 0
    for r, _d, f in os.walk(p):
        for x in f:
            q = os.path.join(r, x)
            if not os.path.islink(q):
                n += os.path.getsize(q)
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="/mnt/smechos_build_root")
    ap.add_argument("--out", default="MULTIARCH_ANALYSIS.md")
    ap.add_argument("--list", metavar="FILE",
                    help="also write the unreferenced candidates (one root-relative path per line, "
                         "dlopen-prone families left out) to FILE")
    ap.add_argument("--exclude", nargs="*", default=[],
                    help="root-relative prefixes whose ELFs are NOT counted as roots (e.g. opt/google opt/firefox)")
    a = ap.parse_args()
    if os.geteuid() != 0:
        sys.exit("needs root (re-run with sudo)")
    root = a.root
    mdir = os.path.join(root, MULTI)

    # soname -> real file, over the library search dirs
    libmap = {}
    for d in (MULTI, "usr/lib", "usr/lib64"):
        full = os.path.join(root, d)
        if not os.path.isdir(full):
            continue
        for n in os.listdir(full):
            if ".so" in n:
                libmap.setdefault(n, real(root, os.path.join(d, n)))

    # Top-level container-copied candidates: regular lib*.so* ELFs directly in MULTI
    cand = {}
    for n in sorted(os.listdir(mdir)):
        p = os.path.join(mdir, n)
        if ".so" in n and os.path.isfile(p) and not os.path.islink(p) and is_elf(p):
            cand[p] = n

    # Roots: every ELF in the root that is NOT a top-level candidate (cross-built libs
    # in MULTI count as roots only if they are not candidates, i.e. never both).
    cache = {}
    roots = []
    for dirpath, dirnames, filenames in os.walk(root):
        if os.path.relpath(dirpath, root).startswith(("usr/lib/firmware", "lib/firmware")):
            dirnames[:] = []
            continue
        for fn in filenames:
            p = os.path.join(dirpath, fn)
            if os.path.islink(p) or p in cand or not is_elf(p):
                continue
            if a.exclude and os.path.relpath(p, root).startswith(tuple(a.exclude)):
                continue
            roots.append(p)

    # The cross-built subset of the candidates (crosstool-NG .comment) are also roots:
    # they are ours, not container copies. Detect cheaply via strings.
    def cross_built(p):
        out = subprocess.run(["readelf", "-p", ".comment", p], capture_output=True, text=True).stdout
        return "crosstool-NG" in out
    ours = {p for p in cand if cross_built(p)}
    for p in ours:
        roots.append(p)
    copies = {p: n for p, n in cand.items() if p not in ours}

    reached = {}
    stack = [(r, None) for r in roots]
    seen = set()
    while stack:
        p, via = stack.pop()
        if p in seen:
            continue
        seen.add(p)
        for so in needed(p, cache):
            tgt = libmap.get(so)
            if tgt and tgt not in seen:
                if tgt in copies and tgt not in reached:
                    reached[tgt] = os.path.basename(p) if via is None else via
                stack.append((tgt, os.path.basename(p) if tgt in copies else via))

    reach_sz = sum(os.path.getsize(p) for p in reached)
    unref = [p for p in copies if p not in reached]
    unref_sz = sum(os.path.getsize(p) for p in unref)
    fam = collections.defaultdict(lambda: [0, 0])
    for p in unref:
        n = copies[p]
        k = re.sub(r"^lib", "", n)
        k = re.sub(r"[-_.0-9].*$", "", k)[:16] or n
        fam[k][0] += 1
        fam[k][1] += os.path.getsize(p)
    keep = [copies[p] for p in unref if copies[p].startswith(DLOPEN_FAMILIES)]
    if a.list:
        with open(a.list, "w") as lf:
            for p in sorted(unref):
                if not copies[p].startswith(DLOPEN_FAMILIES):
                    lf.write(os.path.relpath(p, root) + "\n")

    subs = []
    for n in sorted(os.listdir(mdir)):
        p = os.path.join(mdir, n)
        if os.path.isdir(p) and not os.path.islink(p):
            subs.append((du(p), n))
    subs.sort(reverse=True)

    with open(a.out, "w") as o:
        w = o.write
        w("# Multiarch directory analysis\n\n")
        w(f"Root `{root}`, directory `{MULTI}` (generated by `multiarch-reach.py`, read-only).\n\n")
        w("The directory is a wholesale copy of the build container's `/usr/lib/x86_64-linux-gnu` "
          "(see `_bootstrap_glibc_runtime`), laid down as a fallback for anything the "
          "cross-toolchain does not build. **Limits:** `DT_NEEDED` misses `dlopen()`ed libraries "
          "(NSS, PAM, GIO/GDK/Qt plugins, Mesa/VA drivers), and only top-level `lib*.so*` files are "
          "judged. Treat 'unreferenced' as a candidate list to verify by booting, not a delete list.\n\n")
        if a.exclude:
            w(f"Roots excluded from the reachability walk: {', '.join(f'`{x}`' for x in a.exclude)}.\n\n")
        w("## Top-level libraries\n\n| | Files | Size |\n|---|---:|---:|\n")
        w(f"| cross-built (ours, in this dir) | {len(ours)} | {sum(os.path.getsize(p) for p in ours)/1e6:.0f} MB |\n")
        w(f"| container copies, **referenced** by something | {len(reached)} | {reach_sz/1e6:.0f} MB |\n")
        w(f"| container copies, **not referenced** by any ELF | {len(unref)} | {unref_sz/1e6:.0f} MB |\n")
        w(f"| ...of those, dlopen-prone families to keep regardless | {len(keep)} | |\n\n")
        w("## Unreferenced container copies, by family (top 40 by size)\n\n| Family | Files | Size |\n|---|---:|---:|\n")
        for k, (n, sz) in sorted(fam.items(), key=lambda kv: -kv[1][1])[:40]:
            w(f"| `{k}` | {n} | {sz/1e6:.1f} MB |\n")
        w("\n## Subdirectories (never judged here; sizes only, top 25)\n\n| Directory | Size |\n|---|---:|\n")
        for sz, n in subs[:25]:
            w(f"| `{n}/` | {sz/1e6:.1f} MB |\n")
        w("\n## Referenced container copies (what to keep or replace with cross-built builds)\n\n")
        w("| Library | First referenced by |\n|---|---|\n")
        for p, via in sorted(reached.items(), key=lambda kv: copies[kv[0]]):
            w(f"| `{copies[p]}` | `{via}` |\n")
    print(f"wrote {a.out}")
    print(f"  ours={len(ours)} referenced={len(reached)} ({reach_sz/1e6:.0f} MB) "
          f"unreferenced={len(unref)} ({unref_sz/1e6:.0f} MB) dlopen-keep={len(keep)}")
    uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if uid and gid:
        os.chown(a.out, int(uid), int(gid))


if __name__ == "__main__":
    main()
