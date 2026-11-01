#!/usr/bin/env python3
"""Test _require_cross_pkgconfig(): accepts cross-built .pc files (libdir under
/usr/lib), rejects missing ones and Debian/Ubuntu container copies (libdir in
the multiarch dir). The libdir lines are the real ones from the upstream
builds (native smoke build, same flags as phase_kwin_cross_deps) and from
Ubuntu 24.04's xi.pc.

    python3 tests/test_require_cross_pkgconfig.py
"""
import importlib.util, io, os, shutil, tempfile, unittest
from contextlib import redirect_stderr

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("spk", os.path.join(HERE, "..", "spk-compile.py"))
spk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(spk)

CROSS = {"epoxy": "${prefix}/lib", "lcms2": "/usr/lib", "libxcvt": "${prefix}/lib",
         "xi": "/usr/lib", "xkbfile": "${exec_prefix}/lib", "xtst": "/usr/lib"}


class RequireCrossPkgconfig(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp()
        self.pcdir = os.path.join(self.t, "usr", "lib", "pkgconfig")
        os.makedirs(self.pcdir)
        for n, libdir in CROSS.items():
            with open(os.path.join(self.pcdir, f"{n}.pc"), "w") as f:
                f.write(f"prefix=/usr\nexec_prefix=${{prefix}}\nlibdir={libdir}\n")

    def tearDown(self):
        shutil.rmtree(self.t)

    def check(self, names):
        buf = io.StringIO()
        with redirect_stderr(buf):
            try:
                spk._require_cross_pkgconfig(self.t, names, "hint")
            except SystemExit as e:
                return e.code, buf.getvalue()
        return None, buf.getvalue()

    def test_all_cross_built_passes(self):
        self.assertEqual(self.check(tuple(CROSS)), (None, ""))

    def test_container_copy_fails(self):
        with open(os.path.join(self.pcdir, "xi.pc"), "w") as f:
            f.write("prefix=/usr\nexec_prefix=${prefix}\nlibdir=${prefix}/lib/x86_64-linux-gnu\n")
        code, msg = self.check(tuple(CROSS))
        self.assertEqual(code, 1)
        self.assertIn("xi.pc is a container copy", msg)

    def test_missing_fails(self):
        code, msg = self.check(("xcursor",))
        self.assertEqual(code, 1)
        self.assertIn("xcursor.pc missing", msg)

    def test_share_pkgconfig_accepted(self):
        d = os.path.join(self.t, "usr", "share", "pkgconfig"); os.makedirs(d)
        with open(os.path.join(d, "xkeyboard-config.pc"), "w") as f:
            f.write("prefix=/usr\ndatadir=${prefix}/share\n")
        self.assertEqual(self.check(("xkeyboard-config",)), (None, ""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
