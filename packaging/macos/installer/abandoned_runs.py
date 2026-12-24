"""Explicit recovery of a dead supervisor and its recorded Python controls."""
import hashlib
import json
import os
import plistlib
import re
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from . import app_host
from .errors import InstallerError, fail

ARCHIVE = 'state/native-app/abandoned-runs'
HANDOFF_OWNERS = 'state/installer/handoff-owners'
HANDOFF_NAME = re.compile(r'\.ZeroSpace\.executor\.handoff\.[a-zA-Z0-9_-]{8,36}')
HANDOFF_INPUTS = {'authorized-manifest.json', 'zerospace-bootstrap.sh'}


def _handoff_directory(root, directory):
    if (directory.parent != root.parent or not HANDOFF_NAME.fullmatch(directory.name)
            or any(path.is_symlink() for path in (directory, *directory.parents))):
        return None
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        return None
    return [info.st_dev, info.st_ino]


def record_handoff(root, snapshot):
    """Bind the private bootstrap directory to the process actually executing it."""
    if snapshot is None:
        return
    snapshot = Path(snapshot)
    directory = snapshot.parent
    if (snapshot.name != 'manifest.json' or Path(sys.argv[0]) != directory / 'zerospace_installer.pyz'
            or not app_host._exclusive_transaction_lock_held(root)):
        return
    from .metadata import atomic_write_json
    from .skills import safe_path
    native = app_host.lifetime_module()
    try:
        identity = _handoff_directory(root, directory)
        if identity is None or not HANDOFF_INPUTS <= {path.name for path in directory.iterdir()}:
            return
        installer = native.process_identity(os.getpid())
        bootstrap = native.process_identity(installer['ppid'])
        if not app_host.valid_identity(bootstrap) or bootstrap['executable'] != '/bin/sh':
            return
        owners = [installer, bootstrap]
        if bootstrap['ppid'] > 1:
            parent = native.process_identity(bootstrap['ppid'])
            if parent['executable'] == str(app_host.native_bundle(root) / 'Contents/MacOS/ZeroSpace'):
                owners.append(parent)
        records = root / HANDOFF_OWNERS
        safe_path(records)
        records.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_write_json(records / (directory.name + '.json'), {'v': 1, 'identity': identity, 'owners': owners})
    except (OSError, ValueError, InstallerError, native.NativeProtocolError):
        # An unrecorded owner is a reason to preserve the directory during cleanup.
        return


def _handoff_recovery_pending(root):
    from .transaction import pending_journals
    from .update_recovery import load
    try:
        return (bool(pending_journals(root)) or load(root).get('obligation', 'none') != 'none'
                or any(root.parent.glob('.ZeroSpace.install-output-unconfirmed.*'))
                or os.path.lexists(root / 'config/authorized-update.json'))
    except (OSError, ValueError, InstallerError, app_host.lifetime_module().NativeProtocolError):
        return True


def clean_handoffs(root):
    """Remove only exact, recorded handoffs whose full owner cohort has exited."""
    native = app_host.lifetime_module()
    if not app_host._exclusive_transaction_lock_held(root) or _handoff_recovery_pending(root):
        return []
    removed = []
    for record in sorted((root / HANDOFF_OWNERS).glob('*.json')):
        directory = root.parent / record.stem
        try:
            data = native._private_json(record)
            identity = _handoff_directory(root, directory)
            owners = data.get('owners')
            if (identity is None or data.get('v') != 1 or data.get('identity') != identity
                    or not isinstance(owners, list) or len(owners) not in (2, 3)
                    or not all(app_host.valid_identity(item) and app_host.process_gone(item) for item in owners)
                    or owners[1]['executable'] != '/bin/sh'
                    or owners[0]['ppid'] != owners[1]['pid']
                    or len(owners) == 3 and owners[1]['ppid'] != owners[2]['pid']):
                continue
            files = list(directory.iterdir())
            if any(path.name not in HANDOFF_INPUTS for path in files):
                continue
            for path in files:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                    break
            else:
                if (_handoff_recovery_pending(root) or _handoff_directory(root, directory) != identity
                        or native._private_json(record) != data):
                    continue
                for path in files:
                    path.unlink()
                directory.rmdir()
                record.unlink()
                removed.append(directory.name)
        except (OSError, ValueError, native.NativeProtocolError):
            continue
    return removed


def _refuse():
    fail('NATIVE_OWNER_UNCERTAIN', component='services', phase='abandoned-recovery')


