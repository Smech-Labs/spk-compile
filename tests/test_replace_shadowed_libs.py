#!/usr/bin/env python3
"""Regression test for _replace_shadowed_container_libs() in spk-compile.py.

Builds tiny real shared libraries with the host gcc, stamps their .comment
the way the cross-toolchain (crosstool-NG) and Ubuntu's gcc do, lays them out
like a SmechOS build root (cross build in usr/lib, container copy in the
multiarch dir), runs the function, then asks ldconfig -r which file the
target's cache resolves each SONAME to. Needs gcc, objcopy, readelf, ldconfig.

    python3 tests/test_replace_shadowed_libs.py
"""
import importlib.util, os, shutil, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("spk", os.path.join(HERE, "..", "spk-compile.py"))
spk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(spk)

CROSS = "GCC: (crosstool-NG 1.27.0) 14.2.0"
UBUNTU = "GCC: (Ubuntu 13.3.0-6ubuntu2~24.04) 13.3.0"


def mklib(out, soname, versions, comment, work):
    """Shared lib with SONAME `soname`, one symbol per version node, and a
    .comment of exactly `comment` (None = stripped, like a Debian package)."""
    c = os.path.join(work, "x.c")
    m = os.path.join(work, "x.map")
    with open(c, "w") as f:
        for i, v in enumerate(versions):
            if not v.endswith("!"):
                f.write(f"int f{i}(void){{return {i};}}\n")
    with open(m, "w") as f:
        prev = None
        for i, v in enumerate(versions):
            empty = v.endswith("!")
            v = v.rstrip("!")
            body = "" if empty else f"global: f{i}; "
            f.write(f"{v} {{ {body}" + ("local: *; " if i == 0 else "") +
                    "}" + (f" {prev}" if prev else "") + ";\n")
            prev = v
    subprocess.run(["gcc", "-shared", "-fPIC", "-o", out, c, f"-Wl,-soname,{soname}",
                    f"-Wl,--version-script,{m}"], check=True)
    subprocess.run(["objcopy", "--remove-section", ".comment", out], check=True)
    if comment is not None:
        cf = os.path.join(work, "comment.bin")
        with open(cf, "wb") as f:
            f.write(comment.encode() + b"\0")
        subprocess.run(["objcopy", "--add-section", f".comment={cf}",
                        "--set-section-flags", ".comment=readonly", out], check=True)


