from __future__ import annotations

import json
import hashlib
import errno
from dataclasses import dataclass
from datetime import datetime
import selectors
import signal
import time
import os
from pathlib import Path
import plistlib
import re
import stat
import subprocess
import tomllib
import wave
from typing import Any

from .errors import InstallerError, fail
from .metadata import audio_component_declared, read_metadata, sha256_file, tree_digest


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def _result(check: str, status: str, code: str, detail: str = "") -> dict[str, str]:
    return {"check": check, "status": status, "code": code, "detail": detail}


def _keep_awake_check(agents_dir: Path, test_mode: bool) -> dict[str, str]:
    """The keep-awake agent stops idle sleep, which would silence the channels."""
    from .app_host import keep_awake_label, validate_keep_awake_plist
    label = keep_awake_label()
    path = agents_dir / f"{label}.plist"
    if not path.exists():
        return _result("keep-awake", "warn", "keep_awake_missing", "caffeinate agent is not installed")
    try:
        validate_keep_awake_plist(path)
    except InstallerError:
        return _result("keep-awake", "fail", "preflight_failed", "caffeinate agent plist is invalid")
    launchctl = os.environ.get("ZEROSPACE_TEST_LAUNCHCTL", "/bin/launchctl") if test_mode else "/bin/launchctl"
    try:
        running = subprocess.run([launchctl, "print", f"gui/{os.getuid()}/{label}"], capture_output=True, timeout=10, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        running = False
    return _result("keep-awake", "pass" if running else "warn", "OK" if running else "keep_awake_not_running")


def _contained_file(path: Path, root: Path) -> bool:
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(root.resolve(strict=True))
        return resolved.is_file()
    except (OSError, ValueError):
        return False


def ffmpeg_capability(executable: Path, workspace: Path) -> None:
    import tempfile
    with tempfile.TemporaryDirectory(prefix="ffmpeg-probe-", dir=workspace) as directory:
        _ffmpeg_capability(executable, Path(directory))


def _ffmpeg_capability(executable: Path, workspace: Path) -> None:
    source = workspace / "ffmpeg-input.wav"
    output = workspace / "ffmpeg-output.wav"
    with wave.open(str(source), "wb") as audio:
        audio.setnchannels(2)
        audio.setsampwidth(2)
        audio.setframerate(48_000)
        audio.writeframes(b"\0\0\0\0" * 4_800)
    command = [
        str(executable), "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(source),
        "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(output),
    ]
    try:
        result = subprocess.run(command, capture_output=True, timeout=30, check=False)
        with wave.open(str(output), "rb") as audio:
            valid = result.returncode == 0 and audio.getframerate() == 16_000 and audio.getnchannels() == 1 and audio.getsampwidth() == 2
    except (OSError, subprocess.SubprocessError, wave.Error, EOFError):
        valid = False
    if not valid:
        fail("FFMPEG_CAPABILITY_INVALID", component="ffmpeg", phase="preflight")


def channel_state(root: Path) -> tuple[bool, bool]:
    config_path = root / "config" / "messaging.toml"
    try:
        with config_path.open("rb") as handle:
            config = tomllib.load(handle)
        channels = config["channels"]
        imessage = channels["imessage"]["enabled"]
        whatsapp = channels["whatsapp"]["enabled"]
        if not isinstance(imessage, bool) or not isinstance(whatsapp, bool):
            raise ValueError
        return imessage, whatsapp
    except (OSError, KeyError, TypeError, ValueError, tomllib.TOMLDecodeError):
        fail("preflight_failed", component="messaging.toml", phase="preflight", detail="configuration invalid")


def operational_checks(root: Path) -> list[dict[str, str]]:
    try:
        with (root / "config/messaging.toml").open("rb") as handle:
            config = tomllib.load(handle)
        imessage = config["channels"]["imessage"]["enabled"]
        whatsapp = config["channels"]["whatsapp"]["enabled"]
        if not isinstance(imessage, bool) or not isinstance(whatsapp, bool):
            raise ValueError
    except (OSError, KeyError, TypeError, ValueError, tomllib.TOMLDecodeError):
        return [_result("channel-readiness", "fail", "preflight_failed")]
    checks: list[dict[str, str]] = []
    if whatsapp:
        auth = root / "state/whatsapp/auth"
        valid = auth.is_dir() and not auth.is_symlink() and _mode(auth) == 0o700
        checks.append(_result("whatsapp-auth", "pass" if valid else "fail", "OK" if valid else "pairing_not_ready"))
    else:
        checks.append(_result("whatsapp-auth", "pass", "not_configured", "channel disabled"))
    if imessage:
        database = Path(config["channels"]["imessage"]["source"]["chat_db_path"])
        valid = database.is_file() and os.access(database, os.R_OK)
        checks.append(_result("imessage-database", "pass" if valid else "fail", "OK" if valid else "preflight_failed"))
    else:
        checks.append(_result("imessage-database", "pass", "not_configured", "channel disabled"))
    if imessage or whatsapp:
        test_mode = os.environ.get("ZEROSPACE_INSTALL_TEST_MODE") == "1"
        relay_probe = os.environ.get("ZEROSPACE_TEST_RELAY_PROBE") if test_mode else None
        app_probe = os.environ.get("ZEROSPACE_TEST_APP_SERVER_PROBE") if test_mode else None
        try:
            if relay_probe:
                relay_valid = subprocess.run([relay_probe], capture_output=True, timeout=5, check=False).returncode == 0
            else:
                relay = Path(config["messaging"]["relay_socket_path"])
                relay_valid = relay.exists()
            if app_probe:
                app_valid = subprocess.run([app_probe], capture_output=True, timeout=5, check=False).returncode == 0
            else:
                from .channel_admin import installed_imessage_control
                try:
                    app_valid = installed_imessage_control(root, "availability").get("status") == "available"
                except InstallerError:
                    app_valid = False
        except (OSError, KeyError, TypeError, subprocess.SubprocessError):
            relay_valid = app_valid = False
        checks.append(_result("relay", "pass" if relay_valid else "warn", "OK" if relay_valid else "relay_unavailable"))
        checks.append(_result("app-server", "pass" if app_valid else "warn", "OK" if app_valid else "app_server_unavailable"))
    else:
        checks.append(_result("relay", "pass", "not_configured", "channels disabled"))
        checks.append(_result("app-server", "pass", "not_configured", "channels disabled"))
    return checks


_LEGACY_TERMINAL_STATUSES = {"completed", "settled"}


def _is_unattempted_imessage_capture(record: dict[str, Any], key: str) -> bool:
    """Recognize the existing durable capture contract, never a legacy send."""
    if record.get("channel") != "imessage" or record.get("delivery_mode") is not None or record.get("dispatch_attempted") is not False:
        return False
    if record.get("status") not in {"captured", "ignored_echo", "ignored_disabled", "attention_required"}:
        return False
    if record.get("status") == "attention_required" and record.get("attention_reason") != "echo_ambiguous":
        return False
    if record.get("status") == "ignored_disabled" and record.get("attention_reason") not in {None, "disabled_interval"}:
        return False
    if record.get("status") not in {"attention_required", "ignored_disabled"} and record.get("attention_reason") is not None:
        return False
    attempted_fields = ("nonce", "request_id", "baseline_turn_id", "event_baseline_turn_id", "commentary_rollout_path", "event_cursor", "turn_id", "causal_item_id", "first_commentary_item_id", "first_publication_key", "final_publication_key", "first_item_id", "final_item_id", "final_answer", "agent_completed_turn_id", "dispatch_payload", "ack", "dispatch_uncertain_reason", "correlation_started_at")
    if any(record.get(field) is not None for field in attempted_fields if not (field == "dispatch_payload" and record.get("status") == "ignored_disabled")):
        return False
    source, snapshot = record.get("source_ref"), record.get("source_snapshot")
    if not isinstance(source, dict) or not isinstance(snapshot, dict):
        return False
    try:
        if type(snapshot["rowid"]) is not int or snapshot["rowid"] <= 0 or source.get("rowid") != snapshot["rowid"]:
            return False
        source_key = source["db_source_key"]
        if not isinstance(source_key, str) or not source_key.strip():
            return False
        native_id = snapshot["guid"] or f'{source_key}:{snapshot["rowid"]}'
        if key != native_id or record.get("native_message_id") != native_id or record.get("conversation_id") != snapshot["chat_guid"]:
            return False
        if not isinstance(snapshot["chat_guid"], str) or not snapshot["chat_guid"].strip() or not isinstance(snapshot["sender"], str):
            return False
        if snapshot["text"] is not None and not isinstance(snapshot["text"], str):
            return False
        if record.get("status") == "ignored_disabled":
            evidence = record.get("disabled_interval_evidence")
            if not isinstance(evidence, dict) or not isinstance(evidence.get("binding"), dict):
                return False
            prepared = record.get("dispatch_payload")
            if prepared is not None:
                if not isinstance(prepared, dict): return False
                route = prepared.get("return_route") or {}
                prepared_source = route.get("source_ref") or {}
                if (prepared_source.get("native_message_id") != native_id or prepared_source.get("rowid") != snapshot["rowid"] or
                        prepared_source.get("db_source_key") != source_key or prepared_source.get("source_payload_hash") != record.get("source_payload_hash") or
                        route.get("account_id") != record.get("account_id") or route.get("conversation_id") != record.get("conversation_id") or
                        route.get("recipient_id") != source.get("recipient_id")):
                    return False
            interval_binding = evidence["binding"]
            if (type(evidence.get("start")) is not int or type(evidence.get("end")) is not int or
                    not evidence["start"] < snapshot["rowid"] <= evidence["end"] or
                    interval_binding.get("db_source_key") != source_key or
                    interval_binding.get("account_id") != record.get("account_id") or interval_binding.get("conversation_id") != record.get("conversation_id")):
                return False
        if type(snapshot["apple_date_raw"]) is not int or type(snapshot["is_from_me"]) is not bool or type(snapshot["is_audio_message"]) is not bool:
            return False
        if not isinstance(snapshot["attachments"], list) or any(not isinstance(item, dict) for item in snapshot["attachments"]):
            return False
        if datetime.fromisoformat(snapshot["received_at"]).tzinfo is None:
            return False
        # This projection is the existing inbound source hash contract. Derived
        # copy/admission metadata and received_at deliberately do not enter it.
        fields = ("rowid", "guid", "chat_guid", "sender", "text", "is_from_me", "apple_date_raw", "is_audio_message", "attachments", "account", "chat_account_login")
        payload = {field: snapshot[field] for field in fields}
        payload.update({field: snapshot[field] for field in ("reply_to_guid", "service", "account_guid") if snapshot.get(field) is not None})
        digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()
        return record.get("source_payload_hash") == digest
    except (KeyError, TypeError, ValueError):
        return False


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON value: {value}")


def _is_unattempted_whatsapp_audio_capture(record: dict[str, Any], key: str, runtime_root: Path, config: dict[str, Any]) -> bool:
    """Verify only a legacy audio capture that the runtime can recover."""
    if (record.get("channel") != "whatsapp" or record.get("delivery_mode") is not None or
            record.get("status") != "captured" or record.get("dispatch_attempted") is not False):
        return False
    fields = ("nonce", "request_id", "baseline_turn_id", "event_baseline_turn_id", "commentary_rollout_path", "commentary_rollout_offset", "event_cursor", "turn_id", "causal_item_id", "first_commentary_item_id", "first_publication_key", "final_publication_key", "first_item_id", "final_item_id", "final_answer", "agent_completed_turn_id", "ack", "dispatch_uncertain_reason", "correlation_started_at", "attention_reason", "preparation_error")
    if any(record.get(field) is not None for field in fields):
        return False
    try:
        payload, source = record["dispatch_payload"], record["source_ref"]
        route, payload_source = payload["return_route"], payload["return_route"]["source_ref"]
        if (payload["channel"] != "whatsapp" or record["native_message_id"] != key or
                source["native_message_id"] != key or payload_source["native_message_id"] != key or
                not isinstance(key, str) or not key.strip() or
                record["thread_id"] != payload["thread_id"] or not isinstance(payload["thread_id"], str) or not payload["thread_id"].strip() or
                payload.get("active_turn_policy") != "reject_if_active" or not isinstance(payload["text"], str) or not payload["text"].strip()):
            return False
        binding = [config[field] for field in ("account_id", "conversation_id", "recipient_id")]
        if any(not isinstance(value, str) or not value.strip() for value in binding):
            return False
        if any(source[field] != config[field] or route[field] != config[field] for field in ("account_id", "conversation_id", "recipient_id")):
            return False
        digest = lambda value: hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
        if route["binding_hash"] != digest(binding) or record.get("payload_hash") not in {None, digest(payload)}:
            return False
        request_digest = digest(["whatsapp", *binding[:2], key])
        if payload["request_id"] != "req-" + request_digest or payload["external_message_id"] != "ext-" + request_digest:
            return False
        filename = source["filename"]
        if not isinstance(filename, str) or not filename or Path(filename).name != filename or filename in {".", ".."} or payload_source["filename"] != filename:
            return False
        event = _read_json_object(runtime_root / "inbound_events" / filename)
        event_fields = {"event_id", "message_id", "conversation_id", "sender", "account_id", "sender_phone", "sender_phone_jid", "text", "message_type", "audio_path", "audio_mime_type", "audio_filename", "audio_media_type", "audio_duration_seconds", "attachments", "media_error", "media_source", "is_group", "from_me", "received_at", "original_timestamp", "outbound_message_id"}
        if set(event) != event_fields or datetime.fromisoformat(event["received_at"]).tzinfo is None:
            return False
        if (event.get("message_id") or event.get("event_id")) != key or event.get("account_id") != binding[0]:
            return False
        def lid(value: Any) -> str | None:
            match = re.fullmatch(r"([0-9]+)(?::[0-9]+)?@lid", value or "")
            return match.group(1) if match else None
        if event.get("conversation_id") != binding[1] and not (
                lid(config.get("verified_self_lid")) and lid(event.get("conversation_id")) == lid(config.get("verified_self_lid")) and event.get("sender_phone_jid") == binding[1]):
            return False
        if event.get("text") is not None or event.get("attachments") != [] or event.get("media_error") is not None or event.get("from_me") is not True or event.get("is_group") is not False:
            return False
        audio_path = event["audio_path"]
        if not isinstance(audio_path, str) or not Path(audio_path).is_absolute() or payload["attachments"] != [{"path": audio_path, "name": event.get("audio_filename") or Path(audio_path).name}]:
            return False
        # The writer's canonical event already contains normalized defaults.
        # Like inbound_source_payload_hash, exclude only the event ID and receipt time.
        source_hash = digest({field: value for field, value in event.items() if field not in {"event_id", "received_at"}})
        return source_hash == record["source_payload_hash"] == source["source_payload_hash"] == payload_source["source_payload_hash"]
    except (KeyError, TypeError, ValueError, OSError):
        return False


def _read_json_object(path: Path) -> dict[str, Any]:
    """Read an existing state file without creating, locking, or mutating it."""

    try:
        info = path.lstat()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ValueError(f"state path cannot be inspected: {path}") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError(f"state path is not a regular file: {path}")

    def reject_duplicate(key: str, _value: Any) -> None:
        raise ValueError(f"duplicate JSON key: {key}")

    try:
        value = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=lambda pairs: _pairs_object(pairs, reject_duplicate),
            parse_constant=_reject_json_constant,
        )
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid JSON state: {path}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"JSON state is not an object: {path}")
    return value


