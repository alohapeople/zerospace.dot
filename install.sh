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
archive_name=ZeroSpace-R224-macos-arm64.tar.gz
archive_sha=cc07c69d2eab24a1f7514ddf1a527a873401ac2554d6afcac62afd5a1a24dc85
manifest_sha=872de462c0ce17e66971399cca875bd5f774018c74c5e0cac27bcdcde1274350

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R224.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r224/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R224/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R224\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    exec "$product/bin/zerospace" doctor update --apply --source "$work/R224" \
        --expected-manifest-sha256 "$manifest_sha" --json
fi
exec /bin/sh "$work/R224/zerospace-bootstrap-1.1.0.sh" --source "$work/R224" \
    --expected-manifest-sha256 "$manifest_sha" --gui
