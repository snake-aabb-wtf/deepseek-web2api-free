"""
Per-request history for the admin dashboard ("request list"), mirroring the
``usage.jsonl`` idea from workbuddy2api.

Design:
  * Zero coupling to handler signatures: a ContextVar carries per-request
    context (set at route entry, read at existing stats record points).
    AnyIO copies the context into run_in_threadpool and keeps it for async
    generators, so stream and non-stream paths see the same context.
  * Bounded in memory (deque) + optionally persisted to
    data/request_history.jsonl so the list survives a restart.
  * Thread-safe: one lock guards both the ring buffer and the file.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from collections import deque
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone

from env_boot import load_project_env

load_project_env()

MAX_ROWS = 500
#: Whether to persist message bodies / reply text. Off by default: only
#: metadata (model, latency, outcome, tokens, account) is recorded unless
#: the operator opts in via REQUEST_LOG_CONTENT=1.
RECORD_CONTENT = os.environ.get("REQUEST_LOG_CONTENT", "").strip().lower() in ("1", "true", "yes", "on")
#: Whether to persist detailed metadata (client IP, tokens, request kind/route,
#: message count). Off by default: only model / latency / outcome and the
#: handling account (plus a timestamp and, on failure, an error message) are
#: recorded. Account email and id stay even when this switch is off.
RECORD_DETAIL = os.environ.get("REQUEST_LOG_DETAIL", "").strip().lower() in ("1", "true", "yes", "on")
#: Cap on the on-disk jsonl size (in lines). The file is rewritten to keep
#: only the newest MAX_FILE_LINES rows once it grows past the cap.
MAX_FILE_LINES = int(os.environ.get("REQUEST_LOG_MAX_LINES", "5000") or 5000)
_write_count = 0
# Runtime-adjustable via the web settings page (persisted to
# data/request_log_settings.json). Env vars only provide the initial default.
_detail_enabled = RECORD_DETAIL
_content_enabled = RECORD_CONTENT
_settings_path = ""
_settings_lock = threading.Lock()
_current: ContextVar[dict | None] = ContextVar("ds_request_ctx", default=None)
_buf: deque = deque(maxlen=MAX_ROWS)
_lock = threading.Lock()
_path = ""


def configure(base_dir: str) -> None:
    """Enable persistence. Safe to call more than once; only the first wins."""
    global _path
    if _path:
        return
    _path = os.path.join(base_dir, "data", "request_history.jsonl")
    global _settings_path
    _settings_path = os.path.join(base_dir, "data", "request_log_settings.json")
    _load_settings()
    _load()


def settings() -> dict:
    """Current runtime switches for the settings page."""
    return {"detail": bool(_detail_enabled), "content": bool(_content_enabled)}


def set_detail(enabled: bool) -> None:
    global _detail_enabled
    _detail_enabled = bool(enabled)
    _save_settings()


def set_content(enabled: bool) -> None:
    global _content_enabled
    _content_enabled = bool(enabled)
    _save_settings()


def _load_settings() -> None:
    global _detail_enabled, _content_enabled
    if not _settings_path or not os.path.exists(_settings_path):
        return
    try:
        with open(_settings_path, "r", encoding="utf-8") as f:
            d = json.load(f)
        if "detail" in d:
            _detail_enabled = bool(d["detail"])
        if "content" in d:
            _content_enabled = bool(d["content"])
    except Exception:  # noqa: BLE001
        pass


def _save_settings() -> None:
    if not _settings_path:
        return
    with _settings_lock:
        try:
            tmp = _settings_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"detail": bool(_detail_enabled), "content": bool(_content_enabled)}, f)
            os.replace(tmp, _settings_path)
        except Exception:  # noqa: BLE001
            pass


def _load() -> None:
    if not _path or not os.path.exists(_path):
        return
    try:
        with open(_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    _buf.append(json.loads(line))
                except Exception:  # noqa: BLE001 - skip a truncated line
                    pass
    except Exception:  # noqa: BLE001
        pass


def begin(ctx: dict) -> None:
    """Start tracking the current request. ``ctx`` is a plain metadata dict."""
    row = dict(ctx)
    if not _content_enabled:
        row.pop("messages", None)
    now = time.time()
    row["at"] = now
    row["iso"] = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")
    row["_t0"] = now
    _current.set(row)


def set_account(email: str = "", account_id: str = "") -> None:
    """Attach the account that handled this request. Safe no-op if no begin()."""
    row = _current.get()
    if row is not None:
        row["account"] = email or ""
        row["account_id"] = account_id or ""


def finish(success: bool = True, prompt_tokens: int = 0,
           completion_tokens: int = 0, error=None, cancelled: bool = False,
           content=None, **extra) -> None:
    """Finalise the current request. No-op when ``begin`` was never called."""
    ctx = _current.get()
    if not ctx:
        return
    row = dict(ctx)
    t0 = row.pop("_t0", time.time())
    row["elapsed_ms"] = int((time.time() - t0) * 1000)
    row["outcome"] = "cancelled" if cancelled else ("completed" if success else "failed")
    row["prompt_tokens"] = int(prompt_tokens or 0)
    row["completion_tokens"] = int(completion_tokens or 0)
    if error is not None:
        row["error"] = str(error)[:500]
    if content is not None and _content_enabled:
        row["content"] = content
    row.update(extra)
    # Default: keep model / latency / outcome / handling account (+timestamp, +error).
    # Other metadata and message/reply bodies stay opt-in.
    if not _detail_enabled:
        for _k in ("ip", "n_msgs", "route", "kind", "stream",
                   "prompt_tokens", "completion_tokens"):
            row.pop(_k, None)
    if not _content_enabled:
        row.pop("messages", None)
        row.pop("content", None)
    with _lock:
        _buf.append(row)
        if _path:
            try:
                _append_line(row)
            except Exception:  # noqa: BLE001 - logging must never break a request
                pass
    _current.set(None)


def _append_line(row: dict) -> None:
    """Append one row to the jsonl and enforce the on-disk line cap."""
    global _write_count
    parent = os.path.dirname(_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    _write_count += 1
    if _write_count >= MAX_FILE_LINES:
        _trim_file()
        _write_count = 0


def _trim_file() -> None:
    """Rewrite the jsonl keeping only the newest MAX_FILE_LINES rows."""
    tmp_name = None
    try:
        parent = os.path.dirname(_path) or "."
        os.makedirs(parent, exist_ok=True)
        with open(_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
        if len(lines) <= MAX_FILE_LINES:
            return
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{os.path.basename(_path)}.",
            suffix=".tmp",
            dir=parent,
            text=True,
        )
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.writelines(lines[-MAX_FILE_LINES:])
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, _path)
        tmp_name = None
        os.chmod(_path, 0o600)
    except Exception:  # noqa: BLE001
        pass
    finally:
        if tmp_name and os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def recent(limit: int = 100, offset: int = 0) -> list[dict]:
    """Return rows newest-first, paginated by ``offset``/``limit``."""
    with _lock:
        rows = list(_buf)
    rows.reverse()
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 100
    try:
        offset = int(offset)
    except (TypeError, ValueError):
        offset = 0
    offset = max(0, offset)
    return rows[offset:offset + max(1, min(limit, MAX_ROWS))]


def count() -> int:
    with _lock:
        return len(_buf)
