#!/bin/sh
# Compile only; never install, open the application, or request permissions.
set -eu
umask 077
usage() { echo 'usage: build_native.sh (--test|--entry-test|--app|--trial-app|--license-fixture) --output ABSOLUTE_DIRECTORY' >&2; exit 2; }
build_mode=
output=
while [ "$#" -gt 0 ]; do
    case "$1" in
        --test|--entry-test|--app|--trial-app|--license-fixture) [ -z "$build_mode" ] || usage; build_mode=$1; shift ;;
        --output) [ "$#" -ge 2 ] || usage; output=$2; shift 2 ;;
        *) usage ;;
    esac
done
[ -n "$build_mode" ] || usage
case "$output" in /*) ;; *) usage ;; esac
[ ! -e "$output" ] || { echo 'output_exists' >&2; exit 5; }
[ "$(/usr/bin/uname -s)" = Darwin ] || { echo 'macos_sdk_required' >&2; exit 10; }
/usr/bin/xcode-select -p >/dev/null
compiler=$(/usr/bin/xcrun --find clang)
sdk=$(/usr/bin/xcrun --sdk macosx --show-sdk-path)
source_dir=$(CDPATH= cd -- "$(dirname -- "$0")/native" && pwd -P)
/bin/mkdir -p "$output"
if [ "$build_mode" = --test ] || [ "$build_mode" = --entry-test ]; then
    product_dir=$(CDPATH= cd -- "$source_dir/../services/lifecycle" && pwd -P)
fi
if [ "$build_mode" = --test ]; then
    "$compiler" -fobjc-arc -arch arm64 -Wall -Wextra -Werror -Wno-deprecated-declarations -mmacosx-version-min=14.0 \
        -isysroot "$sdk" -framework Foundation -I "$source_dir" -I "$product_dir" \
        "$source_dir/ZSRuntime.m" "$product_dir/ZSProductRuntime.m" "$source_dir/tests.m" -o "$output/zerospace-native-tests"
    /usr/bin/codesign --force --sign - "$output/zerospace-native-tests"
    /usr/bin/codesign --verify --strict "$output/zerospace-native-tests"
else
    bundle="$output/ZeroSpace.app"
    /bin/mkdir -p "$bundle/Contents/MacOS" "$bundle/Contents/Resources"
    /bin/cp "$source_dir/Info.plist.in" "$bundle/Contents/Info.plist"
    /bin/cp "$source_dir/AppIcon.icns" "$bundle/Contents/Resources/AppIcon.icns"
    if [ "$build_mode" = --entry-test ]; then
        /usr/libexec/PlistBuddy -c 'Set :CFBundleVersion 1.0.2' -c 'Set :CFBundleShortVersionString 1.0.2' "$bundle/Contents/Info.plist"
        set -- -DZS_ENTRY_FIXTURE=1 -framework Security -I "$source_dir" -I "$product_dir" \
            "$product_dir/ZSApp.m" "$product_dir/ZSProductRuntime.m" "$source_dir/entry_fixture.m"
    else
        case "$build_mode" in
            --trial-app) set -- -D ZS_LICENSE_TRIAL "$source_dir/ZSLicenseTrial.swift" ;;
            --license-fixture) set -- -D ZS_LICENSE_FIXTURE "$source_dir/ZSLicenseTrial.swift" ;;
            *) set -- ;;
        esac
        /usr/bin/xcrun swiftc -sdk "$sdk" -target arm64-apple-macosx14.0 -O -whole-module-optimization -parse-as-library \
            "$@" -module-name ZSLicense -emit-object "$source_dir/ZSLicense.swift" -o "$output/ZSLicense.o"
        set -- -Wl,-dead_strip -L "$sdk/usr/lib/swift" -framework Security "$output/ZSLicense.o" "$source_dir/main.m"
    fi
    "$compiler" -fobjc-arc -arch arm64 -Wall -Wextra -Werror -Wno-deprecated-declarations -mmacosx-version-min=14.0 \
        -isysroot "$sdk" -framework Cocoa -framework Carbon -framework EventKit -framework Contacts \
        "$source_dir/ZSRuntime.m" "$source_dir/ZSPermission.m" "$source_dir/ZSServiceLaunch.m" "$@" -o "$bundle/Contents/MacOS/ZeroSpace"
    /bin/rm -f "$output/ZSLicense.o"

    /usr/bin/codesign --force --sign - "$bundle"
    /usr/bin/codesign --verify --strict "$bundle"
fi
