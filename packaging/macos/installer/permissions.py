"""Consulta y solicitud de permisos de privacidad bajo la identidad nativa de ZeroSpace."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

from .errors import InstallerError, fail

TARGETS = ("messages", "mail", "notes", "calendar", "contacts", "reminders")
STATUS_GROUPS = (("messages",), ("mail",), ("notes",), ("calendar", "contacts", "reminders"))
STATES = {"granted", "not_determined", "denied", "restricted", "unknown"}
DETAIL = re.compile(r"[a-z0-9_]{1,64}")
NEGATIVE_OSSTATUS = re.compile(r"osstatus_-[1-9][0-9]{0,9}")


def _row(value: object, *, request: bool) -> dict:
    if (not isinstance(value, dict) or set(value) != {"permission", "state", "requested", "detail"}
            or value["permission"] not in TARGETS or value["state"] not in STATES
            or type(value["requested"]) is not bool or (value["requested"] and not request)
            or not isinstance(value["detail"], str)):
        raise ValueError("permission_response_invalid")
    if not DETAIL.fullmatch(value["detail"]) and not (
            value["state"] == "unknown" and not value["requested"] and NEGATIVE_OSSTATUS.fullmatch(value["detail"])):
        raise ValueError("permission_response_invalid")
    return dict(value)


def _launch(bundle: Path, request: dict, timeout: float) -> dict:
    """Run the host through LaunchServices so macOS attributes the permission to ZeroSpace, not to this process."""
    with tempfile.TemporaryDirectory(prefix="zerospace-permission-") as temporary:
        directory = Path(temporary).resolve()
        descriptor = os.open(directory / "request.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(request, stream)
        deadline = time.monotonic() + timeout
        flag = '--permission-read' if request['operation'] == 'status' else '--permission-request'
        try:
            launched = subprocess.run(["/usr/bin/open", "-n", "-g", str(bundle), "--args", flag, str(directory)],
                                      capture_output=True, text=True, timeout=min(timeout, 10), check=False)
        except (OSError, subprocess.SubprocessError):
            fail("preflight_failed", component="permission", phase="launch", detail="native_launch_failed")
        if launched.returncode:
            fail("preflight_failed", component="permission", phase="launch", detail="native_launch_failed")
        response = directory / "response.json"
        while not response.exists():
            if time.monotonic() >= deadline:
                # A user may still answer later: a timeout is never a grant.
                fail("preflight_failed", component="permission", phase="request",
                     detail="native_result_uncertain" if request["operation"] == "request" else "native_no_reply")
            time.sleep(0.05)
        try:
            return json.loads(response.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            fail("preflight_failed", component="permission", phase="request", detail="native_result_uncertain")


def execute(root: Path, operation: str, target: str | None = None) -> dict:
    """status: every target (or one) without prompts; request: exactly one target, only if consent is undetermined."""
    request = operation == "request"
    if operation not in {"status", "request"} or (request and target is None) or (target is not None and target not in TARGETS):
        fail("USAGE", component="permission", phase="parse")
    from .app_host import native_bundle
    bundle = native_bundle(root)
    if not (bundle / "Contents/MacOS/ZeroSpace").is_file():
        fail("preflight_failed", component="permission", phase="launch", detail="host_not_installed")
    if target:
        return {"permissions": _query(bundle, operation, [target])}
    with ThreadPoolExecutor(max_workers=len(STATUS_GROUPS)) as pool:
        results = [pool.submit(_query, bundle, "status", list(group)) for group in STATUS_GROUPS]
        return {"permissions": [row for result in results for row in result.result()]}


def _query(bundle: Path, operation: str, targets: list[str]) -> list[dict]:
    request = operation == "request"
    try:
        response = _launch(bundle, {"operation": operation, "targets": targets}, 130 if request else 10)
    except InstallerError as exc:
        if request or exc.detail != "native_no_reply":
            raise
        return [{"permission": name, "state": "unknown", "requested": False, "detail": "native_no_reply"}
                for name in targets]
    if isinstance(response, dict) and response.get("ok") is False and response.get("error") == "native_busy":
        fail("NATIVE_BUSY", component="permission", phase=operation)
    try:
        rows = response["permissions"]
        if response.get("ok") is not True or not isinstance(rows, list) or [row.get("permission") for row in rows] != targets:
            raise ValueError("permission_response_invalid")
        return [_row(row, request=request) for row in rows]
    except (KeyError, TypeError, ValueError, AttributeError):
        fail("preflight_failed", component="permission", phase="request", detail="native_result_invalid")
