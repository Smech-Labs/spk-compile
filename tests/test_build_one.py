#!/usr/bin/env python3
"""Test spk-compile.py --one (used by build-one.sh): the download.kde.org
directory for each track, and that it refuses a target that is not a build
root before building anything.

    python3 tests/test_build_one.py
"""
import importlib.util, io, os, shutil, tempfile, unittest
from contextlib import redirect_stderr, redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("spk", os.path.join(HERE, "..", "spk-compile.py"))
spk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(spk)


class KdeOneBaseUrl(unittest.TestCase):
    def test_plasma(self):
        self.assertEqual(spk._kde_one_base_url("plasma", "6.8.0"),
                         "https://download.kde.org/stable/plasma/6.8.0")

    def test_gear(self):
        self.assertEqual(spk._kde_one_base_url("gear", "25.08.3"),
                         "https://download.kde.org/stable/release-service/25.08.3/src")

    def test_kf6_uses_major_minor_dir(self):
        self.assertEqual(spk._kde_one_base_url("kf6", "6.31.0"),
                         "https://download.kde.org/stable/frameworks/6.31")


class CmdOneGuards(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp()
        self.built = []
        self._saved = (spk._kde_pkg, spk.host_preflight, spk._activate_glib_tools)
        spk._kde_pkg = lambda *a, **k: self.built.append(a)
        spk.host_preflight = lambda quiet=False: []
        spk._activate_glib_tools = lambda: None

    def tearDown(self):
        spk._kde_pkg, spk.host_preflight, spk._activate_glib_tools = self._saved
        shutil.rmtree(self.t)

    def run_one(self, track="plasma"):
        buf = io.StringIO()
        with redirect_stderr(buf), redirect_stdout(io.StringIO()):
            try:
                spk.cmd_one(self.t, "konsole", "25.08.3", track)
            except SystemExit as e:
                return e.code, buf.getvalue()
        return 0, buf.getvalue()

    def test_rejects_unknown_track(self):
        code, out = self.run_one(track="apps")
        self.assertNotEqual(code, 0)
        self.assertIn("Unknown track", out)
        self.assertEqual(self.built, [])

    def test_rejects_extracted_image(self):
        # An extracted image has the multiarch libdir but no headers.
        os.makedirs(os.path.join(self.t, "usr", "lib", spk.MULTIARCH_TRIPLET))
        code, out = self.run_one()
        self.assertNotEqual(code, 0)
        self.assertIn("not a SmechOS build root", out)
        self.assertEqual(self.built, [])


if __name__ == "__main__":
    unittest.main()
