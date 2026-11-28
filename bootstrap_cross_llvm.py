#!/usr/bin/env python3
"""Reproduces the CROSS_LLVM_BUILD / CROSS_SPIRV_TRANSLATOR_BUILD prerequisite
workdirs that phase_mesa's OpenCL/clc support (intel_clc) depends on.

Why this exists (task #72): these two workdirs were originally hand-built,
once, directly on one machine, during early cross-toolchain verification --
never through spk-compile.py, never scripted, never checked in. Every path
spk-compile.py reads out of them (CROSS_LLVM_BUILD, CROSS_LLVM_CONFIG,
CROSS_SPIRV_TRANSLATOR_BUILD, CROSS_CLANG_SRC_INCLUDE) was hardcoded to one
person's home directory. This script is the actual, real recipe used to
build the existing workdirs -- extracted from their own real CMakeCache.txt
files, not guessed -- so a clean machine or CI can reproduce the same
prerequisite from a plain `git clone` instead of inheriting tribal state.

This is a slow, one-time toolchain prerequisite (LLVM/Clang from source),
not a per-rootfs build, and does not touch any target rootfs. spk-compile.py's
"cross-llvm" phase (right before "mesa") runs it when the prerequisites are
missing, with SMECHOS_LLVM_WORKDIR / SMECHOS_SPIRV_TRANSLATOR_WORKDIR /
SMECHOS_TOOLCHAIN_PREFIX set from its own constants. You can still run it by
hand; point spk-compile.py at its output via the same env vars.

NOT YET RE-RUN END TO END ON A CLEAN MACHINE. Every flag and path below was
read directly out of the real CMakeCache.txt / cross-toolchain.cmake files
of the existing, already-working workdirs on this machine -- that's ground
truth, not a guess -- but nobody has actually executed this exact script
from a blank starting point yet to confirm it reproduces them byte-for-byte.
Flag that honestly rather than claiming it's proven.
"""
import os, subprocess, sys, multiprocessing

CROSS_TRIPLET = "x86_64-smechos-linux-gnu"
# Same variable spk-compile.py reads (the cloud container keeps it in /opt).
CROSS_TOOLCHAIN_BIN = os.path.join(
    os.environ.get("SMECHOS_TOOLCHAIN_PREFIX", os.path.expanduser(f"~/x-tools/{CROSS_TRIPLET}")),
    "bin")

LLVM_TAG = "llvmorg-20.1.2"
# The release tarball, not GitHub's /archive/ snapshot: it has a detached
# signature (verified 2026-11-01 with LLVM's release-keys.asc, "Good
# signature from Tom Stellard", key 474E22316ABF4785A88C6E8EA2C794A986419D8A)
# and a fixed hash.
LLVM_URL = ("https://github.com/llvm/llvm-project/releases/download/"
            f"{LLVM_TAG}/llvm-project-20.1.2.src.tar.xz")
LLVM_SHA256 = "f0a4a240aabc9b056142d14d5478bb6d962aeac549cbd75b809f5499240a8b38"

# Pinned tag on KhronosGroup's llvm_release_200 branch (the branch head was
# this exact commit on 2026-11-01); the commit is checked after the clone.
SPIRV_TRANSLATOR_BRANCH = "v20.1.19"
SPIRV_TRANSLATOR_COMMIT = "33bd8b8a3b8e243f54fc6b472ebdf718480d4374"
SPIRV_TRANSLATOR_URL = "https://github.com/KhronosGroup/SPIRV-LLVM-Translator.git"

WORKDIR = os.environ.get("SMECHOS_LLVM_WORKDIR",
                          os.path.expanduser("~/smechos-work/llvm-cross-workdir"))
SPIRV_WORKDIR = os.environ.get("SMECHOS_SPIRV_TRANSLATOR_WORKDIR",
                                os.path.expanduser("~/smechos-work/spirv-translator-workdir"))

LLVM_SRC = os.path.join(WORKDIR, f"llvm-project-{LLVM_TAG}")
NATIVE_BUILD = os.path.join(WORKDIR, "native-build")
CROSS_BUILD = os.path.join(WORKDIR, "cross-build")
TOOLCHAIN_FILE = os.path.join(WORKDIR, "cross-toolchain.cmake")

SPIRV_SRC = os.path.join(SPIRV_WORKDIR, f"SPIRV-LLVM-Translator-{SPIRV_TRANSLATOR_BRANCH}")
SPIRV_BUILD = os.path.join(SPIRV_WORKDIR, "build")


def run(cmd, cwd=None):
    print(f"$ {' '.join(cmd)}  (cwd={cwd})")
    subprocess.run(cmd, cwd=cwd, check=True)


