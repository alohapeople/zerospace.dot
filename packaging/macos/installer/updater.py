"""One launchd job per user. The authenticated bootstrap owns the actual update."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote, urlsplit

from . import skills
from .errors import InstallerError, fail
from .logging import EventLogger
from .metadata import sha256_file

LABEL = "com.alohapeople.zerospace.update"


def start(root, source, pin, *, test_mode=False, delay_seconds=0):
    import fcntl
    directory = root/'state/installer'
    skills.safe_path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory/'admission.lock'
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            fail('NATIVE_OWNER_UNCERTAIN', component='admission', phase='lock')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fail('MAINTENANCE_PENDING', component='admission', phase='lock')
        return _start(root, source, pin, test_mode=test_mode, delay_seconds=delay_seconds)
    finally:
        os.close(fd)


def _start(root, source, pin, *, test_mode=False, delay_seconds=0):
    from .cli import _safe_release_source, _transaction_id
    from .network import _validate_url
    if type(delay_seconds) is not int or delay_seconds < 0 or not source or not re.fullmatch(r"[a-f0-9]{64}", pin or ""):
        fail("USAGE", component="update", phase="parse")
    if not (root / "config/installed-release.json").is_file():
        fail("preflight_failed", component="update", phase="admission", detail="ZeroSpace is not installed")
    if urlsplit(source).scheme:
        url = urlsplit(source)
        _validate_url(source, {url.hostname} if url.hostname else set(), test_mode=False)
        if url.query:
            fail("network_policy_violation", component="source", phase="parse")
    else:
        _safe_release_source(source)
    ctl = os.environ.get("ZEROSPACE_TEST_LAUNCHCTL", "/bin/launchctl") if test_mode else "/bin/launchctl"
    label = os.environ.get("ZEROSPACE_TEST_LABEL_PREFIX", LABEL) + ".update" if test_mode else LABEL
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{label}"
    def loaded():
        return subprocess.run([ctl, "print", target], capture_output=True, timeout=8).returncode == 0
    from .metadata import atomic_write_json
    from .app_host import lifetime_module
    admission = root/'state/installer/admission.json'
    def active():
        try:
            record = lifetime_module()._private_json(admission)
        except FileNotFoundError:
            fail('MAINTENANCE_PENDING', component='admission', phase='identity', detail='unclassified_existing_job')
        if (record.get('source'), record.get('pin')) != (source, pin):
            fail('RESIDUE_CONFLICT', component='admission', phase='request', detail='different_update_running')
        return {"message": "update already running", "attempt": record['attempt'],
                "next_action": "doctor update status --json"}
    if loaded():
        return active()
    attempt = _transaction_id()
    atomic_write_json(admission, {'attempt': attempt, 'source': source, 'pin': pin})
    jobdir = Path(tempfile.mkdtemp(prefix=".ZeroSpace.update.", dir=root.parent))
    # The supervisor lives outside app/bin/toolchain. Its child execs into the
    # authenticated bootstrap before any replaceable product files move.
    shell = 'dir=$1; ctl=$2; target=$3; shift 3; "$@"; rc=$?; /bin/rm -rf "$dir"; "$ctl" bootout "$target"; exit "$rc"'
    env = {"HOME": str(Path.home()), "ZEROSPACE_UPDATE_ATTEMPT": attempt}
    if test_mode:
        env.update({k: v for k, v in os.environ.items() if k.startswith("ZEROSPACE_TEST_") or k == "ZEROSPACE_INSTALL_TEST_MODE"})
    args = ["/bin/sh", "-c", shell, "zerospace-update", str(jobdir), ctl, target,
            str(root / "toolchain/python/bin/python3.13"), "-B", "-X", "pycache_prefix=/dev/null", "-I", "-s", "-E",
            str(Path(sys.argv[0]).resolve()), "update-worker", str(root), source, pin, str(delay_seconds)]
    plist = jobdir / "update.plist"
    try:
        plist.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": args, "EnvironmentVariables": env,
                                        "WorkingDirectory": "/", "RunAtLoad": True}))
        try:
            result = subprocess.run([ctl, "bootstrap", domain, str(plist)], capture_output=True, timeout=10)
        except subprocess.TimeoutExpired:
            if loaded():
                return active()
            raise
        if result.returncode:
            if loaded():
                shutil.rmtree(jobdir)
                return active()
            fail("transaction_failed", component="launchd", phase="start")
    except BaseException:
        shutil.rmtree(jobdir, ignore_errors=True)
        raise
    return {"message": "update started", "attempt": attempt, "next_action": "doctor update status --json"}


def _remote_release(root, source, pin):
    from .app_host import authenticated_manifest
    from .manifest import load_and_validate_manifest
    from .network import download_https
    base = source.removesuffix("/manifest.json").rstrip("/") + "/"
    host = urlsplit(base).hostname
    allowed = {host}
    if host == "github.com":
        allowed.add("release-assets.githubusercontent.com")
    cache = root / "state/installer/releases"
    skills.safe_path(cache)
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    release = cache / pin
    if release.is_dir():
        skills.safe_path(release)
        authenticated_manifest(release, pin)
        return release
    # Local release inventories reject even unlisted temporary files.
    with tempfile.TemporaryDirectory(dir=cache) as tmp:
        work = Path(tmp)
        staged = work / "release"
        staged.mkdir(mode=0o700)
        part = work / "download"
        download_https(base + "manifest.json", part, expected_size=1024 * 1024, exact_size=False, allowed_hosts=allowed)
        data = part.read_bytes()
        if hashlib.sha256(data).hexdigest() != pin:
            fail("RELEASE_TRUST_MISMATCH", component="manifest", phase="trust")
        manifest = load_and_validate_manifest(data)
        part.rename(staged / "manifest.json")
        for asset in manifest.assets:
            if asset.source_kind != "release-relative":
                continue
            url = base + quote(asset.source_value, safe="/")
            download_https(url, part, expected_size=asset.size, allowed_hosts=allowed)
            if sha256_file(part) != asset.sha256:
                fail("asset_hash_mismatch", component=asset.id, phase="verify")
            destination = staged / asset.source_value
            destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            part.rename(destination)
        staged.rename(release)
    return release


def execute(root, source, pin, *, test_mode, delay_seconds=0, wait=None):
    from .cli import _update_via_bootstrap
    attempt = os.environ.get("ZEROSPACE_UPDATE_ATTEMPT", "")
    if type(delay_seconds) is not int or delay_seconds < 0 or not re.fullmatch(r"[a-zA-Z0-9-]{1,96}", attempt) or not re.fullmatch("[a-f0-9]{64}", pin):
        fail("USAGE", component="update", phase="admission")
    logger = EventLogger(root, attempt)
    previous_single = os.environ.get("ZEROSPACE_UPDATE_SINGLE_ATTEMPT")
    try:
        os.environ["ZEROSPACE_UPDATE_SINGLE_ATTEMPT"] = "1"
        logger.update_progress(delay_seconds=delay_seconds)
        if delay_seconds:
            (wait or time.sleep)(delay_seconds)  # Once per admitted worker, before all activity/application checks and existing retries.
        if urlsplit(source).scheme:
            source = str(_remote_release(root, source, pin))
        _update_via_bootstrap(source, root, test_mode=test_mode, expected_manifest_sha256=pin, json_mode=True)
    except Exception as exc:
        logger.finish_failure(exc if isinstance(exc, InstallerError) else InstallerError("transaction_failed"))
        raise
    finally:
        if previous_single is None:
            os.environ.pop("ZEROSPACE_UPDATE_SINGLE_ATTEMPT", None)
        else:
            os.environ["ZEROSPACE_UPDATE_SINGLE_ATTEMPT"] = previous_single
