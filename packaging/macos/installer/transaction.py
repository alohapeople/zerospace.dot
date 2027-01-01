from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
import ctypes
import stat
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any
from uuid import UUID, uuid4

from .errors import InstallerError, fail
from .metadata import (matches_component_tree, atomic_write_json, canonical_json, read_metadata,
                       read_metadata_file, restore_metadata, sha256_file, tree_digest)
from . import panel, skills


FaultHook = Callable[[str], None]
LABEL_SETTLE_TIMEOUT_SECONDS = 10.0
NATIVE_COLD_START_SECONDS = 90.0  # observed R237/R240 recovery; never a stop/inspection budget
NATIVE_STOP_TIMEOUT_SECONDS = 20.0
NATIVE_GROUP_STOP_SECONDS = 60.0  # above the supervisor's own 45 s stop budget, so a slow child is not cut off
NATIVE_JOURNAL_FIELDS = {"transaction_id", "target_release_id", "old_present", "previously_running_labels",
                         "target_running_labels", "managed_labels", "completed_steps", "external_files", "temporary_paths",
                         "schema_version", "operation", "operation_id", "target_manifest_sha256", "target_pair", "previous_pair"}
REMOVAL_JOURNAL_FIELDS = NATIVE_JOURNAL_FIELDS | {
    "removal_predecessor", "removed_entries", "predecessor_receipt_sha256",
    "removal_commit_payload", "removal_cleanup", "retired_backups",
    "cleanup_inventory_sha256",
}
REMOVAL_PAYLOAD_FIELDS = {"schema_version", "operation", "transaction_id", "operation_id", "root", "bundle",
    "executor_manifest_sha256", "predecessor", "removed_entries", "stopped_labels", "cleanup_evidence",
    "preserved_paths", "terminal_state"}
REMOVAL_RECEIPT_FIELDS = REMOVAL_PAYLOAD_FIELDS | {"commit_payload_sha256", "committed_at"}


def _present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _transaction_pair(root: Path, metadata: dict | None = None) -> dict:
    """Keep write and recovery decisions stricter than a live service probe."""
    from .app_host import _inspect_installed_pair
    return _inspect_installed_pair(root, metadata, allow_finder_metadata=False)[0]


def _removal_paths(root: Path, tx: str, role: str) -> tuple[Path, Path, str]:
    from .app_host import native_bundle, job_role, keep_awake_label
    if role == "PANEL":
        destination, kind = panel.destination(root), "directory"
    elif role == "APP":
        destination, kind = native_bundle(root), "directory"
    elif role in {"app", "bin", "toolchain"}:
        destination, kind = root / role, "directory"
    elif role in {"installed_metadata", "native_receipt"}:
        destination = root / "config" / ("installed-release.json" if role == "installed_metadata" else "native-app.json")
        kind = "file"
    elif role.startswith("plist:"):
        label = role[6:]
        if label != keep_awake_label(): job_role(label)
        directory = Path.home() / "Library/LaunchAgents"
        if os.environ.get("ZEROSPACE_INSTALL_TEST_MODE") == "1" and os.environ.get("ZEROSPACE_TEST_LAUNCH_AGENTS_DIR"):
            directory = Path(os.environ["ZEROSPACE_TEST_LAUNCH_AGENTS_DIR"])
        destination, kind = directory / (label + ".plist"), "file"
    else:
        raise ValueError("unknown_removal_role")
    if role in {"app", "bin", "toolchain"}:
        backup = root.parent / f".{role}.previous.{tx}"
    elif role == "installed_metadata":
        backup = root.parent / f".installed-release.previous.{tx}"
    else:
        backup = destination.parent / f".{destination.name}.previous.{tx}"
    return destination, backup, kind


def _pair_shape(pair: dict) -> None:
    from .app_host import PAIR_FIELDS
    if (not isinstance(pair, dict) or set(pair) != PAIR_FIELDS or pair["launch_mode"] not in {"legacy", "native_wrapper_v1"}
            or not re.fullmatch(r"[0-9a-f]{64}", pair["manifest_sha256"])
            or not re.fullmatch(r"zerospace-[0-9A-Za-z.+-]+-darwin-arm64\.[0-9]+\+[0-9a-f]{12}", pair["release_id"])
            or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9]+-[0-9a-f]{16}", pair["transaction_id"])
            or set(pair["installed_components"]) != {"app", "bin", "toolchain", "critical_files"}
            or not isinstance(pair["installed_components"]["critical_files"], list)):
        raise ValueError("invalid_removal_pair")
    for name in ("app", "bin", "toolchain"):
        row = pair["installed_components"][name]
        if set(row) != {"path", "sha256"} or row["path"] != name or not re.fullmatch(r"[0-9a-f]{64}", row["sha256"]):
            raise ValueError("invalid_removal_component")
    for key in ("host_source_sha256", "host_tree_sha256"):
        if pair["launch_mode"] == "legacy":
            if pair[key] is not None: raise ValueError("invalid_legacy_host")
        elif not re.fullmatch(r"[0-9a-f]{64}", pair[key]):
            raise ValueError("invalid_removal_host")


def _removal_predecessor(root: Path, value: dict) -> None:
    from .app_host import validate_prepared_receipt
    if not isinstance(value, dict) or set(value) != {"kind", "pair", "prepared_receipt"}:
        raise ValueError("invalid_removal_predecessor")
    kind, pair, prepared = value["kind"], value["pair"], value["prepared_receipt"]
    if kind not in {"prepared_first", "prepared_over_legacy", "installed"}:
        raise ValueError("invalid_removal_predecessor_kind")
    if kind == "prepared_first":
        if pair is not None: raise ValueError("unexpected_prepared_product")
    else:
        _pair_shape(pair)
        if pair["launch_mode"] != ("legacy" if kind == "prepared_over_legacy" else "native_wrapper_v1"):
            raise ValueError("removal_profile_mismatch")
    if kind == "installed":
        if prepared is not None: raise ValueError("unexpected_prepared_receipt")
    else:
        validate_prepared_receipt(root, payload=prepared, verify_host=False)


def _removal_inventory(root: Path, tx: str, predecessor: dict, rows: list, labels: list) -> None:
    from .app_host import keep_awake_label
    if (not isinstance(rows, list) or not 2 <= len(rows) <= 13
            or rows != sorted(rows, key=lambda row: row["role"])):
        raise ValueError("invalid_removal_inventory")
    roles = [row["role"] for row in rows]
    required = {"APP", "native_receipt"}
    panel_hash = panel.receipt_hash(predecessor["pair"])
    if panel_hash and "PANEL" in roles:
        required.add("PANEL")
    if predecessor["kind"] != "prepared_first": required |= {"app", "bin", "toolchain", "installed_metadata"}
    optional = {"plist:" + label for label in labels} | {"plist:" + keep_awake_label()}
    if len(roles) != len(set(roles)) or set(roles) - optional != required:
        raise ValueError("invalid_removal_roles")
    pair, prepared = predecessor["pair"], predecessor["prepared_receipt"]
    for row in rows:
        destination, backup, kind = _removal_paths(root, tx, row["role"])
        if (set(row) != {"role", "destination", "backup", "kind", "sha256"}
                or row["destination"] != str(destination) or row["backup"] != str(backup) or row["kind"] != kind
                or not re.fullmatch(r"[0-9a-f]{64}", row["sha256"])
                or not destination.is_absolute() or destination != Path(os.path.normpath(destination))
                or any(p.is_symlink() for p in (*destination.parents, *backup.parents))):
            raise ValueError("unsafe_removal_path")
        expected = None
        if row["role"] in {"app", "bin", "toolchain"}: expected = pair["installed_components"][row["role"]]["sha256"]
        if row["role"] == "APP": expected = prepared["host_tree_sha256"] if prepared is not None else pair["host_tree_sha256"]
        if row["role"] == "PANEL" and not panel.bound(row["sha256"], panel_hash):
            raise ValueError("panel_inventory_digest_mismatch")
        if expected is not None and row["sha256"] != expected:
            raise ValueError("removal_inventory_digest_mismatch")


def _valid_removal_labels(labels: list[str]) -> bool:
    from .app_host import JOB_ROLES, job_role
    roles = {job_role(label) for label in labels}
    return (roles - {"resident"}) in (set(JOB_ROLES.values()) - {"resident"},
                                      set(JOB_ROLES.values()) - {"resident", "mail"})


def _removal_payload(root: Path, payload: dict) -> None:
    from .app_host import native_bundle
    if (not isinstance(payload, dict) or set(payload) != REMOVAL_PAYLOAD_FIELDS
            or type(payload["schema_version"]) is not int or payload["schema_version"] != 1
            or payload["operation"] != "native_uninstall" or payload["terminal_state"] != "removed"
            or payload["root"] != str(root) or payload["bundle"] != str(native_bundle(root))
            or root != Path(os.path.normpath(root)) or any(p.is_symlink() for p in (root, *root.parents))
            or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9]+-[0-9a-f]{16}", payload["transaction_id"])
            or str(UUID(payload["operation_id"])) != payload["operation_id"]
            or not re.fullmatch(r"[0-9a-f]{64}", payload["executor_manifest_sha256"])
            or payload["preserved_paths"] != [str(root / name) for name in ("config", "state", "models")]):
        raise ValueError("invalid_removal_payload")
    _removal_predecessor(root, payload["predecessor"])
    labels = payload["stopped_labels"]
    if not isinstance(labels, list) or len(labels) != len(set(labels)) or len(labels) > 5:
        raise ValueError("invalid_removal_labels")
    if payload["predecessor"]["kind"] == "prepared_first":
        if labels: raise ValueError("unexpected_prepared_labels")
    elif not _valid_removal_labels(labels):
        raise ValueError("incomplete_removal_labels")
    _removal_inventory(root, payload["transaction_id"], payload["predecessor"], payload["removed_entries"], labels)
    evidence = payload["cleanup_evidence"]
    if not isinstance(evidence, list) or len(evidence) > 1024:
        raise ValueError("invalid_cleanup_evidence")
    identities = set()
    for row in evidence:
        if (set(row) != {"role", "run_id", "boot_id", "sha256"} or row["role"] not in {"imessage", "whatsapp_bridge", "mail"}
                or str(UUID(row["run_id"])) != row["run_id"] or str(UUID(row["boot_id"])) != row["boot_id"]
                or not re.fullmatch(r"[0-9a-f]{64}", row["sha256"]) or row["run_id"] in identities):
            raise ValueError("invalid_cleanup_identity")
        identities.add(row["run_id"])


def validate_removal_receipt(root: Path, path: Path) -> dict:
    from .app_host import lifetime_module
    try:
        receipt = lifetime_module()._private_json(path, limit=1024 * 1024)
        projection = {key: receipt[key] for key in REMOVAL_PAYLOAD_FIELDS}
        _removal_payload(root, projection)
        if (set(receipt) != REMOVAL_RECEIPT_FIELDS
                or path != root.parent / f".ZeroSpace.uninstall-receipt.{receipt['transaction_id']}.json"
                or receipt["commit_payload_sha256"] != hashlib.sha256(canonical_json(projection)).hexdigest()
                or not isinstance(receipt["committed_at"], str) or not receipt["committed_at"].endswith("Z")):
            raise ValueError("invalid_removal_receipt")
        return receipt
    except (OSError, ValueError, KeyError, TypeError, AttributeError, lifetime_module().NativeProtocolError):
        fail("UNINSTALL_INCOMPLETE", component="receipt", phase="recovery")


def _verify_removed_entry(row: dict, path: Path) -> None:
    try:
        info = path.lstat()
        if (info.st_uid != os.getuid() or any(p.is_symlink() for p in (path, *path.parents))
                or (row["kind"] == "directory" and not stat.S_ISDIR(info.st_mode))
                or (row["kind"] == "file" and (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600))
                or (not matches_component_tree(path, row["role"], row["sha256"]) if row["kind"] == "directory"
                    else sha256_file(path) != row["sha256"])):
            raise ValueError("changed_removal_entry")
    except (OSError, ValueError):
        fail("UNINSTALL_INCOMPLETE", component=row["role"], phase="verify")


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish_missing(source: Path, destination: Path) -> None:
    """Publish a staged component only if its macOS destination is still free."""
    rename = ctypes.CDLL(None, use_errno=True).renamex_np
    rename.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
    if rename(os.fsencode(source), os.fsencode(destination), 0x00000004) != 0:  # RENAME_EXCL
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(destination))
    _fsync_dir(destination.parent)


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


def _copy_path(source: Path, destination: Path) -> None:
    _remove(destination)
    if source.is_symlink():
        destination.symlink_to(os.readlink(source))
    elif source.is_dir():
        shutil.copytree(source, destination, symlinks=True, copy_function=shutil.copy2)
    else:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination, follow_symlinks=False)


@dataclass(frozen=True)
class LockContext:
    """An acquired lock, or a validated descriptor borrowed from the native parent.

    Borrowers do not call flock/unlock: these descriptors share one open file
    description. The context variable only carries the current synchronous
    operation; it is not a lock and does not make an unacquired fd authoritative.
    """
    fd: int
    mode: str
    path: Path
    owner_pid: int
    borrowed: bool = False


_lock_context: ContextVar[LockContext | None] = ContextVar("zerospace_install_lock", default=None)


def _validate_lock(context: LockContext, path: Path, mode: str) -> None:
    try:
        if context.path != path or context.mode not in {"SH", "EX"}:
            raise ValueError()
        if mode == "EX" and context.mode != "EX":
            fail("NATIVE_BUSY", component="lock", phase="transaction", detail="lock_upgrade_forbidden")
        opened = os.fstat(context.fd)
        entry = path.lstat()
        if (not stat.S_ISREG(opened.st_mode) or not stat.S_ISREG(entry.st_mode)
                or opened.st_uid != os.getuid() or stat.S_IMODE(opened.st_mode) != 0o600
                or (opened.st_dev, opened.st_ino) != (entry.st_dev, entry.st_ino)):
            raise ValueError()
    except (OSError, ValueError):
        fail("NATIVE_OWNER_UNCERTAIN", component="lock", phase="transaction", detail="lock_identity_unverified")


def current_lock(parent: Path, *, mode: str = "SH") -> LockContext | None:
    context = _lock_context.get()
    if context is not None:
        _validate_lock(context, Path(parent).absolute() / ".ZeroSpace.install.lock", mode)
    return context


@contextmanager
def borrowed_lock(parent: Path, *, fd: int, mode: str, owner_pid: int):
    """Called only after native_lifetime.attach validated the native handoff."""
    if _lock_context.get() is not None:
        raise RuntimeError("duplicate_native_lock_context")
    context = LockContext(fd, mode, Path(parent).absolute() / ".ZeroSpace.install.lock", owner_pid, True)
    _validate_lock(context, context.path, mode)
    token = _lock_context.set(context)
    try:
        yield context
    finally:
        _lock_context.reset(token)
        # Never unlock or close the parent's borrowed open file description.


