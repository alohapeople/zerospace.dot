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
archive_name=ZeroSpace-R219-macos-arm64.tar.gz
archive_sha=b283b7034a770da7203d0acf0c3701e37e5cbe6f15232446bc74bbe90bb94958
manifest_sha=fb4854b49dae50b7679450cd1f8334ee309d462693f4db6bdb235ad7217de500

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R219.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r219/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R219/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R219\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    exec "$product/bin/zerospace" doctor update --apply --source "$work/R219" \
        --expected-manifest-sha256 "$manifest_sha" --delay-seconds 15 --json
fi
exec /bin/sh "$work/R219/zerospace-bootstrap-1.1.0.sh" --source "$work/R219" \
    --expected-manifest-sha256 "$manifest_sha" --gui
