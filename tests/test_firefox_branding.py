#!/usr/bin/env python3
"""Test _apply_firefox_branding(): the Smech Browser name replaces Firefox in the
branding copy (not inside URLs), "Mozilla Firefox" does not become "Mozilla Smech
Browser", the icons are replaced by the Smech Browser logo at each file's own
size, binary files are untouched, and the Firefox icons are only kept when the
logo set is missing. Uses a small fake Firefox source tree.

    python3 tests/test_firefox_branding.py
"""
import importlib.util, io, os, shutil, tempfile, unittest
from contextlib import redirect_stderr, redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("spk", os.path.join(HERE, "..", "spk-compile.py"))
spk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(spk)

SIZES = (16, 32, 48, 64, 128, 256, 512)
MOZ_ICON = b"MOZILLA-ICON"
URL = "https://www.mozilla.org/%LOCALE%/firefox/%VERSION%/whatsnew/"


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb" if isinstance(data, bytes) else "w") as f:
        f.write(data)


class FirefoxBranding(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp()
        self.src = os.path.join(self.t, "ff")
        off = os.path.join(self.src, "browser", "branding", "official")
        write(os.path.join(off, "configure.sh"), "MOZ_APP_DISPLAYNAME=Firefox\n")
        write(os.path.join(off, "locales", "en-US", "brand.dtd"),
              '<!ENTITY brandFullName "Mozilla Firefox">\n<!ENTITY brandShortName "Firefox">\n')
        write(os.path.join(off, "pref", "firefox-branding.js"),
              f'pref("startup.homepage_override_url", "{URL}");\n// Firefox\n')
        for n in (16, 32, 48, 64, 128, 256):
            write(os.path.join(off, f"default{n}.png"), MOZ_ICON)
        write(os.path.join(off, "mozicon128.png"), MOZ_ICON)
        write(os.path.join(off, "content", "about-logo.png"), MOZ_ICON)
        write(os.path.join(off, "content", "about-logo@2x.png"), MOZ_ICON)
        write(os.path.join(off, "firefox.ico"), b"\xff\xfe\x00firefox\x80")
        self.logos = os.path.join(self.t, "logos")
        for n in SIZES:
            write(os.path.join(self.logos, f"smech-browser-{n}.png"), f"SMECH-{n}".encode())

    def tearDown(self):
        shutil.rmtree(self.t)

    def brand(self, logo_dir):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return spk._apply_firefox_branding(self.src, logo_dir=logo_dir)

    def read(self, *parts, mode="r"):
        with open(os.path.join(self.src, "browser", "branding", "smechos", *parts), mode) as f:
            return f.read()

    def test_text_is_renamed_but_not_urls(self):
        self.brand(self.logos)
        self.assertEqual(self.read("configure.sh"), "MOZ_APP_DISPLAYNAME=Smech Browser\n")
        dtd = self.read("locales", "en-US", "brand.dtd")
        self.assertIn('"Smech Browser"', dtd)
        self.assertNotIn("Mozilla Smech", dtd)
        self.assertNotIn("Firefox", dtd)
        js = self.read("pref", "firefox-branding.js")
        self.assertIn(URL, js)
        self.assertIn("// Smech Browser", js)

    def test_icons_use_the_logo_at_their_own_size(self):
        n = self.brand(self.logos)
        self.assertEqual(n, 9)  # 6 defaults + mozicon128 + 2 about-logo
        for size in (16, 32, 48, 64, 128, 256):
            self.assertEqual(self.read(f"default{size}.png", mode="rb"), f"SMECH-{size}".encode())
        self.assertEqual(self.read("mozicon128.png", mode="rb"), b"SMECH-128")
        self.assertEqual(self.read("content", "about-logo.png", mode="rb"), b"SMECH-256")
        self.assertEqual(self.read("content", "about-logo@2x.png", mode="rb"), b"SMECH-512")

    def test_binary_files_are_untouched(self):
        self.brand(self.logos)
        self.assertEqual(self.read("firefox.ico", mode="rb"), b"\xff\xfe\x00firefox\x80")

    def test_nearest_size_when_a_size_is_missing(self):
        os.remove(os.path.join(self.logos, "smech-browser-48.png"))
        self.brand(self.logos)
        self.assertIn(self.read("default48.png", mode="rb"), (b"SMECH-32", b"SMECH-64"))

    def test_distribution_ini_written(self):
        self.brand(self.logos)
        ini = os.path.join(self.src, "browser", "distribution", "distribution.ini")
        with open(ini) as f:
            self.assertIn("https://os.smech.xyz", f.read())

    def test_missing_logo_set_keeps_the_original_icons(self):
        n = self.brand(os.path.join(self.t, "nope"))
        self.assertEqual(n, 0)
        self.assertEqual(self.read("default16.png", mode="rb"), MOZ_ICON)

    def test_missing_official_template_stops_the_build(self):
        shutil.rmtree(os.path.join(self.src, "browser", "branding", "official"))
        with self.assertRaises(SystemExit):
            self.brand(self.logos)

    def test_repo_logo_set_is_complete(self):
        sizes = spk._smech_browser_logo_sizes()
        self.assertEqual(sorted(sizes), sorted(SIZES))


if __name__ == "__main__":
    unittest.main()
