#!/usr/bin/env python3
"""Test the build-provenance ledger: spk-compile.py _record_provenance and
cross-inventory.py's use of it.

    python3 tests/test_provenance_ledger.py

The inventory must count a file without a .comment as ledger-proven ONLY when a
ledger entry marked cross matches the file's current sha256. A tampered file, a
file recorded as not-cross, a file with no entry, and an exempt file with no entry
must all stay unproven.
"""
import importlib.util, json, os, re, shutil, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("spk", os.path.join(HERE, "..", "spk-compile.py"))
spk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(spk)
INVENTORY = os.path.join(HERE, "..", "cross-inventory.py")
CROSS = "GCC: (crosstool-NG 1.27.0) 14.2.0"


def make_elf(path, comment=None, body=1, shared=True):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    src = path + ".c"
    with open(src, "w") as f:
        f.write(f"int f_{body}_{abs(hash(path)) % 100000}(void){{return {body};}}\n")
    cmd = (["gcc", "-shared", "-fPIC", "-o", path, src] if shared else ["gcc", "-c", "-o", path, src])
    subprocess.run(cmd, check=True)
    os.remove(src)
    subprocess.run(["objcopy", "--remove-section", ".comment", path], check=True)
    if comment:
        cf = path + ".c"
        with open(cf, "wb") as f:
            f.write(comment.encode() + b"\0")
        subprocess.run(["objcopy", "--add-section", f".comment={cf}",
                        "--set-section-flags", ".comment=readonly", path], check=True)
        os.remove(cf)


