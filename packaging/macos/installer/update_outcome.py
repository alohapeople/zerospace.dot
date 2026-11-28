"""Closed update outcomes and concrete recovery instructions."""
import shlex
import os
import re
from . import update_recovery as recovery


def describe(root, *, error=None, restoration=None, report=None):
    state = recovery.load(root)
    code = getattr(error, 'code', None)
    detail = getattr(error, 'detail', '')
    phase = getattr(error, 'phase', None)
    outcome, reason, action = 'success', 'updated', None
    launcher = root/'bin/zerospace'
    stable = root/'state/installer/recovery/doctor'
    command = shlex.quote(str(launcher))+' doctor update'
    resume = shlex.quote(str(stable))+' update resume' if stable.exists() else command+' resume'
    request = state.get('request', {})
    admission = root/'state/installer/admission.json'
    if admission.exists():
        candidate = recovery._private(root, admission)
        if candidate.get('attempt') == os.environ.get('ZEROSPACE_UPDATE_ATTEMPT'):
            request = candidate
    pinned_apply = command+' status --json'
    if isinstance(request.get('source'), str) and re.fullmatch(r'[a-f0-9]{64}', request.get('pin', '')):
        pinned_apply = command+' apply --source '+shlex.quote(request['source'])+' --expected-manifest-sha256 '+request['pin']+' --json'
    if error is None:
        if report and report.get('status') == 'NOOP':
            outcome, reason = 'noop', 'already_usable'
    elif restoration == 'restored':
        outcome, reason, action = 'restored', 'verification_failed' if phase == 'health' else 'activation_failed' if phase == 'resume' else 'precommit_failed', command+' services verify'
    elif code in {'UPDATE_LOCK_BUSY', 'MAINTENANCE_PENDING'}:
        outcome, reason, action = 'deferred', 'lock_busy' if code == 'UPDATE_LOCK_BUSY' else 'maintenance_pending', command+' status --json'
    elif code in {'UPDATE_BLOCKED_ACTIVE_TURN', 'UPDATE_BLOCKED_TREE_IN_USE'} or detail == 'active_work':
        outcome, reason, action = 'deferred', 'active_work', pinned_apply
    elif detail == 'disk_space':
        outcome, reason, action = 'deferred', 'disk_space', pinned_apply
    elif detail == 'service_unusable':
        outcome, reason, action = 'failed_recoverable', 'service_unusable', command+' services start'
    elif detail.startswith('skill_conflict'):
        outcome, reason, action = 'rejected', 'skill_conflict', command+' collect'
    elif detail in {'retained_missing', 'retention_volume_unsupported'}:
        outcome, reason, action = 'rejected', detail, command+' collect'
    elif code in {'manifest_invalid', 'asset_missing', 'asset_size_mismatch', 'asset_hash_mismatch', 'RELEASE_TRUST_MISMATCH', 'update_incompatible', 'HOST_UPDATE_REQUIRED'}:
        outcome, reason, action = 'rejected', 'host_digest_mismatch' if code == 'HOST_UPDATE_REQUIRED' else 'candidate_invalid', command+' collect'
    elif detail == 'configuration invalid':
        outcome, reason, action = 'rejected', 'config_invalid', command+' collect'
    else:
        outcome, reason, action = 'failed_recoverable', 'compensation_failed' if restoration == 'restore_failed' else 'pending_transaction', resume
        if code == 'NATIVE_OWNER_UNCERTAIN':
            reason, action = 'owner_uncertain', command+' collect'
        elif code == 'HOST_PRODUCT_MISMATCH':
            reason, action = 'pair_unverified', command+' collect'
    return {'outcome': outcome, 'reason': reason, 'next_action': action,
            'primary_error': state.get('primary') or ({'code': code or 'transaction_failed', 'component': getattr(error, 'component', 'installer'), 'phase': phase} if error else None),
            'recovery_error': state.get('secondary'), 'desired': state.get('desired'), 'actual': state.get('actual'),
            'checks': state.get('checks', []), 'warnings': state.get('warnings', []),
            'retained': state.get('retained'), 'obligation': state.get('obligation', 'none'),
            'picker': state.get('picker')}
