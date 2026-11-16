#!/usr/bin/env python3
"""Test the upstream data helpers that replace build-container copies:
_move_container_identical_files() (moves only byte-identical copies, never
deletes, honours report mode), _install_dejavu_fonts() (installs from a
pinned tarball, rejects a wrong SHA-256, is idempotent) and
_require_xkeyboard_config() (fails when the from-source data is missing).

    python3 tests/test_upstream_data.py
"""
import hashlib, importlib.util, io, os, shutil, tarfile, tempfile, unittest
from contextlib import redirect_stderr

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("spk", os.path.join(HERE, "..", "spk-compile.py"))
spk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(spk)


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.t = os.path.join(self.tmp, "root")
        os.makedirs(self.t)
        self._saved = (spk.BUILD_TMP, spk.STAMP_DIR, spk.DEJAVU_SHA256)
        spk.BUILD_TMP = os.path.join(self.tmp, "build-tmp")
        spk.STAMP_DIR = os.path.join(self.tmp, "stamps")
        os.environ.pop("SMECHOS_CONTAINER_FALLBACK_PRUNE", None)

    def tearDown(self):
        spk.BUILD_TMP, spk.STAMP_DIR, spk.DEJAVU_SHA256 = self._saved
        os.environ.pop("SMECHOS_CONTAINER_FALLBACK_PRUNE", None)
        shutil.rmtree(self.tmp, ignore_errors=True)


class MoveContainerIdentical(Base):
    def setUp(self):
        super().setUp()
        self.cont = os.path.join(self.tmp, "container", "xkb")
        self.dst = os.path.join(self.t, "usr", "share", "X11", "xkb")
        write(os.path.join(self.cont, "symbols", "us"), b"ubuntu us")
        write(os.path.join(self.cont, "symbols", "ubuntu-only"), b"extra")
        write(os.path.join(self.cont, "rules", "base"), b"ubuntu base")
        os.symlink("base", os.path.join(self.cont, "rules", "evdev"))
        # target: an identical copy, a changed file, an identical symlink,
        # and a file the container never had
        write(os.path.join(self.dst, "symbols", "us"), b"ubuntu us")
        write(os.path.join(self.dst, "symbols", "ubuntu-only"), b"extra")
        write(os.path.join(self.dst, "rules", "base"), b"upstream base")
        os.symlink("base", os.path.join(self.dst, "rules", "evdev"))
        write(os.path.join(self.dst, "symbols", "ours"), b"ours")

    def test_moves_only_identical(self):
        moved = spk._move_container_identical_files(self.t, "usr/share/X11/xkb", self.cont)
        self.assertEqual(moved, ["rules/evdev", "symbols/ubuntu-only", "symbols/us"])
        self.assertTrue(os.path.isfile(os.path.join(self.dst, "rules", "base")))
        self.assertTrue(os.path.isfile(os.path.join(self.dst, "symbols", "ours")))
        self.assertFalse(os.path.lexists(os.path.join(self.dst, "rules", "evdev")))
        bdir = os.path.join(self.tmp, "spk-compile-sources", spk.CONTAINER_DATA_MOVED_DIRNAME)
        kept = sorted(os.path.relpath(os.path.join(r, f), bdir).split(os.sep, 1)[1]
                      for r, _d, fs in os.walk(bdir) for f in fs)
        self.assertEqual(kept, ["usr/share/X11/xkb/rules/evdev",
                                "usr/share/X11/xkb/symbols/ubuntu-only",
                                "usr/share/X11/xkb/symbols/us"])

    def test_report_mode_moves_nothing(self):
        os.environ["SMECHOS_CONTAINER_FALLBACK_PRUNE"] = "report"
        moved = spk._move_container_identical_files(self.t, "usr/share/X11/xkb", self.cont)
        self.assertEqual(len(moved), 3)
        self.assertTrue(os.path.isfile(os.path.join(self.dst, "symbols", "us")))

    def test_removes_dirs_left_empty(self):
        write(os.path.join(self.cont, "only", "a"), b"a")
        write(os.path.join(self.dst, "only", "a"), b"a")
        spk._move_container_identical_files(self.t, "usr/share/X11/xkb", self.cont)
        self.assertFalse(os.path.exists(os.path.join(self.dst, "only")))
        self.assertTrue(os.path.isdir(self.dst))

    def test_missing_dirs(self):
        self.assertEqual(spk._move_container_identical_files(self.t, "nope", self.cont), [])
        self.assertEqual(spk._move_container_identical_files(
            self.t, "usr/share/X11/xkb", os.path.join(self.tmp, "nope")), [])


