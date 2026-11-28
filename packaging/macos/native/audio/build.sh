#!/bin/sh
# Desarrollo únicamente; el consumidor ejecuta el binario ya compilado.
set -eu
if [ "$#" -ne 1 ]; then
    echo 'Uso: build.sh /ruta/absoluta/zerospace-audio' >&2
    exit 2
fi
case "$1" in /*) ;; *) echo 'Se requiere una ruta absoluta' >&2; exit 2 ;; esac
source_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
mkdir -p "$(dirname -- "$1")"
build_dir=$(mktemp -d "$(dirname -- "$1")/.audio-build.XXXXXX")
trap 'rm -rf "$build_dir"' EXIT HUP INT TERM
/usr/bin/xcrun swiftc -parse-as-library -swift-version 5 -O -warnings-as-errors \
  -target arm64-apple-macos14.0 -module-cache-path "$build_dir/cache" \
  -framework Foundation -framework AVFoundation -framework Speech \
  "$source_dir/ZeroSpaceAudio.swift" -o "$build_dir/zerospace-audio"
/usr/bin/codesign --force --sign - --identifier com.alohapeople.zerospace.audio "$build_dir/zerospace-audio"
/usr/bin/codesign --verify --strict "$build_dir/zerospace-audio"
mv "$build_dir/zerospace-audio" "$1"
