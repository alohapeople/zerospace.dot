"""Private handoff from the native Channels launcher to its channel bridge."""
from __future__ import annotations

import ctypes
import errno
import fcntl
from functools import lru_cache
import json
import os
from pathlib import Path
import select
import socket
import stat
import struct
import sys
import threading
import time
from uuid import UUID

from . import native_lifetime as native

_SLOTS = {"imessage": "imessage", "whatsapp": "whatsapp_bridge"}
_NAMES = {"imessage": ".im-send.sock", "whatsapp": ".wa-send.sock"}
_FIELDS = {"request_id", "thread_id", "calling_thread_id", "text", "attachments",
           "expected_binding", "expected_files", "target"}
_PROTOCOL_TIMEOUT = 5.0
CHANNEL_CONTROL_TIMEOUT = 60.0  # The existing installed control receipt timeout.


class AdmissionUnavailable(OSError):
    """The request did not reach the resident admission operation."""


class AdmissionUnconfirmed(OSError):
    """The original request may already own a durable publication."""


def _socket_path(root, channel):
    path = root / "state" / _NAMES[channel]
    info = path.parent.lstat()
    if (path.parent.resolve(strict=True) != path.parent or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid() or info.st_mode & 0o022):
        raise ValueError("unsafe channel socket directory")
    return path


@lru_cache(maxsize=1)
def _code_calls():
    if sys.platform != "darwin":
        raise ValueError("native channels require macOS")
    library = ctypes.CDLL(None, use_errno=True)
    code = library.csops
    code.argtypes = [ctypes.c_int, ctypes.c_uint, ctypes.c_void_p, ctypes.c_size_t]
    code.restype = ctypes.c_int
    audited = library.csops_audittoken
    audited.argtypes = [*code.argtypes, ctypes.c_void_p]
    audited.restype = ctypes.c_int
    return code, audited


def _signed_code(pid, token=None):
    # The same kernel CodeDirectory identity used by the local Codex reader.
    # Use the socket's audit token for the exact peer, not a recycled PID.
    code, audited = _code_calls()
    status = ctypes.c_uint32()
    digest = ctypes.create_string_buffer(20)
    def call(op, out):
        args = pid, op, ctypes.byref(out), ctypes.sizeof(out)
        return code(*args) if token is None else audited(*args, token)
    if call(0, status) or not status.value & 1 or call(5, digest) or not any(digest.raw):
        raise ValueError("unverified channel peer code")
    return digest.raw


def _run(root, run_id):
    if not isinstance(run_id, str) or str(UUID(run_id)) != run_id:
        raise ValueError("invalid channel run")
    value = native._private_json(root / "state/native-app/runs" / f"{run_id}.json")
    if value["run_id"] != run_id or value["phase"] != "running":
        raise ValueError("inactive channel run")
    return value


def _host(root, run_id, child, role):
    """Resolve the actual native ancestor for the recorded live Python child."""
    record = _run(root, run_id)
    receipt = native._private_json(root / "config/native-app.json")
    native_path = (root / "app/libexec/zerospace-service" if receipt.get("host_version") == "1.0.3" else
                   Path.home() / "Applications/ZeroSpace.app/Contents/MacOS/ZeroSpace")
    python = root / "toolchain/python/bin/python3.13"
    host = record["host_identity"]
    if (record["child_identity"] != child or record["host_source_sha256"] != receipt["host_source_sha256"]
            or receipt["launch_mode"] != "native_wrapper_v1" or host["executable"] != str(native_path)
            or host["uid"] != os.getuid() or child["uid"] != os.getuid()
            or child["executable"] != str(python.resolve(strict=True))):
        raise ValueError("channel run identity mismatch")
    if record["role"] == role:
        if child["ppid"] != host["pid"]:
            raise ValueError("channel native parent mismatch")
    elif role in _SLOTS.values() and record["role"] == "channel_control":
        # A supervised bridge has the existing mail supervisor between its
        # runtime and the native host. Bind the exact slot and run, not merely
        # any auxiliary hosted by that supervisor.
        state = native._private_json(root / "state/services/status.json")
        parent = _run(root, state["run_id"])
        row = state["services"][role]
        observed = native.process_identity(child["ppid"])
        if (state["version"] != 1 or row["state"] != "running" or row["run_id"] != run_id
                or row["identity"] != child or state["identity"] != observed
                or parent["child_identity"] != observed or parent["role"] != "mail"
                or parent["lease"] != record["lease"] or parent["host_identity"] != host
                or parent["boot_id"] != record["boot_id"]
                or parent["host_source_sha256"] != record["host_source_sha256"]
                or observed["ppid"] != host["pid"] or observed["executable"] != child["executable"]):
            raise ValueError("channel supervisor identity mismatch")
    else:
        raise ValueError("channel role mismatch")
    if not native.same_process(host):
        raise ValueError("channel native parent unavailable")
    return host


