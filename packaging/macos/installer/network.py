from __future__ import annotations

import email.parser
import os
import re
from pathlib import Path
import stat
import subprocess
import time
from typing import Callable
from urllib.parse import urljoin, urlsplit

from .errors import fail


LOW_SPEED_SECONDS = 30
RETRY_DELAYS = (2, 5, 10)
RETRY_CURL = {6, 7, 18, 28, 35, 52, 56}
RETRY_HTTP = {408, 429, 500, 502, 503, 504}


def host_allowed(host: str, allowed_hosts: set[str]) -> bool:
    host = host.lower()
    if host in allowed_hosts:
        return True
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host) or ".." in host:
        return False
    return any(pattern in allowed_hosts and host.endswith(pattern[1:])
               for pattern in ("*.hf.co", "*.huggingface.co"))


def _run_curl(command: list[str], *, env: dict[str, str], body: Path, size_limit: int,
              headers: Path | None = None, on_bytes: Callable[[int, int], None] | None = None) -> tuple[subprocess.CompletedProcess[str] | None, bool]:
    try:
        process = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except OSError:
        return None, False
    oversized = False
    last_reported = -1
    while process.poll() is None:
        try:
            oversized = body.exists() and body.stat().st_size > size_limit
            if on_bytes is not None and headers is not None and headers.exists() and body.exists():
                status, _, content_length = _location(headers.read_bytes())
                received = body.stat().st_size
                if status in {200, 206} and received != last_reported and received <= size_limit:
                    on_bytes(received, size_limit)
                    last_reported = received
        except OSError:
            oversized = True
        if oversized:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
            break
        time.sleep(0.05)
    stdout, stderr = process.communicate()
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr), oversized


def _validate_url(url: str, allowed_hosts: set[str], *, test_mode: bool, fixture_root: Path | None = None) -> None:
    parsed = urlsplit(url)
    loopback = parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    if loopback and test_mode:
        if not parsed.hostname or parsed.hostname.lower() not in allowed_hosts:
            fail("network_policy_violation", component="download", phase="acquire", detail="host not allowlisted")
        marker = fixture_root / ".zerospace-test-fixture-v1" if fixture_root is not None else None
        temporary_root = Path(os.environ.get("TMPDIR", "/tmp")).resolve()
        try:
            if marker is None or marker.is_symlink() or not marker.is_file() or stat.S_IMODE(marker.stat().st_mode) != 0o600:
                raise ValueError
            marker.resolve().relative_to(temporary_root)
        except (OSError, ValueError):
            fail("network_policy_violation", component="download", phase="acquire", detail="loopback fixture marker required")
        return
    if parsed.scheme != "https" or not parsed.hostname or not host_allowed(parsed.hostname, allowed_hosts):
        fail("network_policy_violation", component="download", phase="acquire", detail="host not allowlisted")
    if parsed.username or parsed.password or parsed.fragment or parsed.port not in {None, 443}:
        fail("network_policy_violation", component="download", phase="acquire", detail="URL policy violation")


def _location(headers: bytes) -> tuple[int, str | None, int | None]:
    blocks = [block for block in headers.replace(b"\r\n", b"\n").split(b"\n\n") if block.strip()]
    if not blocks:
        return 0, None, None
    lines = blocks[-1].splitlines()
    try:
        status = int(lines[0].split()[1])
    except (IndexError, ValueError):
        status = 0
    parsed = email.parser.BytesParser().parsebytes(b"\n".join(lines[1:]) + b"\n\n")
    length = parsed.get("Content-Length")
    return status, parsed.get("Location"), int(length) if length and length.isdigit() else None


