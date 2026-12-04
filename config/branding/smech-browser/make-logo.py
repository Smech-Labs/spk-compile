#!/usr/bin/env python3
"""Smech Browser logo: the Smech mascot on a globe (the generic 'browser' symbol).

Original artwork: a globe with meridians in the SmechOS night-purple and moon-gold
palette (from the Founder Name Day wallpaper). It does not use or imitate any other
browser's logo. The mascot is the maintainer's own artwork."""
import subprocess, sys, os
from PIL import Image

MASCOT, OUT = sys.argv[1], sys.argv[2]
os.makedirs(OUT, exist_ok=True)

SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="1024" height="1024" viewBox="0 0 1024 1024">
  <defs>
    <radialGradient id="sky" cx="50%" cy="38%" r="70%">
      <stop offset="0" stop-color="#2b2060"/>
      <stop offset="0.6" stop-color="#17123a"/>
      <stop offset="1" stop-color="#0b0820"/>
    </radialGradient>
    <linearGradient id="gold" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#fff2c9"/>
      <stop offset="1" stop-color="#e9b24a"/>
    </linearGradient>
    <clipPath id="globe"><circle cx="512" cy="512" r="440"/></clipPath>
  </defs>
  <circle cx="512" cy="512" r="470" fill="url(#gold)"/>
  <circle cx="512" cy="512" r="440" fill="url(#sky)"/>
  <g clip-path="url(#globe)" fill="none" stroke="#f3cf7a" stroke-opacity="0.55" stroke-width="12">
    <ellipse cx="512" cy="512" rx="440" ry="440"/>
    <ellipse cx="512" cy="512" rx="300" ry="440"/>
    <ellipse cx="512" cy="512" rx="150" ry="440"/>
    <line x1="512" y1="72" x2="512" y2="952"/>
    <line x1="72" y1="512" x2="952" y2="512"/>
    <path d="M110 330 Q512 250 914 330"/>
    <path d="M110 694 Q512 774 914 694"/>
  </g>
  <circle cx="512" cy="512" r="440" fill="none" stroke="#0b0820" stroke-opacity="0.5" stroke-width="10"/>
</svg>
"""
svg_path = os.path.join(OUT, "smech-browser-globe.svg")
open(svg_path, "w").write(SVG)
base_png = os.path.join(OUT, "_globe.png")
subprocess.run(["rsvg-convert", "-w", "1024", "-h", "1024", svg_path, "-o", base_png], check=True)

globe = Image.open(base_png).convert("RGBA")
mascot = Image.open(MASCOT).convert("RGBA")
bbox = mascot.getbbox()
mascot = mascot.crop(bbox)
target_w = 640
scale = target_w / mascot.width
mascot = mascot.resize((target_w, round(mascot.height * scale)), Image.LANCZOS)
x = (1024 - mascot.width) // 2
y = (1024 - mascot.height) // 2 + 20
globe.alpha_composite(mascot, (x, y))
globe.save(os.path.join(OUT, "smech-browser-logo-1024.png"))
for s in (512, 256, 128, 64, 48, 32, 16):
    globe.resize((s, s), Image.LANCZOS).save(os.path.join(OUT, f"smech-browser-{s}.png"))
os.remove(base_png)
print("done", sorted(os.listdir(OUT)))
