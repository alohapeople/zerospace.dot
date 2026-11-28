#!/bin/sh
set -eu
umask 077

repo=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd -P)
[ -z "$(git -C "$repo" status --short)" ] || { echo "build requires a clean checkout" >&2; exit 40; }

cache=
output=
version=
iteration=
predecessors=
version_output=
audio_source=
audio_pin=
while [ "$#" -gt 0 ]; do
  case "$1" in
    --artifact-cache) cache=$2; shift 2 ;;
    --output) output=$2; shift 2 ;;
    --zerospace-version) version=$2; shift 2 ;;
    --release-iteration) iteration=$2; shift 2 ;;
    --from-releases) predecessors=$2; shift 2 ;;
    --version-output) version_output=$2; shift 2 ;;
    --audio-from-release) audio_source=$2; shift 2 ;;
    --audio-manifest-sha256) audio_pin=$2; shift 2 ;;
    *) echo "usage invalid" >&2; exit 2 ;;
  esac
done
for value in "$cache" "$output"; do case "$value" in /*) ;; *) echo "absolute path required" >&2; exit 2;; esac; done
[ -n "$version" ] && [ -n "$iteration" ] || exit 2

python_archive=$cache/cpython-3.13.15+20260901-aarch64-apple-darwin-install_only.tar.gz
[ -f "$python_archive" ] || { echo "python asset missing" >&2; exit 12; }
actual=$(/usr/bin/shasum -a 256 "$python_archive" | /usr/bin/awk '{print $1}')
[ "$actual" = b9054a9d3d54f4cb5573d44907fddb29874b08909bde73f29f2868cf872223ee ] || exit 14

tools=$repo/.release-tools
/bin/rm -rf "$tools"
/bin/mkdir -p "$tools"
/usr/bin/tar -xf "$python_archive" -C "$tools" --strip-components 1 --no-same-owner --no-same-permissions
output_parent=$(/usr/bin/dirname "$output")
[ ! -e "$output" ] || { echo "output already exists" >&2; exit 40; }
/bin/mkdir -p "$output_parent"
verify_root=$(/usr/bin/mktemp -d "$output_parent/.zerospace-release-build.XXXXXX")
trap '/bin/rm -rf "$tools" "$verify_root"' EXIT HUP INT TERM

commit=$(git -C "$repo" rev-parse HEAD)
epoch=$(git -C "$repo" show -s --format=%ct HEAD)
set --
if [ -n "$predecessors" ]; then set -- --from-releases "$predecessors"; fi
if [ -n "$version_output" ]; then set -- "$@" --version-output "$version_output"; fi
if [ -n "$audio_source$audio_pin" ]; then
  [ -n "$audio_source" ] && [ -n "$audio_pin" ] || exit 2
  set -- "$@" --audio-from-release "$audio_source" --audio-manifest-sha256 "$audio_pin"
fi
"$tools/bin/python3.13" -B -I -s -E "$repo/packaging/macos/build_release.py" \
  --artifact-cache "$cache" --output "$output" --zerospace-version "$version" \
  --release-iteration "$iteration" --source-commit "$commit" --source-date-epoch "$epoch" --repo "$repo" "$@"
/bin/mv "$output" "$verify_root/first"
"$tools/bin/python3.13" -B -I -s -E "$repo/packaging/macos/build_release.py" \
  --artifact-cache "$cache" --output "$verify_root/second" --zerospace-version "$version" \
  --release-iteration "$iteration" --source-commit "$commit" --source-date-epoch "$epoch" --repo "$repo" "$@"
/usr/bin/diff -qr "$verify_root/first" "$verify_root/second" >/dev/null || { echo "release build is not reproducible" >&2; exit 40; }
/bin/mv "$verify_root/first" "$output"
