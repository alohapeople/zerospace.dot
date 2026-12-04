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
archive_name=ZeroSpace-R234-macos-arm64.tar.gz
archive_sha=610dfe45b2a0af266769e3fe7d6b3062d493537702ce5cb7fc638275887e3f15
manifest_sha=7982724167ea67b16464b050f7d4f40b8320dafed5a488d7f6e15504b7470283

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R234.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r234/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R234/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R234\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    exec "$product/bin/zerospace" doctor update --apply --delay-seconds 15 --source "$work/R234" \
        --expected-manifest-sha256 "$manifest_sha" --json
fi
exec /bin/sh "$work/R234/zerospace-bootstrap-1.1.0.sh" --source "$work/R234" \
    --expected-manifest-sha256 "$manifest_sha" --gui
