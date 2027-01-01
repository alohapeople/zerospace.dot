"""Closed forms of the independent model gateway's legacy LaunchAgent.

Used by the wheel and the standalone installer; do not import other product
modules here. Paths are for the user's existing LaunchAgent and runtime.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import plistlib
import re
import stat
from xml.parsers.expat import ExpatError


LABEL = 'com.alohapeople.zerospace.model-gateway'
LEGACY_BUNDLE_ID = 'com.alohapeople.zerospace'
BUNDLE = Path('libexec/ModelGateway.app')
EXECUTABLE = BUNDLE / 'Contents/MacOS/Zerospace'
BUNDLE_FILES = ('Contents/Info.plist', 'Contents/MacOS/Zerospace', 'Contents/Resources/AppIcon.icns',
                'Contents/_CodeSignature/CodeResources')
MAX_PLIST = 65536
NATIVE_FORMS = ('native', 'native_old')
FORMS = (*NATIVE_FORMS, 'python', 'python_old', 'python_first')


class RegistrationError(RuntimeError):
    pass


class _UniqueKeys(dict):
    def __setitem__(self, key, value):
        if key in self:
            raise ValueError('duplicate plist key')
        super().__setitem__(key, value)


def agent_path(home):
    return Path(home) / 'Library/LaunchAgents' / (LABEL + '.plist')


def spec(root, home, form):
    if form not in FORMS:
        raise RegistrationError('agent_conflict')
    root = Path(root)
    path = str(root / 'toolchain/node/bin') + ':/usr/bin:/bin:/usr/sbin:/sbin'
    arguments = [str(root / 'app/venv/bin/python'), '-B', '-X', 'pycache_prefix=/dev/null', '-I',
                 '-m', 'zerospace_models.service', '--root', str(root)]
    native = form in NATIVE_FORMS
    if native:
        arguments = [str(root / 'app' / EXECUTABLE)]
    elif form != 'python':
        arguments = arguments[:2] + arguments[4:]
    data = {'Label': LABEL, 'ProgramArguments': arguments,
            'EnvironmentVariables': {} if native else {'HOME': str(home), 'PATH': path},
            'RunAtLoad': True, 'KeepAlive': {'SuccessfulExit': False}, 'ThrottleInterval': 10 if native else 1,
            'WatchPaths': [str(root / 'state/native-app')],
            'StandardOutPath': str(root / 'logs/model-gateway.stdout.log'),
            'StandardErrorPath': str(root / 'logs/model-gateway.stderr.log')}
    if form == 'native':
        # Desktop turns and manual quota readers inherit this job's scheduling.
        # Loopback HTTP cannot convey the caller's priority via XPC.
        data['ProcessType'] = 'Interactive'
    if form in ('python', 'python_old'):
        data['AssociatedBundleIdentifiers'] = [LEGACY_BUNDLE_ID]
    return data


def private_file(path, limit):
    path = Path(path)
    if any(parent.is_symlink() for parent in path.parents):
        raise RegistrationError('agent_conflict')
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        raise
    except OSError:
        raise RegistrationError('agent_conflict') from None
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022 or info.st_size > limit:
            raise RegistrationError('agent_conflict')
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise RegistrationError('agent_conflict')
    return data


def read_agent(root, home, path):
    try:
        contents = private_file(path, MAX_PLIST)
    except FileNotFoundError:
        return None, None
    try:
        normalized = plistlib.dumps(plistlib.loads(contents, dict_type=_UniqueKeys))
    except (OSError, ValueError, TypeError, plistlib.InvalidFileException, OverflowError, ExpatError):
        raise RegistrationError('agent_conflict') from None
    for form in FORMS:
        if normalized == plistlib.dumps(spec(root, home, form)):
            return form, contents
    raise RegistrationError('agent_conflict')


def check_bundle(app, *, require_executable=True):
    """Optional on retained generations. An incomplete current bundle is an error."""
    bundle = Path(app) / BUNDLE
    if not os.path.lexists(bundle):
        if bundle.parent.is_symlink():
            raise RegistrationError('gateway_bundle_invalid')
        return False
    expected = {bundle / name for name in BUNDLE_FILES}
    folders = {p for path in expected for p in path.parents if p == bundle or bundle in p.parents}
    try:
        for path in (*folders, *expected):
            info = path.lstat()
            if info.st_uid != os.getuid() or info.st_mode & 0o022 or not (
                    stat.S_ISDIR(info.st_mode) if path in folders else stat.S_ISREG(info.st_mode)):
                raise ValueError()
        if any(parent.is_symlink() for parent in bundle.parents):
            raise ValueError()
        if set(bundle.rglob('*')) != (folders - {bundle}) | expected:
            raise ValueError()
        if require_executable and not stat.S_IMODE((Path(app) / EXECUTABLE).stat().st_mode) & 0o100:
            raise ValueError()
        info = plistlib.loads(private_file(bundle / 'Contents/Info.plist', MAX_PLIST), dict_type=_UniqueKeys)
        if info != {'CFBundleIdentifier': LABEL, 'CFBundleExecutable': 'Zerospace', 'CFBundleName': 'Zerospace',
                    'CFBundleDisplayName': 'Zerospace', 'CFBundleIconFile': 'AppIcon', 'CFBundlePackageType': 'APPL',
                    'CFBundleVersion': '1', 'CFBundleShortVersionString': '1.0', 'LSBackgroundOnly': True}:
            raise ValueError()
    except (OSError, ValueError, TypeError, plistlib.InvalidFileException, OverflowError, ExpatError, RegistrationError):
        raise RegistrationError('gateway_bundle_invalid') from None
    return True


def preferred_form(root):
    root = Path(root)
    if check_bundle(root / 'app'):
        return 'native'
    # Do not fall back to registering Python after loss of a shipped companion.
    try:
        contents = private_file(root / 'config/installed-release.json', 1024 * 1024)
    except FileNotFoundError:
        return 'python'
    try:
        rows = json.loads(contents)['installed_components']['critical_files']
        if any(row.get('path') == str(Path('app') / EXECUTABLE) for row in rows):
            raise RegistrationError('gateway_bundle_invalid')
    except (AttributeError, KeyError, TypeError, ValueError):
        raise RegistrationError('gateway_bundle_invalid') from None
    return 'python'


def launch_port(runtime, requested=None):
    if requested is None:
        try:
            requested = json.loads(private_file(Path(runtime) / 'launch.json', MAX_PLIST))['port']
        except FileNotFoundError:
            return 19490  # Fresh setup only; never interpret corrupt data as a fallback.
        except (OSError, ValueError, KeyError, TypeError, RegistrationError):
            raise RegistrationError('gateway_port_invalid') from None
    if type(requested) is not int or not 1 <= requested <= 65535:
        raise RegistrationError('gateway_port_invalid')
    return requested


def stage_replacement(root, home, staged, path):
    """Only replace a pre-existing owned registration, with the journal's exact backup.

    First install uses normal setup after commit; absence is not permission to
    enable a job on update. On ordinary native→native updates keep the inode.
    """
    candidate = 'native' if check_bundle(staged / 'app.new') else 'python'
    prior, _ = read_agent(root, home, path)
    if prior is None:
        # A rollback must be able to restore absence even if setup registers the
        # job for the first time after this update's commit.
        return (None, path) if candidate == 'native' else None
    if prior == candidate or (prior not in NATIVE_FORMS and candidate not in NATIVE_FORMS):
        return None
    runtime = root / 'state/model-gateway'
    try:
        private_file(runtime / 'launch.json', MAX_PLIST)
    except FileNotFoundError:
        raise RegistrationError('gateway_port_invalid') from None
    launch_port(runtime)
    target = staged / 'gateway-launchagent.new.plist'
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(plistlib.dumps(spec(root, home, candidate)))
        stream.flush()
        os.fsync(stream.fileno())
    return target, path


def text(output):
    return output.decode('utf-8', errors='strict') if isinstance(output, bytes) else output or ''


@dataclass(frozen=True)
class Job:
    pid: int   # zero means the job is known but not running


def read_job(result, *, plist=None, arguments=None):
    if result.returncode:
        if result.returncode == 113:
            return None
        raise RegistrationError('agent_status_unavailable')
    try:
        output = text(result.stdout)
        if len(output) > MAX_PLIST:
            raise ValueError()
        records = re.findall(r'^\s*pid\s*=\s*([0-9]+)\s*$', output, re.M)
        if len(records) > 1 or (records and int(records[0]) <= 1):
            raise ValueError()
        if arguments is not None:
            paths = re.findall(r'^\s*path = (.+)$', output, re.M)
            programs = re.findall(r'^\s*program = (.+)$', output, re.M)
            args = re.findall(r'^\s*arguments = \{\n([^}]*?)^\s*\}', output, re.M)
            if (paths != [str(plist)] or programs != [arguments[0]] or len(args) != 1
                    or [line.strip('\t') for line in args[0].splitlines()] != list(arguments)):
                raise ValueError()
        return Job(int(records[0]) if records else 0)
    except (TypeError, ValueError):
        raise RegistrationError('agent_conflict') from None


def disabled(result):
    if result.returncode:
        raise RegistrationError('agent_status_unavailable')
    try:
        output = text(result.stdout)
        matches = re.findall(r'^\s*"?' + re.escape(LABEL) + r'"?\s*=>\s*(\w+)\s*$', output, re.M)
        if len(output) > MAX_PLIST or 'disabled services = {' not in output or len(matches) > 1:
            raise ValueError()
        if not matches or matches[0] in ('false', 'enabled'):
            return False
        if matches[0] in ('true', 'disabled'):
            return True
    except (TypeError, ValueError):
        pass
    raise RegistrationError('agent_status_unavailable')
