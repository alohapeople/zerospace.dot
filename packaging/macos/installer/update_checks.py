"""Bounded, read-only service observations and persisted update comparisons."""
from __future__ import annotations

import json
import os
import re
import time
import tomllib
import urllib.request

from .errors import fail
from . import update_recovery as recovery

SCHEDULER_STALE_SECONDS = 150  # the scheduler publishes its heartbeat every 60 s


def _json(path):
    from .app_host import lifetime_module
    try:
        return lifetime_module()._private_json(path)
    except FileNotFoundError:
        return {}


def desired(root):
    from .preflight import channel_state
    from .cli import _keep_awake_path, _test_mode
    imessage, whatsapp = channel_state(root)
    try:
        gateway = tomllib.loads((root/'config/model-gateway.toml').read_text()).get('enabled', True) is True
    except FileNotFoundError:
        gateway = (root/'state/model-gateway/launch.json').exists()
    except ValueError:
        fail('preflight_failed', component='model-gateway', phase='preflight', detail='configuration invalid')
    # Match the existing installer fixture contract; real installations always
    # run Automation, including when every optional channel is disabled.
    automation = imessage or whatsapp or not (
        _test_mode() and os.environ.get('ZEROSPACE_TEST_NO_AUTOMATION_SERVICE') == '1')
    return {'automation': automation, 'imessage': imessage, 'whatsapp': whatsapp,
            'gateway': gateway,
            'keep_awake': _keep_awake_path(test_mode=_test_mode()).exists()}


def observe(root, wanted, *, clock=time.time):
    """No native CLI launches while the updater owns the exclusive lock."""
    from .app_host import lifetime_module
    from . import mail_model, supervisor
    from .cli import _channel_jobs, _test_mode, _launchagent_dir
    from .preflight import _keep_awake_check
    native = lifetime_module()
    now = clock()
    rows = []

    def row(component, passed, reason, identity=None, enabled=True, advisory=False):
        rows.append({'component': component, 'status': 'pass' if passed else 'fail' if passed is False else 'unknown',
                     'reason': None if passed else reason, 'observed_at': now,
                     'identity': identity, 'enabled': enabled, 'advisory': advisory})

    try:
        state = _json(root/'state/services/status.json')
        current = bool(state and native.same_process(state['identity']))
        children = state.get('services', {}) if current else {}
        controller_enabled = wanted['automation'] or wanted['imessage'] or wanted['whatsapp']
        row('supervisor', current and not state.get('error') if controller_enabled else not current,
            'supervisor_not_ready' if controller_enabled else 'disabled_service_running', state.get('identity'), controller_enabled)
        for name in ('automation', 'imessage', 'whatsapp_node', 'whatsapp_bridge'):
            enabled = wanted['whatsapp'] if name.startswith('whatsapp_') else wanted[name]
            child = children.get(name, {})
            live = bool(child.get('identity') and native.same_process(child['identity']))
            row(name, (live and child.get('state') == 'running') if enabled else not live,
                'child_not_ready' if enabled else 'disabled_service_running', child.get('identity'), enabled)
        heartbeat = _json(root/'state/mail-classification/service-status.json')
        scheduler_live = bool(heartbeat and heartbeat.get('identity') and native.same_process(heartbeat['identity'])
                              and heartbeat.get('status') != 'stopped')
        # The standalone installer also observes older schedulers without a separate progress time.
        beat = heartbeat.get('heartbeat_at')
        success = heartbeat.get('last_success_at', beat if heartbeat.get('status') == 'running' else None)
        owner = heartbeat.get('identity') or {}
        started = owner.get('started_sec', 0) + owner.get('started_usec', 0) / 1_000_000
        scheduler_ready = bool(scheduler_live and heartbeat.get('identity') == children.get('automation', {}).get('identity')
                               and heartbeat.get('status') in ('running', 'error')
                               and type(beat) in (float, int) and type(success) in (float, int)
                               and started <= success <= beat <= now
                               and now-success < SCHEDULER_STALE_SECONDS)
        row('scheduler', scheduler_ready if wanted['automation'] else not scheduler_live,
            'scheduler_stale' if wanted['automation'] else 'disabled_service_running', heartbeat.get('identity'), wanted['automation'])
    except (OSError, ValueError, KeyError, TypeError, native.NativeProtocolError):
        row('supervisor', None, 'probe_timeout')
    classifier = mail_model.observe_runtime(root)
    if classifier is not None:
        row('mail_classifier_runtime', *classifier)
    if wanted['whatsapp']:
        try:
            from .channel_admin import _status
            result = _status(root, test_mode=_test_mode(), running_labels=lambda: [],
                             running_jobs=lambda timeout: _channel_jobs(root, test_mode=_test_mode(), timeout=min(timeout, 5)),
                             process_timeout=5)
            row('whatsapp_connection', result.get('runtime_connected') is True, 'whatsapp_disconnected')
        except Exception:
            row('whatsapp_connection', None, 'probe_timeout')
    if wanted['gateway']:
        try:
            from zerospace_models import registration
            from .abandoned_runs import _independent_gateway
            runtime = root/'state/model-gateway'
            port = registration.launch_port(runtime)
            if registration.preferred_form(root) == 'native':
                pid = int(registration.private_file(runtime/'bridge.pid', 64).decode('ascii').strip())
                if not _independent_gateway(root, pid):
                    raise ValueError('gateway_identity_unavailable')
            token = (runtime/'token').read_text().strip()
            def get(path):
                request = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                    headers={'Authorization': 'Bearer '+token, 'X-ZeroSpace-Probe': 'updater'})
                with urllib.request.urlopen(request, timeout=2) as response:
                    return json.load(response)
            health = get('/health')
            version = json.loads((root/'app/model-gateway/package.json').read_text())['version']
            row('gateway', health.get('status') == 'ok' and health.get('version') == version,
                'gateway_version_mismatch' if health.get('version') != version else 'gateway_unhealthy')
            models = get('/v1/models')
            row('catalog', bool(models.get('data')) and models.get('object') == 'list', 'catalog_unpublished')
        except Exception:
            row('gateway', None, 'gateway_unhealthy')
    if wanted['keep_awake']:
        check = _keep_awake_check(_launchagent_dir(_test_mode()), _test_mode())
        row('keep_awake', check['status'] == 'pass', 'keep_awake_unavailable')
    return rows


