"""Admission marker for the product wrapper; the kernel lock remains authority."""
from __future__ import annotations
import os
import time
from .errors import fail
from .metadata import atomic_write_json
from . import update_recovery as recovery


def inspect(root):
    """Observe admission ownership without clearing recovery evidence."""
    from .app_host import boot_id, process_gone
    path = root/'state/installer/maintenance.json'
    try:
        record = recovery._private(root, path)
    except FileNotFoundError:
        return None, None
    owner = record.get('owner')
    if (record.get('v') != 1 or not isinstance(record.get('attempt'), str)
            or not isinstance(record.get('boot_id'), str) or not isinstance(owner, dict)
            or any(type(owner.get(k)) is not int for k in ('pid', 'started_sec', 'started_usec'))
            or owner['pid'] <= 0):
        fail('NATIVE_OWNER_UNCERTAIN', component='maintenance', phase='status')
    stale = record['boot_id'] != boot_id() or process_gone(owner)
    return record, stale


def resume_action(root):
    import shlex
    stable = root/'state/installer/recovery/doctor'
    return (shlex.quote(str(stable))+' update resume --json' if stable.is_file()
            else shlex.quote(str(root/'bin/zerospace'))+' doctor update resume --json')


def blocked(root):
    record, stale = inspect(root)
    if not record:
        # The update may have completed after the wrapper's existence check.
        # Retry admission instead of claiming failure or running this command.
        return {'ok': False, 'completed': False, 'status': 'maintenance_pending',
                'retry_after': 1, 'reason': 'maintenance_changed',
                'next_action': 'retry the original command'}
    if stale:
        return {'ok': False, 'completed': False, 'status': 'failed_recoverable',
                'outcome': 'failed_recoverable', 'reason': 'stale_maintenance',
                'next_action': resume_action(root)}
    return {'ok': False, 'completed': False, 'status': 'maintenance_pending',
            'retry_after': 10, 'reason': 'maintenance_pending',
            'next_action': 'doctor update status --json'}


def holders(root):
    from .app_host import lifetime_module, service_records
    native = lifetime_module()
    result = []
    try:
        for record in service_records(root, None):
            for key in ('host_identity', 'child_identity'):
                identity = record.get(key)
                if identity and native.same_process(identity):
                    result.append({'pid': identity['pid'], 'role': record['role'], 'confidence': 'probable'})
    except Exception:
        return [{'confidence': 'unknown'}]
    return result or [{'confidence': 'unknown'}]


class Maintenance:
    def __init__(self, root, attempt):
        self.root, self.attempt = root, attempt
        self.path = root/'state/installer/maintenance.json'
        self.record = None

    def __enter__(self):
        from .app_host import lifetime_module, boot_id, process_gone
        native = lifetime_module()
        if self.path.exists() or self.path.is_symlink():
            import fcntl
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    fail('MAINTENANCE_PENDING', component='maintenance', phase='admission')
                held = os.fstat(fd)
                existing = recovery._private(self.root, self.path)
                if (existing.get('v') != 1 or not isinstance(existing.get('owner'), dict)
                        or not isinstance(existing.get('boot_id'), str)):
                    fail('NATIVE_OWNER_UNCERTAIN', component='maintenance', phase='admission')
                if existing['boot_id'] == boot_id() and not process_gone(existing['owner']):
                    fail('MAINTENANCE_PENDING', component='maintenance', phase='admission')
                current = self.path.stat()
                if ((current.st_dev, current.st_ino) != (held.st_dev, held.st_ino)
                        or recovery._private(self.root, self.path) != existing):
                    fail('MAINTENANCE_PENDING', component='maintenance', phase='admission')
                self.path.unlink()
            finally:
                os.close(fd)
            # Dead admission is not permission to replace a different live update.
            # Journals and pinned recovery obligations are reconciled after L EX.
        self.record = {'v': 1, 'attempt': self.attempt, 'owner': native.process_identity(os.getpid()),
                       'boot_id': boot_id(), 'observed_at': time.time()}
        from .skills import safe_path
        safe_path(self.path.parent)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.path.with_name(f'.maintenance-{os.getpid()}.json')
        atomic_write_json(temporary, self.record)
        try:
            os.link(temporary, self.path)
            from .transaction import _fsync_dir
            _fsync_dir(self.path.parent)
        except FileExistsError:
            fail('MAINTENANCE_PENDING', component='maintenance', phase='admission')
        finally:
            temporary.unlink()
        return self

    def waiting(self):
        state = recovery.load(self.root)
        state.update(waiting={'attempt': self.attempt, 'phase': 'waiting', 'observed_at': time.time(),
                              'holders': holders(self.root)})
        recovery.save(self.root, state)

    def acquired(self):
        state = recovery.load(self.root)
        if state.get('waiting', {}).get('attempt') == self.attempt:
            state.pop('waiting')
            recovery.save(self.root, state)

    def __exit__(self, *exc):
        from .transaction import pending_journals, _fsync_dir
        if not self.record or not self.path.exists():
            return
        if recovery._private(self.root, self.path) != self.record:
            fail('NATIVE_OWNER_UNCERTAIN', component='maintenance', phase='release')
        state = recovery.load(self.root)
        if pending_journals(self.root) or state.get('obligation') in {'begin_b', 'resume_b', 'finalize'}:
            return
        self.path.unlink()
        _fsync_dir(self.path.parent)