def download_https(url: str, output: Path, *, expected_size: int, allowed_hosts: set[str], test_mode: bool = False, curl: str = "/usr/bin/curl", fixture_root: Path | None = None,
                   on_event: Callable[..., None] | None = None, exact_size: bool = True) -> None:
    current = url
    redirects = 0
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    retry = 0
    body = output.with_name(f"{output.name}.partial")
    body.unlink(missing_ok=True)
    if on_event:
        on_event("attempt", attempt=1)
    while True:
        _validate_url(current, allowed_hosts, test_mode=test_mode, fixture_root=fixture_root)
        headers = body.with_suffix(body.suffix + ".headers")
        if not exact_size:
            body.unlink(missing_ok=True)
        offset = body.stat().st_size if body.exists() else 0
        headers.unlink(missing_ok=True)
        env = {
            "HOME": str(output.parent / ".empty-home"),
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "LANG": "C", "LC_ALL": "C", "NO_PROXY": "*",
        }
        Path(env["HOME"]).mkdir(mode=0o700, exist_ok=True)
        command = [
            curl, "-q", "--proto", "=https,http", "--tlsv1.2", "--show-error", "--silent",
            "--connect-timeout", "15", "--speed-limit", "1", "--speed-time", str(LOW_SPEED_SECONDS), "--max-redirs", "0",
            "--max-filesize", str(expected_size), "--dump-header", str(headers),
            "--fail", *(["-C", "-"] if offset else []), "--output", str(body), "--write-out", "%{http_code}", current,
        ]
        result, oversized = _run_curl(command, env=env, body=body, size_limit=expected_size,
                                      headers=headers, on_bytes=(lambda received, total: on_event("bytes", received=received, total=total)) if on_event else None)
        if oversized or (body.exists() and body.stat().st_size > expected_size):
            body.unlink(missing_ok=True)
            headers.unlink(missing_ok=True)
            fail("asset_size_mismatch", component=output.name, phase="verify")
        raw_headers = headers.read_bytes() if headers.exists() else b""
        status, location, content_length = _location(raw_headers)
        headers.unlink(missing_ok=True)
        if result is not None and result.returncode == 63:
            body.unlink(missing_ok=True)
            fail("asset_size_mismatch", component=output.name, phase="verify")
        if result is not None and result.returncode == 0 and status in {301, 302, 303, 307, 308}:
            if not offset:
                body.unlink(missing_ok=True)
            if not location or redirects >= 5:
                fail("network_policy_violation", component=output.name, phase="acquire", detail="redirect rejected")
            target = urljoin(current, location)
            _validate_url(target, allowed_hosts, test_mode=test_mode, fixture_root=fixture_root)
            current = target
            redirects += 1
            continue
        if offset and status == 200 and result is not None and result.returncode in {0, 33}:
            body.unlink(missing_ok=True)
            continue  # Server ignored Range. Restart from zero within this attempt.
        if status == 206:
            ranges = re.findall(rb"(?im)^content-range:[ \t]*bytes (\d+)-(\d+)/(\d+)[ \t]*\r?$", raw_headers)
            if not offset or ranges != [(str(offset).encode(), str(expected_size-1).encode(), str(expected_size).encode())]:
                body.unlink(missing_ok=True)
                fail("asset_size_mismatch", component=output.name, phase="verify")
        if exact_size and status in {200, 206} and content_length is not None and content_length != expected_size - offset:
            body.unlink(missing_ok=True)
            fail("asset_size_mismatch", component=output.name, phase="verify")
        if result is not None and result.returncode == 0 and status in {0, 200, 206}:
            if not body.exists() or (exact_size and body.stat().st_size != expected_size):
                body.unlink(missing_ok=True)
                fail("asset_size_mismatch", component=output.name, phase="verify")
            os.chmod(body, 0o600)
            os.replace(body, output)
            return
        transient = status in RETRY_HTTP or (status < 400 and result is not None and result.returncode in RETRY_CURL)
        if transient and retry < len(RETRY_DELAYS):
            if status not in {200, 206} and not offset:
                body.unlink(missing_ok=True)
            time.sleep(RETRY_DELAYS[retry])
            retry += 1
            if on_event:
                on_event("attempt", attempt=retry + 1)
            continue
        body.unlink(missing_ok=True)
        if result is None:
            detail = "could not start curl"
        elif result.returncode == 28 and "operation too slow" in result.stderr.lower():
            detail = f"download speed below 1 byte/s for {LOW_SPEED_SECONDS} seconds"
        elif result.returncode == 28 and ("connect" in result.stderr.lower() or "resolv" in result.stderr.lower()):
            detail = "connection timed out"
        elif result.returncode == 28:
            detail = "network request timed out"
        elif result.returncode == 7:
            detail = "could not connect"
        elif status >= 400 or (result.returncode == 0 and status not in {0, 200}):
            detail = f"HTTP {status}"
        else:
            detail = f"network error: curl exit {result.returncode}"
        fail("download_failed", component=output.name, phase="acquire", detail=detail)
