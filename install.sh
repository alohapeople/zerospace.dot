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
archive_name=ZeroSpace-R291-macos-arm64.tar.gz
archive_sha=228064ccc6ade77502ce0c24a8af6ab496a7d99ffdabd5ef3ff8722ea63f27d4
manifest_sha=9147d86be6e2f3191df659e6adec92b41ac73b0a38f8be81f435ec1e3a0f0df1

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R291.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r291/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R291/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R291\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    exec "$product/bin/zerospace" doctor update --apply --delay-seconds 15 --source "$work/R291" \
        --expected-manifest-sha256 "$manifest_sha" --json
fi
exec /bin/sh "$work/R291/zerospace-bootstrap-1.1.0.sh" --source "$work/R291" \
    --expected-manifest-sha256 "$manifest_sha" --gui
