"""Standalone Panel. The product tree owns a receipt for its external signed bundle."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import time

from .errors import InstallerError, fail
from .metadata import read_metadata, tree_digest

NAME = "ZeroSpace Panel.app"
EXE = "Contents/MacOS/zerospace-panel"
FILES = {EXE, "Contents/Info.plist", "Contents/_CodeSignature/CodeResources",
         "Contents/Resources/AppIcon.icns", "Contents/Resources/LICENSES.txt", "Contents/Resources/Rust.html"}
RECEIPT = "app/panel.sha256"

# Query the exact application, including when a second copy has the same
# identifier. NSRunningApplication.terminate requests a normal, cancellable quit.
_APPLICATIONS = """
ObjC.import('AppKit')
function run(argv) {
    const apps = $.NSRunningApplication.runningApplicationsWithBundleIdentifier('com.zerospace.panel')
    const result = []
    for (let i = 0; i < apps.count; ++i) {
        const app = apps.objectAtIndex(i)
        if (ObjC.unwrap(app.bundleURL.path) !== argv[0] ||
            ObjC.unwrap(app.executableURL.path) !== argv[1]) continue
        const pid = app.processIdentifier
        result.push([pid, app.finishedLaunching])
        if (argv.slice(2).includes(String(pid)) && !app.terminate)
            throw Error('quit refused')
    }
    return JSON.stringify(result)
}
"""


def _applications(target, *, quit_pids=()):
    result = subprocess.run(
        ["/usr/bin/osascript", "-l", "JavaScript", "-e", _APPLICATIONS, "--",
         str(target), str(target / EXE), *map(str, quit_pids)],
        check=True, capture_output=True, timeout=5)
    return dict(json.loads(result.stdout))


def _control_kind(target):
    info = plistlib.loads((target / "Contents/Info.plist").read_bytes())
    return info.get("ZeroSpacePanelControl", "legacy")


def _channel(root, pid):
    from .skills import safe_path
    path = root / "state/installer" / f"panel-{pid}.fifo"
    safe_path(path.parent)
    expected = path.lstat()
    if (not stat.S_ISFIFO(expected.st_mode) or expected.st_uid != os.getuid()
            or expected.st_mode & 0o077 or expected.st_nlink != 1):
        raise ValueError()
    return path, expected


def _send_close(root, identity):
    """Write only to the same user's private FIFO for the observed process."""
    from .app_host import lifetime_module
    path, expected = _channel(root, identity["pid"])
    fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        if not os.path.samestat(expected, os.fstat(fd)) or not lifetime_module().same_process(identity):
            raise ValueError()
        if os.write(fd, b"close\n") != 6:
            raise OSError()
    finally:
        os.close(fd)


def _close(root, metadata, *, transaction_id=None):
    """Doctor and the updater both wait for actual exit, including legacy Panels."""
    from .app_host import lifetime_module, process_gone
    from .update_recovery import load, save
    target = destination(root)
    if not verify(root, metadata, allow_missing=True):
        return False
    native = lifetime_module()
    try:
        running = _applications(target)
        if not running:
            return False
        identities = [native.process_identity(pid) for pid in running]
        if any(app["uid"] != os.getuid() or app["executable"] != str(target / EXE) for app in identities):
            raise ValueError()
        kind = _control_kind(target)
        if transaction_id:
            state = load(root)
            state["panel_reopen"] = transaction_id
            # The journal can be replayed after quit was requested but before
            # exit was confirmed. AppKit can already have dropped these PIDs.
            state["panel_closing"] = identities
            save(root, state)
        if kind == "fifo-v1":
            for identity in identities:
                _send_close(root, identity)
        elif kind == "legacy":
            _applications(target, quit_pids=running)
        else:
            raise ValueError()
        deadline = time.monotonic() + 10
        while not all(process_gone(app) for app in identities) or _applications(target):
            if time.monotonic() >= deadline:
                raise TimeoutError()
            time.sleep(.2)
        return True
    except (OSError, ValueError, plistlib.InvalidFileException, native.NativeProtocolError, subprocess.SubprocessError):
        fail("UPDATE_BLOCKED_TREE_IN_USE", component="panel", phase="swap" if transaction_id else "close",
             detail="Could not confirm that ZeroSpace Panel quit. Close it and retry.")


