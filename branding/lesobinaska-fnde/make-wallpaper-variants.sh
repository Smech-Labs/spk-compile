#!/bin/sh
# Generate aspect-ratio-correct versions of the FNDE wallpaper (needs ffmpeg).
#
# wallpaper.png is 16:9 with its text, logo and mascot close to the left edge.
# On any other screen shape Plasma's default "scaled and cropped" fill cuts the
# sides off ("FOUNDER" loses its F, the mascot is clipped). Plasma picks the
# image whose aspect ratio is closest to the screen, so we give it an exact
# match for each common shape. The extra space is made by smoothing the image
# edge (sky above, ground below; or sky/trees to the sides on ultrawide), not
# by stretching or cropping the artwork.
#
# usage: make-wallpaper-variants.sh [OUTDIR]     (default: ./wallpaper-variants)
set -e
HERE=$(cd "$(dirname "$0")" && pwd)
OUT=${1:-$HERE/wallpaper-variants}
SRC="$HERE/wallpaper.png"
mkdir -p "$OUT"

mk() { # WxH
    W=${1%x*}; H=${1#*x}
    h=$(( (W*9/16)/2*2 ))
    if [ "$H" -gt "$h" ]; then
        # taller than 16:9: fit the width, extend sky above and ground below
        extra=$((H-h)); top=$((extra/2/2*2)); bot=$((extra-top))
        ffmpeg -loglevel error -y -i "$SRC" -filter_complex \
          "[0]scale=$W:$h,split=3[a][b][c];\
[a]crop=$W:4:0:0,gblur=sigma=60:sigmaV=0.1,scale=$W:$top[t];\
[b]crop=$W:4:0:$((h-4)),gblur=sigma=60:sigmaV=0.1,scale=$W:$bot[bo];\
[t][c][bo]vstack=inputs=3" "$OUT/${W}x${H}.png"
    elif [ "$H" -lt "$h" ]; then
        # wider than 16:9: fit the height, extend the sides
        w=$(( (H*16/9)/2*2 )); extra=$((W-w)); left=$((extra/2/2*2)); right=$((extra-left))
        ffmpeg -loglevel error -y -i "$SRC" -filter_complex \
          "[0]scale=$w:$H,split=3[a][b][c];\
[a]crop=4:$H:0:0,gblur=sigma=0.1:sigmaV=4,scale=$left:$H[l];\
[b]crop=4:$H:$((w-4)):0,gblur=sigma=0.1:sigmaV=4,scale=$right:$H[r];\
[l][c][r]hstack=inputs=3" "$OUT/${W}x${H}.png"
    else
        cp "$SRC" "$OUT/${W}x${H}.png"
    fi
    echo "$1"
}

# 16:9, 16:10, 4:3, 5:4, 3:2, 21:9, 32:9
for s in 3840x2160 2560x1600 2048x1536 1280x1024 2160x1440 3440x1440 3840x1080; do
    mk "$s"
done
echo "variants written to $OUT"
