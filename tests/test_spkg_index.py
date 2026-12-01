import ast
import hashlib
import tempfile
import unittest
from pathlib import Path

from scripts.spkg_index import refresh_index, write_pinned_index


class SpkgIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.meta = self.repo / 'index.meta'
        self.meta.write_text('name: a\nversion: 1\ndepends: \n\nname: b\nversion: 2\ndepends: a\n')
        (self.repo / 'a.spkg').write_bytes(b'archive A')
        (self.repo / 'b.spkg').write_bytes(b'archive B')

    def test_hashes_actual_archive_bytes_and_preserves_metadata(self):
        refresh_index(self.meta)
        result = self.meta.read_text()
        self.assertIn('depends: a\n', result)
        for name, payload in [('a', b'archive A'), ('b', b'archive B')]:
            stanza = next(s for s in result.split('\n\n') if s.startswith(f'name: {name}\n'))
            self.assertIn(f'sha256: {hashlib.sha256(payload).hexdigest()}\n', stanza + '\n')
            self.assertIn(f'size: {len(payload)}\n', stanza + '\n')
        refresh_index(self.meta)
        self.assertEqual(self.meta.read_text(), result)

    def test_missing_archive_does_not_replace_index(self):
        before = self.meta.read_bytes()
        (self.repo / 'b.spkg').unlink()
        with self.assertRaises(FileNotFoundError):
            refresh_index(self.meta)
        self.assertEqual(self.meta.read_bytes(), before)

    def test_traversal_name_is_rejected_without_writing(self):
        self.meta.write_text('name: ../outside\nversion: 1\n')
        before = self.meta.read_bytes()
        with self.assertRaises(ValueError):
            refresh_index(self.meta)
        self.assertEqual(self.meta.read_bytes(), before)

    def test_duplicate_name_is_rejected_without_writing(self):
        self.meta.write_text('name: a\nversion: 1\n\nname: a\nversion: 2\n')
        before = self.meta.read_bytes()
        with self.assertRaises(ValueError):
            refresh_index(self.meta)
        self.assertEqual(self.meta.read_bytes(), before)
    def test_partial_bundle_failure_preserves_previous_index(self):
        before = self.meta.read_bytes()
        (self.repo / 'b.spkg').unlink()
        stanzas = {
            'a': 'name: a\nversion: 3\ndepends: \n',
            'b': 'name: b\nversion: 2\ndepends: a\n',
        }
        with self.assertRaises(FileNotFoundError):
            write_pinned_index(self.meta, stanzas)
        self.assertEqual(self.meta.read_bytes(), before)

    def test_bundle_output_is_pinned_before_replacing_index(self):
        stanzas = {'a': 'name: a\nversion: 3\ndepends: \n',
                   'b': 'name: b\nversion: 2\ndepends: a\n'}
        write_pinned_index(self.meta, stanzas)
        self.assertIn(f'sha256: {hashlib.sha256(b"archive A").hexdigest()}', self.meta.read_text())
        self.assertIn('version: 3', self.meta.read_text())
    def test_empty_dev_index_is_allowed(self):
        write_pinned_index(self.meta, {})
        self.assertEqual(self.meta.read_bytes(), b'')
    def test_bundle_phase_imports_its_index_writer(self):
        tree = ast.parse((Path(__file__).resolve().parents[1] / 'spk-compile.py').read_text())
        phase = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                     and n.name == 'phase_bundle_spkg_packages')
        imports = {alias.name for node in ast.walk(phase)
                   if isinstance(node, ast.ImportFrom) and node.module == 'scripts.spkg_index'
                   for alias in node.names}
        self.assertIn('write_pinned_index', imports)


if __name__ == '__main__':
    unittest.main()
