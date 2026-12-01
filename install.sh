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
archive_name=ZeroSpace-R225-macos-arm64.tar.gz
archive_sha=563cf660384919a1231ca77fedfe0f7c87688cd5b6f6db6fc41ebda9b51cd494
manifest_sha=24680a77f29e048266007693dcd8c7b99b65bfdcfbabca0cc85d379efebe645f

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R225.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r225/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R225/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R225\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    exec "$product/bin/zerospace" doctor update --apply --source "$work/R225" \
        --expected-manifest-sha256 "$manifest_sha" --json
fi
exec /bin/sh "$work/R225/zerospace-bootstrap-1.1.0.sh" --source "$work/R225" \
    --expected-manifest-sha256 "$manifest_sha" --gui
