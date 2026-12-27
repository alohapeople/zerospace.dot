"""Recovery commands for the existing updater, independent of native CLI dispatch."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import subprocess
from contextlib import nullcontext
import time

from .errors import InstallerError, fail
from .metadata import atomic_write_json, canonical_json, read_metadata, sha256_file
from . import update_recovery as recovery

INCIDENT_REASONS = frozenset({"STATE_UNWRITABLE", "RUN_RECORD_UNREADABLE", "NATIVE_OWNER_UNCERTAIN",
                              "STATE_SPACE_EXHAUSTED", "STATE_PERMISSION_DENIED", "STATE_READ_ONLY",
                              "HOST_PRODUCT_MISMATCH", "UPDATE_IN_PROGRESS", "supervisor_failed",
                              "service_retrying"})
WORKER_SELECTIONS = {'automation': {'automation'}, 'imessage': {'imessage'},
                     'whatsapp': {'whatsapp_bridge', 'whatsapp_node'}}
SERVICE_HISTORY_SIZE = 16


def services(root):
    from . import cli
    test = cli._test_mode()
    return dict(list_running=lambda: cli._list_running_labels(test_mode=test, root=root),
                list_present=lambda timeout: cli._list_jobs_present(root, test_mode=test, timeout=timeout),
                stop_label=lambda label, timeout=20: cli._stop_label(label, test_mode=test, root=root, timeout=timeout),
                start_label=lambda label: cli._start_label(label, test_mode=test, timeout=20))


def _update_id(value):
    return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9-]{1,96}', value) else None


def _attempt(record, legacy_key):
    return _update_id(record.get('attempt', record.get(legacy_key)))


def _previous_attempt(record, attempt, transaction_id):
    summary = {key: record[key] for key in ('release', 'phase', 'result', 'outcome', 'reason', 'obligation')
               if key in record}
    return {**summary, 'attempt': attempt, 'transaction_id': transaction_id}


def _early_preflight_failure(report):
    return (report.get('result') == 'failed' and report.get('code') == 'preflight_failed'
            and report.get('phase') in ('admission', 'prepare', 'preflight', 'stage')
            and report.get('reason') == 'pending_transaction' and not report.get('recovery'))


def _restore_rejection_digest(state, report):
    """Bind B to the separate, terminal rejection known when B closed."""
    attempt = _attempt(report, 'transaction_id')
    transaction = _update_id(report.get('transaction_id'))
    restored = _update_id(state.get('b'))
    if (attempt and transaction and restored and attempt != _attempt(state, 'a')
            and transaction not in (state.get('a'), restored)
            and report.get('result') == 'failed' and not report.get('recovery')
            and (report.get('outcome') == 'rejected' or _early_preflight_failure(report))):
        # A writer can replace a diagnostic under the same IDs. Match its
        # contents, excluding the two fields computed at read time by last_update.
        recorded = {key: value for key, value in report.items() if key not in {'last_log_phase', 'next_action'}}
        return hashlib.sha256(canonical_json([restored, recorded])).hexdigest()


def _abandoned(preparation):
    """The bootstrap exec preserves the original process birth, not its name."""
    from .app_host import boot_id, process_gone
    if not isinstance(preparation, dict):
        return False
    owner = preparation.get('owner')
    return (isinstance(owner, dict) and all(type(owner.get(k)) is int for k in ('pid', 'started_sec', 'started_usec'))
            and owner['pid'] > 0 and owner['started_sec'] > 0 and 0 <= owner['started_usec'] < 1000000
            and isinstance(preparation.get('boot_id'), str)
            and re.fullmatch(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}', preparation['boot_id']) is not None
            and (preparation['boot_id'] != boot_id() or process_gone(owner)))


def _close_preparation(root, state):
    """Under L EX, close only a dead pre-journal worker with an unchanged installation."""
    from .app_host import installed_pair
    from .transaction import current_lock, pending_journals
    path = root/'state/installer/last-update.json'
    if (not path.exists() or pending_journals(root) or state.get('obligation', 'none') != 'none'
            or current_lock(root.parent, mode='EX') is None):
        return
    report = recovery._private(root, path)
    attempt = _update_id(report.get('attempt'))
    if (not attempt or report.get('result') != 'in_progress' or report.get('phase') not in ('delay', 'starting')
            or attempt == _attempt(state, 'a') or report.get('transaction_id') != attempt):
        return
    if not _abandoned(report.get('preparation')):
        fail('NATIVE_OWNER_UNCERTAIN', component='preparation', phase='recovery')
    try:
        admission = recovery._private(root, path.with_name('admission.json'))
    except FileNotFoundError:
        fail('NATIVE_OWNER_UNCERTAIN', component='admission', phase='recovery')
    pair = installed_pair(root)
    if (admission.get('attempt') != attempt or pair['transaction_id'] == attempt
            or sha256_file(root/'config/installed-release.json') != report['preparation'].get('metadata')
            or recovery._private(root, path) != report):
        fail('NATIVE_OWNER_UNCERTAIN', component='preparation', phase='recovery')
    report.update(result='failed', outcome='rejected', reason='preparation_interrupted', code='transaction_failed',
                  component='bootstrap', phase='prepare', next_action=shlex.quote(str(root/'bin/zerospace'))+' doctor update collect --json')
    atomic_write_json(path, report)
    return report


def status(root):
    from .logging import last_update
    from .transaction import pending_journals
    from .update_maintenance import inspect, resume_action

    state = recovery.load(root)
    report = last_update(root)
    journals = pending_journals(root)
    maintenance, stale = inspect(root)
    held = _update_id(maintenance['attempt']) if maintenance else None
    if maintenance and not held:
        fail('NATIVE_OWNER_UNCERTAIN', component='maintenance', phase='status')
    reported, durable = _attempt(report, 'transaction_id'), _attempt(state, 'a')
    # A new admission may update request/waiting in a closed recovery snapshot.
    # These nested IDs do not reassign its transaction, outcome or checks.
    first_setup = state.get('first_setup') is not None and state.get('obligation') == 'finalize'
    # A later rejection must still win, even if a service operation just saved
    # the recovery state again. Only the report witnessed by B is historical.
    restored = (not maintenance and not journals and durable is not None
                and state.get('result') == 'restored' and state.get('phase') == 'closed'
                and state.get('obligation') == 'none' and state.get('restore_rejection_sha256') is not None
                and state['restore_rejection_sha256'] == _restore_rejection_digest(state, report))
    prefer_state = first_setup or restored
    current = (held or (durable if prefer_state else None) or reported
               or (durable if report.get('result') == 'no_history' else None))
    same_state = current is not None and current == durable
    use_report = current == reported or (not maintenance and not prefer_state)
    result = dict(report) if use_report else {}
    if same_state:
        result.update({key: value for key, value in state.items()
                       if key not in {'request', 'waiting', 'retirement', 'restore_rejection_sha256'}
                       and (key != 'result' or value is not None)})
    elif result:
        # Older writers copy recovery diagnostics into last-update even before
        # this attempt has opened a transaction. Keep the report's own error.
        for key in ('desired', 'actual', 'checks', 'warnings', 'retained', 'obligation', 'picker', 'recovery_error'):
            result.pop(key, None)
        if result.get('code') and result.get('result') in ('failed', 'deferred'):
            result['primary_error'] = {key: report[key] for key in ('code', 'component', 'phase') if key in report}
    for key in ('request', 'waiting'):
        item = state.get(key)
        if current and isinstance(item, dict) and item.get('attempt') == current:
            result[key] = item

    if reported and not use_report:
        result['previous_attempt'] = _previous_attempt(report, reported, report.get('transaction_id'))
        if restored:
            result.update(attempt=durable, transaction_id=state['b'])
            previous = result['previous_attempt']
            previous['obligation'] = 'none'
            if _early_preflight_failure(report):
                previous.update(outcome='rejected', reason='preflight_failed')
    elif durable and not same_state:
        result['previous_attempt'] = _previous_attempt(state, durable, state.get('b') or state.get('a'))

    command = shlex.quote(str(root/'bin/zerospace'))+' doctor update'
    names = [p.name for p in journals]
    journal_ids = {name.removeprefix('.ZeroSpace.transaction.').removesuffix('.json') for name in names}
    reported_transaction = _update_id(result.get('transaction_id'))
    durable_transactions = {_update_id(state.get('a')), _update_id(state.get('b'))}
    own_transactions = {_update_id(current), reported_transaction} | (durable_transactions if same_state else set())
    own_journal = bool(journal_ids & own_transactions)
    obligation = state.get('obligation', 'none')
    if not same_state and (journal_ids - own_transactions or obligation != 'none'):
        owner = durable if obligation != 'none' or journal_ids & durable_transactions else None
        recovery_action = resume_action(root) if owner else command+' collect --json'
        result['pending_recovery'] = {'attempt': owner, 'obligation': obligation,
                                      'next_action': command+' status --json' if maintenance and not stale else recovery_action}

    if maintenance:
        result.pop('restart_required', None)
        phase = result.get('phase')
        if 'waiting' in result:
            phase = 'waiting'
        elif not phase or phase in ('closed', 'complete'):
            phase = 'admitted'
        if stale:
            result.update(attempt=held, phase=phase, result='failed', outcome='failed_recoverable',
                          reason='stale_maintenance', next_action=resume_action(root))
        else:
            result.update(attempt=held, phase=phase, result='in_progress', outcome=None,
                          reason='maintenance_pending', next_action=command+' status --json')
    elif (result.get('result') == 'failed' and _early_preflight_failure(report)
          and not own_journal and not (same_state and obligation != 'none')):
        result.update(obligation='none', outcome='rejected', reason='preflight_failed',
                      next_action=command+' collect --json')

    elif (not journals and obligation == 'none' and not same_state and result.get('result') == 'in_progress'
          and _abandoned(result.get('preparation'))):
        result.update(outcome='failed_recoverable', reason='preparation_interrupted', next_action=resume_action(root))
    elif same_state and obligation == 'finalize' and not result.get('pending_dependency'):
        result.update(outcome='failed_recoverable', reason='pending_transaction', next_action=resume_action(root))
    retirement = state.get('retirement', {})
    if retirement.get('phase') in ('retiring', 'reconcile'):
        from .cli import _retirement_report
        result.update(_retirement_report(root, state=state))
        if not maintenance:
            current = retirement['attempt']
            result.update(attempt=current, transaction_id=retirement['transaction_id'], phase=retirement['phase'],
                          outcome='failed_recoverable', reason='retirement_pending', pending_dependency='retirement',
                          next_action=result['retirement']['next_action'])
    result.update(observed_at=time.time(), pending_journals=names, maintenance=maintenance)
    result['service_recovery'] = service_incident(root)
    changed = (state != recovery.load(root) or report != last_update(root)
               or (maintenance, stale) != inspect(root) or journals != pending_journals(root))
    result['snapshot_changed'] = changed
    if changed:
        result.update(outcome=None, reason='snapshot_changed', next_action=command+' status --json')
        for key in ('pending_recovery', 'retirement'):
            if key in result:
                result[key]['next_action'] = result['next_action']
    result['summary'] = {'attempt': current, 'phase': result.get('phase'), 'outcome': result.get('outcome'),
                         'degraded': bool(result.get('warnings') or result['service_recovery'].get('state') == 'blocked'),
                         'pending_dependency': result.get('pending_dependency') or
                            (obligation if obligation != 'none' else 'journal' if journals else None),
                         'next_action': result.get('next_action')}
    return result


def service_incident(root):
    """Keep local evidence available even while the native service cannot start."""
    from .app_host import lifetime_module, missing_run_leases
    from . import cli
    native = lifetime_module()
    result = {}
    try:
        incident = native._private_json(root / "state/native-app/service-incident.json")
        if (incident.get("version") == 1 and incident.get("state") in {"blocked", "recovered"}
                and incident.get("reason") in INCIDENT_REASONS and type(incident.get("count")) is int
                and all(isinstance(incident.get(field), str) and re.fullmatch(r"[0-9T:+.Z-]{20,40}", incident[field])
                        for field in ("first", "last"))):
            result.update({field: incident[field] for field in ("version", "state", "reason", "first", "last", "count")})
    except (OSError, ValueError, TypeError, native.NativeProtocolError):
        pass
    try:
        detail = native._private_json(root / "state/services/status.json").get("first_error")
        if (isinstance(detail, dict) and detail.get("component") in
                {"supervisor", "automation", "imessage", "whatsapp_bridge", "whatsapp_node"}
                and detail.get("operation") in {"persist", "reconcile", "shutdown", "worker"}
                and isinstance(detail.get("type"), str) and re.fullmatch(r"[A-Za-z0-9_]{1,60}", detail["type"])
                and type(detail.get("when")) in {int, float} and (detail.get("errno") is None or type(detail["errno"]) is int)):
            result["first_error"] = {key: detail[key] for key in ("component", "operation", "when", "type", "errno")}
    except (OSError, ValueError, KeyError, native.NativeProtocolError):
        pass
    try:
        import tomllib
        channels = tomllib.loads((root / "config/messaging.toml").read_text())["channels"]
        counts = {}
        for channel in ("imessage", "whatsapp"):
            directory = channels.get(channel, {}).get("runtime_root")
            if not isinstance(directory, str) or not Path(directory).is_absolute():
                continue
            name = "inbound_state.json"
            try:
                rows = native._private_json(Path(directory) / name, limit=64 * 1024 * 1024).get("outage_counts", {})
                counts[channel] = {key: rows[key] for key in ("observed_outage", "outage_time_ambiguous", "outage_admission_unverified")
                                   if type(rows.get(key)) is int and rows[key] >= 0}
            except (OSError, ValueError, native.NativeProtocolError):
                continue
        if counts:
            result["intake_outage_counts"] = counts
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    try:
        space = os.statvfs(root)
        result["available_bytes"] = space.f_bavail * space.f_frsize
    except OSError:
        pass
    try:
        ctl = cli._launchctl(test_mode=cli._test_mode())
        job = subprocess.run([ctl, "print", f"gui/{os.getuid()}/com.alohapeople.zerospace.mail"],
                             capture_output=True, text=True, timeout=3, check=False)
        if job.returncode == 0:
            row = {}
            for name in ("runs", "last exit code"):
                match = re.search(rf"^\s*{name}\s*=\s*(-?[0-9]+)\s*$", job.stdout, re.MULTILINE)
                if match:
                    row[name.replace(" ", "_")] = int(match[1])
            result["launchd"] = row
    except (OSError, subprocess.SubprocessError):
        pass
    leases = missing_run_leases(root)
    if leases:
        if leases["unverified"]:
            lease_action = "Preserve the run records and use Doctor update collect. The earlier boot is not verified."
        elif leases["requires_restart"]:
            lease_action = "Preserve the run records. After an authorized Mac restart, use Doctor update recover."
        else:
            lease_action = "Use Doctor update recover to verify and archive the records from the earlier boot."
        result["run_lease_recovery"] = {**leases, "next_action": lease_action}
    hints = {"STATE_UNWRITABLE": "Check the ZeroSpace state directory and its volume in Doctor.",
             "STATE_SPACE_EXHAUSTED": "Free space or check your storage quota on the ZeroSpace state volume.",
             "STATE_PERMISSION_DENIED": "Check that the ZeroSpace service can write to its state directory.",
             "STATE_READ_ONLY": "Check why the ZeroSpace state volume is mounted read-only.",
             "RUN_RECORD_UNREADABLE": "Collect the local diagnosis before asking for authenticated recovery.",
             "HOST_PRODUCT_MISMATCH": "Verify the installed signature and update or restore the authorized pair.",
             "UPDATE_IN_PROGRESS": "Use Doctor to resume the existing update.",
             "NATIVE_OWNER_UNCERTAIN": "Verify the old execution with authenticated recovery before starting another."}
    if result.get("state") == "blocked":
        result["next_action"] = hints.get(result.get("reason"), "Review the affected services in Doctor.")
    if leases and result.get("reason") in {None, "RUN_RECORD_UNREADABLE", "NATIVE_OWNER_UNCERTAIN"}:
        result["next_action"] = lease_action
    return result


def _external(root, args):
    """An installed Python must never move the tree containing itself."""
    from .app_host import require_external_executor
    paths = (Path(sys.executable).resolve(), Path(sys.argv[0]).resolve())
    if any(path.is_relative_to(root/name) for path in paths for name in ('app', 'bin', 'toolchain')):
        runner = root/'state/installer/recovery/doctor'
        state = recovery.load(root)
        if not runner.is_file() or runner.is_symlink() or not state.get('recovery_runner'):
            fail('NATIVE_RECOVERY_REQUIRED', component='recovery-runtime', phase='entry')
        from .recovery_runtime import verify
        verify(root, state['recovery_runner'])
        os.execv(str(runner), [str(runner), 'update', *args])
    require_external_executor(root)


def _observations(root, expected):
    from .update_checks import observe
    return _with_missing_checks(observe(root, expected), expected)


def _with_missing_checks(checks, expected):
    """A missing heartbeat or catalog probe cannot count as a successful check."""
    required = set()
    for name in ('automation', 'imessage', 'whatsapp', 'gateway', 'keep_awake'):
        if expected.get(name):
            required.update(_components(name))
            if name in WORKER_SELECTIONS:
                required.add('supervisor')
    missing = required - {row['component'] for row in checks}
    return checks + [{'component': name, 'status': 'unknown', 'reason': 'probe_timeout'} for name in sorted(missing)]


def _wait_for_checks(root, expected, components, wait):
    """Keep the full observation and the selected checks from the same probe."""
    deadline = time.monotonic() + wait
    while True:
        actual = _observations(root, expected)
        checks = [row for row in actual if row['component'] in components] if components else actual
        if checks and all(row['status'] == 'pass' for row in checks):
            return actual, checks
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return actual, checks
        time.sleep(min(.25, remaining))


def _availability(root, components=None, *, wait=0):
    from .update_checks import desired
    _, checks = _wait_for_checks(root, desired(root), components, wait)
    return checks


def validate_finalization(state, pair, *, result=None):
    # A same-release no-op has its own attempt but keeps the installed transaction.
    if ((result is not None and pair['release_id'] != result['release_id'])
            or (state.get('final_result') != 'noop' and state.get('a') != pair['transaction_id'])):
        fail('HOST_PRODUCT_MISMATCH', component='finalization', phase='pair')
    setup = state.get('first_setup')
    if setup is not None:
        if (not isinstance(setup, dict) or set(setup) != {'audio_locale', 'providers'}
                or setup['providers'] not in (None, ['codex'])
                or (setup['audio_locale'] is not None and (not isinstance(setup['audio_locale'], str)
                    or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', setup['audio_locale'])))):
            fail('NATIVE_OWNER_UNCERTAIN', component='finalization', phase='setup')
    return setup


def _first_setup_dependency(root, state, project, *, test_mode):
    """First setup has no healthy baseline. Require one usable observation."""
    from .update_checks import compare
    if state.get('first_setup') is None:
        return None
    ready = project.get('status') == 'READY' and project.get('relay', {}).get('status') == 'READY'
    if not ready and not (test_mode and project.get('status') == 'NOT_REQUESTED'):
        return 'relay' if 'relay' in project or project.get('status') == 'READY' else 'project'
    expected = state['desired']
    actual = _with_missing_checks(state.get('actual', []), expected)
    if expected['automation'] and any(row['component'] == 'scheduler' and row['status'] != 'pass'
                                      for row in actual):
        actual, _ = _wait_for_checks(root, expected, {'scheduler'}, wait=20)
    checks, _, warnings = compare(state['baseline'], actual)
    state.update(actual=actual, checks=checks, warnings=warnings)
    return _unavailable_service(actual)


def finalize_state(root, state, project, *, test_mode, picker):
    """Choose one resumable dependency or close the verified installation."""
    from .update_maintenance import resume_action
    dependency = _first_setup_dependency(root, state, project, test_mode=test_mode)
    if dependency:
        state.update(phase='project_pending' if dependency in {'project', 'relay'} else 'services_pending',
                     result='failed', outcome='failed_recoverable', reason='setup_pending',
                     pending_dependency=dependency, next_action=resume_action(root))
        return
    state.pop('pending_dependency', None)
    state.pop('first_setup', None)
    result = state.get('final_result', 'success')
    state.update(phase='closed', obligation='none', result=result, outcome=result,
                 reason='already_usable' if result == 'noop' else 'updated', next_action=None, picker=picker)


def _worker_components(service):
    return WORKER_SELECTIONS[service] | ({'scheduler'} if service == 'automation' else set())


def _components(service):
    if service in WORKER_SELECTIONS:
        return _worker_components(service) | ({'whatsapp_connection'} if service == 'whatsapp' else set())
    if service == 'supervisor':
        return {'supervisor', 'automation', 'scheduler', 'imessage', 'whatsapp_node', 'whatsapp_bridge'}
    if service == 'gateway':
        return {'gateway', 'catalog'}
    return {service} if service else None


def _unavailable_service(checks, *, first_setup=False):
    required = _components('supervisor')
    if first_setup:
        required.remove('scheduler')  # Finalization waits and reports it as a resumable dependency.
    return next((row['component'] for row in checks if row['component'] in required and row['status'] != 'pass'), None)


def services_unavailable(checks, *, first_setup=False):
    return _unavailable_service(checks, first_setup=first_setup) is not None


def _recover_service_pause(root, *, check_only=False):
    """Release only a Doctor-owned selective pause, after obtaining the install lock."""
    from . import service_update
    marker = root / 'state/services/update.json'
    if not os.path.lexists(marker):
        return None
    request = recovery._private(root, marker)
    operation_id = request.get('transaction')
    state = recovery.load(root)
    entry = state.get('service_operations', {}).get(operation_id) if isinstance(operation_id, str) else None
    operation = (entry or {}).get('request', {})
    selection = operation.get('service')
    selected = WORKER_SELECTIONS.get(selection)
    expected = {'transaction': operation_id, 'services': sorted(selected or ())}
    if selection in {None, 'supervisor'}:
        expected['drain_automation'] = True
    if (not entry or operation.get('action') != 'restart' or entry.get('phase') not in {'prepared', 'stopped'}
            or request != expected or (not selected and 'drain_automation' not in expected)
            or operation_id in (state.get('a'), state.get('b')) or state.get('obligation', 'none') != 'none'):
        fail('NATIVE_OWNER_UNCERTAIN', component='services', phase='recover_pause')
    if check_only:
        return operation_id
    entry['phase'] = 'stopped'
    entry['selective'] = bool(selected)
    recovery.save(root, state)
    service_update.release(root, operation_id)
    return operation_id


# setup lives in the installed application, not in the standalone Doctor zipapp.
# Never use setup install/refresh here: those verbs can take over a native profile.
_REGISTERED_GATEWAY = """
import os, subprocess, sys
from contextlib import nullcontext
from pathlib import Path
from zerospace_models import setup
root, profile = map(Path, sys.argv[1:3])
home, runtime = Path.home(), root / 'state/model-gateway'
start = sys.argv[3] == 'start'
with setup.catalog_lock(root, blocking=False) if start else nullcontext():
    if os.path.lexists(runtime / 'paused-for-update.json') or not setup.enabled(root):
        sys.exit(2)
    port = setup.launch_port(runtime)
    if (not setup.profile_compatible(profile)
            or setup.ownership(profile, runtime, home=home, port=port) != 'own'):
        sys.exit(3)
    if start and not setup.codex_installed():
        sys.exit(4)
    if start or sys.argv[3] == 'verify':
        _, _, job = setup._owned_registration(root, home, subprocess.run)
        if not job or not job.pid:
            if not start:
                sys.exit(5)
            setup.prepare(root, home=home, port=port)
