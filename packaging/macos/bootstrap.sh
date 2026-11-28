#!/bin/sh
set -eu
umask 077

BOOTSTRAP_VERSION=1.1.0
usage() {
  echo "usage: zerospace-bootstrap-1.1.0.sh --source ABSOLUTE --expected-manifest-sha256 HEX64 [--gui|--recover|--uninstall|--replace-host-and-update] [--repair-skills] [--audio-locale LOCALE] [--providers codex]" >&2
  exit 2
}

source_dir=
root=
repair_skills=
expected=
gui=
prepare_only=
replace_host=
input_snapshot=
human=
audio_locale=
providers=
recover=
uninstall=
while [ "$#" -gt 0 ]; do
  case "$1" in
    --source) [ "$#" -ge 2 ] || usage; source_dir=$2; shift 2 ;;
    --root) [ "$#" -ge 2 ] || usage; root=$2; shift 2 ;;
    --repair-skills) repair_skills=--repair-skills; shift ;;
    --expected-manifest-sha256) [ "$#" -ge 2 ] || usage; expected=$2; shift 2 ;;
    --gui) gui=1; shift ;;
    --prepare-native-only) prepare_only=1; shift ;;
    --replace-host-and-update) replace_host=--replace-host-and-update; shift ;;
    --manifest-snapshot) [ "$#" -ge 2 ] || usage; input_snapshot=$2; shift 2 ;;
    --human) human=--human; shift ;;
    --audio-locale) [ "$#" -ge 2 ] || usage; audio_locale=$2; shift 2 ;;
    --providers) [ "$#" -ge 2 ] || usage; providers=$2; shift 2 ;;
    --recover) recover=1; shift ;;
    --uninstall) uninstall=1; shift ;;
    *) usage ;;
  esac
done
[ -n "$source_dir" ] || usage
case "$source_dir" in /*) ;; *) usage ;; esac
case "$audio_locale" in
  *[!A-Za-z0-9_-]*) usage ;;
esac
[ ${#audio_locale} -le 128 ] || usage
case "$providers" in
  ''|codex) ;;
  claude|codex,claude|claude,codex) echo "Claude Code is no longer offered as an installer host. Claude models are available in the Codex picker." >&2; exit 2 ;;
  *) usage ;;
esac
[ -z "$gui" ] || [ -z "$replace_host$repair_skills" ] || usage
[ -z "$recover" ] || [ -z "$gui$replace_host$repair_skills$uninstall" ] || usage
[ -z "$uninstall" ] || [ -z "$gui$replace_host$repair_skills$recover" ] || usage

test_mode=${ZEROSPACE_INSTALL_TEST_MODE:-}
[ -z "$prepare_only" ] || [ "$test_mode" = 1 ] || usage
test_hooks=$(env | /usr/bin/sed -n 's/^\(ZEROSPACE_TEST_[A-Z0-9_]*\)=.*/\1/p')
if [ -n "$test_hooks" ]; then
  if [ "$test_mode" != 1 ]; then
    echo "test_hook_forbidden" >&2
    exit 2
  fi
  while IFS= read -r hook; do
    case "$hook" in
      ZEROSPACE_TEST_APP_SERVER_PROBE|ZEROSPACE_TEST_CURL|ZEROSPACE_TEST_FAULT_AT|ZEROSPACE_TEST_FFMPEG|ZEROSPACE_TEST_GUI_AUTO_CLICK|ZEROSPACE_TEST_KILL_AT|ZEROSPACE_TEST_LABEL_PREFIX|ZEROSPACE_TEST_LAUNCHCTL|ZEROSPACE_TEST_LAUNCH_AGENTS_DIR|ZEROSPACE_TEST_MODEL_SOURCE|ZEROSPACE_TEST_NO_AUTOMATION_SERVICE|ZEROSPACE_TEST_NODE|ZEROSPACE_TEST_NPM|ZEROSPACE_TEST_PYTHON|ZEROSPACE_TEST_RELAY_PROBE|ZEROSPACE_TEST_ROUTING_PROBE|ZEROSPACE_TEST_RELEASE_SOURCE|ZEROSPACE_TEST_ROOT|ZEROSPACE_TEST_SHASUM|ZEROSPACE_TEST_SOURCE_ROOT|ZEROSPACE_TEST_SW_VERS|ZEROSPACE_TEST_UNAME|ZEROSPACE_TEST_WORKSPACE|ZEROSPACE_TEST_CODEX_DESKTOP) ;;
      *) echo "test_hook_forbidden" >&2; exit 2 ;;
    esac
  done <<EOF
