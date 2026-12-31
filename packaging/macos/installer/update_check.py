"""One informational descriptor query; never acquisition or install authority."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import time

from .errors import InstallerError
from .metadata import atomic_write_json, canonical_json

MAX_DOCUMENT = 65536
PUBLIC_DESCRIPTOR = "https://raw.githubusercontent.com/alohapeople/zerospace.dot/main/downloads/version.json"
MAX_NOTES = 8192
TIMEOUT = 15
SUCCESS_WAIT = 86400
FAILURE_WAIT = 3600
MANUAL_WAIT = 60
DESCRIPTOR_FIELDS = {"schema_version", "release_id", "version", "source_commit", "manifest_sha256", "notes"}
STATE_FIELDS = {"schema_version", "source_ref", "last_attempt", "last_success", "next_due", "last_status", "available"}
RELEASE_RE = re.compile(r"zerospace-([0-9A-Za-z.+-]+)-darwin-arm64\.([0-9]+)\+([0-9a-f]{12})")
STABLE_RE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
STATUSES = {"not_checked", "UP_TO_DATE", "UPDATE_AVAILABLE", "CURRENT_NEWER", "CHECK_CONFLICT",
            "CHECK_UNSUPPORTED", "CHECK_UNAVAILABLE", "CHECK_NOT_CONFIGURED"}


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_field")
        result[key] = value
    return result


def descriptor(value):
    """Validate the closed document without giving its advertised hash authority."""
    if not isinstance(value, dict) or set(value) != DESCRIPTOR_FIELDS or type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise ValueError("descriptor_shape")
    if any(not isinstance(value[k], str) for k in DESCRIPTOR_FIELDS - {"schema_version"}):
        raise ValueError("descriptor_text")
    release = RELEASE_RE.fullmatch(value["release_id"])
    if (release is None or release[1] != value["version"]
            or not re.fullmatch(r"[0-9a-f]{40}", value["source_commit"])
            or release[3] != value["source_commit"][:12]
            or not re.fullmatch(r"[0-9a-f]{64}", value["manifest_sha256"])
            or len(value["notes"].encode("utf-8")) > MAX_NOTES
            or any(ord(c) < 32 and c not in "\n\r\t" for c in value["notes"])
            or len(json.dumps(value, ensure_ascii=False).encode()) > MAX_DOCUMENT):
        raise ValueError("descriptor_invalid")
    return value


def compare(current, announced):
    descriptor(announced)
    release = RELEASE_RE.fullmatch(current["release_id"])
    stable = STABLE_RE.fullmatch(current["version"])
    other = STABLE_RE.fullmatch(announced["version"])
    if (release is None or release[1] != current["version"] or stable is None or other is None):
        return "CHECK_UNSUPPORTED"
    if current["release_id"] == announced["release_id"]:
        if "source_commit" in current and current["source_commit"] != announced["source_commit"]:
            return "CHECK_CONFLICT"
        return "UP_TO_DATE" if current["manifest_sha256"] == announced["manifest_sha256"] else "CHECK_CONFLICT"
    before = (*map(int, stable.groups()), int(release[2]))
    after = (*map(int, other.groups()), int(RELEASE_RE.fullmatch(announced["release_id"])[2]))
    return "UPDATE_AVAILABLE" if after > before else "CURRENT_NEWER" if after < before else "CHECK_CONFLICT"


def validate_state(value):
    if (not isinstance(value, dict) or set(value) != STATE_FIELDS
            or type(value["schema_version"]) is not int or value["schema_version"] != 1
            or not isinstance(value["last_status"], str) or value["last_status"] not in STATUSES):
        raise ValueError("check_state_invalid")
    source = value["source_ref"]
    if source is not None and (not isinstance(source, str) or not Path(source).is_absolute() or any(ord(c) < 32 or ord(c) == 127 for c in source)):
        raise ValueError("check_source_invalid")
    for field in ("last_attempt", "last_success", "next_due"):
        number = value[field]
        if number is not None and (type(number) not in (int, float) or not math.isfinite(number) or number < 0):
            raise ValueError("check_time_invalid")
    if value["available"] is not None:
        descriptor(value["available"])
    return value


def read_state(root):
    from .app_host import lifetime_module
    path = root / "state/native-app/update_check.json"
    if not path.exists() and not path.is_symlink():
        return {"schema_version": 1, "source_ref": None, "last_attempt": None, "last_success": None,
                "next_due": None, "last_status": "not_checked", "available": None}
    return validate_state(lifetime_module()._private_json(path, limit=MAX_DOCUMENT))


def read_descriptor(source, *, timeout, max_bytes):
    """Pilot transport: one explicitly selected local regular file, no network."""
    del timeout
    path = Path(source)
    if not path.is_absolute() or any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError("descriptor_path_invalid")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            raise ValueError("descriptor_limit")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            return stream.read(max_bytes + 1)
    finally:
        os.close(fd)


@contextmanager
def _deadline(seconds=None, *, error=None):
    # GUI's existing child runs on its main thread. Bound the whole query,
    # including a stalled local read, without a thread, service, or retry.
    previous = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.getitimer(signal.ITIMER_REAL)
    began = time.monotonic()
    def expired(*_):
        raise error if error is not None else TimeoutError("descriptor_timeout")
    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, TIMEOUT if seconds is None else seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        if previous_timer[0]:
            signal.setitimer(signal.ITIMER_REAL, max(.001, previous_timer[0] - (time.monotonic() - began)), previous_timer[1])


def _package_checksums(assets):
    """Reproduce the builder's SHA256SUMS, once per physical release file."""
    inventory = {}
    for row in assets:
        if row["source"]["kind"] != "release-relative" or row["id"] == "sha256sums":
            continue
        path = Path(row["source"]["path"])
        if inventory.setdefault(path, row["sha256"]) != row["sha256"]:
            raise ValueError("inconsistent_asset")
    raw = "".join(f"{digest}  {path}\n" for path, digest in sorted(inventory.items())).encode()
    return len(raw), hashlib.sha256(raw).hexdigest()


