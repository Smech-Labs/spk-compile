# Provenance of images in config/branding/

Only what is known is stated. Unless a row says otherwise, artwork in this
repository is MIT, like the code (see LICENSE).

| File | Origin | License |
|---|---|---|
| `logos/dolphin.png` | Dolphin's own `org.kde.dolphin` icon (2025 redesign) from the Plasma 6.8 build, rendered to 256x256 with rsvg-convert | LGPL-3.0-only OR LicenseRef-KDE-Accepted-LGPL |
| `logos/plasma.png`, `konsole.png`, `discover.png` | KDE Breeze icons, rendered to 256x256 with rsvg-convert (see `logos/README`) | LGPL-3.0-or-later |
| `logos/firefox.png` | Firefox logo from the Firefox 159.0 source (`browser/branding/official`) | Mozilla trademark, not MIT; used to name the application. Status under Mozilla's trademark policy is unconfirmed |
| `logos/spk.svg`, `logos/spk.png` | Smech Labs; gear-tooth ring from smechlabs-site/logo.svg | MIT |
| `smechos-logo.png`, `smechos-logo.txt` | SmechOS logo supplied by the maintainer; background removed and converted to a 256x256 PNG and to ASCII art | MIT |
| `smechos-mascot.png` | SmechOS mascot | MIT |
| `smech-browser/` | Smech Browser logo: the SmechOS mascot (`smechos-mascot.png`, artwork supplied by the maintainer) on a globe drawn for Smech Labs (`smech-browser-globe.svg`, night-purple and moon-gold from the FPE wallpaper). `make-logo.py` rebuilds the PNGs. It does not use any other browser's logo. Layout of the file set created with Claude (Anthropic) for the maintainer | MIT |
| `smechos-slideshow-bg.png` | Created with Claude (Anthropic) for the maintainer; added in commit 9608fe7c (2026-10-09) | MIT |
| `slides/slide-*.png` | Rendered by `render-slideshow.py` from `slideshow_slides.py`, the background, the mascot and the logos above | MIT (the Breeze icons shown in them stay LGPL-3.0-or-later) |