def capture(root, transaction_id, *, observer=observe, first_setup=None, noop=False):
    from .transaction import current_lock
    if current_lock(root.parent, mode='EX') is None:
        fail('NATIVE_OWNER_UNCERTAIN', component='baseline', phase='lock')
    state = recovery.load(root)
    if state.get('a') == transaction_id and 'baseline' in state:
        return state
    wanted = desired(root)
    for key in ('outcome', 'reason', 'next_action', 'picker', 'first_setup', 'pending_dependency',
                'checks', 'warnings', 'actual'):
        state.pop(key, None)
    state.update(v=1, attempt=os.environ.get('ZEROSPACE_UPDATE_ATTEMPT', transaction_id), a=transaction_id,
                 b=None, phase='finalizing' if noop else 'prepared', obligation='finalize' if noop else 'resume_a',
                 desired=wanted, baseline=[] if first_setup is not None else observer(root, wanted),
                 primary=None, secondary=None, result=None, final_result="noop" if noop else "success")
    if first_setup is not None:
        state['first_setup'] = first_setup
    recovery.save(root, state)
    return state


def compare(before, after):
    previous = {r['component']: r for r in before}
    current = {r['component']: r for r in after}
    checks, regressions, warnings = [], [], []
    for component in sorted(previous.keys() | current.keys()):
        pre = previous.get(component, {'status': 'unknown'})
        post = current.get(component, {'status': 'unknown', 'reason': 'probe_timeout'})
        advisory = pre.get('advisory') or post.get('advisory')
        regression = not advisory and pre['status'] == 'pass' and post['status'] != 'pass'
        checks.append({'component': component, 'before': pre, 'after': post,
                       'comparison': 'regression' if regression else 'pass' if post['status'] == 'pass' else 'warning' if advisory else 'unclassified' if pre['status'] == 'unknown' else 'preexisting'})
        if regression:
            regressions.append(component)
        elif post['status'] != 'pass':
            warnings.append({'component': component, 'reason': post.get('reason'), 'baseline': pre['status']})
    return checks, regressions, warnings