"""


def _registered_gateway(root, pair, state, operation):
    from .update_checks import desired
    runtime = root / 'state/model-gateway'
    retired = state.get('retirement')
    if (state.get('obligation', 'none') != 'none' or os.path.lexists(runtime / 'paused-for-update.json')
            or os.path.lexists(root / 'state/services/update.json')
            or (retired and (not isinstance(retired, dict) or retired.get('phase') != 'removed' or not retired.get('product')
                             or retired['product'] == pair['transaction_id']))):
        fail('NATIVE_RECOVERY_REQUIRED', component='gateway', phase='services')
    if operation == 'check' and not desired(root)['gateway']:
        fail('preflight_failed', component='gateway', phase='services', detail='gateway_disabled')
    project = root / 'state/workspace/project.json'
    try:
        workspace = recovery._private(root, project) if os.path.lexists(project) else {}
        profile = workspace.get('codex_home') or str(Path.home() / '.codex')
        picker = recovery._private(root, runtime / 'picker.json')
        launch = recovery._private(root, runtime / 'launch.json')
        migration = runtime / 'migration.json'
        if os.path.lexists(migration) and recovery._private(root, migration).get('stage') not in ('active', 'rolled_back'):
            fail('NATIVE_RECOVERY_REQUIRED', component='gateway', phase='services')
        if (not isinstance(profile, str) or not Path(profile).is_absolute() or picker.get('codex_home') != profile
                or launch.get('activate_profile', True) is not True):
            fail('preflight_failed', component='gateway', phase='services', detail='gateway_profile_unconfirmed')
        result = subprocess.run([str(root/'app/venv/bin/python'), '-B', '-X', 'pycache_prefix=/dev/null', '-I',
                                 '-c', _REGISTERED_GATEWAY, str(root), profile, operation],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        fail('preflight_failed', component='gateway', phase='services', detail='gateway_registration_unconfirmed')
    if result.returncode:
        reason = {2: 'gateway_unavailable', 3: 'gateway_profile_unconfirmed', 4: 'codex_absent'}
        fail('preflight_failed', component='gateway', phase='services', detail=reason.get(result.returncode, 'service_unusable'))


def _save_operations(root, state, operation_id, completed=None):
    """Canonical JSON sorts keys. Persist order independently of caller-chosen IDs."""
    operations = state['service_operations']

    def order(key):
        entry = operations[key]
        # Older receipts have no sequence. Use their last recorded probe when available.
        checks = entry.get('result', {}).get('checks', [])
        return entry.get('sequence', 0), max((row.get('observed_at', 0) for row in checks), default=0)

    # Capture request order before a general start replaces any legacy probes.
    ordered = sorted((key for key in operations if key != operation_id), key=order)
    if completed:
        # A newly confirmed pause can move past starts, never a later restart.
        # Keep restart receipts in request order, including those just confirmed.
        first = next(i for i, key in enumerate(ordered) if key in completed)
        ordered[first:] = sorted(ordered[first:],
                                 key=lambda key: operations[key].get('request', {}).get('action') == 'restart')
        for key, receipt in completed.items():
            operations[key].update(phase='complete', result=receipt)
    ordered.append(operation_id)

    # Protect the most recent window *and* older pending operations. A pending
    # pause must not displace a newer restart receipt or lose its owner.
    for sequence, key in enumerate(ordered, 1):
        if sequence <= len(ordered) - SERVICE_HISTORY_SIZE and operations[key].get('phase') == 'complete':
            del operations[key]
        else:
            operations[key]['sequence'] = sequence
    recovery.save(root, state)


def _reconcile(root, action='start', service=None, operation_id=None, *, wait=0):
    from . import cli
    from .app_host import start_permit, installed_pair, job_role
    from .transaction import Transaction, pending_journals
    if pending_journals(root):
        fail('NATIVE_RECOVERY_REQUIRED', component='journal', phase='services')
    pair = installed_pair(root)
    test = cli._test_mode()
    callbacks = services(root)
    desired = cli._target_labels(root, test_mode=test)
    managed = cli._managed_labels(test_mode=test)
    if service is not None and service not in {'supervisor', 'automation', 'imessage', 'whatsapp', 'gateway', 'keep_awake'}:
        fail('USAGE', component='service', phase='parse')
    from .supervisor import available, HOST_LABEL
    from . import service_update
    selected = WORKER_SELECTIONS.get(service)
    controller = service_update.status(root, allow_stopped=True) if selected and available(root) else {}
    selective = bool(selected and controller.get('selective_updates') and not controller.get('error'))
    if service in {'gateway', 'keep_awake'}:
        managed, desired = [], []
    elif service:
        roles = {'supervisor': {'mail'}, 'automation': {'mail'}, 'imessage': {'imessage'},
                 'whatsapp': {'node', 'whatsapp_bridge'}}[service]
        managed = [label for label in managed if label.endswith(HOST_LABEL)] if available(root) else [label for label in managed if job_role(label) in roles]
        desired = [label for label in desired if label in managed]
    state = recovery.load(root)
    operations = state.setdefault('service_operations', {})
    operation_id = operation_id or cli._transaction_id()
    if not re.fullmatch(r'[A-Za-z0-9-]{1,96}', operation_id):
        fail('USAGE', component='operation-id', phase='parse')
    old = operations.get(operation_id)
    request = {'action': action, 'service': service}
    if old and old['request'] != request:
        fail('RESIDUE_CONFLICT', component='operation-id', phase='services')
    if old and old['phase'] == 'complete' and action == 'restart':
        return old['result']
    registered_gateway = action == 'start' and service == 'gateway'
    if registered_gateway:
        _registered_gateway(root, pair, state, 'check')
    if old is None:
        operations[operation_id] = {'request': request, 'phase': 'prepared', 'selective': selective}
        _save_operations(root, state, operation_id)
    if action == 'restart' and operations[operation_id]['phase'] == 'prepared':
        # Configured children share their controller's native ownership boundary.
        tx = Transaction(root, operation_id, pair['release_id'], operation='product', target_manifest_sha256=pair['manifest_sha256'])
        tx.payload['managed_labels'] = managed
        tx.payload['previous_pair'] = installed_pair(root)
        if service is None:
            tx._gateway_maintenance('preflight')
        if selective:
            service_update.pause_workers(root, operation_id, selected, 45)
        elif service is None or managed:
            # Reuse bounded draining and owned-process checks for the group.
            tx._stop_native(list_present=callbacks['list_present'], stop_label=callbacks['stop_label'])
        _independent(root, tx, service, 'stop')
        operations[operation_id]['phase'] = 'stopped'
        _save_operations(root, state, operation_id)
    if action == 'restart' and (selective or operations[operation_id].get('selective') or
                                service in {None, 'supervisor'}):
        service_update.release(root, operation_id)
    running = set(callbacks['list_running']())
    for label in (set(callbacks['list_present'](20)) & set(managed)) - running:
        callbacks['stop_label'](label)
    pending = [label for label in desired if label not in running]
    tx = Transaction(root, operation_id, pair['release_id'], operation='product', target_manifest_sha256=pair['manifest_sha256'])
    tx.payload['managed_labels'] = managed
    with start_permit(root, pending, reason='resume') if pending else nullcontext():
        tx._ensure_labels(desired, list_running=callbacks['list_running'],
                          stop_label=callbacks['stop_label'], start_label=callbacks['start_label'])
    tx.payload['previous_pair'] = installed_pair(root)
    if registered_gateway:
        _registered_gateway(root, pair, state, 'start')
        wait = wait or 5
    else:
        _independent(root, tx, service, 'start')
    checks = _availability(root, _components(service), wait=wait or (20 if selective and action == 'restart' else 0))
    if registered_gateway:
        if {row['component'] for row in checks} != _components('gateway') or any(row['status'] != 'pass' for row in checks):
            fail('preflight_failed', component='gateway', phase='services', detail='gateway_unavailable')
        _registered_gateway(root, pair, state, 'verify')
    result = {'operation_id': operation_id, 'checks': checks,
              'status': 'ready' if checks and all(c['status'] == 'pass' for c in checks) else 'attention_required'}
    state = recovery.load(root)
    operations = state['service_operations']
    entry = operations[operation_id]
    entry.update(phase='complete' if result['status'] == 'ready' or action != 'restart' else 'stopped', result=result)
    completed = {}
    if action == 'start' and service is None:
        passed = {row['component'] for row in checks if row['status'] == 'pass'}
        for key, pending in operations.items():
            selection = pending.get('request', {}).get('service')
            if pending.get('selective') and pending.get('phase') == 'stopped' and selection in WORKER_SELECTIONS:
                scope = _worker_components(selection)
                if selection == 'whatsapp' and any(row['component'] == 'whatsapp_connection' for row in checks):
                    scope.add('whatsapp_connection')
                if scope <= passed:
                    completed[key] = {'operation_id': key, 'status': 'ready',
                                      'checks': [row for row in checks if row['component'] in scope]}
    _save_operations(root, state, operation_id, completed)
    return result


def _independent(root, transaction, service, operation):
    """Use each independent host's existing manager without affecting others."""
    if service is None:
        errors = []
        for name in ('gateway', 'keep_awake'):
            try:
                _independent(root, transaction, name, operation)
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise errors[0]
        return
    from .update_checks import desired, keep_awake
    wanted = desired(root)
    if service == 'gateway' and wanted['gateway']:
        marker = root/'state/model-gateway/paused-for-update.json'
        if marker.exists():
            transaction.transaction_id = recovery._private(root, marker)['transaction_id']
        if operation == 'stop' or marker.exists():
            transaction._gateway_maintenance('pause' if operation == 'stop' else 'resume')
        elif operation == 'start':
            checks = _availability(root, {'gateway', 'catalog'})
            if len(checks) == 2 and all(row['status'] == 'pass' for row in checks):
                return
            result = subprocess.run([str(root/'app/venv/bin/python'), '-B', '-X', 'pycache_prefix=/dev/null', '-I', '-c',
                'import sys;from pathlib import Path;from zerospace_models.setup import prepare,read;'
                'r=Path(sys.argv[1]);prepare(r,home=Path.home(),port=read(r/"state/model-gateway/launch.json").get("port",19490))',
                str(root)], capture_output=True, timeout=30)
            if result.returncode:
                fail('preflight_failed', component='gateway', phase='resume', detail='service_unusable')
    if service == 'keep_awake' and wanted['keep_awake']:
        keep_awake(root, operation, enabled=True)


