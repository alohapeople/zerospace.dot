from __future__ import annotations

from contextlib import nullcontext

import argparse
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import signal
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import zipfile
from typing import Any
from uuid import uuid4

from . import INSTALLER_VERSION
from . import channel_admin
from .download import acquire_asset
from .errors import InstallerError, fail
from .extract import extract_tar, validate_macho_arm64
from .logging import EventLogger
from .manifest import Asset, Manifest, ensure_platform, load_and_validate_manifest, newer_release
from .metadata import NOT_INSTALLED, atomic_write_json, audio_component_expected, read_metadata, remove_staged_runtime_caches, sha256_file, tree_digest
from .preflight import _read_json_object, channel_state, ffmpeg_capability, legacy_delivery_gate, legacy_delivery_preflight, operational_checks, task_document_valid, task_v1_checks, routing_integrity_check, routing_operational_check, routing_summary
from .transaction import Transaction, TransactionLock, pending_journals, recover_pending, transaction_active
from . import skills


MODEL_PATH = Path("models/mlx-community--whisper-large-v3-turbo")
# Terminal pairing: the 180 s pairing budget, then the 15 minute history synchronization, its 60 s grace and cleanup (index.js and history-store.js).
PAIR_TERMINAL_TIMEOUT_SECONDS = 180 + 15 * 60 + 60 + 15
LABELS = (
    "com.alohapeople.zerospace.imessage",
    "com.alohapeople.zerospace.whatsapp-bridge",
    "com.alohapeople.zerospace.whatsapp-baileys",
    "com.alohapeople.zerospace.mail",
)
RESIDENT_LABEL = "com.alohapeople.zerospace.resident"
KEEP_AWAKE_LABEL = "com.alohapeople.zerospace.caffeinate"
TEST_VARIABLES = {
    "ZEROSPACE_TEST_NO_AUTOMATION_SERVICE", "ZEROSPACE_TEST_ROOT", "ZEROSPACE_TEST_RELEASE_SOURCE", "ZEROSPACE_TEST_SOURCE_ROOT",
    "ZEROSPACE_TEST_UNAME", "ZEROSPACE_TEST_SW_VERS", "ZEROSPACE_TEST_CURL",
    "ZEROSPACE_TEST_SHASUM", "ZEROSPACE_TEST_LAUNCHCTL", "ZEROSPACE_TEST_LAUNCH_AGENTS_DIR",
    "ZEROSPACE_TEST_LABEL_PREFIX", "ZEROSPACE_TEST_RELAY_PROBE", "ZEROSPACE_TEST_APP_SERVER_PROBE",
    "ZEROSPACE_TEST_PYTHON", "ZEROSPACE_TEST_NODE", "ZEROSPACE_TEST_NPM", "ZEROSPACE_TEST_FFMPEG",
    "ZEROSPACE_TEST_MODEL_SOURCE", "ZEROSPACE_TEST_FAULT_AT", "ZEROSPACE_TEST_KILL_AT",
    "ZEROSPACE_TEST_PAIRING_WORKER_MODE", "ZEROSPACE_TEST_WORKSPACE",
    "ZEROSPACE_TEST_AUTH_FILE",
    "ZEROSPACE_TEST_QR_FILE",
    "ZEROSPACE_TEST_LAUNCHCTL_FAIL_BOOTSTRAP",
    "ZEROSPACE_TEST_LAUNCHCTL_FAIL_BOOTOUT",
    "ZEROSPACE_TEST_LAUNCHCTL_PRINT_MODE",
    "ZEROSPACE_TEST_WORKER_MODULE",
    "ZEROSPACE_TEST_ROUTING_PROBE",
    "ZEROSPACE_TEST_CODEX_INSTALLED",
    "ZEROSPACE_TEST_GUI_AUTO_CLICK", "ZEROSPACE_TEST_CODEX_DESKTOP",
}


def _add_people_arguments(parser):
    from .app_host import PEOPLE_OPERATIONS

    commands = parser.add_subparsers(dest="people_operation", required=True)
    for operation in PEOPLE_OPERATIONS:
        child = commands.add_parser(operation, allow_abbrev=False)
        child.add_argument("--json", action="store_true")
        if operation in {"list", "find", "add", "update"}:
            child.add_argument("--role", choices=("owner", "user"))
        if operation == "find":
            child.add_argument("--query", required=True)
        if operation not in {"list", "find", "policy"}:
            child.add_argument("--authorization", required=True)
        if operation in {"set-routine", "grant", "withdraw"}:
            child.add_argument("--routine", required=True)
        if operation == "set-routine":
            inputs = child.add_mutually_exclusive_group(required=True)
            inputs.add_argument("--input", dest="channels", choices=("imessage", "whatsapp", "mail"), action="append")
            inputs.add_argument("--suspend", dest="channels", action="store_const", const=[])
        if operation == "set-input":
            child.add_argument("--channel", choices=("imessage", "whatsapp", "mail"), required=True)
            child.add_argument("--account")
            child.add_argument("--enabled", choices=("yes", "no"), required=True)
        if operation in {"update", "link", "unlink", "revoke", "grant", "withdraw"}:
            child.add_argument("--person", required=True)
        if operation in {"add", "update"}:
            child.add_argument("--name")
            for channel in ("whatsapp", "imessage", "mail"):
                pair = lambda value, channel=channel: (channel, value)
                child.add_argument("--" + channel, dest="link", type=pair, action="append", metavar="ADDRESS")
                if operation == "update":
                    child.add_argument("--remove-" + channel, dest="unlink", type=pair, action="append", metavar="ADDRESS")
            child.add_argument("--grant", action="append", metavar="ROUTINE")
        if operation == "update":
            child.add_argument("--withdraw", action="append", metavar="ROUTINE")
            child.add_argument("--primary", action="store_true")
        if operation in {"add", "link", "unlink"}:
            child.add_argument("--channel", choices=("imessage", "whatsapp", "mail"), required=operation != "add")
            child.add_argument("--identity", required=operation != "add")
            child.add_argument("--account")


def _test_mode() -> bool:
    enabled = os.environ.get("ZEROSPACE_INSTALL_TEST_MODE") == "1"
    present = {key for key in os.environ if key.startswith("ZEROSPACE_TEST_")}
    if present - TEST_VARIABLES or (present and not enabled):
        fail("path_invalid", component="test_hooks", phase="parse", detail="test_hook_forbidden")
    return enabled


def _root(value: str | None, *, test_mode: bool) -> Path:
    root = Path(value or os.path.join(os.path.expanduser("~"), "Library", "Application Support", "ZeroSpace"))
    unsafe_symlink = any(path.exists() and path.is_symlink() for path in (root, *root.parents) if path != Path(root.anchor))
    wrong_owner = root.exists() and root.stat().st_uid != os.getuid()
    if not root.is_absolute() or root == Path(root.anchor) or root == Path.home() or unsafe_symlink or wrong_owner:
        fail("path_invalid", component="root", phase="parse")
    if root.exists() and (root.stat().st_mode & 0o777) != 0o700:
        fail("permissions_invalid", component="root", phase="parse")
    if test_mode:
        expected = os.environ.get("ZEROSPACE_TEST_ROOT")
        if expected and root.resolve(strict=False) != Path(expected).resolve(strict=False):
            fail("path_invalid", component="root", phase="parse", detail="test root mismatch")
    elif value is not None:
        fail("USAGE", component="root", phase="parse", detail="--root is test-only")
    return root


def _internal_root(value: str, *, test_mode: bool) -> Path:
    if test_mode:
        return _root(value, test_mode=True)
    root = Path(value)
    unsafe_symlink = any(path.exists() and path.is_symlink() for path in (root, *root.parents) if path != Path(root.anchor))
    expected = Path(sys.argv[0]).resolve().parent.parent
    if root.resolve(strict=False) != expected and not unsafe_symlink:
        from .update_recovery import load
        recovery_state = load(root)
        for key in ("recovery_runner", "retained_recovery_runner"):
            reference = recovery_state.get(key)
            if reference and Path(sys.argv[0]).resolve() == Path(reference["path"])/"zerospace_installer.pyz":
                from .recovery_runtime import verify
                folder = verify(root, reference)
                if Path(sys.executable).resolve().is_relative_to(folder/"python"):
                    expected = root.resolve(strict=False)
    wrong_owner = root.exists() and root.stat().st_uid != os.getuid()
    if not root.is_absolute() or unsafe_symlink or wrong_owner or root.resolve(strict=False) != expected:
        fail("path_invalid", component="root", phase="parse")
    if root.exists() and (root.stat().st_mode & 0o777) != 0o700:
        fail("permissions_invalid", component="root", phase="parse")
    return root


def _resource_bytes(relative: str) -> bytes:
    source_root = Path(__file__).resolve().parents[1]
    candidates = [source_root / "release" / relative]
    if relative == "zerospace-task-v1.example.toml":
        candidates.append(source_root.parents[1] / "config/zerospace-task-v1.example.toml")
    if relative == "zerospace.in":
        candidates.append(source_root / "bin/zerospace.in")
    if relative.startswith("launchagents/"):
        candidates.append(source_root / relative)
    for source in candidates:
        if source.is_file():
            return source.read_bytes()
    executable = Path(sys.argv[0])
    try:
        return zipfile.Path(executable, f"resources/{relative}").read_bytes()
    except (OSError, KeyError, zipfile.BadZipFile):
        fail("asset_missing", component=relative, phase="resource")


def _canonical_manifest(path: Path) -> tuple[Manifest, bytes]:
    try:
        payload = path.read_bytes()
    except OSError:
        fail("asset_missing", component="manifest", phase="manifest")
    return load_and_validate_manifest(payload), payload


def _platform(test_mode: bool) -> tuple[str, str]:
    uname = os.environ.get("ZEROSPACE_TEST_UNAME", "/usr/bin/uname") if test_mode else "/usr/bin/uname"
    sw_vers = os.environ.get("ZEROSPACE_TEST_SW_VERS", "/usr/bin/sw_vers") if test_mode else "/usr/bin/sw_vers"
    try:
        architecture = subprocess.run([uname, "-m"], capture_output=True, text=True, timeout=5, check=False).stdout.strip()
        version = subprocess.run([sw_vers, "-productVersion"], capture_output=True, text=True, timeout=5, check=False).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        fail("unsupported_platform", component="platform", phase="bootstrap")
    return architecture, ".".join(version.split(".")[:2])


def _transaction_id() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + f"-{os.getpid()}-{os.urandom(8).hex()}"


def _semver_core(value: str) -> tuple[int, int, int]:
    core = value.split("-", 1)[0]
    try:
        major, minor, patch = core.split(".")
        return int(major), int(minor), int(patch)
    except (TypeError, ValueError):
        fail("manifest_invalid", component="version", phase="compatibility")


def _mkdir_private(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)


def _prepare_persistent(root: Path) -> None:
    if root.exists():
        if root.is_symlink() or not root.is_dir() or root.stat().st_uid != os.getuid() or (root.stat().st_mode & 0o777) != 0o700:
            fail("permissions_invalid", component="root", phase="prepare")
    else:
        _mkdir_private(root)
    for relative in ("config", "state", "state/shared", "state/imessage", "state/whatsapp", "models", "logs"):
        path = root / relative
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            fail("path_invalid", component=relative, phase="prepare")
        if path.exists():
            if (path.stat().st_mode & 0o777) != 0o700:
                fail("permissions_invalid", component=relative, phase="prepare")
        else:
            _mkdir_private(path)
    memory_config = root / "config/harness-memory.json"
    if not memory_config.exists() and not memory_config.is_symlink():
        try:
            atomic_write_json(memory_config, {"user": True, "preferences": True, "memory": False}, overwrite=False)
        except FileExistsError:
            pass  # A concurrent writer supplied the user's settings.
    config = root / "config/messaging.toml"
    if config.exists():
        if config.is_symlink() or (config.stat().st_mode & 0o777) != 0o600:
            fail("permissions_invalid", component="messaging.toml", phase="prepare")
    else:
        template = _resource_bytes("zerospace-messaging.toml").decode("utf-8")
        # Placeholders are inside TOML basic strings. Escape actual path characters.
        template = template.replace("@ROOT@", json.dumps(str(root), ensure_ascii=False)[1:-1])
        template = template.replace("@MESSAGES_DB@", json.dumps(str(Path.home() / "Library/Messages/chat.db"), ensure_ascii=False)[1:-1])
        config.write_text(template, encoding="utf-8")
        os.chmod(config, 0o600)
    task_config = root / "config/task-v1.toml"
    if task_config.exists() or task_config.is_symlink():
        if task_config.is_symlink() or not task_config.is_file() or task_config.stat().st_uid != os.getuid() or (task_config.stat().st_mode & 0o777) != 0o600:
            fail("permissions_invalid", component="task-v1.toml", phase="prepare")
        try:
            with task_config.open("rb") as handle:
                task_document = tomllib.load(handle)
            if not task_document_valid(task_document):
                raise ValueError
        except (OSError, TypeError, ValueError, tomllib.TOMLDecodeError):
            fail("path_invalid", component="task-v1.toml", phase="prepare")
    else:
        try:
            with (root / "config/messaging.toml").open("rb") as handle:
                messaging = tomllib.load(handle)
            workspace_value = messaging.get("channels", {}).get("imessage", {}).get("mailbox_root", str(Path.home() / "Documents/VoiceClaw/_Mailbox"))
        except (OSError, AttributeError, TypeError, tomllib.TOMLDecodeError):
            fail("path_invalid", component="task-v1.toml", phase="prepare")
        task_document = {"schema_version": 1, "workspace_root": workspace_value, "codex_home": os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))}
        if not task_document_valid(task_document):
            fail("path_invalid", component="task-v1.toml", phase="prepare")
        task_config.write_text(f"schema_version = 1\nworkspace_root = {json.dumps(task_document['workspace_root'])}\ncodex_home = {json.dumps(task_document['codex_home'])}\n", encoding="utf-8")
        os.chmod(task_config, 0o600)
        directory_fd = os.open(task_config.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    task_state = root / "state/shared/task-v1"
    _mkdir_private(task_state)
    registry = task_state / "registry.json"
    if not registry.exists() and not registry.is_symlink():
        try:
            atomic_write_json(registry, {"schema_version": 2, "registry_id": str(uuid4()), "next_number": 1, "tasks": {}}, overwrite=False)
        except FileExistsError:
            pass  # Validate the concurrent winner without replacing its identity.
    if registry.is_symlink() or not registry.is_file() or registry.stat().st_uid != os.getuid() or (registry.stat().st_mode & 0o777) != 0o600:
        fail("permissions_invalid", component=registry.name, phase="prepare")
    try:
        _read_json_object(registry)
    except ValueError:
        fail("preflight_failed", component="task-v1-registry", phase="prepare")
    for path, payload in ((task_state / "registry.lock", b""),):
        if path.exists() or path.is_symlink():
            if path.is_symlink() or not path.is_file() or path.stat().st_uid != os.getuid() or (path.stat().st_mode & 0o777) != 0o600:
                fail("permissions_invalid", component=path.name, phase="prepare")
        else:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                view = memoryview(payload)
                while view:
                    written = os.write(descriptor, view)
                    if written <= 0:
                        raise OSError("short persistent state write")
                    view = view[written:]
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            os.chmod(path, 0o600)
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)


def _legacy_or_first_install(root: Path, manifest: Manifest | None, *, test_mode: bool,
                             expected_manifest_sha256: str | None = None) -> str | None:
    metadata = root / "config/installed-release.json"
    if metadata.exists():
        return read_metadata(root)["release_id"]
    from .app_host import recognize_reinstallation
    if manifest is not None and recognize_reinstallation(root, manifest, expected_manifest_sha256, test_mode=test_mode):
        return None
    managed = [root / name for name in ("app", "bin", "toolchain")]
    if not any(path.exists() for path in managed):
        return None
    try:
        if root.is_symlink() or (root.stat().st_mode & 0o777) != 0o700:
            raise ValueError
        adoption = json.loads(_resource_bytes("baseline-adoption-b5946bd71236.json"))
        required = adoption["required_files"]
        for item in required:
            path = root / item["path"]
            if not path.is_file() or path.is_symlink() or path.stat().st_size != item["size"] or sha256_file(path) != item["sha256"] or f"0{path.stat().st_mode & 0o777:03o}" != item["mode"]:
                raise ValueError
        app_entries = {path.name for path in (root / "app").iterdir()}
        if app_entries != {"pyproject.toml", "src", "whatsapp_baileys", "venv"}:
            raise ValueError
        required_paths = {item["path"] for item in required}
        for path in (root / "app").rglob("*"):
            relative = path.relative_to(root).as_posix()
            allowed_generated = relative.startswith("app/venv/") or relative.startswith("app/whatsapp_baileys/node_modules/") or ("__pycache__" in path.parts and path.suffix == ".pyc")
            if path.is_file() and relative not in required_paths and not allowed_generated:
                raise ValueError
            if path.is_symlink():
                path.resolve(strict=True).relative_to((root / "app").resolve(strict=True))
        package_versions = {
            "@whiskeysockets/baileys": "7.0.0-rc14",
            "pino": "9.14.0",
            "qrcode": "1.5.4",
            "smol-toml": "1.8.0",
            "sharp": "0.35.4",
            "ws": "8.21.1",
        }
        for package, expected in package_versions.items():
            package_json = root / "app/whatsapp_baileys/node_modules" / package / "package.json"
            if json.loads(package_json.read_text(encoding="utf-8"))["version"] != expected:
                raise ValueError
        for relative in ("config/messaging.toml", "state", "logs"):
            if not (root / relative).exists() or (root / relative).is_symlink():
                raise ValueError
        model_root = root / MODEL_PATH
        expected_model_names = set()
        for asset_id in manifest.raw["asr_model"]["files"] if manifest is not None else []:
            asset = manifest.asset(asset_id)
            expected_model_names.add(asset.name)
            path = model_root / asset.name
            if not path.is_file() or path.is_symlink() or path.stat().st_size != asset.size or sha256_file(path) != asset.sha256:
                raise ValueError
        if manifest is not None and {path.name for path in model_root.iterdir()} != expected_model_names:
            raise ValueError
        agents_dir = _launchagent_dir(test_mode)
        prefix = os.environ.get("ZEROSPACE_TEST_LABEL_PREFIX", "") if test_mode else ""
        if any(not (agents_dir / f"{prefix}{label}.plist").is_file() for label in LABELS[:3]):
            raise ValueError
        legacy_python = root / "app/venv/bin/python"
        probe = "import importlib.metadata as m,json;print(json.dumps({n:m.version(n) for n in ('zerospace-connect','mlx','mlx-whisper')},sort_keys=True))"
        result = subprocess.run([str(legacy_python), "-B", "-X", "pycache_prefix=/dev/null", "-I", "-s", "-E", "-c", probe], capture_output=True, text=True, timeout=30, check=False)
        expected_versions = {"mlx": "0.32.2", "mlx-whisper": "0.4.3", "zerospace-connect": "0.1.0"}
        if result.returncode != 0 or json.loads(result.stdout) != expected_versions:
            raise ValueError
        return "legacy-b5946bd71236"
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError, subprocess.SubprocessError):
        fail("installed_metadata_invalid", component="legacy", phase="compatibility", detail="unknown unmanaged root")


def _safe_release_source(value: str) -> Path:
    source = Path(value)
    if not source.is_absolute() or source.is_symlink() or not source.is_dir():
        fail("path_invalid", component="source", phase="parse")
    return source.resolve()


def _acquire(manifest: Manifest, source: Path, workspace: Path, *, test_mode: bool, root: Path | None = None, logger=None,
             only: set[str] | frozenset[str] | None = None, acquired: dict[str, Path] | None = None) -> dict[str, Path]:
    downloads = workspace / "verified-assets"
    curl = os.environ.get("ZEROSPACE_TEST_CURL", "/usr/bin/curl") if test_mode else "/usr/bin/curl"
    allowed_files = {"manifest.json", *(asset.source_value for asset in manifest.assets if asset.source_kind == "release-relative")}
    allowed_dirs = {parent.as_posix() for name in allowed_files for parent in Path(name).parents if parent != Path(".")}
    for entry in source.rglob("*"):
        relative = entry.relative_to(source).as_posix()
        if entry.is_symlink() or (relative not in (allowed_dirs if entry.is_dir() else allowed_files)):
            fail("ASSET_UNMANIFESTED", component=relative, phase="manifest")
    acquired = {} if acquired is None else acquired
    for asset in manifest.assets:
        # Optional audio components are acquired only after install_needs decided (only=...).
        if (asset.id not in only) if only is not None else not asset.required:
            continue
        if logger is not None: logger.emit("assets", "acquire", asset_id=asset.id)
        if root is not None and asset.id in manifest.raw["asr_model"]["files"]:
            existing = root / MODEL_PATH / asset.name
            if not (root / MODEL_PATH).is_symlink() and not existing.is_symlink() and existing.is_file() and existing.stat().st_size == asset.size and sha256_file(existing) == asset.sha256:
                acquired[asset.id] = existing
                continue
        def progress(phase, **fields):
            if logger is None:
                return
            if phase == "attempt":
                logger.emit("assets", "download-attempt", asset_id=asset.id, download_attempt=fields["attempt"])
            elif phase == "bytes" and hasattr(logger, "progress_bytes"):
                logger.progress_bytes(asset.id, fields["received"], fields["total"])
        acquired[asset.id] = acquire_asset(asset, source=source, downloads=downloads, test_mode=test_mode, curl=curl,
                                          on_event=progress if logger is not None else None)
        if logger is not None: logger.emit("assets", "verified", asset_id=asset.id)
    return acquired