def _authenticate(connection, context, own_role, peer_run, peer_role):
    if context is None or context.stop_event.is_set():
        raise ValueError("channel native context unavailable")
    # Darwin SOL_LOCAL/LOCAL_PEERTOKEN. This identifies the connected
    # process independently of every field the client transmitted.
    token = connection.getsockopt(0, 0x006, 32)
    if len(token) != 32:
        raise ValueError("channel peer audit token unavailable")
    _, uid, _, _, _, pid, _, _ = struct.unpack("=8I", token)
    if uid != os.getuid():
        raise ValueError("channel peer owner mismatch")
    remote = native.process_identity(pid)
    if peer_role == "cli" and peer_run == "channels":
        # The installed CLI is the lifecycle executable itself. Compare the
        # kernel peer to the host already running this bridge, without a child.
        host = _run(context.root, context.run_id)["host_identity"]
        if (remote["executable"] != host["executable"] or not native.same_process(host)
                or _signed_code(pid, token) != _signed_code(host["pid"])):
            raise ValueError("channel launcher mismatch")
        return remote
    own = _host(context.root, context.run_id, native.process_identity(os.getpid()), own_role)
    other = _host(context.root, peer_run, remote, peer_role)
    _signed_code(pid, token)
    if (_signed_code(other["pid"]) != _signed_code(own["pid"])
            or not native.same_process(other) or not native.same_process(own) or not native.same_process(remote)):
        raise ValueError("channel peer signed host mismatch")
    return remote


def _read(connection, size, stop, *, deadline=None):
    data = bytearray()
    while len(data) < size:
        if stop() or (deadline is not None and time.monotonic() >= deadline):
            raise OSError("channel handoff interrupted")
        if not select.select([connection], [], [], .2)[0]:
            continue
        chunk = connection.recv(min(size - len(data), 65536))
        if not chunk:
            raise OSError("channel handoff closed")
        data.extend(chunk)
    return bytes(data)


def _frame(value):
    payload = json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
    return struct.pack("!I", len(payload)) + payload


def _receive(connection, stop, *, deadline=None, limit=None):
    length, = struct.unpack("!I", _read(connection, 4, stop, deadline=deadline))
    if not length or (limit is not None and length > limit):
        raise ValueError("invalid channel handoff size")
    result = json.loads(_read(connection, length, stop, deadline=deadline), object_pairs_hook=native._object)
    if not isinstance(result, dict):
        raise ValueError("invalid channel handoff frame")
    return result


def request(root, channel, arguments, *, context, codex_home):
    """Send one request and return the resident's response, never retrying."""
    released = False
    try:
        if (context is None or context.root != root or context.lock_mode != "SH"
                or context.stop_event.is_set() or set(arguments) != _FIELDS):
            raise ValueError("native directed channel handoff required")
        wire = _frame({"arguments": arguments, "codex_home": codex_home})
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(_PROTOCOL_TIMEOUT)
            connection.connect(str(_socket_path(root, channel)))
            # Reveal no message or destination until the exact bridge is authenticated.
            hello = _receive(connection, context.stop_event.is_set, deadline=time.monotonic() + _PROTOCOL_TIMEOUT, limit=128)
            _authenticate(connection, context, "cli", hello["run"], _SLOTS[channel])
            connection.sendall(_frame({"run": context.run_id}))
            if _read(connection, 1, context.stop_event.is_set, deadline=time.monotonic() + _PROTOCOL_TIMEOUT) != b"R":
                raise ValueError("channel admission peer not ready")
            connection.sendall(wire)
            if context.stop_event.is_set():
                raise OSError("channel handoff interrupted")
            # The runner can admit only after this complete one-byte release,
            # never from a partially received request or a closed connection.
            connection.sendall(b"S")
            released = True
            return _receive(connection, context.stop_event.is_set)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, native.NativeProtocolError) as exc:
        raise (AdmissionUnconfirmed if released else AdmissionUnavailable)() from exc


def _admit(root, channel, arguments, codex_home, cancelled):
    from zerospace_installer import skills
    from zerospace_installer.channel_admin import _explicit_send_available
    from zerospace_installer.errors import InstallerError
    from zerospace_installer.transaction import pending_journals, TransactionLock
    from .channel_send import installed_channel_request

    try:
        # The resident owns the existing transaction through publication even
        # if the initiating process disconnects and relinquishes its own lock.
        with TransactionLock(root.parent, mode="SH", create=False):
            if pending_journals(root) or skills.repair_journal(root).exists():
                return {"status": "rejected", "error_code": "transaction_failed"}
            if cancelled():
                return {"status": "rejected", "error_code": "publication_cancelled"}
            return installed_channel_request(root, "send", channel=channel, **arguments,
                public_send_available=lambda config, policy: _explicit_send_available(root, channel, config, policy, test_mode=False),
                profile_environment={"CODEX_HOME": codex_home}, publication_cancelled=cancelled)
    except InstallerError as exc:
        return {"status": "rejected", "error_code": exc.code}