def pause_for_update(root, transaction_id, previous):
    _close(root, previous, transaction_id=transaction_id)


def _mapped(target):
    """Include processes starting or quitting outside AppKit's inventory."""
    result = subprocess.run(["/usr/sbin/lsof", "-nP", "-a", "-u", str(os.getuid()),
                             "-d", "txt", "-t", str(target / EXE)],
                            capture_output=True, timeout=5)
    # lsof exits with 0 and no PID when other processes only read the file.
    if result.returncode in (0, 1) and not result.stdout and not result.stderr and (target / EXE).is_file():
        return False
    if result.returncode == 0 and result.stdout:
        return True
    raise ValueError("Panel executable use is uncertain")


def require_idle(target, *, moved=False):
    """Never adopt a late launch as a request to restart the user's Panel."""
    try:
        if (moved or not _applications(target)) and not _mapped(target):
            return
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    fail("UPDATE_BLOCKED_TREE_IN_USE", component="panel", phase="swap",
         detail="Could not confirm that ZeroSpace Panel is idle. Close it and retry.")


def _loaded(target, pid):
    # The path alone would also match an old binary after a rename. Intersect
    # this PID's text mappings with the installed executable's inode.
    mapped = subprocess.run(["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid),
                             "-d", "txt", "-t", str(target / EXE)],
                            capture_output=True, timeout=5)
    return mapped.returncode == 0 and mapped.stdout.strip() == str(pid).encode()


def _status(root, metadata):
    target = destination(root)
    result = {"installed_release": metadata["release_id"], "loaded_release": None,
              "state": "missing", "pids": [], "control": None}
    if not verify(root, metadata, allow_missing=True):
        return result
    running = _applications(target)
    result.update(control=_control_kind(target), pids=sorted(running), state="closed")
    if running:
        result["state"] = "unverified"
        # AppKit can report finishedLaunching before Tauri setup runs.
        if result["control"] == "fifo-v1":
            try:
                for pid in running:
                    _channel(root, pid)
            except FileNotFoundError:
                return result
        if all(ready and _loaded(target, pid) for pid, ready in running.items()):
            result.update(state="running", loaded_release=metadata["release_id"])
    return result


def _reopen(root):
    target = destination(root)
    metadata = read_metadata(root)
    if not verify(root, metadata):
        fail("HOST_PRODUCT_MISMATCH", component="panel", phase="resume")
    # A previous attempt can have launched it just before a crash.
    if not _applications(target) and not _mapped(target):
        subprocess.run(["/usr/bin/open", "-n", "-g", str(target)], check=True,
                       capture_output=True, timeout=10)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        result = _status(root, metadata)
        if result["state"] == "running":
            return result
        time.sleep(.2)
    raise TimeoutError()


def doctor(root, action):
    metadata = read_metadata(root)
    try:
        if action in {"close", "restart"}:
            if _close(root, metadata) and action == "restart":
                return _reopen(root)
        return _status(root, metadata)
    except (OSError, ValueError, plistlib.InvalidFileException, subprocess.SubprocessError):
        fail("NATIVE_OWNER_UNCERTAIN", component="panel", phase=action)


def resume_after_update(root, transaction_id, state):
    """A compensating B can complete the reopen requested by A."""
    from .app_host import process_gone
    pending = state.get("panel_reopen")
    if not pending or not (pending == transaction_id or
                           pending == state.get("a") and transaction_id == state.get("b")):
        return False
    try:
        closing = state.pop("panel_closing", [])
        if not isinstance(closing, list) or not all(
                isinstance(app, dict) and type(app.get("pid")) is int and app["pid"] > 0
                and process_gone(app) for app in closing):
            raise ValueError("Panel exit unconfirmed")
        _reopen(root)
    except (InstallerError, OSError, ValueError, subprocess.SubprocessError):
        # An unavailable desktop must not roll back a verified product.
        state.setdefault("warnings", []).append({"component": "panel", "reason": "panel_reopen_unverified"})
    del state["panel_reopen"]
    return True