def _resident_worker_gone(root, identity):
    runtime = root / 'state/mail-classification'
    if not app_host._service_status_proves_stopped(runtime, identity):
        return False
    report = app_host.lifetime_module()._private_json(runtime / 'mail-runtime.json')
    resident = report.get('resident') or {}
    pid = resident.get('pid')
    if (report.get('identity') != identity or report.get('status') != 'idle'
            or report.get('mode') != 'resident' or report.get('model_loaded_now') is not True
            or resident.get('state') != 'running' or type(pid) is not int or pid <= 1):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def _unknown_crash(parent, state):
    return parent["phase"] == "unclean" and parent["child_exit"] is None and state.get("error") == "supervisor_failed"


def _stopped_group(records, parent, state, host, child, boot, expected, source, root):
    # After launchd removes the launcher, macOS can reparent the supervisor to PID 1.
    crashed = _unknown_crash(parent, state)
    resident_stop = parent['phase'] == 'unclean' and not crashed
    observed = state.get('identity')
    if (state.get('version') != 1 or state.get('run_id') != parent['run_id']
            or observed not in (child, dict(child, ppid=1))
            or state.get('error') != ('supervisor_failed' if crashed else None)
            or parent['boot_id'] != boot or parent['host_source_sha256'] != source
            or (crashed and boot != app_host.boot_id())
            or parent['child_exit'] != (1 if resident_stop else None) or parent['cleanup_confirmed']
            or (host['executable'], child['executable']) != expected
            or host['pid'] == child['pid']
            or not all(app_host.valid_identity(v) and app_host.process_gone(v) for v in (host, child))):
        _refuse()
    rows = state.get('services')
    if (not isinstance(rows, dict) or not rows or
            not rows.keys() <= {'automation', 'imessage', 'whatsapp_bridge', 'whatsapp_node'}):
        _refuse()
    if resident_stop and rows.get('automation', {}).get('state') != 'unclean':
        _refuse()
    controls = {r['run_id']: r for r in records if r is not parent}
    seen_pids = {host['pid'], child['pid']}
    for name, row in rows.items():
        if not isinstance(row, dict):
            _refuse()
        value = row.get('identity')
        resident_worker = resident_stop and name == 'automation'
        drained = not (crashed or resident_worker)
        if (row.get('state') != ('stopped' if drained else 'unclean')
                or row.get('cleanup_confirmed') is not drained
                or (drained and type(row.get('exit_code')) is not int)
                or row.get('exit_code') != (0 if drained else None)
                or not app_host.valid_identity(value) or value['pid'] in seen_pids
                or value['ppid'] != child['pid'] or not app_host.process_gone(value)
                or (resident_worker and not _resident_worker_gone(root, value))):
            _refuse()
        seen_pids.add(value['pid'])
        if name == 'whatsapp_node':
            if row.get('run_id') is not None or value['executable'] != str((root / 'toolchain/node/bin/node').resolve()):
                _refuse()
            continue
        record = controls.pop(row.get('run_id'), None)
        phase = 'running' if crashed else 'unclean' if resident_worker else 'clean'
        exit_code = None if crashed else 1 if resident_worker else 0
        if (not record or record['role'] != 'channel_control' or record['phase'] != phase
                or record['cleanup_confirmed'] is not drained or record['child_exit'] != exit_code
                or record['boot_id'] != boot or record['host_source_sha256'] != source
                or record['host_identity'] != host or record['child_identity'] != value
                or value['executable'] != expected[1]):
            _refuse()
    if controls:
        _refuse()
    return parent


def _independent_gateway(root, pid, command=None):
    """The only live exemption is the proven owner of the gateway job."""
    from .cli import _launchagent_dir, _launchctl, _test_mode
    from zerospace_models import registration
    label = registration.LABEL
    node = root / "toolchain/node/bin/node"
    server = root / "app/model-gateway/src/server.mjs"
    if command is not None and command != f"{node} {server}":
        return False
    test = _test_mode()
    plist = _launchagent_dir(test) / f"{label}.plist"
    marker = root / "state/model-gateway/bridge.pid"
    try:
        marker_pid = registration.private_file(marker, 64).decode('ascii').strip()
        form, _ = registration.read_agent(root, Path.home(), plist)
        if not form or marker_pid != str(pid):
            return False
        native = app_host.lifetime_module()
        identity = native.process_identity(pid)
        if identity['pid'] != pid or identity['uid'] != os.getuid() or identity['executable'] != str(node.resolve(strict=True)):
            return False
        job = subprocess.run([_launchctl(test_mode=test), 'print', f'gui/{os.getuid()}/{label}'],
                             text=True, capture_output=True, timeout=5, check=False)
        arguments = registration.spec(root, Path.home(), form)['ProgramArguments']
        observed = registration.read_job(job, plist=plist, arguments=arguments)
        return bool(observed and observed.pid == pid and native.same_process(identity))
    except (OSError, KeyError, ValueError, subprocess.SubprocessError, registration.RegistrationError,
            app_host.lifetime_module().NativeProtocolError):
        return False


