"""Installed supervisor observations, using the existing native run records."""
from pathlib import Path
import os
import hashlib
import re
import zipfile

SERVICE_LABELS = {
    "imessage": "com.alohapeople.zerospace.imessage",
    "whatsapp_bridge": "com.alohapeople.zerospace.whatsapp-bridge",
    "whatsapp_node": "com.alohapeople.zerospace.whatsapp-baileys",
}
HOST_LABEL = "com.alohapeople.zerospace.mail"  # retain the existing launchd identity


def stopped(root: Path, parent: dict) -> bool:
    """Positive shutdown evidence for the existing explicit recovery operation."""
    from .app_host import lifetime_module, service_records, process_gone, valid_identity
    native = lifetime_module()
    try:
        state = native._private_json(root / "state/services/status.json")
        if (state['version'] != 1 or state['run_id'] != parent['run_id']
                or state['identity'] != parent['child_identity'] or not process_gone(state['identity'])):
            return False
        rows = state['services']
        if not rows or not rows.keys() <= {*SERVICE_LABELS, 'automation'}:
            return False
        children = {r['run_id']: r for r in service_records(root, 'channel_control')}
        for name, row in rows.items():
            identity = row['identity']
            if (not valid_identity(identity) or identity['uid'] != os.getuid()
                    or row['state'] not in {'stopped', 'failed'} or row['cleanup_confirmed'] is not True
                    or identity['ppid'] != state['identity']['pid'] or not process_gone(identity)):
                return False
            if name == 'whatsapp_node':
                import tomllib
                config = tomllib.loads((root/'config/messaging.toml').read_text())
                runtime = Path(config.get('channels', {}).get('whatsapp', {}).get('runtime_root', root/'state/whatsapp'))
                if row['run_id'] is not None or any(p.exists() or p.is_symlink() for p in (runtime/'runtime.lock', runtime/'auth/auth.lock')):
                    return False
                expected = root/'toolchain/node/bin/node'
            else:
                record = children[row['run_id']]
                if (record['phase'] != 'clean' or not record['cleanup_confirmed'] or record['child_identity'] != identity
                        or record['child_exit'] != row['exit_code'] or record['host_identity'] != parent['host_identity']
                        or record['host_source_sha256'] != parent['host_source_sha256'] or record['boot_id'] != parent['boot_id']):
                    return False
                expected = root/'toolchain/python/bin/python3.13'
            if identity['executable'] != str(expected.resolve(strict=True)):
                return False
        return True
    except (OSError, KeyError, ValueError, TypeError, native.NativeProtocolError):
        return False


def available(root: Path) -> bool:
    # Installation removes its wheel after pip; runtime inspection must use the
    # installed package. Staging/fixture checks still inspect the closed wheel.
    return has_controller(root / "app")


def has_controller(app: Path) -> bool:
    installed = app / "venv/lib/python3.13/site-packages/zerospace_messaging/service_supervisor.py"
    return installed.is_file() or packaged(app)


def packaged(app: Path) -> bool:
    wheels = list(app.glob("zerospace_connect-*.whl"))
    if not wheels:
        return False
    from .errors import fail
    try:
        if len(wheels) != 1:
            raise ValueError()
        with zipfile.ZipFile(wheels[0]) as wheel:
            return "zerospace_messaging/service_supervisor.py" in wheel.namelist()
    except (OSError, ValueError, zipfile.BadZipFile):
        fail("HOST_PRODUCT_MISMATCH", component="services", phase="catalogue")


def jobs(root: Path, owner_pid: int, *, present=False, failed_label: str | None = None) -> dict[str, int]:
    from .app_host import lifetime_module
    from .errors import fail
    native = lifetime_module()
    path = root / "state/services/status.json"
    if not path.exists() and not path.is_symlink():
        return {}                         # startup has not published ownership yet
    try:
        state = native._private_json(path)
    except (OSError, KeyError, TypeError, ValueError, native.NativeProtocolError):
        fail("NATIVE_OWNER_UNCERTAIN", component="services", phase="inspect")
    return _validated_jobs(root, owner_pid, state, present=present, failed_label=failed_label) or {}


