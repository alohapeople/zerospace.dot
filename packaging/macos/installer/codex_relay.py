"""Installer entry point for ZeroSpace's own Codex relay.

The relay delivers Channels input to Zero as Codex Desktop's own tool call. It
needs a dedicated executor conversation, an MCP registration that Desktop
starts with its signed Node and the tools pipe variable, and Desktop running
the installed code. The installer never closes Codex: when Desktop still runs
an older relay, the result asks for the documented manual restart.
"""
import os
from pathlib import Path
from subprocess import SubprocessError


def _home(root: Path) -> Path:
    from zerospace_codex.runtime_config import load_task_paths
    from zerospace_codex.relay_setup import Pending
    home = (load_task_paths(root).codex_home if (root / 'config/task-v1.toml').exists()
            else Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex'))
    if not home.is_absolute():
        raise Pending('codex_home_invalid')
    return home


def prepare(root: Path) -> dict:
    """Idempotent: reuse the executor, keep other Codex settings, route Codex to the relay once it serves."""
    from . import workspace_project
    workspace_project._runtime_path(root)
    try:
        from zerospace_messaging.relay_recovery import verify_app
        from zerospace_codex import relay_setup, runtime_config
        bundle = verify_app()
        config = root / 'config/messaging.toml'
        if os.path.lexists(config):
            runtime_config.verify_writer_override(config)
    except (ImportError, OSError, ValueError, SubprocessError):
        return {'status': 'PENDING', 'reason': 'codex_app_unverified'}
    try:
        data = relay_setup.prepare(root, home=_home(root), bundle=bundle)
        if not relay_setup.serving_installed_code(root):
            return {'status': 'PENDING', 'reason': 'codex_restart_required', 'executor': data['executor']}
        from zerospace_codex.relay_provider import switch
        route = switch(root, 'own')
        return {'status': 'READY', 'reason': None, 'executor': data['executor'],
                'route_changed': bool(route.get('changed'))}
    except relay_setup.Pending as exc:
        return {'status': 'PENDING', 'reason': str(exc)}
    except Exception:
        return {'status': 'PENDING', 'reason': 'codex_relay_setup_failed'}


def preflight_retire(root: Path) -> dict:
    if (not (root / 'state/codex-relay').exists() and not (root / 'state/codex-relay').is_symlink()
            and not (root / 'app/codex-relay').exists()):
        return {'status': 'NO_REGISTRATION'}
    from . import workspace_project
    workspace_project._runtime_path(root)
    from zerospace_codex import relay_setup
    try:
        return relay_setup.preflight_retire(root, home=_home(root))
    except relay_setup.Pending as exc:
        return {'status': 'PENDING', 'reason': str(exc)}
    except Exception:
        return {'status': 'PENDING', 'reason': 'codex_relay_retirement_failed'}


def retire(root: Path) -> dict:
    if (not (root / 'state/codex-relay').exists() and not (root / 'state/codex-relay').is_symlink()
            and not (root / 'app/codex-relay').exists()):
        return {'status': 'NO_REGISTRATION', 'local_removed': True}
    from . import workspace_project
    workspace_project._runtime_path(root)
    try:
        from zerospace_codex import relay_setup
    except ImportError:
        return {'status': 'PENDING', 'reason': 'codex_relay_package_missing', 'local_removed': False}
    try:
        return relay_setup.retire(root, home=_home(root))
    except relay_setup.Pending as exc:
        return {'status': 'PENDING', 'reason': str(exc), 'local_removed': False}
    except Exception:
        return {'status': 'PENDING', 'reason': 'codex_relay_retirement_failed', 'local_removed': False}
