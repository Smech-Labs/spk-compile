#!/usr/bin/env python3
"""Stage 0b: which harvested (Ubuntu) libs are actually reachable via DT_NEEDED
from ELF files that our own phases built. Read-only on the target."""
import os, subprocess, sys, collections
T = "/mnt/smechos_build_root"
RE = os.path.expanduser("~/x-tools/x86_64-smechos-linux-gnu/bin/x86_64-smechos-linux-gnu-readelf")
S = os.path.expanduser("~/stage0")
MA = f"{T}/usr/lib/x86_64-linux-gnu"

harvest = {}  # filename -> binary pkg
for line in open(f"{S}/harvest.tsv"):
    pkg, name = line.rstrip("\n").split("\t")
    harvest[name] = pkg
b2s = dict(l.rstrip("\n").split("\t")[1::-1] for l in open(f"{S}/bin2src.tsv")) if False else {}
for l in open(f"{S}/bin2src.tsv"):
    b, s = l.rstrip("\n").split("\t"); b2s[b] = s
harvest_real = {}  # realpath -> name
for n in harvest:
    p = os.path.join(MA, n)
    harvest_real[os.path.realpath(p)] = n

libdirs = [MA, f"{T}/usr/lib", f"{T}/usr/lib64", f"{T}/lib64"]
def resolve(soname):
    for d in libdirs:
        p = os.path.join(d, soname)
        if os.path.exists(p):
            return os.path.realpath(p)
    return None

def is_elf(p):
    try:
        with open(p, "rb") as f:
            return f.read(4) == b"\x7fELF"
    except OSError:
        return False

elfs = []
for root, dirs, files in os.walk(T):
    if root.startswith((f"{T}/proc", f"{T}/sys", f"{T}/dev", f"{T}/usr/lib/modules", f"{T}/usr/lib/firmware")):
        dirs[:] = []; continue
    for fn in files:
        p = os.path.join(root, fn)
        if not os.path.islink(p) and os.path.isfile(p) and is_elf(p):
            elfs.append(os.path.realpath(p))
elfs = sorted(set(elfs))

needed = {}
for i in range(0, len(elfs), 200):
    chunk = elfs[i:i+200]
    out = subprocess.run([RE, "-dW"] + chunk, capture_output=True, text=True).stdout
    cur = None
    for line in out.splitlines():
        if line.startswith("File: "):
            cur = line[6:].strip(); needed.setdefault(cur, [])
        elif "(NEEDED)" in line and cur:
            needed[cur].append(line.split("[")[1].split("]")[0])
    if len(chunk) == 1:
        needed.setdefault(chunk[0], [])
        if cur is None:
            for line in out.splitlines():
                if "(NEEDED)" in line:
                    needed[chunk[0]].append(line.split("[")[1].split("]")[0])

roots = [e for e in elfs if e not in harvest_real]
seen, q = set(), collections.deque(roots)
why = {}
while q:
    e = q.popleft()
    for so in needed.get(e, []):
        r = resolve(so)
        if r and r not in seen:
            seen.add(r)
            if r in harvest_real and r not in why:
                why[r] = e
            q.append(r)

reached = {harvest_real[r] for r in seen if r in harvest_real}
# include symlinks pointing to a reached real file
reached_names = {n for n in harvest if os.path.realpath(os.path.join(MA, n)) in {os.path.realpath(os.path.join(MA, x)) for x in reached}}
src_reached = collections.Counter(b2s.get(harvest[n], harvest[n]) for n in reached_names)
src_all = collections.Counter(b2s.get(harvest[n], harvest[n]) for n in harvest)
unreached_src = sorted(set(src_all) - set(src_reached))
with open(f"{S}/reach.txt", "w") as f:
    f.write(f"ELF files scanned: {len(elfs)}  our roots: {len(roots)}\n")
    f.write(f"harvested files: {len(harvest)}  reachable: {len(reached_names)}\n")
    f.write(f"source pkgs: {len(src_all)}  reachable: {len(src_reached)}  unreachable: {len(unreached_src)}\n\n")
    f.write("REACHABLE source packages (files) -- first consumer:\n")
    for s, c in src_reached.most_common():
        ex = next((why.get(os.path.realpath(os.path.join(MA, n))) for n in reached_names
                   if b2s.get(harvest[n], harvest[n]) == s and why.get(os.path.realpath(os.path.join(MA, n)))), "")
        f.write(f"  {s:32} {c:4}  <- {ex.replace(T, '')}\n")
    f.write("\nUNREACHABLE source packages (no DT_NEEDED path; dlopen-only libs may hide here):\n  ")
    f.write(" ".join(unreached_src) + "\n")
print(open(f"{S}/reach.txt").read()[:400])
