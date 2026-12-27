#!/bin/sh
set -eu
umask 077

repo=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd -P)
[ -z "$(git -C "$repo" status --short)" ] || { echo "build requires a clean checkout" >&2; exit 40; }

cache=
output=
version=
iteration=
version_output=
audio_source=
audio_pin=
license_trial=
while [ "$#" -gt 0 ]; do
  case "$1" in
    --artifact-cache) cache=$2; shift 2 ;;
    --output) output=$2; shift 2 ;;
    --zerospace-version) version=$2; shift 2 ;;
    --release-iteration) iteration=$2; shift 2 ;;
    --version-output) version_output=$2; shift 2 ;;
    --audio-from-release) audio_source=$2; shift 2 ;;
    --audio-manifest-sha256) audio_pin=$2; shift 2 ;;
    --license-trial) license_trial=1; shift ;;
    *) echo "usage invalid" >&2; exit 2 ;;
  esac
done
for value in "$cache" "$output"; do case "$value" in /*) ;; *) echo "absolute path required" >&2; exit 2;; esac; done
[ -n "$version" ] && [ -n "$iteration" ] || exit 2
[ ! -e "$output" ] && [ ! -L "$output" ] || { echo "output already exists" >&2; exit 40; }

python_archive=$cache/cpython-3.13.15+20260901-aarch64-apple-darwin-install_only.tar.gz
[ -f "$python_archive" ] || { echo "python asset missing" >&2; exit 12; }
actual=$(/usr/bin/shasum -a 256 "$python_archive" | /usr/bin/awk '{print $1}')
[ "$actual" = b9054a9d3d54f4cb5573d44907fddb29874b08909bde73f29f2868cf872223ee ] || exit 14

tools=$repo/.release-tools
/bin/rm -rf "$tools"
/bin/mkdir -p "$tools"
/usr/bin/tar -xf "$python_archive" -C "$tools" --strip-components 1 --no-same-owner --no-same-permissions
output_parent=$(/usr/bin/dirname "$output")
/bin/mkdir -p "$output_parent"
output_parent=$(CDPATH= cd -- "$output_parent" && pwd -P)
verify_root=$(/usr/bin/mktemp -d "$output_parent/.zerospace-release-build.XXXXXX")
trap '/bin/rm -rf "$tools" "$verify_root"' EXIT
trap 'exit 1' HUP INT TERM

# Neither builder sees the final paths. Apply its destination checks before
# starting and again at publication, when another writer may have intervened.
release_target() {
  "$tools/bin/python3.13" -B -I -s -E - "$repo/packaging/macos" "$output" "$version_output" "$1" "$verify_root/first" <<'PY'
import json
from pathlib import Path
import sys

macos, destination, selected, action, staged = sys.argv[1:]
sys.path.insert(0, macos)
from build_release import version_output_path
from installer.metadata import atomic_write_json, sha256_file
from installer.transaction import publish_missing
from installer.update_check import descriptor

output = Path(destination)
target = version_output_path(output.resolve(), selected)
if target.exists() and not target.is_file():
    raise SystemExit("version output must be a file")
if action == "publish":
    first = Path(staged)
    value = descriptor(json.loads((first / "version.json").read_bytes()))
    if value["manifest_sha256"] != sha256_file(first / "release" / "manifest.json"):
        print("descriptor does not match the release manifest", file=sys.stderr)
        raise SystemExit(40)
    target.parent.mkdir(parents=True, exist_ok=True)
    publish_missing(first / "release", output)
    try:
        atomic_write_json(target, value)
    except OSError as exc:
        # A failed directory sync can also occur after the descriptor was replaced.
        raise SystemExit(f"release placed at {output}. Check {target} before retrying ({exc})")
PY
}

commit=$(git -C "$repo" rev-parse HEAD)
epoch=$(git -C "$repo" show -s --format=%ct HEAD)
set --
if [ -n "$license_trial" ]; then set -- "$@" --license-trial; fi
if [ -n "$audio_source$audio_pin" ]; then
  [ -n "$audio_source" ] && [ -n "$audio_pin" ] || exit 2
  set -- "$@" --audio-from-release "$audio_source" --audio-manifest-sha256 "$audio_pin"
fi
release_target check
for run in first second; do
  "$tools/bin/python3.13" -B -I -s -E "$repo/packaging/macos/build_release.py" \
    --artifact-cache "$cache" --output "$verify_root/$run/release" --version-output "$verify_root/$run/version.json" \
    --zerospace-version "$version" --release-iteration "$iteration" --source-commit "$commit" \
    --source-date-epoch "$epoch" --repo "$repo" "$@"
done
/usr/bin/diff -qr "$verify_root/first/release" "$verify_root/second/release" >/dev/null || {
  echo "release build is not reproducible" >&2
  exit 40
}
/usr/bin/cmp -s "$verify_root/first/version.json" "$verify_root/second/version.json" || {
  echo "release descriptor is not reproducible" >&2
  exit 40
}
release_target publish
