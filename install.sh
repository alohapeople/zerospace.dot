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
archive_name=ZeroSpace-R288-macos-arm64.tar.gz
archive_sha=d2b9d14e076bf8d68d088a62ef44120685d83fa8ecfedc5ffdafe9e24fd4dfcc
manifest_sha=e8fec5a7ad6f87f0728c718c35f7bd68876b7a8c12d8add5eac07fd7fea8db7d

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R288.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r288/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R288/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R288\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    exec "$product/bin/zerospace" doctor update --apply --delay-seconds 15 --source "$work/R288" \
        --expected-manifest-sha256 "$manifest_sha" --json
fi
exec /bin/sh "$work/R288/zerospace-bootstrap-1.1.0.sh" --source "$work/R288" \
    --expected-manifest-sha256 "$manifest_sha" --gui
