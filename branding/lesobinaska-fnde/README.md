# Lesobinaska FNDE assets — Founder Name Day Edition (Nov 30, 2026)

Branding/easter-egg assets for RC4, the first release of the Lesobinaska
family. Theme: St. Andrew's Eve Romanian folklore (moon, treeline, wolf
silhouette, garlic braid) — deliberately different mood from the Oct 6
Peritos finale's party theme, since this is a real technical milestone,
not a cosmetic patch. See `RELEASE_NOTES_DRAFT.md` for the public copy.

These are **manual, one-time seasonal easter eggs**, same as the Peritos
set — deliberately NOT wired into `spk-compile.py`. Applied by hand to the
RC4 rootfs once, not part of the automated build pipeline. Manual install
reference:

- **`wallpaper.png`** (3840×2160) — default desktop wallpaper.
- **`fastfetch-lesobinaska-logo.txt`** — ANSI logo for fastfetch, cooler
  moonlit palette instead of Peritos's warm gold.
- **`lesobinaska`** — standalone script, not advertised anywhere. Install
  to `/usr/local/bin/lesobinaska`, executable. Carries the real toolchain
  war story (LLVM → Clang → RTTI cascade), not a joke like `peritos`'s.
- **`grub/background.png`** + **`grub/theme.txt`** — GRUB boot theme,
  same install pattern as the Peritos one
  (`/boot/grub/themes/lesobinaska/`, `GRUB_THEME` in
  `/etc/default/grub`). Menu box position assumes the panel baked into
  `background.png`.

Note on the family name: "Lesobinaska" started as wordplay. Any
questions about the name's background should go to the maintainer
directly rather than being inferred from this file.

## Applying it (manual, one time)

`apply-to-rootfs.sh ROOTFS_DIR` installs the wallpaper, the `lesobinaska`
script and the GRUB theme into an extracted rootfs. Fastfetch is left on the
stock SmechOS logo (`fastfetch-lesobinaska-logo.txt` is kept here but not
installed).

**Wallpaper shapes.** `wallpaper.png` is 16:9 with its text, logo and mascot near
the left edge, so Plasma's default crop cut them off on 16:10 and other screens.
`make-wallpaper-variants.sh` (needs ffmpeg) generates an exact-ratio image per
common screen shape (16:9, 16:10, 4:3, 5:4, 3:2, 21:9, 32:9); Plasma picks the
closest. The extra space is smoothed sky/ground, not stretching or cropping.
The apply script installs them as a `Lesobinaska` wallpaper package, points the
Breeze look-and-feel defaults at it (desktop, lock screen and login all follow
the look-and-feel default), and replaces the stock `Next` images as a fallback.

**GRUB theme.** `grub/theme.txt` names the font "Unifont Regular 16", which is
the font in `/usr/share/grub/unicode.pf2` (the old "Terminal ..." names do not
exist in GRUB, so text would not render). The installed system's `grub.cfg`
(written by `/usr/libexec/smechos-install-bootloader`) loads any theme it finds
under `/boot/grub/themes/*/theme.txt`.
