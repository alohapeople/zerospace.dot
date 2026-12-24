"""Publish the authenticated executor with a private Python outside replaceable trees."""
from __future__ import annotations
import hashlib
import os
import re
from pathlib import Path
import shlex
import shutil
import subprocess

from .errors import fail
from .metadata import sha256_file, tree_digest
from . import update_recovery as recovery


def allocated(path):
    if not path.exists():
        return 0
    return sum(p.lstat().st_blocks*512 for p in (path, *path.rglob('*')) if not p.is_symlink())


def preflight(root, staged):
    """Reserve actual allocated staging bytes and recovery generations plus 2 GiB."""
    parent = root/'state/installer/recovery'
    from .skills import safe_path
    safe_path(parent)
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    required = 2*1024**3 + sum(allocated(staged/(name+'.new')) for name in ('app', 'bin', 'toolchain'))
    required += 2*allocated(staged/'toolchain.new/python')
    available = shutil.disk_usage(root).free
    if available < required:
        fail('preflight_failed', component='storage', phase='preflight', detail='disk_space',
             diagnostic={'required_bytes': required, 'available_bytes': available})
    probe = parent/'.clone-probe'
    destination = parent/'.clone-probe-copy'
    if probe.exists() or destination.exists() or probe.is_symlink() or destination.is_symlink():
        fail('RESIDUE_CONFLICT', component='storage', phase='preflight')
    try:
        with probe.open('xb') as stream:
            stream.write(b'clone preflight')
        try:
            recovery._clone(probe, destination)
        except (OSError, subprocess.SubprocessError):
            fail('preflight_failed', component='storage', phase='preflight', detail='retention_volume_unsupported')
        if root.stat().st_dev != parent.stat().st_dev:
            fail('preflight_failed', component='storage', phase='preflight', detail='retention_volume_unsupported')
    finally:
        probe.unlink(missing_ok=True)
        destination.unlink(missing_ok=True)


def _inventory(folder):
    lines = []
    for path in sorted(folder.rglob('*')):
        if path.is_symlink() and not path.resolve().is_relative_to(folder.resolve()):
            fail('path_invalid', component='recovery-runtime', phase='publish')
        if path.is_file():
            relative = path.relative_to(folder).as_posix()
            if any(c in relative for c in ('\n', '\r', '\\')):
                fail('path_invalid', component='recovery-runtime', phase='publish')
            lines.append(f'{sha256_file(path)}  {relative}\n')
    return ''.join(lines)


