"""The small native app integration for the existing installer.

No public transport or second lifecycle engine is defined here.
"""
from __future__ import annotations

from contextlib import closing, contextmanager, nullcontext
import ctypes
from datetime import datetime, timezone
import hashlib
import json
import fcntl
import os
from pathlib import Path
import plistlib
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from uuid import UUID, uuid4

from .manifest import newer_release

RECEIPT_FIELDS = {
    "schema_version", "bundle_id", "launch_mode", "host_version", "host_source_sha256",
    "host_tree_sha256", "status", "product_release_id", "product_manifest_sha256",
    "transaction_id", "source_directory", "expected_manifest_sha256",
}

JOB_ROLES = {
    "com.alohapeople.zerospace.mail": "mail",
    "com.alohapeople.zerospace.imessage": "imessage",
    "com.alohapeople.zerospace.whatsapp-bridge": "whatsapp_bridge",
    "com.alohapeople.zerospace.whatsapp-baileys": "node",
    "com.alohapeople.zerospace.resident": "resident",
}
SERVICE_START_ORDER = ("node", "imessage", "whatsapp_bridge", "mail", "resident")
SERVICE_STOP_ORDER = ("resident", "mail", "imessage", "whatsapp_bridge", "node")
PEOPLE_OPERATIONS = ("list", "find", "add", "update", "link", "unlink", "revoke",
                     "policy", "set-input", "set-routine", "grant", "withdraw")
KEEP_AWAKE_LABEL = "com.alohapeople.zerospace.caffeinate"
KEEP_AWAKE_ARGUMENTS = ["/usr/bin/caffeinate", "-i"]
RUN_FIELDS = {"schema_version", "run_id", "boot_id", "role", "host_identity", "child_identity",
              "host_source_sha256", "phase", "cleanup_confirmed", "child_exit", "updated_at"}
IDENTITY_FIELDS = {"pid", "ppid", "uid", "started_sec", "started_usec", "executable"}
OUTPUT_DIAGNOSTIC_FIELDS = {"schema_version", "attempt_id", "root", "executor_directory", "source_directory",
    "manifest_sha256", "bootstrap_sha256", "host_tree_sha256", "host_identity", "installer_identity", "boot_id",
    "reason", "created_at", "stdout_eof", "stderr_eof", "closure"}
OUTPUT_CLOSURE_FIELDS = {"observer_identity", "boot_id", "wait_observed", "exit_status", "stdout_eof", "stderr_eof",
    "transaction_id", "terminal_state", "terminal_projection", "terminal_receipt_sha256"}
MINIMAL_HOST_VERSION = "1.0.3"
SUPPORTED_HOST_VERSIONS = ("1.0.0", "1.0.1", "1.0.2", MINIMAL_HOST_VERSION)
APPROVED_HOST_TREE = "6bb3a44eb6f8d173dde6ab0dd3a1b47dcf81f5b7307e526bfcf595ac5dd9931b"
MINIMAL_HOST_ARCHIVE = "d16683510da48c4764a58b7f039401ea2e50818edef4f02f0439ef88c57736f9"
MINIMAL_HOST_SOURCE = "d06907658dede9b8d55fb18d90d6f85c856a54eaafbe44596982356e8a581bae"
MINIMAL_HOST_TREE = "64dcb5fc8aaf86f22e606d1f7742314328f89e961c2db798475396993287c9ea"
# Keep the signed R291 inputs readable for migration and rollback.
R291_HOST_ARCHIVE = "8d00f6ace323871abb05528e6dfbaea97878a4706760b63b8e8470957ea1272a"
R291_HOST_SOURCE = "568cb0ebf982ce6aeeb6f3836c39f202dbbe4f893312ea55432c7643dd101d84"
R291_HOST_TREE = "2861b4588255eac1bb999fa6240b4cd71bb4c29ba4dcd05fa3d766308fd2aff3"
TRIAL_HOST_ARCHIVE = "780266433e23d9766934acb56c3c16484dbb5dd5f3c04c386ff266019aed11b2"
TRIAL_HOST_SOURCE = "bfd10f8e6e3924adcd0c19e65e82297a0754b62bb7f474158ee3dc69553d045c"
TRIAL_HOST_TREE = "9b38efe033de6b7b8a3862d36b129765dfbc2df58bee4759fa42af9c35059885"
LEGACY_MINIMAL_HOST_SOURCE = "2df203a2b43cbdbbd850d47b0da8487b1cd27efb5657c8bc9c7dec63721cbf69"
LEGACY_MINIMAL_HOST_TREE = "09c68f16cbe03d6eb54cde3ef134872a254ecc9e5f7a1213438564a55250baf4"
APPROVED_HOST_ARCHIVES = {
    R291_HOST_ARCHIVE: (R291_HOST_SOURCE, R291_HOST_TREE),
    MINIMAL_HOST_ARCHIVE: (MINIMAL_HOST_SOURCE, MINIMAL_HOST_TREE),
    TRIAL_HOST_ARCHIVE: (TRIAL_HOST_SOURCE, TRIAL_HOST_TREE),
    "e363b3861fe700ce80d6d1e35a5305c0b137a81a204b2167c57c49f0c0745f7d":
        (LEGACY_MINIMAL_HOST_SOURCE, LEGACY_MINIMAL_HOST_TREE),
}
NATIVE_SOURCE_FILES = {
    "build_native.sh", "native/Info.plist.in", "native/ZSApp.h", "native/ZSApp.m",
    "native/ZSRuntime.h", "native/ZSRuntime.m", "native/main.m",
    "native/ZSCalendar.h", "native/ZSCalendar.m", "native/ZSPermission.h", "native/ZSPermission.m",
    "native/ZSLocalServices.h", "native/ZSLocalServices.m", "native/local-notes.js", "native/mail.js",
}
MINIMAL_HOST_SOURCES = frozenset({
    "build_native.sh", "native/Info.plist.in", "native/main.m", "native/ZSRuntime.h", "native/ZSRuntime.m",
    "native/ZSPermission.h", "native/ZSPermission.m", "native/ZSServiceLaunch.h", "native/ZSServiceLaunch.m",
    "native/AppIcon.icns",
})


def uses_minimal_host(root: Path) -> bool:
    path = root / "config/native-app.json"
    if not path.exists() and not path.is_symlink():
        return False
    return lifetime_module()._private_json(path).get("host_version") == MINIMAL_HOST_VERSION


def lifecycle_executable(root: Path, *, minimal: bool | None = None) -> Path:
    if minimal is None:
        minimal = uses_minimal_host(root)
    if minimal:
        return root / "app/libexec/zerospace-service"
    return native_bundle(root) / "Contents/MacOS/ZeroSpace"


def native_bundle(root: Path) -> Path:
    if os.environ.get("ZEROSPACE_INSTALL_TEST_MODE") == "1":
        from .errors import fail
        if (os.environ.get("ZEROSPACE_TEST_ROOT") != str(root) or root.name != "ZeroSpace"
                or root.parent.name != "Application Support" or root.parent.parent.name != "Library"):
            fail("path_invalid", component="native-test-root", phase="prepare")
        return root.parents[2] / "Applications/ZeroSpace.app"
    return Path.home() / "Applications/ZeroSpace.app"


def _authorized_file_bytes(path: Path, expected: str | None, *, limit: int = 1024 * 1024) -> bytes:
    """Hash the bounded bytes before their first JSON interpretation."""
    import hashlib
    from .errors import fail
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        fail("RELEASE_TRUST_REQUIRED", component="manifest", phase="trust")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= limit:
                raise ValueError()
            data = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
        entry = path.lstat()
        identity = lambda s:(s.st_dev, s.st_ino, s.st_uid, s.st_mode, s.st_size, s.st_mtime_ns)
        if identity(before) != identity(after) or identity(after) != identity(entry) or len(data) != before.st_size:
            raise ValueError()
    except (OSError, ValueError):
        fail("RELEASE_TRUST_MISMATCH", component="manifest", phase="trust")
    if hashlib.sha256(data).hexdigest() != expected:
        fail("RELEASE_TRUST_MISMATCH", component="manifest", phase="trust")
    return data


def authenticated_manifest(source: Path, expected: str | None, snapshot: Path | None = None):
    from .manifest import load_and_validate_manifest
    data = _authorized_file_bytes(snapshot or source / "manifest.json", expected)
    return load_and_validate_manifest(data), data


def copy_authorized_bootstrap(source: Path, expected: str, root: Path) -> tuple[Path, Path]:
    """Legacy CLI hands off by exec to authenticated copies outside product trees."""
    import hashlib
    import shutil
    import tempfile
    from .errors import fail
    manifest, data = authenticated_manifest(source, expected)
    asset = manifest.asset(manifest.raw["bootstrap"]["asset"])
    if asset.source_kind != "release-relative" or not 0 < asset.size <= 512 * 1024:
        fail("manifest_invalid", component="bootstrap", phase="handoff")
    path = source / asset.source_value
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size != asset.size:
                raise ValueError()
            script = stream.read(512 * 1024 + 1)
            after = os.fstat(stream.fileno())
        current = path.lstat()
        identity = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)
        if identity(before) != identity(after) or identity(after) != identity(current):
            raise ValueError()
        if len(script) != asset.size or hashlib.sha256(script).hexdigest() != asset.sha256:
            fail("hash_mismatch", component="bootstrap", phase="handoff")
    except (OSError, ValueError):
        fail("asset_invalid", component="bootstrap", phase="handoff")
    directory = Path(tempfile.mkdtemp(prefix=".ZeroSpace.executor.handoff.", dir=root.parent))
    try:
        snapshot = directory / "authorized-manifest.json"
        bootstrap = directory / "zerospace-bootstrap.sh"
        for destination, payload in ((snapshot, data), (bootstrap, script)):
            fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload); stream.flush(); os.fsync(stream.fileno())
        return bootstrap, snapshot
    except BaseException:
        shutil.rmtree(directory)
        raise


def require_external_executor(root: Path) -> None:
    from .errors import fail
    for value in (sys.executable, sys.prefix, __file__):
        path = Path(value).resolve()
        if any(path.is_relative_to(root / name) for name in ("app", "bin", "toolchain")):
            fail("HOST_UPDATE_REQUIRED", component="executor", phase="entry")


def _host_info_matches(bundle: Path, version: str) -> bool:
    info = plistlib.loads((bundle / "Contents/Info.plist").read_bytes())
    return (info.get("CFBundleIdentifier") == "com.alohapeople.zerospace" and info.get("CFBundleExecutable") == "ZeroSpace"
            and info.get("CFBundleVersion") == version)


def validate_prepared_receipt(root: Path, *, path: Path | None = None, payload: dict | None = None,
                              expected_manifest_sha256: str | None = None, verify_host: bool = True) -> dict:
    from .errors import fail
    from .metadata import tree_digest
    try:
        receipt = payload if payload is not None else lifetime_module()._private_json(path or root / "config/native-app.json")
        bundle = native_bundle(root)
        if (set(receipt) != RECEIPT_FIELDS or type(receipt["schema_version"]) is not int or receipt["schema_version"] != 1
                or receipt["bundle_id"] != "com.alohapeople.zerospace" or receipt["launch_mode"] != "native_wrapper_v1"
                or receipt["status"] != "prepared" or receipt["host_version"] not in SUPPORTED_HOST_VERSIONS
                or receipt["product_release_id"] is not None or receipt["product_manifest_sha256"] is not None
                or any(not isinstance(receipt[k], str) or not re.fullmatch(r"[0-9a-f]{64}", receipt[k]) for k in ("host_source_sha256", "host_tree_sha256", "expected_manifest_sha256"))
                or not isinstance(receipt["transaction_id"], str) or not receipt["transaction_id"]
                or not isinstance(receipt["source_directory"], str) or not Path(receipt["source_directory"]).is_absolute()
                or str(Path(receipt["source_directory"]).resolve()) != receipt["source_directory"]
                or (expected_manifest_sha256 is not None and receipt["expected_manifest_sha256"] != expected_manifest_sha256)
                or (verify_host and (tree_digest(bundle) != receipt["host_tree_sha256"] or not _host_info_matches(bundle, receipt["host_version"])))):
            raise ValueError()
        return receipt
    except (OSError, KeyError, ValueError, TypeError, lifetime_module().NativeProtocolError):
        fail("HOST_PRODUCT_MISMATCH", component="native_app", phase="prepared")


def unpack_signed_host(archive: Path, destination: Path) -> Path:
    from .errors import fail
    from .extract import extract_tar
    from .metadata import sha256_file, tree_digest

    expected = APPROVED_HOST_ARCHIVES.get(sha256_file(archive))
    if expected is None:
        fail("asset_hash_mismatch", component="native-host-bundle", phase="verify")
    bundle = destination / "ZeroSpace.app"
    extract_tar(archive, bundle, max_entries=16, max_expanded=1024 * 1024)
    (bundle / "Contents/MacOS/ZeroSpace").chmod(0o700)
    if tree_digest(bundle) != expected[1] or subprocess.run(
        ["/usr/bin/codesign", "--verify", "--strict", str(bundle)], capture_output=True, timeout=10
    ).returncode:
        fail("HOST_PRODUCT_MISMATCH", component="native-host-bundle", phase="verify")
    return bundle


