"""Verified macOS Codex attribution for Routing and channel readers."""
from __future__ import annotations

import ctypes
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import os
from pathlib import Path
import platform
import plistlib
import re
import selectors
import stat
import subprocess
import sys
import time

MAX_ANCESTRY = 32
PROC_PIDTBSDINFO = 3
CS_OPS_CDHASH = 5
PROC_PATH_BUFFER = 4096
CDHASH_BYTES = 20
EXPECTED_BUNDLE_ID = "com.openai.codex"
EXPECTED_TEAM_ID = "2DC432GLL2"
DISCOVERY_SECONDS = 30
FINAL_VALIDATION_SECONDS = 30
SYSTEM_COMMAND_SECONDS = 5
SYSTEM_OUTPUT_BYTES = 4 * 1024 * 1024
PROFILE_DATABASE = re.compile(r'(?:state|logs)_[0-9]+\.sqlite')
_verification_cache: ContextVar[dict | None] = ContextVar("code_verification_scope", default=None)


@contextmanager
def verification_scope():
    """Deduplicate signature commands during one verified session opening only."""
    token = _verification_cache.set({})
    try:
        yield
    finally:
        _verification_cache.reset(token)


@dataclass(frozen=True, slots=True)
class ProcessIdentity:
    pid: int
    ppid: int
    uid: int
    started_sec: int
    started_usec: int
    executable: Path


@dataclass(frozen=True, slots=True)
class CodeIdentity:
    cdhash: str
    team_id: str
    file_identity: tuple[int, int, int, int, int]


@dataclass(frozen=True, slots=True)
class ActiveAppContext:
    app: ProcessIdentity
    server: ProcessIdentity
    app_code: CodeIdentity
    server_code: CodeIdentity
    bundle: Path
    bundle_id: str
    codex_home: Path
    home_identity: tuple[int, int]
    version: str


class ActiveAppError(RuntimeError):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class _ProcBSDInfo(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint32) for name in (
        'flags', 'status', 'xstatus', 'pid', 'ppid', 'uid', 'gid',
        'ruid', 'rgid', 'svuid', 'svgid', 'reserved')]
    _fields_ += [('comm', ctypes.c_char * 16), ('name', ctypes.c_char * 32)]
    _fields_ += [(name, ctypes.c_uint32) for name in (
        'nfiles', 'pgid', 'pjobc', 'tdev', 'tpgid')]
    _fields_ += [('nice', ctypes.c_int32),
                ('start_sec', ctypes.c_uint64), ('start_usec', ctypes.c_uint64)]


def _libraries():
    if (ctypes.sizeof(_ProcBSDInfo), _ProcBSDInfo.start_sec.offset,
            _ProcBSDInfo.start_usec.offset) != (136, 120, 128):
        raise ActiveAppError("app_identity_unverified")
    try:
        proc = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
        libc = ctypes.CDLL(None, use_errno=True)
        proc.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        proc.proc_pidinfo.restype = ctypes.c_int
        proc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        proc.proc_pidpath.restype = ctypes.c_int
        libc.csops.argtypes = [ctypes.c_int, ctypes.c_uint, ctypes.c_void_p, ctypes.c_size_t]
        libc.csops.restype = ctypes.c_int
        return proc, libc
    except (OSError, AttributeError) as exc:
        raise ActiveAppError("app_identity_unverified") from exc


def _budget(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ActiveAppError("discovery_timeout")
    return min(SYSTEM_COMMAND_SECONDS, remaining)


def _read_process(pid: int) -> ProcessIdentity:
    proc, _ = _libraries()
    info = _ProcBSDInfo()
    path = ctypes.create_string_buffer(PROC_PATH_BUFFER)
    if proc.proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, ctypes.byref(info), ctypes.sizeof(info)) != ctypes.sizeof(info) or info.pid != pid:
        raise ActiveAppError("app_identity_unverified")
    count = proc.proc_pidpath(pid, path, PROC_PATH_BUFFER)
    if count <= 0 or count >= PROC_PATH_BUFFER or info.start_sec <= 0 or info.start_usec >= 1000000:
        raise ActiveAppError("app_identity_unverified")
    try:
        raw = path.raw[:count]
        raw = raw[:-1] if raw.endswith(b'\0') else raw
        if b'\0' in raw:
            raise ValueError()
        executable = Path(raw.decode('utf-8', 'strict'))
        if not executable.is_absolute():
            raise ValueError()
        executable = executable.resolve(strict=True)
    except (UnicodeError, ValueError, OSError) as exc:
        raise ActiveAppError("app_identity_unverified") from exc
    return ProcessIdentity(pid, info.ppid, info.uid, info.start_sec, info.start_usec, executable)


