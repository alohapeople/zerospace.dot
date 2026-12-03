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
archive_name=ZeroSpace-R230-macos-arm64.tar.gz
archive_sha=d76f0d6be3f0e6386e50bde9be7a1c5ef844edad388fd0f4ec9a7fae690e917f
manifest_sha=cef5b94fd2efcc4e5a9a080de7bc864e060692ee878b8a78bc033a8cc75170e0

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R230.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r230/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R230/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R230\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    exec "$product/bin/zerospace" doctor update --apply --source "$work/R230" \
        --expected-manifest-sha256 "$manifest_sha" --json
fi
exec /bin/sh "$work/R230/zerospace-bootstrap-1.1.0.sh" --source "$work/R230" \
    --expected-manifest-sha256 "$manifest_sha" --gui