def _repair_journal(root):
    from .transaction import Transaction, NATIVE_JOURNAL_FIELDS, pending_journals, _fsync_dir
    from .app_host import installed_pair, retire_start_permit
    from . import service_update
    journals = pending_journals(root)
    if len(journals) != 1:
        fail('NATIVE_RECOVERY_REQUIRED', component='legacy-journal', phase='inventory')
    path = journals[0]
    document = Transaction.read_native_journal(path)
    if set(document) != NATIVE_JOURNAL_FIELDS | {'service_update'}:
        fail('NATIVE_RECOVERY_REQUIRED', component='legacy-journal', phase='schema')
    delta = document['service_update']
    if (not isinstance(delta, dict) or set(delta) != {'services', 'trees'}
            or not isinstance(delta['services'], list) or not set(delta['services']) <= service_update.SERVICES
            or not isinstance(delta['trees'], dict) or not delta['trees'].keys() <= set(service_update.ROOTS)
            or any(not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest) for digest in delta['trees'].values())):
        fail('NATIVE_RECOVERY_REQUIRED', component='legacy-journal', phase='schema')
    # Validate paths and identities without ever presenting this projection to N.
    projected = {k:v for k,v in document.items() if k != 'service_update'}
    projected['completed_steps'] = [s for s in document['completed_steps'] if s not in {
        'INTENT_DELTA_APPLY', 'RESTORE_AFTER_TIMEOUT', 'RESTORE_AFTER_ACTIVATION_FAILURE'}]
    if {'COMMITTED', 'ROLLED_BACK'} <= set(projected['completed_steps']):
        projected['completed_steps'].remove('ROLLED_BACK')
    Transaction.validate_native_journal(root, path, projected)
    pair = installed_pair(root)
    if pair not in (document['previous_pair'], document['target_pair']):
        fail('HOST_PRODUCT_MISMATCH', component='legacy-journal', phase='pair')
    callbacks = services(root)
    recovery._unloaded(root, document['managed_labels'], callbacks['list_present'])
    tx = Transaction(root, document['transaction_id'], document['target_release_id'])
    tx.payload = document
    state = recovery.load(root)
    state.update(v=1, attempt=document['transaction_id'], phase='finalizing', obligation='verify_services',
                 legacy_journal_sha256=sha256_file(path), legacy_pair=pair)
    recovery.save(root, state)
    recovery._archive(tx, root/'state/installer/incidents'/tx.transaction_id)
    retire_start_permit(root, document['operation_id'])
    path.unlink()
    _fsync_dir(root.parent)
    service_update.release(root, tx.transaction_id)
    result = _reconcile(root)
    state = recovery.load(root)
    state.update(obligation='none', phase='closed', result='success' if result['status'] == 'ready' else 'failed_recoverable')
    recovery.save(root, state)
    return result


