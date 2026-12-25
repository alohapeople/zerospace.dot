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
archive_name=ZeroSpace-R282-macos-arm64.tar.gz
archive_sha=2647f9d69e6521b494e0cd923544f9f873e2257fa8f53b8e69b48397b1434a40
manifest_sha=e1b78e9cd5be2af0913ffbef6ff7520393a2486fb7abdae339dc4cac3eb1c6a0

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R282.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r282/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R282/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R282\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    exec "$product/bin/zerospace" doctor update --apply --delay-seconds 15 --source "$work/R282" \
        --expected-manifest-sha256 "$manifest_sha" --json
fi
exec /bin/sh "$work/R282/zerospace-bootstrap-1.1.0.sh" --source "$work/R282" \
    --expected-manifest-sha256 "$manifest_sha" --gui
