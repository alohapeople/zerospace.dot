"""Project skills and the non-discoverable launchers used by existing callers."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import stat

from .errors import InstallerError, fail
from .metadata import atomic_write_json, sha256_file, tree_digest


@dataclass(frozen=True)
class SkillSpec:
    metadata_key: str
    name: str
    files: tuple[str, ...]
    executable_files: tuple[str, ...]

    @property
    def relative(self) -> Path:
        return Path("skills") / self.name


TASK = SkillSpec(
    "skill",
    "zerospace-task",
    ("SKILL.md", "agents/openai.yaml", "references/execution.md", "scripts/zerospace-task"),
    ("scripts/zerospace-task",),
)
DATA = SkillSpec("data_skill", "zerospace-data",
                 ("SKILL.md", "agents/openai.yaml", "scripts/zerospace-data"), ("scripts/zerospace-data",))
MESSAGING = SkillSpec(
    "messaging_skill",
    "zerospace-messaging",
    ("SKILL.md", "agents/openai.yaml", "scripts/zerospace-messaging", "scripts/zerospace-verify"),
    ("scripts/zerospace-messaging", "scripts/zerospace-verify"),
)
CHANNEL = SkillSpec(
    "channel_skill",
    "zerospace-channel",
    ("SKILL.md", "agents/openai.yaml", "scripts/zerospace-channel"),
    ("scripts/zerospace-channel",),
)
PLANNER = SkillSpec(
    "planner_skill",
    "zerospace-planner",
    ("SKILL.md", "agents/openai.yaml"),
    (),
)
AUTOMATION = SkillSpec(
    "automation_skill",
    "zerospace-automation",
    ("SKILL.md", "agents/openai.yaml", "scripts/zerospace-automation"),
    ("scripts/zerospace-automation",),
)
MAIL = SkillSpec(
    "mail_skill",
    "zerospace-mail",
    ("SKILL.md", "agents/openai.yaml", "examples.md", "references/notifications.md", "references/operations.md", "references/setup.md", "scripts/chain.py", "scripts/check_files.py", "scripts/mailbox_data.py", "scripts/parts.py", "scripts/zerospace-mail", "service.md"),
    ("scripts/zerospace-mail",),
)
INBOX_ZERO = SkillSpec("inbox_zero_skill", "zerospace-inbox-zero", ("SKILL.md", "agents/openai.yaml"), ())
CALENDAR = SkillSpec(
    "calendar_skill",
    "zerospace-calendar",
    ("SKILL.md", "agents/openai.yaml", "examples.md", "scripts/apple.py", "scripts/calendar_events.py", "scripts/invitation.py", "scripts/zerospace-calendar"),
    ("scripts/zerospace-calendar",),
)
NOTES = SkillSpec("notes_skill", "zerospace-notes", ("SKILL.md", "examples.md", "scripts/apple.py", "scripts/notes.py", "scripts/zerospace-notes"), ("scripts/zerospace-notes",))
CONTACTS = SkillSpec("contacts_skill", "zerospace-contacts", ("SKILL.md", "examples.md", "scripts/apple.py", "scripts/contacts.py", "scripts/phone_diff.py", "scripts/zerospace-contacts"), ("scripts/zerospace-contacts",))
REMINDERS = SkillSpec("reminders_skill", "zerospace-reminders", ("SKILL.md", "examples.md", "scripts/apple.py", "scripts/reminders.py", "scripts/zerospace-reminders"), ("scripts/zerospace-reminders",))
LOCAL_SERVICES = (NOTES, CONTACTS, REMINDERS)
DOCTOR = SkillSpec("doctor_skill", "zerospace-doctor", ("SKILL.md", "agents/openai.yaml", "scripts/zerospace-doctor"), ("scripts/zerospace-doctor",))
LINKS = SkillSpec("links_skill", "zerospace-links", ("SKILL.md", "agents/openai.yaml"), ())
SECRETS = SkillSpec("secrets_skill", "zerospace-secrets", ("SKILL.md", "agents/openai.yaml", "scripts/zerospace-secrets"), ("scripts/zerospace-secrets",))
CLAUDE = SkillSpec("claude_skill", "zerospace-claude", ("SKILL.md",), ())
BROWSER = SkillSpec("browser_skill", "zerospace-browser",
                    ("SKILL.md", "LICENSE", "agents/openai.yaml", "bin/agent-browser", "scripts/zerospace-browser", "scripts/clipboard.mjs"),
                    ("bin/agent-browser", "scripts/zerospace-browser"))
SECRETS_GENERATION = (TASK, MESSAGING, CHANNEL, PLANNER, AUTOMATION, MAIL, CALENDAR, *LOCAL_SERVICES, DOCTOR, LINKS, SECRETS)
INBOX_GENERATION = (*SECRETS_GENERATION, INBOX_ZERO)
BROWSER_GENERATION = (*INBOX_GENERATION, BROWSER)
DESKTOP = SkillSpec("desktop_skill", "zerospace-desktop", ("SKILL.md",), ())
PREVIOUS_DESKTOP_GENERATION = (*BROWSER_GENERATION, DESKTOP)
DESKTOP_GENERATION = tuple(spec for spec in PREVIOUS_DESKTOP_GENERATION if spec != LINKS)

# Only these inventories drive the package and the registered project's links.
SPECS = (TASK, MESSAGING, CHANNEL, AUTOMATION, MAIL, CALENDAR, *LOCAL_SERVICES,
         DOCTOR, SECRETS, INBOX_ZERO, BROWSER, DESKTOP, DATA)
WORKSPACE_LAUNCHERS = ("zerospace-memory", "zerospace-intelligence", "zerospace-simulator")
WORKSPACE_SKILLS = ("zerospace-access", "zerospace-routines", *WORKSPACE_LAUNCHERS, "zerospace-relay", "zerospace-dot-workers",
                    "zerospace-antigravity", "zerospace-local-models", "zerospace-license")
# Old receipts and transaction journals may still refer to retired skills.
KNOWN_SPECS = tuple(dict.fromkeys((*SPECS, *DESKTOP_GENERATION, CLAUDE, LINKS)))
KNOWN_NAMES = frozenset(spec.name for spec in KNOWN_SPECS)


def launcher_spec(spec: SkillSpec) -> SkillSpec:
    """Keep attested absolute paths, never discovery files, in the user's skills folder."""
    files = spec.executable_files
    if spec == BROWSER:
        files += ("LICENSE", "scripts/clipboard.mjs")
    return SkillSpec(spec.metadata_key, spec.name, files, spec.executable_files)