def materialize_native_app(manifest, source: Path, workspace: Path, *, test_mode: bool = False) -> tuple[Path, dict]:
    import gzip
    import io
    import subprocess
    import tarfile
    import zlib
    from .download import acquire_asset
    from .extract import extract_tar
    from .errors import fail
    from .metadata import tree_digest
    asset = manifest.asset("native-host-source")
    if asset.version not in SUPPORTED_HOST_VERSIONS:
        fail("HOST_PRODUCT_MISMATCH", component="native-host", phase="build")
    if asset.compression != "tar.gz" or asset.size > 1024 * 1024:
        fail("manifest_invalid", component=asset.id, phase="native")
    if any(item.id == "native-host-bundle" for item in manifest.assets):
        signed = manifest.asset("native-host-bundle")
        approved = APPROVED_HOST_ARCHIVES.get(signed.sha256)
        if approved is None or asset.sha256 != approved[0]:
            fail("HOST_PRODUCT_MISMATCH", component="native-host-bundle", phase="verify")
        archive = acquire_asset(signed, source=source, downloads=workspace / "native-download", test_mode=test_mode)
        bundle = unpack_signed_host(archive, workspace / "native-host")
        return bundle, {"host_source_sha256": asset.sha256, "host_tree_sha256": approved[1], "host_version": asset.version}
    copied = acquire_asset(asset, source=source, downloads=workspace / "native-download", test_mode=test_mode)
    try:
        with gzip.open(copied, "rb") as stream:
            expanded = stream.read(8 * 1024 * 1024 + 64 * 1024 + 1)
        if len(expanded) > 8 * 1024 * 1024 + 64 * 1024:
            raise ValueError()
        with tarfile.open(fileobj=io.BytesIO(expanded), mode="r:") as archive:
            members = archive.getmembers()
            names = {m.name.removeprefix("native-host-source/") for m in members}
            if asset.version == MINIMAL_HOST_VERSION:
                inventory = MINIMAL_HOST_SOURCES
                if asset.sha256 in {R291_HOST_SOURCE, TRIAL_HOST_SOURCE}:
                    inventory = inventory | {"native/ZSLicense.swift"}
                if asset.sha256 == TRIAL_HOST_SOURCE:
                    inventory = inventory | {"native/ZSLicenseTrial.swift"}
            else:
                inventory = NATIVE_SOURCE_FILES - {"native/mail.js"} if asset.version in {"1.0.0", "1.0.1"} else NATIVE_SOURCE_FILES
            if (len(members) != len(inventory) or names != inventory
                    or any(not m.isfile() or not m.name.startswith("native-host-source/") or m.mode not in {0o644, 0o755} for m in members)
                    or sum(m.size for m in members) > 8 * 1024 * 1024):
                raise ValueError()
    except (OSError, EOFError, ValueError, zlib.error, tarfile.TarError):
        fail("archive_invalid", component=asset.id, phase="native")
    directory = workspace / "native-source"
    extract_tar(copied, directory, max_entries=64, max_expanded=8 * 1024 * 1024)
    if subprocess.run(["/usr/bin/xcode-select", "-p"], capture_output=True, timeout=10).returncode:
        fail("preflight_failed", component="CLT", phase="native", detail="Command Line Tools are required")
    output = workspace / "native-build"
    built = subprocess.run(["/bin/sh", str(directory / "build_native.sh"), "--app", "--output", str(output)],
                           capture_output=True, text=True, timeout=60)
    bundle = output / "ZeroSpace.app"
    if built.returncode or subprocess.run(["/usr/bin/codesign", "--verify", "--strict", str(bundle)], capture_output=True, timeout=10).returncode:
        fail("preflight_failed", component="native-host", phase="build")
    info = plistlib.loads((bundle / "Contents/Info.plist").read_bytes())
    if info.get("CFBundleIdentifier") != "com.alohapeople.zerospace" or info.get("CFBundleVersion") != asset.version:
        fail("HOST_PRODUCT_MISMATCH", component="native-host", phase="build")
    digest = tree_digest(bundle)
    expected_tree = {"1.0.2": APPROVED_HOST_TREE, MINIMAL_HOST_VERSION:
                     next((tree for source, tree in APPROVED_HOST_ARCHIVES.values() if source == asset.sha256), MINIMAL_HOST_TREE)}.get(asset.version)
    if expected_tree is not None and digest != expected_tree:
        fail("HOST_PRODUCT_MISMATCH", component="native-host", phase="build")
    return bundle, {"host_source_sha256": asset.sha256, "host_tree_sha256": digest, "host_version": asset.version}


def require_confirmed_install_output(root: Path) -> None:
    from .errors import fail
    if any(root.parent.glob(".ZeroSpace.install-output-unconfirmed.*")):
        fail("NATIVE_RECOVERY_REQUIRED", component="installer-output", phase="admission")


def validate_output_diagnostic(root: Path, path: Path, source: Path | None, pin: str) -> dict:
    """Only durable observations by the original task/readers cross this boundary."""
    from .errors import fail
    from .metadata import sha256_file, tree_digest
    native = lifetime_module()
    try:
        record = native._private_json(path)
        closure = record.get("closure")
        if (set(record) != OUTPUT_DIAGNOSTIC_FIELDS or type(record["schema_version"]) is not int or record["schema_version"] != 2
                or str(UUID(record["attempt_id"])) != record["attempt_id"]
                or path != root.parent / f".ZeroSpace.install-output-unconfirmed.{record['attempt_id']}.json"
                or record["root"] != str(root) or source is None or record["source_directory"] != str(source)
                or str(source.resolve()) != str(source) or record["manifest_sha256"] != pin
                or any(not isinstance(record[key], str) or not re.fullmatch(r"[0-9a-f]{64}", record[key]) for key in ("manifest_sha256", "bootstrap_sha256", "host_tree_sha256"))
                or not valid_identity(record["host_identity"]) or not valid_identity(record["installer_identity"])
                or record["host_identity"]["executable"] != str(native_bundle(root) / "Contents/MacOS/ZeroSpace")
                or record["installer_identity"]["ppid"] != record["host_identity"]["pid"]
                or record["boot_id"] != boot_id() or record["reason"] != "drain_timeout"
                or not isinstance(record["created_at"], str) or not record["created_at"].endswith("Z")
                or datetime.fromisoformat(record["created_at"].replace("Z", "+00:00")).utcoffset().total_seconds() != 0
                or record["stdout_eof"] is not True or record["stderr_eof"] is not True
                or not isinstance(closure, dict) or set(closure) != OUTPUT_CLOSURE_FIELDS
                or closure["observer_identity"] != record["host_identity"] or closure["boot_id"] != record["boot_id"]
                or closure["wait_observed"] is not True or closure["stdout_eof"] is not True or closure["stderr_eof"] is not True
                or type(closure["exit_status"]) is not int or not 0 <= closure["exit_status"] <= 255):
            raise ValueError("unconfirmed_original_continuity")
        executor = Path(record["executor_directory"]); prefix = ".ZeroSpace.executor.handoff."
        suffix = executor.name[len(prefix):]
        if (executor.parent != root.parent or not executor.name.startswith(prefix) or str(UUID(suffix)) != suffix.lower()
                or any(p.is_symlink() for p in (executor, *executor.parents))
                or not executor.is_dir() or executor.stat().st_uid != os.getuid() or stat.S_IMODE(executor.stat().st_mode) != 0o700):
            raise ValueError("unverified_original_executor")
        snapshot = executor / "authorized-manifest.json"
        snapshot_info = snapshot.lstat()
        if (not stat.S_ISREG(snapshot_info.st_mode) or snapshot_info.st_uid != os.getuid()
                or stat.S_IMODE(snapshot_info.st_mode) != 0o600): raise ValueError("unsafe_authorized_snapshot")
        snapshot_bytes = _authorized_file_bytes(snapshot, pin)
        _authorized_file_bytes(source / "manifest.json", pin)
        manifest = json.loads(snapshot_bytes, object_pairs_hook=native._object)
        assets = [asset for asset in manifest["assets"] if asset["id"] == manifest["bootstrap"]["asset"]]
        bootstrap = executor / "zerospace-bootstrap.sh"
        if (len(assets) != 1 or assets[0]["sha256"] != record["bootstrap_sha256"]
                or bootstrap.stat().st_size != assets[0]["size"]):
            raise ValueError("unverified_original_bootstrap")
        info = bootstrap.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600
                or bootstrap.is_symlink()):
            raise ValueError("changed_original_bootstrap")
        _authorized_file_bytes(bootstrap, record["bootstrap_sha256"], limit=512 * 1024)
        if tree_digest(native_bundle(root)) != record["host_tree_sha256"]:
            raise ValueError("changed_original_host")
        system_receipt = root / "config/native-app.json"
        if sha256_file(system_receipt) != closure["terminal_receipt_sha256"]:
            raise ValueError("changed_terminal_receipt")
        raw = native._private_json(system_receipt)
        if (raw["source_directory"] != str(source) or raw["expected_manifest_sha256"] != pin
                or raw["host_tree_sha256"] != record["host_tree_sha256"]):
            raise ValueError("terminal_attempt_binding_mismatch")
        if closure["terminal_state"] == "installed":
            terminal = installed_pair(root)
            if terminal["launch_mode"] != "native_wrapper_v1" or terminal["manifest_sha256"] != pin:
                raise ValueError("unverified_installed_terminal")
        elif closure["terminal_state"] == "prepared":
            terminal = validate_prepared_receipt(root)
            metadata = root / "config/installed-release.json"
            if metadata.exists() or metadata.is_symlink():
                if installed_pair(root)["launch_mode"] != "legacy": raise ValueError("unverified_prepared_predecessor")
            elif any((root / name).exists() or (root / name).is_symlink() for name in ("app", "bin", "toolchain")):
                raise ValueError("unverified_prepared_absence")
        else:
            raise ValueError("unsupported_terminal_state")
        if terminal != closure["terminal_projection"] or terminal["transaction_id"] != closure["transaction_id"]:
            raise ValueError("changed_c1_terminal")
        return record
    except (OSError, ValueError, KeyError, TypeError, AttributeError, native.NativeProtocolError):
        fail("NATIVE_RECOVERY_REQUIRED", component="output", phase="recovery")


def archive_output_diagnostic(root: Path, path: Path, source: Path, pin: str, *, list_present) -> str:
    from .errors import fail
    from .metadata import sha256_file
    from .transaction import Transaction, current_lock, _fsync_dir
    if current_lock(root.parent, mode="EX") is None:
        fail("NATIVE_OWNER_UNCERTAIN", component="lock", phase="output-recovery")
    with host_exclusive(root):
        record = validate_output_diagnostic(root, path, source, pin)
        if list_present(20.0): fail("NATIVE_OWNER_UNCERTAIN", component="launchagents", phase="output-recovery")
        Transaction.cleanup_evidence(root)
        for role in ("cli", "channel_control"):
            if any(r["phase"] != "clean" or not r["cleanup_confirmed"] for r in service_records(root, role)):
                fail("NATIVE_OWNER_UNCERTAIN", component="runs", phase="output-recovery")
        require_replaceable_tree_idle(root, legacy=False, extra_roots=[native_bundle(root), Path(record["executor_directory"])])
        archive = root.parent / f".ZeroSpace.install-output-archived.{record['attempt_id']}.json"
        identity = path.lstat(); digest = sha256_file(path)
        try:
            os.link(path, archive, follow_symlinks=False)
        except FileExistsError:
            existing = archive.lstat()
            if ((existing.st_dev, existing.st_ino) != (identity.st_dev, identity.st_ino)
                    or lifetime_module()._private_json(archive) != record or sha256_file(archive) != digest):
                fail("RESIDUE_CONFLICT", component="output-archive", phase="recovery")
        _fsync_dir(root.parent)
        current = path.lstat(); saved = archive.lstat()
        if ((current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino)
                or (saved.st_dev, saved.st_ino) != (identity.st_dev, identity.st_ino) or sha256_file(path) != digest):
            fail("NATIVE_RECOVERY_REQUIRED", component="output", phase="recovery")
        validate_output_diagnostic(root, path, source, pin)
        path.unlink(); _fsync_dir(root.parent)
        return archive.name


def prepare_native_app(source: Path, manifest, manifest_bytes: bytes, root: Path, expected: str, *, test_mode: bool = False) -> dict:
    import shutil
    from .cli import _transaction_id
    from .errors import fail
    from .metadata import atomic_write_json
    from .transaction import Transaction, TransactionLock, recover_pending
    require_external_executor(root)
    require_confirmed_install_output(root)
    root.parent.mkdir(parents=True, exist_ok=True)
    with TransactionLock(root.parent):
        # Preparation recovery touches only APP/receipt; never operational jobs.
        if any(p.get("operation") != "native_prepare" for p in (lifetime_module()._private_json(j) for j in root.parent.glob(".ZeroSpace.transaction.*.json"))):
            fail("NATIVE_RECOVERY_REQUIRED", component="transaction", phase="prepare")
        recover_pending(root, list_running=lambda: [], list_present=lambda timeout: [],
                        stop_label=lambda *a, **k: fail("NATIVE_OWNER_UNCERTAIN"), start_label=lambda *a, **k: fail("NATIVE_OWNER_UNCERTAIN"),
                        activation_preflight=lambda: None, restored_preflight=lambda: None)
        path = root / "config/native-app.json"
        bundle = native_bundle(root)
        if path.is_file() and not bundle.exists() and not bundle.is_symlink():
            # Restore the exact signed bytes named by the retained receipt.
            from .transaction import publish_missing
            with host_exclusive(root), tempfile.TemporaryDirectory(dir=root.parent) as scratch:
                receipt = lifetime_module()._private_json(path)
                staged, identity = materialize_native_app(manifest, source, Path(scratch), test_mode=test_mode)
                if any(receipt.get(key) != value for key, value in identity.items()):
                    fail("HOST_PRODUCT_MISMATCH", component="native_app", phase="prepare")
                bundle.parent.mkdir(mode=0o700, exist_ok=True)
                if any(p.is_symlink() for p in bundle.parents):
                    fail("path_invalid", component="native_app", phase="prepare")
                publish_missing(staged, bundle)
        recognize_reinstallation(root, manifest, expected, test_mode=test_mode)
        previous = None
        if path.exists() or path.is_symlink():
            raw = lifetime_module()._private_json(path)
            if raw.get("status") == "installed":
                pair = installed_pair(root)
                if pair["host_source_sha256"] != manifest.asset("native-host-source").sha256:
                    fail("HOST_UPDATE_REQUIRED", component="native_app", phase="prepare")
                return {"status": "INSTALLED", "release_id": pair["release_id"]}
            previous = validate_prepared_receipt(root)
        elif bundle.is_symlink() or (bundle.exists() and not bundle.is_dir()):
            fail("RESIDUE_CONFLICT", component="native_app", phase="prepare")
        tx = _transaction_id(); workspace = root.parent / f".ZeroSpace.staging.{tx}"
        workspace.mkdir(mode=0o700)
        transaction = Transaction(root, tx, manifest.release_id, operation="native_prepare", target_manifest_sha256=expected, temporary_paths=[workspace])
        try:
            if previous is not None and previous["host_source_sha256"] == manifest.asset("native-host-source").sha256:
                staged_bundle = None
                host = {k:previous[k] for k in ("host_source_sha256", "host_tree_sha256", "host_version")}
            else:
                staged_bundle, host = materialize_native_app(manifest, source, workspace, test_mode=test_mode)
                if previous is None and bundle.exists():
                    from .metadata import tree_digest
                    if tree_digest(bundle) != host["host_tree_sha256"]:
                        fail("RESIDUE_CONFLICT", component="native_app", phase="prepare")
                    staged_bundle = None  # Adopt the identical signed app in place.
            receipt = {"schema_version":1,"bundle_id":"com.alohapeople.zerospace","launch_mode":"native_wrapper_v1",
                **host,"status":"prepared","product_release_id":None,"product_manifest_sha256":None,
                "transaction_id":tx,"source_directory":str(source),"expected_manifest_sha256":expected}
            staged_receipt = workspace / "native-app.new.json"; atomic_write_json(staged_receipt, receipt)
            root.mkdir(mode=0o700, exist_ok=True); (root / "config").mkdir(mode=0o700, exist_ok=True)
            for directory in (root, root / "config"):
                if directory.is_symlink() or directory.stat().st_uid != os.getuid() or stat.S_IMODE(directory.stat().st_mode) != 0o700:
                    fail("permissions_invalid", component="root", phase="prepare")
            pairs = [(staged_bundle, bundle)] if staged_bundle is not None else []
            transaction.prepare_host([*pairs, (staged_receipt, path)], previous=previous, target=receipt)
            return {"status":"PREPARED","release_id":manifest.release_id}
        finally:
            if not transaction.journal.exists(): shutil.rmtree(workspace, ignore_errors=True)


