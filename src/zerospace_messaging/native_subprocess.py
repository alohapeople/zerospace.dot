"""Internal second-Python runner; dedicated pipes, no Channels transport logic."""
from __future__ import annotations

import json
import os
from pathlib import Path
import selectors
import stat
import subprocess
import sys
import time
from typing import Any
from threading import Event
from uuid import uuid4

from .native_lifetime import (
    MAX_FRAME, ENV_KEY, NativeContext, NativeProtocolError, NativeCleanupUnconfirmed,
    _private_json, _object, clean_environment, process_identity,
)

def _write_record(path: Path, value: dict[str, Any]) -> None:
    """Persist only the fixed native invocation record, never command payloads."""
    if any(item.is_symlink() for item in (path.parent, *path.parent.parents)):
        raise NativeProtocolError("unsafe_native_path")
    info = path.parent.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise NativeProtocolError("unsafe_native_directory")
    temporary = path.with_name(f".{path.name}.{uuid4()}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        payload = (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()
        while payload:
            try:
                count = os.write(fd, payload)
            except InterruptedError:
                continue
            if count <= 0:
                raise OSError("native_record_short_write")
            payload = payload[count:]
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if fd >= 0:
            os.close(fd)
        temporary.unlink(missing_ok=True)


def run_child(command: list[str], *, context: NativeContext, timeout: float | None,
              max_stdout: int | None = 1_048_576, cleanup_seconds: float = 10.0,
              environment: dict[str, str] | None = None, concurrent: bool = False,
              stop_event: Event | None = None, on_ready=None,
              on_start_released=None, stream_output: bool = False, service_fd: int | None = None,
              service_slot: str | None = None) -> subprocess.CompletedProcess[bytes]:
    """Run the second Python with separate lifetime and cleanup descriptors.

    The child must use run_attached. A valid JSON result or process exit alone
    never certifies descendants. Unknown cleanup is latched and persisted; this
    helper never retries the operation or kills a worker to make an update pass.
    """
    if not command or not all(isinstance(arg, str) and "\0" not in arg for arg in command):
        raise ValueError("invalid_child_command")
    if (timeout is not None and (not isinstance(timeout, (float, int)) or isinstance(timeout, bool)
                                 or not 0 < timeout < float("inf"))):
        raise ValueError("invalid_child_timeout")
    if max_stdout is not None and (type(max_stdout) is not int or max_stdout <= 0):
        raise ValueError("invalid_child_output_limit")
    if not 0 < cleanup_seconds < float("inf"):
        raise ValueError("invalid_cleanup_timeout")
    parent_record = _private_json(context.root / "state/native-app/runs" / f"{context.run_id}.json")
    # Only the existing service slot owns concurrent workers. Ordinary CLI
    # children retain the stricter single-child contract.
    ready = context.can_start_child if concurrent else context.clean and not context.stop_event.is_set()
    if (parent_record.get("child_identity") != process_identity(os.getpid()) or not ready
            or (concurrent and parent_record.get("role") != "mail")):
        raise NativeCleanupUnconfirmed("native_parent_not_ready")
    run_id = str(uuid4())
    record_path = context.root / "state/native-app/runs" / f"{run_id}.json"
    record = {**parent_record, "run_id": run_id, "role": "channel_control", "child_identity": None,
              "phase": "starting", "cleanup_confirmed": False, "child_exit": None}
    record["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    _write_record(record_path, record)  # Intent exists before Popen.
    fds: set[int] = set()
    selector = None
    child: subprocess.Popen[bytes] | None = None
    output, errors, frame_buffer = bytearray(), bytearray(), bytearray()
    events: list[str] = []
    operation_error: Exception | None = None
    deadline = time.monotonic() + timeout if timeout is not None else None
    cleanup_deadline: float | None = None
    clean = False
    isolated = concurrent and context.lease_fd is not None and service_fd is not None

    def mark(reason):
        if not isolated:
            context.mark_unclean(reason)

    def close_fd(fd: int) -> None:
        if fd in fds:
            fds.remove(fd)
            os.close(fd)

    def stop(error: Exception | None = None) -> None:
        nonlocal operation_error, cleanup_deadline
        if error is not None and operation_error is None:
            operation_error = error
        if cleanup_deadline is None:
            cleanup_deadline = time.monotonic() + cleanup_seconds
            close_fd(life_w)

    try:
        life_r, life_w = os.pipe()
        fds.update((life_r, life_w))
        status_r, status_w = os.pipe()
        fds.update((status_r, status_w))
        selector = selectors.DefaultSelector()
        data = {"v": 1, "root": str(context.root), "run_id": run_id,
                "parent_pid": os.getpid(), "parent_run_id": context.run_id,
                "lifetime_fd": life_r, "status_fd": status_w,
                "lock_fd": context.lock_fd, "lock_mode": context.lock_mode}
        if context.lease_fd is not None:
            data["lease_fd"] = context.lease_fd
        service_fd = context.service_fd if service_fd is None else service_fd
        service_slot = context.service_slot if service_slot is None else service_slot
        if service_fd is not None:
            data.update(service_fd=service_fd, service_slot=service_slot)
        env = clean_environment(dict(os.environ if environment is None else environment))
        env[ENV_KEY] = json.dumps(data, separators=(",", ":"))
        passed = (life_r, status_w) + tuple(fd for fd in (context.lock_fd, context.lease_fd, service_fd) if fd is not None)
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, close_fds=True, pass_fds=passed, env=env)
        close_fd(life_r)
        close_fd(status_w)
        identity = context.register(child, shared_failure=not isolated)
        record.update(child_identity=identity, phase="running")
        _write_record(record_path, record)
        # attach() cannot execute the operation before this durable identity.
        token = f"START {run_id}\n".encode()
        while token:
            count = os.write(life_w, token)
            if count <= 0:
                raise NativeProtocolError("startup_short_write")
            token = token[count:]
        if on_start_released is not None:
            on_start_released()
        for stream, kind in ((child.stdout, "stdout"), (child.stderr, "stderr"), (status_r, "status")):
            fd = stream if isinstance(stream, int) else stream.fileno()
            os.set_blocking(fd, False)
            selector.register(fd, selectors.EVENT_READ, kind)
        while selector.get_map() or child.poll() is None:
            now = time.monotonic()
            if context.stop_event.is_set() or (stop_event is not None and stop_event.is_set()):
                stop()
            if deadline is not None and now >= deadline and cleanup_deadline is None:
                stop(subprocess.TimeoutExpired(command, timeout))
            if cleanup_deadline is not None and now >= cleanup_deadline:
                break
            if child.poll() is not None and cleanup_deadline is None:
                # Bound pipes retained by an orphan even after the child exits.
                stop()
            for key, _ in selector.select(0.05):
                try:
                    chunk = os.read(key.fd, 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(key.fd)
                    continue
                if key.data == "stdout":
                    if stream_output:
                        sys.stdout.buffer.write(chunk)
                        sys.stdout.buffer.flush()
                    elif max_stdout is not None and len(output) + len(chunk) > max_stdout:
                        mark("child_protocol_invalid")
                        stop(NativeProtocolError("child_output_limit"))
                    elif operation_error is None:
                        output.extend(chunk)
                elif key.data == "stderr":
                    # Drain dependency diagnostics without exposing or storing them.
                    errors.extend(chunk[:max(0, 65536 - len(errors))])
                else:
                    frame_buffer.extend(chunk)
                    if len(frame_buffer) > MAX_FRAME:
                        mark("child_protocol_invalid")
                        stop(NativeProtocolError("native_status_limit"))
                        frame_buffer.clear()
                        continue
                    while b"\n" in frame_buffer:
                        raw, _, remainder = frame_buffer.partition(b"\n")
                        frame_buffer[:] = remainder
                        try:
                            frame = json.loads(raw, object_pairs_hook=_object)
                            if (not isinstance(frame, dict) or set(frame) != {"v", "run_id", "event"}
                                    or type(frame["v"]) is not int or frame["v"] != 1
                                    or frame["run_id"] != run_id):
                                raise ValueError()
                            event = frame["event"]
                            if (not events and event == "READY") or (events == ["READY"] and event in {"CLEAN", "UNCLEAN"}):
                                events.append(event)
                                if event == "READY" and on_ready is not None:
                                    try:
                                        on_ready(dict(record))
                                    except Exception as exc:
                                        stop(exc)
                            else:
                                raise ValueError()
                        except (ValueError, KeyError, TypeError, NativeProtocolError):
                            mark("child_protocol_invalid")
                            stop(NativeProtocolError("child_protocol_invalid"))
        if child.poll() is not None:
            context.release(child)
        clean = (child.poll() is not None and not selector.get_map()
                 and events == ["READY", "CLEAN"] and not frame_buffer
                 and not isinstance(operation_error, NativeProtocolError)
                 and (concurrent or context.clean))
        if not clean:
            mark("child_cleanup_unconfirmed")
            raise NativeCleanupUnconfirmed("NATIVE_CLEANUP_UNCONFIRMED")
        if operation_error is not None:
            raise operation_error
        return subprocess.CompletedProcess(command, child.returncode, bytes(output), bytes(errors))
    except BaseException:
        if child is not None and not clean:
            mark("child_cleanup_unconfirmed")
        raise
    finally:
        prior_failure = sys.exc_info()[0] is not None
        if selector is not None:
            selector.close()
        for fd in tuple(fds):
            close_fd(fd)
        if child is not None:
            for stream in (child.stdout, child.stderr):
                if stream is not None:
                    stream.close()
        record.update(phase="clean" if clean else "unclean", cleanup_confirmed=clean,
                      child_exit=child.returncode if child is not None else None,
                      updated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        try:
            _write_record(record_path, record)
        except BaseException:
            mark("child_cleanup_unconfirmed")
            if not prior_failure:
                raise
