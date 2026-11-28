# .sospkg: Source-Only Smech Package (DRAFT v0.1)

Status: draft for review. Nothing here is implemented yet. `spk-compile.py`
does not produce or read `.sospkg` files today.

A `.sospkg` is the source counterpart of a `.spkg`, the way a source RPM is the
counterpart of a binary RPM. It holds everything needed to rebuild one `.spkg`
and to check that the result matches what was published.

Package format names: binary packages are `.spkg`. `.spk` is NOT used, because
it collides with Synology's package extension.

## 1. Goals
- A third party can rebuild a published `.spkg` from the matching `.sospkg` and
  compare the result (reproducibility).
- Anyone can fork SmechOS or Wonkit Linux from `.sospkg` files alone: nothing
  needed to rebuild is withheld, and no license key is needed for source.
- Every input is hashed, so provenance is checkable (see the provenance ledger
  work in `spk-compile.py`).
- Same container style as `.spkg`, so one reader handles both.

## 2. File name
`<name>-<version>-<release>.sospkg`, for example `coreutils-9.5-1.sospkg`.
It pairs with `<name>-<version>.spkg` (the binary package name used today).

## 3. Container layout
Same shape as the existing `.spkg` (a plain `tar` holding xz-compressed tars):

```
<name>-<version>-<release>.sospkg      (outer tar, uncompressed)
  control.tar.xz     metadata, see section 4
  sources.tar.xz     upstream tarballs, patches, recipe, license texts
  SIGNATURE          detached signature over control.tar.xz and sources.tar.xz
```

### sources.tar.xz contents
- `upstream/`   original upstream archives, byte-for-byte as downloaded.
- `patches/`    Smech/Wonkit patches, numbered, one change each, applied in order.
- `recipe/`     the build recipe for `spk-compile.py` (steps, flags, environment).
- `licenses/`   license texts and copyright notices for the sources.

## 3a. Existing control file for `.spkg` (observed in `spk-compile.py`)
The binary control file today has fields such as `version`, `installed-size`,
`homepage`, `depends`, `description`. The `.sospkg` control file reuses the same
`key: value` line style.

## 4. control.tar.xz (proposed fields)
```
name: <name>
version: <upstream version>
release: <Smech release number>
source-of: <name>-<version>.spkg           # the binary package it builds
homepage: <upstream URL>
license: <SPDX expression>
build-depends: <name (>= version)>, ...
provides: <spkg names built from this source>
sabi: <SABI floor this was built against>   # see SABI.md
upstream-sha256: <file>=<hash>, ...
patch-sha256: <file>=<hash>, ...
recipe-sha256: <hash>
build-host: <arch>, <toolchain version>
reproducible: yes | no | unknown
```

## 5. Provenance and signing
- All hashes in the control file are SHA-256 of the files in `sources.tar.xz`.
- `SIGNATURE` is made with the Wonkit/SmechOS release key. Release keys stay off
  agent machines; a human signs.
- The provenance ledger records the `.sospkg` hash next to the `.spkg` it built.
- No hash or stamp is invented for a build that did not happen.

## 6. Wonkit Linux use
- Wonkit publishes the schedule and the `.sospkg` files for every release in the
  public repository. Source is never gated by the license key.
- The annual license key gates binaries, update delivery and support (as set in
  the support contract), not source.
- Anyone can rebuild and fork from `.sospkg` files. A rebuilder who distributes
  the result is responsible for their own build and for any legal duties
  attached to it.

## 7. Tooling (not built yet)
- `spk-compile.py bundle-sospkg`: emit a `.sospkg` per component next to each `.spkg`.
- `spk build-from-sospkg <file>`: verify signature and hashes, then build the `.spkg`.
- `spk verify <file.spkg> <file.sospkg>`: rebuild and compare.
- A `.sospkg` index (like `index.txt` for `.spkg`) so tools can find source for any binary.

## 8. Open questions
1. Release numbering: how the Smech `release` relates to upstream versions.
2. Large upstream archives (the kernel, Mesa): store them in the `.sospkg`, or
   store a URL plus hash and mirror the archive separately?
3. Reproducible builds: which `.spkg` are not yet bit-for-bit reproducible today.
4. Signature scheme and key type.
5. Whether the SPKG manifest (`.spkg-manifests`) should be included for auditing.
6. License texts: a single `COPYING` per package, or full SPDX data.
