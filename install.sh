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
archive_sha=efb1a2e084a955aa670bcc4a921482e7b2ba23be0ee747621928c8c437bd0a07
manifest_sha=b3500bf6bdd94eda102a2abb83b47be276572af2d1b60dbdb025abe5cf730a93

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
