#!/usr/bin/env python3
"""Render the Calamares install slideshow to finished PNGs (one per slide).

usage: render-slideshow.py [--slides MODULE.py] [--out DIR]

MODULE.py defines SLIDES (list of (title, spoken line)) and FOOTER. Default:
config/branding/slideshow_slides.py -> config/branding/slides/. The layout
matches the QML slide in spk-compile.py (background, bottom gradient, gold
title, mascot with a speech bubble, footer). Needs Pillow; run it on the dev
host and commit the PNGs, so the build container needs no extra dependency.
"""
import argparse
import importlib.util
import os

from PIL import Image, ImageDraw, ImageFilter, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
BRAND = os.path.join(HERE, "config", "branding")
S = 2                                    # render at 2x the 800x520 design size
W, H = 800 * S, 520 * S
FONTS = {
    "bold": ["/usr/share/fonts/google-noto/NotoSans-Bold.ttf",
             "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf"],
    "regular": ["/usr/share/fonts/google-noto/NotoSans-Regular.ttf",
                "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans.ttf"],
}


def font(kind, size):
    for p in FONTS[kind]:
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    raise SystemExit(f"no usable {kind} font found in {FONTS[kind]}")


def wrap(draw, text, fnt, max_w):
    lines, cur = [], ""
    for word in text.split():
        trial = f"{cur} {word}".strip()
        if draw.textlength(trial, font=fnt) <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = word
    return lines + [cur]


def draw_logos(img, names):
    """Logos in a row, centred on the moon (about 61% across, 34% down)."""
    if not names:
        return
    # Soft halo behind the logos (the old background had a moon here).
    cx, cy, r = int(W * 0.6125), int(H * 0.337), 300
    halo = Image.new("RGBA", img.size, (0, 0, 0, 0))
    ImageDraw.Draw(halo).ellipse([cx - r, cy - r, cx + r, cy + r], fill=(10, 8, 30, 120))
    img.alpha_composite(halo.filter(ImageFilter.GaussianBlur(24 * S)))
    size = 340 if len(names) == 1 else 200
    gap = 40
    total = len(names) * size + (len(names) - 1) * gap
    x = int(W * 0.6125) - total // 2
    y = int(H * 0.337) - size // 2
    for name in names:
        logo = Image.open(os.path.join(BRAND, "logos", f"{name}.png")).convert("RGBA")
        logo = logo.resize((size, size), Image.LANCZOS)
        shadow = Image.new("RGBA", img.size, (0, 0, 0, 0))
        mask = logo.getchannel("A").point(lambda a: a * 140 // 255)
        shadow.paste((0, 0, 0, 255), (x + 4 * S, y + 6 * S), mask)
        img.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(8 * S)))
        img.alpha_composite(logo, (x, y))
        x += size + gap


def render(title, line, footer, bg, mascot, logos=()):
    img = bg.copy().convert("RGBA")

    # bottom gradient, transparent -> (10, 8, 20) at ~67% alpha
    grad_h = int(H * 0.42)
    grad = Image.new("RGBA", (W, grad_h))
    gp = grad.load()
    for y in range(grad_h):
        a = int(0xaa * y / (grad_h - 1))
        for x in range(W):
            gp[x, y] = (10, 8, 20, a)
    img.alpha_composite(grad, (0, H - grad_h))
    draw_logos(img, logos)

    d = ImageDraw.Draw(img)
    gold = (0xde, 0xb4, 0x6e)

    tf = font("bold", 26 * S)
    d.text((40 * S, 36 * S), title, font=tf, fill=gold)
    tw = d.textlength(title, font=tf)
    uy = 36 * S + int(tf.size * 1.35) + 4 * S
    d.rectangle([40 * S, uy, 40 * S + int(tw), uy + 3 * S - 1], fill=gold)

    ms = 170 * S
    mx, my = 40 * S, H - ms - 18 * S
    img.alpha_composite(mascot.resize((ms, ms), Image.LANCZOS), (mx, my))

    bf = font("regular", 17 * S)
    bx, by = mx + ms - 10 * S, H - ms + 10 * S
    bw = W - bx - 40 * S
    lines = wrap(d, line, bf, bw - 42 * S)
    lh = int(bf.size * 1.3)
    bh = lh * len(lines) + 36 * S
    d.rounded_rectangle([bx, by, bx + bw, by + bh], radius=22 * S, fill=(0xf5, 0xec, 0xd7))
    for i, ln in enumerate(lines):
        d.text((bx + 24 * S, by + 18 * S + i * lh), ln, font=bf, fill=(0x1a, 0x16, 0x2a))

    d.text((40 * S, H - 24 * S), footer, font=font("regular", 11 * S), fill=(0xc8, 0xc8, 0xd2))
    return img.convert("RGB")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--slides", default=os.path.join(BRAND, "slideshow_slides.py"))
    ap.add_argument("--out", default=os.path.join(BRAND, "slides"))
    a = ap.parse_args()

    spec = importlib.util.spec_from_file_location("slides", a.slides)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    bg = Image.open(os.path.join(BRAND, "smechos-slideshow-bg.png")).convert("RGB").resize((W, H), Image.LANCZOS)
    mascot = Image.open(os.path.join(BRAND, "smechos-mascot.png")).convert("RGBA")
    os.makedirs(a.out, exist_ok=True)
    for stale in os.listdir(a.out):
        if stale.startswith("slide-") and stale.endswith(".png"):
            os.remove(os.path.join(a.out, stale))
    for i, (title, line, *rest) in enumerate(mod.SLIDES):
        path = os.path.join(a.out, f"slide-{i}.png")
        render(title, line, mod.FOOTER, bg, mascot, rest[0] if rest else ()).save(path, optimize=True)
        print(path)


if __name__ == "__main__":
    main()
