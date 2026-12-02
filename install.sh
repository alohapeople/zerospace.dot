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
archive_name=ZeroSpace-R228-macos-arm64.tar.gz
archive_sha=cdb5605fcdf39bfafeb57da29dd4f5b2d590d5b97949069686ba8a1f0b0fdcde
manifest_sha=27a13e88c5a67f79cf14e5c50d1213f93661b7315045bbe1d049b71b03e1beaa

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R228.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r228/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R228/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R228\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    exec "$product/bin/zerospace" doctor update --apply --source "$work/R228" \
        --expected-manifest-sha256 "$manifest_sha" --json
fi
exec /bin/sh "$work/R228/zerospace-bootstrap-1.1.0.sh" --source "$work/R228" \
    --expected-manifest-sha256 "$manifest_sha" --gui
