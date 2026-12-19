"""Focused regressions for Category-2 streaming, protocol, and tool parsing bugs."""
from __future__ import annotations

import asyncio
import json
from collections import deque

import pytest
from fastapi.testclient import TestClient

import adapter as A
import request_log
import server
from adapter import _mute_msg
from anthropic_format import _extract_text_from_blocks, build_anthropic_prompt, stream_response
from tests.test_adapter import _FakeResp, _adapter
from tests.test_nonstream_reasoning import _run
from tests.test_responses_api import backend
from token_counter import count_text
from tool_dsml import _cdata, extract_cdata, parse_dsml_tool_calls, strip_dsml_markup
from tool_sieve import StreamSieve, has_declared_tools


class _RawStreamResp(_FakeResp):
    """Streaming stand-in that preserves SSE blank-line event boundaries."""

    def iter_lines(self):
        for line in self.text.split("\n"):
            yield line.encode("utf-8")

    def close(self):
        pass


# ── 1. adapter SSE / mute / non-string v ──────────────────────


def test_stream_resets_event_type_across_sse_frames(monkeypatch):
    ad = _adapter()
    sse = (
        "event: hint\n"
        "data: {\"type\":\"info\",\"content\":\"not an error\"}\n"
        "\n"
        "data: {\"type\":\"error\",\"content\":\"ordinary token\",\"v\":\"hello\"}\n"
        "\n"
        "data: {\"p\":\"response/status\",\"o\":\"SET\",\"v\":\"FINISHED\"}\n"
        "\n"
    )
    monkeypatch.setattr(ad, "_pow_headers", lambda *a, **k: {})
    monkeypatch.setattr(ad._client, "post", lambda *a, **k: _RawStreamResp(sse))
    tokens = list(ad._chat_stream_once("sess-1", "prompt"))
    assert "hello" in tokens


def test_nonstream_skips_non_string_v_payloads(monkeypatch):
    ad = _adapter()
    sse = (
        "data: {\"v\":{\"response\":{\"content\":\"\"}}}\n\n"
        "data: {\"p\":\"response/content\",\"o\":\"APPEND\",\"v\":[\"nope\"]}\n\n"
        "data: {\"p\":\"response/content\",\"o\":\"APPEND\",\"v\":{\"x\":1}}\n\n"
        "data: {\"p\":\"response/content\",\"o\":\"APPEND\",\"v\":7}\n\n"
        "data: {\"p\":\"response/content\",\"o\":\"APPEND\",\"v\":null}\n\n"
        "data: {\"v\":\"ok\"}\n\n"
    )
    monkeypatch.setattr(ad, "_send_completion", lambda *a, **k: _FakeResp(sse))
    content, thinking = ad._chat_once("sess-1", "prompt")
    assert content == "ok"
    assert thinking == ""


@pytest.mark.parametrize("biz_code", ["muted", "abc", "", ["5"], {"n": 5}])
def test_mute_msg_ignores_non_numeric_biz_code(biz_code):
    raw = {"data": {"biz_code": biz_code, "biz_msg": "quota exceeded"}}
    assert _mute_msg(raw) is None


def test_mute_msg_still_detects_numeric_and_text_mute():
    assert _mute_msg({"data": {"biz_code": 5, "biz_msg": ""}}) is not None
    assert _mute_msg({"data": {"biz_code": "5", "biz_msg": ""}}) is not None
    assert _mute_msg({"data": {"biz_code": "n/a", "biz_msg": "user is muted"}}) is not None


# ── 2. StreamSieve / streaming tool edge cases ────────────────


def _collect(sieve, chunks):
    events = [e for ch in chunks for e in sieve.feed(ch)] + sieve.flush()
    text = "".join(e.data for e in events if e.type == "text")
    calls = [c for e in events if e.type == "tool_calls" for c in e.data]
    return text, calls, events


def test_sieve_does_not_stall_on_dsml_when_no_tools_declared():
    sieve = StreamSieve(
        parse_fn=lambda text: parse_dsml_tool_calls(text, []),
        detect_tools=False,
    )
    events = sieve.feed("use <|DSML| as a marker")
    assert events and events[0].type == "text"
    assert events[0].data == "use <|DSML| as a marker"
    assert sieve.flush() == []