# New receipts describe only external launchers. The complete skills are part
# of the authenticated app tree and linked from the registered workspace.
LAUNCHERS = tuple(launcher_spec(spec) for spec in SPECS if spec.executable_files)
PREVIOUS_PROJECT_LAUNCHERS = tuple(spec for spec in LAUNCHERS if spec.name != DATA.name)
PACKAGED = {spec.metadata_key: spec for spec in SPECS}
PREVIOUS_SERVICE_FILES = {
    BROWSER: tuple(name for name in BROWSER.files if name != "scripts/clipboard.mjs"),
    MAIL: ("SKILL.md", "agents/openai.yaml", "references/notifications.md", "references/operations.md", "references/setup.md", "scripts/zerospace-mail"),
    CALENDAR: ("SKILL.md", "agents/openai.yaml", "scripts/zerospace-calendar"),
    NOTES: ("SKILL.md", "scripts/zerospace-notes"),
    CONTACTS: ("SKILL.md", "scripts/zerospace-contacts"),
    REMINDERS: ("SKILL.md", "scripts/zerospace-reminders"),
}
PREVIOUS_MAIL_FILES = ("SKILL.md", "agents/openai.yaml", "references/notifications.md", "references/setup.md", "scripts/zerospace-mail")
PREVIOUS_MESSAGING_B6_FILES = ("SKILL.md", "agents/openai.yaml", "scripts/zerospace-messaging")
PREVIOUS_MESSAGING_FILES = ("SKILL.md", "agents/openai.yaml")
PREVIOUS_AUTOMATION_FILES = ("SKILL.md", "agents/openai.yaml")                  # releases before the scheduled-message wrapper
PREVIOUS_TASK_FILES = ("SKILL.md", "agents/openai.yaml", "scripts/zerospace-task")     # releases before references/execution.md
LEGACY_TASK_FILES = ("SKILL.md", "agents/openai.yaml", "references/native-handoff.md")
LEGACY_MESSAGING_FILES = (
    "SKILL.md",
    "agents/openai.yaml",
    "references/native-handoff.md",
    "scripts/zerospace-messaging",
)

def safe_path(path: Path) -> None:
    if not path.is_absolute() or ".." in path.parts:
        fail("path_invalid", component="skill", phase="preflight")
    for item in (path, *path.parents):
        if item.is_symlink():
            fail("path_invalid", component="skill", phase="preflight", detail="symlink")
        if item.exists():
            info = item.stat()
            if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o022 and not (info.st_mode & stat.S_ISVTX):
                fail("permissions_invalid", component="skill", phase="preflight")


def destination(spec: SkillSpec = TASK) -> Path:
    home = Path(os.environ.get("HOME", ""))
    if not home.is_absolute():
        fail("path_invalid", component="skill", phase="preflight", detail="home_invalid")
    target = home / ".agents" / "skills" / spec.name
    safe_path(target)
    return target


def _expected_directories(files: tuple[str, ...]) -> set[str]:
    result: set[str] = set()
    for name in files:
        parent = Path(name).parent
        while parent != Path("."):
            result.add(parent.as_posix())
            parent = parent.parent
    return result


def _authorized_task_launcher(path: Path, spec: SkillSpec, installed_root: Path | None,
                              *, retired_launcher: Path | None = None, allow_removed_data: bool = False) -> Path | None:
    """Return the canonical launcher for the sole installed Task link."""

    if spec.name not in (TASK.name, DATA.name):
        return None
    script = path / "scripts" / spec.name
    if not script.is_symlink():
        return None
    if installed_root is None:
        fail("path_invalid", component="skill", phase="verify", detail="symlink")
    if not installed_root.is_absolute() or installed_root.is_symlink() or installed_root == Path(installed_root.anchor):
        fail("path_invalid", component="skill", phase="verify", detail="task_launcher_root")
    try:
        target_value = os.readlink(script)
    except OSError:
        fail("path_invalid", component="skill", phase="verify", detail="task_launcher_unreadable")
    target = Path(target_value)
    if not target.is_absolute() or target.name != spec.name or target.parent.name != "bin":
        fail("path_invalid", component="skill", phase="verify", detail="task_launcher_target")
    launcher = installed_root / "bin" / spec.name
    if target != launcher or any(item.is_symlink() for item in (installed_root, launcher.parent, launcher)):
        fail("path_invalid", component="skill", phase="verify", detail="task_launcher_target")
    # During compensation back to a release before Data, its exact verified
    # external link can remain in the moved directory after the bin is retired.
    # This exception is only for inventory of that receipt-backed moved copy.
    if allow_removed_data and spec.name == DATA.name and not launcher.exists():
        return launcher
    # Only a recognized retirement may project the absent canonical launcher
    # from the verified stage. Keep the USER link itself untouched.
    if retired_launcher is not None and not launcher.parent.exists():
        target = (retired_launcher if spec.name == TASK.name else
                  retired_launcher.parents[2] / spec.name / "scripts" / spec.name)
        if any(item.is_symlink() for item in (target, *target.parents)):
            fail("path_invalid", component="skill", phase="verify", detail="task_launcher_target")
    try:
        info = target.lstat()
    except (OSError, ValueError):
        fail("path_invalid", component="skill", phase="verify", detail="task_launcher_target")
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        fail("permissions_invalid", component="skill", phase="verify", detail="task_launcher_target")
    if not os.access(target, os.X_OK):
        fail("path_invalid", component="skill", phase="verify", detail="task_launcher_target")
    return target


