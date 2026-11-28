"""Elección de motor de audio: catálogo Whisper y decisión. Sin E/S ni descargas.

Apple es el motor cuando reconoce el idioma elegido. En cualquier otro caso (idioma no soportado o Apple no disponible) el motor es Whisper, que
detecta el idioma solo: la selección no es una condición para elegirlo ni se le pasa como parámetro."""
from __future__ import annotations

# Catálogo real de mlx-whisper 0.4.3 (tokenizer.LANGUAGES), solo códigos; los nombres los localiza la interfaz.
WHISPER_LANGUAGES = (
    "en zh de es ru ko fr ja pt tr pl ca nl ar sv it id hi fi vi he uk el ms cs ro da hu ta no th ur hr bg lt la mi "
    "ml cy sk te fa lv bn sr az sl kn et mk br eu is hy ne mn bs kk sq sw gl mr pa si km sn yo so af oc ka be tg sd gu "
    "am yi lo uz fo ht ps tk nn mt sa lb my bo tl mg as tt haw ln ha ba jw su yue"
).split()
assert len(WHISPER_LANGUAGES) == 100 and len(set(WHISPER_LANGUAGES)) == 100

def apple_locale(capabilities: dict | None, requested: str) -> str | None:
    """Locale que Apple resuelve para `requested`, solo si está disponible y soportado."""
    if not capabilities or capabilities.get("available") is not True:
        return None
    resolved = capabilities.get("locale")
    return resolved if isinstance(resolved, str) and resolved in capabilities.get("supported_locales", []) else None


def decide(requested: str, capabilities: dict | None, *, fallback_installed: bool) -> dict:
    """Elige motor para `requested`. Apple soportado gana aunque falten recursos; si Apple no lo soporta, Whisper con detección automática."""
    resolved = apple_locale(capabilities, requested)
    if resolved is not None:
        return {"engine": "apple", "locale": resolved, "ready": capabilities.get("ready") is True and capabilities.get("locale") == resolved,
                "fallback_required": False}
    return {"engine": "whisper", "locale": requested, "ready": fallback_installed, "fallback_required": not fallback_installed}
