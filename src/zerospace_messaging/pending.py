"""Recover native pre-admission messages through the same public gate and admission ledger.

Historical internal references are never dispatched by channel recovery.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import signal
from pathlib import Path
import subprocess
import stat
import time
import tempfile
import threading
from contextlib import ExitStack

RETRY_INTERVAL = 30.0
UNCERTAIN_INTERVAL = 60.0
MAX_UNCERTAIN_CHECKS = 20
MAX_PER_CYCLE = 8
RECOVERY_BUDGET = 90.0
RETIRED_CONVERSATION = "retired_conversation_send_pending"


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("recovery_timeout")
    return remaining
_background_lock = threading.Lock()
_background = {}


def _due(row, now):
    if row.get("state") == "uncertain" and row.get("recovery_checks", 0) >= MAX_UNCERTAIN_CHECKS:
        return False
    return now >= row.get("recovery_next", 0)


def _checked(row, now):
    checks = row.get("recovery_checks", 0) + 1 if row["state"] == "uncertain" else 0
    delay = min(300.0, UNCERTAIN_INTERVAL * 2 ** min(checks, 3)) if checks else RETRY_INTERVAL
    row.update(recovery_checks=checks, recovery_next=now + delay)
    if checks >= MAX_UNCERTAIN_CHECKS:
        row["recovery_attention_required"] = True


def report_recovery(root, run, **kwargs):
    try:
        attention = [row for row in run(root, **kwargs) if row.get("state") == "attention_required"]
        if not attention:
            return
        report = {"state": "attention_required", "results": attention}
    except Exception as exc:
        report = {"state": "attention_required", "reason": "pending_recovery_failed", "exception_type": type(exc).__name__}
    directory = Path(root) / "state/messaging-pending"
    if directory.is_symlink():
        return
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic(directory / "recovery-attention.json", json.dumps(report))


def recover_async(root):
    """One bounded background pass per root; publication/admission never waits for recovery."""
    root = Path(root)
    key = str(root.resolve())
    with _background_lock:
        old = _background.get(key)
        if old and (old[0].is_alive() or time.monotonic() - old[1] < 2):
            return
        thread = threading.Thread(target=report_recovery, args=(root, recover), name="messaging-pending-recovery", daemon=True)
        _background[key] = (thread, time.monotonic())
        thread.start()


def atomic(path, text):
    fd, temporary = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _run_bounded(command, *, timeout, **kwargs):
    """Recovery owns the wrapper and its descendants until a definitive ACK."""
    with subprocess.Popen(command, start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          **{key: value for key, value in kwargs.items() if key != 'capture_output'}) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def _key(sender, reference):
    return hashlib.sha256(f"{sender}\n{reference}".encode()).hexdigest()


def lookup(root, sender, reference):
    path = Path(root) / "state/messaging-pending" / (_key(sender, reference) + ".json")
    try:
        row = _read(path)
    except FileNotFoundError:
        return None
    retired = row["state"] in {"pending", "uncertain"} and _retired_conversation_send(row["intent"]["args"])
    attention = retired or (row["state"] == "uncertain" and bool(row.get("recovery_attention_required")))
    return {"ok": True, "found": True, "reference": reference, "state": row["state"],
            "detail": RETIRED_CONVERSATION if retired else row.get("reason"),
            "automatic_retry": _external_send(row["intent"]["args"]) and row["state"] in {"pending", "uncertain"} and not attention, "pre_admission": True,
            "recovery_attention_required": attention,
            **({"next": "Inspect this reference from the originating conversation; a retired or uncertain delivery must never be resent."} if attention else {})}


def _read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > 1024 * 1024:
            raise ValueError("pending_record_invalid")
        with os.fdopen(fd, closefd=False) as stream:
            return json.load(stream)
    finally:
        os.close(fd)


def _typed_circuit_send(args):
    # Match the installed CLI's distinction, not the native busy journal's
    # broader classification of arguments that require recovery.
    return any(arg.partition("=")[0] in {"--intent", "--kind", "--subject", "--forward-file"}
               for arg in args)


def _external_send(args):
    return _typed_circuit_send(args) or any(arg.partition("=")[0] == "--in-reply-to" for arg in args)


def _retired_conversation_send(args):
    if not _typed_circuit_send(args):
        return False
    target = None
    for i, arg in enumerate(args):
        option, inline, value = arg.partition("=")
        if option == "--to":
            target = value if inline else args[i + 1] if i + 1 < len(args) else None
    return target != "active-channel"


def recover(root, *, runner=subprocess.run, clock=time.time):
    root = Path(root)
    results = []
    directory = root / "state/messaging-pending"
    if not directory.is_dir() or directory.is_symlink():
        return results
    processed = 0
    # Each claimed row is deferred before the call; subsequent passes reach the remaining rows.
    for path in sorted(directory.glob("*.json")):
        if path.name == "recovery-attention.json":
            continue
        fd = None
        try:
            fd = os.open(path.with_suffix(".guard"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            row = _read(path)
            if row["state"] not in {"pending", "uncertain"} or not _due(row, clock()):
                continue
            if not _external_send(row["intent"]["args"]):
                continue  # Historical internal sends are inspectable only.
            if processed >= MAX_PER_CYCLE:
                break
            processed += 1
            intent = row["intent"]
            sender, reference, args = intent["sender"], intent["reference"], list(intent["args"])
            retired = _retired_conversation_send(args)
            if (path.stem != _key(sender, reference) or args[:2] != ["messaging", "send"]
                    or any(a.split("=", 1)[0] == "--automation" for a in args)):
                raise ValueError("pending_record_invalid")
            if any(a.split("=", 1)[0] == "--confirm" for a in args):
                # Old native journals may contain confirmations. Only the real origin may repeat one.
                row.update(state="awaiting_attestation", reason="origin_confirmation_required")
                atomic(path, json.dumps(row, ensure_ascii=False, separators=(",", ":")))
                results.append({"reference": reference, "state": row["state"], "reason": row["reason"]})
                continue
            env = dict(os.environ, CODEX_THREAD_ID=sender)
            # Persist the check lease before any potentially slow call, including after restart.
            _checked(row, clock())
            atomic(path, json.dumps(row, ensure_ascii=False, separators=(",", ":")))
            # Query the same installation and reference before every attempt, including after restart.
            deadline = time.monotonic() + RECOVERY_BUDGET
            def checkpoint(step):
                row.update(recovery_step=step, recovery_at=clock())
                atomic(path, json.dumps(row, ensure_ascii=False, separators=(",", ":")))
            def invoke(arguments):
                execute = _run_bounded if runner is subprocess.run else runner
                result = execute([str(root / "bin/zerospace"), *arguments], env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=min(30, _remaining(deadline)))
                if not result.stdout and getattr(result, "stderr", "").strip() == "NATIVE_BUSY":
                    raise BlockingIOError("native_busy")
                payload = json.loads(result.stdout)
                if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
                    raise ValueError("admission_status_unavailable")
                return payload["data"]
            try:
                checkpoint("status_reconcile")
                if retired:
                    # Check the prior generic circuit key, not a new attested
                    # receipt selected by the shape of the user's old reference.
                    from . import send as circuit
                    status = circuit.status(circuit.default_state_root(root), sender=sender, reference=reference, wait=False)
                    if status.get("found") is not True or status.get("state") not in {"received", "rejected"}:
                        results.append({"reference": reference, "state": "attention_required", "reason": RETIRED_CONVERSATION})
                        continue
                else:
                    status = invoke(["messaging", "status", "--reference", reference, "--json"])
                # Our own pre-admission status is not a circuit admission.
                if status.get("pre_admission") and status.get("admission_absent") is True:
                    status = {"ok": True, "found": False}
                if status.get("found") is True:
                    state = status.get("state")
                    if state in {"received", "queued", "conversation_only"}:
                        row.update(state="received", reason="admission_confirmed")
                    elif state in {"awaiting_attestation", "rejected"}:
                        row.update(state=state, reason="origin_confirmation_required" if state == "awaiting_attestation" else "admission_rejected")
                    else:
                        row.update(state="uncertain", reason="admission_unconfirmed")
                elif status.get("found") is False:
                    if row["state"] == "uncertain":
                        # Absence in a later status read cannot disprove an earlier possible admission.
                        row["reason"] = "admission_unconfirmed"
                        row["updated"] = clock()
                        atomic(path, json.dumps(row, ensure_ascii=False, separators=(",", ":")))
                        results.append({"reference": reference, "state": row["state"], "reason": row["reason"]})
                        continue
                    for name, digest in intent.get("files", {}).items():
                        if hashlib.sha256(Path(name).read_bytes()).hexdigest() != digest:
                            raise ValueError("attachment_changed")
                    if intent.get("literal") is not None:
                        forward = path.with_suffix(".forward.txt")
                        atomic(forward, intent["literal"])
                        args = [str(forward) if a == "__pending_forward__" else a for a in args]
                    # Persist an in-flight state before subprocess execution. A lost ACK never authorizes replay.
                    row.update(state="uncertain", reason="admission_in_flight")
                    atomic(path, json.dumps(row, ensure_ascii=False, separators=(",", ":")))
                    checkpoint("delivery")
                    result = invoke(args)
                    state = result.get("state")
                    if result.get("pre_admission") or state == "pending":
                        row.update(state="pending", reason=result.get("detail") or "native_busy")
                    elif state in {"received", "queued", "conversation_only", "awaiting_attestation", "rejected"}:
                        row.update(state=state, reason="origin_confirmation_required" if state == "awaiting_attestation" else result.get("detail"))
                    else:
                        row.update(state="uncertain", reason="admission_unconfirmed")
                else:
                    row["reason"] = "admission_status_unavailable"
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                if retired:
                    results.append({"reference": reference, "state": "attention_required", "reason": RETIRED_CONVERSATION})
                    continue
                row["reason"] = ("recovery_timeout" if time.monotonic() >= deadline else str(exc) if str(exc) in {"attachment_changed", "native_busy", "native_origin_pending", "pending_record_invalid", "recovery_timeout"} else
                                 "admission_status_unavailable" if row["state"] == "pending" else "admission_unconfirmed")
            row["updated"] = clock()
            atomic(path, json.dumps(row, ensure_ascii=False, separators=(",", ":")))
            results.append({"reference": reference, "state": row["state"], "reason": row["reason"]})
        except (OSError, ValueError, KeyError, TypeError):
            results.append({"reference": path.stem, "state": "attention_required", "reason": "pending_record_invalid"})
        finally:
            if fd is not None:
                os.close(fd)
    return results


def recover_attested(root, *, clock=time.time, stop_event=None):
    """Resume only envelopes already attested by R112, never prepare or confirm a receipt."""
    if not (Path(root) / "state/messaging").is_dir():
        return []
    from . import internal, internal_runtime, send as circuit
    state = circuit.default_state_root(root)
    def eligible(row):
        # Reconcile the original destination even after a recurring schedule advances.
        return (row.get("from") == "Automation" and row.get("state") == "uncertain"
                and row.get("attested") and _due(row, clock()))

    def candidates(records):
        for row in records.values():
            circuit._settle(row)
        return [row["reference"] for row in sorted(records.values(), key=lambda r: r.get("recovery_next", 0))
                if row.get("channel") == "internal" and eligible(row)][:MAX_PER_CYCLE]
    # Inspect without saving the entire circuit on every idle publication tick.
    snapshot = circuit._store(state).load() or {}
    keys = {k for k, row in snapshot.get("records", {}).items() if row.get("from") == "Automation"}
    keys.update(p.name for p in (state / "internal-receipts/scheduled").glob("*"))
    rows = {k: row for k in keys if (row := internal.receipts.read(state, k))}
    refs = candidates(rows)
    if not refs:
        return []
    # Apply the same shared gates as an R112 internal send; never bypass maintenance.
    with ExitStack() as gates:
        try:
            for name in (".ZeroSpace.native-host.lock", ".ZeroSpace.install.lock"):
                fd = os.open(Path(root).parent / name, os.O_RDWR | os.O_NOFOLLOW)
                gates.callback(os.close, fd)
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except (OSError, BlockingIOError):
            return []
        results = []
        for ref in refs:
            if stop_event is not None and stop_event.is_set():
                break
            fd = None
            try:
                fd = os.open(state / ("recovery-" + hashlib.sha256(ref.encode()).hexdigest() + ".guard"),
                             os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                key = internal._key(ref)
                def inspect(records):
                    row = records.get(key)
                    if row:
                        circuit._settle(row)
                        if eligible(row):
                            return dict(row)
                row = internal.receipts.update(state, key, inspect)
                if not row:
                    continue
                deadline = time.monotonic() + RECOVERY_BUDGET
                find = internal_runtime.find_delivery(root, deadline=deadline, stop_event=stop_event)
                result = internal.reconcile_delivery(state, row, find, clock)
                if result["state"] == "uncertain":
                    # Count only finished checks. A concurrent verify may have settled it.
                    def checked(records):
                        current = records.get(key)
                        if (not current or current["state"] != "uncertain"
                                or current.get("attempts") != row.get("attempts")
                                or current.get("text_sha256") != row.get("text_sha256")):
                            return False
                        now = clock()
                        _checked(current, now)
                        current.update(recovery_step="delivery_reconcile", recovery_at=now)
                        return current.get("recovery_attention_required", False)
                    if internal.receipts.update(state, key, checked):
                        result = {"reference": ref, "state": "attention_required", "reason": "delivery_unconfirmed"}
                results.append(result)
            except KeyboardInterrupt:
                if stop_event is None or not stop_event.is_set():
                    raise
                break
            except Exception as exc:
                results.append({"reference": ref, "state": "attention_required", "reason": "attested_recovery_failed",
                                "exception_type": type(exc).__name__})
            finally:
                if fd is not None:
                    os.close(fd)
        return results