def test_sieve_releases_literal_dsml_prose_when_tools_are_declared():
    sieve = StreamSieve(
        parse_fn=lambda text: parse_dsml_tool_calls(text, ["get_weather"]),
        detect_tools=True,
    )
    events = sieve.feed("see <|DSML| marker in prose")
    text = "".join(e.data for e in events if e.type == "text")
    assert "<|DSML|" in text
    assert "marker in prose" in text
    assert not any(e.type == "tool_calls" for e in events)


def test_sieve_still_captures_chunked_declared_tool_calls():
    sieve = StreamSieve(
        parse_fn=lambda text: parse_dsml_tool_calls(text, ["get_weather"]),
        detect_tools=True,
    )
    chunks = ["<", "|", "DSML", "|", "tool_calls>",
              '<|DSML|invoke name="get_weather">',
              '<|DSML|parameter name="city" string="true">Berlin</|DSML|parameter>',
              "</|DSML|invoke>", "</|DSML|tool_calls>"]
    text, calls, _ = _collect(sieve, chunks)
    assert text == ""
    assert len(calls) == 1
    assert json.loads(calls[0]["function"]["arguments"]) == {"city": "Berlin"}


def test_anthropic_stream_keeps_trailing_text_from_the_tool_chunk():
    dsml = (
        "before "
        '<tool_calls><invoke name="get_weather">'
        '<parameter name="city">Paris</parameter>'
        "</invoke></tool_calls>"
        " after"
    )
    frames = list(stream_response("msg_1", "deepseek-chat", [dsml], ["get_weather"]))
    visible = "".join(
        json.loads(line[6:])["delta"]["text"]
        for frame in frames
        for line in frame.splitlines()
        if line.startswith("data: ") and '"text_delta"' in line
    )
    assert "before" in visible
    assert "after" in visible
    assert any("tool_use" in frame for frame in frames)
    assert frames[-1].startswith("event: message_stop")


def test_anthropic_stream_does_not_reparse_after_prose(monkeypatch):
    prose = "already streamed"
    dsml = (
        '<tool_calls><invoke name="get_weather">'
        '<parameter name="city">Paris</parameter>'
        "</invoke></tool_calls>"
    )

    real_feed = StreamSieve.feed

    def feed_as_text(self, chunk):
        return real_feed(self, chunk) if not chunk else [type("E", (), {"type": "text", "data": chunk})()]

    monkeypatch.setattr(StreamSieve, "feed", feed_as_text)
    frames = list(stream_response("msg_1", "deepseek-chat", [prose, dsml], ["get_weather"]))
    joined = "".join(frames)
    assert "already streamed" in joined
    assert "tool_use" not in joined
    assert "end_turn" in joined


def test_openai_stream_does_not_reparse_after_prose(backend, monkeypatch):
    backend.state.text = (
        "visible prose "
        '<tool_calls><invoke name="get_weather">'
        '<parameter name="city">Paris</parameter>'
        "</invoke></tool_calls>"
    )
    monkeypatch.setattr(server, "_acquire", lambda **kwargs: server._acquire_response(None))

    real_feed = StreamSieve.feed

    def feed_as_text(self, chunk):
        if not self._detect_tools:
            return real_feed(self, chunk)
        return [type("E", (), {"type": "text", "data": chunk})()] if chunk else []

    monkeypatch.setattr(StreamSieve, "feed", feed_as_text)
    with TestClient(server.app) as http:
        response = http.post("/v1/chat/completions", json={
            "model": "deepseek-chat",
            "stream": True,
            "messages": [{"role": "user", "content": "weather"}],
            "tools": [{"type": "function", "function": {"name": "get_weather", "parameters": {}}}],
        })
    assert response.status_code == 200, response.text
    assert "visible prose" in response.text
    assert '"finish_reason": "tool_calls"' not in response.text
    assert '"finish_reason":"tool_calls"' not in response.text