class TransactionLock:
    def __init__(self, parent: Path, *, mode: str = "EX", context: LockContext | None = None, create: bool = True,
                 timeout: float = 0, on_wait=None, clock=time.monotonic, sleep=time.sleep) -> None:
        if mode not in {"SH", "EX"}:
            raise ValueError("invalid_lock_mode")
        self.path = Path(parent).absolute() / ".ZeroSpace.install.lock"
        self.mode = mode
        if not create and mode != "SH":
            raise ValueError("inspection_requires_shared_lock")
        self.create = create
        self.context = context
        self.fd: int | None = None
        self._owns_fd = False
        self._token = None
        self.timeout, self.on_wait, self.clock, self.sleep = timeout, on_wait, clock, sleep

    def __enter__(self) -> "TransactionLock":
        existing = self.context or _lock_context.get()
        if existing is not None:
            _validate_lock(existing, self.path, self.mode)
            self.context, self.fd = existing, existing.fd
            self._token = _lock_context.set(existing)
            return self
        if any(path.is_symlink() for path in (self.path, *self.path.parents)):
            fail("path_invalid", component="lock", phase="transaction")
        try:
            self.fd = os.open(self.path, (os.O_CREAT | os.O_RDWR if self.create else os.O_RDONLY)
                              | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except OSError:
            if not self.create:
                fail("NATIVE_OWNER_UNCERTAIN", component="lock", phase="inspection", detail="existing_lock_unavailable")
            raise
        try:
            context = LockContext(self.fd, self.mode, self.path, os.getpid())
            _validate_lock(context, self.path, self.mode)
            kind = fcntl.LOCK_EX if self.mode == "EX" else fcntl.LOCK_SH
            deadline = self.clock() + self.timeout
            delay = 1
            while True:
                _validate_lock(context, self.path, self.mode)
                try:
                    fcntl.flock(self.fd, kind | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if self.on_wait:
                        self.on_wait()
                    remaining = deadline-self.clock()
                    if remaining <= 0:
                        if self.timeout:
                            fail("UPDATE_LOCK_BUSY", component="lock", phase="waiting", detail="lock_busy")
                        raise
                    self.sleep(min(delay, remaining))
                    delay = min(10, delay*2)
        except BlockingIOError:
            os.close(self.fd)
            self.fd = None
            fail("transaction_failed" if self.create else "NATIVE_BUSY", component="lock", phase="transaction", detail="transaction_active")
        except BaseException:
            os.close(self.fd)
            self.fd = None
            raise
        self._owns_fd = True
        self.context = context
        self._token = _lock_context.set(context)
        if self.mode == "EX":
            # The native entry also writes this closed owner projection. It is
            # meaningful only while flock reports an active owner.
            try:
                from .app_host import lifetime_module
                identity = lifetime_module().process_identity(os.getpid())
                data = (json.dumps({"schema_version": 1, "owner_identity": identity},
                                   sort_keys=True, separators=(",", ":")) + "\n").encode()
                os.ftruncate(self.fd, 0)
                os.lseek(self.fd, 0, os.SEEK_SET)
                while data:
                    count = os.write(self.fd, data)
                    if count <= 0:
                        raise OSError("lock_short_write")
                    data = data[count:]
                os.fsync(self.fd)
            except BaseException:
                self.__exit__()
                raise
        return self

    def __exit__(self, *_: object) -> None:
        if self._token is not None:
            _lock_context.reset(self._token)
            self._token = None
        if self._owns_fd and self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
        self.fd = None
        self._owns_fd = False

def gateway_maintenance(root, operation, transaction_id, *, home=None, runner=subprocess.run,
                        health=None, identify=None, clock=time.monotonic, sleep=time.sleep, budget=None):
    runtime = Path(root) / 'state/model-gateway'
    if not runtime.is_dir():
        return {'status': 'inactive' if operation == 'pause' else 'unchanged'}
    fd = os.open(runtime / 'catalog-refresh.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise RuntimeError('gateway_catalog_lock_invalid')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('gateway_catalog_busy') from None
        return _gateway_maintenance_locked(root, operation, transaction_id, home=home, runner=runner,
                                          health=health, identify=identify, clock=clock, sleep=sleep, budget=budget)
    finally:
        os.close(fd)


def _gateway_maintenance_locked(root, operation, transaction_id, *, home=None, runner=subprocess.run,
                        health=None, identify=None, clock=time.monotonic, sleep=time.sleep, budget=None):
    """Durable update obligation for the gateway's own launchd job only."""
    import urllib.request
    import urllib.error
    import tomllib
    from .app_host import lifetime_module
    from zerospace_models import registration
    LABEL = registration.LABEL
    def read(path):
        try:
            return lifetime_module()._private_json(path)
        except FileNotFoundError:
            return {}
    def enabled(root):
        try:
            return tomllib.loads((root / 'config/model-gateway.toml').read_text()).get('enabled', True) is True
        except FileNotFoundError:
            return True
        except ValueError:
            return False
    def request(runtime, port, path, *, method='GET'):
        try:
            token = (runtime / 'token').read_text().strip()
            req = urllib.request.Request(f'http://127.0.0.1:{port}{path}', method=method,
                                         headers={'Authorization':'Bearer ' + token})
            with urllib.request.urlopen(req, timeout=budget(2) if budget else 2) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            return {'status':'rejected','status_code':exc.code}
        except (OSError, ValueError):
            return None
    health = health or request
    save = atomic_write_json
    root = Path(root)
    runtime = root / 'state/model-gateway'
    marker = runtime / 'paused-for-update.json'
    home = Path(home or os.environ.get('HOME') or Path.home())
    directory = (Path(os.environ['ZEROSPACE_TEST_LAUNCH_AGENTS_DIR']) if os.environ.get('ZEROSPACE_INSTALL_TEST_MODE') == '1' and os.environ.get('ZEROSPACE_TEST_LAUNCH_AGENTS_DIR') else home / 'Library/LaunchAgents')
    plist = directory / (LABEL + '.plist')
    target = f'gui/{os.getuid()}/{LABEL}'
    port = registration.launch_port(runtime)
    if operation == "preflight":
        status = health(runtime, port, "/health") if enabled(root) and plist.exists() else None
        if status and (status.get("active_sessions", 0) or status.get("active_relays", 0)):
            raise RuntimeError("gateway_busy")
        return {"status": "checked"}
    def observed(pid):
        if identify is not None:
            return identify(pid)
        try:
            return lifetime_module().process_identity(pid)
        except Exception:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return None
            raise RuntimeError('gateway_exit_unconfirmed') from None
    def call(arguments):
        return runner(['/bin/launchctl', *arguments], stdin=subprocess.DEVNULL, capture_output=True,
                      timeout=budget(30) if budget else 30, check=False, env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'})
    def installed_form():
        return registration.read_agent(root, home, plist)[0]
    def job_pid():
        form = installed_form()
        arguments = registration.spec(root, home, form)['ProgramArguments'] if form else None
        job = registration.read_job(call(['print', target]), plist=plist, arguments=arguments)
        if job is not None and not form:
            raise RuntimeError('gateway_identity_unavailable')
        return None if job is None else job.pid
    def owned(pid):
        value = observed(pid) if pid and pid > 1 else None
        if (not value or value.get('uid') != os.getuid()
                or value.get('executable') != str((root / 'toolchain/node/bin/node').resolve())
                or value.get('pid') != pid):
            raise RuntimeError('gateway_identity_unavailable')
        return value
    def preexisting(component):
        from .update_recovery import load
        state = load(root)
        return transaction_id in {state.get('a'), state.get('b')} and any(
            row['component'] == component and row['status'] != 'pass' for row in state.get('baseline', []))
    def ready():
        value = health(runtime, port, '/health')
        if not value or value.get('status') != 'ok' or value.get('picker') is not True:
            return False
        expected = json.loads((root / 'app/model-gateway/package.json').read_text())['version']
        if not expected or value.get('version') != expected:
            raise RuntimeError('gateway_version_mismatch')
        catalogue = health(runtime, port, '/v1/models')
        if not catalogue or catalogue.get('object') != 'list' or not isinstance(catalogue.get('data'), list):
            if not preexisting('catalog'):
                raise RuntimeError('gateway_catalog_unavailable')
            # Owned executable and HTTP health still have to pass. Preserve an
            # already unavailable provider/catalog as an explicit health warning.
        return True
    def resume(record):
        # If stop was interrupted, restore admission on that same process first.
        current = observed(record['identity']['pid'])
        if current == record['identity']:
            if job_pid() != current['pid'] or owned(current['pid']) != current:
                raise RuntimeError('gateway_identity_changed')
            response = health(runtime, port, '/admin/resume', method='POST')
            if not response or response.get('status') != 'accepting' or not ready():
                raise RuntimeError('gateway_resume_failed')
        elif current is not None:
            raise RuntimeError('gateway_identity_changed')
        else:
            if not enabled(root):
                if job_pid() is not None:
                    raise RuntimeError('gateway_identity_changed')
                marker.unlink(missing_ok=True)
                return {'status': 'disabled'}
            form = installed_form()
            if form is None and job_pid() is None:
                marker.unlink(missing_ok=True)
                return {'status': 'inactive'}  # Rollback can restore an absent pre-upgrade registration.
            if form is None or (form in registration.NATIVE_FORMS) != (registration.preferred_form(root) == 'native'):
                raise RuntimeError('gateway_registration_mismatch')
            pid = job_pid()
            if not pid and registration.disabled(call(['print-disabled', f'gui/{os.getuid()}'])):
                marker.unlink(missing_ok=True)
                return {'status': 'disabled_by_system'}  # Never start an opted-out agent as a fallback.
            if pid is None:
                if call(['bootstrap', f'gui/{os.getuid()}', str(plist)]).returncode:
                    # A failed tool receipt does not prove the job failed to load.
                    raise RuntimeError('gateway_resume_unconfirmed' if job_pid() is not None else 'gateway_resume_failed')
            if form not in registration.NATIVE_FORMS:
                call(['kickstart', target])
            deadline = clock() + (budget(30) if budget else 30)
            while not ready():
                if clock() >= deadline:
                    raise RuntimeError('gateway_health_failed')
                sleep(.05)
            running = job_pid()
            owned(running)
            if _gateway_runtime_pid(runtime, registration) != running:
                raise RuntimeError('gateway_identity_unavailable')
            response = health(runtime, port, '/admin/resume', method='POST')
            if not response or response.get('status') != 'accepting' or not ready():
                raise RuntimeError('gateway_resume_failed')
        marker.unlink(missing_ok=True)
        return {'status': 'resumed'}
    if marker.exists():
        record = read(marker)
        if (record.get('schema_version') != 1 or record.get('transaction_id') != transaction_id
                or record.get('plist') != str(plist) or record.get('label') != LABEL
                or not isinstance(record.get('identity'), dict)):
            raise RuntimeError('gateway_pause_record_invalid')
        if operation == 'resume':
            return resume(record)
        # A previous process may have died after bootout and before swap.
        current = observed(record['identity']['pid'])
        if current is None:
            active_pid = job_pid()
            if active_pid is None:
                return {'status': 'paused'}
            if active_pid == 0:
                if call(['bootout', target]).returncode or job_pid() is not None:
                    raise RuntimeError('gateway_exit_unconfirmed')
                return {'status': 'paused'}
            # A candidate started and failed its readiness check. Its verified job
            # also has to leave before the previous executable can be restored.
            identity = owned(active_pid)
            if _gateway_runtime_pid(runtime, registration) != active_pid:
                raise RuntimeError('gateway_identity_changed')
            record = {**record, 'identity': identity}
            save(marker, record)
            current = identity
        if current != record['identity']:
            raise RuntimeError('gateway_identity_changed')
    elif operation == 'resume':
        return {'status': 'unchanged'}
    elif job_pid() is None:
        return {'status': 'inactive'}
    else:
        if not enabled(root):
            raise RuntimeError('gateway_live_while_disabled')
        pid = _gateway_runtime_pid(runtime, registration)
        identity = owned(pid) if isinstance(pid, int) and pid > 1 else None
        if identity is None or job_pid() != pid:
            raise RuntimeError('gateway_identity_unavailable')
        record = {'schema_version': 1, 'transaction_id': transaction_id,
                  'plist': str(plist), 'label': LABEL, 'identity': identity}
        # Persist before quiescing so an interrupted installer can reopen admission.
        save(marker, record)
    result = health(runtime, port, '/admin/quiesce', method='POST')
    if not result or result.get('status') != 'quiesced':
        # A refusal never changed admission; 404 from R175 requires a manual pause.
        if result and result.get('status_code') in {404, 409}:
            marker.unlink(missing_ok=True)
        else:
            resume(record)
        raise RuntimeError('gateway_maintenance_pause_required' if result and result.get('status_code') == 404 else 'gateway_busy' if result and result.get('status_code') == 409 else 'gateway_quiesce_unconfirmed')
    try:
        if call(['bootout', target]).returncode:
            raise RuntimeError('gateway_stop_failed')
        deadline = clock() + (budget(30) if budget else 30)
        while observed(record['identity']['pid']) is not None or job_pid() is not None:
            if clock() >= deadline:
                raise RuntimeError('gateway_exit_unconfirmed')
            sleep(.05)
        return {'status': 'paused'}
    except BaseException:
        resume(record)
        raise


def _gateway_runtime_pid(runtime, registration):
    try:
        value = registration.private_file(runtime / 'bridge.pid', 64).decode('ascii').strip()
        return int(value) if re.fullmatch(r'[0-9]+', value) and int(value) > 1 else None
    except (OSError, ValueError, registration.RegistrationError):
        return None



class Transaction:
    def __init__(self, root: Path, transaction_id: str, release_id: str, *, fault: FaultHook | None = None, temporary_paths: list[Path] | None = None,
                 operation: str | None = None, target_manifest_sha256: str | None = None, logger=None) -> None:
        self.root = root
        self.parent = root.parent
        self.transaction_id = transaction_id
        self.release_id = release_id
        self.journal = self.parent / f".ZeroSpace.transaction.{transaction_id}.json"
        self.fault = fault
        self.logger = logger
        self._host_guard_active = False
        self.payload: dict[str, Any] = {
            "transaction_id": transaction_id,
            "target_release_id": release_id,
            "old_present": {},
            "previously_running_labels": [],
            "target_running_labels": [],
            "managed_labels": [],
            "completed_steps": [],
            "external_files": [],
            "temporary_paths": [str(path) for path in (temporary_paths or [])],
        }
        if operation is not None:
            if operation not in {"product", "host_product", "native_prepare", "native_uninstall"} or not isinstance(target_manifest_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", target_manifest_sha256):
                fail("manifest_invalid", component="transaction", phase="prepare")
            self.payload.update(schema_version=1, operation=operation, operation_id=str(uuid4()),
                                target_manifest_sha256=target_manifest_sha256, target_pair=None, previous_pair=None)
            if operation == "native_prepare":
                self.payload.update(previous_prepared_receipt=None, target_prepared_receipt=None)
            if operation == "native_uninstall":
                self.payload.update(removal_predecessor=None, removed_entries=[], predecessor_receipt_sha256={},
                                    removal_commit_payload=None, removal_cleanup=None, retired_backups=[], cleanup_inventory_sha256=None)

    @staticmethod
    def read_native_journal(journal: Path) -> dict:
        from .app_host import lifetime_module
        return lifetime_module()._private_json(journal)

    @staticmethod
    def _validate_removal_journal(root: Path, journal: Path, payload: dict) -> None:
        try:
            tx = payload["transaction_id"]
            if (set(payload) != REMOVAL_JOURNAL_FIELDS or type(payload["schema_version"]) is not int or payload["schema_version"] != 1
                    or payload["operation"] != "native_uninstall" or payload["target_pair"] is not None
                    or payload["external_files"] or payload["temporary_paths"] or payload["target_running_labels"]
                    or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9]+-[0-9a-f]{16}", tx)
                    or journal != root.parent / f".ZeroSpace.transaction.{tx}.json"
                    or str(UUID(payload["operation_id"])) != payload["operation_id"]
                    or not re.fullmatch(r"zerospace-[0-9A-Za-z.+-]+-darwin-arm64\.[0-9]+\+[0-9a-f]{12}", payload["target_release_id"])
                    or not re.fullmatch(r"[0-9a-f]{64}", payload["target_manifest_sha256"])
                    or set(payload["old_present"]) != {"app", "bin", "toolchain", "metadata", "model"}
                    or any(type(v) is not bool for v in payload["old_present"].values())):
                raise ValueError()
            predecessor = payload["removal_predecessor"]
            _removal_predecessor(root, predecessor)
            if payload["previous_pair"] != predecessor["pair"]: raise ValueError()
            labels = payload["managed_labels"]
            if not isinstance(labels, list) or len(labels) != len(set(labels)) or len(labels) > 5: raise ValueError()
            if predecessor["kind"] == "prepared_first":
                if labels or payload["previously_running_labels"]: raise ValueError()
            elif not _valid_removal_labels(labels): raise ValueError()
            previous = payload["previously_running_labels"]
            if not isinstance(previous, list) or len(previous) != len(set(previous)) or not set(previous).issubset(labels): raise ValueError()
            _removal_inventory(root, tx, predecessor, payload["removed_entries"], labels)
            roles = [row["role"] for row in payload["removed_entries"]]
            receipt_hashes = payload["predecessor_receipt_sha256"]
            if receipt_hashes != {row["role"]:row["sha256"] for row in payload["removed_entries"] if row["role"] in {"installed_metadata", "native_receipt"}}:
                raise ValueError()
            steps = {"PREPARED", "STOPPED", "COMMIT_PAYLOAD_FROZEN", "COMMITTED", "ROLLED_BACK", "RESUMED",
                     "RETIREMENT_STARTED", "RETIREMENT_RECORDED"}
            steps |= {prefix + role for role in roles for prefix in ("INTENT_REMOVE_", "REMOVE_", "INTENT_RESTORE_", "RESTORE_", "CLEANED_")}
            actual = payload["completed_steps"]
            if (not isinstance(actual, list) or len(actual) > 128 or any(not isinstance(step, str) for step in actual)
                    or not set(actual).issubset(steps) or {"COMMITTED", "ROLLED_BACK"}.issubset(actual)):
                raise ValueError()
            frozen = payload["removal_commit_payload"]
            if frozen is not None:
                _removal_payload(root, frozen)
                if (frozen["transaction_id"] != tx or frozen["operation_id"] != payload["operation_id"]
                        or frozen["executor_manifest_sha256"] != payload["target_manifest_sha256"]
                        or frozen["predecessor"] != predecessor or frozen["removed_entries"] != payload["removed_entries"]
                        or frozen["stopped_labels"] != labels): raise ValueError()
            if "COMMITTED" in actual and frozen is None: raise ValueError()
            retired = payload["retired_backups"]
            if (not isinstance(retired, list) or retired != roles[:len(retired)]
                    or retired and "COMMITTED" not in actual
                    or {"CLEANED_" + role for role in retired} != {step for step in actual if step.startswith("CLEANED_")}):
                raise ValueError()
            cleanup = payload["removal_cleanup"]
            inventory_hash = payload["cleanup_inventory_sha256"]
            if inventory_hash is not None and (not isinstance(inventory_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", inventory_hash)):
                raise ValueError()
            if (retired or cleanup is not None) and inventory_hash is None: raise ValueError()
            if inventory_hash is not None and "COMMITTED" not in actual: raise ValueError()
            if cleanup is not None:
                if (set(cleanup) != {"role", "cursor", "intent"} or len(retired) >= len(roles) or cleanup["role"] != roles[len(retired)]
                        or type(cleanup["cursor"]) is not int
                        or not 0 <= cleanup["cursor"] <= 100000
                        or (cleanup["intent"] is not None and (type(cleanup["intent"]) is not int
                            or not cleanup["cursor"] < cleanup["intent"] <= min(cleanup["cursor"] + 128, 100000)))
                        or "COMMITTED" not in actual):
                    raise ValueError()
            if len(canonical_json(payload)) > 65536: raise ValueError("removal_journal_too_large")
        except (OSError, ValueError, KeyError, TypeError, AttributeError, StopIteration):
            fail("restore_failed", component="journal", phase="recovery")

    @staticmethod
    def _validate_cleanup_entries(cleanup: dict, row: dict) -> None:
        entries = cleanup["entries"]
        if not isinstance(entries, list) or not 1 <= len(entries) <= 100000:
            raise ValueError("invalid_cleanup_entry_count")
        paths = [entry["path"] for entry in entries]
        if (len(paths) != len(set(paths)) or entries[-1]["path"] != "."
                or paths != sorted(paths, key=lambda path:(-len(Path(path).parts) if path != "." else 0, os.fsencode(path)))):
            raise ValueError("invalid_cleanup_order")
        for entry in entries:
            path = Path(entry["path"])
            if (set(entry) != {"path", "kind", "mode", "device", "inode", "size", "sha256", "target"}
                    or path.is_absolute() or ".." in path.parts or str(path) != entry["path"]
                    or entry["kind"] not in {"directory", "file", "symlink"}
                    or any(type(entry[key]) is not int or entry[key] < 0 for key in ("mode", "device", "inode", "size"))
                    or entry["mode"] > 0o777 or entry["inode"] == 0
                    or (entry["kind"] == "file" and (not isinstance(entry["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])))
                    or (entry["kind"] != "file" and entry["sha256"] is not None)
                    or (entry["kind"] == "symlink" and not isinstance(entry["target"], str))
                    or (entry["kind"] != "symlink" and entry["target"] is not None)):
                raise ValueError("invalid_cleanup_entry")
        if entries[-1]["kind"] != row["kind"]: raise ValueError("invalid_cleanup_root")
        if row["kind"] == "file":
            if len(entries) != 1 or entries[0]["sha256"] != row["sha256"]: raise ValueError()
            return
        digest = hashlib.sha256()
        for entry in sorted(entries, key=lambda entry:b"" if entry["path"] == "." else os.fsencode(entry["path"])):
            mode = f"0{entry['mode']:03o}"; relative = entry["path"]
            if entry["kind"] == "directory": line = f"D\0{relative}\0{mode}\n".encode()
            elif entry["kind"] == "file": line = f"F\0{relative}\0{mode}\0{entry['size']}\0{entry['sha256']}\n".encode()
            else: line = f"L\0{relative}\0{entry['target']}\n".encode()
            digest.update(line)
        if digest.hexdigest() != row["sha256"]: raise ValueError("cleanup_inventory_digest_mismatch")

    @staticmethod
    def cleanup_evidence(root: Path) -> list[dict]:
        from .app_host import service_records, service_cleanup_confirmed
        evidence = []
        for role in ("imessage", "whatsapp_bridge", "mail"):
            for record in service_records(root, role):
                if (record["phase"] != "clean" or not record["cleanup_confirmed"]
                        or not service_cleanup_confirmed(root, role, record["host_identity"])):
                    fail("NATIVE_CLEANUP_UNCONFIRMED", component=role, phase="removal")
                path = root / "state/native-app/runs" / (record["run_id"] + ".json")
                evidence.append({"role":role, "run_id":record["run_id"], "boot_id":record["boot_id"], "sha256":sha256_file(path)})
        return sorted(evidence, key=lambda row:(row["role"], row["run_id"]))

    def removal_receipt_path(self) -> Path:
        return self.parent / f".ZeroSpace.uninstall-receipt.{self.transaction_id}.json"

    def cleanup_inventory_path(self) -> Path:
        return self.parent / f".ZeroSpace.uninstall-inventory.{self.transaction_id}.json"

    def _read_cleanup_inventory(self) -> dict:
        from .app_host import lifetime_module
        try:
            value = lifetime_module()._private_json(self.cleanup_inventory_path(), limit=64 * 1024 * 1024)
            digest = hashlib.sha256(canonical_json(value)).hexdigest()
            expected = self.payload["cleanup_inventory_sha256"]
            if (set(value) != {"schema_version", "operation", "transaction_id", "operation_id", "root", "commit_payload_sha256", "backups"}
                    or type(value["schema_version"]) is not int or value["schema_version"] != 1
                    or value["operation"] != "native_uninstall" or value["transaction_id"] != self.transaction_id
                    or value["operation_id"] != self.payload["operation_id"] or value["root"] != str(self.root)
                    or value["commit_payload_sha256"] != hashlib.sha256(canonical_json(self.payload["removal_commit_payload"])).hexdigest()
                    or (expected is not None and digest != expected) or sha256_file(self.cleanup_inventory_path()) != digest
                    or not isinstance(value["backups"], list)
                    or [row["role"] for row in value["backups"]] != [row["role"] for row in self.payload["removed_entries"]]):
                raise ValueError()
            for plan, row in zip(value["backups"], self.payload["removed_entries"], strict=True):
                if set(plan) != {"role", "entries"}: raise ValueError()
                self._validate_cleanup_entries(plan, row)
            cleanup = self.payload["removal_cleanup"]
            if cleanup is not None:
                count = len(next(plan["entries"] for plan in value["backups"] if plan["role"] == cleanup["role"]))
                if cleanup["cursor"] > count or (cleanup["intent"] is not None and cleanup["intent"] > count): raise ValueError()
            return value
        except (OSError, ValueError, KeyError, TypeError, AttributeError, StopIteration, lifetime_module().NativeProtocolError):
            fail("UNINSTALL_INCOMPLETE", component="cleanup-inventory", phase="recovery")

    @staticmethod
    def _cleanup_entries(base: Path, kind: str) -> list[dict]:
        paths = [base, *base.rglob("*")] if kind == "directory" else [base]
        entries = []
        for path in paths:
            info = path.lstat()
            entry_kind = "directory" if stat.S_ISDIR(info.st_mode) else "symlink" if stat.S_ISLNK(info.st_mode) else "file"
            entries.append({"path": path.relative_to(base).as_posix(), "kind": entry_kind,
                            "mode": stat.S_IMODE(info.st_mode), "device": info.st_dev, "inode": info.st_ino,
                            "size": info.st_size, "sha256": sha256_file(path) if entry_kind == "file" else None,
                            "target": os.readlink(path) if entry_kind == "symlink" else None})
        entries.sort(key=lambda entry: (-len(Path(entry["path"]).parts), os.fsencode(entry["path"])))
        return entries

    def _prepare_cleanup_inventory(self) -> dict:
        if self.payload["cleanup_inventory_sha256"] is not None: return self._read_cleanup_inventory()
        path = self.cleanup_inventory_path()
        if not _present(path):
            plans = []
            for row in self.payload["removed_entries"]:
                base = Path(row["backup"]); _verify_removed_entry(row, base)
                entries = self._cleanup_entries(base, row["kind"])
                plan = {"role":row["role"], "entries":entries}; self._validate_cleanup_entries(plan, row); plans.append(plan)
            value = {"schema_version":1, "operation":"native_uninstall", "transaction_id":self.transaction_id,
                "operation_id":self.payload["operation_id"], "root":str(self.root),
                "commit_payload_sha256":hashlib.sha256(canonical_json(self.payload["removal_commit_payload"])).hexdigest(), "backups":plans}
            if len(canonical_json(value)) > 64 * 1024 * 1024:
                fail("UNINSTALL_INCOMPLETE", component="cleanup-inventory", phase="prepare")
            atomic_write_json(path, value, overwrite=False)
            if self.fault: self.fault("CLEANUP_INVENTORY_DURABLE")
        value = self._read_cleanup_inventory()
        # An inventory written before its journal hash survived a crash can be
        # adopted only while every original backup still exists unchanged.
        for plan, row in zip(value["backups"], self.payload["removed_entries"], strict=True):
            base = Path(row["backup"]); _verify_removed_entry(row, base)
            for entry in plan["entries"]: self._verify_cleanup_entry(base if entry["path"] == "." else base / entry["path"], entry)
        self.payload["cleanup_inventory_sha256"] = hashlib.sha256(canonical_json(value)).hexdigest()
        atomic_write_json(self.journal, self.payload)
        if self.fault: self.fault("CLEANUP_INVENTORY_BOUND")
        return value

    def _verify_removal_predecessor(self) -> None:
        from .app_host import validate_prepared_receipt, verify_installed_pair
        predecessor = self.payload["removal_predecessor"]
        if predecessor["prepared_receipt"] is not None:
            if validate_prepared_receipt(self.root) != predecessor["prepared_receipt"]:
                fail("HOST_PRODUCT_MISMATCH", component="receipt", phase="rollback")
        if predecessor["pair"] is not None:
            verify_installed_pair(self.root, predecessor["pair"])
        else:
            if any(_present(self.root / name) for name in ("app", "bin", "toolchain", "config/installed-release.json")):
                fail("HOST_PRODUCT_MISMATCH", component="product", phase="rollback")
        for row in self.payload["removed_entries"]:
            _verify_removed_entry(row, Path(row["destination"]))

    def _committed_removal(self) -> bool:
        path = self.removal_receipt_path()
        if not _present(path):
            if "COMMITTED" in self.payload["completed_steps"] or self.payload["retired_backups"] or self.payload["removal_cleanup"] is not None:
                fail("UNINSTALL_INCOMPLETE", component="receipt", phase="recovery")
            return False
        receipt = validate_removal_receipt(self.root, path)
        projection = {key:receipt[key] for key in REMOVAL_PAYLOAD_FIELDS}
        if self.payload["removal_commit_payload"] != projection or "ROLLED_BACK" in self.payload["completed_steps"]:
            fail("UNINSTALL_INCOMPLETE", component="receipt", phase="recovery")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try: os.fsync(fd)
        finally: os.close(fd)
        _fsync_dir(self.parent)
        return True

    def _verify_removal_state(self, list_present) -> None:
        if list_present is None or list_present(LABEL_SETTLE_TIMEOUT_SECONDS):
            fail("NATIVE_OWNER_UNCERTAIN", component="launchagents", phase="removal")
        if self.cleanup_evidence(self.root) != self.payload["removal_commit_payload"]["cleanup_evidence"]:
            fail("NATIVE_CLEANUP_UNCONFIRMED", component="runs", phase="removal")
        cleanup = self.payload["removal_cleanup"]
        for row in self.payload["removed_entries"]:
            if _present(Path(row["destination"])):
                fail("RESIDUE_CONFLICT", component=row["role"], phase="removal")
            backup = Path(row["backup"])
            if row["role"] in self.payload["retired_backups"]:
                if _present(backup): fail("RESIDUE_CONFLICT", component=row["role"], phase="cleanup")
            elif cleanup is None or cleanup["role"] != row["role"]:
                _verify_removed_entry(row, backup)
        if cleanup is not None:
            inventory = self._read_cleanup_inventory()
            self._verify_cleanup_remaining(cleanup, next(plan["entries"] for plan in inventory["backups"] if plan["role"] == cleanup["role"]))

    def _verify_cleanup_remaining(self, cleanup: dict, entries: list) -> None:
        row = next(row for row in self.payload["removed_entries"] if row["role"] == cleanup["role"])
        base = Path(row["backup"]); remaining = set()
        for index, entry in enumerate(entries):
            path = base if entry["path"] == "." else base / entry["path"]
            if index < cleanup["cursor"]:
                if _present(path): fail("RESIDUE_CONFLICT", component=row["role"], phase="cleanup")
                continue
            if not _present(path):
                if cleanup["intent"] is not None and cleanup["cursor"] <= index < cleanup["intent"]: continue
                fail("UNINSTALL_INCOMPLETE", component=row["role"], phase="cleanup", detail="unexplained_missing_backup_entry")
            self._verify_cleanup_entry(path, entry)
            remaining.add(entry["path"])
        actual = {"."} if _present(base) else set()
        if base.is_dir() and not base.is_symlink(): actual |= {p.relative_to(base).as_posix() for p in base.rglob("*")}
        if actual != remaining: fail("RESIDUE_CONFLICT", component=row["role"], phase="cleanup")

    @staticmethod
    def _verify_cleanup_entry(path: Path, entry: dict) -> None:
        try:
            info = path.lstat()
            kind = "directory" if stat.S_ISDIR(info.st_mode) else "file" if stat.S_ISREG(info.st_mode) else "symlink" if stat.S_ISLNK(info.st_mode) else None
            if (kind != entry["kind"] or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != entry["mode"]
                    or info.st_dev != entry["device"] or info.st_ino != entry["inode"]
                    or any(p.is_symlink() for p in path.parents)
                    or kind == "file" and (info.st_size != entry["size"] or sha256_file(path) != entry["sha256"])
                    or kind == "symlink" and os.readlink(path) != entry["target"]):
                raise ValueError()
        except (OSError, ValueError):
            fail("RESIDUE_CONFLICT", component="backup", phase="cleanup")

    def _cleanup_removal(self) -> None:
        from .cli import _reconcile_retirement
        _reconcile_retirement(self, committed=True)
        inventory = None
        if len(self.payload["retired_backups"]) != len(self.payload["removed_entries"]):
            inventory = self._prepare_cleanup_inventory()
        for row in self.payload["removed_entries"]:
            if row["role"] in self.payload["retired_backups"]: continue
            entries = next(plan["entries"] for plan in inventory["backups"] if plan["role"] == row["role"])
            cleanup = self.payload["removal_cleanup"]
            if cleanup is None:
                cleanup = {"role":row["role"], "cursor":0, "intent":None}
                self.payload["removal_cleanup"] = cleanup
                self.validate_native_journal(self.root, self.journal, self.payload)
                atomic_write_json(self.journal, self.payload)
            self._verify_cleanup_remaining(cleanup, entries)
            base = Path(row["backup"])
            while cleanup["cursor"] < len(entries):
                self._verify_removal_destinations()
                index = cleanup["cursor"]
                if cleanup["intent"] is None:
                    end = min(index + 128, len(entries))
                    for candidate in entries[index:end]:
                        self._verify_cleanup_entry(base if candidate["path"] == "." else base / candidate["path"], candidate)
                    cleanup["intent"] = end; atomic_write_json(self.journal, self.payload)
                    if self.fault: self.fault(f"CLEANUP_INTENT_{row['role']}_{index}")
                self._verify_removal_destinations()
                end = cleanup["intent"]
                for index in range(cleanup["cursor"], end):
                    entry = entries[index]
                    path = base if entry["path"] == "." else base / entry["path"]
                    if _present(path):
                        self._verify_cleanup_entry(path, entry)
                        if entry["kind"] == "directory": path.rmdir()
                        else: path.unlink()
                        _fsync_dir(path.parent)
                        if self.fault: self.fault(f"CLEANUP_EFFECT_{row['role']}_{index}")
                cleanup["cursor"] = end; cleanup["intent"] = None
                atomic_write_json(self.journal, self.payload)
            self.payload["retired_backups"].append(row["role"])
            self.payload["removal_cleanup"] = None
            self._record("CLEANED_" + row["role"])
        self._verify_removal_destinations()
        path = self.cleanup_inventory_path()
        if _present(path):
            self._read_cleanup_inventory(); path.unlink(); _fsync_dir(self.parent)
            if self.fault: self.fault("CLEANUP_INVENTORY_RETIRED")
        self.journal.unlink(); _fsync_dir(self.parent)

    def _verify_removal_destinations(self) -> None:
        for row in self.payload["removed_entries"]:
            if _present(Path(row["destination"])) or (row["role"] in self.payload["retired_backups"] and _present(Path(row["backup"]))):
                fail("RESIDUE_CONFLICT", component=row["role"], phase="cleanup")

    def _restore_removal(self) -> None:
        # Validate the full set before the first restoration; no destination is overwritten.
        for row in self.payload["removed_entries"]:
            destination, backup = Path(row["destination"]), Path(row["backup"])
            if _present(destination):
                _verify_removed_entry(row, destination)
                if _present(backup): fail("RESIDUE_CONFLICT", component=row["role"], phase="rollback")
            else: _verify_removed_entry(row, backup)
        for row in reversed(self.payload["removed_entries"]):
            destination, backup = Path(row["destination"]), Path(row["backup"])
            if not _present(destination): self._move(backup, destination, "RESTORE_" + row["role"], removal_row=row)
        self._verify_removal_predecessor()
        if "ROLLED_BACK" not in self.payload["completed_steps"]: self._record("ROLLED_BACK")

    def _recover_removal(self, *, list_running, list_present, stop_label, start_label) -> None:
        from .cli import _reconcile_retirement
        from .app_host import require_replaceable_tree_idle, retire_start_permit
        if current_lock(self.parent, mode="EX") is None or list_present is None:
            fail("NATIVE_OWNER_UNCERTAIN", component="lock", phase="recovery")
        committed = self._committed_removal()
        if committed:
            # Removal authority never resumes a predecessor, including after cleanup interruption.
            with self._host_guard():
                self._verify_removal_state(list_present)
                require_replaceable_tree_idle(self.root, legacy=False,
                    extra_roots=[Path(row["backup"]) for row in self.payload["removed_entries"] if row["kind"] == "directory"])
                if "COMMITTED" not in self.payload["completed_steps"]: self._record("COMMITTED")
                self._cleanup_removal()
            return
        if "ROLLED_BACK" in self.payload["completed_steps"]:
            self._verify_removal_predecessor()
            _reconcile_retirement(self, committed=False)
            retire_start_permit(self.root, self.payload["operation_id"])
            self._resume_native(reason="rolled_back", expected=self.payload["previously_running_labels"],
                list_running=list_running, list_present=list_present, stop_label=stop_label, start_label=start_label)
            self.journal.unlink(); _fsync_dir(self.parent)
            return
        self._stop_native(list_present=list_present, stop_label=stop_label)
        with self._host_guard():
            require_replaceable_tree_idle(self.root, legacy=self.payload["removal_predecessor"]["kind"] == "prepared_over_legacy",
                extra_roots=[Path(row["backup"]) for row in self.payload["removed_entries"] if row["kind"] == "directory"])
            self._restore_removal()
        _reconcile_retirement(self, committed=False)
        retire_start_permit(self.root, self.payload["operation_id"])
        self._resume_native(reason="rolled_back", expected=self.payload["previously_running_labels"],
            list_running=list_running, list_present=list_present, stop_label=stop_label, start_label=start_label)
        self.journal.unlink(); _fsync_dir(self.parent)

    def uninstall(self, predecessor: dict, rows: list[dict], *, managed_labels, list_running, list_present, stop_label, start_label, retire=None):
        from .cli import _reconcile_retirement
        from .app_host import require_replaceable_tree_idle, native_bundle
        if self.payload.get("operation") != "native_uninstall" or current_lock(self.parent, mode="EX") is None:
            fail("NATIVE_OWNER_UNCERTAIN", component="lock", phase="removal")
        self.payload.update(removal_predecessor=predecessor, previous_pair=predecessor["pair"], removed_entries=rows,
            managed_labels=managed_labels, previously_running_labels=[label for label in managed_labels if label in set(list_running())],
            predecessor_receipt_sha256={row["role"]:row["sha256"] for row in rows if row["role"] in {"native_receipt", "installed_metadata"}},
            old_present={name:_present(self.root / name) for name in ("app", "bin", "toolchain", "model")})
        self.payload["old_present"]["metadata"] = _present(self.root / "config/installed-release.json")
        self.validate_native_journal(self.root, self.journal, self.payload)
        self._verify_removal_predecessor()
        if _present(self.removal_receipt_path()) or _present(self.cleanup_inventory_path()) or any(_present(Path(row["backup"])) for row in rows):
            fail("RESIDUE_CONFLICT", component="backup", phase="removal")
        self._record("PREPARED")
        self._stop_native(list_present=list_present, stop_label=stop_label)
        failure = None
        try:
            with self._host_guard():
                try:
                    if list_present(LABEL_SETTLE_TIMEOUT_SECONDS): fail("NATIVE_OWNER_UNCERTAIN", component="launchagents", phase="removal")
                    if retire is not None:
                        self._verify_removal_predecessor()
                        try:
                            require_replaceable_tree_idle(self.root, legacy=predecessor["kind"] == "prepared_over_legacy",
                                allow_managed=True, extra_roots=[Path(row["destination"]) for row in rows if row["role"] in {"APP", "PANEL"}])
                        except InstallerError as exc:
                            if exc.code != "UPDATE_BLOCKED_TREE_IN_USE":
                                raise
                            fail("NATIVE_OWNER_UNCERTAIN", component="process", phase="removal")
                    registrations = retire() if retire is not None else {}
                    require_replaceable_tree_idle(self.root, legacy=predecessor["kind"] == "prepared_over_legacy",
                        extra_roots=[Path(row["destination"]) for row in rows if row["role"] in {"APP", "PANEL"}])
                    self._verify_removal_predecessor()
                    evidence = self.cleanup_evidence(self.root); self._record("STOPPED")
                    for row in rows:
                        _verify_removed_entry(row, Path(row["destination"]))
                        self._move(Path(row["destination"]), Path(row["backup"]), "REMOVE_" + row["role"], removal_row=row)
                    frozen = {"schema_version":1, "operation":"native_uninstall", "transaction_id":self.transaction_id,
                        "operation_id":self.payload["operation_id"], "root":str(self.root), "bundle":str(native_bundle(self.root)),
                        "executor_manifest_sha256":self.payload["target_manifest_sha256"], "predecessor":predecessor,
                        "removed_entries":rows, "stopped_labels":managed_labels, "cleanup_evidence":evidence,
                        "preserved_paths":[str(self.root / name) for name in ("config", "state", "models")], "terminal_state":"removed"}
                    self.payload["removal_commit_payload"] = json.loads(canonical_json(frozen))
                    self._record("COMMIT_PAYLOAD_FROZEN")
                    self._verify_removal_state(list_present)
                    from datetime import datetime, timezone
                    receipt = {**frozen, "commit_payload_sha256":hashlib.sha256(canonical_json(frozen)).hexdigest(),
                        "committed_at":datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")}
                    atomic_write_json(self.removal_receipt_path(), receipt, overwrite=False)
                    if self.fault: self.fault("REMOVAL_RECEIPT_DURABLE")
                    if not self._committed_removal(): fail("UNINSTALL_INCOMPLETE", component="receipt", phase="commit")
                    self._record("COMMITTED")
                    self._cleanup_removal()
                except BaseException as exc:
                    if self._committed_removal(): raise
                    self._restore_removal(); failure = exc
        except InstallerError as exc:
            if exc.code != "NATIVE_BUSY" or any(step.startswith("INTENT_REMOVE_") for step in self.payload["completed_steps"]): raise
            self._verify_removal_predecessor(); self._record("ROLLED_BACK"); failure = exc
        if failure is not None:
            _reconcile_retirement(self, committed=False)
            self._resume_native(reason="rolled_back", expected=self.payload["previously_running_labels"],
                list_running=list_running, list_present=list_present, stop_label=stop_label, start_label=start_label)
            self.journal.unlink(); _fsync_dir(self.parent)
            raise failure
        return registrations

    @staticmethod
    def validate_native_journal(root: Path, journal: Path, payload: dict) -> None:
        if payload.get("operation") == "native_uninstall":
            Transaction._validate_removal_journal(root, journal, payload)
            return
        from .app_host import JOB_ROLES, PAIR_FIELDS, job_role, keep_awake_label, native_bundle, validate_prepared_receipt
        try:
            tx = payload["transaction_id"]
            preparation = payload.get("operation") == "native_prepare"
            fields = NATIVE_JOURNAL_FIELDS | {"previous_prepared_receipt", "target_prepared_receipt"} if preparation else NATIVE_JOURNAL_FIELDS
            if (set(payload) != fields or type(payload["schema_version"]) is not int or payload["schema_version"] != 1
                    or payload["operation"] not in {"product", "host_product", "native_prepare"}
                    or not isinstance(tx, str) or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9]+-[0-9a-f]{16}", tx)
                    or journal != root.parent / f".ZeroSpace.transaction.{tx}.json"
                    or str(UUID(payload["operation_id"])) != payload["operation_id"]
                    or not re.fullmatch(r"zerospace-[0-9A-Za-z.+-]+-darwin-arm64\.[0-9]+\+[0-9a-f]{12}", payload["target_release_id"])
                    or not re.fullmatch(r"[0-9a-f]{64}", payload["target_manifest_sha256"])
                    or not isinstance(payload["completed_steps"], list) or len(payload["completed_steps"]) > 512
                    or any(not isinstance(s, str) or len(s) > 200 for s in payload["completed_steps"])
                    or set(payload["old_present"]) != {"app", "bin", "toolchain", "metadata", "model"}
                    or any(type(v) is not bool for v in payload["old_present"].values())):
                raise ValueError()
            managed = payload["managed_labels"]
            if not isinstance(managed, list) or len(managed) != len(set(managed)) or len(managed) > len(JOB_ROLES):
                raise ValueError()
            for label in managed:
                if job_role(label) not in JOB_ROLES.values():
                    raise ValueError()
            for key in ("previously_running_labels", "target_running_labels"):
                values = payload[key]
                if not isinstance(values, list) or len(values) != len(set(values)) or not set(values).issubset(managed):
                    raise ValueError()
            for key in ("target_pair", "previous_pair"):
                pair = payload[key]
                if pair is not None:
                    if (not isinstance(pair, dict) or set(pair) != PAIR_FIELDS or pair["launch_mode"] not in {"legacy", "native_wrapper_v1"}
                            or not re.fullmatch(r"[0-9a-f]{64}", pair["manifest_sha256"])
                            or not isinstance(pair["installed_components"], dict)
                            or set(pair["installed_components"]) != {"app", "bin", "toolchain", "critical_files"}):
                        raise ValueError()
                    for name in ("app", "bin", "toolchain"):
                        component = pair["installed_components"][name]
                        if set(component) != {"path", "sha256"} or component["path"] != name or not re.fullmatch(r"[0-9a-f]{64}", component["sha256"]):
                            raise ValueError()
                    if pair["launch_mode"] == "native_wrapper_v1" and any(not isinstance(pair[k], str) or not re.fullmatch(r"[0-9a-f]{64}", pair[k]) for k in ("host_source_sha256", "host_tree_sha256")):
                        raise ValueError()
            target = payload["target_pair"]
            if target is not None and (target["launch_mode"] != "native_wrapper_v1" or target["release_id"] != payload["target_release_id"]
                    or target["manifest_sha256"] != payload["target_manifest_sha256"] or target["transaction_id"] != tx):
                raise ValueError()
            steps_done = payload["completed_steps"]
            if "COMMITTED" in steps_done and (target is None or payload["operation"] == "product" and "ROLLED_BACK" in steps_done):
                raise ValueError()
            if payload["operation"] == "product" and {"RESTORE_AFTER_TIMEOUT", "RESTORE_AFTER_ACTIVATION_FAILURE"}.intersection(steps_done):
                raise ValueError()
            if preparation:
                from .app_host import RECEIPT_FIELDS
                receipt = payload["target_prepared_receipt"]
                if (not isinstance(receipt, dict) or set(receipt) != RECEIPT_FIELDS or receipt["status"] != "prepared"
                        or receipt["transaction_id"] != tx or receipt["expected_manifest_sha256"] != payload["target_manifest_sha256"]
                        or receipt["product_release_id"] is not None or receipt["product_manifest_sha256"] is not None
                        or payload["managed_labels"] or payload["previous_pair"] is not None or payload["target_pair"] is not None):
                    raise ValueError()
                validate_prepared_receipt(root, payload=receipt, verify_host=False)
                if payload["previous_prepared_receipt"] is not None:
                    validate_prepared_receipt(root, payload=payload["previous_prepared_receipt"], verify_host=False)
            steps = {"PREPARED", "ROLLED_BACK", "CLEANED_APP", "CLEANED_BIN", "CLEANED_TOOLCHAIN", "CLEANED_METADATA", "CLEANED_MODEL"}
            steps |= {"NATIVE_PREPARED"} if preparation else {"RUNNING_LABELS_CAPTURED", "FINAL_VENV_INSTALLED", "VERIFIED", "COMMITTED", "RESUMED", "RESTORE_AFTER_TIMEOUT", "RESTORE_AFTER_ACTIVATION_FAILURE"}
            if not preparation:
                for name in ("APP", "BIN", "TOOLCHAIN", "MODEL"):
                    steps |= {f"{prefix}{age}_{name}_MOVED" for prefix in ("", "INTENT_") for age in ("OLD", "NEW")}
            for index in range(len(payload["external_files"])):
                steps.add(f"CLEANED_PLIST_{index}")
                steps |= {f"{prefix}{age}_PLIST_{index}_MOVED" for prefix in ("", "INTENT_") for age in ("OLD", "NEW")}
            steps |= {f"CLEANED_TEMP_{index}" for index in range(len(payload["temporary_paths"]))}
            if (not set(payload["completed_steps"]).issubset(steps)
                    or preparation and {"NATIVE_PREPARED", "ROLLED_BACK"}.issubset(payload["completed_steps"])):
                raise ValueError()
            # Services, managed skills, keep-awake, gateway, host, receipt, audio and retired Task.
            max_external_files = len(managed) + len(skills.KNOWN_SPECS) + 7  # includes the independent Panel
            if not isinstance(payload["external_files"], list) or len(payload["external_files"]) > max_external_files:
                raise ValueError()
            allowed_plists_directory = Path.home() / "Library/LaunchAgents"
            if os.environ.get("ZEROSPACE_INSTALL_TEST_MODE") == "1" and os.environ.get("ZEROSPACE_TEST_LAUNCH_AGENTS_DIR"):
                allowed_plists_directory = Path(os.environ["ZEROSPACE_TEST_LAUNCH_AGENTS_DIR"])
            allowed_plists = {allowed_plists_directory / (label + ".plist") for label in managed}
            allowed_plists.add(allowed_plists_directory / (keep_awake_label() + ".plist"))
            from zerospace_models.registration import LABEL as GATEWAY_LABEL
            allowed_plists.add(allowed_plists_directory / (GATEWAY_LABEL + '.plist'))
            bundle = native_bundle(root)
            for index, item in enumerate(payload["external_files"]):
                fields = {"destination", "backup", "old_present"}
                if "skill_backup" in item:
                    identity = item["skill_backup"]
                    if (preparation or not item["old_present"] or Path(item["destination"]).name not in skills.KNOWN_NAMES
                            or set(identity) != {"device", "inode"} or type(identity["device"]) is not int
                            or type(identity["inode"]) is not int or identity["device"] < 0 or identity["inode"] <= 0):
                        raise ValueError()
                    fields.add("skill_backup")
                    if "skill_restore_sha256" in item:
                        if (f"INTENT_OLD_PLIST_{index}_MOVED" not in steps_done
                                or not re.fullmatch(r"[0-9a-f]{64}", item["skill_restore_sha256"])):
                            raise ValueError()
                        fields.add("skill_restore_sha256")
                if "launcher_sha256" in item:
                    path = Path(item["destination"])
                    spec = next((s for s in skills.LAUNCHERS if s.name == path.name), None)
                    if (preparation or not spec or path != skills.destination(spec)
                            or f"INTENT_NEW_PLIST_{index}_MOVED" not in steps_done
                            or not re.fullmatch(r"[0-9a-f]{64}", item["launcher_sha256"])):
                        raise ValueError()
                    fields.add("launcher_sha256")
                if "launcher_cleanup" in item:
                    plan = item["launcher_cleanup"]
                    if (preparation or Path(item["destination"]).name not in skills.KNOWN_NAMES
                            or f"INTENT_NEW_PLIST_{index}_MOVED" not in steps_done
                            or set(plan) != {"sha256", "entries"} or not re.fullmatch(r"[0-9a-f]{64}", plan["sha256"])
                            or item.get("launcher_sha256", plan["sha256"]) != plan["sha256"]):
                        raise ValueError()
                    Transaction._validate_cleanup_entries(plan, {"kind": "directory", "sha256": plan["sha256"]})
                    fields.add("launcher_cleanup")
                if "panel_sha256" in item:
                    if (item["destination"] != str(bundle.with_name(panel.NAME))
                            or not re.fullmatch(r"[0-9a-f]{64}", item["panel_sha256"])
                            or target and not panel.bound(item["panel_sha256"], panel.receipt_hash(target))):
                        raise ValueError()
                    fields.add("panel_sha256")
                    if "panel_cleanup" in item:
                        if f"INTENT_NEW_PLIST_{index}_MOVED" not in steps_done:
                            raise ValueError()
                        Transaction._validate_cleanup_entries(
                            {"entries": item["panel_cleanup"]}, {"kind": "directory", "sha256": item["panel_sha256"]})
                        fields.add("panel_cleanup")
                if "panel_backup" in item:
                    plan = item["panel_backup"]
                    if (item["destination"] != str(bundle.with_name(panel.NAME)) or not item["old_present"]
                            or f"INTENT_OLD_PLIST_{index}_MOVED" not in steps_done
                            or set(plan) != {"entries", "sha256", "retiring"} or type(plan["retiring"]) is not bool
                            or not re.fullmatch(r"[0-9a-f]{64}", plan["sha256"])
                            or not panel.bound(plan["sha256"], panel.receipt_hash(payload["previous_pair"]))
                            or plan["retiring"] and not {"COMMITTED", "ROLLED_BACK"}.intersection(steps_done)):
                        raise ValueError()
                    Transaction._validate_cleanup_entries(plan, {"kind": "directory", "sha256": plan["sha256"]})
                    fields.add("panel_backup")
                if set(item) != fields or type(item["old_present"]) is not bool:
                    raise ValueError()
                destination, backup = Path(item["destination"]), Path(item["backup"])
                if preparation and destination not in {bundle, root / "config/native-app.json"}:
                    raise ValueError()
                allowed = destination in allowed_plists or destination in {root / "config/native-app.json", root / "config/audio.json"} or skills.is_allowed_destination(destination, root, tx)
                if destination == bundle.with_name(panel.NAME):
                    allowed = not preparation
                if destination == bundle:
                    allowed = payload["operation"] in {"host_product", "native_prepare"}
                if (not allowed or not destination.is_absolute() or destination != Path(os.path.normpath(destination))
                        or backup != destination.parent / f".{destination.name}.previous.{tx}"
                        or any(p.is_symlink() for p in destination.parents)):
                    raise ValueError()
            for value in payload["temporary_paths"]:
                path = Path(value)
                if path.parent != root.parent or path.name not in {f".ZeroSpace.staging.{tx}", f".ZeroSpace.executor.{tx}"}:
                    raise ValueError()
        except (OSError, KeyError, ValueError, TypeError, AttributeError):
            fail("restore_failed", component="journal", phase="recovery")

    @contextmanager
    def _host_guard(self):
        from .app_host import host_exclusive
        touches_host = self.payload.get("operation") in {"host_product", "native_uninstall", "native_prepare"}
        if self._host_guard_active or not touches_host:
            yield
            return
        with host_exclusive(self.root):
            self._host_guard_active = True
            try:
                yield
            finally:
                self._host_guard_active = False

    def committed_target(self) -> bool:
        """Metadata is authoritative; a missing word cannot authorize rollback."""
        from .metadata import read_metadata
        from .app_host import verify_installed_pair
        self.validate_native_journal(self.root, self.journal, self.payload)
        metadata_path = self.root / "config/installed-release.json"
        if not metadata_path.exists() and not metadata_path.is_symlink():
            if self.payload["previous_pair"] is None and self.payload["operation"] == "product" and not self.payload["old_present"]["metadata"]:
                self._verify_first_prepared(restored=False)
                return False
            fail("restore_failed", component="metadata", phase="recovery", detail="missing_commit_authority")
        installed = read_metadata(self.root)
        if installed["transaction_id"] == self.transaction_id:
            verify_installed_pair(self.root, self.payload["target_pair"])
            return True
        previous = self.payload["previous_pair"]
        if previous is None or any(installed[k] != previous[k] for k in ("transaction_id", "release_id", "manifest_sha256")):
            fail("restore_failed", component="metadata", phase="recovery", detail="unrecognized_commit_authority")
        return False

    def _verify_first_prepared(self, *, restored: bool) -> None:
        from .app_host import validate_prepared_receipt
        if self.payload["operation"] != "product" or self.payload["previous_pair"] is not None or self.payload["old_present"]["metadata"]:
            fail("restore_failed", component="journal", phase="first-install")
        metadata = self.root / "config/installed-release.json"
        if metadata.exists() or metadata.is_symlink() or any(self.payload["old_present"][name] for name in ("app", "bin", "toolchain")):
            fail("restore_failed", component="metadata", phase="first-install")
        path = self.root / "config/native-app.json"
        entries = [item for item in self.payload["external_files"] if item["destination"] == str(path) and item["old_present"]]
        if len(entries) != 1:
            fail("restore_failed", component="receipt", phase="first-install")
        backup = Path(entries[0]["backup"])
        validate_prepared_receipt(self.root, path=path if restored or not backup.exists() else backup,
                                  expected_manifest_sha256=self.payload["target_manifest_sha256"])
        if restored and any((self.root / name).exists() or (self.root / name).is_symlink() for name in ("app", "bin", "toolchain")):
            fail("restore_failed", component="code", phase="first-install")

    def prepare_host(self, external_files, *, previous: dict | None, target: dict) -> None:
        from .app_host import validate_prepared_receipt, native_bundle
        if self.payload.get("operation") != "native_prepare" or current_lock(self.parent, mode="EX") is None:
            fail("NATIVE_OWNER_UNCERTAIN", component="lock", phase="prepare")
        self.payload.update(old_present={name:(self.root / name).exists() for name in ("app", "bin", "toolchain", "model")},
                            previous_prepared_receipt=previous, target_prepared_receipt=target)
        self.payload["old_present"]["metadata"] = (self.root / "config/installed-release.json").exists()
        self.payload["external_files"] = [{"destination":str(dest),"backup":str(dest.parent / f".{dest.name}.previous.{self.transaction_id}"),
                                           "old_present":dest.exists() or dest.is_symlink()} for _,dest in external_files]
        self.validate_native_journal(self.root, self.journal, self.payload)
        self._record("PREPARED")
        with self._host_guard():
            receipt_path = self.root / "config/native-app.json"
            if previous is None:
                publishing_bundle = any(dest == native_bundle(self.root) for _, dest in external_files)
                if not publishing_bundle:
                    validate_prepared_receipt(self.root, payload=target)
                if receipt_path.exists() or receipt_path.is_symlink() or (publishing_bundle and _present(native_bundle(self.root))):
                    fail("RESIDUE_CONFLICT", component="native_app", phase="prepare")
            else:
                current = validate_prepared_receipt(self.root)
                if current != previous: fail("HOST_PRODUCT_MISMATCH", component="receipt", phase="prepare")
            try:
                for index,(source,destination) in enumerate(external_files):
                    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    if destination.exists() or destination.is_symlink():
                        self._move(destination, Path(self.payload["external_files"][index]["backup"]), f"OLD_PLIST_{index}_MOVED")
                    self._move(source, destination, f"NEW_PLIST_{index}_MOVED")
                receipt = validate_prepared_receipt(self.root)
                if receipt != target:
                    fail("HOST_PRODUCT_MISMATCH", component="receipt", phase="prepare")
                self._record("NATIVE_PREPARED")
            except BaseException:
                # The verified durable receipt is preparation authority even
                # if its confirmation write failed; recovery reconciles it.
                path = self.root / "config/native-app.json"
                from .app_host import lifetime_module
                if path.exists() and lifetime_module()._private_json(path) == target:
                    validate_prepared_receipt(self.root)
                    raise
                self._restore_external_files()
                self._verify_preparation_restored()
                self._record("ROLLED_BACK")
                raise
            self._cleanup(record=True)

    def _verify_preparation_restored(self) -> None:
        from .app_host import validate_prepared_receipt, native_bundle
        previous = self.payload["previous_prepared_receipt"]
        if previous is not None:
            if validate_prepared_receipt(self.root) != previous:
                fail("HOST_PRODUCT_MISMATCH", component="receipt", phase="prepare-recovery")
        else:
            bundle = native_bundle(self.root)
            paths = [self.root / "config/native-app.json"]
            if any(item["destination"] == str(bundle) for item in self.payload["external_files"]):
                paths.append(bundle)
            else:
                validate_prepared_receipt(self.root, payload=self.payload["target_prepared_receipt"])
            for path in paths:
                if path.exists() or path.is_symlink():
                    fail("RESIDUE_CONFLICT", component="native_app", phase="prepare-recovery")

    def _recover_preparation(self) -> None:
        from .app_host import lifetime_module, validate_prepared_receipt
        path = self.root / "config/native-app.json"
        with self._host_guard():
            if "ROLLED_BACK" in self.payload["completed_steps"]:
                self._verify_preparation_restored()
                self._cleanup()
                return
            if path.exists() and lifetime_module()._private_json(path) == self.payload["target_prepared_receipt"]:
                validate_prepared_receipt(self.root)
                if "NATIVE_PREPARED" not in self.payload["completed_steps"]: self._record("NATIVE_PREPARED")
            else:
                if "NATIVE_PREPARED" in self.payload["completed_steps"]:
                    fail("restore_failed", component="receipt", phase="prepare-recovery")
                self._restore_external_files()
                self._verify_preparation_restored()
                self._record("ROLLED_BACK")
            self._cleanup()

    def _gateway_maintenance(self, operation):
        # The gateway owns its job. Never fold it into the native host's labels.
        runtime = self.root / 'state/model-gateway'
        if not (runtime / 'launch.json').exists() and not (runtime / 'paused-for-update.json').exists():
            return
        try:
            deadline = time.monotonic() + NATIVE_STOP_TIMEOUT_SECONDS
            while True:
                try:
                    gateway_maintenance(self.root, operation, self.transaction_id, budget=lambda limit: min(20, limit))
                    break
                except RuntimeError as exc:
                    if (str(exc) != "gateway_busy" or operation != "pause"
                            or time.monotonic() >= deadline):
                        raise
                    time.sleep(.25)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            if operation in {'pause', 'preflight'} and str(exc) == 'gateway_busy':
                fail('UPDATE_BLOCKED_ACTIVE_TURN', component='model-gateway', phase=operation,
                     detail='Wait for the current turn to finish.')
            fail('transaction_failed', component='model-gateway', phase=operation, detail=str(exc))

    def _resume_paused_hosts(self) -> None:
        """Try both independent services even when the first resume fails."""
        errors = []
        if (self.root / "state/model-gateway/paused-for-update.json").exists():
            try:
                Transaction._gateway_maintenance(self, 'resume')
            except BaseException as exc:
                errors.append(exc)
        if self.payload.get("previous_pair") is not None:
            # A predecessor can leave the desired independent job unloaded during handoff.
            # This starts it only if absent and preserves the PID of a running job.
            from .update_checks import keep_awake
            try:
                keep_awake(self.root, "start")
            except BaseException as exc:
                errors.append(exc)
        if errors:
            raise errors[0]

    def _stop_native(self, *, list_present, stop_label) -> None:
        from .app_host import job_role, SERVICE_STOP_ORDER
        if current_lock(self.parent, mode="EX") is None or list_present is None:
            fail("NATIVE_OWNER_UNCERTAIN", component="lock", phase="stop")
        if self.logger is not None:
            self.logger.emit('services', 'drain', labels=self.payload['managed_labels'])
        deadline = time.monotonic() + NATIVE_GROUP_STOP_SECONDS
        present = set(list_present(max(0.0, deadline-time.monotonic())))
        # Conversion cannot manufacture CLEAN for legacy workers.
        previous = self.payload["previous_pair"]
        if previous and previous["launch_mode"] == "legacy" and present:
            fail("LEGACY_MAINTENANCE_REQUIRED", component="launchagents", phase="stop")
        if present and self.payload.get("operation") in {"product", "host_product"}:
            from . import service_update
            controller = service_update.status(self.root, allow_stopped=True)
            if controller.get("selective_updates"):
                service_update.pause_workers(self.root, self.transaction_id, set(), NATIVE_STOP_TIMEOUT_SECONDS,
                                             drain_controller=True)
            elif controller.get("services", {}).get("automation", {}).get("state") == "running":
                service_update.wait_previous_automation(self.root, NATIVE_STOP_TIMEOUT_SECONDS)
        for label in sorted(self.payload["managed_labels"], key=lambda label: SERVICE_STOP_ORDER.index(job_role(label))):
            if label in present:
                remaining = deadline-time.monotonic()
                if remaining <= 0:
                    fail("NATIVE_CLEANUP_UNCONFIRMED", component="launchagents", phase="stop")
                if self.logger is not None:
                    self.logger.emit('services', 'stop', label=label)
                stop_label(label, timeout=remaining)
                if self.logger is not None:
                    self.logger.emit('services', 'exit_confirmed', label=label)
        if set(list_present(max(0.0, deadline-time.monotonic()))) & set(self.payload["managed_labels"]):
            fail("NATIVE_CLEANUP_UNCONFIRMED", component="launchagents", phase="stop")
        if self.payload.get("operation") in {"product", "host_product"}:
            from .app_host import recover_leased_runs, service_records
            from .update_recovery import load, _unloaded
            if load(self.root).get("b") == self.transaction_id:
                # After the common drain, recheck native process ownership
                # even if A had already observed all labels unloaded.
                _unloaded(self.root, self.payload["managed_labels"], list_present)
            recover_leased_runs(self.root, service_records(self.root, None), stopped=True)

    def _resume_native(self, *, reason, expected, list_running, list_present, stop_label, start_label) -> None:
        from .app_host import start_permit, verify_installed_pair
        pair = self.payload["target_pair" if reason == "committed" else "previous_pair"]
        if pair is not None:
            verify_installed_pair(self.root, pair)
        from . import service_update
        service_update.release(self.root, self.transaction_id)
        running = set(list_running())
        present = set(list_present(LABEL_SETTLE_TIMEOUT_SECONDS))
        if running - set(expected):
            fail("NATIVE_OWNER_UNCERTAIN", component="launchagents", phase="resume")
        # A failed admission can leave a loaded job with no process. The stop
        # implementation must prove native ownership and completed cleanup.
        for label in sorted((present & set(self.payload["managed_labels"])) - running):
            stop_label(label)
        pending = [label for label in expected if label not in running]
        permission = start_permit(self.root, pending, reason=reason, transaction_id=self.transaction_id,
                                  operation_id=self.payload["operation_id"]) if pending and pair and pair["launch_mode"] == "native_wrapper_v1" else nullcontext()
        try:
            with permission:
                if self.logger is not None:
                    self.logger.emit('services', 'start', labels=pending, reason=reason)
                self._ensure_labels(expected, list_running=list_running, stop_label=stop_label, start_label=start_label)
        finally:
            # A failed Mail launch must not leave independent model hosts paused.
            if self.payload.get("operation") in {"product", "host_product"}:
                Transaction._resume_paused_hosts(self)
        if reason == "rolled_back" and self._uses_retained_recovery():
            from .update_recovery import load
            from .update_checks import verify as verify_services
            if load(self.root).get("a") == self.transaction_id:
                verify_services(self.root, self.transaction_id)
        self._record("RESUMED")

    def _uses_retained_recovery(self) -> bool:
        operation = self.payload.get("operation")
        previous = self.payload.get("previous_pair") or {}
        return operation == "product" or (operation == "host_product" and previous.get("launch_mode") == "native_wrapper_v1")

    def _activate_committed(self, *, verify, **services):
        try:
            self._resume_native(reason="committed", expected=self.payload["target_running_labels"], **services)
            from .update_checks import verify as verify_services
            if self.logger is not None:
                self.logger.emit('services', 'verify')
            verify()
            verify_services(self.root, self.transaction_id)
            if self.logger is not None:
                self.logger.emit('services', 'verified')
        except Exception as error:
            if self.payload["previous_pair"] is None:
                raise
            if self._uses_retained_recovery():
                from .update_recovery import compensate, load, save
                self._begin_restore(error)
                try:
                    compensate(self, error=error, **services)
                except Exception as recovery_error:
                    state = load(self.root)
                    state['primary'] = state.get('primary') or {
                        'code': getattr(error, 'code', 'activation_failed'),
                        'component': getattr(error, 'component', 'activation'),
                        'phase': getattr(error, 'phase', 'activation')}
                    state['secondary'] = {'code': getattr(recovery_error, 'code', 'restore_failed'),
                        'component': getattr(recovery_error, 'component', 'compensation'),
                        'phase': getattr(recovery_error, 'phase', 'recovery')}
                    save(self.root, state)
                    raise
            else:
                self._record("RESTORE_AFTER_ACTIVATION_FAILURE")
                self._begin_restore(error)
                self.rollback(restored_preflight=lambda: None, **services)
            if self.logger is not None:
                self.logger.update_result(error=error, recovery="restored")
            raise

    def _recover_native(self, *, list_running, list_present, stop_label, start_label) -> None:
        from .app_host import verify_installed_pair, retire_start_permit
        if current_lock(self.parent, mode="EX") is None or list_present is None:
            fail("NATIVE_OWNER_UNCERTAIN", component="transaction", phase="recovery")
        self.validate_native_journal(self.root, self.journal, self.payload)
        if self.payload["operation"] == "native_uninstall":
            self._recover_removal(list_running=list_running, list_present=list_present,
                                  stop_label=stop_label, start_label=start_label)
            return
        if self.payload["operation"] == "native_prepare":
            self._recover_preparation()
            return
        from .update_recovery import load, compensate
        state = load(self.root)
        if state.get("a") == self.transaction_id and state.get("obligation") == "begin_b":
            compensate(self, error=InstallerError("transaction_failed", component="activation"),
                       list_running=list_running, list_present=list_present,
                       stop_label=stop_label, start_label=start_label)
            return
        if "ROLLED_BACK" in self.payload["completed_steps"]:
            if self.payload["previous_pair"] is None: self._verify_first_prepared(restored=True)
            else: verify_installed_pair(self.root, self.payload["previous_pair"])
            retire_start_permit(self.root, self.payload["operation_id"])
            self._resume_native(reason="rolled_back", expected=self.payload["previously_running_labels"],
                list_running=list_running, list_present=list_present, stop_label=stop_label, start_label=start_label)
            self._cleanup()
        elif any(step in self.payload["completed_steps"] for step in ("RESTORE_AFTER_TIMEOUT", "RESTORE_AFTER_ACTIVATION_FAILURE")):
            self.rollback(list_running=list_running, list_present=list_present, stop_label=stop_label,
                          start_label=start_label, restored_preflight=lambda: None)
        elif self.committed_target():
            if "COMMITTED" not in self.payload["completed_steps"]:
                self._record("COMMITTED")
            retire_start_permit(self.root, self.payload["operation_id"])
            self._activate_committed(verify=lambda: None,
                list_running=list_running, list_present=list_present, stop_label=stop_label, start_label=start_label)
            self._cleanup()
        else:
            self.rollback(list_running=list_running, list_present=list_present, stop_label=stop_label,
                          start_label=start_label, restored_preflight=lambda:None)

    def _begin_restore(self, error):
        if self.logger is not None and self.payload.get("previous_pair") is not None:
            try:
                self.logger.update_result(error=error, recovery="in_progress")
            except (OSError, ValueError, InstallerError) as diagnostic_error:
                error.add_note(f"Update reporting failed: {type(diagnostic_error).__name__}")

    def _record(self, step: str) -> None:
        self.payload["completed_steps"].append(step)
        if self.payload.get("operation") == "native_uninstall":
            self.validate_native_journal(self.root, self.journal, self.payload)
        atomic_write_json(self.journal, self.payload)
        if self.logger is not None: self.logger.emit("transaction", step)
        if self.fault:
            self.fault(step)

    def _backup(self, name: str) -> Path:
        return self.parent / f".{name}.previous.{self.transaction_id}"

    def _move(self, source: Path, destination: Path, step: str, *, removal_row: dict | None = None,
              skill_backup: dict | None = None) -> None:
        self._record(f"INTENT_{step}")
        if skill_backup is not None:
            if self._skill_identity(source) != skill_backup:
                fail("RESIDUE_CONFLICT", component="skill", phase="transaction", detail=f"skill_conflict:{source.name}")
            try:
                publish_missing(source, destination)
            except FileExistsError:
                fail("RESIDUE_CONFLICT", component="skill", phase="transaction", detail=f"skill_conflict:{source.name}")
        elif removal_row is None and panel.NAME in (source.name, destination.name):
            moving_panel = self._uses_retained_recovery() and source == panel.destination(self.root)
            if moving_panel:
                panel.require_idle(source)
            try:
                publish_missing(source, destination)
            except FileExistsError:
                fail("RESIDUE_CONFLICT", component="panel", phase="transaction")
            if moving_panel:
                # A launch can race the last check. Look up the same executable
                # by inode under its backup name before publishing any new tree.
                panel.require_idle(destination, moved=True)
        elif removal_row is None:
            os.replace(source, destination)
        else:
            _verify_removed_entry(removal_row, source)
            try:
                publish_missing(source, destination)
            except FileExistsError:
                fail("RESIDUE_CONFLICT", component=removal_row["role"], phase="removal")
        _fsync_dir(source.parent)
        if destination.parent != source.parent:
            _fsync_dir(destination.parent)
        if self.fault:
            self.fault(f"EFFECT_{step}")
        self._record(step)

    @staticmethod
    def _skill_identity(path: Path) -> dict:
        skills.safe_path(path)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            fail("RESIDUE_CONFLICT", component="skill", phase="backup", detail="skill_conflict")
        return {"device": info.st_dev, "inode": info.st_ino}

    def _skill_backup_present(self, index: int, row: dict, path: Path) -> bool:
        """A neighbor, even a byte-for-byte match, cannot establish an old move."""
        if not _present(path):
            return False
        steps = self.payload["completed_steps"]
        identity = row.get("skill_backup")
        # A recorded inode can prove a rename interrupted before its
        # confirmation. Older journals must have the confirmation itself.
        if (row.get("old_present") is not True or f"INTENT_OLD_PLIST_{index}_MOVED" not in steps
                or path == Path(row["backup"]) and f"CLEANED_PLIST_{index}" in steps
                or identity is not None and ("ROLLED_BACK" in steps or self._skill_identity(path) != identity)
                or identity is None and f"OLD_PLIST_{index}_MOVED" not in steps):
            fail("restore_failed", component="skill", phase="backup", detail=f"skill_conflict:{Path(row['destination']).name}")
        return True

    def _skill_restored(self, row: dict, target: Path) -> bool:
        if "skill_restore_sha256" not in row:
            return False
        if (not _present(target) or self._skill_identity(target) != row["skill_backup"]
                or tree_digest(target) != row["skill_restore_sha256"]):
            fail("restore_failed", component="skill", phase="rollback", detail=f"skill_conflict:{target.name}")
        return True

    def _restore_skill_backup(self, row: dict, backup: Path, target: Path) -> None:
        # Return the original directory in one exclusive rename. Journal the
        # actual bytes, including late edits, before the backup path disappears.
        if "skill_restore_sha256" not in row:
            row.setdefault("skill_backup", self._skill_identity(backup))
            row["skill_restore_sha256"] = tree_digest(backup)
            atomic_write_json(self.journal, self.payload)
        self._skill_restored(row, backup)
        try:
            publish_missing(backup, target)
        except FileExistsError:
            fail("restore_failed", component="skill", phase="rollback", detail=f"skill_conflict:{target.name}")
        self._skill_restored(row, target)

    def _published_skills(self) -> dict[Path, tuple[str, set[str]]]:
        """Check candidate bytes before restoring app/bin; never infer ownership from a name."""
        checked = {}
        proofs = []
        steps = set(self.payload["completed_steps"])
        retained = None
        for index, row in enumerate(self.payload.get("external_files", [])):
            path, backup = Path(row["destination"]), Path(row["backup"])
            if path.name not in skills.KNOWN_NAMES:
                continue
            has_backup = self._skill_backup_present(index, row, backup)
            if not has_backup and self._skill_restored(row, path):
                continue
            if not {f"NEW_PLIST_{index}_MOVED", f"INTENT_NEW_PLIST_{index}_MOVED"} & steps:
                continue
            if row["old_present"] and not has_backup:
                fail("restore_failed", component="skill", phase="rollback", detail="required backup missing")
            retired = path.with_name(f".{path.name}.retiring.{self.transaction_id}")
            retiring = self.payload.get("operation") and _present(retired)
            if not retiring and not _present(path):
                continue
            try:
                skills.safe_path(path)
                if retiring and (_present(path) or "launcher_cleanup" not in row):
                    raise ValueError()
                digest = row["launcher_cleanup"]["sha256"] if retiring else tree_digest(path)
                if not retiring and has_backup and "skill_backup" not in row and tree_digest(backup) == digest:
                    continue  # Earlier installers left a copy of the old tree.
                if not checked and self._uses_retained_recovery():
                    from .update_recovery import load, retained as read_retained
                    state = load(self.root)
                    if state.get("b") == self.transaction_id:
                        retained = read_retained(self.root, state)
                if retained is not None:
                    # Compensation B publishes the exact external copies retained by A.
                    folder, record = retained
                    name = f"external-{index}"
                    if (record["external"][index] != {"destination": str(path), "name": name}
                            or record["inventory"][name] != digest):
                        raise ValueError()
                    source = folder / name
                    owned = {p.relative_to(source).as_posix() for p in source.rglob("*")}
                elif self.payload.get("operation") and "launcher_sha256" in row:
                    # The target of a canonical Task/Data link may already be gone.
                    # tree_digest covers link text, modes and the entire projection.
                    spec = next((s for s in skills.LAUNCHERS if s.name == path.name), None)
                    if not spec or path != skills.destination(spec) or row["launcher_sha256"] != digest:
                        raise ValueError()
                    owned = set(spec.files) | skills._expected_directories(spec.files)
                else:
                    if retiring:
                        raise ValueError()
                    owned = skills.check_published_launcher(path, self.root)
                if self.payload.get("operation"):
                    plan = row.get("launcher_cleanup")
                    if plan is None:
                        plan = {"sha256": digest, "entries": self._cleanup_entries(path, "directory")}
                        self._validate_cleanup_entries(plan, {"kind": "directory", "sha256": digest})
                        proofs.append((row, plan))
                    if plan["sha256"] != digest or {e["path"] for e in plan["entries"]} != owned | {"."}:
                        raise ValueError()
                    self._checked_remaining(retired if retiring else path, plan["entries"], partial=bool(retiring))
                checked[path] = digest, owned
            except (InstallerError, OSError, KeyError, IndexError, ValueError):
                fail("restore_failed", component="skill", phase="rollback", detail=f"skill_conflict:{path.name}")
        if proofs:
            # Only seal a complete, verified set, before retiring any source tree.
            for row, plan in proofs:
                if retained is None:
                    row["launcher_sha256"] = plan["sha256"]
                row["launcher_cleanup"] = plan
            self.validate_native_journal(self.root, self.journal, self.payload)
            atomic_write_json(self.journal, self.payload)
        return checked

    def _restore_files(self) -> None:
        published = self._published_skills()
        steps = set(self.payload["completed_steps"])
        for name in ("app", "bin", "toolchain"):
            active = self.root / name
            backup = self._backup(name)
            if f"NEW_{name.upper()}_MOVED" in steps or f"INTENT_NEW_{name.upper()}_MOVED" in steps:
                _remove(active)
            if backup.exists() or backup.is_symlink():
                _copy_path(backup, active)
            elif f"OLD_{name.upper()}_MOVED" in steps and self.payload["old_present"].get(name, False):
                fail("restore_failed", component=name, phase="rollback", detail="required backup missing")
        previous_metadata = self.parent / f".installed-release.previous.{self.transaction_id}"
        if _present(previous_metadata):
            restore_metadata(previous_metadata, self.root / "config/installed-release.json")
        elif not self.payload["old_present"].get("metadata", False):
            (self.root / "config/installed-release.json").unlink(missing_ok=True)
        model = self.root / "models/mlx-community--whisper-large-v3-turbo"
        model_backup = self.root / f"models/.model.previous.{self.transaction_id}"
        if "NEW_MODEL_MOVED" in steps or "INTENT_NEW_MODEL_MOVED" in steps:
            _remove(model)
        if model_backup.exists():
            _copy_path(model_backup, model)
        elif "OLD_MODEL_MOVED" in steps and self.payload["old_present"].get("model", False):
            fail("restore_failed", component="model", phase="rollback", detail="required backup missing")
        if self.fault:
            self.fault("RESTORE_TREES_RESTORED")
        self._restore_external_files(published)

    def _original_skill_present(self, destination: Path) -> bool:
        """Only an exact previous installation can disprove an unconfirmed rename."""
        if not self.payload["old_present"].get("metadata"):
            return False
        try:
            previous = read_metadata_file(self.parent / f".installed-release.previous.{self.transaction_id}")
            for spec in skills._generation_specs(skills.metadata_generation(previous)):
                receipt = previous[spec.metadata_key]
                if Path(receipt["destination"]) != destination:
                    continue
                source = self.root / "app" / spec.relative
                skills.verify(receipt, spec, canonical=source, installed_root=self.root, allow_legacy=True)
                return all((destination / name).is_symlink() == (source / name).is_symlink()
                           for name in receipt["files"])
        except (InstallerError, OSError):
            return False
        return False

    def _checked_remaining(self, base: Path, entries: list[dict], *, partial: bool) -> list[dict]:
        """Check the whole surviving inventory before touching a single entry."""
        self._verify_cleanup_entry(base, entries[-1])
        present = {".", *(p.relative_to(base).as_posix() for p in base.rglob("*"))}
        remaining = [entry for entry in entries if entry["path"] in present]
        if len(remaining) != len(present) or (not partial and len(remaining) != len(entries)):
            fail("RESIDUE_CONFLICT", component="backup", phase="cleanup")
        for entry in remaining:
            self._verify_cleanup_entry(base / entry["path"], entry)
        return remaining

    def _discard_panel_tree(self, base: Path, entries: list[dict]) -> None:
        for entry in self._checked_remaining(base, entries, partial=True):
            path = base / entry["path"]
            self._verify_cleanup_entry(path, entry)
            if entry["kind"] == "directory":
                path.rmdir()
            else:
                path.unlink()
            _fsync_dir(path.parent)

    def _retire_launcher(self, item: dict, destination: Path, owned: set[str]) -> None:
        """A missing source or a partial retirement never waives a content check."""
        retired = destination.with_name(f".{destination.name}.retiring.{self.transaction_id}")
        entries = item["launcher_cleanup"]["entries"]
        try:
            if _present(destination):
                self._checked_remaining(destination, entries, partial=False)
                publish_missing(destination, retired)
            skills.safe_path(retired)
            digest = tree_digest(retired)
            self._checked_remaining(retired, entries, partial=True)
            skills.discard_checked_copy(retired, owned, expected=digest)
            _fsync_dir(retired.parent)
        except (InstallerError, OSError, ValueError):
            fail("restore_failed", component="skill", phase="rollback", detail=f"skill_conflict:{destination.name}")

    def _panel_backup_plan(self, path: Path) -> dict:
        digest = tree_digest(path)
        if not panel.bound(digest, panel.receipt_hash(self.payload.get("previous_pair"))):
            fail("RESIDUE_CONFLICT", component="panel", phase="backup")
        plan = {"sha256": digest, "entries": self._cleanup_entries(path, "directory"), "retiring": False}
        self._validate_cleanup_entries(plan, {"kind": "directory", "sha256": digest})
        return plan

    def _check_panel_backup(self, index: int, item: dict, path: Path, *, discard: bool = False) -> None:
        """An old path is not by itself authority to retain, restore or delete a panel."""
        if not _present(path):
            return
        if (not item["old_present"] or f"INTENT_OLD_PLIST_{index}_MOVED" not in self.payload["completed_steps"]
                or path.is_symlink() or any(parent.is_symlink() for parent in path.parents)):
            fail("RESIDUE_CONFLICT", component="panel", phase="backup")
        try:
            # Pre-inventory journals can only adopt a complete, receipt-bound predecessor.
            if "panel_backup" not in item:
                item["panel_backup"] = self._panel_backup_plan(path)
            plan = item["panel_backup"]
            if not plan["retiring"]:
                self._checked_remaining(path, plan["entries"], partial=False)
            elif not discard:
                fail("RESIDUE_CONFLICT", component="panel", phase="backup")
            if discard:
                if not plan["retiring"]:
                    plan["retiring"] = True
                    atomic_write_json(self.journal, self.payload)
                self._discard_panel_tree(path, plan["entries"])
        except (InstallerError, OSError, ValueError):
            fail("RESIDUE_CONFLICT", component="panel", phase="backup")

    def _retire_panel(self, item: dict, destination: Path, digest: str | None) -> None:
        """Move the entire candidate out of the way before deleting its verified entries."""
        retired = destination.with_name(f".{destination.name}.retiring.{self.transaction_id}")
        if digest is not None:
            if _present(retired):
                fail("restore_failed", component="panel", phase="rollback")
            if "panel_cleanup" not in item:
                # Bind the original entries to the candidate receipt, including
                # their identities so recovery never sweeps a replacement.
                item.setdefault("panel_sha256", digest)
                item["panel_cleanup"] = self._cleanup_entries(destination, "directory")
                self._validate_cleanup_entries(
                    {"entries": item["panel_cleanup"]}, {"kind": "directory", "sha256": item["panel_sha256"]})
                atomic_write_json(self.journal, self.payload)
            self._checked_remaining(destination, item["panel_cleanup"], partial=False)
            publish_missing(destination, retired)
        if "panel_cleanup" not in item or not _present(retired):
            return
        self._discard_panel_tree(retired, item["panel_cleanup"])

    def _restore_external_files(self, published: dict[Path, tuple[str, set[str]]] | None = None) -> None:
        steps = set(self.payload["completed_steps"])
        for index, item in reversed(list(enumerate(self.payload.get("external_files", [])))):
            destination = Path(item["destination"])
            backup = Path(item["backup"])
            moved = f"NEW_PLIST_{index}_MOVED" in steps or f"INTENT_NEW_PLIST_{index}_MOVED" in steps
            if destination.name == panel.NAME:
                self._check_panel_backup(index, item, backup)
                previous = panel.receipt_hash(self.payload.get("previous_pair")) if item["old_present"] else None
                if item["old_present"] and not previous:
                    fail("restore_failed", component="panel", phase="rollback")
                digest = None
                if _present(destination):
                    digest = tree_digest(destination)
                    if previous and panel.bound(digest, previous):
                        continue
                    # The restored app may predate the panel. Never use its receipt for the candidate.
                    candidate = panel.receipt_hash(self.payload.get("target_pair"))
                    owned = panel.bound(digest, candidate) if candidate else item.get("panel_sha256") == digest
                    if not moved or not owned:
                        fail("restore_failed", component="panel", phase="rollback")
                if previous and (not _present(backup) or not panel.bound(tree_digest(backup), previous)):
                    fail("restore_failed", component="panel", phase="rollback")
                self._retire_panel(item, destination, digest)
                if previous:
                    self._check_panel_backup(index, item, backup)
                    publish_missing(backup, destination)
                continue
            if destination.name in skills.KNOWN_NAMES:
                has_backup = self._skill_backup_present(index, item, backup)
                if not has_backup:
                    if self._skill_restored(item, destination):
                        continue
                    # The old rename may have taken effect before its confirmation was durable.
                    if item["old_present"] and (moved or f"OLD_PLIST_{index}_MOVED" in steps or
                            f"INTENT_OLD_PLIST_{index}_MOVED" in steps and not self._original_skill_present(destination)):
                        fail("restore_failed", component="skill", phase="rollback", detail="required backup missing")
                    if not moved:
                        continue
                skills.safe_path(destination)
                skills.safe_path(backup)
                retiring = self.payload.get("operation") and _present(
                    destination.with_name(f".{destination.name}.retiring.{self.transaction_id}"))
                if _present(destination) or retiring:
                    if not retiring and has_backup and "skill_backup" not in item and tree_digest(destination) == tree_digest(backup):
                        continue
                    if not published or destination not in published:
                        fail("restore_failed", component="skill", phase="rollback", detail=f"skill_conflict:{destination.name}")
                    digest, owned = published[destination]
                    if self.payload.get("operation"):
                        self._retire_launcher(item, destination, owned)
                    else:
                        skills.discard_checked_copy(destination, owned, expected=digest)
                if self._skill_backup_present(index, item, backup):
                    self._restore_skill_backup(item, backup, destination)
                elif has_backup:
                    fail("restore_failed", component="skill", phase="rollback", detail="required backup missing")
                continue
            if moved:
                _remove(destination)
            if backup.exists() or backup.is_symlink():
                _copy_path(backup, destination)
            elif not item.get("old_present", False):
                _remove(destination)

    def _check_skill_backups(self, *, index: int | None = None, retained: Path | None = None,
                             retired_launcher: Path | None = None) -> dict[Path, set[str]]:
        """Check against the old receipt, not the candidate's reduced inventory."""
        checked = {}
        previous = None
        for i, row in enumerate(self.payload["external_files"]):
            target = Path(row["destination"])
            if (index is not None and i != index) or target.name not in skills.KNOWN_NAMES:
                continue
            backup = retained / f"external-{i}" if retained else Path(row["backup"])
            if not self._skill_backup_present(i, row, backup):
                continue
            if "ROLLED_BACK" in self.payload["completed_steps"]:
                # Only older installers left a copy after a successful rollback.
                if tree_digest(backup) != tree_digest(target):
                    fail("restore_failed", component="skill", phase="cleanup", detail="skill_conflict")
                checked[backup] = {p.relative_to(target).as_posix() for p in target.rglob("*")}
                continue
            if previous is None and self.payload["old_present"].get("metadata"):
                path = (retained / "metadata.json" if retained else
                        self.parent / f".installed-release.previous.{self.transaction_id}")
                previous = read_metadata_file(path)
            elif previous is None and self.payload.get("operation") == "product":
                # Only a validated removal can vouch for a pre-existing skill on a reinstall.
                from .app_host import latest_removal_receipt
                paths = sorted(self.parent.glob(".ZeroSpace.uninstall-receipt.*.json"))
                if paths:
                    receipt, _ = latest_removal_receipt(self.root, paths)
                    previous = skills.retired_metadata(self.root, receipt)
            owned = (skills.check_moved_copy(backup, target, self.root, previous, retired_launcher=retired_launcher)
                     if previous else None)
            if owned is None:
                fail("preflight_failed", component="skill", phase="transaction", detail=f"skill_conflict:{target.name}")
            checked[backup] = owned
        return checked

    def _cleanup(self, *, record: bool = False) -> None:
        durable = self._uses_retained_recovery()
        if (durable and self.payload.get("previous_pair")
                and "COMMITTED" in self.payload["completed_steps"]
                and "ROLLED_BACK" not in self.payload["completed_steps"]):
            from .update_recovery import retain_previous
            retain_previous(self)
        self._check_skill_backups()
        for name in ("app", "bin", "toolchain"):
            _remove(self._backup(name))
            if record:
                self._record(f"CLEANED_{name.upper()}")
        _remove(self.root / f"models/.model.previous.{self.transaction_id}")
        if record:
            self._record("CLEANED_MODEL")
        for index, item in enumerate(self.payload.get("external_files", [])):
            backup = Path(item["backup"])
            checked = self._check_skill_backups(index=index)
            if backup in checked:
                skills.discard_checked_copy(backup, checked[backup])
            elif Path(item["destination"]).name == panel.NAME:
                self._check_panel_backup(index, item, backup, discard=True)
            elif Path(item["destination"]).name not in skills.KNOWN_NAMES:
                _remove(backup)
            elif _present(backup):
                fail("restore_failed", component="skill", phase="cleanup", detail="skill_conflict")
            if record:
                self._record(f"CLEANED_PLIST_{index}")
        (self.parent / f".installed-release.previous.{self.transaction_id}").unlink(missing_ok=True)
        if record:
            self._record("CLEANED_METADATA")
        for index, value in enumerate(self.payload.get("temporary_paths", [])):
            _remove(Path(value))
            if record:
                self._record(f"CLEANED_TEMP_{index}")
        if durable:
            from .update_recovery import load, save
            state = load(self.root)
            resumed_panel = panel.resume_after_update(self.root, self.transaction_id, state)
            if state.get("a") == self.transaction_id and state.get("obligation") == "resume_a":
                rolled_back = "ROLLED_BACK" in self.payload["completed_steps"]
                state.update(phase="closed" if rolled_back else "finalizing", obligation="none" if rolled_back else "finalize",
                             result="restored" if rolled_back else None)
                save(self.root, state)
            elif resumed_panel:
                save(self.root, state)
        # Persist the remaining work before retiring the only native recovery
        # record. A crash after unlink must never leave resume_a without A.
        self.journal.unlink(missing_ok=True)
        _fsync_dir(self.parent)
        if durable:
            from .update_recovery import prune
            prune(self.root)

    def _ensure_labels(
        self,
        expected: list[str],
        *,
        list_running: Callable[[], list[str]],
        stop_label: Callable[[str], None],
        start_label: Callable[[str], None],
    ) -> None:
        managed = set(self.payload.get("managed_labels", []))
        expected_set = set(expected)
        running = set(list_running()) & managed
        for label in reversed(self.payload.get("managed_labels", [])):
            if label in running and label not in expected_set:
                stop_label(label)
        running = set(list_running()) & managed
        start_order = list(self.payload.get("managed_labels", []))
        if self.payload.get("operation"):
            from .app_host import job_role, SERVICE_START_ORDER
            start_order.sort(key=lambda label: SERVICE_START_ORDER.index(job_role(label)))
        cold_deadline = None
        for label in start_order:
            if label in expected_set and label not in running:
                if self.payload.get("operation"):
                    if cold_deadline is None:
                        cold_deadline = time.monotonic() + NATIVE_COLD_START_SECONDS
                    elif time.monotonic() >= cold_deadline:
                        fail("transaction_failed", component="launchagents", phase="resume", detail="activation_unconfirmed")
                start_label(label)
                # Native admission rejects another service's transient starting
                # record. Do not bootstrap the next wrapper until this one is live.
                deadline = cold_deadline if cold_deadline is not None else time.monotonic() + LABEL_SETTLE_TIMEOUT_SECONDS
                while label not in set(list_running()):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        fail("transaction_failed" if self.payload.get("operation") else "restore_failed",
                             component="launchagents", phase="resume", detail="activation_unconfirmed")
                    time.sleep(min(0.1, remaining))
                if cold_deadline is not None and time.monotonic() > cold_deadline:
                    fail("transaction_failed", component="launchagents", phase="resume", detail="activation_unconfirmed")
        # bootstrap returning successfully does not yet prove running with a
        # live PID. Observe the existing running-job predicate until it settles;
        # never bootstrap again while waiting, and leave the journal on timeout.
        # Share one cold start budget across all siblings and the final check;
        # never grant each label another 90 seconds or retry a bootstrap.
        deadline = cold_deadline if cold_deadline is not None else time.monotonic() + LABEL_SETTLE_TIMEOUT_SECONDS
        def children_ready():
            from .supervisor import available, ready, HOST_LABEL
            if self.payload.get("operation") and any(label.endswith(HOST_LABEL) for label in expected_set) and available(self.root):
                from .update_recovery import load
                state = load(self.root)
                if self.transaction_id in {state.get("a"), state.get("b")} and state.get("baseline"):
                    return True  # The persisted comparable checks own child readiness.
                return ready(self.root)
            return True

        while (set(list_running()) & managed) != expected_set or not children_ready():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if self.payload.get("operation"):
                    fail("transaction_failed", component="launchagents", phase="resume", detail="activation_unconfirmed")
                fail("restore_failed", component="launchagents", phase="recovery", detail="running label set mismatch")
            time.sleep(min(0.1, remaining))
        if cold_deadline is not None and time.monotonic() > cold_deadline:
            fail("transaction_failed", component="launchagents", phase="resume", detail="activation_unconfirmed")

    def _install_files(self, staged: Path, external_files, finalize_app) -> None:
        """The existing intents/moves, shared by legacy and native ordering."""
        if self._uses_retained_recovery() and any(
                source is not None and destination.name == panel.NAME for source, destination in external_files):
            panel.pause_for_update(self.root, self.transaction_id, self.payload["previous_pair"])
        for index, (source, destination) in enumerate(external_files):
            retired = None
            if destination.name in skills.KNOWN_NAMES:
                row = self.payload["external_files"][index]
                if (_present(destination) != row["old_present"] or _present(Path(row["backup"]))
                        or row["old_present"] and self._skill_identity(destination) != row["skill_backup"]):
                    fail("RESIDUE_CONFLICT", component="skill", phase="transaction", detail=f"skill_conflict:{destination.name}")
            if destination.name == panel.NAME:
                if destination != panel.destination(self.root) or any(p.is_symlink() for p in (destination, *destination.parents)):
                    fail("RESIDUE_CONFLICT", component="panel", phase="transaction")
                previous = self.payload.get("previous_pair")
                if (_present(destination) != self.payload["external_files"][index]["old_present"]
                        or _present(destination) and not panel.receipt_hash(previous)):
                    fail("RESIDUE_CONFLICT", component="panel", phase="transaction")
                panel.verify(self.root, previous, allow_missing=True)
            if destination.name == 'com.alohapeople.zerospace.model-gateway.plist':
                from zerospace_models import registration
                old, _ = registration.read_agent(self.root, Path.home(), destination)
                new, _ = registration.read_agent(self.root, Path.home(), source) if source is not None else (None, None)
                if (old is None) != (not self.payload['external_files'][index]['old_present']) or (source is not None and new is None):
                    fail('preflight_failed', component='model-gateway', phase='transaction', detail='agent_changed')
            if source is None and destination.name == skills.LINKS.name:
                previous = read_metadata(self.root)
                if skills.retired_links_target(previous, self.root) != destination:
                    fail("preflight_failed", component="skill", phase="transaction", detail="retired_skill_changed")
                retired = previous[skills.LINKS.metadata_key]
            if _present(destination):
                backup = Path(self.payload["external_files"][index]["backup"])
                if destination.name == panel.NAME:
                    self.payload["external_files"][index]["panel_backup"] = self._panel_backup_plan(destination)
                self._move(destination, backup, f"OLD_PLIST_{index}_MOVED",
                           skill_backup=self.payload["external_files"][index].get("skill_backup"))
                if retired:
                    # If an external edit landed just before rename, roll back its actual bytes.
                    skills.verify_retired_links_copy(backup, retired, self.root)
                self._check_skill_backups(index=index, retired_launcher=(
                    staged / "app.new" / skills.TASK.relative / "scripts/zerospace-task"
                    if not self.payload["old_present"]["metadata"] else None))
        for name in ("app", "bin", "toolchain"):
            active = self.root / name
            if active.exists() or active.is_symlink():
                self._move(active, self._backup(name), f"OLD_{name.upper()}_MOVED")
        for name in ("toolchain", "bin", "app"):
            self._move(staged / f"{name}.new", self.root / name, f"NEW_{name.upper()}_MOVED")
        finalize_app()
        self._record("FINAL_VENV_INSTALLED")
        staged_model = staged / "model.new"
        model = self.root / "models/mlx-community--whisper-large-v3-turbo"
        if staged_model.exists():
            if model.exists():
                self._move(model, self.root / f"models/.model.previous.{self.transaction_id}", "OLD_MODEL_MOVED")
            self._move(staged_model, model, "NEW_MODEL_MOVED")
        for index, (source, destination) in enumerate(external_files):
            if source is not None:
                destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                if destination.name in skills.KNOWN_NAMES:
                    skills.safe_path(destination)
                self._move(source, destination, f"NEW_PLIST_{index}_MOVED")

    def _commit_native(self, staged, metadata, *, list_running, list_present, stop_label, start_label,
                       finalize_app, verify_integrity, verify, external_files, on_prepared) -> None:
        if current_lock(self.parent, mode="EX") is None or list_present is None or verify_integrity is None:
            fail("NATIVE_OWNER_UNCERTAIN", component="transaction", phase="prepare")
        metadata_path = self.root / "config/installed-release.json"
        if not metadata_path.exists() and not metadata_path.is_symlink():
            self.payload["previous_pair"] = None
            self._verify_first_prepared(restored=False)
        else:
            self.payload["previous_pair"] = _transaction_pair(self.root)
        running = set(list_running())
        self.payload["previously_running_labels"] = [l for l in self.payload["managed_labels"] if l in running]
        previous = self.payload["previous_pair"]
        if previous and previous["launch_mode"] == "legacy" and list_present(NATIVE_STOP_TIMEOUT_SECONDS):
            fail("LEGACY_MAINTENANCE_REQUIRED", component="launchagents", phase="prepare")
        self.validate_native_journal(self.root, self.journal, self.payload)
        metadata_path = self.root / "config/installed-release.json"
        backup = self.parent / f".installed-release.previous.{self.transaction_id}"
        if metadata_path.exists():
            shutil.copy2(metadata_path, backup);os.chmod(backup, 0o600)
            with backup.open("rb") as stream:
                os.fsync(stream.fileno())
            _fsync_dir(backup.parent)
        self._record("PREPARED")
        # No resume_a without a durable A. Capture health before any pause,
        # stop or swap, including the first installation's setup obligation.
        if on_prepared is not None:
            on_prepared()
        self._record("RUNNING_LABELS_CAPTURED")
        failure = None
        # Wrappers retain H SH until CLEAN. Stop under L before acquiring H EX.
        try:
            self._gateway_maintenance('pause')
        except BaseException as primary:
            marker = self.root / "state/model-gateway/paused-for-update.json"
            restoring = marker.exists()
            if restoring:
                self._begin_restore(primary)
            try:
                self._resume_paused_hosts()
            except BaseException as secondary:
                primary.add_note(f"Host resumption also failed: {type(secondary).__name__}")
            if not marker.exists():
                self._record("ROLLED_BACK")
                self._cleanup(record=True)
                if restoring and self.logger and self.payload.get("previous_pair") is not None:
                    self.logger.update_result(error=primary, recovery="restored")
            raise
        try:
            self._stop_native(list_present=list_present, stop_label=stop_label)
        except BaseException as primary:
            try:
                self._record("ROLLED_BACK")
                self._resume_native(reason="rolled_back", expected=self.payload["previously_running_labels"],
                                    list_running=list_running, list_present=list_present,
                                    start_label=start_label, stop_label=stop_label)
                self._cleanup()
            except BaseException as secondary:
                primary.add_note(f"Host resumption also failed: {type(secondary).__name__}")
            raise
        try:
            with self._host_guard():
                try:
                    if self.fault:
                        self.fault("STOPPED")
                    # Check again under L immediately before the first managed rename.
                    if list_present(LABEL_SETTLE_TIMEOUT_SECONDS):
                        fail("NATIVE_OWNER_UNCERTAIN", component="launchagents", phase="swap")
                    self._install_files(staged, external_files, finalize_app)
                    metadata["transaction_id"] = self.transaction_id
                    if metadata.get("release_id") != self.release_id or metadata.get("manifest_sha256") != self.payload["target_manifest_sha256"]:
                        fail("HOST_PRODUCT_MISMATCH", component="metadata", phase="verify")
                    verify_integrity()
                    self.payload["target_pair"] = _transaction_pair(self.root, metadata)
                    if self.payload["target_pair"]["launch_mode"] != "native_wrapper_v1":
                        fail("HOST_PRODUCT_MISMATCH", component="native_app", phase="verify")
                    if (self.payload["operation"] == "product" and previous is not None and previous["launch_mode"] == "native_wrapper_v1"
                            and self.payload["target_pair"]["host_source_sha256"] != self.payload["previous_pair"]["host_source_sha256"]):
                        fail("HOST_UPDATE_REQUIRED", component="native_app", phase="verify")
                    self._record("VERIFIED")
                    self._check_skill_backups()
                    atomic_write_json(staged / "metadata.new.json", metadata)
                    os.replace(staged / "metadata.new.json", metadata_path)
                    _fsync_dir(metadata_path.parent)
                    if self.fault:
                        self.fault("METADATA_COMMITTED")
                    if not self.committed_target():
                        fail("HOST_PRODUCT_MISMATCH", component="metadata", phase="commit")
                    self._record("COMMITTED")
                except BaseException as exc:
                    if self.committed_target():
                        raise
                    self._begin_restore(exc)
                    if not any(step.startswith("INTENT_") for step in self.payload["completed_steps"]):
                        self._record("ROLLED_BACK")
                        failure = exc
                    else:
                        # Retain H through restore and its durable terminal marker.
                        self.rollback(list_running=list_running, list_present=list_present, stop_label=stop_label,
                                      start_label=start_label, restored_preflight=lambda:None, resume=False)
                        failure = exc
        except InstallerError as exc:
            if exc.code != "NATIVE_BUSY" or any(step.startswith("INTENT_") for step in self.payload["completed_steps"]):
                raise
            from .app_host import verify_installed_pair
            if self.payload["previous_pair"] is None:
                self._verify_first_prepared(restored=True)
            else:
                verify_installed_pair(self.root, self.payload["previous_pair"])
            self._begin_restore(exc)
            self._record("ROLLED_BACK")  # no managed bytes changed; H is not needed
            failure = exc
        # H has been released; L EX still belongs to this operation.
        services = dict(list_running=list_running, list_present=list_present, stop_label=stop_label, start_label=start_label)
        if failure is not None:
            self._resume_native(reason="rolled_back", expected=self.payload["previously_running_labels"], **services)
            if self.logger is not None and self.payload.get("previous_pair") is not None:
                self.logger.update_result(error=failure, recovery="restored")
            if self.journal.exists():
                self._cleanup(record=True)
            raise failure
        self._activate_committed(verify=verify, **services)
        self._cleanup(record=True)

    def rollback(
        self,
        *,
        list_running: Callable[[], list[str]],
        stop_label: Callable[[str], None],
        start_label: Callable[[str], None],
        restored_preflight: Callable[[], None],
        list_present: Callable[[float], list[str]] | None = None,
        resume: bool = True,
    ) -> None:
        if self.payload.get("operation"):
            from .app_host import verify_installed_pair, require_replaceable_tree_idle
            self.validate_native_journal(self.root, self.journal, self.payload)
            if "ROLLED_BACK" not in self.payload["completed_steps"]:
                restoring_committed = any(step in self.payload["completed_steps"] for step in ("RESTORE_AFTER_TIMEOUT", "RESTORE_AFTER_ACTIVATION_FAILURE"))
                if restoring_committed:
                    self._gateway_maintenance("pause")
                elif self.committed_target():
                    fail("restore_failed", component="metadata", phase="rollback", detail="target_already_committed")
                self._stop_native(list_present=list_present, stop_label=stop_label)
                with self._host_guard():
                    previous = self.payload["previous_pair"]
                    if previous is None:
                        require_replaceable_tree_idle(self.root, legacy=False,
                            extra_roots=[self._backup(name) for name in ("app", "bin", "toolchain")])
                    self._restore_files()
                    for name in ("app", "bin", "toolchain", "config/installed-release.json"):
                        active = self.root / name
                        entries = [active, *active.rglob("*")] if active.is_dir() else [active]
                        for path in reversed(entries):
                            if path.exists() and not path.is_symlink():
                                fd = os.open(path, os.O_RDONLY)
                                try: os.fsync(fd)
                                finally: os.close(fd)
                    for item in self.payload["external_files"]:
                        destination = Path(item["destination"])
                        if destination.exists() and not destination.is_symlink():
                            entries = [destination, *destination.rglob("*")] if destination.is_dir() else [destination]
                            for path in reversed(entries):
                                if not path.is_symlink():
                                    fd = os.open(path, os.O_RDONLY)
                                    try: os.fsync(fd)
                                    finally: os.close(fd)
                        _fsync_dir(destination.parent)
                    if previous is None: self._verify_first_prepared(restored=True)
                    else: verify_installed_pair(self.root, previous)
                    self._record("ROLLED_BACK")
            if not resume:
                return
            self._resume_native(reason="rolled_back", expected=self.payload["previously_running_labels"],
                list_running=list_running, list_present=list_present, stop_label=stop_label, start_label=start_label)
            self._cleanup(record=True)
            return
        running = set(list_running())
        for label in reversed(self.payload.get("managed_labels", [])):
            if label in running:
                stop_label(label)
                running.discard(label)
        self._restore_files()
        if any(self.payload.get("old_present", {}).get(name, False) for name in ("app", "bin", "toolchain")):
            restored_preflight()
        self._ensure_labels(
            list(self.payload.get("previously_running_labels", [])),
            list_running=list_running,
            stop_label=stop_label,
            start_label=start_label,
        )
        self._record("ROLLED_BACK")
        self._cleanup(record=True)

    def commit(
        self,
        staged: Path,
        metadata: dict[str, Any],
        *,
        managed_labels: list[str],
        target_labels: list[str],
        list_running: Callable[[], list[str]],
        stop_label: Callable[[str], None],
        start_label: Callable[[str], None],
        finalize_app: Callable[[], None],
        activation_preflight: Callable[[], None],
        restored_preflight: Callable[[], None],
        verify: Callable[[], None],
        external_files: list[tuple[Path | None, Path]],
        list_present: Callable[[float], list[str]] | None = None,
        verify_integrity: Callable[[], None] | None = None,
        on_prepared: Callable[[], None] | None = None,
    ) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.root, 0o700)
        metadata_path = self.root / "config/installed-release.json"
        self.payload["old_present"] = {name: (self.root / name).exists() for name in ("app", "bin", "toolchain")}
        self.payload["old_present"]["metadata"] = metadata_path.exists()
        model = self.root / "models/mlx-community--whisper-large-v3-turbo"
        self.payload["old_present"]["model"] = model.exists()
        self.payload["external_files"] = [
            {
                "destination": str(destination),
                "backup": str(destination.parent / f".{destination.name}.previous.{self.transaction_id}"),
                "old_present": destination.exists() or destination.is_symlink(),
            }
            for _, destination in external_files
        ]
        for row, (source, destination) in zip(self.payload["external_files"], external_files):
            if destination.name == panel.NAME and source is not None:
                # Durable even if a fault happens before target_pair is recorded.
                row["panel_sha256"] = tree_digest(source)
            if destination.name in skills.KNOWN_NAMES:
                if not skills.is_allowed_destination(destination, self.root, self.transaction_id):
                    fail("path_invalid", component="skill", phase="preflight")
                skills.safe_path(destination)
                if row["old_present"]:
                    row["skill_backup"] = self._skill_identity(destination)
        self.payload["managed_labels"] = list(managed_labels)
        self.payload["target_running_labels"] = list(target_labels)
        if self.payload.get("operation"):
            self._commit_native(staged, metadata, list_running=list_running, list_present=list_present,
                stop_label=stop_label, start_label=start_label, finalize_app=finalize_app, verify_integrity=verify_integrity,
                verify=verify, external_files=external_files, on_prepared=on_prepared)
            return
        committed = False
        try:
            if metadata_path.exists():
                shutil.copy2(metadata_path, self.parent / f".installed-release.previous.{self.transaction_id}")
                os.chmod(self.parent / f".installed-release.previous.{self.transaction_id}", 0o600)
            previously_running = [label for label in managed_labels if label in set(list_running())]
            self.payload["previously_running_labels"] = previously_running
            self._record("PREPARED")
            self._record("RUNNING_LABELS_CAPTURED")
            for label in reversed(previously_running):
                stop_label(label)
                if self.fault:
                    self.fault(f"EFFECT_STOPPED_{label}")
                self._record(f"STOPPED_{label}")
            if self.fault:
                self.fault("STOPPED")
            self._install_files(staged, external_files, finalize_app)
            if set(list_running()) & set(managed_labels):
                fail("preflight_failed", component="launchagents", phase="activation", detail="unexpected_live_owner")
            activation_preflight()
            self._record("ACTIVATION_PREFLIGHT_PASSED")
            for label in target_labels:
                start_label(label)
                if self.fault:
                    self.fault(f"EFFECT_STARTED_{label}")
                self._record(f"STARTED_{label}")
            if self.fault:
                self.fault("ACTIVATED")
            verify()
            self._record("VERIFIED")
            self._check_skill_backups()
            metadata["transaction_id"] = self.transaction_id
            atomic_write_json(staged / "metadata.new.json", metadata)
            os.replace(staged / "metadata.new.json", metadata_path)
            _fsync_dir(metadata_path.parent)
            committed = True
            if self.fault:
                self.fault("METADATA_COMMITTED")
            self._record("COMMITTED")
        except BaseException:
            if not committed:
                try:
                    self.rollback(
                        list_running=list_running,
                        stop_label=stop_label,
                        start_label=start_label,
                        restored_preflight=restored_preflight,
                    )
                except BaseException as exc:
                    fail("restore_failed", component="transaction", phase="rollback", detail=str(exc))
            raise
        self._cleanup(record=True)


def pending_journals(root: Path) -> list[Path]:
    return sorted(root.parent.glob(".ZeroSpace.transaction.*.json"))


def transaction_active(root: Path) -> bool:
    if current_lock(root.parent) is not None:
        return False
    path = root.parent / ".ZeroSpace.install.lock"
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        return False
    finally:
        os.close(fd)


def recover_pending(
    root: Path,
    *,
    removal_pin: str | None = None,
    list_running: Callable[[], list[str]],
    stop_label: Callable[[str], None],
    start_label: Callable[[str], None],
    activation_preflight: Callable[[], None],
    restored_preflight: Callable[[], None],
    list_present: Callable[[float], list[str]] | None = None,
) -> None:
    if list_present is not None:
        from .update_recovery import resume_gap
        resume_gap(root, list_running=list_running, list_present=list_present,
                   stop_label=stop_label, start_label=start_label)
    journals = pending_journals(root)
    for journal in journals:
        native_transaction = None
        try:
            payload = json.loads(journal.read_text(encoding="utf-8"))
            transaction_id = payload["transaction_id"]
            target = payload["target_release_id"]
            if "operation" in payload:
                payload = Transaction.read_native_journal(journal)
                transaction = Transaction(root, transaction_id, target, operation=payload["operation"],
                                          target_manifest_sha256=payload["target_manifest_sha256"])
                transaction.payload = payload
                transaction.validate_native_journal(root, journal, payload)
                if payload["operation"] == "native_uninstall" and payload["target_manifest_sha256"] != removal_pin:
                    fail("NATIVE_RECOVERY_REQUIRED", component="removal", phase="recovery")
                native_transaction = transaction
            else:
                if not isinstance(transaction_id, str) or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9]+-[0-9a-f]{16}", transaction_id) or journal.name != f".ZeroSpace.transaction.{transaction_id}.json":
                    raise ValueError
                for item in payload.get("external_files", []):
                    destination = Path(item["destination"])
                    backup = Path(item["backup"])
                    skill_target = destination.name in skills.KNOWN_NAMES and skills.is_allowed_destination(destination, root, transaction_id)
                    if not destination.is_absolute() or destination.parent != backup.parent or ("com.alohapeople.zerospace" not in destination.name and not skill_target) or backup.name != f".{destination.name}.previous.{transaction_id}":
                        raise ValueError
                    if skill_target:
                        skills.safe_path(destination)
                        skills.safe_path(backup)
                for value in payload.get("temporary_paths", []):
                    path = Path(value)
                    if path.parent != root.parent or path.name not in {f".ZeroSpace.staging.{transaction_id}", f".ZeroSpace.executor.{transaction_id}"}:
                        raise ValueError
        except (OSError, KeyError, ValueError, json.JSONDecodeError):
            fail("restore_failed", component="journal", phase="recovery")
        if native_transaction is not None:
            from .logging import finish_interrupted_restore
            try:
                native_transaction._recover_native(list_running=list_running, list_present=list_present,
                                                   stop_label=stop_label, start_label=start_label)
            except Exception:
                restored = "ROLLED_BACK" in native_transaction.payload["completed_steps"] and not journal.exists()
                from .update_recovery import load
                recovered = load(root)
                restored = restored or (recovered.get('a') == transaction_id and recovered.get('result') == 'restored'
                                         and recovered.get('obligation') == 'none')
                finish_interrupted_restore(root, transaction_id, "restored" if restored else "restore_failed")
                raise
            if "ROLLED_BACK" in native_transaction.payload["completed_steps"]:
                finish_interrupted_restore(root, transaction_id, "restored")
            continue
        metadata_path = root / "config/installed-release.json"
        committed = False
        try:
            installed = json.loads(metadata_path.read_text(encoding="utf-8"))
            committed = installed.get("transaction_id") == transaction_id
        except (OSError, json.JSONDecodeError):
            pass
        transaction = Transaction(root, transaction_id, target)
        transaction.payload = payload
        rolled_back = "ROLLED_BACK" in payload.get("completed_steps", [])
        if committed:
            activation_preflight()
            transaction._ensure_labels(
                list(payload.get("target_running_labels", [])),
                list_running=list_running,
                stop_label=stop_label,
                start_label=start_label,
            )
            transaction._cleanup()
        elif rolled_back:
            transaction._cleanup()
        else:
            try:
                transaction.rollback(
                    list_running=list_running,
                    stop_label=stop_label,
                    start_label=start_label,
                    restored_preflight=restored_preflight,
                )
            except BaseException as exc:
                fail("restore_failed", component="transaction", phase="recovery", detail=str(exc))

    # Recovering a precommit B can first restore its source candidate. The
    # durable B obligation still requires the forward restoration in this call.
    if list_present is not None:
        from .update_recovery import resume_gap
        resume_gap(root, list_running=list_running, list_present=list_present,
                   stop_label=stop_label, start_label=start_label)