class ReplaceShadowedLibs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.work = os.path.join(self.tmp, "work"); os.makedirs(self.work)
        self.target = os.path.join(self.tmp, "smechos_build_root")
        self.top = os.path.join(self.target, "usr", "lib")
        self.multi = os.path.join(self.top, spk.MULTIARCH_TRIPLET)
        os.makedirs(self.multi)
        os.makedirs(os.path.join(self.target, "etc", "ld.so.conf.d"))
        with open(os.path.join(self.target, "etc", "ld.so.conf"), "w") as f:
            f.write("include /etc/ld.so.conf.d/*.conf\n")
        with open(os.path.join(self.target, "etc", "ld.so.conf.d",
                               f"{spk.MULTIARCH_TRIPLET}.conf"), "w") as f:
            f.write(f"/usr/lib/{spk.MULTIARCH_TRIPLET}\n/usr/lib\n")
        os.environ.pop("SMECHOS_REPLACE_SHADOWED_LIBS", None)

        L = lambda *a: mklib(*a, work=self.work)
        # 1. classic shadowing: container 1.1 (older, FOO_1) vs cross 1.2 (FOO_1, FOO_2).
        L(os.path.join(self.top, "libfoo.so.1.2.0"), "libfoo.so.1", ["FOO_1", "FOO_2"], CROSS)
        os.symlink("libfoo.so.1.2.0", os.path.join(self.top, "libfoo.so.1"))
        L(os.path.join(self.multi, "libfoo.so.1.1.0"), "libfoo.so.1", ["FOO_1"], None)
        os.symlink("libfoo.so.1.1.0", os.path.join(self.multi, "libfoo.so.1"))
        os.symlink("libfoo.so.1.1.0", os.path.join(self.multi, "libfoo.so"))
        # 1b. container file with a HIGHER version number than ours: ldconfig
        # would pick it by number, so it must be removed too.
        L(os.path.join(self.multi, "libfoo.so.1.9.0"), "libfoo.so.1", ["FOO_1"], UBUNTU)
        # 1c. the real dbus case: private version node renamed between releases.
        L(os.path.join(self.top, "libdbus-1.so.3.38.3"), "libdbus-1.so.3",
          ["LIBDBUS_1_3", "LIBDBUS_PRIVATE_1.16.2"], CROSS)
        L(os.path.join(self.multi, "libdbus-1.so.3.32.4"), "libdbus-1.so.3",
          ["LIBDBUS_1_3", "LIBDBUS_PRIVATE_1.14.10"], None)
        os.symlink("libdbus-1.so.3.32.4", os.path.join(self.multi, "libdbus-1.so.3"))
        # 1d. inverted layout (libdbus-1 on the real build root, R1): cross
        # build only in the multiarch dir, container copy in usr/lib, with a
        # dev link chain libinv.so -> libinv.so.3 -> libinv.so.3.32.4.
        L(os.path.join(self.multi, "libinv.so.3.38.3"), "libinv.so.3", ["INV_1", "INV_2"], CROSS)
        os.symlink("libinv.so.3.38.3", os.path.join(self.multi, "libinv.so.3"))
        L(os.path.join(self.top, "libinv.so.3.32.4"), "libinv.so.3", ["INV_1"], None)
        os.symlink("libinv.so.3.32.4", os.path.join(self.top, "libinv.so.3"))
        os.symlink("libinv.so.3", os.path.join(self.top, "libinv.so"))
        # 1e. two cross builds of one library in usr/lib (libdrm 2.4.123 next
        # to 2.4.127, R1); the SONAME link points at the newer one, which
        # must win even though the older one sorts first.
        L(os.path.join(self.top, "libdrmx.so.2.4.123"), "libdrmx.so.2", ["DRM_1"], CROSS)
        L(os.path.join(self.top, "libdrmx.so.2.4.127"), "libdrmx.so.2", ["DRM_1"], CROSS)
        os.symlink("libdrmx.so.2.4.127", os.path.join(self.top, "libdrmx.so.2"))
        L(os.path.join(self.multi, "libdrmx.so.2.4.120"), "libdrmx.so.2", ["DRM_1"], None)
        os.symlink("libdrmx.so.2.4.120", os.path.join(self.multi, "libdrmx.so.2"))
        # 1f. same, but no SONAME link in usr/lib: the highest version wins.
        L(os.path.join(self.top, "libnolink.so.1.9.0"), "libnolink.so.1", ["NL_1"], CROSS)
        L(os.path.join(self.top, "libnolink.so.1.10.0"), "libnolink.so.1", ["NL_1"], CROSS)
        L(os.path.join(self.multi, "libnolink.so.1.2.0"), "libnolink.so.1", ["NL_1"], None)
        os.symlink("libnolink.so.1.2.0", os.path.join(self.multi, "libnolink.so.1"))
        # 1g. the ncurses case: the container copy has an EMPTY version node
        # (NCURSES6_TINFO_6.4.current) the cross build lacks -> still replaced.
        L(os.path.join(self.top, "libncw.so.6.5"), "libncw.so.6", ["NCW_6", "NCW_6.5.current!"], CROSS)
        L(os.path.join(self.multi, "libncw.so.6.4"), "libncw.so.6", ["NCW_6", "NCW_6.4.current!"], None)
        os.symlink("libncw.so.6.4", os.path.join(self.multi, "libncw.so.6"))
        # 1h. the nettle case: release-specific INTERNAL version nodes
        # (NETTLE_INTERNAL_8_8 vs 8_9) are not an ABI downgrade -> replaced,
        # or the cross-built libgnutls hits "undefined symbol" at runtime.
        L(os.path.join(self.top, "libnetx.so.8.9"), "libnetx.so.8", ["NETX_8", "NETX_INTERNAL_8_9"], CROSS)
        L(os.path.join(self.multi, "libnetx.so.8.8"), "libnetx.so.8", ["NETX_8", "NETX_INTERNAL_8_8"], None)
        os.symlink("libnetx.so.8.8", os.path.join(self.multi, "libnetx.so.8"))
        # 1i. the curl case: the container copy defines a node (CURLX_OPENSSL_4)
        # the cross build lacks, but no file in the root requires it -> replaced.
        L(os.path.join(self.top, "libcurlx.so.4.8.0"), "libcurlx.so.4", ["CURLX_X"], CROSS)
        os.symlink("libcurlx.so.4.8.0", os.path.join(self.top, "libcurlx.so.4"))
        L(os.path.join(self.multi, "libcurlx.so.4.8.0"), "libcurlx.so.4",
          ["CURLX_X", "CURLX_OPENSSL_4"], None)
        os.symlink("libcurlx.so.4.8.0", os.path.join(self.multi, "libcurlx.so.4"))
        # 2. ABI downgrade: container defines BAR_3 that the cross build lacks.
        L(os.path.join(self.top, "libbar.so.2.0.0"), "libbar.so.2", ["BAR_1"], CROSS)
        L(os.path.join(self.multi, "libbar.so.2.5.0"), "libbar.so.2", ["BAR_1", "BAR_3"], None)
        os.symlink("libbar.so.2.5.0", os.path.join(self.multi, "libbar.so.2"))
        # ... and a binary that really binds to BAR_3, which is what makes the
        # downgrade real (a node nobody requires is not an ABI problem, see 1i).
        os.makedirs(os.path.join(self.target, "usr", "bin"), exist_ok=True)
        cc = os.path.join(self.work, "barclient.c")
        with open(cc, "w") as f:
            f.write("int f1(void);\nint main(void){return f1();}\n")
        subprocess.run(["gcc", "-o", os.path.join(self.target, "usr", "bin", "barclient"),
                        cc, os.path.join(self.multi, "libbar.so.2.5.0")], check=True)
        # 3. both cross-built (e.g. KDE installed into multiarch): leave alone.
        L(os.path.join(self.top, "libkf.so.6.0.0"), "libkf.so.6", ["KF_6"], CROSS)
        L(os.path.join(self.multi, "libkf.so.6.1.0"), "libkf.so.6", ["KF_6"], CROSS)
        os.symlink("libkf.so.6.1.0", os.path.join(self.multi, "libkf.so.6"))
        # 4. container-only library (nothing cross-built): leave alone.
        L(os.path.join(self.multi, "libonly.so.3.0.0"), "libonly.so.3", ["ONLY_1"], None)
        os.symlink("libonly.so.3.0.0", os.path.join(self.multi, "libonly.so.3"))
        # 5. top-level container library (not cross-built) next to a multiarch copy: ignore.
        L(os.path.join(self.top, "libdeb.so.1.0.0"), "libdeb.so.1", ["DEB_1"], UBUNTU)
        L(os.path.join(self.multi, "libdeb.so.1.0.0"), "libdeb.so.1", ["DEB_1"], None)
        os.symlink("libdeb.so.1.0.0", os.path.join(self.multi, "libdeb.so.1"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def cache(self):
        subprocess.run(["ldconfig", "-r", self.target], check=True,
                       stderr=subprocess.DEVNULL)
        out = subprocess.run(["ldconfig", "-r", self.target, "-p"],
                             capture_output=True, text=True).stdout
        res = {}
        for line in out.splitlines():
            if "=>" in line:
                so = line.strip().split()[0]
                res.setdefault(so, line.split("=>")[1].strip())
        return res

    def test_classification(self):
        self.assertTrue(spk._is_cross_built(os.path.join(self.top, "libfoo.so.1.2.0")))
        self.assertFalse(spk._is_cross_built(os.path.join(self.multi, "libfoo.so.1.1.0")))
        self.assertFalse(spk._is_cross_built(os.path.join(self.multi, "libfoo.so.1.9.0")))
        so, vd = spk._elf_soname_and_verdefs(os.path.join(self.top, "libfoo.so.1.2.0"))
        self.assertEqual((so, vd), ("libfoo.so.1", {"FOO_1", "FOO_2"}))

    def test_report_only_changes_nothing(self):
        before = sorted(os.listdir(self.multi))
        replaced, kept = spk._replace_shadowed_container_libs(self.target, apply=False)
        self.assertEqual(sorted(r[0] for r in replaced),
                         ["libcurlx.so.4", "libdbus-1.so.3", "libdrmx.so.2", "libfoo.so.1", "libinv.so.3", "libncw.so.6", "libnetx.so.8", "libnolink.so.1"])
        self.assertEqual(sorted(os.listdir(self.multi)), before)

    def test_env_disable(self):
        os.environ["SMECHOS_REPLACE_SHADOWED_LIBS"] = "0"
        self.assertEqual(spk._replace_shadowed_container_libs(self.target), ([], []))

    def test_apply(self):
        # Precondition: without the fix the container copy wins (the bug).
        root = lambda p: os.path.join(self.target, p.lstrip("/"))
        self.assertFalse(spk._is_cross_built(root(self.cache()["libfoo.so.1"])))

        replaced, kept = spk._replace_shadowed_container_libs(self.target)
        self.assertEqual(sorted(r[0] for r in replaced),
                         ["libcurlx.so.4", "libdbus-1.so.3", "libdrmx.so.2", "libfoo.so.1", "libinv.so.3", "libncw.so.6", "libnetx.so.8", "libnolink.so.1"])
        self.assertEqual([k[0] for k in kept], ["libbar.so.2"])
        self.assertIn("BAR_3", kept[0][3])

        names = set(os.listdir(self.multi))
        self.assertNotIn("libfoo.so.1.1.0", names)
        self.assertNotIn("libfoo.so.1.9.0", names)
        self.assertIn("libfoo.so.1.2.0", names)
        self.assertFalse(os.path.islink(os.path.join(self.multi, "libfoo.so.1.2.0")))
        self.assertEqual(os.readlink(os.path.join(self.multi, "libfoo.so")), "libfoo.so.1.2.0")
        # Untouched cases.
        for n in ("libbar.so.2.5.0", "libkf.so.6.1.0", "libonly.so.3.0.0", "libdeb.so.1.0.0"):
            self.assertIn(n, names)

        # 1e/1f: the version the SONAME link names (or the highest) won.
        self.assertEqual(os.readlink(os.path.join(self.multi, "libdrmx.so.2")), "libdrmx.so.2.4.127")
        self.assertEqual(os.readlink(os.path.join(self.multi, "libnolink.so.1")), "libnolink.so.1.10.0")
        self.assertNotIn("libdrmx.so.2.4.123", names)
        # 1d: usr/lib's SONAME and dev link now reach the cross build.
        self.assertNotIn("libinv.so.3.32.4", os.listdir(self.top))
        self.assertEqual(os.readlink(os.path.join(self.top, "libinv.so.3")),
                         f"{spk.MULTIARCH_TRIPLET}/libinv.so.3.38.3")
        self.assertTrue(spk._is_cross_built(os.path.realpath(os.path.join(self.top, "libinv.so"))))

        c = self.cache()
        self.assertTrue(spk._is_cross_built(root(c["libfoo.so.1"])), c["libfoo.so.1"])
        self.assertTrue(spk._is_cross_built(root(c["libdbus-1.so.3"])), c["libdbus-1.so.3"])
        for so in ("libinv.so.3", "libdrmx.so.2", "libnolink.so.1", "libnetx.so.8", "libcurlx.so.4"):
            self.assertTrue(spk._is_cross_built(root(c[so])), (so, c[so]))
        self.assertTrue(os.path.realpath(root(c["libdrmx.so.2"])).endswith("2.4.127"), c["libdrmx.so.2"])
        self.assertFalse(spk._is_cross_built(root(c["libbar.so.2"])))   # kept on purpose
        with open(os.path.join(os.path.dirname(self.target), "spk-compile-sources",
                               "shadowed-libs-report.txt")) as f:
            rep = f.read()
        self.assertIn("REPLACED\tlibfoo.so.1", rep)
        self.assertIn("KEPT\tlibbar.so.2", rep)

    def test_idempotent(self):
        spk._replace_shadowed_container_libs(self.target)
        snap = sorted(os.listdir(self.multi))
        replaced, kept = spk._replace_shadowed_container_libs(self.target)
        self.assertEqual(replaced, [])
        self.assertEqual(sorted(os.listdir(self.multi)), snap)


if __name__ == "__main__":
    unittest.main(verbosity=2)
