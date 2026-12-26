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
archive_name=ZeroSpace-R284-macos-arm64.tar.gz
archive_sha=72a6d3d11cf43800b5d23eaeb38878f4b47ca42120b68f5c7c26d37b9082edc5
manifest_sha=39d315199de51cd6451cee2270fb53535a6fcbe1e3c188e750443699d3712d51

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R284.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r284/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R284/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R284\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    exec "$product/bin/zerospace" doctor update --apply --delay-seconds 15 --source "$work/R284" \
        --expected-manifest-sha256 "$manifest_sha" --json
fi
exec /bin/sh "$work/R284/zerospace-bootstrap-1.1.0.sh" --source "$work/R284" \
    --expected-manifest-sha256 "$manifest_sha" --gui