def _boot_sysctl(name, value):
    from .errors import fail
    size = ctypes.c_size_t(ctypes.sizeof(value))
    system = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    system.sysctlbyname.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
    if system.sysctlbyname(name, ctypes.byref(value), ctypes.byref(size), None, 0) != 0:
        fail("NATIVE_OWNER_UNCERTAIN", component="native_app", phase="boot")
    return size.value


def boot_id() -> str:
    """The same kern.bootsessionuuid used by the native parent's admission."""
    from .errors import fail
    value = ctypes.create_string_buffer(128)
    if not 0 < _boot_sysctl(b"kern.bootsessionuuid", value) <= len(value):
        fail("NATIVE_OWNER_UNCERTAIN", component="native_app", phase="boot")
    try:
        return str(UUID(value.value.decode("ascii").lower()))
    except (ValueError, UnicodeError):
        fail("NATIVE_OWNER_UNCERTAIN", component="native_app", phase="boot")


def _kernel_boot_time() -> tuple[int, int]:
    from .errors import fail

    class Timeval(ctypes.Structure):
        _fields_ = [("seconds", ctypes.c_long), ("microseconds", ctypes.c_int)]

    value = Timeval()
    if (_boot_sysctl(b"kern.boottime", value) != ctypes.sizeof(value)
            or value.seconds <= 0 or not 0 <= value.microseconds < 1_000_000):
        fail("NATIVE_OWNER_UNCERTAIN", component="native_app", phase="boot")
    return value.seconds, value.microseconds


def valid_identity(identity: dict) -> bool:
    return (isinstance(identity, dict) and set(identity) == IDENTITY_FIELDS
            and all(type(identity[k]) is int for k in IDENTITY_FIELDS - {"executable"})
            and identity["pid"] > 0 and identity["ppid"] >= 0 and identity["uid"] == os.getuid()
            and identity["started_sec"] > 0 and 0 <= identity["started_usec"] < 1_000_000
            and isinstance(identity["executable"], str) and Path(identity["executable"]).is_absolute()
            and os.path.normpath(identity["executable"]) == identity["executable"])


def job_role(label: str) -> str:
    prefix = os.environ.get("ZEROSPACE_TEST_LABEL_PREFIX", "") if os.environ.get("ZEROSPACE_INSTALL_TEST_MODE") == "1" else ""
    return JOB_ROLES[label[len(prefix):] if prefix and label.startswith(prefix) else label]


def keep_awake_label() -> str:
    prefix = os.environ.get("ZEROSPACE_TEST_LABEL_PREFIX", "") if os.environ.get("ZEROSPACE_INSTALL_TEST_MODE") == "1" else ""
    return prefix + KEEP_AWAKE_LABEL


def validate_keep_awake_plist(path: Path) -> dict:
    """The keep-awake agent runs the system caffeinate and nothing else."""
    from .errors import fail
    try:
        if any(p.is_symlink() for p in (path, *path.parents)):
            raise ValueError()
        info = path.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600 or not stat.S_ISREG(info.st_mode):
            raise ValueError()
        with path.open("rb") as stream:
            payload = plistlib.load(stream)
        if (payload["Label"] != keep_awake_label() or payload["ProgramArguments"] != KEEP_AWAKE_ARGUMENTS
                or payload.get("RunAtLoad") is not True or payload.get("KeepAlive") is not True):
            raise ValueError()
        return payload
    except (OSError, ValueError, KeyError, TypeError, plistlib.InvalidFileException):
        fail("NATIVE_OWNER_UNCERTAIN", component="launchagents", phase="keep-awake")


def validate_job_plist(root: Path, label: str, path: Path, *, native: bool) -> dict:
    """Two exact installed layouts; no arbitrary executable outside R."""
    from .errors import fail
    role = job_role(label)
    try:
        if any(p.is_symlink() for p in (path, *path.parents)):
            raise ValueError()
        info = path.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600 or not stat.S_ISREG(info.st_mode):
            raise ValueError()
        with path.open("rb") as stream:
            payload = plistlib.load(stream)
        if role == "node":
            expected = [str(root / "toolchain/node/bin/node"), str(root / "app/whatsapp_baileys/index.js")]
        elif native:
            expected = [str(native_bundle(root) / "Contents/MacOS/ZeroSpace"), "--service", role]
        elif role != "resident":
            entry = {"imessage": "zerospace-imessage-bridge", "whatsapp_bridge": "zerospace-whatsapp-bridge", "mail": "zerospace-automation-service"}[role]
            expected = [str(root / "app/venv/bin" / entry), "--config", str(root / "config/messaging.toml")]
        else:
            raise ValueError()
        environment = payload["EnvironmentVariables"]
        # Both closed layouts remain valid during rollback/removal, when the
        # product tree may have moved. Never infer the old plist from new files.
        keep_alive_valid = (payload.get("KeepAlive") == {"SuccessfulExit": False}
                            or (native and role == "mail" and payload.get("KeepAlive") is False))
        throttle_valid = "ThrottleInterval" not in payload or (native and role == "mail" and payload["ThrottleInterval"] == 120)
        log_name = {"imessage":"imessage", "whatsapp_bridge":"whatsapp-bridge", "node":"whatsapp-baileys", "mail":"mail", "resident":"resident"}[role]
        if (payload["Label"] != label or payload["ProgramArguments"] != expected
                or environment.get("ZEROSPACE_ROOT") != str(root)
                or environment.get("HOME") != str(Path.home())
                or not environment.get("PATH", "").startswith(str(root / "toolchain/ffmpeg/bin") + ":")
                or payload.get("StandardOutPath") != str(root / "logs" / (log_name + ".stdout.log"))
                or payload.get("StandardErrorPath") != str(root / "logs" / (log_name + ".stderr.log"))
                or payload.get("RunAtLoad") is not True or not keep_alive_valid or not throttle_valid
                or (native and role != "node" and payload.get("AssociatedBundleIdentifiers") != ["com.alohapeople.zerospace"])
                or (native and payload.get("WorkingDirectory") != str(root))
                or (role == "node" and environment.get("ZEROSPACE_NATIVE_LAUNCH_MODE", "legacy") != ("native_wrapper_v1" if native else "legacy"))):
            raise ValueError()
        return payload
    except (OSError, ValueError, KeyError, TypeError, plistlib.InvalidFileException):
        fail("NATIVE_OWNER_UNCERTAIN", component="launchagents", phase="plist")


def service_records(root: Path, role: str | None) -> list[dict]:
    """Read bounded own records, preserving incomplete/unclean evidence. role=None reads every role."""
    from .errors import fail
    native = lifetime_module()
    directory = root / "state/native-app/runs"
    try:
        if not directory.exists() and not directory.is_symlink():
            return []
        if (any(p.is_symlink() for p in (directory, *directory.parents))
                or directory.stat().st_uid != os.getuid() or stat.S_IMODE(directory.stat().st_mode) != 0o700):
            raise ValueError()
        paths = list(directory.iterdir())
        if len(paths) > 8192:
            raise ValueError()
        records = []
        for path in paths:
            if re.fullmatch(r"\.[0-9a-f-]{36}\.json\.[0-9a-fA-F-]{36}\.tmp", path.name):
                continue
            record = native._private_json(path)
            version = record.get("schema_version")
            fields = RUN_FIELDS | {"lease"} if version == 2 else RUN_FIELDS
            if (set(record) != fields or type(version) is not int or version not in {1, 2}
                    or not isinstance(record["run_id"], str) or str(UUID(record["run_id"])) != record["run_id"] or path.name != record["run_id"] + ".json"
                    or not isinstance(record["boot_id"], str) or str(UUID(record["boot_id"])) != record["boot_id"]
                    or record["role"] not in {"cli", "imessage", "whatsapp_bridge", "mail", "channel_control"}
                    or record["phase"] not in {"starting", "running", "stopping", "clean", "unclean"}
                    or type(record["cleanup_confirmed"]) is not bool
                    or record["cleanup_confirmed"] != (record["phase"] == "clean")
                    or not valid_identity(record["host_identity"])
                    or (record["child_identity"] is not None and not valid_identity(record["child_identity"]))
                    or (record["phase"] in {"running", "stopping", "clean"} and record["child_identity"] is None)
                    or (record["child_exit"] is not None and (type(record["child_exit"]) is not int or not 0 <= record["child_exit"] <= 255))
                    or (record["phase"] == "clean" and record["child_exit"] is None)
                    or not isinstance(record["host_source_sha256"], str) or re.fullmatch(r"[0-9a-f]{64}", record["host_source_sha256"]) is None
                    or not isinstance(record["updated_at"], str) or not record["updated_at"].endswith("Z")
                    or datetime.fromisoformat(record["updated_at"].replace("Z", "+00:00")).utcoffset().total_seconds() != 0):
                raise ValueError()
            if version == 2:
                lease = record["lease"]
                if (not isinstance(lease, dict) or set(lease) != {"run_id", "device", "inode"}
                        or str(UUID(lease["run_id"])) != lease["run_id"]
                        or (record["role"] != "channel_control" and lease["run_id"] != record["run_id"])
                        or any(type(lease[key]) is not int or lease[key] <= 0 for key in ("device", "inode"))):
                    raise ValueError()
            if role is None or record["role"] == role:
                records.append(record)
        return records
    except (OSError, ValueError, KeyError, TypeError, native.NativeProtocolError):
        fail("NATIVE_OWNER_UNCERTAIN", component="native_app", phase="runs")


RECOVERED_RUNS = "state/native-app/recovered-runs"
_MAIL_WORKER_MARKERS = ("zerospace_mail.cli import main", "-m zerospace_mail", "zerospace_mail/cli.py")


def _run_lease_path(root, record):
    return root / "state/native-app/run-leases" / (record["lease"]["run_id"] + ".lock")


def _run_lease_absent(holder):
    if any(path.is_symlink() for path in holder.parents):
        raise ValueError("unsafe_run_lease_path")
    try:
        holder.lstat()
    except FileNotFoundError:
        return True
    return False


def _run_lease_reboot_proved(root, group, receipt):
    """A later kernel session rules out even unrecorded or reparented descendants."""
    current_boot = boot_id()
    original = group[0]
    if any(row["boot_id"] == current_boot for row in group):
        return False
    since = _kernel_boot_time()
    host, child = _expected_executables(root)
    for row in group:
        if (row["lease"] != original["lease"] or row["boot_id"] != original["boot_id"]
                or row["host_identity"] != original["host_identity"]
                or row["host_source_sha256"] != receipt["host_source_sha256"]
                or datetime.fromisoformat(row["updated_at"]).timestamp() >= since[0] + since[1] / 1_000_000):
            return False
        for identity, expected in ((row["host_identity"], host), (row["child_identity"], child)):
            if identity is not None and (identity["executable"] != expected
                    or (identity["started_sec"], identity["started_usec"]) >= since or not process_gone(identity)):
                return False
    return True


def _archive_leased_run(root, record, *, missing_holder=None):
    native = lifetime_module()
    run = record["run_id"]
    path = root / "state/native-app/runs" / (run + ".json")
    if (missing_holder is not None and not _run_lease_absent(missing_holder)) or native._private_json(path) != record:
        raise ValueError()
    original = path.read_bytes()
    if json.loads(original) != record:
        raise ValueError()
    directory = root / RECOVERED_RUNS
    _ensure_private_dir(directory)
    target = directory / (run + ".record")
    certificate = target.with_suffix(".record.json")
    details = {"kind": "completed_run" if record["cleanup_confirmed"] else "abandoned_run",
               "sha256": hashlib.sha256(original).hexdigest(),
               "run_id": run, "child_exit": record["child_exit"]}
    if target.exists() or target.is_symlink():
        native._private_json(target)
        if target.read_bytes() != original:
            raise ValueError()
    else:
        _atomic_create_private(target, original)
    proof = {"proof": "prior_boot", "recorded_boot_id": record["boot_id"]} if missing_holder is not None else {}
    if certificate.exists() or certificate.is_symlink():
        observed = native._private_json(certificate)
        if any(observed.get(key) != value for key, value in details.items()):
            raise ValueError()
    else:
        _atomic_create_private(certificate, json.dumps(details | proof, sort_keys=True).encode())
    if path.read_bytes() != original or (missing_holder is not None and not _run_lease_absent(missing_holder)):
        raise ValueError()
    path.unlink()
    _fsync_directory(path.parent)
    return {"run_id": run, "role": record["role"], "archive": str(certificate), "kind": details["kind"], **proof}