def _legacy_processes_clear(root):
    """The pre-lease format needs independent process and open-file evidence."""
    import tomllib
    try:
        config = tomllib.loads((root / "config/messaging.toml").read_text())
        whatsapp = config.get("channels", {}).get("whatsapp", {})
        configured = whatsapp.get("runtime_root")
        # A previous daemon can leave these markers even after deactivation.
        runtime = Path(configured) if configured else root / "state/whatsapp"
        if not runtime.is_absolute() or any(path.is_symlink() for path in (runtime, *runtime.parents)):
            return False
        process_table = subprocess.run(["/bin/ps", "-axww", "-o", "pid=,command="],
                                       text=True, capture_output=True, timeout=5, check=True).stdout
        executable = str(root / "toolchain")
        for line in process_table.splitlines():
            pid, _, command = line.strip().partition(" ")
            if (pid.isdigit() and int(pid) != os.getpid()
                    and command.lstrip().startswith((executable + "/", str(root / "app") + "/"))
                    and not _independent_gateway(root, int(pid), command.lstrip())):
                return False
        files = [path for path in (runtime / "runtime.lock", runtime / "auth/auth.lock")
                 if path.exists() or path.is_symlink()]
        if not files:
            return True
        if any(path.is_symlink() or not path.is_file() for path in files):
            return False
        opened = subprocess.run(["/usr/sbin/lsof", "-nP", "-t", "--", *map(str, files)],
                                text=True, capture_output=True, timeout=5)
        return opened.returncode == 1 and not opened.stdout.strip() and not opened.stderr.strip()
    except (OSError, KeyError, ValueError, TypeError, AttributeError, plistlib.InvalidFileException,
            app_host.lifetime_module().NativeProtocolError, subprocess.SubprocessError):
        return False


def _group(records, state, *, root, expected=None, source=None):
    parents = [r for r in records if r['role'] == 'mail']
    if len(parents) != 1 or not 2 <= len(records) <= 5:
        _refuse()
    parent = parents[0]
    host, child = parent['host_identity'], parent['child_identity']
    if child is None or child['ppid'] != host['pid']:
        _refuse()
    # Earlier-boot cohorts are still checked against the same recorded boot,
    # their full ownership graph, current launchd absence and dead identities.
    boot = parent['boot_id']
    expected = expected or (host['executable'], child['executable'])
    source = source or parent['host_source_sha256']
    if parent['phase'] in ('stopping', 'unclean'):
        return _stopped_group(records, parent, state, host, child, boot, expected, source, root)
    for r in records:
        value = r['child_identity']
        if (r['phase'] != 'running' or r['cleanup_confirmed'] or r['child_exit'] is not None
                or r['boot_id'] != boot or r['host_source_sha256'] != source
                or r['host_identity'] != host or not app_host.valid_identity(value)
                or host['uid'] != os.getuid() or value['uid'] != os.getuid()
                or host['executable'] != expected[0] or value['executable'] != expected[1]
                or not app_host.process_gone(host) or not app_host.process_gone(value)
                or (r is not parent and (r['role'] != 'channel_control' or value['ppid'] != child['pid']))):
            _refuse()
    children = {r['run_id']: r for r in records if r is not parent}
    if (state.get('version') != 1 or state.get('run_id') != parent['run_id']
            or state.get('identity') != child or not isinstance(state.get('services'), dict)
            or not state['services'] or not state['services'].keys() <= {'automation', 'imessage', 'whatsapp_bridge'}):
        _refuse()
    seen = []
    for row in state['services'].values():
        if not isinstance(row, dict):
            _refuse()
        r = children.get(row.get('run_id'))
        if (r is None or row.get('identity') != r['child_identity'] or row.get('state') != 'running'
                or row.get('cleanup_confirmed') is not False or row.get('exit_code') is not None):
            _refuse()
        seen.append(r['run_id'])
    if len(seen) != len(set(seen)) or set(seen) != children.keys():
        _refuse()
    return parent


