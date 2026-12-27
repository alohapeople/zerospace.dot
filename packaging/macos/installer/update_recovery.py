"""Durable product recovery using the frozen native product-journal contract."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
from datetime import datetime, timezone

from .errors import fail
from .metadata import (_atomic_write_bytes, atomic_write_json, canonical_json,
                       matches_component_tree, sha256_file, tree_digest)

STATE = "state/installer/update-state.json"
UPDATE_STATE_LIMIT = 512 * 1024


def _private(root, path):
    from .app_host import lifetime_module
    if any(p.is_symlink() for p in (path, *path.parents)):
        fail("path_invalid", component="update-state", phase="recovery")
    return lifetime_module()._private_json(path, limit=UPDATE_STATE_LIMIT if path == root/STATE else 65536)


def _checked_state(state):
    if not isinstance(state, dict) or state.get('v', 1) != 1:
        fail('NATIVE_OWNER_UNCERTAIN', component='update-state', phase='schema')
    if state.get('obligation', 'none') not in {'none', 'resume_a', 'restore_precommit', 'begin_b', 'resume_b', 'verify_services', 'finalize'}:
        fail('NATIVE_OWNER_UNCERTAIN', component='update-state', phase='obligation')
    return state


def load(root):
    path = root / STATE
    return _checked_state(_private(root, path) if path.exists() else {})


def save(root, state):
    from .app_host import lifetime_module
    path = root / STATE
    if any(p.is_symlink() for p in (path, *path.parents)):
        fail("path_invalid", component="update-state", phase="recovery")
    snapshot = {**state, "v": 1, "updated_at": datetime.now(timezone.utc).isoformat()}
    payload = canonical_json(snapshot)
    if len(payload) > UPDATE_STATE_LIMIT:
        fail("STATE_UNWRITABLE", component="update-state", phase="save", detail="state_too_large")
    native = lifetime_module()
    try:
        _checked_state(json.loads(payload, object_pairs_hook=native._object))
    except (ValueError, TypeError, RecursionError, native.NativeProtocolError):
        fail("STATE_UNWRITABLE", component="update-state", phase="save", detail="state_unreadable")
    # Publish precisely the checked bytes. A failed save keeps the prior
    # receipts and pending service operations readable.
    _atomic_write_bytes(path, payload, 0o600, overwrite=True)
    state.update(snapshot)


def _slot(root, transaction):
    if not isinstance(transaction, str) or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9]+-[0-9a-f]{16}", transaction):
        fail("restore_failed", component="retained", phase="identity")
    return root / "state/installer/retained" / transaction


def _clone(source, destination):
    """APFS copy-on-write staging keeps the retained input independent."""
    if destination.exists() or destination.is_symlink():
        fail("restore_failed", component="retained", phase="clone", detail="destination_exists")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    subprocess.run(["/bin/cp", "-cRp", str(source), str(destination)], check=True,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, timeout=120)


def _digest(path):
    return tree_digest(path) if path.is_dir() and not path.is_symlink() else sha256_file(path)


def _verify_retained_host(root, folder, descriptor):
    """Prove the previous signed host and its receipt, not a new source package."""
    from .app_host import RECEIPT_FIELDS, SUPPORTED_HOST_VERSIONS, _host_info_matches, lifetime_module, native_bundle
    from .transaction import _pair_shape

    previous, replaced_by = descriptor['pair'], descriptor['replaced_by']
    bundle = native_bundle(root)
    receipt_path = root/'config/native-app.json'
    try:
        for pair in (previous, replaced_by):
            _pair_shape(pair)
            if pair['launch_mode'] != 'native_wrapper_v1':
                raise ValueError()
        if (replaced_by['transaction_id'] != descriptor['transaction']
                or replaced_by['host_source_sha256'] == previous['host_source_sha256']):
            raise ValueError()
        for row in descriptor['external']:
            name = row['name']
            if name is not None and (not isinstance(name, str) or not re.fullmatch(r'external-[0-9]+', name)
                                     or name not in descriptor['inventory']):
                raise ValueError()

        def saved(destination):
            name, = [row['name'] for row in descriptor['external'] if row['destination'] == str(destination)]
            if not isinstance(name, str) or not re.fullmatch(r'external-[0-9]+', name) or name not in descriptor['inventory']:
                raise ValueError()
            path = folder/name
            if path.is_symlink():
                raise ValueError()
            return path

        host, receipt_file = saved(bundle), saved(receipt_path)
        if host == receipt_file:
            raise ValueError()
        receipt = _private(root, receipt_file)
        metadata = _private(root, folder/'metadata.json')
        host_asset, = [row for row in metadata['release_assets'] if row['id'] == 'native-host-source']
        if (set(receipt) != RECEIPT_FIELDS or type(receipt['schema_version']) is not int or receipt['schema_version'] != 1
                or receipt['status'] != 'installed' or receipt['launch_mode'] != previous['launch_mode']
                or receipt['bundle_id'] != 'com.alohapeople.zerospace' or receipt['host_version'] not in SUPPORTED_HOST_VERSIONS
                or receipt['host_source_sha256'] != previous['host_source_sha256']
                or receipt['host_tree_sha256'] != previous['host_tree_sha256']
                or receipt['product_release_id'] != previous['release_id'] or metadata['release_id'] != previous['release_id']
                or receipt['product_manifest_sha256'] != previous['manifest_sha256']
                or receipt['expected_manifest_sha256'] != previous['manifest_sha256']
                or metadata['manifest_sha256'] != previous['manifest_sha256']
                or receipt['transaction_id'] != previous['transaction_id'] or metadata['transaction_id'] != previous['transaction_id']
                or metadata['installed_components'] != previous['installed_components']
                or host_asset['sha256'] != receipt['host_source_sha256'] or host_asset['version'] != receipt['host_version']
                or tree_digest(host) != previous['host_tree_sha256'] or not _host_info_matches(host, receipt['host_version'])):
            raise ValueError()
        subprocess.run(['/usr/bin/codesign', '--verify', '--strict', str(host)],
                       check=True, capture_output=True, timeout=15)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError,
            lifetime_module().NativeProtocolError):
        fail('HOST_PRODUCT_MISMATCH', component='retained-host', phase='verify')


def retain_previous(transaction):
    """Rename verified old trees once; replay tolerates any completed rename."""
    from . import panel, skills
    from .transaction import _fsync_dir, current_lock
    root = transaction.root
    if current_lock(root.parent, mode="EX") is None:
        fail("NATIVE_OWNER_UNCERTAIN", component="retained", phase="lock")
    state = load(root)
    if state.get("b") == transaction.transaction_id:
        return None  # The rejected candidate never becomes the rollback target.
    previous = transaction.payload["previous_pair"]
    folder = _slot(root, transaction.transaction_id)
    if any(p.is_symlink() for p in (folder, *folder.parents)):
        fail("path_invalid", component="retained", phase="prepare")
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    rows = [(transaction._backup(n), folder / n, previous["installed_components"][n]["sha256"])
            for n in ("app", "bin", "toolchain")]
    old_metadata = root.parent / f".installed-release.previous.{transaction.transaction_id}"
    rows.append((old_metadata, folder / "metadata.json", None))
    model = root / f"models/.model.previous.{transaction.transaction_id}"
    if model.exists() or (folder/'model').exists():
        rows.append((model, folder/'model', None))
    external = []
    for i, row in enumerate(transaction.payload["external_files"]):
        if Path(row["destination"]).name == panel.NAME:
            transaction._check_panel_backup(i, row, Path(row["backup"]))
        if Path(row["destination"]).name in skills.KNOWN_NAMES:
            transaction._skill_backup_present(i, row, Path(row["backup"]))
            transaction._skill_backup_present(i, row, folder / f"external-{i}")
        if row["old_present"]:
            rows.append((Path(row["backup"]), folder / f"external-{i}", None))
        external.append({"destination": row["destination"], "name": f"external-{i}" if row["old_present"] else None})
    for source, destination, expected in rows:
        if source.exists() or source.is_symlink():
            if destination.exists() or destination.is_symlink():
                fail("restore_failed", component="retained", phase="rename", detail="ambiguous_backup")
            if expected and not matches_component_tree(source, destination.name, expected):
                fail("restore_failed", component=source.name, phase="retention_integrity")
            os.replace(source, destination)
            _fsync_dir(source.parent)
            _fsync_dir(folder)
        if not destination.exists() or expected and not matches_component_tree(destination, destination.name, expected):
            fail("restore_failed", component=destination.name, phase="retention_integrity")
    inventory = {p.name: _digest(p) for _, p, _ in rows}
    # Do not seal a user's late addition into a future rollback/prune inventory.
    transaction._check_skill_backups(retained=folder)
    for i, row in enumerate(transaction.payload["external_files"]):
        if Path(row["destination"]).name == panel.NAME:
            transaction._check_panel_backup(i, row, folder / f"external-{i}")
    descriptor = {"v": 1, "transaction": transaction.transaction_id, "pair": previous,
                  "external": external, "inventory": inventory,
                  "managed_labels": transaction.payload["managed_labels"],
                  "target_labels": transaction.payload["target_running_labels"]}
    if transaction.payload['operation'] == 'host_product':
        descriptor['replaced_by'] = transaction.payload['target_pair']
        descriptor['target_labels'] = transaction.payload['previously_running_labels']
        _verify_retained_host(root, folder, descriptor)
    path = folder / "retained.json"
    if path.exists() and _private(root, path) != descriptor:
        fail("restore_failed", component="retained", phase="inventory")
    atomic_write_json(path, descriptor)
    _fsync_dir(folder)
    prior = state.get("retained")
    if prior and prior['transaction'] != transaction.transaction_id:
        obsolete = state.setdefault('obsolete_retained', [])
        if prior not in obsolete:
            obsolete.append(prior)
    state.update(v=1, retained={"transaction": transaction.transaction_id,
                               "inventory_sha256": sha256_file(path)})
    save(root, state)
    return folder


def retained(root, state=None):
    state = load(root) if state is None else state
    ref = state.get("retained")
    if not isinstance(ref, dict) or set(ref) != {"transaction", "inventory_sha256"}:
        fail("restore_failed", component="retained", phase="lookup", detail="retained_missing")
    folder = _slot(root, ref["transaction"])
    descriptor = _private(root, folder / "retained.json")
    if (sha256_file(folder / "retained.json") != ref["inventory_sha256"]
            or descriptor.get("transaction") != ref["transaction"]):
        fail("restore_failed", component="retained", phase="inventory")
    for name, digest in descriptor["inventory"].items():
        if name not in {"app", "bin", "toolchain", "model", "metadata.json"} and not re.fullmatch(r"external-[0-9]+", name):
            fail("restore_failed", component="retained", phase="path")
        if _digest(folder / name) != digest:
            fail("restore_failed", component=name, phase="retention_integrity")
    return folder, descriptor


def prune(root):
    """Retire only a recorded superseded slot after a durable terminal outcome."""
    from .transaction import _fsync_dir
    state = load(root)
    if state.get('obligation', 'none') != 'none':
        return
    for prior in list(state.get('obsolete_retained', [])):
        if prior == state.get('retained'):
            fail('RESIDUE_CONFLICT', component='retained', phase='prune')
        path = _slot(root, prior['transaction'])
        retiring = path.with_name('.retiring-'+path.name)
        from .skills import safe_path
        safe_path(path)
        safe_path(retiring)
        intent = state.get('retiring_retained')
        if intent is None and path.exists():
            retained(root, {'retained': prior})
            info = path.stat()
            intent = {'reference': prior, 'device': info.st_dev, 'inode': info.st_ino}
            state['retiring_retained'] = intent
            save(root, state)
        if intent is not None:
            if intent['reference'] != prior or (path.exists() and retiring.exists()):
                fail('RESIDUE_CONFLICT', component='retained', phase='prune')
            remaining = path if path.exists() else retiring
            if remaining.exists():
                info = remaining.stat()
                if (info.st_dev, info.st_ino) != (intent['device'], intent['inode']):
                    fail('RESIDUE_CONFLICT', component='retained', phase='prune')
                if remaining == path:
                    os.replace(path, retiring)
                    _fsync_dir(path.parent)
                # The saved root identity permits finishing a partial deletion.
                shutil.rmtree(retiring)
                _fsync_dir(path.parent)
        elif retiring.exists():
            fail('RESIDUE_CONFLICT', component='retained', phase='prune')
        state.pop('retiring_retained', None)
        state['obsolete_retained'].remove(prior)
        save(root, state)


def _archive(transaction, folder):
    archive_input(transaction.journal, folder)


def archive_input(path, folder):
    from .transaction import _fsync_dir
    from .skills import safe_path
    safe_path(folder)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    archived = folder / path.name
    if archived.is_symlink() or path.is_symlink():
        fail("path_invalid", component="incident", phase="archive")
    data = path.read_bytes()
    if archived.exists():
        if archived.read_bytes() != data:
            fail("restore_failed", component="incident", phase="archive")
    else:
        with archived.open("xb") as stream:
            os.chmod(archived, 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        _fsync_dir(folder)


def _unloaded(root, labels, list_present):
    from .app_host import job_role, process_gone, service_records
    if set(list_present(10)).intersection(labels):
        fail("restore_failed", component="launchagents", phase="unload")
    roles = {job_role(label) for label in labels}
    for record in service_records(root, None):
        if record["role"] in roles | {"channel_control"}:
            for key in ("host_identity", "child_identity"):
                if record.get(key) and not process_gone(record[key]):
                    fail("NATIVE_OWNER_UNCERTAIN", component="launchagents", phase="unload")


def compensate(transaction, *, error, list_running, list_present, stop_label, start_label):
    """Close A before starting the forward restoration B, always under L EX."""
    from .app_host import retire_start_permit, verify_installed_pair
    from .cli import _transaction_id
    from .transaction import _fsync_dir, current_lock

    root = transaction.root
    if current_lock(root.parent, mode="EX") is None:
        fail("NATIVE_OWNER_UNCERTAIN", component="compensation", phase="lock")
    state = load(root)
    if state.get("b") == transaction.transaction_id:
        state.update(obligation="resume_b", secondary={"code": getattr(error, "code", "activation_failed")})
        save(root, state)
        raise error
    verify_installed_pair(root, transaction.payload["target_pair"])
    state.update(v=1, attempt=os.environ.get("ZEROSPACE_UPDATE_ATTEMPT", transaction.transaction_id),
                 a=transaction.transaction_id, b=(state.get("b") or _transaction_id()) if state.get("a") == transaction.transaction_id else _transaction_id(),
                 phase="compensating", obligation="begin_b",
                 primary=state.get("primary") or {"code": getattr(error, "code", "activation_failed"),
                          "component": getattr(error, "component", "activation"),
                          "phase": getattr(error, "phase", "activation")},
                 from_pair=transaction.payload["previous_pair"], to_pair=transaction.payload["target_pair"])
    save(root, state)
    if transaction.fault:
        transaction.fault("B_OBLIGATION_DURABLE")
    transaction._gateway_maintenance("pause")
    transaction._stop_native(list_present=list_present, stop_label=stop_label)
    _unloaded(root, transaction.payload["managed_labels"], list_present)
    from .service_update import release
    release(root, transaction.transaction_id)
    retain_previous(transaction)
    state = load(root)
    state["unloaded_labels"] = transaction.payload["managed_labels"]
    save(root, state)
    if transaction.fault:
        transaction.fault("A_UNLOADED")
    incident = root / "state/installer/incidents" / transaction.transaction_id
    _archive(transaction, incident)
    if transaction.fault:
        transaction.fault("A_ARCHIVE_DURABLE")
    retire_start_permit(root, transaction.payload["operation_id"])
    transaction.journal.unlink()
    _fsync_dir(root.parent)
    if transaction.fault:
        transaction.fault("A_ARCHIVED_BEFORE_B")
    restore_retained(root, list_running=list_running, list_present=list_present,
                     stop_label=stop_label, start_label=start_label, fault=transaction.fault)
    # A's retained data has been moved out of all transient backup paths.
    transaction._cleanup(record=False)


def _finish_restore(root, state):
    """Publish B's terminal result in one write, also on replay after journal retirement."""
    from .errors import InstallerError
    from .preflight import _read_json_object
    from .skills import safe_path
    from .update_doctor import _restore_rejection_digest

    # Pre-marker manual rollbacks had no primary activation failure.
    manual = state.pop("manual_rollback", None) == state["b"] or not state.get("primary")
    state.setdefault("attempt", state.get("a") or state["retained"]["transaction"])
    state.update(obligation="none", phase="closed", result="restored", outcome="restored",
                 reason="rollback_completed" if manual else "activation_failed",
                 next_action=shlex.quote(str(root / "bin/zerospace")) + " doctor update services verify")
    state.pop("pending_dependency", None)
    # Keep the original report intact. A missing or unreadable diagnostic
    # must not prevent B from closing after the installed pair was verified.
    state.pop("restore_rejection_sha256", None)
    path = root / "state/installer/last-update.json"
    try:
        safe_path(path.parent)
        previous = _restore_rejection_digest(state, _read_json_object(path))
    except (OSError, ValueError, InstallerError, RecursionError):
        previous = None
    if previous:
        state["restore_rejection_sha256"] = previous
    save(root, state)
    if state.get("a"):
        from .logging import finish_interrupted_restore
        finish_interrupted_restore(root, state["a"], "restored")
    prune(root)


