#!/bin/sh
set -eu
umask 077

SCRIPT_DIR=$(CDPATH= cd -- "$(/usr/bin/dirname -- "$0")" && pwd -P)
usage() {
  echo "usage: install.sh {install|reinstall|status|preflight artifacts|preflight activation} [--root ABSOLUTE] [--audio-locale LOCALE]" >&2
  exit 2
}

command_name=${1:-}
shift || true
phase=
case "$command_name" in
  install|reinstall|status) ;;
  preflight) phase=${1:-}; shift || true; case "$phase" in artifacts|activation) ;; *) usage;; esac ;;
  *) usage ;;
esac

root_arg=
expected=
audio_locale=
while [ "$#" -gt 0 ]; do
  case "$1" in
    --root) [ "$#" -ge 2 ] || usage; root_arg=$2; shift 2 ;;
    --expected-manifest-sha256) [ "$#" -ge 2 ] || usage; expected=$2; shift 2 ;;
    --audio-locale) [ "$#" -ge 2 ] || usage; audio_locale=$2; shift 2 ;;
    *) usage ;;
  esac
done

if [ "${ZEROSPACE_INSTALL_TEST_MODE:-}" = 1 ]; then
  [ -n "$root_arg" ] || root_arg=${ZEROSPACE_TEST_ROOT:-}
  [ -n "$root_arg" ] || usage
else
  [ -z "$root_arg" ] || usage
  root_arg=$HOME/Library/Application\ Support/ZeroSpace
  if env | /usr/bin/sed -n 's/^\(ZEROSPACE_TEST_[A-Z0-9_]*\)=.*/\1/p' | /usr/bin/grep . >/dev/null 2>&1; then
    echo "test_hook_forbidden" >&2
    exit 2
  fi
fi

case "$command_name" in
  install|reinstall)
    set --
    source_dir=${ZEROSPACE_RELEASE_SOURCE:-${ZEROSPACE_TEST_RELEASE_SOURCE:-}}
    [ -n "$source_dir" ] || { echo "ZEROSPACE_RELEASE_SOURCE is required" >&2; exit 2; }
    if [ "${ZEROSPACE_INSTALL_TEST_MODE:-}" = 1 ]; then
      exec /bin/sh "$SCRIPT_DIR/bootstrap.sh" --source "$source_dir" --root "$root_arg" ${expected:+--expected-manifest-sha256 "$expected"} ${audio_locale:+--audio-locale "$audio_locale"} "$@"
    fi
    exec /bin/sh "$SCRIPT_DIR/bootstrap.sh" --source "$source_dir" ${expected:+--expected-manifest-sha256 "$expected"} ${audio_locale:+--audio-locale "$audio_locale"} "$@"
    ;;
  status)
    exec "$root_arg/bin/zerospace" status
    ;;
  preflight)
    if [ "${ZEROSPACE_INSTALL_TEST_MODE:-}" = 1 ]; then
      exec "$root_arg/toolchain/python/bin/python3.13" -B -X pycache_prefix=/dev/null -I -s -E "$root_arg/app/zerospace_installer.pyz" preflight --phase "$phase" --root "$root_arg"
    fi
    exec "$root_arg/toolchain/python/bin/python3.13" -B -X pycache_prefix=/dev/null -I -s -E "$root_arg/app/zerospace_installer.pyz" preflight --phase "$phase"
    ;;
esac