def install_task_launcher_symlink(skill_path: Path, root: Path, spec: SkillSpec = TASK) -> None:
    """Replace the staged/installed Task script with the one canonical link."""

    launcher = root / "bin" / spec.name
    if (
        root.is_symlink()
        or launcher.is_symlink()
        or not launcher.is_file()
        or launcher.stat().st_uid != os.getuid()
        or stat.S_IMODE(launcher.stat().st_mode) != 0o700
        or not os.access(launcher, os.X_OK)
    ):
        fail("path_invalid", component="skill", phase="verify", detail="task_launcher_target")
    script = skill_path / "scripts" / spec.name
    if script.is_symlink():
        _authorized_task_launcher(skill_path, spec, root)
    elif not script.is_file():
        fail("asset_missing", component="skill", phase="verify")
    script.unlink()
    script.symlink_to(launcher)
    _sync(skill_path / "scripts")


def _skill_entries(path: Path, spec: SkillSpec, installed_root: Path | None, retired_launcher: Path | None, *, allow_removed_data=False):
    safe_path(path)
    if not path.is_dir():
        fail("asset_missing", component="skill", phase="verify")
    entries = list(path.rglob("*"))
    launcher = _authorized_task_launcher(path, spec, installed_root, retired_launcher=retired_launcher, allow_removed_data=allow_removed_data)
    for item in entries:
        if item.is_symlink():
            if item != path / "scripts" / spec.name or launcher is None:
                fail("path_invalid", component="skill", phase="verify")
        elif not (item.is_dir() or item.is_file()):
            fail("path_invalid", component="skill", phase="verify")
    names = {p.relative_to(path).as_posix() for p in entries if p.is_file() or p.is_symlink()}
    directories = {p.relative_to(path).as_posix() for p in entries if p.is_dir()}
    return names, directories, launcher


def _owned_entries(path: Path, spec: SkillSpec, root: Path, receipt: dict, retired_launcher=None, *, allow_removed_data=False) -> bool:
    # A missing or edited managed file is replaceable; an unrecorded path is not.
    names, directories, _ = _skill_entries(path, spec, root, retired_launcher, allow_removed_data=allow_removed_data)
    owned = tuple(receipt["files"])
    return names <= set(owned) and directories <= _expected_directories(owned)


def check_moved_copy(path: Path, target: Path, root: Path, previous: dict,
                     *, retired_launcher: Path | None = None) -> set[str] | None:
    """Validate the actual renamed directory against its original destination's receipt."""
    for spec in _generation_specs(metadata_generation(previous)):
        receipt = previous[spec.metadata_key]
        if Path(receipt["destination"]) != target:
            continue
        if not _owned_entries(path, spec, root, receipt, retired_launcher, allow_removed_data=True):
            fail("preflight_failed", component="skill", phase="transaction", detail=f"skill_conflict:{spec.name}")
        return set(receipt["files"]) | _expected_directories(tuple(receipt["files"]))
    return None


def check_published_launcher(path: Path, root: Path) -> set[str]:
    """Prove the exact projection of the still-active candidate, not its predecessor."""
    spec = next((spec for spec in LAUNCHERS if spec.name == path.name), None)
    if spec is None or path != destination(spec):
        fail("restore_failed", component="skill", phase="rollback", detail="skill_conflict")
    source = root / "app" / spec.relative
    verify(descriptor(source, path, spec, installed_root=root), spec, installed_root=root)
    if any((path / name).is_symlink() != (source / name).is_symlink() for name in spec.files):
        fail("restore_failed", component="skill", phase="rollback", detail="skill_conflict")
    return set(spec.files) | _expected_directories(spec.files)


def discard_checked_copy(path: Path, owned: set[str], *, expected: str | None = None) -> None:
    """Delete only the recorded paths, never recursively sweep a late addition."""
    if expected is not None and (tree_digest(path) != expected or any(
            item.lstat().st_uid != os.getuid() for item in (path, *path.rglob("*")))):
        fail("restore_failed", component="skill", phase="rollback", detail=f"skill_conflict:{path.name}")
    for directory, subdirs, files, fd in os.fwalk(path, topdown=False, follow_symlinks=False):
        for name in (*files, *subdirs):
            if (Path(directory) / name).relative_to(path).as_posix() not in owned:
                fail("preflight_failed", component="skill", phase="cleanup", detail="skill_conflict")
        for name in files:
            os.unlink(name, dir_fd=fd)
        for name in subdirs:
            if stat.S_ISLNK(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                os.unlink(name, dir_fd=fd)
            else:
                os.rmdir(name, dir_fd=fd)
    path.rmdir()


def _require_launcher_form(spec: SkillSpec, launcher: Path | None) -> None:
    # Task derives its installation root from this link. Equal script bytes are not enough.
    if spec.name in (TASK.name, DATA.name) and spec in LAUNCHERS and launcher is None:
        fail("preflight_failed", component="skill", phase="verify",
             detail=f"skill_conflict:{spec.name}/scripts/{spec.name}")


def inventory(path: Path, spec: SkillSpec = TASK, *, legacy: bool = False, installed_root: Path | None = None,
              retired_launcher: Path | None = None, previous_task: bool = False) -> dict[str, str]:
    files = (
        PREVIOUS_TASK_FILES if previous_task and spec == TASK
        else LEGACY_TASK_FILES if legacy and spec == TASK
        else LEGACY_MESSAGING_FILES if legacy and spec == MESSAGING
        else spec.files
    )
    names, directories, launcher = _skill_entries(path, spec, installed_root, retired_launcher)
    if names != set(files) or directories != _expected_directories(files):
        fail("preflight_failed", component="skill", phase="verify", detail="skill_inventory_invalid")
    if installed_root is not None:
        _require_launcher_form(spec, launcher)
    return {name: sha256_file(launcher if launcher is not None and name == f"scripts/{spec.name}" else path / name)
            for name in files}


def normalize(path: Path, spec: SkillSpec = TASK, *, installed_root: Path | None = None) -> None:
    inventory(path, spec, installed_root=installed_root)
    for item in (path, *path.rglob("*")):
        if item.is_symlink():
            continue
        if item.is_dir():
            item.chmod(0o700)
        elif item.relative_to(path).as_posix() in spec.executable_files:
            item.chmod(0o700)
        else:
            item.chmod(0o600)


def descriptor(source: Path, target: Path, spec: SkillSpec = TASK, *, installed_root: Path | None = None) -> dict:
    return {"destination": str(target), "files": _source_inventory(source, spec, installed_root)}


def _source_inventory(source: Path, spec: SkillSpec, root: Path | None) -> dict[str, str]:
    """Check the complete canonical tree before selecting files for an external receipt."""
    canonical = PACKAGED[spec.metadata_key] if spec in LAUNCHERS else spec
    files = inventory(source, canonical, installed_root=root)
    return {name: files[name] for name in spec.files}


def _stage_copy(source: Path, staged: Path, spec: SkillSpec) -> None:
    staged.mkdir(mode=0o700)
    for name in spec.files:
        file = staged / name
        file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copy2(source / name, file, follow_symlinks=False)


def validate_descriptor(value: object, spec: SkillSpec = TASK, *, allow_legacy: bool = False) -> bool:
    if not isinstance(value, dict) or set(value) != {"destination", "files"}:
        return False
    raw_destination = value.get("destination")
    files = value.get("files")
    if not isinstance(raw_destination, str) or not isinstance(files, dict):
        return False
    target = Path(raw_destination)
    accepted_files = [set(spec.files)]
    if allow_legacy and spec == TASK:
        accepted_files.extend((set(LEGACY_TASK_FILES), set(PREVIOUS_TASK_FILES)))
    if allow_legacy and spec == MESSAGING:
        accepted_files.extend((set(LEGACY_MESSAGING_FILES), set(PREVIOUS_MESSAGING_FILES), set(PREVIOUS_MESSAGING_B6_FILES)))
    if allow_legacy and spec in PREVIOUS_SERVICE_FILES:
        accepted_files.append(set(PREVIOUS_SERVICE_FILES[spec]))
    if allow_legacy and spec == MAIL:
        accepted_files.append(set(PREVIOUS_MAIL_FILES))
    if allow_legacy and spec == AUTOMATION:
        accepted_files.append(set(PREVIOUS_AUTOMATION_FILES))
    return (
        target.is_absolute()
        and ".." not in target.parts
        and target.name == spec.name
        and target.parent.name == "skills"
        and set(files) in accepted_files
        and all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) for value in files.values())
    )