def _pairs_object(pairs: list[tuple[str, Any]], reject: Any) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            reject(key, value)
        result[key] = value
    return result


def _outbound_publication_confirmed(runtime_root: Path, channel: str, queue_id: str) -> bool:
    """Check durable SENT evidence using direct reads only."""

    if not isinstance(queue_id, str) or not queue_id.strip() or "/" in queue_id or "\\" in queue_id or queue_id in {".", ".."}:
        return False

    if channel == "imessage":
        payload = _read_json_object(runtime_root / "outbound_queue.json")
        entries = payload.get("items")
        if not isinstance(entries, list):
            return False
        item = next((entry for entry in entries if isinstance(entry, dict) and entry.get("queue_id") == queue_id), None)
    else:
        item = None
        path = runtime_root / "outbound_events" / f"{queue_id}.json"
        if path.exists():
            payload = _read_json_object(path)
            item = payload
    if not isinstance(item, dict) or item.get("queue_id") != queue_id or item.get("status") != "SENT":
        return False
    parts = item.get("parts")
    return isinstance(parts, list) and bool(parts) and all(
        isinstance(part, dict) and part.get("status") == "SENT" for part in parts
    )


PARKED_FILE = "legacy_parked.json"


def legacy_parked_summary(runtime_root: Path) -> dict[str, Any] | None:
    """Read-only count and reasons of legacy records parked individually by the channel runtime (None when nothing is parked).
    An unreadable parked file is reported as corrupt, never as empty."""
    path = runtime_root / PARKED_FILE
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        entries = payload["records"]
        if payload.get("version") != 1 or not isinstance(entries, dict) or any(not isinstance(v, dict) for v in entries.values()):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {"count": 0, "corrupt": True, "reasons": {}, "references": []}
    if not entries:
        return None
    reasons: dict[str, int] = {}
    for entry in entries.values():
        reasons[str(entry.get("reason"))] = reasons.get(str(entry.get("reason")), 0) + 1
    changed = sorted(str(e.get("reference")) for e in entries.values() if e.get("current_evidence_sha256"))
    return {"count": len(entries), "corrupt": False, "reasons": reasons, "changed_since_parked": changed[:100],
            "references": sorted(str(e.get("reference")) for e in entries.values())[:100]}


