"""Recovery commands for the existing updater, independent of native CLI dispatch."""
from __future__ import annotations
import json
import os
from pathlib import Path
import re
import sys
import subprocess
from contextlib import nullcontext
import time

from .errors import fail
from .metadata import atomic_write_json, read_metadata, sha256_file
from . import update_recovery as recovery


def services(root):
    from . import cli
    test = cli._test_mode()
    return dict(list_running=lambda: cli._list_running_labels(test_mode=test, root=root),
                list_present=lambda timeout: cli._list_jobs_present(root, test_mode=test, timeout=timeout),
                stop_label=lambda label, timeout=20: cli._stop_label(label, test_mode=test, root=root, timeout=timeout),
                start_label=lambda label: cli._start_label(label, test_mode=test, timeout=20))


def status(root):
    from .logging import last_update
    from .transaction import pending_journals
    state = recovery.load(root)
    result = {**last_update(root), **state, 'observed_at': time.time(),
              'pending_journals': [p.name for p in pending_journals(root)]}
    from .update_maintenance import inspect, resume_action
    result['maintenance'], stale = inspect(root)
    if result['maintenance']:
        active = result['maintenance']['attempt']
        if stale:
            result.update(attempt=active, result='failed', outcome='failed_recoverable',
                          reason='stale_maintenance', next_action=resume_action(root))
        else:
            result.update(attempt=active, result='in_progress', outcome=None,
                          phase='waiting' if state.get('waiting', {}).get('attempt') == active else state.get('phase', 'admitted'))
    result['snapshot_changed'] = state != recovery.load(root)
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


def _reconcile(root, action='start', service=None, operation_id=None):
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
    if service is not None and service not in {'supervisor', 'automation', 'imessage', 'whatsapp', 'gateway', 'claude', 'keep_awake'}:
        fail('USAGE', component='service', phase='parse')
    from .supervisor import available, HOST_LABEL
    if service in {'gateway', 'claude', 'keep_awake'}:
        managed, desired = [], []
    elif service:
        roles = {'supervisor': {'mail'}, 'automation': {'mail'}, 'imessage': {'imessage'},
                 'whatsapp': {'node', 'whatsapp_bridge'}}[service]
        managed = [label for label in managed if label.endswith(HOST_LABEL)] if available(root) else [label for label in managed if job_role(label) in roles]
        desired = [label for label in desired if label in managed]
    state = recovery.load(root)
    operations = state.get('service_operations', {})
    operation_id = operation_id or cli._transaction_id()
    if not re.fullmatch(r'[A-Za-z0-9-]{1,96}', operation_id):
        fail('USAGE', component='operation-id', phase='parse')
    old = operations.get(operation_id)
    request = {'action': action, 'service': service}
    if old and old['request'] != request:
        fail('RESIDUE_CONFLICT', component='operation-id', phase='services')
    if old and old['phase'] == 'complete' and action == 'restart':
        return old['result']
    if old is None:
        operations[operation_id] = {'request': request, 'phase': 'prepared'}
        state['service_operations'] = dict(list(operations.items())[-16:])
        recovery.save(root, state)
    if action == 'restart' and operations[operation_id]['phase'] == 'prepared':
        # Configured children share their controller's native ownership boundary.
        tx = Transaction(root, operation_id, pair['release_id'], operation='product', target_manifest_sha256=pair['manifest_sha256'])
        tx.payload['managed_labels'] = managed
        tx.payload['previous_pair'] = installed_pair(root)
        if service is None:
            tx._gateway_maintenance('preflight')
        if service is None or managed:
            # Reuse bounded draining and owned-process checks for the group.
            tx._stop_native(list_present=callbacks['list_present'], stop_label=callbacks['stop_label'], independent=False)
        _independent(root, tx, service, 'stop')
        operations[operation_id]['phase'] = 'stopped'
        state['service_operations'] = operations
        recovery.save(root, state)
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
    _independent(root, tx, service, 'start')
    from .update_checks import desired as configuration, observe
    checks = observe(root, configuration(root))
    if service:
        components = {'supervisor', 'automation', 'scheduler', 'imessage', 'whatsapp_node', 'whatsapp_bridge'} if managed and available(root) else {service}
        checks = [row for row in checks if row['component'] in components or row['component'].startswith(service)]
    result = {'operation_id': operation_id, 'checks': checks,
              'status': 'ready' if all(c['status'] == 'pass' for c in checks) else 'attention_required'}
    state = recovery.load(root)
    operations = state.get('service_operations', operations)
    operations[operation_id].update(phase='complete', result=result)
    state['service_operations'] = operations
    recovery.save(root, state)
    return result