def metadata_generation(value: dict) -> str:
    present = set(value).intersection(spec.metadata_key for spec in KNOWN_SPECS)
    if present == {spec.metadata_key for spec in PREVIOUS_PROJECT_LAUNCHERS}:
        return ("project_before_data" if all(validate_descriptor(value[spec.metadata_key], spec)
                 for spec in PREVIOUS_PROJECT_LAUNCHERS) else "invalid")
    if present == {spec.metadata_key for spec in LAUNCHERS}:
        return ("project" if all(validate_descriptor(value[spec.metadata_key], spec)
                                 for spec in LAUNCHERS) else "invalid")
    if DESKTOP.metadata_key in value:
        if LINKS.metadata_key not in value:
            current = {spec.metadata_key for spec in DESKTOP_GENERATION}
            return ("desktop" if present == current and all(
                validate_descriptor(value[spec.metadata_key], spec) for spec in DESKTOP_GENERATION) else "invalid")
        previous = {key: item for key, item in value.items() if key != DESKTOP.metadata_key}
        return ("desktop_with_links" if validate_descriptor(value[DESKTOP.metadata_key], DESKTOP)
                and metadata_generation(previous) == "browser" else "invalid")
    if BROWSER.metadata_key in value:
        previous = {key: item for key, item in value.items() if key != BROWSER.metadata_key}
        return ("browser" if validate_descriptor(value[BROWSER.metadata_key], BROWSER, allow_legacy=True)
                and metadata_generation(previous) == "inbox_zero" else "invalid")
    if INBOX_ZERO.metadata_key in value:
        previous = {key: item for key, item in value.items() if key != INBOX_ZERO.metadata_key}
        if not validate_descriptor(value[INBOX_ZERO.metadata_key], INBOX_ZERO):
            return "invalid"
        return {"secrets": "inbox_zero", "claude": "inbox_zero_with_claude"}.get(metadata_generation(previous), "invalid")
    if CLAUDE.metadata_key in value:
        previous = {key: item for key, item in value.items() if key != CLAUDE.metadata_key}
        return ("claude" if metadata_generation(previous) == "secrets"
                and validate_descriptor(value[CLAUDE.metadata_key], CLAUDE) else "invalid")
    if SECRETS.metadata_key in value:
        previous = {key: item for key, item in value.items() if key != SECRETS.metadata_key}
        return ("secrets" if metadata_generation(previous) == "links"
                and validate_descriptor(value[SECRETS.metadata_key], SECRETS) else "invalid")
    if LINKS.metadata_key in value:
        previous = {key: item for key, item in value.items() if key != LINKS.metadata_key}
        return ("links" if metadata_generation(previous) == "doctor"
                and validate_descriptor(value[LINKS.metadata_key], LINKS) else "invalid")
    if DOCTOR.metadata_key in value:
        previous = {key: item for key, item in value.items() if key != DOCTOR.metadata_key}
        return ("doctor" if metadata_generation(previous) == "local_services"
                and validate_descriptor(value[DOCTOR.metadata_key], DOCTOR) else "invalid")
    if any(spec.metadata_key in value for spec in LOCAL_SERVICES):
        previous = {key: item for key, item in value.items() if key not in {s.metadata_key for s in LOCAL_SERVICES}}
        return ("local_services" if metadata_generation(previous) == "calendar"
                and all(validate_descriptor(value.get(spec.metadata_key), spec, allow_legacy=True) for spec in LOCAL_SERVICES) else "invalid")
    if CALENDAR.metadata_key in value:
        previous = {key: item for key, item in value.items() if key != CALENDAR.metadata_key}
        return ("calendar" if metadata_generation(previous) == "mail"
                and validate_descriptor(value[CALENDAR.metadata_key], CALENDAR, allow_legacy=True) else "invalid")
    if MAIL.metadata_key in value:
        previous = {key: item for key, item in value.items() if key != MAIL.metadata_key}
        return ("mail" if metadata_generation(previous) == "automation"
                and validate_descriptor(value[MAIL.metadata_key], MAIL, allow_legacy=True) else "invalid")
    if AUTOMATION.metadata_key in value:
        previous = {key: item for key, item in value.items() if key != AUTOMATION.metadata_key}
        return ("automation" if metadata_generation(previous) == "planner"
                and validate_descriptor(value[AUTOMATION.metadata_key], AUTOMATION, allow_legacy=True) else "invalid")
    task = value.get(TASK.metadata_key)
    has_messaging = MESSAGING.metadata_key in value
    has_channel = CHANNEL.metadata_key in value
    has_planner = PLANNER.metadata_key in value
    messaging = value.get(MESSAGING.metadata_key)
    channel = value.get(CHANNEL.metadata_key)
    planner = value.get(PLANNER.metadata_key)
    if task is None:
        return "none" if not has_messaging and not has_channel and not has_planner else "invalid"
    if not isinstance(task, dict) or not isinstance(task.get("files"), dict):
        return "invalid"
    task_files = set(task["files"])
    if task_files == set(LEGACY_TASK_FILES):
        return "legacy" if not has_messaging and not has_channel and not has_planner and validate_descriptor(task, TASK, allow_legacy=True) else "invalid"
    if task_files in (set(TASK.files), set(PREVIOUS_TASK_FILES)):
        if not validate_descriptor(task, TASK, allow_legacy=True) or not has_messaging or not validate_descriptor(messaging, MESSAGING, allow_legacy=True):
            return "invalid"
        if not has_channel:
            return "current" if not has_planner else "invalid"
        if not validate_descriptor(channel, CHANNEL):
            return "invalid"
        if not has_planner:
            return "channel"
        return "planner" if validate_descriptor(planner, PLANNER) else "invalid"
    return "invalid"


