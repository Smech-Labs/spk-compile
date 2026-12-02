"""Sound integration contract; run with python3 -m unittest tests/test_fpe_sound.py."""
import importlib.util
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('spk_sound', Path(__file__).resolve().parents[1] / 'spk-compile.py')
spk = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(spk)


class SoundIntegration(unittest.TestCase):
    def test_speaker_test_is_cross_built_and_owned(self):
        self.assertTrue(hasattr(spk, '_build_speaker_test'), 'speaker-test cross build missing')
        with tempfile.TemporaryDirectory() as tmp:
            target = str(Path(tmp) / 'root')
            Path(target).mkdir()
            commands = []
            def fake_run(cmd, **_kwargs):
                commands.append(cmd)
                if 'install-exec' in cmd:
                    binary = Path(target) / 'usr/bin/speaker-test'
                    binary.parent.mkdir(parents=True, exist_ok=True)
                    binary.write_bytes(b'\x7fELFspeaker-test fixture')
            source = Path(tmp) / 'src'
            source.mkdir()
            with patch.object(spk, '_fetch_extract', return_value=str(source)), \
                 patch.object(spk, 'run', side_effect=fake_run), \
                 patch.object(spk, '_cross_deps_env', return_value={'CC': 'target-gcc'}):
                spk._build_speaker_test(target)
            self.assertTrue(any('speaker-test' in cmd and 'install-exec' in cmd for cmd in commands))
            manifest = Path(tmp) / 'spk-compile-sources/.spkg-manifests/alsa-utils-speaker-test.filelist'
            self.assertIn('usr/bin/speaker-test', manifest.read_text())

    def test_wireplumber_stages_verified_lua_wrap_inputs_offline(self):
        self.assertTrue(hasattr(spk, '_stage_wireplumber_lua'), 'offline Lua wrap setup missing')
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'source'
            sub = src / 'subprojects'
            sub.mkdir(parents=True)
            data = {'lua-5.4.4.tar.gz': b'lua fixture',
                    'lua_5.4.4-1_patch.zip': b'patch fixture'}
            spec = tuple((name, 'https://example.test/' + name,
                          hashlib.sha256(blob).hexdigest()) for name, blob in data.items())
            (sub / 'lua.wrap').write_text('\n'.join(f'{name} = {hash_}' for name, _, hash_ in spec))
            def fake_download(_url, dest):
                Path(dest).write_bytes(data[Path(dest).name])
            with patch.object(spk, 'download', side_effect=fake_download):
                spk._stage_wireplumber_lua(str(src), inputs=spec)
            for name, _, _ in spec:
                self.assertEqual((sub / 'packagecache' / name).read_bytes(), data[name])

    def test_sound_phase_is_after_alsa_and_before_kde(self):
        names = [name for name, *_ in spk.SMECHOS_PLASMA_LIVE_PHASES]
        self.assertLess(names.index('alsa'), names.index('sound'))
        self.assertLess(names.index('sound'), names.index('kde'))

    def test_sound_phase_cross_builds_wireplumber_and_installs_ucm_in_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = str(Path(tmp) / 'root')
            Path(target).mkdir()
            pw_socket = Path(target) / 'usr/lib/systemd/user/pipewire.socket'
            pw_socket.parent.mkdir(parents=True)
            pw_socket.write_text('[Socket]\nListenStream=%t/pipewire-0\n')
            pulse_socket = pw_socket.parent / 'pipewire-pulse.socket'
            pulse_socket.write_text('[Socket]\nListenStream=%t/pulse/native\n')
            (Path(target) / 'usr/bin').mkdir(parents=True)
            (Path(target) / 'usr/bin/pipewire').write_bytes(b'\x7fELFpipewire fixture')
            (Path(target) / 'usr/bin/pipewire-pulse').write_bytes(b'\x7fELFpulse fixture')
            previous = Path(tmp) / 'spk-compile-sources/.spkg-manifests/pipewire.filelist'
            previous.parent.mkdir(parents=True)
            previous.write_text('version: 1.2.7\nusr/bin/pipewire\nusr/bin/pipewire-pulse\n')
            calls = []
            def build(*args, **kwargs):
                calls.append((args, kwargs))
                unit = Path(target) / 'usr/lib/systemd/user/wireplumber.service'
                unit.parent.mkdir(parents=True, exist_ok=True)
                unit.write_text('[Install]\nWantedBy=pipewire.service\n')
                (Path(target) / 'usr/bin').mkdir(parents=True, exist_ok=True)
                (Path(target) / 'usr/bin/wpctl').write_text('target executable placeholder')
            def ucm(t):
                calls.append(('ucm', t))
            with patch.object(spk, '_cross_deps_env', return_value={'CC': 'target-gcc'}), \
                 patch.object(spk, '_cross_generic', side_effect=build), \
                 patch.object(spk, '_install_alsa_ucm_conf', side_effect=ucm), \
                 patch.object(spk, '_build_speaker_test', side_effect=lambda t: calls.append(('speaker-test', t))):
                spk.phase_sound(target)
            self.assertIn(('ucm', target), calls)
            self.assertEqual(calls[-1], ('speaker-test', target))
            wp = [c for c in calls if isinstance(c[0], tuple) and c[0][2] == 'wireplumber']
            self.assertEqual(len(wp), 1)
            self.assertEqual(wp[0][0][5], 'meson')
            self.assertIn('-Dsystem-lua=false', wp[0][0][6])
            self.assertIn('-Ddoc=disabled', wp[0][0][6])
            self.assertIn('-Dtests=false', wp[0][0][6])
            self.assertIn('-Dwrap_mode=nodownload', wp[0][0][6])
            self.assertTrue(callable(wp[0][1].get('patch')))
            self.assertIn('-Dsystemd-user-unit-dir=/usr/lib/systemd/user', wp[0][0][6])
            self.assertTrue((Path(target) / 'usr/lib/systemd/user/pipewire.service.wants/wireplumber.service').is_symlink())
            manifest = Path(tmp) / 'spk-compile-sources/.spkg-manifests/wireplumber.filelist'
            self.assertIn('usr/bin/wpctl', manifest.read_text())
            self.assertIn('wireplumber.service', manifest.read_text())
            self.assertTrue((Path(target) / 'usr/lib/systemd/user/sockets.target.wants/pipewire.socket').is_symlink())
            self.assertTrue((Path(target) / 'usr/lib/systemd/user/sockets.target.wants/pipewire-pulse.socket').is_symlink())
            self.assertIn('usr/bin/pipewire', previous.read_text())
            self.assertIn('usr/bin/pipewire-pulse', previous.read_text())

    def test_missing_unit_fails_instead_of_claiming_sound_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(spk, '_cross_deps_env', return_value={}), \
                 patch.object(spk, '_cross_generic'), \
                 patch.object(spk, '_install_alsa_ucm_conf', create=True):
                with self.assertRaises((RuntimeError, FileNotFoundError)):
                    spk.phase_sound(tmp)

    def test_ucm_data_is_owned_by_its_package_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = str(Path(tmp) / 'root')
            source = Path(tmp) / 'source'
            (source / 'ucm2').mkdir(parents=True)
            (source / 'ucm2' / 'ucm.conf').write_text('Syntax 7\n')
            Path(target).mkdir()
            with patch.object(spk, '_fetch_extract', return_value=str(source)):
                spk._install_alsa_ucm_conf(target)
            manifest = Path(tmp) / 'spk-compile-sources/.spkg-manifests/alsa-ucm-conf.filelist'
            self.assertTrue((Path(target) / 'usr/share/alsa/ucm2/ucm.conf').is_file())
            self.assertTrue(manifest.exists())
            self.assertIn('ucm2/ucm.conf', manifest.read_text().replace(os.sep, '/'))


if __name__ == '__main__':
    unittest.main()
