"""Admission and repair of the immutable multilingual memory bundle."""

import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile

from .download import acquire_asset
from .errors import fail
from .extract import extract_tar
from .manifest import _validate_asset
from .metadata import tree_digest
from .transaction import publish_missing


def ensure(root, runtime, *, source=None, manifest=None, check_only=False, test_mode=False, logger=None):
    lock_path = runtime / "app/libexec/memory-embedding-lock.json"
    try:
        raw = lock_path.read_bytes()
        lock = json.loads(raw)
        asset = _validate_asset(lock["asset"])
    except (OSError, ValueError, TypeError, KeyError):
        fail("manifest_invalid", component="embeddinggemma2", phase="verify")
    if asset.id != "embeddinggemma2" or Path(asset.destination).parts != ("models", asset.version):
        fail("manifest_invalid", component="embeddinggemma2", phase="verify")
    if manifest is not None and hashlib.sha256(raw).hexdigest() != manifest.asset("memory-embedding-lock").sha256:
        fail("manifest_invalid", component="embeddinggemma2", phase="verify")
    target = root / asset.destination
    library = runtime / "app/libexec/vec0.dylib"

    def probe(bundle):
        command = [str(runtime / "app/venv/bin/python"), "-B", "-X", "pycache_prefix=/dev/null", "-I", "-m", "zerospace_memory.embeddings",
                   str(bundle), str(library)]
        try:
            subprocess.run(command, check=True, timeout=180, capture_output=True)
        except (OSError, subprocess.SubprocessError) as exc:
            fail("preflight_failed", component="embeddinggemma2", phase="verify",
                 detail="The local multilingual retrieval test failed: " + str(exc))

    if root.is_symlink() or target.parent.is_symlink() or target.is_symlink():
        fail("path_invalid", component="embeddinggemma2", phase="verify")
    if not check_only:
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not target.parent.is_dir():
        fail("preflight_failed", component="embeddinggemma2", phase="verify", detail="Memory model missing")
    directory_fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory_fd, fcntl.LOCK_SH if check_only else fcntl.LOCK_EX)
        if target.is_dir() and tree_digest(target) == lock["tree_sha256"]:
            probe(target)
            return {"state": "ready", "version": asset.version}
        if check_only:
            fail("preflight_failed", component="embeddinggemma2", phase="verify",
                 detail="Memory model missing or damaged. Run zerospace doctor memory --repair.")
        with tempfile.TemporaryDirectory(prefix=".gemma-", dir=target.parent) as scratch:
            work = Path(scratch)
            curl = os.environ.get("ZEROSPACE_TEST_CURL", "/usr/bin/curl") if test_mode else "/usr/bin/curl"
            if logger is not None:
                logger.emit("assets", "acquire", asset_id=asset.id)
            archive = acquire_asset(asset, source=source or work, downloads=work / "downloads",
                                    test_mode=test_mode, curl=curl)
            if logger is not None:
                logger.emit("assets", "verified", asset_id=asset.id)
            staged = work / "model"
            extract_tar(archive, staged)
            # Implicit archive directories inherit the launcher's umask. Pin their private modes too.
            for directory in staged.rglob("*"):
                if not directory.is_symlink() and directory.is_dir():
                    directory.chmod(0o700)
            if tree_digest(staged) != lock["tree_sha256"]:
                fail("asset_hash_mismatch", component="embeddinggemma2", phase="verify")
            probe(staged)
            if target.exists():
                # Darwin RENAME_SWAP leaves the old complete directory in scratch until publication succeeds.
                swap = ctypes.CDLL(None, use_errno=True).renamex_np
                if swap(os.fsencode(staged), os.fsencode(target), 2):
                    error = ctypes.get_errno()
                    raise OSError(error, os.strerror(error))
                os.fsync(directory_fd)
            else:
                publish_missing(staged, target)
        return {"state": "repaired", "version": asset.version}
    finally:
        os.close(directory_fd)