def _weather_dsml(city: str) -> str:
    return (
        "<|DSML|tool_calls>"
        '<|DSML|invoke name="get_weather">'
        f'<|DSML|parameter name="city">{city}</|DSML|parameter>'
        "</|DSML|invoke>"
        "</|DSML|tool_calls>"
    )


def test_sieve_keeps_both_tool_calls_from_one_chunk():
    sieve = StreamSieve(
        parse_fn=lambda text: parse_dsml_tool_calls(text, ["get_weather"]),
        detect_tools=True,
    )
    text, calls, events = _collect(
        sieve, [_weather_dsml("Paris") + " mid " + _weather_dsml("London") + " end"]
    )
    cities = [json.loads(call["function"]["arguments"])["city"] for call in calls]
    assert cities == ["Paris", "London"]
    assert "mid" in text
    assert "end" in text
    assert sum(1 for event in events if event.type == "tool_calls") == 2


def test_openai_stream_emits_both_tool_calls_from_one_chunk(backend, monkeypatch):
    backend.state.text = _weather_dsml("Paris") + " mid " + _weather_dsml("London") + " end"
    monkeypatch.setattr(server, "_acquire", lambda **kwargs: server._acquire_response(None))
    with TestClient(server.app) as http:
        response = http.post("/v1/chat/completions", json={
            "model": "deepseek-chat",
            "stream": True,
            "messages": [{"role": "user", "content": "weather"}],
            "tools": [{"type": "function", "function": {"name": "get_weather", "parameters": {}}}],
        })
    assert response.status_code == 200, response.text
    assert "Paris" in response.text
    assert "London" in response.text
    assert "tool_calls" in response.text


def test_anthropic_stream_emits_both_tool_calls_from_one_chunk():
    frames = list(stream_response(
        "msg_1",
        "deepseek-chat",
        [_weather_dsml("Paris") + " mid " + _weather_dsml("London") + " end"],
        ["get_weather"],
    ))
    joined = "".join(frames)
    assert "Paris" in joined
    assert "London" in joined
    assert joined.count("tool_use") >= 2


def test_sieve_finds_tool_call_after_prose_dsml_marker():
    sieve = StreamSieve(
        parse_fn=lambda text: parse_dsml_tool_calls(text, ["get_weather"]),
        detect_tools=True,
    )
    payload = "see <|DSML|marker and " + _weather_dsml("Paris")
    text, calls, _ = _collect(sieve, [payload])
    assert len(calls) == 1
    assert json.loads(calls[0]["function"]["arguments"]) == {"city": "Paris"}
    assert "<|DSML|tool_calls>" not in text
    assert "see <|DSML|marker and " in text


def test_sieve_finds_tool_call_after_prose_dsml_marker_when_split():
    sieve = StreamSieve(
        parse_fn=lambda text: parse_dsml_tool_calls(text, ["get_weather"]),
        detect_tools=True,
    )
    tool = _weather_dsml("Paris")
    text, calls, _ = _collect(sieve, ["see <|DSML| marker " + tool[:22], tool[22:]])
    assert len(calls) == 1
    assert json.loads(calls[0]["function"]["arguments"]) == {"city": "Paris"}
    assert "<|DSML|tool_calls>" not in text
    assert "</|DSML|tool_calls>" not in text


def test_sieve_detects_dsml_tool_call_with_newline_in_marker():
    sieve = StreamSieve(
        parse_fn=lambda text: parse_dsml_tool_calls(text, ["get_weather"]),
        detect_tools=True,
    )
    payload = (
        "<|DSML|\ntool_calls>"
        '<|DSML|invoke name="get_weather"></|DSML|invoke>'
        "</|DSML|tool_calls>"
    )
    text, calls, _ = _collect(sieve, [payload])
    assert len(calls) == 1
    assert text == ""


def test_sieve_detects_chunked_dsml_tool_call_with_newline_in_marker():
    sieve = StreamSieve(
        parse_fn=lambda text: parse_dsml_tool_calls(text, ["get_weather"]),
        detect_tools=True,
    )
    payload = (
        "<|DSML|\ntool_calls>"
        '<|DSML|invoke name="get_weather"></|DSML|invoke>'
        "</|DSML|tool_calls>"
    )
    text, calls, _ = _collect(sieve, [payload[:10], payload[10:24], payload[24:]])
    assert len(calls) == 1
    assert "<|DSML|" not in text
    assert "tool_calls>" not in text


