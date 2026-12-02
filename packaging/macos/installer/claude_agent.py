"""The LaunchAgent of the Claude host service: its own agent, outside the set the native app supervises."""
from __future__ import annotations

import os
import contextlib
import fcntl
import json
from pathlib import Path
import plistlib
import re
import signal
import stat
import subprocess
import tempfile
import time
import tomllib
from uuid import UUID

from .cli import _resource_bytes

LABEL = "com.alohapeople.zerospace.claude-host"
PAUSE_MARKER = "paused-for-update.json"
NOT_LOADED = 113


def _launchctl(args, *, timeout=30) -> int:
    result = subprocess.run(["/bin/launchctl", *args], stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, check=False,
                            env={**os.environ, "LANG": "C", "LC_ALL": "C"})
    if args[0] == "print" and result.returncode:
        if b"Could not find service" in result.stderr:
            return NOT_LOADED
        raise RuntimeError("claude_agent_inspection_failed")
    return result.returncode


def _wait_unloaded(service, launchctl, clock, sleep, timeout):
    deadline = clock() + timeout
    while True:
        args = ["print", service]
        try:
            status = (launchctl(args, timeout=max(.001, deadline - clock())) if launchctl is _launchctl else launchctl(args))
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return False
        if status == NOT_LOADED:
            return True
        if status != 0 or clock() >= deadline:
            return False
        sleep(min(.05, max(0, deadline - clock())))


def render(root: Path, *, home: Path, prefix: str = "") -> bytes:
    template = _resource_bytes(f"launchagents/{LABEL}.plist.in").decode("utf-8")
    rendered = (template.replace("__ROOT__", str(root)).replace("__HOME__", str(home))
                .replace("__CLAUDE_HOST_LABEL__", prefix + LABEL))
    plistlib.loads(rendered.encode("utf-8"))  # must be a valid property list
    return rendered.encode("utf-8")


def install(root: Path, *, directory: Path, home: Path, prefix: str = "", launchctl=_launchctl,
            clock=time.monotonic, sleep=time.sleep, timeout: float = 30.0) -> Path:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    plist = directory / f"{prefix}{LABEL}.plist"
    payload = render(root, home=home, prefix=prefix)
    fd, temporary = tempfile.mkstemp(prefix=".claude-host.", dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, plist)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    launchctl(["bootout", f"gui/{os.getuid()}/{prefix}{LABEL}"])  # an older copy may or may not be loaded
    if not _wait_unloaded(f"gui/{os.getuid()}/{prefix}{LABEL}", launchctl, clock, sleep, timeout):
        raise RuntimeError("claude_agent_unload_unconfirmed")
    if launchctl(["bootstrap", f"gui/{os.getuid()}", str(plist)]) != 0:
        raise RuntimeError("claude_agent_bootstrap_failed")
    return plist


def uninstall(root: Path, *, directory: Path, prefix: str = "", launchctl=_launchctl) -> None:
    launchctl(["bootout", f"gui/{os.getuid()}/{prefix}{LABEL}"])
    (directory / f"{prefix}{LABEL}.plist").unlink(missing_ok=True)


def _configured_agent() -> tuple[Path, str]:
    directory, prefix = Path.home() / "Library/LaunchAgents", ""
    if os.environ.get("ZEROSPACE_INSTALL_TEST_MODE") == "1":
        directory = Path(os.environ.get("ZEROSPACE_TEST_LAUNCH_AGENTS_DIR") or directory)
        prefix = os.environ.get("ZEROSPACE_TEST_LABEL_PREFIX", "")
    label = prefix + LABEL
    return directory / f"{label}.plist", label


def _pause_record(marker: Path) -> dict:
    record = json.loads(marker.read_text(encoding="utf-8"))
    plist, label = _configured_agent()
    if (not isinstance(record, dict) or set(record) != {"schema_version", "plist", "label"}
            or type(record["schema_version"]) is not int or record["schema_version"] != 1
            or record["plist"] != str(plist) or record["label"] != label):
        raise ValueError("invalid_claude_pause_marker")
    return record


