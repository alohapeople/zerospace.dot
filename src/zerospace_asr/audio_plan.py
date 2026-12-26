"""Choose an audio engine without I/O or downloads.

Use Apple when it is available and supports the selected language. Otherwise, Whisper detects
the language automatically; the selection neither gates Whisper nor becomes a parameter."""
from __future__ import annotations

# User-facing locale choices shared by the installer and ZeroSpace Panel.
LOCALES = ("de_AT de_CH de_DE en_AU en_CA en_GB en_IE en_IN en_NZ en_SG en_US en_ZA "
           "es_CL es_ES es_MX es_US fr_BE fr_CA fr_CH fr_FR it_CH it_IT ja_JP ko_KR "
           "pt_BR pt_PT yue_CN zh_CN zh_HK zh_TW").split()

# mlx-whisper 0.4.3 tokenizer.LANGUAGES codes; the interface localizes the display names.
WHISPER_LANGUAGES = (
    "en zh de es ru ko fr ja pt tr pl ca nl ar sv it id hi fi vi he uk el ms cs ro da hu ta no th ur hr bg lt la mi "
    "ml cy sk te fa lv bn sr az sl kn et mk br eu is hy ne mn bs kk sq sw gl mr pa si km sn yo so af oc ka be tg sd gu "
    "am yi lo uz fo ht ps tk nn mt sa lb my bo tl mg as tt haw ln ha ba jw su yue"
).split()
assert len(WHISPER_LANGUAGES) == 100 and len(set(WHISPER_LANGUAGES)) == 100

def apple_locale(capabilities: dict | None, requested: str) -> str | None:
    """Return Apple's resolved locale for `requested` if Apple is available and supports it."""
    if not capabilities or capabilities.get("available") is not True:
        return None
    resolved = capabilities.get("locale")
    return resolved if isinstance(resolved, str) and resolved in capabilities.get("supported_locales", []) else None


def decide(requested: str, capabilities: dict | None, *, fallback_installed: bool) -> dict:
    """Use Apple for a supported locale even if assets are missing; otherwise, use Whisper with automatic detection."""
    resolved = apple_locale(capabilities, requested)
    if resolved is not None:
        return {"engine": "apple", "locale": resolved, "ready": capabilities.get("ready") is True and capabilities.get("locale") == resolved,
                "fallback_required": False}
    return {"engine": "whisper", "locale": requested, "ready": fallback_installed, "fallback_required": not fallback_installed}