def collect(root):
    from .app_host import lifetime_module
    try:
        state = status(root)
    except (InstallerError, OSError, ValueError, TypeError, KeyError, AttributeError, lifetime_module().NativeProtocolError):
        # No exception text, corrupted bytes or speculative repair instructions.
        state = {'partial': True, 'reason': 'status_unavailable', 'observed_at': time.time()}
    attempt = state.get('attempt', 'inspection')
    if not isinstance(attempt, str) or not re.fullmatch(r'[A-Za-z0-9-]{1,96}', attempt):
        attempt = 'inspection'
    directory = root/'state/installer/incidents'/('collect-'+attempt)
    from .skills import safe_path
    safe_path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    from .logging import redact
    atomic_write_json(directory/'status.json', redact(state))
    handoffs = list(root.parent.glob('.ZeroSpace.executor.handoff.*'))
    report = {'legacy_handoff_count': len(handoffs), 'classification': 'unclassified',
              'recovery_generations': len(list((root/'state/installer/recovery').glob('generation-*')))}
    if state.get('partial'):
        report.update(partial=True, reason=state['reason'])
    atomic_write_json(directory/'inventory.json', report)
    # Retain only bounded structured lifecycle diagnostics, never raw stderr.
    log = root/'logs/mail.stderr.log'
    safe_path(log.parent)
    if log.is_symlink():
        fail('path_invalid', component='diagnostics', phase='collect')
    events = []
    if log.is_file():
        with log.open('rb') as stream:
            stream.seek(max(0, os.fstat(stream.fileno()).st_size-65536))
            for line in stream.read(65536).splitlines():
                try:
                    item = json.loads(line)
                    identity = item.get('identity') or {}
                    if (item.get('component') == 'supervisor'
                            and item.get('phase') in {'reconcile', 'stopping'}
                            and (item.get('reason') is None or item.get('reason') in INCIDENT_REASONS)
                            and isinstance(item.get('timestamp'), str) and re.fullmatch(r'[0-9T:+.Z-]{20,40}', item['timestamp'])
                            and type(identity.get('pid')) is int):
                        event = {key: item[key] for key in ('timestamp', 'phase', 'reason')} | {'pid': identity['pid']}
                        first = item.get("first_error")
                        if (isinstance(first, dict) and first.get("component") == "supervisor"
                                and first.get("operation") in {"persist", "reconcile", "shutdown"}
                                and type(first.get("when")) in {float, int}
                                and isinstance(first.get("type"), str) and re.fullmatch(r"[A-Za-z0-9_]{1,60}", first["type"])
                                and (first.get("errno") is None or type(first.get("errno")) is int)):
                            event["first_error"] = {key: first.get(key) for key in ("component", "operation", "when", "type", "errno")}
                        events.append(event)
                except (ValueError, TypeError, AttributeError, KeyError):
                    continue
    atomic_write_json(directory/'supervisor-events.json', {'events': events[-128:]})
    return {'status': 'collected', 'directory': str(directory), **report}


