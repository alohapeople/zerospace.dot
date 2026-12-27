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
archive_name=ZeroSpace-R287-macos-arm64.tar.gz
archive_sha=17b0df719b8a007025a554900010ba2e6f65d0bde6b43fc07d4c87b83b926419
manifest_sha=d30f5ae1e851edb8ca05911450669db8afebb28d356d48b28ea1ae37c05676ac

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R287.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r287/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R287/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R287\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    exec "$product/bin/zerospace" doctor update --apply --delay-seconds 15 --source "$work/R287" \
        --expected-manifest-sha256 "$manifest_sha" --json
fi
exec /bin/sh "$work/R287/zerospace-bootstrap-1.1.0.sh" --source "$work/R287" \
    --expected-manifest-sha256 "$manifest_sha" --gui
