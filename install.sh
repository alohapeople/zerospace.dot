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
archive_name=ZeroSpace-R286-macos-arm64.tar.gz
archive_sha=fe2e32f4a353b102cef13283ae99e98e3f3eb0251ffdb2db6c61c337a66bb176
manifest_sha=d28ee6c8793e315580c88c81f51790cde199ac70b2f0cb07d9be9ec4d47f243a

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R286.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r286/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R286/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R286\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    exec "$product/bin/zerospace" doctor update --apply --delay-seconds 15 --source "$work/R286" \
        --expected-manifest-sha256 "$manifest_sha" --json
fi
exec /bin/sh "$work/R286/zerospace-bootstrap-1.1.0.sh" --source "$work/R286" \
    --expected-manifest-sha256 "$manifest_sha" --gui
