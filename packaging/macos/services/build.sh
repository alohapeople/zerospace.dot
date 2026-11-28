#!/bin/sh
set -eu
directory=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
[ "$#" -eq 1 ] && [ ! -e "$1" ] || exit 2
/usr/bin/xcrun clang -arch arm64 -mmacosx-version-min=14.0 -fobjc-arc -Wall -Wextra -Werror -Wno-deprecated-declarations \
    -DZS_PRODUCT_LIFECYCLE=1 -Wl,-dead_strip \
    -framework Cocoa -framework Carbon -framework Contacts -framework EventKit -framework OSAKit -framework Security \
    "$directory/ZSServiceRuntime.m" "$directory/lifecycle/ZSProductRuntime.m" "$directory/lifecycle/ZSApp.m" "$directory/ZSCalendar.m" \
    "$directory/ZSLocalServices.m" "$directory/ZSMail.m" "$directory/main.m" -o "$1"
/usr/bin/codesign --force --sign - "$1"
/usr/bin/codesign --verify --strict "$1"
