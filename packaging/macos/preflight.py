#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import io
import json
import os
from email.parser import Parser
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import tomllib
import wave
import zipfile


SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1]
VERSIONS_PATH = SCRIPT_DIR / "versions.env"
TEST_VARIABLES = {
    "ZEROSPACE_TEST_ROOT",
    "ZEROSPACE_TEST_LAUNCHCTL",
    "ZEROSPACE_TEST_LAUNCH_AGENTS_DIR",
    "ZEROSPACE_TEST_LABEL_PREFIX",
    "ZEROSPACE_TEST_RELAY_PROBE",
    "ZEROSPACE_TEST_APP_SERVER_PROBE",
    "ZEROSPACE_TEST_PYTHON",
    "ZEROSPACE_TEST_NODE",
    "ZEROSPACE_TEST_NPM",
    "ZEROSPACE_TEST_FFMPEG",
    "ZEROSPACE_TEST_MODEL_SOURCE",
}


def _versions() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in VERSIONS_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or not key or not value:
            raise ValueError("versions_manifest_invalid")
        values[key] = value
    return values


def _absolute(value: str | None) -> bool:
    return isinstance(value, str) and bool(value.strip()) and Path(value).is_absolute()


def _test_mode() -> tuple[bool, list[str]]:
    mode = os.environ.get("ZEROSPACE_INSTALL_TEST_MODE")
    present = sorted(name for name in os.environ if name.startswith("ZEROSPACE_TEST_"))
    if mode == "1":
        missing = sorted(name for name in TEST_VARIABLES if not os.environ.get(name, "").strip())
        if missing:
            return True, ["test_hook_missing"]
        unexpected = sorted(name for name in present if name not in TEST_VARIABLES)
        if unexpected:
            return True, ["test_hook_invalid"]
        if not _absolute(os.environ.get("ZEROSPACE_TEST_ROOT")) or not _absolute(os.environ.get("ZEROSPACE_TEST_LAUNCH_AGENTS_DIR")):
            return True, ["test_hook_invalid"]
        if not os.environ["ZEROSPACE_TEST_LABEL_PREFIX"].startswith("test."):
            return True, ["test_hook_invalid"]
        for directory_name in ("ZEROSPACE_TEST_ROOT", "ZEROSPACE_TEST_LAUNCH_AGENTS_DIR", "ZEROSPACE_TEST_MODEL_SOURCE"):
            directory = Path(os.environ[directory_name])
            if not directory.is_absolute() or not directory.is_dir() or directory.is_symlink():
                return True, ["test_hook_invalid"]
        for name in TEST_VARIABLES - {
            "ZEROSPACE_TEST_ROOT",
            "ZEROSPACE_TEST_LAUNCH_AGENTS_DIR",
            "ZEROSPACE_TEST_LABEL_PREFIX",
            "ZEROSPACE_TEST_MODEL_SOURCE",
        }:
            executable = Path(os.environ[name])
            if not executable.is_absolute() or not executable.is_file() or not os.access(executable, os.X_OK):
                return True, ["test_hook_invalid"]
        return True, []
    if present:
        return False, ["test_hook_forbidden"]
    if mode not in {None, ""}:
        return False, ["test_hook_invalid"]
    return False, []


def _root_from_args(argv: list[str], test_mode: bool) -> tuple[Path | None, str | None]:
    if len(argv) > 2 or (argv and argv[0] != "--root"):
        return None, "usage_invalid"
    raw_root = argv[1] if argv else os.path.join(os.path.expanduser("~"), "Library", "Application Support", "ZeroSpace")
    if not _absolute(raw_root):
        return None, "path_invalid"
    root = Path(raw_root).expanduser()
    if root == Path(root.anchor) or root == Path(os.path.expanduser("~")):
        return None, "path_invalid"
    if test_mode and root.resolve(strict=False) != Path(os.environ["ZEROSPACE_TEST_ROOT"]).resolve(strict=False):
        return None, "test_hook_invalid"
    try:
        if root.exists() and root.is_symlink():
            return None, "path_symlink"
    except OSError:
        return None, "path_invalid"
    return root, None


