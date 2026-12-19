"""Mutable runtime settings persisted under data/.

The WebUI settings switch writes this file. A missing file, or a missing key,
uses ``AUTO_DELETE_UPSTREAM_SESSIONS`` when that variable is set, and otherwise
defaults to deleting upstream chats created by this proxy.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path

from env_boot import load_project_env
from logger import get_logger

load_project_env()

log = get_logger("runtime_settings")

AUTO_DELETE_UPSTREAM_SESSIONS = "auto_delete_upstream_sessions"
_DEFAULT_PATH = Path(__file__).resolve().parent / "data" / "runtime_settings.json"
_LOCK = threading.Lock()
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def settings_path() -> Path:
    raw = os.environ.get("RUNTIME_SETTINGS_PATH", "").strip()
    if not raw:
        return _DEFAULT_PATH
    path = Path(raw)
    if not path.is_absolute():
        path = Path(__file__).resolve().parent / path
    return path


def _env_default() -> bool:
    raw = os.environ.get("AUTO_DELETE_UPSTREAM_SESSIONS", "").strip().lower()
    if raw in _FALSE:
        return False
    if raw in _TRUE:
        return True
    return True


def _read_file(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("runtime_settings_unreadable", extra={"error": type(exc).__name__})
        return {}
    return data if isinstance(data, dict) else {}


def _coerce_bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in _TRUE:
            return True
        if lowered in _FALSE:
            return False
    if value in (0, 1):
        return bool(value)
    return default


def auto_delete_upstream_sessions() -> bool:
    """Effective switch: persisted value, else env, else on."""
    return bool(get_settings()[AUTO_DELETE_UPSTREAM_SESSIONS])


def get_settings() -> dict:
    path = settings_path()
    with _LOCK:
        data = _read_file(path)
    if AUTO_DELETE_UPSTREAM_SESSIONS in data:
        enabled = _coerce_bool(data.get(AUTO_DELETE_UPSTREAM_SESSIONS), _env_default())
    else:
        enabled = _env_default()
    return {AUTO_DELETE_UPSTREAM_SESSIONS: enabled}


def update_settings(*, auto_delete_upstream_sessions: bool) -> dict:
    enabled = bool(auto_delete_upstream_sessions)
    path = settings_path()
    payload = {AUTO_DELETE_UPSTREAM_SESSIONS: enabled}
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=str(path.parent),
            text=True,
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(tmp_name, 0o600)
            except OSError:
                pass
            os.replace(tmp_name, path)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
    return payload
