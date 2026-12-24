#!/bin/bash

# Script name: download.sh
# Description: verified downloads for dev-setup.sh and fetch-card-font.sh. To be sourced, not run.

# Versions and hashes of the programs that dev-setup.sh downloads.
DEV_TOOLS_FILE="${DEV_TOOLS_FILE:-$(dirname "${BASH_SOURCE[0]}")/dev-tools.txt}"

# Print the sha256 of a file. macOS has shasum, Linux sha256sum.
sha256_of() {
    local file="$1"
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$file" | cut -d' ' -f1
    else
        shasum -a 256 "$file" | cut -d' ' -f1
    fi
    return 0
}

# fetch_verified URL SHA256 DESTINATION
# The destination only ever holds a file with that hash: an error page, a broken download, or a file
# somebody has replaced never gets there.
fetch_verified() {
    local url="$1" expected="$2" destination="$3"
    local partial="${destination}.partial" actual
    mkdir -p "$(dirname "$destination")"
    if ! curl --proto "=https" --tlsv1.2 --fail --silent --show-error --location "$url" -o "$partial"; then
        rm -f "$partial"
        return 1
    fi
    actual="$(sha256_of "$partial")"
    if [[ "$actual" != "$expected" ]]; then
        rm -f "$partial"
        echo "Checksum mismatch for ${url}: expected ${expected}, got ${actual}" >&2
        return 1
    fi
    mv "$partial" "$destination"
    return 0
}

# fetch_tool TOOL PLATFORM URL DESTINATION
# The version and the hash come from dev-tools.txt. @VERSION@ in the URL stands for the version.
fetch_tool() {
    local tool="$1" platform="$2" url="$3" destination="$4" version sha256
    read -r version sha256 < <(
        awk -v tool="$tool" -v platform="$platform" \
            '$1 == tool && $2 == platform { print $3, $4 }' "$DEV_TOOLS_FILE"
    ) || true
    if [[ -z "${sha256:-}" ]]; then
        echo "No ${tool} for ${platform} in ${DEV_TOOLS_FILE}. Install ${tool} yourself." >&2
        return 1
    fi
    fetch_verified "${url//@VERSION@/$version}" "$sha256" "$destination"
    return $?
}