def _process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class Report:
    def __init__(self, command: str, phase: str | None, root: Path) -> None:
        self.payload = {
            "schema_version": 1,
            "command": command,
            "phase": phase,
            "ok": True,
            "status": "ready",
            "root": str(root),
            "checks": [],
            "warnings": [],
            "errors": [],
        }

    def add(self, check_id: str, status: str, code: str, detail: str) -> None:
        self.payload["checks"].append({"id": check_id, "status": status, "code": code, "detail": detail})
        if status == "warning":
            self.payload["warnings"].append(code)
        elif status == "error":
            self.payload["errors"].append(code)
            self.payload["ok"] = False
            self.payload["status"] = "error"
        elif status == "warning" and self.payload["status"] == "ready":
            self.payload["status"] = "warning"

    def finish(self) -> int:
        errors = self.payload["errors"]
        if errors:
            order = {
                "usage_invalid": 2, "path_invalid": 3, "path_symlink": 3, "directory_permissions_invalid": 3,
                "unsupported_platform": 4, "dependency_invalid": 4, "build_backend_invalid": 4, "project_wheel_invalid": 4, "build_backend_bootstrap_failed": 4, "project_wheel_build_failed": 4, "lockfile_invalid": 4, "model_invalid": 5, "auth_missing": 6,
                "auth_corrupt": 6, "unexpected_live_owner": 7, "lock_corrupt": 7, "service_not_running": 7,
                "relay_not_ready": 8, "capability_not_ready": 8, "transaction_failed": 9,
            }
            return min(order.get(code, 4) for code in errors)
        if self.payload["warnings"]:
            self.payload["status"] = "warning"
        return 0


def _run_probe(executable: str, args: list[str] | None = None) -> bool:
    try:
        completed = subprocess.run([executable, *(args or [])], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def _ffmpeg_probe(executable: str, root: Path) -> bool:
    del root
    try:
        command = [
            executable,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo",
            "-t",
            "0.05",
            "-ar",
            "16000",
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            "-f",
            "wav",
            "-y",
            "-",
        ]
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20, check=False)
        if result.returncode != 0:
            return False
        with wave.open(io.BytesIO(result.stdout), "rb") as audio:
            return (
                audio.getframerate() == 16000
                and audio.getnchannels() == 1
                and audio.getsampwidth() == 2
                and audio.getnframes() > 0
            )
    except (OSError, EOFError, wave.Error, subprocess.SubprocessError):
        return False