def recover_leased_runs(root: Path, records: list[dict], *, stopped=False, allow_prior_boot=False) -> list[dict]:
    """Archive verified inactive leases. Under rollback, even clean v2 records must leave the v1 run directory."""
    from .errors import fail
    if not any(record["schema_version"] == 2 for record in records):
        return []
    if not _exclusive_transaction_lock_held(root):
        fail("NATIVE_OWNER_UNCERTAIN", component="lock", phase="run-recovery")
    receipt = _current_pair_receipt(root)
    if receipt is None:
        fail("HOST_PRODUCT_MISMATCH", component="run-record", phase="run-recovery")
    native = lifetime_module()
    recovered = []
    checked_missing = set()
    for record in records:
        if record["schema_version"] != 2:
            continue
        lease = record["lease"]
        holder = _run_lease_path(root, record)
        try:
            if record["cleanup_confirmed"] and not stopped and (
                    (record["role"] == "channel_control" and not allow_prior_boot) or not _run_lease_absent(holder)):
                continue
            if record["host_source_sha256"] != receipt["host_source_sha256"] or any(
                    path.is_symlink() for path in (holder.parent, *holder.parent.parents)):
                raise ValueError()
            try:
                fd = os.open(holder, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                if not _run_lease_absent(holder):
                    raise ValueError()
                if not allow_prior_boot:
                    fail("RUN_LEASE_RECOVERY_REQUIRED", component="run-lease", phase="run-recovery",
                         detail="Use Doctor update status and update recover to verify a missing run lease.")
                if holder not in checked_missing:
                    group = [row for row in records if row["schema_version"] == 2 and
                             row["lease"]["run_id"] == lease["run_id"]]
                    observed = [row for row in service_records(root, None) if row["schema_version"] == 2 and
                                row["lease"]["run_id"] == lease["run_id"]]
                    done = {item["run_id"] for item in recovered}
                    remaining = [row for row in group if row["run_id"] not in done]
                    if (sorted(observed, key=lambda row: row["run_id"]) != sorted(remaining, key=lambda row: row["run_id"])
                            or not _run_lease_reboot_proved(root, group, receipt)):
                        fail("RUN_LEASE_REBOOT_UNPROVED", component="run-lease", phase="run-recovery",
                             detail="Preserve the records. After an authorized Mac restart, use Doctor update recover. "
                                    "If the earlier boot cannot be proved, collect diagnostics.")
                    checked_missing.add(holder)
                recovered.append(_archive_leased_run(root, record, missing_holder=holder))
                continue
            try:
                # st_dev can change across restarts, so it only identifies a lease of the current boot.
                expected = (lease["device"] if record["boot_id"] == boot_id() else os.fstat(fd).st_dev, lease["inode"])
                native.checked_lease(holder, fd, expected)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    if stopped:
                        fail("NATIVE_CLEANUP_UNCONFIRMED", component="run-lease", phase="run-recovery")
                    continue
                native.checked_lease(holder, fd, expected)
                recovered.append(_archive_leased_run(root, record))
            finally:
                os.close(fd)
        except (OSError, ValueError, native.NativeProtocolError):
            fail("NATIVE_OWNER_UNCERTAIN", component="run-lease", phase="run-recovery")
    return recovered


def missing_run_leases(root: Path) -> dict:
    """Diagnose missing paths without writing records, probing locks or starting services."""
    from .errors import InstallerError

    try:
        groups = {}
        for row in service_records(root, None):
            if row["schema_version"] == 2:
                groups.setdefault(_run_lease_path(root, row), []).append(row)
        missing = [group for holder, group in groups.items() if _run_lease_absent(holder)]
        if not missing:
            return {}
    except (OSError, ValueError, InstallerError):
        return {}
    result = {"missing": len(missing), "requires_restart": 0, "eligible_after_restart": 0, "unverified": 0}
    try:
        boot = boot_id()
        receipt = _current_pair_receipt(root)
        for group in missing:
            observed_boots = {row["boot_id"] for row in group}
            if observed_boots == {boot}:
                result["requires_restart"] += 1
            elif receipt is not None and _run_lease_reboot_proved(root, group, receipt):
                result["eligible_after_restart"] += 1
    except (OSError, ValueError, InstallerError):
        pass
    result["unverified"] = result["missing"] - result["requires_restart"] - result["eligible_after_restart"]
    return result


def _live_mail_workers() -> list[int] | None:
    """Pids of processes that look like a mail tick/worker; None when the process table cannot be read (then recovery refuses)."""
    try:
        out = subprocess.run(["/bin/ps", "-axo", "pid=,command="], capture_output=True, text=True, timeout=20, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    found = []
    for line in out.splitlines():
        pid, _, command = line.strip().partition(" ")
        if pid.isdigit() and int(pid) != os.getpid() and any(marker in command for marker in _MAIL_WORKER_MARKERS):
            found.append(int(pid))
    return found


class _HeldLocks:
    """Takes the existing lock files exclusively and keeps them until the recovery is complete (no check-then-act gap).
    Absent lock files are not created. Never deleted, never edited."""

    def __init__(self, paths: list[Path]) -> None:
        self.paths, self.fds = paths, []

    def __enter__(self):
        try:
            for path in self.paths:
                if not path.exists() and not path.is_symlink():
                    continue
                if any(p.is_symlink() for p in (path, *path.parents)):
                    raise OSError("symlink")
                fd = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
                self.fds.append(fd)
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                    raise OSError("unsafe lock")
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.__exit__()
            return None
        return self

    def __exit__(self, *exc):
        for fd in self.fds:
            os.close(fd)                                   # closing releases the flock
        self.fds = []
        return False


def _service_status_proves_stopped(state_dir: Path, child_identity: dict) -> bool:
    """The service's own private status file must say stopped and carry exactly the recorded child identity."""
    path = state_dir / "service-status.json"
    try:
        if any(p.is_symlink() for p in (path, *path.parents)):
            return False
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            return False
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("status") == "stopped" and data.get("identity") == child_identity
    except (OSError, ValueError, AttributeError):
        return False


def _atomic_create_private(path: Path, data: bytes) -> None:
    """Create-only and crash-safe: the final name appears complete or not at all (temporary, fsync, link, directory fsync)."""
    fd, temporary = tempfile.mkstemp(prefix=".recover-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.link(temporary, path)                          # fails if the final name exists: never overwrites
    finally:
        try:
            os.unlink(temporary)
        except OSError:
            pass
    _fsync_directory(path.parent)


def _expected_executables(root: Path) -> tuple[str, str]:
    return (str(lifecycle_executable(root)), str((root / "toolchain/python/bin/python3.13").resolve(strict=True)))


def resident_identity(root: Path) -> dict | None:
    path = root / "state/native-app/resident.json"
    if not path.exists() and not path.is_symlink():
        return None
    record = lifetime_module()._private_json(path)
    identity = record["identity"]
    if (set(record) != {"identity", "boot_id"} or not valid_identity(identity)
            or identity["uid"] != os.getuid() or identity["executable"] != str(lifecycle_executable(root))):
        raise ValueError("invalid_resident_identity")
    return identity if record["boot_id"] == boot_id() else None


def _current_pair_receipt(root: Path):
    """The installed host/product pair, or None. Returns the receipt the run records must be bound to."""
    try:
        receipt = validate_native_receipt(root)
        verify_host_product_pair(root, receipt)
        return receipt
    except Exception:
        return None


def recover_unclean_runs(root: Path, *, raw_jobs, bootout, plist_path: Path | None = None, verify_pair=None, executables=None, validate_plist=None,
                         lock_held=None, live_mail_workers=None, now=None) -> list[dict]:
    """Explicit recovery of run records of the launchd slot with role "mail" left 'unclean' after a slow stop. That slot runs the common
    Automation service, so the stopped engine is what is proven; whether Mail or Calendar are switched on or off is irrelevant to it. Never
    marks anything clean. Each record is verified dead and bound to the installed pair, while its locks are held: known child with exit 0,
    same boot, expected host and child executables and host_source_sha256, host and child gone, the service's own private status file says
    stopped with exactly that child identity, no mail worker alive, and the loaded job (if any) has no process and the exact expected plist. Then the job is booted out
    canonically, the original bytes are copied intact and attested (crash-safe creates), the original is revalidated, and only then removed.
    Everything is validated before the first effect; any live process, unknown identity or busy lock refuses all. Other roles are untouched.
    It needs the exclusive transaction lock of the authenticated installer."""
    from .errors import fail
    native = lifetime_module()
    records = [r for r in service_records(root, None)
               if r["schema_version"] == 1 and r["phase"] == "unclean" and r["role"] == "mail"]
    if not records:
        return []
    label = next(l for l, role in JOB_ROLES.items() if role == "mail")

    def refuse(run):
        fail("NATIVE_OWNER_UNCERTAIN", component="mail", phase="run-recovery", detail=run)
    first = records[0]["run_id"]
    if not (lock_held or _exclusive_transaction_lock_held)(root):
        refuse(first)
    receipt = (verify_pair or _current_pair_receipt)(root)
    if not receipt:
        refuse(first)
    try:
        host_exe, child_exe = executables or _expected_executables(root)
    except OSError:
        refuse(first)
    workers = (live_mail_workers or _live_mail_workers)()
    runtime = root / "state/mail-classification"
    from . import supervisor
    supervised = supervisor.available(root)
    archive_dir = root / RECOVERED_RUNS
    if any(p.is_symlink() for p in (archive_dir, *archive_dir.parents)):
        refuse(first)
    plan = []
    for record in records:
        run, child = record["run_id"], record["child_identity"]
        if (child is None or record["child_exit"] != 0 or record["boot_id"] != boot_id()
                or record["host_source_sha256"] != receipt["host_source_sha256"]
                or record["host_identity"]["executable"] != host_exe or child["executable"] != child_exe
                or not process_gone(record["host_identity"]) or not process_gone(child) or workers != []
                or not (supervisor.stopped(root, record) if supervised else _service_status_proves_stopped(runtime, child))):
            refuse(run)
        plan.append(record)
    results = []
    locks = [runtime / ".service.lock", runtime / "cycle.lock"]
    if supervised:
        locks.append(root / "state/services/.service.lock")
    with _HeldLocks(locks) as held:
        if held is None:
            refuse(first)
        if supervised and not all(supervisor.stopped(root, record) for record in plan):
            refuse(first)
        raw = raw_jobs(20.0)
        if raw.get(label, 0) > 0:
            refuse(first)                                  # a live process under the label: never recover
        if label in raw:
            if plist_path is None and validate_plist is None:
                refuse(first)
            (validate_plist or (lambda: validate_job_plist(root, label, plist_path, native=True)))()
            bootout(label)                                 # loaded without a process: canonical bootout of the verified job
            if label in raw_jobs(20.0):
                fail("NATIVE_CLEANUP_UNCONFIRMED", component="mail", phase="run-recovery")
        for record in plan:
            run = record["run_id"]
            source = root / "state/native-app/runs" / (run + ".json")
            info = source.lstat()
            original = source.read_bytes()
            digest = hashlib.sha256(original).hexdigest()
            _ensure_private_dir(archive_dir)
            copy, done = archive_dir / (run + ".record"), archive_dir / (run + ".json")
            if copy.exists():
                if hashlib.sha256(copy.read_bytes()).hexdigest() != digest:
                    refuse(run)
            else:
                _atomic_create_private(copy, original)     # exact bytes, never re-serialised
            document = {"schema_version": 1, "kind": "unclean_run_recovery", "run_id": run, "role": "mail", "original_record_file": copy.name,
                        "original_record_sha256": digest,
                        "verified": {"boot_unchanged": True, "child_exit": 0, "host_gone": True, "child_gone": True, "locks_held": True,
                                     "no_mail_workers": True, "automation_engine_stopped": True, "service_status_stopped": True,
                                     "bound_to_installed_pair": True, "job_absent_or_booted_out": True},
                        "recovered_at": (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")}
            if done.exists():
                if native._private_json(done).get("original_record_sha256") != digest:
                    refuse(run)
            else:
                _atomic_create_private(done, json.dumps(document, sort_keys=True, indent=1).encode())
            again = source.lstat()                         # revalidate the original right before removing it
            if (again.st_ino, again.st_mtime_ns, again.st_size) != (info.st_ino, info.st_mtime_ns, info.st_size) or source.read_bytes() != original:
                refuse(run)
            os.unlink(source)
            _fsync_directory(source.parent)
            results.append({"run_id": run, "role": "mail", "archive": str(done), "original_record": str(copy), "original_record_sha256": digest})
    return results


def _exclusive_transaction_lock_held(root: Path) -> bool:
    from .transaction import current_lock
    try:
        return current_lock(root.parent, mode="EX") is not None
    except Exception:
        return False


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def _fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def describe_job(root: Path, label: str, raw_pid: int, *, plist_path: Path | None = None, loaded: bool = False) -> dict:
    """Raw presence and accredited worker health are separate dimensions."""
    from .errors import InstallerError
    native = lifetime_module()
    result = {"launcher_pid": raw_pid, "worker_pid": 0, "present": loaded or raw_pid > 0,
              "launcher_verified": False, "verified": False, "healthy": False,
              "state": "absent", "reason": None, "launcher_identity": None, "manager_identity": None, "record": None}
    try:
        role = job_role(label)
        # Absence is a launchd/owner observation, independent of pair integrity.
        # A partial swap may have moved the receipt or bundle before rollback.
        records = service_records(root, role) if role not in {"node", "resident"} else []
        pending = [r for r in records if not (r["phase"] == "clean" and r["cleanup_confirmed"])]
        result["present"] |= bool(pending)
        result["state"] = "pending" if pending or loaded else "absent"
        if raw_pid <= 0:
            return result
        is_native = launcher_is_native(root)
        result["native"] = is_native
        receipt = validate_native_receipt(root) if is_native else None
        if receipt is not None:
            verify_host_product_pair(root, receipt)
        payload = validate_job_plist(root, label, plist_path or Path.home() / "Library/LaunchAgents" / (label + ".plist"), native=is_native)
        identity = native.process_identity(raw_pid)
        expected = str(Path(payload["ProgramArguments"][0]).resolve(strict=True))
        if identity["uid"] != os.getuid() or identity["executable"] != expected:
            raise ValueError()
        result.update(launcher_verified=True, launcher_identity=identity, state="unhealthy")
        minimal = receipt is not None and receipt["host_version"] == MINIMAL_HOST_VERSION
        if role == "resident":
            manager = resident_identity(root)
            if not minimal or manager is None or manager["ppid"] != raw_pid or not native.same_process(manager):
                raise ValueError()
            result.update(manager_identity=manager, worker_pid=manager["pid"])
        elif is_native and role != "node":
            if minimal:
                expected_manager = str(lifecycle_executable(root, minimal=True))
                matches = [r for r in pending if r["host_identity"]["ppid"] == raw_pid
                           and r["host_identity"]["uid"] == os.getuid()
                           and r["host_identity"]["executable"] == expected_manager
                           and native.same_process(r["host_identity"])]
            else:
                matches = [r for r in pending if r["host_identity"] == identity]
            if len(matches) != 1 or len(pending) != 1:
                raise ValueError()
            record = matches[0];result["record"] = record
            child = record["child_identity"]
            manager = record["host_identity"]
            result["manager_identity"] = manager
            if (record["phase"] != "running" or record["boot_id"] != boot_id() or record["host_source_sha256"] != receipt["host_source_sha256"]
                    or not isinstance(child, dict) or child["ppid"] != manager["pid"] or child["uid"] != os.getuid()
                    or child["executable"] != str((root / "toolchain/python/bin/python3.13").resolve(strict=True))
                    or not native.same_process(child)):
                raise ValueError()
            result["worker_pid"] = child["pid"]
        else:
            result["worker_pid"] = raw_pid
        result.update(verified=True, healthy=True, state="running")
    except (OSError, ValueError, KeyError, TypeError, InstallerError, native.NativeProtocolError):
        result.update(state="unhealthy" if result["present"] else "pending", reason="NATIVE_OWNER_UNCERTAIN")
        result["present"] = True
    return result


def process_gone(identity: dict) -> bool:
    """Positive absence/birth reuse only; an exec is still the same process."""
    native = lifetime_module()
    try:
        os.kill(identity["pid"], 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    try:
        current = native.process_identity(identity["pid"])
        return any(current[k] != identity[k] for k in ("pid", "started_sec", "started_usec"))
    except (OSError, KeyError, ValueError, native.NativeProtocolError):
        return False


def _child_pids(pid: int) -> list[int]:
    library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    library.proc_listchildpids.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    values = (ctypes.c_int * 64)()
    ctypes.set_errno(0)
    if library.proc_listchildpids(pid, values, ctypes.sizeof(values)) <= 0 and ctypes.get_errno():
        raise OSError(ctypes.get_errno(), "proc_listchildpids")
    return [value for value in values if value > 0]


def mail_run_open_this_boot(root: Path) -> bool:
    """A service of the current boot may be alive only while one of its records is not clean."""
    current = boot_id()
    return any(row["boot_id"] == current and not (row["phase"] == "clean" and row["cleanup_confirmed"])
               for row in service_records(root, "mail"))


def waiting_retry_manager(root: Path, launcher: dict) -> dict | None:
    """The idle helper of a launcher that sleeps before retrying a refused start; None when it may own a service."""
    native = lifetime_module()
    if mail_run_open_this_boot(root):
        return None
    try:
        children = _child_pids(launcher["pid"])
        if len(children) != 1 or _child_pids(children[0]):
            return None
        manager = native.process_identity(children[0])
    except (OSError, native.NativeProtocolError):
        return None
    if (manager["ppid"] != launcher["pid"] or manager["uid"] != os.getuid()
            or manager["executable"] != str(lifecycle_executable(root, minimal=True))):
        return None
    return manager


def recover_cli_runs(root: Path, records: list[dict]) -> list[dict]:
    """Retire abandoned commands under the install lock, before switching releases."""
    from .errors import fail
    from .skills import safe_path
    commands = [r for r in records if r["role"] == "cli" and r["phase"] != "clean"]
    if not commands:
        return []
    if not _exclusive_transaction_lock_held(root):
        fail("NATIVE_OWNER_UNCERTAIN", component="lock", phase="run-recovery")
    native = lifetime_module()
    expected = _expected_executables(root)
    runs = root / "state/native-app/runs"
    archive = root / RECOVERED_RUNS
    safe_path(archive)
    plan = []
    for record in commands:
        run = record["run_id"]
        host, child = record["host_identity"], record["child_identity"]
        if (not child or child["ppid"] != host["pid"] or host["pid"] == child["pid"]
                or (host["executable"], child["executable"]) != expected):
            fail("NATIVE_OWNER_UNCERTAIN", component="cli-run", phase="preflight",
                 detail=f"Cannot verify the host and child of command {run}.")
        for identity in (host, child):
            if process_gone(identity):
                continue
            pid = identity["pid"]
            if native.same_process(identity):
                fail("UPDATE_BLOCKED_TREE_IN_USE", component="cli-run", phase="preflight",
                     detail=f"Wait for the ZeroSpace command (PID {pid}) to finish.",
                     diagnostic={"processes": [{"pid": pid, "name": Path(identity["executable"]).name}]})
            fail("NATIVE_OWNER_UNCERTAIN", component="cli-run", phase="preflight",
                 detail=f"Cannot verify whether PID {pid} of command {run} has exited.")
        # Both owners are gone. The recorded host can belong to the previous release.
        source = runs / (run + ".json")
        target = archive / (run + ".record")
        if target.exists() or target.is_symlink() or native._private_json(source) != record:
            fail("RESIDUE_CONFLICT", component="cli-run", phase="run-recovery")
        plan.append((source, target))
    _ensure_private_dir(archive)
    for source, target in plan:
        source.rename(target)
    _fsync_directory(archive)
    _fsync_directory(runs)
    return [{"role": "cli", "run_id": source.stem, "original_record": str(target)} for source, target in plan]


def service_cleanup_confirmed(root: Path, role: str, identity: dict) -> bool:
    """Never erase a run record or recover a lock to manufacture stop success."""
    channel = "imessage" if role == "imessage" else "whatsapp"
    try:
        config = tomllib.loads((root / "config/messaging.toml").read_text())
        runtime = (root / "state/mail-classification" if role == "mail" else
                   Path(config.get("channels", {}).get(channel, {}).get("runtime_root", str(root / "state" / channel))))
        if not runtime.is_absolute() or any(p.is_symlink() for p in (runtime, *runtime.parents)):
            return False
    except (OSError, ValueError, TypeError):
        return False
    if role == "node":
        return all(not p.exists() and not p.is_symlink() for p in (
            runtime / "runtime.lock", runtime / "auth/auth.lock"))
    records = [r for r in service_records(root, role) if r["host_identity"] == identity]
    if (len(records) != 1 or records[0]["phase"] != "clean" or not records[0]["cleanup_confirmed"]
            or records[0]["boot_id"] != boot_id()
            or records[0]["child_identity"]["ppid"] != identity["pid"]
            or not process_gone(records[0]["child_identity"])):
        return False
    path = runtime / ".service.lock"
    if not path.exists() and not path.is_symlink():
        return True
    try:
        if any(p.is_symlink() for p in (path, *path.parents)):
            return False
        fd = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                return False
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        finally:
            os.close(fd)
    except OSError:
        return False


def launcher_is_native(root: Path) -> bool:
    """Conversion explicitly selects the profile while staging; prepared is legacy."""
    path = root / "config/native-app.json"
    if not path.exists() and not path.is_symlink():
        return False
    from .errors import fail
    try:
        receipt = lifetime_module()._private_json(path)
        if set(receipt) != RECEIPT_FIELDS or receipt["launch_mode"] != "native_wrapper_v1":
            raise ValueError()
        if receipt["status"] in {"prepared", "uninstalled"}:
            return False
        if receipt["status"] != "installed":
            raise ValueError()
        return True
    except (OSError, ValueError, lifetime_module().NativeProtocolError):
        fail("HOST_PRODUCT_MISMATCH", component="native_app", phase="launcher")


def installed_launcher_profile(root: Path) -> str:
    """Read the closed profile marker in the existing generated launcher."""
    from .errors import fail
    path = root / "bin/zerospace"
    try:
        if any(p.is_symlink() for p in (path, *path.parents)):
            raise ValueError()
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid() or stat.S_IMODE(before.st_mode) not in {0o700, 0o755} or before.st_size > 65536:
                raise ValueError()
            with os.fdopen(fd, "rb", closefd=False) as stream: data = stream.read(65537)
            after, entry = os.fstat(fd), path.lstat()
            identity = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_mode, s.st_uid)
            if len(data) != before.st_size or identity(before) != identity(after) or identity(after) != identity(entry):
                raise ValueError()
        finally:
            os.close(fd)
        matches = re.findall(rb"^if \[ '(legacy|native_wrapper_v1)' = native_wrapper_v1 \]; then$", data, re.MULTILINE)
        if not matches:
            # Exact 207-byte packaging/macos/bin/zerospace.in from r44 commit
            # 8b5397c4649a90b54e8da5d84d4c86d5195bd60b, before profile markers.
            import hashlib
            if len(data) == 207 and hashlib.sha256(data).hexdigest() == "53fc04a00187d816bf8f6c9a6d23722be43787a034dac357f6ac15b7664fea36":
                return "legacy"
        if len(matches) != 1:
            raise ValueError()
        return matches[0].decode("ascii")
    except (OSError, ValueError):
        fail("HOST_PRODUCT_MISMATCH", component="launcher", phase="profile")


def render_launcher(template: str, *, native: bool, bundle: Path | None = None, executable: Path | None = None) -> str:
    executable = executable or (bundle or Path.home() / "Applications/ZeroSpace.app") / "Contents/MacOS/ZeroSpace"
    if template.count("__ZEROSPACE_LAUNCH_PROFILE__") != 1 or template.count("__NATIVE_EXECUTABLE__") != 1:
        raise ValueError("invalid_launcher_template")
    permissions_host = (bundle or Path.home() / "Applications/ZeroSpace.app") / "Contents/MacOS/ZeroSpace"
    return template.replace("__ZEROSPACE_LAUNCH_PROFILE__", "native_wrapper_v1" if native else "legacy").replace(
        "__NATIVE_EXECUTABLE__", shlex.quote(str(executable))).replace(
        "__PANEL_BUNDLE__", shlex.quote(str(permissions_host.parents[2].with_name("ZeroSpace Panel.app"))))


def lifetime_module():
    # Release builds copy the exact product protocol into the standalone pyz.
    # A checkout/test import uses the same source, never an alternate protocol.
    try:
        from . import native_lifetime
    except ImportError as exc:
        if "native_lifetime" not in str(exc):
            raise
        from zerospace_messaging import native_lifetime
    return native_lifetime


def classify_cli(arguments: list[str]) -> str:
    """Closed lock classification, before any installed command is executed.

    Detailed option/TTY validation remains the existing public parser's job.
    WAIT registers under SH then releases before waiting; MAINTENANCE must be
    handed to the verified external executor, not nested under SH or EX.
    """
    if not arguments:
        return "USAGE"
    command = arguments[0]
    if command == "dot-link":
        return "EX"
    if arguments[:2] == ["doctor", "memory"]:
        return "SH"  # Model publication has its own lock and the runtime must stay in place.
    if arguments[:2] == ["doctor", "panel"]:
        return "SH" if arguments[2:3] == ["status"] else "EX"
    if command == "doctor" and arguments[1:2] in (["route"], ["repair"], ["add-host"], ["relay"]):
        return "EX"          # these change the route, start sessions or install a host; status only reads
    if command == "doctor" and len(arguments) > 1 and not arguments[1].startswith("--") and arguments[1] not in ("status", "overview"):
        return "USAGE"
    if command == "local-models":
        return "SH"  # Its registry has its own lock; the runtime must stay in place while it runs.
    if command == "model-gateway":
        return "SH" if arguments[1:2] in (["status"], ["models"]) else "EX" if arguments[1:2] in (["install"], ["migrate"], ["refresh"], ["uninstall"], ["rollback"]) else "USAGE"
    if command == "credentials":
        return "SH" if arguments[1:2] in (["login"], ["api-key"]) else "USAGE"
    if command in {"version", "status", "doctor", "check"}:
        return "SH"
    if command == "permission":
        # Reads or asks consent; changes no installed state, so it only holds the shared lock.
        return "SH" if arguments[1:2] in (["status"], ["request"]) else "USAGE"
    if command == "audio":
        return "SH" if arguments[1:2] == ["status"] else "EX" if arguments[1:2] == ["setup"] else "USAGE"
    if command == "update":
        return "SH" if "--check" in arguments[1:] else "MAINTENANCE"
    if command in {"recover", "uninstall"}:
        return "MAINTENANCE"
    if command == "pair" and arguments[1:2] == ["whatsapp"]:
        return "EX"
    if arguments[:2] == ["messaging", "send"]:
        options = {arg.partition("=")[0] for arg in arguments[2:] if arg.startswith("-")}
        internal = {"--to", "--message", "--message-file", "--reference", "--attachment", "--confirm", "--assignment", "--skill", "--json",
                    "--after-turn", "--model", "--thinking", "--conversation-subject", "--return-message", "--return-model", "--return-thinking"}
        if options <= internal and ("--confirm" in options or
                                    ("--to" in options and options & {"--message", "--message-file"})):
            return "SH"
        return "EX"
    if arguments[:2] in (["messaging", "read"], ["messaging", "conversations"]):
        return "SH"
    if arguments[:2] == ["messaging", "status"]:
        return "SH"
    if arguments[:2] == ["messaging", "reader"]:
        if arguments[2:3] == ["status"]:
            return "SH"
        return "EX" if arguments[2:3] == ["recover"] else "USAGE"
    if arguments[:2] == ["channel", "reply-once"]:
        return "EX"
    if arguments[:2] == ["channel", "people"]:
        # Match ZSClassify. The directory serializes its own edits under SH.
        return "SH" if len(arguments) >= 3 and arguments[2] in PEOPLE_OPERATIONS else "USAGE"
    if command == "channel" and len(arguments) >= 3:
        operation, channel = arguments[1:3]
        if channel not in {"imessage", "whatsapp"}:
            return "USAGE"
        if channel == "imessage" and operation == "binding":
            return "EX" if any(value.split("=", 1)[0] == "--identity" for value in arguments[3:]) else "SH"
        if channel == "imessage" and operation == "identities":
            return "SH"
        if channel == "imessage" and operation == "destination":
            setters = {"--proactive-recipient", "--clear-proactive-recipient", "--self-alias"}
            return "EX" if any(value.split("=", 1)[0] in setters for value in arguments[3:]) else "SH"
        if operation in {"status", "delivery", "send"}:
            return "SH"
        if operation in {"card", "enable", "disable"}:
            return "EX"
        if operation == "resolve" and channel == "imessage":
            return "EX"
        if channel == "whatsapp":
            if operation == "pair-wait":
                return "WAIT"
            if operation in {"pair-start", "pair-cancel", "unlink"}:
                return "EX"
    return "USAGE"


def validate_native_receipt(root: Path, *, full: bool = False) -> dict:
    """Read the private installed receipt; no prepare/recovery or consent side effects."""
    from .errors import fail
    from .metadata import tree_digest
    native = lifetime_module()
    try:
        receipt = native._private_json(root / "config/native-app.json")
        hashes = ("host_source_sha256", "host_tree_sha256", "expected_manifest_sha256")
        if (set(receipt) != RECEIPT_FIELDS or type(receipt["schema_version"]) is not int
                or receipt["schema_version"] != 1
                or receipt["bundle_id"] != "com.alohapeople.zerospace"
                or receipt["launch_mode"] != "native_wrapper_v1"
                or receipt["host_version"] not in SUPPORTED_HOST_VERSIONS or receipt["status"] != "installed"
                or any(not isinstance(receipt[key], str) or not re.fullmatch(r"[0-9a-f]{64}", receipt[key]) for key in hashes)
                or not isinstance(receipt["source_directory"], str)
                or not Path(receipt["source_directory"]).is_absolute()
                or str(Path(receipt["source_directory"]).resolve()) != receipt["source_directory"]
                or not isinstance(receipt["transaction_id"], str) or not receipt["transaction_id"]):
            raise ValueError()
        context = native.current()
        if context is not None and context.root != root:
            raise ValueError()
        # attach() authenticated the fixed native parent and durable record.
        # That parent holds H and already checked this exact bundle before spawn.
        if full or context is None:
            bundle = native_bundle(root)
            if tree_digest(bundle) != receipt["host_tree_sha256"] or not _host_info_matches(bundle, receipt["host_version"]):
                raise ValueError()
        return receipt
    except (OSError, ValueError, native.NativeProtocolError):
        fail("HOST_PRODUCT_MISMATCH", component="native_app", phase="receipt")


def verify_host_product_pair(root: Path, receipt: dict, *, metadata: dict | None = None, full: bool = False) -> None:
    """Check pair linkage; an attached native parent already verified code hashes.

    Without that context, retain the full check for standalone/seed callers.
    No digest cache or unchecked environment promise supplies this authority.
    """
    from .errors import fail
    from .metadata import matches_component_tree, read_metadata, sha256_file
    metadata = read_metadata(root) if metadata is None else metadata
    try:
        assets = metadata["release_assets"]
        if (len({asset["id"] for asset in assets}) != len(assets)
                or receipt["product_release_id"] != metadata["release_id"]
                or receipt["product_manifest_sha256"] != metadata["manifest_sha256"]
                or receipt["expected_manifest_sha256"] != metadata["manifest_sha256"]
                or receipt["transaction_id"] != metadata["transaction_id"]
                or not re.fullmatch(r"3\.13\.[0-9]+", metadata["toolchain"]["python"])):
            raise ValueError()
        digests = {asset["id"]: asset["sha256"] for asset in assets}
        versions = {asset["id"]: asset["version"] for asset in assets}
        if (versions["python"] != metadata["toolchain"]["python"]
                or versions["native-host-source"] != receipt["host_version"]
                or digests["native-host-source"] != receipt["host_source_sha256"]):
            raise ValueError()
        context = lifetime_module().current()
        if context is not None and not full:
            if context.root != root:
                raise ValueError()
            return
        if sha256_file(root / "app/zerospace_installer.pyz") != digests["installer"]:
            raise ValueError()
        # Always verify every byte. Only the disjoint trees can be read concurrently.
        from concurrent.futures import ThreadPoolExecutor

        def matches(name):
            component = metadata["installed_components"][name]
            return component["path"] == name and matches_component_tree(root / name, name, component["sha256"])

        with ThreadPoolExecutor(max_workers=3) as pool:
            if not all(pool.map(matches, ("app", "bin", "toolchain"))):
                raise ValueError()
    except (OSError, ValueError, KeyError, TypeError):
        fail("HOST_PRODUCT_MISMATCH", component="native_app", phase="pair")


PAIR_FIELDS = {"launch_mode", "release_id", "manifest_sha256", "transaction_id", "host_source_sha256", "host_tree_sha256", "installed_components"}
PERMIT_FIELDS = {"schema_version", "operation_id", "owner_identity", "reason", "transaction_id",
                 "release_id", "manifest_sha256", "host_source_sha256", "labels", "created_at"}


def installed_pair(root: Path, *, metadata: dict | None = None) -> dict:
    """A transaction snapshot always verifies bytes, including in a borrower."""
    pair, _ = _inspect_installed_pair(root, metadata, allow_finder_metadata=True)
    return pair


def _inspect_installed_pair(root: Path, metadata: dict | None, *, allow_finder_metadata: bool) -> tuple[dict, str | None]:
    """Keep the live panel observation out of the durable pair schema."""
    from .metadata import matches_component_tree, read_metadata, sha256_file
    from .errors import fail
    metadata = read_metadata(root) if metadata is None else metadata
    native = launcher_is_native(root)
    if installed_launcher_profile(root) != ("native_wrapper_v1" if native else "legacy"):
        fail("HOST_PRODUCT_MISMATCH", component="launcher", phase="pair")
    receipt = validate_native_receipt(root, full=True) if native else None
    if native:
        verify_host_product_pair(root, receipt, metadata=metadata, full=True)
    else:
        try:
            for name in ("app", "bin", "toolchain"):
                component = metadata["installed_components"][name]
                if component["path"] != name or not matches_component_tree(root / name, name, component["sha256"]):
                    raise ValueError()
            installer = [a for a in metadata["release_assets"] if a["id"] == "installer"]
            if len(installer) != 1 or sha256_file(root / "app/zerospace_installer.pyz") != installer[0]["sha256"]:
                raise ValueError()
        except (OSError, KeyError, TypeError, ValueError):
            fail("HOST_PRODUCT_MISMATCH", component="product", phase="pair")
    from . import panel
    panel_state = panel.inspect(root, metadata, allow_missing=True, allow_finder_metadata=allow_finder_metadata)
    return {"launch_mode":"native_wrapper_v1" if native else "legacy",
            "release_id":metadata["release_id"], "manifest_sha256":metadata["manifest_sha256"],
            "transaction_id":metadata["transaction_id"], "installed_components":metadata["installed_components"],
            "host_source_sha256":receipt["host_source_sha256"] if receipt else None,
            "host_tree_sha256":receipt["host_tree_sha256"] if receipt else None}, panel_state


def require_replaceable_tree_idle(root: Path, *, legacy: bool, extra_roots=(),
                                  allow_managed: bool = False, update_swap: bool = False, deadline: float | None = None) -> None:
    """Check tree owners; before PREPARED, managed services may be stopped normally."""
    import subprocess
    import time
    from .errors import fail
    code = "LEGACY_MAINTENANCE_REQUIRED" if legacy else "NATIVE_OWNER_UNCERTAIN"
    paths = [*(root / name for name in ("app", "bin", "toolchain")), *extra_roots]
    def remaining(limit):
        if deadline is None:
            return limit
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            fail("UPDATE_TIMEOUT", component="process", phase="preflight" if allow_managed else "swap")
        return min(seconds, limit)
    managed = set()
    if allow_managed:
        native = lifetime_module()
        for row in service_records(root, None):
            if row["phase"] not in {"running", "starting"}:
                continue
            for identity in (row.get("host_identity"), row.get("child_identity")):
                if not identity:
                    continue
                try:
                    current = native.process_identity(identity["pid"])
                    if all(current[k] == identity[k] for k in ("pid", "started_sec", "started_usec")):
                        managed.add(identity["pid"])
                except (OSError, KeyError, ValueError, native.NativeProtocolError):
                    pass
        # The gateway remains a separate job. A stale PID marker is no license
        # to exempt some other process using the product tree.
        try:
            gateway = root / "state/model-gateway"
            pid = int((gateway / "bridge.pid").read_text().strip())
            from .abandoned_runs import _independent_gateway
            if _independent_gateway(root, pid):
                managed.add(pid)
        except (OSError, KeyError, ValueError, native.NativeProtocolError):
            pass
    foreign = set()
    try:
        for path in paths:
            if not path.exists() and not path.is_symlink():
                continue
            if not path.is_dir() or any(p.is_symlink() for p in (path, *path.parents)):
                raise ValueError()
            observed = subprocess.run(["/usr/sbin/lsof", "-n", "-P", "-t", "-a", "-u", str(os.getuid()), "+D", str(path)],
                                      capture_output=True, text=True, timeout=remaining(5.0), check=False)
            values = observed.stdout.split()
            if observed.returncode not in {0, 1} or observed.stderr or any(not v.isdigit() or int(v) <= 0 for v in values):
                raise ValueError()
            if observed.returncode == 0 and not values:
                raise ValueError()
            foreign.update(int(value) for value in values if int(value) not in managed)
    except subprocess.TimeoutExpired:
        if deadline is not None:
            fail("UPDATE_TIMEOUT", component="process", phase="preflight")
        fail(code, component="process", phase="swap")
    except (OSError, ValueError, subprocess.SubprocessError):
        fail(code, component="process", phase="swap")
    if not foreign:
        return
    if not allow_managed and not update_swap:
        fail(code, component="process", phase="swap")
    processes = []
    native = lifetime_module()
    for pid in sorted(foreign):
        try:
            name = Path(native.process_identity(pid)["executable"]).name[:80]
        except (OSError, native.NativeProtocolError):
            name = "unknown"
        processes.append({"pid": pid, "name": name})
    fail("UPDATE_BLOCKED_TREE_IN_USE", component="process", phase="preflight" if allow_managed else "swap",
         detail="Close the programs using ZeroSpace: " + ", ".join(p["name"] for p in processes),
         diagnostic={"processes": processes})


def _empty_install_target(root: Path, *, prepared: bool) -> bool:
    """The installer can have written its log and prepared host before materializing."""
    if root.is_symlink():
        return False
    if not root.exists():
        return True
    if not root.is_dir() or any(p.name not in {"logs", "config"} for p in root.iterdir()):
        return False
    for directory, allowed in ((root / "logs", {"installer.log", "installer.log.1"}),
                               (root / "config", {"native-app.json"} if prepared else set())):
        if directory.is_symlink() or (directory.exists() and
                (not directory.is_dir() or any(p.is_symlink() or not p.is_file() or p.name not in allowed
                                               for p in directory.iterdir()))):
            return False
    return True


def inspect_retirement(root: Path, *, prepared: dict | None = None, adopting_bundle: bool = False) -> list[str]:
    """Read the existing 4B authority; never recover, signal, or create a marker."""
    from .transaction import validate_removal_receipt
    from .metadata import sha256_file
    from .errors import fail
    paths = sorted(root.parent.glob(".ZeroSpace.uninstall-receipt.*.json"))
    if not 1 <= len(paths) <= 32:
        fail("UNINSTALL_INCOMPLETE", component="removal", phase="inspection")
    active = [root / "app", root / "bin", root / "toolchain", root / "config/installed-release.json"]
    allowed_destinations = set()
    if prepared is None:
        active.append(root / "config/native-app.json")
        if adopting_bundle:
            allowed_destinations.add("APP")
        else:
            active.append(native_bundle(root))
    else:
        validate_prepared_receipt(root, payload=prepared)
        allowed_destinations.update(("APP", "native_receipt"))
    if any(path.exists() or path.is_symlink() for path in active):
        fail("RESIDUE_CONFLICT", component="removal", phase="inspection")
    # Project the existing receipt's cached cleanup authority. Inspection does
    # not reacquire service/auth locks or repeat operational cleanup probes.
    evidence = []
    for role in ("imessage", "whatsapp_bridge", "mail"):
        for record in service_records(root, role):
            if record["phase"] != "clean" or not record["cleanup_confirmed"]:
                fail("UNINSTALL_INCOMPLETE", component="removal", phase="inspection")
            evidence.append({"role": role, "run_id": record["run_id"], "boot_id": record["boot_id"],
                "sha256": sha256_file(root / "state/native-app/runs" / (record["run_id"] + ".json"))})
    evidence.sort(key=lambda row: (row["role"], row["run_id"]))
    fresh = _empty_install_target(root, prepared=prepared is not None)
    verified = []
    for path in paths:
        receipt = validate_removal_receipt(root, path)
        if not fresh and receipt["cleanup_evidence"] != evidence:
            continue
        for row in receipt["removed_entries"]:
            keys = ("backup",) if row["role"] in allowed_destinations else ("destination", "backup")
            if any(Path(row[k]).exists() or Path(row[k]).is_symlink() for k in keys):
                fail("RESIDUE_CONFLICT", component="removal", phase="inspection")
        inventory = root.parent / f".ZeroSpace.uninstall-inventory.{receipt['transaction_id']}.json"
        if inventory.exists() or inventory.is_symlink():
            fail("UNINSTALL_INCOMPLETE", component="removal", phase="inspection")
        verified.append(path.name)
    if not verified:
        fail("UNINSTALL_INCOMPLETE", component="removal", phase="inspection")
    return [] if fresh else verified


def latest_removal_receipt(root, paths, *, eligible=None):
    """Select one current removal, keeping all historical receipts verifiable."""
    from .transaction import validate_removal_receipt
    from .errors import fail
    if not 1 <= len(paths) <= 32:
        fail("UNINSTALL_INCOMPLETE", component="retirement-order", phase="inspection")
    ordered = []
    for path in paths:
        authority = validate_removal_receipt(root, path)
        try:
            committed = datetime.fromisoformat(authority["committed_at"].replace("Z", "+00:00"))
            started = datetime.strptime(authority["transaction_id"].split("-", 1)[0], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            if committed.utcoffset().total_seconds() != 0 or committed < started:
                raise ValueError()
        except (ValueError, AttributeError):
            fail("UNINSTALL_INCOMPLETE", component="retirement-order", phase="inspection")
        ordered.append((committed, started, path.name, authority))
    latest = max(ordered, key=lambda row: row[0])
    if (sum(row[0] == latest[0] for row in ordered) != 1
            or latest[1] != max(row[1] for row in ordered) or (eligible is not None and latest[2] not in eligible)):
        fail("UNINSTALL_INCOMPLETE", component="retirement-order", phase="inspection")
    return latest[2], latest[3]


def recognize_reinstallation(root: Path, manifest, pin: str | None, *, test_mode: bool) -> list[str]:
    """Validate existing retirement authority before preparation/materialization.

    An already prepared host is the existing recovery state, not a new marker.
    Historical receipts never override an active installed product.
    """
    from .cli import _launchagent_paths, _list_jobs_present, channel_admin
    from .transaction import current_lock
    from .errors import fail
    metadata = root / "config/installed-release.json"
    if list(root.parent.glob(".ZeroSpace.uninstall-inventory.*.json")):
        fail("UNINSTALL_INCOMPLETE", component="cleanup-inventory", phase="reinstall")
    paths = sorted(root.parent.glob(".ZeroSpace.uninstall-receipt.*.json"))
    if not paths:
        return []
    if metadata.exists() or metadata.is_symlink():
        # An active, verified pair supersedes history. A foreign metadata
        # occupant must not turn retirement into permission to prepare a host.
        installed_pair(root)
        return []
    if manifest is not None:
        manifest.asset("native-host-source")
    if current_lock(root.parent, mode="EX") is None:
        fail("NATIVE_OWNER_UNCERTAIN", component="lock", phase="reinstall")
    require_confirmed_install_output(root)
    channel_admin.assert_pairing_idle_for_transaction(root, recover_dead=False)
    prepared = None
    receipt_path = root / "config/native-app.json"
    if receipt_path.exists() or receipt_path.is_symlink():
        prepared = validate_prepared_receipt(root, expected_manifest_sha256=pin)
    with host_exclusive(root):
        if _list_jobs_present(root, test_mode=test_mode, timeout=20):
            fail("NATIVE_OWNER_UNCERTAIN", component="launchagents", phase="reinstall")
        if any(path.exists() or path.is_symlink() for path in _launchagent_paths(test_mode=test_mode)):
            fail("RESIDUE_CONFLICT", component="launchagents", phase="reinstall")
        # Preparation checks the existing bundle against the package before adoption.
        receipts = inspect_retirement(root, prepared=prepared, adopting_bundle=prepared is None and native_bundle(root).is_dir())
        if not receipts:
            return []
        latest, receipt = latest_removal_receipt(root, paths, eligible=receipts)
        pair = receipt["predecessor"]["pair"]
        if manifest is not None and pair is not None:
            previous = pair["release_id"]
            if previous == manifest.release_id:
                if pair["manifest_sha256"] != pin:
                    fail("manifest_invalid", component="release_id", phase="reinstall")
    return [latest]


def validate_observations(value: object) -> dict:
    """Closed, bounded cached rows. Reject the whole document on any bad row."""
    from .errors import start_diagnostic_valid
    def require(condition):
        if not condition:
            raise ValueError("observation_invalid")
    def fields(row, keys):
        require(isinstance(row, dict) and set(row) == set(keys.split()))
    def integer(number, low=0, high=2**31-1):
        return type(number) is int and low <= number <= high
    def stamp(text):
        if not isinstance(text, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:Z|\+00:00)", text):
            return False
        try:
            datetime.fromisoformat(text.replace("Z", "+00:00"))
            return True
        except ValueError:
            return False
    def code(text):
        return isinstance(text, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,96}", text) is not None
    fields(value, "schema_version automation paths startup stopped")
    require(type(value["schema_version"]) is int and value["schema_version"] == 1)
    for key in ("automation", "paths", "startup", "stopped"):
        row = value[key]
        if row is None:
            continue
        if key == "automation":
            fields(row, "operation target status osstatus requested_prompt checked_at")
            require(row["operation"] == "messages-automation" and row["target"] == "com.apple.MobileSMS"
                    and integer(row["osstatus"], -(2**31)) and type(row["requested_prompt"]) is bool)
            expected = "pass" if row["osstatus"] == 0 else "not_checked" if row["osstatus"] == -1744 else "denied" if row["osstatus"] == -1743 else "error"
            require(row["status"] == expected and stamp(row["checked_at"]))
            continue
        extra = " diagnostic" if key == "startup" and isinstance(row, dict) and "diagnostic" in row else ""
        fields(row, "checked_at exit_code status error_codes " + ("results" if key == "paths" else "services roles jobs jobs_status") + extra)
        require(stamp(row["checked_at"]) and integer(row["exit_code"], 0, 255)
                and row["status"] in ("ready", "stopped", "checked", "attention_required", "error")
                and isinstance(row["error_codes"], list) and len(row["error_codes"]) <= 32
                and all(code(c) for c in row["error_codes"]))
        if extra:
            require(row["exit_code"] == 30 and row["status"] == "error"
                    and row["error_codes"] == ["preflight_failed"] and start_diagnostic_valid(row["diagnostic"]))
        if key == "paths":
            require(isinstance(row["results"], list) and len(row["results"]) <= 16)
            operations = set()
            for probe in row["results"]:
                fields(probe, "operation status code errno osstatus checked_at")
                name = probe["operation"]
                require(isinstance(name, str) and name in {"configured-paths", "messages-schema", "own-state", "own-logs",
                    "imessage-inbox", "imessage-outbox", "whatsapp-inbox", "whatsapp-outbox", "messages-own-staging", "selected-attachment"}
                    and name not in operations and probe["status"] in ("pass", "denied", "missing", "error", "not_checked")
                    and probe["code"] in ("OK", "PATH_DENIED", "PATH_MISSING", "PATH_ERROR", "PATH_PROBE_INVALID", "EXPLICIT_ACTION_REQUIRED")
                    and (probe["errno"] is None or integer(probe["errno"]))
                    and (probe["osstatus"] is None or integer(probe["osstatus"], -(2**31)))
                    and (probe["checked_at"] is None if probe["status"] == "not_checked" else stamp(probe["checked_at"])))
                operations.add(name)
        else:
            require(row["services"] in ("running", "disabled", "stopped", "not_checked")
                    and isinstance(row["roles"], list) and len(row["roles"]) <= len(JOB_ROLES)
                    and all(isinstance(role, str) and role in JOB_ROLES.values() for role in row["roles"])
                    and len(set(row["roles"])) == len(row["roles"])
                    and row["jobs_status"] in ("observed", "not_checked")
                    and isinstance(row["jobs"], list) and len(row["jobs"]) <= len(JOB_ROLES)
                    and (row["jobs_status"] == "observed" or not row["jobs"]))
            labels = set()
            for job in row["jobs"]:
                fields(job, "label launcher_pid worker_pid present launcher_verified verified healthy state reason")
                require(isinstance(job["label"], str) and job["label"] in JOB_ROLES and job["label"] not in labels
                        and integer(job["launcher_pid"]) and integer(job["worker_pid"])
                        and all(type(job[field]) is bool for field in ("present", "launcher_verified", "verified", "healthy"))
                        and job["state"] in ("absent", "pending", "unhealthy", "running")
                        and job["reason"] in (None, "NATIVE_OWNER_UNCERTAIN"))
                labels.add(job["label"])
    return value


def observed_diagnostics(root: Path) -> dict:
    """Cached observations only; absence is not a permission or health pass."""
    result = {"scope": "last_observed", "automation": {"status": "not_checked"},
              "paths": {"status": "not_checked"}, "startup": {"status": "not_checked"},
              "stopped": {"status": "not_checked"}, "version_check": {"last_status": "not_checked"}}
    try:
        from .update_check import read_state
        result["version_check"] = read_state(root)
    except Exception:
        result["version_check"] = {"last_status": "not_checked", "code": "CHECK_STATE_INVALID"}
    path = root / "state/native-app/observations.json"
    if not path.exists() and not path.is_symlink():
        return result
    try:
        value = validate_observations(lifetime_module()._private_json(path, limit=65536))
        result.update({key: value[key] for key in ("automation", "paths", "startup", "stopped") if value[key] is not None})
    except Exception:
        result["observation_code"] = "OBSERVATION_INVALID"
    return result


def inspect_local(root: Path, *, source: Path | None = None, expected_manifest_sha256: str | None = None,
                  manifest_snapshot: Path | None = None, check: bool = False) -> tuple[dict, int]:
    """Existing local validators under existing nonblocking SH locks; no probes."""
    import fcntl
    from .transaction import TransactionLock, LockContext, _validate_lock, pending_journals
    from .metadata import read_metadata
    from . import skills
    from .errors import InstallerError, fail
    data = {"inspection": "local", "complete": False, "state": "unverified" if root.exists() else "root_absent",
            "checks": [], "channels": {"imessage": None, "whatsapp": None},
            "channel_state_scope": "configuration", "channel_health": "not_checked",
            "routing": {"status": "unavailable", "code": "not_checked", "reason": "not_checked"},
            "warnings": ["not_checked"]}
    data["observations"] = observed_diagnostics(root)
    fd = None
    try:
        with TransactionLock(root.parent, mode="SH", create=False):
            receipt_path = root / "config/native-app.json"
            native_host = receipt_path.exists() or receipt_path.is_symlink()
            # A legacy product without APP/receipt has only L. Native/prepared
            # inspection additionally needs existing H; both admissions are nonblocking.
            if native_host:
                host_path = root.parent / ".ZeroSpace.native-host.lock"
                if any(p.is_symlink() for p in (host_path, *host_path.parents)):
                    fail("NATIVE_OWNER_UNCERTAIN", component="lock", phase="inspection")
                fd = os.open(host_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                _validate_lock(LockContext(fd, "SH", host_path, os.getpid()), host_path, "SH")
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            data["pending_journals"] = [p.name for p in pending_journals(root)]
            data["output_diagnostics"] = sorted(p.name for p in root.parent.glob(".ZeroSpace.install-output-unconfirmed.*"))
            barriers = (skills.repair_journal(root), root / "state/native-app/start-permit.json")
            pending_removal = any(root.parent.glob(".ZeroSpace.uninstall-inventory.*.json"))
            if (data["pending_journals"] or data["output_diagnostics"] or pending_removal
                    or any(p.exists() or p.is_symlink() for p in barriers)):
                data.update(state="recovery_required", status="recovery_required")
                native_block = native_host or bool(data["output_diagnostics"]) or pending_removal
                data["error_code"] = "NATIVE_RECOVERY_REQUIRED" if native_block else "transaction_failed"
                return data, 8 if native_block else 31
            receipt_path = root / "config/native-app.json"
            metadata_path = root / "config/installed-release.json"
            receipt = lifetime_module()._private_json(receipt_path) if receipt_path.exists() or receipt_path.is_symlink() else None
            metadata = None
            panel_state = None
            if metadata_path.exists() or metadata_path.is_symlink():
                try:
                    lifetime_module()._private_json(metadata_path)  # Bound and check ownership before the canonical parser.
                except (OSError, ValueError, lifetime_module().NativeProtocolError):
                    fail("installed_metadata_invalid", component="metadata", phase="inspection")
                metadata = read_metadata(root)
                if receipt and receipt.get("status") == "prepared":
                    validate_prepared_receipt(root)
                pair, panel_state = _inspect_installed_pair(root, metadata, allow_finder_metadata=True)
                data["state"] = "prepared_over_legacy" if receipt and receipt.get("status") == "prepared" and pair["launch_mode"] == "legacy" else "installed"
                data["release_id"] = pair["release_id"]
            elif receipt:
                validate_prepared_receipt(root)
                if any(p.exists() or p.is_symlink() for p in (root / name for name in ("app", "bin", "toolchain"))):
                    fail("HOST_PRODUCT_MISMATCH", component="product", phase="inspection")
                data["state"] = "prepared"
            elif list(root.parent.glob(".ZeroSpace.uninstall-receipt.*.json")):
                data["state"] = "removal_unverified"
                data["removal_receipts"] = inspect_retirement(root)
                data["state"] = "uninstalled" if data["removal_receipts"] else "not_installed"
            elif root.exists() or native_bundle(root).exists():
                fail("installed_metadata_invalid", component="metadata", phase="inspection")
            else:
                data["state"] = "not_installed"
            data["status"] = data["state"]
            data["checks"].append({"check": "installed-pair", "status": "pass", "code": "OK", "detail": "local_integrity_only"})
            from .preflight import channel_state, task_v1_checks, skill_integrity_checks, panel_integrity_check
            if panel_state:
                data["checks"].append(panel_integrity_check(panel_state))
            skill_checks = skill_integrity_checks(root, metadata) if metadata else []
            data["checks"].extend(skill_checks)
            if metadata and (metadata.get("skill") or (root / "config/task-v1.toml").exists()):
                data["checks"].extend(task_v1_checks(root, local=True))
            if (root / "config/messaging.toml").exists():
                try:
                    imessage, whatsapp = channel_state(root)
                    data["channels"] = {"imessage": imessage, "whatsapp": whatsapp}
                    if not imessage and not whatsapp and data["state"] == "installed":
                        data["status"] = "installed_not_configured"
                        data["warnings"].append("installed_not_configured")
                except InstallerError as exc:
                    data["checks"].append({"check": "channels-config", "status": "fail", "code": exc.code, "detail": ""})
            failures = [item["code"] for item in data["checks"] if item["status"] == "fail"]
            data["warnings"].extend(item["code"] for item in data["checks"] if item["status"] in {"warn", "warning"} and item["code"] not in data["warnings"])
            if panel_state == "missing":
                data["status"] = "PANEL_REPAIR_REQUIRED"
            if check:
                if source is None and receipt:
                    source = Path(receipt["source_directory"])
                if receipt and str(source) == receipt["source_directory"] and expected_manifest_sha256 is None:
                    expected_manifest_sha256 = receipt["expected_manifest_sha256"]
                if metadata and not receipt:
                    authorized_source = metadata["source"]["base"]
                    if source is None: source = Path(authorized_source)
                    if str(source) == authorized_source and expected_manifest_sha256 is None:
                        expected_manifest_sha256 = metadata["manifest_sha256"]
                if source is None:
                    fail("RELEASE_TRUST_REQUIRED", component="source", phase="inspection")
                manifest, _ = authenticated_manifest(source, expected_manifest_sha256, manifest_snapshot)
                if metadata and metadata["release_id"] == manifest.release_id:
                    if metadata["manifest_sha256"] != expected_manifest_sha256:
                        fail("manifest_invalid", component="release_id", phase="inspection")
                    if any(c["status"] == "fail" for c in skill_checks):
                        data["status"] = "SKILL_REPAIR_REQUIRED"
                    elif panel_state != "missing":
                        data["status"] = "UP_TO_DATE"
                else:
                    if ((metadata and not newer_release(manifest.release_id, metadata["release_id"]))
                            or manifest.raw["compatibility"]["migration"] == "required-unsupported"):
                        fail("update_incompatible", component="compatibility", phase="inspection")
                    data["status"] = "UPDATE_AVAILABLE"
                data["release_id"] = manifest.release_id
            data["complete"] = True
            if failures and not check:
                data.update(status="degraded", error_codes=failures)
                return data, 37 if "installed_metadata_invalid" in failures else 30
            return data, 0
    except BlockingIOError:
        data.update(status="busy", error_code="NATIVE_BUSY")
        return data, 3
    except InstallerError as exc:
        data.update(status="busy" if exc.code == "NATIVE_BUSY" else "incomplete", error_code=exc.code)
        if exc.component in {"product", "native_app", "metadata", "launcher"}: data["state"] = "damaged"
        return data, 3 if exc.code == "NATIVE_BUSY" else 37 if exc.code == "installed_metadata_invalid" else 8
    except (OSError, ValueError, KeyError, TypeError, lifetime_module().NativeProtocolError):
        data.update(status="incomplete", error_code="NATIVE_OWNER_UNCERTAIN")
        if root.exists() and fd is not None: data["state"] = "damaged"
        return data, 8
    finally:
        if fd is not None:
            os.close(fd)


def verify_installed_pair(root: Path, expected: dict) -> dict:
    from .errors import fail
    if (not isinstance(expected, dict) or set(expected) != PAIR_FIELDS
            or _inspect_installed_pair(root, None, allow_finder_metadata=False)[0] != expected):
        fail("HOST_PRODUCT_MISMATCH", component="transaction", phase="pair")
    return expected


@contextmanager
def host_exclusive(root: Path):
    """H guards only managed bundle writes/restores; L remains the caller's lock."""
    from .transaction import current_lock
    from .errors import fail
    if current_lock(root.parent, mode="EX") is None:
        fail("NATIVE_OWNER_UNCERTAIN", component="lock", phase="host")
    resident = root.parent / ".ZeroSpace.resident.lock"
    if resident.exists() or resident.is_symlink():
        try:
            if any(p.is_symlink() for p in (resident, *resident.parents)):
                raise ValueError()
            fd_resident = os.open(resident, os.O_RDWR | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd_resident, "r+b") as handle:
                info = os.fstat(handle.fileno())
                entry = resident.lstat()
                if (resident.is_symlink() or not stat.S_ISREG(info.st_mode)
                        or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600
                        or (info.st_dev, info.st_ino) != (entry.st_dev, entry.st_ino)):
                    raise ValueError()
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    receipt = lifetime_module()._private_json(root / "config/native-app.json")
                    if receipt.get("status") == "prepared":
                        validate_prepared_receipt(root, payload=receipt)
                    else:
                        validate_native_receipt(root, full=True)
                    result = subprocess.run([str(lifecycle_executable(root)),
                                             "--resident-maintenance"], stdin=subprocess.DEVNULL,
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=7)
                    if result.returncode:
                        fail("NATIVE_BUSY", component="lock", phase="host")
        except (OSError, ValueError, subprocess.TimeoutExpired, lifetime_module().NativeProtocolError):
            fail("NATIVE_OWNER_UNCERTAIN", component="lock", phase="host")
    path = root.parent / ".ZeroSpace.native-host.lock"
    fd = None
    try:
        if any(p.is_symlink() for p in (path, *path.parents)):
            raise ValueError()
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        info, entry = os.fstat(fd), path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600
                or (info.st_dev, info.st_ino) != (entry.st_dev, entry.st_ino)):
            raise ValueError()
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        if fd is not None:
            os.close(fd)
        fail("NATIVE_BUSY", component="lock", phase="host")
    except (OSError, ValueError):
        if fd is not None:
            os.close(fd)
        fail("NATIVE_OWNER_UNCERTAIN", component="lock", phase="host")
    except BaseException:
        if fd is not None:
            os.close(fd)
        raise
    try:
        yield
    finally:
        os.close(fd)


def retire_start_permit(root: Path, operation_id: str) -> None:
    """Recovery may retire its crashed owner's permit after pair reconciliation."""
    from .errors import fail
    from .transaction import current_lock, _fsync_dir
    path = root / "state/native-app/start-permit.json"
    if not path.exists() and not path.is_symlink():
        return
    context = current_lock(root.parent, mode="EX")
    payload = lifetime_module()._private_json(path)
    if (context is None or set(payload) != PERMIT_FIELDS or payload["operation_id"] != operation_id
            or not valid_identity(payload["owner_identity"])
            or (payload["owner_identity"]["pid"] != context.owner_pid and not process_gone(payload["owner_identity"]))):
        fail("NATIVE_OWNER_UNCERTAIN", component="permit", phase="recovery")
    path.unlink();_fsync_dir(path.parent)


def verify_start_state(root: Path, reason: str, transaction_id: str | None, pair: dict, operation_id: str) -> None:
    from .errors import fail
    from .transaction import pending_journals, Transaction
    from . import skills
    journals = pending_journals(root)
    if skills.repair_journal(root).exists():
        fail("NATIVE_RECOVERY_REQUIRED", component="transaction", phase="start")
    if reason in {"resume", "channel_enable"}:
        if transaction_id is not None or journals:
            fail("NATIVE_RECOVERY_REQUIRED", component="transaction", phase="start")
        return
    if reason not in {"committed", "rolled_back"} or transaction_id is None:
        fail("NATIVE_OWNER_UNCERTAIN", component="permit", phase="start")
    journal = root.parent / f".ZeroSpace.transaction.{transaction_id}.json"
    if journals != [journal]:
        fail("NATIVE_RECOVERY_REQUIRED", component="transaction", phase="start")
    payload = Transaction.read_native_journal(journal)
    Transaction.validate_native_journal(root, journal, payload)
    terminal = "COMMITTED" if reason == "committed" else "ROLLED_BACK"
    expected = payload["target_pair" if reason == "committed" else "previous_pair"]
    if (terminal not in payload["completed_steps"] or payload["operation_id"] != operation_id
            or expected != pair or (reason == "committed" and pair["transaction_id"] != transaction_id)):
        fail("NATIVE_RECOVERY_REQUIRED", component="transaction", phase="start")


@contextmanager
def start_permit(root: Path, labels: list[str], *, reason: str, transaction_id: str | None = None,
                 operation_id: str | None = None):
    """Closed service permission, bounded by the existing L EX operation."""
    from .errors import fail
    from .transaction import current_lock, _fsync_dir
    from .metadata import atomic_write_json
    native = lifetime_module()
    context = current_lock(root.parent, mode="EX")
    if context is None:
        fail("NATIVE_OWNER_UNCERTAIN", component="lock", phase="start")
    owner = native._private_json(context.path)
    if (set(owner) != {"schema_version", "owner_identity"} or type(owner["schema_version"]) is not int
            or owner["schema_version"] != 1 or not valid_identity(owner["owner_identity"])
            or owner["owner_identity"]["pid"] != context.owner_pid or not native.same_process(owner["owner_identity"])):
        fail("NATIVE_OWNER_UNCERTAIN", component="permit", phase="owner")
    operation_id = operation_id or str(uuid4())
    fixed = [next(label for label, role in JOB_ROLES.items() if role == job_role(value)) for value in labels]
    if not fixed or len(fixed) != len(set(fixed)) or str(UUID(operation_id)) != operation_id:
        fail("NATIVE_OWNER_UNCERTAIN", component="permit", phase="labels")
    pair = installed_pair(root)
    if pair["launch_mode"] != "native_wrapper_v1":
        fail("HOST_PRODUCT_MISMATCH", component="permit", phase="start")
    verify_start_state(root, reason, transaction_id, pair, operation_id)
    path = root / "state/native-app/start-permit.json"
    if any(p.is_symlink() for p in (path, *path.parents)) or path.exists():
        fail("NATIVE_RECOVERY_REQUIRED", component="permit", phase="start")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory = path.parent.stat()
    if directory.st_uid != os.getuid() or stat.S_IMODE(directory.st_mode) != 0o700:
        fail("NATIVE_OWNER_UNCERTAIN", component="permit", phase="directory")
    payload = {"schema_version":1,"operation_id":operation_id,"owner_identity":owner["owner_identity"],
               "reason":reason,"transaction_id":transaction_id,"release_id":pair["release_id"],
               "manifest_sha256":pair["manifest_sha256"],"host_source_sha256":pair["host_source_sha256"],
               "labels":fixed,"created_at":datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")}
    atomic_write_json(path, payload)
    try:
        yield
    finally:
        if native._private_json(path) != payload:
            fail("NATIVE_OWNER_UNCERTAIN", component="permit", phase="cleanup")
        path.unlink()
        _fsync_dir(path.parent)


def _probe_path(value: str | Path) -> Path:
    path = Path(value)
    if (not path.is_absolute() or str(path) != os.path.normpath(str(path))
            or any(p.is_symlink() for p in (path, *path.parents))):
        raise ValueError("probe_path_invalid")
    return path


def _exclusive_probe(directory: Path) -> None:
    """A private, exclusive 32-byte roundtrip; leave foreign entries alone."""
    directory = _probe_path(directory)
    parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    name = f".zerospace-probe-{uuid4().hex}"
    fd = None
    own = None
    try:
        fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=parent)
        own = os.fstat(fd)
        payload = os.urandom(32)
        view = memoryview(payload)
        while view:
            count = os.write(fd, view)
            if count <= 0:
                raise OSError("probe_write_incomplete")
            view = view[count:]
        os.fsync(fd)
        os.lseek(fd, 0, os.SEEK_SET)
        if os.read(fd, 33) != payload:
            raise ValueError("probe_read_mismatch")
        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if (current.st_dev, current.st_ino) != (own.st_dev, own.st_ino):
            raise ValueError("probe_entry_changed")
    finally:
        try:
            if own is not None:
                current = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if (current.st_dev, current.st_ino) == (own.st_dev, own.st_ino):
                    os.unlink(name, dir_fd=parent)
                    os.fsync(parent)
        finally:
            if fd is not None:
                os.close(fd)
            os.close(parent)


def _schema_probe(database: Path) -> None:
    import sqlite3
    database = _probe_path(database)
    if not database.is_file():
        raise FileNotFoundError(2, "probe_path_missing")
    required = {"message": {"guid", "text", "attributedBody", "date", "is_from_me", "handle_id"},
                "handle": {"id"}, "chat": {"guid"},
                "chat_message_join": {"chat_id", "message_id"},
                "attachment": {"filename"}, "message_attachment_join": {"message_id", "attachment_id"}}
    began = time.monotonic()
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=3.0)) as connection:
        connection.execute("PRAGMA query_only=ON")
        connection.set_progress_handler(lambda: int(time.monotonic() - began >= 3.0), 100)
        for table, columns in required.items():
            # Only fixed table definitions, never rows, conversation text or
            # attachment contents. No immutable/checkpoint/VACUUM operations.
            rows = connection.execute(f'PRAGMA table_info("{table}")').fetchmany(257)
            if len(rows) > 256 or not columns.issubset({row[1] for row in rows}):
                raise ValueError("probe_schema_invalid")


def _selected_attachment_probe(path: Path) -> None:
    path = _probe_path(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("probe_attachment_invalid")
        os.read(fd, 32)  # No bytes, names or hashes enter the result.
    finally:
        os.close(fd)


def probe_required_paths(root: Path, *, operation: str = "required", attachment: str | None = None) -> dict:
    """Bounded explicit GUI probes, under the existing verified N lifetime."""
    import errno
    import tomllib
    import sqlite3
    from .transaction import current_lock
    from .errors import fail
    context = lifetime_module().current()
    if context is None or context.root != root or current_lock(root.parent, mode="EX") is None:
        fail("NATIVE_OWNER_UNCERTAIN", component="probes", phase="entry")
    if operation not in {"required", "staging", "attachment"} or (operation == "attachment") != bool(attachment):
        fail("USAGE", component="probes", phase="entry")
    results = []
    def observe(name, call):
        status, code, system_code = "pass", "OK", None
        try:
            call()
        except OSError as exc:
            status = "denied" if exc.errno in {errno.EACCES, errno.EPERM} else "missing" if exc.errno == errno.ENOENT else "error"
            code, system_code = "PATH_" + status.upper(), exc.errno
        except (ValueError, KeyError, TypeError, sqlite3.Error):
            status, code = "error", "PATH_PROBE_INVALID"
        results.append({"operation": name, "status": status, "code": code, "errno": system_code,
                        "osstatus": None, "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    if operation == "staging":
        observe("messages-own-staging", lambda: _exclusive_probe(Path.home() / "Library/Messages/Attachments/zerospace"))
    elif operation == "attachment":
        observe("selected-attachment", lambda: _selected_attachment_probe(Path(attachment)))
    else:
        try:
            config = _probe_path(root / "config/messaging.toml")
            with config.open("rb") as handle:
                document = tomllib.load(handle)
            channels = document["channels"]
            paths = []
            for channel in ("imessage", "whatsapp"):
                definition = channels[channel]
                if not isinstance(definition["enabled"], bool):
                    raise ValueError
                # Match the channel configuration's optional mailbox default.
                mailbox = _probe_path(definition.get("mailbox_root", str(Path.home() / "Documents/VoiceClaw/_Mailbox")))
                # Disabled sample WhatsApp bindings are not needed for this probe.
                if channel == "imessage" or definition["enabled"]:
                    paths.extend((f"{channel}-{part.lower()}", mailbox / part) for part in ("Inbox", "Outbox"))
            source = channels["imessage"].get("source", {})
            configured = source.get("chat_db_path")
            if configured and not isinstance(configured, str):
                raise ValueError
            database = _probe_path(configured) if configured else Path.home() / "Library/Messages/chat.db"
        except (OSError, ValueError, KeyError, TypeError, tomllib.TOMLDecodeError):
            observe("configured-paths", lambda: (_ for _ in ()).throw(ValueError()))
            return {"results": results, "complete": False}
        observe("messages-schema", lambda: _schema_probe(database))
        for name, directory in [("own-state", root / "state"), ("own-logs", root / "logs"), *paths]:
            observe(name, lambda directory=directory: _exclusive_probe(directory))
        for name in ("messages-own-staging", "selected-attachment"):
            results.append({"operation": name, "status": "not_checked", "code": "EXPLICIT_ACTION_REQUIRED",
                            "errno": None, "osstatus": None, "checked_at": None})
    return {"results": results, "complete": all(r["status"] in {"pass", "not_checked"} for r in results)}


def run_entry(argv: list[str] | None = None) -> int:
    """Zipapp entry: attach and borrow before importing the operational CLI."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    native = lifetime_module()
    from .errors import InstallerError, fail
    def invoke() -> int:
        context = native.current()
        if context is None:
            from .cli import _main
            return _main(arguments)
        if (len(arguments) < 4 or arguments[:2] != ["cli", "--root-internal"]
                or arguments[2] != str(context.root)):
            fail("NATIVE_OWNER_UNCERTAIN", component="native_app", phase="entry")
        if arguments[3:4] == ["__messaging_retry"]:
            if arguments[4:6] != ["messaging", "send"]:
                fail("USAGE", component="native_app", phase="entry")
            context.messaging_retry = True
            del arguments[3]
        if arguments[3:4] == ["__messages_automation"]:
            try:
                status = int(arguments[4])
                if (str(status) != arguments[4] or not -(2**31) <= status < 2**31
                        or arguments[5:6] != ["channel"] or arguments[7:8] != ["imessage"]):
                    raise ValueError
            except (ValueError, IndexError):
                fail("USAGE", component="native_app", phase="entry")
            # Supplied only by the verified N after querying request=false.
            # Ambient environment and public CLI options cannot set this value.
            context.messages_automation_status = status
            del arguments[3:5]
        gui = arguments[3:4] == ["__native_gui"]
        # The public native classifier never admits this route. Only a direct
        # child of the verified GUI, carrying its L EX descriptor, can use it.
        mode = ("SH" if arguments[4:5] == ["versioncheck"] else "EX") if gui else classify_cli(arguments[3:])
        if mode not in {"SH", "EX", "WAIT"}:
            fail("USAGE", component="native_app", phase="entry")
        if ((mode == "WAIT" and (context.lock_fd is not None or context.lock_mode is not None))
                or (mode != "WAIT" and (context.lock_fd is None or context.lock_mode != mode))):
            fail("NATIVE_OWNER_UNCERTAIN", component="native_app", phase="lock")
        receipt = validate_native_receipt(context.root)
        verify_host_product_pair(context.root, receipt)
        from .transaction import borrowed_lock
        ownership = (nullcontext() if mode == "WAIT" else
                     borrowed_lock(context.root.parent, fd=context.lock_fd, mode=mode, owner_pid=os.getppid()))
        with ownership, native.cooperative_signals() as stop:
            if stop.is_set():
                return 143
            if gui:
                from .cli import run_gui_action
                return run_gui_action(context.root, arguments[4:])
            from .cli import _main
            return _main(arguments)
    try:
        if len(arguments) >= 2 and arguments[0] == "permission-status":
            from .cli import _run_cli
            return _run_cli(["--root-internal", arguments[1], "permission", "status", *arguments[2:]])
        if len(arguments) == 2 and arguments[0] == 'maintenance-status':
            from .update_maintenance import blocked
            print(json.dumps(blocked(Path(arguments[1]))))
            return 3
        if len(arguments) >= 2 and arguments[0] in {"chat", "chat-send"}:
            from .cli import _run_cli
            os.umask(0o077)
            operation = ["send"] if arguments[0] == "chat-send" else []
            return _run_cli(["--root-internal", arguments[1], "messaging", *operation, *arguments[2:]], chat_send=True)
        return native.run_attached(invoke)
    except (native.NativeProtocolError, native.NativeCleanupUnconfirmed):
        # Preserve already emitted public bytes; cleanup is an independent failure.
        print("NATIVE_CLEANUP_UNCONFIRMED", file=sys.stderr)
        return 8
    except InstallerError as exc:
        from .errors import START_DIAGNOSTIC_PAIRS, start_diagnostic_valid
        error = {"code": exc.code, "component": exc.component, "phase": exc.phase}
        if (arguments[3:5] == ["__native_gui", "start"] and exc.code == "preflight_failed"
                and (exc.component, exc.phase) in START_DIAGNOSTIC_PAIRS):
            diagnostic = exc.diagnostic if exc.diagnostic is not None else {
                "schema_version": 1, "component": exc.component, "phase": exc.phase,
                "stage": "unknown", "cause": "unclassified", "budget_ms": None, "elapsed_ms": None, "child_exit": None}
            if (start_diagnostic_valid(diagnostic) and diagnostic["component"] == exc.component
                    and diagnostic["phase"] == exc.phase):
                error["diagnostic"] = diagnostic
        print(json.dumps({"schema_version": 1, "command": "native-gui" if arguments[3:4] == ["__native_gui"] else arguments[0] if arguments else "installer",
            "ok": False, "status": "error", "data": {}, "warnings": [],
            "errors": [error]}))
        return exc.exit_code
