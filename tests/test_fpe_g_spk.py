#!/usr/bin/env python3
"""FPE G: source-built SPK owns the shipped binary and uses host Rust only as a tool."""
import importlib.util
import inspect
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('spk_fpe_g', HERE.parent / 'spk-compile.py')
spk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(spk)


class SpkBuild(unittest.TestCase):
    def test_missing_host_rust_fails_before_download(self):
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(spk.shutil, 'which', return_value=None), \
             mock.patch.object(spk, 'download', side_effect=AssertionError('download before tool preflight')):
            with self.assertRaises(SystemExit):
                spk.phase_spk(os.path.join(td, 'root'))

    def test_source_built_spk_261_replaces_old_binary_and_claims_manifest(self):
        with tempfile.TemporaryDirectory() as td:
            root = os.path.join(td, 'root')
            binary = os.path.join(root, 'usr', 'bin', 'spk')
            os.makedirs(os.path.dirname(binary))
            Path(binary).write_bytes(b'old release binary')
            urls = []
            buildtmp = os.path.join(td, 'build')
            def fake_run(_cmd, **_kwargs):
                out = Path(buildtmp) / 'spk-target' / spk.CROSS_TRIPLET / 'release' / 'spk'
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(b'\x7fELFcross built SPK 2.6.1 fixture')
            with mock.patch.object(spk, 'BUILD_TMP', buildtmp), \
                 mock.patch.object(spk.shutil, 'which', return_value='/opt/cargo/bin/rustc'), \
                 mock.patch.object(spk, 'download', side_effect=lambda url, _: urls.append(url)), \
                 mock.patch.object(spk, 'extract'), \
                 mock.patch.object(spk, 'run', side_effect=fake_run), \
                 mock.patch.object(spk, '_ensure_smechos_rust_std', return_value=('/tmp/rustc-wrapper', '/tmp/rust-targets')):
                spk.phase_spk(root)
            self.assertTrue(any('f28352020f258fc2acb7ddb0e143353d68de2ece' in url for url in urls), urls)
            filelist = Path(td) / 'spk-compile-sources' / '.spkg-manifests' / 'spk.filelist'
            self.assertIn('usr/bin/spk', filelist.read_text())
            self.assertIn('version: 2.6.1', filelist.read_text())
            ledger = Path(td) / 'spk-compile-sources' / '.provenance' / 'spk.jsonl'
            entries = [json.loads(x) for x in ledger.read_text().splitlines()]
            self.assertTrue(any(e['path'] == 'usr/bin/spk' and e['cross'] for e in entries))
            spk._require_cross_built_spk(root)
            Path(binary).write_bytes(b'tampered after cross-build')
            with self.assertRaises(SystemExit):
                spk._require_cross_built_spk(root)

    def test_discover_does_not_replace_cross_built_spk_with_release_binary(self):
        source = inspect.getsource(spk.phase_plasma_discover)
        self.assertNotIn('releases/download/v2.5.0/spk', source)

    def test_discover_rejects_spk_with_no_cross_provenance(self):
        self.assertTrue(hasattr(spk, '_require_cross_built_spk'), 'cross-built SPK check missing')
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(SystemExit):
                spk._require_cross_built_spk(os.path.join(td, 'root'))

    def test_discover_invokes_cross_spk_gate_before_building_packagekit(self):
        source = inspect.getsource(spk.phase_plasma_discover)
        self.assertIn('_require_cross_built_spk(target)', source)
        self.assertLess(source.index('_require_cross_built_spk(target)'), source.index('meson_install(bd, prefix,'))

    def test_builder_declares_host_rustc_cargo_and_matching_rust_src(self):
        dockerfile = (HERE.parent / 'Dockerfile').read_text()
        self.assertIn('RUSTUP_HOME=', dockerfile)
        self.assertIn('--default-toolchain 1.99.1', dockerfile)
        self.assertIn('--component rust-src', dockerfile)

    def test_builder_includes_custom_target_spec_for_spk_and_rust(self):
        dockerfile = (HERE.parent / 'Dockerfile').read_text()
        self.assertIn('COPY config/rust /build/config/rust', dockerfile)


if __name__ == '__main__':
    unittest.main()
