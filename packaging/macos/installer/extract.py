from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
import stat
import struct
import tarfile
import zipfile

from .errors import fail


MAX_ENTRIES = 50_000
MAX_EXPANDED = 2 * 1024 * 1024 * 1024


def _member_path(name: str, *, directory: bool) -> PurePosixPath:
    if directory and name.endswith("/"):
        name = name[:-1]
    if not name or name.startswith("/") or "\\" in name or "//" in name:
        fail("archive_invalid", component="archive", phase="extract", detail="unsafe member path")
    if any(ord(char) < 32 or char == "\x7f" for char in name):
        fail("archive_invalid", component="archive", phase="extract", detail="control character")
    path = PurePosixPath(name)
    if any(part in {"", ".", ".."} for part in path.parts):
        fail("archive_invalid", component="archive", phase="extract", detail="traversal")
    if len(name.encode("utf-8")) > 1024 or any(len(part.encode("utf-8")) > 255 for part in path.parts):
        fail("archive_invalid", component="archive", phase="extract", detail="member path too long")
    return path


def _safe_link(member: PurePosixPath, target: str, root_name: str) -> str:
    if not target or target.startswith("/") or "\\" in target:
        fail("archive_invalid", component=str(member), phase="extract", detail="unsafe symlink")
    parts: list[str] = list(member.parent.parts)
    for part in PurePosixPath(target).parts:
        if part in {"", "."}:
            continue
        if part == "..":
            if not parts:
                fail("archive_invalid", component=str(member), phase="extract", detail="symlink escape")
            parts.pop()
        else:
            parts.append(part)
    if not parts or parts[0] != root_name:
        fail("archive_invalid", component=str(member), phase="extract", detail="symlink escape")
    return target


def _link_destination(member: PurePosixPath, target: str) -> PurePosixPath:
    parts: list[str] = list(member.parent.parts)
    for part in PurePosixPath(target).parts:
        if part in {"", "."}:
            continue
        if part == "..":
            parts.pop()
        else:
            parts.append(part)
    return PurePosixPath(*parts)


def _reject_symlink_cycles(links: dict[PurePosixPath, PurePosixPath]) -> None:
    for origin in links:
        seen = {origin}
        current = links[origin]
        while current in links:
            if current in seen:
                fail("archive_invalid", component=str(origin), phase="extract", detail="symlink cycle")
            seen.add(current)
            current = links[current]


def _validate_link_resolution(links: dict[PurePosixPath, str], root_name: str) -> None:
    from collections import deque
    for origin, target in links.items():
        resolved = list(origin.parent.parts)
        pending = deque(target.split("/"))
        hops = 0
        while pending:
            part = pending.popleft()
            if part in {"", "."}:
                continue
            if part == "..":
                if len(resolved) <= 1:
                    fail("archive_invalid", component=str(origin), phase="extract", detail="symlink escape")
                resolved.pop()
                continue
            resolved.append(part)
            current = PurePosixPath(*resolved)
            if current in links:
                hops += 1
                if hops > 256:
                    fail("archive_invalid", component=str(origin), phase="extract", detail="symlink cycle or depth")
                resolved.pop()
                pending.extendleft(reversed(links[current].split("/")))
        if not resolved or resolved[0] != root_name:
            fail("archive_invalid", component=str(origin), phase="extract", detail="symlink escape")


def _open_regular(destination: Path) -> int:
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)