class DejaVu(Base):
    FACES = ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf", "DejaVuSansMono.ttf")
    CONFS = ("57-dejavu-sans.conf", "57-dejavu-sans-mono.conf", "20-unhint-small-dejavu-sans.conf")

    def setUp(self):
        super().setUp()
        src = os.path.join(self.tmp, "pkg", f"dejavu-fonts-ttf-{spk.DEJAVU_VER}")
        for f in self.FACES:
            write(os.path.join(src, "ttf", f), f"font {f}".encode())
        for f in self.CONFS:
            write(os.path.join(src, "fontconfig", f), f"<fontconfig>{f}</fontconfig>".encode())
        cache = os.path.join(self.tmp, "spk-compile-sources")
        os.makedirs(cache)
        self.tar = os.path.join(cache, f"dejavu-fonts-ttf-{spk.DEJAVU_VER}.tar.bz2")
        with tarfile.open(self.tar, "w:bz2") as tf:
            tf.add(src, arcname=os.path.basename(src))
        spk.DEJAVU_SHA256 = hashlib.sha256(open(self.tar, "rb").read()).hexdigest()

    def test_install(self):
        spk._install_dejavu_fonts(self.t)
        fdir = os.path.join(self.t, spk.DEJAVU_FONT_DIR)
        self.assertEqual(sorted(os.listdir(fdir)), sorted(self.FACES))
        avail = os.path.join(self.t, "usr", "share", "fontconfig", "conf.avail")
        self.assertEqual(sorted(os.listdir(avail)),
                         ["57-dejavu-sans-mono.conf", "57-dejavu-sans.conf"])   # no 20-unhint
        link = os.path.join(self.t, "etc", "fonts", "conf.d", "57-dejavu-sans.conf")
        self.assertEqual(os.readlink(link), "/usr/share/fontconfig/conf.avail/57-dejavu-sans.conf")
        man = os.path.join(self.tmp, "spk-compile-sources", spk.SPKG_MANIFEST_DIRNAME,
                           "dejavu-fonts.filelist")
        self.assertIn("DejaVuSans.ttf", open(man).read())

    def test_replaces_existing_link_and_is_idempotent(self):
        confd = os.path.join(self.t, "etc", "fonts", "conf.d")
        os.makedirs(confd)
        os.symlink("/somewhere/else", os.path.join(confd, "57-dejavu-sans.conf"))
        spk._install_dejavu_fonts(self.t)
        self.assertEqual(os.readlink(os.path.join(confd, "57-dejavu-sans.conf")),
                         "/usr/share/fontconfig/conf.avail/57-dejavu-sans.conf")
        os.remove(self.tar)                       # a second run must not download
        spk._install_dejavu_fonts(self.t)

    def test_wrong_checksum_fails(self):
        spk.DEJAVU_SHA256 = "0" * 64
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            spk._install_dejavu_fonts(self.t)
        self.assertFalse(os.path.exists(os.path.join(self.t, spk.DEJAVU_FONT_DIR, "DejaVuSans.ttf")))


class RequireXkeyboardConfig(Base):
    def test_present(self):
        xkb = os.path.join(self.t, "usr", "share", "X11", "xkb")
        write(os.path.join(xkb, "rules", "evdev"), b"r")
        write(os.path.join(xkb, "symbols", "us"), b"s")
        write(os.path.join(self.t, "usr", "share", "pkgconfig", "xkeyboard-config.pc"), b"p")
        spk._require_xkeyboard_config(self.t, "test")

    def test_missing(self):
        write(os.path.join(self.t, "usr", "share", "X11", "xkb", "rules", "evdev"), b"r")
        buf = io.StringIO()
        with redirect_stderr(buf), self.assertRaises(SystemExit):
            spk._require_xkeyboard_config(self.t, "test")


if __name__ == "__main__":
    unittest.main(verbosity=2)
