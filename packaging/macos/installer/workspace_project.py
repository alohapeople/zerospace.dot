"""Prepare the user's ZeroSpace project once the application is installed.

One folder, one Codex project, one persistent Zero conversation, pinned a single time. Each
irreversible step is recorded before the next one, so repeating the preparation resumes the
work and never duplicates it. Nothing here runs inside the product replacement transaction.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid

R96_DIRECTORIES = ("Inbox", "Outbox", "Tasks", "Artifacts", ".agents", ".agents/skills")  # what installations before the directory list was recorded already have
DIRECTORIES = (*R96_DIRECTORIES, "Worktrees")  # a directory added here is created once in existing projects, never again
TEMPLATES = ("AGENTS.md", "ONBOARDING.md")
ROLE_TEMPLATES = ("instructions/zero.md", "instructions/task-role.md")
LANGUAGE_LINE = "The user's language is [{code}]."
LOCK_WAIT = 120.0
CALL_WAIT = 40.0
TURN_WAIT = 180.0
ONBOARDING_TURN = "👋 Zero"  # the one first message; AGENTS.md decides what Zero does with it


class Pending(RuntimeError):
    """The application stays installed; the project is not complete for this reason."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class Uncertain(Pending):
    """A request may or may not have been applied; the caller must reconcile, never repeat."""

    def __init__(self):
        super().__init__("outcome_unknown")


def default_control(root):
    """The installed runtime's destination operations, under the installer lock like every other configuration edit."""
    def call(operation, **arguments):
        from . import channel_admin, skills
        from .transaction import TransactionLock, pending_journals
        try:
            with TransactionLock(Path(root).parent):
                if pending_journals(Path(root)) or skills.repair_journal(Path(root)).exists():
                    raise Pending("recovery_required")
                return channel_admin.installed_imessage_control(Path(root), operation, timeout=60.0, overrides=arguments)
        except Pending:
            raise
        except Exception:
            raise Pending("destination_unavailable") from None
    return call


def _lease(control, record):
    """Give the real channels and the mail notices to this Test's Zero. One Test at a time; production values are saved first."""
    result = control("zero-lease", thread_id=record["thread_id"], workspace=record["workspace_root"], instance_id=record["instance_id"])
    if result.get("status") != "LEASED":
        raise Pending(str(result.get("reason") or "cession_refused"))
    record["leased"] = True


def _restore(control, record):
    """Return the destinations to production. Anything but a confirmed return keeps the Test registered."""
    result = control("zero-restore", instance_id=record["instance_id"])
    if result.get("status") not in {"RESTORED", "NO_CESSION", "NOT_OWNER"}:
        raise Pending("production_not_restored")
    record["leased"] = False
    return result


def _bind(control, record):
    """Register Codex without moving another active host or a test cession."""
    result = control("zero-bind", thread_id=record["thread_id"], workspace=record["workspace_root"], host="codex")
    if result.get("status") not in {"BOUND", "UNCHANGED", "LEASED", "INACTIVE"}:
        raise Pending("destination_" + str(result.get("reason") or "not_bound"))
    return result["status"]


def target(test_mode):
    """Production folder, or the explicit Test folder; None when a test did not ask for a project."""
    if not test_mode:
        return Path.home() / "Documents" / "ZeroSpace"
    value = os.environ.get("ZEROSPACE_TEST_WORKSPACE")
    if not value:
        return None
    path = Path(value)
    if not path.is_absolute() or str(path) != os.path.normpath(value) or path == Path(path.anchor):
        raise Pending("workspace_path_invalid")
    return path


def _state(root):
    return Path(root) / "state" / "workspace"


@contextmanager
def _lock(root):
    directory = _state(root)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "project.lock").open("a") as handle:
        os.chmod(handle.name, 0o600)
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Pending("preparation_in_progress") from None
                time.sleep(0.1)
        yield


