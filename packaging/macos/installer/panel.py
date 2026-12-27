"""Standalone Panel. The product tree owns a receipt for its external signed bundle."""
from __future__ import annotations

import hashlib
from pathlib import Path
import plistlib
import subprocess

from .errors import fail
from .metadata import tree_digest

NAME = "ZeroSpace Panel.app"
EXE = "Contents/MacOS/zerospace-panel"
FILES = {EXE, "Contents/Info.plist", "Contents/_CodeSignature/CodeResources",
         "Contents/Resources/AppIcon.icns", "Contents/Resources/LICENSES.txt", "Contents/Resources/Rust.html"}
RECEIPT = "app/panel.sha256"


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
