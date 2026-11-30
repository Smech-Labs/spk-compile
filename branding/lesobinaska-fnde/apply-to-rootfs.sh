#!/bin/sh
# Manual, one-time FNDE install into an extracted SmechOS rootfs.
# NOT part of the automated build (see README.md): the FNDE set is a seasonal
# release edition applied by hand. Fastfetch keeps the stock SmechOS logo.
#
# usage: apply-to-rootfs.sh ROOTFS_DIR
#
# Installs:
#   - the wallpaper as the default for desktop, lock screen and login: a
#     "Lesobinaska" wallpaper package (one image per screen shape, see
#     make-wallpaper-variants.sh), the Breeze look-and-feel defaults pointed at
#     it, and the stock "Next" images replaced as a fallback
#   - /usr/local/bin/lesobinaska
#   - the GRUB theme and its font, in /boot/grub (the installed system's
#     grub.cfg uses a theme found under /boot/grub/themes automatically)
set -e
R=${1:?usage: apply-to-rootfs.sh ROOTFS_DIR}
HERE=$(cd "$(dirname "$0")" && pwd)
[ -d "$R/usr/share/wallpapers" ] || { echo "not a rootfs: $R" >&2; exit 1; }

VAR="$HERE/wallpaper-variants"
[ -s "$VAR/3840x2160.png" ] || sh "$HERE/make-wallpaper-variants.sh" "$VAR"

# 1. wallpaper package
W="$R/usr/share/wallpapers/Lesobinaska"
rm -rf "$W"; mkdir -p "$W/contents/images"
cp "$VAR"/*.png "$W/contents/images/"
python3 - "$R" <<'PY'
import json, sys
r = sys.argv[1]
d = json.load(open(f"{r}/usr/share/wallpapers/Next/metadata.json"))
kp = d["KPlugin"]
for k in list(kp):
    if k.startswith("Name[") or k.startswith("Description["):
        del kp[k]
kp["Id"] = "Lesobinaska"
kp["Name"] = "Lesobinaska (Founder Name Day Edition)"
kp["License"] = "MIT"
kp["Authors"] = [{"Name": "SmechOS", "Email": ""}]
kp.pop("Description", None)
json.dump(d, open(f"{r}/usr/share/wallpapers/Lesobinaska/metadata.json", "w"), indent=2)
PY
chmod -R a+rX "$W"
for t in org.kde.breeze.desktop org.kde.breezedark.desktop org.kde.breezetwilight.desktop; do
    f="$R/usr/share/plasma/look-and-feel/$t/contents/defaults"
    [ -f "$f" ] && sed -i 's/^Image=Next$/Image=Lesobinaska/' "$f"
done
# fallback: replace the stock Next images with the same set
for d in images images_dark; do
    N="$R/usr/share/wallpapers/Next/contents/$d"
    [ -d "$N" ] || continue
    rm -f "$N"/*.png
    cp "$VAR"/*.png "$N/"
done

# 2. easter-egg script
mkdir -p "$R/usr/local/bin"
install -m 755 "$HERE/lesobinaska" "$R/usr/local/bin/lesobinaska"

# 3. GRUB theme (+ the unicode font the theme's text uses)
T="$R/boot/grub/themes/lesobinaska"
mkdir -p "$T" "$R/boot/grub/fonts"
cp "$HERE/grub/background.png" "$HERE/grub/theme.txt" "$HERE/grub/"select_*.png "$T/"
[ -f "$R/usr/share/grub/unicode.pf2" ] && cp "$R/usr/share/grub/unicode.pf2" "$R/boot/grub/fonts/unicode.pf2"
chmod -R a+rX "$R/boot"

echo "FNDE applied to $R"
