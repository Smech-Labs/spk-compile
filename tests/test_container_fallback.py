#!/usr/bin/env python3
"""Test _container_fallback_audit(): DT_NEEDED walk from the image's ELF files,
transitive through container copies, dlopen keep-list, report vs apply.

    python3 tests/test_container_fallback.py
"""
import importlib.util, os, shutil, subprocess, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("spk", os.path.join(HERE, "..", "spk-compile.py"))
spk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(spk)
CROSS = "GCC: (crosstool-NG 1.27.0) 14.2.0"


def stamp(path, comment):
    subprocess.run(["objcopy", "--remove-section", ".comment", path], check=True)
    if comment:
        cf = path + ".c"
        open(cf, "wb").write(comment.encode() + b"\0")
        subprocess.run(["objcopy", "--add-section", f".comment={cf}",
                        "--set-section-flags", ".comment=readonly", path], check=True)
        os.remove(cf)


def lib(d, soname, needs=(), comment=None, real=None):
    src = os.path.join(d, soname + ".c")
    open(src, "w").write(f"int f_{abs(hash(soname))}(void){{return 1;}}\n")
    out = os.path.join(d, real or soname)
    cmd = ["gcc", "-shared", "-fPIC", "-o", out, src, f"-Wl,-soname,{soname}", f"-L{d}",
           "-Wl,--no-as-needed"]
    cmd += [f"-l:{n}" for n in needs]
    subprocess.run(cmd, check=True)
    os.remove(src)
    stamp(out, comment)
    if real and real != soname:
        os.symlink(real, os.path.join(d, soname))
    return out


class ContainerFallback(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.t = os.path.join(self.tmp, "root")
        self.top = os.path.join(self.t, "usr", "lib")
        self.multi = os.path.join(self.top, spk.MULTIARCH_TRIPLET)
        os.makedirs(self.multi)
        os.makedirs(os.path.join(self.t, "usr", "bin"))
        # container copies (stripped = no .comment, like Debian packages)
        lib(self.multi, "libb.so.1", real="libb.so.1.0.0")
        lib(self.multi, "liba.so.1", needs=["libb.so.1"], real="liba.so.1.2.0")
        lib(self.multi, "libunused.so.3", real="libunused.so.3.0.0")
        lib(self.multi, "libnss_mdns.so.2")
        lib(self.multi, "libshadow.so.5", real="libshadow.so.5.0.0")
        # cross build of libshadow in usr/lib wins resolution -> container copy unused
        lib(self.top, "libshadow.so.5", comment=CROSS, real="libshadow.so.5.1.0")
        # a cross-built program needing liba (container) and libshadow (cross)
        src = os.path.join(self.tmp, "p.c"); open(src, "w").write("int main(void){return 0;}\n")
        self.prog = os.path.join(self.t, "usr", "bin", "prog")
        subprocess.run(["gcc", "-o", self.prog, src, f"-L{self.multi}", f"-L{self.top}",
                        "-Wl,--no-as-needed", "-l:liba.so.1", "-l:libshadow.so.5"], check=True)
        stamp(self.prog, CROSS)
        os.environ.pop("SMECHOS_CONTAINER_FALLBACK_PRUNE", None)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_report(self):
        needed, prune, keep = spk._container_fallback_audit(self.t, apply=False)
        self.assertEqual(needed, ["liba.so.1.2.0", "libb.so.1.0.0"])     # transitive
        self.assertEqual(prune, ["libshadow.so.5.0.0", "libunused.so.3.0.0"])
        self.assertEqual(keep, ["libnss_mdns.so.2"])
        self.assertTrue(os.path.exists(os.path.join(self.multi, "libunused.so.3.0.0")))
        rep = open(os.path.join(self.tmp, "spk-compile-sources", "container-fallback-report.txt")).read()
        self.assertIn("NEEDED\tliba.so.1.2.0", rep)
        self.assertIn("PRUNE\tlibunused.so.3.0.0", rep)

    def test_apply(self):
        spk._container_fallback_audit(self.t, apply=True)
        names = set(os.listdir(self.multi))
        self.assertNotIn("libunused.so.3.0.0", names)
        self.assertNotIn("libunused.so.3", names)          # its symlink too
        self.assertNotIn("libshadow.so.5.0.0", names)
        for n in ("liba.so.1.2.0", "liba.so.1", "libb.so.1.0.0", "libnss_mdns.so.2"):
            self.assertIn(n, names)
        self.assertTrue(os.path.exists(os.path.join(self.top, "libshadow.so.5.1.0")))
        # moved, not deleted
        bdir = os.path.join(self.tmp, "spk-compile-sources", "container-fallback-pruned")
        moved = [f for _r, _d, fs in os.walk(bdir) for f in fs]
        self.assertEqual(sorted(moved), ["libshadow.so.5.0.0", "libunused.so.3.0.0"])

    def test_default_is_apply_and_env_report(self):
        os.environ["SMECHOS_CONTAINER_FALLBACK_PRUNE"] = "report"
        spk._container_fallback_audit(self.t)
        self.assertIn("libunused.so.3.0.0", os.listdir(self.multi))
        os.environ.pop("SMECHOS_CONTAINER_FALLBACK_PRUNE")
        spk._container_fallback_audit(self.t)
        self.assertNotIn("libunused.so.3.0.0", os.listdir(self.multi))


if __name__ == "__main__":
    unittest.main(verbosity=2)