def test_has_declared_tools_rejects_blank_names():
    assert has_declared_tools(["get_weather"]) is True
    assert has_declared_tools([""]) is False
    assert has_declared_tools(["  "]) is False
    assert has_declared_tools([]) is False
    assert has_declared_tools(None) is False


def test_stream_response_does_not_detect_blank_tool_names():
    payload = _weather_dsml("Paris")
    frames = list(stream_response("msg_1", "deepseek-chat", [payload], ["  "]))
    joined = "".join(frames)
    assert "tool_use" not in joined
    assert "Paris" in joined


def test_stream_skips_non_string_v_payloads(monkeypatch):
    ad = _adapter()
    sse = (
        "data: {\"p\":\"response/content\",\"o\":\"APPEND\",\"v\":[\"nope\"]}\n\n"
        "data: {\"p\":\"response/content\",\"o\":\"APPEND\",\"v\":{\"x\":1}}\n\n"
        "data: {\"p\":\"response/content\",\"o\":\"APPEND\",\"v\":7}\n\n"
        "data: {\"v\":\"ok\"}\n\n"
        "data: {\"p\":\"response/status\",\"o\":\"SET\",\"v\":\"FINISHED\"}\n\n"
    )
    monkeypatch.setattr(ad, "_pow_headers", lambda *a, **k: {})
    monkeypatch.setattr(ad._client, "post", lambda *a, **k: _RawStreamResp(sse))
    tokens = list(ad._chat_stream_once("sess-1", "prompt"))
    assert "ok" in tokens
    assert all(isinstance(token, (str, dict)) for token in tokens)
    assert ["nope"] not in tokens


_RECURSION_TRIGGER_A = (
    "<|DSML|tool_calls " + "x" * 300,
    '<|DSML|invoke name="get_weather" ' + "y" * 300,
    "<|DSML|" + " " * 260,
)
_RECURSION_TRIGGER_B = (
    '<tool_calls><|DSML|parameter name="x">1',
    "<tool_calls><![CDATA[<|DSML|foo]]>",
)
_RECURSION_PAYLOADS = _RECURSION_TRIGGER_A + _RECURSION_TRIGGER_B


@pytest.mark.parametrize("payload", _RECURSION_PAYLOADS)
def test_sieve_does_not_recurse_on_rejected_or_bare_captures(payload):
    sieve = StreamSieve(
        parse_fn=lambda text: parse_dsml_tool_calls(text, ["get_weather"]),
        detect_tools=True,
    )
    text, calls, _ = _collect(sieve, [payload])
    assert calls == []
    assert text == payload


@pytest.mark.parametrize("payload", _RECURSION_PAYLOADS)
def test_openai_stream_returns_rejected_dsml_as_text(backend, monkeypatch, payload):
    backend.state.text = payload
    monkeypatch.setattr(server, "_acquire", lambda **kwargs: server._acquire_response(None))
    with TestClient(server.app) as http:
        response = http.post("/v1/chat/completions", json={
            "model": "deepseek-chat",
            "stream": True,
            "messages": [{"role": "user", "content": "weather"}],
            "tools": [{"type": "function", "function": {"name": "get_weather", "parameters": {}}}],
        })
    assert response.status_code == 200, response.text
    assert "openai_stream_failed" not in response.text
    visible = "".join(
        json.loads(line[6:])["choices"][0]["delta"].get("content") or ""
        for line in response.text.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
        and "choices" in line
    )
    assert visible == payload


@pytest.mark.parametrize("payload", _RECURSION_PAYLOADS)
def test_anthropic_stream_returns_rejected_dsml_as_text(payload):
    frames = list(stream_response("msg_1", "deepseek-chat", [payload], ["get_weather"]))
    visible = "".join(
        json.loads(line[6:])["delta"]["text"]
        for frame in frames
        for line in frame.splitlines()
        if line.startswith("data: ") and '"text_delta"' in line
    )
    assert visible == payload
    assert frames[-1].startswith("event: message_stop")