def _direct_send(root, channel, arguments, cancelled):
    """The service already owns its transport. Publish once, then observe that same queue."""
    from .channel_config import load_channels_config
    from .channel_send import explicit_channel_request
    from .imessage_channel import IMessageOutboundQueue
    from .whatsapp_channel import WhatsAppOutboundEventStore

    path = root / "config/messaging.toml"
    try:
        # Serialize just publication with maintenance. A client disconnect
        # cannot release the bridge's lock during a write.
        lock = root.parent / ".ZeroSpace.install.lock"
        with lock.open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            config = load_channels_config(path.parent, config_path=path, send_channel=channel,
                                          outbox=bool(arguments["attachments"]), imessage_aliases=arguments["target"] is None)
            selected = getattr(config, channel)
            if not selected.enabled or not selected.account_id or not Path(selected.runtime_root or "").is_absolute():
                return {"status": "rejected", "error_code": "channel_unavailable"}
            queue = (IMessageOutboundQueue if channel == "imessage" else WhatsAppOutboundEventStore)(
                Path(selected.runtime_root))
            identity = {}
            result = explicit_channel_request(config=config, config_path=path, channel=channel, operation="send",
                resident_queue=queue, resident_identity=identity, publication_cancelled=cancelled,
                receipt_deadline=time.monotonic() + CHANNEL_CONTROL_TIMEOUT, **arguments)
    except BlockingIOError:
        return {"status": "rejected", "error_code": "NATIVE_BUSY"}
    except (OSError, ValueError):
        return {"status": "rejected", "error_code": "channel_unconfigured"}
    return _transport_outcome(root, channel, arguments, result, cancelled, queue=queue,
                              payload_hash=identity.get("payload_hash"))


def _valid_receipt_update(previous, current):
    """A later queue snapshot cannot replace or withdraw an accepted part."""
    for old, part in zip(previous["parts"], current["parts"], strict=True):
        if old["status"] == "SENT" and (part["status"] != "SENT" or part["native_id"] != old["native_id"]):
            return False
    return True


def _transport_outcome(root, channel, arguments, result, cancelled, *, queue=None, payload_hash=None):
    """Observe the existing consumer's receipt; neither send nor hold the install lock."""
    from .channel_send import installed_channel_request

    if result["status"] not in {"queued", "existing"}:
        return result
    observed = result
    deadline = time.monotonic() + CHANNEL_CONTROL_TIMEOUT
    scope = {k: arguments[k] for k in ("thread_id", "calling_thread_id", "request_id")}
    stamp = None
    if queue is not None:
        from .channel_send import _raw_receipt, _result, validate_explicit_item
        from .imessage_channel import OutboundQueueItem
        from .whatsapp_channel import WhatsAppOutboundEvent
        item_type = OutboundQueueItem if channel == "imessage" else WhatsAppOutboundEvent
        location = queue.path if channel == "imessage" else queue.events_dir / (result["queue_id"] + ".json")
    while observed["delivery_status"] in {"PENDING", "SENDING"} and not cancelled():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if queue is not None:
            # Both consumers replace their receipt atomically. Never rescan
            # unchanged queues or reload a different account while waiting.
            try:
                entry = location.stat()
                marker = entry.st_ino, entry.st_mtime_ns
                if stamp == marker:
                    time.sleep(min(.01, remaining))
                    continue
                stamp = marker
                row = _raw_receipt(queue, channel, result["queue_id"])
                if not row or row.get("payload_hash") != payload_hash:
                    break
                # A pending or sending batch can already have acknowledged parts.
                # Validate each replacement before keeping it for a timeout.
                item = item_type.from_dict(row)
                current = _result((item, validate_explicit_item(item, channel)), channel, "delivery")
                if any(current[k] != result[k] for k in ("request_id", "source_thread_id", "recipient", "target")):
                    break
                if not _valid_receipt_update(observed, current):
                    break
            except (OSError, ValueError, TypeError, KeyError):
                break
        else:
            current = installed_channel_request(root, "delivery", channel=channel, **scope, receipt_deadline=deadline)
        if current.get("status") == "delivery" and current["queue_id"] == result["queue_id"]:
            observed = {**current, "status": result["status"]}
            if observed["delivery_status"] not in {"PENDING", "SENDING"} or (queue is not None and observed.get("error")):
                break
        elif current.get("error_code") != "publication_unconfirmed":
            break  # Keep the last proven receipt rather than implying failure.
        if queue is None:
            time.sleep(min(.2, max(0, deadline - time.monotonic())))
    if queue is not None and observed["delivery_status"] == "SENT":
        if not observed["parts"] or not all(p["status"] == "SENT" and p["native_id"] for p in observed["parts"]):
            return {**observed, "delivery_status": "UNCERTAIN", "error": "request_record_invalid"}
    return observed


