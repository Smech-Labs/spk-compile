#!/usr/bin/env python3
"""Test phase_cross_llvm(): no-op when the three phase_mesa prerequisites
exist, runs bootstrap_cross_llvm.py (a fake script here, no LLVM build) into
the configured workdirs when they are missing, resumes after an interrupted
run, fails on a failing bootstrap, a bootstrap that leaves things missing, a
wrong llvm-config version, and a missing toolchain. Also checks phase_mesa's
error text and that the phase sits before mesa.

    python3 tests/test_cross_llvm_phase.py
"""
import importlib.util, io, os, shutil, tempfile, unittest
from contextlib import redirect_stderr, redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("spk", os.path.join(HERE, "..", "spk-compile.py"))
spk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(spk)

NAMES = ("CROSS_LLVM_WORKDIR", "CROSS_LLVM_BUILD", "CROSS_LLVM_CONFIG",
         "CROSS_CLANG_SRC_INCLUDE", "CROSS_SPIRV_TRANSLATOR_WORKDIR",
         "CROSS_SPIRV_TRANSLATOR_BUILD", "CROSS_LLVM_RUNNING_MARKER",
         "CROSS_LLVM_BOOTSTRAP", "CROSS_TOOLCHAIN_PREFIX", "CROSS_TOOLCHAIN_BIN")