@pytest.mark.parametrize("payload", _RECURSION_PAYLOADS)
def test_responses_stream_returns_rejected_dsml_as_text(backend, monkeypatch, payload):
    backend.state.text = payload
    monkeypatch.setattr(server, "_acquire", lambda **kwargs: server._acquire_response(None))
    with TestClient(server.app) as http:
        response = http.post("/v1/responses", json={
            "model": "deepseek-chat",
            "stream": True,
            "input": "weather",
            "tools": [{
                "type": "function",
                "name": "get_weather",
                "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
            }],
        })
    assert response.status_code == 200, response.text
    assert "response.failed" not in response.text
    assert "response.completed" in response.text
    visible = "".join(
        json.loads(line[6:]).get("delta") or ""
        for line in response.text.splitlines()
        if line.startswith("data: ") and '"response.output_text.delta"' in line
    )
    assert visible == payload


def test_strip_dsml_markup_skips_form_feed_and_vertical_tab():
    raw = "<|\fDSML\v|tool_calls>x</|\fDSML\v|tool_calls>"
    assert strip_dsml_markup(raw) == "<tool_calls>x</tool_calls>"


def test_openai_stream_emits_surrounding_text_before_tool_calls(backend, monkeypatch):
    backend.state.text = (
        "before "
        '<tool_calls><invoke name="get_weather">'
        '<parameter name="city">Paris</parameter>'
        "</invoke></tool_calls>"
        " after"
    )
    monkeypatch.setattr(server, "_acquire", lambda **kwargs: server._acquire_response(None))
    with TestClient(server.app) as http:
        response = http.post("/v1/chat/completions", json={
            "model": "deepseek-chat",
            "stream": True,
            "messages": [{"role": "user", "content": "weather"}],
            "tools": [{"type": "function", "function": {"name": "get_weather", "parameters": {}}}],
        })
    assert response.status_code == 200, response.text
    assert "before" in response.text
    assert "after" in response.text
    assert "tool_calls" in response.text


# ── 3. CDATA split unescape + invoke attributes ───────────────


def test_extract_cdata_round_trips_split_cdata_escape():
    original = "echo ]]> done"
    wrapped = _cdata(original)
    assert "]]]]><![CDATA[>" in wrapped
    assert extract_cdata(wrapped) == original


def test_parse_invoke_accepts_quotes_whitespace_and_extra_attributes():
    text = (
        "<tool_calls>"
        "<invoke foo='1' name = 'get_weather'>"
        "<parameter name=\"city\"><![CDATA[Paris]]></parameter>"
        "</invoke>"
        "<invoke name=\"get_weather\" bar=\"2\">"
        "<parameter name='city'><![CDATA[London]]></parameter>"
        "</invoke>"
        "</tool_calls>"
    )
    calls, _ = parse_dsml_tool_calls(text, ["get_weather"])
    cities = [json.loads(call["function"]["arguments"])["city"] for call in calls]
    assert cities == ["Paris", "London"]


def test_parse_cdata_split_escape_inside_declared_tool_call():
    payload = "a]]>b"
    text = (
        "<tool_calls><invoke name=\"f\">"
        f"<parameter name=\"cmd\" string=\"true\">{_cdata(payload)}</parameter>"
        "</invoke></tool_calls>"
    )
    calls, _ = parse_dsml_tool_calls(text, ["f"])
    assert json.loads(calls[0]["function"]["arguments"])["cmd"] == payload


# ── 4. Anthropic text:null and user block separators ───────────


def test_extract_text_from_blocks_treats_null_text_as_empty():
    text = _extract_text_from_blocks([
        {"type": "text", "text": None},
        {"type": "text", "text": "hello"},
    ])
    assert text == "\nhello"


def test_build_anthropic_prompt_joins_user_text_blocks_with_newlines():
    prompt = build_anthropic_prompt([{
        "role": "user",
        "content": [
            {"type": "text", "text": "first"},
            {"type": "text", "text": None},
            {"type": "text", "text": "second"},
        ],
    }])
    assert prompt == "User: first\n\nsecond"


# ── 5. OpenAI non-stream usage accounting ─────────────────────


