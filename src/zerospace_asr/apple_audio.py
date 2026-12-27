"""Adapter for the verified native helper; it does not install assets or change configuration."""
from __future__ import annotations

import hashlib
import importlib
import json
import math
import os
from pathlib import Path
import selectors
import stat
import subprocess
import time
import wave

from .pcm import validate_pcm

DEFAULT_AUDIO_TIMEOUT = 240


class NativeAudioError(RuntimeError):
    """Closed failure of the helper, with no child process left running."""


class NativeAudioCleanupError(RuntimeError):
    """Fallback is not allowed while a child process has not been reaped."""


class NativeAudio:
    def __init__(self, executable: Path, sha256: str, locale: str, *, timeout: float = DEFAULT_AUDIO_TIMEOUT):
        if not executable.is_absolute() or len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
            raise ValueError("Invalid native audio identity.")
        if not locale or len(locale) > 128 or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in locale):
            raise ValueError("Explicit audio locale required.")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Invalid native audio timeout.")
        self.executable, self.sha256, self.locale, self.timeout = executable, sha256, locale, timeout

    def _run(self, *args: str, progress=None) -> dict:
        fd = os.open(self.executable, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or not info.st_mode & 0o111:
                raise NativeAudioError("native_audio_identity")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != self.sha256:
                    raise NativeAudioError("native_audio_identity")
        finally:
            os.close(fd)
        context = None
        try:
            lifetime = importlib.import_module("zerospace_installer.native_lifetime" if __package__ == "zerospace_installer" else "zerospace_messaging.native_lifetime")
        except ModuleNotFoundError as exc:
            if exc.name != "zerospace_messaging.native_lifetime":
                raise
        else:
            context = lifetime.current()
        if context is not None and context.stop_event.is_set():
            raise NativeAudioCleanupError("native_audio_stopping")
        environment = dict(os.environ)
        environment.pop("ZEROSPACE_NATIVE_CONTEXT", None)
        child = subprocess.Popen([str(self.executable), *args], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 close_fds=True, env=environment)
        output = bytearray()
        pending = bytearray()
        total = 0
        try:
            if context is not None:
                context.register(child)
            with selectors.DefaultSelector() as selector:
                os.set_blocking(child.stdout.fileno(), False)
                selector.register(child.stdout, selectors.EVENT_READ)
                deadline = time.monotonic() + self.timeout
                while selector.get_map() or child.poll() is None:
                    if context is not None and context.stop_event.is_set():
                        raise NativeAudioCleanupError("native_audio_stopping")
                    if time.monotonic() >= deadline:
                        raise NativeAudioError("native_audio_timeout")
                    for key, _ in selector.select(min(0.05, max(0, deadline - time.monotonic()))):
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            selector.unregister(key.fd)
                        else:
                            total += len(chunk)
                            if total > 4 * 1024 * 1024:
                                raise NativeAudioError("native_audio_output_limit")
                            if progress is None:
                                output.extend(chunk)
                            else:
                                pending.extend(chunk)
                                while b"\n" in pending:
                                    line, _, rest = pending.partition(b"\n")
                                    pending[:] = rest
                                    try:
                                        event = json.loads(line)
                                    except (ValueError, UnicodeError) as exc:
                                        raise NativeAudioError("native_audio_protocol") from exc
                                    if isinstance(event, dict) and event.get("event") == "download":
                                        fraction = event.get("fraction")
                                        if (output or type(fraction) not in (int, float)
                                                or not math.isfinite(fraction) or not 0 <= fraction <= 1):
                                            raise NativeAudioError("native_audio_protocol")
                                        progress(float(fraction))
                                    else:
                                        output.extend(line)
                if pending:
                    raise NativeAudioError("native_audio_protocol")
            if child.wait() != 0:
                raise NativeAudioError("native_audio_failed")
            try:
                result = json.loads(output)
            except (ValueError, UnicodeError) as exc:
                raise NativeAudioError("native_audio_protocol") from exc
            if not isinstance(result, dict) or result.get("status") != "OK":
                raise NativeAudioError("native_audio_protocol")
            return result
        finally:
            try:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)
                if context is not None:
                    context.release(child)
            except BaseException as exc:
                if context is not None:
                    context.mark_unclean()
                raise NativeAudioCleanupError("native_audio_cleanup_unconfirmed") from exc
            finally:
                child.stdout.close()

    def capabilities(self) -> dict:
        return self._run("capabilities", self.locale)

    def prepare_assets(self, progress=None) -> dict:
        return self._run("prepare-assets", self.locale, progress=progress or (lambda fraction: None))

    def decode(self, source: Path, target: Path) -> None:
        if target.exists() or target.is_symlink():
            raise NativeAudioError("native_audio_destination_exists")
        self._run("decode", str(source), str(target))
        try:
            validate_pcm(target)
        except (ValueError, EOFError, wave.Error) as exc:
            raise NativeAudioError("native_audio_invalid_pcm") from exc

    def transcribe(self, source: Path) -> dict:
        validate_pcm(source)
        result = self._run("transcribe", str(source), self.locale)
        text = result.get("transcript")
        language = result.get("language")
        if not isinstance(text, str) or not text.strip() or not isinstance(language, str) or not language:
            raise NativeAudioError("native_audio_empty_result")
        return {"success": True, "provider": "apple", "model": "SpeechTranscriber",
                "language": language, "transcript": text.strip(), "error": None}