def _run_system_command(command: list[str], *, deadline: float) -> tuple[bytes, bytes]:
    timeout = _budget(deadline)
    process = None
    selector = selectors.DefaultSelector()
    outputs = [bytearray(), bytearray()]
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, close_fds=True)
        for index, stream in enumerate((process.stdout, process.stderr)):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ, index)
        end = min(deadline, time.monotonic() + timeout)
        while selector.get_map():
            if time.monotonic() >= end:
                raise ActiveAppError("discovery_timeout")
            for key, _ in selector.select(min(.1, max(0, end - time.monotonic()))):
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                else:
                    outputs[key.data].extend(chunk)
                    if sum(map(len, outputs)) > SYSTEM_OUTPUT_BYTES:
                        raise ActiveAppError("app_identity_unverified")
        if process.wait(timeout=max(.001, end - time.monotonic())) != 0:
            raise ActiveAppError("app_identity_unverified")
        return bytes(outputs[0]), bytes(outputs[1])
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ActiveAppError("app_identity_unverified") from exc
    finally:
        selector.close()
        if process is not None:
            try:
                if process.poll() is None:
                    try:
                        process.terminate()
                        process.wait(timeout=2)
                    except (OSError, subprocess.TimeoutExpired):
                        process.kill()
                        process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise ActiveAppError('app_identity_unverified') from exc
            finally:
                for stream in (process.stdout, process.stderr):
                    if stream is not None:
                        try: stream.close()
                        except OSError: pass


def _file_identity(path: Path) -> tuple[int, int, int, int, int]:
    try:
        value = path.stat()
        if not stat.S_ISREG(value.st_mode) or not os.access(path, os.X_OK):
            raise ValueError()
        return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns
    except (OSError, ValueError) as exc:
        raise ActiveAppError("app_identity_unverified") from exc


def _read_code_identity(process: ProcessIdentity, *, deadline: float) -> CodeIdentity:
    _budget(deadline)
    if _read_process(process.pid) != process:
        raise ActiveAppError("runtime_changed")
    _, libc = _libraries()
    live = ctypes.create_string_buffer(CDHASH_BYTES)
    if libc.csops(process.pid, CS_OPS_CDHASH, live, CDHASH_BYTES) != 0:
        raise ActiveAppError("app_identity_unverified")
    before = _file_identity(process.executable)
    cache = _verification_cache.get()
    cache_key = (process.executable, before)
    cached = cache.get(cache_key) if cache is not None else None
    if cached is not None:
        if (live.raw.hex() != cached.cdhash or _read_process(process.pid) != process
                or _file_identity(process.executable) != before):
            raise ActiveAppError("runtime_changed")
        return cached
    _, stderr = _run_system_command(['/usr/bin/codesign', '-d', '--verbose=4', str(process.executable)], deadline=deadline)
    try:
        lines = stderr.decode('utf-8', 'strict').splitlines()
        hashes = [line[7:] for line in lines if line.startswith('CDHash=')]
        teams = [line[15:] for line in lines if line.startswith('TeamIdentifier=')]
        if len(hashes) != 1 or re.fullmatch('[0-9a-fA-F]{40}', hashes[0]) is None or teams != [EXPECTED_TEAM_ID]:
            raise ValueError()
    except (ValueError, UnicodeError) as exc:
        raise ActiveAppError("app_identity_unverified") from exc
    _run_system_command(['/usr/bin/codesign', '--verify', '--strict', str(process.executable)], deadline=deadline)
    if live.raw.hex() != hashes[0].lower() or _file_identity(process.executable) != before or _read_process(process.pid) != process:
        raise ActiveAppError("runtime_changed")
    identity = CodeIdentity(hashes[0].lower(), teams[0], before)
    if cache is not None:
        cache[cache_key] = identity
    return identity


