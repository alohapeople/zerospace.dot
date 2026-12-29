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
archive_name=ZeroSpace-R290-macos-arm64.tar.gz
archive_sha=0619dca656624ba6f6547ff8bd322c73a80da79b8316aabe765c4da203b271ce
manifest_sha=e61e3af95299acbda15fd0a2b75f3d4dcad4d744ed7b8ab42ba783e46156b283

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R290.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r290/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R290/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R290\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    exec "$product/bin/zerospace" doctor update --apply --delay-seconds 15 --source "$work/R290" \
        --expected-manifest-sha256 "$manifest_sha" --json
fi
exec /bin/sh "$work/R290/zerospace-bootstrap-1.1.0.sh" --source "$work/R290" \
    --expected-manifest-sha256 "$manifest_sha" --gui
