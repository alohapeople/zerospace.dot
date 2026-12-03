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
archive_name=ZeroSpace-R232-macos-arm64.tar.gz
archive_sha=22975bc1a63abd1daf1f0488b385490a1ffc1f82f3abc1adda01dce7bd4715d4
manifest_sha=507b6518732ccc17bc31f2c42d702b90922db48f4a8506c87438b5d2d8677400

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R232.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r232/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R232/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R232\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    exec "$product/bin/zerospace" doctor update --apply --delay-seconds 15 --source "$work/R232" \
        --expected-manifest-sha256 "$manifest_sha" --json
fi
exec /bin/sh "$work/R232/zerospace-bootstrap-1.1.0.sh" --source "$work/R232" \
    --expected-manifest-sha256 "$manifest_sha" --gui