def _generation_specs(generation: str) -> tuple[SkillSpec, ...]:
    if generation == "legacy":
        return (TASK,)
    if generation == "current":
        return (TASK, MESSAGING)
    if generation == "channel":
        return (TASK, MESSAGING, CHANNEL)
    if generation == "planner":
        return (TASK, MESSAGING, CHANNEL, PLANNER)
    if generation == "automation":
        return (TASK, MESSAGING, CHANNEL, PLANNER, AUTOMATION)
    if generation == "mail":
        return (TASK, MESSAGING, CHANNEL, PLANNER, AUTOMATION, MAIL)
    if generation == "calendar":
        return (TASK, MESSAGING, CHANNEL, PLANNER, AUTOMATION, MAIL, CALENDAR)
    if generation == "local_services":
        return (TASK, MESSAGING, CHANNEL, PLANNER, AUTOMATION, MAIL, CALENDAR, *LOCAL_SERVICES)
    if generation == "doctor":
        return (TASK, MESSAGING, CHANNEL, PLANNER, AUTOMATION, MAIL, CALENDAR, *LOCAL_SERVICES, DOCTOR)
    if generation == "links":
        return (TASK, MESSAGING, CHANNEL, PLANNER, AUTOMATION, MAIL, CALENDAR, *LOCAL_SERVICES, DOCTOR, LINKS)
    if generation == "secrets":
        return SECRETS_GENERATION
    if generation == "claude":
        return (*SECRETS_GENERATION, CLAUDE)
    if generation == "inbox_zero_with_claude":
        return (*INBOX_GENERATION, CLAUDE)
    if generation == "inbox_zero":
        return INBOX_GENERATION
    if generation == "browser":
        return BROWSER_GENERATION
    if generation == "desktop":
        return DESKTOP_GENERATION
    if generation == "project_before_data":
        return PREVIOUS_PROJECT_LAUNCHERS
    if generation == "project":
        return LAUNCHERS
    if generation == "desktop_with_links":
        return PREVIOUS_DESKTOP_GENERATION
    return ()


def _descriptor_inventory(path: Path, value: dict, spec: SkillSpec, *, installed_root: Path | None = None, allow_legacy: bool = False) -> dict[str, str]:
    previous = PREVIOUS_SERVICE_FILES.get(spec)
    if allow_legacy and previous and set(value["files"]) == set(previous):
        return inventory(path, SkillSpec(spec.metadata_key, spec.name, previous, spec.executable_files), installed_root=installed_root)
    if allow_legacy and spec == MAIL and set(value["files"]) == set(PREVIOUS_MAIL_FILES):
        return inventory(path, SkillSpec(spec.metadata_key, spec.name, PREVIOUS_MAIL_FILES, spec.executable_files), installed_root=installed_root)
    if allow_legacy and spec == MESSAGING and set(value["files"]) == set(PREVIOUS_MESSAGING_B6_FILES):
        return inventory(path, SkillSpec(spec.metadata_key, spec.name, PREVIOUS_MESSAGING_B6_FILES, ("scripts/zerospace-messaging",)), installed_root=installed_root)
    if allow_legacy and spec == MESSAGING and set(value["files"]) == set(PREVIOUS_MESSAGING_FILES):
        return inventory(path, SkillSpec(spec.metadata_key, spec.name, PREVIOUS_MESSAGING_FILES, ()), installed_root=installed_root)
    if allow_legacy and spec == AUTOMATION and set(value["files"]) == set(PREVIOUS_AUTOMATION_FILES):
        return inventory(path, SkillSpec(spec.metadata_key, spec.name, PREVIOUS_AUTOMATION_FILES, ()), installed_root=installed_root)
    if allow_legacy and spec == TASK and set(value["files"]) == set(PREVIOUS_TASK_FILES):
        return inventory(path, spec, installed_root=installed_root, previous_task=True)
    legacy = (
        spec == TASK and set(value["files"]) == set(LEGACY_TASK_FILES)
    ) or (
        spec == MESSAGING and set(value["files"]) == set(LEGACY_MESSAGING_FILES)
    )
    return inventory(path, spec, legacy=legacy and allow_legacy, installed_root=installed_root)