def legacy_delivery_gate(root: Path, *, channels: tuple[str, ...] | None = None) -> dict[str, str]:
    """Activation gate. Global failures (identity, corrupt state or configuration) still fail. An individual pending legacy record does not:
    it is isolated by the channel runtime (parked durably, evidence untouched, never resent) so that new messages keep flowing."""
    result = legacy_delivery_preflight(root, channels=channels)
    if result["status"] == "fail" and result["code"] == "legacy_delivery_pending":
        return _result("legacy-delivery", "pass", "legacy_delivery_isolated", result["detail"])
    return result


def legacy_delivery_preflight(root: Path, *, channels: tuple[str, ...] | None = None) -> dict[str, str]:
    """Return a read-only preactivation result for pre-event_v1 records.

    Existing terminal records remain inert only when every publication they
    reference has durable SENT evidence. Pending, attempted, uncertain, or
    incomplete records are surfaced with their channel and native reference.
    """

    config_path = root / "config" / "messaging.toml"
    try:
        try:
            config_info = config_path.lstat()
        except FileNotFoundError:
            return _result("legacy-delivery", "pass", "not_configured")
        if stat.S_ISLNK(config_info.st_mode) or not stat.S_ISREG(config_info.st_mode):
            return _result("legacy-delivery", "fail", "legacy_delivery_state_invalid", "messaging.toml is not a regular file")
        with config_path.open("rb") as handle:
            config = tomllib.load(handle)
        config_channels = config.get("channels") if isinstance(config, dict) else None
        if not isinstance(config_channels, dict):
            return _result("legacy-delivery", "pass", "not_configured")
    except (OSError, TypeError, ValueError, tomllib.TOMLDecodeError):
        return _result("legacy-delivery", "fail", "preflight_failed", "messaging configuration invalid")

    references: list[str] = []
    selected_channels = channels if channels is not None else ("imessage", "whatsapp")

    def _flag(reference: str) -> None:
        # A record the channel runtime already parked individually is accounted for in status, not re-reported as pending.
        try:
            parked = json.loads((runtime_root / PARKED_FILE).read_text(encoding="utf-8")).get("records", {})
        except (OSError, ValueError, AttributeError):
            parked = {}
        if isinstance(parked, dict) and key in parked:
            return
        references.append(reference)

    for channel in selected_channels:
        channel_config = config_channels.get(channel)
        if not isinstance(channel_config, dict) or (channels is None and channel_config.get("enabled") is not True):
            continue
        configured_root = channel_config.get("runtime_root")
        runtime_root = Path(configured_root).expanduser() if isinstance(configured_root, str) and configured_root else root / "state" / channel
        if not runtime_root.is_absolute():
            return _result("legacy-delivery", "fail", "preflight_failed", f"{channel}: runtime_root is relative")
        state_path = runtime_root / "inbound_state.json"
        try:
            state = _read_json_object(state_path)
        except ValueError as exc:
            return _result("legacy-delivery", "fail", "legacy_delivery_state_invalid", str(exc))
        records = state.get("direct_dispatch")
        if records is None:
            continue
        if not isinstance(records, dict) or any(not isinstance(value, dict) for value in records.values()):
            return _result("legacy-delivery", "fail", "legacy_delivery_state_invalid", f"{channel}: direct_dispatch is invalid")
        for key, record in records.items():
            if record.get("delivery_mode") == "event_v1":
                continue
            if channel == "imessage" and _is_unattempted_imessage_capture(record, key):
                continue
            if channel == "whatsapp" and _is_unattempted_whatsapp_audio_capture(record, key, runtime_root, channel_config):
                continue
            native_id = record.get("native_message_id")
            reference = f"{channel}:{native_id if isinstance(native_id, str) and native_id else key}"
            status = record.get("status")
            if not isinstance(status, str) or status.lower() not in _LEGACY_TERMINAL_STATUSES:
                _flag(reference)
                continue
            publication_keys = [
                value for field in ("first_publication_key", "final_publication_key")
                if isinstance((value := record.get(field)), str) and value.strip()
            ]
            if record.get("attention_reason") or record.get("dispatch_uncertain_reason"):
                _flag(reference)
                continue
            if "first_commentary_item_id" in record and record.get("first_commentary_item_id") is not None and not isinstance(record.get("first_publication_key"), str):
                _flag(reference)
                continue
            if "final_item_id" in record and record.get("final_item_id") is not None and not isinstance(record.get("final_publication_key"), str):
                _flag(reference)
                continue
            for field in ("first_publication_key", "final_publication_key"):
                value = record.get(field)
                if value is not None and (not isinstance(value, str) or not value.strip()):
                    _flag(reference)
                    break
            else:
                if not publication_keys:
                    _flag(reference)
                    continue
                try:
                    confirmed = all(_outbound_publication_confirmed(runtime_root, channel, publication) for publication in publication_keys)
                except ValueError:
                    confirmed = False
                if not confirmed:
                    _flag(reference)
    if references:
        return _result("legacy-delivery", "fail", "legacy_delivery_pending", ",".join(references))
    return _result("legacy-delivery", "pass", "OK")


