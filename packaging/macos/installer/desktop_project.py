"""Observe the Codex Desktop project registration without writing to its profile."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time

from .workspace_project import Pending

WAIT = 120.0
MIN_READ_BUDGET = 5.0
REGISTRY = ".codex-global-state.sqlite"
PROJECTS = "local-projects"
LINKS = "app-server-project-id-by-legacy-project-id-by-host"
MESSAGES = {
    "desktop_registry_unreadable": "ZeroSpace no pudo leer el registro de proyectos de Codex. Actualiza ZeroSpace y vuelve a intentarlo.",
    "codex_project_ambiguous": "Revisa los proyectos duplicados de esta carpeta en Codex y vuelve a intentarlo.",
    "codex_trust_pending": "Confía en la carpeta de ZeroSpace en Codex para continuar.",
    "codex_trust_denied": "Codex denegó la confianza para esta carpeta. Revísala en Codex y reanuda la preparación con ZeroSpace Doctor.",
    "codex_trust_cancelled": "Se canceló la confirmación de la carpeta en Codex. Reanuda la preparación con ZeroSpace Doctor.",
    "codex_unavailable": "Abre Codex y reanuda la preparación con ZeroSpace Doctor.",
    "codex_starting": "Codex no terminó de arrancar. Cuando esté listo, reanuda la preparación con ZeroSpace Doctor.",
    "codex_login_required": "Inicia sesión en Codex y reanuda la preparación con ZeroSpace Doctor.",
    "codex_login_unverified": "Comprueba el inicio de sesión en Codex y reanuda la preparación con ZeroSpace Doctor.",
    "codex_restart_required": "Reinicia Codex manualmente y reanuda la preparación con ZeroSpace Doctor.",
    "codex_reload_unverified": "ZeroSpace aún no pudo comprobar la recarga de Codex. Reanuda la preparación con ZeroSpace Doctor.",
    "codex_harness_unavailable": "El gateway de ZeroSpace aún no está activo en Codex. Completa su preparación y reanuda la instalación con ZeroSpace Doctor.",
}


def _object(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError("duplicate JSON key")
    return result


def registry(home, workspace, deadline, *, links=False):
    path = home / REGISTRY
    if path.is_symlink() or not path.is_file():
        raise Pending("desktop_registry_unreadable")
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True,
                                     timeout=min(0.25, max(0, deadline - time.monotonic())))) as db:
            rows = db.execute("SELECT key, value FROM settings WHERE scope = 'global' AND key IN (?, ?)",
                              (PROJECTS, LINKS if links else PROJECTS)).fetchall()
        values = _object([(key, json.loads(value, object_pairs_hook=_object)) for key, value in rows])
        projects = values.get(PROJECTS, {})
        if not isinstance(projects, dict):
            raise ValueError("invalid desktop project list")
        ids = set()
        matches = []
        for project in projects.values():
            if not isinstance(project, dict):
                raise ValueError("invalid desktop project")
            identity, roots = project.get("id"), project.get("rootPaths")
            if (not isinstance(identity, str) or not identity or identity in ids or
                    not isinstance(roots, list) or any(not isinstance(root, str) or not Path(root).is_absolute() for root in roots)):
                raise ValueError("invalid desktop project")
            ids.add(identity)
            if [Path(root).resolve() for root in roots] == [workspace]:
                matches.append(identity)
        mapping = values.get(LINKS, {})
        if not isinstance(mapping, dict) or any(not isinstance(host, dict) for host in mapping.values()):
            raise ValueError("invalid native project mapping")
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise Pending("desktop_registry_busy") from None
        raise Pending("desktop_registry_unreadable") from None
    except (OSError, ValueError, RuntimeError, TypeError, sqlite3.DatabaseError):
        raise Pending("desktop_registry_unreadable") from None
    if len(matches) > 1:
        raise Pending("codex_project_ambiguous")
    return (matches[0] if matches else None), mapping


def _server_projects(data, workspace):
    if not isinstance(data, list):
        raise Pending("codex_project_list_unreadable")
    try:
        candidates = set()
        for project in data:
            roots = project["roots"]
            if not isinstance(roots, list):
                raise ValueError
            paths = [Path(root["path"]) for root in roots]
            if paths and all(path.is_absolute() for path in paths) and [path.resolve() for path in paths] == [workspace]:
                identity = project["id"]
                if not isinstance(identity, str) or not identity or identity in candidates:
                    raise ValueError
                candidates.add(identity)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        raise Pending("codex_project_list_unreadable") from None
    return candidates


def select(candidates, desktop_id, mapping, record):
    if record.get("desktop_project_id"):
        if desktop_id != record["desktop_project_id"] or record["project_id"] not in candidates:
            raise Pending("codex_project_mismatch")
        return record["project_id"]
    if len(candidates) == 1:
        return next(iter(candidates))
    mapped = [host[desktop_id] for host in mapping.values() if desktop_id in host]
    if mapped:
        if any(not isinstance(identity, str) or not identity for identity in mapped) or len(set(mapped)) != 1:
            raise Pending("codex_project_ambiguous")
        if mapped[0] in candidates:
            return mapped[0]
    elif record.get("project_owned") is True and record.get("project_id") in candidates:
        remaining = candidates - {record["project_id"]}
        if len(remaining) == 1:
            return next(iter(remaining))
    raise Pending("codex_project_ambiguous")


def _trust(codex, workspace, deadline):
    try:
        result = codex.call("config/read", {"cwd": str(workspace), "includeLayers": False}, deadline=deadline)
    except Pending as exc:
        if exc.reason != "codex_rejected":
            raise
        return
    config = result.get("config") if isinstance(result, dict) else None
    projects = config.get("projects") if isinstance(config, dict) else None
    trust = projects.get(str(workspace)) if isinstance(projects, dict) else None
    if isinstance(trust, dict):
        level = trust.get("trust_level", trust.get("trustLevel"))
        if level in ("untrusted", "denied"):
            raise Pending("codex_trust_denied")


def _installed_cli(home, deadline):
    from zerospace_codex.active_app import EXPECTED_BUNDLE_ID, EXPECTED_TEAM_ID
    for directory in (home.parent / "Applications", Path("/Applications")):
        for name in ("ChatGPT.app", "Codex.app"):
            bundle = directory / name
            binary = bundle / "Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
            if not binary.is_file():
                continue
            try:
                result = subprocess.run(
                    ["/usr/bin/codesign", "--verify", "--strict", "--requirement",
                     f'identifier "{EXPECTED_BUNDLE_ID}" and anchor apple generic and certificate leaf[subject.OU] = "{EXPECTED_TEAM_ID}"',
                     str(bundle)],
                    stdin=subprocess.DEVNULL, capture_output=True, timeout=max(.01, min(10, deadline - time.monotonic())),
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            if result.returncode == 0:
                return binary
    raise Pending("codex_unavailable")


def open_folder(rpc, workspace, deadline):
    from zerospace_codex.active_app import ActiveAppError, resolve_channel_app
    home = rpc.profile
    # LaunchServices can route a generic app-open request to a different instance.
    # An isolated test explicitly binds both Desktop data and CODEX_HOME.
    desktop = os.environ.get("ZEROSPACE_TEST_CODEX_DESKTOP") if rpc.test else None
    if rpc.test:
        if not desktop or not Path(desktop).is_absolute() or home == (Path.home() / ".codex").resolve():
            raise Pending("codex_test_profile_required")
        binary = _installed_cli(home, deadline)
        bundle = next(parent for parent in reversed(binary.parents) if parent.suffix == ".app")
        command = ["/usr/bin/open", "-n", "--env", f"CODEX_HOME={home}", "--env",
                   f"CODEX_ELECTRON_USER_DATA_PATH={desktop}", "-a", str(bundle), str(workspace),
                   "--args", f"--user-data-dir={desktop}"]
    else:
        try:
            binary = resolve_channel_app(home, deadline=min(deadline, time.monotonic() + 5)).server.executable
        except ActiveAppError as exc:
            if exc.reason in {"context_mismatch", "app_ambiguous"}:
                raise Pending("codex_profile_unverified") from None
            binary = _installed_cli(home, deadline)
        command = [str(binary), "app", str(workspace)]
    try:
        result = subprocess.run(command, env=rpc.environment, stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=max(.01, min(15, deadline - time.monotonic())))
    except (OSError, subprocess.TimeoutExpired):
        raise Pending("codex_open_unconfirmed") from None
    if result.returncode != 0:
        raise Pending("codex_unavailable")


def resolve(rpc, workspace, record):
    deadline = time.monotonic() + WAIT
    if rpc.test and (not os.environ.get("ZEROSPACE_TEST_CODEX_DESKTOP") or rpc.profile == (Path.home() / ".codex").resolve()):
        raise Pending("codex_test_profile_required")
    if record.get("codex_home") and record["codex_home"] != str(rpc.profile):
        raise Pending("codex_profile_unverified")
    opened = False
    reason = "codex_unavailable"
    announced = False
    observed_desktop = False
    while time.monotonic() < deadline:
        # Do not replace a confirmed Desktop observation with a failed probe
        # whose remaining budget cannot cover discovery and account/read.
        if observed_desktop and deadline - time.monotonic() < MIN_READ_BUDGET:
            time.sleep(max(0, deadline - time.monotonic()))
            break
        try:
            with rpc.open_until(deadline) as codex:
                observed_desktop = True
                _trust(codex, workspace, deadline)
                desktop_id, _ = registry(codex.context.codex_home, workspace, deadline)
                if desktop_id:
                    result = codex.call("project/list", {}, deadline=deadline)
                    candidates = _server_projects(result.get("data"), workspace)
                    if candidates:
                        if len(candidates) > 1 and not record.get("desktop_project_id"):
                            current_id, mapping = registry(codex.context.codex_home, workspace, deadline, links=True)
                            if current_id != desktop_id:
                                raise Pending("codex_project_mismatch")
                        else:
                            mapping = {}
                        return desktop_id, select(candidates, desktop_id, mapping, record)
                    reason = "codex_project_not_visible"
                elif record.get("desktop_project_id"):
                    raise Pending("codex_project_mismatch")
                else:
                    reason = "codex_trust_pending"
                    if not announced:
                        rpc.progress(MESSAGES[reason])
                        announced = True
        except Pending as exc:
            if exc.reason in {"codex_trust_denied", "codex_trust_cancelled", "codex_project_ambiguous",
                              "codex_project_mismatch", "codex_profile_unverified", "codex_project_list_unreadable"}:
                raise
            if (observed_desktop and exc.reason in {"codex_starting", "outcome_unknown"}
                    and deadline - time.monotonic() < MIN_READ_BUDGET):
                continue
            reason = "codex_starting" if opened and not observed_desktop and exc.reason == "codex_unavailable" else exc.reason
        if not opened and not record.get("desktop_project_id") and reason in {
            "codex_trust_pending", "codex_unavailable", "codex_starting", "desktop_registry_unreadable"
        }:
            opened = True
            try:
                open_folder(rpc, workspace, deadline)
                if reason == "codex_unavailable":
                    reason = "codex_starting"
            except Pending as exc:
                if exc.reason in {"codex_test_profile_required", "codex_profile_unverified"}:
                    raise
                reason = exc.reason
        time.sleep(max(0, min(0.75, deadline - time.monotonic())))
    if reason == "desktop_registry_busy":
        reason = "desktop_registry_unreadable"
    raise Pending(reason)
