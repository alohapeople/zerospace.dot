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
archive_name=ZeroSpace-R227-macos-arm64.tar.gz
archive_sha=7712afb26f2d4fc5b0207e820c630deddcac1e8e0287312444a0e26c01c8952b
manifest_sha=c2bbcf81d718f5ed1ddab6490b994d78a20673b3ac8ef1c71f91917666893cff

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R227.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r227/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R227/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R227\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    exec "$product/bin/zerospace" doctor update --apply --source "$work/R227" \
        --expected-manifest-sha256 "$manifest_sha" --json
fi
exec /bin/sh "$work/R227/zerospace-bootstrap-1.1.0.sh" --source "$work/R227" \
    --expected-manifest-sha256 "$manifest_sha" --gui
