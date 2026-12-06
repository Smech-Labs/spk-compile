"""RC4 install-slideshow text, rendered to PNG by render-slideshow.py.

Same (title, spoken line[, logos]) entries as the text-only fallback list in
spk-compile.py's phase_calamares; keep the two in sync. Lines must not contain
double quotes or backslashes. The optional
third item lists logo names (files in config/branding/logos/, without .png).
"""

SLIDES = [
    ("Welcome", "Hi! I'm building SmechOS from real source -- nothing repackaged here."),
    ("The Toolchain", "Even my own toolchain is ours. glibc, compiled from scratch, just for me."),
    ("spk", "spk handles it all: installs, upgrades, and compiling straight from source.", ["spk"]),
    ("Desktop", "KDE Plasma, Dolphin, Konsole and Discover -- all built for SmechOS from source.",
     ["plasma", "dolphin", "konsole", "discover"]),
    ("Open Standards", "No black boxes. Open standards, start to finish -- hardware and software."),
    ("Smech Browser", "Smech Browser is compiled from source here too -- no prebuilt Mozilla binary.", ["smech-browser"]),
    ("Almost There", "Thanks for installing SmechOS! os.smech.xyz"),
]

FOOTER = "SmechOS -- Founder Name Day Edition"
