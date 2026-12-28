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
archive_name=ZeroSpace-R289-macos-arm64.tar.gz
archive_sha=cdb3c85bc69702eef519faa04204de2117cd2e5dbbc04afe46e965543ecef81f
manifest_sha=3339495ff953a94a7d417b46efabe7810866ff6cbb6f0897ac812b42d67a3090

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R289.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r289/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R289/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R289\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    exec "$product/bin/zerospace" doctor update --apply --delay-seconds 15 --source "$work/R289" \
        --expected-manifest-sha256 "$manifest_sha" --json
fi
exec /bin/sh "$work/R289/zerospace-bootstrap-1.1.0.sh" --source "$work/R289" \
    --expected-manifest-sha256 "$manifest_sha" --gui