def _public_counterpart(root, current, announced):
    """Prove the pinned verifier (or legacy host pair) accounts for the entire difference.

    Only the fixed public channel may use this diagnostic. Never use the
    computed digest as a pin or infer equivalence from a shared release ID.
    """
    from . import app_host as host

    if (current["release_id"] != announced["release_id"]
            or current.get("source_commit") != announced["source_commit"]):
        return False
    try:
        receipt = host.validate_native_receipt(root, full=True)
        separate = any(row["id"] == "license-runtime" for row in current["release_assets"])
        if (receipt["host_tree_sha256"] != (host.MINIMAL_HOST_TREE if separate else host.TRIAL_HOST_TREE)
                or receipt["host_source_sha256"] != (host.MINIMAL_HOST_SOURCE if separate else host.TRIAL_HOST_SOURCE)
                or receipt["host_version"] != host.MINIMAL_HOST_VERSION
                or current["source"] != {"transport": "local-directory", "base": receipt["source_directory"]}):
            return False
        host.verify_host_product_pair(root, receipt, metadata=current)
        manifest, raw = host.authenticated_manifest(Path(receipt["source_directory"]), current["manifest_sha256"])
        if (manifest.release_id != current["release_id"] or manifest.raw["source_commit"] != current["source_commit"]
                or canonical_json(manifest.raw) != raw):
            return False
        installed = {row["id"]: row for row in current["release_assets"]}
        assets = {row["id"]: row.copy() for row in manifest.raw["assets"]}
        if any(row["required"] and key not in installed for key, row in assets.items()):
            return False
        for key, entry in installed.items():
            row = assets[key]
            if (entry["source_kind"] != row["source"]["kind"]
                    or any(entry[field] != row[field] for field in ("version", "size", "sha256"))):
                return False
        sums = assets["sha256sums"]
        if (sums["size"], sums["sha256"]) != _package_checksums(assets.values()):
            return False
        if separate:
            from . import license_runtime as tool
            row = assets["license-runtime"]
            if (row["source"] != {"kind": "release-relative", "path": tool.NAME}
                    or (row["sha256"], row["size"]) != tool.TRIAL):
                return False
            row["sha256"], row["size"] = tool.PRODUCTION
        else:
            # R291 and earlier had separate permission hosts.
            for key, private_hash, private_size, public_hash, public_size in (
                ("native-host-bundle", host.TRIAL_HOST_ARCHIVE, 239783, host.R291_HOST_ARCHIVE, 237217),
                ("native-host-source", host.TRIAL_HOST_SOURCE, 174711, host.R291_HOST_SOURCE, 174617),
            ):
                row = assets[key]
                if (row["source"] != {"kind": "release-relative", "path": f"zerospace-{key}.tar.gz"}
                        or (row["sha256"], row["size"]) != (private_hash, private_size)):
                    return False
                row.update(sha256=public_hash, size=public_size)
        sums["size"], sums["sha256"] = _package_checksums(assets.values())
        public = {**manifest.raw, "assets": list(assets.values())}
        return hashlib.sha256(canonical_json(public)).hexdigest() == announced["manifest_sha256"]
    except (InstallerError, OSError, ValueError, TypeError, KeyError):
        return False  # Missing or contradictory evidence preserves CHECK_CONFLICT.