def _fsync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_pause_record(marker: Path, record: dict) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".paused-for-update.", dir=marker.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump(record, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, marker)
        _fsync_directory(marker.parent)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _identity(pid):
    from .app_host import lifetime_module
    return lifetime_module().process_identity(pid)


def _signal(pid, signum):
    os.kill(pid, signum)


class _ProcessIdentityUnavailable(RuntimeError):
    pass


def _observe(pid):
    try:
        return _identity(pid)
    except Exception:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return None
        raise _ProcessIdentityUnavailable("claude_process_identity_uncertain") from None


def _ledger_pids(state, sessions):
    result = set()
    for sid in sessions:
        try:
            fd = os.open(state / "events" / (sid + ".jsonl"), os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            continue
        with os.fdopen(fd, "r") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("claude_ledger_unsafe")
            for line in stream:
                if not line.strip(): continue
                record = json.loads(line)
                pid = record.get("claude_pid")
                if record.get("event") == "session_start" and record.get("session_id") == sid and type(pid) is int and pid > 1:
                    result.add(pid)
    return result


def _captured(value, previous):
    old = (previous or {}).get(value["pid"])
    return old is not None and all(value[key] == old[key] for key in ("uid", "executable", "started_sec", "started_usec"))


def _owned_processes(root, runner, previous=None):
    state = root / "state/claude-host"
    try:
        table = tomllib.loads((root / "config/zero.toml").read_text())["claude"]
    except (FileNotFoundError, KeyError):
        return {}
    sessions = {table[role]["session_id"] for role in ("zero", "task_manager") if table.get(role, {}).get("session_id")}
    if not sessions:
        return {}
    if any(str(UUID(sid)) != sid for sid in sessions) or not Path(table["binary"]).is_absolute():
        raise ValueError("claude_process_identity_uncertain")
    binary = str(Path(table["binary"]).resolve(strict=True))
    recorded = _ledger_pids(state, sessions)
    host = json.loads((state / "host.json").read_text())
    python = str(Path(host["python"]).resolve(strict=True))
    result = runner(["/bin/ps", "-ww", "-axo", "pid=,uid=,command="], stdin=subprocess.DEVNULL,
                    capture_output=True, text=True, timeout=10, check=False)
    if result.returncode != 0:
        raise RuntimeError("claude_process_inventory_unavailable")
    rows, observed_row = {}, False
    for line in result.stdout.splitlines():
        match = re.match(r"^\s*(\d+)\s+(\d+)\s+(.+)$", line)
        if match:
            observed_row = True
            if int(match[2]) == os.getuid(): rows[int(match[1])] = match[3]
    if not observed_row:
        raise RuntimeError("claude_process_inventory_unavailable")
    bound = " --mcp-config " + str(state / "mcp.json") + " --disallowedTools "
    owned, claudes, other_sessions, wrappers = {}, set(), set(), {}
    for pid, command in rows.items():
        ids = re.findall(r"(?:^|\s)--(?:resume|session-id)\s+(\S+)(?=\s|$)", command)
        if len(ids) != 1 or bound not in command:
            continue
        value = _observe(pid)
        if value is None: continue
        if value["uid"] != os.getuid(): raise RuntimeError("claude_process_identity_uncertain")
        if value["executable"] in {"/usr/bin/screen", "/usr/bin/login"}:
            # Terminal wrappers are not Claude binaries and are never signalled here.
            continue
        if value["executable"] == "/usr/bin/script":
            if ids[0] in sessions: wrappers[pid] = (value, ids[0])
            continue
        executable = Path(value["executable"])
        historical = (pid in recorded and executable.parent == Path(binary).parent and executable.parent.name == "versions"
                      and re.fullmatch(r"\d+\.\d+\.\d+", executable.name)
                      and re.fullmatch(r"\d+\.\d+\.\d+", Path(binary).name))
        if ids[0] not in sessions:
            other_sessions.add(pid)
            continue
        if str(executable) != binary and not historical:
            raise RuntimeError("claude_process_identity_uncertain")
        owned[pid] = value
        claudes.add(pid)
    for pid, (value, sid) in wrappers.items():
        role = next(role for role in ("zero", "task_manager") if table.get(role, {}).get("session_id") == sid)
        screen = host.get("screens", {}).get(role)
        canonical = (isinstance(screen, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", screen)
                     and ("/usr/bin/script -q -a " + str(state / "logs" / (screen + ".log")) + " ") in rows[pid])
        if not (any(owned[child]["ppid"] == pid for child in claudes) or _captured(value, previous) or canonical):
            raise RuntimeError("claude_process_identity_uncertain")
        owned[pid] = value
    for pid, command in rows.items():
        if not command.endswith(" -m zerospace_claude.mcp_codex_app --root " + str(root)):
            continue
        value = _observe(pid)
        if value and value["ppid"] in claudes:
            if value["uid"] != os.getuid() or value["executable"] != python:
                raise RuntimeError("claude_process_identity_uncertain")
            owned[pid] = value
        elif value and value["ppid"] not in other_sessions:
            if value["uid"] != os.getuid() or value["executable"] != python or not _captured(value, previous):
                raise RuntimeError("claude_process_identity_uncertain")
            owned[pid] = value
    return owned


def _still_owned(value):
    current = _observe(value["pid"])
    if current is None or any(current[key] != value[key] for key in ("started_sec", "started_usec")):
        return False  # the original process exited; a reused PID is never signalled
    if any(current[key] != value[key] for key in ("uid", "executable")):
        raise RuntimeError("claude_process_identity_uncertain")
    return True


def _stop_owned(owned, clock, sleep, timeout):
    # Check the whole captured tree before the first signal, then each target again.
    for value in owned.values():
        _still_owned(value)
    for signum, wait in ((signal.SIGTERM, min(timeout, 5)), (signal.SIGKILL, min(timeout, 2))):
        for value in owned.values():
            try:
                confirmed = _still_owned(value)
            except _ProcessIdentityUnavailable:
                # A child can exit and take down its terminal wrapper during
                # this pass. Verify it again before signalling or confirming exit.
                continue
            if confirmed:
                try:
                    _signal(value["pid"], signum)
                except ProcessLookupError:
                    pass
        deadline = clock() + wait
        while True:
            try:
                pending = any(_still_owned(value) for value in owned.values())
            except RuntimeError:
                pending = True  # exit/reaping can temporarily hide identity; do not signal on that evidence
            if not pending:
                return True
            if clock() >= deadline:
                break
            sleep(min(.05, max(0, deadline - clock())))
    return False


@contextlib.contextmanager
def _recovery_lock(root, *, bounded=False):
    fd = os.open(root / "state/claude-host/recovery.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("claude_recovery_lock_unsafe")
        fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if bounded else 0))
        yield
    finally:
        os.close(fd)


def _bounded_commands(launchctl, runner):
    def run(args, **kwargs):
        kwargs["timeout"] = min(20, kwargs.get("timeout", 20))
        return runner(args, **kwargs)
    def control(args):
        return launchctl(args, timeout=20) if launchctl is _launchctl else launchctl(args)
    return control, run


def pause(root: Path, *, directory: Path, prefix: str = "", launchctl=_launchctl, runner=subprocess.run,
          idle=None, clock=time.monotonic, sleep=time.sleep, timeout: float = 20.0) -> bool:
    if not (root / "state/claude-host").is_dir(): return False
    launchctl, runner = _bounded_commands(launchctl, runner)
    try:
        with _recovery_lock(root, bounded=True):
            return _pause(root, directory=directory, prefix=prefix, launchctl=launchctl, runner=runner,
                          idle=idle, clock=clock, sleep=sleep, timeout=timeout)
    except BlockingIOError as exc:
        raise RuntimeError("claude_recovery_busy") from exc
    except (OSError, ValueError):
        return False


def _pause(root: Path, *, directory, prefix, launchctl, runner, idle, clock, sleep, timeout):
    plist = directory / f"{prefix}{LABEL}.plist"
    state_dir = root / "state/claude-host"
    if not plist.is_file() or not state_dir.is_dir():
        return False
    if (plist, prefix + LABEL) != _configured_agent():
        return False
    marker = state_dir / PAUSE_MARKER
    if marker.exists():
        try:
            _pause_record(marker)
        except Exception:
            return False
    else:
        if launchctl(["print", f"gui/{os.getuid()}/{prefix}{LABEL}"]) != 0:
            return False
        _write_pause_record(marker, {"schema_version": 1, "plist": str(plist), "label": prefix + LABEL})
    inventory_failed = False
    try:
        owned = _owned_processes(root, runner)
    except Exception:
        inventory_failed = True
    launchctl(["bootout", f"gui/{os.getuid()}/{prefix}{LABEL}"])
    if inventory_failed or not _wait_unloaded(f"gui/{os.getuid()}/{prefix}{LABEL}", launchctl, clock, sleep, timeout):
        return False
    try:
        owned.update(_owned_processes(root, runner, owned))
    except Exception:
        return False
    try:
        screens = json.loads((state_dir / "host.json").read_text(encoding="utf-8")).get("screens")
    except (OSError, ValueError, AttributeError):
        screens = None
    if isinstance(screens, dict):
        for role in ("zero", "task_manager"):
            name = screens.get(role)
            if not isinstance(name, str) or not name:
                continue
            try:
                runner(["/usr/bin/screen", "-S", name, "-X", "quit"], stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=10, check=False)
            except Exception:
                pass
    try:
        owned.update(_owned_processes(root, runner, owned))
        if not _stop_owned(owned, clock, sleep, timeout):
            return False
        if _owned_processes(root, runner, owned):
            return False
    except Exception:
        return False

    def tree_idle():
        for name in ("app", "bin", "toolchain"):
            path = root / name
            if path.exists():
                try:
                    result = runner(["/usr/sbin/lsof", "-n", "-P", "-t", "-a", "-u", str(os.getuid()), "+D", str(path)],
                                    stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=False)
                    if result.stdout.strip():
                        return False
                except Exception:
                    return False
        return True

    idle = idle or tree_idle
    deadline = clock() + timeout
    while not idle() and clock() < deadline:
        sleep(min(1, max(0, deadline - clock())))
    return True


def resume(root: Path, *, launchctl=_launchctl, runner=subprocess.run) -> bool:
    if not (root / "state/claude-host" / PAUSE_MARKER).exists(): return False
    launchctl, runner = _bounded_commands(launchctl, runner)
    try:
        with _recovery_lock(root, bounded=True):
            return _resume(root, launchctl=launchctl, runner=runner)
    except (OSError, ValueError):
        return False


def _resume(root: Path, *, launchctl, runner):
    marker = root / "state/claude-host" / PAUSE_MARKER
    try:
        record = _pause_record(marker)
        plist = Path(record["plist"])
        if not plist.is_file():
            return False
        service = f"gui/{os.getuid()}/{record['label']}"
        if launchctl(["print", service]) != 0:
            if _owned_processes(root, runner):
                return False
            if launchctl(["bootstrap", f"gui/{os.getuid()}", str(plist)]) != 0:
                return False
            if launchctl(["print", service]) != 0:
                return False
        marker.unlink()
        try:
            _fsync_directory(marker.parent)
        except Exception:
            _write_pause_record(marker, record)
            raise
        return True
    except Exception:
        return False