def _check_platform(report: Report, test_mode: bool) -> None:
    if test_mode:
        report.add("platform", "pass", "platform_test_hook", "platform validation isolated by test hooks")
        return
    try:
        architecture = subprocess.run(["/usr/bin/uname", "-m"], capture_output=True, text=True, timeout=5, check=False).stdout.strip()
        version = subprocess.run(["/usr/bin/sw_vers", "-productVersion"], capture_output=True, text=True, timeout=5, check=False).stdout.strip()
        version_parts = tuple(int(part) for part in version.split(".")[:2])
        valid = architecture == "arm64" and version_parts >= (14, 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        valid = False
    report.add("platform", "pass" if valid else "error", "platform_ready" if valid else "unsupported_platform", "supported macOS platform validated" if valid else "arm64 macOS 14 or newer is required")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _project_metadata_valid(metadata_text: str) -> bool:
    try:
        metadata = Parser().parsestr(metadata_text)
    except (TypeError, ValueError):
        return False
    return (
        metadata.get("Name") == "zerospace-connect"
        and metadata.get("Version") == "0.1.0"
        and metadata.get("Requires-Python") == "==3.13.15"
    )


def _project_wheel_valid(path: Path, checkout: Path, staging: Path) -> bool:
    if path.name != "zerospace_connect-0.1.0-py3-none-any.whl" or not path.is_file() or path.is_symlink():
        return False
    checkout_bytes = str(checkout.resolve()).encode()
    staging_bytes = str(staging.resolve()).encode()
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            metadata_name = next(name for name in names if name.endswith(".dist-info/METADATA"))
            entry_points_name = next(name for name in names if name.endswith(".dist-info/entry_points.txt"))
            if not _project_metadata_valid(archive.read(metadata_name).decode("utf-8")):
                return False
            if any(name.startswith(("zerospace_connect/", "zerospace_tasks/")) for name in names):
                return False
            if "zerospace_messaging/simulate_imessage_inbound.py" in names:
                return False
            for required_name in (
                "zerospace_task/__init__.py",
                "zerospace_data/__init__.py",
                "zerospace_messaging/__init__.py",
                "zerospace_messaging/attachments.py",
                "zerospace_asr/__init__.py",
                "zerospace_codex/__init__.py",
                "zerospace_codex/active_app.py",
            ):
                if required_name not in names:
                    return False
            entry_points = archive.read(entry_points_name).decode("utf-8")
            if any(f"{name} = " in entry_points for name in ("zerospace-connect", "zerospace-simulate-imessage")):
                return False
            if any(f"{script} = " not in entry_points for script in (
                "zerospace-task",
                "zerospace-data",
                "zerospace-imessage-bridge",
                "zerospace-whatsapp-bridge",
            )):
                return False
            payload = b"".join(archive.read(name) for name in names)
            return checkout_bytes not in payload and staging_bytes not in payload
    except (OSError, StopIteration, UnicodeDecodeError, zipfile.BadZipFile):
        return False


def _check_build_artifacts(report: Report, versions: dict[str, str], root: Path, staged_app: Path | None) -> None:
    build_tools = REPO_ROOT / "packaging" / "macos" / "build-tools"
    expected_names = {versions.get("BUILD_PIP_WHEEL", ""), versions.get("BUILD_SETUPTOOLS_WHEEL", "")}
    try:
        actual_names = {path.name for path in build_tools.iterdir()}
    except OSError:
        actual_names = set()
    bundle_exact = actual_names == expected_names and len(expected_names) == 2
    for check_id, wheel_key, sha_key in (
        ("build_pip_artifact", "BUILD_PIP_WHEEL", "BUILD_PIP_SHA256"),
        ("build_setuptools_artifact", "BUILD_SETUPTOOLS_WHEEL", "BUILD_SETUPTOOLS_SHA256"),
    ):
        try:
            path = build_tools / versions[wheel_key]
            valid = bundle_exact and path.is_file() and not path.is_symlink() and _sha256(path) == versions[sha_key]
        except (KeyError, OSError, ValueError):
            valid = False
        report.add(check_id, "pass" if valid else "error", "build_tool_ready" if valid else "build_backend_invalid", "hash-pinned build tool validated" if valid else "hash-pinned build tool is missing or invalid")

    pyproject_path = (staged_app / "pyproject.toml") if staged_app is not None else (REPO_ROOT / "pyproject.toml")
    try:
        with pyproject_path.open("rb") as handle:
            build_system = tomllib.load(handle)["build-system"]
        backend_valid = build_system == {"requires": ["setuptools==84.0.0"], "build-backend": "setuptools.build_meta"}
    except (OSError, KeyError, TypeError, tomllib.TOMLDecodeError):
        backend_valid = False
    report.add("build_backend_pyproject", "pass" if backend_valid else "error", "build_backend_ready" if backend_valid else "build_backend_invalid", "pinned setuptools backend validated" if backend_valid else "pyproject build backend is not pinned exactly")

    project_wheel_value = os.environ.get("ZEROSPACE_ARTIFACT_PROJECT_WHEEL", "")
    if project_wheel_value:
        project_wheel = Path(project_wheel_value)
        staging_value = os.environ.get("ZEROSPACE_ARTIFACT_STAGING", "")
        staging = Path(staging_value) if staging_value else project_wheel.parent.parent
        project_valid = project_wheel.is_absolute() and staging.is_absolute() and _project_wheel_valid(project_wheel, REPO_ROOT, staging)
    else:
        project_valid = False
        for metadata_path in (root / "app" / "venv").glob("**/zerospace_connect-*.dist-info/METADATA"):
            try:
                metadata_text = metadata_path.read_text(encoding="utf-8")
            except OSError:
                continue
            if _project_metadata_valid(metadata_text) and str(REPO_ROOT.resolve()) not in metadata_text and ".zerospace-staging." not in metadata_text:
                project_valid = True
                break
    report.add("project_wheel_metadata", "pass" if project_valid else "error", "project_wheel_ready" if project_valid else "project_wheel_invalid", "project wheel metadata and contents validated" if project_valid else "project wheel metadata or contents are invalid")


def _check_toolchain(report: Report, test_mode: bool, versions: dict[str, str], root: Path) -> None:
    if test_mode:
        tools = {
            "python": os.environ["ZEROSPACE_TEST_PYTHON"],
            "node": os.environ["ZEROSPACE_TEST_NODE"],
            "npm": os.environ["ZEROSPACE_TEST_NPM"],
            "ffmpeg": os.environ["ZEROSPACE_TEST_FFMPEG"],
        }
    else:
        tools = {
            "python": str(root / versions["PYTHON_RELATIVE_PATH"]),
            "node": str(root / versions["NODE_RELATIVE_PATH"]),
            "npm": str(root / versions["NPM_RELATIVE_PATH"]),
            "ffmpeg": str(root / versions["FFMPEG_RELATIVE_PATH"]),
        }
    for name in ("python", "node", "npm"):
        executable = tools[name]
        expected = None if test_mode else {
            "python": f"Python {versions['PYTHON_VERSION']}",
            "node": f"v{versions['NODE_VERSION']}",
            "npm": versions["NPM_VERSION"],
        }[name]
        try:
            result = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=20, check=False)
            first_line = result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""
        except (OSError, subprocess.SubprocessError, IndexError):
            result = None
            first_line = ""
        if result is None or result.returncode != 0 or (expected is not None and first_line != expected):
            report.add(f"toolchain_{name}", "error", "dependency_invalid", "required executable or exact version is unavailable")
        else:
            report.add(f"toolchain_{name}", "pass", "toolchain_ready", "validated")
    ffmpeg_ok = _ffmpeg_probe(tools["ffmpeg"], root)
    report.add("toolchain_ffmpeg", "pass" if ffmpeg_ok else "error", "toolchain_ready" if ffmpeg_ok else "dependency_invalid", "exact WAV capability probe validated" if ffmpeg_ok else "ffmpeg capability probe failed")
    if test_mode:
        report.add("toolchain_lockf", "pass", "lockf_test_hook", "lockf capability isolated by installer contract")
        return
    guard_fd, guard_name = tempfile.mkstemp(prefix="zerospace-lockf-probe-")
    os.close(guard_fd)
    guard_path = Path(guard_name)
    try:
        fd = os.open(guard_path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        os.chmod(guard_path, 0o600)
        lockf = versions["LOCKF_BIN"]
        result = subprocess.run([lockf, "-k", "-s", "-t", "0", str(guard_path), "/usr/bin/true"], timeout=5, check=False)
        lockf_ok = result.returncode == 0
    except (KeyError, OSError, subprocess.SubprocessError):
        lockf_ok = False
    finally:
        try:
            guard_path.unlink()
        except FileNotFoundError:
            pass
    report.add("toolchain_lockf", "pass" if lockf_ok else "error", "lockf_ready" if lockf_ok else "dependency_invalid", "lockf capability validated" if lockf_ok else "required lockf capability is unavailable")


def _check_lockfile(report: Report) -> None:
    package_root = REPO_ROOT / "plugins" / "whatsapp_baileys"
    manifest_path = package_root / "package.json"
    lock_path = package_root / "package-lock.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
        deps = lock["packages"][""]["dependencies"]
        expected = {
            "@whiskeysockets/baileys": "7.0.0-rc14",
            "pino": "9.14.0",
            "qrcode": "1.5.4",
            "smol-toml": "1.9.0",
        }
        resolved = {
            "@whiskeysockets/baileys": "https://registry.npmjs.org/@whiskeysockets/baileys/-/baileys-7.0.0-rc14.tgz",
            "pino": "https://registry.npmjs.org/pino/-/pino-9.14.0.tgz",
            "qrcode": "https://registry.npmjs.org/qrcode/-/qrcode-1.5.4.tgz",
            "smol-toml": "https://registry.npmjs.org/smol-toml/-/smol-toml-1.9.0.tgz",
        }
        integrity = {
            "@whiskeysockets/baileys": "sha512-WK+X8ju8TPGxvWIsP8hrY6JB6FltYuFe+vsqKfjOYX25JObij9qLf2c3ZGdl1Q+vhFwbnT+AZmWAB5pTvzmSiQ==",
            "pino": "sha512-8OEwKp5juEvb/MjpIc4hjqfgCNysrS94RIOMXYvpYCdm/jglrKEiAYmiumbmGhCvs+IcInsphYDFwqrjr7398w==",
            "qrcode": "sha512-1ca71Zgiu6ORjHqFBDpnSMTR2ReToX4l1Au1VFLyVeBTFavzQnv5JxMFr3ukHVKpSrSA2MCk0lNJSykjUfz7Zg==",
            "smol-toml": "sha512-hpd+HLON7HdZXqYchMM/+LaTTbdK0AU3NngIJ4KVyWbY9bfQqdL9cD+4yf6dUoU2Ap4VsU0JkQi6FxAI1B2mXQ==",
        }
        expected_overrides = {"sharp": "0.35.5", "ws": "8.23.1"}
        if lock.get("lockfileVersion") != 3 or deps != expected or manifest["overrides"] != expected_overrides:
            raise ValueError
        for package, version in expected.items():
            entry = lock["packages"].get(f"node_modules/{package}", {})
            if entry.get("version") != version or entry.get("resolved") != resolved[package] or entry.get("integrity") != integrity[package]:
                raise ValueError
        for package, version in expected_overrides.items():
            if lock["packages"].get(f"node_modules/{package}", {}).get("version") != version:
                raise ValueError
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        report.add("node_lockfile", "error", "lockfile_invalid", "Node lockfile does not match the pinned manifest")
        return
    report.add("node_lockfile", "pass", "lockfile_ready", "pinned dependencies validated")


def _check_layout(report: Report, root: Path, phase: str, app_path: Path | None = None) -> None:
    installed_app = app_path or (root / "app")
    required_dirs = [installed_app, root / "config", root / "state", root / "state" / "shared", root / "state" / "imessage", root / "state" / "whatsapp", root / "models", root / "logs"]
    for directory in required_dirs:
        if not directory.is_dir() or directory.is_symlink():
            report.add(f"layout_{directory.name}", "error", "path_invalid", "required installed directory is missing or unsafe")
        elif (directory.stat().st_mode & 0o777) != 0o700:
            report.add(f"permissions_{directory.name}", "error", "directory_permissions_invalid", "installed directory permissions are not private")
    if phase == "activation" and not (installed_app / "venv" / "bin").is_dir():
        report.add("installed_venv", "error", "path_invalid", "installed Python environment is missing")


def _check_config(report: Report, root: Path) -> bool:
    config_path = root / "config" / "messaging.toml"
    try:
        if config_path.is_symlink() or (config_path.stat().st_mode & 0o777) != 0o600:
            raise ValueError
        with config_path.open("rb") as handle:
            config = tomllib.load(handle)
        channels = config.get("channels", {})
        if not isinstance(channels, dict):
            raise ValueError
        whatsapp = channels.get("whatsapp", {})
        imessage = channels.get("imessage", {})
        whatsapp_enabled = whatsapp.get("enabled", False) if isinstance(whatsapp, dict) else None
        imessage_enabled = imessage.get("enabled", False) if isinstance(imessage, dict) else None
        if not isinstance(whatsapp_enabled, bool) or not isinstance(imessage_enabled, bool):
            raise ValueError
        channels_enabled = bool(whatsapp_enabled or imessage_enabled)
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        report.add("config", "error", "path_invalid", "messaging configuration is unreadable or invalid")
        return False
    report.add("config", "pass", "config_ready", "canonical configuration validated")
    auth_path = root / "state" / "whatsapp" / "auth" / "state.json"
    if not auth_path.exists():
        if whatsapp_enabled:
            report.add("auth", "error", "auth_missing", "WhatsApp auth is required for an enabled channel")
        else:
            report.add("auth", "warning", "auth_not_ready", "WhatsApp is disabled and has not been paired")
        return channels_enabled
    try:
        if auth_path.is_symlink() or (auth_path.stat().st_mode & 0o777) != 0o600:
            raise ValueError
        payload = json.loads(auth_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("creds"), dict) or not isinstance(payload.get("keys"), dict):
            raise ValueError
    except (OSError, ValueError, json.JSONDecodeError):
        report.add("auth", "error", "auth_corrupt", "WhatsApp auth state is corrupt or unsafe")
    else:
        report.add("auth", "pass", "auth_ready", "auth state validated")
    return channels_enabled


def _check_model(report: Report, root: Path, test_mode: bool, versions: dict[str, str], model_path: Path | None = None) -> None:
    model = model_path or (root / "models" / versions["MODEL_DIR_NAME"])
    config_path = model / "config.json"
    weights = model / "weights.safetensors"
    if model.is_symlink() or config_path.is_symlink() or weights.is_symlink() or not config_path.is_file() or not weights.is_file():
        report.add("model", "error", "model_invalid", "fixed local ASR model is missing")
        return
    if test_mode:
        report.add("model", "pass", "model_ready", "test model source validated")
        return
    try:
        valid = _sha256(config_path) == versions["MODEL_CONFIG_SHA256"] and weights.stat().st_size == int(versions["MODEL_WEIGHTS_BYTES"]) and _sha256(weights) == versions["MODEL_WEIGHTS_SHA256"]
    except OSError:
        valid = False
    report.add("model", "pass" if valid else "error", "model_ready" if valid else "model_invalid", "fixed model validated" if valid else "fixed model hash or size is invalid")


def _check_probes(report: Report, test_mode: bool, root: Path, channels_enabled: bool) -> None:
    """Probe the configured channel reader; this is not Routing attribution."""
    if test_mode:
        relay = os.environ["ZEROSPACE_TEST_RELAY_PROBE"]
        app_server = os.environ["ZEROSPACE_TEST_APP_SERVER_PROBE"]
        relay_ok = _run_probe(relay)
        app_ok = _run_probe(app_server)
    else:
        relay_ok = False
        app_ok = False
        try:
            with (root / "config" / "messaging.toml").open("rb") as handle:
                config = tomllib.load(handle)
            messaging = config.get("messaging", {})
            relay_path = Path(messaging.get("relay_socket_path", ""))
            command = messaging.get("app_server_command", [])
            relay_ok = relay_path.is_absolute() and relay_path.exists() and stat.S_ISSOCK(relay_path.stat().st_mode)
            app_ok = isinstance(command, list) and bool(command) and isinstance(command[0], str) and Path(command[0]).is_absolute() and os.access(command[0], os.X_OK)
        except (OSError, ValueError, KeyError, TypeError, tomllib.TOMLDecodeError):
            relay_ok = False
            app_ok = False
    relay_status = "pass" if relay_ok else ("error" if channels_enabled else "warning")
    app_status = "pass" if app_ok else ("error" if channels_enabled else "warning")
    relay_code = "relay_ready" if relay_ok else "relay_not_ready"
    app_code = "capability_ready" if app_ok else "capability_not_ready"
    report.add("relay_probe", relay_status, relay_code, "capability probe completed" if relay_ok else "capability probe is unavailable")
    report.add("app_server_probe", app_status, app_code, "reader probe completed" if app_ok else "reader capability is unavailable")


def _check_locks(report: Report, root: Path, phase: str) -> None:
    for lock_path in [root / "state" / "whatsapp" / "runtime.lock", root / "state" / "whatsapp" / "auth" / "auth.lock"]:
        if not lock_path.exists():
            continue
        try:
            if lock_path.is_symlink() or (lock_path.stat().st_mode & 0o777) != 0o600:
                raise ValueError
            payload = json.loads(lock_path.read_text(encoding="utf-8"))
            pid = int(payload["pid"])
            if int(payload["inode"]) != lock_path.stat().st_ino:
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            report.add(f"lock_{lock_path.name}", "error", "lock_corrupt", "lock marker is corrupt")
            continue
        if _process_alive(pid):
            if phase == "status":
                report.add(f"lock_{lock_path.name}", "pass", "service_running", "installed owner is live")
            elif phase == "artifacts":
                report.add(f"lock_{lock_path.name}", "warning", "existing_service_expected", "installed owner is expected before reinstall bootout")
            else:
                report.add(f"lock_{lock_path.name}", "error", "unexpected_live_owner", "owner remained live during activation gate")
        else:
            report.add(f"lock_{lock_path.name}", "warning", "stale_owner_recoverable", "owner is no longer live")


def _check_services(report: Report, test_mode: bool, phase: str, channels_enabled: bool) -> None:
    launchctl = os.environ["ZEROSPACE_TEST_LAUNCHCTL"] if test_mode else "/bin/launchctl"
    prefix = os.environ["ZEROSPACE_TEST_LABEL_PREFIX"] if test_mode else ""
    labels = (
        f"{prefix}com.alohapeople.zerospace.imessage",
        f"{prefix}com.alohapeople.zerospace.whatsapp-bridge",
        f"{prefix}com.alohapeople.zerospace.whatsapp-baileys",
    )
    for label in labels:
        try:
            result = subprocess.run([launchctl, "print", f"gui/{os.getuid()}/{label}"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5, check=False)
            running = result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            running = False
        if running and phase == "artifacts":
            report.add(f"service_{label}", "warning", "existing_service_expected", "installed service is expected before reinstall bootout")
        elif running and phase == "activation":
            report.add(f"service_{label}", "error", "unexpected_live_owner", "service remained live during activation gate")
        elif running and phase == "status":
            report.add(f"service_{label}", "pass", "service_running", "installed service is live")
        elif not running and phase == "status":
            status = "error" if channels_enabled else "warning"
            code = "service_not_running" if channels_enabled else "service_not_running_disabled"
            report.add(f"service_{label}", status, code, "enabled service is not live" if channels_enabled else "disabled service is not live")


def run(command: str, phase: str | None, root: Path, test_mode: bool, hook_errors: list[str]) -> tuple[dict[str, object], int]:
    report = Report(command, phase, root)
    if hook_errors:
        for code in hook_errors:
            report.add("test_hooks", "error", code, "test hook contract is invalid")
        return report.payload, report.finish()
    try:
        versions = _versions()
    except (OSError, ValueError):
        report.add("versions", "error", "dependency_invalid", "version manifest is invalid")
        return report.payload, report.finish()
    if not root.exists():
        report.add("root", "error", "path_invalid", "installation root does not exist")
        return report.payload, report.finish()
    if not root.is_dir() or root.is_symlink():
        report.add("root", "error", "path_invalid", "installation root is unsafe")
        return report.payload, report.finish()
    check_phase = "status" if command == "status" else (phase or command)
    staged_app_value = os.environ.get("ZEROSPACE_ARTIFACT_APP") if check_phase == "artifacts" else None
    staged_app: Path | None = None
    if staged_app_value:
        if not _absolute(staged_app_value):
            report.add("artifact_app", "error", "path_invalid", "staged application path is not absolute")
        else:
            staged_app = Path(staged_app_value)
    _check_layout(report, root, check_phase, staged_app)
    _check_platform(report, test_mode)
    _check_toolchain(report, test_mode, versions, root)
    if check_phase == "artifacts":
        _check_build_artifacts(report, versions, root, staged_app)
    _check_lockfile(report)
    channels_enabled = _check_config(report, root)
    staged_model_value = os.environ.get("ZEROSPACE_ARTIFACT_MODEL") if check_phase == "artifacts" else None
    staged_model: Path | None = None
    if staged_model_value:
        if not _absolute(staged_model_value):
            report.add("artifact_model", "error", "path_invalid", "staged model path is not absolute")
        else:
            staged_model = Path(staged_model_value)
    _check_model(report, root, test_mode, versions, staged_model)
    _check_probes(report, test_mode, root, channels_enabled)
    _check_services(report, test_mode, check_phase, channels_enabled)
    _check_locks(report, root, check_phase)
    return report.payload, report.finish()


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] not in {"artifacts", "activation", "status"}:
        payload = {"schema_version": 1, "command": "preflight", "phase": None, "ok": False, "status": "error", "root": "", "checks": [], "warnings": [], "errors": ["usage_invalid"]}
        print(json.dumps(payload, separators=(",", ":")))
        return 2
    command = argv[0]
    test_mode, hook_errors = _test_mode()
    root, root_error = _root_from_args(argv[1:], test_mode)
    if root is None:
        payload = {"schema_version": 1, "command": command, "phase": command if command != "status" else None, "ok": False, "status": "error", "root": "", "checks": [], "warnings": [], "errors": [root_error or "path_invalid"]}
        print(json.dumps(payload, separators=(",", ":")))
        return 2 if root_error in {"usage_invalid", "test_hook_invalid"} else 3
    phase = None if command == "status" else command
    payload, code = run(command, phase, root, test_mode, hook_errors)
    print(json.dumps(payload, separators=(",", ":")))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
