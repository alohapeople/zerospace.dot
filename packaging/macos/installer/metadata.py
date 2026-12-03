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


def tree_digest(path: Path) -> str:
    digest = hashlib.sha256()
    if not path.is_dir() or path.is_symlink():
        fail("path_invalid", component=path.name, phase="verify")
    entries = [path, *sorted(path.rglob("*"), key=lambda item: os.fsencode(str(item.relative_to(path))))]
    for entry in entries:
        relative = "." if entry == path else entry.relative_to(path).as_posix()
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


def read_metadata(root: Path) -> dict[str, Any]:
    path = root / "config" / "installed-release.json"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
                    raise ValueError
                value = json.load(handle)
        finally:
            os.close(fd)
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
        if "skill" in value:
            from .skills import metadata_generation
            if metadata_generation(value) == "invalid":
                raise ValueError
        return value
    except (OSError, ValueError, json.JSONDecodeError):
        fail("installed_metadata_invalid", component="metadata", phase="read")


def atomic_write_json(path: Path, value: Any, mode: int = 0o600, *, overwrite: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{uuid4().hex}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(temp, flags, mode)
    try:
        try:
            payload = canonical_json(value)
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
    """FFmpeg y el modelo Whisper son opcionales; la metadata declara cuáles existen.

    Sin metadata se espera el componente (comportamiento conservador de las releases anteriores).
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
