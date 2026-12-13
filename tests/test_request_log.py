"""Request history keeps the handling account when detail logging is off."""
from collections import deque

import request_log


def _isolate(monkeypatch, *, detail=False, content=False):
    monkeypatch.setattr(request_log, "_detail_enabled", detail)
    monkeypatch.setattr(request_log, "_content_enabled", content)
    monkeypatch.setattr(request_log, "_path", "")
    monkeypatch.setattr(request_log, "_buf", deque())
    return request_log._current.set(None)


def _finish_sample():
    request_log.begin({
        "kind": "chat",
        "model": "deepseek-chat",
        "stream": False,
        "ip": "203.0.113.8",
        "n_msgs": 2,
        "route": "/v1/chat/completions",
        "messages": [{"role": "user", "content": "secret prompt"}],
    })
    request_log.set_account("pool@example.com", "acc-1")
    request_log.finish(
        success=True,
        prompt_tokens=11,
        completion_tokens=7,
        content={"reply": "secret reply"},
    )
    return request_log.recent(1)[0]


def test_account_kept_when_detail_off(monkeypatch):
    token = _isolate(monkeypatch, detail=False, content=False)
    try:
        row = _finish_sample()
        assert row["account"] == "pool@example.com"
        assert row["account_id"] == "acc-1"
        assert row["model"] == "deepseek-chat"
        assert row["outcome"] == "completed"
        for key in (
            "ip", "n_msgs", "route", "kind", "stream",
            "prompt_tokens", "completion_tokens", "messages", "content",
        ):
            assert key not in row
    finally:
        request_log._current.reset(token)


def test_blank_email_keeps_account_id_when_detail_off(monkeypatch):
    token = _isolate(monkeypatch)
    try:
        request_log.begin({"model": "deepseek-chat", "ip": "203.0.113.8", "kind": "chat"})
        request_log.set_account("", "acc-only")
        request_log.finish(success=True, prompt_tokens=3, completion_tokens=1)
        row = request_log.recent(1)[0]
        assert row["account"] == ""
        assert row["account_id"] == "acc-only"
        assert "ip" not in row
        assert "kind" not in row
        assert "prompt_tokens" not in row
    finally:
        request_log._current.reset(token)


def test_detail_on_still_records_ip_and_tokens(monkeypatch):
    token = _isolate(monkeypatch, detail=True, content=False)
    try:
        row = _finish_sample()
        assert row["account"] == "pool@example.com"
        assert row["account_id"] == "acc-1"
        assert row["ip"] == "203.0.113.8"
        assert row["prompt_tokens"] == 11
        assert row["completion_tokens"] == 7
        assert "messages" not in row
        assert "content" not in row
    finally:
        request_log._current.reset(token)
