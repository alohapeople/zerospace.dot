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
archive_name=ZeroSpace-R281-macos-arm64.tar.gz
archive_sha=9f58a1693f70b4e907a3f4e4854de7d0fe2bc22b83d35bea7204eb98018713b3
manifest_sha=b8204d53f347aa9dc2c2dd8e3513d90baa84055b1dc08a74d5293e10d7e8fa19

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R281.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r281/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R281/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R281\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    exec "$product/bin/zerospace" doctor update --apply --delay-seconds 15 --source "$work/R281" \
        --expected-manifest-sha256 "$manifest_sha" --json
fi
exec /bin/sh "$work/R281/zerospace-bootstrap-1.1.0.sh" --source "$work/R281" \
    --expected-manifest-sha256 "$manifest_sha" --gui
