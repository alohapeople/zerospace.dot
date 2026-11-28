"""Contrato PCM común para Apple y la API pública ndarray de Whisper."""
from __future__ import annotations

from pathlib import Path
import wave


def validate_pcm(path: str | Path) -> None:
    with wave.open(str(path), "rb") as audio:
        if (audio.getnchannels(), audio.getframerate(), audio.getsampwidth(), audio.getcomptype()) != (1, 16000, 2, "NONE"):
            raise ValueError("Audio must be mono 16 kHz signed-16 PCM WAV.")
        remaining = audio.getnframes()
        if remaining <= 0:
            raise ValueError("Audio must contain PCM frames.")
        while remaining:
            chunk = audio.readframes(min(remaining, 65536))
            if not chunk or len(chunk) % 2:
                raise ValueError("Truncated PCM audio.")
            remaining -= len(chunk) // 2


def read_pcm(path: str | Path):
    import numpy as np

    validate_pcm(path)
    with wave.open(str(path), "rb") as audio:
        return np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2").astype(np.float32) / 32768.0
