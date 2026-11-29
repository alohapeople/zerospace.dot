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
archive_name=ZeroSpace-R221-macos-arm64.tar.gz
archive_sha=c5923679e50fe20eb24c42a5ead79bac8720f0c1eff902ce352903b082a11996
manifest_sha=6df970b1827ae311c247cd50f48efda796fa4e88544029313197f2bfe4b3dc3b

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R221.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r221/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R221/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R221\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    exec "$product/bin/zerospace" doctor update --apply --source "$work/R221" \
        --expected-manifest-sha256 "$manifest_sha" --json
fi
exec /bin/sh "$work/R221/zerospace-bootstrap-1.1.0.sh" --source "$work/R221" \
    --expected-manifest-sha256 "$manifest_sha" --gui
