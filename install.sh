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
archive_name=ZeroSpace-R292-macos-arm64.tar.gz
archive_sha=9eee439dff23490319af4aab7bf814d05479c6c1956eb9e0d70cba665eb3fd42
manifest_sha=57217dc1b6883ffea982154cdc216a25c8b27a060d24f5798655f6dd6fb81114

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R292.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r292/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R292/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R292\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    # R291 validates manifests against the old host identity. Use the verified
    # target installer for this one-time transition to the shared permissions app.
    exec /bin/sh "$work/R292/zerospace-bootstrap-1.1.0.sh" --source "$work/R292" \
        --expected-manifest-sha256 "$manifest_sha" --replace-host-and-update
fi
exec /bin/sh "$work/R292/zerospace-bootstrap-1.1.0.sh" --source "$work/R292" \
    --expected-manifest-sha256 "$manifest_sha" --gui