def path_identity(path: Path) -> tuple:
    """Small-file/directory identity; no subprocess and no permission changes."""
    value = path.lstat()
    return (str(path.resolve(strict=True)), value.st_dev, value.st_ino,
            value.st_mode, value.st_uid, value.st_size, value.st_mtime_ns, value.st_ctime_ns)


class SessionIdentity:
    """Trust ends with this inspector; every RPC checks the live identities.

    Full signatures are verified by the opener. This check deliberately does
    not claim to perform another cryptographic bundle verification each RPC.
    """

    def __init__(self, context: ActiveAppContext, inspector: ProcessIdentity):
        self.context = context
        self.inspector = inspector
        self.environment = (os.environ.get("HOME"), os.environ.get("CODEX_HOME"))
        self.paths = (context.bundle / "Contents/Info.plist",
                      context.bundle / "Contents/_CodeSignature/CodeResources")
        self.resources = self._resources()
        if _read_bundle(context.app) != (context.bundle, context.bundle_id):
            raise ActiveAppError("runtime_changed")
        self.check()

    def _resources(self):
        return tuple(path_identity(p) if p.exists() or p.is_symlink() else None for p in self.paths)

    def check(self) -> None:
        context = self.context
        try:
            if self.environment != (os.environ.get("HOME"), os.environ.get("CODEX_HOME")):
                raise ActiveAppError("runtime_changed")
            for process, code in ((context.app, context.app_code),
                                  (context.server, context.server_code),
                                  (self.inspector, context.server_code)):
                if _read_process(process.pid) != process or _file_identity(process.executable) != code.file_identity:
                    raise ActiveAppError("runtime_changed")
                _, libc = _libraries()
                live = ctypes.create_string_buffer(CDHASH_BYTES)
                if libc.csops(process.pid, CS_OPS_CDHASH, live, CDHASH_BYTES) != 0 or live.raw.hex() != code.cdhash:
                    raise ActiveAppError("runtime_changed")
            # Executable paths and the verified plist/signature resource
            # identities are unchanged. Parsing that same plist adds no proof.
            if self._resources() != self.resources:
                raise ActiveAppError("runtime_changed")
            info = context.codex_home.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                    or (info.st_dev, info.st_ino) != context.home_identity):
                raise ActiveAppError("runtime_changed")
        except (OSError, ValueError) as exc:
            raise ActiveAppError("runtime_changed") from exc


def _read_bundle(app: ProcessIdentity) -> tuple[Path, str]:
    executable = app.executable
    if executable.parent.name != 'MacOS' or executable.parent.parent.name != 'Contents' or executable.parent.parent.parent.suffix != '.app':
        raise ActiveAppError("app_identity_unverified")
    try:
        bundle = executable.parent.parent.parent.resolve(strict=True)
        plist = bundle / 'Contents' / 'Info.plist'
        value = plist.stat()
        if not stat.S_ISREG(value.st_mode) or value.st_size > 1024 * 1024:
            raise ValueError()
        with plist.open('rb') as stream:
            info = plistlib.load(stream)
        if not isinstance(info, dict):
            raise ValueError()
        name = info.get('CFBundleExecutable')
        if not isinstance(name, str) or not name or Path(name).name != name or name in ('.', '..') or info.get('CFBundleIdentifier') != EXPECTED_BUNDLE_ID:
            raise ValueError()
        if (bundle / 'Contents' / 'MacOS' / name).resolve(strict=True) != executable:
            raise ValueError()
        return bundle, EXPECTED_BUNDLE_ID
    except (OSError, ValueError, TypeError, plistlib.InvalidFileException) as exc:
        raise ActiveAppError("app_identity_unverified") from exc


def _collect_ancestry(*, deadline: float) -> tuple[ProcessIdentity, ...]:
    chain = []
    seen = set()
    pid = os.getpid()
    while pid > 1:
        _budget(deadline)
        if pid in seen or len(chain) >= MAX_ANCESTRY:
            raise ActiveAppError("app_identity_unverified")
        seen.add(pid)
        process = _read_process(pid)
        chain.append(process)
        pid = process.ppid
    return tuple(chain)


