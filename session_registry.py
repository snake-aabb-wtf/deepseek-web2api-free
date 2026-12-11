"""In-memory record of upstream chat sessions this process created.

Delete calls may only target ids stored here (or on the adapter that created
them). The registry is not a list of the account's web chats.
"""
from __future__ import annotations

import threading


class SessionRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owners: dict[str, str] = {}
        self._in_use: dict[str, int] = {}

    def record(self, account_id: str, session_id: str) -> None:
        if not account_id or not session_id:
            return
        with self._lock:
            self._owners[session_id] = account_id

    def owner(self, session_id: str) -> str | None:
        with self._lock:
            return self._owners.get(session_id)

    def forget(self, session_ids) -> None:
        with self._lock:
            for session_id in session_ids:
                self._owners.pop(session_id, None)

    def mark_in_use(self, session_id: str) -> None:
        if not session_id:
            return
        with self._lock:
            self._in_use[session_id] = self._in_use.get(session_id, 0) + 1

    def unmark_in_use(self, session_id: str) -> None:
        if not session_id:
            return
        with self._lock:
            count = self._in_use.get(session_id, 0) - 1
            if count <= 0:
                self._in_use.pop(session_id, None)
            else:
                self._in_use[session_id] = count

    def in_use(self, session_id: str) -> bool:
        with self._lock:
            return self._in_use.get(session_id, 0) > 0

    def reset(self) -> None:
        with self._lock:
            self._owners.clear()
            self._in_use.clear()


REGISTRY = SessionRegistry()