$test_hooks
EOF
fi
if [ -n "$root" ] && [ "$test_mode" != 1 ]; then usage; fi
if [ -z "$root" ]; then root=$HOME/Library/Application\ Support/ZeroSpace; fi
case "$root" in /*) ;; *) usage ;; esac

# Record failures that occur before the verified installer can write its result.
# The shell uses only macOS tools, even when the rejected asset is Python itself.
record_early_failure() {
  rc=$1
  [ "$rc" -ne 0 ] && [ "$operation" = update ] || return 0
  state_dir="$root/state/installer"
  path="$state_dir/last-update.json"
  [ -d "$root" ] && [ "$(cd "$root" && pwd -P)" = "$root" ] || return 0
  for dir in "$root" "$root/state" "$state_dir"; do
    [ ! -L "$dir" ] || return 0
    [ -d "$dir" ] || /bin/mkdir -m 700 "$dir" || return 0
    [ "$(/usr/bin/stat -f '%u:%Lp' "$dir")" = "$(/usr/bin/id -u):700" ] || return 0
  done
  [ ! -L "$path" ] || return 0
  if [ -e "$path" ]; then
    [ -f "$path" ] && [ "$(/usr/bin/stat -f '%u:%Lp' "$path")" = "$(/usr/bin/id -u):600" ] || return 0
    [ "$(/usr/bin/plutil -extract attempt raw -o - "$path" 2>/dev/null)" != "$ZEROSPACE_UPDATE_ATTEMPT" ] || return 0
  fi
  case "$rc" in
    10) reason=unsupported_platform ;; 11) reason=manifest_invalid ;; 12) reason=asset_missing ;;
    13) reason=asset_size_mismatch ;; 14) reason=hash_mismatch ;; 16) reason=archive_invalid ;;
    20) reason=python_invalid ;; *) reason=bootstrap_exit_$rc ;;
  esac
  temp=$(/usr/bin/mktemp "$state_dir/.last-update.XXXXXXXX") || return 0
  if /usr/bin/printf '{"attempt":"%s","transaction_id":"%s","result":"failed","code":"%s","reason":"%s","phase":"bootstrap","time":"%s"}\n' \
       "$ZEROSPACE_UPDATE_ATTEMPT" "$ZEROSPACE_UPDATE_ATTEMPT" "$reason" "$reason" "$(/bin/date -u +%FT%TZ)" > "$temp" &&
       /bin/mv -f "$temp" "$path"; then
    if [ "$test_mode" != 1 ]; then
      /usr/bin/osascript -e 'on run argv' -e 'display notification (item 1 of argv) with title "ZeroSpace"' -e 'end run' -- "ZeroSpace could not update: $reason." >/dev/null 2>&1 || :
    fi
  else
    /bin/rm -f "$temp"
  fi
}
operation=install
if { [ -f "$root/config/installed-release.json" ] || [ -f "$HOME/Applications/ZeroSpace.app/Contents/Info.plist" ]; } && [ -z "$prepare_only$recover$uninstall" ]; then
  operation=update
  case "${ZEROSPACE_UPDATE_ATTEMPT:-}" in
    ''|*[!a-zA-Z0-9-]*) ZEROSPACE_UPDATE_ATTEMPT="$(/bin/date -u +%Y%m%dT%H%M%SZ)-$$-$(/usr/bin/uuidgen)" ;;
  esac
  export ZEROSPACE_UPDATE_ATTEMPT
fi
trap 'saved_rc=$?; record_early_failure "$saved_rc"; exit "$saved_rc"' EXIT

[ -d "$source_dir" ] && [ ! -L "$source_dir" ] || { echo "asset_missing" >&2; exit 12; }
source_dir=$(CDPATH= cd -- "$source_dir" && pwd -P)
uname_bin=${ZEROSPACE_TEST_UNAME:-/usr/bin/uname}
sw_vers_bin=${ZEROSPACE_TEST_SW_VERS:-/usr/bin/sw_vers}
arch=$("$uname_bin" -m 2>/dev/null || true)
version=$("$sw_vers_bin" -productVersion 2>/dev/null || true)
major=$(printf '%s' "$version" | /usr/bin/awk -F. '{print $1}')
[ "$arch" = arm64 ] && [ "${major:-0}" -ge 14 ] || { echo "unsupported_platform" >&2; exit 10; }

manifest=$source_dir/manifest.json
[ -z "$input_snapshot" ] || manifest=$input_snapshot
[ -f "$manifest" ] && [ ! -L "$manifest" ] || { echo "asset_missing" >&2; exit 12; }
[ "$(/usr/bin/stat -f %z "$manifest")" -le 1048576 ] || { echo "manifest_invalid" >&2; exit 11; }

# A source directory is not a trust decision. Reuse only an earlier native
# receipt's authorization for this exact source; otherwise require the explicit pin.
if [ -z "$expected" ]; then
  receipt=$root/config/native-app.json
  if [ -f "$receipt" ] && [ ! -L "$receipt" ] &&
     [ "$(/usr/bin/stat -f %Lp "$receipt")" = 600 ] &&
     [ "$(/usr/bin/stat -f %u "$receipt")" = "$(/usr/bin/id -u)" ] &&
     [ "$(/usr/bin/plutil -extract source_directory raw -o - "$receipt" 2>/dev/null || true)" = "$source_dir" ]; then
    expected=$(/usr/bin/plutil -extract expected_manifest_sha256 raw -o - "$receipt" 2>/dev/null || true)
  fi
fi
[ "${#expected}" = 64 ] || { echo RELEASE_TRUST_REQUIRED >&2; exit 11; }
case "$expected" in *[!0-9a-f]*) echo RELEASE_TRUST_REQUIRED >&2; exit 11;; esac
root_parent=$(/usr/bin/dirname "$root")
/bin/mkdir -p "$root_parent"
entry_dir=$(CDPATH= cd -- "$(/usr/bin/dirname "$0")" && pwd -P)
entry_name=$(/usr/bin/basename "$entry_dir")
executor=
retain_handoff=
case "$entry_name" in
  .ZeroSpace.executor.handoff.*)
    if [ "$(/usr/bin/dirname "$entry_dir")" = "$root_parent" ] &&
       [ "$(/usr/bin/stat -f %Lp "$entry_dir")" = 700 ] &&
       [ "$(/usr/bin/stat -f %u "$entry_dir")" = "$(/usr/bin/id -u)" ] &&
       [ "$(/usr/bin/basename "$0")" = zerospace-bootstrap.sh ] &&
       [ "$input_snapshot" = "$entry_dir/authorized-manifest.json" ]; then
      count=0
      for item in "$entry_dir"/* "$entry_dir"/.[!.]* "$entry_dir"/..?*; do
        [ -e "$item" ] || [ -L "$item" ] || continue
        case "$(/usr/bin/basename "$item")" in authorized-manifest.json|zerospace-bootstrap.sh) ;; *) echo executor_invalid >&2; exit 11;; esac
        [ -f "$item" ] && [ ! -L "$item" ] &&
          [ "$(/usr/bin/stat -f %Lp "$item")" = 600 ] &&
          [ "$(/usr/bin/stat -f %u "$item")" = "$(/usr/bin/id -u)" ] || { echo executor_invalid >&2; exit 11; }
        count=$((count+1))
      done
      [ "$count" = 2 ] || { echo executor_invalid >&2; exit 11; }
      executor=$entry_dir
      retain_handoff=1
    else echo executor_invalid >&2; exit 11; fi ;;
esac
[ -n "$executor" ] || executor=$(/usr/bin/mktemp -d "$root_parent/.ZeroSpace.executor.bootstrap.XXXXXX")
/bin/chmod 700 "$executor"
seed_dir=
validation_dir=
seed_pid=
keep_executor=
signal_code=
cleanup_executor() {
  [ -z "$seed_pid$keep_executor" ] || return 0
  if [ -n "$retain_handoff" ]; then
    # The original controller may still be draining inherited output pipes.
    # Retain the two authenticated inputs it needs for a future diagnostic;
    # remove only the bootstrap's generated artifacts, never unrelated names.
    for generated in manifest.json zerospace_installer.pyz bootstrap.checked.sh python-seed.tar.gz python; do
      /bin/rm -rf "$executor/$generated"
    done
    [ -z "$validation_dir" ] || /bin/rm -rf "$validation_dir"
  else
    /bin/rm -rf "$executor" "${validation_dir:-}"
  fi
}
interrupted() {
  keep_executor=1
  signal_code=$2
  printf '%s\n' "signal=$1" "seed_pid=${seed_pid:-unassigned}" > "$executor/bootstrap-interrupted.txt"
  /bin/chmod 600 "$executor/bootstrap-interrupted.txt"
  echo bootstrap_interrupted >&2
}
trap 'saved_rc=$?; record_early_failure "$saved_rc"; cleanup_executor; exit "$saved_rc"' EXIT
trap 'interrupted HUP 129' HUP
trap 'interrupted INT 130' INT
trap 'interrupted TERM 143' TERM
snapshot=$executor/manifest.json
/bin/dd if="$manifest" of="$snapshot" bs=1024 count=1025 2>/dev/null
/bin/chmod 600 "$snapshot"
[ "$(/usr/bin/stat -f %z "$snapshot")" -le 1048576 ] &&
[ "$(/usr/bin/shasum -a 256 "$snapshot" | /usr/bin/awk '{print $1}')" = "$expected" ] || { echo manifest_hash_mismatch >&2; exit 14; }
manifest=$snapshot
manifest_field() {
  /usr/bin/plutil -extract "$1" raw -o - "$manifest" 2>/dev/null || { echo manifest_invalid >&2; exit 11; }
}
[ "$(manifest_field schema_version)" = 1 ] || { echo manifest_invalid >&2; exit 11; }

# These are the copied bytes that will execute, not the original release paths.
copy_asset() {
  asset_id=$1; destination=$2; maximum=$3
  index=0; found=0
  while id=$(/usr/bin/plutil -extract "assets.$index.id" raw -o - "$manifest" 2>/dev/null); do
    if [ "$id" = "$asset_id" ]; then
      [ "$found" = 0 ] || { echo manifest_invalid >&2; exit 11; }; found=1
      kind=$(manifest_field "assets.$index.source.kind")
      path=$(manifest_field "assets.$index.source.path")
      size=$(manifest_field "assets.$index.size")
      digest=$(manifest_field "assets.$index.sha256")
      [ "$kind" = release-relative ] || { echo manifest_invalid >&2; exit 11; }
      case "$path" in ""|/*|*..*|*\\*) echo manifest_invalid >&2; exit 11;; esac
      case "$size" in ""|*[!0-9]*) echo manifest_invalid >&2; exit 11;; esac
      [ "$size" -gt 0 ] && [ "$size" -le "$maximum" ] || { echo manifest_invalid >&2; exit 11; }
      [ "${#digest}" = 64 ] || exit 11
      case "$digest" in *[!0-9a-f]*) exit 11;; esac
      [ -f "$source_dir/$path" ] && [ ! -L "$source_dir/$path" ] || { echo asset_missing >&2; exit 12; }
      /bin/dd if="$source_dir/$path" of="$destination" bs=65536 count=$(( (size + 65535) / 65536 )) 2>/dev/null
      /bin/chmod 600 "$destination"
      [ "$(/usr/bin/stat -f %z "$destination")" = "$size" ] || { echo asset_size_mismatch >&2; exit 13; }
      [ "$(/usr/bin/shasum -a 256 "$destination" | /usr/bin/awk '{print $1}')" = "$digest" ] || { echo asset_hash_mismatch >&2; exit 14; }
    fi
    index=$((index + 1))
  done
  [ "$found" = 1 ] || { echo asset_missing >&2; exit 12; }
}
installer_id=$(manifest_field installer.asset)
bootstrap_id=$(manifest_field bootstrap.asset)
copy_asset "$installer_id" "$executor/zerospace_installer.pyz" 16777216
copy_asset "$bootstrap_id" "$executor/bootstrap.checked.sh" 524288
installer=$executor/zerospace_installer.pyz

# The production seed fields are read with the macOS-bundled plutil. Test
# fixtures may provide an already verified private Python path, but only under
# the explicit test contract.
if [ "$test_mode" = 1 ] && [ -n "${ZEROSPACE_TEST_PYTHON:-}" ]; then
  python=$ZEROSPACE_TEST_PYTHON
  seed_dir=
else
  python_id=$(/usr/bin/plutil -extract python.asset raw -o - "$manifest" 2>/dev/null || true)
  installer_id=$(/usr/bin/plutil -extract installer.asset raw -o - "$manifest" 2>/dev/null || true)
  [ -n "$python_id" ] && [ -n "$installer_id" ] || { echo "manifest_invalid" >&2; exit 11; }
  python_path=
  python_size=
  python_sha=
  installer_path=
  installer_size=
  installer_sha=
  index=0
  while id=$(/usr/bin/plutil -extract "assets.$index.id" raw -o - "$manifest" 2>/dev/null); do
    kind=$(/usr/bin/plutil -extract "assets.$index.source.kind" raw -o - "$manifest" 2>/dev/null || true)
    path=$(/usr/bin/plutil -extract "assets.$index.source.path" raw -o - "$manifest" 2>/dev/null || true)
    size=$(/usr/bin/plutil -extract "assets.$index.size" raw -o - "$manifest" 2>/dev/null || true)
    sha=$(/usr/bin/plutil -extract "assets.$index.sha256" raw -o - "$manifest" 2>/dev/null || true)
    if [ "$id" = "$python_id" ]; then python_path=$path; python_size=$size; python_sha=$sha; [ "$kind" = release-relative ] || exit 11; fi
    if [ "$id" = "$installer_id" ]; then installer_path=$path; installer_size=$size; installer_sha=$sha; [ "$kind" = release-relative ] || exit 11; fi
    index=$((index + 1))
  done
  for path in "$python_path" "$installer_path"; do
    case "$path" in ""|/*|*..*|*\\*) echo "manifest_invalid" >&2; exit 11;; esac
  done
  for size in "$python_size" "$installer_size"; do case "$size" in ""|*[!0-9]*) echo "manifest_invalid" >&2; exit 11;; esac; done
  [ "$python_size" -le 67108864 ] && [ "$installer_size" -le 16777216 ] || { echo "manifest_invalid" >&2; exit 11; }
  python_archive=$executor/python-seed.tar.gz
  copy_asset "$python_id" "$python_archive" 67108864
  validation_dir=$(/usr/bin/mktemp -d "${TMPDIR:-/tmp}/zerospace-bootstrap-validate.XXXXXX")
  /bin/chmod 700 "$validation_dir"
  names_file=$validation_dir/names
  verbose_file=$validation_dir/verbose
  if ! LC_ALL=C /usr/bin/tar -tf "$python_archive" > "$names_file" ||
     ! LC_ALL=C /usr/bin/tar -tvf "$python_archive" > "$verbose_file"; then
    echo "archive_invalid" >&2; exit 16
  fi
  if ! /usr/bin/awk '
    function bad_control(value) { return value ~ /[[:cntrl:]]/ }
    BEGIN { ok=1; count=0 }
    {
      raw=$0
      if (raw == "" || raw ~ /^[\/]/ || raw ~ /\/\// || raw ~ /\\/ || raw ~ /[[:space:]]/ || bad_control(raw)) ok=0
      normalized=raw
      if (normalized ~ /\/$/) sub(/\/$/, "", normalized)
      if (normalized == "" || (normalized != "python" && normalized !~ /^python\//)) ok=0
      parts=split(normalized, component, "/")
      for (i=1; i<=parts; i++) if (component[i] == "" || component[i] == "." || component[i] == "..") ok=0
      folded=tolower(normalized)
      if (seen[normalized]++ || folded_seen[folded]++) ok=0
      names[++count]=normalized
      if (count > 50000 || length(normalized) > 1024) ok=0
      for (i=1; i<=parts; i++) if (length(component[i]) > 255) ok=0
    }
    END { exit(ok && count > 0 ? 0 : 1) }
  ' "$names_file"; then echo "archive_invalid" >&2; exit 16; fi
  if ! /usr/bin/awk '
    function canonical(path, base, n, p, out, i) {
      if (path ~ /^\// || path ~ /\\/ || path ~ /[[:space:]]/ || path ~ /[[:cntrl:]]/) return ""
      n=split(base "/" path, p, "/"); out=""
      for (i=1; i<=n; i++) {
        if (p[i] == "" || p[i] == ".") continue
        if (p[i] == "..") {
          if (out == "" || out == "python") return ""
          sub(/\/[^\/]+$/, "", out)
        } else out=(out == "" ? p[i] : out "/" p[i])
        if (i < n && out in all_links) return ""
      }
      return (out == "python" || out ~ /^python\//) ? out : ""
    }
    function parent(path, value) { value=path; sub(/\/[^\/]+$/, "", value); return value }
    function resolves(path, seen_path, pieces, n, i, prefix, suffix, next_path, hops) {
      delete seen_path
      for (hops=0; hops<=50000; hops++) {
        if (seen_path[path]++) return ""
        n=split(path, pieces, "/"); prefix=""
        for (i=1; i<=n; i++) {
          prefix=(prefix == "" ? pieces[i] : prefix "/" pieces[i])
          if (prefix in links) {
            suffix=""
            for (j=i+1; j<=n; j++) suffix=suffix "/" pieces[j]
            next_path=links[prefix] suffix
            path=next_path
            break
          }
        }
        if (i > n) return path
      }
      return ""
    }
    BEGIN { ok=1; expanded=0; count=0 }
    {
      type=substr($1,1,1); name=$9
      if (type != "-" && type != "d" && type != "l") ok=0
      if (type == "-" || type == "d") {
        if (NF != 9 || $5 !~ /^[0-9]+$/) ok=0
      } else {
        if (NF != 11 || $10 != "->" || $5 !~ /^[0-9]+$/) ok=0
        target=$11
        all_links[name]=target
        resolved=canonical(target, parent(name))
        if (resolved == "") ok=0
        links[name]=resolved
      }
      expanded += ($5 ~ /^[0-9]+$/ ? $5 : 0)
      listed[name]=1; count++
      if (expanded > 536870912 || count > 50000) ok=0
    }
    END {
      for (name in all_links) {
        resolved=canonical(all_links[name], parent(name))
        if (resolved == "") ok=0
        links[name]=resolved
      }
      for (name in listed) {
        check=name
        if (substr(check,length(check),1)=="/") check=substr(check,1,length(check)-1)
        if (resolves(check) == "") ok=0
      }
      exit(ok && count > 0 ? 0 : 1)
    }
  ' "$verbose_file"; then echo "archive_invalid" >&2; exit 16; fi
  seed_dir=$executor/python
  /bin/mkdir "$seed_dir"
  /bin/chmod 700 "$seed_dir"
  /usr/bin/tar -xf "$python_archive" -C "$seed_dir" --strip-components 1 --no-same-owner --no-same-permissions
  if /usr/bin/find -x "$seed_dir" ! \( -type d -o -type f -o -type l \) -print | /usr/bin/grep . >/dev/null 2>&1; then
    echo "archive_invalid" >&2; exit 16
  fi
  if /usr/bin/find -x "$seed_dir" \( -perm -4000 -o -perm -2000 -o -perm -1000 \) -print | /usr/bin/grep . >/dev/null 2>&1; then
    echo "archive_invalid" >&2; exit 16
  fi
  python=$seed_dir/bin/python3.13
  [ -x "$python" ] || { echo "python_invalid" >&2; exit 20; }
  [ "$("$python" -B -I -s -E --version 2>&1)" = "Python 3.13.15" ] || { echo "python_invalid" >&2; exit 20; }
fi
[ -f "$python" ] && [ -x "$python" ] || { echo "python_invalid" >&2; exit 20; }

[ -f "$installer" ] || { echo "asset_missing" >&2; exit 12; }

# The authenticated external installer owns both the work and its transient UI.
# The stable permission host is provisioned by the ordinary install operation.
[ -z "$prepare_only" ] || operation=prepare-native
[ -z "$recover" ] || operation=recover
[ -z "$uninstall" ] || operation=uninstall
set +e
set --
[ -z "$providers" ] || set -- --providers "$providers"
if [ "$test_mode" = 1 ]; then
  if [ -n "$gui" ]; then
    ZEROSPACE_INSTALL_GUI=1 "$python" -B -I -s -E "$installer" "$operation" --source "$source_dir" --root "$root" --expected-manifest-sha256 "$expected" --manifest-snapshot "$snapshot" ${repair_skills:+"$repair_skills"} ${replace_host:+"$replace_host"} ${human:+"$human"} ${audio_locale:+--audio-locale "$audio_locale"} "$@" &
  else
    "$python" -B -I -s -E "$installer" "$operation" --source "$source_dir" --root "$root" --expected-manifest-sha256 "$expected" --manifest-snapshot "$snapshot" ${repair_skills:+"$repair_skills"} ${replace_host:+"$replace_host"} ${human:+"$human"} ${audio_locale:+--audio-locale "$audio_locale"} "$@" &
  fi
else
  if [ -n "$gui" ]; then
    ZEROSPACE_INSTALL_GUI=1 "$python" -B -I -s -E "$installer" "$operation" --source "$source_dir" --expected-manifest-sha256 "$expected" --manifest-snapshot "$snapshot" ${repair_skills:+"$repair_skills"} ${replace_host:+"$replace_host"} ${human:+"$human"} ${audio_locale:+--audio-locale "$audio_locale"} "$@" &
  else
    "$python" -B -I -s -E "$installer" "$operation" --source "$source_dir" --expected-manifest-sha256 "$expected" --manifest-snapshot "$snapshot" ${repair_skills:+"$repair_skills"} ${replace_host:+"$replace_host"} ${human:+"$human"} ${audio_locale:+--audio-locale "$audio_locale"} "$@" &
  fi
fi
seed_pid=$!
while :; do
  wait "$seed_pid"; code=$?
  # A signal can interrupt wait while our own seed is still running. Keep
  # waiting; never signal an unrelated process or remove executable files.
  if kill -0 "$seed_pid" 2>/dev/null; then /bin/sleep 0.05; continue; fi
  break
done
seed_pid=
[ -z "$signal_code" ] || code=$signal_code
set -e
exit "$code"