class Ledger(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, "root")
        self.src = os.path.join(self.tmp, "spk-compile-sources")  # sibling, as sources() expects
        os.makedirs(self.root)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def ledger_lines(self, comp):
        with open(os.path.join(self.src, ".provenance", comp + ".jsonl")) as f:
            return [json.loads(x) for x in f if x.strip()]

    # ---- spk-compile.py side
    def test_record_hashes_files_skips_symlinks_and_replaces_on_rerun(self):
        a = os.path.join(self.root, "usr/lib/liba.so")
        make_elf(a)
        os.symlink("liba.so", os.path.join(self.root, "usr/lib/liba.so.1"))
        spk._record_provenance(self.root, "comp", self.root,
                               ["usr/lib/liba.so", "usr/lib/liba.so.1", "usr/lib/missing.so"], True, "1.0")
        e = self.ledger_lines("comp")
        self.assertEqual([x["path"] for x in e], ["usr/lib/liba.so"])
        self.assertEqual(e[0]["sha256"], spk._sha256_file(a))
        self.assertTrue(e[0]["cross"])
        self.assertEqual(e[0]["triplet"], spk.CROSS_TRIPLET)
        make_elf(a, body=7)  # rebuilt: new content
        spk._record_provenance(self.root, "comp", self.root, ["usr/lib/liba.so"], True, "1.0")
        e = self.ledger_lines("comp")
        self.assertEqual(len(e), 1)
        self.assertEqual(e[0]["sha256"], spk._sha256_file(a))

    def test_not_cross_entries_carry_no_triplet(self):
        a = os.path.join(self.root, "usr/lib/libn.so")
        make_elf(a)
        spk._record_provenance(self.root, "native", self.root, ["usr/lib/libn.so"], False)
        e = self.ledger_lines("native")[0]
        self.assertFalse(e["cross"])
        self.assertEqual(e["triplet"], "")

    def test_source_hash_is_recorded(self):
        sysroot = os.path.join(self.tmp, "sysroot")
        s = os.path.join(sysroot, "crti.o")
        make_elf(s, shared=False)
        d = os.path.join(self.root, "usr/lib/x86_64-linux-gnu/crti.o")
        os.makedirs(os.path.dirname(d))
        shutil.copy2(s, d)
        rel = "usr/lib/x86_64-linux-gnu/crti.o"
        spk._record_provenance(self.root, "toolchain-startfiles", self.root, [rel], True,
                               sources_map={rel: s})
        e = self.ledger_lines("toolchain-startfiles")[0]
        self.assertEqual(e["source_sha256"], spk._sha256_file(s))
        self.assertEqual(e["sha256"], e["source_sha256"])

    def test_manifest_hook_only_records_when_cross(self):
        make_elf(os.path.join(self.root, "usr/lib/old.so"))
        before = spk._snapshot_tree(self.root)
        make_elf(os.path.join(self.root, "usr/lib/new.so"))
        with open(os.path.join(self.root, "usr/lib/data.txt"), "w") as f:
            f.write("x")
        spk._record_component_manifest(self.root, "plain", self.root, before)
        self.assertFalse(os.path.exists(os.path.join(self.src, ".provenance", "plain.jsonl")))
        spk._record_component_manifest(self.root, "crossy", self.root, before, cross=True)
        self.assertEqual([x["path"] for x in self.ledger_lines("crossy")], ["usr/lib/new.so"])

    # ---- cross-inventory.py side
    def run_inventory(self):
        out = os.path.join(self.tmp, "report.md")
        r = subprocess.run([sys.executable, "-I", INVENTORY, "--allow-nonroot", "--root", self.root,
                            "--sources", self.src, "--out", out], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        counts = {m.group(1): int(m.group(2))
                  for m in re.finditer(r"^  ([a-z -]+(?: \(documented\))?): (\d+)$", r.stdout, re.M)}
        with open(out) as f:
            return counts, r.stdout, f.read()

    def test_inventory_counts_only_matching_cross_ledger_entries(self):
        R = self.root
        make_elf(os.path.join(R, "usr/lib/libstamped.so"), CROSS)                    # .comment says cross
        make_elf(os.path.join(R, "usr/lib/libicudata.so.74.2"))                      # exempt + ledger
        make_elf(os.path.join(R, "usr/lib/x86_64-linux-gnu/crti.o"), shared=False)   # exempt + ledger
        make_elf(os.path.join(R, "usr/lib/libmystery.so"))                           # nothing
        make_elf(os.path.join(R, "usr/lib/libtampered.so"))                          # ledger, then changed
        make_elf(os.path.join(R, "usr/lib/libnotcross.so"))                          # ledger says not cross
        make_elf(os.path.join(R, "usr/lib/grub/x86_64-efi/x.mod"))                   # exempt, no ledger
        spk._record_provenance(R, "icu", R, ["usr/lib/libicudata.so.74.2"], True)
        spk._record_provenance(R, "toolchain-startfiles", R,
                               ["usr/lib/x86_64-linux-gnu/crti.o"], True)
        spk._record_provenance(R, "tamper", R, ["usr/lib/libtampered.so"], True)
        make_elf(os.path.join(R, "usr/lib/libtampered.so"), body=99)                 # changed after
        spk._record_provenance(R, "native", R, ["usr/lib/libnotcross.so"], False)
        counts, stdout, report = self.run_inventory()
        self.assertEqual(counts["elf"], 7)
        self.assertEqual(counts["elf cross-built"], 1)
        self.assertEqual(counts["elf ledger-proven"], 2)
        self.assertEqual(counts["elf exempt (documented)"], 1)
        self.assertEqual(counts["elf no-provenance"], 3)
        self.assertEqual(counts["ledger mismatch"], 2)
        self.assertIn("strict cross-built: 14.29%", stdout)                           # 1/7
        self.assertIn("evidence-backed (comment or ledger): 42.86%", stdout)          # 3/7
        self.assertIn("with documented exemptions: 57.14%", stdout)                   # 4/7
        self.assertIn("file changed after it was recorded", report)
        self.assertIn("recorded as not cross-built", report)

    def test_inventory_without_a_ledger_behaves_as_before(self):
        R = self.root
        make_elf(os.path.join(R, "usr/lib/libicudata.so.74.2"))
        make_elf(os.path.join(R, "usr/lib/libstamped.so"), CROSS)
        counts, stdout, _ = self.run_inventory()
        self.assertEqual(counts["elf ledger-proven"], 0)
        self.assertEqual(counts["elf exempt (documented)"], 1)
        self.assertEqual(counts["elf cross-built"], 1)
        self.assertIn("strict cross-built: 50.00%", stdout)
        self.assertIn("with documented exemptions: 100.00%", stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)