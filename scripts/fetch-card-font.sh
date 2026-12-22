#!/bin/bash

# Script name: fetch-card-font.sh
# Description: download the Noto Sans file the social cards are drawn with, and check its hash.
#
# The cards load the font by path (settings.TALK_CARD_FONT, default assets/fonts/NotoSans.ttf), so
# every place that draws them needs this exact file: local development, the CI test jobs, and the
# Docker image. The commit and hash below must match the ADD line in docker/Dockerfile, so all three
# draw identical cards. A moving branch URL would not: it served whatever the repository held that
# day.
#
# Usage: scripts/fetch-card-font.sh [destination]   (default: assets/fonts/NotoSans.ttf)

set -euo pipefail

readonly FONT_URL="https://github.com/notofonts/notofonts.github.io/raw/28b15b4b43b7bed62b5cf6e6b0b5ff5846270535/fonts/NotoSans/full/variable-ttf/NotoSans%5Bwdth,wght%5D.ttf"
readonly FONT_SHA256="ae80a5e79e4afbf493e9f4684ec4988e6a861b3598102ee48950b4b7a754cdff"

destination="${1:-assets/fonts/NotoSans.ttf}"

sha256_of() {
    local file="$1"
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$file" | cut -d' ' -f1
    else
        shasum -a 256 "$file" | cut -d' ' -f1
    fi
}

if [[ -f "$destination" && "$(sha256_of "$destination")" == "$FONT_SHA256" ]]; then
    echo "Card font already present: $destination"
    exit 0
fi

mkdir -p "$(dirname "$destination")"
partial="${destination}.partial"
trap 'rm -f "$partial"' EXIT
curl --proto "=https" --tlsv1.2 --fail --silent --show-error --location "$FONT_URL" -o "$partial"

actual="$(sha256_of "$partial")"
if [[ "$actual" != "$FONT_SHA256" ]]; then
    echo "Card font checksum mismatch: expected $FONT_SHA256, got $actual" >&2
    exit 1
fi
mv "$partial" "$destination"
echo "Card font downloaded: $destination"
