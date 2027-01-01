from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Any
from uuid import uuid4

from .errors import InstallerError, fail


METADATA_FIELDS = {
    "schema_version", "transaction_id", "zerospace_version", "release_id", "manifest_schema",
    "manifest_sha256", "source_commit", "bootstrap_version", "installer_version", "toolchain",
    "runtime", "model", "source", "release_assets", "installed_components", "installed_at",
}


def canonical_json(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


_SOURCE_CACHE = re.compile(r"(.+)\.cpython-313(?:\.opt-[12])?\.pyc")


def _runtime_cache_entry(entry: Path, tree: Path, component: str) -> bool:
    if component == "panel":
        if entry.name != ".DS_Store":
            return False
        info = entry.lstat()
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not (info.st_mode & 0o111)
    if component not in {"app", "toolchain"} or (entry.name != "__pycache__" and not entry.name.endswith(".pyc")):
        return False
    prefix = ("venv", "lib", "python3.13", "site-packages") if component == "app" else ("python", "lib", "python3.13")
    if not entry.is_relative_to(tree.joinpath(*prefix)):
        return False
    if entry.name == "__pycache__":
        return stat.S_ISDIR(entry.lstat().st_mode)
    if entry.parent.name != "__pycache__" or not stat.S_ISDIR(entry.parent.lstat().st_mode):
        return False
    match = _SOURCE_CACHE.fullmatch(entry.name)
    if not match or not stat.S_ISREG(entry.lstat().st_mode):
        return False
    source = entry.parent.parent / (match[1] + ".py")
    return not source.is_symlink() and source.is_file()


def tree_digest(path: Path, *, runtime_component: str | None = None) -> str:
    digest = hashlib.sha256()
    if not path.is_dir() or path.is_symlink():
        fail("path_invalid", component=path.name, phase="verify")
    # Every entry starts with this same prefix. Comparing whole paths for each
    # of thousands of files cost as much as reading them.
    offset = len(str(path / "x")) - 1
    entries = [path, *sorted(path.rglob("*"), key=lambda item: os.fsencode(str(item)[offset:]))]
    for entry in entries:
        if runtime_component and entry is not path and _runtime_cache_entry(entry, path, runtime_component):
            continue
        relative = "." if entry is path else str(entry)[offset:]
        info = entry.lstat()
        mode = f"0{stat.S_IMODE(info.st_mode):03o}"
        if stat.S_ISDIR(info.st_mode):
            line = f"D\0{relative}\0{mode}\n".encode()
        elif stat.S_ISREG(info.st_mode):
            line = f"F\0{relative}\0{mode}\0{info.st_size}\0{sha256_file(entry)}\n".encode()
        elif stat.S_ISLNK(info.st_mode):
            line = f"L\0{relative}\0{os.readlink(entry)}\n".encode()
        else:
            fail("path_invalid", component=relative, phase="verify")
        digest.update(line)
    return digest.hexdigest()




def remove_staged_runtime_caches(root: Path) -> None:
    for component in ("app", "toolchain"):
        tree = root / component
        for directory in tree.rglob("__pycache__"):
            if not _runtime_cache_entry(directory, tree, component):
                continue
            for entry in directory.iterdir():
                if _runtime_cache_entry(entry, tree, component):
                    entry.unlink()
            if not any(directory.iterdir()):
                directory.rmdir()


def matches_component_tree(path: Path, name: str, expected: str) -> bool:
    if name not in {"app", "toolchain"}:
        return tree_digest(path) == expected
    # Receipts from before the no-bytecode mode recorded the unfiltered tree.
    return (tree_digest(path, runtime_component=name) == expected
            or tree_digest(path) == expected)


def read_metadata(root: Path) -> dict[str, Any]:
    return read_metadata_file(root / "config" / "installed-release.json")


def _receipt_bytes(path: Path) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
                raise ValueError
            with os.fdopen(fd, "rb", closefd=False) as handle:
                return handle.read()
        finally:
            os.close(fd)
    except (OSError, ValueError):
        fail("installed_metadata_invalid", component="metadata", phase="read")


def read_metadata_file(path: Path) -> dict[str, Any]:
    """Apply the same receipt checks to an active or transaction-owned copy."""
    return _parse_receipt(_receipt_bytes(path))


def _parse_receipt(data: bytes) -> dict[str, Any]:
    from .skills import LAUNCHERS, PREVIOUS_PROJECT_LAUNCHERS, metadata_generation
    try:
        value = json.loads(data.decode("utf-8"))
        valid = (
            isinstance(value, dict)
            and set(value) in (
                METADATA_FIELDS,
                METADATA_FIELDS | {"skill"},
                METADATA_FIELDS | {"skill", "messaging_skill"},
                METADATA_FIELDS | {"skill", "messaging_skill", "channel_skill"},
                METADATA_FIELDS | {"skill", "messaging_skill", "channel_skill", "planner_skill"},
                METADATA_FIELDS | {"skill", "messaging_skill", "channel_skill", "planner_skill", "automation_skill"},
                METADATA_FIELDS | {"skill", "messaging_skill", "channel_skill", "planner_skill", "automation_skill", "mail_skill"},
                METADATA_FIELDS | {"skill", "messaging_skill", "channel_skill", "planner_skill", "automation_skill", "mail_skill", "calendar_skill"},
                METADATA_FIELDS | {"skill", "messaging_skill", "channel_skill", "planner_skill", "automation_skill", "mail_skill", "calendar_skill", "notes_skill", "contacts_skill", "reminders_skill"},
                METADATA_FIELDS | {"skill", "messaging_skill", "channel_skill", "planner_skill", "automation_skill", "mail_skill", "calendar_skill", "notes_skill", "contacts_skill", "reminders_skill", "doctor_skill"},
                METADATA_FIELDS | {"skill", "messaging_skill", "channel_skill", "planner_skill", "automation_skill", "mail_skill", "calendar_skill", "notes_skill", "contacts_skill", "reminders_skill", "doctor_skill", "links_skill"},
                METADATA_FIELDS | {"skill", "messaging_skill", "channel_skill", "planner_skill", "automation_skill", "mail_skill", "calendar_skill", "notes_skill", "contacts_skill", "reminders_skill", "doctor_skill", "links_skill", "secrets_skill"},
                METADATA_FIELDS | {"skill", "messaging_skill", "channel_skill", "planner_skill", "automation_skill", "mail_skill", "calendar_skill", "notes_skill", "contacts_skill", "reminders_skill", "doctor_skill", "links_skill", "secrets_skill", "claude_skill"},
                METADATA_FIELDS | {"skill", "messaging_skill", "channel_skill", "planner_skill", "automation_skill", "mail_skill", "calendar_skill", "notes_skill", "contacts_skill", "reminders_skill", "doctor_skill", "links_skill", "secrets_skill", "claude_skill", "inbox_zero_skill"},
                METADATA_FIELDS | {"skill", "messaging_skill", "channel_skill", "planner_skill", "automation_skill", "mail_skill", "calendar_skill", "notes_skill", "contacts_skill", "reminders_skill", "doctor_skill", "links_skill", "secrets_skill", "inbox_zero_skill"},
                METADATA_FIELDS | {"skill", "messaging_skill", "channel_skill", "planner_skill", "automation_skill", "mail_skill", "calendar_skill", "notes_skill", "contacts_skill", "reminders_skill", "doctor_skill", "links_skill", "secrets_skill", "inbox_zero_skill", "browser_skill"},
                METADATA_FIELDS | {"skill", "messaging_skill", "channel_skill", "planner_skill", "automation_skill", "mail_skill", "calendar_skill", "notes_skill", "contacts_skill", "reminders_skill", "doctor_skill", "links_skill", "secrets_skill", "inbox_zero_skill", "browser_skill", "desktop_skill"},
                METADATA_FIELDS | {"skill", "messaging_skill", "channel_skill", "planner_skill", "automation_skill", "mail_skill", "calendar_skill", "notes_skill", "contacts_skill", "reminders_skill", "doctor_skill", "secrets_skill", "inbox_zero_skill", "browser_skill", "desktop_skill"},
                METADATA_FIELDS | {spec.metadata_key for spec in PREVIOUS_PROJECT_LAUNCHERS},
                METADATA_FIELDS | {spec.metadata_key for spec in LAUNCHERS},
            )
            and value.get("schema_version") == 1
            and value.get("manifest_schema") == 1
            and isinstance(value.get("transaction_id"), str) and re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9]+-[0-9a-f]{16}", value["transaction_id"])
            and isinstance(value.get("release_id"), str) and re.fullmatch(r"zerospace-[0-9A-Za-z.+-]+-darwin-arm64\.[0-9]+\+[0-9a-f]{12}", value["release_id"])
            and isinstance(value.get("manifest_sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", value["manifest_sha256"])
            and all(isinstance(value.get(field), str) and value[field] for field in ("zerospace_version", "source_commit", "bootstrap_version", "installer_version", "installed_at"))
            and isinstance(value.get("toolchain"), dict)
            and set(value["toolchain"]) == {"python", "node", "npm", "ffmpeg"}
            and all(isinstance(item, str) and item for item in value["toolchain"].values())
            and isinstance(value.get("runtime"), dict)
            and set(value["runtime"]) == {"mlx", "mlx_whisper", "baileys"}
            and all(isinstance(item, str) and item for item in value["runtime"].values())
            and isinstance(value.get("model"), dict)
            and set(value["model"]) == {"repository", "revision", "path", "files"}
            and value["model"].get("path") == "models/mlx-community--whisper-large-v3-turbo"
            and isinstance(value["model"].get("files"), list)
            and isinstance(value.get("source"), dict)
            and set(value["source"]) == {"transport", "base"}
            and value["source"].get("transport") in {"local-directory", "github-release-https"}
            and isinstance(value["source"].get("base"), str) and bool(value["source"]["base"])
            and isinstance(value.get("release_assets"), list)
            and isinstance(value.get("installed_components"), dict)
            and set(value["installed_components"]) == {"app", "bin", "toolchain", "critical_files"}
        )
        if not valid:
            raise ValueError
        if "skill" in value and metadata_generation(value) == "invalid":
            raise ValueError
        return value
    except (OSError, ValueError, json.JSONDecodeError):
        fail("installed_metadata_invalid", component="metadata", phase="read")


def restore_metadata(previous: Path, active: Path) -> None:
    """Keep the live commit authority readable throughout a rollback."""
    data = _receipt_bytes(previous)
    if (active.exists() or active.is_symlink()) and _receipt_bytes(active) == data:
        return
    _parse_receipt(data)
    _atomic_write_bytes(active, data, 0o600, overwrite=True)


def atomic_write_json(path: Path, value: Any, mode: int = 0o600, *, overwrite: bool = True) -> None:
    _atomic_write_bytes(path, canonical_json(value), mode, overwrite=overwrite)


def _atomic_write_bytes(path: Path, payload: bytes, mode: int, *, overwrite: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{uuid4().hex}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(temp, flags, mode)
    try:
        try:
            remaining = memoryview(payload)
            while remaining:
                count = os.write(fd, remaining)
                if count <= 0: raise OSError("atomic_json_short_write")
                remaining = remaining[count:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(temp, mode)
        if overwrite:
            os.replace(temp, path)
        else:
            os.link(temp, path, follow_symlinks=False)
    finally:
        # Only this call's temporary belongs to us, even after publication.
        # An error after link/replace must never remove the published winner.
        temp.unlink(missing_ok=True)
    directory_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


NOT_INSTALLED = "not-installed"


def audio_component_declared(metadata: dict | None, component: str) -> bool:
    """Check which optional audio components the metadata declares.

    Without metadata, expect the component as in earlier releases.
    """
    if metadata is None:
        return True
    if component == "ffmpeg":
        return metadata["toolchain"]["ffmpeg"] != NOT_INSTALLED
    return bool(metadata["model"]["files"])


def audio_component_expected(root: Path, component: str) -> bool:
    try:
        return audio_component_declared(read_metadata(root), component)
    except InstallerError:
        return True
