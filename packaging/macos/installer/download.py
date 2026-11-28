from __future__ import annotations

import os
from pathlib import Path
from typing import Callable

from .errors import fail
from .manifest import Asset
from .metadata import sha256_file
from .network import download_https


def acquire_asset(asset: Asset, *, source: Path, downloads: Path, test_mode: bool = False, curl: str = "/usr/bin/curl",
                  on_event: Callable[..., None] | None = None) -> Path:
    downloads.mkdir(parents=True, exist_ok=True, mode=0o700)
    verified = downloads / f"{asset.id}.verified"
    verified.unlink(missing_ok=True)
    if asset.source_kind == "release-relative":
        candidate = source / asset.source_value
        try:
            resolved_source = source.resolve(strict=True)
            resolved = candidate.resolve(strict=True)
            resolved.relative_to(resolved_source)
        except (OSError, ValueError):
            fail("asset_missing", component=asset.id, phase="acquire")
        if not resolved.is_file() or resolved.is_symlink():
            fail("asset_missing", component=asset.id, phase="acquire")
        partial = downloads / f"{asset.id}.partial.attempt-1"
        with resolved.open("rb") as reader, partial.open("xb") as writer:
            copied = 0
            while True:
                chunk = reader.read(1024 * 1024)
                if not chunk:
                    break
                copied += len(chunk)
                if copied > asset.size:
                    writer.close()
                    partial.unlink(missing_ok=True)
                    fail("asset_size_mismatch", component=asset.id, phase="verify")
                writer.write(chunk)
            writer.flush()
            os.fsync(writer.fileno())
        os.chmod(partial, 0o600)
        if partial.stat().st_size != asset.size:
            partial.unlink(missing_ok=True)
            fail("asset_size_mismatch", component=asset.id, phase="verify")
        os.replace(partial, verified)
    else:
        allowed = {url_host for url_host in asset.allowed_redirect_hosts}
        from urllib.parse import urlsplit
        host = urlsplit(asset.source_value).hostname
        if host:
            allowed.add(host.lower())
        download_https(asset.source_value, verified, expected_size=asset.size, allowed_hosts=allowed, test_mode=test_mode,
                       curl=curl, fixture_root=source, on_event=on_event)
    if verified.stat().st_size != asset.size:
        verified.unlink(missing_ok=True)
        fail("asset_size_mismatch", component=asset.id, phase="verify")
    actual = sha256_file(verified)
    if actual != asset.sha256:
        verified.unlink(missing_ok=True)
        fail("asset_hash_mismatch", component=asset.id, phase="verify", detail=f"expected={asset.sha256} actual={actual}")
    return verified
