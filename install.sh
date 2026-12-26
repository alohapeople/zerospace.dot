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
archive_name=ZeroSpace-R283-macos-arm64.tar.gz
archive_sha=a72db3152406353b054d80e1a4bcc112a40f3b7b2439fb044ee6bfd7a1f1128d
manifest_sha=9b0ac6a00214b396ab0729d813ad4cdb9f8ff8f9b9427d00a0cec97f15e167b2

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R283.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r283/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R283/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R283\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    exec "$product/bin/zerospace" doctor update --apply --delay-seconds 15 --source "$work/R283" \
        --expected-manifest-sha256 "$manifest_sha" --json
fi
exec /bin/sh "$work/R283/zerospace-bootstrap-1.1.0.sh" --source "$work/R283" \
    --expected-manifest-sha256 "$manifest_sha" --gui