def _stage_restore(root, tx, folder, descriptor, stage):
    for name in ("app", "bin", "toolchain"):
        _clone(folder / name, stage / f"{name}.new")
    if 'model' in descriptor['inventory']:
        _clone(folder/'model', stage/'model.new')
    metadata = copy.deepcopy(_private(root, folder / "metadata.json"))
    metadata["transaction_id"] = tx
    pairs = []
    for i, row in enumerate(descriptor["external"]):
        destination = Path(row["destination"])
        source = stage / f"external-{i}" if row["name"] else None
        if source is not None:
            _clone(folder / row["name"], source)
            if 'replaced_by' in descriptor and _digest(source) != descriptor['inventory'].get(row['name']):
                fail('restore_failed', component='retained-host', phase='stage')
        if destination == root / "config/native-app.json":
            receipt = _private(root, source)
            receipt["transaction_id"] = tx
            atomic_write_json(source, receipt)
        pairs.append((source, destination))
    return metadata, pairs


def restore_retained(root, *, list_running, list_present, stop_label, start_label, fault=None):
    from .app_host import native_bundle, verify_installed_pair
    from .cli import _transaction_id
    from .transaction import Transaction, current_lock, pending_journals, _transaction_pair

    if current_lock(root.parent, mode="EX") is None or pending_journals(root):
        fail("NATIVE_RECOVERY_REQUIRED", component="compensation", phase="prepare")
    state = load(root)
    folder, descriptor = retained(root, state)
    host_changed = 'replaced_by' in descriptor
    previous = descriptor['pair']
    if host_changed:
        _verify_retained_host(root, folder, descriptor)
    elif any(row['destination'] == str(native_bundle(root)) for row in descriptor['external']):
        fail('HOST_PRODUCT_MISMATCH', component='retained-host', phase='identity')
    active = _transaction_pair(root)
    resuming = state.get("obligation") in {"begin_b", "resume_b"}
    already_restored = active['release_id'] == previous['release_id'] and active['manifest_sha256'] == previous['manifest_sha256']
    if host_changed:
        # A package pin does not authorize a downgrade. Only a verified edge
        # from the pair this transaction installed to its exact predecessor can.
        if already_restored:
            if active != {**previous, 'transaction_id': state.get('b')}:
                fail('HOST_PRODUCT_MISMATCH', component='retained-host', phase='identity')
        elif active != descriptor['replaced_by']:
            fail('HOST_PRODUCT_MISMATCH', component='retained-host', phase='identity')
    if already_restored:
        if resuming:
            if active["transaction_id"] != state.get("b"):
                fail("restore_failed", component="retained", phase="identity")
            _finish_restore(root, state)
        return
    tx = state.get("b") if resuming else _transaction_id()
    _slot(root, tx)  # Validate before forming staging paths.
    # Only automatic compensation may inherit A's pause. Reject a foreign
    # marker before staging or creating a journal that would try to resume it.
    pause = root / "state/model-gateway/paused-for-update.json"
    if pause.exists() or pause.is_symlink():
        if not resuming:
            fail("NATIVE_OWNER_UNCERTAIN", component="model-gateway", phase="compensation")
        marker = _private(root, pause)
        if marker.get("transaction_id") != tx:
            if (state.get("manual_rollback") == tx or not state.get("a")
                    or marker.get("transaction_id") != state["a"]):
                fail("NATIVE_OWNER_UNCERTAIN", component="model-gateway", phase="compensation")
            from .transaction import gateway_maintenance
            gateway_maintenance(root, "pause", state["a"])
            marker = _private(root, pause)  # Pausing may have refreshed the process identity.
            if marker.get("transaction_id") != state["a"]:
                fail("NATIVE_OWNER_UNCERTAIN", component="model-gateway", phase="compensation")
            atomic_write_json(pause, {**marker, "transaction_id": tx})
    stage = root.parent / f".ZeroSpace.staging.{tx}"
    if stage.is_symlink() or (stage.exists() and not resuming):
        fail("path_invalid", component="compensation", phase="stage")
    if stage.exists():
        # A previous B died during staging, before its journal existed.
        shutil.rmtree(stage)
    prior = state.copy()
    if not resuming:
        # A closed A is not a failed activation. Record the request for crash
        # recovery, but keep the current services live throughout staging.
        state.setdefault("attempt", state.get("a") or descriptor["transaction"])
        state.update(b=tx, manual_rollback=tx, phase="staging", obligation="resume_b")
        save(root, state)
    try:
        stage.mkdir(mode=0o700)
        try:
            metadata, pairs = _stage_restore(root, tx, folder, descriptor, stage)
        except Exception:
            shutil.rmtree(stage)
            raise
    except Exception:
        if not resuming:
            save(root, prior)
        raise

    from .logging import EventLogger
    logger = EventLogger(root, tx)
    logger.attempt = state.get('attempt', tx)
    transaction = Transaction(root, tx, metadata["release_id"], operation="host_product" if host_changed else "product",
                              target_manifest_sha256=metadata["manifest_sha256"], temporary_paths=[stage], fault=fault, logger=logger)
    expected = {**previous, 'transaction_id': tx}

    def verify_integrity():
        pair = _transaction_pair(root, metadata)
        if host_changed and pair != expected:
            fail('HOST_PRODUCT_MISMATCH', component='retained-host', phase='stage')

    def verify():
        verify_installed_pair(root, expected if host_changed else _transaction_pair(root))

    # Transaction.commit revalidates destination paths against the native schema.
    state.update(phase="compensating", obligation="resume_b")
    save(root, state)
    if fault:
        fault("B_STAGED")
    try:
        transaction.commit(stage, metadata, managed_labels=descriptor["managed_labels"],
                           target_labels=descriptor["target_labels"], list_running=list_running,
                           list_present=list_present, stop_label=stop_label, start_label=start_label,
                           finalize_app=lambda: None, activation_preflight=lambda: None,
                           restored_preflight=lambda: None, verify_integrity=verify_integrity, verify=verify,
                           external_files=pairs)
    except BaseException as exc:
        steps = transaction.payload["completed_steps"]
        if (not resuming and "ROLLED_BACK" in steps and not pending_journals(root)
                and not any(step.startswith("INTENT_") for step in steps)):
            # Admission failed before a swap. The common path has restored
            # the running labels and released its pause; no B is outstanding.
            save(root, prior)
            raise
        state = load(root)
        state.update(secondary={"code": getattr(exc, "code", "resume_failed")}, obligation="resume_b")
        save(root, state)
        raise
    _finish_restore(root, load(root))


def resume_gap(root, **services):
    state = load(root)
    if state.get("obligation") in {"begin_b", "resume_b"}:
        from .transaction import pending_journals
        if not pending_journals(root):
            restore_retained(root, **services)
