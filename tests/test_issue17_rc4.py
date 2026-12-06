#!/usr/bin/env python3
"""Regression checks for the RC4 source-level part of issue #17.

These tests do not claim a cross-build or a boot of RC4.
"""
import ast
import hashlib
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / "spk-compile.py"
spec = importlib.util.spec_from_file_location("spk_issue17", SRC)
spk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(spk)


class PolkitIntegrity(unittest.TestCase):
    def run_package(self, content, expected, finished=False):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "sources"
            src.mkdir()
            tb = src / f"polkit-qt-1-{spk._POLKIT_QT1_VERSION}.tar.xz"
            tb.write_bytes(content)
            calls = []
            def download(url, dest):
                self.assertEqual(Path(dest), tb)
                self.assertEqual(Path(dest).read_bytes(), content)
                calls.append("download")
            def extract(*args):
                calls.append("extract")
            def build(*args, **kwargs):
                self.assertTrue(kwargs["cross"])
                self.assertIn("-DQT_MAJOR_VERSION=6", kwargs["extra_args"])
                calls.append("cross-build")
            def stamp(*args):
                self.assertEqual(args, ("test", spk._POLKIT_QT1_STAMP))
                calls.append("stamp")
            with patch.object(spk, "sources", return_value=str(src)), \
                 patch.object(spk, "BUILD_TMP", str(Path(tmp) / "build")), \
                 patch.object(spk, "_phase_done", return_value=finished), \
                 patch.object(spk, "download", side_effect=download), \
                 patch.object(spk, "extract", side_effect=extract), \
                 patch.object(spk, "cmake_install", side_effect=build), \
                 patch.object(spk, "_mark_done", side_effect=stamp), \
                 patch.object(spk, "_POLKIT_QT1_SHA256", expected):
                try:
                    spk._build_polkit_qt_for_kde(tmp, {}, "test")
                except SystemExit as exc:
                    self.assertNotEqual(exc.code, 0)
                    return calls, False
            return calls, True

    def test_pinned_source(self):
        self.assertEqual(spk._POLKIT_QT1_VERSION, "0.201.1")
        self.assertEqual(spk._POLKIT_QT1_SHA256,
            "95d8e2cae530c546d9437459deb8a1bea38d572f0f9772cc2860dc143637f256")
        self.assertNotEqual(spk._POLKIT_QT1_STAMP, "polkit-qt-1-0.201.1")

    def test_good_cached_archive_is_checked_and_built(self):
        data = b"fixture archive contents"
        calls, ok = self.run_package(data, hashlib.sha256(data).hexdigest())
        self.assertTrue(ok)
        self.assertEqual(calls, ["download", "extract", "cross-build", "stamp"])

    def test_bad_cached_archive_stops_before_extraction(self):
        calls, ok = self.run_package(b"corrupt", hashlib.sha256(b"good").hexdigest())
        self.assertFalse(ok)
        self.assertEqual(calls, ["download"])

    def test_already_verified_package_is_not_rebuilt(self):
        calls, ok = self.run_package(b"unused", "0" * 64, finished=True)
        self.assertTrue(ok)
        self.assertEqual(calls, [])


class KauthPatch(unittest.TestCase):
    def make_source(self, tmp, content):
        path = Path(tmp) / "src/backends/polkit-1/Polkit1Backend.cpp"
        path.parent.mkdir(parents=True)
        path.write_text(content, encoding="utf-8")
        return path

    def test_kf6_6_31_fixture_and_idempotence(self):
        src = (HERE / "fixtures/Polkit1Backend.cpp").read_text(encoding="utf-8")
        self.assertEqual(hashlib.sha256(src.encode("utf-8")).hexdigest(),
                         "041875cdcd9ddb0ee1a810b052fa8691d9982b9087344cbfc37743e62041b044")
        with tempfile.TemporaryDirectory() as tmp:
            path = self.make_source(tmp, src)
            self.assertTrue(spk._patch_kauth_no_glib(tmp))
            result = path.read_text(encoding="utf-8")
            self.assertIn("checkAuthorizationSyncWithDetails(action, subject,", result)
            self.assertIn("PolkitQt1::Authority::AllowUserInteraction, polkit1Details);", result)
            self.assertIn("authority->clearError();\n        return false;\n    }\n\n    switch (result)", result)
            self.assertIn("#if !QT_CONFIG(glib)", result)
            self.assertFalse(spk._patch_kauth_no_glib(tmp))
            self.assertEqual(path.read_text(encoding="utf-8"), result)

    def test_changed_upstream_refuses_without_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.make_source(tmp, "// unmatched upstream backend")
            with self.assertRaises(RuntimeError):
                spk._patch_kauth_no_glib(tmp)
            self.assertEqual(path.read_text(encoding="utf-8"), "// unmatched upstream backend")

    def test_dependency_precedes_kauth_stamp(self):
        calls = []
        with patch.object(spk, "_build_polkit_qt_for_kde", side_effect=lambda *a: calls.append("polkit")), \
             patch.object(spk, "_phase_done", side_effect=lambda *a: calls.append(a[1]) or True):
            spk._kde_pkg("kauth", "6.31.0", "unused", "unused", {}, "test")
        self.assertEqual(calls, ["polkit", spk._KAUTH_ISSUE17_STAMP])

    def test_fresh_kauth_uses_patch_and_required_qt6_backend(self):
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(spk, "_build_polkit_qt_for_kde", side_effect=lambda *a: calls.append("polkit")), \
                 patch.object(spk, "_phase_done", return_value=False), \
                 patch.object(spk, "sources", return_value=tmp), \
                 patch.object(spk, "BUILD_TMP", tmp), \
                 patch.object(spk, "download", side_effect=lambda *a: calls.append("download")), \
                 patch.object(spk, "extract", side_effect=lambda *a: calls.append("extract")), \
                 patch.object(spk, "_patch_kauth_no_glib", side_effect=lambda *a: calls.append("patch")), \
                 patch.object(spk, "cmake_install") as build, \
                 patch.object(spk, "_mark_done") as mark:
                spk._kde_pkg("kauth", "6.31.0", "unused", tmp, {}, "test")
                self.assertEqual(calls, ["polkit", "download", "extract", "patch"])
                self.assertIn("-DCMAKE_REQUIRE_FIND_PACKAGE_PolkitQt6-1=ON", build.call_args.kwargs["extra_args"])
                self.assertTrue(build.call_args.kwargs["cross"])
                mark.assert_called_once_with("test", spk._KAUTH_ISSUE17_STAMP)


