"""Quiesce the existing controller and drain Automation before a full update."""
from pathlib import Path
import os
import subprocess
import time

from .errors import fail
from .metadata import atomic_write_json

ROOTS = ("app", "bin", "toolchain")
WORKERS = frozenset({"automation", "imessage", "whatsapp_bridge", "whatsapp_node"})
SERVICES = WORKERS | {"controller", "gateway", "claude"}


def status(root, *, allow_stopped=False):
    from .app_host import lifetime_module
    native = lifetime_module()
    try:
        for attempt in range(3):
            try:
                state = native._private_json(root / "state/services/status.json")
                break
            except native.NativeProtocolError as exc:
                if str(exc) != 'native_record_changed' or attempt == 2:
                    raise
                time.sleep(.01)
    except FileNotFoundError:
        if allow_stopped:
            return {}
        raise
    if not native.same_process(state["identity"]):
        if allow_stopped:
            return {}
        fail("NATIVE_OWNER_UNCERTAIN", component="services", phase="prepare")
    return state


def wait_previous_automation(root, timeout):
    """The previous controller publishes its active job in the existing automation store."""
    import sqlite3
    from contextlib import closing
    database = root / "state/automation/automation.db"
    if not database.exists():
        return
    deadline = time.monotonic() + timeout
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)) as connection:
        while connection.execute("SELECT 1 FROM jobs WHERE running_owner IS NOT NULL LIMIT 1").fetchone():
            if time.monotonic() >= deadline:
                fail("transaction_failed", component="automation", phase="pause", detail="active_work")
            time.sleep(.1)


def pause_workers(root, transaction_id, selected, timeout, *, drain_controller=False):
    state = status(root)
    marker = root / "state/services/update.json"
    request = {"transaction": transaction_id, "services": sorted(selected)}
    if drain_controller:
        request["drain_automation"] = True
    if marker.exists():
        from .app_host import lifetime_module
        if lifetime_module()._private_json(marker) != request:
            fail("NATIVE_OWNER_UNCERTAIN", component="services", phase="pause")
    else:
        atomic_write_json(marker, request)
    deadline = time.monotonic() + timeout
    while True:
        current = status(root)
        if current["run_id"] != state["run_id"] or current["error"]:
            fail("NATIVE_OWNER_UNCERTAIN", component="services", phase="pause")
        if current.get("update") == transaction_id and not selected.intersection(current["services"]):
            automation = current["services"].get("automation")
            if not drain_controller or not automation or automation["state"] == "failed":
                return
            from .app_host import lifetime_module
            try:
                idle = lifetime_module()._private_json(root / "state/mail-classification/service-status.json")
            except FileNotFoundError:
                idle = {}
            if idle.get("update") == transaction_id and idle.get("identity") == automation["identity"]:
                return
        if time.monotonic() >= deadline:
            fail("transaction_failed", component="services", phase="pause", detail="active_work")
        time.sleep(.1)


def release(root, transaction_id):
    marker = root / "state/services/update.json"
    if marker.exists() or marker.is_symlink():
        from .app_host import lifetime_module
        if lifetime_module()._private_json(marker)["transaction"] != transaction_id:
            fail("NATIVE_OWNER_UNCERTAIN", component="services", phase="resume")
        marker.unlink()
