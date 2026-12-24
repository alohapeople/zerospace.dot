#!/bin/sh
# Download the verified release into Downloads and start the supported installer.
set -eu
umask 077
if [ "$#" -ne 0 ]; then
    echo "Usage: /bin/sh install.sh" >&2
    exit 2
fi
if [ "$(/usr/bin/uname -s)" != Darwin ] || [ "$(/usr/sbin/sysctl -n hw.optional.arm64 2>/dev/null)" != 1 ]; then
    echo "ZeroSpace requires an Apple Silicon Mac." >&2
    exit 1
fi

origin=https://github.com/alohapeople/zerospace.dot/releases/download
archive_name=ZeroSpace-R280-macos-arm64.tar.gz
archive_sha=6c86b13ee03d8f219143077f3bb28fedc1fa6a7df59c1e45b84855d849ddfb89
manifest_sha=8ea6f8e4d7d49a16faaaeba96b871bf1f14e4ed5969d0ffa2b96b03162c046c6

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R280.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r280/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R280/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R280\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    exec "$product/bin/zerospace" doctor update --apply --delay-seconds 15 --source "$work/R280" \
        --expected-manifest-sha256 "$manifest_sha" --json
fi
exec /bin/sh "$work/R280/zerospace-bootstrap-1.1.0.sh" --source "$work/R280" \
    --expected-manifest-sha256 "$manifest_sha" --gui
