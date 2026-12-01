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
archive_name=ZeroSpace-R226-macos-arm64.tar.gz
archive_sha=b4b8e2ca0b947675197a90fbe20f5b1d052697416b679d7057e9651340189d08
manifest_sha=5f1730a28ac8f16ed5fdcd6fde0957e7f26c62346a656adf6d965c75d8528307

/bin/mkdir -p "$HOME/Downloads"
work=$(/usr/bin/mktemp -d "$HOME/Downloads/ZeroSpace-R226.XXXXXX")
cd "$work"
/usr/bin/curl --fail --location --show-error --retry 2 --proto '=https' --proto-redir '=https' \
    --output "$archive_name" "$origin/r226/$archive_name"
printf '%s  %s\n' "$archive_sha" "$archive_name" | /usr/bin/shasum -a 256 -c -
/usr/bin/tar -xzf "$archive_name"
/bin/rm "$archive_name"
printf '%s  %s\n' "$manifest_sha" R226/manifest.json | /usr/bin/shasum -a 256 -c -
printf 'Verified release stored in %s/R226\n' "$work"
product="$HOME/Library/Application Support/ZeroSpace"
if [ -x "$product/bin/zerospace" ] && [ -f "$product/config/installed-release.json" ]; then
    exec "$product/bin/zerospace" doctor update --apply --source "$work/R226" \
        --expected-manifest-sha256 "$manifest_sha" --json
fi
exec /bin/sh "$work/R226/zerospace-bootstrap-1.1.0.sh" --source "$work/R226" \
    --expected-manifest-sha256 "$manifest_sha" --gui
