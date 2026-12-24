from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import stat
import time
import sys
import subprocess
from typing import Any

from .errors import InstallerError


_SECRET_KEYS = re.compile(r"auth|qr|message|transcript|token|cookie|phone|account|jid|api.?key", re.I)


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: ("[REDACTED]" if _SECRET_KEYS.search(str(key)) else redact(item)) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


class EventLogger:
    def __init__(self, root: Path, transaction_id: str, *, progress: bool = False, presentation=None) -> None:
        self.root = root
        self.transaction_id = transaction_id
        self.path = root / "logs" / "installer.log"
        self.progress = progress
        self.presentation = presentation
        self.release = None
        self.failure = None
        self.completed = False
        self.attempt = os.environ.get("ZEROSPACE_UPDATE_ATTEMPT") or transaction_id
        self.started = time.monotonic()

    def update_progress(self, *, delay_seconds=0):
        from .metadata import atomic_write_json
        from .skills import safe_path
        path = self.root / "state/installer/last-update.json"
        safe_path(path.parent)
        data = {"result": "in_progress", "code": None, "attempt": self.attempt,
                "transaction_id": self.transaction_id, "delay_seconds": delay_seconds,
                "phase": "delay" if delay_seconds else "starting", "log": str(self.path)}
        metadata = self.root / "config/installed-release.json"
        if metadata.is_file() and not metadata.is_symlink():
            from .app_host import boot_id, lifetime_module
            from .metadata import sha256_file
            identity = lifetime_module().process_identity(os.getpid())
            data["preparation"] = {"boot_id": boot_id(), "metadata": sha256_file(metadata),
                                   "owner": {k: identity[k] for k in ("pid", "started_sec", "started_usec")}}
        atomic_write_json(path, data)

    def finish_failure(self, error):
        recovery = "restore_failed" if self.failure and self.failure.get("recovery") == "in_progress" else None
        try:
            self.update_result(error=error, recovery=recovery)
        except (OSError, ValueError, InstallerError):
            # A failure to persist the diagnostic must not replace the installation error.
            print("Could not save the update result.", file=sys.stderr)

    def update_result(self, *, release=None, error=None, recovery=None, report=None):
        from .metadata import atomic_write_json
        from .skills import safe_path
        path = self.root / "state/installer/last-update.json"
        safe_path(path.parent)
        if self.completed:
            from .preflight import _read_json_object
            data = _read_json_object(path)
            if data.get("attempt") != self.attempt or data.get("transaction_id") != self.transaction_id:
                return
            if error:
                code = getattr(error, "code", "transaction_failed")
                data["post_update_warning"] = code
                atomic_write_json(path, data)
                self.emit("installer", "post_update_warning", error_code=code)
                if self.presentation is None:
                    self._notify(data, path, "ZeroSpace updated. Check the post-update warning in Doctor.")
            elif report is not None:
                self._finish_success(data, path, report)
            return
        if self.failure is not None:
            if not recovery or recovery == self.failure.get("recovery"):
                return
            self.failure["recovery"] = recovery
            from .update_outcome import describe
            self.failure.update(describe(self.root, error=error, restoration=recovery, report=report))
            if recovery == "restore_failed":
                self.failure["result"] = "failed"
            atomic_write_json(path, self.failure)
            if self.presentation is not None:
                suffix = "Previous version restored." if recovery == "restored" else "Restoration failed. Run zerospace doctor update."
                self.presentation.failure_message = f"ZeroSpace could not update: {self.failure['reason']}. {suffix}"
                self.presentation.event("update-error", reason=self.presentation.failure_message)
            elif recovery in {"restored", "restore_failed"}:
                self._notify(self.failure, path, "ZeroSpace could not update: " + str(self.failure["reason"]) +
                             (". Previous version restored." if recovery == "restored" else ". Inspect the restoration failure."))
            return
        code = getattr(error, "code", None)
        phase = getattr(error, "phase", "complete" if error is None else "update")
        component = getattr(error, "component", "installer")
        # Only copy diagnostics generated by the installer; arbitrary exceptions can contain URLs or credentials.
        detail = getattr(error, "detail", "") if component == "cli-run" or code in {
            "download_failed", "CODEX_REQUIRED", "UPDATE_TIMEOUT", "UPDATE_BLOCKED_TREE_IN_USE", "UPDATE_BLOCKED_ACTIVE_TURN"} else ""
        busy_command = component == "cli-run" and code == "UPDATE_BLOCKED_TREE_IN_USE"
        deferred = (busy_command or code == "UPDATE_BLOCKED_ACTIVE_TURN") and os.environ.get("ZEROSPACE_UPDATE_SINGLE_ATTEMPT") == "1"
        data = {"release": release or self.release, "result": "deferred" if deferred else "failed" if error else "success",
                "code": code or ("transaction_failed" if error else None), "phase": phase, "component": component,
                "reason": detail or code or ("Update failed" if error else None),
                "processes": (getattr(error, "diagnostic", None) or {}).get("processes", []),
                "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "log": str(self.path),
                "recovery": recovery, "transaction_id": self.transaction_id, "attempt": self.attempt}
        from .update_outcome import describe
        data.update(describe(self.root, error=error, restoration=recovery, report=report))
        if data["outcome"] == "deferred":
            data["result"] = "deferred"
        atomic_write_json(path, data)
        if error is None:
            self.completed = True
            if report is not None:
                self._finish_success(data, path, report)
            return
        self.failure = data
        message = "ZeroSpace could not update: " + str(data["reason"]) + (
            ". Restoring the previous version." if recovery == "in_progress" else ". Run zerospace doctor update.")
        if code == "download_failed":
            message = f"ZeroSpace could not download the update: {data['reason']}. Check your connection and try again."
        elif code == "UPDATE_BLOCKED_ACTIVE_TURN":
            message = "ZeroSpace update postponed: a conversation is in progress. Try again later."
        elif busy_command:
            message = "ZeroSpace update postponed. " + detail
        if self.presentation is not None:
            self.presentation.failure_message = message
            self.presentation.event("update-error", reason=message)
        elif recovery != "in_progress":
            self._notify(data, path, message)

    def _finish_success(self, data, path, report):
        from .metadata import atomic_write_json
        data["restart_required"] = report.get("restart_required")
        atomic_write_json(path, data)
        if self.presentation is None:
            message = "ZeroSpace update complete."
            if data["restart_required"] is True:
                message += " Restart Codex when convenient to load the changes."
            self._notify(data, path, message)

    def _notify(self, data, path, message):
        from .metadata import atomic_write_json
        if os.environ.get("ZEROSPACE_INSTALL_TEST_MODE") != "1":
            try:
                subprocess.run(["/usr/bin/osascript", "-e", 'on run argv', "-e",
                                'display notification (item 1 of argv) with title "ZeroSpace"', "-e",
                                'end run', "--", message], capture_output=True, timeout=2, check=True)
            except (OSError, subprocess.SubprocessError):
                data["notification"] = "failed"
                atomic_write_json(path, data)
                self.emit("notification", "failed")


    def emit(self, component: str, phase: str, **fields: Any) -> None:
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        root_info = self.root.lstat()
        if not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid != os.getuid() or stat.S_IMODE(root_info.st_mode) != 0o700:
            raise OSError("installer root is not private")
        self.path.parent.mkdir(mode=0o700, exist_ok=True)
        for directory in (self.path.parent,):
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise OSError("installer log directory is not private")
        try:
            current = self.path.lstat()
        except FileNotFoundError:
            current = None
        if current is not None and (not stat.S_ISREG(current.st_mode) or current.st_uid != os.getuid()
                                    or stat.S_IMODE(current.st_mode) != 0o600):
            raise OSError("installer log is not private")
        if current is not None and current.st_size >= 10 * 1024 * 1024:
            rotated = self.path.with_suffix(".log.1")
            rotated.unlink(missing_ok=True)
            os.replace(self.path, rotated)
        payload = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "transaction_id": self.transaction_id,
            "attempt": self.attempt,
            "elapsed_ms": round((time.monotonic() - self.started) * 1000),
            "component": component,
            "phase": phase,
            **redact(fields),
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(encoded + "\n")
        if self.presentation is not None and self.failure is None and not self.completed:
            try:
                self.presentation.event(phase, **{key: value for key, value in payload.items()
                                                  if key in {"attempt", "error_code"}})
            except OSError:
                pass
        if self.progress:
            allowed = {"timestamp", "transaction_id", "component", "phase", "release_id", "asset_id", "count", "attempt", "error_code", "error_component"}
            event = {key:(value[:500] if isinstance(value, str) else value) for key,value in payload.items() if key in allowed}
            print(json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=True), file=sys.stderr, flush=True)

    def progress_bytes(self, asset_id: str, received: int, total: int) -> None:
        """Stream measured bytes to the UI without filling the persistent log."""
        if self.progress and total > 0 and 0 <= received <= total:
            if self.presentation is not None:
                try:
                    self.presentation.event("download-bytes", received=received, total=total)
                except OSError:
                    pass
            print(json.dumps({"component": "assets", "phase": "download-bytes", "asset_id": asset_id,
                              "received": received, "total": total}, separators=(",", ":")),
                  file=sys.stderr, flush=True)