def _saved(root, state):
    native = app_host.lifetime_module()
    run = state['run_id']
    if str(UUID(run)) != run:
        _refuse()
    directory = root / ARCHIVE
    if any(p.is_symlink() for p in (directory, *directory.parents)):
        _refuse()
    certificate = native._private_json(directory / (run + '.json'))
    if (set(certificate) != {'schema_version', 'kind', 'run_id', 'snapshot_sha256', 'records', 'recovered_at'}
            or certificate['schema_version'] != 1 or certificate['kind'] != 'abandoned_owner_recovery'
            or certificate['run_id'] != run or not isinstance(certificate['records'], dict)
            or not 2 <= len(certificate['records']) <= 5
            or certificate['snapshot_sha256'] != hashlib.sha256((directory / (run + '.snapshot')).read_bytes()).hexdigest()):
        _refuse()
    if native._private_json(directory / (run + '.snapshot')) != state:
        _refuse()
    records = []
    for key, digest in certificate['records'].items():
        if str(UUID(key)) != key:
            _refuse()
        path = directory / (key + '.record')
        record = native._private_json(path)
        if record['run_id'] != key or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            _refuse()
        records.append(record)
    _group(records, state, root=root)
    return records, certificate


def _live_group(root, records, state, receipt, jobs, describe_live):
    """Accredit the whole live cohort; this is not a readiness assertion."""
    from . import supervisor
    native = app_host.lifetime_module()
    pid = jobs.get(supervisor.HOST_LABEL, 0)
    if pid <= 0 or any(value > 0 for label,value in jobs.items() if label != supervisor.HOST_LABEL):
        _refuse()
    observed = describe_live(supervisor.HOST_LABEL, pid)
    parent = observed.get('record')
    if (not observed.get('verified') or not observed.get('healthy') or not isinstance(parent,dict)
            or parent not in records or parent['role'] != 'mail'
            or parent['host_identity'] != (observed.get('manager_identity') or observed.get('launcher_identity'))
            or parent['child_identity']['pid'] != observed.get('worker_pid')
            or state.get('version') != 1 or state.get('run_id') != parent['run_id']
            or state.get('identity') != parent['child_identity']):
        _refuse()
    # Existing inspection verifies every published running child, including Node.
    supervisor.jobs(root, observed['worker_pid'], present=True)
    rows = state.get('services')
    if not isinstance(rows,dict) or not rows or not rows.keys() <= {*supervisor.SERVICE_LABELS,'automation'}:
        _refuse()
    expected = app_host._expected_executables(root)
    children = {}
    seen = {parent['host_identity']['pid'], parent['child_identity']['pid']}
    for record in records:
        child = record['child_identity']
        if (record['phase'] != 'running' or record['cleanup_confirmed'] or record['child_exit'] is not None
                or record['boot_id'] != app_host.boot_id() or record['host_source_sha256'] != receipt['host_source_sha256']
                or record['host_identity'] != parent['host_identity']
                or record['host_identity']['executable'] != expected[0]
                or not app_host.valid_identity(child) or child['uid'] != os.getuid()
                or child['executable'] != expected[1] or not native.same_process(child)):
            _refuse()
        if record is parent or record == parent:
            if child['ppid'] != parent['host_identity']['pid']:
                _refuse()
            continue
        if (record['role'] != 'channel_control' or child['ppid'] != observed['worker_pid'] or child['pid'] in seen):
            _refuse()
        seen.add(child['pid'])
        children[record['run_id']] = record
    matched, starting = set(), 0
    for name,row in rows.items():
        if not isinstance(row,dict):
            _refuse()
        if name == 'whatsapp_node':
            continue  # already checked by supervisor.jobs; no Python run record
        if row.get('state') in {'stopped','failed'} and row.get('cleanup_confirmed') is True:
            continue
        if (row.get('state') == 'starting' and row.get('identity') is None and row.get('run_id') is None
                and row.get('cleanup_confirmed') is False and row.get('exit_code') is None):
            starting += 1
            continue
        record = children.get(row.get('run_id'))
        if (record is None or record['run_id'] in matched or row.get('state') != 'running'
                or row.get('identity') != record['child_identity'] or row.get('cleanup_confirmed') is not False
                or row.get('exit_code') is not None):
            _refuse()
        matched.add(record['run_id'])
    # READY publishes a child's identity in the supervisor snapshot. Before that,
    # its live native record must exactly explain a pending Python slot. Extra,
    # duplicate, dead or foreign records never count as pending services.
    if len(children.keys() - matched) != starting:
        _refuse()


