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
archive_name=ZeroSpace-R222-macos-arm64.tar.gz
archive_sha=0558046477682ad2c63078c8c495df55a6a720c95ee2006786da348b54d577fc
manifest_sha=e971243462a23b517d89d793f422b9a67881209269653fc9618b0a4e3ba30555

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R222.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r222/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R222/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R222\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    exec "$product/bin/zerospace" doctor update --apply --source "$work/R222" \
        --expected-manifest-sha256 "$manifest_sha" --json
fi
exec /bin/sh "$work/R222/zerospace-bootstrap-1.1.0.sh" --source "$work/R222" \
    --expected-manifest-sha256 "$manifest_sha" --gui
