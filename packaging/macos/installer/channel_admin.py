from __future__ import annotations

from contextlib import contextmanager
import copy
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import time
import tomllib
from typing import Any, Callable, Iterator

from .errors import InstallerError, diagnostic_milliseconds, fail
from . import skills
from .preflight import legacy_delivery_gate, legacy_parked_summary
from .transaction import TransactionLock, pending_journals


PAIRING_TTL_SECONDS = 180
PAIR_START_TIMEOUT_SECONDS = 30
PAIR_START_CLEANUP_SECONDS = 5
PAIR_CLEANUP_TIMEOUT_SECONDS = 15
PAIR_POLL_SECONDS = 0.25
ACTIVE_SESSION_STATES = {"starting", "qr_ready", "restarting", "syncing_history", "PAIRED_CLEANUP", "CLEANUP"}
TERMINAL_SESSION_STATES = {"paired", "expired", "cancelled", "error", "cleanup_failed"}
SESSION_STATES = ACTIVE_SESSION_STATES | TERMINAL_SESSION_STATES
HISTORY_SESSION_FIELDS = {"history_state", "history_batches", "history_chats", "history_messages"}
SESSION_FIELDS = {
    "schema_version", "session_id", "state", "pid", "started_at", "expires_at", "qr_hash", "qr_path",
    "phone", "account_id", "verified_self_lid", "error_code", "auth_registered",
} | HISTORY_SESSION_FIELDS
PHONE_JID = re.compile(r"^(\d+)(?::\d+)?@s\.whatsapp\.net$")
LID_JID = re.compile(r"^\d+(?::\d+)?@lid$")
SESSION_ID = re.compile(r"^[a-f0-9]{32}$")
WHATSAPP_CONFIG_VALUES = {
    "enabled", "account_id", "conversation_id", "recipient_id", "verified_self_lid",
    "allowed_origins", "allowed_destinations",
}
WHATSAPP_NODE_LABEL = "com.alohapeople.zerospace.whatsapp-baileys"
WHATSAPP_BRIDGE_LABEL = "com.alohapeople.zerospace.whatsapp-bridge"


def _err(code: str, *, phase: str, detail: str = "", component: str = "whatsapp",
         diagnostic: dict | None = None) -> None:
    fail(code, component=component, phase=phase, detail=detail, diagnostic=diagnostic)


def _runtime_root(root: Path) -> Path:
    return root / "state" / "whatsapp"


def _session_expiry_wall(session: dict[str, Any]) -> float | None:
    try:
        return datetime.fromisoformat(str(session.get("expires_at")).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _relay_status(root: Path) -> dict[str, Any]:
    """Relay availability recorded by the channel services (relay-health.json); read only."""
    value: dict[str, Any] = {}
    try:
        document = tomllib.loads((root / "config" / "messaging.toml").read_text(encoding="utf-8"))
        shared = document.get("messaging", {}).get("shared_runtime_root")
        loaded = json.loads((Path(shared) / "relay-health.json").read_text(encoding="utf-8"))
        value = loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError, TypeError):
        pass
    up = value.get("available")
    return {"relay_available": up if isinstance(up, bool) else None,
            "relay_unavailable_since": value.get("since") if up is False else None,
            "relay_reason": value.get("reason"), "relay_checked_at": value.get("checked_at")}


def _pairing_dir(runtime_root: Path) -> Path:
    return runtime_root / "pairing"


def _session_path(runtime_root: Path) -> Path:
    return _pairing_dir(runtime_root) / "session.json"


def _cancel_path(runtime_root: Path) -> Path:
    return _pairing_dir(runtime_root) / "cancel"


def _assert_no_symlink_path(path: Path) -> None:
    current = path.absolute()
    while True:
        try:
            if stat.S_ISLNK(current.lstat().st_mode):
                _err("path_invalid", phase="path")
        except FileNotFoundError:
            pass
        parent = current.parent
        if parent == current:
            return
        current = parent


def _private_directory(path: Path, *, create: bool = False) -> None:
    _assert_no_symlink_path(path)
    if create and not path.exists():
        try:
            path.mkdir(mode=0o700, parents=True)
        except FileExistsError:
            # Another serialized caller may have created the same private directory.
            pass
        _fsync_dir(path.parent)
    try:
        info = path.lstat()
    except OSError:
        _err("path_invalid", phase="path")
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        _err("permissions_invalid", component="pairing", phase="permissions")


def _private_file(path: Path, *, mode: int = 0o600) -> os.stat_result:
    _assert_no_symlink_path(path)
    try:
        info = path.lstat()
    except OSError:
        _err("path_invalid", phase="path")
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != mode:
        _err("permissions_invalid", component=path.name, phase="permissions")
    return info


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _json_no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _read_json_file(path: Path, *, mode: int = 0o600) -> dict[str, Any] | None:
    if not path.exists() and not path.is_symlink():
        return None
    _private_file(path, mode=mode)
    try:
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_json_no_duplicates)
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
        _err("pairing_not_ready", component=path.name, phase="read")
    if not isinstance(value, dict):
        _err("pairing_not_ready", component=path.name, phase="read")
    return value


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    _private_directory(path.parent, create=True)
    encoded = (json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("utf-8")
    temp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(temp, flags, 0o600)
    try:
        with os.fdopen(fd, "wb", closefd=True) as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        _fsync_dir(path.parent)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    _private_file(path)


@contextmanager
def _control_lock(runtime_root: Path) -> Iterator[None]:
    directory = _pairing_dir(runtime_root)
    _private_directory(directory, create=True)
    path = directory / "control.lock"
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError:
        _err("pairing_not_ready", component="control.lock", phase="lock")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            _err("permissions_invalid", component="control.lock", phase="lock")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read_session(runtime_root: Path) -> dict[str, Any] | None:
    path = _session_path(runtime_root)
    value = _read_json_file(path)
    if value is None:
        return None
    if (
        set(value) - SESSION_FIELDS
        or value.get("schema_version") != 1
        or not isinstance(value.get("session_id"), str)
        or not SESSION_ID.fullmatch(value["session_id"])
        or value.get("state") not in SESSION_STATES
    ):
        _err("pairing_not_ready", component="session", phase="validate")
    return value


def _write_session(runtime_root: Path, session: dict[str, Any]) -> None:
    if set(session) - SESSION_FIELDS:
        _err("pairing_not_ready", component="session", phase="validate")
    _atomic_json(_session_path(runtime_root), session)


def _process_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _read_lock_marker(path: Path) -> tuple[dict[str, Any], int] | None:
    if not path.exists() and not path.is_symlink():
        return None
    info = _private_file(path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_json_no_duplicates)
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
        _err("pairing_not_ready", component=path.name, phase="lock")
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("pid"), int)
        or payload["pid"] <= 0
        or not isinstance(payload.get("nonce"), str)
        or not payload["nonce"]
        or payload.get("inode") != info.st_ino
    ):
        _err("pairing_not_ready", component=path.name, phase="lock")
    return payload, info.st_ino


def _recover_dead_lock(path: Path) -> bool:
    """Return true when a runtime lock is now free, removing only a validated dead owner."""
    guard = path.with_name(path.name + ".guard")
    _assert_no_symlink_path(guard)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(guard, flags, 0o600)
    except OSError:
        return False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            _err("permissions_invalid", component=guard.name, phase="lock")
        try:
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        current = _read_lock_marker(path)
        if current is None:
            return True
        marker, inode = current
        if _process_alive(marker["pid"]):
            return False
        latest = _read_lock_marker(path)
        if latest is None or latest[1] != inode or latest[0].get("nonce") != marker.get("nonce"):
            return False
        path.unlink()
        _fsync_dir(path.parent)
        return not path.exists()
    finally:
        try:
            fcntl.lockf(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _locks_free(runtime_root: Path, *, recover_dead: bool = False) -> bool:
    paths = [runtime_root / "runtime.lock", runtime_root / "auth" / "auth.lock"]
    for path in paths:
        if recover_dead:
            if not _recover_dead_lock(path):
                return False
        elif path.exists() or path.is_symlink():
            return False
    return True


def _qr_directory(session_id: str) -> Path:
    temp_root = Path("/tmp").resolve(strict=True)
    return temp_root / f"zerospace-whatsapp-pairing-{os.getuid()}" / session_id


def _remove_qr_artifacts(runtime_root: Path, session: dict[str, Any] | None) -> bool:
    if not session:
        return True
    session_id = session.get("session_id")
    if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id):
        return False
    directory = _qr_directory(session_id)
    qr_path = directory / "qr.png"
    expected_path = str(qr_path)
    supplied_path = session.get("qr_path")
    if supplied_path is not None and supplied_path != expected_path:
        return False
    _assert_no_symlink_path(directory)
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return supplied_path is None or not qr_path.exists()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        return False
    try:
        if qr_path.exists() or qr_path.is_symlink():
            _private_file(qr_path)
            qr_path.unlink()
        directory.rmdir()
        _fsync_dir(directory.parent)
    except OSError:
        return False
    return not directory.exists()


def _qr_is_absent(session: dict[str, Any]) -> bool:
    if session.get("qr_path") is not None:
        return False
    directory = _qr_directory(session["session_id"])
    _assert_no_symlink_path(directory)
    return not directory.exists() and not directory.is_symlink()


def _remove_cancel(runtime_root: Path, session_id: str) -> bool:
    path = _cancel_path(runtime_root)
    if not path.exists() and not path.is_symlink():
        return True
    value = _read_json_file(path)
    if value is None or value.get("session_id") != session_id:
        return False
    path.unlink()
    _fsync_dir(path.parent)
    return True