def _live_view(state):
    """A live supervisor rewrites its status every few seconds, and only the time moves unless its services do."""
    # Serialized, so that a value changing type, such as 1 to true, still counts as a change.
    return json.dumps({key: None if key == 'updated_at' else value for key, value in state.items()}, sort_keys=True)


def recover(root: Path, *, raw_jobs, bootout, validate_plist, describe_live=None, legacy_clear=_legacy_processes_clear,
            independent_job=lambda label, pid: False):
    """Archive, never relabel, one abandoned supervisor cohort under existing exclusive locks."""
    native = app_host.lifetime_module()
    all_records = [row for row in app_host.service_records(root, None) if row["schema_version"] == 1]
    active = [r for r in all_records if not (r['phase'] == 'clean' and r['cleanup_confirmed'])]
    status = root / 'state/services/status.json'
    if not active and not status.exists():
        return []
    state = native._private_json(status)
    if not isinstance(state.get('run_id'), str) or str(UUID(state['run_id'])) != state['run_id']:
        _refuse()
    directory = root / ARCHIVE
    if not active and not (directory / (state['run_id'] + '.json')).exists():
        return []
    if not app_host._exclusive_transaction_lock_held(root):
        _refuse()
    receipt = app_host._current_pair_receipt(root)
    if receipt is None:
        _refuse()
    snapshot = status.read_bytes()
    jobs = raw_jobs(20.0)
    label = 'com.alohapeople.zerospace.mail'
    if jobs.get(label, 0) > 0:
        describe_live = describe_live or (lambda label,pid: app_host.describe_job(root,label,pid,loaded=True))
        # R234 can be between launchd retries. Only wait for a verified launcher
        # whose active records all name dead processes. Never stop a live one.
        deadline = time.monotonic() + 5
        while (pid := jobs.get(label, 0)) > 0:
            owner = describe_live(label, pid)
            if owner.get('verified'):
                break
            if (not owner.get('launcher_verified') or not active or not all(
                    app_host.process_gone(identity) for row in active
                    for identity in (row['host_identity'], row['child_identity']) if identity)
                    or time.monotonic() >= deadline):
                _refuse()
            time.sleep(.1)
            jobs = raw_jobs(max(.1, deadline-time.monotonic()))
    if jobs.get(label, 0) > 0:
        _live_group(root, active, state, receipt, jobs, describe_live)
        # No mutation on this path. Reject changes instead of making the next
        # recovery step rely on an observation of another cohort.
        if _live_view(native._private_json(status)) != _live_view(state):
            _refuse()
        current = [r for r in app_host.service_records(root,None) if r["schema_version"] == 1
                   and not (r['phase']=='clean' and r['cleanup_confirmed'])]
        if sorted(current,key=lambda r:r['run_id']) != sorted(active,key=lambda r:r['run_id']) or raw_jobs(20.0) != jobs:
            _refuse()
        _live_group(root,current,state,receipt,jobs,describe_live)
        if _live_view(native._private_json(status)) != _live_view(state):
            _refuse()
        return []  # ordinary recovery rechecks activation without another bootstrap
    if app_host._live_mail_workers() != []:
        _refuse()
    status_info = status.lstat()
    status_identity = (status_info.st_ino, status_info.st_mtime_ns, status_info.st_size)
    if any(p.is_symlink() for p in (directory, *directory.parents)):
        _refuse()
    # A parent is removed last. Its durable certificate reconstructs children
    # already removed by an interrupted attempt, with their original bytes.
    parents = [r for r in active if r['role'] == 'mail' and r['phase'] in ('stopping', 'unclean')]
    if len(parents) == 1:
        parent = parents[0]
        recorded = {row.get('run_id') for row in state.get('services', {}).values()}
        active += [r for r in all_records if r['role'] == 'channel_control' and r not in active
                   and (parent['phase'] == 'stopping' or r['run_id'] in recorded)
                   and r['host_identity'] == parent['host_identity']
                   and parent['child_identity'] and r['child_identity']
                   and r['child_identity']['ppid'] == parent['child_identity']['pid']]
    parent = _group(active, state, root=root, expected=app_host._expected_executables(root), source=receipt['host_source_sha256']) if not (directory / (state['run_id'] + '.json')).exists() else None
    saved = {}
    if parent is None:
        records, certificate = _saved(root, state)
        parent = _group(records, state, root=root, expected=app_host._expected_executables(root), source=receipt['host_source_sha256'])
        saved = certificate['records']
        if not {r['run_id'] for r in active} <= {r['run_id'] for r in records}:
            _refuse()
    else:
        records = active
    originals, original_stats = {}, {}
    for r in records:
        key = r['run_id']; path = root / 'state/native-app/runs' / (key + '.json')
        data = path.read_bytes() if path.exists() else (directory / (key + '.record')).read_bytes()
        if json.loads(data) != r or (key in saved and hashlib.sha256(data).hexdigest() != saved[key]):
            _refuse()
        originals[key] = data
        if path.exists():
            info = path.lstat()
            original_stats[key] = (info.st_ino, info.st_mtime_ns, info.st_size)
        archived = directory / (key + '.record')
        if archived.exists():
            native._private_json(archived)
            if archived.read_bytes() != data:
                _refuse()
    locks = [root / 'state/services/.service.lock', root / 'state/mail-classification/.service.lock', root / 'state/mail-classification/cycle.lock']
    with app_host._HeldLocks(locks) as held:
        if held is None or app_host._live_mail_workers() != []:
            _refuse()
        _group(records, state, root=root, expected=app_host._expected_executables(root), source=receipt['host_source_sha256'])
        crashed = _unknown_crash(parent, state)
        if crashed and not legacy_clear(root):
            _refuse()
        if status.read_bytes() != snapshot:
            _refuse()
        jobs = raw_jobs(20.0)
        if any(pid > 0 and not independent_job(job, pid) for job, pid in jobs.items()):
            _refuse()
        if label in jobs:
            validate_plist()
            bootout(label)
            after = raw_jobs(20.0)
            if label in after or any(pid > 0 and not independent_job(job, pid) for job, pid in after.items()):
                _refuse()
        if crashed and not legacy_clear(root):
            _refuse()
        app_host._ensure_private_dir(directory)
        archived_snapshot = directory / (parent['run_id'] + '.snapshot')
        if archived_snapshot.exists():
            native._private_json(archived_snapshot)
            if archived_snapshot.read_bytes() != snapshot:
                _refuse()
        else:
            app_host._atomic_create_private(archived_snapshot, snapshot)
        for key, data in originals.items():
            path = directory / (key + '.record')
            if path.exists():
                native._private_json(path)
                if path.read_bytes() != data:
                    _refuse()
            else:
                app_host._atomic_create_private(path, data)
        certificate = directory / (parent['run_id'] + '.json')
        if not certificate.exists():
            app_host._atomic_create_private(certificate, json.dumps({'schema_version': 1, 'kind': 'abandoned_owner_recovery',
                'run_id': parent['run_id'], 'snapshot_sha256': hashlib.sha256(snapshot).hexdigest(),
                'records': {key: hashlib.sha256(data).hexdigest() for key, data in originals.items()},
                'recovered_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}, sort_keys=True).encode())
        _saved(root, state)
        # Verify the whole active set before removing the first original.
        for key, data in originals.items():
            path = root / 'state/native-app/runs' / (key + '.json')
            if path.exists() and path.read_bytes() != data:
                _refuse()
        results = []
        for r in sorted(records, key=lambda r: r['role'] == 'mail'):
            key = r['run_id']; path = root / 'state/native-app/runs' / (key + '.json')
            if not path.exists():
                continue
            native._private_json(path)
            info = path.lstat()
            if ((info.st_ino, info.st_mtime_ns, info.st_size) != original_stats[key]
                    or path.read_bytes() != originals[key] or status.read_bytes() != snapshot):
                _refuse()
            os.unlink(path)
            app_host._fsync_directory(path.parent)
            results.append({'run_id': key, 'role': r['role'], 'archive': str(certificate),
                            'original_record': str(directory / (key + '.record')), 'kind': 'abandoned_owner_recovery'})
        # Retire the stale live view only after the entire group is durable and
        # absent. Older runtimes then observe no supervisor, without new code.
        info = status.lstat()
        if (info.st_ino, info.st_mtime_ns, info.st_size) != status_identity or status.read_bytes() != snapshot:
            _refuse()
        os.unlink(status)
        app_host._fsync_directory(status.parent)
        if not results:
            results.append({'run_id': parent['run_id'], 'role': 'services_snapshot', 'archive': str(certificate),
                            'original_record': str(archived_snapshot), 'kind': 'abandoned_owner_recovery'})
        return results