def _verify_previous(value: dict, canonical: Path, spec: SkillSpec, installed_root: Path,
                     candidate: dict | None = None, replacing: Path | None = None) -> None:
    if not validate_descriptor(value, spec, allow_legacy=True):
        fail("installed_metadata_invalid", component="skill", phase="preflight")
    old_target = Path(value["destination"])
    safe_path(old_target)
    for path in (canonical, old_target):
        # prepare_all checks the inventory of the exact managed destination
        # before replacing it. Retired and relocated copies still need a match.
        if path == old_target == replacing:
            continue
        if path == old_target and not path.exists():
            continue
        try:
            actual = (_source_inventory(path, spec, installed_root) if path == canonical and spec in LAUNCHERS
                      else _descriptor_inventory(path, value, spec, installed_root=installed_root, allow_legacy=True))
        except InstallerError as exc:
            if candidate is None or spec in LAUNCHERS or exc.detail != "skill_inventory_invalid":
                raise
            # Candidate releases may add or retire files. Validate that entire
            # shape separately; never accept a mixture of the two inventories.
            actual = inventory(path, spec, installed_root=installed_root)
        if actual != value["files"] and actual != candidate:
            differing = next((name for name in sorted(actual.keys() | value["files"].keys())
                              if actual.get(name) != value["files"].get(name)), "SKILL.md")
            fail("preflight_failed", component="skill", phase="preflight",
                 detail=f"skill_conflict:{spec.name}/{differing}")


def kept_links_on_uninstall(metadata: dict) -> list[str]:
    """The old host's removal protocol owns no external skills. Report residue, do not touch it."""
    value = metadata.get(LINKS.metadata_key)
    if validate_descriptor(value, LINKS) and os.path.lexists(value["destination"]):
        return [value["destination"]]
    return []


def retired_links_target(metadata: dict, root: Path) -> Path | None:
    """Only the recorded, unchanged global copy is eligible for a reversible move."""
    if LINKS.metadata_key not in metadata:
        return None
    value = metadata[LINKS.metadata_key]
    if not validate_descriptor(value, LINKS) or Path(value["destination"]) != destination(LINKS):
        fail("installed_metadata_invalid", component="skill", phase="preflight", detail="retired_skill_destination_invalid")
    if inventory(root / "app" / LINKS.relative, LINKS, installed_root=root) != value["files"]:
        fail("preflight_failed", component="skill", phase="preflight", detail="retired_skill_canonical_mismatch")
    path = Path(value["destination"])
    if path.exists() or path.is_symlink():
        verify_retired_links_copy(path, value, root)
        return path
    return None


def verify_retired_links_copy(path: Path, receipt: dict, root: Path) -> None:
    # This also applies to a moved transaction backup or a historical repair stage.
    try:
        if inventory(path, LINKS, installed_root=root) != receipt["files"]:
            raise ValueError
        for item in (path, *path.rglob("*")):
            if stat.S_IMODE(item.lstat().st_mode) != (0o700 if item.is_dir() else 0o600):
                raise ValueError
    except (OSError, ValueError, InstallerError):
        fail("preflight_failed", component="skill", phase="preflight", detail="retired_skill_modified:zerospace-links")


def retired_metadata(root, receipt_name):
    """An archive is evidence only when the current removal receipt pins its exact bytes."""
    from .transaction import validate_removal_receipt
    from .metadata import read_metadata
    receipt = validate_removal_receipt(root, root.parent / receipt_name)
    archive = root / "state/installer/incidents" / receipt["transaction_id"]
    path = archive / "config/installed-release.json"
    if not os.path.lexists(path):
        return None  # Older removals did not retain the inventory.
    safe_path(path.parent)
    digest = next((row["sha256"] for row in receipt["removed_entries"]
                   if row["role"] == "installed_metadata"), None)
    if path.is_symlink() or not path.is_file() or path.stat().st_uid != os.getuid() or sha256_file(path) != digest:
        fail("RESIDUE_CONFLICT", component="skill-inventory", phase="reinstall")
    return read_metadata(archive)


def prepare_all(source_root: Path, root: Path, stage_root: Path, previous: dict | None,
                *, retired_launcher: Path | None = None, retired_metadata: dict | None = None) -> tuple[list[tuple[Path | None, Path]], dict[str, Path]]:
    pairs: list[tuple[Path | None, Path]] = []
    targets: dict[str, Path] = {}
    stage_root.mkdir(parents=True, mode=0o700)
    old_task = previous.get(TASK.metadata_key) if previous else None
    if retired_launcher is not None:
        # A dangling Task link may be checked against this exact staged asset
        # before the new bin exists. Staging initially leaves it non-executable.
        if retired_launcher != source_root / TASK.name / "scripts/zerospace-task":
            fail("path_invalid", component="skill", phase="preflight", detail="task_launcher_target")
        normalize(source_root / TASK.name, TASK)
        normalize(source_root / DATA.name, DATA)
    for spec in SPECS:
        source = source_root / spec.name
        packaged = inventory(source, spec)
        external = launcher_spec(spec)
        expected = {name: packaged[name] for name in external.files}
        target = destination(spec)
        previous_value = previous.get(spec.metadata_key) if previous else None
        if previous_value:
            prior = external if validate_descriptor(previous_value, external) else spec
            _verify_previous(previous_value, root / "app" / spec.relative, prior, root,
                             expected if prior == external else packaged, replacing=target)
        if expected:
            targets[spec.metadata_key] = target
        elif not target.exists():
            continue
        ancestor = next(path for path in (target.parent, *target.parents) if path.exists())
        if ancestor.stat().st_dev != stage_root.parent.stat().st_dev:
            fail("path_invalid", component="skill", phase="preflight", detail="skill_cross_device_unsupported")
        if target.exists():
            managed = previous_value is not None and Path(previous_value["destination"]) == target
            if managed:
                managed = _owned_entries(target, spec, root, previous_value, retired_launcher)
            if not managed:
                receipt = (retired_metadata or {}).get(spec.metadata_key)
                if receipt and (validate_descriptor(receipt, spec, allow_legacy=True)
                                or validate_descriptor(receipt, external)) and Path(receipt["destination"]) == target:
                    # Unlike an ordinary update, reinstallation has no canonical
                    # tree. Admit the entire old inventory or the candidate only.
                    before = dict(receipt["files"])
                    if spec in (TASK, DATA) and retired_launcher and (target / "scripts" / spec.name).is_symlink():
                        # _skill_entries proves the dangling link's exact target.
                        before[f"scripts/{spec.name}"] = expected[f"scripts/{spec.name}"]
                    names, directories, launcher = _skill_entries(target, spec, root, retired_launcher)
                    actual = {name: sha256_file(launcher if launcher and name == f"scripts/{spec.name}" else target / name)
                              for name in names}
                    if directories != _expected_directories(tuple(names)) or actual not in (before, expected):
                        fail("preflight_failed", component="skill", phase="preflight", detail="skill_conflict")
                    if actual == expected:
                        _require_launcher_form(external, launcher)
                else:
                    # A discoverable folder without a matching receipt is not ours,
                    # even when its text happens to equal the packaged version.
                    if not expected or os.path.lexists(target / "SKILL.md"):
                        fail("preflight_failed", component="skill", phase="preflight", detail="skill_conflict")
                    actual = inventory(target, external, installed_root=root, retired_launcher=retired_launcher)
                    if actual != expected:
                        fail("preflight_failed", component="skill", phase="preflight", detail="skill_conflict")
                if actual == expected:
                    # Reuse an identical, unclaimed launcher in place. Never move
                    # or delete its directory on the strength of matching bytes.
                    continue
        if not expected:
            # A previously managed instruction-only skill has no global launcher.
            pairs.append((None, target))
            continue
        staged = stage_root / spec.name
        _stage_copy(source, staged, external)
        normalize(staged, external)
        pairs.append((staged, target))

    if previous and CLAUDE.metadata_key in previous:
        retired = previous[CLAUDE.metadata_key]
        _verify_previous(retired, root / "app" / CLAUDE.relative, CLAUDE, root)
        old_path = Path(retired["destination"])
        if old_path.exists():
            pairs.append((None, old_path))

    if previous:
        retired_links = retired_links_target(previous, root)
        if retired_links is not None:
            pairs.append((None, retired_links))

    if old_task:
        old_target = Path(old_task["destination"])
        if old_target != targets[TASK.metadata_key] and old_target.exists():
            pairs.insert(0, (None, old_target))
    return pairs, targets