def _write_all(fd: int, data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        try:
            written = os.write(fd, remaining)
        except InterruptedError:
            continue
        if written <= 0:
            raise OSError("archive member write made no progress")
        remaining = remaining[written:]


def extract_tar(archive_path: Path, destination: Path, *, strip_components: int = 1, max_entries: int = MAX_ENTRIES, max_expanded: int = MAX_EXPANDED) -> None:
    destination.mkdir(parents=True, exist_ok=False, mode=0o700)
    total = 0
    seen: set[str] = set()
    links: list[tuple[Path, str]] = []
    try:
        with tarfile.open(archive_path, "r:*") as archive:
            members = archive.getmembers()
            if not members or len(members) > max_entries:
                fail("archive_invalid", component=archive_path.name, phase="extract")
            roots: set[str] = set()
            parsed: list[tuple[tarfile.TarInfo, PurePosixPath]] = []
            for member in members:
                if member.islnk() or member.isdev() or member.isfifo() or not (member.isdir() or member.isfile() or member.issym()):
                    fail("archive_invalid", component=member.name, phase="extract", detail="unsupported member type")
                path = _member_path(member.name, directory=member.isdir())
                roots.add(path.parts[0])
                if len(path.parts) <= strip_components:
                    if member.isdir():
                        continue
                    fail("archive_invalid", component=member.name, phase="extract")
                relative = PurePosixPath(*path.parts[strip_components:])
                key = str(relative).casefold()
                if key in seen:
                    fail("archive_invalid", component=member.name, phase="extract", detail="duplicate member")
                seen.add(key)
                total += member.size
                if total > max_expanded:
                    fail("archive_invalid", component=archive_path.name, phase="extract", detail="expanded limit")
                parsed.append((member, relative))
            if len(roots) != 1:
                fail("archive_invalid", component=archive_path.name, phase="extract", detail="multiple roots")
            if archive_path.stat().st_size <= 0 or total > archive_path.stat().st_size * 100:
                fail("archive_invalid", component=archive_path.name, phase="extract", detail="compression ratio")
            root_name = next(iter(roots))
            symlink_paths = {str(path) for member, path in parsed if member.issym()}
            link_graph: dict[PurePosixPath, PurePosixPath] = {}
            for member, relative in parsed:
                if member.issym():
                    full_member = PurePosixPath(root_name) / relative
                    _safe_link(full_member, member.linkname, root_name)
                    link_graph[full_member] = _link_destination(full_member, member.linkname)
            _reject_symlink_cycles(link_graph)
            _validate_link_resolution({PurePosixPath(root_name) / relative: member.linkname for member, relative in parsed if member.issym()}, root_name)
            for member, relative in sorted(parsed, key=lambda item: len(item[1].parts)):
                if member.isdir():
                    destination.joinpath(*relative.parts).mkdir(parents=True, exist_ok=True, mode=0o700)
            for member, relative in parsed:
                if any(str(parent) in symlink_paths for parent in relative.parents):
                    fail("archive_invalid", component=member.name, phase="extract", detail="descendant of symlink")
                target_path = destination.joinpath(*relative.parts)
                if member.isdir():
                    continue
                elif member.isfile():
                    source = archive.extractfile(member)
                    if source is None:
                        fail("archive_invalid", component=member.name, phase="extract")
                    fd = _open_regular(target_path)
                    try:
                        remaining = member.size
                        while remaining:
                            chunk = source.read(min(1024 * 1024, remaining))
                            if not chunk:
                                fail("archive_invalid", component=member.name, phase="extract", detail="truncated member")
                            _write_all(fd, chunk)
                            remaining -= len(chunk)
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                else:
                    links.append((target_path, _safe_link(PurePosixPath(root_name) / relative, member.linkname, root_name)))
            for path, target in links:
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.symlink(target, path)
            for path, _ in links:
                try:
                    path.resolve(strict=True).relative_to(destination.resolve())
                except (OSError, ValueError, RuntimeError):
                    fail("archive_invalid", component=path.name, phase="extract", detail="symlink containment")
    except (tarfile.TarError, OSError) as exc:
        fail("archive_invalid", component=archive_path.name, phase="extract", detail=str(exc))


def extract_zip(archive_path: Path, destination: Path, *, strip_components: int = 0, max_entries: int = MAX_ENTRIES, max_expanded: int = MAX_EXPANDED) -> None:
    destination.mkdir(parents=True, exist_ok=False, mode=0o700)
    total = 0
    seen: set[str] = set()
    try:
        with zipfile.ZipFile(archive_path) as archive:
            members = archive.infolist()
            if not members or len(members) > max_entries:
                fail("archive_invalid", component=archive_path.name, phase="extract")
            for member in members:
                directory = member.is_dir()
                path = _member_path(member.filename, directory=directory)
                if len(path.parts) <= strip_components:
                    if directory:
                        continue
                    fail("archive_invalid", component=member.filename, phase="extract")
                relative = PurePosixPath(*path.parts[strip_components:])
                key = str(relative).casefold()
                if key in seen:
                    fail("archive_invalid", component=member.filename, phase="extract", detail="duplicate member")
                seen.add(key)
                mode = member.external_attr >> 16
                file_type = stat.S_IFMT(mode)
                if stat.S_ISLNK(mode) or file_type not in {0, stat.S_IFREG, stat.S_IFDIR}:
                    fail("archive_invalid", component=member.filename, phase="extract", detail="unsupported zip member")
                total += member.file_size
                if total > max_expanded or (member.compress_size and member.file_size / member.compress_size > 100):
                    fail("archive_invalid", component=member.filename, phase="extract", detail="expanded limit")
                target = destination.joinpath(*relative.parts)
                if directory:
                    target.mkdir(parents=True, exist_ok=False, mode=0o700)
                    continue
                fd = _open_regular(target)
                try:
                    with archive.open(member) as source:
                        remaining = member.file_size
                        while remaining:
                            chunk = source.read(min(1024 * 1024, remaining))
                            if not chunk:
                                fail("archive_invalid", component=member.filename, phase="extract")
                            _write_all(fd, chunk)
                            remaining -= len(chunk)
                    os.fsync(fd)
                finally:
                    os.close(fd)
    except (zipfile.BadZipFile, OSError) as exc:
        fail("archive_invalid", component=archive_path.name, phase="extract", detail=str(exc))


def validate_macho_arm64(path: Path) -> None:
    try:
        with path.open("rb") as source:
            header = source.read(4096)
    except OSError as exc:
        fail("archive_invalid", component=path.name, phase="verify", detail=str(exc))
    magic = header[:4]
    arm64 = 0x0100000C
    valid = False
    if magic == b"\xcf\xfa\xed\xfe" and len(header) >= 8:
        valid = struct.unpack("<I", header[4:8])[0] == arm64
    elif magic == b"\xfe\xed\xfa\xcf" and len(header) >= 8:
        valid = struct.unpack(">I", header[4:8])[0] == arm64
    elif magic in {b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca"} and len(header) >= 8:
        endian = ">" if magic == b"\xca\xfe\xba\xbe" else "<"
        count = struct.unpack(endian + "I", header[4:8])[0]
        valid = any(len(header) >= 12 + index * 20 and struct.unpack(endian + "I", header[8 + index * 20:12 + index * 20])[0] == arm64 for index in range(min(count, 64)))
    if not valid:
        fail("archive_invalid", component=path.name, phase="verify", detail="not a Mach-O binary")