def _installed_python_validation(root: Path, script: str, *arguments: Path) -> bool:
    environment = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(Path.home()),
        "LANG": "C",
        "LC_ALL": "C",
        "PYTHONNOUSERSITE": "1",
        "PYTHONPATH": "",
    }
    try:
        result = subprocess.run(
            [
                str(root / "app/venv/bin/python"),
                "-B",
                "-X", "pycache_prefix=/dev/null",
                "-I",
                "-s",
                "-E",
                "-c",
                script,
                *(str(argument) for argument in arguments),
            ],
            env=environment,
            capture_output=True,
            timeout=30,
            check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def task_directory_valid(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    path = Path(value)
    if not path.is_absolute() or path == Path(path.anchor) or ".." in path.parts:
        return False
    try:
        for item in (path, *path.parents):
            if item.is_symlink() or (item.exists() and not item.is_dir()):
                return False
        return not path.exists() or path.stat().st_uid == os.getuid()
    except OSError:
        return False


def task_document_valid(document: Any) -> bool:
    return (
        isinstance(document, dict)
        and set(document) == {"schema_version", "workspace_root", "codex_home"}
        and type(document["schema_version"]) is int
        and document["schema_version"] == 1
        and all(task_directory_valid(document[name]) for name in ("workspace_root", "codex_home"))
    )


def task_v1_checks(root: Path, *, local: bool = False) -> list[dict[str, str]]:
    """Read-only checks for the installed Task v1 configuration and links."""

    config = root / "config/task-v1.toml"
    config_valid = False
    try:
        if not task_directory_valid(str(config.parent)) or config.is_symlink():
            raise ValueError
        info = config.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError
        with config.open("rb") as handle:
            document = tomllib.load(handle)
        config_valid = task_document_valid(document)
    except (OSError, KeyError, TypeError, ValueError, tomllib.TOMLDecodeError):
        config_valid = False

    registry = root / "state/shared/task-v1/registry.json"
    lock = root / "state/shared/task-v1/registry.lock"
    registry_valid = all(
        path.is_file()
        and not path.is_symlink()
        and path.stat().st_uid == os.getuid()
        and stat.S_IMODE(path.stat().st_mode) == 0o600
        for path in (registry, lock)
    )
    registry_document: dict[str, Any] = {}
    if registry_valid:
        try:
            registry_document = _read_json_object(registry)
        except ValueError:
            registry_valid = False
        else:
            script = (
                "from pathlib import Path; import json; "
                "from zerospace_task.store import _pairs, _reject_json_constant, validate_registry; "
                "validate_registry(json.loads(Path(__import__('sys').argv[1]).read_text(), "
                "object_pairs_hook=_pairs, parse_constant=_reject_json_constant))"
            )
            # Inspection cannot certify the full registry; installation uses
            # the canonical validator without weakening strict JSON parsing.
            registry_valid = bool(registry_document) if local else _installed_python_validation(root, script, registry)

    launcher = root / "bin/zerospace-task"
    canonical = root / "app/skills/zerospace-task/scripts/zerospace-task"
    links_valid = (
        launcher.is_file()
        and not launcher.is_symlink()
        and launcher.stat().st_uid == os.getuid()
        and stat.S_IMODE(launcher.stat().st_mode) == 0o700
        and os.access(launcher, os.X_OK)
        and canonical.is_symlink()
        and os.readlink(canonical) == str(launcher)
    )
    registry_status = "pass" if registry_valid else "fail"
    registry_code = "OK" if registry_valid else "TASK_REGISTRY_INVALID"
    registry_detail = ""
    if local and registry_valid:
        registry_status, registry_code, registry_detail = "warning", "not_checked", "full_registry_validation_not_run"
    if registry_valid and registry_document.get("schema_version") == 1:
        registry_status = "warning"
        registry_code = "TASK_REGISTRY_UPGRADE_REQUIRED"
        registry_detail = "Execute the authorized Task registry migration before writes"
    return [
        _result("task-v1-config", "pass" if config_valid else "fail", "OK" if config_valid else "TASK_CONFIG_INVALID"),
        _result("task-v1-registry", registry_status, registry_code, registry_detail),
        _result("task-v1-launcher", "pass" if links_valid else "fail", "OK" if links_valid else "TASK_LAUNCHER_INVALID"),
    ]


ROUTING_REASONS = frozenset(('configuration_invalid context_mismatch unsupported_platform app_identity_unverified app_ambiguous context_unverified runtime_changed discovery_timeout spawn_failed inspector_identity_unverified rpc_error invalid_json invalid_frame invalid_response cursor_invalid page_limit line_limit timeout transport_closed not_started cleanup_failed internal_error probe_failed invalid_routing_interface').split())
ROUTING_CODES = frozenset(('OK ZT_CONFIG_INVALID ZT_RUNTIME_MISMATCH ZT_ROUTING_UNAVAILABLE ZT_ROUTING_INCOMPLETE TASK_ROUTING_INSTALL_INVALID').split())
ROUTING_PROBE_SECONDS = 130


def routing_integrity_check(root: Path) -> dict[str, str]:
    launcher = root / 'bin/zerospace-task'
    canonical = root / 'app/skills/zerospace-task/scripts/zerospace-task'
    valid = (launcher.is_file() and not launcher.is_symlink() and
        launcher.stat().st_uid == os.getuid() and _mode(launcher) == 0o700 and os.access(launcher, os.X_OK)
        and canonical.is_symlink() and os.readlink(canonical) == str(launcher))
    script = ('import zerospace_codex.active_app; '
        'from zerospace_task.native import ROUTING_SCHEMA_VERSION, read_resources; '
        'assert ROUTING_SCHEMA_VERSION == 2 and callable(read_resources)')
    valid = valid and _installed_python_validation(root, script)
    return _result('task-routing-installation', 'pass' if valid else 'fail', 'OK' if valid else 'TASK_ROUTING_INSTALL_INVALID')


# The child never prints native data. Both ends validate this closed summary.
_ROUTING_PROBE_SCRIPT = '''
import json, sys
INVALID = {"status":"fail","code":"TASK_ROUTING_INSTALL_INVALID","detail":"invalid_routing_interface"}
try:
 from zerospace_task.native import read_resources
except Exception:
 print(json.dumps(INVALID)); sys.exit(0)
try:
 r = read_resources(install_root=sys.argv[1])
 valid = isinstance(r, dict) and set(r)=={'schema_version','operation','ok','changed','committed','task_id','source','data','warnings','error'} and type(r.get('schema_version')) is int and r['schema_version'] == 2 and r.get('operation') == 'routing' and r.get('changed') is False and r.get('committed') is False and r.get('task_id') is None and type(r.get('ok')) is bool
 if valid:
  d = r.get('data')
  valid = isinstance(d,dict) and set(d)=={'queried_at','account','rate_limits','models'} and isinstance(d.get('queried_at'),str) and isinstance(r.get('warnings'),list) and all(w in ('server_request_rejected','source_not_revalidated','inspector_cleanup_failed') for w in r['warnings'])
  if valid:
   for k in ('account','rate_limits','models'):
    c = d.get(k)
    expected = {'status','includeHidden','pages','error'} if k=='models' else {'status','result','error'}
    valid = valid and isinstance(c,dict) and set(c)==expected and c.get('status') in ('available','partial','unavailable','not_run')
    if valid and k=='models': valid = c.get('includeHidden') is True and isinstance(c.get('pages'),list)
    if valid:
     e = c.get('error')
     valid = e is None or (isinstance(e,dict) and set(e)=={'reason','native_error'} and e.get('reason') in REASONS)
 if valid and r['ok']:
  d, s = r.get('data'), r.get('source')
  valid = isinstance(d, dict) and all(isinstance(d.get(k),dict) and d[k].get('status')=='available' for k in ('account','rate_limits','models')) and isinstance(s,dict) and s.get('assurance')=='active_app_binary_and_state_context' and s.get('connection')=='ephemeral_stdio' and s.get('code_identity_verified') is True and s.get('state_context_verified') is True
  summary = {'status':'pass','code':'OK','detail':''} if valid else INVALID
 elif valid:
  e = r.get('error')
  valid = isinstance(e,dict) and e.get('code') in ('ZT_CONFIG_INVALID','ZT_RUNTIME_MISMATCH','ZT_ROUTING_UNAVAILABLE','ZT_ROUTING_INCOMPLETE') and e.get('reason') in REASONS
  summary = {'status':'warning','code':e['code'],'detail':e['reason']} if valid else INVALID
 else: summary = INVALID
except Exception:
 summary = INVALID
print(json.dumps(summary))
'''.replace('REASONS', repr(tuple(ROUTING_REASONS)))


@dataclass(frozen=True, slots=True)
class _OwnedProbeGroup:
    leader_pid: int
    pgid: int
    sid: int


ROUTING_PROBE_TERM_SECONDS = 2.0
ROUTING_PROBE_REAP_SECONDS = 2.0
ROUTING_PROBE_CONFIRM_SECONDS = 2.0


def _owned_probe_group(probe: subprocess.Popen[bytes]) -> _OwnedProbeGroup | None:
    try:
        pid = probe.pid
        if pid > 1 and os.getpgid(pid) == pid and os.getsid(pid) == pid:
            return _OwnedProbeGroup(pid, pid, pid)
    except OSError:
        pass
    return None


def _probe_exit_observed_without_reap(pid: int) -> bool:
    return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def _wait_probe(probe: subprocess.Popen[bytes], seconds: float) -> bool:
    try:
        probe.wait(timeout=seconds)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def _close_unattributed_probe(probe: subprocess.Popen[bytes]) -> bool:
    # No group was acquired: only the owned Popen may receive signals.
    try:
        probe.terminate()
        if _wait_probe(probe, ROUTING_PROBE_TERM_SECONDS):
            return True
        probe.kill()
        return _wait_probe(probe, ROUTING_PROBE_REAP_SECONDS)
    except OSError:
        return _wait_probe(probe, ROUTING_PROBE_REAP_SECONDS)


def _confirm_probe_group_gone(owned: _OwnedProbeGroup) -> bool:
    end = time.monotonic() + ROUTING_PROBE_CONFIRM_SECONDS
    while True:
        try:
            os.killpg(owned.pgid, 0)
        except OSError as exc:
            return exc.errno == errno.ESRCH
        if time.monotonic() >= end:
            return False
        time.sleep(min(.02, max(0, end - time.monotonic())))


def _cleanup_probe_group(probe: subprocess.Popen[bytes], owned: _OwnedProbeGroup | None) -> bool:
    try:
        if _probe_exit_observed_without_reap(probe.pid):
            # An exit preceding TERM must never authorize destructive group cleanup.
            return _wait_probe(probe, ROUTING_PROBE_REAP_SECONDS)
    except (OSError, ChildProcessError):
        return False
    if owned is None:
        _close_unattributed_probe(probe)
        return False
    try:
        if (probe.pid != owned.leader_pid or os.getpgid(probe.pid) != owned.pgid
                or os.getsid(probe.pid) != owned.sid):
            _close_unattributed_probe(probe)
            return False
    except OSError:
        _close_unattributed_probe(probe)
        return False
    # Ownership is locked now. Do not poll/wait/reap until after KILL.
    try:
        os.killpg(owned.pgid, signal.SIGTERM)
    except OSError as exc:
        reaped = _wait_probe(probe, ROUTING_PROBE_REAP_SECONDS)
        return exc.errno == errno.ESRCH and reaped and _confirm_probe_group_gone(owned)
    grace_end = time.monotonic() + ROUTING_PROBE_TERM_SECONDS
    while time.monotonic() < grace_end:
        time.sleep(min(.02, max(0, grace_end - time.monotonic())))
    kill_ok = True
    try:
        os.killpg(owned.pgid, signal.SIGKILL)
    except OSError as exc:
        kill_ok = exc.errno == errno.ESRCH
    reaped = _wait_probe(probe, ROUTING_PROBE_REAP_SECONDS)
    return kill_ok and reaped and _confirm_probe_group_gone(owned)


def _routing_probe_output(command: list[str], *, environment: dict[str, str]) -> bytes | None:
    process = None
    owned = None
    normal_exit = False
    selector = selectors.DefaultSelector()
    output = bytearray()
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, close_fds=True, env=environment, start_new_session=True)
        end = time.monotonic() + ROUTING_PROBE_SECONDS
        owned = _owned_probe_group(process)
        if owned is None:
            return None
        os.set_blocking(process.stdout.fileno(), False)
        selector.register(process.stdout, selectors.EVENT_READ)
        while selector.get_map():
            if time.monotonic() >= end:
                return None
            for key, _ in selector.select(min(.1, max(0, end - time.monotonic()))):
                chunk = os.read(key.fd, 4096)
                if not chunk:
                    selector.unregister(key.fileobj)
                else:
                    output.extend(chunk)
                    if len(output) > 4096:
                        return None
        if time.monotonic() >= end:
            return None
        code = process.wait(timeout=max(.001, end - time.monotonic()))
        normal_exit = True
        if time.monotonic() >= end:
            return None
        return bytes(output) if code == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        selector.close()
        if process is not None:
            try:
                if not normal_exit:
                    _cleanup_probe_group(process, owned)
            finally:
                if process.stdout is not None:
                    process.stdout.close()


def routing_operational_check(root: Path) -> dict[str, str]:
    hook = os.environ.get('ZEROSPACE_TEST_ROUTING_PROBE')
    if hook is not None and os.environ.get('ZEROSPACE_INSTALL_TEST_MODE') != '1':
        return _result('task-routing','fail','TASK_ROUTING_INSTALL_INVALID','invalid_routing_interface')
    if hook is not None:
        path = Path(hook)
        try:
            valid = path.is_absolute() and not path.is_symlink() and stat.S_ISREG(path.lstat().st_mode) and os.access(path,os.X_OK)
        except OSError: valid = False
        if not valid: return _result('task-routing','fail','TASK_ROUTING_INSTALL_INVALID','invalid_routing_interface')
        command = [str(path),str(root)]
    else:
        command = [str(root/'app/venv/bin/python'),'-B','-X','pycache_prefix=/dev/null','-I','-s','-E','-c',_ROUTING_PROBE_SCRIPT,str(root)]
    # Caller environment carries attributable CODEX_HOME; -I/-E isolate imports.
    environment = os.environ.copy()
    environment.pop('PYTHONPATH',None);environment.pop('PYTHONHOME',None)
    output = _routing_probe_output(command,environment=environment)
    try:
        if output is None:raise ValueError()
        def pairs(items):
            result={}
            for key,value in items:
                if key in result:raise ValueError()
                result[key]=value
            return result
        summary=json.loads(output.decode('utf-8','strict'),object_pairs_hook=pairs)
        if not isinstance(summary,dict) or set(summary)!= {'status','code','detail'}:raise ValueError()
        if summary['status'] not in ('pass','warning','fail') or summary['code'] not in ROUTING_CODES or summary['detail'] not in ROUTING_REASONS | {''}:raise ValueError()
        if summary['status']=='pass' and (summary['code']!='OK' or summary['detail']!=''):raise ValueError()
        if summary['status']!='pass' and summary['code']=='OK':raise ValueError()
        return _result('task-routing',summary['status'],summary['code'],summary['detail'])
    except (ValueError,UnicodeError,TypeError):
        return _result('task-routing','warning','ZT_ROUTING_UNAVAILABLE','probe_failed')


def routing_summary(check: dict[str, str]) -> dict[str, Any]:
    return {'status':'available' if check['status']=='pass' else 'unavailable',
        'code':check['code'],'reason':check['detail'] or None}


def skill_integrity_checks(root: Path, metadata: dict) -> list[dict[str, str]]:
    """Reuse existing file-only skill checks without platform/runtime probes."""
    checks = []
    if metadata.get("skill"):
        from . import skills
        generation = skills.metadata_generation(metadata)
        if generation == "project_before_data" and (root / "app" / skills.DATA.relative).exists():
            checks.append(_result("skill:zerospace-data", "fail", "installed_metadata_invalid"))
        for spec in skills._generation_specs(generation):
            try:
                skills.verify(metadata[spec.metadata_key], spec, canonical=root / "app" / spec.relative,
                    installed_root=root, allow_legacy=generation == "legacy")
                checks.append(_result(f"skill:{spec.name}", "pass", "OK"))
            except InstallerError as exc:
                checks.append(_result(f"skill:{spec.name}", "fail", exc.code))
    elif (root / "app/skills/zerospace-task").exists():
        checks.append(_result("skill:zerospace-task", "fail", "installed_metadata_invalid"))
    return checks


def panel_integrity_check(state: str) -> dict[str, str]:
    if state == "missing":
        return _result("hash:panel", "warn", "PANEL_REPAIR_REQUIRED",
                       "Panel is missing. Reinstall the same verified release to restore it.")
    if state == "finder_metadata":
        return _result("hash:panel", "warn", "PANEL_FINDER_METADATA",
                       "Panel matches its receipt apart from additional .DS_Store files.")
    if state == "verified":
        return _result("hash:panel", "pass", "OK")
    return _result("hash:panel", "fail", "installed_metadata_invalid")


def installed_checks(root: Path, *, deep_hashes: bool = True) -> list[dict[str, str]]:
    checks: list[dict[str, str]] = []
    test_mode = os.environ.get("ZEROSPACE_INSTALL_TEST_MODE") == "1"
    uname = os.environ.get("ZEROSPACE_TEST_UNAME", "/usr/bin/uname") if test_mode else "/usr/bin/uname"
    sw_vers = os.environ.get("ZEROSPACE_TEST_SW_VERS", "/usr/bin/sw_vers") if test_mode else "/usr/bin/sw_vers"
    try:
        architecture = subprocess.run([uname, "-m"], capture_output=True, text=True, timeout=5, check=False).stdout.strip()
        version = subprocess.run([sw_vers, "-productVersion"], capture_output=True, text=True, timeout=5, check=False).stdout.strip()
        parts = version.split(".")
        platform_valid = architecture == "arm64" and len(parts) >= 2 and (int(parts[0]), int(parts[1])) >= (14, 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        platform_valid = False
    checks.append(_result("platform", "pass" if platform_valid else "fail", "OK" if platform_valid else "unsupported_platform"))
    expected_dirs = [
        "app", "bin", "toolchain", "config", "state", "state/shared", "state/imessage",
        "state/whatsapp", "state/shared/task-v1", "models", "logs",
    ]
    for relative in expected_dirs:
        path = root / relative
        valid = path.is_dir() and not path.is_symlink() and _mode(path) == 0o700
        checks.append(_result(f"layout:{relative}", "pass" if valid else "fail", "OK" if valid else "permissions_invalid"))
    checks.extend(task_v1_checks(root))
    metadata: dict[str, Any] | None = None
    try:
        metadata = read_metadata(root)
        checks.append(_result("metadata", "pass", "OK"))
        checks.extend(skill_integrity_checks(root, metadata))
    except InstallerError as exc:
        checks.append(_result("metadata", "fail", exc.code))
    tools = {
        "python": root / "toolchain/python/bin/python3.13",
        "node": root / "toolchain/node/bin/node",
        "npm": root / "toolchain/node/bin/npm",
        "ffmpeg": root / "toolchain/ffmpeg/bin/ffmpeg",
        "cli": root / "bin/zerospace",
        "task-cli": root / "bin/zerospace-task",
        "installer": root / "app/zerospace_installer.pyz",
    }
    if metadata and metadata.get("data_skill"):
        tools["data-cli"] = root / "bin/zerospace-data"
    ffmpeg_declared = audio_component_declared(metadata, "ffmpeg")
    model_declared = audio_component_declared(metadata, "model")
    for name, path in tools.items():
        if name == "ffmpeg" and not ffmpeg_declared:
            checks.append(_result(name, "pass", "not_installed"))
            continue
        valid = _contained_file(path, root) and os.access(path, os.X_OK if name not in {"installer"} else os.R_OK)
        checks.append(_result(name, "pass" if valid else "fail", "OK" if valid else f"{name}_invalid"))
    if deep_hashes and metadata and not test_mode:
        private_env = {"PATH": f"{root}/toolchain/node/bin:/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(Path.home()), "LANG": "C", "LC_ALL": "C", "PYTHONNOUSERSITE": "1", "PYTHONPATH": ""}
        version_commands = {
            "python-version": ([str(tools["python"]), "-B", "-X", "pycache_prefix=/dev/null", "-I", "-s", "-E", "--version"], f"Python {metadata['toolchain']['python']}"),
            "node-version": ([str(tools["node"]), "--version"], f"v{metadata['toolchain']['node']}"),
            "node-architecture": ([str(tools["node"]), "-p", "process.arch"], "arm64"),
            "npm-version": ([str(tools["npm"]), "--version"], metadata["toolchain"]["npm"]),
        }
        for check_name, (command, expected) in version_commands.items():
            try:
                result = subprocess.run(command, env=private_env, capture_output=True, text=True, timeout=30, check=False)
                actual = (result.stdout + result.stderr).strip()
                valid = result.returncode == 0 and actual == expected
            except (OSError, subprocess.SubprocessError):
                valid = False
            checks.append(_result(check_name, "pass" if valid else "fail", "OK" if valid else "preflight_failed"))
        if ffmpeg_declared:
            try:
                result = subprocess.run([str(tools["ffmpeg"]), "-version"], env=private_env, capture_output=True, text=True, timeout=30, check=False)
                valid = result.returncode == 0 and metadata["toolchain"]["ffmpeg"].split("-", 1)[0] in (result.stdout + result.stderr)
            except (OSError, subprocess.SubprocessError):
                valid = False
            checks.append(_result("ffmpeg-version", "pass" if valid else "fail", "OK" if valid else "ffmpeg_invalid"))
    agents_dir = Path(os.environ["ZEROSPACE_TEST_LAUNCH_AGENTS_DIR"]) if test_mode and os.environ.get("ZEROSPACE_TEST_LAUNCH_AGENTS_DIR") else Path.home() / "Library/LaunchAgents"
    prefix = os.environ.get("ZEROSPACE_TEST_LABEL_PREFIX", "") if test_mode else ""
    labels = (
        "com.alohapeople.zerospace.imessage",
        "com.alohapeople.zerospace.whatsapp-bridge",
        "com.alohapeople.zerospace.whatsapp-baileys",
    )
    launchagents_valid = True
    from .app_host import launcher_is_native, validate_job_plist, validate_native_receipt, verify_host_product_pair
    try:
        native_profile = launcher_is_native(root)
        if native_profile:
            verify_host_product_pair(root, validate_native_receipt(root))
    except InstallerError:
        native_profile = False
        launchagents_valid = False
    for label in labels:
        path = agents_dir / f"{prefix}{label}.plist"
        try:
            validate_job_plist(root, prefix + label, path, native=native_profile)
        except (OSError, KeyError, TypeError, ValueError, plistlib.InvalidFileException, InstallerError):
            launchagents_valid = False
    checks.append(_result("launchagents", "pass" if launchagents_valid else "fail", "OK" if launchagents_valid else "preflight_failed"))
    checks.append(_keep_awake_check(agents_dir, test_mode))
    model = root / "models/mlx-community--whisper-large-v3-turbo"
    model_valid = (model / "config.json").is_file() and (model / "weights.safetensors").is_file()
    if metadata and model_valid:
        expected = {item["path"]: item for item in metadata.get("model", {}).get("files", []) if isinstance(item, dict)}
        for name in ("config.json", "weights.safetensors"):
            item = expected.get(f"models/mlx-community--whisper-large-v3-turbo/{name}")
            path = model / name
            if not item or path.stat().st_size != item.get("size") or (deep_hashes and sha256_file(path) != item.get("sha256")):
                model_valid = False
    if model_declared:
        checks.append(_result("model", "pass" if model_valid else "fail", "OK" if model_valid else "model_invalid"))
    else:
        checks.append(_result("model", "pass", "not_installed"))
    if metadata and deep_hashes:
        components = metadata.get("installed_components", {})
        for name in ("app", "bin", "toolchain"):
            expected = components.get(name, {}).get("sha256") if isinstance(components.get(name), dict) else None
            try:
                actual = tree_digest(root / name)
            except InstallerError:
                actual = None
            valid = isinstance(expected, str) and expected == actual
            checks.append(_result(f"hash:{name}", "pass" if valid else "fail", "OK" if valid else "installed_metadata_invalid"))
        from . import panel
        if panel.receipt_hash(metadata):
            try:
                checks.append(panel_integrity_check(panel.inspect(root, metadata, allow_finder_metadata=True)))
            except (InstallerError, OSError):
                checks.append(_result("hash:panel", "fail", "installed_metadata_invalid"))
    integrity = routing_integrity_check(root)
    checks.append(integrity)
    checks.append(routing_operational_check(root) if integrity['status']=='pass' else _result('task-routing','warning','ZT_ROUTING_UNAVAILABLE','not_started'))
    checks.extend(operational_checks(root))
    return checks


def status_payload(root: Path, *, command: str, deep_hashes: bool = True) -> tuple[dict[str, Any], int]:
    if not root.exists():
        return {"schema_version": 1, "command": command, "ok": False, "status": "not_installed", "data": {}, "warnings": [], "errors": ["installed_metadata_invalid"]}, 37
    checks = installed_checks(root, deep_hashes=deep_hashes)
    failures = [check for check in checks if check["status"] == "fail"]
    try:
        imessage, whatsapp = channel_state(root)
    except InstallerError:
        imessage = whatsapp = False
        failures.append(_result("channels", "fail", "preflight_failed"))
    warnings: list[str] = []
    if not imessage and not whatsapp:
        warnings.append("installed_not_configured")
    routing_check = next(check for check in checks if check['check']=='task-routing')
    if routing_check['status'] != 'pass' and routing_check['code'] not in warnings:
        warnings.append(routing_check['code'])
    for check in checks:
        if check["status"] == "warn" and check["code"] not in warnings:
            warnings.append(check["code"])
    status = "degraded" if failures or ((imessage or whatsapp) and any(check["status"] == "warn" for check in checks)) else ("installed_not_configured" if not imessage and not whatsapp else "healthy")
    code = 30 if failures else 0
    if any(check["code"] == "permissions_invalid" for check in failures):
        code = 36
    if any(check["code"] == "installed_metadata_invalid" for check in failures):
        code = 37
    return {
        "schema_version": 1, "command": command, "ok": not failures, "status": status,
        "data": {"checks": checks, "channels": {"imessage": imessage, "whatsapp": whatsapp}, "routing": routing_summary(routing_check)},
        "warnings": warnings, "errors": [check["code"] for check in failures],
    }, code
