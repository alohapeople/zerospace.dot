"""Preparación del clasificador de correo (Q8) por el instalador, una vez confirmado el commit y con el producto ya instalado.

No descarga ni verifica nada por su cuenta: invoca la CLI del producto (`zerospace-mail model prepare`), que ya reutiliza descarga reanudable,
verificación SHA-256, exclusión de preparaciones simultáneas y protección de la configuración. Los pesos y el runtime viven en models/, fuera de
la app. Preparar no activa el correo, no concede permisos y no cambia cuentas, cadencia ni canales. Después retira, solo si el nuevo está validado y
nada lo usa, la instalación gestionada del clasificador anterior (`model retire-legacy`). Un fallo se informa con una causa estable y es
reanudable; nunca hace fallar ni revierte la instalación ya confirmada."""
from __future__ import annotations

import json
import os
import subprocess
import tomllib
from pathlib import Path

PREPARE_TIMEOUT = 4 * 3600      # download + runtime; an interrupted run keeps its partial files and resumes on the next update
RETIRE_TIMEOUT = 1800


_PROBE = """
import sys
from pathlib import Path
from zerospace_mail import model, settings

cfg = settings.load(Path(sys.argv[1]))
spec = model.spec_for(cfg.local_model_repo, cfg.local_model_revision)
ready = bool(cfg.local_python and cfg.local_model_dir and spec and model.runtime_importable(
    Path(cfg.local_python), Path(cfg.local_model_dir), spec, timeout=5
))
raise SystemExit(0 if ready else 1)
"""


def observe_runtime(root: Path, *, run=subprocess.run) -> tuple[bool, str | None] | None:
    """Check imports in the configured local model interpreter without loading weights."""
    config = root / "config"
    path = config / "mail-classification.toml"
    try:
        with path.open("rb") as source:
            mail = tomllib.load(source).get("mail", {})
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return False, "mail_classifier_configuration_invalid"
    if not isinstance(mail, dict):
        return False, "mail_classifier_configuration_invalid"
    if mail.get("enabled") is not True or mail.get("classifier_enabled", True) is not True or mail.get("provider") != "local":
        return None
    try:
        result = run([str(root / "app/venv/bin/python"), "-B", "-I", "-c", _PROBE, str(config)],
                     capture_output=True, timeout=8, check=False)
    except subprocess.TimeoutExpired:
        return False, "mail_classifier_runtime_timeout"
    except (OSError, subprocess.SubprocessError):
        return False, "mail_classifier_runtime_unavailable"
    return (True, None) if result.returncode == 0 else (False, "mail_classifier_import_failed")


def _cli(root: Path, *arguments: str) -> list[str]:
    return [str(root / "app/venv/bin/python"), "-B", "-I", "-s", "-E", "-m", "zerospace_mail", "--config-dir", str(root / "config"), *arguments]


def _call(root: Path, arguments: list[str], timeout: float, run) -> tuple[int, dict]:
    env = {**os.environ, "ZEROSPACE_ROOT": str(root), "PYTHONDONTWRITEBYTECODE": "1"}
    result = run(_cli(root, *arguments), capture_output=True, text=True, timeout=timeout, env=env, check=False)
    try:
        data = json.loads(result.stdout) if result.stdout.strip() else {}
    except ValueError:
        data = {}
    return result.returncode, data if isinstance(data, dict) else {}


def ensure(root: Path, *, enabled: bool = True, run=subprocess.run) -> dict:
    """Never raises. {"status": "prepared" | "weights_only" | "failed" | "skipped", "cause"?, "legacy"?}"""
    root = Path(root)
    if not enabled:
        return {"status": "skipped", "cause": "test_mode"}
    if not (root / "app/venv/bin/python").is_file():
        return {"status": "failed", "cause": "product_python_missing", "resumable": True}
    models = str(root / "models")
    python = root / "toolchain/python/bin/python3.13"
    try:
        code, prepared = _call(root, ["model", "prepare", "--models-root", models, "--python", str(python)], PREPARE_TIMEOUT, run)
    except subprocess.TimeoutExpired:
        return {"status": "failed", "cause": "prepare_timeout", "resumable": True}
    except (OSError, subprocess.SubprocessError):
        return {"status": "failed", "cause": "prepare_not_started", "resumable": True}
    if code != 0 or prepared.get("weights_verified") is not True:
        return {"status": "failed", "cause": str(prepared.get("cause") or "prepare_failed")[:200], "resumable": True}
    if prepared.get("prepared") is not True:
        return {"status": "weights_only", "cause": "runtime_not_ready", "resumable": True}
    report: dict = {"status": "prepared"}
    try:
        _, legacy = _call(root, ["model", "retire-legacy", "--models-root", models], RETIRE_TIMEOUT, run)
    except (OSError, subprocess.SubprocessError):
        legacy = {"retired": False, "reason": "retire_not_completed"}
    report["legacy"] = {"retired": legacy.get("retired") is True, "reason": legacy.get("reason")}
    return report