def destination(root: Path) -> Path:
    from .app_host import native_bundle
    return native_bundle(root).with_name(NAME)


def receipt_hash(pair):
    if pair:
        for item in pair.get("installed_components", {}).get("critical_files", []):
            if item["path"] == RECEIPT:
                return item["sha256"]
    return None


def bound(digest, expected):
    return hashlib.sha256((digest + "\n").encode()).hexdigest() == expected


def inspect(root, metadata, *, allow_missing=False, allow_finder_metadata=False):
    """Keep repairable absence and extra Finder files distinct from an exact match."""
    expected = receipt_hash(metadata)
    if not expected:
        return None  # Releases without a managed panel.
    target = destination(root)
    if any(p.is_symlink() for p in (target, *target.parents)):
        fail("RESIDUE_CONFLICT", component="panel", phase="verify")
    if allow_missing and not target.exists():
        return "missing"
    if bound(tree_digest(target), expected):
        return "verified"
    # Only for non-destructive checks. Never filter a staging or removal digest.
    if allow_finder_metadata and bound(tree_digest(target, runtime_component="panel"), expected):
        return "finder_metadata"
    fail("HOST_PRODUCT_MISMATCH", component="panel", phase="verify")


def verify(root, metadata, *, allow_missing=False, allow_finder_metadata=False):
    state = inspect(root, metadata, allow_missing=allow_missing, allow_finder_metadata=allow_finder_metadata)
    return state in {"verified", "finder_metadata"}


def repair(root, staged, metadata):
    """Publish only an exact match for the installed receipt, without replacing anything."""
    from .transaction import publish_missing
    pairs = prepare(root, staged, metadata)
    if not pairs or pairs[0][0] is None:
        fail("HOST_PRODUCT_MISMATCH", component="panel", phase="repair")
    (source, target), = pairs
    if not bound(tree_digest(source), receipt_hash(metadata)):
        fail("HOST_PRODUCT_MISMATCH", component="panel", phase="repair")
    try:
        publish_missing(source, target)
    except FileExistsError:
        fail("RESIDUE_CONFLICT", component="panel", phase="repair")
    verify(root, metadata)


def prepare(root, staged, previous):
    """Move the verified payload out of app.new before computing product hashes."""
    source = staged / "app.new" / NAME
    owned = receipt_hash(previous)
    if not source.exists() and not source.is_symlink() and not owned:
        return []  # Earlier releases, including R283.
    target = destination(root)
    existing = target.exists() or target.is_symlink()
    if any(p.is_symlink() for p in (target, *target.parents)) or (existing and not owned):
        fail("RESIDUE_CONFLICT", component="panel", phase="stage")
    verify(root, previous, allow_missing=True)
    if not source.exists() and not source.is_symlink():
        return [(None, target)]
    try:
        if source.is_symlink() or any(p.is_symlink() for p in source.rglob("*")):
            raise ValueError()
        if {p.relative_to(source).as_posix() for p in source.rglob("*") if p.is_file()} != FILES:
            raise ValueError()
        info = plistlib.loads((source / "Contents/Info.plist").read_bytes())
        if (info["CFBundleIdentifier"] != "com.zerospace.panel" or info["CFBundleExecutable"] != "zerospace-panel"
                or info["CFBundleIconFile"] != "AppIcon.icns" or info["CFBundlePackageType"] != "APPL"):
            raise ValueError()
        (source / EXE).chmod(0o755)
        subprocess.run(["/usr/bin/codesign", "--verify", "--strict", "--deep", str(source)],
                       check=True, capture_output=True, timeout=15)
        bundle = staged / NAME
        source.rename(bundle)
        with (staged / "app.new/panel.sha256").open("x") as receipt:
            receipt.write(tree_digest(bundle) + "\n")
        return [(bundle, target)]
    except (OSError, KeyError, ValueError, plistlib.InvalidFileException, subprocess.SubprocessError):
        fail("preflight_failed", component="panel", phase="stage")
