"""Bounded distribution of the versioned global skills; no Task execution."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import stat

from .errors import InstallerError, fail
from .metadata import atomic_write_json, sha256_file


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
    ("SKILL.md", "agents/openai.yaml", "references/notifications.md", "references/setup.md", "references/operations.md", "scripts/zerospace-mail"),
    ("scripts/zerospace-mail",),
)
INBOX_ZERO = SkillSpec("inbox_zero_skill", "zerospace-inbox-zero", ("SKILL.md", "agents/openai.yaml"), ())
CALENDAR = SkillSpec(
    "calendar_skill",
    "zerospace-calendar",
    ("SKILL.md", "agents/openai.yaml", "scripts/zerospace-calendar"),
    ("scripts/zerospace-calendar",),
)
NOTES = SkillSpec("notes_skill", "zerospace-notes", ("SKILL.md", "scripts/zerospace-notes"), ("scripts/zerospace-notes",))
CONTACTS = SkillSpec("contacts_skill", "zerospace-contacts", ("SKILL.md", "scripts/zerospace-contacts"), ("scripts/zerospace-contacts",))
REMINDERS = SkillSpec("reminders_skill", "zerospace-reminders", ("SKILL.md", "scripts/zerospace-reminders"), ("scripts/zerospace-reminders",))
LOCAL_SERVICES = (NOTES, CONTACTS, REMINDERS)
DOCTOR = SkillSpec("doctor_skill", "zerospace-doctor", ("SKILL.md", "agents/openai.yaml", "scripts/zerospace-doctor"), ("scripts/zerospace-doctor",))
LINKS = SkillSpec("links_skill", "zerospace-links", ("SKILL.md", "agents/openai.yaml"), ())
SECRETS = SkillSpec("secrets_skill", "zerospace-secrets", ("SKILL.md", "agents/openai.yaml", "scripts/zerospace-secrets"), ("scripts/zerospace-secrets",))
CLAUDE = SkillSpec("claude_skill", "zerospace-claude", ("SKILL.md",), ())
BROWSER = SkillSpec("browser_skill", "zerospace-browser",
                    ("SKILL.md", "LICENSE", "agents/openai.yaml", "bin/agent-browser", "scripts/zerospace-browser"),
                    ("bin/agent-browser", "scripts/zerospace-browser"))
SECRETS_GENERATION = (TASK, MESSAGING, CHANNEL, PLANNER, AUTOMATION, MAIL, CALENDAR, *LOCAL_SERVICES, DOCTOR, LINKS, SECRETS)
INBOX_GENERATION = (*SECRETS_GENERATION, INBOX_ZERO)
BROWSER_GENERATION = (*INBOX_GENERATION, BROWSER)
DESKTOP = SkillSpec("desktop_skill", "zerospace-desktop", ("SKILL.md",), ())
SPECS = (*BROWSER_GENERATION, DESKTOP)
# Older receipts and an interrupted removal still need to recognize the retired skill.
KNOWN_SPECS = (*SPECS, CLAUDE)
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
                              *, retired_launcher: Path | None = None) -> Path | None:
    """Return the canonical launcher for the sole installed Task link."""

    if spec != TASK:
        return None
    script = path / "scripts/zerospace-task"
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
    if not target.is_absolute() or target.name != "zerospace-task" or target.parent.name != "bin":
        fail("path_invalid", component="skill", phase="verify", detail="task_launcher_target")
    launcher = installed_root / "bin/zerospace-task"
    if target != launcher or any(item.is_symlink() for item in (installed_root, launcher.parent, launcher)):
        fail("path_invalid", component="skill", phase="verify", detail="task_launcher_target")
    # Only a recognized retirement may project the absent canonical launcher
    # from the verified stage. Keep the USER link itself untouched.
    if retired_launcher is not None and not launcher.parent.exists():
        target = retired_launcher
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


def install_task_launcher_symlink(skill_path: Path, root: Path) -> None:
    """Replace the staged/installed Task script with the one canonical link."""

    launcher = root / "bin/zerospace-task"
    if (
        root.is_symlink()
        or launcher.is_symlink()
        or not launcher.is_file()
        or launcher.stat().st_uid != os.getuid()
        or stat.S_IMODE(launcher.stat().st_mode) != 0o700
        or not os.access(launcher, os.X_OK)
    ):
        fail("path_invalid", component="skill", phase="verify", detail="task_launcher_target")
    script = skill_path / "scripts/zerospace-task"
    if script.is_symlink():
        _authorized_task_launcher(skill_path, TASK, root)
    elif not script.is_file():
        fail("asset_missing", component="skill", phase="verify")
    script.unlink()
    script.symlink_to(launcher)
    _sync(skill_path / "scripts")


def _skill_entries(path: Path, spec: SkillSpec, installed_root: Path | None, retired_launcher: Path | None):
    safe_path(path)
    if not path.is_dir():
        fail("asset_missing", component="skill", phase="verify")
    entries = list(path.rglob("*"))
    launcher = _authorized_task_launcher(path, spec, installed_root, retired_launcher=retired_launcher)
    for item in entries:
        if item.is_symlink():
            if item != path / "scripts/zerospace-task" or launcher is None:
                fail("path_invalid", component="skill", phase="verify")
        elif not (item.is_dir() or item.is_file()):
            fail("path_invalid", component="skill", phase="verify")
    names = {p.relative_to(path).as_posix() for p in entries if p.is_file() or p.is_symlink()}
    directories = {p.relative_to(path).as_posix() for p in entries if p.is_dir()}
    return names, directories, launcher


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
    return {name: sha256_file(launcher if launcher is not None and name == "scripts/zerospace-task" else path / name)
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
    return {"destination": str(target), "files": inventory(source, spec, installed_root=installed_root)}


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
    if DESKTOP.metadata_key in value:
        previous = {key: item for key, item in value.items() if key != DESKTOP.metadata_key}
        return ("desktop" if validate_descriptor(value[DESKTOP.metadata_key], DESKTOP)
                and metadata_generation(previous) == "browser" else "invalid")
    if BROWSER.metadata_key in value:
        previous = {key: item for key, item in value.items() if key != BROWSER.metadata_key}
        return ("browser" if validate_descriptor(value[BROWSER.metadata_key], BROWSER)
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
                and all(validate_descriptor(value.get(spec.metadata_key), spec) for spec in LOCAL_SERVICES) else "invalid")
    if CALENDAR.metadata_key in value:
        previous = {key: item for key, item in value.items() if key != CALENDAR.metadata_key}
        return ("calendar" if metadata_generation(previous) == "mail"
                and validate_descriptor(value[CALENDAR.metadata_key], CALENDAR) else "invalid")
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
        return SPECS
    return ()


def _descriptor_inventory(path: Path, value: dict, spec: SkillSpec, *, installed_root: Path | None = None, allow_legacy: bool = False) -> dict[str, str]:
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
            actual = _descriptor_inventory(path, value, spec, installed_root=installed_root, allow_legacy=True)
        except InstallerError as exc:
            if candidate is None or exc.detail != "skill_inventory_invalid":
                raise
            # Candidate releases may add or retire files. Validate that entire
            # shape separately; never accept a mixture of the two inventories.
            actual = inventory(path, spec, installed_root=installed_root)
        if actual != value["files"] and actual != candidate:
            differing = next((name for name in sorted(actual.keys() | value["files"].keys())
                              if actual.get(name) != value["files"].get(name)), "SKILL.md")
            fail("preflight_failed", component="skill", phase="preflight",
                 detail=f"skill_conflict:{spec.name}/{differing}")


def prepare_all(source_root: Path, root: Path, stage_root: Path, previous: dict | None,
                *, retired_launcher: Path | None = None) -> tuple[list[tuple[Path | None, Path]], dict[str, Path]]:
    pairs: list[tuple[Path | None, Path]] = []
    targets: dict[str, Path] = {}
    stage_root.mkdir(parents=True, mode=0o700)
    old_task = previous.get(TASK.metadata_key) if previous else None
    for spec in SPECS:
        source = source_root / spec.name
        normalize(source, spec)
        expected = inventory(source, spec)
        target = destination(spec)
        previous_value = previous.get(spec.metadata_key) if previous else None
        if previous_value:
            _verify_previous(previous_value, root / "app" / spec.relative, spec, root, expected, replacing=target)
        targets[spec.metadata_key] = target
        ancestor = next(path for path in (target.parent, *target.parents) if path.exists())
        if ancestor.stat().st_dev != stage_root.parent.stat().st_dev:
            fail("path_invalid", component="skill", phase="preflight", detail="skill_cross_device_unsupported")
        if target.exists():
            managed = previous_value is not None and Path(previous_value["destination"]) == target
            if managed:
                # The receipt owns these paths even when their contents changed
                # or a file was deleted. Never discard unrecognized additions.
                names, directories, _ = _skill_entries(target, spec, root, retired_launcher)
                owned = tuple(previous_value["files"])
                managed = names <= set(owned) and directories <= _expected_directories(owned)
            if not managed:
                actual = inventory(target, spec, installed_root=root, retired_launcher=retired_launcher)
                if actual != expected:
                    fail("preflight_failed", component="skill", phase="preflight", detail="skill_conflict")
                if retired_launcher is not None:
                    # A recognized reinstall rematerializes the Task link target.
                    continue
        staged = stage_root / spec.name
        shutil.copytree(source, staged)
        normalize(staged, spec)
        pairs.append((staged, target))

    if previous and CLAUDE.metadata_key in previous:
        retired = previous[CLAUDE.metadata_key]
        _verify_previous(retired, root / "app" / CLAUDE.relative, CLAUDE, root)
        old_path = Path(retired["destination"])
        if old_path.exists():
            pairs.append((None, old_path))

    if old_task:
        old_target = Path(old_task["destination"])
        if old_target != targets[TASK.metadata_key] and old_target.exists():
            pairs.insert(0, (None, old_target))
    return pairs, targets


def verify(value: dict, spec: SkillSpec = TASK, *, canonical: Path | None = None, installed_root: Path | None = None, allow_legacy: bool = False) -> None:
    if spec == MAIL and isinstance(value, dict) and isinstance(value.get("files"), dict) and set(value["files"]) == set(PREVIOUS_MAIL_FILES):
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
    if canonical is not None and _descriptor_inventory(canonical, value, spec, installed_root=installed_root, allow_legacy=allow_legacy) != value["files"]:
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
            if item != target / "scripts/zerospace-task" or _authorized_task_launcher(target, spec, installed_root) is None:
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
    if any(path == destination(spec) for spec in KNOWN_SPECS):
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
            if validate_descriptor(value, spec, allow_legacy=spec in {TASK, MAIL}) and path == Path(value["destination"]):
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
    if journal.is_symlink() or not specs or any(not validate_descriptor(metadata.get(spec.metadata_key), spec, allow_legacy=spec in {TASK, MESSAGING, MAIL}) for spec in specs):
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
    specs = _generation_specs(metadata_generation(metadata))
    if not specs:
        fail("update_incompatible", component="skill", phase="repair")
    for spec in specs:
        value = metadata.get(spec.metadata_key)
        source = source_root / spec.name
        if not validate_descriptor(value, spec) or inventory(source, spec) != value["files"]:
            fail("update_incompatible", component="skill", phase="repair")
        if Path(value["destination"]) != destination(spec):
            fail("update_incompatible", component="skill", phase="repair", detail="skill_destination_changed")
        target = destination(spec)
        if target.exists():
            verify(value, spec, installed_root=root)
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
        shutil.copytree(source_root / spec.name, stage)
        normalize(stage, spec)
        if spec == TASK:
            install_task_launcher_symlink(stage, root)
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
