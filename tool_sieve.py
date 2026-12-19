"""
StreamSieve — 流式筛分引擎

逐字符检测 DSML 工具调用标签，从 SSE 流中实时分离正文与工具调用。

v2.2.0 fixes:
* ``feed()`` no longer recurses on suffix tail; replaced with iterative loop.
* ``_split_safe()`` no longer holds an empty tail forever.
* ``_capture_buf`` has a hard size cap (configurable via
  ``DSML_MAX_BUFFER_BYTES``) to prevent unbounded growth from adversarial
  or malformed model output.
"""
import os
from dataclasses import dataclass
from typing import Any, Callable
from env_boot import load_project_env
from tool_dsml import tool_block_end, find_dsml_start, find_dsml_span, dsml_prefix_tail

load_project_env()


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(1024, int(raw))  # never allow less than 1 KiB
    except ValueError:
        return default


MAX_CAPTURE_BUFFER = _env_int("DSML_MAX_BUFFER_BYTES", 1024 * 1024)  # 1 MiB
_TAG_SCAN_TRANSLATION = str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ｜', 'abcdefghijklmnopqrstuvwxyz|')
# Match tool_dsml._DSML_PREFIX, which uses ASCII \s (space/tab/CR/LF/FF/VT).
_DSML_MARKER_SKIP = "|｜ \t\n\r\f\v"


def has_declared_tools(tool_names) -> bool:
    """True when at least one non-empty tool name was declared."""
    return any(isinstance(name, str) and name.strip() for name in (tool_names or ()))


@dataclass
class SieveEvent:
    type: str  # 'text' | 'tool_calls'
    data: Any