def execute(root, action, *, service_action=None, service=None, operation_id=None):
    from .transaction import TransactionLock, pending_journals, recover_pending
    from .update_maintenance import Maintenance
    from .app_host import installed_pair
    from . import cli
    from .update_checks import compare, desired, verify
    if service is not None and service not in {'supervisor', 'automation', 'imessage', 'whatsapp', 'gateway', 'keep_awake'}:
        fail('USAGE', component='service', phase='parse')
    if action == 'status':
        return status(root)
    if action == 'collect':
        return collect(root)
    if action == 'services' and service_action not in {'verify', 'start', 'restart'}:
        fail('USAGE', component='service', phase='parse')
    if action == 'services' and service_action == 'verify':
        pair = installed_pair(root)
        checks = _observations(root, desired(root))
        if service:
            components = _components(service)
            checks = [row for row in checks if row['component'] in components]
        return {'pair': pair, 'phase': recovery.load(root).get('phase'), 'checks': checks}
    if action in {'resume', 'rollback', 'recover'}:
        _external(root, [action, '--json'])
    with Maintenance(root, cli._transaction_id()) as maintenance, TransactionLock(root.parent, timeout=600, on_wait=maintenance.waiting):
        maintenance.acquired()
        if action == 'services':
            return _reconcile(root, service_action, service, operation_id)
        if action in {'resume', 'recover'}:
            interrupted = _close_preparation(root, recovery.load(root))
            if interrupted:
                return {'status': 'attention_required', **interrupted}
        if action == 'recover':
            callbacks = services(root)
            if pending_journals(root) or recovery.load(root).get('obligation') in {'begin_b', 'resume_b'}:
                recover_pending(root, **callbacks, activation_preflight=lambda: None, restored_preflight=lambda: None)
            pause = _recover_service_pause(root, check_only=True)
            if recovery.load(root).get('obligation', 'none') != 'none':
                fail('NATIVE_RECOVERY_REQUIRED', component='transaction', phase='recovery')
            records = cli._recover_native_runs(root, test_mode=cli._test_mode(), explicit=True)
            if pause is not None:
                _recover_service_pause(root)
            result = _reconcile(root, operation_id=operation_id, wait=20)
            return {**result, 'recovered_runs': records, 'released_service_pause': pause,
                    'incident': service_incident(root)}
        if action == 'repair-runs':
            from .abandoned_runs import clean_handoffs
            records = cli._recover_native_runs(root, test_mode=cli._test_mode(), explicit=True)
            return {'status': 'repaired', 'records': records, 'removed_handoffs': clean_handoffs(root)}
        if action == 'repair-journal':
            return _repair_journal(root)
        if action == 'repair-skills':
            metadata = read_metadata(root)
            # Canonical skill content is authenticated by the installed pair.
            installed_pair(root)
            from .skills import repair
            return {'status': repair(root/'app/skills', root, metadata)}
        if action not in {'resume', 'rollback'}:
            fail('USAGE', component='doctor-update', phase='parse')
        callbacks = services(root)
        if pending_journals(root) or recovery.load(root).get('obligation') in {'begin_b', 'resume_b'}:
            recover_pending(root, **callbacks, activation_preflight=lambda: None, restored_preflight=lambda: None)
        if action == 'rollback':
            recovery.restore_retained(root, **callbacks)
        pair = installed_pair(root)
        state = recovery.load(root)
        outstanding = state.get('obligation', 'none') != 'none'
        finalize = state.get('obligation') == 'finalize'
        updating = finalize and state.get('final_result') != 'noop'
        if finalize:
            validate_finalization(state, pair)
            _reconcile(root)
        if outstanding:
            verify(root, state.get('b') if state.get('result') == 'restored' else state.get('a') or pair['transaction_id'])
        if state.get('obligation') == 'verify_services':
            _reconcile(root)
        if state.get('obligation') in {'begin_b', 'resume_b', 'resume_a', 'restore_precommit'}:
            fail('NATIVE_RECOVERY_REQUIRED', component='compensation', phase='recovery')
        if outstanding and not finalize:
            state = recovery.load(root)
            state.update(phase='closed', obligation='none')
            recovery.save(root, state)
            recovery.prune(root)
    if finalize:
        cli._finish_install(root, {'status': 'NOOP', 'release_id': pair['release_id']})
    state = recovery.load(root)
    if state.get('obligation', 'none') != 'none':
        from .update_maintenance import resume_action
        return {'status': 'attention_required', 'pair': pair, 'outcome': 'failed_recoverable',
                'obligation': state['obligation'], 'reason': state.get('reason') or 'pending_transaction',
                'pending_dependency': state.get('pending_dependency'),
                'next_action': state.get('next_action') or resume_action(root)}
    actual = _observations(root, desired(root))
    unusable = services_unavailable(actual)
    command = shlex.quote(str(root/'bin/zerospace'))+' doctor update'
    restored = state.get('result') == 'restored'
    cause = state.get('reason')
    if cause == 'service_unusable':
        cause = state.get('restore_reason')
    restore_reason = 'rollback_completed' if action == 'rollback' or cause == 'rollback_completed' else 'activation_failed'
    if unusable:
        outcome, reason, next_action = 'failed_recoverable', 'service_unusable', command+' services start'
    elif action == 'rollback' or restored:
        outcome = 'success' if action == 'rollback' else 'restored'
        reason, next_action = restore_reason, command+' services verify'
    elif updating:
        outcome, reason, next_action = 'success', 'updated', None
    else:
        outcome, reason, next_action = 'noop', 'already_usable', None
    # Recovery can close B before we read its obligation. Publish the final
    # service observation without losing why B restored the previous product.
    if outstanding or action == 'rollback' or restored:
        with TransactionLock(root.parent, timeout=600):
            if pending_journals(root) or recovery.load(root) != state or installed_pair(root) != pair:
                fail('NATIVE_RECOVERY_REQUIRED', component='transaction', phase='recovery')
            if restored:
                if unusable:
                    state['restore_reason'] = restore_reason
                else:
                    state.pop('restore_reason', None)
                if 'baseline' in state:
                    state['checks'], _, state['warnings'] = compare(state['baseline'], actual)
            state.update(actual=actual, outcome=outcome, reason=reason, next_action=next_action)
            recovery.save(root, state)
    return {'status': 'restored' if action == 'rollback' else 'recovered', 'pair': pair,
            'outcome': outcome, 'reason': reason, 'next_action': next_action,
            'checks': state.get('checks', []), 'actual': actual, 'warnings': state.get('warnings', [])}
