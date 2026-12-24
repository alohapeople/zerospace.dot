"""Private parent/child lifetime and cleanup protocol (never uses standard input).

This file is also copied verbatim into the installer zipapp by the release build.
It contains no Channels routing or public command dispatch.
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import fcntl
import json
import os
from pathlib import Path
import select
import stat
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable, TypeVar
from uuid import UUID

ENV_KEY = "ZEROSPACE_NATIVE_CONTEXT"
MAX_FRAME = 4096
_context: NativeContext | None = None


class NativeProtocolError(RuntimeError):
    pass


class NativeCleanupUnconfirmed(RuntimeError):
    pass


def checked_lease(path: Path, fd: int, expected=None) -> None:
    if type(fd) is not int or fd < 3 or any(item.is_symlink() for item in (path.parent, *path.parent.parents)):
        raise NativeProtocolError("invalid_run_lease")
    disk, held = path.lstat(), os.fstat(fd)
    if (not stat.S_ISREG(disk.st_mode) or disk.st_uid != os.getuid() or stat.S_IMODE(disk.st_mode) != 0o600
            or (held.st_dev, held.st_ino) != (disk.st_dev, disk.st_ino)
            or (expected is not None and (held.st_dev, held.st_ino) != expected)):
        raise NativeProtocolError("invalid_run_lease")


@contextmanager
def worker_lease(root: Path, name: str):
    if name not in {"automation", "imessage", "whatsapp_bridge", "whatsapp_node"}:
        raise NativeProtocolError("invalid_service_slot")
    path = root / "state/services" / f".{name}.lease"
    if any(item.is_symlink() for item in (path.parent, *path.parent.parents)):
        raise NativeProtocolError("unsafe_service_state")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        checked_lease(path, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        # A descendant retaining this open-file description must retain the lock.
        os.close(fd)


def process_identity(pid: int) -> dict[str, Any]:
    """Observe an identity, including start time; a PID alone is never enough."""
    if type(pid) is not int or pid <= 0:
        raise NativeProtocolError("invalid_process_identity")
    if sys.platform == "darwin":
        # Same libproc identity fields as active_app; stdlib-only for the zipapp.
        class ProcInfo(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint32) for name in (
                "flags", "status", "xstatus", "pid", "ppid", "uid", "gid",
                "ruid", "rgid", "svuid", "svgid", "reserved")]
            _fields_ += [("comm", ctypes.c_char * 16), ("name", ctypes.c_char * 32)]
            _fields_ += [(name, ctypes.c_uint32) for name in ("nfiles", "pgid", "pjobc", "tdev", "tpgid")]
            _fields_ += [("nice", ctypes.c_int32), ("start_sec", ctypes.c_uint64), ("start_usec", ctypes.c_uint64)]
        if (ctypes.sizeof(ProcInfo), ProcInfo.start_sec.offset, ProcInfo.start_usec.offset) != (136, 120, 128):
            raise NativeProtocolError("invalid_libproc_layout")
        proc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        proc.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        proc.proc_pidinfo.restype = ctypes.c_int
        proc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        proc.proc_pidpath.restype = ctypes.c_int
        value, buffer = ProcInfo(), ctypes.create_string_buffer(4096)
        if proc.proc_pidinfo(pid, 3, 0, ctypes.byref(value), ctypes.sizeof(value)) != ctypes.sizeof(value) or value.pid != pid:
            raise NativeProtocolError("process_identity_unavailable")
        count = proc.proc_pidpath(pid, buffer, len(buffer))
        if not 0 < count < len(buffer) or value.start_sec <= 0 or value.start_usec >= 1_000_000:
            raise NativeProtocolError("process_identity_unavailable")
        raw = buffer.raw[:count]
        raw = raw[:-1] if raw.endswith(b"\0") else raw
        if b"\0" in raw:
            raise NativeProtocolError("invalid_executable_path")
        executable = Path(raw.decode("utf-8", "strict"))
        if not executable.is_absolute():
            raise NativeProtocolError("invalid_executable_path")
        return {"pid": pid, "ppid": value.ppid, "uid": value.uid,
                "started_sec": value.start_sec, "started_usec": value.start_usec,
                "executable": str(executable.resolve(strict=True))}
    if sys.platform.startswith("linux"):
        # Test runners only; this does not add Linux product support.
        directory = Path("/proc") / str(pid)
        raw = (directory / "stat").read_text()
        fields = raw[raw.rfind(")") + 2:].split()
        ticks = int(fields[19])
        rate = os.sysconf("SC_CLK_TCK")
        return {"pid": pid, "ppid": int(fields[1]), "uid": directory.stat().st_uid,
                "started_sec": ticks // rate, "started_usec": (ticks % rate) * 1_000_000 // rate,
                "executable": str((directory / "exe").resolve(strict=True))}
    raise NativeProtocolError("unsupported_process_identity")


def same_process(identity: dict[str, Any]) -> bool:
    try:
        return process_identity(identity["pid"]) == identity
    except (OSError, KeyError, ValueError, RuntimeError):
        return False


def clean_environment(environment: dict[str, str]) -> dict[str, str]:
    """Control descriptors are explicitly forwarded only to participating Python."""
    return {key: value for key, value in environment.items()
            if key != ENV_KEY and not key.startswith("ZEROSPACE_NATIVE_")}


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise NativeProtocolError("duplicate_protocol_field")
        value[key] = item
    return value


def _private_json(path: Path, *, limit: int = 65536) -> dict[str, Any]:
    if type(limit) is not int or not 0 < limit <= 64 * 1024 * 1024:
        raise NativeProtocolError("invalid_native_record_limit")
    if any(item.is_symlink() for item in (path, *path.parents)):
        raise NativeProtocolError("unsafe_native_path")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > limit):
            raise NativeProtocolError("unsafe_native_record")
        data = bytearray()
        while chunk := os.read(fd, limit + 1 - len(data)):
            data.extend(chunk)
            if len(data) > limit:
                raise NativeProtocolError("native_record_too_large")
        after, entry = os.fstat(fd), path.lstat()
        projection = lambda s: (s.st_dev, s.st_ino, s.st_uid, s.st_mode, s.st_size, s.st_mtime_ns)
        if projection(info) != projection(after) or projection(after) != projection(entry):
            raise NativeProtocolError("native_record_changed")
        value = json.loads(data, object_pairs_hook=_object)
        if not isinstance(value, dict):
            raise NativeProtocolError("invalid_native_record")
        return value
    finally:
        os.close(fd)


def write_frame(fd: int, run_id: str, event: str) -> None:
    if event not in {"READY", "CLEAN", "UNCLEAN", "DISK_BLOCKED", "SERVICE_BLOCKED", "SERVICE_RECOVERED",
                     "STATE_SPACE_EXHAUSTED", "STATE_PERMISSION_DENIED", "STATE_READ_ONLY"}:
        raise NativeProtocolError("invalid_native_event")
    data = (json.dumps({"v": 1, "run_id": run_id, "event": event},
                       separators=(",", ":")) + "\n").encode()
    while data:
        try:
            count = os.write(fd, data)
        except InterruptedError:
            continue
        if count <= 0:
            raise NativeProtocolError("native_status_short_write")
        data = data[count:]


class NativeContext:
    def __init__(self, *, root: Path, run_id: str, lifetime_fd: int, status_fd: int,
                 lock_fd: int | None = None, lock_mode: str | None = None,
                 lease_fd: int | None = None, service_fd: int | None = None,
                 service_slot: str | None = None) -> None:
        self.root, self.run_id = root, run_id
        self.lifetime_fd, self.status_fd = lifetime_fd, status_fd
        self.lock_fd, self.lock_mode = lock_fd, lock_mode
        self.lease_fd, self.service_fd, self.service_slot = lease_fd, service_fd, service_slot
        self.stop_event = threading.Event()
        self._mutex = threading.Lock()
        self._reasons: set[str] = set()
        self._auxiliaries: dict[int, tuple[subprocess.Popen[Any], dict[str, Any]]] = {}
        self._terminal_sent = False
        self._monitor: threading.Thread | None = None

    @property
    def clean(self) -> bool:
        with self._mutex:
            return not self._reasons and not self._auxiliaries

    @property
    def can_start_child(self) -> bool:
        """Owned siblings are allowed; an uncertain cleanup or stop is not."""
        with self._mutex:
            return not self._reasons and not self.stop_event.is_set()

    def mark_unclean(self, reason: str = "auxiliary_cleanup_unconfirmed") -> None:
        # Only closed diagnostic labels, never exception/provider text.
        with self._mutex:
            self._reasons.add(reason if reason in {
                "auxiliary_cleanup_unconfirmed", "child_cleanup_unconfirmed",
                "child_protocol_invalid", "native_pipe_failed", "reader_thread_alive"
            } else "auxiliary_cleanup_unconfirmed")

    def register(self, child: subprocess.Popen[Any], *, shared_failure: bool = True) -> dict[str, Any]:
        try:
            identity = process_identity(child.pid)
            if identity["ppid"] != os.getpid() or identity["uid"] != os.getuid():
                raise NativeProtocolError("auxiliary_parent_mismatch")
        except (OSError, RuntimeError):
            if shared_failure:
                self.mark_unclean()
            raise
        with self._mutex:
            self._auxiliaries[child.pid] = (child, identity)
        return identity

    def release(self, child: subprocess.Popen[Any]) -> None:
        if child.poll() is None:
            self.mark_unclean()
            raise NativeCleanupUnconfirmed("auxiliary_still_alive")
        with self._mutex:
            self._auxiliaries.pop(child.pid, None)

    def start_monitor(self) -> None:
        if self._monitor is not None:
            raise NativeProtocolError("duplicate_lifetime_monitor")
        def monitor() -> None:
            try:
                while os.read(self.lifetime_fd, 128):
                    pass
            except OSError:
                self.mark_unclean("native_pipe_failed")
            finally:
                self.stop_event.set()
        self._monitor = threading.Thread(target=monitor, name="zerospace-lifetime", daemon=True)
        self._monitor.start()
        write_frame(self.status_fd, self.run_id, "READY")

    def effect_fds(self) -> tuple[int, ...]:
        return tuple(fd for fd in (self.lease_fd, self.service_fd) if fd is not None)

    def reap_finished(self):
        with self._mutex:
            for pid, (child, _) in tuple(self._auxiliaries.items()):
                if child.poll() is not None:
                    self._auxiliaries.pop(pid, None)

    def finish(self) -> bool:
        with self._mutex:
            if self._terminal_sent:
                return not self._reasons and not self._auxiliaries
            clean = not self._reasons and not self._auxiliaries
            self._terminal_sent = True
        try:
            write_frame(self.status_fd, self.run_id, "CLEAN" if clean else "UNCLEAN")
        except OSError:
            self.mark_unclean("native_pipe_failed")
            clean = False
        finally:
            os.close(self.status_fd)
        return clean


def current() -> NativeContext | None:
    return _context


def mark_cleanup_failed(reason: str = "auxiliary_cleanup_unconfirmed") -> None:
    if _context is not None:
        _context.mark_unclean(reason)


def attach() -> NativeContext | None:
    """Attach only an explicit, validated native descriptor handoff.

    A legacy process with closed stdin has no context and is left untouched.
    Native START is read before the record: the parent publishes its child PID
    durably before releasing this startup barrier.
    """
    global _context
    if _context is not None:
        return _context
    raw = os.environ.get(ENV_KEY)
    if raw is None:
        return None
    try:
        if len(raw) > 8192:
            raise ValueError()
        data = json.loads(raw, object_pairs_hook=_object)
        required = {"v", "root", "run_id", "parent_pid", "lifetime_fd", "status_fd",
                    "lock_fd", "lock_mode", "parent_run_id"}
        optional = {"lease_fd", "service_fd", "service_slot"}
        if not required <= set(data) <= required | optional or type(data["v"]) is not int or data["v"] != 1:
            raise ValueError()
        run_id = str(UUID(data["run_id"]))
        if run_id != data["run_id"] or data["parent_pid"] != os.getppid():
            raise ValueError()
        for key in ("lifetime_fd", "status_fd"):
            fd = data[key]
            if type(fd) is not int or fd < 3 or not stat.S_ISFIFO(os.fstat(fd).st_mode):
                raise ValueError()
            os.set_inheritable(fd, False)
        if data["lifetime_fd"] == data["status_fd"]:
            raise ValueError()
        # One short startup token; no executable content crosses this pipe.
        deadline, token = time.monotonic() + 5, bytearray()
        while not token.endswith(b"\n"):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([data["lifetime_fd"]], [], [], remaining)[0]:
                raise ValueError()
            byte = os.read(data["lifetime_fd"], 1)
            if not byte or len(token) >= 64:
                raise ValueError()
            token.extend(byte)
        if bytes(token) != f"START {run_id}\n".encode():
            raise ValueError()
        root = Path(data["root"])
        if not root.is_absolute() or root != root.resolve(strict=True):
            raise ValueError()
        receipt = _private_json(root / "config/native-app.json")
        record = _private_json(root / "state/native-app/runs" / f"{run_id}.json")
        parent_id = data["parent_run_id"]
        if parent_id is not None:
            parent_id = str(UUID(parent_id))
            parent_record = _private_json(root / "state/native-app/runs" / f"{parent_id}.json")
            parent = parent_record["child_identity"]
            if record["host_identity"] != parent_record["host_identity"]:
                raise ValueError()
        else:
            parent = record["host_identity"]
        if (receipt.get("launch_mode") != "native_wrapper_v1"
                or record.get("run_id") != run_id
                or (record.get("phase") != "running" and not (record.get("phase") == "starting"
                    and record.get("role") in {"imessage", "whatsapp_bridge", "mail"} and data["lock_fd"] is None))
                or record.get("host_source_sha256") != receipt.get("host_source_sha256")
                or parent != process_identity(os.getppid())
                or record.get("child_identity") != process_identity(os.getpid())):
            raise ValueError()
        native_exe = str(root / "app/libexec/zerospace-service") if receipt.get("host_version") == "1.0.3" else str(
            Path.home() / "Applications/ZeroSpace.app/Contents/MacOS/ZeroSpace")
        if record["host_identity"]["executable"] != native_exe:
            raise ValueError()
        lock_fd, mode = data["lock_fd"], data["lock_mode"]
        if lock_fd is not None:
            if type(lock_fd) is not int or lock_fd < 3 or mode not in {"SH", "EX"}:
                raise ValueError()
            info = os.fstat(lock_fd)
            expected = (root.parent / ".ZeroSpace.install.lock").lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or (info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino)):
                raise ValueError()
            os.set_inheritable(lock_fd, False)
        elif mode is not None:
            raise ValueError()
        lease_fd, service_fd, slot = (data.get(key) for key in ("lease_fd", "service_fd", "service_slot"))
        inherited = [fd for fd in (lock_fd, lease_fd, service_fd, data["lifetime_fd"], data["status_fd"]) if fd is not None]
        if len(set(inherited)) != len(inherited):
            raise ValueError()
        if record.get("schema_version") == 2:
            lease = record["lease"]
            owning_run = lease["run_id"]
            if (str(UUID(owning_run)) != owning_run
                    or (parent_id is None and owning_run != run_id)
                    or (parent_id is not None and parent_record.get("lease") != lease)):
                raise ValueError()
            checked_lease(root / "state/native-app/run-leases" / f"{owning_run}.lock", lease_fd,
                          (lease["device"], lease["inode"]))
            os.set_inheritable(lease_fd, False)
        elif lease_fd is not None:
            raise ValueError()
        if service_fd is not None:
            if slot not in {"automation", "imessage", "whatsapp_bridge", "whatsapp_node"} or parent_id is None:
                raise ValueError()
            checked_lease(root / "state/services" / f".{slot}.lease", service_fd)
            os.set_inheritable(service_fd, False)
        elif slot is not None:
            raise ValueError()
        _context = NativeContext(root=root, run_id=run_id, lifetime_fd=data["lifetime_fd"],
                                 status_fd=data["status_fd"], lock_fd=lock_fd, lock_mode=mode,
                                 lease_fd=lease_fd, service_fd=service_fd, service_slot=slot)
        _context.start_monitor()
        return _context
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        raise NativeProtocolError("invalid_native_handoff") from exc


_T = TypeVar("_T")


def run_attached(operation: Callable[[], _T]) -> _T:
    """Run an internal child entrypoint and report cleanup independently of success."""
    context = attach()
    try:
        return operation()
    finally:
        if context is not None and not context.finish():
            raise NativeCleanupUnconfirmed("NATIVE_CLEANUP_UNCONFIRMED")



def in_receipt_worker():
    return os.environ.get("ZEROSPACE_RECEIPT_WORKER") == "1" and os.getpgrp() == os.getpid()


def effect_fds() -> tuple[int, ...]:
    context = current()
    return context.effect_fds() if context is not None else ()


def receipt_command(command, deadline=None):
    """Own one local CLI invocation and its process group through completion or cancellation."""
    child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             start_new_session=True, pass_fds=effect_fds(),
                             env={**os.environ, "ZEROSPACE_RECEIPT_WORKER": "1"})
    previous = None
    def interrupt(signum, frame):
        raise SystemExit(128 + signum)
    try:
        if threading.current_thread() is threading.main_thread() and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL:
            previous = signal.signal(signal.SIGTERM, interrupt)
        out, _ = child.communicate(timeout=None if deadline is None else max(0.001, deadline - time.monotonic()))
        return subprocess.CompletedProcess(command, child.returncode, out, b"")
    except BaseException:
        # The new session belongs to this invocation. A stopped worker cannot ignore SIGKILL.
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.stdout.close()
        child.wait(timeout=0.2)
        raise
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)


def run_child(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
    """Load the private runner only for operations with a validated context."""
    from .native_subprocess import run_child as invoke
    return invoke(*args, **kwargs)


@contextmanager
def cooperative_signals():
    """Only explicitly attached native entries translate signals into a stop flag."""
    context = current()
    if context is None:
        yield None
        return
    previous = {}
    try:
        for number in (signal.SIGINT, signal.SIGTERM):
            previous[number] = signal.getsignal(number)
            signal.signal(number, lambda signum, frame: context.stop_event.set())
        yield context.stop_event
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