def prepare_launchers(app: Path, root: Path, pairs) -> None:
    for spec in (TASK, DATA):
        install_task_launcher_symlink(app / spec.relative, root, spec)
    for staged_skill, _ in pairs:
        if staged_skill is not None and staged_skill.name in (TASK.name, DATA.name):
            spec = TASK if staged_skill.name == TASK.name else DATA
            install_task_launcher_symlink(staged_skill, root, spec)
    for spec in SPECS:
        normalize(app / spec.relative, spec, installed_root=root)


def launcher_receipts(root: Path, targets: dict[str, Path]) -> dict:
    return {spec.metadata_key: descriptor(root / "app" / spec.relative, targets[spec.metadata_key],
                                          spec, installed_root=root) for spec in LAUNCHERS}


def verify(value: dict, spec: SkillSpec = TASK, *, canonical: Path | None = None, installed_root: Path | None = None, allow_legacy: bool = False) -> None:
    if spec in PREVIOUS_SERVICE_FILES:
        allow_legacy = True
    if spec == AUTOMATION and isinstance(value, dict) and isinstance(value.get("files"), dict) and set(value["files"]) == set(PREVIOUS_AUTOMATION_FILES):
        allow_legacy = True          # an Automation skill without the wrapper is a valid previous generation, not corruption
    if spec == TASK and isinstance(value, dict) and isinstance(value.get("files"), dict) and set(value["files"]) == set(PREVIOUS_TASK_FILES):
        allow_legacy = True          # a Task skill shipped before references/execution.md is a valid previous generation, not corruption
    if spec == MESSAGING and isinstance(value, dict) and isinstance(value.get("files"), dict) and set(value["files"]) == set(PREVIOUS_MESSAGING_B6_FILES):
        allow_legacy = True          # the previous Messaging generation shipped before the authorization verifier
    if not validate_descriptor(value, spec, allow_legacy=allow_legacy):
        fail("installed_metadata_invalid", component="skill", phase="verify")
    target = Path(value["destination"])
    if _descriptor_inventory(target, value, spec, installed_root=installed_root, allow_legacy=allow_legacy) != value["files"]:
        fail("preflight_failed", component="skill", phase="verify", detail="skill_hash_mismatch")
    if canonical is not None:
        original = (_source_inventory(canonical, spec, installed_root) if spec in LAUNCHERS
                    else _descriptor_inventory(canonical, value, spec, installed_root=installed_root, allow_legacy=allow_legacy))
        if original != value["files"]:
            fail("preflight_failed", component="skill", phase="verify", detail="skill_hash_mismatch")
    executable = set(spec.executable_files)
    if allow_legacy and spec == TASK and set(value["files"]) == set(LEGACY_TASK_FILES):
        executable = set()
    elif allow_legacy and spec == MESSAGING and set(value["files"]) == set(LEGACY_MESSAGING_FILES):
        executable = {"scripts/zerospace-messaging"}
    if allow_legacy and spec == MESSAGING and set(value["files"]) == set(PREVIOUS_MESSAGING_B6_FILES):
        executable = {"scripts/zerospace-messaging"}
    if allow_legacy and spec == MESSAGING and set(value["files"]) == set(PREVIOUS_MESSAGING_FILES):
        executable = set()
    for item in (target, *target.rglob("*")):
        if item.is_symlink():
            if item != target / "scripts" / spec.name or _authorized_task_launcher(target, spec, installed_root) is None:
                fail("path_invalid", component="skill", phase="verify")
            continue
        expected = 0o700 if item.is_dir() or item.relative_to(target).as_posix() in executable else 0o600
        if stat.S_IMODE(item.stat().st_mode) != expected:
            fail("permissions_invalid", component="skill", phase="verify")


def verify_installed(metadata: dict, root: Path, *, allow_legacy: bool = False) -> None:
    generation = metadata_generation(metadata)
    specs = _generation_specs(generation)
    if not specs or (generation == "legacy" and not allow_legacy):
        fail("installed_metadata_invalid", component="skill", phase="verify")
    for spec in specs:
        legacy = generation == "legacy" and spec == TASK
        descriptor_value = metadata[spec.metadata_key]
        transition = spec == MESSAGING and isinstance(descriptor_value, dict) and set(descriptor_value.get("files", {})) == set(LEGACY_MESSAGING_FILES)
        verify(descriptor_value, spec, canonical=root / "app" / spec.relative, installed_root=root, allow_legacy=legacy or transition)


