"""Issue #36: fragment switches without ``o`` / with ``SET`` must restore content."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import server
from adapter import DeepSeekAdapter
from tests.test_adapter import _FakeResp, _FakeStreamResp, _adapter


THINKING = "我们需要回答中文"
ANSWER = "9.11"


def _sse(switch_op: str | None) -> str:
    switch = {"p": "response/fragments", "v": [
        {"id": 2, "type": "THINK", "content": THINKING},
        {"id": 3, "type": "RESPONSE", "content": "9"},
    ]}
    if switch_op is not None:
        switch["o"] = switch_op
    frames = [
        "event: ready",
        'data: {"request_message_id":1,"response_message_id":2,"model_type":"default"}',
        "",
        'data: {"v":{"response":{"message_id":2,"status":"WIP","thinking_enabled":true,'
        '"fragments":[{"id":2,"type":"THINK","content":"我们需要"}]}}}',
        "",
        'data: {"p":"response/fragments/-1/content","o":"APPEND","v":"回答"}',
        "",
        'data: {"p":"response/fragments/-1/content","o":"APPEND","v":"中文"}',
        "",
        "data: " + json.dumps(switch, ensure_ascii=False),
        "",
        'data: {"p":"response/fragments/-1/content","o":"APPEND","v":"."}',
        "",
        'data: {"p":"response/fragments/-1/content","o":"APPEND","v":"11"}',
        "",
        'data: {"p":"response/status","o":"SET","v":"FINISHED"}',
        "",
        "event: close",
        "data: {}",
        "",
    ]
    return "\n".join(frames) + "\n"


def _collect_stream(tokens):
    tokens = list(tokens)
    content = "".join(token for token in tokens if isinstance(token, str))
    thinking = "".join(
        token["content"] for token in tokens
        if isinstance(token, dict) and token.get("__type") == "thinking"
    )
    return content, thinking


@pytest.mark.parametrize("switch_op", [None, "SET"])
def test_nonstream_plain_or_set_switch_keeps_answer(monkeypatch, switch_op):
    ad = _adapter()
    monkeypatch.setattr(ad, "_send_completion", lambda *a, **k: _FakeResp(_sse(switch_op)))
    content, thinking = ad.chat("sess-1", "prompt", thinking_enabled=True)
    assert content == ANSWER
    assert thinking == THINKING
    assert ANSWER not in thinking


@pytest.mark.parametrize("switch_op", [None, "SET"])
def test_stream_plain_or_set_switch_keeps_answer(monkeypatch, switch_op):
    ad = _adapter()
    monkeypatch.setattr(ad, "_pow_headers", lambda *a, **k: {})
    monkeypatch.setattr(ad._client, "post", lambda *a, **k: _FakeStreamResp(_sse(switch_op)))
    content, thinking = _collect_stream(ad.chat_stream("sess-1", "prompt", thinking_enabled=True))
    assert content == ANSWER
    assert thinking == THINKING
    assert ANSWER not in thinking


def test_append_multiple_fragments_uses_last_response(monkeypatch):
    ad = _adapter()
    frames = [
        {"v": {"response": {"fragments": [{"id": 2, "type": "THINK", "content": "想"}]}}},
        {"p": "response/fragments", "o": "APPEND", "v": [
            {"id": 8, "type": "SEARCH", "content": "query-hit"},
            {"id": 3, "type": "RESPONSE", "content": "答"},
        ]},
        {"p": "response/fragments/-1/content", "o": "APPEND", "v": "案"},
    ]
    sse = "".join("data: " + json.dumps(frame, ensure_ascii=False) + "\n\n" for frame in frames)
    monkeypatch.setattr(ad, "_send_completion", lambda *a, **k: _FakeResp(sse))
    content, thinking = ad.chat("sess-1", "prompt", thinking_enabled=True)
    assert content == "答案"
    assert thinking == "想"
    assert "query-hit" not in content
    assert "query-hit" not in thinking


@pytest.mark.parametrize("frag_type", ["SEARCH", "TIP"])
def test_non_text_switch_and_initial_fragments_do_not_leak(monkeypatch, frag_type):
    ad = _adapter()
    frames = [
        {"v": {"response": {"fragments": [
            {"id": 1, "type": frag_type, "content": "hidden-seed"},
        ]}}},
        {"p": "response/fragments/-1/content", "o": "APPEND", "v": "hidden-append"},
        {"p": "response/fragments", "v": [
            {"id": 1, "type": frag_type, "content": "hidden-seedhidden-append"},
            {"id": 2, "type": "THINK", "content": "推理"},
        ]},
        {"p": "response/fragments/-1/content", "o": "APPEND", "v": "完成"},
        {"p": "response/fragments", "o": "SET", "v": [
            {"id": 2, "type": "THINK", "content": "推理完成"},
            {"id": 9, "type": frag_type, "content": "still-hidden"},
        ]},
        {"p": "response/fragments/-1/content", "o": "APPEND", "v": "also-hidden"},
        {"p": "response/fragments", "v": [
            {"id": 9, "type": frag_type, "content": "still-hiddenalso-hidden"},
            {"id": 3, "type": "RESPONSE", "content": "可见"},
        ]},
        {"p": "response/fragments/-1/content", "o": "APPEND", "v": "答案"},
    ]
    sse = "".join("data: " + json.dumps(frame, ensure_ascii=False) + "\n\n" for frame in frames)

    monkeypatch.setattr(ad, "_send_completion", lambda *a, **k: _FakeResp(sse))
    content, thinking = ad.chat("sess-1", "prompt", thinking_enabled=True)
    assert content == "可见答案"
    assert thinking == "推理完成"
    for leaked in ("hidden-seed", "hidden-append", "still-hidden", "also-hidden"):
        assert leaked not in content
        assert leaked not in thinking

    monkeypatch.setattr(ad, "_pow_headers", lambda *a, **k: {})
    monkeypatch.setattr(ad._client, "post", lambda *a, **k: _FakeStreamResp(sse))
    stream_content, stream_thinking = _collect_stream(
        ad.chat_stream("sess-1", "prompt", thinking_enabled=True)
    )
    assert stream_content == "可见答案"
    assert stream_thinking == "推理完成"


def test_repeated_snapshot_does_not_duplicate_text(monkeypatch):
    ad = _adapter()
    frames = [
        {"v": {"response": {"fragments": [{"id": 2, "type": "THINK", "content": "先"}]}}},
        {"p": "response/fragments/-1/content", "o": "APPEND", "v": "想"},
        {"p": "response/fragments", "v": [
            {"id": 2, "type": "THINK", "content": "先想"},
        ]},
        {"p": "response/fragments", "o": "SET", "v": [
            {"id": 2, "type": "THINK", "content": "先想"},
            {"id": 3, "type": "RESPONSE", "content": "9"},
        ]},
        {"p": "response/fragments/-1/content", "o": "APPEND", "v": ".11"},
        {"p": "response/fragments", "v": [
            {"id": 2, "type": "THINK", "content": "先想"},
            {"id": 3, "type": "RESPONSE", "content": "9.11"},
        ]},
    ]
    sse = "".join("data: " + json.dumps(frame, ensure_ascii=False) + "\n\n" for frame in frames)
    monkeypatch.setattr(ad, "_send_completion", lambda *a, **k: _FakeResp(sse))
    content, thinking = ad.chat("sess-1", "prompt", thinking_enabled=True)
    assert content == "9.11"
    assert thinking == "先想"

    monkeypatch.setattr(ad, "_pow_headers", lambda *a, **k: {})
    monkeypatch.setattr(ad._client, "post", lambda *a, **k: _FakeStreamResp(sse))
    stream_content, stream_thinking = _collect_stream(
        ad.chat_stream("sess-1", "prompt", thinking_enabled=True)
    )
    assert stream_content == "9.11"
    assert stream_thinking == "先想"


def _route_adapter(sse: str) -> DeepSeekAdapter:
    ad = DeepSeekAdapter(token="test-token", cookies="test-cookie")
    ad._send_completion = lambda *a, **k: _FakeResp(sse)
    ad._pow_headers = lambda *a, **k: {}
    ad._client.post = lambda *a, **k: _FakeStreamResp(sse)
    ad.create_session = lambda: "sess-route"
    return ad


@pytest.fixture
def thinking_routes(monkeypatch):
    sse = _sse(None)
    adapter = _route_adapter(sse)
    account = type("Account", (), {
        "id": "account-a",
        "adapter": adapter,
        "token": "t",
        "cookies": "c",
    })()
    monkeypatch.setattr(server, "_check_api_auth", lambda _: None)
    monkeypatch.setattr(server, "_check_rate_limit", lambda _: {})
    monkeypatch.setattr(
        server, "_acquire",
        lambda cache_key=None, **_: server.AcquiredAccount(account, cache_key=cache_key),
    )
    monkeypatch.setattr(
        server, "_acquire_response",
        lambda parent: server.AcquiredAccount(account),
    )
    monkeypatch.setattr(server.AcquiredAccount, "release", lambda self: None)
    monkeypatch.setattr(server.pool, "mark_error", lambda *a, **k: None)
    return adapter


def _openai_stream_text(response):
    content, reasoning = [], []
    for line in response.text.splitlines():
        if not line.startswith("data: ") or line[6:] == "[DONE]":
            continue
        payload = json.loads(line[6:])
        delta = payload["choices"][0]["delta"]
        if delta.get("content"):
            content.append(delta["content"])
        if delta.get("reasoning_content"):
            reasoning.append(delta["reasoning_content"])
    return "".join(content), "".join(reasoning)


def _anthropic_stream_text(response):
    content, thinking = [], []
    event_type = None
    for line in response.text.splitlines():
        if line.startswith("event: "):
            event_type = line[7:]
        elif line.startswith("data: "):
            payload = json.loads(line[6:])
            delta = payload.get("delta") or {}
            if delta.get("type") == "text_delta":
                content.append(delta.get("text") or "")
            if delta.get("type") == "thinking_delta":
                thinking.append(delta.get("thinking") or "")
            event_type = None
    return "".join(content), "".join(thinking)


def _responses_stream_text(response):
    content, reasoning = [], []
    event_type = None
    for line in response.text.splitlines():
        if line.startswith("event: "):
            event_type = line[7:]
        elif line.startswith("data: "):
            payload = json.loads(line[6:])
            kind = payload.get("type") or event_type
            if kind == "response.output_text.delta":
                content.append(payload.get("delta") or "")
            if kind == "response.reasoning_text.delta":
                reasoning.append(payload.get("delta") or "")
            event_type = None
    return "".join(content), "".join(reasoning)


@pytest.mark.parametrize("stream", [False, True])
def test_chat_completions_route_returns_answer_not_reasoning(thinking_routes, stream):
    with TestClient(server.app) as http:
        response = http.post("/v1/chat/completions", json={
            "model": "deepseek-chat",
            "stream": stream,
            "thinking_mode": True,
            "messages": [{"role": "user", "content": "9.11和9.9哪个大"}],
        })
    assert response.status_code == 200, response.text
    if stream:
        content, reasoning = _openai_stream_text(response)
    else:
        message = response.json()["choices"][0]["message"]
        content = message["content"]
        reasoning = message.get("reasoning_content") or ""
    assert content == ANSWER
    assert THINKING in reasoning
    assert ANSWER not in reasoning


@pytest.mark.parametrize("stream", [False, True])
def test_messages_route_returns_answer_not_reasoning(thinking_routes, stream):
    with TestClient(server.app) as http:
        response = http.post("/v1/messages", json={
            "model": "deepseek-chat",
            "stream": stream,
            "max_tokens": 128,
            "thinking": {"type": "enabled"},
            "messages": [{"role": "user", "content": "9.11和9.9哪个大"}],
        })
    assert response.status_code == 200, response.text
    if stream:
        content, reasoning = _anthropic_stream_text(response)
    else:
        blocks = response.json()["content"]
        content = "".join(block.get("text") or "" for block in blocks if block.get("type") == "text")
        reasoning = "".join(block.get("thinking") or "" for block in blocks if block.get("type") == "thinking")
    assert content == ANSWER
    assert THINKING in reasoning
    assert ANSWER not in reasoning


@pytest.mark.parametrize("stream", [False, True])
def test_responses_route_returns_answer_not_reasoning(thinking_routes, stream):
    with TestClient(server.app) as http:
        response = http.post("/v1/responses", json={
            "model": "deepseek-chat",
            "stream": stream,
            "input": "9.11和9.9哪个大",
        })
    assert response.status_code == 200, response.text
    if stream:
        content, reasoning = _responses_stream_text(response)
    else:
        payload = response.json()
        content = "".join(
            part.get("text") or ""
            for item in payload.get("output") or []
            if item.get("type") == "message"
            for part in item.get("content") or []
        )
        reasoning = "".join(
            part.get("text") or ""
            for item in payload.get("output") or []
            if item.get("type") == "reasoning"
            for part in item.get("content") or []
        )
    assert content == ANSWER
    assert THINKING in reasoning
    assert ANSWER not in reasoning
