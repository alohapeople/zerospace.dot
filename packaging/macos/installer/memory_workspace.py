"""Provision user-owned memory files beside the project instructions."""

import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from .workspace_project import Pending, _write_file


def provision(root, workspace):
    wiki = workspace / "Wiki"
    for directory in (wiki, wiki / "Sources"):
        if directory.is_symlink() or directory.exists() and not directory.is_dir():
            raise Pending("memory_path_conflict")
        directory.mkdir(mode=0o700, exist_ok=True)
    index = wiki / "MEMORY.md"
    if index.is_symlink() or index.exists() and not index.is_file():
        raise Pending("memory_path_conflict")
    if not index.exists():
        _write_file(index, b"# Memory\n", 0o600, exclusive=True)
    database = wiki / "index.sqlite"
    if database.is_symlink() or database.exists() and not database.is_file():
        raise Pending("memory_path_conflict")
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS memory_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        with connection:
            now = datetime.now(timezone.utc)
            connection.executemany("INSERT OR IGNORE INTO memory_meta VALUES(?,?)",
                                   [("capture_since", now.isoformat()), ("provisioned_at", str(now.timestamp()))])
    database.chmod(0o600)
    link = workspace / "pending.md"
    directory = Path(root) / "state/mail-classification"
    target = directory / "pending.md"
    obsolete = directory / "pending-mail.md"
    if link.is_symlink() and link.readlink() == obsolete:
        link.unlink()
    if not link.is_symlink() and not link.exists():
        link.symlink_to(target)
    elif not link.is_symlink() or link.resolve() != target.resolve():
        raise Pending("pending_mail_link_conflict")
    previous = workspace / "pending-mail.md"
    if previous.is_symlink() and previous.readlink() == obsolete:
        previous.unlink()
    if obsolete.is_symlink() or obsolete.is_file():
        obsolete.unlink()