def _phone_from_jid(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    match = PHONE_JID.fullmatch(value.strip())
    return match.group(1) if match else None


def _safe_config(root: Path) -> dict[str, Any]:
    path = root / "config" / "messaging.toml"
    _private_file(path)
    try:
        value = tomllib.loads(path.read_text(encoding="utf-8"))
        whatsapp = value["channels"]["whatsapp"]
        enabled = whatsapp["enabled"]
        if not isinstance(enabled, bool):
            raise ValueError("enabled_invalid")
        policy = whatsapp["accept_policy"]
        origins = policy["allowed_origins"]
        destinations = policy["allowed_destinations"]
        if not isinstance(origins, list) or any(not isinstance(item, str) for item in origins):
            raise ValueError("origins_invalid")
        if not isinstance(destinations, list) or any(not isinstance(item, str) for item in destinations):
            raise ValueError("destinations_invalid")
        string_fields = ("account_id", "conversation_id", "recipient_id", "verified_self_lid")
        if any(not isinstance(whatsapp[key], str) for key in string_fields):
            raise ValueError("identity_invalid")
        return {
            "enabled": enabled,
            "account_id": whatsapp["account_id"],
            "conversation_id": whatsapp["conversation_id"],
            "recipient_id": whatsapp["recipient_id"],
            "verified_self_lid": whatsapp["verified_self_lid"],
            "allowed_origins": origins,
            "allowed_destinations": destinations,
        }
    except (OSError, KeyError, TypeError, ValueError, UnicodeError, tomllib.TOMLDecodeError):
        _err("preflight_failed", component="messaging.toml", phase="config")


def _config_digest(payload: bytes) -> str:
    import hashlib
    return hashlib.sha256(payload).hexdigest()


def _config_stat(info: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_uid


def _replace_config_values(text: str, updates: dict[str, Any], *, channel: str = "whatsapp") -> str:
    section_values = {
        "channels.whatsapp": {
            key: updates[key]
            for key in ("enabled", "account_id", "conversation_id", "recipient_id", "verified_self_lid")
            if key in updates
        },
        "channels.whatsapp.accept_policy": {
            key: updates[key]
            for key in ("allowed_origins", "allowed_destinations")
            if key in updates
        },
    }
    if channel == "imessage":
        if set(updates) != {"enabled"} or type(updates["enabled"]) is not bool:
            _err("USAGE", component="imessage", phase="config")
        section_values = {"channels.imessage": updates}
    return _replace_sections(text, section_values)


def _replace_sections(text, section_values):
    result = text
    for section, fields in section_values.items():
        if not fields:
            continue
        headings = list(re.finditer(r"(?m)^\[([^\]\r\n]+)\][ \t]*(?:\#[^\r\n]*)?\r?$", result))
        matches = [item for item in headings if item.group(1) == section]
        if len(matches) != 1:
            _err("preflight_failed", component="messaging.toml", phase="config")
        header = matches[0]
        end = next((item.start() for item in headings if item.start() > header.start()), len(result))
        block = result[header.end():end]
        for key, value in fields.items():
            assignment = re.compile(rf"(?m)^([ \t]*{re.escape(key)}[ \t]*=[ \t]*)([^\r\n]*)(\r?\n|$)")
            found = list(assignment.finditer(block))
            if len(found) != 1:
                _err("preflight_failed", component="messaging.toml", phase="config")
            encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            item = found[0]
            block = block[:item.start()] + item.group(1) + encoded + item.group(3) + block[item.end():]
        result = result[:header.end()] + block + result[end:]
    return result


@contextmanager
def _messaging_config_guard(root: Path):
    # Same inode as the runtime's dispatch/admission guard. Never a new journal.
    path = root / "config" / "messaging.toml"
    _private_file(path)
    try:
        document = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _err("preflight_failed", component="messaging.toml", phase="config")
    shared = document.get("messaging", {}).get("shared_runtime_root")
    if not isinstance(shared, str) or not Path(shared).is_absolute():
        _err("preflight_failed", component="messaging.toml", phase="config")
    directory = Path(shared)
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / ".external_dispatch.lock.guard", os.O_RDWR | os.O_CREAT | getattr(os,"O_NOFOLLOW",0), 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            _err("permissions_invalid", component="messaging.toml", phase="lock")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _write_whatsapp_config(root: Path, updates: dict[str, Any]) -> dict[str, Any]:
    with _messaging_config_guard(root):
        return _write_whatsapp_config_locked(root, updates)


def _write_whatsapp_config_locked(root: Path, updates: dict[str, Any]) -> dict[str, Any]:
    if not updates or set(updates) - WHATSAPP_CONFIG_VALUES:
        _err("USAGE", component="messaging.toml", phase="config")
    if "enabled" in updates and not isinstance(updates["enabled"], bool):
        _err("preflight_failed", component="messaging.toml", phase="config")
    for key in ("account_id", "conversation_id", "recipient_id", "verified_self_lid"):
        if key in updates and not isinstance(updates[key], str):
            _err("preflight_failed", component="messaging.toml", phase="config")
    for key in ("allowed_origins", "allowed_destinations"):
        if key in updates and (not isinstance(updates[key], list) or any(not isinstance(item, str) for item in updates[key])):
            _err("preflight_failed", component="messaging.toml", phase="config")

    path = root / "config" / "messaging.toml"
    before_info = _private_file(path)
    try:
        before_bytes = path.read_bytes()
        before_text = before_bytes.decode("utf-8")
        before_document = tomllib.loads(before_text)
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        _err("preflight_failed", component="messaging.toml", phase="config")
    try:
        whatsapp = before_document["channels"]["whatsapp"]
        policy = whatsapp["accept_policy"]
        for key in WHATSAPP_CONFIG_VALUES - {"allowed_origins", "allowed_destinations"}:
            if key not in whatsapp:
                raise KeyError(key)
        for key in ("allowed_origins", "allowed_destinations"):
            if key not in policy:
                raise KeyError(key)
    except (KeyError, TypeError):
        _err("preflight_failed", component="messaging.toml", phase="config")

    expected = copy.deepcopy(before_document)
    try:
        for key, value in updates.items():
            section = expected["channels"]["whatsapp"]["accept_policy"] if key in {"allowed_origins", "allowed_destinations"} else expected["channels"]["whatsapp"]
            section[key] = value
        after_text = _replace_config_values(before_text, updates)
        after_document = tomllib.loads(after_text)
    except (KeyError, TypeError, tomllib.TOMLDecodeError):
        _err("preflight_failed", component="messaging.toml", phase="config")
    if after_document != expected:
        _err("preflight_failed", component="messaging.toml", phase="config")

    _commit_config(path, before_info, before_bytes, after_text)
    return after_document


def repair_installed_imessage_defaults(root: Path) -> None:
    """Remove only known installer placeholders, preserving registered identities and unrelated settings."""
    path = root / "config/messaging.toml"
    _private_file(path)
    previous = path.read_bytes()
    if b"fixture" not in previous and str(root / "apple_chat.db").encode() not in previous:
        return
    with _messaging_config_guard(root):
        info = _private_file(path)
        before = path.read_bytes()
        text = before.decode("utf-8")
        doc = tomllib.loads(text)
        im = doc.get("channels", {}).get("imessage", {})
        replacements = {}
        section = "channels.imessage"
        for key, old in (("account_id", "owner_im_fixture"), ("conversation_id", "iMessage;-;owner_fixture"),
                         ("recipient_id", "owner_im_fixture"), ("service_id", "service_im_fixture")):
            if im.get(key) == old:
                replacements.setdefault(section, {})[key] = ""
        source = im.get("source", {})
        if source.get("chat_db_path") == str(root / "apple_chat.db"):
            replacements.setdefault(section + ".source", {})["chat_db_path"] = str(Path.home() / "Library/Messages/chat.db")
        if source.get("db_source_key") == "apple_fixture":
            replacements.setdefault(section + ".source", {})["db_source_key"] = "messages"
        for key in ("allowed_origins", "allowed_destinations"):
            values = im.get("accept_policy", {}).get(key)
            if isinstance(values, list) and "owner_im_fixture" in values:
                replacements.setdefault(section + ".accept_policy", {})[key] = [v for v in values if v != "owner_im_fixture"]
        if doc.get("messaging", {}).get("thread_id") == "thr_fixture":
            replacements["messaging"] = {"thread_id": ""}
        if replacements:
            for table, fields in replacements.items():
                target = doc
                for part in table.split("."):
                    target = target[part]
                target.update(fields)
            after = _replace_sections(text, replacements)
            if tomllib.loads(after) != doc:
                _err("preflight_failed", component="messaging.toml", phase="config")
            _commit_config(path, info, before, after)


def _commit_config(path, before_info, before_bytes, after_text):
    temp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(temp, flags, 0o600)
        with os.fdopen(fd, "wb", closefd=True) as stream:
            stream.write(after_text.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        _private_file(path)
        current_info = path.lstat()
        current_bytes = path.read_bytes()
        if _config_stat(current_info) != _config_stat(before_info) or _config_digest(current_bytes) != _config_digest(before_bytes):
            _err("preflight_failed", component="messaging.toml", phase="drift")
        os.replace(temp, path)
        _fsync_dir(path.parent)
        _private_file(path)
    except InstallerError:
        temp.unlink(missing_ok=True)
        raise
    except OSError:
        temp.unlink(missing_ok=True)
        _err("transaction_failed", component="messaging.toml", phase="write")



def _node_path(root: Path, *, test_mode: bool) -> Path:
    if test_mode and os.environ.get("ZEROSPACE_TEST_NODE"):
        return Path(os.environ["ZEROSPACE_TEST_NODE"])
    return root / "toolchain" / "node" / "bin" / "node"


def _worker_env(root: Path, *, test_mode: bool) -> dict[str, str]:
    node = _node_path(root, test_mode=test_mode)
    env = {
        "PATH": f"{node.parent}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(Path.home()),
        "ZEROSPACE_WHATSAPP_RUNTIME_ROOT": str(_runtime_root(root)),
        "ZEROSPACE_MESSAGING_CONFIG_PATH": str(root / "config" / "messaging.toml"),
    }
    if test_mode and os.environ.get("ZEROSPACE_TEST_PAIRING_WORKER_MODE"):
        env["ZEROSPACE_TEST_PAIRING_WORKER_MODE"] = os.environ["ZEROSPACE_TEST_PAIRING_WORKER_MODE"]
    if test_mode and os.environ.get("ZEROSPACE_TEST_AUTH_FILE"):
        env["ZEROSPACE_TEST_AUTH_FILE"] = os.environ["ZEROSPACE_TEST_AUTH_FILE"]
    if test_mode and os.environ.get("ZEROSPACE_TEST_QR_FILE"):
        env["ZEROSPACE_TEST_QR_FILE"] = os.environ["ZEROSPACE_TEST_QR_FILE"]
    if test_mode:
        env["ZEROSPACE_INSTALL_TEST_MODE"] = "1"
        if os.environ.get("ZEROSPACE_TEST_WORKER_MODULE"):
            env["ZEROSPACE_TEST_WORKER_MODULE"] = os.environ["ZEROSPACE_TEST_WORKER_MODULE"]
    return env


def _inspect_auth(root: Path, *, test_mode: bool, timeout: float = 10.0) -> dict[str, Any]:
    node = _node_path(root, test_mode=test_mode)
    script = root / "app" / "whatsapp_baileys" / "index.js"
    if not node.is_file() or not script.is_file():
        _err("pairing_not_ready", component="auth", phase="inspect", detail="invalid_worker_result")
    env = _worker_env(root, test_mode=test_mode)
    try:
        if timeout <= 0:
            raise subprocess.TimeoutExpired([str(node), str(script), "--inspect-auth"], timeout)
        result = subprocess.run([str(node), str(script), "--inspect-auth"], env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=timeout, check=False)
        payload = json.loads(result.stdout.strip())
    except subprocess.TimeoutExpired:
        _err("pairing_not_ready", component="auth", phase="inspect", detail="inspect_process_timeout")
    except (OSError, subprocess.SubprocessError):
        _err("pairing_not_ready", component="auth", phase="inspect", detail="inspect_process_unavailable")
    except ValueError:
        _err("pairing_not_ready", component="auth", phase="inspect", detail="invalid_worker_result")
    expected = {"registered", "phone", "account_id", "verified_self_lid", "error_code"}
    if not isinstance(payload, dict) or set(payload) not in (expected, expected | {"generation"}) or not isinstance(payload.get("registered"), bool):
        _err("pairing_not_ready", component="auth", phase="inspect", detail="invalid_worker_result")
    if payload["error_code"] not in (None, "AUTH_STATE_INVALID", "AUTH_REVOKED") or result.returncode not in {0, 34} or result.returncode != 0 and payload["error_code"] is None:
        _err("pairing_not_ready", component="auth", phase="inspect", detail="invalid_worker_result")
    if "generation" in payload and not isinstance(payload.get("generation"), str):
        _err("AUTH_STATE_INVALID", component="auth", phase="inspect")
    if "generation" in payload and not re.fullmatch(r"[0-9a-f]{64}", payload["generation"]):
        _err("AUTH_STATE_INVALID", component="auth", phase="inspect")
    if payload["registered"]:
        phone = payload.get("phone")
        lid = payload.get("verified_self_lid")
        if (
            not isinstance(phone, str)
            or not phone.isdigit()
            or payload.get("account_id") != f"{phone}@s.whatsapp.net"
            or (lid is not None and (not isinstance(lid, str) or not LID_JID.fullmatch(lid)))
        ):
            _err("AUTH_STATE_INVALID", component="auth", phase="inspect")
    elif any(payload.get(field) is not None for field in ("phone", "account_id", "verified_self_lid")):
        _err("pairing_not_ready", component="auth", phase="inspect", detail="invalid_worker_result")
    return payload


def _renew_revoked_auth(root: Path, *, test_mode: bool) -> dict[str, Any]:
    """Generation-scoped local renewal; never opens a transport connection."""
    node = _node_path(root, test_mode=test_mode)
    script = root / "app" / "whatsapp_baileys" / "index.js"
    if not node.is_file() or not script.is_file():
        _err("pairing_not_ready", component="auth", phase="renewal")
    if not _locks_free(_runtime_root(root), recover_dead=True):
        _err("PAIRING_BUSY", phase="renewal")
    try:
        process = subprocess.run([str(node), str(script), "--renew-revoked-auth"],
            env=_worker_env(root, test_mode=test_mode), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10.0, check=False)
        result = json.loads(process.stdout.strip())
    except subprocess.TimeoutExpired:
        _err("pairing_not_ready", component="auth", phase="renewal", detail="renewal_process_timeout")
    except (OSError, subprocess.SubprocessError, ValueError):
        _err("AUTH_STATE_INVALID", phase="renewal", detail="invalid_worker_result")
    if not _locks_free(_runtime_root(root), recover_dead=True):
        _err("PAIRING_CLEANUP_FAILED", phase="renewal", detail="owner_cleanup_unconfirmed")
    if (not isinstance(result, dict) or set(result) != {"outcome", "reason", "auth"}
        or result["outcome"] not in {"UNAVAILABLE", "RENEWED"} or not isinstance(result["auth"], dict)):
        _err("AUTH_STATE_INVALID", phase="renewal", detail="invalid_worker_result")
    if result["outcome"] == "UNAVAILABLE":
        reason = result["reason"]
        code = "PAIRING_BUSY" if reason == "PAIRING_BUSY" else "PAIRING_CLEANUP_FAILED" if reason == "AUTH_CLEANUP_FAILED" else "pairing_not_ready" if reason == "auth_dependency_timeout" else "AUTH_STATE_INVALID"
        _err(code, phase="renewal", detail=reason if reason in {"AUTH_REVOCATION_NOT_ESTABLISHED", "auth_dependency_timeout", "AUTH_STATE_INVALID", "runtime_binding_mismatch"} else "renewal_unconfirmed")
    persisted = _inspect_auth(root, test_mode=test_mode)
    if process.returncode != 0 or persisted != result["auth"] or persisted.get("registered") or persisted.get("error_code"):
        _err("AUTH_STATE_INVALID", phase="renewal", detail="invalid_worker_result")
    return persisted


def _unlink_whatsapp(root: Path, *, test_mode: bool) -> tuple[str, dict[str, Any]]:
    """Remote logout of the linked device. The caller has disabled the channel and holds the control lock; here both runtime locks must also be free
    before the single short worker socket is started. Only a confirmed logout marks the generation revoked; the existing pair-start renews it."""
    node = _node_path(root, test_mode=test_mode)
    script = root / "app" / "whatsapp_baileys" / "index.js"
    if not node.is_file() or not script.is_file():
        _err("pairing_not_ready", component="auth", phase="unlink")
    if not _locks_free(_runtime_root(root), recover_dead=True):
        _err("PAIRING_BUSY", phase="unlink")
    try:
        process = subprocess.run([str(node), str(script), "--unlink-auth"], env=_worker_env(root, test_mode=test_mode), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=45.0, check=False)
        result = json.loads(process.stdout.strip())
    except subprocess.TimeoutExpired:
        return "remote_uncertain", {"channel": "whatsapp", "enabled": False, "remote_logout": "uncertain", "reason": "unlink_process_timeout", "session_state": "unchanged"}
    except (OSError, subprocess.SubprocessError, ValueError):
        _err("AUTH_STATE_INVALID", phase="unlink", detail="invalid_worker_result")
    if not _locks_free(_runtime_root(root), recover_dead=True):
        _err("PAIRING_CLEANUP_FAILED", phase="unlink", detail="owner_cleanup_unconfirmed")
    if (not isinstance(result, dict) or set(result) != {"outcome", "reason", "auth"}
            or result["outcome"] not in {"UNLINKED", "ALREADY_REVOKED", "REMOTE_UNCERTAIN", "UNAVAILABLE"}):
        _err("AUTH_STATE_INVALID", phase="unlink", detail="invalid_worker_result")
    outcome = result["outcome"]
    if outcome == "UNAVAILABLE":
        reason = result["reason"]
        _err("PAIRING_BUSY" if reason == "PAIRING_BUSY" else "PAIRING_CLEANUP_FAILED" if reason == "AUTH_CLEANUP_FAILED" else "AUTH_STATE_INVALID",
             phase="unlink", detail=reason if reason in {"NOT_LINKED", "auth_dependency_timeout", "AUTH_STATE_INVALID", "runtime_binding_mismatch"} else "unlink_unconfirmed")
    if outcome == "REMOTE_UNCERTAIN":
        return "remote_uncertain", {"channel": "whatsapp", "enabled": False, "remote_logout": "uncertain", "reason": "logout_unconfirmed", "session_state": "unchanged"}
    return ("unlinked" if outcome == "UNLINKED" else "already_unlinked"), {"channel": "whatsapp", "enabled": False, "remote_logout": "confirmed" if outcome == "UNLINKED" else "already_revoked", "session_state": "revoked_pending_renewal"}


def _clear_history(root: Path, *, test_mode: bool) -> dict[str, Any]:
    node = _node_path(root, test_mode=test_mode)
    script = root / "app" / "whatsapp_baileys" / "index.js"
    if not node.is_file() or not script.is_file():
        _err("pairing_not_ready", component="history", phase="clear", detail="history_clear_unavailable")
    try:
        process = subprocess.run([str(node), str(script), "--history-clear"], env=_worker_env(root, test_mode=test_mode), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=60.0, check=False)
        result = json.loads(process.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        _err("transaction_failed", component="history", phase="clear", detail="history_clear_unavailable")
    if (process.returncode != 0 or not isinstance(result, dict) or result.get("outcome") not in {"CLEARED", "ABSENT"}
            or any(type(result.get(key)) is not int for key in ("chats", "messages"))):
        _err("transaction_failed", component="history", phase="clear", detail=("history_schema_unsupported" if isinstance(result, dict)
             and result.get("reason") == "history_schema_unsupported" else "history_clear_unavailable"))
    return result


def history_command(root: Path, operation: str, **_callbacks: Any) -> tuple[dict[str, Any], int]:
    """Controls for the WhatsApp history archive. "history-clear" deletes every stored chat and message and is destructive, so it runs only on an
    explicit user request, like "unlink"."""
    test_mode = bool(_callbacks.get("test_mode"))
    runtime_root = _runtime_root(root)
    if operation == "history-status":
        return {"status": "ok", **installed_imessage_control(root, "history-status", channel="whatsapp")}, 0
    if operation == "history-clear":
        with TransactionLock(root.parent):
            with _control_lock(runtime_root):
                result = _clear_history(root, test_mode=test_mode)
        return {"status": "cleared" if result["outcome"] == "CLEARED" else "absent", "channel": "whatsapp",
                "chats_deleted": result["chats"], "messages_deleted": result["messages"]}, 0
    _err("USAGE", component="channel", phase="parse")


def history_read_command(root: Path, channel: str, *, find: bool, **fields: Any) -> tuple[dict[str, Any], int]:
    """Read-only chat search and message history. The installed control reads the Messages database or the WhatsApp archive."""
    values = {key: value for key, value in fields.items() if value is not None}
    data = installed_imessage_control(root, "history-find" if find else "history-read", channel=channel, overrides=values)
    return data, 34 if data.get("error_code") else 0


_SAFE_CHANNEL_REASONS = frozenset({
    "history_clear_unavailable", "history_schema_unsupported",
    "service_start_failed", "service_start_timeout", "service_start_unavailable", "service_process_exited",
    "activation_deadline_exceeded", "activation_unconfirmed", "query_deadline_exceeded", "status_deadline_exceeded",
    "activation_owner_unverified", "daemon_running_not_active", "authenticated_account_unavailable", "authenticated_account_mismatch",
    "authenticated_identity_unavailable", "auth_state_unavailable", "whatsapp_dependency_or_socket_unavailable",
    "WA_WEB_VERSION_UNAVAILABLE", "qr_required", "logged_out", "owner_cleanup_unconfirmed", "renewal_process_timeout",
    "launchagent_query_timeout", "launchagent_query_unavailable", "invalid_worker_result", "inspect_process_timeout", "inspect_process_unavailable", "auth_dependency_timeout", "AUTH_STATE_INVALID", "AUTH_REVOCATION_NOT_ESTABLISHED",
    "runtime_binding_mismatch", "renewal_unconfirmed", "NOT_LINKED", "unlink_unconfirmed", "connection_or_process_timeout", "session_id_mismatch", "admission_policy_invalid",
})


def _connector_error(state):
    """Expose bounded connector evidence, including pre-upgrade runtime records."""
    state = state or {}
    value = state.get("connector_error")
    if isinstance(value, dict) and value.get("source") == "baileys":
        code = value.get("code")
        name = value.get("name")
        at = value.get("at")
    else:
        match = re.fullmatch(r"disconnect_(unknown|[0-9]{3})(?:_auth_invalidated)?", str(state.get("last_error")))
        if not match:
            return None
        code = None if match[1] == "unknown" else int(match[1])
        # Historical records stored only the number from the pinned Baileys rc14.
        name = {401: "loggedOut", 403: "forbidden", 408: "timedOut", 411: "multideviceMismatch",
                428: "connectionClosed", 440: "connectionReplaced", 500: "badSession",
                503: "unavailableService", 515: "restartRequired"}.get(code)
        at = state.get("updated_at")
        value = {}
    result = {"source": "baileys", "code": code if type(code) is int else None,
              "name": name if isinstance(name, str) and re.fullmatch(r"[A-Za-z]{1,40}", name) else None,
              "at": at if isinstance(at, str) and re.fullmatch(r"[0-9T:.+Z-]{16,35}", at) else None}
    if value.get("tag") == "ack":
        result["tag"] = "ack"
        if value.get("class") in ("status", "receipt", "message"):
            result["class"] = value["class"]
    return result


def _recent_inbound_identity_notice(runtime_root):
    """Expose only the latest bounded, sanitized observation, not pending work."""
    try:
        fd = os.open(runtime_root / "debug.ndjson", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                return None
            offset = max(0, info.st_size - 16384)
            lines = os.pread(fd, 16384, offset).splitlines()
        finally:
            os.close(fd)
    except OSError:
        return None
    for line in reversed(lines[1:] if offset else lines):
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError, RecursionError):
            continue
        if not isinstance(event, dict) or event.get("event_type") != "inbound.identity_unavailable":
            continue
        stage, at = event.get("stage"), event.get("ts")
        if stage in ("directory", "pre_download", "pre_publication") and isinstance(at, str) and re.fullmatch(r"[0-9T:.Z-]{24}", at):
            return {"reason": "identity_unavailable", "stage": stage, "at": at}
    return None


def public_error_reason(error: InstallerError) -> str | None:
    """Only known local evidence crosses the CLI boundary, never provider text."""
    if error.detail in _SAFE_CHANNEL_REASONS:
        return error.detail
    if error.detail in {f"disconnect_{code}{suffix}" for code in (401, 405, 408, 440, 500, 503, 515) for suffix in ("", "_auth_invalidated")}:
        return error.detail
    return None


def _activation_failure(error: Exception, channel: str, *, restored: bool, rollback: list[str]) -> InstallerError:
    if (isinstance(error, InstallerError) and error.code == "transaction_failed" and error.phase == "inspect"
            and error.detail in {"launchagent_query_timeout", "query_deadline_exceeded"}):
        reason = "launchagent_query_timeout" if error.detail == "launchagent_query_timeout" else "activation_deadline_exceeded"
        original = InstallerError("ENABLE_FAILED", component=channel, phase="activation", detail=reason, diagnostic=error.diagnostic)
    elif isinstance(error, InstallerError):
        original = error
    else:
        reason = str(error) if isinstance(error, TimeoutError) and str(error) in _SAFE_CHANNEL_REASONS else 'activation_unconfirmed'
        original = InstallerError('ENABLE_FAILED', component=channel, phase='activation', detail=reason)
    return InstallerError('ENABLE_FAILED', component=channel,
        phase='rollback' if rollback else 'activation', detail=','.join(sorted(set(rollback))),
        activation_error=original, restored=restored)


def _launch_state(root: Path) -> dict[str, Any] | None:
    return _read_json_file(_runtime_root(root) / "state.json")


def _admission_observation(root, channel, deadline, *, overrides=None):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('rollback_deadline_exceeded')
    value = installed_imessage_control(root, 'admission-status', channel=channel,
        overrides=overrides, timeout=remaining)
    if any(type(value.get(key)) is not bool for key in ('pending', 'disabled', 'binding_matches')):
        raise ValueError('admission observation invalid')
    return value


def _committed_activation(observed, token, ready, deadline):
    if (not token or ready is None or not observed.get('binding_matches') or
            observed.get('pending') or observed.get('disabled') or observed.get('committed_token') != token):
        return None
    return {**ready, 'enabled': True, 'activation_pending': False, 'explicit_disabled': False,
            'admission_status': 'enabled', 'activation_reconciled': True,
            'activation_deadline_exceeded': time.monotonic() >= deadline,
            'service_observation': 'before_commit'}


def _session_is_live(session: dict[str, Any] | None) -> bool:
    return bool(session and session.get("state") in ACTIVE_SESSION_STATES and _process_alive(session.get("pid")))


def _session_deadline_is_valid(session: dict[str, Any], *, now: datetime | None = None) -> bool:
    raw_deadline = session.get("expires_at")
    if not isinstance(raw_deadline, str):
        return False
    try:
        deadline = datetime.fromisoformat(raw_deadline.replace("Z", "+00:00"))
    except ValueError:
        return False
    if deadline.tzinfo is None or deadline.utcoffset() is None:
        return False
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        return False
    return deadline.astimezone(timezone.utc) > current.astimezone(timezone.utc)


def _session_identity_matches(session: dict[str, Any], auth: dict[str, Any]) -> bool:
    return bool(
        auth.get("registered") is True
        and session.get("phone") == auth.get("phone")
        and session.get("account_id") == auth.get("account_id")
        and session.get("verified_self_lid") == auth.get("verified_self_lid")
    )


def _session_identity_current(root: Path, session: dict[str, Any], auth: dict[str, Any], session_id: str | None) -> bool:
    if _session_identity_matches(session, auth):
        return True
    # Explicit QR replacement still requires the exact session identity. For a
    # later ordinary enable, a rotated LID needs an already committed binding or
    # the currently connected sole owner of this same persisted generation.
    if session_id is not None or session.get("phone") != auth.get("phone") or session.get("account_id") != auth.get("account_id"):
        return False
    config = _safe_config(root)
    if config.get("account_id") == auth.get("account_id") and config.get("verified_self_lid") == auth.get("verified_self_lid"):
        return True
    state = _launch_state(root) or {}
    return bool(_daemon_locks_match_state(_runtime_root(root)) and state.get("status") == "connected"
        and _phone_from_jid(state.get("me_id")) == auth.get("phone")
        and auth.get("generation") and state.get("auth_generation") == auth.get("generation") and state.get("auth_nonce"))


def _daemon_locks_match_state(runtime_root: Path) -> bool:
    state = _read_json_file(runtime_root / "state.json")
    if not state or not isinstance(state.get("runtime_pid"), int) or not isinstance(state.get("runtime_nonce"), str):
        return False
    try:
        runtime_marker = _read_lock_marker(runtime_root / "runtime.lock")
        auth_marker = _read_lock_marker(runtime_root / "auth" / "auth.lock")
    except InstallerError:
        return False
    pid = state["runtime_pid"]
    nonce = state["runtime_nonce"]
    return bool(
        runtime_marker
        and auth_marker
        and runtime_marker[0].get("mode") == "daemon"
        and runtime_marker[0].get("pid") == pid
        and runtime_marker[0].get("nonce") == nonce
        and auth_marker[0].get("mode") == "daemon"
        and auth_marker[0].get("pid") == pid
        and _process_alive(pid)
    )


def _paired_session_preflight(root: Path, auth: dict[str, Any], session_id: str | None) -> str | None:
    session = _read_session(_runtime_root(root))
    if session_id is not None and (not session or session.get("session_id") != session_id):
        _err("pairing_not_ready", component="session", phase="enable", detail="session_id_mismatch")
    if session and session.get("state") == "cleanup_failed":
        _err("PAIRING_CLEANUP_FAILED", phase="enable")
    if session and session.get("state") in ACTIVE_SESSION_STATES:
        _err("PAIRING_BUSY", phase="enable")
    if session_id is not None and (not session or session.get("state") != "paired"):
        _err("IDENTITY_UNAVAILABLE", phase="enable")
    if session and session.get("state") == "paired":
        if _process_alive(session.get("pid")) or not _qr_is_absent(session):
            _err("PAIRING_CLEANUP_FAILED", phase="enable")
        if not _session_identity_current(root, session, auth, session_id):
            _err("IDENTITY_UNAVAILABLE", phase="enable")
        return str(session["session_id"])
    return None


def _normalized_labels(test_mode: bool, running_labels: Callable[[], list[str]]) -> set[str]:
    prefix = os.environ.get("ZEROSPACE_TEST_LABEL_PREFIX", "") if test_mode else ""
    return {
        label[len(prefix):] if prefix and label.startswith(prefix) else label
        for label in running_labels()
    }


def _whatsapp_transport(root: Path, config: dict, auth: dict, job_pids: dict):
    """The live account and worker ownership facts shared by status and admission."""
    runtime_root = _runtime_root(root)
    state = _launch_state(root)
    state_pid = state.get("runtime_pid") if state else None
    state_nonce = state.get("runtime_nonce") if state else None
    try:
        runtime_marker = _read_lock_marker(runtime_root / "runtime.lock")
        auth_marker = _read_lock_marker(runtime_root / "auth" / "auth.lock")
    except InstallerError:
        runtime_marker = auth_marker = None
    owned = bool(
        runtime_marker and auth_marker
        and type(state_pid) is int and isinstance(state_nonce, str)
        and job_pids.get(WHATSAPP_NODE_LABEL) == state_pid
        and runtime_marker[0].get("pid") == state_pid
        and runtime_marker[0].get("nonce") == state_nonce
        and runtime_marker[0].get("mode") == "daemon"
        and auth_marker[0].get("pid") == state_pid
        and auth_marker[0].get("mode") == "daemon"
        and _process_alive(state_pid)
    )
    connected = bool(
        owned and config["enabled"] and auth.get("registered")
        and auth.get("phone") == _phone_from_jid(config.get("account_id"))
        and _phone_from_jid(state.get("me_id")) == auth.get("phone")
        and state.get("status") == "connected"
        and (not state.get("auth_nonce") or auth_marker[0].get("nonce") == state["auth_nonce"])
        and (not state.get("auth_generation") or state["auth_generation"] == auth.get("generation"))
    )
    return state, owned, connected


def _channel_job_pids(test_mode, running_jobs, timeout):
    prefix = os.environ.get("ZEROSPACE_TEST_LABEL_PREFIX", "") if test_mode else ""
    return {label[len(prefix):] if prefix and label.startswith(prefix) else label: pid
            for label, pid in (running_jobs(timeout) if running_jobs else {}).items()}


def whatsapp_attention(admission):
    return [record for record in (admission.get("direct_dispatch") or {}).values() if isinstance(record, dict) and (record.get("routing") or {}).get("target") != "dot" and not any(k.startswith("dot_") for k in record) and (record.get("status") == "attention_required" or record.get("attention_reason"))]


def _status(
    root: Path,
    *,
    test_mode: bool,
    running_labels: Callable[[], list[str]],
    running_jobs: Callable[[float], dict[str, int]] | None = None,
    process_timeout: float = 20.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + max(0.0, process_timeout)
    runtime_root = _runtime_root(root)
    config = _safe_config(root)
    auth_budget = deadline - time.monotonic()
    if auth_budget <= 0:
        _err("pairing_not_ready", component="auth", phase="inspect", detail="status_deadline_exceeded")
    auth = _inspect_auth(root, test_mode=test_mode, timeout=min(10.0, auth_budget))
    session = _read_session(runtime_root)
    account_phone = _phone_from_jid(config.get("account_id"))
    if auth.get("error_code") == "AUTH_REVOKED":
        pairing_state = "needs_pairing"
    elif auth.get("error_code"):
        pairing_state = "error"
    elif auth.get("registered") and account_phone and account_phone != auth.get("phone"):
        pairing_state = "error"
    elif session and session.get("state") == "cleanup_failed":
        pairing_state = "error"
    elif session and session.get("state") in {"error", "expired"} and not auth.get("registered"):
        pairing_state = session["state"]
    elif session and session.get("state") == "cancelled" and not auth.get("registered"):
        pairing_state = "unpaired"
    elif _session_is_live(session):
        pairing_state = "pairing"
    elif auth.get("registered"):
        pairing_state = "paired"
    elif session and session.get("state") == "paired":
        pairing_state = "error"
    elif session and session.get("state") in {"error", "expired", "cleanup_failed"}:
        pairing_state = "error" if session.get("state") == "cleanup_failed" else session["state"]
    elif session and session.get("state") in ACTIVE_SESSION_STATES:
        pairing_state = "error"
    else:
        pairing_state = "unpaired"

    jobs_budget = deadline - time.monotonic()
    if jobs_budget <= 0 and running_jobs is not None:
        _err("pairing_not_ready", component="launchagents", phase="inspect", detail="status_deadline_exceeded")
    job_pids = _channel_job_pids(test_mode, running_jobs, jobs_budget)
    state, owned, runtime_connected = _whatsapp_transport(root, config, auth, job_pids)
    active = runtime_connected and job_pids.get(WHATSAPP_BRIDGE_LABEL) is not None
    if active:
        pairing_state = "active"
    admission = _read_json_file(_runtime_root(root) / "inbound_state.json") or {}
    policy = admission.get("admission_policy")
    if policy is not None and not isinstance(policy, dict):
        _err("ENABLE_FAILED", phase="inspect", detail="admission_policy_invalid")
    policy = policy or {}
    if "pending" in policy:
        pending = policy["pending"]
        if not isinstance(pending, dict) or not isinstance(pending.get("token"), str) or not re.fullmatch(r"[0-9a-f]{32}", pending["token"]):
            _err("ENABLE_FAILED", phase="inspect", detail="admission_policy_invalid")
    if state and state.get("activation_token") and not policy:
        _err("ENABLE_FAILED", phase="inspect", detail="admission_policy_invalid")
    result = {
        "activation_pending": bool(policy.get("pending")),
        "runtime_connected": runtime_connected,
        "connector_error": _connector_error(state),
        "runtime_owned": owned,
        "admission_status": "activation_pending" if policy.get("pending") else "disable_pending" if policy.get("disabled_floor") is not None and config["enabled"] else "disabled" if not config["enabled"] else "enabled",
        "explicit_disabled": policy.get("disabled_floor") is not None,
        "channel": "whatsapp",
        "enabled": config["enabled"],
        "pairing_state": pairing_state,
        "auth_verification": "revoked" if auth.get("error_code") == "AUTH_REVOKED" else "live" if active else "local_only" if auth.get("registered") else "unavailable",
        "auth_error": auth.get("error_code"),
        "account_id": auth.get("account_id") if auth.get("registered") else None,
        "phone": auth.get("phone") if auth.get("registered") else None,
        "session_id": session.get("session_id") if session else None,
        "expires_at": session.get("expires_at") if session else None,
        **_relay_status(root),
    }
    attention = whatsapp_attention(admission)
    if attention:
        result["attention_count"] = len(attention)
        result["attention"] = [{"message_id": record.get("native_message_id"), "reason": record.get("attention_reason"),
            "dispatch_attempted": record.get("dispatch_attempted")} for record in attention[:100]]
    if notice := _recent_inbound_identity_notice(runtime_root):
        result["last_inbound_identity_notice"] = notice
    if session and session.get("state") == "qr_ready" and _session_is_live(session) and _session_deadline_is_valid(session):
        result.update({"qr_path": session.get("qr_path"), "qr_hash": session.get("qr_hash")})
    parked = legacy_parked_summary(_runtime_root(root))
    if parked:
        result["legacy_parked"] = parked
    return result


def _identity_config_updates(auth: dict[str, Any], *, enabled: bool) -> dict[str, Any]:
    phone = auth.get("phone")
    account_id = auth.get("account_id")
    lid = auth.get("verified_self_lid")
    if (
        auth.get("registered") is not True
        or not isinstance(phone, str)
        or not phone.isdigit()
        or account_id != f"{phone}@s.whatsapp.net"
        or (lid is not None and (not isinstance(lid, str) or not LID_JID.fullmatch(lid)))
    ):
        _err("IDENTITY_UNAVAILABLE", phase="identity")
    jid = f"{phone}@s.whatsapp.net"
    return {
        "account_id": jid,
        "conversation_id": jid,
        "recipient_id": jid,
        "verified_self_lid": lid or "",
        "allowed_origins": [phone],
        "allowed_destinations": [phone],
        "enabled": enabled,
    }


def _enable_session_ready(root: Path, auth: dict[str, Any], session_id: str | None) -> str | None:
    runtime_root = _runtime_root(root)
    session = _read_session(runtime_root)
    if session_id is not None and (not session or session.get("session_id") != session_id):
        _err("pairing_not_ready", component="session", phase="enable", detail="session_id_mismatch")
    if session and session.get("state") == "cleanup_failed":
        _err("PAIRING_CLEANUP_FAILED", phase="enable")
    if session and session.get("state") in ACTIVE_SESSION_STATES:
        _err("PAIRING_BUSY", phase="enable")
    if session_id is not None and (not session or session.get("state") != "paired"):
        _err("IDENTITY_UNAVAILABLE", phase="enable")
    if session and session.get("state") == "paired":
        if _process_alive(session.get("pid")) or not _qr_is_absent(session):
            _err("PAIRING_CLEANUP_FAILED", phase="enable")
        if not _session_identity_current(root, session, auth, session_id):
            _err("IDENTITY_UNAVAILABLE", phase="enable")
        if not _daemon_locks_match_state(runtime_root) and not _locks_free(runtime_root) and not _locks_free(runtime_root, recover_dead=True):
            _err("PAIRING_CLEANUP_FAILED", phase="enable")
        return str(session["session_id"])
    return None


def assert_pairing_idle_for_transaction(root: Path, *, recover_dead: bool = True) -> None:
    """Refuse app transactions while the QR worker or its cleanup is active."""
    runtime_root = _runtime_root(root)
    session = _read_session(runtime_root)
    if session and session.get("state") == "cleanup_failed":
        _err("PAIRING_CLEANUP_FAILED", phase="update")
    if session and (session.get("state") in ACTIVE_SESSION_STATES or _process_alive(session.get("pid"))):
        _err("PAIRING_BUSY", phase="update")
    if session and not _qr_is_absent(session):
        _err("PAIRING_CLEANUP_FAILED", phase="update")
    if (session is None or session.get("state") == "paired") and _daemon_locks_match_state(runtime_root):
        return
    if _locks_free(runtime_root):
        return
    if recover_dead and _locks_free(runtime_root, recover_dead=True):
        return
    _err("PAIRING_CLEANUP_FAILED", phase="update")


@contextmanager
def _service_start_permission(root: Path, labels: list[str]):
    from .app_host import launcher_is_native, start_permit
    from .supervisor import available, HOST_LABEL
    native = launcher_is_native(root)
    if native and labels and available(root):
        labels = [HOST_LABEL]
    if native and labels:
        with start_permit(root, labels, reason="channel_enable"):
            yield native
    else:
        yield native


def _enable_channel(
    root: Path,
    *,
    test_mode: bool,
    session_id: str | None,
    running_labels: Callable[[], list[str]],
    start_label: Callable[..., None],
    stop_label: Callable[..., None],
    running_jobs: Callable[[float], dict[str, int]] | None = None,
    jobs_present: Callable[[float], list[str]] | None = None,
    activation_timeout: float = 20.0,
    rollback_timeout: float = 5.0,
) -> tuple[str, dict[str, Any]]:
    activation_deadline = time.monotonic() + max(0.0, activation_timeout)
    def query_budget():
        remaining = activation_deadline - time.monotonic()
        if remaining <= 0:
            _err('ENABLE_FAILED', phase='activation', detail='activation_deadline_exceeded')
        return remaining
    config = _safe_config(root)
    auth_budget = min(10.0, query_budget())
    if auth_budget <= 0:
        _err("ENABLE_FAILED", phase="readiness", detail="activation_deadline_exceeded")
    auth = _inspect_auth(root, test_mode=test_mode, timeout=auth_budget)
    if auth.get("error_code"):
        _err(str(auth["error_code"]), phase="inspect", diagnostic=_connector_error(_launch_state(root)))
    updates = _identity_config_updates(auth, enabled=True)
    bound_phone = _phone_from_jid(config["account_id"])
    paired_session_id = _paired_session_preflight(root, auth, session_id)
    # Only an explicit, verified QR session with confirmed cleanup can replace
    # the previous identity. A status check does not authorize replacement.
    replacing_binding = bool(session_id and paired_session_id == session_id)
    if config["account_id"] and (bound_phone is None or bound_phone != auth["phone"]) and not replacing_binding:
        _err("AUTH_BINDING_MISMATCH", phase="identity")
    initial_status = _status(
        root,
        test_mode=test_mode,
        running_labels=running_labels,
        running_jobs=(lambda timeout: running_jobs(min(timeout, query_budget()))) if running_jobs else None,
        process_timeout=query_budget(),
    )
    policy = (_read_json_file(_runtime_root(root) / "inbound_state.json") or {}).get("admission_policy") or {}
    pending = policy.get("pending") or {}
    initial_state = _launch_state(root) or {}
    resuming_owner = bool(initial_status.get("runtime_owned") and pending.get("token") and
        initial_state.get("activation_token") == pending["token"] and initial_state.get("auth_nonce"))
    if initial_status["pairing_state"] == "active":
        if not initial_status.get("activation_pending") and not initial_status.get("explicit_disabled"):
            return "already_active", initial_status
        if not resuming_owner or initial_state.get("auth_generation") != auth.get("generation"):
            _err("ENABLE_FAILED", phase="readiness", detail="activation_owner_unverified")
        try:
            installed_imessage_control(root, "admission-commit", channel="whatsapp", token=pending["token"], timeout=query_budget())
            return "already_active", _status(root, test_mode=test_mode, running_labels=running_labels, running_jobs=running_jobs, process_timeout=query_budget())
        except Exception as error:
            try:
                observed = _admission_observation(root, 'whatsapp', time.monotonic() + rollback_timeout)
                committed = _committed_activation(observed, pending['token'], initial_status, activation_deadline)
                if committed is not None:
                    return 'already_active', committed
            except Exception:
                pass
            # The pre-existing owner and preparation remain available for a safe retry.
            raise _activation_failure(error, 'whatsapp', restored=False, rollback=['admission']) from error

    paired_session_id = _enable_session_ready(root, auth, session_id) or paired_session_id
    evidence = _connector_error(initial_state)
    recover_bad_session = (
        initial_status.get("runtime_owned") and initial_status.get("admission_status") == "enabled"
        and not initial_status.get("runtime_connected") and initial_state.get("status") == "auth_invalidated"
        and evidence and evidence["code"] == 500 and not resuming_owner and session_id is None
    )
    if recover_bad_session and initial_state.get("supports_socket_recovery") is True:
        request_path = _runtime_root(root) / "socket-recovery.json"
        token = secrets.token_hex(16)
        _atomic_json(request_path, {"token": token, "owner": initial_state["runtime_nonce"],
                                    "expires": time.time() + query_budget()})
        try:
            while True:
                current = _status(root, test_mode=test_mode, running_labels=running_labels,
                                  running_jobs=(lambda t: running_jobs(min(t, query_budget()))) if running_jobs else None,
                                  process_timeout=query_budget())
                state = _launch_state(root) or {}
                if state.get("runtime_nonce") != initial_state["runtime_nonce"]:
                    _err("ENABLE_FAILED", phase="readiness", detail="activation_owner_unverified")
                if state.get("recovery_token") == token:
                    if state.get("status") == "connected" and current["pairing_state"] == "active":
                        return "active", current
                    observed = _connector_error(state)
                    awaiting_revocation = (observed and observed["code"] == 401
                                           and current.get("auth_error") != "AUTH_REVOKED"
                                           and state.get("status") == "disconnected")
                    if not awaiting_revocation and state.get("status") in {"auth_invalidated", "blocked", "disconnected", "qr_required"}:
                        detail = state.get("last_error") or state["status"]
                        revoked = current.get("auth_error") == "AUTH_REVOKED" or (
                            state["status"] == "auth_invalidated" and observed and observed["code"] == 401)
                        _err("AUTH_REVOKED" if revoked else "ENABLE_FAILED", phase="activation",
                             detail=detail, diagnostic=observed)
                time.sleep(min(PAIR_POLL_SECONDS, query_budget()))
        finally:
            request_path.unlink(missing_ok=True)
    if paired_session_id and _daemon_locks_match_state(_runtime_root(root)) and not resuming_owner:
        _err("ENABLE_FAILED", phase="readiness", detail="daemon_running_not_active", diagnostic=evidence)

    def read_labels_before(deadline: float, *, phase: str) -> set[str]:
        remaining = max(0.0, deadline - time.monotonic())
        if remaining <= 0:
            _err("ENABLE_FAILED", component="launchagents", phase=phase, detail="query_deadline_exceeded")
        if jobs_present is not None:
            return _normalized_labels(test_mode, lambda: jobs_present(remaining))
        if running_jobs is None:
            return _normalized_labels(test_mode, running_labels)
        prefix = os.environ.get("ZEROSPACE_TEST_LABEL_PREFIX", "") if test_mode else ""
        jobs = running_jobs(remaining)
        return {label[len(prefix):] if prefix and label.startswith(prefix) else label for label in jobs}

    existing_labels = read_labels_before(activation_deadline, phase="readiness")
    if existing_labels.intersection({WHATSAPP_NODE_LABEL, WHATSAPP_BRIDGE_LABEL}) and not (resuming_owner and WHATSAPP_BRIDGE_LABEL not in existing_labels):
        _err("ENABLE_FAILED", phase="readiness")
    # This channel may still be disabled in messaging.toml while enable is
    # preparing its first write, so inspect its runtime explicitly.
    legacy_check = legacy_delivery_gate(root, channels=("whatsapp",))
    if legacy_check["status"] == "fail":
        _err("ENABLE_FAILED", component=legacy_check["check"], phase="readiness", detail=legacy_check["detail"])
    activation_token = secrets.token_hex(16)
    label_prefix = os.environ.get("ZEROSPACE_TEST_LABEL_PREFIX", "") if test_mode else ""
    started: list[str] = [label_prefix + WHATSAPP_NODE_LABEL] if resuming_owner else []
    ready = None
    try:
        candidate = installed_imessage_control(root, "admission-prepare", channel="whatsapp", token=activation_token, overrides={**updates, "activation_hold": True}, timeout=query_budget())
        activation_token = candidate.get("token")
        with _service_start_permission(root, [WHATSAPP_NODE_LABEL, WHATSAPP_BRIDGE_LABEL]):
            _write_whatsapp_config(root, updates)
            for label in (() if resuming_owner else (WHATSAPP_NODE_LABEL,)):
                external_label = label_prefix + label
                started.append(external_label)
                try:
                    remaining = query_budget()
                    if remaining <= 0:
                        raise TimeoutError("activation_deadline_exceeded")
                    start_label(external_label, timeout=remaining)
                except Exception:
                    raise

            bridge_started = False
            while True:
                current = _status(
                    root, test_mode=test_mode, running_labels=running_labels,
                    running_jobs=(lambda timeout: running_jobs(min(timeout, query_budget()))) if running_jobs else None,
                    process_timeout=query_budget(),
                )
                state = _launch_state(root) or {}
                revoked_here = (state.get("activation_token") == activation_token
                                and state.get("last_error") == "disconnect_401_auth_invalidated")
                if current.get("auth_error") == "AUTH_REVOKED" or revoked_here:
                    raise InstallerError("AUTH_REVOKED", component="whatsapp", phase="activation", detail="logged_out", diagnostic=_connector_error(state))
                if state.get("activation_token") == activation_token and (state.get("status") in {"auth_invalidated", "blocked", "qr_required"} or state.get("status") == "stopping" and state.get("last_error")):
                    raise InstallerError("ENABLE_FAILED", component="whatsapp", phase="activation", detail=str(state.get("last_error") or state["status"]), diagnostic=_connector_error(state))
                owner_ready = (current.get("runtime_connected") and state.get("activation_token") == activation_token
                    and state.get("auth_generation") and state.get("auth_nonce"))
                if owner_ready and not bridge_started:
                    # The sole Node owner is authenticated, but the durable pending
                    # gate still blocks intake/backlog in both services.
                    persisted = _inspect_auth(root, test_mode=test_mode, timeout=min(10.0, query_budget()))
                    _write_whatsapp_config(root, _identity_config_updates(persisted, enabled=True))
                    external_label = label_prefix + WHATSAPP_BRIDGE_LABEL
                    started.append(external_label)
                    start_label(external_label, timeout=query_budget())
                    bridge_started = True
                    continue
                if owner_ready and current["pairing_state"] == "active" and bridge_started:
                    ready = current
                    if activation_token:
                        installed_imessage_control(root, "admission-commit", channel="whatsapp", token=activation_token, timeout=query_budget())
                    return "active", _status(root, test_mode=test_mode, running_labels=running_labels, running_jobs=running_jobs, process_timeout=query_budget())
                remaining = query_budget()
                if remaining <= 0:
                    raise TimeoutError("activation_unconfirmed")
                time.sleep(min(PAIR_POLL_SECONDS, remaining))
    except Exception as activation_error:
        rollback_components: set[str] = set()
        cleanup_deadline = time.monotonic() + max(0.0, rollback_timeout)
        observed = None
        try:
            observed = _admission_observation(root, 'whatsapp', cleanup_deadline, overrides=updates)
            committed = _committed_activation(observed, activation_token, ready, activation_deadline)
            if committed is not None:
                return 'active', committed
        except Exception:
            rollback_components.add('admission')
        if ready is not None and (observed is None or not observed['binding_matches'] or not observed['pending'] or observed['token'] != activation_token):
            raise _activation_failure(activation_error, 'whatsapp', restored=False, rollback=['admission']) from activation_error
        from .supervisor import available
        if available(root):
            try:
                _write_whatsapp_config(root, {"enabled": False})
            except Exception:
                rollback_components.add("messaging.toml")
        started_base = {
            label[len(label_prefix):] if label_prefix and label.startswith(label_prefix) else label
            for label in started
        }
        try:
            active_started = read_labels_before(cleanup_deadline, phase="rollback").intersection(started_base)
        except Exception:
            active_started = started_base
            rollback_components.add("launchagents")
        for label in reversed(started):
            base_label = label[len(label_prefix):] if label_prefix and label.startswith(label_prefix) else label
            if base_label not in active_started:
                continue
            try:
                remaining = max(0.0, cleanup_deadline - time.monotonic())
                if remaining <= 0:
                    raise TimeoutError("rollback_deadline_exceeded")
                stop_label(label, timeout=remaining)
            except Exception:
                rollback_components.add("launchagents")
        try:
            remaining_started = read_labels_before(cleanup_deadline, phase="rollback").intersection(started_base)
        except Exception:
            remaining_started = started_base
            rollback_components.add("launchagents")
        if remaining_started:
            rollback_components.add("launchagents")
        try:
            _write_whatsapp_config(root, config)
            if activation_token and observed and observed['binding_matches'] and observed['pending'] and observed['token'] == activation_token:
                remaining = cleanup_deadline-time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('rollback_deadline_exceeded')
                installed_imessage_control(root, "admission-abort", channel="whatsapp", token=activation_token, timeout=remaining)
            after = _admission_observation(root, 'whatsapp', cleanup_deadline)
            if after['pending'] or not after['binding_matches'] or observed is None or after['disabled'] != observed['disabled']:
                rollback_components.add('admission')
        except Exception:
            rollback_components.add("messaging.toml")
        if rollback_components:
            raise _activation_failure(activation_error, 'whatsapp', restored=False, rollback=list(rollback_components)) from activation_error
        if not _locks_free(_runtime_root(root), recover_dead=True):
            raise _activation_failure(activation_error, 'whatsapp', restored=False, rollback=['launchagents']) from activation_error
        if isinstance(activation_error, InstallerError) and activation_error.code == "AUTH_REVOKED":
            activation_error.restored = True
            raise activation_error
        raise _activation_failure(activation_error, 'whatsapp', restored=True, rollback=[]) from activation_error
    return "ENABLE_FAILED", {"pairing_state": "error", "session_id": paired_session_id}


def _disable_channel(
    root: Path,
    *,
    test_mode: bool,
    running_labels: Callable[[], list[str]],
    stop_label: Callable[[str], None],
    jobs_present: Callable[[float], list[str]] | None = None,
    timeout: float = 20.0,
) -> tuple[str, dict[str, Any]]:
    config = _safe_config(root)
    deadline = time.monotonic() + timeout
    def present():
        if jobs_present is not None:
            return _normalized_labels(test_mode, lambda: jobs_present(max(0.0, deadline-time.monotonic())))
        return _normalized_labels(test_mode, running_labels)
    initial_labels = present()
    whatsapp_labels = {WHATSAPP_NODE_LABEL, WHATSAPP_BRIDGE_LABEL}
    running = initial_labels.intersection(whatsapp_labels)
    installed_imessage_control(root, "admission-disable", channel="whatsapp")
    if not config["enabled"] and not running:
        return "already_disabled", {"channel": "whatsapp", "enabled": False}
    if config["enabled"]:
        _write_whatsapp_config(root, {"enabled": False})
    label_prefix = os.environ.get("ZEROSPACE_TEST_LABEL_PREFIX", "") if test_mode else ""
    for label in (WHATSAPP_BRIDGE_LABEL, WHATSAPP_NODE_LABEL):
        if label in running:
            try:
                if jobs_present is not None:
                    stop_label(label_prefix + label, timeout=max(0.0, deadline-time.monotonic()))
                else:
                    stop_label(label_prefix + label)
            except Exception:
                _err("transaction_failed", component=label, phase="disable")
    while True:
        remaining = present().intersection(whatsapp_labels)
        if not remaining:
            return "disabled", {"channel": "whatsapp", "enabled": False}
        if time.monotonic() >= deadline:
            _err("transaction_failed", component="whatsapp", phase="disable")
        time.sleep(PAIR_POLL_SECONDS)


def _new_session() -> dict[str, Any]:
    wall_start = datetime.now(timezone.utc)
    return {
        "schema_version": 1,
        "session_id": secrets.token_hex(16),
        "state": "starting",
        "pid": None,
        "started_at": wall_start.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "expires_at": (wall_start + timedelta(seconds=PAIRING_TTL_SECONDS)).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "qr_hash": None,
        "qr_path": None,
        "phone": None,
        "account_id": None,
        "verified_self_lid": None,
        "error_code": None,
    }


def _write_cancel(runtime_root: Path, session_id: str) -> None:
    path = _cancel_path(runtime_root)
    payload = {"session_id": session_id}
    encoded = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        current = _read_json_file(path)
        if current != payload:
            _err("pairing_not_ready", component="cancel", phase="signal")
        return
    try:
        os.write(fd, encoded)
        os.fsync(fd)
    finally:
        os.close(fd)
    _fsync_dir(path.parent)
    _private_file(path)


def _wait_for_start(runtime_root: Path, session_id: str, deadline: float) -> dict[str, Any] | None:
    terminal: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        session = _read_session(runtime_root)
        if not session or session.get("session_id") != session_id:
            return None
        if session["state"] == "qr_ready":
            return session
        if session["state"] in TERMINAL_SESSION_STATES:
            terminal = session
            return terminal
        if not _process_alive(session.get("pid")):
            return session
        time.sleep(PAIR_POLL_SECONDS)
    return terminal


def _wait_until_worker_stops(
    runtime_root: Path,
    session: dict[str, Any],
    timeout: float,
    *,
    child: subprocess.Popen[Any] | None = None,
) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if child is not None:
            child.poll()
        latest = _read_session(runtime_root)
        if latest and latest.get("session_id") == session.get("session_id"):
            session = latest
        if not _process_alive(session.get("pid")) and _locks_free(runtime_root):
            return True
        time.sleep(PAIR_POLL_SECONDS)
    if child is not None:
        child.poll()
    return not _process_alive(session.get("pid")) and _locks_free(runtime_root)


def _cancel_expired_live_session(
    root: Path,
    runtime_root: Path,
    session: dict[str, Any],
    *,
    test_mode: bool,
    running_labels: Callable[[], list[str]],
    running_jobs: Callable[[float], dict[str, int]] | None = None,
) -> tuple[str, dict[str, Any]]:
    session_id = session.get("session_id")
    if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id):
        _err("PAIRING_BUSY", phase="recovery", detail="expired_session_id_invalid")
    _write_cancel(runtime_root, session_id)
    if not _wait_until_worker_stops(runtime_root, session, PAIR_START_CLEANUP_SECONDS):
        _err("PAIRING_BUSY", phase="recovery", detail="expired_worker_cleanup_unconfirmed")
    latest = _read_session(runtime_root)
    if not latest or latest.get("session_id") != session_id:
        _err("PAIRING_BUSY", phase="recovery", detail="expired_session_changed")
    if latest.get("state") == "cleanup_failed":
        _err("PAIRING_CLEANUP_FAILED", phase="recovery")
    if latest.get("state") in ACTIVE_SESSION_STATES:
        if not _remove_qr_artifacts(runtime_root, latest):
            _err("PAIRING_CLEANUP_FAILED", phase="recovery", detail="expired_qr_cleanup_failed")
        latest.update({"state": "expired", "qr_path": None, "qr_hash": None, "error_code": "PAIRING_EXPIRED"})
        _write_session(runtime_root, latest)
    if latest.get("state") not in TERMINAL_SESSION_STATES or not _qr_is_absent(latest):
        _err("PAIRING_CLEANUP_FAILED", phase="recovery", detail="expired_worker_cleanup_incomplete")
    if latest.get("state") == "paired":
        auth = _inspect_auth(root, test_mode=test_mode)
        if not _session_identity_matches(latest, auth):
            _err("IDENTITY_UNAVAILABLE", phase="recovery")
        if not _remove_cancel(runtime_root, session_id):
            _err("PAIRING_CLEANUP_FAILED", phase="recovery", detail="expired_cancel_cleanup_failed")
        status = _status(root, test_mode=test_mode, running_labels=running_labels, running_jobs=running_jobs)
        status.update({"pairing_state": "paired", "phone": auth["phone"], "account_id": auth["account_id"]})
        return "already_paired", status
    if latest.get("state") in {"expired", "cancelled"}:
        if not _remove_cancel(runtime_root, session_id):
            _err("PAIRING_CLEANUP_FAILED", phase="recovery", detail="expired_cancel_cleanup_failed")
        _err("PAIRING_EXPIRED", phase="recovery")
    if not _remove_cancel(runtime_root, session_id):
        _err("PAIRING_CLEANUP_FAILED", phase="recovery", detail="expired_cancel_cleanup_failed")
    _err(str(latest.get("error_code") or "PAIRING_WORKER_FAILED"), phase="recovery")


def _wait_terminal(
    root: Path,
    session_id: str,
    *,
    test_mode: bool,
    timeout: float | None = None,
) -> dict[str, Any]:
    runtime_root = _runtime_root(root)
    initial = _read_session(runtime_root)
    if not initial or initial.get("session_id") != session_id:
        _err("pairing_not_ready", component="session", phase="wait", detail="session_id_mismatch")
    expires_at = initial.get("expires_at")
    try:
        expiry_wall = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        _err("pairing_not_ready", component="session", phase="wait")
    wait_seconds = timeout if timeout is not None else max(0.0, expiry_wall - time.time()) + PAIR_CLEANUP_TIMEOUT_SECONDS
    deadline = time.monotonic() + wait_seconds
    extended_expiry = None
    while time.monotonic() < deadline:
        session = _read_session(runtime_root)
        if not session or session.get("session_id") != session_id:
            _err("pairing_not_ready", component="session", phase="wait", detail="session_id_mismatch")
        if timeout is None and session["state"] == "syncing_history":
            # The worker moves the expiry to the end of the history synchronization once the device is paired.
            expiry = _session_expiry_wall(session)
            if expiry is not None and expiry != extended_expiry:  # only a worker that moved its expiry earns more time
                extended_expiry = expiry
                deadline = max(deadline, time.monotonic() + max(0.0, expiry - time.time()) + PAIR_CLEANUP_TIMEOUT_SECONDS)
        if session["state"] in TERMINAL_SESSION_STATES:
            if session["state"] == "cleanup_failed":
                _err("PAIRING_CLEANUP_FAILED", phase="wait")
            if _process_alive(session.get("pid")):
                time.sleep(PAIR_POLL_SECONDS)
                continue
            daemon_owns_locks = session["state"] == "paired" and _daemon_locks_match_state(runtime_root)
            if session["state"] == "paired" and (daemon_owns_locks or _locks_free(runtime_root)):
                if not _qr_is_absent(session):
                    _err("PAIRING_CLEANUP_FAILED", phase="wait")
                auth = _inspect_auth(root, test_mode=test_mode)
                if not _session_identity_current(root, session, auth, session_id):
                    _err("IDENTITY_UNAVAILABLE", phase="wait")
                return session
            if not _locks_free(runtime_root):
                time.sleep(PAIR_POLL_SECONDS)
                continue
            if not _qr_is_absent(session):
                _err("PAIRING_CLEANUP_FAILED", phase="wait")
            return session
        if time.monotonic() >= deadline:
            break
        time.sleep(PAIR_POLL_SECONDS)
    _err("PAIRING_CLEANUP_FAILED", phase="wait", detail="worker_cleanup_timeout")


def _start_pairing(
    root: Path,
    *,
    test_mode: bool,
    running_labels: Callable[[], list[str]],
    running_jobs: Callable[[float], dict[str, int]] | None = None,
    startup_timeout: float = PAIR_START_TIMEOUT_SECONDS,
    popen: Callable[..., subprocess.Popen[Any]] = subprocess.Popen,
) -> tuple[str, dict[str, Any]]:
    runtime_root = _runtime_root(root)
    config = _safe_config(root)
    labels = _normalized_labels(test_mode, running_labels)
    current_status = _status(root, test_mode=test_mode, running_labels=running_labels, running_jobs=running_jobs)
    if config["enabled"] or labels.intersection({WHATSAPP_NODE_LABEL, WHATSAPP_BRIDGE_LABEL}):
        _err("CHANNEL_NOT_DISABLED", phase="readiness")
    previous = _read_session(runtime_root)
    if previous and previous.get("state") in ACTIVE_SESSION_STATES and _process_alive(previous.get("pid")):
        if previous.get("state") in {"starting", "qr_ready", "restarting"} and not _session_deadline_is_valid(previous):
            return _cancel_expired_live_session(root, runtime_root, previous, test_mode=test_mode, running_labels=running_labels, running_jobs=running_jobs)
        started = _wait_for_start(runtime_root, previous["session_id"], time.monotonic() + startup_timeout)
        if started and started.get("state") == "qr_ready":
            if not _session_deadline_is_valid(started):
                return _cancel_expired_live_session(root, runtime_root, started, test_mode=test_mode, running_labels=running_labels, running_jobs=running_jobs)
            return "qr_ready", started
        if started and started.get("state") in TERMINAL_SESSION_STATES:
            previous = started
            if not _wait_until_worker_stops(runtime_root, previous, PAIR_START_CLEANUP_SECONDS):
                _err("PAIRING_CLEANUP_FAILED" if previous["state"] == "cleanup_failed" else "PAIRING_BUSY", phase="recovery")
            if previous["state"] == "expired":
                _err("PAIRING_EXPIRED", phase="recovery")
        if started and not _process_alive(started.get("pid")):
            if not _locks_free(runtime_root, recover_dead=True) or not _remove_qr_artifacts(runtime_root, started):
                _err("PAIRING_BUSY", phase="recovery")
        else:
            _write_cancel(runtime_root, previous["session_id"])
            if not _wait_until_worker_stops(runtime_root, previous, PAIR_START_CLEANUP_SECONDS):
                _err("PAIRING_START_TIMEOUT", phase="startup")
            _err("PAIRING_START_TIMEOUT", phase="startup")
    elif previous and _process_alive(previous.get("pid")):
        _err("PAIRING_BUSY", phase="recovery")

    if previous and _process_alive(previous.get("pid")):
        _err("PAIRING_BUSY", phase="recovery")
    if previous and previous.get("state") in TERMINAL_SESSION_STATES and not _wait_until_worker_stops(runtime_root, previous, PAIR_START_CLEANUP_SECONDS):
        _err("PAIRING_CLEANUP_FAILED" if previous["state"] == "cleanup_failed" else "PAIRING_BUSY", phase="recovery")
    if previous and previous.get("state") == "cleanup_failed":
        _err("PAIRING_CLEANUP_FAILED", phase="recovery")

    auth = _inspect_auth(root, test_mode=test_mode)
    if auth.get("error_code") and auth["error_code"] != "AUTH_REVOKED":
        _err(str(auth["error_code"]), phase="inspect")
    if auth.get("error_code") == "AUTH_REVOKED":
        # Disabled, dead session, and lock-free are checked before replacing only
        # the proven revoked generation. Queues/history/binding remain untouched.
        if previous and (not _qr_is_absent(previous) or _process_alive(previous.get("pid"))):
            _err("PAIRING_CLEANUP_FAILED", phase="recovery")
        auth = _renew_revoked_auth(root, test_mode=test_mode)
    if auth.get("registered"):
        bound_phone = _phone_from_jid(config.get("account_id"))
        if bound_phone and bound_phone != auth.get("phone"):
            _err("AUTH_BINDING_MISMATCH", phase="inspect")
        if not _locks_free(runtime_root, recover_dead=True):
            _err("PAIRING_BUSY", phase="inspect")
        return "already_paired", {**current_status, "pairing_state": "paired", "auth_verification": "local_only", "phone": auth["phone"], "account_id": auth["account_id"]}

    if previous:
        if _process_alive(previous.get("pid")):
            _err("PAIRING_BUSY", phase="recovery")
        if not _locks_free(runtime_root, recover_dead=True):
            _err("PAIRING_BUSY", phase="recovery")
        if not _remove_qr_artifacts(runtime_root, previous) or not _remove_cancel(runtime_root, previous["session_id"]):
            _err("PAIRING_CLEANUP_FAILED", phase="recovery")

    node = _node_path(root, test_mode=test_mode)
    script = root / "app" / "whatsapp_baileys" / "index.js"
    if not node.is_file() or not script.is_file():
        _err("pairing_not_ready", component="worker", phase="startup")
    _private_directory(_pairing_dir(runtime_root), create=True)
    session = _new_session()
    _write_session(runtime_root, session)
    env = _worker_env(root, test_mode=test_mode)
    # Monotonic clock origins are process/runtime specific on macOS.  Pass the
    # persisted wall expiry; Node converts its remaining budget to its own clock.
    env["ZEROSPACE_WHATSAPP_PAIRING_EXPIRES_AT"] = session["expires_at"]
    try:
        process = popen(
            [str(node), str(script), "--pair-agent-worker", "--session-id", session["session_id"]],
            cwd=str(root), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, start_new_session=True,
        )
    except (OSError, subprocess.SubprocessError):
        session.update({"state": "error", "error_code": "PAIRING_WORKER_START_FAILED"})
        _write_session(runtime_root, session)
        _err("pairing_not_ready", component="worker", phase="startup")
    latest = _read_session(runtime_root) or session
    latest["pid"] = process.pid
    _write_session(runtime_root, latest)
    started = _wait_for_start(runtime_root, session["session_id"], time.monotonic() + startup_timeout)
    if started and started.get("state") == "qr_ready":
        return "qr_ready", started
    if started and started.get("state") in TERMINAL_SESSION_STATES:
        return str(started["state"]), started
    _write_cancel(runtime_root, session["session_id"])
    if not _wait_until_worker_stops(runtime_root, started or latest, PAIR_START_CLEANUP_SECONDS, child=process):
        _err("PAIRING_START_TIMEOUT", phase="startup", detail="worker_cleanup_unconfirmed")
    _err("PAIRING_START_TIMEOUT", phase="startup")


def _cancel_pairing(root: Path, session_id: str, *, test_mode: bool, timeout: float = PAIR_CLEANUP_TIMEOUT_SECONDS) -> dict[str, Any]:
    runtime_root = _runtime_root(root)
    session = _read_session(runtime_root)
    if not session or session.get("session_id") != session_id:
        _err("pairing_not_ready", component="session", phase="cancel", detail="session_id_mismatch")
    if session.get("state") in TERMINAL_SESSION_STATES:
        if session["state"] == "cleanup_failed":
            _err("PAIRING_CLEANUP_FAILED", phase="cancel")
        if _process_alive(session.get("pid")) or not _locks_free(runtime_root):
            _err("PAIRING_BUSY", phase="cancel")
        if not _qr_is_absent(session):
            _err("PAIRING_CLEANUP_FAILED", phase="cancel")
        return session
    if session.get("state") not in ACTIVE_SESSION_STATES:
        _err("pairing_not_ready", component="session", phase="cancel")
    _write_cancel(runtime_root, session_id)
    return _wait_terminal(root, session_id, test_mode=test_mode, timeout=timeout)


def public_command(
    root: Path,
    operation: str,
    *,
    session_id: str | None,
    test_mode: bool,
    running_labels: Callable[[], list[str]],
    running_jobs: Callable[[float], dict[str, int]] | None = None,
    jobs_present: Callable[[float], list[str]] | None = None,
    startup_timeout: float = PAIR_START_TIMEOUT_SECONDS,
    start_label: Callable[[str], None] | None = None,
    stop_label: Callable[[str], None] | None = None,
) -> tuple[dict[str, Any], int]:
    if operation == "status":
        data = _status(root, test_mode=test_mode, running_labels=running_labels, running_jobs=running_jobs)
        if (root / "state/access.sqlite3").is_file():
            try:
                data.update(installed_imessage_control(root, "routing-attention", channel="whatsapp", timeout=3.0))
            except InstallerError:
                data["routing_attention"] = {"status": "unavailable"}
        return data, 0
    runtime_root = _runtime_root(root)
    if operation == "pair-start":
        with TransactionLock(root.parent):
            with _control_lock(runtime_root):
                # The initial CLI preflight is only a hint.  Recheck recovery
                # state while both locks are held so a journal created in the
                # window cannot be raced into a new pairing session.
                if pending_journals(root) or skills.repair_journal(root).exists():
                    _err("transaction_failed", component="transaction", phase="read", detail="recovery_required")
                status, data = _start_pairing(root, test_mode=test_mode, running_labels=running_labels, running_jobs=running_jobs, startup_timeout=startup_timeout)
        if status == "qr_ready":
            data["timeout_seconds"] = PAIRING_TTL_SECONDS
        return {"status": status, **data}, 34 if status in {"expired", "cancelled", "error", "cleanup_failed"} else 0
    if operation == "pair-wait":
        if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id):
            _err("USAGE", component="session_id", phase="parse")
        terminal = _wait_terminal(root, session_id, test_mode=test_mode)
        if terminal["state"] == "paired":
            result = {
                "pairing_state": "paired",
                "phone": terminal["phone"],
                "account_id": terminal["account_id"],
                "verified_self_lid": terminal.get("verified_self_lid"),
                "auth_registered": True,
            }
            history = {key[len("history_"):]: terminal[key] for key in sorted(HISTORY_SESSION_FIELDS) if key in terminal}
            if history:
                result["history"] = history
            return result, 0
        return {"pairing_state": terminal["state"], "error_code": terminal.get("error_code")}, 34
    if operation == "pair-cancel":
        if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id):
            _err("USAGE", component="session_id", phase="parse")
        with TransactionLock(root.parent):
            with _control_lock(runtime_root):
                terminal = _cancel_pairing(root, session_id, test_mode=test_mode)
        return {"pairing_state": terminal["state"], "session_id": session_id, "error_code": terminal.get("error_code")}, 0
    if operation == "enable":
        if start_label is None or stop_label is None:
            _err("transaction_failed", component="launchagents", phase="activation")
        with TransactionLock(root.parent):
            with _control_lock(runtime_root):
                try:
                    status, data = _enable_channel(
                        root,
                        test_mode=test_mode,
                        session_id=session_id,
                        running_labels=running_labels,
                        start_label=start_label,
                        stop_label=stop_label,
                        running_jobs=running_jobs,
                        jobs_present=jobs_present,
                    )
                except InstallerError as error:
                    cause = error.activation_error or error
                    if cause.diagnostic is None:
                        try:
                            cause.diagnostic = _connector_error(_launch_state(root))
                        except InstallerError:
                            pass  # Preserve the original failure if evidence is unreadable.
                    raise
        return {"status": status, **data}, 0
    if operation == "disable":
        if stop_label is None:
            _err("transaction_failed", component="launchagents", phase="disable")
        with TransactionLock(root.parent):
            with _control_lock(runtime_root):
                status, data = _disable_channel(
                    root,
                    test_mode=test_mode,
                    running_labels=running_labels,
                    stop_label=stop_label,
                    jobs_present=jobs_present,
                )
        return {"status": status, **data}, 0
    if operation == "unlink":
        if stop_label is None:
            _err("transaction_failed", component="launchagents", phase="unlink")
        with TransactionLock(root.parent):
            with _control_lock(runtime_root):
                if pending_journals(root) or skills.repair_journal(root).exists():
                    _err("transaction_failed", component="transaction", phase="read", detail="recovery_required")
                _disable_channel(root, test_mode=test_mode, running_labels=running_labels, stop_label=stop_label, jobs_present=jobs_present)
                status, data = _unlink_whatsapp(root, test_mode=test_mode)
        if status in {"unlinked", "already_unlinked"}:                # the revoked account's address leaves the Zero card; pause (disable) never does
            try:
                forgotten = installed_imessage_control(root, "card-forget", channel="whatsapp", timeout=20.0)
                data["card"] = "forgotten" if isinstance(forgotten, dict) and forgotten.get("status") == "forgotten" else "unconfirmed"
            except Exception:
                data["card"] = "unconfirmed"
        return {"status": status, **data}, 35 if status == "remote_uncertain" else 0
    _err("USAGE", component="channel", phase="parse")


IMESSAGE_LABEL = "com.alohapeople.zerospace.imessage"


def _explicit_send_available(root: Path, channel: str, config: Any, policy: dict, *, test_mode: bool):
    """Private callback in the existing runtime child, only for a new send."""
    from .cli import _channel_jobs

    def running_jobs(timeout):
        return _channel_jobs(root, test_mode=test_mode, timeout=timeout)

    if channel == "imessage":
        jobs = _channel_job_pids(test_mode, running_jobs, 10.0)
        return jobs.get(IMESSAGE_LABEL, 0) > 0
    deadline = time.monotonic() + 20.0
    identity = _safe_config(root)
    if (not identity["enabled"] or identity["account_id"] != config.whatsapp.account_id
            or _runtime_root(root).resolve() != Path(config.whatsapp.runtime_root).resolve()):
        return False
    credential_file = _runtime_root(root) / "auth/state.json"

    def credential_identity():
        try:
            return _config_stat(credential_file.lstat())
        except FileNotFoundError:
            return None

    checked = credential_identity()
    auth = _inspect_auth(root, test_mode=test_mode)
    if credential_identity() != checked:
        return False
    remaining = deadline - time.monotonic()
    if remaining <= 0 or auth.get("error_code"):
        return False
    jobs = _channel_job_pids(test_mode, running_jobs, remaining)
    bridge_pid = jobs.get(WHATSAPP_BRIDGE_LABEL, 0)

    def still_available(current_policy):
        # Re-observe the live owner and account immediately before enqueue.
        # This witness is used only by this send, never by a later command.
        current_auth = auth
        observed = credential_identity()
        if observed != checked:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            current_auth = _inspect_auth(root, test_mode=test_mode, timeout=min(10.0, remaining))
            if current_auth.get("error_code") or credential_identity() != observed:
                return False
        state, _, connected = _whatsapp_transport(root, identity, current_auth, jobs)
        return (connected and _process_alive(bridge_pid)
                and (not state.get("activation_token") or bool(current_policy)))

    return still_available if still_available(policy) else False


def _explicit_recovery_id(arguments: dict[str, Any]) -> str | None:
    """Validate correlation fields for reporting only, never for admission."""
    calling = arguments.get("calling_thread_id")
    thread = arguments.get("thread_id")
    request = arguments.get("request_id")
    if calling and thread and calling != thread:
        return None
    for value in (thread or calling, request):
        if not isinstance(value, str) or not value.strip() or value != value.strip() or any(ord(c) < 32 for c in value):
            return None
    return request


def _explicit_response_valid(value: Any, operation: str, arguments: dict[str, Any]) -> bool:
    if not isinstance(value, dict):
        return False
    success = {"send": ("queued", "existing"), "delivery": ("delivery",), "reconcile-send": ("existing",)}
    if value.get("status") in success[operation]:
        return (value.get("request_id") == arguments.get("request_id")
                and value.get("channel") == arguments.get("channel")
                and isinstance(value.get("queue_id"), str)
                and re.fullmatch(r"exp-[0-9a-f]{64}", value["queue_id"]) is not None
                and value.get("delivery_status") in ("PENDING", "SENDING", "SENT", "ERROR", "UNCERTAIN"))
    return value.get("status") in ("rejected", "publication_unconfirmed") and isinstance(value.get("error_code"), str)


def _resident_directed_send(root: Path, **arguments: Any) -> dict[str, Any]:
    """Submit once from the native CLI, retaining the original ID on a lost reply."""
    from .app_host import lifetime_module
    try:
        from . import channel_admission
    except ImportError as exc:
        if "channel_admission" not in str(exc):
            raise
        from zerospace_messaging import channel_admission

    channel = arguments["channel"]
    context = lifetime_module().current()
    operation = "send"
    try:
        payload = {key: value for key, value in arguments.items() if key != "channel"}
        value = channel_admission.request(root, channel, payload, context=context,
                                          codex_home=os.environ.get("CODEX_HOME"))
    except channel_admission.AdmissionUnavailable:
        if context is None:
            return {"status": "rejected", "error_code": "channel_unavailable"}
        operation = "reconcile-send"
        try:
            # Nothing in this invocation was released. A previous invocation
            # may nevertheless have admitted the same request. Match its
            # persisted intent in the native read-only control; never send.
            value = (None if context.stop_event.is_set() else
                     installed_imessage_control(root, operation, **arguments))
        except InstallerError as exc:
            if exc.code not in {"preflight_failed", "NATIVE_CLEANUP_UNCONFIRMED"}:
                raise
            value = None  # The prior publication could not be established.
    except channel_admission.AdmissionUnconfirmed:
        value = None
    if _explicit_response_valid(value, operation, arguments):
        if value["status"] in {"queued", "existing"}:
            delivery = value["delivery_status"]
            if delivery == "ERROR":
                # The transport's persisted error is authoritative, not an
                # inference from timeout or a missing acknowledgement.
                value = {**value, "error_code": value.get("error") or delivery}
            elif delivery != "SENT":
                value = {**value, "error_code": "delivery_unconfirmed"}
        return value
    if request := _explicit_recovery_id(arguments):
        return {"status": "publication_unconfirmed", "error_code": "publication_unconfirmed",
                "channel": channel, "request_id": request}
    _err("preflight_failed", component=channel, phase="send",
         detail="installed_runtime_unavailable_or_resolution_rejected")


def installed_imessage_control(root: Path, operation: str, *, timeout: float | None = 60.0, **arguments: Any) -> dict[str, Any]:
    """Run the installed control and carry native cleanup across the second Python."""
    from .app_host import lifetime_module
    native = lifetime_module()
    context = native.current()
    executable = root / "app" / "venv" / "bin" / "python"
    explicit = operation in {"send", "delivery", "reconcile-send"}
    setup = "import json,sys;from pathlib import Path;sys.path.insert(0,sys.argv[1]);"
    setup += ("from zerospace_messaging.channel_send import installed_channel_request as control;" if explicit else
              "from zerospace_messaging.channel_control import installed_imessage_control as control;")
    call = "control(Path(sys.argv[2]),sys.argv[3],**json.loads(sys.argv[4]))"
    if operation == "send":
        # Same validated installer zipapp and app runtime, in one existing child.
        # Load its readiness predicate only if the requested ID is not in the queue.
        setup += """
root = Path(sys.argv[2])
arguments = json.loads(sys.argv[4])
test_mode = arguments.pop("test_mode")
def available(config, policy):
    sys.path.append(str(root/"app/zerospace_installer.pyz"))
    from zerospace_installer.channel_admin import _explicit_send_available
    return _explicit_send_available(root, arguments["channel"], config, policy, test_mode=test_mode)
"""
        call = "control(root,'send',public_send_available=available,**arguments)"
    if context is not None:
        script = setup + "from zerospace_messaging.native_lifetime import run_attached;print(json.dumps(run_attached(lambda:" + call + ")))"
    else:
        script = setup + "print(json.dumps(" + call + "))"
    command = [str(executable), "-B", "-X", "pycache_prefix=/dev/null", "-I", "-s", "-E", "-c", script,
               str(root / "app" / "src"), str(root), operation, json.dumps(arguments)]
    started = time.monotonic()
    cause, child_exit = "unclassified", None
    start_released = False

    def observe_start_release():
        nonlocal start_released
        start_released = True

    def cleanup_unconfirmed():
        diagnostic = None
        if context is not None:
            context.mark_unclean("child_cleanup_unconfirmed")
            if operation == "send" and start_released and (request := _explicit_recovery_id(arguments)):
                diagnostic = {"publication_request_id": request}
        _err("NATIVE_CLEANUP_UNCONFIRMED", component="imessage", phase=operation, diagnostic=diagnostic)

    try:
        limit = None if explicit else 1024 * 1024
        if context is not None:
            if context.root != root.resolve(strict=True):
                raise native.NativeProtocolError("native_control_root_mismatch")
            try:
                result = native.run_child(command, context=context, timeout=timeout, max_stdout=limit,
                                          **({"on_start_released": observe_start_release} if operation == "send" else {}))
            except Exception as exc:
                # The child can run before READY is observed. A failure from
                # this runner after START must not be reported as prelaunch.
                if start_released and not (isinstance(exc, subprocess.TimeoutExpired) and context.clean):
                    cleanup_unconfirmed()
                raise
        elif operation in {"internal-conversations", "internal-read", "internal-confirm", "internal-send", "internal-status", "message-send"}:
            result = native.receipt_command(command)
        else:
            result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                    timeout=max(0.001, timeout) if timeout is not None else None, check=False)
        if result.returncode != 0:
            cause, child_exit = "child_exit", result.returncode
            raise ValueError("installed channel operation failed")
        if limit is not None and len(result.stdout) > limit:
            cause = "output_limit"
            raise ValueError("installed channel operation failed")
        value = json.loads(result.stdout)
        valid = _explicit_response_valid(value, operation, arguments) if explicit else isinstance(value, dict)
        if not valid:
            cause = "invalid_response"
            if context is not None:
                context.mark_unclean("child_protocol_invalid")
            raise ValueError("invalid installed response")
        return value
    except (native.NativeCleanupUnconfirmed, native.NativeProtocolError):
        cleanup_unconfirmed()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if context is not None and isinstance(exc, (json.JSONDecodeError, UnicodeError)):
            context.mark_unclean("child_protocol_invalid")
        if isinstance(exc, subprocess.TimeoutExpired):
            cause = "timeout"
        elif isinstance(exc, OSError):
            cause = "process_unavailable"
        elif isinstance(exc, (json.JSONDecodeError, UnicodeError)):
            cause = "invalid_json"
        elif type(exc) is ValueError and exc.args == ("invalid_child_timeout",):
            cause = "invalid_timeout"
        # A cleanly reaped child can still have published before losing its
        # response. Correlate that uncertainty only when the send could run.
        if (operation == "send" and (context is None or start_released)
                and cause in {"child_exit", "timeout", "invalid_json", "invalid_response"}
                and (request := _explicit_recovery_id(arguments))):
            return {"status": "publication_unconfirmed", "error_code": "publication_unconfirmed",
                    "channel": arguments.get("channel"), "request_id": request}
        _err("preflight_failed", component="imessage", phase=operation,
             detail="installed_runtime_unavailable_or_resolution_rejected", diagnostic={
                 "cause": cause, "budget_ms": diagnostic_milliseconds(timeout, 20000),
                 "elapsed_ms": diagnostic_milliseconds(time.monotonic() - started, 120000),
                 "child_exit": child_exit})


def explicit_command(root: Path, operation: str, *, channel: str, request_id: str, thread_id: str | None = None,
                     text: str = "", attachments: list[str] | None = None, expected_binding=None, expected_files=None,
                     target: dict[str, str] | None = None, test_mode: bool = False, **_callbacks: Any) -> tuple[dict[str, Any], int]:
    if operation not in {"send", "delivery"} or channel not in {"imessage", "whatsapp"}:
        _err("USAGE", component="channel", phase="parse")
    scope = dict(channel=channel, request_id=request_id, thread_id=thread_id, calling_thread_id=os.environ.get("CODEX_THREAD_ID"))
    if operation == "delivery":
        data = installed_imessage_control(root, operation, **scope)
    else:
        with TransactionLock(root.parent, mode="SH"):
            if pending_journals(root) or skills.repair_journal(root).exists():
                _err("transaction_failed", component="transaction", phase="read", detail="recovery_required")
            send_arguments = dict(**scope, text=text, attachments=attachments or [],
                                  expected_binding=expected_binding, expected_files=expected_files, target=target)
            data = (_resident_directed_send(root, **send_arguments) if target is not None else
                    installed_imessage_control(root, operation, timeout=None, test_mode=test_mode, **send_arguments))
    return data, 34 if data.get("error_code") else 0


def card_command(root: Path, *, channel: str, thread_id: str | None = None, **_callbacks: Any) -> tuple[dict[str, Any], int]:
    """Zero contact card: the installed runtime derives it, remembers delivered versions and says what to send next (existing "channel send")."""
    if channel not in {"imessage", "whatsapp"}:
        _err("USAGE", component="channel", phase="parse")
    with TransactionLock(root.parent):
        if pending_journals(root) or skills.repair_journal(root).exists():
            _err("transaction_failed", component="transaction", phase="read", detail="recovery_required")
        data = installed_imessage_control(root, "card", channel=channel, thread_id=thread_id, calling_thread_id=os.environ.get("CODEX_THREAD_ID"), timeout=60.0)
    return data, 34 if data.get("error_code") else 0


def binding_command(root: Path, *, identity: str | None = None, **_callbacks: Any) -> tuple[dict[str, Any], int]:
    """First iMessage binding. Without options it only discovers (read-only); with an identity it writes messaging.toml through the validated atomic
    edit. It never enables the channel; first_exchange_required means the user must first send one message to themselves in Messages."""
    if identity is None:
        data = installed_imessage_control(root, "binding-discover", timeout=20.0)
        return data, 0
    with TransactionLock(root.parent):
        if pending_journals(root) or skills.repair_journal(root).exists():
            _err("transaction_failed", component="transaction", phase="read", detail="recovery_required")
        data = installed_imessage_control(root, "binding-set", overrides={"identity": identity}, timeout=20.0)
    return data, 34 if data.get("error_code") else 0


def destination_command(root: Path, operation: str, *, proactive_recipient: str | None = None, clear_proactive_recipient: bool = False,
                        self_aliases: list[str] | None = None, **_callbacks: Any) -> tuple[dict[str, Any], int]:
    """iMessage identities and proactive destination, through the installed runtime's validated atomic edit. 'identities' and a destination call
    without options only read; with options it writes messaging.toml (nothing else). Exact values are the user's own and are meant for the local,
    authorised consultation only."""
    if operation == "identities":
        return installed_imessage_control(root, "identities", timeout=20.0), 0
    if operation != "destination":
        _err("USAGE", component="channel", phase="parse")
    if proactive_recipient is None and not clear_proactive_recipient and not self_aliases:
        return installed_imessage_control(root, "destinations-show", timeout=20.0), 0
    with TransactionLock(root.parent):
        if pending_journals(root) or skills.repair_journal(root).exists():
            _err("transaction_failed", component="transaction", phase="read", detail="recovery_required")
        data = installed_imessage_control(root, "destinations-set", timeout=30.0, overrides={
            "proactive_recipient": proactive_recipient, "clear_proactive_recipient": clear_proactive_recipient, "self_aliases": self_aliases})
    return data, 34 if data.get("error_code") else 0


def _write_imessage_enabled(root: Path, enabled: bool) -> None:
    with _messaging_config_guard(root):
        _write_imessage_enabled_locked(root, enabled)


def _write_imessage_enabled_locked(root: Path, enabled: bool) -> None:
    path = root / "config" / "messaging.toml"
    before_info = _private_file(path)
    before = path.read_bytes()
    document = tomllib.loads(before.decode("utf-8"))
    expected = copy.deepcopy(document)
    expected["channels"]["imessage"]["enabled"] = enabled
    after = _replace_config_values(before.decode("utf-8"), {"enabled": enabled}, channel="imessage").encode("utf-8")
    if tomllib.loads(after.decode("utf-8")) != expected:
        _err("preflight_failed", component="imessage", phase="config")
    temp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp")
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os,"O_NOFOLLOW",0), 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(after); handle.flush(); os.fsync(handle.fileno())
        if _config_stat(_private_file(path)) != _config_stat(before_info) or path.read_bytes() != before:
            _err("preflight_failed", component="imessage", phase="drift")
        os.replace(temp, path)
        _fsync_dir(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def imessage_command(root: Path, operation: str, *, test_mode: bool, running_labels: Callable[[], list[str]],
                     running_jobs: Callable[[float], dict[str, int]] | None = None,
                     jobs_present: Callable[[float], list[str]] | None = None,
                     start_label: Callable[[str], None] | None = None, stop_label: Callable[[str], None] | None = None,
                     message_id: str | None = None, decision: str | None = None, expected_token: str | None = None) -> tuple[dict[str, Any], int]:
    if operation == "resolve":
        with TransactionLock(root.parent):
            if pending_journals(root) or skills.repair_journal(root).exists():
                _err("transaction_failed", component="transaction", phase="read", detail="recovery_required")
            return installed_imessage_control(root, "resolve", message_id=message_id, decision=decision, expected_token=expected_token), 0
    if operation not in {"status", "enable", "disable"}:
        _err("USAGE", component="imessage", phase="parse")
    enable_timeout = 20.0
    def enable_budget():
        remaining = enable_deadline - time.monotonic()
        if remaining <= 0:
            _err('ENABLE_FAILED', component='imessage', phase='activation', detail='activation_deadline_exceeded')
        return remaining
    def service_running():
        prefix = os.environ.get("ZEROSPACE_TEST_LABEL_PREFIX", "") if test_mode else ""
        if running_jobs:
            jobs = running_jobs(min(10.0, enable_budget()) if operation == 'enable' else 10.0)
            return jobs.get(prefix + IMESSAGE_LABEL, jobs.get(IMESSAGE_LABEL, 0)) > 0
        labels = running_labels()
        return IMESSAGE_LABEL in labels or prefix + IMESSAGE_LABEL in labels
    def inspect():
        nonlocal enable_deadline
        data = installed_imessage_control(root, "inspect", **({'timeout':enable_timeout} if operation == 'enable' else {}))
        enable_deadline = time.monotonic() + enable_timeout
        # A runtime that predates the split reports one combined availability.
        data.setdefault("local_readiness", data["availability"])
        running = service_running()
        parked = legacy_parked_summary(root / "state" / "imessage")
        if parked:
            data["legacy_parked"] = parked
        data.update(service_running=running, status="activation_pending" if data.get("activation_pending") else "disable_pending" if data.get("explicit_disabled") and data["enabled"] else "disabled" if not data["enabled"] else ("attention_required" if data.get("attention_count") else "enabled" if running and data["local_readiness"]["status"] == "available" else "unavailable"))
        return data
    stop_deadline = time.monotonic() + 120.0
    enable_deadline: float
    def service_present():
        return (IMESSAGE_LABEL in _normalized_labels(test_mode, lambda: jobs_present(min(10.0, enable_budget() if operation == 'enable' else max(0.0, stop_deadline-time.monotonic()))))
                if jobs_present is not None else service_running())
    if operation == "status":
        return inspect(), 0
    with TransactionLock(root.parent):
        if pending_journals(root) or skills.repair_journal(root).exists():
            _err("transaction_failed", component="transaction", phase="read", detail="recovery_required")
        data = inspect()
        before_enabled = data["enabled"]
        before_running = data["service_running"]
        before_present = service_present()
        if operation == "disable":
            if stop_label is None:
                _err("transaction_failed", component="imessage", phase="disable")
            installed_imessage_control(root, "admission-disable")
            from .supervisor import available
            if available(root):
                _write_imessage_enabled(root, False)
            if before_present:
                if jobs_present is not None:
                    stop_label(IMESSAGE_LABEL, timeout=max(0.0, stop_deadline-time.monotonic()))
                else:
                    stop_label(IMESSAGE_LABEL)
                if service_present():
                    _err("transaction_failed", component="imessage", phase="disable", detail="stop_unconfirmed")
            _write_imessage_enabled(root, False)
            return {**data, "enabled": False, "service_running": False, "status": "disabled"}, 0
        if data["local_readiness"]["status"] != "available" or start_label is None or stop_label is None:
            _err("preflight_failed", component="imessage", phase="enable", detail=data["local_readiness"].get("reason") or "unavailable")
        if before_enabled and before_running and not data.get("activation_pending") and not data.get("explicit_disabled"):
            return data, 0
        if before_present and not before_running:
            _err("ENABLE_FAILED", component="launchagents", phase="readiness", detail="present_unhealthy")
        activation_token = secrets.token_hex(16)
        native = False
        ready = None
        try:
            candidate = installed_imessage_control(root, "admission-prepare", token=activation_token,
                                                   overrides={"activation_hold": True}, timeout=enable_budget())
            activation_token = candidate.get("token")
            with _service_start_permission(root, [] if before_running else [IMESSAGE_LABEL]) as native:
                _write_imessage_enabled(root, True)
                if not before_running:
                    if native:
                        # The supervisor's startup window begins after preflight and admission preparation.
                        enable_deadline = time.monotonic() + enable_timeout
                        start_label(IMESSAGE_LABEL, timeout=enable_budget())
                    else:
                        start_label(IMESSAGE_LABEL)
                running = service_running()
                while native and not running and time.monotonic() < enable_deadline:
                    time.sleep(min(.05, enable_budget()))
                    running = service_running()
                if not running:
                    raise RuntimeError("startup unconfirmed")
                final = {**data, "enabled": True, "service_running": True,
                         "status": "attention_required" if data.get("attention_count") else "enabled"}
                if activation_token:
                    ready = final
                    installed_imessage_control(root, "admission-commit", token=activation_token, timeout=enable_budget())
                    observed = _admission_observation(root, 'imessage', enable_deadline)
                    if (not observed['binding_matches'] or observed['pending'] or observed['disabled']
                            or observed['committed_token'] != activation_token):
                        raise RuntimeError("admission unconfirmed")
                final.update(activation_pending=False, explicit_disabled=False)
                return final, 0
        except Exception as activation_error:
            activation_deadline = enable_deadline
            enable_deadline = time.monotonic() + 5.0
            rollback = []
            observed = None
            try:
                observed = _admission_observation(root, 'imessage', enable_deadline)
                committed = _committed_activation(observed, activation_token, ready, activation_deadline)
                if committed is not None:
                    committed['status'] = 'attention_required' if committed.get('attention_count') else 'enabled'
                    return committed, 0
            except Exception:
                rollback.append('admission')
            if before_running:
                # A resumed owner keeps its gate for retry; aborting it could open intake.
                raise _activation_failure(activation_error, 'imessage', restored=False, rollback=['admission']) from activation_error
            if ready is not None and (observed is None or not observed['binding_matches'] or not observed['pending'] or observed['token'] != activation_token):
                raise _activation_failure(activation_error, 'imessage', restored=False, rollback=['admission']) from activation_error
            from .supervisor import available
            if available(root) and not before_running:
                try:
                    _write_imessage_enabled(root, False)
                except Exception:
                    rollback.append("messaging.toml")
            if not before_running:
                try:
                    stop_label(IMESSAGE_LABEL, **({'timeout':enable_budget()} if native else {}))
                    if service_present():
                        rollback.append("launchagents")
                except Exception: rollback.append("launchagents")
            try:
                _write_imessage_enabled(root, before_enabled)
                if activation_token and observed and observed['binding_matches'] and observed['pending'] and observed['token'] == activation_token:
                    installed_imessage_control(root, "admission-abort", token=activation_token, timeout=enable_budget())
                after = _admission_observation(root, 'imessage', enable_deadline)
                if after['pending'] or not after['binding_matches'] or observed is None or after['disabled'] != observed['disabled']:
                    rollback.append('admission')
            except Exception: rollback.append("messaging.toml")
            raise _activation_failure(activation_error, 'imessage', restored=not rollback, rollback=rollback) from activation_error