def _validated_jobs(root, owner_pid, state, *, present=False, failed_label=None):
    """None means no live supervisor. An Automation-only supervisor has an empty channel map."""
    from .app_host import lifetime_module, service_records, valid_identity
    from .errors import fail
    native = lifetime_module()
    try:
        parents = [r for r in service_records(root, "mail") if r["run_id"] == state["run_id"]]
        # Recovery archives the original, never rewrites it as clean. A stopped
        # snapshot may remain until the next supervisor publishes its own state.
        if not parents and re.fullmatch(r'[0-9a-f-]{36}', state['run_id']):
            from .app_host import RECOVERED_RUNS
            archive = root / RECOVERED_RUNS
            saved = archive / (state['run_id'] + '.record')
            certificate = native._private_json(archive / (state['run_id'] + '.json'))
            parent = native._private_json(saved)
            if (certificate.get('kind') == 'unclean_run_recovery' and certificate.get('role') == parent['role'] == 'mail'
                    and parent['phase'] == 'unclean' and parent['child_exit'] == 0
                    and certificate['run_id'] == parent['run_id'] == state['run_id']
                    and certificate['original_record_sha256'] == hashlib.sha256(saved.read_bytes()).hexdigest()
                    and stopped(root, parent)):
                return None
        if len(parents) != 1 or state["version"] != 1 or parents[0]["child_identity"] != state["identity"]:
            raise ValueError()
        parent = parents[0]
        rows = state["services"]
        if not isinstance(rows, dict) or not rows.keys() <= {*SERVICE_LABELS, "automation"}:
            raise ValueError()
        if parent["phase"] == "clean" and all(row["cleanup_confirmed"] for row in rows.values()):
            return None                  # a previous, completely closed instance
        if owner_pid <= 0:
            if any(not row["cleanup_confirmed"] for row in rows.values()):
                raise ValueError()
            return None
        if (parent["phase"] != "running" or state["identity"]["pid"] != owner_pid
                or not native.same_process(state["identity"])):
            raise ValueError()
        children = {r["run_id"]: r for r in service_records(root, "channel_control")}
        result = {}
        for name, row in rows.items():
            if row["state"] not in {"starting", "running", "stopped", "failed", "unclean"}:
                raise ValueError()
            if failed_label == SERVICE_LABELS.get(name) and failed_label is not None and row['state'] in {'failed', 'unclean'}:
                from .errors import InstallerError
                if row['state'] == 'unclean' or not row['cleanup_confirmed']:
                    fail('NATIVE_CLEANUP_UNCONFIRMED', component=failed_label, phase='service', detail='owner_cleanup_unconfirmed')
                child_exit = row.get('exit_code')
                if type(child_exit) is not int or not -255 <= child_exit <= 255:
                    raise ValueError()
                raise InstallerError('ENABLE_FAILED', component=failed_label, phase='service',
                    detail='service_process_exited', child_exit=child_exit)
            if row["state"] == "stopped" and row["cleanup_confirmed"] and not present:
                continue
            identity = row["identity"]
            if row["state"] != "running":
                # A clean exit has no live child, but the controller must
                # still observe disabled and retire this worker before a
                # subsequent enable can start a distinct attempt.
                if present and name in SERVICE_LABELS:
                    result[SERVICE_LABELS[name]] = 0
                continue
            if (not valid_identity(identity) or identity["ppid"] != owner_pid
                    or identity["uid"] != os.getuid() or not native.same_process(identity)):
                raise ValueError()
            if name == "whatsapp_node":
                expected = root / "toolchain/node/bin/node"
                if row["run_id"] is not None:
                    raise ValueError()
            else:
                expected = root / "toolchain/python/bin/python3.13"
                record = children[row["run_id"]]
                if (record["phase"] != "running" or record["child_identity"] != identity
                        or record["host_identity"] != parent["host_identity"]
                        or record["boot_id"] != parent["boot_id"]
                        or record["host_source_sha256"] != parent["host_source_sha256"]):
                    raise ValueError()
            if identity["executable"] != str(expected.resolve(strict=True)):
                raise ValueError()
            if name in SERVICE_LABELS:
                result[SERVICE_LABELS[name]] = identity["pid"]
        return result
    except (OSError, KeyError, TypeError, ValueError, native.NativeProtocolError):
        fail("NATIVE_OWNER_UNCERTAIN", component="services", phase="inspect")


def ready(root: Path, owner_pid: int | None = None) -> bool:
    """All enabled processes attached; channel availability is checked separately."""
    import tomllib
    from .app_host import lifetime_module
    from .errors import InstallerError
    native = lifetime_module()
    path = root / "state/services/status.json"
    try:
        state = native._private_json(path)
        if owner_pid is None:
            owner_pid = state["identity"]["pid"]
        try:
            if _validated_jobs(root, owner_pid, state) is None:
                return False
        except InstallerError:
            if native._private_json(path) != state:
                return False  # The caller polls within its existing startup deadline.
            raise
        channels = tomllib.loads((root / "config/messaging.toml").read_text()).get("channels", {})
        wanted = {"automation"}
        if channels.get("imessage", {}).get("enabled"):
            wanted.add("imessage")
        if channels.get("whatsapp", {}).get("enabled"):
            wanted.update(("whatsapp_node", "whatsapp_bridge"))
        return (not state["error"]
                and all(state["services"].get(name, {}).get("state") == "running" for name in wanted)
                and native._private_json(path) == state)
    except (OSError, ValueError, KeyError, TypeError, native.NativeProtocolError):
        return False