def _copy_executable(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    shutil.copyfile(source, destination)
    os.chmod(destination, 0o755)


def _mark_private_bin_executables(directory: Path, toolchain_root: Path) -> None:
    if not directory.is_dir() or directory.is_symlink():
        fail("archive_invalid", component=str(directory), phase="stage")
    for path in directory.iterdir():
        try:
            resolved = path.resolve(strict=True)
            resolved.relative_to(toolchain_root.resolve(strict=True))
        except (OSError, ValueError):
            fail("archive_invalid", component=path.name, phase="stage", detail="bin symlink escape")
        if resolved.is_file():
            os.chmod(resolved, 0o755)


def _normalize_replaceable_modes(root: Path) -> None:
    from zerospace_models.registration import EXECUTABLE

    gateway_executable = root / "app" / EXECUTABLE
    for tree_name in ("app", "bin", "toolchain"):
        tree = root / tree_name
        for path in [tree, *tree.rglob("*")]:
            if path.is_symlink():
                continue
            if path.is_dir():
                os.chmod(path, 0o700)
            elif path.is_file():
                kit_executable = (root / "app/task-devkit") in path.parents and path.stat().st_mode & 0o111
                # This nested bundle executable has already passed stage signature checks.
                os.chmod(path, 0o755 if kit_executable or path == gateway_executable else 0o644)
    _mark_private_bin_executables(root / "toolchain/python/bin", root / "toolchain/python")
    _mark_private_bin_executables(root / "toolchain/node/bin", root / "toolchain/node")
    executable_dirs = (root / "bin", root / "toolchain/ffmpeg/bin", root / "app/venv/bin", root / "app/libexec")
    for directory in executable_dirs:
        if directory.is_dir():
            for path in directory.iterdir():
                if path.is_file() and not path.is_symlink():
                    os.chmod(path, 0o755)
    for name in skills.WORKSPACE_LAUNCHERS:
        launcher = root / "app/workspace/skills" / name / "scripts" / name
        if launcher.is_file() and not launcher.is_symlink():
            launcher.chmod(0o755)
    for name in ("zerospace-task", "zerospace-data"):
        launcher = root / "bin" / name
        if launcher.is_file() and not launcher.is_symlink():
            os.chmod(launcher, 0o700)


def _prepare_development_kit(app, python, *, test_mode):
    kit = app / "task-devkit"
    if not test_mode and not kit.is_dir():
        fail("asset_missing", component="task-devkit", phase="stage")
    if kit.exists():
        git_dir = kit / "git"
        git_dir.mkdir(mode=0o700, exist_ok=True)
        _run(["/usr/bin/tar", "-xzf", str(kit / "git.tar.gz"), "-C", str(git_dir)],
             code="python_invalid", component="task-git")
        launcher = kit / "git-command"
        launcher.write_text(
            '#!/bin/sh\n'
            'git_root=$(CDPATH= cd -- "$(dirname -- "$0")/git" && pwd -P) || exit 1\n'
            'export GIT_EXEC_PATH="$git_root/libexec/git-core" GIT_TEMPLATE_DIR="$git_root/share/git-core/templates"\n'
            'exec "$git_root/bin/git" "$@"\n', encoding="utf-8")
        launcher.chmod(0o755)
        _run([str(launcher), "--version"], code="python_invalid", component="task-git")
        (kit / "git.tar.gz").unlink()
        # Keep an independent, relocatable Python distribution with the whole development baseline.
        reference = kit / "python"
        shutil.copytree(python.parent.parent, reference, symlinks=True)
        interpreter = str(reference / "bin/python3.13")
        wheels = kit / "wheels"
        pip_wheel, = wheels.glob("pip-*.whl")
        _run([interpreter, "-B", "-X", "pycache_prefix=/dev/null", "-I", "-c",
              "import runpy,sys;sys.path.insert(0,sys.argv.pop(1));runpy.run_module('pip',run_name='__main__')",
              str(pip_wheel), "--isolated", "--disable-pip-version-check", "install", "--upgrade",
              "--no-cache-dir", "--no-compile", "--no-index", "--find-links", str(wheels),
              "pip", "pytest", "numpy", "PyYAML==6.0.3"], code="python_invalid", component="task-wheels")
        _run([interpreter, "-B", "-X", "pycache_prefix=/dev/null", "-I", "-c", "import pip, pytest, numpy, yaml"], code="python_invalid", component="task-python")


def _prepare_stage(manifest: Manifest, acquired: dict[str, Path], workspace: Path, root: Path, *, test_mode: bool, native_profile: bool | None = None) -> tuple[Path, dict[str, Path]]:
    staged = workspace / "stage"
    staged.mkdir(mode=0o700)
    app = staged / "app.new"
    binary = staged / "bin.new"
    toolchain = staged / "toolchain.new"
    binary.mkdir(mode=0o700)
    toolchain.mkdir(mode=0o700)
    app_asset = manifest.asset(manifest.raw["application"]["asset"])
    extract_tar(acquired[app_asset.id], app, strip_components=1, max_entries=20_000, max_expanded=512 * 1024 * 1024)
    if "license-runtime" in acquired:
        from . import license_runtime
        verifier = manifest.asset("license-runtime")
        if (verifier.sha256, verifier.size) not in (license_runtime.PRODUCTION, license_runtime.TRIAL):
            fail("manifest_invalid", component="license-runtime", phase="stage", detail="unapproved license tool")
        runtime = app / "libexec" / license_runtime.NAME
        if runtime.parent.is_symlink() or runtime.is_symlink() or runtime.exists():
            fail("preflight_failed", component="license-runtime", phase="stage")
        shutil.copyfile(acquired["license-runtime"], runtime)
        runtime.chmod(0o755)
        if sha256_file(runtime) != verifier.sha256:
            fail("hash_mismatch", component="license-runtime", phase="stage")
        _run(["/usr/bin/codesign", "--verify", "--strict", str(runtime)],
             timeout=15, code="preflight_failed", component="license-runtime")
    if "memory-embedding-lock" in acquired:
        lock_path = app / "libexec/memory-embedding-lock.json"
        lock_path.parent.mkdir(mode=0o700, exist_ok=True)
        shutil.copyfile(acquired["memory-embedding-lock"], lock_path)
    python_asset = manifest.asset(manifest.raw["python"]["asset"])
    node_asset = manifest.asset(manifest.raw["node"]["asset"])
    extract_tar(acquired[python_asset.id], toolchain / "python", strip_components=1, max_entries=50_000, max_expanded=512 * 1024 * 1024)
    extract_tar(acquired[node_asset.id], toolchain / "node", strip_components=1, max_entries=20_000, max_expanded=256 * 1024 * 1024)
    _mark_private_bin_executables(toolchain / "python/bin", toolchain / "python")
    _mark_private_bin_executables(toolchain / "node/bin", toolchain / "node")
    _prepare_development_kit(app, toolchain / "python/bin/python3.13", test_mode=test_mode)
    installer_asset = manifest.asset(manifest.raw["installer"]["asset"])
    shutil.copyfile(acquired[installer_asset.id], app / "zerospace_installer.pyz")
    os.chmod(app / "zerospace_installer.pyz", 0o644)
    bootstrap_asset = manifest.asset(manifest.raw["bootstrap"]["asset"])
    shutil.copyfile(acquired[bootstrap_asset.id], app / "zerospace-bootstrap.sh")
    os.chmod(app / "zerospace-bootstrap.sh", 0o644)
    from .app_host import launcher_is_native, native_bundle, render_launcher, lifecycle_executable, MINIMAL_HOST_VERSION
    native_profile = launcher_is_native(root) if native_profile is None else native_profile
    minimal = native_profile and manifest.asset("native-host-source").version == MINIMAL_HOST_VERSION
    if minimal:
        libexec = app / "libexec"
        for name in ("zerospace-service", "zerospace-native-service"):
            helper = libexec / name
            if libexec.is_symlink() or helper.is_symlink() or not helper.is_file():
                fail("preflight_failed", component="installed-layout", phase="native-services")
            # The archive extractor creates regular files with mode 0600.
            helper.chmod(0o755)
    from zerospace_models import registration as gateway_registration
    try:
        if gateway_registration.check_bundle(app, require_executable=False):
            (app / gateway_registration.EXECUTABLE).chmod(0o755)
            _run(['/usr/bin/codesign', '--verify', '--strict', str(app / gateway_registration.BUNDLE)],
                 timeout=15, code='preflight_failed', component='model-gateway')
    except gateway_registration.RegistrationError as exc:
        fail('preflight_failed', component='model-gateway', phase='stage', detail=str(exc))
    wrapper = render_launcher(_resource_bytes("zerospace.in").decode(), native=native_profile,
                              bundle=native_bundle(root) if native_profile else None,
                              executable=lifecycle_executable(root, minimal=minimal) if native_profile else None)
    (binary / "zerospace").write_text(wrapper, encoding="utf-8")
    os.chmod(binary / "zerospace", 0o755)
    _stage_audio_fallback(manifest, acquired, staged, root)
    _render_plists(root, test_mode=test_mode, directory=staged / "launchagents.new", native_profile=native_profile, minimal=minimal)
    return staged, dict(acquired)


def _stage_audio_fallback(manifest: Manifest, acquired: dict[str, Path], staged: Path, root: Path) -> None:
    """Stage FFmpeg and the Whisper model when they were acquired; an absent fallback stays absent."""
    ffmpeg_asset = manifest.asset(manifest.raw["ffmpeg"]["asset"])
    if ffmpeg_asset.id in acquired:
        _copy_executable(acquired[ffmpeg_asset.id], staged / "toolchain.new/ffmpeg/bin/ffmpeg")
    model = manifest.raw["asr_model"]
    if any(asset_id not in acquired for asset_id in model["files"]):
        return
    existing_model = root / MODEL_PATH
    reuse = existing_model.is_dir()
    if reuse:
        by_id = {asset.id: asset for asset in manifest.assets}
        for asset_id in model["files"]:
            asset = by_id[asset_id]
            path = existing_model / asset.name
            if not path.is_file() or path.stat().st_size != asset.size or sha256_file(path) != asset.sha256:
                reuse = False
                break
    if not reuse and not (staged / "model.new").exists():
        staged_model = staged / "model.new"
        staged_model.mkdir(mode=0o700)
        for asset_id in model["files"]:
            asset = manifest.asset(asset_id)
            target = staged_model / asset.name
            shutil.copyfile(acquired[asset_id], target)
            os.chmod(target, 0o600)


def _run(command: list[str], *, env: dict[str, str] | None = None, timeout: int = 300, code: str, component: str, phase: str = 'preflight') -> None:
    try:
        result = subprocess.run(command, env=env, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        if phase == 'service':
            fail(code, component=component, phase=phase, detail='service_start_timeout' if isinstance(exc, subprocess.TimeoutExpired) else 'service_start_unavailable')
        fail(code, component=component, phase=phase, detail=str(exc))
    if result.returncode != 0:
        if phase == 'service':
            raise InstallerError(code, component=component, phase=phase, detail='service_start_failed', child_exit=result.returncode)
        fail(code, component=component, phase=phase, detail=result.stderr.decode(errors="replace")[-500:])


def _capture(command: list[str], *, expected: str, code: str, component: str, env: dict[str, str] | None = None) -> None:
    try:
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        fail(code, component=component, phase="preflight", detail=str(exc))
    output = (result.stdout + result.stderr).strip()
    if result.returncode != 0 or output != expected:
        fail(code, component=component, phase="preflight", detail=f"expected={expected!r} actual={output!r}")


def _validate_node_evidence(staged: Path, manifest: Manifest, acquired: dict[str, Path], *, test_mode: bool) -> None:
    lock_path = acquired[manifest.raw["node_lock"]["asset"]]
    inventory_path = acquired[manifest.raw["node_lock"]["package_assets_lock"]]
    audit_path = acquired[manifest.raw["node_lock"]["audit_asset"]]
    try:
        node_lock = json.loads(lock_path.read_text(encoding="utf-8"))
        inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
        audit = json.loads(audit_path.read_text(encoding="utf-8"))
        lock_sha = sha256_file(lock_path)
        app_lock_sha = sha256_file(staged / "app.new/whatsapp_baileys/package-lock.json")
        audit_counts = audit["vulnerabilities"]
        valid_audit = (
            set(audit) == {"schema_version", "package_lock_sha256", "npm_version", "audit_level", "vulnerabilities"}
            and audit["schema_version"] == 1 and audit["package_lock_sha256"] == lock_sha == app_lock_sha
            and audit["npm_version"] == "11.19.0" and audit["audit_level"] == "low"
            and set(audit_counts) == {"info", "low", "moderate", "high", "critical", "total"}
            and all(value == 0 for value in audit_counts.values())
        )
        rows = inventory["packages"]
        valid_inventory = (
            set(inventory) == {"schema_version", "package_lock_sha256", "npm_version", "packages"}
            and inventory["schema_version"] == 1 and inventory["package_lock_sha256"] == lock_sha
            and inventory["npm_version"] == "11.19.0" and isinstance(rows, list)
        )
    except (OSError, KeyError, TypeError, json.JSONDecodeError):
        fail("node_lock_invalid", component="node-evidence", phase="preflight")
    if not valid_audit or not valid_inventory or node_lock.get("lockfileVersion") != 3:
        fail("node_lock_invalid", component="node-evidence", phase="preflight")
    if test_mode and rows == []:
        return
    registry = {path: value for path, value in node_lock.get("packages", {}).items() if value.get("resolved")}
    if [row.get("lock_path") for row in rows] != sorted(registry):
        fail("node_lock_invalid", component="node-assets", phase="preflight")
    npm_assets = [asset for asset in manifest.assets if asset.destination.startswith("staging/npm/")]
    if len(npm_assets) != len(rows):
        fail("node_lock_invalid", component="node-assets", phase="preflight")
    for row, asset in zip(rows, npm_assets, strict=True):
        entry = registry[row["lock_path"]]
        required = {"lock_path", "name", "version", "resolved", "filename", "size", "sha256", "integrity", "license", "architecture", "optional"}
        if set(row) != required or row["version"] != entry.get("version") or row["resolved"] != entry.get("resolved") or row["integrity"] != entry.get("integrity"):
            fail("node_lock_invalid", component=row.get("lock_path", "node-assets"), phase="preflight")
        if asset.source_kind != "vendor-https" or asset.source_value != row["resolved"] or asset.size != row["size"] or asset.sha256 != row["sha256"] or asset.name != row["filename"]:
            fail("node_lock_invalid", component=asset.id, phase="preflight")
        try:
            expected_sri = base64.b64decode(row["integrity"].removeprefix("sha512-"), validate=True)
            actual_sri = hashlib.sha512(acquired[asset.id].read_bytes()).digest()
        except (OSError, ValueError, TypeError):
            fail("node_lock_invalid", component=asset.id, phase="preflight")
        if expected_sri != actual_sri:
            fail("node_lock_invalid", component=asset.id, phase="preflight")


def _cache_verified_npm_tarballs(npm: Path, assets: list[Asset], acquired: dict[str, Path], cache: Path, env: dict[str, str]) -> None:
    tarballs = []
    for asset in assets:
        directory = cache / asset.id
        directory.mkdir(mode=0o700)
        tarball = directory / asset.name
        shutil.copyfile(acquired[asset.id], tarball)
        tarball.chmod(0o600)
        tarballs.append(str(tarball))
    if tarballs:
        _run([str(npm), "cache", "add", *tarballs, "--offline", "--cache", str(cache)],
             env=env, timeout=120, code="node_lock_invalid", component="npm-cache")


def _preflight_staged(staged: Path, manifest: Manifest, acquired: dict[str, Path], *, test_mode: bool, install_root: Path, source=None, logger=None) -> None:
    python = staged / "toolchain.new/python/bin/python3.13"
    node = staged / "toolchain.new/node/bin/node"
    npm = staged / "toolchain.new/node/bin/npm"
    ffmpeg = staged / "toolchain.new/ffmpeg/bin/ffmpeg"
    if test_mode:
        for command, code, component in (([str(python), "--version"], "python_invalid", "python"), ([str(node), "--version"], "node_invalid", "node"), ([str(npm), "--version"], "npm_invalid", "npm")):
            _run(command, env={"PATH": f"{node.parent}:/usr/bin:/bin", "HOME": str(staged / "empty-home")} if component == "npm" else None, timeout=30, code=code, component=component)
    else:
        for executable, code, component in ((python, "python_invalid", "python"), (node, "node_invalid", "node"), *(((ffmpeg, "ffmpeg_invalid", "ffmpeg"),) if ffmpeg.exists() else ())):
            try:
                validate_macho_arm64(executable)
            except InstallerError as exc:
                fail(code, component=component, phase="preflight", detail=exc.detail)
        _capture([str(python), "-B", "-X", "pycache_prefix=/dev/null", "-I", "-s", "-E", "--version"], expected="Python 3.13.15", code="python_invalid", component="python")
        _capture([str(node), "--version"], expected="v24.21.0", code="node_invalid", component="node")
        _capture([str(node), "-p", "process.arch"], expected="arm64", code="node_invalid", component="node-architecture")
        _capture([str(npm), "--version"], expected="11.19.0", code="npm_invalid", component="npm", env={"PATH": f"{node.parent}:/usr/bin:/bin", "HOME": str(staged / "empty-home")})
        python_probe = subprocess.run([str(python), "-B", "-X", "pycache_prefix=/dev/null", "-I", "-s", "-E", "-c", "import json,platform,sys;print(json.dumps([sys.executable,sys.prefix,sys.base_prefix,platform.machine()]))"], capture_output=True, text=True, timeout=30, check=False)
        node_probe = subprocess.run([str(node), "-p", "process.execPath"], capture_output=True, text=True, timeout=30, check=False)
        try:
            python_values = json.loads(python_probe.stdout)
            python_valid = python_probe.returncode == 0 and python_values[3] == "arm64" and all(Path(value).resolve().is_relative_to((staged / "toolchain.new/python").resolve()) for value in python_values[:3])
            node_valid = node_probe.returncode == 0 and Path(node_probe.stdout.strip()).resolve().is_relative_to((staged / "toolchain.new/node").resolve()) and npm.resolve().is_relative_to((staged / "toolchain.new/node").resolve())
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            python_valid = node_valid = False
        if not python_valid:
            fail("python_invalid", component="python-prefix", phase="preflight")
        if not node_valid:
            fail("node_invalid", component="node-path", phase="preflight")
    if ffmpeg.exists():
        ffmpeg_capability(ffmpeg, staged)
    try:
        lock = json.loads(acquired[manifest.raw["python_dependencies"]["lock_asset"]].read_text(encoding="utf-8"))
        packages = lock["packages"]
    except (OSError, KeyError, TypeError, json.JSONDecodeError):
        fail("python_lock_invalid", component="python-lock", phase="preflight")
    if not isinstance(packages, list) or (not test_mode and len(packages) != 35):
        fail("python_lock_invalid", component="python-lock", phase="preflight")
    wheel_assets = {asset.name: asset for asset in manifest.assets if asset.compression == "wheel"}
    for package in packages:
        if not isinstance(package, dict) or package.get("filename") not in wheel_assets or wheel_assets[package["filename"]].sha256 != package.get("sha256"):
            fail("python_lock_invalid", component="python-lock", phase="preflight")
        if package.get("scope") == "core" and not wheel_assets[package["filename"]].required:
            fail("python_lock_invalid", component="python-lock", phase="preflight")
    _validate_node_evidence(staged, manifest, acquired, test_mode=test_mode)
    plugin = staged / "app.new/whatsapp_baileys"
    if plugin.is_dir():
        try:
            node_lock = json.loads((plugin / "package-lock.json").read_text(encoding="utf-8"))
            packages_node = node_lock["packages"]
            valid_pins = (
                node_lock["lockfileVersion"] == 3
                and packages_node["node_modules/@whiskeysockets/baileys"]["version"] == "7.0.0-rc14"
                and packages_node["node_modules/sharp"]["version"] == "0.35.5"
                and packages_node["node_modules/ws"]["version"] == "8.23.4"
            )
        except (OSError, KeyError, TypeError, json.JSONDecodeError):
            valid_pins = False
        if not valid_pins:
            fail("node_lock_invalid", component="package-lock", phase="preflight")
        cache = staged / "npm-cache"
        cache.mkdir(mode=0o700)
        npm_assets = [asset for asset in manifest.assets if asset.destination.startswith("staging/npm/")]
        (plugin / '.npmrc').write_text('allow-scripts=@whiskeysockets/baileys@7.0.0-rc14,protobufjs@7.6.6\n', encoding='utf-8')
        env = {"HOME": str(staged / "empty-home"), "PATH": f"{node.parent}:/usr/bin:/bin", "npm_config_audit": "false", "npm_config_fund": "false", "npm_config_update_notifier": "false"}
        Path(env["HOME"]).mkdir(mode=0o700, exist_ok=True)
        _cache_verified_npm_tarballs(npm, npm_assets, acquired, cache, env)
        _run([str(npm), "ci", "--ignore-scripts=false", "--offline", "--cache", str(cache), "--prefix", str(plugin)], env=env, timeout=900, code="node_lock_invalid", component="npm-ci")
    probe_root = staged / "probe-root"
    probe_work = staged / "probe-work"
    try:
        probe_root.mkdir(mode=0o700)
        for name in ("app", "bin", "toolchain"):
            (staged / (name + ".new")).rename(probe_root / name)
        probe_work.mkdir(mode=0o700)
        _finalize_runtime(probe_root, probe_work, manifest, acquired, test_mode=test_mode)
        if any(a.id == "memory-embedding-lock" for a in manifest.assets):
            from .embedding_model import ensure
            ensure(install_root, probe_root, source=source, manifest=manifest, test_mode=test_mode, logger=logger)
        _run(
            [
                str(probe_root / "app/venv/bin/python"), "-B", "-X", "pycache_prefix=/dev/null", "-I", "-s", "-E", "-c",
                "import importlib.util; assert importlib.util.find_spec('zerospace_task') is not None; assert importlib.util.find_spec('zerospace_tasks') is None",
            ],
            timeout=30,
            code="python_lock_invalid",
            component="task-package",
        )
        relocate_venv(probe_root, install_root)
        for name in ("app", "bin", "toolchain"):
            (probe_root / name).rename(staged / (name + ".new"))
    finally:
        shutil.rmtree(probe_root, ignore_errors=True)
        shutil.rmtree(probe_work, ignore_errors=True)


def relocate_venv(prepared: Path, destination: Path) -> None:
    """Only the venv configuration and generated entry points reference its build location."""
    venv = prepared / "app/venv"
    old, new = os.fsencode(prepared), os.fsencode(destination)
    for path in [venv / "pyvenv.cfg", *(venv / "bin").iterdir()]:
        if path.is_symlink():
            target = os.readlink(path)
            if os.path.isabs(target) and Path(target).is_relative_to(prepared):
                path.unlink()
                path.symlink_to(destination / Path(target).relative_to(prepared))
        elif path.is_file():
            value = path.read_bytes()
            if old in value:
                if b"\x00" in value:
                    fail("python_invalid", component=path.name, phase="relocate")
                path.write_bytes(value.replace(old, new))


def _write_project_entrypoints(root: Path) -> None:
    """Keep console scripts isolated and immutable, including child interpreters."""
    modules = {
        "zerospace-task": "zerospace_task.cli",
        "zerospace-data": "zerospace_data.cli",
        "zerospace-imessage-bridge": "zerospace_messaging.imessage_service",
        "zerospace-whatsapp-bridge": "zerospace_messaging.whatsapp_service",
    }
    for name, module in modules.items():
        script = root / "app/venv/bin" / name
        task_root_args = '--install-root "$R" ' if name in {"zerospace-task", "zerospace-data"} else ""
        body = (
            '#!/bin/sh\nset -eu\n'
            'R=$(CDPATH= cd -- "$(dirname -- "$0")/../../.." && pwd -P)\n'
            'export PYTHONDONTWRITEBYTECODE=1\n'
            'export ZEROSPACE_INSTALL_ROOT="$R"\n'
            'export ZEROSPACE_BRIDGE_RUNTIME_ROOT="$R/state/shared"\n'
            f'exec "$R/app/venv/bin/python" -B -X pycache_prefix=/dev/null -I -s -E -c '
            f"'import sys; sys.argv[0] = \"{name}\"; from {module} import main; raise SystemExit(main())' {task_root_args}\"$@\"\n"
        )
        script.write_text(body, encoding="utf-8")
        script.chmod(0o755)
    task_script = root / "bin" / "zerospace-task"
    task_script.write_text(
        '#!/bin/sh\n'
        'set -eu\n'
        '\n'
        'SELF=$0\n'
        'count=0\n'
        'while [ -L "$SELF" ]; do\n'
        '    count=$((count + 1))\n'
        '    if [ "$count" -gt 8 ]; then\n'
        '        echo "zerospace-task: too many symlinks" >&2\n'
        '        exit 1\n'
        '    fi\n'
        '    TARGET=$(readlink "$SELF")\n'
        '    case "$TARGET" in\n'
        '        /*) SELF=$TARGET ;;\n'
        '        *) SELF=$(CDPATH= cd -- "$(dirname -- "$SELF")" && pwd -P)/$TARGET ;;\n'
        '    esac\n'
        'done\n'
        'SELF_DIR=$(CDPATH= cd -- "$(dirname -- "$SELF")" && pwd -P)\n'
        'Z=$(CDPATH= cd -- "$SELF_DIR/.." && pwd -P)\n'
        'if [ -n "${ZEROSPACE_SIMULATOR:-}" ] || [ -f "$Z/state/simulator/${CODEX_THREAD_ID:-}.route" ]; then\n'
        '    "$Z/app/venv/bin/python" -B -X pycache_prefix=/dev/null -I -m zerospace_messaging.simulator_transport zerospace-task "$@" && exit 0 || code=$?\n'
        '    [ "$code" -eq 125 ] || exit "$code"\n'
        'fi\n'
        'exec "$Z/app/venv/bin/python" -B -X pycache_prefix=/dev/null -I -s -E -m zerospace_task.cli --install-root "$Z" "$@"\n',
        encoding="utf-8",
    )
    task_script.chmod(0o700)
    data_script = root / "bin/zerospace-data"
    shutil.copyfile(root / "app/skills/zerospace-data/scripts/zerospace-data", data_script)
    data_script.chmod(0o700)


def _claude_sdk_requirements(manifest: Manifest, acquired: dict[str, Path], wheel_assets, *, test_mode: bool) -> dict[str, str]:
    """The required Claude Agent SDK group: every locked wheel plus the SDK wheel built from its official sdist, each the verified asset
    the manifest names. A missing or different file stops the installation; nothing is fetched."""
    from .manifest import CLAUDE_SDK_LOCK
    if CLAUDE_SDK_LOCK not in acquired:
        fail("python_lock_invalid", component="claude-sdk-lock", phase="install", detail="claude_sdk_missing")
    try:
        lock = json.loads(acquired[CLAUDE_SDK_LOCK].read_text(encoding="utf-8"))
        packages, built = list(lock["packages"]), lock["built_wheel"]
        rows = packages + [{"name": "claude-agent-sdk", "version": lock["source"]["version"], "filename": built["filename"], "sha256": built["sha256"]}]
    except (OSError, KeyError, TypeError, json.JSONDecodeError):
        fail("python_lock_invalid", component="claude-sdk-lock", phase="install")
    sdk_assets = {asset.name: asset for asset in wheel_assets if asset.id.startswith("sdk-wheel-")}
    if len(rows) != len(sdk_assets) or len({row.get("filename") for row in rows}) != len(rows):
        fail("python_lock_invalid", component="claude-sdk-lock", phase="install", detail="claude_sdk_inventory_mismatch")
    out: dict[str, str] = {}
    for row in rows:
        asset = sdk_assets.get(row.get("filename"))
        if asset is None or asset.sha256 != row.get("sha256") or asset.id not in acquired:
            fail("python_lock_invalid", component=str(row.get("name", "claude-sdk")), phase="install", detail="claude_sdk_wheel_missing")
        name = re.sub(r"[-_.]+", "-", str(row["name"])).lower()
        out[name] = f"{name}=={row['version']} --hash=sha256:{row['sha256']}"
    return out


def _python_runtime_packages(packages, by_filename):
    core = [package for package in packages if package.get("scope") == "core"]
    whisper = [package for package in packages if package.get("scope") != "core"]
    present_whisper = [package for package in whisper if package["filename"] in by_filename]
    if present_whisper and len(present_whisper) != len(whisper):
        fail("python_lock_invalid", component="python-lock", phase="install")
    runtime_wheels = [*core, *present_whisper]
    for package in runtime_wheels:
        asset = by_filename.get(package["filename"])
        if not asset or asset.sha256 != package["sha256"]:
            fail("python_lock_invalid", component=package.get("name", "wheel"), phase="install")
    return runtime_wheels, bool(present_whisper)


def _finalize_runtime(root: Path, staged: Path, manifest: Manifest, acquired: dict[str, Path], *, test_mode: bool) -> None:
    python = root / "toolchain/python/bin/python3.13"
    if not python.exists():
        candidates = list((root / "toolchain/python/bin").glob("python3*"))
        if candidates:
            python = candidates[0]
    venv = root / "app/venv"
    _run([str(python), "-B", "-X", "pycache_prefix=/dev/null", "-I", "-s", "-E", "-m", "venv", "--without-pip", str(venv)], timeout=120, code="python_invalid", component="python")
    wheelhouse = staged / "verified-wheels"
    wheelhouse.mkdir(mode=0o700)
    app_wheels = list((root / "app").glob("*.whl"))
    wheel_assets = [asset for asset in manifest.assets if asset.compression == "wheel"]
    wheel_assets = [asset for asset in wheel_assets if asset.id in acquired]
    for asset in wheel_assets:
        shutil.copyfile(acquired[asset.id], wheelhouse / asset.name)
    for path in app_wheels:
        shutil.copyfile(path, wheelhouse / path.name)
    pip_candidates = [asset for asset in wheel_assets if asset.name.startswith("pip-26.2.1-")]
    if not pip_candidates:
        fail("python_lock_invalid", component="pip", phase="install")
    pip_wheel = wheelhouse / pip_candidates[0].name
    lock_asset = acquired[manifest.raw["python_dependencies"]["lock_asset"]]
    try:
        lock = json.loads(lock_asset.read_text(encoding="utf-8"))
        packages = lock["packages"]
    except (OSError, KeyError, json.JSONDecodeError):
        fail("python_lock_invalid", component="python-lock", phase="install")
    if not test_mode and len(packages) != 35:
        fail("python_lock_invalid", component="python-lock", phase="install")
    by_filename = {asset.name: asset for asset in wheel_assets if asset.id.startswith("wheel-")}
    runtime_wheels, whisper_runtime = _python_runtime_packages(packages, by_filename)
    requirements: list[str] = []
    for package in runtime_wheels:
        requirements.append(f"{package['name']}=={package['version']} --hash=sha256:{package['sha256']}")
    for path in app_wheels:
        requirements.append(f"zerospace-connect=={manifest.zerospace_version} --hash=sha256:{sha256_file(path)}")
    sdk_packages = _claude_sdk_requirements(manifest, acquired, wheel_assets, test_mode=test_mode)
    known = {line.split("==", 1)[0]: line for line in requirements}
    for name, line in sdk_packages.items():
        if name in known and known[name] != line:
            fail("python_lock_invalid", component=name, phase="install", detail="claude_sdk_conflicts_with_runtime_lock")
        known[name] = line
    requirements = list(known.values())
    requirements_path = staged / "install-requirements.txt"
    requirements_path.write_text("\n".join(sorted(requirements)) + "\n", encoding="utf-8")
    launcher = [
        str(venv / "bin/python"), "-B", "-X", "pycache_prefix=/dev/null", "-I", "-s", "-E", "-c",
        "import runpy,sys;sys.path.insert(0,sys.argv.pop(1));runpy.run_module('pip',run_name='__main__')",
        str(pip_wheel),
    ]
    install_args = ["install", "--no-compile", "--no-index", "--no-deps", "--require-hashes", "--only-binary=:all:", "--find-links", str(wheelhouse), "-r", str(requirements_path)]
    if test_mode:
        install_args.insert(1, "--ignore-requires-python")
    _run(launcher + install_args, timeout=900, code="python_lock_invalid", component="python-lock")
    if not test_mode:
        _run(launcher + ["check"], timeout=120, code="python_lock_invalid", component="python-lock")
        expected_distributions = {re.sub(r"[-_.]+", "-", package["name"]).lower(): package["version"] for package in runtime_wheels}
        expected_distributions.update({name: line.split("==", 1)[1].split(" ", 1)[0] for name, line in sdk_packages.items()})
        expected_distributions["zerospace-connect"] = manifest.zerospace_version
        probe_code = "import importlib.metadata as m,json,re,site,sys;norm=lambda s:re.sub(r'[-_.]+','-',s).lower();print(json.dumps({'distributions':{norm(d.metadata['Name']):d.version for d in m.distributions()},'prefix':sys.prefix,'user_site':site.getusersitepackages(),'paths':sys.path},sort_keys=True))"
        try:
            probe = subprocess.run([str(venv / "bin/python"), "-B", "-X", "pycache_prefix=/dev/null", "-I", "-s", "-E", "-c", probe_code], capture_output=True, text=True, timeout=120, check=False)
            payload = json.loads(probe.stdout)
            valid = (
                probe.returncode == 0
                and payload["distributions"] == expected_distributions
                and Path(payload["prefix"]).resolve() == venv.resolve()
                and payload["user_site"] not in payload["paths"]
                and all(str(root) in path or not path for path in payload["paths"] if "site-packages" in path)
            )
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError, subprocess.SubprocessError):
            valid = False
        if not valid:
            fail("python_lock_invalid", component="installed-distributions", phase="preflight")
        if whisper_runtime:
            _run([str(venv / "bin/python"), "-B", "-X", "pycache_prefix=/dev/null", "-I", "-s", "-E", "-c", "import mlx,mlx_whisper,numpy,torch,tiktoken"], timeout=120, code="python_lock_invalid", component="runtime-imports")
    _run([str(venv / "bin/python"), "-B", "-X", "pycache_prefix=/dev/null", "-I", "-s", "-E", "-c",
          "import claude_agent_sdk,pathlib,sys;p=pathlib.Path(claude_agent_sdk.__file__).parent/'_bundled'/'claude';"
          "sys.exit(1 if p.exists() else 0)"], timeout=120, code="python_lock_invalid", component="claude-sdk")
    for path in app_wheels:
        path.unlink()
    package_probe = (
        "import importlib.util; "
        "assert importlib.util.find_spec('zerospace_task') is not None; "
        "assert importlib.util.find_spec('zerospace_tasks') is None"
    )
    _run(
        [str(venv / "bin/python"), "-B", "-X", "pycache_prefix=/dev/null", "-I", "-s", "-E", "-c", package_probe],
        timeout=30,
        code="python_lock_invalid",
        component="task-package",
    )
    _write_project_entrypoints(root)
    if (root / "toolchain/ffmpeg/bin/ffmpeg").exists():
        ffmpeg_capability(root / "toolchain/ffmpeg/bin/ffmpeg", staged)
    remove_staged_runtime_caches(root)
    _normalize_replaceable_modes(root)


def _launchagent_dir(test_mode: bool) -> Path:
    if test_mode and os.environ.get("ZEROSPACE_TEST_LAUNCH_AGENTS_DIR"):
        return Path(os.environ["ZEROSPACE_TEST_LAUNCH_AGENTS_DIR"])
    return Path.home() / "Library/LaunchAgents"


def _render_plists(root: Path, *, test_mode: bool, directory: Path, native_profile: bool | None = None,
                   minimal: bool | None = None) -> list[Path]:
    from .app_host import launcher_is_native, JOB_ROLES, native_bundle, uses_minimal_host
    from .supervisor import available, packaged, HOST_LABEL
    native_profile = launcher_is_native(root) if native_profile is None else native_profile
    minimal = native_profile and (uses_minimal_host(root) if minimal is None else minimal)
    staged_app = directory.parent / "app.new"
    supervised = native_profile and (packaged(staged_app) if staged_app.is_dir() else available(root))
    _mkdir_private(directory)
    prefix = os.environ.get("ZEROSPACE_TEST_LABEL_PREFIX", "") if test_mode else ""
    paths: list[Path] = []
    for label in (*LABELS, RESIDENT_LABEL) if minimal else LABELS:
        if supervised and label not in {HOST_LABEL, RESIDENT_LABEL}:
            continue                      # retired plists must not restart at login
        template = _resource_bytes(f"launchagents/{label}.plist.in").decode("utf-8")
        rendered = template.replace("__ROOT__", str(root)).replace("__HOME__", str(Path.home()))
        rendered = rendered.replace(f"__{label.split('.')[-1].upper()}_LABEL__", prefix + label)
        rendered = rendered.replace("__IMESSAGE_LABEL__", prefix + LABELS[0])
        rendered = rendered.replace("__WHATSAPP_PY_LABEL__", prefix + LABELS[1])
        rendered = rendered.replace("__WHATSAPP_NODE_LABEL__", prefix + LABELS[2])
        path = directory / f"{prefix}{label}.plist"
        payload = plistlib.loads(rendered.encode("utf-8"))
        if native_profile:
            role = JOB_ROLES[label]
            if role == "mail" and supervised and not minimal:
                payload["KeepAlive"] = False  # failure stays visible; no launchd restart loop
            elif role == "mail" and supervised:
                payload["ThrottleInterval"] = 120  # fallback when neither Python nor the lifecycle helper can start
            payload["WorkingDirectory"] = str(root)
            if role == "node":
                payload["EnvironmentVariables"]["ZEROSPACE_NATIVE_LAUNCH_MODE"] = "native_wrapper_v1"
            else:
                payload["ProgramArguments"] = [str(native_bundle(root) / "Contents/MacOS/ZeroSpace"), "--service", role]
                payload["AssociatedBundleIdentifiers"] = ["com.alohapeople.zerospace"]
        path.write_bytes(plistlib.dumps(payload, sort_keys=False))
        os.chmod(path, 0o600)
        with path.open("rb") as handle:
            plistlib.load(handle)
        paths.append(path)
    # The keep-awake agent travels with the others but is not a managed service.
    template = _resource_bytes(f"launchagents/{KEEP_AWAKE_LABEL}.plist.in").decode("utf-8")
    keep_awake = directory / f"{prefix}{KEEP_AWAKE_LABEL}.plist"
    keep_awake.write_bytes(template.replace("__CAFFEINATE_LABEL__", prefix + KEEP_AWAKE_LABEL).encode("utf-8"))
    os.chmod(keep_awake, 0o600)
    with keep_awake.open("rb") as handle:
        plistlib.load(handle)
    return paths


def _keep_awake_path(*, test_mode: bool) -> Path:
    prefix = os.environ.get("ZEROSPACE_TEST_LABEL_PREFIX", "") if test_mode else ""
    return _launchagent_dir(test_mode) / f"{prefix}{KEEP_AWAKE_LABEL}.plist"


def _sync_keep_awake(*, test_mode: bool) -> None:
    """Start the keep-awake agent when its plist is installed and stop it when removed.

    Best effort: launchd also loads the plist at the next login, and doctor reports
    an agent that is not running. A failure here never undoes an installation.
    """
    prefix = os.environ.get("ZEROSPACE_TEST_LABEL_PREFIX", "") if test_mode else ""
    label = prefix + KEEP_AWAKE_LABEL
    path = _keep_awake_path(test_mode=test_mode)
    target = f"gui/{os.getuid()}/{label}"
    try:
        loaded = subprocess.run([_launchctl(test_mode=test_mode), "print", target], capture_output=True, timeout=20, check=False).returncode == 0
        if path.is_file() and not loaded:
            subprocess.run([_launchctl(test_mode=test_mode), "bootstrap", f"gui/{os.getuid()}", str(path)],
                           capture_output=True, timeout=20, check=False)
        elif not path.is_file() and loaded:
            subprocess.run([_launchctl(test_mode=test_mode), "bootout", target], capture_output=True, timeout=20, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def _mail_plist_path(*, test_mode: bool) -> Path:
    paths = dict(zip(_managed_labels(test_mode=test_mode), _launchagent_paths(test_mode=test_mode), strict=True))
    return next(path for label, path in paths.items() if label.endswith(".mail"))


def _launchagent_paths(*, test_mode: bool) -> list[Path]:
    directory = _launchagent_dir(test_mode)
    prefix = os.environ.get("ZEROSPACE_TEST_LABEL_PREFIX", "") if test_mode else ""
    return [directory / f"{prefix}{label}.plist" for label in (*LABELS, RESIDENT_LABEL)]


def _managed_labels(*, test_mode: bool) -> list[str]:
    prefix = os.environ.get("ZEROSPACE_TEST_LABEL_PREFIX", "") if test_mode else ""
    return [prefix + label for label in (*LABELS, RESIDENT_LABEL)]


def _launchctl(*, test_mode: bool) -> str:
    return os.environ.get("ZEROSPACE_TEST_LAUNCHCTL", "/bin/launchctl") if test_mode else "/bin/launchctl"


def _query_launchd_jobs(*, test_mode: bool, timeout: float = 20.0, require_complete: bool = False) -> dict[str, dict]:
    if timeout <= 0:
        if require_complete:
            fail("NATIVE_OWNER_UNCERTAIN", component="launchagents", phase="inspect")
        return {}
    launchctl = _launchctl(test_mode=test_mode)
    domain = f"gui/{os.getuid()}"
    labels = _managed_labels(test_mode=test_mode)
    deadline = time.monotonic() + timeout
    running: dict[str, dict] = {}
    for label in labels:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if require_complete:
                fail("NATIVE_OWNER_UNCERTAIN", component="launchagents", phase="inspect")
            fail('transaction_failed', component=label, phase='inspect', detail='query_deadline_exceeded')
        per_job_timeout = remaining
        try:
            result = subprocess.run([launchctl, "print", f"{domain}/{label}"], capture_output=True, text=True, timeout=per_job_timeout, check=False)
        except subprocess.TimeoutExpired:
            fail("transaction_failed", component=label, phase="inspect", detail="launchagent_query_timeout")
        except (OSError, subprocess.SubprocessError):
            fail("transaction_failed", component=label, phase="inspect", detail="launchagent_query_unavailable")
        if result.returncode != 0:
            if require_complete and not ((test_mode and result.returncode == 3)
                    or "Could not find service" in (result.stderr or "")):
                fail("NATIVE_OWNER_UNCERTAIN", component=label, phase="inspect")
            continue
        output = result.stdout or ""
        match = re.search(r"(?m)^\s*pid\s*=\s*(\d+)\s*$", output)
        pid = int(match.group(1)) if match else 0
        state = re.search(r"(?m)^\s*state\s*=\s*([^\s]+)\s*$", output)
        if require_complete and (state is None or (re.search(r"(?m)^\s*pid\s*=", output) and match is None)):
            fail("NATIVE_OWNER_UNCERTAIN", component=label, phase="inspect")
        running[label] = {"pid": pid, "state": state.group(1) if state else "unknown"}
    return running


def _list_launchd_jobs_raw(*, test_mode: bool, timeout: float = 20.0) -> dict[str, int]:
    # A successful print observes a loaded job even when launchd has no PID yet.
    return {label: value["pid"] for label, value in _query_launchd_jobs(test_mode=test_mode, timeout=timeout, require_complete=True).items()}


def _list_running_jobs(*, test_mode: bool, timeout: float = 20.0, root: Path | None = None,
                       observations: dict | None = None) -> dict[str, int]:
    from .app_host import describe_job, launcher_is_native
    snapshot = _query_launchd_jobs(test_mode=test_mode, timeout=timeout)
    if root is None or not launcher_is_native(root):
        return {label: value["pid"] for label, value in snapshot.items()
                if value["state"] == "running" and value["pid"] > 0 and channel_admin._process_alive(value["pid"])}
    paths = dict(zip(_managed_labels(test_mode=test_mode), _launchagent_paths(test_mode=test_mode), strict=True))
    running = {}
    for label, value in snapshot.items():
        if value["state"] == "running" or observations is not None:
            job = describe_job(root, label, value["pid"], plist_path=paths[label], loaded=True)
            if observations is not None:
                observations[label] = {key:job[key] for key in ("launcher_pid", "worker_pid", "present",
                    "launcher_verified", "verified", "healthy", "state", "reason")}
            if value["state"] == "running" and job["healthy"]:
                running[label] = job["worker_pid"]
    return running


def _list_running_labels(*, test_mode: bool, root: Path | None = None) -> list[str]:
    return list(_list_running_jobs(test_mode=test_mode, root=root))


def _list_jobs_present(root: Path, *, test_mode: bool, timeout: float = 20.0) -> list[str]:
    from .app_host import service_records, job_role
    raw = _list_launchd_jobs_raw(test_mode=test_mode, timeout=timeout)
    present = set(raw)
    for label in _managed_labels(test_mode=test_mode):
        role = job_role(label)
        if role != "node" and any(r["phase"] != "clean" or not r["cleanup_confirmed"] for r in service_records(root, role)):
            present.add(label)
    return [label for label in _managed_labels(test_mode=test_mode) if label in present]


def _recover_native_runs(root: Path, *, test_mode: bool, explicit: bool = False) -> list[dict]:
    """Reconcile command and service owners under the install lock."""
    from .app_host import service_records, recover_cli_runs, recover_leased_runs, recover_unclean_runs, validate_job_plist, describe_job
    from .abandoned_runs import ARCHIVE, recover as recover_abandoned
    records = service_records(root, None)
    recovered = recover_leased_runs(root, records, allow_prior_boot=explicit)
    records = [row for row in records if row["schema_version"] == 1]
    recovered += recover_cli_runs(root, records)
    legacy_abandoned = (root / ARCHIVE).is_dir() and (root / "state/services/status.json").is_file()
    if not legacy_abandoned and not any(row["role"] != "cli" and row["phase"] != "clean" for row in records):
        return recovered
    from .app_host import boot_id
    earlier_boot = any(row["role"] != "cli" and row["phase"] != "clean" and row["boot_id"] != boot_id() for row in records)
    if not explicit and not earlier_boot and not any(row["role"] != "cli" and row["phase"] in {"stopping", "unclean"} for row in records):
        return recovered
    raw = lambda timeout: _list_launchd_jobs_raw(test_mode=test_mode, timeout=timeout)
    bootout = lambda label: _run([_launchctl(test_mode=test_mode), "bootout", f"gui/{os.getuid()}/{label}"],
                                  timeout=20.0, code="transaction_failed", component=label)
    try:
        clean_exit = [row for row in records if row["role"] == "mail" and row["phase"] == "unclean"]
        if clean_exit and not earlier_boot and all(row["child_exit"] == 0 for row in clean_exit):
            recovered += recover_unclean_runs(root, plist_path=_mail_plist_path(test_mode=test_mode), raw_jobs=raw, bootout=bootout)
        else:
            def independent_job(label, pid):
                if label != RESIDENT_LABEL:
                    return False
                plist_path = _launchagent_dir(test_mode) / (label + ".plist")
                return describe_job(root, label, pid, plist_path=plist_path, loaded=True)["verified"]
            recovered += recover_abandoned(root, raw_jobs=raw, bootout=bootout, independent_job=independent_job,
                validate_plist=lambda: validate_job_plist(root, 'com.alohapeople.zerospace.mail',
                                                           _mail_plist_path(test_mode=test_mode), native=True),
                describe_live=lambda label, pid: describe_job(root, label, pid,
                    plist_path=_mail_plist_path(test_mode=test_mode), loaded=True))
    except (InstallerError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        if explicit:
            raise
        fail("ABANDONED_RUN_RECOVERY_REQUIRED", component="run-record", phase="preflight",
             detail="An old service stop could not be proved complete. Run the authenticated recovery, then retry.")
    return recovered


def _target_labels(root: Path, *, test_mode: bool, supervised: bool | None = None, minimal: bool | None = None) -> list[str]:
    from .supervisor import available, HOST_LABEL
    from .app_host import launcher_is_native, uses_minimal_host
    minimal = uses_minimal_host(root) if minimal is None else minimal
    prefix = os.environ.get("ZEROSPACE_TEST_LABEL_PREFIX", "") if test_mode else ""
    resident = [prefix + RESIDENT_LABEL] if minimal else []
    if supervised is True or (supervised is None and available(root) and launcher_is_native(root)):
        # The signed resident resolves its real macOS home. A Desktop test with
        # no runnable services must not start that resident in the user's session.
        if test_mode and os.environ.get("ZEROSPACE_TEST_NO_AUTOMATION_SERVICE") == "1" and not any(channel_state(root)):
            return [] if os.environ.get("ZEROSPACE_TEST_CODEX_DESKTOP") else resident
        return [prefix + HOST_LABEL, *resident]
    imessage, whatsapp = channel_state(root)
    # LABELS[3] keeps its original launchd identity (role "mail", which the host's closed validations know) but is the ZeroSpace Automation
    # service: it is always targeted, so Calendar and Mail depend on their own switches and never on one another. With every consumer off it
    # only reads configuration once a minute.
    # (Test instances whose fixture has no runnable service can leave it out, as before this service existed.)
    automation = not (test_mode and os.environ.get("ZEROSPACE_TEST_NO_AUTOMATION_SERVICE") == "1")
    enabled = {LABELS[0]: imessage, LABELS[1]: whatsapp, LABELS[2]: whatsapp, LABELS[3]: automation}
    return [*[prefix + label for label in LABELS if enabled[label]], *resident]


def _channel_jobs(root: Path, *, test_mode: bool, timeout=20.0, present=False):
    from .supervisor import available, jobs, HOST_LABEL
    from .app_host import launcher_is_native
    actual = _list_running_jobs(root=root, test_mode=test_mode, timeout=timeout)
    if not available(root) or not launcher_is_native(root):
        return ({label: actual.get(label, 0) for label in _list_jobs_present(root, test_mode=test_mode, timeout=timeout)}
                if present else actual)
    prefix = os.environ.get("ZEROSPACE_TEST_LABEL_PREFIX", "") if test_mode else ""
    children = {prefix + label: pid for label, pid in jobs(root, actual.get(prefix + HOST_LABEL, 0), present=present).items()}
    if children.keys() & actual.keys():
        fail("NATIVE_OWNER_UNCERTAIN", component="services", phase="duplicate")
    return {**actual, **children}


def _channel_service(root: Path, label: str, *, start: bool, test_mode: bool, timeout=20.0):
    from .supervisor import available, HOST_LABEL, jobs
    from .app_host import launcher_is_native
    if not available(root) or not launcher_is_native(root):
        return (_start_label(label, test_mode=test_mode, timeout=timeout) if start else
                _stop_label(label, root=root, test_mode=test_mode, timeout=timeout))
    prefix = os.environ.get("ZEROSPACE_TEST_LABEL_PREFIX", "") if test_mode else ""
    base = label[len(prefix):] if prefix and label.startswith(prefix) else label
    label = prefix + base
    deadline = time.monotonic() + timeout
    code = 'ENABLE_FAILED' if start else 'NATIVE_CLEANUP_UNCONFIRMED'
    if timeout <= 0:
        fail(code, component=base, phase='service', detail='activation_deadline_exceeded')
    if start and prefix + HOST_LABEL not in _list_running_jobs(root=root, test_mode=test_mode, timeout=timeout):
        remaining = deadline-time.monotonic()
        if remaining <= 0:
            fail(code, component=base, phase='service', detail='activation_deadline_exceeded')
        _start_label(prefix + HOST_LABEL, test_mode=test_mode, timeout=remaining)
    uncertain = None
    while (remaining := deadline-time.monotonic()) > 0:
        try:
            observed = _channel_jobs(root, test_mode=test_mode, timeout=remaining, present=not start)
            confirmed = observed.get(label, 0) > 0 if start else label not in observed
            if confirmed and time.monotonic() <= deadline:
                return
            owner = observed.get(prefix + HOST_LABEL, 0)
            if start and owner > 0:
                jobs(root, owner, failed_label=base)
        except InstallerError as exc:
            if (exc.code, exc.component, exc.phase) != ('NATIVE_OWNER_UNCERTAIN', 'services', 'inspect'):
                raise
            # A service receipt can change while its supervisor snapshot is read.
            # Observe again within the same deadline; never repeat the action.
            uncertain = exc
            time.sleep(min(.05, max(0.0, deadline-time.monotonic())))
            continue
        uncertain = None
        time.sleep(min(.05, max(0.0, deadline-time.monotonic())))
    if uncertain is not None:
        raise uncertain
    fail(code, component=base, phase='service', detail='activation_unconfirmed')


def _start_label(label: str, *, test_mode: bool, timeout: float = 20.0) -> None:
    labels = _managed_labels(test_mode=test_mode)
    paths = _launchagent_paths(test_mode=test_mode)
    try:
        path = paths[labels.index(label)]
    except ValueError:
        fail("transaction_failed", component=label, phase="activation", detail="unknown label")
    launchctl = _launchctl(test_mode=test_mode)
    domain = f"gui/{os.getuid()}"
    if timeout <= 0:
        raise TimeoutError("activation_deadline_exceeded")
    _run([launchctl, "bootstrap", domain, str(path)], timeout=timeout, code="transaction_failed", component=label, phase='service')


def _stop_waiting_launcher(root: Path, label: str, launcher: dict, *, test_mode: bool, deadline: float) -> bool:
    """Unload a launcher that only waits to retry. It holds no lock and, while we hold the install lock, cannot start."""
    from .app_host import lifetime_module, process_gone, waiting_retry_manager
    manager = waiting_retry_manager(root, launcher)
    if manager is None:
        return False
    # Unload first so launchd cannot replace the launcher, then end the sleeping helper.
    _run([_launchctl(test_mode=test_mode), "bootout", f"gui/{os.getuid()}/{label}"],
         timeout=max(0.0, deadline-time.monotonic()), code="transaction_failed", component=label)
    if lifetime_module().same_process(manager):
        try:
            os.kill(manager["pid"], signal.SIGTERM)
        except ProcessLookupError:
            pass
    while not (process_gone(launcher) and process_gone(manager)):
        if time.monotonic() >= deadline:
            fail("NATIVE_CLEANUP_UNCONFIRMED", component="launchagents", phase="stop")
        time.sleep(.05)
    if label in _list_launchd_jobs_raw(test_mode=test_mode, timeout=max(0.0, deadline-time.monotonic())):
        fail("NATIVE_CLEANUP_UNCONFIRMED", component="launchagents", phase="stop")
    return True


def _stop_label(label: str, *, test_mode: bool, timeout: float = 20.0, root: Path | None = None) -> None:
    from .app_host import (describe_job, launcher_is_native, job_role, lifecycle_executable, lifetime_module,
                           process_gone, resident_identity, service_cleanup_confirmed, validate_job_plist)
    native_stop = root is not None and launcher_is_native(root)
    if root is not None and not native_stop:
        for journal in pending_journals(root):
            payload = Transaction.read_native_journal(journal)
            if "operation" in payload:
                Transaction.validate_native_journal(root, journal, payload)
                native_stop = True
    if native_stop:
        from .transaction import current_lock
        if current_lock(root.parent, mode="EX") is None:
            fail("NATIVE_OWNER_UNCERTAIN", component="lock", phase="stop")
        deadline = time.monotonic() + max(0.0, timeout)
        raw = _list_launchd_jobs_raw(test_mode=test_mode, timeout=max(0.0, deadline-time.monotonic()))
        paths = dict(zip(_managed_labels(test_mode=test_mode), _launchagent_paths(test_mode=test_mode), strict=True))
        if label not in paths:
            fail("NATIVE_OWNER_UNCERTAIN", component="launchagents", phase="stop")
        role = job_role(label)
        if role == "resident":
            if label not in raw:
                return
            validate_job_plist(root, label, paths[label], native=True)
            try:
                resident = resident_identity(root)
                if raw[label] > 0:
                    job = describe_job(root, label, raw[label], plist_path=paths[label], loaded=True)
                    if not job["launcher_verified"] or job["manager_identity"] != resident or resident is None:
                        fail("NATIVE_OWNER_UNCERTAIN", component=label, phase="stop")
                    _run([str(lifecycle_executable(root)), "--resident-maintenance"],
                         timeout=max(0.0, deadline-time.monotonic()), code="NATIVE_CLEANUP_UNCONFIRMED", component=label)
                    while not process_gone(job["launcher_identity"]):
                        if time.monotonic() >= deadline:
                            fail("NATIVE_CLEANUP_UNCONFIRMED", component=label, phase="stop")
                        time.sleep(.05)
                if resident is not None and not process_gone(resident):
                    fail("NATIVE_CLEANUP_UNCONFIRMED", component=label, phase="stop")
            except (OSError, ValueError, KeyError, lifetime_module().NativeProtocolError):
                fail("NATIVE_OWNER_UNCERTAIN", component=label, phase="stop")
            timeout = deadline-time.monotonic()
        elif raw.get(label) == 0:
            from .app_host import installed_pair, verify_installed_pair, service_records
            verify_installed_pair(root, installed_pair(root))
            validate_job_plist(root, label, paths[label], native=True)
            role = job_role(label)
            records = service_records(root, role) if role in {"imessage", "whatsapp_bridge", "mail"} else []
            if role == "mail":
                # Between two start attempts there may be no run of this boot; earlier boots cannot be alive.
                from .app_host import boot_id
                records = [record for record in records if record["boot_id"] == boot_id()]
            if (not records and role != "mail") or any(
                record["phase"] != "clean" or not record["cleanup_confirmed"]
                or not process_gone(record["host_identity"])
                or not process_gone(record["child_identity"])
                or not service_cleanup_confirmed(root, role, record["host_identity"])
                for record in records
            ):
                fail("NATIVE_OWNER_UNCERTAIN", component="launchagents", phase="stop")
            current = _list_launchd_jobs_raw(test_mode=test_mode, timeout=max(0.0, deadline-time.monotonic()))
            if current.get(label) != 0:
                fail("NATIVE_OWNER_UNCERTAIN", component="launchagents", phase="stop")
            _run([_launchctl(test_mode=test_mode), "bootout", f"gui/{os.getuid()}/{label}"],
                 timeout=max(0.0, deadline-time.monotonic()), code="transaction_failed", component=label)
            if label in _list_launchd_jobs_raw(test_mode=test_mode, timeout=max(0.0, deadline-time.monotonic())):
                fail("NATIVE_CLEANUP_UNCONFIRMED", component="launchagents", phase="stop")
            return
        else:
            job = describe_job(root, label, raw.get(label, 0), plist_path=paths[label], loaded=label in raw)
            if not job["present"]:
                return
            launcher = job["launcher_identity"]
            manager = job["manager_identity"] or launcher
            from .app_host import uses_minimal_host
            if (role == "mail" and job["launcher_verified"] and job["manager_identity"] is None
                    and uses_minimal_host(root) and _stop_waiting_launcher(root, label, launcher,
                                                                           test_mode=test_mode, deadline=deadline)):
                return
            if (not job["launcher_verified"] or launcher is None or not lifetime_module().same_process(launcher)
                    or (role != "node" and uses_minimal_host(root) and job["manager_identity"] is None)
                    or not lifetime_module().same_process(manager)):
                fail("NATIVE_OWNER_UNCERTAIN", component="launchagents", phase="stop")
            try:
                os.kill(manager["pid"], signal.SIGTERM)
            except OSError:
                fail("NATIVE_CLEANUP_UNCONFIRMED", component="launchagents", phase="stop")
            while (not process_gone(launcher) or not process_gone(manager)
                   or not service_cleanup_confirmed(root, role, manager)):
                if time.monotonic() >= deadline:
                    fail("NATIVE_CLEANUP_UNCONFIRMED", component="launchagents", phase="stop")
                time.sleep(min(.05, max(0.0, deadline-time.monotonic())))
            current = _list_launchd_jobs_raw(test_mode=test_mode, timeout=max(0.0, deadline-time.monotonic()))
            if current.get(label, 0) not in (0, launcher["pid"]):
                fail("NATIVE_OWNER_UNCERTAIN", component="launchagents", phase="stop")
            if current.get(label, 0):
                try:
                    os.kill(current[label], 0)
                except ProcessLookupError:
                    pass
                except OSError:
                    fail("NATIVE_OWNER_UNCERTAIN", component="launchagents", phase="stop")
                else:
                    fail("NATIVE_OWNER_UNCERTAIN", component="launchagents", phase="stop")
            timeout = deadline-time.monotonic()
    launchctl = _launchctl(test_mode=test_mode)
    domain = f"gui/{os.getuid()}"
    try:
        if timeout <= 0:
            raise TimeoutError("activation_deadline_exceeded")
        result = subprocess.run([launchctl, "bootout", f"{domain}/{label}"], capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        fail("transaction_failed", component=label, phase="stop", detail=str(exc))
    if result.returncode != 0:
        fail("transaction_failed", component=label, phase="stop", detail="launchctl bootout failed")


def _phase_preflight(root: Path, phase: str, *, test_mode: bool, ffmpeg_expected: bool | None = None) -> None:
    if phase not in {"artifacts", "activation", "restored"}:
        fail("USAGE", component="preflight", phase="parse")
    failures = [check for check in operational_checks(root) if check["status"] == "fail"]
    if failures:
        fail("preflight_failed", component=failures[0]["check"], phase=phase)
    if phase in {"activation", "restored"}:
        if phase == "restored" and not (root / "toolchain").exists() and not (root / "config/installed-release.json").exists():
            if _legacy_or_first_install(root, None, test_mode=test_mode) == "legacy-b5946bd71236":
                return
        required = (
            root / "app/venv/bin",
            root / "toolchain/python/bin/python3.13",
            root / "toolchain/node/bin/node",
            *((root / "toolchain/ffmpeg/bin/ffmpeg",) if (audio_component_expected(root, "ffmpeg") if ffmpeg_expected is None else ffmpeg_expected) else ()),
        )
        if not required[0].is_dir() or any(not path.is_file() for path in required[1:]):
            fail("preflight_failed", component="installed-layout", phase=phase)
    if phase == "activation":
        legacy_check = legacy_delivery_gate(root)
        if legacy_check["status"] == "fail":
            fail("preflight_failed", component=legacy_check["check"], phase=phase, detail=legacy_check["detail"])
    if phase == "activation" and _list_jobs_present(root, test_mode=test_mode):
        fail("preflight_failed", component="launchagents", phase=phase, detail="unexpected_live_owner")


def _metadata(manifest: Manifest, manifest_bytes: bytes, source: Path, root: Path, acquired: dict[str, Path]) -> dict[str, Any]:
    from zerospace_models.registration import EXECUTABLE as GATEWAY_EXECUTABLE
    model_files = []
    ffmpeg_asset_id = manifest.raw["ffmpeg"]["asset"]
    runtime_ids = {asset.id for asset in manifest.assets if asset.id.startswith("wheel-") and not asset.required}
    runtime_present = runtime_ids <= set(acquired)  # Legacy manifests ship the runtime as required wheels.
    # An absent optional component is declared as such; installed/updated/rolled-back state follows the metadata.
    for asset_id in manifest.raw["asr_model"]["files"] if all(i in acquired for i in manifest.raw["asr_model"]["files"]) else []:
        asset = manifest.asset(asset_id)
        model_files.append({"path": str(MODEL_PATH / asset.name), "size": asset.size, "sha256": asset.sha256, "mode": "0600"})
    critical = []
    for relative in ("app/panel.sha256", "bin/zerospace", "toolchain/python/bin/python3.13", "toolchain/node/bin/node",
                     "toolchain/ffmpeg/bin/ffmpeg", "app/libexec/mail.js", "app/libexec/mail-compose.applescript", "app/libexec/local-notes.js",
                     "app/libexec/zerospace-native-service", "app/libexec/zerospace-license", "app/libexec/zerospace-service", "app/libexec/zerospace-llama-server",
                     (Path('app') / GATEWAY_EXECUTABLE).as_posix()):
        path = root / relative
        if path.is_file():
            critical.append({"path": relative, "size": path.stat().st_size, "sha256": sha256_file(path), "mode": f"0{path.stat().st_mode & 0o777:03o}"})
    return {
        "schema_version": 1,
        "transaction_id": "pending",
        "zerospace_version": manifest.zerospace_version,
        "release_id": manifest.release_id,
        "manifest_schema": 1,
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "source_commit": manifest.raw["source_commit"],
        "bootstrap_version": manifest.raw["bootstrap"]["version"],
        "installer_version": manifest.raw["installer"]["version"],
        "toolchain": {"python": manifest.raw["python"]["version"], "node": manifest.raw["node"]["version"], "npm": manifest.raw["npm"]["version"], "ffmpeg": manifest.raw["ffmpeg"]["version"] if ffmpeg_asset_id in acquired else NOT_INSTALLED},
        "runtime": {"mlx": "0.32.2" if runtime_present else NOT_INSTALLED, "mlx_whisper": "0.4.3" if runtime_present else NOT_INSTALLED, "baileys": "7.0.0-rc14"},
        "model": {"repository": manifest.raw["asr_model"]["repository"], "revision": manifest.raw["asr_model"]["revision"], "path": str(MODEL_PATH), "files": model_files},
        "source": {"transport": "local-directory", "base": str(source)},
        "release_assets": [{"id": asset.id, "version": asset.version, "source_kind": asset.source_kind, "size": asset.size, "sha256": asset.sha256} for asset in manifest.assets if asset.id in acquired],
        "installed_components": {
            "app": {"path": "app", "sha256": tree_digest(root / "app", runtime_component="app")},
            "bin": {"path": "bin", "sha256": tree_digest(root / "bin")},
            "toolchain": {"path": "toolchain", "sha256": tree_digest(root / "toolchain", runtime_component="toolchain")},
            "critical_files": critical,
        },
        "installed_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
    }


def _ensure_manifest_eligibility(manifest: Manifest, *, test_mode: bool) -> None:
    ensure_platform(manifest, *_platform(test_mode))
    if _semver_core(INSTALLER_VERSION) < _semver_core(manifest.raw["compatibility"]["min_installer"]):
        fail("update_incompatible", component="installer", phase="compatibility")


def _routing_after_install(root: Path, native_flow: bool) -> dict[str, Any]:
    if native_flow:
        return {"status": "warn", "code": "not_checked", "detail": "Native runtime availability has not been checked"}
    return routing_operational_check(root)


def _codex_installed() -> bool:
    """Check the installed signed app without requiring a running session."""
    if _test_mode():
        return os.environ.get("ZEROSPACE_TEST_CODEX_INSTALLED", "1") == "1"
    if sys.platform != "darwin":
        return False
    requirement = '=anchor apple generic and certificate leaf[subject.OU] = "2DC432GLL2" and identifier "com.openai.codex"'
    def signed(path: Path) -> bool:
        if not path.is_dir():
            return False
        try:
            return subprocess.run(["/usr/bin/codesign", "--verify", "--strict", "-R", requirement, str(path)],
                                  stdin=subprocess.DEVNULL, capture_output=True, timeout=8, check=False).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    if any(signed(base / "ChatGPT.app") for base in (Path("/Applications"), Path.home() / "Applications")):
        return True
    try:
        found = subprocess.run(["/usr/bin/mdfind", "kMDItemCFBundleIdentifier == 'com.openai.codex'"],
                               capture_output=True, text=True, timeout=5, check=False)
        return found.returncode == 0 and any(signed(Path(line)) for line in found.stdout.splitlines() if line.startswith("/"))
    except (OSError, subprocess.SubprocessError):
        return False


def _retire_old_update(root: Path, *, test_mode: bool) -> None:
    """Disarm only the one-shot updater shipped in the T55 preview."""
    label = "com.alohapeople.zerospace.deferred-update"
    plist = (root.parent if test_mode else Path.home()) / "Library/LaunchAgents" / (label + ".plist")
    request = root / "config/authorized-update.json"
    if not (plist.exists() or request.exists()):
        return
    skills.safe_path(request.parent)
    skills.safe_path(plist.parent)
    try:
        data = _read_json_object(request) if request.is_file() and not request.is_symlink() else {}
    except ValueError as exc:
        if isinstance(exc.__cause__, OSError):
            raise
        data = {}
    request.unlink(missing_ok=True)  # invalidates the digest checked before every launch
    if not test_mode:
        job = f"gui/{os.getuid()}/{label}"
        result = subprocess.run(["/bin/launchctl", "bootout", job], capture_output=True, timeout=5)
        if result.returncode and subprocess.run(["/bin/launchctl", "print", job], capture_output=True, timeout=5).returncode == 0:
            fail("transaction_failed", component="launchagent", phase="retire-update")
    plist.unlink(missing_ok=True)
    boot = Path(data["bootstrap"]) if isinstance(data.get("bootstrap"), str) else Path()
    directory = boot.parent
    if (directory.parent == root.parent and directory.name.startswith(".ZeroSpace.executor.handoff.")
            and boot.name == "zerospace-bootstrap.sh" and not directory.is_symlink()
            and data.get("snapshot") == str(directory / "authorized-manifest.json")):
        boot.unlink(missing_ok=True)
        (directory / "authorized-manifest.json").unlink(missing_ok=True)
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()


def _check_install_providers(providers):
    if providers is not None and "claude" in providers:
        fail("CLAUDE_HOST_NOT_OFFERED", component="providers", phase="parse",
             detail="Claude Code is no longer offered as an installer host. Claude models are available in the Codex picker.")


def _install_operation(root: Path) -> str:
    receipt = root / "config/installed-release.json"
    host = Path.home() / "Applications/ZeroSpace.app/Contents/Info.plist"
    return "update" if receipt.is_file() or host.is_file() else "install"


def _check_new_install_plan(root: Path) -> None:
    from .workspace_project import CodexRPC, Pending
    rpc = CodexRPC(root, test=_test_mode())
    if rpc.test and (not os.environ.get("CODEX_HOME") or rpc.profile == (Path.home() / ".codex").resolve()):
        return  # an isolated install must never inspect the user's ordinary profile
    try:
        with rpc.open_until(time.monotonic() + 10) as codex:
            plan = codex.chatgpt_plan
    except (Pending, OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
        return  # only an explicit ChatGPT plan can exclude an installation
    if plan in ("free", "go"):
        fail("CODEX_PLAN_UNSUPPORTED", component="codex", phase="prerequisites",
             detail=f"This Codex profile uses ChatGPT {plan.title()}. New ZeroSpace installations require a supported plan.")


def install_or_update(source_value: str, root: Path, *, check_only: bool = False, repair_skills: bool = False,
                      expected_manifest_sha256: str | None = None, manifest_snapshot: Path | None = None,
                      replace_host: bool = False, audio_locale: str | None = None,
                      providers: list[str] | None = None, operation: str | None = None) -> tuple[dict[str, Any], int]:
    if operation is None:
        operation = _install_operation(root)
    # Maintenance and recovery require an existing runtime, even when the
    # public operation is an update that must first supply a missing component.
    updating = (root / "config/installed-release.json").is_file()
    if not updating:
        _check_install_providers(providers)
    presentation = None
    if not check_only and os.environ.get("ZEROSPACE_INSTALL_GUI") == "1":
        from .gui import Presentation
        try:
            presentation = Presentation(root, operation,
                                        initial_locale=audio_locale, choose_locale=not updating,
                                        auto_click=_test_mode() and os.environ.get("ZEROSPACE_TEST_GUI_AUTO_CLICK") == "1")
        except OSError:
            fail("GUI_UNAVAILABLE", component="presentation", phase="start")
    outcome, error_code = False, None
    try:
        while True:
            selected_locale = presentation.wait_for_start() if presentation is not None else None
            if presentation is not None and selected_locale is None:
                error_code = "GUI_CANCELLED"
                fail("GUI_CANCELLED", component="presentation", phase="admission")
            logger = None
            try:
                if operation == "install" and not updating and not check_only:
                    _check_new_install_plan(root)
                if not check_only:
                    logger = EventLogger(root, _transaction_id(), progress=True, presentation=presentation)
                    try:
                        logger.emit("installer", "start")
                    except OSError:
                        fail("INSTALL_LOG_UNAVAILABLE", component="installer.log", phase="start",
                             detail="The private installation log is unavailable. Check its permissions, then retry.")
                if updating and not check_only:
                    _retire_old_update(root, test_mode=_test_mode())
                result = _install_with_prerequisites(source_value, root, check_only=check_only, repair_skills=repair_skills,
                    expected_manifest_sha256=expected_manifest_sha256, manifest_snapshot=manifest_snapshot,
                    replace_host=replace_host, audio_locale=audio_locale or (selected_locale if not updating else None), providers=providers, logger=logger)
                outcome = (result[1] == 0 and result[0].get("status") in {"INSTALLED", "NOOP"}
                           and result[0].get("setup_complete") is not False)
                if logger is not None and outcome and updating:
                    logger.update_result(release=result[0].get("release_id"), report=result[0])
                return result
            except InstallerError as exc:
                error_code = exc.code
                if presentation is not None and exc.code == "CODEX_PLAN_UNSUPPORTED":
                    presentation.failure_message = exc.detail
                if logger is not None and updating:
                    logger.finish_failure(exc)
                    if logger.completed:
                        return {"status": "INSTALLED", "release_id": logger.release, "post_update_warning": exc.code}, 0
                if logger is not None:
                    try:
                        logger.emit("installer", "failed", error_code=exc.code, error_component=exc.component)
                    except OSError:
                        pass
                if presentation is not None and not updating and exc.code in {"CODEX_REQUIRED", "download_failed"}:
                    presentation.event("retryable", error_code=exc.code)
                    continue
                raise
            except Exception:
                error_code = "transaction_failed"
                if logger is not None and updating:
                    logger.finish_failure(InstallerError(error_code))
                    if logger.completed:
                        return {"status": "INSTALLED", "release_id": logger.release, "post_update_warning": error_code}, 0
                if logger is not None:
                    try:
                        logger.emit("installer", "failed", error_code="transaction_failed", error_component="installer")
                    except OSError:
                        pass
                raise
    finally:
        if presentation is not None:
            presentation.close(outcome, error_code)


def _install_with_prerequisites(source_value: str, root: Path, *, check_only: bool, repair_skills: bool,
                                expected_manifest_sha256: str | None, manifest_snapshot: Path | None,
                                replace_host: bool, audio_locale: str | None, providers: list[str] | None,
                                logger: EventLogger | None) -> tuple[dict[str, Any], int]:
    if providers is not None and (not providers or len(set(providers)) != len(providers)
                                  or any(p not in {"codex", "claude"} for p in providers)):
        fail("USAGE", component="providers", phase="parse")
    if not check_only:
        if logger is not None: logger.emit("prerequisites", "checking", requirement="codex")
        if not _codex_installed():
            fail("CODEX_REQUIRED", component="codex", phase="prerequisites",
                 detail="Codex is required. Install Codex, then try again.")
    result, code = _install_or_update(source_value, root, check_only=check_only, repair_skills=repair_skills,
        expected_manifest_sha256=expected_manifest_sha256, manifest_snapshot=manifest_snapshot,
        replace_host=replace_host, audio_locale=audio_locale, providers=providers, logger=logger)
    if code == 0 and result.get("status") in {"INSTALLED", "NOOP"}:
        _finish_install(root, result, providers=providers, audio_locale=audio_locale, logger=logger)
    return result, code


def _finish_install(root, result, *, providers=None, audio_locale=None, logger=None):
    # These operations are idempotent and belong to finalization, including a
    # cold doctor resume after the product journal has already been retired.
    from .update_recovery import load, save, prune
    from .update_doctor import finalize_state, validate_finalization
    from .app_host import installed_pair, lifetime_module
    initial = load(root)
    finalizing = initial.get("obligation") == "finalize"
    setup = None
    if finalizing:
        pair = installed_pair(root)
        setup = validate_finalization(initial, pair, result=result)
    if setup is not None:
        providers = providers or setup["providers"]
        audio_locale = audio_locale or setup["audio_locale"]
    if "routing" not in result:
        result["routing"] = routing_summary(_routing_after_install(root, (root/"config/native-app.json").exists()))
    if "mail_classifier" not in result:
        from .mail_model import ensure
        result["mail_classifier"] = ensure(root, enabled=not _test_mode())
    # Resolve the model connector before allowing a new Zero to start.
    gateway = _prepare_model_gateway(root)
    if gateway is not None:
        result["model_gateway"] = gateway
    presentation = getattr(logger, "presentation", None)
    def notify(message):
        print(message, file=sys.stderr, flush=True)
        if presentation is not None:
            presentation.event("codex-project-action", reason=message)

    if providers is not None:
        result["project"] = _prepare_providers(root, providers, audio_locale,
            refresh_ready=finalizing or result["status"] == "INSTALLED", gateway=gateway, progress=notify if presentation is not None else None)
    else:
        result["project"] = _prepare_codex(root, audio_locale, gateway=gateway, progress=notify if presentation is not None else None)
    if result["project"].get("message"):
        notify(result["project"]["message"])
    result["restart_required"] = _codex_restart_required(result)
    if logger is not None: logger.emit("project", "prepared", status=result["project"].get("status"))
    event = "complete"
    if finalizing:
        with TransactionLock(root.parent, timeout=600):
            from .update_checks import verify as verify_services
            state = load(root)
            if (installed_pair(root) != pair or state.get("a") != initial.get("a")
                    or state.get("obligation") != "finalize" or state.get("first_setup") != setup):
                fail('HOST_PRODUCT_MISMATCH', component='finalization', phase='pair')
            verify_services(root, state.get('a') or pair['transaction_id'])
            state = load(root)
            finalize_state(root, state, result["project"], test_mode=_test_mode(),
                           picker=result.get("model_gateway", {}).get("picker"))
            if state.get("pending_dependency"):
                event = state["phase"]
                result.update(setup_complete=False, outcome=state["outcome"], next_action=state["next_action"],
                              pending_dependency=state["pending_dependency"])
            save(root, state)
            prune(root)
            if state['outcome'] == 'success':
                from .abandoned_runs import clean_handoffs
                result['removed_handoffs'] = clean_handoffs(root)
            marker = root/"state/installer/maintenance.json"
            if marker.exists():
                owner = lifetime_module()._private_json(marker)
                if owner.get("owner") == lifetime_module().process_identity(os.getpid()):
                    marker.unlink()
    if logger is not None:
        logger.emit("installer", event, status=result["status"])
    return result


def _prepare_model_gateway(root):
    # Test installs never call the setup that can change the production launchd job.
    if _test_mode():
        return None
    command = [str(root / "app/venv/bin/python"), "-B", "-X", "pycache_prefix=/dev/null", "-I", "-c",
               "import json,sys;from pathlib import Path;from zerospace_models.setup import automatic_setup;"
               "print(json.dumps(automatic_setup(Path(sys.argv[1]))))", str(root)]
    try:
        prepared = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=150, check=False)
        if prepared.returncode == 0:
            data = json.loads(prepared.stdout)
            if isinstance(data, dict):
                return data
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return {"status": "pending", "restart_required": None}


def _prepare_providers(root: Path, providers: list[str] | None = None, audio_locale: str | None = None,
                       *, refresh_ready: bool = False, gateway=None, progress=None) -> dict[str, Any]:
    """Resume selected hosts after the base transaction, without reinstalling it."""
    path = root / "config/providers.json"
    try:
        if path.exists():
            selection = _read_json_object(path)
            saved = selection.get("providers")
            if (selection.get("schema_version") != 1 or not isinstance(saved, list) or not saved
                    or any(not isinstance(p, str) or p not in {"codex", "claude"} for p in saved)
                    or len(set(saved)) != len(saved)):
                raise ValueError
        else:
            from . import workspace_project
            route_path = root / "config/zero.toml"
            try:
                route_config = tomllib.loads(route_path.read_text())
            except FileNotFoundError:
                route_config = {}
            route = route_config.get("routing")
            if route is not None and (not isinstance(route, dict) or set(route) != {"host"} or route["host"] not in {"codex", "claude"}):
                raise ValueError
            existing = ((workspace_project._state(root) / "project.json").exists()
                        or (root / "state/claude-host/host.json").exists() or "routing" in route_config)
            selection = {"schema_version": 1, "providers": providers, "initial_route": not existing, "hosts": {}}
        if providers is not None and providers != ["codex"]:
            raise ValueError
        chosen = selection["providers"] = ["codex"]
        # A route chosen after setup began belongs to the user. A retry cannot replace it.
        if (root / "state/host-route-history.jsonl").exists():
            selection["initial_route"] = False
        atomic_write_json(path, selection)
        shared = _prepare_project(root, audio_locale, codex=False)
        previous = selection.get("hosts", {})
        if not isinstance(previous, dict):
            raise ValueError
        hosts = {p: previous[p] for p in chosen if isinstance(previous.get(p), dict) and previous[p].get("status") == "READY"}
        if refresh_ready:
            hosts.pop("codex", None)
        for host in chosen:
            if host in hosts:
                continue
            if shared.get("status") != "READY":
                hosts[host] = {"status": "PENDING", "reason": shared.get("reason", "workspace_not_ready")}
            else:
                hosts[host] = (_prepare_codex(root, audio_locale, gateway=gateway, progress=progress)
                               if gateway is not None or progress is not None else _prepare_codex(root, audio_locale))
        selection["hosts"] = hosts
        atomic_write_json(path, selection)
        details = {**shared, **hosts.get("codex", {})}
        if "instructions" in shared:
            details["instructions"] = shared["instructions"]
        ready = [p for p in chosen if hosts.get(p, {}).get("status") == "READY"]
        if selection.get("initial_route") and ready:
            outcome = channel_admin.installed_imessage_control(root, "doctor-route", overrides={"to": ready[0], "initial": True}, timeout=120)
            if outcome.get("status") in {"SWITCHED", "UNCHANGED", "PRESERVED"}:
                selection["initial_route"] = False
                atomic_write_json(path, selection)
            else:
                return {**details, "status": "PENDING", "reason": outcome.get("reason", "route_not_ready"), "providers": chosen, "hosts": hosts}
        return {**details, "status": "READY" if len(ready) == len(chosen) else "PENDING", "providers": chosen, "hosts": hosts}
    except (OSError, ValueError, TypeError):
        return {"status": "PENDING", "reason": "provider_preparation_failed"}


def _channel_callbacks(root: Path, test_mode: bool) -> dict[str, Any]:
    return {"test_mode": test_mode,
        "running_labels": lambda: list(_channel_jobs(root, test_mode=test_mode)),
        "running_jobs": lambda timeout: _channel_jobs(root, test_mode=test_mode, timeout=timeout),
        "jobs_present": lambda timeout=20.0: list(_channel_jobs(root, test_mode=test_mode, timeout=timeout, present=True)),
        "start_label": lambda label, timeout=20.0: _channel_service(root, label, start=True, test_mode=test_mode, timeout=timeout),
        "stop_label": lambda label, timeout=20.0: _channel_service(root, label, start=False, test_mode=test_mode, timeout=timeout)}


_AUTOMATION_ONLY = ("id", "title", "task", "task_file", "at", "in_after", "cron", "every_minutes", "time", "days", "timezone", "skill", "file")


def _automation_arguments(parser) -> None:
    """Management of scheduled messages (zerospace-messaging send|status --automation ...). Never sends a message."""
    parser.add_argument("--id")
    parser.add_argument("--title")
    parser.add_argument("--task")
    parser.add_argument("--task-file")
    parser.add_argument("--at")
    parser.add_argument("--in", dest="in_after")
    parser.add_argument("--cron")
    parser.add_argument("--every-minutes", type=int)
    parser.add_argument("--time")
    parser.add_argument("--days")
    parser.add_argument("--timezone")
    parser.add_argument("--skill", action="append")
    parser.add_argument("--file", action="append")
    parser.add_argument("--clear-skills", action="store_true")
    parser.add_argument("--clear-files", action="store_true")


_CONTINUATION_FIELDS = ("model", "thinking", "conversation_subject", "return_message", "return_model", "return_thinking")


def _check_messaging_arguments(args) -> None:
    """What argparse's required flags used to enforce for the ordinary circuit, now conditional on --automation (the ordinary behavior is unchanged)."""
    parser, automation = args._messaging_parser, getattr(args, "automation", None)
    given = lambda *names: [n for n in names if getattr(args, n, None) not in (None, False, [])]
    if getattr(args, "host_id", None) not in {None, "local"}:
        parser.error("This CLI supports the local Codex host only.")
    if args.messaging_component == "read":
        if args.parent and args.cursor or args.turn and args.cursor:
            parser.error("Choose one turn or one page.")
        if args.cursor and not args.to.startswith(("codex:", "workspace:codex:", "chatgpt:")):
            parser.error("This destination does not support a page cursor.")
        if args.to.startswith("chatgpt:") and (args.turn or args.parent):
            parser.error("Use a ChatGPT page cursor.")
        return
    if args.messaging_component == "conversations":
        if args.host == "claude" and (args.cursor or args.archived):
            parser.error("Claude workspace sessions use the native session list.")
        return
    if args.messaging_component == "status":
        if args.dot:
            if given("reference", "automation", "id"):
                parser.error("--dot cannot be combined with receipt or automation options")
            return
        if automation is None and args.reference is None:
            parser.error("the following arguments are required: --reference")
        if automation is not None and args.reference is not None:
            parser.error("argument --automation: not allowed with argument --reference")
        if automation is None and args.id is not None:
            parser.error("argument --id: requires --automation")
        return
    ordinary = ("kind", "subject", "message", "message_file", "forward_file", "attachment", "in_reply_to", "intent", "reference")
    if given("after_turn", *_CONTINUATION_FIELDS):
        if not (_internal_send(args) and (args.model or args.thinking) and not given(
                "confirm", "notify", "assignment", "allow_notify_return", "in_reply_to", "skill")):
            parser.error("Use --model or --thinking with a plain Codex message")
        if args.after_turn and not args.model:
            parser.error("--after-turn requires --model")
        if given("return_message", "return_model", "return_thinking") and not args.after_turn:
            parser.error("Automatic return requires --after-turn in the same conversation")
        if args.return_model is not None and not args.return_message:
            parser.error("--return-model requires --return-message")
        if args.return_thinking is not None and not args.return_model:
            parser.error("--return-thinking requires --return-model")
    if given("notify", "assignment", "allow_notify_return") and (not _internal_send(args) or args.confirm is not None):
        parser.error("--notify and --assignment require an internal send")
    if getattr(args, "confirm", None) is not None:
        if automation is not None or given("to", *ordinary):
            parser.error("argument --confirm: not allowed with other send options")
        return
    if _internal_send(args):
        if ((args.skill or args.allow_notify_return) and not args.assignment
                or args.assignment and args.notify is not None):
            parser.error("Use --assignment with optional --skill, or --notify for a return")
        if args.message is None and args.message_file is None:
            parser.error("the following arguments are required: one of --message --message-file")
        return
    if automation is not None:
        if given(*ordinary):
            parser.error("argument --automation: not allowed with " + ", ".join("--" + n.replace("_", "-") for n in given(*ordinary)))
        return
    if given(*_AUTOMATION_ONLY, "clear_skills", "clear_files"):
        parser.error("automation options require --automation")
    missing = [f"--{n}" for n in ("to", "intent", "reference") if getattr(args, n) is None]
    if args.forward_file is not None:
        clash = given("kind", "subject", "attachment")
        if clash:
            parser.error("argument --forward-file: not allowed with " + ", ".join("--" + n for n in clash))
    else:
        missing += [f"--{n}" for n in ("kind", "subject") if getattr(args, n) is None]
        if args.message is None and args.message_file is None:
            missing.append("one of --message --message-file")
    if missing:
        parser.error("the following arguments are required: " + ", ".join(missing))


def _internal_send(args) -> bool:
    """The short send form uses attested internal messaging."""
    return (args.messaging_component == "send" and getattr(args, "automation", None) is None and args.to is not None
            and all(getattr(args, n, None) is None for n in ("intent", "kind", "subject", "forward_file")))


def _pending_message(root, sender, reference):
    try:
        from .pending import lookup
    except ModuleNotFoundError as exc:
        if exc.name != __package__ + ".pending":
            raise
        from zerospace_messaging.pending import lookup
    return lookup(root, sender, reference)


def _pending_status(root, sender, reference, data):
    if data.get("ok") and (data.get("found") is False or data.get("state") == "uncertain"):
        queued = _pending_message(root, sender, reference)
        if queued:
            if data.get("found") is False:
                return {**queued, "admission_absent": True}
            if queued.get("recovery_attention_required"):
                return {**data, **{key: queued[key] for key in ("recovery_attention_required", "automatic_retry", "next")}}
    return data


def _internal_command(args, root: Path, sender: str, emit) -> int:
    """Internal channel: send (request, then --confirm), status of an IN- reference and read. Identity is attested natively, never declared."""
    def receipt(operation, fields):
        reference = fields["reference"]
        try:
            return channel_admin.installed_imessage_control(root, operation,
                overrides=fields, timeout=None)
        except InstallerError as exc:
            cause = (exc.diagnostic or {}).get("cause")
            if cause not in {"child_exit", "invalid_json", "invalid_response", "output_limit", "process_unavailable"}:
                raise
            return {"ok": False, "reference": reference, "error_code": "receipt_worker_unavailable",
                    "next": "Delivery unconfirmed. Check the same reference."}

    if args.messaging_component == "conversations":
        data = channel_admin.installed_imessage_control(root, "internal-conversations", timeout=None, overrides={
            "host": args.host, "cursor": args.cursor, "limit": args.limit, "archived": args.archived})
    elif args.messaging_component == "read":
        data = channel_admin.installed_imessage_control(root, "internal-read", timeout=None, overrides={"to": args.to, "turn": args.turn, "parent": args.parent, **({"cursor": args.cursor} if args.cursor else {})})
    elif args.messaging_component == "status":
        data = receipt("internal-status", {"reference": args.reference})
    elif getattr(args, "confirm", None) is not None:
        data = receipt("internal-confirm", {"reference": args.confirm})
        if data.get("to") == "dot" and data.get("state") in {"ready", "received", "uncertain", "sending"}:
            data = channel_admin.installed_imessage_control(root, "dot-deliver", timeout=160,
                                                          overrides={"reference": args.confirm})
    else:
        reference = args.reference or ("IN-" + uuid4().hex[:12])
        if not reference.lstrip().startswith(("IN-", "[IN-")):
            reference = "IN-" + reference
        data = receipt("internal-send", {
            "sender": sender, "to": args.to, "reference": reference, "attachments": args.attachment,
            **({"continuation": {key: getattr(args, key) for key in (*_CONTINUATION_FIELDS, "after_turn")
                                  if getattr(args, key) is not None and getattr(args, key) is not False}}
               if args.model is not None or args.thinking is not None else {}),
            **({"message_file": str(args.message_file)} if args.message_file is not None else {"message": args.message}),
            **({"notify": args.notify == "true"} if args.notify else {}),
            **({"allow_notify_return": True} if args.allow_notify_return else {}),
            **({"in_reply_to": args.in_reply_to} if args.in_reply_to else {}),
            **({"assignment_skills": args.skill or []} if args.assignment else {})})
    return emit(bool(data.get("ok")), data)


def _automation_command(args, root: Path, sender: str, emit) -> int:
    """Scheduled messages: the same installed circuit, no channel needed and no message sent. Identity comes from the execution context."""
    opt = lambda name: getattr(args, name, None)           # a query (status --automation) only carries --id
    if opt("skill") and opt("clear_skills") or opt("file") and opt("clear_files"):
        return emit(False, {}, "automation_list_exclusive")
    if opt("task") is not None and opt("task_file") is not None:
        return emit(False, {}, "automation_task_exclusive")
    try:
        task = opt("task")
        if task is None and opt("task_file"):
            task = Path(opt("task_file")).read_text(encoding="utf-8", newline="")
    except (OSError, UnicodeError, ValueError):
        return emit(False, {}, "automation_task_file_unreadable")
    fields = {"title": opt("title"), "task": task, "to": opt("to"), "at": opt("at"), "in": opt("in_after"), "every_minutes": opt("every_minutes"),
              "time": opt("time"), "timezone": opt("timezone"), "days": opt("days").split(",") if opt("days") else None,
              "skills": [] if opt("clear_skills") else opt("skill"), "files": [] if opt("clear_files") else opt("file")}
    if opt("cron") is not None:
        fields["cron"] = opt("cron")
    data = channel_admin.installed_imessage_control(root, "automation-read" if args.messaging_component == "status" else "automation-write",
                                                    overrides={"sender": sender, "action": args.automation, "id": opt("id"), "fields": fields})
    return emit(bool(data.get("ok")), data)


def _prepare_codex(root: Path, audio_locale: str | None = None, *, gateway=None, progress=None) -> dict[str, Any]:
    """Codex host: the project first (it records Zero's Codex destination), then the relay that delivers to it.

    Install, update and add-host all pass here, so an update re-verifies the relay and
    keeps its executor and registration. A relay waiting for a manual Codex restart
    leaves the host pending; repeating the command completes it.
    """
    from . import codex_relay
    options = {key: value for key, value in {"gateway": gateway, "progress": progress}.items() if value is not None}
    data = _prepare_project(root, audio_locale, **options)
    if data.get("status") != "READY":
        return data
    relay = codex_relay.prepare(root)
    if relay.get("status") != "READY":
        data = {**data, "status": "PENDING", "reason": relay.get("reason")}
    return {**data, "relay": relay}


def _add_host(host: str, root: Path, emit) -> int:
    from . import workspace_project
    if host != "codex":
        return emit(False, {"status": "PENDING", "reason": "CLAUDE_HOST_NOT_OFFERED"})
    project = workspace_project._state(root) / "project.json"
    try:
        record = _read_json_object(project) if project.is_file() else {}
        needs_gateway = workspace_project.needs_gateway_for_preparation(record)
    except (OSError, ValueError):
        needs_gateway = False
    gateway = _prepare_model_gateway(root) if needs_gateway else None
    data = _prepare_codex(root, gateway=gateway) if gateway is not None else _prepare_codex(root)
    return emit(data.get("status") == "READY", data)


def _doctor_command(args, root: Path) -> int:
    """zerospace doctor status|route|repair|add-host: the hosts that can hold Zero, and the route between them."""
    operation = args.doctor_operation
    command = "doctor " + operation

    def emit(ok: bool, data: dict, code: str | None = None) -> int:
        payload = {"schema_version": 1, "command": command, "ok": ok, "status": "ok" if ok else "error", "data": data,
                   "warnings": [], "errors": [] if ok else [{"code": code or data.get("reason") or "doctor_failed",
                                                              "component": "doctor", "phase": operation}]}
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        return 0 if ok else 34
    if operation == "panel":
        from .panel import doctor
        data = doctor(root, args.panel_action)
        return emit(data["state"] in {"running", "closed"}, data, "PANEL_UNVERIFIED")
    if operation == "memory":
        from .embedding_model import ensure
        return emit(True, ensure(root, root, check_only=not args.repair, test_mode=_test_mode()))
    if operation == "models":
        command = [str(root/"app/venv/bin/python"), "-B", "-X", "pycache_prefix=/dev/null", "-I", "-m", "zerospace_models.setup", "status", "--root", str(root)]
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
        if result.returncode:
            fail("preflight_failed", component="model-gateway", phase="verify")
        data = json.loads(result.stdout).get("data", {})
        if args.e2e:
            data.setdefault("picker", {})["e2e"] = {"status": "e2e_requires_desktop", "next_action": "Use the running Codex Desktop create/read/archive tools to verify a reply from the selected model; do not spawn an app-server."}
        return emit(True, data)
    if operation == "update":
        from .update_doctor import execute, status as update_status
        action_name = getattr(args, "update_action", None)
        if ((action_name and (args.apply or args.check))
                or (action_name == "services" and not args.service_action)
                or (action_name != "services" and (args.service_action or args.service))
                or (args.operation_id and (action_name != "services" or args.service_action == "verify"))):
            fail("USAGE", component="doctor", phase="parse")
        if action_name and action_name != "apply":
            if args.apply or args.check or args.source or args.expected_manifest_sha256 or args.delay_seconds:
                fail("USAGE", component="doctor", phase="parse")
            data = execute(root, action_name, service_action=getattr(args, "service_action", None),
                           service=getattr(args, "service", None), operation_id=getattr(args, "operation_id", None))
            return emit(True, data)
        if args.apply or action_name == "apply":
            from .updater import start
            data = start(root, args.source, args.expected_manifest_sha256, test_mode=_test_mode(), delay_seconds=args.delay_seconds)
        elif args.source is not None or args.expected_manifest_sha256 is not None or args.delay_seconds:
            fail("USAGE", component="doctor", phase="parse")
        elif args.check:
            from .update_check import inspect_source
            data = inspect_source(root)
        else:
            data = update_status(root)
        ok = data.get("status") not in {"CHECK_CONFLICT", "CHECK_UNAVAILABLE", "CHECK_UNSUPPORTED"}
        if not args.json and "message" in data:
            print(data["message"], data.get("attempt", ""))
            return 0 if ok else 5
        if args.json:
            return emit(ok, data, data.get("status"))
        for field, value in data.items():
            if value is not None:
                print(f"{field}: {value}")
        return 0
    if not getattr(args, "json", False):
        return emit(False, {}, "USAGE")
    if operation == "add-host":
        return _add_host(args.host, root, emit)
    overrides = ({"to": args.to} if operation == "route"
                 else {"probe": True} if operation == "status" and getattr(args, "probe", False) else None)
    data = channel_admin.installed_imessage_control(root, "doctor-" + operation, overrides=overrides, timeout=120)
    if operation == "repair":
        failed = _repair_requested_channels(root, data)
        return emit(not failed, data, failed)
    return emit(data.get("status") != "REFUSED", data)


def _repair_requested_channels(root: Path, data: dict) -> str | None:
    """Enable an iMessage channel that was requested but is stopped, then name the first component left unverified.

    A channel disabled on purpose is respected. WhatsApp pairing needs the user, so repair does not touch it.
    """
    callbacks = _channel_callbacks(root, _test_mode())
    try:
        state, _ = channel_admin.imessage_command(root, "status", **callbacks)
        if state["enabled"] and not state.get("explicit_disabled") and not state["service_running"]:
            try:
                state, _ = channel_admin.imessage_command(root, "enable", **callbacks)
            except InstallerError as exc:
                data["imessage"] = {"status": "enable_failed", "reason": exc.code}
                return exc.code
        data["imessage"] = {"status": state["status"], "service_running": state["service_running"]}
        if state["enabled"] and not state["service_running"]:
            return "imessage_not_running"
    except InstallerError as exc:
        data["imessage"] = {"status": "unverified", "reason": exc.code}  # nothing was requested that this read could contradict
    if data.get("status") == "REFUSED":
        return data.get("reason")
    if data.get("codex", {}).get("ready") is False:
        return data["codex"].get("reason") or "codex_not_ready"
    reader = data.get("reader", {})
    recovery = reader.get("recovery", {})
    if recovery.get("status") in {"rejected", "unconfirmed"}:
        return recovery.get("reason") or "reader_recovery_unconfirmed"
    if reader.get("status") in {"blocked", "waiting", "busy", "unavailable"}:
        return (reader.get("diagnostic", {}).get("reason") or reader.get("error")
                or "reader_" + reader["status"])
    return None


def _dot_link(root: Path, *, pair=None, archive=None, reference_only=None, read_notifications=None, clear=False) -> int:
    result = channel_admin.installed_imessage_control(root, "dot-link", overrides={
        "sender": pair[0] if pair else None, "relay": pair[1] if pair else None, "archive": archive == "true" if archive is not None else None, "clear": clear,
        "actor": os.environ.get("CODEX_THREAD_ID"),
        **({"reference_only": reference_only == "true"} if reference_only is not None else {}),
        **({"read_notifications": read_notifications == "true"} if read_notifications is not None else {})})
    ok = result.pop("ok")
    print(json.dumps({"ok": ok, "data": result}))
    return 0 if ok else 34


def _dot_envelope_digest(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise argparse.ArgumentTypeError("expected a lowercase SHA-256 digest")
    return value


def _dot_receipt_match(args, root: Path) -> int:
    match = False
    digest = args.envelope_sha256
    try:
        if args.envelope_stdin:
            limit = 1024 * 1024
            data = sys.stdin.buffer.read(limit + 1)
            if len(data) <= limit and (text := data.decode("utf-8").strip()):
                digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if digest is not None:
            # Isolated worker may wait up to 12 seconds only for an exact pending receipt.
            result = channel_admin.installed_imessage_control(root, "dot-receipt-match", timeout=25, overrides={
                "reference": args.reference, "from_thread": args.from_thread, "to": args.to,
                "dot_thread": args.dot_thread, "relay_thread": args.relay_thread, "relay_host": args.relay_host,
                "generation": args.generation, "welcome": args.welcome, "envelope_sha256": digest,
            })
            if isinstance(result, dict) and result.get("reason") == "ref_brackets_required":
                print(json.dumps({"match": False, "reason": result["reason"], "message": result["message"]}))
                return 3
            if isinstance(result, dict) and result.get("match") is False and result.get("state") == "pending":
                print('{"match":false,"state":"pending"}')
                return 0
            match = isinstance(result, dict) and result.get("match") is True
    except (InstallerError, OSError, UnicodeError):
        pass  # Denials, missing evidence and unavailable readers have the same public result.
    print(json.dumps({"match": match}, separators=(",", ":")))
    return 0


def _messaging_circuit(args, root: Path) -> int:
    """zerospace-messaging send|status: the common message circuit. The sender is the real execution context, never the message."""
    command = "messaging " + args.messaging_component
    sender = os.environ.get("CODEX_THREAD_ID", "")
    def emit(ok: bool, data: dict, code: str | None = None) -> int:
        payload = {"schema_version": 1, "command": command, "ok": ok, "status": "ok" if ok else "error", "data": data, "warnings": [],
                   "errors": [] if ok else [{"code": code or data.get("error_code") or data.get("state") or "send_failed", "component": "messaging", "phase": args.messaging_component}]}
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        return 0 if ok else 34
    if not getattr(args, "json", False):
        return emit(False, {}, "USAGE")
    if getattr(args, "dot", False):
        return _dot_link(root)
    if (args.messaging_component in {"read", "conversations"} or getattr(args, "confirm", None) is not None or _internal_send(args)
            or (args.messaging_component == "status" and getattr(args, "automation", None) is None
                and isinstance(args.reference, str) and args.reference.lstrip().startswith(("IN-", "[IN-")))):
        return _internal_command(args, root, sender, emit)       # the sender is only a hint here: the proof is native
    if not sender:
        return emit(False, {}, "sender_unknown")
    if getattr(args, "automation", None):
        return _automation_command(args, root, sender, emit)
    if args.messaging_component == "status":
        data = channel_admin.installed_imessage_control(root, "message-status", overrides={"sender": sender, "reference": args.reference})
        data = _pending_status(root, sender, args.reference, data)
        return emit(bool(data.get("ok")), data)
    literal = None
    try:
        if args.forward_file is not None:
            if not Path(args.forward_file).is_absolute():
                return emit(False, {}, "message_file_unreadable")
            literal, message = Path(args.forward_file).read_bytes().decode("utf-8"), ""      # decoded, never newline-translated or trimmed
        else:
            message = args.message if args.message is not None else Path(args.message_file).read_text(encoding="utf-8")
    except (OSError, UnicodeError, ValueError):
        return emit(False, {}, "message_file_unreadable")
    fields = {"sender": sender, "to": args.to, "intent": args.intent, "reference": args.reference, "kind": args.kind, "subject": args.subject,
              "message": message, "attachments": args.attachment, "in_reply_to": args.in_reply_to, "literal": literal}
    from .app_host import lifetime_module
    retry = getattr(lifetime_module().current(), "messaging_retry", False)
    if retry:
        previous = channel_admin.installed_imessage_control(root, "message-status", overrides={"sender": sender, "reference": args.reference})
        if not previous.get("ok") or type(previous.get("found")) is not bool:
            return emit(False, previous, "message_status_unavailable")
        # Check the fingerprint through the existing idempotent register even
        # when found: it never dispatches an admitted or uncertain reference.
    data = channel_admin.installed_imessage_control(root, "message-send", overrides=fields, timeout=None)
    if data.get("needs_publication"):  # Zero publishing to the active channel: the existing explicit channel send does it, once
        uncertain, result = False, {}
        try:
            result, _ = channel_admin.explicit_command(root, "send", channel=data["channel"], request_id=data["opaque"],
                                                       thread_id=sender, text=data["text"], attachments=data["files"],
                                                       **_channel_callbacks(root, _test_mode()),
                                                       **({"expected_binding": data["expected_binding"], "expected_files": data["expected_files"]}
                                                          if data.get("expected_binding") is not None else {}))
        except Exception:
            uncertain = True
        outcome = result.get("error_code") or result.get("status") or ("unknown" if uncertain else "rejected")
        uncertain = uncertain or outcome == "publication_unconfirmed"
        finish = {"sender": sender, "reference": args.reference, "outcome": str(outcome), "uncertain": uncertain}
        if outcome == "thread_unavailable":
            finish.update(error_phase=result.get("error_phase"), error_type=result.get("error_type"))
        data = channel_admin.installed_imessage_control(root, "message-finish", overrides=finish)
    return emit(bool(data.get("ok")) and not (retry and data.get("state") in {"uncertain", "rejected"}), data)


def _prepare_project(root: Path, audio_locale: str | None = None, *, codex: bool = True, gateway=None, progress=None) -> dict[str, Any]:
    from . import workspace_project
    try:
        folder = workspace_project.target(_test_mode())
    except workspace_project.Pending as exc:
        return {"status": "PENDING", "reason": exc.reason}
    if folder is None:
        return {"status": "NOT_REQUESTED"}
    try:
        options = {"repair_workspace": True}
        if not codex:
            options["codex"] = False
        options.update({key: value for key, value in {"gateway": gateway, "progress": progress}.items() if value is not None})
        return workspace_project.prepare(root, folder, root / "app/workspace", test=_test_mode(), locale=audio_locale, **options)
    except Exception as exc:  # the application is already installed; never turn a project problem into an install failure
        return {"status": "PENDING", "reason": "project_preparation_failed", "error": type(exc).__name__}


def _codex_restart_required(result: dict) -> bool | None:
    project = result["project"]
    gateway = result.get("model_gateway", {"restart_required": False})
    if (gateway.get("restart_required") is True or project.get("instructions", {}).get("restart") == "manual"
            or project.get("relay", {}).get("reason") == "codex_restart_required"):
        return True
    if gateway.get("restart_required") is False and (project.get("relay", {}).get("status") == "READY"
            or ("providers" in project and "codex" not in project["providers"])):
        return False
    return None


def _install_or_update(source_value: str, root: Path, *, check_only: bool = False, repair_skills: bool = False,
                       expected_manifest_sha256: str | None = None, manifest_snapshot: Path | None = None,
                       replace_host: bool = False, audio_locale: str | None = None, providers=None,
                       logger: EventLogger | None = None) -> tuple[dict[str, Any], int]:
    if check_only and repair_skills:
        fail("USAGE", component="skill", phase="parse")
    if check_only:
        from .app_host import inspect_local
        return inspect_local(root, source=_safe_release_source(source_value), check=True,
            expected_manifest_sha256=expected_manifest_sha256, manifest_snapshot=manifest_snapshot)
    test_mode = _test_mode()
    from .app_host import (authenticated_manifest, require_external_executor,
                          prepare_native_app, validate_prepared_receipt, validate_native_receipt, materialize_native_app, lifetime_module, native_bundle,
                          require_confirmed_install_output, recognize_reinstallation)
    source = _safe_release_source(source_value)
    if expected_manifest_sha256 is None:
        receipt_path = root / "config/native-app.json"
        if receipt_path.exists():
            from .app_host import lifetime_module
            authorized = lifetime_module()._private_json(receipt_path)
            if authorized.get("source_directory") == str(source):
                expected_manifest_sha256 = authorized.get("expected_manifest_sha256")
    manifest, manifest_bytes = authenticated_manifest(source, expected_manifest_sha256, manifest_snapshot)
    if logger is not None:
        logger.release = manifest.release_id
    _ensure_manifest_eligibility(manifest, test_mode=test_mode)
    native_flow = any(a.id == "native-host-source" for a in manifest.assets) or (root / "config/native-app.json").exists()
    if native_flow:
        require_external_executor(root)
        require_confirmed_install_output(root)
        manifest.asset("native-host-source")
        if not (root / "config/native-app.json").exists() or not native_bundle(root).exists():
            prepare_native_app(source, manifest, manifest_bytes, root, expected_manifest_sha256, test_mode=test_mode)
    parent = root.parent
    from .update_maintenance import Maintenance
    updating = (root/'config/installed-release.json').exists()
    maintenance = Maintenance(root, logger.attempt if logger else _transaction_id())
    with maintenance if updating else nullcontext(maintenance), TransactionLock(parent, timeout=600 if updating else 0,
            on_wait=maintenance.waiting if updating else None):
        if updating:
            maintenance.acquired()
            from .abandoned_runs import record_handoff
            record_handoff(root, manifest_snapshot)
            from .update_recovery import load as load_update, save as save_update
            update_state = load_update(root)
            update_state['request'] = {'attempt': maintenance.attempt, 'source': str(source),
                                       'pin': hashlib.sha256(manifest_bytes).hexdigest()}
            save_update(root, update_state)
        if native_flow and (root / "config/installed-release.json").exists():
            _recover_native_runs(root, test_mode=test_mode)
        channel_admin.assert_pairing_idle_for_transaction(root)
        if skills.repair_journal(root).exists():
            skills.recover_repair(root, read_metadata(root))
        recover_pending(
            root,
            list_running=lambda: _list_running_labels(test_mode=test_mode, root=root if native_flow else None),
            list_present=(lambda timeout: _list_jobs_present(root, test_mode=test_mode, timeout=timeout)) if native_flow else None,
            stop_label=lambda label, timeout=20.0: _stop_label(label, test_mode=test_mode, root=root if native_flow else None, timeout=timeout),
            start_label=lambda label: _start_label(label, test_mode=test_mode),
            activation_preflight=lambda: None if native_flow else _phase_preflight(root, "restored", test_mode=test_mode),
            restored_preflight=lambda: None if native_flow else _phase_preflight(root, "restored", test_mode=test_mode),
        )
        first_native = False
        reinstallation = recognize_reinstallation(root, manifest, expected_manifest_sha256, test_mode=test_mode) if native_flow else []
        if native_flow:
            metadata_path = root / "config/installed-release.json"
            raw_receipt = lifetime_module()._private_json(root / "config/native-app.json")
            if raw_receipt.get("status") == "installed":
                validate_native_receipt(root, full=True)
                current = read_metadata(root)["release_id"]
            elif not metadata_path.exists() and not metadata_path.is_symlink():
                validate_prepared_receipt(root, expected_manifest_sha256=expected_manifest_sha256)
                if any((root / name).exists() or (root / name).is_symlink() for name in ("app", "bin", "toolchain")):
                    fail("HOST_PRODUCT_MISMATCH", component="root", phase="first-install")
                current = None; first_native = True
            else:
                validate_prepared_receipt(root)
                current = _legacy_or_first_install(root, manifest, test_mode=test_mode,
                    expected_manifest_sha256=expected_manifest_sha256)
        else:
            current = _legacy_or_first_install(root, manifest, test_mode=test_mode,
                expected_manifest_sha256=expected_manifest_sha256) if root.exists() else None
        if native_flow:
            from .update_recovery import load
            outstanding = load(root)
            if (outstanding.get('obligation', 'none') not in {'none', 'finalize'}
                    or (outstanding.get('obligation') == 'finalize' and outstanding.get('first_setup') is not None
                        and current and current != manifest.release_id)):
                fail('NATIVE_RECOVERY_REQUIRED', component='transaction', phase='admission')
        if current and current != manifest.release_id and not newer_release(manifest.release_id, current):
            fail("update_incompatible", component="compatibility", phase="update")
        if manifest.raw["compatibility"]["migration"] == "required-unsupported":
            fail("update_incompatible", component="migration", phase="update")
        if current == manifest.release_id:
            existing = read_metadata(root)
            if existing.get("manifest_sha256") == hashlib.sha256(manifest_bytes).hexdigest():
                if any(a.id == "memory-embedding-lock" for a in manifest.assets):
                    from .embedding_model import ensure
                    ensure(root, root, source=source, manifest=manifest, test_mode=test_mode)
                if native_flow:
                    channel_admin.repair_installed_imessage_defaults(root)
                from . import panel
                missing_panel = panel.receipt_hash(existing) and not panel.verify(
                    root, existing, allow_missing=True, allow_finder_metadata=True)
                if missing_panel or repair_skills:
                    with tempfile.TemporaryDirectory(prefix=".ZeroSpace.skill-verify.", dir=parent) as temporary:
                        work = Path(temporary)
                        asset = manifest.asset(manifest.raw["application"]["asset"])
                        verified = acquire_asset(asset, source=source, downloads=work / "downloads", test_mode=test_mode)
                        extract_tar(verified, work / "app.new", strip_components=1, max_entries=20_000, max_expanded=512 * 1024 * 1024)
                        if missing_panel:
                            panel.repair(root, work, existing)
                        if repair_skills:
                            result = skills.repair(work / "app.new" / "skills", root, existing)
                            if routing_integrity_check(root)['status'] != 'pass':
                                fail('preflight_failed', component='task-routing-installation', phase='repair')
                            return {"status": result, "release_id": manifest.release_id, "routing": routing_summary(_routing_after_install(root, native_flow))}, 0
                if routing_integrity_check(root)['status'] != 'pass':
                    fail('preflight_failed', component='task-routing-installation', phase='verify')
                if native_flow:
                    from .update_checks import capture, verify as verify_services
                    from .update_doctor import _reconcile, services_unavailable, validate_finalization
                    from .update_recovery import load
                    state = load(root)
                    if state.get('obligation') != 'finalize':
                        state = capture(root, maintenance.attempt, noop=True)
                    validate_finalization(state, existing)
                    reconciled = _reconcile(root, operation_id=state['a'])
                    if services_unavailable(reconciled['checks'], first_setup=state.get('first_setup') is not None):
                        fail('preflight_failed', component='services', phase='resume', detail='service_unusable')
                    verify_services(root, state['a'])
                from .mail_model import ensure as prepare_mail_classifier
                return {"status": "NOOP", "release_id": manifest.release_id, "routing": routing_summary(_routing_after_install(root, native_flow)),
                        "mail_classifier": prepare_mail_classifier(root, enabled=not test_mode)}, 0
            fail("manifest_invalid", component="release_id", phase="compatibility", detail="release id reused with different manifest")

        if repair_skills:
            fail("update_incompatible", component="skill", phase="repair", detail="same_release_required")
        transaction_id = logger.transaction_id if logger is not None else _transaction_id()
        if logger is None:
            logger = EventLogger(root, transaction_id, progress=native_flow)
        workspace = parent / f".ZeroSpace.staging.{transaction_id}"
        executor = parent / f".ZeroSpace.executor.{transaction_id}"
        journal = parent / f".ZeroSpace.transaction.{transaction_id}.json"
        _mkdir_private(workspace)
        _mkdir_private(executor)
        if logger is not None: logger.emit("installer", "plan", release_id=manifest.release_id)
        try:
            acquired = _acquire(manifest, source, workspace, test_mode=test_mode, root=root, logger=logger)
            staged, acquired = _prepare_stage(manifest, acquired, workspace, root, test_mode=test_mode, native_profile=True if native_flow else None)
            wanted = set()
            audio_needs: dict[str, Any] = {}
            if manifest.optional_asset_ids:
                # The verified staged helper decides which optional audio components this Mac needs.
                from .audio_setup import install_needs
                if current and audio_locale is None and not (root / "config/audio.json").exists():
                    from . import workspace_project
                    record = _read_json_object(workspace_project._state(root) / "project.json")
                    folder = workspace_project.target(test_mode)
                    if folder and record.get("workspace_root") == str(folder) and record.get("test") is test_mode:
                        audio_locale, _ = workspace_project._language(root, None, record.get("language"))
                if logger is not None: logger.emit("audio", "plan")
                audio_needs = install_needs(staged / "app.new", root, audio_locale, workspace)
                wanted = {*((manifest.raw["ffmpeg"]["asset"],) if audio_needs["ffmpeg"] else ()),
                          *(manifest.whisper_asset_ids if audio_needs["model"] else ())}
            missing = wanted - acquired.keys()
            if missing:
                acquired = _acquire(manifest, source, workspace, test_mode=test_mode, root=root, logger=logger,
                                    only=missing, acquired=acquired)
            if wanted:
                _stage_audio_fallback(manifest, acquired, staged, root)
            from . import panel
            installed = read_metadata(root) if (root / "config/installed-release.json").exists() else None
            native_pairs = panel.prepare(root, staged, installed)
            native_operation = "product"
            if native_flow:
                host = {k:raw_receipt[k] for k in ("host_source_sha256", "host_tree_sha256", "host_version")}
                if host["host_source_sha256"] != manifest.asset("native-host-source").sha256:
                    if not replace_host or first_native:
                        fail("HOST_UPDATE_REQUIRED", component="native_app", phase="stage")
                    new_bundle, host = materialize_native_app(manifest, source, workspace, test_mode=test_mode)
                    native_pairs.append((new_bundle, native_bundle(root)))
                    native_operation = "host_product"
                receipt = {"schema_version":1,"bundle_id":"com.alohapeople.zerospace","launch_mode":"native_wrapper_v1",**host,
                    "status":"installed","product_release_id":manifest.release_id,"product_manifest_sha256":expected_manifest_sha256,
                    "transaction_id":transaction_id,"source_directory":str(source),"expected_manifest_sha256":expected_manifest_sha256}
                receipt_source = staged / "native-app.new.json"; atomic_write_json(receipt_source, receipt)
                native_pairs.append((receipt_source, root / "config/native-app.json"))
            skill_pairs, skill_targets = skills.prepare_all(
                staged / "app.new" / "skills",
                root,
                staged / "skills.new",
                installed,
                retired_launcher=staged / "app.new/skills/zerospace-task/scripts/zerospace-task" if first_native else None,
                retired_metadata=skills.retired_metadata(root, reinstallation[0]) if reinstallation else None,
            )
            _preflight_staged(staged, manifest, acquired, test_mode=test_mode, install_root=root, source=source, logger=logger)
            durable_recovery = native_flow and (native_operation == "product" or raw_receipt["status"] == "installed")
            if durable_recovery:
                from .recovery_runtime import preflight as recovery_preflight, publish as publish_recovery
                recovery_preflight(root, staged)
                publish_recovery(root, staged, manifest, manifest_bytes, acquired)
            installer_asset = manifest.asset(manifest.raw["installer"]["asset"])
            shutil.copyfile(acquired[installer_asset.id], executor / "zerospace_installer.pyz")
            _prepare_persistent(root)
            if not native_flow: _phase_preflight(root, "artifacts", test_mode=test_mode)
            if logger is None: logger = EventLogger(root, transaction_id)
            logger.emit("installer", "prepare", release_id=manifest.release_id)
            logger.emit("assets", "verified", release_id=manifest.release_id, count=len(acquired))
            fault_name = os.environ.get("ZEROSPACE_TEST_FAULT_AT") if test_mode else None
            kill_name = os.environ.get("ZEROSPACE_TEST_KILL_AT") if test_mode else None

            def fault(step: str) -> None:
                if kill_name == step:
                    os.kill(os.getpid(), signal.SIGKILL)
                if fault_name == step:
                    fail("transaction_failed", component="test-fault", phase="transaction", detail=step)

            metadata_holder: dict[str, Any] = {}

            staged_skills = native_flow and not first_native and all(
                (root / "bin" / spec.name).is_file() for spec in (skills.TASK, skills.DATA))
            if staged_skills:
                skills.prepare_launchers(staged / "app.new", root, skill_pairs)

            def finalize() -> None:
                if not staged_skills:
                    skills.prepare_launchers(root / "app", root, skill_pairs)
                metadata_holder.update(_metadata(manifest, manifest_bytes, source, root, acquired))
                metadata_holder.update(skills.launcher_receipts(root, skill_targets))

            from .supervisor import has_controller
            from .app_host import MINIMAL_HOST_VERSION
            candidate_supervised = native_flow and has_controller(staged / "app.new")
            candidate_minimal = native_flow and manifest.asset("native-host-source").version == MINIMAL_HOST_VERSION
            target_labels = [] if first_native and not reinstallation and not candidate_minimal else _target_labels(
                root, test_mode=test_mode, supervised=candidate_supervised, minimal=candidate_minimal)

            def verify() -> None:
                skills.verify_installed(metadata_holder, root)
                if not metadata_holder or not (root / "app/venv/bin").is_dir():
                    fail("preflight_failed", component="activation", phase="preflight")
                if routing_integrity_check(root)['status'] != 'pass':
                    fail('preflight_failed', component='task-routing-installation', phase='verify')
                for check in task_v1_checks(root, local=False):
                    if check['status'] == 'fail':
                        fail('preflight_failed', component=check['check'], phase='verify')
                if native_flow:
                    from .app_host import installed_pair
                    panel.verify(root, metadata_holder)
                    installed_pair(root, metadata=metadata_holder)
                    return  # Availability/protected-path probes belong to N, never this seed.
                deadline = time.monotonic() + 60
                while True:
                    failures = [check for check in operational_checks(root) if check["status"] == "fail"]
                    labels_valid = set(_list_running_labels(test_mode=test_mode)) == set(target_labels)
                    if not failures and labels_valid:
                        break
                    if time.monotonic() >= deadline:
                        component = failures[0]["check"] if failures else "launchagents"
                        fail("preflight_failed", component=component, phase="health")
                    time.sleep(1)

            transaction = Transaction(
                root,
                transaction_id,
                manifest.release_id,
                fault=fault,
                temporary_paths=[workspace, executor],
                operation=native_operation if native_flow else None,
                target_manifest_sha256=expected_manifest_sha256 if native_flow else None,
                logger=logger,
            )
            staged_plists = sorted(p for p in (staged / "launchagents.new").glob("*.plist") if not p.name.endswith(KEEP_AWAKE_LABEL + ".plist"))
            manage_resident = candidate_minimal or (native_flow and raw_receipt["host_version"] == MINIMAL_HOST_VERSION)
            destination_plists = sorted(path for path in _launchagent_paths(test_mode=test_mode)
                                        if manage_resident or not path.name.endswith(".resident.plist"))
            plist_sources = {path.name: path for path in staged_plists}
            expected_plists = {path.name for path in destination_plists if (
                candidate_minimal if path.name.endswith(".resident.plist") else
                not candidate_supervised or path.name.endswith(".mail.plist"))}
            if set(plist_sources) != expected_plists:
                fail("preflight_failed", component="launchagents", phase="inventory")
            # The existing transaction supports None sources: back up/remove
            # retired launchers and restore them with their old product on rollback.
            plist_pairs = [(plist_sources.get(path.name), path) for path in destination_plists]
            audio_selection = workspace / "selected-audio.json"
            audio_pairs = [(audio_selection, root / "config/audio.json")] if audio_selection.is_file() else []
            keep_awake_pair = (staged / "launchagents.new" / _keep_awake_path(test_mode=test_mode).name, _keep_awake_path(test_mode=test_mode))
            gateway_pairs = []
            if native_flow and current:
                from zerospace_models import registration as gateway_registration
                path = _launchagent_dir(test_mode) / (gateway_registration.LABEL + '.plist')
                try:
                    change = gateway_registration.stage_replacement(root, Path.home(), staged, path)
                except gateway_registration.RegistrationError as exc:
                    fail('preflight_failed', component='model-gateway', phase='stage', detail=str(exc))
                if change is not None:
                    gateway_pairs.append(change)
            def prepared():
                from .update_checks import capture
                setup = {"providers": providers, "audio_locale": audio_locale} if first_native else None
                capture(root, transaction_id, first_setup=setup)
                fault("BASELINE_DURABLE")

            transaction.commit(
                staged,
                metadata_holder,
                on_prepared=prepared if durable_recovery else None,
                managed_labels=[label for label in _managed_labels(test_mode=test_mode)
                                if manage_resident or not label.endswith(RESIDENT_LABEL)],
                target_labels=target_labels,
                list_running=lambda: list(_list_running_jobs(test_mode=test_mode, root=root if native_flow else None, timeout=20)),
                list_present=(lambda timeout: _list_jobs_present(root, test_mode=test_mode, timeout=timeout)) if native_flow else None,
                stop_label=lambda label, timeout=20.0: _stop_label(label, test_mode=test_mode, root=root if native_flow else None, timeout=timeout),
                start_label=lambda label: _start_label(label, test_mode=test_mode, timeout=20),
                finalize_app=finalize,
                activation_preflight=lambda: None if native_flow else _phase_preflight(root, "activation", test_mode=test_mode,
                    ffmpeg_expected=manifest.raw["ffmpeg"]["asset"] in acquired),
                restored_preflight=lambda: None if native_flow else _phase_preflight(root, "restored", test_mode=test_mode),
                verify=verify,
                verify_integrity=verify if native_flow else None,
                external_files=[*plist_pairs, keep_awake_pair, *skill_pairs, *native_pairs, *audio_pairs, *gateway_pairs],
            )
            if native_flow:
                fault("PRODUCT_JOURNAL_RETIRED")
                channel_admin.repair_installed_imessage_defaults(root)
            _sync_keep_awake(test_mode=test_mode)
            logger.emit("installer", "product-installed", release_id=manifest.release_id)
            routing = _routing_after_install(root, native_flow)
            result = {"status": "INSTALLED", "release_id": manifest.release_id, "routing": routing_summary(routing)}
            from .mail_model import ensure as prepare_mail_classifier
            logger.emit("mail_classifier", "prepare")
            result["mail_classifier"] = prepare_mail_classifier(root, enabled=not test_mode)       # after the commit: a failure here is reported and resumable, never a rollback
            if audio_needs:
                result["audio"] = {"engine": audio_needs["engine"], "model_installed": audio_needs["model"], "ffmpeg_installed": audio_needs["ffmpeg"]}
            if reinstallation:
                result.update(reinstalled=True, removal_receipts=reinstallation)
            return result, 0
        except InstallerError as exc:
            # Publish before deleting a potentially large staging area.
            if current and not logger.completed and exc.code != "UPDATE_BLOCKED_ACTIVE_TURN":
                logger.finish_failure(exc)
            raise
        finally:
            if not journal.exists():
                shutil.rmtree(workspace, ignore_errors=True)
                shutil.rmtree(executor, ignore_errors=True)


def _version(root: Path) -> tuple[dict[str, Any], int]:
    metadata = read_metadata(root)
    data = {
        "zerospace": metadata["zerospace_version"], "bootstrap": metadata["bootstrap_version"],
        "installer_updater": metadata["installer_version"], "python": metadata["toolchain"]["python"],
        "node": metadata["toolchain"]["node"], "npm": metadata["toolchain"]["npm"],
        "baileys": metadata["runtime"]["baileys"], "ffmpeg": metadata["toolchain"]["ffmpeg"],
        "mlx": metadata["runtime"]["mlx"], "mlx_whisper": metadata["runtime"]["mlx_whisper"],
        "whisper_model": metadata["model"]["repository"], "model_revision": metadata["model"]["revision"],
    }
    return data, 0


def _update_via_bootstrap(source: str | None, root: Path, *, test_mode: bool, repair_skills: bool = False,
                          expected_manifest_sha256: str | None = None, json_mode: bool = False, replace_host: bool = False, uninstall: bool = False) -> tuple[dict[str, Any], int]:
    from .app_host import copy_authorized_bootstrap, lifetime_module
    receipt = {}
    if (root / "config/native-app.json").exists():
        receipt = lifetime_module()._private_json(root / "config/native-app.json")
    source_path = _safe_release_source(source or receipt.get("source_directory") or read_metadata(root)["source"]["base"])
    if expected_manifest_sha256 is None and receipt.get("source_directory") == str(source_path):
        expected_manifest_sha256 = receipt.get("expected_manifest_sha256")
    if expected_manifest_sha256 is None and (root / "config/installed-release.json").exists():
        # Same trust anchor as inspection: the installed release record, only for its recorded source.
        recorded = read_metadata(root)
        if recorded["source"]["base"] == str(source_path):
            expected_manifest_sha256 = recorded["manifest_sha256"]
    bootstrap, snapshot = copy_authorized_bootstrap(source_path, expected_manifest_sha256, root)
    command = ["/bin/sh", str(bootstrap), "--source", str(source_path), "--expected-manifest-sha256", expected_manifest_sha256,
               "--manifest-snapshot", str(snapshot)]
    if uninstall:
        command.append("--uninstall")
    if not json_mode:
        command.append("--human")
    if repair_skills:
        command.append("--repair-skills")
    if replace_host:
        command.append("--replace-host-and-update")
    if test_mode:
        command.extend(["--root", str(root)])
    try:
        os.execv("/bin/sh", command)
    except OSError as exc:
        shutil.rmtree(bootstrap.parent)
        fail("transaction_failed", component="bootstrap", phase="update", detail=str(exc))


def _pair(root: Path, json_mode: bool) -> int:
    if json_mode or not all(stream.isatty() for stream in (sys.stdin, sys.stdout, sys.stderr)):
        fail("USAGE", component="pair", phase="parse", detail="pair requires interactive TTY and does not support --json")
    node = root / "toolchain/node/bin/node"
    script = root / "app/whatsapp_baileys/index.js"
    if not node.is_file() or not script.is_file():
        fail("pairing_not_ready", component="pair", phase="readiness")
    env = {
        "PATH": f"{root}/toolchain/node/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(Path.home()),
        "ZEROSPACE_WHATSAPP_RUNTIME_ROOT": str(root / "state/whatsapp"),
        "ZEROSPACE_MESSAGING_CONFIG_PATH": str(root / "config/messaging.toml"),
    }
    from .app_host import lifetime_module
    native = lifetime_module()
    context = native.current()
    if context is not None:
        if not context.clean:
            raise native.NativeCleanupUnconfirmed("NATIVE_CLEANUP_UNCONFIRMED")
        if context.stop_event.is_set():
            return 143
        requested = 0
        def request(number, _frame):
            nonlocal requested
            requested = number
            context.stop_event.set()
        before = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)}
        for number in before:
            signal.signal(number, request)
        child = None
        identity = None
        timed_out = False
        term_attempted = False
        uncertain_reported = False
        def uncertain():
            nonlocal uncertain_reported
            context.mark_unclean("child_cleanup_unconfirmed")
            if not uncertain_reported:
                print("NATIVE_CLEANUP_UNCONFIRMED", file=sys.stderr)
                uncertain_reported = True
        try:
            # Inherit real terminal descriptors and foreground group. Control FDs
            # never reach Node; attach() already made them non-inheritable.
            child = subprocess.Popen([str(node), str(script), "--pair"], env=env, close_fds=True)
            identity = context.register(child)
            deadline = time.monotonic() + PAIR_TERMINAL_TIMEOUT_SECONDS
            cleanup_deadline = None
            while child.poll() is None:
                now = time.monotonic()
                if now >= deadline:
                    timed_out = True
                if (context.stop_event.is_set() or timed_out) and cleanup_deadline is None:
                    if requested != signal.SIGINT:
                        if not native.same_process(identity):
                            raise native.NativeCleanupUnconfirmed("pair_child_identity_changed")
                        term_attempted = True
                        child.send_signal(signal.SIGTERM)
                    # Terminal SIGINT already reached this child's foreground group.
                    cleanup_deadline = now + 10
                if cleanup_deadline is not None and now >= cleanup_deadline:
                    # Keep this Python (and N's H/L) alive until the owned Node
                    # is actually reaped. Deadline failure remains irreversible.
                    uncertain()
                time.sleep(0.05)
            context.release(child)
            if timed_out:
                fail("pairing_not_ready", component="pair", phase="pairing")
            if context.stop_event.is_set():
                return 130 if requested == signal.SIGINT else 143
            return child.returncode if child.returncode >= 0 else 128 - child.returncode
        except BaseException:
            if child is not None and child.poll() is None:
                uncertain()
                # register() can fail after Popen. Observe/retry only cleanup;
                # do not abandon that direct child or start another operation.
                while child.poll() is None:
                    if identity is None:
                        try:
                            identity = context.register(child)
                        except Exception:
                            pass
                    if identity is not None and not term_attempted and requested != signal.SIGINT:
                        if native.same_process(identity):
                            term_attempted = True
                            try:
                                child.send_signal(signal.SIGTERM)
                            except OSError:
                                uncertain()
                    time.sleep(0.05)
                context.release(child)
            raise
        finally:
            for number, handler in before.items():
                signal.signal(number, handler)
    try:
        result = subprocess.run([str(node), str(script), "--pair"], env=env, timeout=PAIR_TERMINAL_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError):
        fail("pairing_not_ready", component="pair", phase="pairing")
    return result.returncode


def _print_human(command: str, data: dict[str, Any]) -> None:
    if command == "version":
        labels = [
            ("ZeroSpace", "zerospace"), ("bootstrap", "bootstrap"), ("installer/updater", "installer_updater"),
            ("Python", "python"), ("Node", "node"), ("npm", "npm"), ("Baileys", "baileys"),
            ("FFmpeg", "ffmpeg"), ("MLX", "mlx"), ("MLX Whisper", "mlx_whisper"),
            ("Whisper model", "whisper_model"), ("model revision", "model_revision"),
        ]
        for label, key in labels:
            print(f"{label}: {data[key]}")
    else:
        print(data.get("status", command))
        removal = data.get("retirement")
        if removal and not removal["external_complete"]:
            print("External retirement pending:", ", ".join(removal["pending"]) or "review", removal["next_action"])
        if data.get("setup_complete") is False:
            print("Setup pending:", data["pending_dependency"], data["next_action"])
        instructions = data.get("project", {}).get("instructions", {})
        if data.get("project", {}).get("message"):
            print(data["project"]["message"])
        if instructions.get("restart") == "manual":
            print(instructions.get("message") or "Restart Codex manually to load the updated instructions")
        if data.get('routing',{}).get('status')=='unavailable':
            print('Routing unavailable: ' + (data['routing']['reason'] or data['routing']['code']))


def run_gui_action(root: Path, arguments: list[str]) -> int:
    """Closed direct-child GUI actions; reuse installed control and C3 stop."""
    from .app_host import lifetime_module, probe_required_paths, start_permit, job_role, SERVICE_START_ORDER, SERVICE_STOP_ORDER
    from .transaction import current_lock
    context = lifetime_module().current()
    mode = "SH" if arguments[:1] == ["versioncheck"] else "EX"
    if context is None or context.root != root or current_lock(root.parent, mode=mode) is None:
        fail("NATIVE_OWNER_UNCERTAIN", component="native_app", phase="gui")
    if len(arguments) != 2 or arguments[0] not in {"start", "stop", "required", "staging", "attachment", "versioncheck", "audio-setup", "provider-setup"}:
        fail("USAGE", component="native_app", phase="gui")
    operation, argument = arguments
    if operation == "provider-setup":
        try:
            providers = None if argument == "0" else json.loads(argument)
            if providers is not None and (not isinstance(providers, list) or not providers
                    or any(not isinstance(p, str) or p not in {"codex", "claude"} for p in providers)
                    or len(set(providers)) != len(providers)):
                raise ValueError
        except (ValueError, TypeError):
            fail("USAGE", component="providers", phase="gui")
        if providers is not None:
            _check_install_providers(providers)
        data, status, code = _prepare_providers(root, providers), "providers_checked", 0
    elif operation == "audio-setup":
        from .audio_setup import execute
        data, status, code = execute(root, argument), "audio_ready", 0
    elif operation == "versioncheck":
        from .update_check import check
        metadata = read_metadata(root)
        request = json.loads(argument)
        data = check(root, request, {"release_id": metadata["release_id"], "version": metadata["zerospace_version"],
                                    "manifest_sha256": metadata["manifest_sha256"]})
        status, code = "version_checked", 0
    elif operation in {"required", "staging", "attachment"}:
        if operation != "attachment" and argument != "0":
            fail("USAGE", component="probes", phase="gui")
        data = probe_required_paths(root, operation=operation, attachment=argument if operation == "attachment" else None)
        status, code = ("checked", 0) if data["complete"] else ("attention_required", 30)
    else:
        try:
            automation = int(argument)
            if str(automation) != argument or not -(2**31) <= automation < 2**31:
                raise ValueError
        except ValueError:
            fail("USAGE", component="native_app", phase="gui")
        test_mode = _test_mode()
        channel_admin.assert_pairing_idle_for_transaction(root, recover_dead=False)
        deadline = time.monotonic() + (120.0 if operation == "stop" else 20.0)
        budget = lambda: max(0.0, deadline-time.monotonic())
        def capture(stage, call, *args, **kwargs):
            try:
                return call(*args, **kwargs)
            except InstallerError as exc:
                if exc.code == "preflight_failed" and isinstance(exc.diagnostic, dict):
                    exc.diagnostic = {**exc.diagnostic, "schema_version": 1,
                                      "component": exc.component, "phase": exc.phase, "stage": stage}
                raise
        present = lambda: _list_jobs_present(root, test_mode=test_mode, timeout=budget())
        jobs_observed = {}
        def running():
            jobs_observed.clear()
            return _list_running_jobs(test_mode=test_mode, root=root, timeout=budget(), observations=jobs_observed)
        if operation == "stop":
            managed = _managed_labels(test_mode=test_mode)
            observed = set(present())
            for label in sorted(managed, key=lambda label: SERVICE_STOP_ORDER.index(job_role(label))):
                if label in observed:
                    _stop_label(label, test_mode=test_mode, timeout=budget(), root=root)
            if set(present()).intersection(managed):
                fail("NATIVE_CLEANUP_UNCONFIRMED", component="launchagents", phase="gui-stop")
            data, status, code = {"services": "stopped"}, "stopped", 0
        else:
            expected = _target_labels(root, test_mode=test_mode)
            before = set(running())
            if set(present()) - before or before - set(expected):
                fail("NATIVE_OWNER_UNCERTAIN", component="launchagents", phase="gui-start")
            enabled_imessage, enabled_whatsapp = channel_state(root)
            if enabled_imessage:
                if automation != 0:
                    fail("NATIVE_PERMISSION_REQUIRED", component="automation", phase="gui-start", detail=f"OSStatus={automation}")
                state = capture("preflight", channel_admin.installed_imessage_control, root, "inspect", timeout=budget())
                if (not state.get("enabled") or state.get("activation_pending") or state.get("explicit_disabled")
                        or (state.get("availability") or {}).get("status") != "available"):
                    fail("preflight_failed", component="imessage", phase="gui-start")
            if enabled_whatsapp:
                state = capture("preflight", channel_admin._status, root, test_mode=test_mode, running_labels=lambda:list(running()),
                    running_jobs=lambda timeout: _channel_jobs(root, test_mode=test_mode, timeout=min(timeout, budget())),
                    process_timeout=budget())
                if (not state.get("enabled") or state.get("activation_pending") or state.get("explicit_disabled")
                        or state.get("auth_error") or state.get("pairing_state") not in {"paired", "active"}
                        or not state.get("account_id")):
                    fail("preflight_failed", component="whatsapp", phase="gui-start")
            pending = [label for label in expected if label not in before]
            with start_permit(root, pending, reason="resume") if pending else nullcontext():
                # Preparation includes the full hash required by the permit.
                # It does not use the startup or readiness budget, but it must
                # meet its own deadline before bootstrap can be authorized.
                if budget() <= 0 or context.stop_event.is_set():
                    fail("ENABLE_FAILED", component="launchagents", phase="gui-start", detail="preparation_deadline_exceeded")
                deadline = time.monotonic() + 20.0
                for label in sorted(pending, key=lambda label: SERVICE_START_ORDER.index(job_role(label))):
                    if budget() <= 0 or context.stop_event.is_set():
                        fail("ENABLE_FAILED", component="launchagents", phase="gui-start", detail="readiness_unconfirmed")
                    _start_label(label, test_mode=test_mode, timeout=budget())
                    while True:
                        if budget() <= 0 or context.stop_event.is_set():
                            fail("ENABLE_FAILED", component="launchagents", phase="gui-start", detail="readiness_unconfirmed")
                        admitted = label in running()
                        if budget() <= 0 or context.stop_event.is_set():
                            fail("ENABLE_FAILED", component="launchagents", phase="gui-start", detail="readiness_unconfirmed")
                        if admitted:
                            break
                        context.stop_event.wait(min(.05, budget()))
                while True:
                    if budget() <= 0 or context.stop_event.is_set():
                        fail("ENABLE_FAILED", component="launchagents", phase="gui-start", detail="readiness_unconfirmed")
                    healthy = set(running()) == set(expected)
                    from .supervisor import available, ready, HOST_LABEL
                    if healthy and available(root):
                        prefix = os.environ.get("ZEROSPACE_TEST_LABEL_PREFIX", "") if test_mode else ""
                        healthy = ready(root, running().get(prefix + HOST_LABEL, 0))
                    if healthy and enabled_imessage:
                        state = capture("confirmation", channel_admin.installed_imessage_control, root, "inspect", timeout=budget())
                        healthy = bool(state.get("enabled") and not state.get("activation_pending") and not state.get("explicit_disabled")
                                       and (state.get("availability") or {}).get("status") == "available")
                    if healthy and enabled_whatsapp:
                        state = capture("confirmation", channel_admin._status, root, test_mode=test_mode, running_labels=lambda:list(running()),
                            running_jobs=lambda timeout:_channel_jobs(root, test_mode=test_mode, timeout=min(timeout, budget())),
                            process_timeout=budget())
                        healthy = state.get("pairing_state") == "active" and not state.get("activation_pending") and not state.get("explicit_disabled")
                    if budget() <= 0 or context.stop_event.is_set():
                        fail("ENABLE_FAILED", component="launchagents", phase="gui-start", detail="readiness_unconfirmed")
                    if healthy:
                        break
                    context.stop_event.wait(min(.05, budget()))
            data, status, code = {"services": "running" if expected else "disabled", "roles": [job_role(label) for label in expected],
                "jobs":[{"label":label, **value} for label,value in sorted(jobs_observed.items())]}, "ready", 0
    print(json.dumps({"schema_version":1, "command":"native-gui", "ok":code == 0, "status":status,
                      "data":data, "warnings":[], "errors":[]}, sort_keys=True, separators=(",", ":")))
    return code


DOCTOR_OPERATIONS = ("overview", "status", "route", "repair", "add-host", "update", "models", "memory", "panel")
DOCTOR_HELP = {
    "panel": "Check the loaded Panel release, close it normally or restart a running instance.",
    "overview": "Show the same read-only service report as the Panel Status tab.",
    "status": "Show a read-only report of the Codex connection and shared reader.",
    "repair": ("Recover the Codex connection and shared reader. This may start an enabled but stopped "
               "iMessage channel. Explicitly disabled channels stay disabled. Check codex, reader and "
               "imessage separately in the JSON result."),
}


def _nonnegative_seconds(value: str) -> int:
    if not re.fullmatch(r"[0-9]+", value):
        raise argparse.ArgumentTypeError("expected a non-negative integer")
    return int(value)


def run_cli(argv: list[str]) -> int:
    from .app_host import classify_cli, lifetime_module
    from .transaction import current_lock
    root_parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    root_parser.add_argument("--root-internal")
    internal, arguments = root_parser.parse_known_args(argv)
    if arguments[:3] in (["messaging", "send", "--automation"], ["messaging", "status", "--automation"]):
        return _run_cli(argv)  # The action and its arguments are validated before dispatch.
    if arguments[:2] in (["doctor", "update"], ["doctor", "models"]):
        return _run_cli(argv)
    mode = classify_cli(arguments)
    if (arguments[:1] in (["status"], ["check"])
            or (arguments[:1] == ["doctor"] and arguments[1:2] not in [[op] for op in DOCTOR_OPERATIONS])
            or (arguments[:1] == ["update"] and "--check" in arguments)):
        return _run_cli(argv)  # inspect_local owns existing SH descriptors without creating them.
    if mode in {"USAGE", "MAINTENANCE"}:
        return _run_cli(argv)
    test_mode = _test_mode()
    root = _internal_root(internal.root_internal, test_mode=test_mode) if internal.root_internal else _root(None, test_mode=test_mode)
    context = lifetime_module().current()
    if context is not None:
        if context.root != root or (mode != "WAIT" and current_lock(root.parent, mode=mode) is None):
            fail("NATIVE_OWNER_UNCERTAIN", component="lock", phase="entry")
        return _run_cli(argv)
    if mode == "WAIT":
        # Legacy admission is finite; the detached pairing state retains its gates.
        with TransactionLock(root.parent, mode="SH"):
            if pending_journals(root) or skills.repair_journal(root).exists():
                fail("transaction_failed", component="transaction", phase="read")
        return _run_cli(argv)
    with TransactionLock(root.parent, mode=mode):
        return _run_cli(argv)


def _run_cli(argv: list[str], *, chat_send: bool = False) -> int:
    parser = argparse.ArgumentParser(prog="zerospace", allow_abbrev=False)
    parser.add_argument("--root-internal", help=argparse.SUPPRESS)
    subparsers = parser.add_subparsers(dest="command", required=True)
    dot = subparsers.add_parser("dot-link", allow_abbrev=False)
    action = dot.add_mutually_exclusive_group(required=True)
    action.add_argument("--set", dest="pair", nargs=2, metavar=("DOT_ID", "RELAY_ID"))
    action.add_argument("--archive", choices=("true", "false"))
    action.add_argument("--reference-only", choices=("true", "false"),
                        help="After both ends of an active Dot link are ready, send only a reference to its Relay")
    action.add_argument("--read-notifications", choices=("true", "false"),
                        help="Enable or disable optional notifications of Dot reading an original")
    action.add_argument("--clear", action="store_true")
    for name in ("version", "status"):
        child = subparsers.add_parser(name)
        child.add_argument("--json", action="store_true")
    gateway = subparsers.add_parser("model-gateway", allow_abbrev=False)
    gateway.add_argument("gateway_operation", choices=("install", "migrate", "refresh", "status", "uninstall", "disable", "rollback", "models", "enable-antigravity", "disable-antigravity"))
    gateway.add_argument("--codex-home")
    gateway.add_argument("--no-codex", action="store_true")
    gateway.add_argument("--wait-health", type=float, default=0)
    local = subparsers.add_parser("local-models", allow_abbrev=False, add_help=False)
    local.add_argument("local_arguments", nargs=argparse.REMAINDER)
    gateway.add_argument("--json", action="store_true")
    doctor = subparsers.add_parser("doctor")
    doctor.add_argument("--json", action="store_true")
    doctor_commands = doctor.add_subparsers(dest="doctor_operation")
    for operation in DOCTOR_OPERATIONS:
        description = DOCTOR_HELP.get(operation)
        child = doctor_commands.add_parser(operation, help=description, description=description)
        if operation == "panel":
            child.add_argument("panel_action", choices=("status", "close", "restart"))
        if operation == "memory":
            child.add_argument("--repair", action="store_true")
        child.add_argument("--json", action="store_true")
        if operation == "status":
            child.add_argument("--probe", action="store_true")  # accepted for the skill wrapper; the report always probes
        if operation == "models":
            child.add_argument("models_action", choices=("verify",))
            child.add_argument("--e2e", action="store_true")
        if operation == "update":
            child.add_argument("update_action", nargs="?", choices=("status", "apply", "resume", "rollback", "recover", "services", "repair-runs", "repair-skills", "repair-journal", "collect"))
            child.add_argument("service_action", nargs="?", choices=("verify", "start", "restart"))
            child.add_argument("service", nargs="?")
            child.add_argument("--operation-id")
            action = child.add_mutually_exclusive_group()
            action.add_argument("--check", action="store_true")
            action.add_argument("--apply", action="store_true")
            child.add_argument("--source")
            child.add_argument("--expected-manifest-sha256")
            child.add_argument("--delay-seconds", type=_nonnegative_seconds, default=0)
        if operation == "route":
            child.add_argument("--to", choices=("codex",), required=True)
        if operation == "add-host":
            child.add_argument("host", choices=("codex",))
    check_parser = subparsers.add_parser("check", allow_abbrev=False)
    check_parser.add_argument("--source")
    check_parser.add_argument("--expected-manifest-sha256")
    check_parser.add_argument("--json", action="store_true")
    update = subparsers.add_parser("update", allow_abbrev=False)
    update.add_argument("--source")
    update.add_argument("--check", action="store_true")
    update.add_argument("--repair-skills", action="store_true")
    update.add_argument("--expected-manifest-sha256")
    update.add_argument("--replace-host-and-update", action="store_true")
    update.add_argument("--json", action="store_true")
    uninstall = subparsers.add_parser("uninstall", allow_abbrev=False)
    uninstall.add_argument("--source")
    uninstall.add_argument("--expected-manifest-sha256")
    uninstall.add_argument("--json", action="store_true")
    credentials = subparsers.add_parser("credentials", allow_abbrev=False)
    credentials.add_argument("kind", choices=("login", "api-key"))
    for field in ("url", "username", "name", "label"):
        credentials.add_argument("--" + field)
    audio = subparsers.add_parser("audio", allow_abbrev=False)
    audio_commands = audio.add_subparsers(dest="audio_operation", required=True)
    for operation in ("status", "setup"):
        child = audio_commands.add_parser(operation, allow_abbrev=False)
        child.add_argument("--json", action="store_true")
        if operation == "setup":
            child.add_argument("--locale", required=True)
    permission = subparsers.add_parser("permission", allow_abbrev=False)
    permission_commands = permission.add_subparsers(dest="permission_operation", required=True)
    for operation in ("status", "request"):
        child = permission_commands.add_parser(operation, allow_abbrev=False)
        child.add_argument("target", nargs=None if operation == "request" else "?", choices=("messages", "mail", "notes", "calendar", "contacts", "reminders"))
        child.add_argument("--json", action="store_true")
    messaging = subparsers.add_parser("messaging")
    messaging_commands = messaging.add_subparsers(dest="messaging_component", required=True)
    reader = messaging_commands.add_parser("reader")
    reader_commands = reader.add_subparsers(dest="reader_operation", required=True)
    reader_status = reader_commands.add_parser("status")
    reader_status.add_argument("--json", action="store_true")
    reader_recover = reader_commands.add_parser("recover")
    reader_recover.add_argument("--expected-checkpoint-sha256", required=True)
    reader_recover.add_argument("--suppress-pending", action="store_true", help="Suppress pending iMessage replies observed during Codex reader recovery")
    reader_recover.add_argument("--expected-suppressed", type=int, metavar="COUNT",
                                help="Abort suppression unless exactly COUNT pending iMessage replies match")
    reader_recover.add_argument("--json", action="store_true")
    send = messaging_commands.add_parser("send", help="Send to an attested conversation or publish to the active channel")
    send.add_argument("--to")
    send.add_argument("--after-turn", action="store_true", help="Queue a Codex continuation between turns")
    for field in _CONTINUATION_FIELDS:
        send.add_argument("--" + field.replace("_", "-"))
    send.add_argument("--notify", choices=("true", "false"))
    send.add_argument("--assignment", action="store_true")
    send.add_argument("--allow-notify-return", action="store_true")
    send.add_argument("--intent", choices=("internal", "review", "notify"), metavar="notify", help="Typed circuit options are for active-channel publication")
    send.add_argument("--reference")
    send.add_argument("--kind")
    send.add_argument("--subject")
    body = send.add_mutually_exclusive_group()
    body.add_argument("--message")
    body.add_argument("--message-file")
    body.add_argument("--forward-file", help=argparse.SUPPRESS)  # Old requests remain parseable for refusal and recovery.
    send.add_argument("--attachment", action="append", default=[])
    send.add_argument("--in-reply-to")
    send.add_argument("--host-id")
    send.add_argument("--confirm", metavar="REFERENCE", help="Finish an internal send once its receipt is in this conversation's record")
    send.add_argument("--json", action="store_true")
    send.add_argument("--automation", choices=("create", "update", "pause", "resume", "delete"))
    _automation_arguments(send)
    send.set_defaults(_messaging_parser=send)
    circuit_status = messaging_commands.add_parser("status")
    circuit_status.add_argument("--dot", action="store_true")
    circuit_status.add_argument("--reference")
    circuit_status.add_argument("--json", action="store_true")
    circuit_status.add_argument("--automation", choices=("list", "show"))
    circuit_status.add_argument("--id")
    circuit_status.set_defaults(_messaging_parser=circuit_status)
    match_dot = messaging_commands.add_parser("match-dot", allow_abbrev=False, help="Compare a stored Dot receipt without delivery or history access")
    for field in ("reference", "from-thread", "to", "dot-thread", "relay-thread", "relay-host"):
        match_dot.add_argument("--" + field, required=True)
    match_dot.add_argument("--generation")
    match_dot.add_argument("--welcome", action="store_true", help="Require the Zero that paired the current Relay")
    envelope = match_dot.add_mutually_exclusive_group(required=True)
    envelope.add_argument("--envelope-stdin", action="store_true", help="Read the complete UTF-8 envelope from stdin")
    envelope.add_argument("--envelope-sha256", type=_dot_envelope_digest)
    match_dot.add_argument("--json", action="store_true", help=argparse.SUPPRESS)
    conversations = messaging_commands.add_parser("conversations", help="List independent workspace conversations")
    conversations.add_argument("--host-id")
    conversations.add_argument("--host", choices=("codex", "claude"), default="codex")
    conversations.add_argument("--cursor")
    conversations.add_argument("--limit", type=int, choices=range(1, 51), metavar="1..50", default=20)
    conversations.add_argument("--archived", action="store_true")
    conversations.add_argument("--json", action="store_true")
    conversations.set_defaults(_messaging_parser=conversations)
    circuit_read = messaging_commands.add_parser("read", help="Read a turn of a conversation on either host")
    circuit_read.add_argument("--to", required=True)
    circuit_read.add_argument("--turn")
    circuit_read.add_argument("--cursor")
    circuit_read.add_argument("--host-id")
    circuit_read.add_argument("--parent")
    circuit_read.add_argument("--json", action="store_true")
    circuit_read.set_defaults(_messaging_parser=circuit_read)
    pair = subparsers.add_parser("pair")
    pair.add_argument("channel", choices=["whatsapp"])
    pair.add_argument("--json", action="store_true")
    channel = subparsers.add_parser("channel")
    channel_commands = channel.add_subparsers(dest="channel_operation", required=True)
    _add_people_arguments(channel_commands.add_parser("people", help="Manage verified channel identities"))
    for name in ("status", "pair-start", "pair-wait", "pair-cancel", "enable", "disable", "unlink"):
        child = channel_commands.add_parser(name)
        child.add_argument("channel", choices=["imessage", "whatsapp"] if name in {"status", "enable", "disable"} else ["whatsapp"])
        child.add_argument("--session-id")
        child.add_argument("--json", action="store_true")
        if name in {"status", "disable"}:
            # The history archive is reached through the already classified status and disable operations.
            child.add_argument("--history", action="store_true")
        if name == "status":
            # Chat search and message history are read-only options of the classified status operation.
            for flag in ("--find", "--messages"):
                child.add_argument(flag, action="store_true")
            for flag in ("--query", "--chat", "--to", "--before", "--after", "--cursor"):
                child.add_argument(flag)
            child.add_argument("--direction", choices=("in", "out", "any"))
            child.add_argument("--limit", type=int)
        if name == "disable":
            child.add_argument("--clear", action="store_true")
    reply = channel_commands.add_parser("reply-once", help="Route only the current Zero final answer")
    reply.add_argument("--channel", choices=("imessage", "whatsapp"))
    reply.add_argument("--json", action="store_true")
    resolve = channel_commands.add_parser("resolve")
    resolve.add_argument("channel", choices=["imessage"])
    resolve.add_argument("--message-id", required=True)
    resolve.add_argument("--decision", choices=["admit", "confirm-echo"], required=True)
    resolve.add_argument("--expected-token", required=True)
    resolve.add_argument("--json", action="store_true")
    identities = channel_commands.add_parser("identities")
    identities.add_argument("channel", choices=["imessage"])
    identities.add_argument("--json", action="store_true")
    destination = channel_commands.add_parser("destination")
    destination.add_argument("channel", choices=["imessage"])
    destination.add_argument("--proactive-recipient")
    destination.add_argument("--clear-proactive-recipient", action="store_true")
    destination.add_argument("--self-alias", action="append")
    destination.add_argument("--json", action="store_true")
    binding = channel_commands.add_parser("binding")
    binding.add_argument("channel", choices=["imessage"])
    binding.add_argument("--identity")
    binding.add_argument("--json", action="store_true")
    card = channel_commands.add_parser("card")
    card.add_argument("channel", choices=["imessage", "whatsapp"])
    card.add_argument("--thread-id")
    card.add_argument("--json", action="store_true")
    for name in ("send", "delivery"):
        explicit = channel_commands.add_parser(name)
        explicit.add_argument("channel", choices=["imessage", "whatsapp"])
        explicit.add_argument("--request-id", required=True)
        explicit.add_argument("--thread-id")
        explicit.add_argument("--json", action="store_true")
        if name == "send":
            explicit.add_argument("--text", default="")
            explicit.add_argument("--attachment", action="append", default=[])
            destination = explicit.add_mutually_exclusive_group()
            destination.add_argument("--to")
            destination.add_argument("--chat")
    args = parser.parse_args(argv)
    if args.command == "messaging" and args.messaging_component in {"send", "status", "read", "conversations"}:
        _check_messaging_arguments(args)
    test_mode = _test_mode()
    root = _internal_root(args.root_internal, test_mode=test_mode) if args.root_internal else _root(None, test_mode=test_mode)
    if args.command == "dot-link":
        return _dot_link(root, pair=args.pair, archive=args.archive, reference_only=args.reference_only,
                         read_notifications=args.read_notifications, clear=args.clear)
    if args.command == "messaging" and args.messaging_component == "match-dot":
        return _dot_receipt_match(args, root)
    if args.command == "doctor" and args.doctor_operation in {"update", "models", "memory"}:
        return _doctor_command(args, root)
    if chat_send:
        if args.command != "messaging" or args.messaging_component not in {"send", "read", "conversations", "status"}:
            parser.error("Expected a messaging operation")
        if (args.messaging_component in {"conversations", "read"}
                or (args.messaging_component == "status" and args.dot)
                or (args.messaging_component == "status" and (args.reference or "").lstrip().startswith(("IN-", "[IN-")) and not args.automation)
                or (args.messaging_component == "send" and (args.to != "active-channel" or args.automation))):
            return _messaging_circuit(args, root)
        # External publication retains its native permissions and installation lock.
        from .app_host import launcher_is_native, lifecycle_executable
        if launcher_is_native(root):
            host = lifecycle_executable(root)
            os.execv(host, [str(host), "--installed-cli", "--", *argv[2:]])
        return run_cli(argv)
    if (args.command in {"status", "check"} or (args.command == "doctor" and not args.doctor_operation)
            or (args.command == "update" and args.check)):
        if args.command == "update" and (args.repair_skills or args.replace_host_and_update):
            fail("USAGE", component="installer", phase="parse")
        from .app_host import inspect_local
        check = args.command in {"update", "check"}
        source = _safe_release_source(args.source) if check and args.source else None
        data, code = inspect_local(root, source=source, check=check,
            expected_manifest_sha256=getattr(args, "expected_manifest_sha256", None))
        _emit_inspection(args.command, data, code, human=not args.json)
        return code
    if args.command == "messaging" and getattr(args, "automation", None):
        # Scheduled definitions use their own configuration lock.
        return _messaging_circuit(args, root)
    # Pairing owns the control lock and performs the authoritative recovery
    # check again after taking the transaction lock.  Sampling
    # transaction_active here would reject a valid pair-start merely because
    # the lock is about to be acquired by this command.
    pair_start = args.command == "channel" and args.channel_operation == "pair-start"
    if args.command == "permission" and args.permission_operation == "status":
        recovery_pending = False
    elif pair_start:
        recovery_pending = bool(pending_journals(root)) or skills.repair_journal(root).exists()
    else:
        recovery_pending = bool(pending_journals(root)) or transaction_active(root) or skills.repair_journal(root).exists()
    if recovery_pending and (args.command in {"version", "status", "doctor", "channel", "messaging", "audio", "permission"} or (args.command == "update" and args.check)):
        fail("transaction_failed", component="transaction", phase="read", detail="recovery_required")
    if args.command == "credentials":
        command = [str(root / "app/venv/bin/python"), "-B", "-X", "pycache_prefix=/dev/null", "-I", "-m", "zerospace_secrets.form",
                   str(root), args.kind.replace("-", "_")]
        for field in ("url", "username", "name", "label"):
            value = getattr(args, field)
            if value is not None:
                command.extend(["--" + field, value])
        return subprocess.run(command, stdin=subprocess.DEVNULL).returncode
    if args.command == "local-models":
        command = [str(root / "app/venv/bin/python"), "-B", "-X", "pycache_prefix=/dev/null", "-I", "-m",
                   "zerospace_models.local_models", "--root", str(root), *args.local_arguments]
        return subprocess.run(command, stdin=subprocess.DEVNULL, check=False).returncode
    if args.command == "model-gateway":
        command = [str(root / "app/venv/bin/python"), "-B", "-X", "pycache_prefix=/dev/null", "-I", "-m", "zerospace_models.setup", args.gateway_operation, "--root", str(root)]
        if args.codex_home:
            command.extend(["--codex-home", args.codex_home])
        if args.no_codex:
            command.append("--no-codex")
        if args.wait_health:
            command.extend(["--wait-health", str(args.wait_health)])
        return subprocess.run(command, stdin=subprocess.DEVNULL, check=False).returncode
    if args.command == "version":
        data, code = _version(root)
        status = "ok"
    elif args.command == "uninstall":
        data, code = _update_via_bootstrap(args.source, root, test_mode=test_mode,
            expected_manifest_sha256=args.expected_manifest_sha256, json_mode=args.json, uninstall=True)
        status = data["status"]
    elif args.command == "update":
        try:
            data, code = _update_via_bootstrap(args.source, root, test_mode=test_mode, repair_skills=args.repair_skills,
                expected_manifest_sha256=args.expected_manifest_sha256, json_mode=args.json, replace_host=args.replace_host_and_update)
        except InstallerError as exc:
            logger = EventLogger(root, _transaction_id())
            logger.finish_failure(exc)
            try:
                logger.emit("bootstrap", "failed", error_code=exc.code, error_component=exc.component)
            except OSError:
                pass
            raise
        status = data["status"]
    elif args.command == "audio":
        from .audio_setup import execute
        data, code = execute(root, args.locale if args.audio_operation == "setup" else None), 0
        status = "audio_ready" if args.audio_operation == "setup" else "audio_checked"
    elif args.command == "permission":
        from .permissions import execute as permission_execute
        data, code = permission_execute(root, args.permission_operation, args.target), 0
        status = "permission_requested" if args.permission_operation == "request" else "permission_status"
    elif args.command == "messaging" and args.messaging_component in {"send", "status", "read", "conversations"}:
        return _messaging_circuit(args, root)
    elif args.command == "doctor":
        return _doctor_command(args, root)
    elif args.command == "messaging":
        operation = args.reader_operation
        command_name = f"messaging {args.messaging_component} {operation}"
        try:
            if not args.json: fail("USAGE", component="messaging", phase="parse")
            if args.messaging_component == "reader" and operation == "status":
                data = channel_admin.installed_imessage_control(root, "reader-status")
            else:
                with TransactionLock(root.parent):
                    if pending_journals(root) or skills.repair_journal(root).exists():
                        fail("transaction_failed", component="transaction", phase="read")
                    data = channel_admin.installed_imessage_control(
                        root, "reader-recover", expected_checkpoint_sha256=args.expected_checkpoint_sha256,
                        suppress_pending=args.suppress_pending, expected_suppressed=args.expected_suppressed)
            payload = {"schema_version":1, "command":command_name, "ok":True, "status":"ok", "data":data, "warnings":[], "errors":[]}
            code = 0
        except InstallerError as exc:
            payload = {"schema_version":1,"command":command_name,"ok":False,"status":"error","data":{},"warnings":[],"errors":[{"code":exc.code,"component":"messaging","phase":operation}]}
            code = exc.exit_code
        print(json.dumps(payload,ensure_ascii=False,sort_keys=True,separators=(",",":")))
        return code
    elif args.command == "channel" and args.channel_operation == "people":
        if not args.json:
            fail("USAGE", component="channel", phase="parse", detail="channel commands require --json")
        fields = {key: getattr(args, key, None) for key in
                  ("people_operation", "authorization", "person", "name", "role", "channel", "identity", "account", "query", "primary",
                   "routine", "channels", "enabled", "link", "unlink", "grant", "withdraw")}
        if args.people_operation == "set-input":
            fields["enabled"] = args.enabled == "yes"
        outcome = channel_admin.installed_imessage_control(root, "access-people", overrides={
            "arguments": fields, "local_terminal": not os.environ.get("CODEX_THREAD_ID") and sys.stdin.isatty()})
        print(json.dumps({"command": "channel people " + args.people_operation, **outcome}, ensure_ascii=False))
        return 0 if outcome.get("ok") else 1
    elif args.command == "channel":
        operation = args.channel_operation
        try:
            if not args.json:
                fail("USAGE", component="channel", phase="parse", detail="channel commands require --json")
            from .app_host import lifetime_module
            context = lifetime_module().current()
            if args.channel == "imessage" and operation in {"enable", "send"} and context is not None:
                from .app_host import uses_minimal_host
                if uses_minimal_host(root):
                    from .permissions import execute as permission_execute
                    permission = permission_execute(root, "status", "messages")["permissions"][0]
                    granted = permission["state"] == "granted"
                else:
                    granted = getattr(context, "messages_automation_status", 0) == 0
                if not granted:
                    fail("NATIVE_PERMISSION_REQUIRED", component="imessage", phase=operation)
            callbacks = _channel_callbacks(root, test_mode)
            if operation == "reply-once":
                data = channel_admin.installed_imessage_control(root, "internal-reply-once",
                    overrides={"sender": os.environ.get("CODEX_THREAD_ID"), "channel": args.channel})
                code = 0 if data.get("status") == "armed" else 34
            elif getattr(args, "find", False) or getattr(args, "messages", False):
                if args.find == args.messages or args.history or args.session_id:
                    fail("USAGE", component="channel", phase="parse", detail="history read options")
                data, code = channel_admin.history_read_command(
                    root, args.channel, find=args.find, query=args.query, chat=args.chat, to=args.to, direction=args.direction,
                    before=args.before, after=args.after, limit=args.limit, cursor=args.cursor)
            elif getattr(args, "history", False) or getattr(args, "clear", False):
                if (not getattr(args, "history", False) or args.channel != "whatsapp" or args.session_id
                        or (operation == "status") == getattr(args, "clear", False)):
                    fail("USAGE", component="channel", phase="parse", detail="history options")
                history_operation = "history-status" if operation == "status" else "history-clear"
                data, code = channel_admin.history_command(root, history_operation, **callbacks)
                data["scope"] = "history"
            elif operation in {"send", "delivery"}:
                target = None
                if operation == "send":
                    target = {"to": args.to} if args.to is not None else {"chat": args.chat} if args.chat is not None else None
                data, code = channel_admin.explicit_command(root, operation, channel=args.channel,
                    request_id=args.request_id, thread_id=args.thread_id, text=getattr(args,"text", ""),
                    attachments=getattr(args,"attachment", []),
                    target=target,
                    **callbacks)
            elif operation == "binding":
                data, code = channel_admin.binding_command(root, identity=args.identity)
            elif operation == "card":
                data, code = channel_admin.card_command(root, channel=args.channel, thread_id=args.thread_id)
            elif operation in {"identities", "destination"}:
                data, code = channel_admin.destination_command(root, operation,
                    proactive_recipient=getattr(args, "proactive_recipient", None), clear_proactive_recipient=getattr(args, "clear_proactive_recipient", False),
                    self_aliases=getattr(args, "self_alias", None))
            elif args.channel == "imessage":
                if getattr(args, "session_id", None):
                    fail("USAGE", component="imessage", phase="parse", detail="session applies only to WhatsApp")
                data, code = channel_admin.imessage_command(root, operation,
                    message_id=getattr(args, "message_id", None), decision=getattr(args,"decision", None),
                    expected_token=getattr(args,"expected_token", None), **callbacks)
            else:
                data, code = channel_admin.public_command(root, operation, session_id=args.session_id, **callbacks)
            status = data.pop("status", data.get("pairing_state", "ok"))
            error_code = data.get("error_code")
            if code != 0 and not error_code:
                error_code = {
                    "expired": "PAIRING_EXPIRED",
                    "cancelled": "PAIRING_CANCELLED",
                    "error": "PAIRING_FAILED",
                    "cleanup_failed": "PAIRING_CLEANUP_FAILED",
                    "remote_uncertain": "REMOTE_UNCERTAIN",
                }.get(status, "pairing_not_ready")
            payload = {
                "schema_version": 1,
                "command": f"channel {operation} {args.channel}",
                "ok": code == 0,
                "status": status,
                "data": data,
                "warnings": [],
                "errors": [] if code == 0 else [{"code": error_code, "component": args.channel, "phase": operation}],
            }
        except InstallerError as exc:
            code = exc.exit_code
            errors = [{"code": exc.code, "component": exc.component, "phase": exc.phase}]
            reason = channel_admin.public_error_reason(exc)
            if reason is not None:
                errors[0]["reason"] = reason
            if exc.code == "ENABLE_FAILED" and exc.phase == "rollback":
                rollback_components = [
                    item for item in exc.detail.split(",")
                    if item in {"launchagents", "messaging.toml"}
                ]
                if not rollback_components and exc.component in {"launchagents", "messaging.toml"}:
                    rollback_components = [exc.component]
                errors = [{"code": "ENABLE_FAILED", "component": args.channel, "phase": "activation"}]
                errors.extend(
                    {"code": "ENABLE_FAILED", "component": component, "phase": "rollback"}
                    for component in rollback_components
                )
            if exc.activation_error is not None:
                original = exc.activation_error
                errors[0] = {'code': original.code, 'component': original.component, 'phase': original.phase}
                reason = channel_admin.public_error_reason(original)
                if reason is not None:
                    errors[0]['reason'] = reason
                if type(original.child_exit) is int and -255 <= original.child_exit <= 255:
                    errors[0]['child_exit'] = original.child_exit
            if args.channel == "whatsapp":
                errors[0]["source"] = "zerospace"
                diagnostic = (exc.activation_error or exc).diagnostic
                if diagnostic and diagnostic.get("source") == "baileys":
                    errors[0]["connector_error"] = diagnostic
            if type(exc.restored) is bool:
                errors[0]['restored'] = exc.restored
            uncertain_id = (exc.diagnostic or {}).get("publication_request_id")
            publication_unconfirmed = (operation == "send" and exc.code == "NATIVE_CLEANUP_UNCONFIRMED"
                                       and isinstance(uncertain_id, str) and uncertain_id == args.request_id)
            payload = {
                "schema_version": 1,
                "command": f"channel {operation} {args.channel}",
                "ok": False,
                "status": "publication_unconfirmed" if publication_unconfirmed else "error",
                "data": {"request_id": uncertain_id, "channel": args.channel,
                         "error_code": "publication_unconfirmed"} if publication_unconfirmed else {},
                "warnings": [],
                "errors": errors,
            }
        print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
        return code
    else:
        return _pair(root, args.json)
    if args.json:
        print(json.dumps({"schema_version": 1, "command": args.command, "ok": code == 0, "status": status, "data": data, "warnings": [], "errors": []}, sort_keys=True, separators=(",", ":")))
    else:
        _print_human(args.command, data)
    return code


def _emit_inspection(command: str, data: dict, code: int, *, human: bool = False) -> None:
    codes = data.get("error_codes", [data["error_code"]] if "error_code" in data else [])
    errors = codes if command in {"status", "doctor"} else [{"code": c, "component": "local_state", "phase": "inspection", "detail": ""} for c in codes]
    if human:
        print(data["status"])
    else:
        print(json.dumps({"schema_version": 1, "command": command, "ok": code == 0,
            "status": data["status"], "data": data, "warnings": data.get("warnings", []), "errors": errors}, sort_keys=True, separators=(",", ":")))


def _completed_removal_receipts(root: Path, pin: str, present, *, required: bool) -> list[str]:
    from .app_host import host_exclusive, latest_removal_receipt
    paths = sorted(root.parent.glob(".ZeroSpace.uninstall-receipt.*.json"))
    if not paths:
        if required: fail("HOST_PRODUCT_MISMATCH", component="receipt", phase="removal")
        return []
    with host_exclusive(root):
        name, receipt = latest_removal_receipt(root, paths)
        if receipt["executor_manifest_sha256"] != pin:
            if required: fail("HOST_PRODUCT_MISMATCH", component="receipt", phase="removal")
            return []
        if present(20.0) or Transaction.cleanup_evidence(root) != receipt["cleanup_evidence"]:
            fail("UNINSTALL_INCOMPLETE", component="launchagents", phase="removal")
        for row in receipt["removed_entries"]:
            if any(os.path.lexists(row[key]) for key in ("destination", "backup")):
                fail("RESIDUE_CONFLICT", component=row["role"], phase="removal")
            if row["role"].endswith(KEEP_AWAKE_LABEL):
                from .update_checks import keep_awake
                keep_awake(root, "verify_removed", enabled=True)
        inventory = root.parent / f".ZeroSpace.uninstall-inventory.{receipt['transaction_id']}.json"
        if os.path.lexists(inventory):
            fail("UNINSTALL_INCOMPLETE", component="cleanup-inventory", phase="removal")
    return [name]


def recover_native(root: Path, pin: str, *, source: Path | None = None) -> dict:
    """Explicit recovery of existing closed native journals, from authenticated external code."""
    from .app_host import require_external_executor, lifetime_module, validate_output_diagnostic, archive_output_diagnostic
    require_external_executor(root)
    if not root.is_dir():
        fail("NATIVE_OWNER_UNCERTAIN", component="root", phase="recovery")
    with TransactionLock(root.parent):
        journals = pending_journals(root)
        diagnostics = sorted(root.parent.glob(".ZeroSpace.install-output-unconfirmed.*"))
        if len(diagnostics) > 32: fail("NATIVE_RECOVERY_REQUIRED", component="output", phase="recovery")
        for path in diagnostics: validate_output_diagnostic(root, path, source, pin)
        # Validate the entire admission set before the first journal has effects.
        for journal in journals:
            try:
                payload = Transaction.read_native_journal(journal)
            except lifetime_module().NativeProtocolError:
                fail("restore_failed", component="journal", phase="recovery")
            Transaction.validate_native_journal(root, journal, payload)
            if payload["target_manifest_sha256"] != pin:
                fail("RELEASE_TRUST_MISMATCH", component="journal", phase="recovery")
            if payload["operation"] == "native_prepare" and _list_jobs_present(root, test_mode=_test_mode()):
                fail("NATIVE_OWNER_UNCERTAIN", component="launchagents", phase="prepare-recovery")
        recovered_runs = _recover_native_runs(root, test_mode=_test_mode(), explicit=True)
        recover_pending(root, removal_pin=pin, list_running=lambda: _list_running_labels(test_mode=_test_mode(), root=root),
            list_present=lambda timeout: _list_jobs_present(root, test_mode=_test_mode(), timeout=timeout),
            stop_label=lambda label, timeout=20.0: _stop_label(label, test_mode=_test_mode(), timeout=timeout, root=root),
            start_label=lambda label, timeout=20.0: _start_label(label, test_mode=_test_mode(), timeout=timeout),
            activation_preflight=lambda: None, restored_preflight=lambda: None)
        archives = [archive_output_diagnostic(root, path, source, pin,
            list_present=lambda timeout: _list_jobs_present(root, test_mode=_test_mode(), timeout=timeout)) for path in diagnostics]
        native_receipt = root / "config/native-app.json"
        if not journals and not diagnostics and not native_receipt.exists() and not native_receipt.is_symlink():
            _completed_removal_receipts(root, pin,
                lambda timeout: _list_jobs_present(root, test_mode=_test_mode(), timeout=timeout), required=False)
    return {"status": "RECOVERED" if journals or diagnostics or recovered_runs else "NO_PENDING_RECOVERY",
            "recovered_journals": [p.name for p in journals], "archived_output_diagnostics": archives,
            "recovered_runs": recovered_runs, **_retirement_report(root)}


def uninstall_native(root: Path, manifest, pin: str) -> dict:
    from .app_host import (require_external_executor, require_confirmed_install_output, lifetime_module,
        validate_prepared_receipt, installed_pair, validate_job_plist, keep_awake_label, validate_keep_awake_plist,
        MINIMAL_HOST_VERSION)
    from .transaction import _removal_paths
    require_external_executor(root); require_confirmed_install_output(root)
    if not root.is_dir() or root.is_symlink(): fail("NATIVE_OWNER_UNCERTAIN", component="root", phase="removal")
    test_mode = _test_mode()
    present = lambda timeout: _list_jobs_present(root, test_mode=test_mode, timeout=timeout)
    with TransactionLock(root.parent):
        if pending_journals(root) or skills.repair_journal(root).exists():
            fail("NATIVE_RECOVERY_REQUIRED", component="journal", phase="removal")
        channel_admin.assert_pairing_idle_for_transaction(root, recover_dead=False)
        receipt_path = root / "config/native-app.json"
        if not receipt_path.exists() and not receipt_path.is_symlink():
            receipts = _completed_removal_receipts(root, pin, present, required=True)
            transaction_id = receipts[0].removeprefix(".ZeroSpace.uninstall-receipt.").removesuffix(".json")
            return {"status":"UNINSTALLED", "removal_receipts":receipts, **_retirement_report(root, transaction_id),
                    "preserved_paths":[str(root / name) for name in ("config", "state", "models")]}
        raw = lifetime_module()._private_json(receipt_path)
        metadata_path = root / "config/installed-release.json"
        if raw.get("status") == "installed":
            predecessor = {"kind":"installed", "pair":installed_pair(root), "prepared_receipt":None}
        else:
            prepared = validate_prepared_receipt(root)
            if metadata_path.exists() or metadata_path.is_symlink():
                pair = installed_pair(root)
                if pair["launch_mode"] != "legacy": fail("HOST_PRODUCT_MISMATCH", component="launcher", phase="removal")
                predecessor = {"kind":"prepared_over_legacy", "pair":pair, "prepared_receipt":prepared}
            else:
                if any((root / name).exists() or (root / name).is_symlink() for name in ("app", "bin", "toolchain")):
                    fail("HOST_PRODUCT_MISMATCH", component="product", phase="removal")
                predecessor = {"kind":"prepared_first", "pair":None, "prepared_receipt":prepared}
        labels = [] if predecessor["kind"] == "prepared_first" else [
            label for label in _managed_labels(test_mode=test_mode)
            if raw["host_version"] == MINIMAL_HOST_VERSION or not label.endswith(RESIDENT_LABEL)]
        roles = ["APP", "native_receipt"]
        if labels: roles += ["app", "bin", "toolchain", "installed_metadata"]
        from . import panel
        if panel.verify(root, predecessor["pair"], allow_missing=True):
            roles.append("PANEL")
        tx = _transaction_id()
        keep_awake_role = "plist:" + keep_awake_label()
        if labels and _keep_awake_path(test_mode=test_mode).exists():
            validate_keep_awake_plist(_keep_awake_path(test_mode=test_mode))
            roles.append(keep_awake_role)
        for label in labels:
            path, _, _ = _removal_paths(root, tx, "plist:" + label)
            if path.exists() or path.is_symlink():
                validate_job_plist(root, label, path, native=predecessor["kind"] == "installed")
                roles.append("plist:" + label)
        rows = []
        for role in sorted(roles):
            destination, backup, kind = _removal_paths(root, tx, role)
            if role in {"app", "bin", "toolchain"}:
                digest = predecessor["pair"]["installed_components"][role]["sha256"]
            else:
                digest = tree_digest(destination) if kind == "directory" else sha256_file(destination)
            rows.append({"role":role, "destination":str(destination), "backup":str(backup), "kind":kind, "sha256":digest})
        _check_relay_retirement(root)
        metadata = read_metadata(root) if predecessor["pair"] else {}
        kept_links = skills.kept_links_on_uninstall(metadata)
        gateway = not test_mode and (root / "app/model-gateway").is_dir()
        if gateway and metadata.get("manifest_sha256") != pin:
            # A different authenticated bootstrap may be removing an older
            # installation. Check its CLI before stopping jobs or opening a journal.
            try:
                help_result = subprocess.run([*_gateway_command(root), "--help"], stdin=subprocess.DEVNULL,
                                             capture_output=True, timeout=10, check=False)
                compatible = help_result.returncode == 0 and b"release-profile" in help_result.stdout
            except (OSError, subprocess.SubprocessError):
                compatible = False
            if not compatible:
                fail("update_incompatible", component="model-gateway", phase="preflight",
                     detail="Update to a release with release-profile support before uninstalling with this bootstrap.")
        def fault(step):
            if test_mode and os.environ.get("ZEROSPACE_TEST_KILL_AT") == step: os.kill(os.getpid(), signal.SIGKILL)
            if test_mode and os.environ.get("ZEROSPACE_TEST_FAULT_AT") == step:
                fail("transaction_failed", component="test-fault", phase="transaction", detail=step)
        transaction = Transaction(root, tx, manifest.release_id, operation="native_uninstall", target_manifest_sha256=pin, fault=fault)
        registrations = transaction.uninstall(predecessor, rows, managed_labels=labels,
            retire=lambda: _retire_integrations(transaction, gateway=gateway, awake=keep_awake_role in roles, metadata=metadata),
            list_running=lambda: _list_running_labels(test_mode=test_mode, root=root), list_present=present,
            stop_label=lambda label, timeout=20.0: _stop_label(label, test_mode=test_mode, timeout=timeout, root=root),
            start_label=lambda label: _start_label(label, test_mode=test_mode))
        return {"status":"UNINSTALLED", "transaction_id":tx, "removal_receipt":transaction.removal_receipt_path().name,
                "registrations":registrations, **_retirement_report(root, tx),
                "preserved_paths":[*(str(root / name) for name in ("config", "state", "models")), *kept_links]}


def _gateway_command(root):
    return [str(root / "app/venv/bin/python"), "-B", "-X", "pycache_prefix=/dev/null", "-I", "-m",
            "zerospace_models.setup"]


def _release_gateway(root):
    command = [*_gateway_command(root), "release-profile", "--root", str(root)]
    picker = _read_json_object(root / "state/model-gateway/picker.json")
    if picker and isinstance(picker.get("codex_home"), str):
        command.extend(["--codex-home", picker["codex_home"]])
    try:
        process = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=False)
        reply = json.loads(process.stdout)
        if (not process.returncode and isinstance(reply, dict) and reply.get("ok") is True
                and reply.get("status") == "released" and reply.get("data", {}).get("status") == "released"):
            return {"status": "RELEASED"}
    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        pass
    fail("transaction_failed", component="model-gateway", phase="removal", detail="profile_release_unconfirmed")


def _retirement_owner(root, name, *, retired=False):
    """Compare identities without recording profile contents or contact details."""
    from .update_recovery import _private
    from .metadata import canonical_json
    path, keys = {
        "gateway": ("model-gateway/picker.json", ("codex_home",)),
        "workspace": ("workspace/project.json", ("instance_id", "workspace_root", "project_id", "thread_id")),
        "relay": ("codex-relay/relay.json", ("relayThreadId", "registration")),
    }[name]
    try:
        row = _private(root, root / "state" / path)
    except FileNotFoundError:
        return None
    if retired and name == "workspace":
        history = row.get("previous_registrations")
        if (not isinstance(history, list) or not history or not isinstance(history[-1], dict)
                or row.get("project_id") or row.get("thread_id")):
            return None
        row = {**row, "project_id": history[-1].get("project_id"), "thread_id": history[-1].get("thread_id")}
    return hashlib.sha256(canonical_json({key: row.get(key) for key in keys})).hexdigest()


def _retire_integrations(transaction, *, gateway, awake, metadata):
    """Bind external intents to PREPARED without extending the signed host's journal schema."""
    from . import update_recovery as recovery
    from .update_checks import keep_awake
    root, tx = transaction.root, transaction.transaction_id
    if "skill" in metadata:
        recovery.archive_input(root / "config/installed-release.json", root / "state/installer/incidents" / tx / "config")
    names = (["gateway"] if gateway else []) + ["workspace", "relay"]
    owners = {name: _retirement_owner(root, name) for name in names}
    state = recovery.load(root)
    previous = state.get("retirement", {})
    pin = transaction.payload["target_manifest_sha256"]
    product = metadata.get("transaction_id")
    resume = previous.get("phase") == "reconcile"
    if not resume and not gateway and not awake and not any(owners.values()) and not (root / "app/codex-relay").exists():
        return {"status": "NO_REGISTRATION", "relay": {"status": "NO_REGISTRATION", "local_removed": True}}
    steps = {name: {"before": value, "status": "planned"} for name, value in owners.items()}
    if resume:
        if (previous.get("pin") != pin or previous.get("product") != product or
                set(previous["steps"]) != set(names) | ({"keep_awake"} if awake else set())):
            fail("NATIVE_OWNER_UNCERTAIN", component="retirement", phase="resume")
        for name, owner in owners.items():
            old = previous["steps"][name]
            # An acknowledged effect can precede recording its result. Do not
            # switch to a default profile once the original picker is detached.
            if name == "gateway" and owner is None and old["before"]:
                try:
                    released = recovery._private(root, root / "state/model-gateway/setup-state.json")
                except FileNotFoundError:
                    released = {}
                if (old["status"] not in {"RELEASED", "in_progress"} or released.get("status") != "released"
                        or released.get("released_owner") != old["before"]):
                    fail("NATIVE_OWNER_UNCERTAIN", component=name, phase="resume")
                steps[name].update(status="RELEASED", before=old["before"], after=None)
            elif owner != old.get("after", old["before"]):
                if not (name == "workspace" and old["status"] == "in_progress" and old["before"]
                        and _retirement_owner(root, name, retired=True) == old["before"]):
                    fail("NATIVE_OWNER_UNCERTAIN", component=name, phase="resume")
        evidence = root / "state/installer/incidents" / tx / "retirement.json"
        skills.safe_path(evidence.parent)
        evidence.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        atomic_write_json(evidence, previous, overwrite=False)
    if awake:
        steps["keep_awake"] = {"before": keep_awake(root, "inspect", enabled=True), "status": "planned"}
    record = {"attempt": previous["attempt"] if resume else tx, "transaction_id": tx, "pin": pin,
              "product": product, "operation_id": transaction.payload["operation_id"],
              "phase": "retiring", "steps": steps}
    state["retirement"] = record
    recovery.save(root, state)
    transaction._record("RETIREMENT_STARTED")

    def step(name, operation):
        row = steps[name]
        if name != "keep_awake" and _retirement_owner(root, name) != row["before"]:
            fail("NATIVE_OWNER_UNCERTAIN", component=name, phase="removal")
        row["status"] = "in_progress"
        recovery.save(root, state)
        if transaction.fault:
            transaction.fault("INTENT_RETIRE_" + name)
        outcome = operation(root)
        if transaction.fault:
            transaction.fault("EFFECT_RETIRE_" + name)
        row["after"] = False if name == "keep_awake" else _retirement_owner(root, name)
        row["status"] = outcome.get("status", "PENDING")
        recovery.save(root, state)
        if transaction.fault:
            transaction.fault("RETIRED_" + name)
        return outcome

    if awake:
        def stop_awake(root):
            keep_awake(root, "stop", enabled=True)
            return {"status": "STOPPED"}
        step("keep_awake", stop_awake)
    if gateway and steps["gateway"]["status"] != "RELEASED":
        step("gateway", _release_gateway)
    result = _retire_registrations(root, step=step)
    transaction._record("RETIREMENT_RECORDED")
    return result


def _retirement_report(root, tx=None, *, state=None):
    from . import update_recovery as recovery
    record = (recovery.load(root) if state is None else state).get("retirement", {})
    if not record or (tx and tx != record.get("transaction_id")):
        return {}
    pending = [name for name, row in record["steps"].items()
               if row["status"] in {"PENDING", "REFUSED", "in_progress", "planned"}]
    removed = record["phase"] == "removed"
    return {"retirement": {"attempt": record["attempt"], "transaction_id": record["transaction_id"],
                           "phase": record["phase"], "pending": pending, "external_complete": removed and not pending,
                           "next_action": ("Review pending registrations." if pending else None) if removed else
                                          "Review ownership and use the original pinned uninstaller.",
                           "steps": {name: row["status"] for name, row in record["steps"].items()}}}


def _reconcile_retirement(transaction, *, committed):
    """Never replay an uncertain external RPC as an effect of generic recovery."""
    from . import update_recovery as recovery
    from .update_checks import keep_awake
    root = transaction.root
    state = recovery.load(root)
    record = state.get("retirement", {})
    if ("RETIREMENT_STARTED" not in transaction.payload["completed_steps"]
            and record.get("transaction_id") != transaction.transaction_id):
        return
    if (record.get("transaction_id") != transaction.transaction_id
            or record.get("pin") != transaction.payload["target_manifest_sha256"]
            or record.get("operation_id") != transaction.payload["operation_id"]):
        fail("NATIVE_OWNER_UNCERTAIN", component="retirement", phase="recovery")
    steps = record["steps"]
    from .app_host import keep_awake_label
    has_awake = any(row["role"] == "plist:" + keep_awake_label() for row in transaction.payload["removed_entries"])
    if ("keep_awake" in steps) != has_awake:
        fail("NATIVE_OWNER_UNCERTAIN", component="keep_awake", phase="recovery")
    if committed:
        if "RETIREMENT_RECORDED" not in transaction.payload["completed_steps"]:
            fail("UNINSTALL_INCOMPLETE", component="retirement", phase="recovery")
        if "keep_awake" in steps:
            keep_awake(root, "verify_removed", enabled=True)
        record["phase"] = "removed"
    else:
        awake = steps.get("keep_awake", {})
        if awake.get("before") is True and awake.get("status") in {"in_progress", "STOPPED"}:
            keep_awake(root, "restore", enabled=True)
            awake["status"] = "restored"
        # Rollback of files cannot unarchive an external thread. Keep the
        # original attempt for an explicit, same-pin uninstall after review.
        record["phase"] = "reconcile"
        for name, row in steps.items():
            if name != "keep_awake" and row["status"] == "in_progress":
                row["observed_after_interruption"] = _retirement_owner(root, name)
    recovery.save(root, state)


def _check_relay_retirement(root: Path) -> None:
    from . import codex_relay
    preflight = codex_relay.preflight_retire(root)
    if preflight.get('status') == 'PENDING':
        fail("transaction_failed", component="codex-relay", phase="removal", detail=preflight.get('reason', 'retirement_pending'))


def _retire_registrations(root: Path, *, step=None) -> dict[str, Any]:
    """Before the application is removed (its Codex client is part of it): drop this installation's project and conversation.
    Documents are never touched. An unreachable Codex does not block the removal; the identities stay recorded and a
    later installation reuses or retires them. A Test that could not give the channels back stops the removal."""
    from . import workspace_project, codex_relay
    _check_relay_retirement(root)
    def workspace(root):
        try:
            return workspace_project.retire_installation(root)
        except Exception as exc:
            return {"status": "PENDING", "reason": "retirement_failed", "error": type(exc).__name__}

    result = step("workspace", workspace) if step else workspace(root)
    if (result.get("status") == "REFUSED" or (result.get("status") == "PENDING" and result.get("reason") in
            {"production_not_restored", "destination_unavailable", "recovery_required", "identity_unconfirmed",
             "archive_history_search_limit"})):
        fail("transaction_failed", component="destination", phase="removal", detail=result["reason"])
    relay = step("relay", codex_relay.retire) if step else codex_relay.retire(root)
    if relay.get("status") == "PENDING" and not relay.get("local_removed"):
        fail("transaction_failed", component="codex-relay", phase="removal", detail=relay.get("reason", "retirement_pending"))
    return {**result, "relay": relay}


def _main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        if argv[:1] == ["update-worker"] and len(argv) in (4, 5):
            from .updater import execute
            test_mode = _test_mode()
            root = _root(argv[1], test_mode=test_mode) if test_mode else _root(None, test_mode=False)
            if str(root) != argv[1]:
                fail("path_invalid", component="update", phase="handoff")
            execute(root, argv[2], argv[3], test_mode=test_mode, delay_seconds=_nonnegative_seconds(argv[4]) if len(argv) == 5 else 0)
            return 0
        if argv and argv[0] == "cli":
            return run_cli(argv[1:])
        parser = argparse.ArgumentParser(prog="zerospace-installer")
        parser.add_argument("command", choices=["install", "update", "check", "status", "doctor", "recover", "uninstall", "preflight", "prepare-native"])
        parser.add_argument("--source")
        parser.add_argument("--root")
        parser.add_argument("--phase", choices=["artifacts", "activation"])
        parser.add_argument("--repair-skills", action="store_true")
        parser.add_argument("--expected-manifest-sha256")
        parser.add_argument("--manifest-snapshot", type=Path, help=argparse.SUPPRESS)
        parser.add_argument("--replace-host-and-update", action="store_true")
        parser.add_argument("--audio-locale", help=argparse.SUPPRESS)
        parser.add_argument("--providers", nargs="+", choices=("codex", "claude"), help=argparse.SUPPRESS)
        parser.add_argument("--human", action="store_true", help=argparse.SUPPRESS)
        args = parser.parse_args(argv)
        if args.audio_locale is not None and (args.command not in {"install", "update"} or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", args.audio_locale)):
            fail("USAGE", component="installer", phase="parse")
        if args.providers is not None and (args.command not in {"install", "update"} or len(set(args.providers)) != len(args.providers)):
            fail("USAGE", component="providers", phase="parse")
        test_mode = _test_mode()
        root = _root(args.root, test_mode=test_mode)
        if args.command in {"install", "update"}:
            args.command = _install_operation(root)
        if args.command == "install":
            _check_install_providers(args.providers)
        if args.command in {"status", "doctor", "check"}:
            from .app_host import inspect_local
            if args.phase or args.repair_skills or args.replace_host_and_update:
                fail("USAGE", component="installer", phase="parse")
            data, code = inspect_local(root, source=_safe_release_source(args.source) if args.source else None,
                check=args.command == "check", expected_manifest_sha256=args.expected_manifest_sha256,
                manifest_snapshot=args.manifest_snapshot)
            _emit_inspection(args.command, data, code, human=args.human)
            return code
        if args.command == "preflight":
            if args.phase is None:
                fail("USAGE", component="preflight", phase="parse")
            _phase_preflight(root, args.phase, test_mode=test_mode)
            print(json.dumps({"schema_version": 1, "command": "preflight", "phase": args.phase, "ok": True, "status": "ready", "data": {}, "warnings": [], "errors": []}, sort_keys=True, separators=(",", ":")))
            return 0
        if not args.source or args.phase is not None:
            fail("USAGE", component="installer", phase="parse")
        if args.command in {"recover", "uninstall"}:
            if args.repair_skills or args.replace_host_and_update:
                fail("USAGE", component="installer", phase="parse")
            from .app_host import authenticated_manifest
            source = _safe_release_source(args.source)
            manifest, _ = authenticated_manifest(source, args.expected_manifest_sha256, args.manifest_snapshot)
            _ensure_manifest_eligibility(manifest, test_mode=test_mode)
            data = recover_native(root, args.expected_manifest_sha256, source=source) if args.command == "recover" else uninstall_native(root, manifest, args.expected_manifest_sha256)
            code = 0
        elif args.command == "prepare-native":
            from .app_host import authenticated_manifest, prepare_native_app
            source = _safe_release_source(args.source)
            manifest, payload = authenticated_manifest(source, args.expected_manifest_sha256, args.manifest_snapshot)
            _ensure_manifest_eligibility(manifest, test_mode=test_mode)
            data = prepare_native_app(source, manifest, payload, root, args.expected_manifest_sha256, test_mode=test_mode)
            code = 0
        else:
            data, code = install_or_update(args.source, root, check_only=args.command == "check", repair_skills=args.repair_skills,
                expected_manifest_sha256=args.expected_manifest_sha256, manifest_snapshot=args.manifest_snapshot,
                replace_host=args.replace_host_and_update, audio_locale=args.audio_locale, providers=args.providers, operation=args.command)
        if args.human:
            _print_human(args.command, data)
        else:
            print(json.dumps({"schema_version": 1, "command": args.command, "ok": code == 0, "status": data["status"], "data": data, "warnings": [], "errors": []}, sort_keys=True, separators=(",", ":")))
        return code
    except InstallerError as exc:
        if argv and argv[0] == "cli" and "pair" in argv and "whatsapp" in argv and "--json" in argv:
            print("zerospace pair whatsapp requires an interactive TTY and does not support --json", file=sys.stderr)
            return exc.exit_code
        payload = {"schema_version": 1, "command": argv[0] if argv else "installer", "ok": False, "status": "error", "data": {}, "warnings": [], "errors": [{"code": exc.code, "component": exc.component, "phase": exc.phase, "detail": exc.detail}]}
        print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
        return exc.exit_code


def main(argv: list[str] | None = None) -> int:
    from .app_host import run_entry
    return run_entry(argv)