def test_openai_nonstream_tool_usage_includes_thinking_and_adds_up(monkeypatch):
    dsml = (
        "<|DSML|tool_calls>"
        '<|DSML|invoke name="get_weather">'
        '<|DSML|parameter name="city" string="true">Beijing</|DSML|parameter>'
        "</|DSML|invoke>"
        "</|DSML|tool_calls>"
    )
    tools = [
        server.ToolDef(
            **{
                "type": "function",
                "function": {"name": "get_weather", "description": "d", "parameters": {}},
            }
        )
    ]
    thinking = "need the city first"
    payload, _ = _run(monkeypatch, dsml, thinking, tools=tools, thinking_mode=True)
    usage = payload["usage"]
    assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]
    assert usage["completion_tokens"] == count_text("") + count_text(thinking)
    assert payload["choices"][0]["finish_reason"] == "tool_calls"


def test_openai_nonstream_text_usage_includes_thinking_and_adds_up(monkeypatch):
    payload, _ = _run(monkeypatch, "答案是 9。", "先推理", thinking_mode=True)
    usage = payload["usage"]
    assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]
    assert usage["completion_tokens"] == count_text("答案是 9。") + count_text("先推理")


# ── 6. request-log status integration ─────────────────────────


def test_anthropic_stream_honors_runtime_content_toggle(backend, monkeypatch):
    monkeypatch.setattr(server, "_acquire", lambda **kwargs: server._acquire_response(None))
    monkeypatch.setattr(request_log, "_detail_enabled", True)
    monkeypatch.setattr(request_log, "_content_enabled", False)
    monkeypatch.setattr(request_log, "RECORD_CONTENT", False)
    monkeypatch.setattr(request_log, "_path", "")
    monkeypatch.setattr(request_log, "_buf", deque())
    token = request_log._current.set(None)
    try:
        request_log.set_content(True)
        with TestClient(server.app) as http:
            response = http.post("/v1/messages", json={
                "model": "deepseek-chat",
                "max_tokens": 32,
                "stream": True,
                "messages": [{"role": "user", "content": "hello"}],
            })
        assert response.status_code == 200, response.text
        rows = request_log.recent()
        assert rows
        assert rows[0].get("content", {}).get("reply")
    finally:
        request_log._current.reset(token)


def test_responses_stream_disconnect_finishes_request_log(backend, monkeypatch):
    monkeypatch.setattr(request_log, "_detail_enabled", True)
    monkeypatch.setattr(request_log, "_content_enabled", False)
    monkeypatch.setattr(request_log, "_path", "")
    monkeypatch.setattr(request_log, "_buf", deque())
    token = request_log._current.set(None)

    async def run():
        from starlette.requests import Request

        async def receive():
            return {"type": "http.request", "body": json.dumps({"input": "x", "stream": True}).encode()}

        router = [r.original_router for r in server.app.routes if hasattr(r, "original_router")][-1]
        endpoint = next(r.endpoint for r in router.routes if r.path == "/v1/responses")
        request = Request(
            {"type": "http", "method": "POST", "path": "/v1/responses", "headers": [],
             "client": ("test", 1), "asgi": {"spec_version": "2.4"}},
            receive,
        )
        response = await endpoint(request)

        async def send(message):
            if b"response.output_text.delta" in message.get("body", b""):
                raise asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            await response(request.scope, receive, send)

    try:
        asyncio.run(run())
        rows = request_log.recent()
        assert rows
        assert rows[0]["outcome"] == "cancelled"
        assert request_log._current.get() is None
    finally:
        request_log._current.reset(token)


# Keep PR #32 allowlist / mixed-batch behavior visible next to these fixes.
def test_pr32_no_tools_keeps_prose_wrapped_dsml():
    prose = (
        "Here is an example: "
        '<|DSML|tool_calls><|DSML|invoke name="evil">'
        '<|DSML|parameter name="cmd">rm</|DSML|parameter>'
        "</|DSML|invoke></|DSML|tool_calls> done"
    )
    calls, cleaned = parse_dsml_tool_calls(prose, [])
    assert calls == []
    assert cleaned == prose