class CrossLlvmPhase(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp()
        self.saved = {n: getattr(spk, n) for n in NAMES}
        self.saved_which = spk.shutil.which
        self.real_run = spk.subprocess.run
        spk.subprocess.run = self.fake_run
        spk.shutil.which = lambda tool, *a, **k: "/usr/bin/" + tool
        w = os.path.join(self.t, "llvm")
        sw = os.path.join(self.t, "spirv")
        spk.CROSS_LLVM_WORKDIR = w
        spk.CROSS_LLVM_BUILD = w + "/cross-build"
        spk.CROSS_LLVM_CONFIG = w + "/cross-build/bin/llvm-config"
        spk.CROSS_CLANG_SRC_INCLUDE = w + "/llvm-project-llvmorg-20.1.2/clang/include"
        spk.CROSS_SPIRV_TRANSLATOR_WORKDIR = sw
        spk.CROSS_SPIRV_TRANSLATOR_BUILD = sw + "/build"
        spk.CROSS_LLVM_RUNNING_MARKER = w + "/.bootstrap-running"
        spk.CROSS_TOOLCHAIN_PREFIX = os.path.join(self.t, "tc")
        spk.CROSS_TOOLCHAIN_BIN = spk.CROSS_TOOLCHAIN_PREFIX + "/bin"
        os.makedirs(spk.CROSS_TOOLCHAIN_BIN)
        self.touch(os.path.join(spk.CROSS_TOOLCHAIN_BIN, spk.CROSS_TRIPLET + "-gcc"))
        self.calls = os.path.join(self.t, "calls.log")
        spk.CROSS_LLVM_BOOTSTRAP = os.path.join(self.t, "bootstrap.py")
        self.set_bootstrap(version="20.1.2")

    def tearDown(self):
        for n, v in self.saved.items():
            setattr(spk, n, v)
        spk.shutil.which = self.saved_which
        spk.subprocess.run = self.real_run
        shutil.rmtree(self.t, ignore_errors=True)

    def fake_run(self, cmd, *a, **k):
        """llvm-config is a data file holding its version (a temp dir may be
        mounted noexec); "FAIL" makes it exit 1. Everything else runs for real."""
        if cmd[0] == spk.CROSS_LLVM_CONFIG:
            if not os.path.exists(cmd[0]):
                raise FileNotFoundError(cmd[0])
            out = open(cmd[0]).read().strip()
            if out == "FAIL":
                raise spk.subprocess.CalledProcessError(1, cmd)
            return spk.subprocess.CompletedProcess(cmd, 0, stdout=out + "\n", stderr="")
        return self.real_run(cmd, *a, **k)

    def touch(self, path, text=""):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def llvm_config(self, version):
        self.touch(spk.CROSS_LLVM_CONFIG, version)

    def make_prereqs(self, version="20.1.2"):
        self.llvm_config(version)
        os.makedirs(spk.CROSS_CLANG_SRC_INCLUDE)
        self.touch(spk.CROSS_SPIRV_TRANSLATOR_BUILD + "/LLVMSPIRVLib.pc")

    def set_bootstrap(self, version="20.1.2", exit_code=0, create=True):
        """A fake bootstrap_cross_llvm.py: logs the env it got, and (when
        create) writes the three prerequisites into the workdirs it was given."""
        body = f'''
import os, sys
w = os.environ["SMECHOS_LLVM_WORKDIR"]
s = os.environ["SMECHOS_SPIRV_TRANSLATOR_WORKDIR"]
with open({self.calls!r}, "a") as f:
    f.write("|".join([w, s, os.environ["SMECHOS_TOOLCHAIN_PREFIX"],
                      str(os.path.exists(os.path.join(w, ".bootstrap-running")))]) + "\\n")
if {create!r}:
    os.makedirs(w + "/cross-build/bin", exist_ok=True)
    with open(w + "/cross-build/bin/llvm-config", "w") as f:
        f.write("{version}")
    os.makedirs(w + "/llvm-project-llvmorg-20.1.2/clang/include", exist_ok=True)
    os.makedirs(s + "/build", exist_ok=True)
    open(s + "/build/LLVMSPIRVLib.pc", "w").close()
sys.exit({exit_code})
'''
        self.touch(spk.CROSS_LLVM_BOOTSTRAP, body)

    def bootstrap_calls(self):
        if not os.path.exists(self.calls):
            return []
        return open(self.calls).read().split()

    def run_phase(self):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return spk.phase_cross_llvm(self.t)

    def test_noop_when_prereqs_exist(self):
        self.make_prereqs()
        self.run_phase()
        self.assertEqual(self.bootstrap_calls(), [])

    def test_runs_bootstrap_with_our_paths(self):
        self.run_phase()
        calls = self.bootstrap_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0], "|".join([
            spk.CROSS_LLVM_WORKDIR, spk.CROSS_SPIRV_TRANSLATOR_WORKDIR,
            spk.CROSS_TOOLCHAIN_PREFIX, "True"]))
        self.assertEqual(spk._cross_llvm_missing(), [])
        self.assertFalse(os.path.exists(spk.CROSS_LLVM_RUNNING_MARKER))

    def test_second_run_does_not_rebuild(self):
        self.run_phase()
        self.run_phase()
        self.assertEqual(len(self.bootstrap_calls()), 1)

    def test_partial_prereqs_still_run(self):
        self.llvm_config("20.1.2")  # only llvm-config, rest missing
        self.run_phase()
        self.assertEqual(len(self.bootstrap_calls()), 1)

    def test_interrupted_run_resumes(self):
        self.make_prereqs()
        self.touch(spk.CROSS_LLVM_RUNNING_MARKER)
        self.run_phase()
        self.assertEqual(len(self.bootstrap_calls()), 1)
        self.assertFalse(os.path.exists(spk.CROSS_LLVM_RUNNING_MARKER))

    def test_failing_bootstrap_is_an_error_and_keeps_marker(self):
        self.set_bootstrap(exit_code=3, create=False)
        with self.assertRaises(SystemExit):
            self.run_phase()
        self.assertTrue(os.path.exists(spk.CROSS_LLVM_RUNNING_MARKER))

    def test_bootstrap_leaving_things_missing_is_an_error(self):
        self.set_bootstrap(create=False)
        with self.assertRaises(SystemExit):
            self.run_phase()

    def test_wrong_version_after_build_is_an_error(self):
        self.set_bootstrap(version="22.1.0")
        with self.assertRaises(SystemExit):
            self.run_phase()

    def test_wrong_version_of_existing_prereqs_is_an_error(self):
        self.make_prereqs(version="19.1.7")
        with self.assertRaises(SystemExit):
            self.run_phase()
        self.assertEqual(self.bootstrap_calls(), [])

    def test_broken_llvm_config_is_an_error(self):
        self.make_prereqs()
        self.touch(spk.CROSS_LLVM_CONFIG, "FAIL")
        with self.assertRaises(SystemExit):
            self.run_phase()

    def test_missing_toolchain_is_an_error_before_building(self):
        os.remove(os.path.join(spk.CROSS_TOOLCHAIN_BIN, spk.CROSS_TRIPLET + "-gcc"))
        with self.assertRaises(SystemExit):
            self.run_phase()
        self.assertEqual(self.bootstrap_calls(), [])

    def test_missing_host_tool_is_an_error(self):
        spk.shutil.which = lambda tool, *a, **k: None if tool == "ninja" else "/usr/bin/" + tool
        with self.assertRaises(SystemExit):
            self.run_phase()
        self.assertEqual(self.bootstrap_calls(), [])

    def test_mesa_error_points_at_the_phase(self):
        buf = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(buf):
            with self.assertRaises(SystemExit):
                spk.phase_mesa(self.t)
        self.assertIn("cross-llvm", buf.getvalue())
        self.assertNotIn("run bootstrap_cross_llvm.py", buf.getvalue())


class Wiring(unittest.TestCase):
    def test_phase_is_before_mesa_in_every_profile_with_mesa(self):
        for prof, phases in spk.PROFILES.items():
            names = [n for n, _, _ in phases]
            if "mesa" in names:
                self.assertIn("cross-llvm", names, prof)
                self.assertLess(names.index("cross-llvm"), names.index("mesa"), prof)

    def test_version_matches_bootstrap_script(self):
        src = open(spk.CROSS_LLVM_BOOTSTRAP).read()
        self.assertIn(f'LLVM_TAG = "llvmorg-{spk.CROSS_LLVM_VERSION}"', src)
        self.assertIn(f"llvm-project-llvmorg-{spk.CROSS_LLVM_VERSION}/clang/include",
                      open(os.path.join(HERE, "..", "spk-compile.py")).read())


if __name__ == "__main__":
    unittest.main()