def _independent(root, transaction, service, operation):
    """Use each independent host's existing manager without affecting others."""
    if service is None:
        errors = []
        for name in ('gateway', 'claude', 'keep_awake'):
            try:
                _independent(root, transaction, name, operation)
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise errors[0]
        return
    from .update_checks import desired, keep_awake
    from . import cli, claude_agent
    wanted = desired(root)
    if service in (None, 'gateway') and wanted['gateway']:
        marker = root/'state/model-gateway/paused-for-update.json'
        if marker.exists():
            transaction.transaction_id = recovery._private(root, marker)['transaction_id']
        if operation == 'stop' or marker.exists():
            transaction._gateway_maintenance('pause' if operation == 'stop' else 'resume')
        elif operation == 'start':
            result = subprocess.run([str(root/'app/venv/bin/python'), '-B', '-I', '-c',
                'import sys;from pathlib import Path;from zerospace_models.setup import prepare,read;'
                'r=Path(sys.argv[1]);prepare(r,home=Path.home(),port=read(r/"state/model-gateway/launch.json").get("port",19490))',
                str(root)], capture_output=True, timeout=30)
            if result.returncode:
                fail('preflight_failed', component='gateway', phase='resume', detail='service_unusable')
    if service in (None, 'claude') and wanted['claude']:
        plist, label = claude_agent._configured_agent()
        if operation == 'stop':
            if not claude_agent.pause(root, directory=plist.parent, prefix=label.removesuffix(claude_agent.LABEL)):
                fail('NATIVE_CLEANUP_UNCONFIRMED', component='claude', phase='stop')
        elif (root/'state/claude-host'/claude_agent.PAUSE_MARKER).exists():
            if not claude_agent.resume(root):
                fail('NATIVE_OWNER_UNCERTAIN', component='claude', phase='resume')
        elif claude_agent._launchctl(['print', f'gui/{os.getuid()}/{label}']) == claude_agent.NOT_LOADED:
            if (plist.read_bytes() != claude_agent.render(root, home=Path.home(), prefix=label.removesuffix(claude_agent.LABEL))
                    or claude_agent._owned_processes(root, subprocess.run)):
                fail('NATIVE_OWNER_UNCERTAIN', component='claude', phase='resume')
            if claude_agent._launchctl(['bootstrap', f'gui/{os.getuid()}', str(plist)]):
                fail('preflight_failed', component='claude', phase='resume', detail='service_unusable')
    if service in (None, 'keep_awake') and wanted['keep_awake']:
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
    state = status(root)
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
                            and item.get('reason') in {None, 'supervisor_failed', 'HOST_PRODUCT_MISMATCH', 'NATIVE_OWNER_UNCERTAIN'}
                            and isinstance(item.get('timestamp'), str) and re.fullmatch(r'[0-9T:+.Z-]{20,40}', item['timestamp'])
                            and type(identity.get('pid')) is int):
                        events.append({key: item[key] for key in ('timestamp', 'phase', 'reason')} | {'pid': identity['pid']})
                except (ValueError, TypeError, AttributeError, KeyError):
                    continue
    atomic_write_json(directory/'supervisor-events.json', {'events': events[-128:]})
    return {'status': 'collected', 'directory': str(directory), **report}


def execute(root, action, *, service_action=None, service=None, operation_id=None):
    from .transaction import TransactionLock, pending_journals, recover_pending
    from .update_maintenance import Maintenance
    from .app_host import installed_pair
    from . import cli
    from .update_checks import observe, desired, verify
    if service is not None and service not in {'supervisor', 'automation', 'imessage', 'whatsapp', 'gateway', 'claude', 'keep_awake'}:
        fail('USAGE', component='service', phase='parse')
    if action == 'status':
        return status(root)
    if action == 'collect':
        return collect(root)
    if action == 'services' and service_action == 'verify':
        pair = installed_pair(root)
        checks = observe(root, desired(root))
        if service:
            checks = [row for row in checks if row['component'].startswith(service)]
        return {'pair': pair, 'phase': recovery.load(root).get('phase'), 'checks': checks}
    if action in {'resume', 'rollback'}:
        _external(root, [action, '--json'])
    with Maintenance(root, cli._transaction_id()) as maintenance, TransactionLock(root.parent, timeout=600, on_wait=maintenance.waiting):
        maintenance.acquired()
        if action == 'services':
            return _reconcile(root, service_action, service, operation_id)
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
        verify(root, state.get('b') if state.get('result') == 'restored' else state.get('a') or pair['transaction_id'])
        finalize = state.get('obligation') == 'finalize'
        if finalize:
            _reconcile(root)
        if state.get('obligation') == 'verify_services':
            _reconcile(root)
        if state.get('obligation') in {'begin_b', 'resume_b', 'resume_a', 'restore_precommit'}:
            fail('NATIVE_RECOVERY_REQUIRED', component='compensation', phase='recovery')
        if not finalize:
            state = recovery.load(root)
            state.update(phase='closed', obligation='none')
            recovery.save(root, state)
            recovery.prune(root)
    if finalize:
        cli._finish_install(root, {'status': 'NOOP', 'release_id': pair['release_id']})
    state = recovery.load(root)
    actual = observe(root, desired(root))
    required = {'supervisor', 'automation', 'scheduler', 'imessage', 'whatsapp_node', 'whatsapp_bridge'}
    unusable = next((row['component'] for row in actual if row['component'] in required and row['status'] != 'pass'), None)
    import shlex
    command = shlex.quote(str(root/'bin/zerospace'))+' doctor update'
    outcome = 'failed_recoverable' if unusable else 'success' if action == 'rollback' or finalize else 'restored' if state.get('result') == 'restored' else 'noop'
    reason = 'service_unusable' if unusable else 'rollback_completed' if action == 'rollback' else 'updated' if finalize else 'activation_failed' if outcome == 'restored' else 'already_usable'
    next_action = command+' services start' if unusable else command+' services verify' if action == 'rollback' or outcome == 'restored' else None
    state.update(actual=actual, outcome=outcome, reason=reason, next_action=next_action)
    recovery.save(root, state)
    return {'status': 'restored' if action == 'rollback' else 'recovered', 'pair': pair,
            'outcome': outcome, 'reason': reason, 'next_action': next_action,
            'checks': state.get('checks', []), 'actual': actual, 'warnings': state.get('warnings', [])}