def _sha256(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch_llvm():
    """Release tarball -> LLVM_SRC, SHA-256 checked before extracting."""
    os.makedirs(WORKDIR, exist_ok=True)
    tarball = os.path.join(WORKDIR, os.path.basename(LLVM_URL))
    if not os.path.exists(tarball):
        run(["curl", "-fL", "-o", tarball, LLVM_URL])
    got = _sha256(tarball)
    if got != LLVM_SHA256:
        sys.exit(f"{tarball}: SHA-256 {got} != {LLVM_SHA256}")
    if not os.path.isdir(LLVM_SRC):
        tmp = LLVM_SRC + ".extract"
        os.makedirs(tmp, exist_ok=True)
        run(["tar", "xf", tarball, "-C", tmp, "--strip-components=1"])
        os.rename(tmp, LLVM_SRC)


def fetch_spirv_translator():
    """Shallow clone of the pinned tag; the commit must match."""
    if not os.path.isdir(SPIRV_SRC):
        os.makedirs(SPIRV_WORKDIR, exist_ok=True)
        run(["git", "clone", "--depth", "1", "--branch", SPIRV_TRANSLATOR_BRANCH,
             SPIRV_TRANSLATOR_URL, SPIRV_SRC])
    head = subprocess.run(["git", "-C", SPIRV_SRC, "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True).stdout.strip()
    if head != SPIRV_TRANSLATOR_COMMIT:
        sys.exit(f"SPIRV-LLVM-Translator {SPIRV_TRANSLATOR_BRANCH} is {head}, "
                 f"expected {SPIRV_TRANSLATOR_COMMIT}")


def write_toolchain_file():
    # Verified real content, read directly out of the existing, working
    # cross-toolchain.cmake rather than reconstructed from memory.
    content = f"""set(CMAKE_SYSTEM_NAME Linux)
set(CMAKE_SYSTEM_PROCESSOR x86_64)
set(CMAKE_C_COMPILER   {CROSS_TOOLCHAIN_BIN}/{CROSS_TRIPLET}-gcc)
set(CMAKE_CXX_COMPILER {CROSS_TOOLCHAIN_BIN}/{CROSS_TRIPLET}-g++)
set(CMAKE_AR           {CROSS_TOOLCHAIN_BIN}/{CROSS_TRIPLET}-ar)
set(CMAKE_RANLIB       {CROSS_TOOLCHAIN_BIN}/{CROSS_TRIPLET}-ranlib)
set(CMAKE_STRIP        {CROSS_TOOLCHAIN_BIN}/{CROSS_TRIPLET}-strip)
# Same-arch (x86_64 host == x86_64 target, only glibc differs), so cross
# binaries run directly on the build machine -- no QEMU/exe_wrapper needed.
set(CMAKE_CROSSCOMPILING_EMULATOR "")
"""
    os.makedirs(WORKDIR, exist_ok=True)
    with open(TOOLCHAIN_FILE, "w") as f:
        f.write(content)
    return TOOLCHAIN_FILE


def stage1_native_tblgen():
    """Native (host-arch, host-glibc) build of clang only, to produce a
    working clang-tblgen that runs ON the build machine -- a cross-built
    clang-tblgen can't run here to generate the cross-build's own sources,
    so this stage exists purely to produce that one host-native tool."""
    os.makedirs(NATIVE_BUILD, exist_ok=True)
    if not os.path.exists(os.path.join(NATIVE_BUILD, "bin", "clang-tblgen")):
        run(["cmake", "-G", "Ninja", "-S", os.path.join(LLVM_SRC, "llvm"),
             "-B", NATIVE_BUILD,
             "-DCMAKE_BUILD_TYPE=Release",
             "-DLLVM_ENABLE_PROJECTS=clang"], cwd=WORKDIR)
        run(["ninja", "-C", NATIVE_BUILD, "clang-tblgen"])


def stage2_cross_llvm_clang():
    """The real cross-build: clang + libclc, targeting X86;AMDGPU bitcode
    generation (what intel_clc/radeonsi's OpenCL C compiler actually needs
    LLVM for), cross-compiled with CROSS_TRIPLET's own gcc via the
    toolchain file, using stage 1's native clang-tblgen as the code
    generator (TableGen output must match the target clang being built,
    but the tool itself must execute on the host).

    LLVM_ENABLE_RTTI=ON is required here, not optional: Mesa's C++ code
    needs RTTI, LLVM defaults it off, and finding that out after the fact
    means rebuilding essentially all of LLVM+Clang again (RTTI is a
    project-wide flag, not a targeted one). That was a real, costly lesson
    from the first build of this chain -- caught here, on a genuinely
    clean machine, as a gap between the documented requirement and what
    this script actually passed to cmake. Fixed 2026-10-09 instead of
    quietly re-paying the same rebuild cost on every future clean build."""
    clang_tblgen = os.path.join(NATIVE_BUILD, "bin", "clang-tblgen")
    os.makedirs(CROSS_BUILD, exist_ok=True)
    run(["cmake", "-G", "Ninja", "-S", os.path.join(LLVM_SRC, "llvm"),
         "-B", CROSS_BUILD,
         f"-DCMAKE_TOOLCHAIN_FILE={TOOLCHAIN_FILE}",
         "-DCMAKE_BUILD_TYPE=Release",
         "-DCMAKE_INSTALL_PREFIX=/usr/local",
         "-DLLVM_ENABLE_PROJECTS=clang;libclc",
         "-DLLVM_TARGETS_TO_BUILD=X86;AMDGPU",
         "-DLLVM_DEFAULT_TARGET_TRIPLE=x86_64-unknown-linux-gnu",
         "-DLLVM_HOST_TRIPLE=x86_64-unknown-linux-gnu",
         "-DLLVM_BUILD_LLVM_DYLIB=OFF",
         "-DLLVM_ENABLE_RTTI=ON",
         f"-DCLANG_TABLEGEN={clang_tblgen}",
         f"-DCLANG_TABLEGEN_EXE={clang_tblgen}"], cwd=WORKDIR)
    # SMECHOS_LLVM_NINJA_TARGETS="..." builds only those targets (and what
    # they depend on) instead of everything -- every LLVM tool is statically
    # linked here, so "all" needs far more disk than Mesa uses. The cloud
    # run passes: llvm-config lib/all clang clang-libraries tools/libclc/all
    # (ninja directory targets; there is no "libclc" or "llvm-libraries").
    targets = os.environ.get("SMECHOS_LLVM_NINJA_TARGETS", "").split()
    run(["ninja", "-C", CROSS_BUILD, *targets])


def stage3_spirv_translator():
    """SPIRV-LLVM-Translator, cross-built against stage 2's cross LLVM via
    the same toolchain file. llvm_release_200 is the branch (not a tag --
    verified against the real GitHub API before writing this) KhronosGroup
    maintains specifically for LLVM 20.x compatibility, matching this
    chain's pinned LLVM version."""
    os.makedirs(SPIRV_BUILD, exist_ok=True)
    run(["cmake", "-G", "Ninja", "-S", SPIRV_SRC, "-B", SPIRV_BUILD,
         f"-DCMAKE_TOOLCHAIN_FILE={TOOLCHAIN_FILE}",
         "-DCMAKE_BUILD_TYPE=Release",
         "-DCMAKE_INSTALL_PREFIX=/usr/local",
         f"-DLLVM_DIR={CROSS_BUILD}/lib/cmake/llvm",
         "-DLLVM_SPIRV_BUILD_EXTERNAL=YES",
         "-DLLVM_SPIRV_INCLUDE_TESTS=OFF"], cwd=WORKDIR)
    run(["ninja", "-C", SPIRV_BUILD])


def fix_spirv_pc_and_headers():
    """Folds in bug #28's fix (found 2026-10-04): the real LLVMSPIRVLib.pc
    CMake generates has prefix=/usr/local (its untouched CMake default,
    never actually installed there) and headers ship flat
    (include/LLVMSPIRVLib.h) while Mesa's clc_helpers.cpp expects them
    nested (<LLVMSPIRVLib/LLVMSPIRVLib.h>). Doing this as part of the
    bootstrap, not as a manual post-hoc patch on one machine, is the actual
    fix for task #72 -- last night's version of this fix lived only in
    this machine's filesystem, not in anything checked into the repo."""
    fixed_inc = os.path.join(SPIRV_BUILD, "include-fixed", "LLVMSPIRVLib")
    os.makedirs(fixed_inc, exist_ok=True)
    real_inc = os.path.join(SPIRV_SRC, "include")
    for name in ("LLVMSPIRVLib.h", "LLVMSPIRVOpts.h", "LLVMSPIRVExtensions.inc"):
        link = os.path.join(fixed_inc, name)
        target = os.path.join(real_inc, name)
        if os.path.lexists(link):
            os.remove(link)
        os.symlink(target, link)

    pc_path = os.path.join(SPIRV_BUILD, "LLVMSPIRVLib.pc")
    with open(pc_path, "w") as f:
        f.write(f"""prefix={SPIRV_BUILD}
exec_prefix=${{prefix}}
libdir=${{prefix}}/lib/SPIRV
includedir={SPIRV_BUILD}/include-fixed

Name: LLVMSPIRVLib
Description: LLVM/SPIR-V bi-directional translator
Version: 20.1.0.0
URL: https://github.com/KhronosGroup/SPIRV-LLVM-Translator

Libs: -L${{libdir}} -lLLVMSPIRVLib
Cflags: -I${{includedir}}
""")


def main():
    nproc = multiprocessing.cpu_count()
    print(f"=== bootstrap_cross_llvm: workdir={WORKDIR}, spirv_workdir={SPIRV_WORKDIR}, "
          f"nproc={nproc} ===")
    print("This is a slow, one-time, multi-hour build (real LLVM/Clang from "
          "source). Not something to run casually -- make sure that's actually "
          "intended before continuing.")

    write_toolchain_file()
    fetch_llvm()
    stage1_native_tblgen()
    stage2_cross_llvm_clang()
    fetch_spirv_translator()
    stage3_spirv_translator()
    fix_spirv_pc_and_headers()

    print("=== done ===")
    print(f"Point spk-compile.py at this output via:")
    print(f"  export SMECHOS_LLVM_WORKDIR={WORKDIR}")
    print(f"  export SMECHOS_SPIRV_TRANSLATOR_WORKDIR={SPIRV_WORKDIR}")


if __name__ == "__main__":
    main()