def verify(root, reference):
    if (not isinstance(reference, dict) or not isinstance(reference.get('generation'), str)
            or not re.fullmatch(r'generation-[a-f0-9]{64}', reference['generation'])):
        fail('RELEASE_TRUST_MISMATCH', component='recovery-runtime', phase='identity')
    folder = root/'state/installer/recovery'/reference['generation']
    from .skills import safe_path
    safe_path(folder)
    if (folder != Path(reference['path']) or not folder.name.startswith('generation-')
            or sha256_file(folder/'inventory.sha256') != reference['runtime_inventory_sha256']
            or sha256_file(folder/'manifest.json') != reference['manifest_sha256']):
        fail('RELEASE_TRUST_MISMATCH', component='recovery-runtime', phase='verify')
    result = subprocess.run(['/usr/bin/shasum', '-a', '256', '-c', 'inventory.sha256'],
                            cwd=folder, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    if result.returncode:
        fail('RELEASE_TRUST_MISMATCH', component='recovery-runtime', phase='verify')
    return folder


def publish(root, staged, manifest, manifest_bytes, acquired):
    from .transaction import current_lock, _fsync_dir
    if current_lock(root.parent, mode='EX') is None:
        fail('NATIVE_OWNER_UNCERTAIN', component='recovery-runtime', phase='lock')
    pin = hashlib.sha256(manifest_bytes).hexdigest()
    state = recovery.load(root)
    previous = state.get('recovery_runner')
    if previous and previous['manifest_sha256'] == pin:
        folder = verify(root, previous)
        _publish_launcher(root, previous)
        return folder
    parent = root/'state/installer/recovery'
    folder = parent/('generation-'+pin)
    temporary = parent/('.generation-'+pin)
    from .skills import safe_path
    safe_path(parent)
    if folder.exists():
        # A crash after rename but before publishing the reference leaves an
        # unreferenced generation. Rebuild it from the authenticated inputs.
        if any(ref and ref.get('generation') == folder.name for ref in
               (previous, state.get('retained_recovery_runner'))):
            fail('RESIDUE_CONFLICT', component='recovery-runtime', phase='publish')
        safe_path(folder)
        shutil.rmtree(folder)
    if temporary.exists():
        safe_path(temporary)
        shutil.rmtree(temporary)
    temporary.mkdir(parents=True, mode=0o700)
    recovery._clone(staged/'toolchain.new/python', temporary/'python')
    for key, name in (('installer', 'zerospace_installer.pyz'), ('bootstrap', 'zerospace-bootstrap.sh')):
        asset = manifest.asset(manifest.raw[key]['asset'])
        if sha256_file(acquired[asset.id]) != asset.sha256:
            fail('RELEASE_TRUST_MISMATCH', component=key, phase='publish')
        shutil.copyfile(acquired[asset.id], temporary/name)
        os.chmod(temporary/name, 0o600)
    (temporary/'manifest.json').write_bytes(manifest_bytes)
    os.chmod(temporary/'manifest.json', 0o600)
    probe = subprocess.run([str(temporary/'python/bin/python3.13'), '-B', '-X', 'pycache_prefix=/dev/null', '-I', '-s', '-E', '-c',
        'import sys,ssl,sqlite3;from pathlib import Path;p=Path(sys.argv[1]).resolve();'
        'assert Path(sys.executable).resolve().is_relative_to(p);assert Path(sys.base_prefix).resolve().is_relative_to(p)',
        str(temporary/'python')], capture_output=True, timeout=15)
    if probe.returncode:
        fail('python_invalid', component='recovery-runtime', phase='publish')
    inventory = temporary/'inventory.sha256'
    inventory.write_text(_inventory(temporary))
    os.chmod(inventory, 0o600)
    for path in temporary.rglob('*'):
        if path.is_file() and not path.is_symlink():
            with path.open('rb') as stream:
                os.fsync(stream.fileno())
    _fsync_dir(temporary)
    os.replace(temporary, folder)
    _fsync_dir(parent)
    reference = {'generation': folder.name, 'path': str(folder), 'manifest_sha256': pin,
                 'runtime_inventory_sha256': sha256_file(folder/'inventory.sha256')}
    verify(root, reference)
    state.update(recovery_runner=reference, retained_recovery_runner=previous)
    recovery.save(root, state)
    _publish_launcher(root, reference)
    keep = {reference['generation'], previous['generation'] if previous else None}
    for old in parent.glob('generation-*'):
        if old.name not in keep:
            safe_path(old)
            shutil.rmtree(old)
    _fsync_dir(parent)
    return folder


def _publish_launcher(root, reference):
    from .transaction import _fsync_dir
    folder = Path(reference["path"])
    parent = folder.parent
    # The launcher binds the inventory before running any retained Python code.
    script = '#!/bin/sh\nset -eu\ncd -- '+shlex.quote(str(folder))+'''\n[ "$(/usr/bin/shasum -a 256 inventory.sha256 | /usr/bin/cut -d ' ' -f 1)" = '''+shlex.quote(reference['runtime_inventory_sha256'])+''' ] || exit 14
/usr/bin/shasum -a 256 -c inventory.sha256 >/dev/null 2>&1 || exit 14
exec ./python/bin/python3.13 -B -X pycache_prefix=/dev/null -I -s -E ./zerospace_installer.pyz cli --root-internal '''+shlex.quote(str(root))+''' doctor "$@"
'''
    launcher = parent/'.doctor.new'
    with launcher.open('w') as stream:
        stream.write(script)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(launcher, 0o700)
    os.replace(launcher, parent/'doctor')
    _fsync_dir(parent)