def inspect_source(root):
    from .metadata import read_metadata
    try:
        current = read_metadata(root)
        raw = subprocess.run(
            ["/usr/bin/curl", "-q", "--fail", "--silent", "--proto", "=https",
             "--max-time", str(TIMEOUT), "--max-filesize", str(MAX_DOCUMENT), PUBLIC_DESCRIPTOR],
            capture_output=True, check=True, timeout=TIMEOUT + 1,
        ).stdout
        if len(raw) > MAX_DOCUMENT:
            raise ValueError("descriptor_limit")
        announced = descriptor(json.loads(raw.decode("utf-8"), object_pairs_hook=_object))
        status = compare({"version": current["zerospace_version"], **current}, announced)
        if status == "CHECK_CONFLICT" and _public_counterpart(root, current, announced):
            return {"status": "SAME_RELEASE_DIFFERENT_VARIANT", "release": announced["release_id"],
                    "message": "same release with different variants (private installation, public channel)",
                    "source": PUBLIC_DESCRIPTOR, "informational_only": True,
                    "installed_variant": "private", "announced_variant": "public",
                    "installed_manifest_sha256": current["manifest_sha256"],
                    "announced_manifest_sha256": announced["manifest_sha256"]}
        message = {"UP_TO_DATE": "up to date", "UPDATE_AVAILABLE": "update available: " + announced["release_id"],
                   "CURRENT_NEWER": "installed version is newer"}.get(status, status)
        return {"status": status, "message": message, "release": announced["release_id"], "source": PUBLIC_DESCRIPTOR}
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return {"status": "CHECK_UNAVAILABLE", "message": "update source unavailable", "source": PUBLIC_DESCRIPTOR}


def check(root, request, current, *, transport=read_descriptor, clock=time.time):
    """Only the verified GUI route calls this action; inspection only reads state."""
    if (not isinstance(request, dict) or set(request) != {"manual", "source_ref", "clock_retry"}
            or type(request["manual"]) is not bool or type(request["clock_retry"]) is not bool):
        raise ValueError("check_request_invalid")
    selected = request["source_ref"]
    if selected is not None and (not isinstance(selected, str) or not Path(selected).is_absolute() or any(ord(c) < 32 or ord(c) == 127 for c in selected)):
        raise ValueError("check_source_invalid")
    now = clock()
    if type(now) not in (float, int) or not math.isfinite(now) or now < 0:
        raise ValueError("check_clock_invalid")
    directory = root / "state/native-app"
    if any(p.is_symlink() for p in (directory, *directory.parents)):
        raise ValueError("check_directory_invalid")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("check_directory_invalid")
    # Stable sibling inode: replacing the JSON atomically never replaces its lock.
    lock = directory / "update_check.lock"
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError("check_lock_invalid")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "CHECK_UNAVAILABLE", "reason": "check_in_flight", "performed": False,
                    "retry_after": MANUAL_WAIT if request["manual"] else FAILURE_WAIT}
        try:
            state = read_state(root)
        except Exception:
            return {"status": "CHECK_UNAVAILABLE", "reason": "check_state_invalid", "performed": False, "retry_after": FAILURE_WAIT}
        attempt = state["last_attempt"]
        if attempt is not None and now < attempt and not request["clock_retry"]:
            return {"status": "CHECK_UNAVAILABLE", "reason": "clock_backward", "performed": False,
                    "retry_after": MANUAL_WAIT if request["manual"] else FAILURE_WAIT}
        due = (attempt + MANUAL_WAIT if request["manual"] and attempt is not None else state["next_due"])
        if due is not None and now < due and not (request["clock_retry"] and attempt is not None and now < attempt):
            return {"status": "COOLDOWN", "performed": False, "retry_after": due - now, "last_status": state["last_status"]}
        source = selected if selected is not None else state["source_ref"]
        if source is None:
            return {"status": "CHECK_NOT_CONFIGURED", "performed": False, "retry_after": FAILURE_WAIT}
        state.update(source_ref=source, last_attempt=now, next_due=now + FAILURE_WAIT, last_status="CHECK_UNAVAILABLE")
        path = directory / "update_check.json"
        atomic_write_json(path, state)  # Persist the attempt before any transport.
        result = "CHECK_UNAVAILABLE"
        available = None
        reason = None
        try:
            with _deadline():
                began = time.monotonic()
                raw = transport(source, timeout=TIMEOUT, max_bytes=MAX_DOCUMENT)
                if not isinstance(raw, bytes) or len(raw) > MAX_DOCUMENT or time.monotonic() - began >= TIMEOUT:
                    raise ValueError("descriptor_limit_or_timeout")
                announced = descriptor(json.loads(raw.decode("utf-8"), object_pairs_hook=_object))
                result = compare(current, announced)
                if result == "UPDATE_AVAILABLE":
                    available = announced
        except (OSError, ValueError, TypeError, KeyError, TimeoutError, UnicodeError):
            reason = "descriptor_unavailable"
        success = result != "CHECK_UNAVAILABLE"
        if success:
            state["last_success"] = now
            state["available"] = available
        state.update(last_status=result, next_due=now + (SUCCESS_WAIT if success else FAILURE_WAIT))
        atomic_write_json(path, state)
        return {"status": result, "performed": True, "retry_after": state["next_due"] - now,
                "last_attempt": now, "last_success": state["last_success"], "available": state["available"],
                "reason": reason, "informational_only": True}
    finally:
        os.close(fd)