def contains_secret_variant(text: str, secret: str) -> bool:
    variants = {secret, base64.b64encode(secret.encode()).decode()}
    return any(value and value in text for value in variants)


def last_update(root: Path) -> dict:
    from .preflight import _read_json_object
    from .skills import safe_path
    path = root / "state/installer/last-update.json"
    safe_path(path.parent)
    try:
        data = _read_json_object(path)
    except ValueError:
        return {"result": "invalid_history", "next_action": "Inspect the installer log."}
    if not path.exists():
        return {"result": "no_history", "next_action": "No update has been recorded."}
    if data.get("result") not in {"failed", "success", "deferred", "in_progress"} or "code" not in data:
        return {"result": "invalid_history", "next_action": "Inspect the installer log."}
    structured_action = data.get("next_action") if "outcome" in data else None
    data["next_action"] = {
        "UPDATE_BLOCKED_ACTIVE_TURN": "Wait for the active turn to finish, then start the update.",
        "UPDATE_BLOCKED_TREE_IN_USE": "Close the listed processes, then start the update.",
        "CODEX_REQUIRED": "Install the signed Codex app.",
        "download_failed": "Check network connectivity and start the update again.",
    }.get(data["code"], "Inspect the installer log." if data["result"] == "failed" else "No action required.")
    if data["result"] == "in_progress":
        data["next_action"] = "Wait for this attempt to finish and check again."
    elif data.get("restart_required") is True:
        data["next_action"] = "Restart Codex when convenient to load the changes."
    elif data["result"] == "success" and data.get("restart_required") is None:
        data["next_action"] = "Check Codex host readiness before deciding whether to restart."
    elif data.get("component") == "cli-run" and data.get("reason"):
        data["next_action"] = data["reason"]
    if data.get("post_update_warning"):
        data["next_action"] = "Inspect the post-update warning in the installer log."
    if data.get("recovery") == "in_progress":
        data["next_action"] = "Wait for restoration and check again."
    elif data.get("recovery") == "restore_failed":
        data["next_action"] = "Inspect the restoration failure in the installer log before updating again."
    log = root / "logs/installer.log"
    safe_path(log.parent)
    try:
        with os.fdopen(os.open(log, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if stat.S_ISREG(info.st_mode):
                stream.seek(max(0, info.st_size - 8192))
                for line in reversed(stream.readlines()):
                    try:
                        event = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    if isinstance(event, dict) and event.get("transaction_id") == data.get("transaction_id"):
                        data["last_log_phase"] = event.get("phase")
                        break
    except FileNotFoundError:
        pass
    if "outcome" in data:
        data["next_action"] = structured_action
    return data

def finish_interrupted_restore(root: Path, transaction_id: str, recovery: str) -> None:
    """Complete only the report belonging to the journal just recovered under the install lock."""
    from .metadata import atomic_write_json
    from .preflight import _read_json_object
    from .skills import safe_path
    path = root / "state/installer/last-update.json"
    try:
        safe_path(path.parent)
        data = _read_json_object(path)
        if data.get("transaction_id") == transaction_id and data.get("recovery") in {"in_progress", "restore_failed"}:
            data["recovery"] = recovery
            atomic_write_json(path, data)
    except (OSError, ValueError, InstallerError):
        print("Could not update the restoration report.", file=sys.stderr)