def verify(root, transaction_id, *, observer=observe, clock=time.monotonic, sleep=time.sleep, timeout=90):
    state = recovery.load(root)
    if transaction_id not in {state.get('a'), state.get('b')} or 'baseline' not in state:
        return
    deadline = clock()+timeout
    while True:
        after = observer(root, state['desired'])
        checks, regressions, warnings = compare(state['baseline'], after)
        state.update(checks=checks, warnings=warnings, actual=after, phase='verifying')
        recovery.save(root, state)
        if not regressions:
            return
        if clock() >= deadline:
            fail('preflight_failed', component=regressions[0], phase='health', detail='verification_failed')
        sleep(min(1, max(0, deadline-clock())))


def keep_awake(root, operation, *, enabled=None):
    """The independent caffeinate job never enters the native permit's labels."""
    import subprocess
    from .app_host import validate_keep_awake_plist
    from .cli import _keep_awake_path, _test_mode, _launchctl
    state = recovery.load(root)
    if not (state.get('desired', {}).get('keep_awake') if enabled is None else enabled):
        return
    path = _keep_awake_path(test_mode=_test_mode())
    if operation != 'verify_removed':
        validate_keep_awake_plist(path)
    label = path.stem
    ctl = _launchctl(test_mode=_test_mode())
    target = f'gui/{os.getuid()}/{label}'
    def call(args):
        return subprocess.run([ctl, *args], capture_output=True, timeout=10)
    def inspect():
        try:
            result = call(['print', target])
        except (OSError, subprocess.SubprocessError):
            fail('NATIVE_CLEANUP_UNCONFIRMED', component='keep_awake', phase='inspect')
        if operation != 'start' and result.returncode not in (0, 3, 113):
            fail('NATIVE_CLEANUP_UNCONFIRMED', component='keep_awake', phase='inspect')
        return result

    present = inspect()
    if operation == 'verify_removed' and present.returncode == 0:
        fail('NATIVE_CLEANUP_UNCONFIRMED', component='keep_awake', phase='removal')
    if operation in ('stop', 'inspect', 'restore') and present.returncode == 0:
        from .app_host import lifetime_module, process_gone
        match = re.search(rb'^\s*pid\s*=\s*(\d+)\s*$', present.stdout, re.M)
        owner = lifetime_module().process_identity(int(match[1])) if match else None
        if (owner and (owner['uid'] != os.getuid() or owner['executable'] != '/usr/bin/caffeinate')
                or not owner and not re.search(rb'^\s*state\s*=\s*(waiting|not running)\s*$', present.stdout, re.M)):
            fail('NATIVE_OWNER_UNCERTAIN', component='keep_awake', phase='stop')
        if operation in ('inspect', 'restore'):
            return True
        result = call(['bootout', target])
        if result.returncode or inspect().returncode == 0:
            fail('NATIVE_CLEANUP_UNCONFIRMED', component='keep_awake', phase='stop')
        deadline = time.monotonic()+10
        while owner and not process_gone(owner):
            if time.monotonic() >= deadline:
                fail('NATIVE_CLEANUP_UNCONFIRMED', component='keep_awake', phase='stop')
            time.sleep(.05)
    elif operation in ('start', 'restore') and present.returncode != 0:
        if (call(['bootstrap', f'gui/{os.getuid()}', str(path)]).returncode
                or operation == 'restore' and not keep_awake(root, 'inspect', enabled=True)):
            fail('preflight_failed', component='keep_awake', phase='resume')
    elif operation == 'inspect':
        return False