class StreamSieve:
    """实时筛分 SSE 流中的 DSML 工具调用。"""

    _TOOL_STARTS = [
        "<tool_calls>",
        "<tool_call>",
        "<invoke ",
        "<calls>",
    ]

    # Plain prefixes that *could* grow into a tool call tag. Used to decide
    # how much of the tail to hold while we wait for more characters.
    _TOOL_PREFIXES = (
        "<tool_calls", "<tool_call", "<calls", "<invoke",
    )

    def __init__(self, parse_fn: Callable | None = None,
                 max_capture_buffer: int | None = None,
                 detect_tools: bool = True):
        self.parse_fn = parse_fn
        self._pending = ""
        self._capture_buf = ""
        self._capturing = False
        self._detect_tools = bool(detect_tools)
        self._max_capture_buffer = (
            max_capture_buffer if max_capture_buffer is not None
            else MAX_CAPTURE_BUFFER
        )

    def feed(self, chunk: str) -> list[SieveEvent]:
        events: list[SieveEvent] = []
        if not chunk:
            return events
        if not self._detect_tools:
            # No tools were declared: DSML markers are ordinary prose and
            # must not be held back waiting for a closing tag.
            events.append(SieveEvent("text", chunk))
            return events
        if self._capturing:
            self._capture_buf += chunk
            if len(self._capture_buf) > self._max_capture_buffer:
                # Force-flush: the model is producing far more than a single
                # tool call; treat the buffer as plain text and recover.
                events.append(SieveEvent("text", self._capture_buf))
                self._capture_buf = ""
                self._capturing = False
                return events
            result = self._try_finish_capture()
            if result is not None:
                prefix, tool_calls, suffix = result
                if prefix:
                    events.append(SieveEvent("text", prefix))
                if tool_calls:
                    events.append(SieveEvent("tool_calls", tool_calls))
                # Iterative instead of recursive — Python's stack is finite
                # and a long suffix with many tool calls would blow it.
                if suffix:
                    self._pending = suffix
                self._capture_buf = ""
                self._capturing = False
                if suffix:
                    events.extend(self._drain_pending())
            elif self._capture_is_not_tool_markup():
                events.extend(self._emit_rejected_capture_prefix())
                if self._pending:
                    events.extend(self._drain_pending())
            return events

        self._pending += chunk
        start_idx = self._find_tool_start(self._pending)

        if start_idx >= 0:
            prefix = self._pending[:start_idx]
            rest = self._pending[start_idx:]
            self._pending = ""
            if prefix:
                events.append(SieveEvent("text", prefix))
            self._capture_buf = rest
            self._capturing = True
            result = self._try_finish_capture()
            if result is not None:
                prefix_text, tool_calls, suffix = result
                if prefix_text:
                    events.append(SieveEvent("text", prefix_text))
                if tool_calls:
                    events.append(SieveEvent("tool_calls", tool_calls))
                if suffix:
                    self._pending = suffix
                self._capture_buf = ""
                self._capturing = False
                if suffix:
                    events.extend(self._drain_pending())
            elif self._capture_is_not_tool_markup():
                events.extend(self._emit_rejected_capture_prefix())
                if self._pending:
                    events.extend(self._drain_pending())
        else:
            safe, hold = self._split_safe(self._pending)
            if safe:
                events.append(SieveEvent("text", safe))
            self._pending = hold

        return events

    def _drain_pending(self) -> list[SieveEvent]:
        """Iteratively process the pending buffer without recursion."""
        events: list[SieveEvent] = []
        while self._pending:
            if self._capturing:
                # Capture is set elsewhere; this branch shouldn't be hit
                # in the iterative path, but be defensive.
                break
            start_idx = self._find_tool_start(self._pending)
            if start_idx >= 0:
                prefix = self._pending[:start_idx]
                rest = self._pending[start_idx:]
                self._pending = ""
                if prefix:
                    events.append(SieveEvent("text", prefix))
                self._capture_buf = rest
                self._capturing = True
                result = self._try_finish_capture()
                if result is not None:
                    p, tcs, sfx = result
                    if p:
                        events.append(SieveEvent("text", p))
                    if tcs:
                        events.append(SieveEvent("tool_calls", tcs))
                    if sfx:
                        self._pending = sfx
                    self._capture_buf = ""
                    self._capturing = False
                    # Loop continues with any new pending.
                elif self._capture_is_not_tool_markup():
                    # Emit the rejected prefix and keep draining the shorter
                    # remainder. Never re-feed the same capture at index 0.
                    events.extend(self._emit_rejected_capture_prefix())
                else:
                    break
            else:
                safe, hold = self._split_safe(self._pending)
                if safe:
                    events.append(SieveEvent("text", safe))
                self._pending = hold
                # If hold is empty, we're done. If it isn't, the next
                # chunk will resolve it; we just stop the loop now to
                # avoid spinning.
                break
        return events

    def flush(self) -> list[SieveEvent]:
        events: list[SieveEvent] = []
        if not self._detect_tools:
            if self._pending:
                events.append(SieveEvent("text", self._pending))
                self._pending = ""
            return events
        if self._capturing:
            result = self._try_finish_capture()
            if result is not None:
                prefix, tool_calls, suffix = result
                if prefix:
                    events.append(SieveEvent("text", prefix))
                if tool_calls:
                    events.append(SieveEvent("tool_calls", tool_calls))
                if suffix:
                    events.append(SieveEvent("text", suffix))
            else:
                # 没闭合，当正文处理
                events.append(SieveEvent("text", self._capture_buf))
            self._capture_buf = ""
            self._capturing = False
        if self._pending:
            events.append(SieveEvent("text", self._pending))
            self._pending = ""
        return events

    def _find_tool_start(self, text: str) -> int:
        folded = text.translate(_TAG_SCAN_TRANSLATION)
        positions = []
        search_from = 0
        while search_from < len(text):
            relative = find_dsml_start(text[search_from:])
            if relative < 0:
                break
            marker = search_from + relative
            if self._dsml_marker_may_be_tool(text, marker):
                positions.append(marker)
                break
            # A prose `<|DSML|...` marker must not hide a later real tool call.
            search_from = marker + 1
        for tag in self._TOOL_STARTS:
            pos = folded.find(tag.lower())
            if pos >= 0:
                positions.append(pos)
        for prefix in self._TOOL_PREFIXES:
            pos = folded.find(prefix.lower())
            if pos >= 0:
                positions.append(pos)
        return min(positions, default=-1)

    def _emit_rejected_capture_prefix(self) -> list[SieveEvent]:
        """Release a rejected capture prefix as text and keep the remainder.

        The remainder is strictly shorter than the rejected capture, so a later
        rescan cannot loop on the same prefix.
        """
        captured = self._capture_buf
        self._capture_buf = ""
        self._capturing = False
        skip = self._rejected_prefix_length(captured)
        events: list[SieveEvent] = []
        if skip:
            events.append(SieveEvent("text", captured[:skip]))
        remainder = captured[skip:]
        if remainder or self._pending:
            self._pending = remainder + self._pending
        return events

    def _rejected_prefix_length(self, buf: str) -> int:
        """How many leading characters of a rejected capture to emit as text."""
        if not buf:
            return 0
        span = find_dsml_span(buf)
        if span is not None and span[0] == 0:
            return max(1, span[1])
        return 1

    _TOOL_TAG_NAMES = ("tool_calls", "tool_call", "calls", "invoke")
    _MAX_OPEN_TAG = 256

    def _dsml_marker_may_be_tool(self, text: str, marker: int) -> bool:
        """True when a DSML marker is, or can still grow into, a tool tag."""
        rest = text[marker:]
        folded = rest.translate(_TAG_SCAN_TRANSLATION)
        # Skip the `<|dsml|` / `|dsml|` prefix if it is already complete.
        idx = 0
        if folded.startswith("<"):
            idx = 1
        while idx < len(folded) and folded[idx] in _DSML_MARKER_SKIP:
            idx += 1
        if folded[idx:idx + 4] == "dsml":
            idx += 4
            while idx < len(folded) and folded[idx] in _DSML_MARKER_SKIP:
                idx += 1
        tail = folded[idx:]
        if not tail:
            return True
        for name in self._TOOL_TAG_NAMES:
            if name.startswith(tail) or tail.startswith(name):
                return True
        return False

    def _capture_is_not_tool_markup(self) -> bool:
        """Release prose that opened with `<|DSML|` but is not a tool call."""
        buf = self._capture_buf
        if not buf:
            return False
        # Bare <tool_calls> / <invoke ...> captures stay until closed or the
        # existing size cap fires. Inner <|DSML| markers belong to that open
        # wrapper and must not be treated as a new capture start.
        if buf.lstrip().lower().startswith(("<tool_calls", "<tool_call", "<calls", "<invoke")):
            return False
        marker = find_dsml_start(buf)
        if marker < 0:
            return len(buf) > self._MAX_OPEN_TAG
        if self._dsml_marker_may_be_tool(buf, marker):
            # Still a possible tool tag. If the opening tag never closes
            # after a bounded prefix, treat the rest as prose.
            gt = buf.find(">", marker)
            if gt == -1 and (len(buf) - marker) > self._MAX_OPEN_TAG:
                return True
            return False
        return True

    def _split_safe(self, text: str) -> tuple[str, str]:
        """Return ``(safe, hold)`` such that ``safe + hold == text`` and
        ``hold`` is the smallest suffix that could still grow into a
        DSML tool-call tag.
        """
        if not text:
            return "", ""
        if not self._detect_tools:
            return text, ""
        # Hold from the EARLIEST '<' or '|' whose tail can still grow into a
        # tag. Looking only at the last special character breaks when the
        # model streams "<|DSML|tool_calls>" in small pieces: with "<|" held,
        # the last special char is '|', so the '<' was emitted as text and the
        # capture started at "|DSML|...". The client then saw a stray "<"
        # before every streamed tool call, plus a leaked closing tag.
        cands = tuple(c.lower() for c in (*self._TOOL_STARTS, *self._TOOL_PREFIXES))
        folded = text.translate(_TAG_SCAN_TRANSLATION)
        hold_at = dsml_prefix_tail(text)
        for i in range(max(0, len(text) - max(map(len, cands))), len(text)):
            if folded[i] in "<|" and any(c.startswith(folded[i:]) for c in cands):
                hold_at = min(i,hold_at) if hold_at is not None else i
                break
        if hold_at is None or len(text)-hold_at > self._max_capture_buffer:
            return text, ""
        return text[:hold_at], text[hold_at:]

    def _try_finish_capture(self):
        if not self._capture_buf or not self.parse_fn:
            return None
        end = tool_block_end(self._capture_buf)
        if end is None:
            return None
        captured, suffix = self._capture_buf[:end], self._capture_buf[end:]
        tool_calls, cleaned = self.parse_fn(captured)
        if tool_calls:
            return ("", tool_calls, suffix)
        return (captured, None, suffix)
