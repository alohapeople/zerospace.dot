"""Saved audio selection; querying or transcribing never downloads assets."""
from __future__ import annotations
import json
import os
from pathlib import Path
import stat
from .apple_audio import DEFAULT_AUDIO_TIMEOUT, NativeAudio


def read_object(path: Path) -> dict:
    if any(parent.is_symlink() for parent in path.parents):
        raise ValueError("audio_path_invalid")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
            raise ValueError("audio_config_invalid")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(65537)
        if len(data) > 65536:
            raise ValueError("audio_config_invalid")
        value = json.loads(data)
        if not isinstance(value, dict):
            raise ValueError("audio_config_invalid")
        return value
    finally:
        os.close(fd)


MODEL_RELATIVE = "models/mlx-community--whisper-large-v3-turbo"
ENGINES = ("apple", "whisper")


def selected_audio(root: Path) -> dict | None:
    """Read the saved locale and engine. Older configurations without an engine use Apple."""
    try:
        value = read_object(root / "config/audio.json")
    except FileNotFoundError:
        return None
    if (set(value) not in ({"schema_version", "locale"}, {"schema_version", "locale", "engine"})
            or value["schema_version"] != 1 or not isinstance(value["locale"], str)
            or value.get("engine", "apple") not in ENGINES):
        raise ValueError("audio_config_invalid")
    return {"locale": value["locale"], "engine": value.get("engine", "apple")}


def selected_locale(root: Path) -> str | None:
    selection = selected_audio(root)
    return selection["locale"] if selection else None


def model_installed(root: Path) -> bool:
    """Check Whisper's model only; audio conversion is handled separately."""
    model = root / MODEL_RELATIVE
    return (not model.is_symlink() and (model / "config.json").is_file()
            and ((model / "weights.safetensors").is_file() or (model / "weights.npz").is_file()))


def whisper_installed(root: Path) -> bool:
    """Whisper is usable only with its model and its runtime wheels (both optional, installed together)."""
    return model_installed(root) and any((root / "app/venv").glob("lib/python*/site-packages/mlx_whisper"))


def adapter_from_app(app: Path, locale: str | None = None, *, timeout: float = DEFAULT_AUDIO_TIMEOUT) -> NativeAudio:
    descriptor = read_object(app / "audio-adapter.json")
    if (set(descriptor) != {"schema_version", "sha256"} or descriptor["schema_version"] != 1
            or not isinstance(descriptor["sha256"], str)):
        raise ValueError("audio_descriptor_invalid")
    executable = app / "libexec/zerospace-audio"
    if any(parent.is_symlink() for parent in executable.parents):
        raise ValueError("audio_path_invalid")
    return NativeAudio(executable, descriptor["sha256"], locale or "und", timeout=timeout)


def installed_adapter(root: Path, locale: str | None = None, *, timeout: float = DEFAULT_AUDIO_TIMEOUT) -> NativeAudio:
    return adapter_from_app(root / "app", locale, timeout=timeout)


def installation_root(model_path: str | None) -> Path | None:
    if not model_path:
        return None
    model = Path(model_path)
    if not model.is_absolute() or model.parent.name != "models":
        return None
    root = model.parent.parent
    return root if (root / "app/audio-adapter.json").exists() else None


def configured_adapter(model_path: str | None) -> NativeAudio | None:
    """Use the native adapter for conversion and for Apple recognition. None keeps the previous path."""
    root = installation_root(model_path)
    if root is None:
        return None  # Keep compatibility with older installations.
    selection = selected_audio(root)
    adapter = installed_adapter(root, selection["locale"] if selection else None)
    if selection and selection["engine"] == "whisper":
        return adapter  # Native conversion; Whisper handles recognition.
    if adapter.capabilities().get("available") is not True:
        return None
    return adapter


def configured_engine(model_path: str | None) -> tuple[str, str | None]:
    """Return the saved engine and locale, or use Apple automatic mode without a saved selection."""
    root = installation_root(model_path)
    selection = selected_audio(root) if root is not None else None
    return (selection["engine"], selection["locale"]) if selection else ("apple", None)
