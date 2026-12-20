"""Issue #35: busy accounts queue, recovery starts on first error, 503/429 backoff."""
from __future__ import annotations

import threading
import time

import pytest
from fastapi.testclient import TestClient

import server
from account_pool import AccountPool
from adapter import RateLimitError


@pytest.fixture
def isolated_pool(monkeypatch, tmp_path):
    monkeypatch.setenv("ACCOUNT_STORE_PATH", str(tmp_path / "accounts.json"))
    monkeypatch.setenv("ACCOUNT_ACQUIRE_WAIT_SECONDS", "0.4")
    monkeypatch.setenv("ACCOUNT_RECOVERY_DELAY_SECONDS", "0")
    pool = AccountPool()
    monkeypatch.setattr(server, "pool", pool)
    monkeypatch.setattr(server, "_check_api_auth", lambda _: None)
    monkeypatch.setattr(server, "_check_rate_limit", lambda _: {})
    return pool


class _BlockingAdapter:
    def __init__(self, hold: threading.Event, started: threading.Event):
        self.hold = hold
        self.started = started
        self.files = None

    def set_session_created_callback(self, callback):
        self._callback = callback

    def create_session(self):
        if getattr(self, "_callback", None):
            self._callback("sess-queue")
        return "sess-queue"

    def chat(self, session_id, prompt, **kwargs):
        self.started.set()
        self.hold.wait(2)
        ready = kwargs.get("ready_out")
        if isinstance(ready, dict):
            ready["response_message_id"] = 2
            ready["session_id"] = session_id
        return "queued-ok", ""

    def delete_chat_sessions(self, session_ids, account_id=None):
        return None

    def forget_created_sessions(self, session_ids):
        return None


def _post_chat(client):
    return client.post("/v1/chat/completions", json={
        "model": "deepseek-chat",
        "stream": False,
        "messages": [{"role": "user", "content": "hi"}],
    })


def test_second_request_waits_for_busy_account(isolated_pool):
    hold = threading.Event()
    started = threading.Event()
    account = isolated_pool.add(token="tok", cookies="cookie", email="one")
    account._adapter = _BlockingAdapter(hold, started)

    results = []

    def first():
        with TestClient(server.app) as http:
            results.append(("first", _post_chat(http)))

    worker = threading.Thread(target=first)
    worker.start()
    assert started.wait(2)

    def release_later():
        time.sleep(0.1)
        hold.set()

    threading.Thread(target=release_later).start()
    with TestClient(server.app) as http:
        second = _post_chat(http)
    worker.join(2)
    assert results and results[0][1].status_code == 200
    assert second.status_code == 200
    assert second.json()["choices"][0]["message"]["content"] == "queued-ok"


def test_wait_timeout_returns_503_with_retry_after(isolated_pool, monkeypatch):
    monkeypatch.setenv("ACCOUNT_ACQUIRE_WAIT_SECONDS", "0.2")
    hold = threading.Event()
    started = threading.Event()
    account = isolated_pool.add(token="tok", cookies="cookie", email="one")
    account._adapter = _BlockingAdapter(hold, started)

    first_client = TestClient(server.app)
    first_client.__enter__()
    thread = threading.Thread(target=lambda: _post_chat(first_client))
    thread.start()
    assert started.wait(2)
    try:
        with TestClient(server.app) as http:
            second = _post_chat(http)
        assert second.status_code == 503
        assert second.headers.get("Retry-After")
        assert "busy" in second.json()["detail"].lower()
    finally:
        hold.set()
        thread.join(2)
        first_client.__exit__(None, None, None)


def test_empty_pool_fails_immediately_with_retry_after(isolated_pool):
    started = time.time()
    with TestClient(server.app) as http:
        response = _post_chat(http)
    assert time.time() - started < 0.3
    assert response.status_code == 503
    assert response.headers.get("Retry-After")
    assert "No accounts configured" in response.json()["detail"]


def test_all_error_pool_fails_immediately_with_retry_after(isolated_pool):
    account = isolated_pool.add(token="tok", cookies="cookie", email="one")
    account.state = "error"
    started = time.time()
    with TestClient(server.app) as http:
        response = _post_chat(http)
    assert time.time() - started < 0.3
    assert response.status_code == 503
    assert response.headers.get("Retry-After")
    assert "error" in response.json()["detail"].lower()


def test_upstream_429_includes_retry_after(isolated_pool, monkeypatch):
    account = isolated_pool.add(token="tok", cookies="cookie", email="one")

    class _RateLimited(_BlockingAdapter):
        def chat(self, session_id, prompt, **kwargs):
            raise RateLimitError("too frequent")

    account._adapter = _RateLimited(threading.Event(), threading.Event())
    with TestClient(server.app) as http:
        response = _post_chat(http)
    assert response.status_code == 429
    assert response.headers.get("Retry-After")


def test_release_frees_slot_before_slow_session_delete(isolated_pool, monkeypatch):
    account = isolated_pool.add(token="tok", cookies="cookie", email="one")
    delete_started = threading.Event()
    allow_delete = threading.Event()
    released_during_delete = []

    class _SlowDelete(_BlockingAdapter):
        def chat(self, session_id, prompt, **kwargs):
            ready = kwargs.get("ready_out")
            if isinstance(ready, dict):
                ready["response_message_id"] = 2
                ready["session_id"] = session_id
            return "done", ""

        def delete_chat_sessions(self, session_ids, account_id=None):
            delete_started.set()
            released_during_delete.append(account.state == "idle")
            allow_delete.wait(2)

    account._adapter = _SlowDelete(threading.Event(), threading.Event())
    monkeypatch.setattr(server, "auto_delete_upstream_sessions", lambda: True)

    with TestClient(server.app) as http:
        response = _post_chat(http)
    assert response.status_code == 200
    assert delete_started.wait(2)
    assert released_during_delete == [True]
    acquired = isolated_pool.acquire()
    assert acquired is account
    isolated_pool.release(acquired)
    allow_delete.set()
    assert server.wait_upstream_session_cleanup()


def test_background_delete_skips_cached_session(isolated_pool, monkeypatch):
    account = isolated_pool.add(token="tok", cookies="cookie", email="one")
    deleted = []

    class _CacheAdapter(_BlockingAdapter):
        def chat(self, session_id, prompt, **kwargs):
            ready = kwargs.get("ready_out")
            if isinstance(ready, dict):
                ready["response_message_id"] = 2
                ready["session_id"] = session_id
            return "cached", ""

        def delete_chat_sessions(self, session_ids, account_id=None):
            deleted.append(list(session_ids))

    account._adapter = _CacheAdapter(threading.Event(), threading.Event())
    with TestClient(server.app) as http:
        response = http.post(
            "/v1/chat/completions",
            headers={"X-Conversation-Id": "keep-me"},
            json={
                "model": "deepseek-chat",
                "stream": False,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert response.status_code == 200
    assert server.wait_upstream_session_cleanup()
    assert deleted == []


@pytest.mark.parametrize("raw", ["inf", "-inf", "nan", "Inf", "+Infinity"])
def test_nonfinite_acquire_wait_falls_back_to_default(monkeypatch, raw):
    monkeypatch.setenv("ACCOUNT_ACQUIRE_WAIT_SECONDS", raw)
    assert server._account_acquire_wait_seconds() == 30.0