class Resume(unittest.TestCase):
    profile = "smechos-plasma-live"
    downstream = ("container-fallback", "replace-shadowed-libs", "debake",
                  "bundle", "bundle-spkg")

    def exercise(self, scenario):
        profile = self.profile
        names = ("kde",) + self.downstream
        calls = []
        interrupted = [scenario == "interrupted"]

        def kde(target):
            calls.append("kde")
            spk._mark_done(profile, spk._POLKIT_QT1_STAMP)
            spk._mark_done(profile, spk._KAUTH_ISSUE17_STAMP)
            if interrupted[0]:
                interrupted[0] = False
                raise RuntimeError("interrupted KDE phase")

        def callback(name):
            return lambda target: calls.append(name)

        phases = [("kde", kde, "")] + [(n, callback(n), "") for n in self.downstream]
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(spk, "STAMP_DIR", tmp), \
             patch.object(spk, "BUILD_TMP", str(Path(tmp) / "build")), \
             patch.object(spk, "PROFILES", {profile: phases}), \
             patch.object(spk, "_activate_glib_tools"), \
             patch.object(spk, "host_preflight", return_value=[]), \
             patch.object(spk, "_resolve_kde_versions", return_value=("6.8.0", "6.31", "6.31.0")):
            for n in names + ("kde-pkg-kauth", "polkit-qt-1-0.201.1"):
                spk._mark_done(profile, n)
            if scenario in ("missing_package", "explicit"):
                for n in names:
                    spk._mark_done(profile, spk._issue17_phase_stamp(profile, n))
                spk._mark_done(profile, spk._POLKIT_QT1_STAMP)
                if scenario == "explicit":
                    spk._mark_done(profile, spk._KAUTH_ISSUE17_STAMP)
            if scenario == "interrupted":
                with self.assertRaisesRegex(RuntimeError, "interrupted KDE"):
                    spk.cmd_build(profile, str(Path(tmp) / "target"))
                self.assertEqual(calls, ["kde"])
                self.assertFalse(spk._phase_done(profile, spk._issue17_phase_stamp(profile, "kde")))
                self.assertTrue(spk._phase_done(profile, spk._KAUTH_ISSUE17_STAMP))
                calls.clear()
            if scenario == "explicit":
                spk.cmd_build(profile, str(Path(tmp) / "target"), only_phase="kde")
                self.assertEqual(calls, ["kde"])
                for n in self.downstream:
                    self.assertFalse(spk._phase_done(profile, spk._issue17_phase_stamp(profile, n)))
                spk.cmd_build(profile, str(Path(tmp) / "target"))
            else:
                spk.cmd_build(profile, str(Path(tmp) / "target"))
            self.assertEqual(calls, list(names))
            for n in names:
                self.assertTrue(spk._phase_done(profile, spk._issue17_phase_stamp(profile, n)))
            spk.cmd_build(profile, str(Path(tmp) / "target"))
            self.assertEqual(calls, list(names))

    def test_old_stamps_refresh_cleanup_and_bundle_once(self):
        self.exercise("legacy")

    def test_interrupted_kde_phase_retries_even_with_new_package_stamps(self):
        self.exercise("interrupted")

    def test_missing_package_stamp_invalidates_already_refreshed_downstream(self):
        self.exercise("missing_package")

    def test_explicit_kde_refresh_preserves_pending_cleanup_for_next_run(self):
        self.exercise("explicit")

    def test_other_profiles_keep_existing_stamps(self):
        for name in ("kde",) + self.downstream:
            self.assertEqual(spk._issue17_phase_stamp("other", name), name)
        self.assertEqual(spk._issue17_phase_stamp(self.profile, "kernel"), "kernel")

    def test_build_one_uses_same_stamp(self):
        node = next(n for n in ast.parse(SRC.read_text(encoding="utf-8")).body
                    if isinstance(n, ast.FunctionDef) and n.name == "cmd_one")
        self.assertIn("_kde_pkg_stamp(name)", ast.unparse(node))


if __name__ == "__main__":
    unittest.main()