def _serve(connection, context, channel, stop, admit=_admit):
    stop_all = lambda: stop.is_set() or context.stop_event.is_set()
    deadline = time.monotonic() + _PROTOCOL_TIMEOUT
    connection.settimeout(_PROTOCOL_TIMEOUT)
    connection.sendall(_frame({"run": context.run_id}))
    hello = _receive(connection, stop_all, deadline=deadline, limit=128)
    direct = hello["run"] == "channels"
    peer = _authenticate(connection, context, _SLOTS[channel], hello["run"], "cli")
    connection.sendall(b"R")
    body = _receive(connection, stop_all, deadline=deadline)
    arguments, codex_home = body["arguments"], body["codex_home"]
    if (set(body) != {"arguments", "codex_home"} or not isinstance(arguments, dict) or set(arguments) != _FIELDS
            or (not (direct and arguments["target"] is None) and
                (not isinstance(arguments["target"], dict) or len(arguments["target"]) != 1))
            or (codex_home is not None and not isinstance(codex_home, str))):
        raise ValueError("invalid directed channel handoff")
    if _read(connection, 1, stop_all, deadline=deadline) != b"S":
        raise ValueError("channel admission not released")
    def cancelled():
        # The caller sends exactly one frame. Any later readability means
        # disconnect or excess input; neither can authorize another effect.
        return stop_all() or bool(select.select([connection], [], [], 0)[0]) or (not direct and not native.same_process(peer))
    if direct:
        result = _direct_send(context.root, channel, arguments, cancelled)
    else:
        result = admit(context.root, channel, arguments, codex_home, cancelled)
        result = _transport_outcome(context.root, channel, arguments, result, cancelled)
    connection.sendall(_frame(result))


class _Resident:
    def __init__(self, path, context, channel):
        self.path, self.context, self.channel = path, context, channel
        self.stop = threading.Event()
        self.workers = set()
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.entry = None
        try:
            try:
                self.listener.bind(str(path))
            except OSError as exc:
                if exc.errno != errno.EADDRINUSE:
                    raise
                old = path.lstat()
                if not stat.S_ISSOCK(old.st_mode) or old.st_uid != os.getuid():
                    raise
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                    probe.settimeout(.2)
                    try:
                        probe.connect(str(path))
                    except OSError as stale:
                        if stale.errno != errno.ECONNREFUSED or not os.path.samestat(old, path.lstat()):
                            raise
                    else:
                        raise OSError("channel endpoint already listening")
                path.unlink()
                self.listener.bind(str(path))
            self.entry = path.lstat()
            self.listener.listen()
            self.listener.settimeout(.2)
            self.thread = threading.Thread(target=self._run, name=f"{channel}-admission", daemon=True)
            self.thread.start()
        except BaseException:
            self._close_listener()
            raise

    def _run(self):
        while not self.stop.is_set() and not self.context.stop_event.is_set():
            self.workers = {worker for worker in self.workers if worker.is_alive()}
            try:
                connection, _ = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            def handle(peer):
                with peer:
                    try:
                        _serve(peer, self.context, self.channel, self.stop)
                    except (OSError, ValueError, TypeError, KeyError, AttributeError, native.NativeProtocolError):
                        pass  # The caller retains the original ID if acknowledgement is lost.
            worker = threading.Thread(target=handle, args=(connection,), daemon=True)
            self.workers.add(worker)
            worker.start()

    def _close_listener(self):
        self.listener.close()
        try:
            if self.entry is not None and os.path.samestat(self.entry, self.path.lstat()):
                self.path.unlink()
        except FileNotFoundError:
            pass

    def close(self):
        self.stop.set()
        try:
            self._close_listener()
        finally:
            self.thread.join()
            for worker in self.workers:
                worker.join()


def start_resident(config_path, channel):
    """Only a native attached, long-lived bridge owns an admission endpoint."""
    context = native.current()
    if (context is None or config_path != context.root / "config/messaging.toml"
            or context.service_slot not in (None, _SLOTS[channel]) or context.stop_event.is_set()):
        return None
    try:
        # This is the same verified installer zipapp used by the old readiness
        # callback. The native host validated it before releasing this run.
        archive = str(context.root / "app/zerospace_installer.pyz")
        if archive not in sys.path:
            sys.path.append(archive)
        return _Resident(_socket_path(context.root, channel), context, channel)
    except (OSError, ValueError) as exc:
        print(f"{channel} resident admission unavailable: {type(exc).__name__}", file=sys.stderr)
        return None