def _save(root, record):
    path = _state(root) / "project.json"
    fd, temporary = tempfile.mkstemp(prefix=".project-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as file:
            json.dump(record, file, sort_keys=True)
            file.flush()
            os.fsync(file.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _load(root, workspace, test):
    path = _state(root) / "project.json"
    if not path.exists():
        record = {"schema_version": 1, "instance_id": str(uuid.uuid4()), "workspace_root": str(workspace), "test": bool(test),
                  "native_setup": True, "workspace_owned": not workspace.exists(),  # a folder that was already there is never the instance's to delete
                  "directories": list(DIRECTORIES),
                  "project_key": str(uuid.uuid4()), "project_id": None, "thread_attempted": False, "thread_id": None,
                  "settings_ok": False, "pinned": False, "retired": False, "reason": None}
        _save(root, record)
        return record
    try:
        record = json.loads(path.read_text())
        if record["schema_version"] != 1 or not isinstance(record["workspace_root"], str):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        raise Pending("project_record_invalid") from None
    record.setdefault("settings_ok", bool(record.get("thread_id")))  # an existing conversation is never reset
    if record["workspace_root"] != str(workspace) or record["test"] != bool(test):
        raise Pending("workspace_mismatch")  # another folder already owns this instance
    return record


def _structure(workspace):
    """First creation only: the folders that are absent. The instruction documents are written by _sync_instructions."""
    for path in (workspace, *(workspace / name for name in DIRECTORIES)):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise Pending("workspace_conflict")
        path.mkdir(parents=True, exist_ok=True)


def _add_new_directories(workspace, record):
    """An existing project receives only the directories this version declares and the project did not know yet.
    Anything the user removed stays removed; nothing existing is emptied, renamed or replaced."""
    known = record.get("directories")
    if known is None:
        known = list(R96_DIRECTORIES)
    for name in DIRECTORIES:
        if name in known:
            continue
        path = workspace / name
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise Pending("workspace_conflict")
        if path.parent.is_dir():  # the parent was removed by the user: its children are not brought back
            path.mkdir(exist_ok=True)
    record["directories"] = list(DIRECTORIES)


def _link_project_skill(workspace, resources, name):
    source = Path(resources) / "skills" / name
    if not (source / "SKILL.md").is_file():
        return  # A project can also be prepared from an older installation.
    parent = workspace / ".agents" / "skills"
    _safe_directory(parent.parent)
    _safe_directory(parent)
    target = parent / source.name
    try:
        target.symlink_to(source.absolute(), target_is_directory=True)
    except FileExistsError:
        if not target.is_symlink() or target.resolve() != source.resolve():
            raise Pending("workspace_skill_conflict") from None


def _language(root, requested, recorded=None):
    """(code, None) from the selection of this operation, else the persisted one; (None, reason) when there is none.
    The audio language selection is the conversation language by decision of the CEO; nothing is inferred or defaulted."""
    from . import audio_setup
    code = requested
    if code is None:
        try:
            selection = audio_setup.selected_audio(root)
        except (OSError, ValueError):
            return None, "language_invalid"
        code = selection["locale"] if selection is not None else recorded
        if code is None:
            return None, "language_not_selected"
    if (not isinstance(code, str) or not re.fullmatch(r"[A-Za-z]{2,3}(?:[_-][A-Za-z0-9]{2,8})?", code)
            or re.split(r"[_-]", code)[0].lower() not in audio_setup.WHISPER_LANGUAGES):
        return None, "language_invalid"
    return code.replace("-", "_"), None


def _desired(resources, language, names=TEMPLATES):
    """Complete final content of both documents: the clean packaged template, plus for AGENTS.md the generated language
    line as its last line, exactly once. The line comes only from a validated selection, never from earlier document text."""
    desired = {}
    for name in names:
        source = Path(resources) / name
        if source.is_symlink() or not source.is_file() or ("/" in name and source.parent.is_symlink()):
            raise Pending("workspace_templates_missing")
        try:
            text = source.read_text(encoding="utf-8")
        except (OSError, ValueError):
            raise Pending("workspace_templates_missing") from None
        if not text.endswith("\n"):
            text += "\n"
        if name == "AGENTS.md":
            text += LANGUAGE_LINE.format(code=language) + "\n"
        desired[name] = text.encode("utf-8")
    return desired


def _template_hashes(resources, language):
    return {name: hashlib.sha256(data).hexdigest() for name, data in _desired(resources, language).items()}


def remember_installed_templates(root, *, test):
    """Keep the reference for local edits before the update replaces the packaged templates."""
    workspace = target(test)
    if not workspace or not (_state(root) / "project.json").is_file():
        return
    with _lock(root):
        try:
            record = _load(root, workspace, test)
            if not record.get("native_setup") or not record.get("language") or "template_hashes" in record:
                return
            record["template_hashes"] = _template_hashes(root / "app/workspace", record["language"])
        except Pending:
            return  # Without the original templates, leave the workspace documents as found.
        _save(root, record)


def _write_file(path, data, mode, *, exclusive=False):
    fd, temporary = tempfile.mkstemp(prefix=".zerospace-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.chmod(temporary, mode)
        if exclusive:
            try:
                os.link(temporary, path)
            except FileExistsError:
                if path.is_symlink() or not path.is_file():
                    raise Pending("workspace_conflict") from None
                return False
            return True
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _seed_instructions(workspace, resources, language):
    names = (*TEMPLATES, *ROLE_TEMPLATES)
    desired = _desired(resources, language, names)
    directory = workspace / "instructions"
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise Pending("workspace_conflict")
    directory.mkdir(exist_ok=True)
    for name in names:
        path = workspace / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise Pending("workspace_conflict")
    changed = []
    try:
        for name in ("ONBOARDING.md", "AGENTS.md", *ROLE_TEMPLATES):
            path = workspace / name
            if not path.exists() and _write_file(path, desired[name], 0o644, exclusive=True):
                changed.append(name)
    except OSError:
        raise Pending("instructions_incomplete") from None
    return {"changed": changed, "backup": None}


def _sync_instructions(root, workspace, resources, language, *, create_missing, before_write=None, managed=None):
    """Replace only AGENTS.md and ONBOARDING.md at the root of the project, atomically one by one. Every replaced document is
    first copied in full into the installer's backup area and the copy is read back; a failed copy replaces nothing.
    There is no joint transaction: a failure between the two writes is reported and the next run converges.
    A document the user removed from an existing project is not regenerated; only the first creation writes absent ones."""
    current = {}
    for name in TEMPLATES:
        path = workspace / name
        if path.is_symlink() or path.is_dir() or (path.exists() and not path.is_file()):
            raise Pending("workspace_conflict")
        current[name] = path.read_bytes() if path.exists() else None
    desired = _desired(resources, language)
    changed = [name for name in TEMPLATES if current[name] != desired[name] and (current[name] is not None or create_missing)]
    if managed is not None:
        changed = [name for name in changed if current[name] is not None
                   and hashlib.sha256(current[name]).hexdigest() == managed.get(name)]
    if not changed:
        return {"changed": [], "backup": None}
    backup = None
    replaced = [name for name in changed if current[name] is not None]
    try:
        if replaced:
            base = _state(root) / "template-backups"
            base.mkdir(mode=0o700, parents=True, exist_ok=True)
            stamp, number = time.strftime("%Y%m%dT%H%M%S"), 0
            while True:
                backup = base / (stamp if not number else f"{stamp}-{number}")
                try:
                    backup.mkdir(mode=0o700)
                    break
                except FileExistsError:
                    number += 1
            for name in replaced:
                _write_file(backup / name, current[name], 0o600)
                if (backup / name).read_bytes() != current[name]:
                    raise OSError("backup_unverified")
    except OSError:
        raise Pending("instructions_backup_failed") from None
    if before_write:
        before_write(changed)  # the reload requirement is durable before the first document changes
    done = []
    try:
        for name in sorted(changed, key=lambda item: item != "ONBOARDING.md"):  # the procedure first, the document that points to it last
            path = workspace / name
            _write_file(path, desired[name], path.stat().st_mode & 0o777 if path.exists() else 0o644)
            done.append(name)
    except OSError:
        raise Pending("instructions_incomplete") from None
    return {"changed": changed, "backup": str(backup) if backup else None}


def _runtime_path(root):
    site = Path(root) / "app/venv/lib/python3.13/site-packages"
    if site.is_dir() and str(site) not in sys.path:
        sys.path.insert(0, str(site))


class CodexRPC:
    """JSON-RPC over the verified running Codex app-server. Never answers consent requests."""

    def __init__(self, root, codex_home=None, *, test=False, progress=None):
        self.root = Path(root)
        self.profile = Path(codex_home or os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
        self.environment = {**os.environ, "CODEX_HOME": str(self.profile)}
        self.test = test
        self.progress = progress or (lambda message: print(message, file=sys.stderr, flush=True))
        self.process = self.selector = None
        self.context = self.deadline = None
        self.buffer, self.sequence, self.events = b"", 0, []

    def native_project(self, workspace, record):
        from . import desktop_project
        return desktop_project.resolve(self, workspace, record)

    @contextmanager
    def open_until(self, deadline):
        self.deadline = deadline
        try:
            with self as codex:
                yield codex
        finally:
            self.deadline = None

    def __enter__(self):
        self.buffer, self.sequence, self.events = b"", 0, []
        if __package__ == "zerospace_installer" and not (self.root / "config/installed-release.json").is_file():
            from .active_app import ActiveAppError, resolve_channel_app, verify_inspector  # standalone installer before the wheel exists
        else:
            _runtime_path(self.root)
            from zerospace_codex.active_app import ActiveAppError, resolve_channel_app, verify_inspector
        deadline = self.deadline if self.deadline is not None else time.monotonic() + 60
        try:
            self.context = resolve_channel_app(self.profile, deadline=min(deadline, time.monotonic() + 10))
            self.process = subprocess.Popen([str(self.context.server.executable), "app-server"], env=self.environment,
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                            start_new_session=True)
            verify_inspector(self.process.pid, self.context, expected=None, deadline=deadline)
        except ActiveAppError as exc:
            self._stop()
            reason = {"context_unverified": "codex_starting", "discovery_timeout": "codex_starting",
                      "context_mismatch": "codex_profile_unverified", "app_ambiguous": "codex_profile_unverified"}
            # During an isolated first launch the only running process may be the ordinary profile.
            if self.test and exc.reason == "context_mismatch":
                raise Pending("codex_unavailable") from None
            raise Pending(reason.get(exc.reason, "codex_unavailable")) from None
        except OSError:
            self._stop()
            raise Pending("codex_unavailable") from None
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.process.stdout, selectors.EVENT_READ)
        try:
            self.call("initialize", {"clientInfo": {"name": "zerospace_project", "version": "1"},
                                     "capabilities": {"experimentalApi": True}})
            self.process.stdin.write(b'{"method":"initialized"}\n')
            self.process.stdin.flush()
            account = self.call("account/read", {"refreshToken": False})
            if not isinstance(account, dict) or "account" not in account:
                raise Pending("codex_login_unverified")
            if account["account"] is None:
                raise Pending("codex_login_required")
            if not isinstance(account["account"], dict) or account["account"].get("type") not in {"chatgpt", "apiKey"}:
                raise Pending("codex_login_unverified")
            self.chatgpt_plan = account["account"].get("planType") if account["account"]["type"] == "chatgpt" else None
        except BaseException:
            self._stop()
            raise
        return self

    def _next(self, deadline):
        try:
            while b"\n" not in self.buffer:
                if time.monotonic() >= deadline:
                    raise Uncertain()
                if not self.selector.select(max(0, min(1, deadline - time.monotonic()))):
                    continue
                chunk = os.read(self.process.stdout.fileno(), 65536)
                if not chunk or len(self.buffer) > 4 * 1024 * 1024:
                    raise Uncertain()
                self.buffer += chunk
            line, self.buffer = self.buffer.split(b"\n", 1)
            value = json.loads(line)
        except (BrokenPipeError, OSError, ValueError):
            raise Uncertain() from None
        if not isinstance(value, dict):
            raise Uncertain()
        if "method" in value and "id" in value:
            raise Pending("consent_required")  # never answer consent requests on the user's behalf
        return value

    def call(self, method, params, *, deadline=None):
        self.sequence += 1
        identifier = self.sequence
        try:
            self.process.stdin.write((json.dumps({"id": identifier, "method": method, "params": params}) + "\n").encode())
            self.process.stdin.flush()
        except (BrokenPipeError, OSError):
            raise Uncertain() from None
        deadline = min(bound for bound in (time.monotonic() + CALL_WAIT, self.deadline, deadline) if bound is not None)
        while True:
            value = self._next(deadline)
            if value.get("id") == identifier and "method" not in value:
                if "error" in value:
                    raise Pending("codex_rejected")  # an error response means the request was not applied
                return value["result"]
            self.events.append(value)
            del self.events[:-4096]

    def wait_turn(self, turn_id):
        deadline = time.monotonic() + TURN_WAIT
        while True:
            for event in self.events:
                turn = (event.get("params") or {}).get("turn") or {}
                if event.get("method") == "turn/completed" and turn.get("id") == turn_id:
                    return turn
            self.events.append(self._next(deadline))

    def _stop(self):
        if self.process is None:
            return
        try:
            if self.process.stdin:
                self.process.stdin.close()
            delay = 0.1 if self.deadline is not None else 5
            try:
                self.process.wait(timeout=delay)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                try:
                    self.process.wait(timeout=delay)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=delay)
        finally:
            if self.selector is not None:
                self.selector.close()
            if self.process.stdout:
                self.process.stdout.close()
            self.process = self.selector = None

    def __exit__(self, *args):
        self._stop()


def _verify_thread(response, workspace, project_id):
    thread = response.get("thread", {})
    sandbox = response.get("sandbox") or {}
    if thread.get("cwd") != str(workspace) or thread.get("projectId") != project_id:
        raise Pending("thread_mismatch")
    if response.get("approvalPolicy") != "never" or sandbox.get("type") != "dangerFullAccess":
        raise Pending("thread_permissions_mismatch")
    return thread


ROLES = ("zero", "task_manager")
REASONING = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
ROLE_KEYS = ("thread_id", "model", "reasoning", "sandbox", "approval_policy")
TM_TURN = "🧭 Task Manager"  # the one first message of the Task Manager conversation


def _toml_value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, dict):
        return '{' + ', '.join(f'{json.dumps(key)} = {_toml_value(item)}' for key, item in value.items()) + '}'
    if isinstance(value, list):
        return '[' + ', '.join(_toml_value(item) for item in value) + ']'
    return json.dumps(value, ensure_ascii=False)


def _write_agents(path, tables):
    """Canonical rewrite of the shared agent configuration; every table and key it read is written back."""
    lines = ["# Agents of this installation. Each section holds the settings of one independent conversation.",
             "# thread_id is filled in locally by the installer and is kept on updates. model and reasoning apply to the next turn",
             "# of the same conversation after an update. sandbox and approval_policy are verified when the conversation is created.", ""]
    def key(value):
        return value if re.fullmatch(r'[A-Za-z0-9_-]+', value) else json.dumps(value)

    def emit(names, table):
        lines.append('[' + '.'.join(key(name) for name in names) + ']')
        lines.extend(f'{key(name)} = {_toml_value(value)}' for name, value in table.items() if not isinstance(value, dict))
        lines.append("")
        for name, value in table.items():
            if isinstance(value, dict):
                emit([*names, name], value)

    for name, table in tables.items():
        emit([name], table)
    rendered = '\n'.join(lines)
    if tomllib.loads(rendered) != tables:
        raise Pending('zero_config_projection_mismatch')
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".zero-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as file:
            file.write(rendered)
            file.flush()
            os.fsync(file.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def agent_settings(root, resources, *, store=None, record=None):
    """The shared agent configuration <root>/config/zero.toml: a [zero] and a [task_manager] section with thread_id, model,
    reasoning, sandbox and approval_policy. Created from the packaged template when absent. An earlier flat file (model and
    reasoning only) becomes the [zero] section and gains the packaged [task_manager] one. Local thread IDs are never taken
    from the template and never removed. Invalid values are refused; nothing falls back silently. store={role: id} records IDs."""
    path = Path(root) / "config" / "zero.toml"
    source = Path(resources) / "zero.toml"
    try:
        template = tomllib.loads(source.read_text())
    except (OSError, ValueError):
        raise Pending("workspace_templates_missing") from None
    try:
        current = tomllib.loads(path.read_text()) if path.exists() else None
    except (OSError, ValueError):
        raise Pending("zero_config_invalid") from None
    tables, dirty = {}, False
    if current is None:
        tables, dirty = {name: dict(template[name]) for name in ROLES}, True
    elif "zero" not in current and set(current) == {"model", "reasoning"}:
        tables = {"zero": {**template["zero"], **current}, "task_manager": dict(template["task_manager"])}
        dirty = True
    else:
        tables = {name: (dict(value) if isinstance(value, dict) else value) for name, value in current.items()}
        if set(tables) - set(ROLES) and any(not isinstance(v, dict) for v in tables.values()):
            raise Pending("zero_config_invalid")
        for name in ROLES:
            if name not in tables:
                tables[name], dirty = dict(template[name]), True
    for name in ROLES:
        table = tables[name]
        if not isinstance(table, dict):
            raise Pending("zero_config_invalid")
        for key in ROLE_KEYS:
            if key not in table:
                table[key], dirty = template[name][key], True
        if not all(isinstance(table[k], str) for k in ROLE_KEYS):
            raise Pending("zero_config_invalid")
        if (not table["model"].strip() or table["reasoning"] not in REASONING or table["sandbox"] != "danger-full-access"
                or table["approval_policy"] != "never"):
            raise Pending("zero_config_invalid")
    if record is not None:
        # An authorized change of the distributed defaults reaches a section that still carries the earlier distributed values;
        # a section the user changed keeps its values. The record holds the defaults last distributed, nothing else.
        seen = record.setdefault("agent_defaults", {})
        for name in ROLES:
            distributed = {k: template[name][k] for k in ("model", "reasoning")}
            earlier = seen.get(name)
            if earlier is not None and earlier != distributed and {k: tables[name][k] for k in ("model", "reasoning")} == earlier:
                tables[name].update(distributed)
                dirty = True
            seen[name] = distributed
    for role, thread_id in (store or {}).items():
        if tables[role]["thread_id"] not in ("", thread_id):
            raise Pending("agent_identity_conflict")  # an ID already recorded is never replaced
        if tables[role]["thread_id"] != thread_id:
            tables[role]["thread_id"], dirty = thread_id, True
    if dirty:
        _write_agents(path, tables)
    return tables


def forget_thread_ids(root):
    """Uninstallation archived the conversations: their IDs leave the shared configuration; models, reasoning and every other value stay."""
    path = Path(root) / "config" / "zero.toml"
    try:
        tables = tomllib.loads(path.read_text())
    except (OSError, ValueError):
        return
    changed = False
    for name in ROLES:
        if isinstance(tables.get(name), dict) and tables[name].get("thread_id"):
            tables[name]["thread_id"], changed = "", True
    if changed:
        _write_agents(path, tables)


def zero_settings(root, resources):
    """Model and reasoning for new Zero conversations."""
    zero = agent_settings(root, resources)["zero"]
    return zero["model"], zero["reasoning"]


def visible_names(workspace, test):
    """(project, conversation) as the user sees them; independent of the folder name and path."""
    if not test:
        return "Zerospace", "🌑 Zero"
    suffix = workspace.name.removeprefix("ZeroSpace ")  # "ZeroSpace Test 21" -> "Test 21"
    return f"Zerospace {suffix}", f"🌑 Zero {suffix}"


def _verify_settings(codex, thread_id, model, effort):
    thread = codex.call("thread/read", {"threadId": thread_id, "includeTurns": False})["thread"]
    if thread.get("model") != model or thread.get("reasoningEffort") != effort:
        raise Pending("thread_settings_mismatch")  # what is effective, not what was sent


def _onboarding_turn(codex, record, model, effort, root, holder=None, thread_id=None, text=None):
    """The single onboarding turn. It also persists the model and reasoning of zero.toml: Codex keeps them only once a
    conversation has a turn, and an empty one forgets them when reopened. It is the last provisioning step and never
    repeats; every state is recorded before the next step so a lost answer is reconciled, not resent."""
    holder = record if holder is None else holder
    thread_id = thread_id or record["thread_id"]
    text = text or ONBOARDING_TURN
    state = holder.get("prep_state")
    if state in ("attempted", "started"):
        turns = codex.call("thread/read", {"threadId": thread_id, "includeTurns": True})["thread"].get("turns") or []
        # the conversation had no turns before ours, so a turn found here is ours
        mine = [t for t in turns if t.get("id") == holder.get("prep_turn")] if state == "started" else turns
        if len(mine) > 1:
            raise Pending("outcome_unknown")
        if not mine:
            raise Pending("outcome_unknown")  # an empty read does not prove the request never ran: never resend
        else:
            holder["prep_turn"], status = mine[0]["id"], mine[0].get("status")
            holder["prep_state"] = state = "completed" if status == "completed" else "failed" if status in ("failed", "interrupted") else "started"
            _save(root, record)
            if state == "started":
                raise Pending("outcome_unknown")  # still running
    if state == "failed":
        raise Pending("preparation_turn_failed")
    if state != "completed":
        holder["prep_state"] = "attempted"
        _save(root, record)  # before the request
        try:
            turn = codex.call("turn/start", {"threadId": thread_id, "model": model, "effort": effort,
                                             "input": [{"type": "text", "text": text}]})["turn"]
        except Pending as exc:
            if exc.reason == "codex_rejected":  # a rejection proves nothing ran
                holder["prep_state"] = None
                _save(root, record)
            raise
        holder["prep_turn"], holder["prep_state"] = turn["id"], "started"
        _save(root, record)
        done = codex.wait_turn(turn["id"]).get("status") == "completed"
        holder["prep_state"] = "completed" if done else "failed"
        _save(root, record)
        if not done:
            raise Pending("preparation_turn_failed")


def _greeting_pending(holder):
    return not holder.get("settings_ok") and holder.get("prep_state") not in {"attempted", "started", "completed", "failed"}


def needs_gateway_for_preparation(record):
    return _greeting_pending(record) or _greeting_pending(record.get("task_manager") or {})


def _gateway_gate(root, record, gateway):
    gateway = gateway or {}
    picker = gateway.get("picker") or {}
    state = gateway.get("restart_required")
    if state is True:
        record["gateway_restart_pending"] = True
        if picker.get("desktop"):
            record["gateway_desktop"] = picker["desktop"]
        _save(root, record)
        raise Pending("codex_restart_required")
    if record.get("gateway_restart_pending"):
        desktop = picker.get("desktop")
        if (state is not False or not desktop or desktop == record.get("gateway_desktop")
                or picker.get("route") not in {"own", "native", "disabled"}):
            raise Pending("codex_reload_unverified")
        record.pop("gateway_desktop", None)
        record.pop("gateway_restart_pending")
        _save(root, record)
    if gateway:
        status = gateway.get("status")
        if status == "disabled":
            return  # the explicit opt-out keeps direct Codex and the common AGENTS.md
        if status in {"inactive", "conflict", "codex_absent", "prepared"} and not gateway.get("profile_routed"):
            raise Pending("codex_harness_unavailable")
        if state is None:
            raise Pending("codex_reload_unverified")


def _codex(root, workspace, record, rpc, resources, control=None, gateway=None):
    _, thread_name = visible_names(workspace, record["test"])
    model, effort = zero_settings(root, resources) if not record["settings_ok"] else (None, None)
    if not record["thread_id"]:
        desktop_id, project_id = rpc.native_project(workspace, record)
        if record["thread_attempted"] and record.get("project_id") != project_id:
            raise Pending("codex_project_mismatch")
        record.update(desktop_project_id=desktop_id, project_id=project_id, project_owned=False,
                      codex_home=str(rpc.profile))
        _save(root, record)
    if _greeting_pending(record):
        _gateway_gate(root, record, gateway)
    with rpc as codex:
        if not record["thread_id"]:
            if record["thread_attempted"]:  # a previous start may have succeeded: adopt rather than duplicate
                found = codex.call("thread/list", {"projectId": record["project_id"], "cwd": str(workspace), "archived": False})["data"]
                if len(found) > 1:
                    raise Pending("thread_ambiguous")
                if not found:
                    # Codex does not list a conversation with no turns and no section, so a lost answer cannot be
                    # disproved. Never start another one blindly; keep the state for a human decision.
                    raise Pending("outcome_unknown")
                record["thread_id"] = found[0]["id"]
                _save(root, record)
        if not record["thread_id"]:
            record["thread_attempted"] = True
            _save(root, record)  # before the request
            try:
                response = codex.call("thread/start", {"cwd": str(workspace), "projectId": record["project_id"], "ephemeral": False,
                                                       "model": model, "config": {"model_reasoning_effort": effort},
                                                       "sandbox": "danger-full-access", "approvalPolicy": "never"})
            except Pending as exc:
                if exc.reason == "codex_rejected":  # a rejection proves nothing was started
                    record["thread_attempted"] = False
                    _save(root, record)
                raise
            record["thread_id"] = response["thread"]["id"]  # keep the identity even if what came back is not acceptable
            _save(root, record)
            _verify_thread(response, workspace, record["project_id"])
        else:
            _verify_thread(codex.call("thread/resume", {"threadId": record["thread_id"]}), workspace, record["project_id"])
        if not record.get("named"):
            codex.call("thread/name/set", {"threadId": record["thread_id"], "name": thread_name})  # only once: later renames are the user's
            record["named"] = True
            _save(root, record)
        if not record["pinned"]:
            sections = codex.call("threadSection/list", {})["data"]
            pinned = [s["id"] for s in sections if s.get("name") == "Pinned"]
            if len(pinned) != 1:
                raise Pending("pin_section_unavailable")
            codex.call("thread/section/move", {"threadId": record["thread_id"], "sectionId": pinned[0]})
            section = codex.call("thread/read", {"threadId": record["thread_id"], "includeTurns": False})["thread"].get("section")
            if not isinstance(section, dict) or section.get("id") != pinned[0]:
                raise Pending("pin_readback_unavailable")
            record["pinned"] = True
            _save(root, record)
        if not record["settings_ok"]:
            # Last step: files, config, project, conversation, name and pin are all in place.
            if record["test"] and record.get("lease_root") and not record.get("leased"):
                _save(root, record)  # the cession is named before it is requested: a lost answer is reconciled with the production record
                _lease(control or default_control(record["lease_root"]), record)  # the Test takes the channels before its own first message
                _save(root, record)
            elif not record["test"] and not record.get("destination_bound"):
                # The destinations are registered before the first message, so nothing the greeting triggers can reach another Zero.
                if _bind(control or default_control(root), record) in {"BOUND", "UNCHANGED"}:
                    record["destination_bound"] = True
                    _save(root, record)
            _onboarding_turn(codex, record, model, effort, root)
    if not record["settings_ok"]:
        with rpc as reopened:  # a new session: what is persisted, not what this one remembers
            _verify_settings(reopened, record["thread_id"], model, effort)
        record["settings_ok"] = True
        _save(root, record)


def _read_manager(codex, holder, workspace, project_id):
    """Read-only identity check of a Task Manager that is already prepared. A second writing session on a conversation that
    Codex Desktop has open can be refused, so an update never resumes, starts, renames or messages it."""
    thread = codex.call("thread/read", {"threadId": holder["thread_id"], "includeTurns": False})["thread"]
    if thread.get("cwd") != str(workspace) or thread.get("projectId") != project_id:
        raise Pending("thread_mismatch")
    return thread


def _task_manager(root, workspace, record, rpc, resources, gateway=None):
    """The Task Manager: an independent conversation in the same project as Zero. Created once, its ID recorded before anything
    else is done with it, never replaced when it is merely unreachable. Model and reasoning come from [task_manager] in the shared
    configuration. A prepared manager is only read during an update; a changed model or reasoning is kept in the file and reaches
    the manager with its next real message (the common circuit supplies them on each send)."""
    holder = record.setdefault("task_manager", {})
    if _greeting_pending(holder):
        _gateway_gate(root, record, gateway)
    tables = agent_settings(root, resources, record=record,
                            store={"zero": record["thread_id"], **({"task_manager": holder["thread_id"]} if holder.get("thread_id") else {})})
    settings = tables["task_manager"]
    model, effort = settings["model"], settings["reasoning"]
    if not holder.get("thread_id") and settings["thread_id"]:
        holder["thread_id"] = settings["thread_id"]  # a recorded identity is adopted, never replaced by a new conversation
        _save(root, record)
    _, thread_name = visible_names(workspace, record["test"])
    name = thread_name.replace("🌑 Zero", "🧭 Task Manager")
    with rpc as codex:
        if not holder.get("thread_id"):
            if holder.get("thread_attempted"):
                # Nothing identifies a conversation as ours when the answer was lost, so none is adopted, renamed or initialized:
                # another conversation of the project proves nothing. A human decision (or a recorded ID) resolves it.
                raise Pending("outcome_unknown")
            else:
                holder["thread_attempted"] = True
                _save(root, record)  # before the request
                try:
                    response = codex.call("thread/start", {"cwd": str(workspace), "projectId": record["project_id"], "ephemeral": False,
                                                           "model": model, "config": {"model_reasoning_effort": effort},
                                                           "sandbox": settings["sandbox"], "approvalPolicy": settings["approval_policy"]})
                except Pending as exc:
                    if exc.reason == "codex_rejected":
                        holder["thread_attempted"] = False
                        _save(root, record)
                    raise
                holder["thread_id"] = response["thread"]["id"]  # kept even if the answer is not acceptable
                _save(root, record)
                agent_settings(root, resources, store={"task_manager": holder["thread_id"]})
                _verify_thread(response, workspace, record["project_id"])
        elif holder.get("settings_ok"):
            prepared = _read_manager(codex, holder, workspace, record["project_id"])
        else:  # the initial preparation was interrupted: its planned recovery continues
            _verify_thread(codex.call("thread/resume", {"threadId": holder["thread_id"]}), workspace, record["project_id"])
        agent_settings(root, resources, store={"task_manager": holder["thread_id"]})
        if not holder.get("named") and not holder.get("settings_ok"):
            codex.call("thread/name/set", {"threadId": holder["thread_id"], "name": name})
            holder["named"] = True
            _save(root, record)
        if not holder.get("settings_ok"):
            _onboarding_turn(codex, record, model, effort, root, holder=holder, thread_id=holder["thread_id"], text=TM_TURN)
        else:
            if (prepared.get("model"), prepared.get("reasoningEffort")) != (model, effort):
                holder["settings_deferred"] = True  # configured values differ from the persisted ones: they apply with the next real send
            else:
                holder.pop("settings_deferred", None)
            _save(root, record)
            return
    with rpc as reopened:
        _verify_settings(reopened, holder["thread_id"], model, effort)
    holder["settings_ok"] = True
    _save(root, record)


def _summary(record, status, **extra):
    return {"status": status, "workspace": record["workspace_root"], "project_id": record["project_id"],
            "thread_id": record["thread_id"], "pinned": record["pinned"], "reason": record["reason"],
            "task_manager": (record.get("task_manager") or {}).get("thread_id"),
            **({"desktop_project_id": record["desktop_project_id"], "project_owned": record["project_owned"]}
               if record.get("desktop_project_id") else {}), **extra}


def _reason(exc):
    return exc.reason if isinstance(exc, Pending) else "workspace_io_error"


def _verify_existing(rpc, record):
    """Read-only look at a finished project. It never wakes the conversation and never repairs anything:
    what the user archived, unpinned or removed afterwards is theirs."""
    try:
        with rpc as codex:
            if record["project_id"] not in [p["id"] for p in codex.call("project/list", {})["data"]]:
                return "project_removed"
            archived = codex.call("thread/list", {"archived": True, "projectId": record["project_id"]})["data"]
            if record["thread_id"] in [t["id"] for t in archived]:
                return "thread_archived"
            thread = codex.call("thread/read", {"threadId": record["thread_id"], "includeTurns": False})["thread"]
            if thread.get("cwd") != record["workspace_root"] or thread.get("projectId") != record["project_id"]:
                return "thread_mismatch"
            return "confirmed"  # pin, archive and removal stay as the user left them
    except Pending:
        return "not_verified"  # Codex unreachable or unclear: the installation does not depend on it


def prepare(root, workspace, resources, *, test, rpc=None, control=None, lease_root=None, locale=None, codex=True, gateway=None, progress=None, repair_workspace=False):
    """Complete or resume the project. Expected conditions are returned, never raised."""
    workspace = Path(workspace)
    info = {}
    try:
        if not workspace.is_absolute() or workspace.is_symlink():
            raise Pending("workspace_conflict")
        workspace = workspace.resolve()
        with _lock(root):
            record = _load(root, workspace, test)
            if test and lease_root and record.get("leased") and record.get("lease_root") != str(lease_root):
                return _summary(record, "PENDING", verification="production_root_conflict")
            if test and lease_root and not record.get("leased"):
                record["lease_root"] = str(lease_root)  # where this Test takes the channels from; production is untouched until then
            try:
                if record["retired"]:
                    raise Pending("retired")
                language, language_reason = _language(root, locale, record.get("language"))
                info["language"] = language if language else language_reason
                if language is None:  # no valid selection: no folder, document or conversation is touched
                    info["instructions"] = {"changed": [], "backup": None, "restart": None, "pending": language_reason}
                    raise Pending(language_reason)
                existing_thread = bool(record["thread_id"])
                legacy = bool(record.get("structure_created") or record["thread_id"])  # a project made before the creation of the documents was recorded
                if record.get("structure_created") or record["thread_id"]:
                    if not workspace.exists():
                        if not repair_workspace:
                            raise Pending("workspace_missing")
                        from .transaction import publish_missing
                        workspace.parent.mkdir(parents=True, exist_ok=True)
                        with tempfile.TemporaryDirectory(dir=workspace.parent) as scratch:
                            staged = Path(scratch) / workspace.name
                            _structure(staged)
                            _seed_instructions(staged, resources, language)
                            publish_missing(staged, workspace)
                    _safe_directory(workspace)
                    _add_new_directories(workspace, record)
                    _save(root, record)
                else:
                    _structure(workspace)
                    record["structure_created"] = True
                    record["directories"] = list(DIRECTORIES)
                    _save(root, record)
                from .memory_workspace import provision
                provision(root, workspace)
                for name in ("zerospace-task-to-skill", "zerospace-memory", "zerospace-relay"):
                    _link_project_skill(workspace, resources, name)
                def mark_reload(changed):
                    if existing_thread and not record["test"]:
                        record.update(reload_pending=True)  # durable before the first document changes; cleared only when a new session is shown
                        _save(root, record)

                native_setup = record.get("native_setup")
                if not existing_thread:
                    if not record.get("settings_ok"):
                        changes = _seed_instructions(workspace, resources, language)
                    else:
                        changes = {"changed": [], "backup": None}
                else:
                    changes = _sync_instructions(root, workspace, resources, language, create_missing=not record.get("instructions_created", legacy),
                                                 before_write=mark_reload,
                                                 managed=record.get("template_hashes", {}) if native_setup else None)
                if native_setup:
                    shipped = _template_hashes(resources, language)
                    if record.get("template_hashes") != shipped:
                        record["template_hashes"] = shipped
                        _save(root, record)
                if not record.get("instructions_created") or record.get("language") != language:
                    record.update(instructions_created=True, language=language)
                    _save(root, record)
                info["instructions"] = {**changes, "restart": None}
                if record.get("reload_pending") and existing_thread and not record["test"]:
                    # Pending until a new session is shown. The installer never closes or opens Codex: the user restarts it manually.
                    # Older state (reload_quit_issued, restart.outcome) is neither proof of a reload nor an order to close anything.
                    info["instructions"]["reload"] = "pending_unconfirmed"
                    if not os.environ.get("ZEROSPACE_UPDATE_ATTEMPT"):
                        info["instructions"].update(restart="manual", message="Restart Codex manually to load the updated instructions")
                if not codex:
                    agent_settings(root, resources)
                    return _summary(record, "READY", **info)
                if record["project_id"] and record["thread_id"] and record.get("named") and record["pinned"] and record["settings_ok"]:
                    # Preserved as the user left it; report whether it can still be confirmed, never recreate it.
                    rpc = rpc or CodexRPC(root, test=test, progress=progress)
                    if record.get("codex_home") and str(rpc.profile) != record["codex_home"]:
                        raise Pending("codex_profile_unverified")
                    verification = _verify_existing(rpc, record)
                    if verification != "confirmed":  # READY only with a current confirmation
                        record["reason"] = verification
                        _save(root, record)
                        return _summary(record, "PRESERVED", verification=verification, **info)
                    record["reason"] = None
                    _save(root, record)
                    destination = None
                    if record["test"] and lease_root:
                        _lease(control or default_control(lease_root), record)
                        _save(root, record)
                        destination = "LEASED"
                    if not record["test"]:
                        # An update confirms that the channels still go to this installation's Zero, and corrects an old reference.
                        destination = _bind(control or default_control(root), record)
                        record["destination_bound"] = bool(record.get("destination_bound")) or destination in {"BOUND", "UNCHANGED"}
                        _save(root, record)
                    _task_manager(root, workspace, record, rpc, resources, gateway)
                    return _summary(record, "READY", verification=verification, **info, **({"destination": destination} if destination else {}))
                rpc = rpc or CodexRPC(root, test=test, progress=progress)
                _codex(root, workspace, record, rpc, resources, control, gateway)
                record["reason"] = None
                _save(root, record)
                _task_manager(root, workspace, record, rpc, resources, gateway)
                return _summary(record, "READY", verification="confirmed", **info)
            except (Pending, OSError) as exc:
                record["reason"] = _reason(exc)  # saved while still holding the lock
                _save(root, record)
                if info.get("instructions"):
                    info["instructions"] = {**info["instructions"], "restart": None}  # a failed preparation carries no restart notice
                from .desktop_project import MESSAGES
                if record["reason"] in MESSAGES:
                    info["message"] = MESSAGES[record["reason"]]
                return _summary(record, "PENDING", **info)
    except (Pending, OSError) as exc:
        return {"status": "PENDING", "workspace": str(workspace), "reason": _reason(exc)}


def _safe_directory(path):
    if path.is_symlink() or not path.is_dir():
        raise Pending("workspace_conflict")


def refresh_templates(root, workspace, resources):
    """Test instances only: replace the templates with the packaged ones, keeping the previous copies outside the folder."""
    workspace = Path(workspace)
    try:
        with _lock(root):
            record = _load(root, workspace, True)
            _safe_directory(workspace)
            stamp = time.strftime("%Y%m%dT%H%M%S")
            backup = _state(root) / "template-backups" / stamp
            for name in TEMPLATES:
                current, packaged = workspace / name, Path(resources) / name
                if current.is_symlink() or current.is_dir() or not packaged.is_file():
                    raise Pending("workspace_conflict")
                if current.exists():
                    backup.mkdir(mode=0o700, parents=True, exist_ok=True)
                    shutil.copyfile(current, backup / name)
                shutil.copyfile(packaged, current)
            return {"status": "TEMPLATES_REPLACED", "backup": str(backup) if backup.exists() else None, "instance_id": record["instance_id"]}
    except (Pending, OSError) as exc:
        return {"status": "PENDING", "reason": _reason(exc)}


def restore(root, workspace, *, control=None):
    """Give the channels back to production without retiring the Test."""
    workspace = Path(workspace)
    try:
        with _lock(root):
            record = _load(root, workspace, True)
            if not record.get("lease_root"):
                return {"status": "NO_CESSION"}
            try:
                result = _restore(control or default_control(record["lease_root"]), record)
            except Pending as exc:
                record["reason"] = exc.reason
                _save(root, record)
                return {"status": "PENDING", "reason": exc.reason}
            _save(root, record)
            return {"status": "RESTORED", **{k: v for k, v in result.items() if k in {"superseded", "service_flags_changed_meanwhile"}}}
    except (Pending, OSError) as exc:
        return {"status": "PENDING", "reason": _reason(exc)}


def retire_installation(root, *, rpc=None, control=None):
    """Uninstallation: remove the project and the conversation this installation registered, keep every document.
    Only the recorded identities are touched, and only after they are confirmed to be the ones registered. A Test
    gives the real channels back to production first. The record is reset so that a later installation registers
    the preserved folder again; an archived conversation is not reused."""
    path = _state(root) / "project.json"
    if not path.exists():
        return {"status": "NO_REGISTRATION"}
    try:
        with _lock(root):
            try:
                record = json.loads(path.read_text())
                workspace = Path(record["workspace_root"])
                record = _load(root, workspace, bool(record["test"]))
            except (OSError, ValueError, KeyError, TypeError):
                return {"status": "REFUSED", "reason": "project_record_invalid"}
            except Pending as exc:
                return {"status": "REFUSED", "reason": exc.reason}
            if record["retired"]:
                return {"status": "NO_REGISTRATION", "reason": "retired"}
            if not (record.get("project_id") or record.get("thread_id")):
                return {"status": "NO_REGISTRATION"}
            try:
                if record.get("lease_root"):
                    lease_root = Path(record["lease_root"])
                    restore = control or default_control(lease_root)
                    if control is None and lease_root.parent.resolve() != Path(root).parent.resolve():
                        # Production has its own install lock when a separate Test returns its channels.
                        from contextvars import Context
                        Context().run(_restore, restore, record)
                    else:
                        _restore(restore, record)
                    _save(root, record)
                with (rpc or CodexRPC(root)) as codex:
                    if record["project_id"] and record["project_id"] not in [p["id"] for p in codex.call("project/list", {})["data"]]:
                        record["project_deleted"] = True  # the user already removed it
                    if record["thread_id"] and not record.get("thread_archived"):
                        thread = codex.call("thread/read", {"threadId": record["thread_id"], "includeTurns": False})["thread"]
                        if thread.get("cwd") != record["workspace_root"] or thread.get("projectId") != record["project_id"]:
                            raise Pending("identity_unconfirmed")  # not the conversation this installation registered
                        if record["pinned"]:
                            codex.call("thread/section/move", {"threadId": record["thread_id"], "sectionId": None})
                            record["pinned"] = False
                            _save(root, record)
                        codex.call("thread/archive", {"threadId": record["thread_id"]})
                        record["thread_archived"] = True
                        _save(root, record)
                    manager = record.get("task_manager") or {}
                    if manager.get("thread_id") and not manager.get("archived"):
                        thread = codex.call("thread/read", {"threadId": manager["thread_id"], "includeTurns": False})["thread"]
                        if thread.get("cwd") != record["workspace_root"] or thread.get("projectId") != record["project_id"]:
                            raise Pending("identity_unconfirmed")
                        codex.call("thread/archive", {"threadId": manager["thread_id"]})
                        manager["archived"] = True
                        _save(root, record)
                    if record["project_id"] and not record.get("project_deleted"):
                        if record.get("project_owned") is True:  # a project that was already there is not ours to delete
                            codex.call("project/delete", {"projectId": record["project_id"]})
                        record["project_deleted"] = True
                        _save(root, record)
                forget_thread_ids(root)
                retired = {"project_id": record["project_id"], "thread_id": record["thread_id"], "archived": bool(record.get("thread_archived")),
                           "task_manager_thread_id": manager.get("thread_id"),
                           "project_kept": record.get("project_owned") is False}
                kept = {key: record[key] for key in ("instance_id", "schema_version", "workspace_root", "test", "workspace_owned")}
                kept["structure_created"] = True  # the preserved documents are the user's now: a later installation registers them, not regenerates them
                kept.update(previous_registrations=[*record.get("previous_registrations", []), retired], lease_root=record.get("lease_root"),
                            project_key=str(uuid.uuid4()), project_id=None, thread_attempted=False, thread_id=None, settings_ok=False,
                            pinned=False, retired=False, reason=None)
                _save(root, kept)
                return {"status": "RETIRED_REGISTRATIONS", "instance_id": record["instance_id"], "documents_kept": True, **retired}
            except (Pending, OSError) as exc:  # uncertain, rejected or unwritable: stop and keep the evidence
                record["reason"] = _reason(exc)
                _save(root, record)
                return {"status": "PENDING", "reason": record["reason"], "instance_id": record["instance_id"]}
    except (Pending, OSError) as exc:
        return {"status": "PENDING", "reason": _reason(exc)}


def retire(root, workspace, *, documents=None, rpc=None, control=None):
    """Remove one registered Test instance: unpin, archive the conversation, delete the project, then its folder."""
    workspace = Path(workspace)
    documents = Path(documents) if documents else Path.home() / "Documents"
    if not (_state(root) / "project.json").exists():
        return {"status": "REFUSED", "reason": "identity_unknown"}
    try:
        with _lock(root):
            try:
                record = _load(root, workspace, True)
            except Pending as exc:
                return {"status": "REFUSED", "reason": exc.reason}
            test_name = workspace.name == "ZeroSpace Test" or workspace.name.startswith("ZeroSpace Test ")
            if (not test_name or workspace.parent != documents or workspace.is_symlink()
                    or record["workspace_root"] != str(workspace)):
                return {"status": "REFUSED", "reason": "identity_unconfirmed"}
            if record["retired"]:
                return {"status": "RETIRED", "already": True, "instance_id": record["instance_id"]}
            try:
                if record.get("lease_root"):  # production recovers the channels before anything of the Test is removed
                    _restore(control or default_control(record["lease_root"]), record)
                    _save(root, record)
                if record.get("project_id") or record.get("thread_id"):
                    with (rpc or CodexRPC(root)) as codex:
                        if record["thread_id"] and not record.get("thread_archived"):
                            if record["pinned"]:
                                codex.call("thread/section/move", {"threadId": record["thread_id"], "sectionId": None})
                                record["pinned"] = False
                                _save(root, record)
                            codex.call("thread/archive", {"threadId": record["thread_id"]})
                            record["thread_archived"] = True
                            _save(root, record)
                        manager = record.get("task_manager") or {}
                        if manager.get("thread_id") and not manager.get("archived"):
                            thread = codex.call("thread/read", {"threadId": manager["thread_id"], "includeTurns": False})["thread"]
                            if thread.get("cwd") != record["workspace_root"] or thread.get("projectId") != record["project_id"]:
                                raise Pending("identity_unconfirmed")  # not the conversation this installation registered
                            codex.call("thread/archive", {"threadId": manager["thread_id"]})
                            manager["archived"] = True
                            _save(root, record)
                        if record["project_id"] and not record.get("project_deleted"):
                            if record.get("project_owned") is True:  # a project that was already there is not ours to delete
                                codex.call("project/delete", {"projectId": record["project_id"]})
                            record["project_deleted"] = True
                            _save(root, record)
                forget_thread_ids(root)  # only after the retirement is accredited; models and every other setting stay
                kept = None
                if workspace.exists():
                    if record.get("workspace_owned") is True:
                        shutil.rmtree(workspace)
                    else:
                        kept = "preexisting_folder"  # removing it needs an explicit decision
                record["retired"] = True
                record["reason"] = None
                _save(root, record)
                return {"status": "RETIRED", "instance_id": record["instance_id"], **({"folder_kept": kept} if kept else {}),
                        **({"project_kept": True} if record.get("project_owned") is False else {})}
            except (Pending, OSError) as exc:  # uncertain, rejected or unwritable: stop and keep the evidence
                record["reason"] = _reason(exc)
                _save(root, record)
                return {"status": "PENDING", "reason": record["reason"], "instance_id": record["instance_id"]}
    except (Pending, OSError) as exc:
        return {"status": "PENDING", "reason": _reason(exc)}


def main(argv=None):
    """Test tooling: python -m installer.workspace_project <prepare|templates|restore|retire> --root R --workspace W
    [--production-root P]. A Test that takes the real channels at prepare names the production installation it takes them from."""
    parser = argparse.ArgumentParser(prog="workspace_project")
    parser.add_argument("command", choices=("prepare", "templates", "restore", "retire"))
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--production-root", type=Path)
    parser.add_argument("--audio-locale")
    args = parser.parse_args(argv)
    if os.environ.get("ZEROSPACE_INSTALL_TEST_MODE") != "1" or os.environ.get("ZEROSPACE_TEST_WORKSPACE") != str(args.workspace):
        print(json.dumps({"status": "REFUSED", "reason": "test_instance_not_declared"}))
        return 2
    resources = args.root / "app/workspace"
    try:
        if args.command == "prepare":
            result = prepare(args.root, args.workspace, resources, test=True, lease_root=args.production_root, locale=args.audio_locale)
        elif args.command == "templates":
            result = refresh_templates(args.root, args.workspace, resources)
        elif args.command == "restore":
            result = restore(args.root, args.workspace)
        else:
            result = retire(args.root, args.workspace)
    except Pending as exc:
        result = {"status": "PENDING", "reason": exc.reason}
    print(json.dumps(result))
    return 0 if result["status"] in {"READY", "RETIRED", "TEMPLATES_REPLACED", "LEASED", "RESTORED", "NO_CESSION"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
