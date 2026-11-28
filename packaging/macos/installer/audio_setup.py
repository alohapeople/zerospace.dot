"""Preparación explícita de audio, bajo el bloqueo del instalador."""
from __future__ import annotations
import json
import os
from pathlib import Path
import sys
import time
from .errors import fail
from .metadata import atomic_write_json
try:
    from .installed_audio import adapter_from_app, installed_adapter, model_installed, selected_audio, whisper_installed
    from .apple_audio import NativeAudioCleanupError
    from .audio_plan import WHISPER_LANGUAGES, decide
except ModuleNotFoundError as exc:
    if exc.name not in {"installer.installed_audio", "installer.apple_audio", "installer.audio_plan"}:
        raise
    from zerospace_asr.installed_audio import adapter_from_app, installed_adapter, model_installed, selected_audio, whisper_installed
    from zerospace_asr.apple_audio import NativeAudioCleanupError
    from zerospace_asr.audio_plan import WHISPER_LANGUAGES, decide


def _capabilities(value: dict) -> dict:
    locales = value.get("supported_locales")
    if (type(value.get("available")) is not bool or type(value.get("ready")) is not bool
            or not isinstance(locales, list) or len(locales) > 256
            or any(not isinstance(item, str) or not item or len(item) > 128
                   or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in item)
                   for item in locales) or len(set(locales)) != len(locales)
            or (value.get("suggested_locale") is not None and value["suggested_locale"] not in locales)
            or (value.get("locale") is not None and value["locale"] not in locales)):
        raise ValueError("audio_capabilities_invalid")
    return value


def _whisper(root: Path) -> dict:
    return {"installed": whisper_installed(root), "supported_languages": list(WHISPER_LANGUAGES)}


def install_needs(app: Path, root: Path, locale: str | None, workspace: Path) -> dict:
    """Componentes de audio opcionales que debe adquirir una instalación o actualización.

    Consulta el helper ya verificado en el stage; no descarga, no infiere y no pide permisos.
    Un fallo transitorio del helper detiene la operación, nunca elige otro motor en silencio.
    """
    # Requirements come from this Mac's capabilities, not leftovers from an older release.
    needs = {"model": False, "ffmpeg": True, "engine": None}
    try:
        selection = selected_audio(root)
    except (OSError, ValueError):
        selection = None
    requested = locale or (selection["locale"] if selection else None)
    helper = app / "libexec/zerospace-audio"
    if helper.is_file() and not helper.is_symlink():
        os.chmod(helper, 0o755)  # Staged copy only; final modes are normalized after the swap.
    try:
        adapter = adapter_from_app(app, requested, timeout=30)
    except (OSError, ValueError):
        adapter = None
    try:
        if adapter is None:
            capabilities = None
        else:
            capabilities = _capabilities(adapter.capabilities())
            # One successful sample does not guarantee every real audio decodes.
        if locale is None and selection and selection["engine"] == "whisper":
            # An explicit persisted fallback remains selected until a new locale is requested.
            needs["engine"], needs["model"] = "whisper", True
        elif requested is not None:
            decision = decide(requested, capabilities, fallback_installed=whisper_installed(root))
            needs["engine"] = decision["engine"]
            needs["model"] = decision["engine"] == "whisper"
            value = {"locale": decision["locale"], "engine": decision["engine"]}
            if value != selection:
                destination = root / "config/audio.json"
                if ((root / "config").is_symlink() or destination.is_symlink()
                        or destination.exists() and not destination.is_file()):
                    raise ValueError("audio_config_invalid")
                atomic_write_json(workspace / "selected-audio.json", {"schema_version": 1, **value})
    except NativeAudioCleanupError:
        fail("NATIVE_CLEANUP_UNCONFIRMED", component="audio", phase="plan")
    except (OSError, ValueError, RuntimeError) as exc:
        fail("preflight_failed", component="audio", phase="plan", detail=str(exc))
    return needs


def execute(root: Path, locale: str | None = None) -> dict:
    deadline = time.monotonic() + (900 if locale else 30)
    def remaining():
        value = deadline - time.monotonic()
        if value <= 0:
            raise RuntimeError("audio_setup_timeout")
        return value
    try:
        selection = selected_audio(root)
        selected = selection["locale"] if selection else None
        engine = selection["engine"] if selection else None
        try:
            adapter = installed_adapter(root, locale or selected, timeout=min(30, remaining()))
            adapter_present = True
        except FileNotFoundError:
            adapter, adapter_present = None, False
        before = _capabilities(adapter.capabilities()) if adapter_present else None
        if locale is not None:
            decision = decide(locale, before, fallback_installed=whisper_installed(root))
            if decision["engine"] == "apple":
                resolved = decision["locale"]
                if not decision["ready"]:
                    def progress(fraction):
                        print(json.dumps({"phase": "audio-download", "fraction": fraction}), file=sys.stderr, flush=True)
                    adapter.locale = resolved
                    adapter.timeout = remaining()
                    _capabilities(adapter.prepare_assets(progress))
                    # A fresh process must see the installed module under the runtime identity.
                    adapter.timeout = min(30, remaining())
                    after = _capabilities(adapter.capabilities())
                    remaining()
                    if not after["ready"] or after["locale"] != resolved:
                        raise ValueError("audio_assets_unconfirmed")
                    before = after
                value = {"schema_version": 1, "locale": resolved}
                selected, engine = resolved, "apple"
            else:
                if decision["fallback_required"]:
                    # Previous language stays active; the engine is acquired by install/update, never here.
                    fail("AUDIO_PREPARATION_REQUIRED", component="audio", phase="setup", detail="whisper_not_installed")
                value = {"schema_version": 1, "locale": locale, "engine": "whisper"}
                selected, engine = locale, "whisper"
            if (root / "config").is_symlink() or (root / "config/audio.json").is_symlink():
                raise ValueError("audio_config_invalid")
            atomic_write_json(root / "config/audio.json", value)
        apple_ready = bool(before and before["ready"] and engine == "apple")
        whisper = _whisper(root)
        return {"available": bool(before and before["available"]), "ready": apple_ready or (engine == "whisper" and whisper["installed"]),
                "supported_locales": before["supported_locales"] if before and before["available"] else [],
                "selected_locale": selected,
                "suggested_locale": before.get("suggested_locale") if before and before["available"] else None,
                "engine": engine, "whisper": whisper}
    except NativeAudioCleanupError:
        fail("NATIVE_CLEANUP_UNCONFIRMED", component="audio", phase="setup")
    except (OSError, ValueError, RuntimeError) as exc:
        fail("preflight_failed", component="audio", phase="setup" if locale else "status", detail=str(exc))