def is_allowed_destination(path: Path, root: Path, transaction_id: str | None = None) -> bool:
    if any(path == destination(spec) for spec in (*SPECS, CLAUDE)):
        return True
    # A rollback may restore Links after its entry has left the current receipt.
    if path.name == LINKS.name and path == destination(LINKS):
        return True
    candidates = [root / "config/installed-release.json"]
    if transaction_id:
        candidates.append(root.parent / f".installed-release.previous.{transaction_id}")
    import json
    for candidate in candidates:
        try:
            metadata = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        generation = metadata_generation(metadata)
        for spec in _generation_specs(generation):
            value = metadata.get(spec.metadata_key)
            if validate_descriptor(value, spec, allow_legacy=spec in {TASK, *PREVIOUS_SERVICE_FILES}) and path == Path(value["destination"]):
                return True
    return False


def repair_journal(root: Path) -> Path:
    return root.parent / ".ZeroSpace.skill-repair.json"


def _repair_record(metadata: dict) -> dict:
    specs = _generation_specs(metadata_generation(metadata))
    if not specs:
        fail("restore_failed", component="skill", phase="recovery")
    return {
        "release_id": metadata["release_id"],
        **{spec.metadata_key: metadata[spec.metadata_key] for spec in specs},
    }


def recover_repair(root: Path, metadata: dict) -> None:
    import json
    journal = repair_journal(root)
    if not journal.exists():
        return
    specs = _generation_specs(metadata_generation(metadata))
    if journal.is_symlink() or not specs or any(not validate_descriptor(metadata.get(spec.metadata_key), spec, allow_legacy=spec in {TASK, MESSAGING, *PREVIOUS_SERVICE_FILES}) for spec in specs):
        fail("restore_failed", component="skill", phase="recovery")
    try:
        if json.loads(journal.read_text()) != _repair_record(metadata):
            raise ValueError
    except (ValueError, OSError):
        fail("restore_failed", component="skill", phase="recovery")
    for spec in specs:
        value = metadata[spec.metadata_key]
        target = Path(value["destination"])
        stage = target.with_name(f".{spec.name}.repair-stage")
        safe_path(target)
        safe_path(stage)
        if spec == LINKS:
            # A matching old journal may have staged a repair for an external copy
            # which was deliberately removed. Do not bring it back during recovery.
            retired_links_target(metadata, root)
            if stage.exists() or stage.is_symlink():
                verify_retired_links_copy(stage, value, root)
                shutil.rmtree(stage)
                _sync(stage.parent)
            continue
        if target.exists():
            verify(value, spec, installed_root=root, allow_legacy=spec in {TASK, MESSAGING})
        else:
            if _descriptor_inventory(stage, value, spec, installed_root=root, allow_legacy=True) != value["files"]:
                fail("restore_failed", component="skill", phase="recovery")
            os.replace(stage, target)
            _sync(target.parent)
            verify(value, spec, installed_root=root, allow_legacy=spec in {TASK, MESSAGING})
        if stage.exists():
            if _descriptor_inventory(stage, value, spec, installed_root=root, allow_legacy=True) != value["files"]:
                fail("restore_failed", component="skill", phase="recovery")
            shutil.rmtree(stage)
    journal.unlink()
    _sync(journal.parent)


def _sync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def repair(source_root: Path, root: Path, metadata: dict, fault=lambda _: None) -> str:
    # Doctor has already authenticated the installed pair. Only that canonical
    # source can contain the Task -> bin/zerospace-task link; release payloads
    # and every other link must continue to pass the ordinary strict inventory.
    source_install = root if source_root == root / "app" / "skills" else None
    specs = _generation_specs(metadata_generation(metadata))
    if not specs:
        fail("update_incompatible", component="skill", phase="repair")
    if LINKS in specs:
        retired_links_target(metadata, root)
        specs = tuple(spec for spec in specs if spec != LINKS)
    for spec in specs:
        value = metadata.get(spec.metadata_key)
        source = source_root / spec.name
        if not validate_descriptor(value, spec) or _source_inventory(source, spec, source_install) != value["files"]:
            fail("update_incompatible", component="skill", phase="repair")
        if Path(value["destination"]) != destination(spec):
            fail("update_incompatible", component="skill", phase="repair", detail="skill_destination_changed")
        target = destination(spec)
        if target.exists():
            try:
                verify(value, spec, installed_root=root)
            except InstallerError as exc:
                if exc.detail == "skill_hash_mismatch":
                    actual = _descriptor_inventory(target, value, spec, installed_root=root)
                    differing = next((name for name in sorted(value["files"])
                                      if actual.get(name) != value["files"][name]), None)
                    if differing:
                        fail("preflight_failed", component="skill", phase="repair",
                             detail=f"skill_conflict:{spec.name}/{differing}")
                raise
    journal = repair_journal(root)
    if journal.is_symlink():
        fail("restore_failed", component="skill", phase="recovery")
    if journal.exists():
        # Installed bytes alone don't mean a repair finished: use the original
        # receipt to reconcile any staged moves and retire its durable journal.
        recover_repair(root, metadata)
        return "REPAIRED"
    if all(destination(spec).exists() for spec in specs):
        return "NOOP"

    for spec in specs:
        target = destination(spec)
        if target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        stage = target.with_name(f".{spec.name}.repair-stage")
        safe_path(stage)
        if stage.exists():
            if inventory(stage, spec, installed_root=root) != metadata[spec.metadata_key]["files"]:
                fail("preflight_failed", component="skill", phase="repair", detail="skill_stage_conflict")
            shutil.rmtree(stage)
        _stage_copy(source_root / spec.name, stage, spec)
        normalize(stage, spec, installed_root=source_install)
        if spec.name in (TASK.name, DATA.name):
            install_task_launcher_symlink(stage, root, spec)
        for name in spec.files:
            with (stage / name).open("rb") as handle:
                os.fsync(handle.fileno())
        for directory in sorted({(stage / name).parent for name in spec.files}, key=lambda path: len(path.parts), reverse=True):
            _sync(directory)
        _sync(stage)
        _sync(stage.parent)
    atomic_write_json(repair_journal(root), _repair_record(metadata))
    fault("SKILL_REPAIR_PREPARED")
    recover_repair(root, metadata)
    return "REPAIRED"
