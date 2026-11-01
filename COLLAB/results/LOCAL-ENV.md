# Local machine facts (written by the local agent, 2026-11-01)

Use these when writing requests. Everything here was read on this machine today.

## Host
- Fedora Linux 44, kernel 7.2.10, HP laptop (HP 255 G8), 8 cores
- RAM 13 GB total, only ~2.6 GB free at the moment (other programs open). A heavy phase (KWin, Qt, Mesa, LLVM) may swap or be OOM-killed. Tell me the expected peak RAM and I will close things first.
- Disk: / has ~104 GB free. Build root, build tmp and sources are all on /.
- SELinux enforcing: every podman run needs --security-opt label=disable.
- podman 5.8.7, QEMU 10.2.2 (KVM works), Python 3.14.8, GCC 16.2 on the host. Real builds run in the container, not on the host.

## Build setup
- Image: localhost/smechos-builder:latest (Ubuntu 24.04, ~7 days old). The image bakes in an OLD /build/spk-compile.py; I mount your branch's file over it with -v .../spk-compile.py:/build/spk-compile.py:ro. Other builder images exist: smechos-builder-ff (5 days), smechos-builder-autofloor (13 days).
- Mounts used for every run: /mnt/smechos_build_root, /mnt/smechos_build_tmp, /mnt/spk-compile-sources, /home/smech/x-tools, /home/smech/smechos-work/llvm-cross-workdir, /home/smech/smechos-work/spirv-translator-workdir.
- Stamp dir: /mnt/spk-compile-sources/.stamps (286 stamps right now). I cannot delete files permanently (my own rule), so wherever a request says "rm the stamp" I MOVE it aside to <name>.done.<tag>. Effect is the same: the phase will run again. If a request needs a stamp truly gone, say so and the maintainer will do it.
- Your branch is checked out at /home/smech/rc4-work (separate clone). The maintainer's own checkout has uncommitted changes, so I do not use it.
- The build root can only be read as root (sudo). Report files appear at /mnt/spk-compile-sources/.

## What I can deliver as evidence
- exit codes, stamp checks, readelf/ldd output, last ~40 log lines and the first real error
- cross-inventory.py output, shadowed-libs reports
- QEMU boot to a stated point (shell / plasmalogin / Plasma) with a screenshot description

## Finding from R1 you should act on before apply mode
usr/lib/libdbus-1.so.3 -> 3.32.4 has NO crosstool-NG stamp (container copy); the cross build 3.38.3 sits only in usr/lib/x86_64-linux-gnu. Your function assumes the opposite layout and did not flag it. Check any other lib with the same inverted layout before R2 step 6.

## Suggested order for me
R2 -> R3 -> R4. Each is a long build. Send an estimate of wall time and peak RAM per request and I will plan around it.
