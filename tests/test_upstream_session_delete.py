"""Auto-delete of upstream chats this proxy created.

The live DeepSeek account is not contacted. HTTP is replaced with fakes, and
the only tokens in this file are placeholders.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import adapter as adapter_mod
import admin
import server
from account_pool import AccountPool
from adapter import DeepSeekAdapter, RateLimitError
from runtime_settings import (
    auto_delete_upstream_sessions,
    get_settings,
    settings_path,
    update_settings,
)
from session_cache import ChatSession, SessionCache
from session_registry import REGISTRY


@pytest.fixture(autouse=True)
def isolated_runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNTIME_SETTINGS_PATH", str(tmp_path / "runtime_settings.json"))
    monkeypatch.delenv("AUTO_DELETE_UPSTREAM_SESSIONS", raising=False)
    REGISTRY.reset()
    yield
    REGISTRY.reset()


def _quiet_pool(monkeypatch):
    monkeypatch.setattr(server.pool, "release", lambda acct, lease=None: None)
    monkeypatch.setattr(server._UPSTREAM_LIMITER, "release", lambda: None)


class _Account:
    def __init__(self, adapter):
        self.id = "account-a"
        self.adapter = adapter
        self.token = "placeholder-token"
        self.cookies = "session=placeholder"
        self.state = "busy"
        self.error_count = 0
        self.last_error = ""


class _RecordingAdapter:
    """Stands in for DeepSeekAdapter without opening a connection."""

    def __init__(self):
        self._callback = None
        self.deleted: list[list[str]] = []
        self.forgotten: list[list[str]] = []
        self.events: list[tuple] = []
        self._n = 0
        self.extra_on_chat = 0
        self.replace_on_chat = False
        self.fail_delete = False
        self.raise_on_chat: Exception | None = None

    def set_session_created_callback(self, callback):
        self._callback = callback

    def create_session(self) -> str:
        self._n += 1
        session_id = f"s{self._n}"
        self.events.append(("create", session_id))
        if self._callback is not None:
            self._callback(session_id)
        return session_id

    def chat(self, session_id, prompt, **kwargs):
        self.events.append(("chat", session_id))
        if self.raise_on_chat is not None:
            raise self.raise_on_chat
        ready = kwargs.get("ready_out")
        current = session_id
        for _ in range(self.extra_on_chat):
            current = self.create_session()
        if isinstance(ready, dict):
            ready["response_message_id"] = 4
            ready["session_id"] = current if self.replace_on_chat else session_id
        return "hello from upstream", ""

    def chat_stream(self, session_id, prompt, **kwargs):
        self.events.append(("chat", session_id))
        ready = kwargs.get("ready_out")
        if isinstance(ready, dict):
            ready["response_message_id"] = 4
            ready["session_id"] = session_id
        yield "hello"
        yield {"__type": "status", "status": "FINISHED"}

    def delete_chat_sessions(self, session_ids, account_id=None):
        self.events.append(("delete", list(session_ids)))
        self.deleted.append(list(session_ids))
        if self.fail_delete:
            raise RuntimeError("cleanup failed")

    def forget_created_sessions(self, session_ids):
        self.forgotten.append(list(session_ids))


def _bind(monkeypatch, recording: _RecordingAdapter, cache: SessionCache | None = None):
    if cache is not None:
        monkeypatch.setattr(server, "SESSION_CACHE", cache)
    _quiet_pool(monkeypatch)
    account = _Account(recording)
    monkeypatch.setattr(
        server,
        "_acquire",
        lambda cache_key=None, **_: server.AcquiredAccount(account, cache_key=cache_key),
    )
    return account


def _adapter() -> DeepSeekAdapter:
    return DeepSeekAdapter(token="placeholder-token", cookies="session=placeholder")


class _DeleteResponse:
    def __init__(self, status_code=200, payload=None, broken_json=False):
        self.status_code = status_code
        self._payload = payload if payload is not None else {
            "code": 0,
            "data": {"biz_code": 0, "biz_data": None},
        }
        self._broken_json = broken_json

    def json(self):
        if self._broken_json:
            raise ValueError("not json")
        return self._payload


class _DeleteClient:
    posts: list[dict] = []
    response = _DeleteResponse()
    raise_on_post: Exception | None = None

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def post(self, url, json=None, headers=None):
        if type(self).raise_on_post is not None:
            raise type(self).raise_on_post
        type(self).posts.append({"url": url, "json": json, "headers": dict(headers or {})})
        return type(self).response

    def close(self):
        return None


def _patch_delete_client(monkeypatch):
    _DeleteClient.posts = []
    _DeleteClient.response = _DeleteResponse()
    _DeleteClient.raise_on_post = None
    monkeypatch.setattr(adapter_mod.cffi_requests, "Session", _DeleteClient)


def test_default_is_on_when_unset():
    assert settings_path().exists() is False
    assert get_settings()["auto_delete_upstream_sessions"] is True
    assert auto_delete_upstream_sessions() is True


def test_env_off_until_the_settings_file_overrides_it(monkeypatch):
    monkeypatch.setenv("AUTO_DELETE_UPSTREAM_SESSIONS", "off")
    assert auto_delete_upstream_sessions() is False
    monkeypatch.setenv("AUTO_DELETE_UPSTREAM_SESSIONS", "0")
    assert auto_delete_upstream_sessions() is False
    update_settings(auto_delete_upstream_sessions=True)
    monkeypatch.setenv("AUTO_DELETE_UPSTREAM_SESSIONS", "false")
    assert auto_delete_upstream_sessions() is True
    update_settings(auto_delete_upstream_sessions=False)
    monkeypatch.setenv("AUTO_DELETE_UPSTREAM_SESSIONS", "1")
    assert auto_delete_upstream_sessions() is False


def test_non_bool_and_corrupt_files_fall_back_safely():
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"auto_delete_upstream_sessions": "false"}\n', encoding="utf-8")
    assert auto_delete_upstream_sessions() is False
    path.write_text('{"auto_delete_upstream_sessions": "nope"}\n', encoding="utf-8")
    assert auto_delete_upstream_sessions() is True
    path.write_text("{", encoding="utf-8")
    assert auto_delete_upstream_sessions() is True


def test_admin_runtime_settings_round_trip():
    token = "admin-session"
    admin._tokens.add(token)
    app = FastAPI()
    app.include_router(admin.router)
    try:
        with TestClient(app) as client:
            denied = client.get("/admin/api/runtime-settings")
            assert denied.status_code == 401
            headers = {"Authorization": f"Bearer {token}"}
            loaded = client.get("/admin/api/runtime-settings", headers=headers)
            assert loaded.status_code == 200
            assert loaded.json() == {"auto_delete_upstream_sessions": True}
            saved = client.put(
                "/admin/api/runtime-settings",
                headers=headers,
                json={"auto_delete_upstream_sessions": False},
            )
            assert saved.status_code == 200
            assert saved.json()["auto_delete_upstream_sessions"] is False
            again = client.get("/admin/api/runtime-settings", headers=headers)
            assert again.json()["auto_delete_upstream_sessions"] is False
    finally:
        admin._tokens.discard(token)


def test_create_session_records_the_id_it_parsed():
    ad = _adapter()
    seen: list[str] = []
    ad.set_session_created_callback(seen.append)
    ad._pow_headers = lambda *args, **kwargs: {}

    class _Resp:
        status_code = 200
        headers: dict = {}

        def raise_for_status(self):
            return None

        def json(self):
            return {"code": 0, "data": {"biz_data": {"chat_session": {"id": "created-1"}}}}

    ad._client.post = lambda *args, **kwargs: _Resp()
    assert ad.create_session() == "created-1"
    assert seen == ["created-1"]
    assert "created-1" in ad._created_ids


def test_delete_posts_only_owned_ids_without_pow(monkeypatch):
    ad = _adapter()
    _patch_delete_client(monkeypatch)
    ad._created_ids.add("owned-by-adapter")
    REGISTRY.record("account-a", "owned-by-registry")
    REGISTRY.record("account-b", "owned-by-other")
    ad.delete_chat_sessions(
        ["owned-by-adapter", "owned-by-registry", "web-ui-chat", "owned-by-other", ""],
        account_id="account-a",
    )
    assert len(_DeleteClient.posts) == 1
    posted = _DeleteClient.posts[0]
    assert posted["url"].endswith("/api/v0/chat_session/delete")
    assert posted["json"] == {"chat_session_ids": ["owned-by-adapter", "owned-by-registry"]}
    headers = posted["headers"]
    assert "X-DS-PoW-Response" not in headers
    assert headers["Authorization"] == "Bearer placeholder-token"
    assert "session=placeholder" in headers["Cookie"]
    assert "owned-by-adapter" not in ad._created_ids
    assert REGISTRY.owner("owned-by-registry") is None
    assert REGISTRY.owner("owned-by-other") == "account-b"


def test_delete_rejects_another_accounts_registry_id(monkeypatch):
    ad = _adapter()
    _patch_delete_client(monkeypatch)
    REGISTRY.record("account-a", "sess-a")
    ad.delete_chat_sessions(["sess-a"], account_id="account-b")
    assert _DeleteClient.posts == []
    assert REGISTRY.owner("sess-a") == "account-a"


def test_switch_off_does_not_post(monkeypatch):
    update_settings(auto_delete_upstream_sessions=False)
    ad = _adapter()
    _patch_delete_client(monkeypatch)
    ad._created_ids.add("owned")
    ad.delete_chat_sessions(["owned"], account_id="account-a")
    assert _DeleteClient.posts == []
    assert "owned" in ad._created_ids


def test_delete_failure_is_swallowed_and_keeps_the_id(monkeypatch, caplog):
    ad = _adapter()
    _patch_delete_client(monkeypatch)
    _DeleteClient.raise_on_post = RuntimeError("network down Bearer placeholder-token")
    ad._created_ids.add("owned")
    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    logger = logging.getLogger("ds2api.adapter")
    handler = _Capture()
    logger.addHandler(handler)
    try:
        ad.delete_chat_sessions(["owned"], account_id="account-a")
    finally:
        logger.removeHandler(handler)
    assert "owned" in ad._created_ids
    blob = " ".join(
        f"{record.getMessage()} {getattr(record, 'error', '')}" for record in records
    )
    assert "placeholder-token" not in blob
    assert "Bearer" not in blob
    assert any(getattr(record, "error", "") == "RuntimeError" for record in records)


def test_rejected_biz_code_is_not_treated_as_success(monkeypatch):
    ad = _adapter()
    _patch_delete_client(monkeypatch)
    _DeleteClient.response = _DeleteResponse(payload={"code": 0, "data": {"biz_code": 5}})
    ad._created_ids.add("owned")
    ad.delete_chat_sessions(["owned"])
    assert "owned" in ad._created_ids


def test_stateless_request_deletes_after_the_upstream_call(monkeypatch):
    recording = _RecordingAdapter()
    _bind(monkeypatch, recording)
    payload = server._handle_nonstream("chatcmpl-test", "User: hi")
    assert payload["choices"][0]["message"]["content"] == "hello from upstream"
    assert recording.events[:2] == [("create", "s1"), ("chat", "s1")]
    assert server.wait_upstream_session_cleanup()
    assert recording.deleted == [["s1"]]
    assert recording.events[-1] == ("delete", ["s1"])


def test_delete_failure_does_not_change_the_response(monkeypatch):
    recording = _RecordingAdapter()
    recording.fail_delete = True
    _bind(monkeypatch, recording)
    payload = server._handle_nonstream("chatcmpl-test", "User: hi")
    assert payload["choices"][0]["message"]["content"] == "hello from upstream"
    assert server.wait_upstream_session_cleanup()
    assert "cleanup failed" not in json.dumps(payload)


def test_switch_off_skips_delete_and_forgets_the_throwaway(monkeypatch):
    update_settings(auto_delete_upstream_sessions=False)
    recording = _RecordingAdapter()
    _bind(monkeypatch, recording)
    REGISTRY.record("account-a", "pre")
    server._handle_nonstream("chatcmpl-test", "User: hi")
    assert server.wait_upstream_session_cleanup()
    assert recording.deleted == []
    assert recording.forgotten == [["s1"]]
    assert REGISTRY.owner("s1") is None
    assert REGISTRY.owner("pre") == "account-a"


def test_cached_multi_turn_keeps_the_live_session_and_deletes_retries(monkeypatch):
    cache = SessionCache(ttl=300)
    recording = _RecordingAdapter()
    _bind(monkeypatch, recording, cache)
    server._handle_nonstream("chatcmpl-1", "User: hi", cache_key="conv")
    assert recording.deleted == []
    assert cache.get("conv").chat_session_id == "s1"

    server._handle_nonstream("chatcmpl-2", "User: hi\nUser: again", cache_key="conv")
    assert recording.deleted == []
    assert cache.get("conv").chat_session_id == "s1"
    assert [event for event in recording.events if event[0] == "create"] == [("create", "s1")]

    recording.extra_on_chat = 1
    recording.replace_on_chat = True
    server._handle_nonstream("chatcmpl-3", "User: retry", cache_key="conv")
    assert server.wait_upstream_session_cleanup()
    assert recording.deleted == [["s1"]]
    assert cache.get("conv").chat_session_id == "s2"


def test_discarded_retry_is_deleted_while_the_cached_session_stays(monkeypatch):
    cache = SessionCache(ttl=300)
    recording = _RecordingAdapter()
    recording.extra_on_chat = 1
    _bind(monkeypatch, recording, cache)
    server._handle_nonstream("chatcmpl-1", "User: hi", cache_key="conv")
    assert server.wait_upstream_session_cleanup()
    assert recording.deleted == [["s2"]]
    assert cache.get("conv").chat_session_id == "s1"


def test_invalidated_cache_deletes_once_at_release(monkeypatch):
    cache = SessionCache(ttl=300, on_remove=server._on_cached_session_removed)
    recording = _RecordingAdapter()
    recording.raise_on_chat = RateLimitError("too many")
    _bind(monkeypatch, recording, cache)

    def _unexpected_lookup():
        raise AssertionError("eviction deleted a session that is still in this request")

    monkeypatch.setattr(server, "get_pool", _unexpected_lookup)
    with pytest.raises(HTTPException) as caught:
        server._handle_nonstream("chatcmpl-1", "User: hi", cache_key="conv")
    assert caught.value.status_code == 429
    assert caught.value.headers["Retry-After"]
    assert cache.get("conv") is None
    assert server.wait_upstream_session_cleanup()
    assert recording.deleted == [["s1"]]


def test_stream_deletes_after_the_client_receives_done(monkeypatch):
    recording = _RecordingAdapter()
    _bind(monkeypatch, recording)

    async def consume():
        response = await server._handle_stream("chatcmpl-s", "User: hi")
        async for chunk in response.body_iterator:
            if "[DONE]" in chunk:
                recording.events.append(("client-got-done",))

    asyncio.run(consume())
    assert server.wait_upstream_session_cleanup()
    kinds = [event[0] for event in recording.events]
    assert kinds.index("client-got-done") < kinds.index("delete")
    assert recording.deleted == [["s1"]]


def test_stream_disconnect_deletes_a_stateless_session_and_keeps_a_cached_one(monkeypatch):
    recording = _RecordingAdapter()
    cache = SessionCache(ttl=300)
    _bind(monkeypatch, recording, cache)

    async def disconnect(cache_key):
        response = await server._handle_stream("chatcmpl-s", "User: hi", cache_key=cache_key)
        iterator = response.body_iterator
        await asyncio.wait_for(iterator.__anext__(), timeout=5)
        await asyncio.wait_for(iterator.aclose(), timeout=5)

    asyncio.run(disconnect(None))
    assert server.wait_upstream_session_cleanup()
    assert recording.deleted == [["s1"]]

    recording.deleted.clear()
    asyncio.run(disconnect("conv"))
    assert server.wait_upstream_session_cleanup()
    assert recording.deleted == []
    assert cache.get("conv").chat_session_id == "s2"


def test_cache_removal_reports_expired_invalidated_and_replaced_sessions():
    removed: list[str] = []
    cache = SessionCache(ttl=60, on_remove=lambda sess: removed.append(sess.chat_session_id))
    cache.put("k", ChatSession("old", account_id="a"))
    cache.put("k", ChatSession("new", account_id="a"))
    assert removed == ["old"]
    current = cache.get("k")
    cache.put("k", current)
    cache.put("k", ChatSession("new", account_id="a"))
    assert removed == ["old"]
    cache.invalidate("k")
    assert removed == ["old", "new"]

    cache.put("later", ChatSession("expiring", account_id="a"))
    expires_at, sess = cache._data["later"]
    cache._data["later"] = (time.time() - 1, sess)
    assert expires_at > 0
    assert cache.get("later") is None
    assert removed[-1] == "expiring"


def test_eviction_skips_in_use_sessions_and_unrelated_accounts(monkeypatch):
    deleted: list[tuple] = []

    class _Adapter:
        def delete_chat_sessions(self, session_ids, account_id=None):
            deleted.append((list(session_ids), account_id))

    accounts = {"account-a": _Account(_Adapter())}

    monkeypatch.setattr(
        server,
        "get_pool",
        lambda: type("Pool", (), {"get_account": staticmethod(lambda account_id: accounts.get(account_id))})(),
    )
    REGISTRY.record("account-a", "live")
    REGISTRY.mark_in_use("live")
    server._on_cached_session_removed(ChatSession("live", account_id="account-a"))
    assert deleted == []
    REGISTRY.unmark_in_use("live")
    server._on_cached_session_removed(ChatSession("live", account_id="account-a"))
    assert deleted == [(["live"], "account-a")]

    REGISTRY.record("missing", "orphan")
    server._on_cached_session_removed(ChatSession("orphan", account_id="missing"))
    assert REGISTRY.owner("orphan") is None
    assert deleted == [(["live"], "account-a")]

    update_settings(auto_delete_upstream_sessions=False)
    REGISTRY.record("account-a", "kept-until-off")
    server._on_cached_session_removed(ChatSession("kept-until-off", account_id="account-a"))
    assert deleted == [(["live"], "account-a")]
    assert REGISTRY.owner("kept-until-off") is None


def test_health_check_deletes_only_its_probe(monkeypatch, tmp_path):
    monkeypatch.setenv("ACCOUNT_STORE_PATH", str(tmp_path / "accounts.json"))
    deleted: list[tuple] = []

    class _Probe:
        def __init__(self, token, cookies, proxy=None, impersonate=None):
            self.token = token

        def create_session(self):
            return "probe-1"

        def delete_chat_sessions(self, session_ids, account_id=None):
            deleted.append((list(session_ids), account_id))

        def forget_created_sessions(self, session_ids):
            deleted.append(("forget", list(session_ids)))

    monkeypatch.setattr("account_pool.DeepSeekAdapter", _Probe)
    pool = AccountPool()
    account = pool.add(token="placeholder-token", cookies="session=placeholder", email="probe")
    assert pool.check_health(account) is True
    assert deleted == [(["probe-1"], account.id)]

    deleted.clear()
    update_settings(auto_delete_upstream_sessions=False)
    assert pool.check_health(account) is True
    assert deleted == [("forget", ["probe-1"])]
    assert REGISTRY.owner("probe-1") is None


def test_session_delete_overflow_does_not_decrement_pending(monkeypatch):
    ran = []
    monkeypatch.setattr(
        server, "_delete_upstream_sessions_now", lambda *a, **k: ran.append(True)
    )
    with server._SESSION_DELETE_LOCK:
        previous = server._SESSION_DELETE_PENDING
        server._SESSION_DELETE_PENDING = server._SESSION_DELETE_MAX_PENDING
    try:
        server._schedule_upstream_session_cleanup(object(), object(), ["sess-overflow"])
        assert ran == [True]
        with server._SESSION_DELETE_LOCK:
            assert server._SESSION_DELETE_PENDING == server._SESSION_DELETE_MAX_PENDING
    finally:
        with server._SESSION_DELETE_LOCK:
            server._SESSION_DELETE_PENDING = previous


def test_session_delete_submit_failure_decrements_once(monkeypatch):
    ran = []
    monkeypatch.setattr(
        server, "_delete_upstream_sessions_now", lambda *a, **k: ran.append(True)
    )

    def boom(*_args, **_kwargs):
        raise RuntimeError("submit failed")

    monkeypatch.setattr(server._SESSION_DELETE_EXECUTOR, "submit", boom)
    with server._SESSION_DELETE_LOCK:
        previous = server._SESSION_DELETE_PENDING
        server._SESSION_DELETE_PENDING = 1
    try:
        server._schedule_upstream_session_cleanup(object(), object(), ["sess-submit"])
        assert ran == [True]
        with server._SESSION_DELETE_LOCK:
            assert server._SESSION_DELETE_PENDING == 1
    finally:
        with server._SESSION_DELETE_LOCK:
            server._SESSION_DELETE_PENDING = previous