def _find_app_above(server: ProcessIdentity, *, deadline: float) -> tuple[ProcessIdentity, Path, str]:
    """Walk up from an app-server to the process whose bundle is the verified Codex app.

    Processes in between must be same-user, same-team executables of that same
    bundle. An intermediate `codex` executable (a nested app-server) is refused.
    """
    intermediaries = []
    process = server
    for _ in range(MAX_ANCESTRY):
        _budget(deadline)
        if process.ppid <= 1:
            break
        parent = _read_process(process.ppid)
        if parent.uid != os.getuid():
            break
        try:
            bundle, bundle_id = _read_bundle(parent)
        except ActiveAppError:
            if parent.executable.name == 'codex':
                break
            intermediaries.append(parent)
            process = parent
            continue
        for helper in intermediaries:
            helper.executable.relative_to(bundle)
            _read_code_identity(helper, deadline=deadline)
        return parent, bundle, bundle_id
    raise ActiveAppError('app_identity_unverified')


def _select_candidate(chain: tuple[ProcessIdentity, ...], *, deadline: float) -> tuple[ProcessIdentity, ProcessIdentity, Path, str]:
    candidates = []
    for server in chain:
        if server.executable.name != 'codex' or server.uid != os.getuid():
            continue
        try:
            app, bundle, bundle_id = _find_app_above(server, deadline=deadline)
            server.executable.relative_to(bundle)
        except ValueError:
            continue
        except ActiveAppError as exc:
            if exc.reason == 'discovery_timeout':
                raise
            continue
        candidates.append((app, server, bundle, bundle_id))
    if len(candidates) != 1:
        raise ActiveAppError('app_ambiguous' if candidates else 'app_identity_unverified')
    return candidates[0]


def _read_state_home(server: ProcessIdentity, *, deadline: float) -> Path:
    """Identify the profile from databases opened by the signed app-server."""
    try:
        output, _ = _run_system_command(['/usr/sbin/lsof', '-nP', '-a', '-p', str(server.pid), '-Fn0'], deadline=deadline)
        if output and not output.endswith((b'\0', b'\0\n')):
            raise ValueError()
        homes = set()
        for field in output.split(b'\0'):
            if field.startswith(b'\n'):
                field = field[1:]
            if not field.startswith(b'n'):
                continue
            path = Path(field[1:].decode('utf-8', 'strict'))
            # An idle server can close its state database while still writing logs.
            if path.is_absolute() and PROFILE_DATABASE.fullmatch(path.name):
                if not path.is_file():
                    raise ValueError()
                homes.add(path.parent.resolve(strict=True))
        if len(homes) != 1:
            raise ValueError()
        home = homes.pop()
        value = home.stat()
        if not stat.S_ISDIR(value.st_mode) or value.st_uid != os.getuid():
            raise ValueError()
        return home
    except (ActiveAppError, OSError, ValueError, UnicodeError) as exc:
        if isinstance(exc, ActiveAppError) and exc.reason == 'discovery_timeout':
            raise
        raise ActiveAppError('context_unverified') from exc


def resolve_active_app(expected_home: Path) -> ActiveAppContext:
    if sys.platform != 'darwin' or platform.machine() != 'arm64':
        raise ActiveAppError('unsupported_platform')
    deadline = time.monotonic() + DISCOVERY_SECONDS
    candidate = _select_candidate(_collect_ancestry(deadline=deadline), deadline=deadline)
    return _verify_app_candidate(candidate, expected_home, deadline=deadline)


