from __future__ import annotations

from dataclasses import dataclass
import math


EXIT_CODES = {
    "UPDATE_LOCK_BUSY": 3,
    "MAINTENANCE_PENDING": 3,
    "NATIVE_BUSY": 3,
    "NATIVE_OWNER_UNCERTAIN": 8,
    "NATIVE_CLEANUP_UNCONFIRMED": 8,
    "RUN_LEASE_RECOVERY_REQUIRED": 8,
    "RUN_LEASE_REBOOT_UNPROVED": 8,
    "NATIVE_IDENTITY_UNVERIFIED": 5,
    "NATIVE_PERMISSION_REQUIRED": 5,
    "RELEASE_TRUST_REQUIRED": 5,
    "RELEASE_TRUST_MISMATCH": 14,
    "HOST_UPDATE_REQUIRED": 5,
    "HOST_PRODUCT_MISMATCH": 8,
    "CODEX_REQUIRED": 5,
    "CODEX_PLAN_UNSUPPORTED": 5,
    "INSTALL_LOG_UNAVAILABLE": 36,
    "ABANDONED_RUN_RECOVERY_REQUIRED": 8,
    "UPDATE_BLOCKED_TREE_IN_USE": 3,
    "UPDATE_BLOCKED_ACTIVE_TURN": 3,
    "GUI_UNAVAILABLE": 35,
    "GUI_CANCELLED": 3,
    "UPDATE_TIMEOUT": 8,
    "LEGACY_MAINTENANCE_REQUIRED": 5,
    "UNINSTALL_INCOMPLETE": 8,
    "RESIDUE_CONFLICT": 5,
    "CHECK_NOT_CONFIGURED": 5,
    "CHECK_UNAVAILABLE": 5,
    "CHECK_CONFLICT": 5,
    "CHECK_UNSUPPORTED": 5,
    "OK": 0,
    "NOOP": 0,
    "USAGE": 2,
    "unsupported_platform": 10,
    "manifest_invalid": 11,
    "asset_missing": 12,
    "asset_size_mismatch": 13,
    "asset_hash_mismatch": 14,
    "download_failed": 15,
    "archive_invalid": 16,
    "python_invalid": 20,
    "node_invalid": 21,
    "npm_invalid": 22,
    "ffmpeg_invalid": 23,
    "FFMPEG_CAPABILITY_INVALID": 23,
    "python_lock_invalid": 24,
    "node_lock_invalid": 25,
    "model_invalid": 26,
    "preflight_failed": 30,
    "transaction_failed": 31,
    "restore_failed": 32,
    "update_incompatible": 33,
    "pairing_not_ready": 34,
    "PAIRING_START_TIMEOUT": 34,
    "PAIRING_EXPIRED": 34,
    "PAIRING_CANCELLED": 34,
    "PAIRING_BUSY": 34,
    "PAIRING_CLEANUP_FAILED": 34,
    "PAIRING_WORKER_FAILED": 34,
    "QR_ROTATED_UNEXPECTEDLY": 34,
    "WA_WEB_VERSION_UNAVAILABLE": 34,
    "AUTH_STATE_INVALID": 34,
    "AUTH_REVOKED": 34,
    "AUTH_VALIDATION_UNAVAILABLE": 34,
    "AUTH_BINDING_MISMATCH": 34,
    "IDENTITY_UNAVAILABLE": 34,
    "CHANNEL_NOT_DISABLED": 30,
    "ENABLE_FAILED": 35,
    "AUDIO_PREPARATION_REQUIRED": 30,
    "path_invalid": 35,
    "permissions_invalid": 36,
    "installed_metadata_invalid": 37,
    "network_policy_violation": 38,
    "ASSET_UNMANIFESTED": 39,
    "BLOCKED_BY_PLAN_DRIFT": 40,
}


@dataclass(slots=True)
class InstallerError(Exception):
    code: str
    component: str = "installer"
    phase: str = "unknown"
    detail: str = ""
    diagnostic: dict | None = None
    activation_error: 'InstallerError | None' = None
    restored: bool | None = None
    child_exit: int | None = None

    @property
    def exit_code(self) -> int:
        return EXIT_CODES.get(self.code, 31)

    def __str__(self) -> str:
        return self.detail or self.code


def fail(code: str, *, component: str = "installer", phase: str = "unknown", detail: str = "",
         diagnostic: dict | None = None) -> None:
    raise InstallerError(code=code, component=component, phase=phase, detail=detail, diagnostic=diagnostic)


START_DIAGNOSTIC_PAIRS = (
    ("imessage", "inspect"), ("imessage", "gui-start"),
    ("imessage", "config"), ("imessage", "drift"), ("whatsapp", "gui-start"),
    ("messaging.toml", "config"), ("messaging.toml", "drift"),
)


def diagnostic_milliseconds(seconds: object, high: int) -> int | None:
    """Measure only; never clamp, extend a deadline, or expose exception text."""
    if type(seconds) not in (int, float) or not 0 <= seconds <= high / 1000 or not math.isfinite(seconds):
        return None
    return round(seconds * 1000)


def start_diagnostic_valid(value: object) -> bool:
    """One optional closed diagnostic shared by the producer and cached reader."""
    if not isinstance(value, dict) or set(value) != {
            "schema_version", "component", "phase", "stage", "cause", "budget_ms", "elapsed_ms", "child_exit"}:
        return False
    if (type(value["schema_version"]) is not int or value["schema_version"] != 1
            or any(type(value[key]) is not str for key in ("component", "phase", "stage", "cause"))
            or (value["component"], value["phase"]) not in START_DIAGNOSTIC_PAIRS
            or value["stage"] not in ("preflight", "confirmation", "unknown")
            or value["cause"] not in ("timeout", "invalid_timeout", "child_exit", "process_unavailable",
                                      "invalid_json", "invalid_response", "output_limit", "unclassified")):
        return False
    if value["stage"] == "unknown":
        return (value["cause"] == "unclassified" and value["budget_ms"] is None
                and value["elapsed_ms"] is None and value["child_exit"] is None)
    if (value["component"], value["phase"]) not in (("imessage", "inspect"),):
        return False
    if (type(value["budget_ms"]) is not int or not 0 <= value["budget_ms"] <= 20000
            or type(value["elapsed_ms"]) is not int or not 0 <= value["elapsed_ms"] <= 120000):
        return False
    child = value["child_exit"]
    return ((type(child) is int and -255 <= child <= 255 and child != 0)
            if value["cause"] == "child_exit" else child is None)
