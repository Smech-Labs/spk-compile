#!/usr/bin/env python3
"""Test _gdk_pixbuf_tools_install(): the gdk-pixbuf-csource wrapper runs the
cross-built ELF through the toolchain loader (--library-path, never
LD_LIBRARY_PATH), refuses a non-cross-built binary, fails when the tool does
not run, and can be called again once {target}/usr/bin holds the wrapper.
A fake shell script stands in for the loader; no toolchain is needed.

    python3 tests/test_gdk_pixbuf_tools.py
"""
import importlib.util, io, os, shutil, tempfile, unittest
from contextlib import redirect_stderr, redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("spk", os.path.join(HERE, "..", "spk-compile.py"))
spk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(spk)


class GdkPixbufTools(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp()
        self.target = os.path.join(self.t, "root")
        os.makedirs(os.path.join(self.target, "usr", "bin"))
        self.sysroot = os.path.join(self.t, "sysroot-lib")
        os.makedirs(self.sysroot)
        self.loader_log = os.path.join(self.t, "loader.log")
        self.set_loader(0)
        self.elf = os.path.join(self.target, "usr", "bin", "gdk-pixbuf-csource")
        with open(self.elf, "wb") as f:
            f.write(b"\x7fELF fake")
        os.chmod(self.elf, 0o755)
        self.saved = (spk.CROSS_SYSROOT_LIB, spk.GDK_PIXBUF_TOOLS_BIN,
                      spk.GDK_PIXBUF_TOOLS_REAL, spk._is_cross_built)
        spk.CROSS_SYSROOT_LIB = self.sysroot
        spk.GDK_PIXBUF_TOOLS_BIN = os.path.join(self.t, "tools", "bin")
        spk.GDK_PIXBUF_TOOLS_REAL = os.path.join(self.t, "tools", "real")
        spk._is_cross_built = lambda p: True

    def tearDown(self):
        (spk.CROSS_SYSROOT_LIB, spk.GDK_PIXBUF_TOOLS_BIN,
         spk.GDK_PIXBUF_TOOLS_REAL, spk._is_cross_built) = self.saved
        shutil.rmtree(self.t, ignore_errors=True)

    def set_loader(self, code, msg=""):
        p = os.path.join(self.sysroot, "ld-linux-x86-64.so.2")
        with open(p, "w") as f:
            f.write(f'#!/bin/sh\necho "$@" > "{self.loader_log}"\n'
                    f'[ -n "{msg}" ] && echo "{msg}" >&2\nexit {code}\n')
        os.chmod(p, 0o755)

    def run_install(self):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return spk._gdk_pixbuf_tools_install(self.target)

    def test_wrapper_uses_loader_and_library_path(self):
        w = self.run_install()["gdk-pixbuf-csource"]
        body = open(w).read()
        self.assertIn(os.path.join(self.sysroot, "ld-linux-x86-64.so.2"), body)
        self.assertIn("--library-path", body)
        self.assertNotIn("LD_LIBRARY_PATH", body)
        self.assertNotIn("/usr/bin/gdk-pixbuf-csource", body.replace(self.target, ""))
        self.assertIn(os.path.join(spk.GDK_PIXBUF_TOOLS_REAL, "gdk-pixbuf-csource"), body)
        with open(self.loader_log) as f:
            self.assertIn("--help", f.read())

    def test_second_call_with_wrapper_in_target(self):
        w = self.run_install()["gdk-pixbuf-csource"]
        shutil.copy2(w, self.elf)  # an interrupted gtk3 run left the wrapper
        self.assertIn("gdk-pixbuf-csource", self.run_install())

    def test_missing_tool_is_an_error(self):
        os.remove(self.elf)
        with self.assertRaises(SystemExit):
            self.run_install()

    def test_not_cross_built_is_an_error(self):
        spk._is_cross_built = lambda p: False
        with self.assertRaises(SystemExit):
            self.run_install()

    def test_loader_failure_is_an_error(self):
        self.set_loader(127, "no such file")
        with self.assertRaises(SystemExit):
            self.run_install()

    def test_missing_library_is_an_error(self):
        self.set_loader(1, "error while loading shared libraries: libgdk_pixbuf-2.0.so.0")
        with self.assertRaises(SystemExit):
            self.run_install()

    def test_usage_exit_1_is_accepted(self):
        self.set_loader(1, "usage")
        self.assertIn("gdk-pixbuf-csource", self.run_install())


if __name__ == "__main__":
    unittest.main()