def _verify_app_candidate(candidate: tuple[ProcessIdentity, ProcessIdentity, Path, str], expected_home: Path, *, deadline: float) -> ActiveAppContext:
    app, server, bundle, bundle_id = candidate
    output, _ = _run_system_command(['/bin/ps', '-ww', '-p', str(server.pid), '-o', 'args='], deadline=deadline)
    try:
        if 'app-server' not in output.decode('utf-8', 'strict').split():
            raise ValueError()
    except (ValueError, UnicodeError) as exc:
        raise ActiveAppError('app_identity_unverified') from exc
    app_code = _read_code_identity(app, deadline=deadline)
    server_code = _read_code_identity(server, deadline=deadline)
    home = _read_state_home(server, deadline=deadline)
    if home != expected_home.resolve(strict=True):
        raise ActiveAppError('context_mismatch')
    value = home.stat()
    output, _ = _run_system_command([str(server.executable), '--version'], deadline=deadline)
    try:
        lines = output.decode('utf-8', 'strict').splitlines()
        if len(lines) != 1 or not lines[0].startswith('codex-cli ') or not lines[0][10:].strip():
            raise ValueError()
    except (ValueError, UnicodeError) as exc:
        raise ActiveAppError('app_identity_unverified') from exc
    context = ActiveAppContext(app, server, app_code, server_code, bundle, bundle_id, home, (value.st_dev, value.st_ino), lines[0])
    revalidate_active_app(context, deadline=deadline)
    return context


def revalidate_active_app(context: ActiveAppContext, *, deadline: float) -> None:
    _budget(deadline)
    if _read_process(context.app.pid) != context.app or _read_process(context.server.pid) != context.server:
        raise ActiveAppError('runtime_changed')
    if _read_bundle(context.app) != (context.bundle, context.bundle_id):
        raise ActiveAppError('runtime_changed')
    if _read_code_identity(context.app, deadline=deadline) != context.app_code or _read_code_identity(context.server, deadline=deadline) != context.server_code:
        raise ActiveAppError('runtime_changed')
    home = _read_state_home(context.server, deadline=deadline)
    value = home.stat()
    if home != context.codex_home or (value.st_dev, value.st_ino) != context.home_identity:
        raise ActiveAppError('runtime_changed')


def verify_inspector(pid: int, context: ActiveAppContext, *, expected: ProcessIdentity | None, deadline: float) -> ProcessIdentity:
    process = _read_process(pid)
    if expected is not None and process != expected:
        raise ActiveAppError('runtime_changed')
    if process.uid != os.getuid() or process.ppid != os.getpid() or process.executable != context.server.executable:
        raise ActiveAppError('inspector_identity_unverified')
    if _read_code_identity(process, deadline=deadline) != context.server_code:
        raise ActiveAppError('runtime_changed' if expected else 'inspector_identity_unverified')
    return process


def resolve_channel_app(expected_home: Path, *, deadline: float | None = None) -> ActiveAppContext:
    """Resolve one verified running App for persisted home, without caller ancestry."""
    if sys.platform != 'darwin' or platform.machine() != 'arm64':
        raise ActiveAppError('unsupported_platform')
    deadline = min(deadline, time.monotonic() + DISCOVERY_SECONDS) if deadline is not None else time.monotonic() + DISCOVERY_SECONDS
    output, _ = _run_system_command(['/bin/ps', '-ax', '-o', 'pid=,comm='], deadline=deadline)
    try:
        rows = output.decode('utf-8', 'strict').splitlines()
    except UnicodeError as exc:
        raise ActiveAppError('app_identity_unverified') from exc
    contexts = []
    reason = 'app_unavailable'
    profile_reason = None
    seen = set()
    for row in rows:
        _budget(deadline)
        columns = row.strip().split(None, 1)
        if len(columns) != 2 or not columns[0].isdigit() or Path(columns[1]).name != 'codex':
            continue
        pid = int(columns[0])
        if pid in seen:
            continue
        seen.add(pid)
        try:
            server = _read_process(pid)
            if server.uid != os.getuid():
                continue
            candidate = _select_candidate((server,), deadline=deadline)
            context = _verify_app_candidate(candidate, expected_home, deadline=deadline)
        except ActiveAppError as exc:
            if exc.reason == 'discovery_timeout':
                raise
            # Keep the diagnosis from a verified app-server when a later
            # process in the scan is an unrelated CLI or helper.
            if exc.reason == 'context_unverified' or (exc.reason == 'context_mismatch' and profile_reason is None):
                profile_reason = exc.reason
            else:
                reason = exc.reason
            continue
        contexts.append(context)
    if len(contexts) != 1:
        raise ActiveAppError('app_ambiguous' if contexts else profile_reason or reason)
    revalidate_active_app(contexts[0], deadline=deadline)
    return contexts[0]
