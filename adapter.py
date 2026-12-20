"""
DeepSeek Chat API Adapter - WASM-based PoW solving, session management, streaming
Supports expert mode (thinking_enabled, search_enabled).

Anti-detection upgrades (2026-06):
- TLS/JA3 impersonation via curl_cffi (chrome131)
- Header set & values captured from a real Chrome 149 + chat.deepseek.com session
- Cookie jar auto-rotates Set-Cookie (cf_clearance / awswaf token refresh)
- Detects 405 x-amzn-waf-action=captcha and 403/429 cf-mitigated=challenge
"""
import json
import os
import time
import struct
import base64
import random
import threading
import datetime
from pathlib import Path
from wasmtime import Store, Module, Instance

try:
    from curl_cffi import requests as cffi_requests
except ImportError as e:
    raise SystemExit(
        "curl_cffi is required for TLS fingerprint impersonation.\n"
        "Run: pip install -r requirements.txt"
    ) from e

from env_boot import load_project_env

# Load .env before importing modules that snapshot os.environ at import time.
load_project_env()

from logger import get_logger
from prompt_compressor import compress_prompt, utf16_len, DEFAULT_LIMIT
from runtime_settings import auto_delete_upstream_sessions
from session_registry import REGISTRY

log = get_logger("adapter")


def _close_quietly(obj) -> None:
    close = getattr(obj, "close", None) if obj is not None else None
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _is_real_stream_chunk(token) -> bool:
    """True for non-empty content or thinking tokens yielded to callers."""
    if isinstance(token, str):
        return bool(token)
    if isinstance(token, dict) and token.get("__type") == "thinking":
        return bool(token.get("content"))
    return False


_FRAGMENT_SWITCH_OPS = {"", "SET", "APPEND"}


def _active_fragment(fragments):
    """Return the last dict fragment; the active one is always last."""
    if not isinstance(fragments, list):
        return None
    return next((item for item in reversed(fragments) if isinstance(item, dict)), None)


class _FragmentTracker:
    """Shared THINK/RESPONSE fragment state for stream and non-stream parsers.

    Upstream may switch fragments with ``o`` absent, ``SET``, or ``APPEND``.
    Non-text fragments (SEARCH/TIP/REQUEST/...) are ignored so their seed and
    later ``-1/content`` appends never leak into content or thinking.
    Repeated snapshots of the same fragment id emit only the unseen suffix.
    """

    def __init__(self):
        self.frag_type = None  # None | 'thinking' | 'content' | 'ignore'
        self.fragment_id = None
        self._emitted: dict = {}

    def apply_fragments(self, fragments):
        frag = _active_fragment(fragments)
        if frag is None:
            return None
        kind = str(frag.get("type") or "")
        raw_id = frag.get("id")
        self.fragment_id = raw_id if isinstance(raw_id, (int, str)) else None
        if kind == "THINK":
            self.frag_type = "thinking"
        elif kind == "RESPONSE":
            self.frag_type = "content"
        else:
            self.frag_type = "ignore"
            return None
        seed = frag.get("content", "")
        if not isinstance(seed, str) or not seed:
            return None
        text = self._unseen_suffix(seed)
        if not text:
            return None
        return self.frag_type, text

    def append_text(self, text):
        if not isinstance(text, str) or not text:
            return None
        if self.frag_type == "ignore":
            return None
        channel = "thinking" if self.frag_type == "thinking" else "content"
        self._remember(text)
        return channel, text

    def _unseen_suffix(self, snapshot: str) -> str:
        fid = self.fragment_id
        if fid is None:
            self._remember(snapshot)
            return snapshot
        already = self._emitted.get(fid, "")
        if snapshot.startswith(already):
            suffix = snapshot[len(already):]
            self._emitted[fid] = snapshot
            return suffix
        if already.startswith(snapshot) or already.endswith(snapshot):
            return ""
        self._emitted[fid] = already + snapshot
        return snapshot

    def _remember(self, text: str) -> None:
        fid = self.fragment_id
        if fid is None or not text:
            return
        self._emitted[fid] = self._emitted.get(fid, "") + text

BASE_URL = "https://chat.deepseek.com"
IMPERSONATE = os.environ.get("DEEPSEEK_IMPERSONATE", "chrome131")
try:
    JITTER_SECS = max(0.0, float(os.environ.get("DEEPSEEK_JITTER_SECS", "0.4") or 0))
except ValueError:
    JITTER_SECS = 0.0

# Backoff delays (seconds) before retrying after an upstream rate limit
# (RateLimitError). Each entry consumes one retry; after the last entry
# the error is surfaced to the caller. Disable by setting to empty.
try:
    _raw_delays = os.environ.get("DEEPSEEK_RATE_LIMIT_RETRY_DELAYS", "5,15")
    RATE_LIMIT_RETRY_DELAYS = [float(x) for x in _raw_delays.split(",") if x.strip()]
except ValueError:
    RATE_LIMIT_RETRY_DELAYS = []

_WASM_PATH = Path(__file__).resolve().parent / "sha3_wasm_bg.wasm"
with open(_WASM_PATH, "rb") as f:
    _WASM_BYTES = f.read()


class WASMError(Exception):
    pass


class PoWError(Exception):
    pass


class WAFChallengeError(Exception):
    """Raised when AWS WAF or Cloudflare returns a challenge response."""
    def __init__(self, kind: str, status: int, body: str = ""):
        super().__init__(f"{kind} challenge ({status}): {body[:200]}")
        self.kind = kind
        self.status = status
        self.body = body


class UpstreamEmptyError(RuntimeError):
    """Raised when the upstream returned a 200 with an empty body (no SSE
    data lines at all). This is typically a transient throttle/WAF state;
    the adapter retries once with a fresh session before giving up.
    """


class UpstreamHintError(RuntimeError):
    """Raised when the upstream signals an error via an SSE ``hint`` event
    (``type=error``) instead of an HTTP error — e.g. rate limiting. The
    adapter previously ignored these, surfacing them as empty content.
    """


class RateLimitError(UpstreamHintError):
    """Upstream rate limiting (finish_reason ``rate_limit_reached``:
    '消息发送过于频繁，请稍后重试'). Maps to HTTP 429 on the server side."""


class UserMutedError(RateLimitError):
    """The upstream answered with ``biz_msg: "user is muted"`` (biz_code 5)
    — an account-level penalty, not a protocol issue. The body is a plain
    JSON 200 (no SSE channel), so the parser previously saw zero tokens and
    misreported it as an empty response.
    """

    def __init__(self, message: str, mute_until: float | None = None):
        super().__init__(message, "user_muted")
        self.mute_until = mute_until


def _mute_msg(raw) -> str | None:
    """Return a human-readable mute message if ``raw`` is an upstream mute /
    enforcement body, else None. Detects the shape::

        {"code": 0, "data": {"biz_code": 5, "biz_msg": "user is muted",
                             "biz_data": {"is_muted": 1, "mute_until": ...}}}
    """
    if not isinstance(raw, dict):
        return None
    d = raw.get("data")
    if not isinstance(d, dict):
        return None
    biz_msg = str(d.get("biz_msg") or "")
    biz_code = d.get("biz_code")
    if biz_code is None:
        return None
    try:
        muted_code = int(biz_code) == 5
    except (TypeError, ValueError):
        muted_code = False
    if muted_code or "mute" in biz_msg.lower():
        until = ""
        bd = d.get("biz_data")
        if isinstance(bd, dict) and bd.get("mute_until"):
            try:
                until = ", unmuted at " + datetime.datetime.fromtimestamp(
                    float(bd["mute_until"])
                ).strftime("%Y-%m-%d %H:%M")
            except (TypeError, ValueError, OSError, OverflowError):
                until = ""
        return f"Upstream account muted: {biz_msg or 'user is muted'}{until} (上游账号已静音)"
    return None


# Upstream hif signature headers: the browser fetches these from dedicated
# endpoints and attaches them to chat/completion requests. Values are
# cached for the TTL announced via the x-hif-ttl response header (600s).
HIF_LEIM_URL = "https://hif-leim.deepseek.com/query"
HIF_DLIQ_URL = "https://hif-dliq.deepseek.com/query"


class _HifProvider:
    """Best-effort fetcher/cache for the ``x-hif-leim`` / ``x-hif-dliq``
    signature headers.

    Any failure (network, non-200, bad payload) degrades to no hif headers
    — the upstream currently accepts requests without them, so the main
    request must never fail because of hif. A stale cached value is reused
    if a refresh fails (better than dropping the header mid-session).
    """

    def __init__(self, client=None):
        self._client = client
        self._cache: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()

    def _fetch(self, url: str) -> tuple[str, float] | None:
        if self._client is None:
            return None
        try:
            resp = self._client.get(url, timeout=10)
            if resp.status_code != 200:
                return None
            try:
                ttl = float(resp.headers.get("x-hif-ttl", "600") or 600)
            except (TypeError, ValueError):
                ttl = 600.0
            value = resp.json().get("data", {}).get("biz_data", {}).get("value")
            if not value:
                return None
            return str(value), max(ttl, 1.0)
        except Exception as e:
            log.warning("hif_fetch_failed", extra={"url": url, "error": str(e)[:120]})
            return None

    def _get(self, key: str, url: str) -> str | None:
        now = time.time()
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and hit[1] > now:
                return hit[0]
        fetched = self._fetch(url)
        if fetched is None:
            with self._lock:
                hit = self._cache.get(key)
                return hit[0] if hit else None
        value, ttl = fetched
        with self._lock:
            self._cache[key] = (value, now + ttl)
        return value

    def headers(self) -> dict:
        """Return ``{x-hif-leim: ..., x-hif-dliq: ...}`` or ``{}`` on failure."""
        out = {}
        leim = self._get("leim", HIF_LEIM_URL)
        if leim:
            out["X-Hif-Leim"] = leim
        dliq = self._get("dliq", HIF_DLIQ_URL)
        if dliq:
            out["X-Hif-Dliq"] = dliq
        return out


class _WASMSolver:
    """WASM-based PoW solver (reused across calls) — thread-safe via lock."""

    def __init__(self):
        self._lock = threading.Lock()
        self.store = Store()
        module = Module(self.store.engine, _WASM_BYTES)
        instance = Instance(self.store, module, [])
        exports = instance.exports(self.store)
        self.memory = exports["memory"]
        self.wasm_solve = exports["wasm_solve"]
        self.add_to_stack = exports["__wbindgen_add_to_stack_pointer"]
        self.malloc = exports["__wbindgen_export_0"]
        self._wbindgen_free = exports["__wbindgen_export_2"]
        self._allocations: list[tuple[int, int]] = []

    def _encode(self, s: str):
        data = s.encode("utf-8")
        ptr = self.malloc(self.store, len(data), 1)
        mem = self.memory.data_ptr(self.store)
        for i, b in enumerate(data):
            mem[ptr + i] = b
        self._allocations.append((ptr, len(data)))
        return ptr, len(data)

    def _free_allocations(self):
        for ptr, length in self._allocations:
            try:
                self._wbindgen_free(self.store, ptr, length, 1)
            except Exception as e:
                log.debug("wasm_free_failed", extra={"ptr": ptr, "length": length, "error": str(e)})
        self._allocations.clear()

    def solve(self, challenge: str, salt: str, expire_at: int, difficulty: int) -> int:
        with self._lock:
            try:
                prefix = f"{salt}_{expire_at}_"
                stack_ptr = self.add_to_stack(self.store, -16)
                chal_ptr, chal_len = self._encode(challenge)
                prefix_ptr, prefix_len = self._encode(prefix)
                self.wasm_solve(self.store, stack_ptr, chal_ptr, chal_len,
                                prefix_ptr, prefix_len, float(difficulty))
                mem = self.memory.data_ptr(self.store)
                ret = int.from_bytes(bytes(mem[stack_ptr:stack_ptr + 4]),
                                     byteorder='little', signed=True)
                if ret == 0:
                    raise PoWError("WASM solver found no solution")
                result = struct.unpack('<d', bytes(mem[stack_ptr + 8:stack_ptr + 16]))[0]
                self.add_to_stack(self.store, 16)
                return int(result)
            finally:
                self._free_allocations()


class DeepSeekAdapter:
    """Adapter for DeepSeek Chat API"""

    # Captured 2026-06-19 from a live Chrome 149 session on chat.deepseek.com.
    # We DOWNGRADE the UA string to Chrome 131 to match what curl_cffi's
    # `chrome131` impersonation profile actually negotiates at the TLS layer:
    # the JA3/JA4 fingerprint comes from a Chrome 131 build, so a Chrome 149
    # UA on a Chrome 131 ClientHello is itself a fingerprint mismatch. Bump
    # both together when curl_cffi adds newer chrome profiles.
    _DEFAULT_UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    )
    _DEFAULT_SEC_CH_UA = (
        '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"'
    )

    def __init__(self, token: str, cookies: str,
                 impersonate: str = IMPERSONATE, proxy: str | None = None):
        self.token = self._normalize_token(token)
        self.cookies = cookies
        self.impersonate = impersonate
        self.proxy = proxy
        self._solver = None
        # curl_cffi.Session keeps a cookie jar that auto-merges Set-Cookie,
        # so cf_clearance / AWS WAF tokens stay fresh across calls.
        self._client = cffi_requests.Session(
            impersonate=impersonate,
            timeout=120,
            proxies={"all": proxy} if proxy else None,
        )
        # Best-effort hif signature headers (see _HifProvider); never
        # fails the main request.
        self._hif = _HifProvider(client=self._client)
        # Seed jar from the user-supplied cookie blob (one-shot import only;
        # afterwards the jar is the source of truth).
        if cookies:
            for part in cookies.split(";"):
                part = part.strip()
                if not part or "=" not in part:
                    continue
                name, value = part.split("=", 1)
                try:
                    self._client.cookies.set(
                        name.strip(), value.strip(), domain=".deepseek.com"
                    )
                except Exception as e:
                    log.debug(
                        "cookie_seed_failed",
                        extra={"name": name, "error": str(e)},
                    )

        self._msg_counters: dict[str, int] = {}
        # Session ids this adapter instance created. Delete refuses anything else.
        self._created_ids: set[str] = set()
        self._created_lock = threading.Lock()
        self._session_created_callback = None
        # Header set captured from a live browser fetch().
        # Names use the same casing the real browser sends.
        self._base_headers = {
            "User-Agent": self._DEFAULT_UA,
            "Accept": "*/*",
            "Accept-Encoding": "gzip, deflate, br, zstd",
            "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.token}",
            "Origin": BASE_URL,
            "Referer": f"{BASE_URL}/",
            "Priority": "u=1, i",
            "Sec-Ch-Ua": self._DEFAULT_SEC_CH_UA,
            "Sec-Ch-Ua-Mobile": "?0",
            "Sec-Ch-Ua-Platform": '"Windows"',
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
            # DeepSeek-specific application headers (current as of 2026-08-02).
            # x-client-version tracks the browser release; X-App-Version is no
            # longer sent by the real frontend and was dropped.
            "X-Client-Version": "2.3.0",
            "X-Client-Platform": "web",
            "X-Client-Locale": "zh_CN",
            "X-Client-Timezone-Offset": "28800",
            "x-client-bundle-id": "com.deepseek.chat",
        }
        from deepseek_files import DeepSeekFilesClient
        self.files = DeepSeekFilesClient(self._client, self._pow_headers, self._base_headers)

    def close(self) -> None:
        """Release the adapter's curl_cffi session."""
        _close_quietly(self._client)

    def set_session_created_callback(self, callback) -> None:
        """Notify the current request when this adapter creates a session.

        Retries inside ``chat`` / ``chat_stream`` call ``create_session``
        directly. The request uses the callback to record those ids.
        """
        self._session_created_callback = callback

    def forget_created_sessions(self, session_ids) -> None:
        with self._created_lock:
            for session_id in session_ids:
                self._created_ids.discard(session_id)

    @staticmethod
    def _normalize_token(token: str) -> str:
        """Accept either a bare token or DeepSeek's localStorage JSON wrapper.

        DeepSeek stores its token in localStorage as
            {"value":"<bare-token>","__version":"0"}
        but the network layer sends only the bare value as `Authorization:
        Bearer <bare-token>`. Users sometimes copy the localStorage form by
        mistake. Auto-unwrap it so the adapter accepts either form.
        """
        if not token:
            return token
        s = token.strip()
        if s.startswith("Bearer "):
            s = s[len("Bearer "):].strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict) and "value" in obj and isinstance(obj["value"], str):
                    return obj["value"]
            except (ValueError, TypeError):
                pass
        return s

    @staticmethod
    def _detect_waf_challenge(status: int, headers) -> str | None:
        """Return the challenge kind if the response is a WAF/CDN challenge."""
        get = headers.get if hasattr(headers, "get") else lambda k, d=None: dict(headers).get(k, d)
        waf_action = (get("x-amzn-waf-action") or "").lower()
        cf_mitigated = (get("cf-mitigated") or "").lower()
        if status == 405 and waf_action == "captcha":
            return "aws-waf-captcha"
        if status == 202 and waf_action == "challenge":
            return "aws-waf-challenge"
        if status in (403, 429) and cf_mitigated == "challenge":
            return "cloudflare-challenge"
        return None

    @property
    def solver(self):
        if self._solver is None:
            self._solver = _WASMSolver()
        return self._solver

    def _get_challenge(self, target_path: str = "/api/v0/chat/completion"):
        resp = self._client.post(
            f"{BASE_URL}/api/v0/chat/create_pow_challenge",
            json={"target_path": target_path},
            headers=self._base_headers,
        )
        kind = self._detect_waf_challenge(resp.status_code, resp.headers)
        if kind:
            raise WAFChallengeError(kind, resp.status_code, resp.text)
        resp.raise_for_status()
        data = resp.json()
        try:
            return data["data"]["biz_data"]["challenge"]
        except (KeyError, TypeError) as e:
            raise RuntimeError(
                f"Unexpected challenge response structure: {data.get('code', 'unknown')} - {data.get('msg', str(e))}"
            )

    def _solve(self, challenge_data: dict) -> str:
        nonce = self.solver.solve(
            challenge=challenge_data["challenge"],
            salt=challenge_data["salt"],
            expire_at=challenge_data["expire_at"],
            difficulty=challenge_data["difficulty"],
        )
        raw = json.dumps({
            "algorithm": "DeepSeekHashV1",
            "challenge": challenge_data["challenge"],
            "salt": challenge_data["salt"],
            "answer": nonce,
            "signature": challenge_data["signature"],
            "target_path": challenge_data["target_path"],
        }, separators=(",", ":"))
        return base64.b64encode(raw.encode()).decode()

    def _pow_headers(self, target_path: str = "/api/v0/chat/completion",
                     include_hif: bool = True):
        if JITTER_SECS > 0:
            time.sleep(random.uniform(0, JITTER_SECS))
        c = self._get_challenge(target_path)
        pow_h = self._solve(c)
        headers = {**self._base_headers, "X-DS-PoW-Response": pow_h}
        if include_hif:
            headers.update(self._hif.headers())
        return headers

    def create_session(self) -> str:
        """Create a new chat session, returns session_id"""
        headers = self._pow_headers("/api/v0/chat/completion", include_hif=False)
        resp = self._client.post(
            f"{BASE_URL}/api/v0/chat_session/create",
            json={"target_path": "/api/v0/chat/completion"},
            headers=headers,
        )
        kind = self._detect_waf_challenge(resp.status_code, resp.headers)
        if kind:
            raise WAFChallengeError(kind, resp.status_code, resp.text)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"Session creation failed: {data}")
        biz = data["data"]["biz_data"]
        # Handle both formats: direct id vs nested chat_session.id
        if "id" in biz:
            session_id = biz["id"]
        else:
            session_id = biz["chat_session"]["id"]
        if not isinstance(session_id, str) or not session_id:
            raise RuntimeError("Session creation failed: missing id")
        with self._created_lock:
            self._created_ids.add(session_id)
        callback = self._session_created_callback
        if callback is not None:
            try:
                callback(session_id)
            except Exception as exc:
                log.warning(
                    "session_created_callback_failed",
                    extra={"error": type(exc).__name__},
                )
        return session_id

    def _cookie_header(self) -> str:
        """Cookie header for a one-off client, including jar refreshes."""
        parts: list[str] = []
        seen: set[str] = set()
        try:
            jar = getattr(self._client.cookies, "jar", None)
            if jar is not None:
                for cookie in jar:
                    name = getattr(cookie, "name", "") or ""
                    if name and name not in seen:
                        parts.append(f"{name}={getattr(cookie, 'value', '')}")
                        seen.add(name)
        except Exception:
            pass
        if self.cookies:
            for part in self.cookies.split(";"):
                part = part.strip()
                if not part or "=" not in part:
                    continue
                name = part.split("=", 1)[0].strip()
                if name not in seen:
                    parts.append(part)
                    seen.add(name)
        return "; ".join(parts)

    def _deletable_session_ids(self, session_ids, account_id: str | None) -> list[str]:
        allowed: list[str] = []
        seen: set[str] = set()
        with self._created_lock:
            local = set(self._created_ids)
        for session_id in session_ids:
            if not isinstance(session_id, str):
                continue
            session_id = session_id.strip()
            if not session_id or session_id in seen:
                continue
            if session_id in local:
                allowed.append(session_id)
                seen.add(session_id)
                continue
            owner = REGISTRY.owner(session_id)
            if owner and account_id and owner == account_id:
                allowed.append(session_id)
                seen.add(session_id)
        return allowed

    @staticmethod
    def _safe_delete_error(exc: Exception) -> str:
        if isinstance(exc, RuntimeError):
            message = str(exc)
            if message in {"invalid_json", "rejected"} or (
                message.startswith("http_") and message[5:].isdigit()
            ):
                return message
        return type(exc).__name__

    def delete_chat_sessions(self, session_ids, *, account_id: str | None = None) -> None:
        """Delete upstream chats this process created.

        The browser delete is ``POST /api/v0/chat_session/delete`` with
        ``{"chat_session_ids": [...]}`` and no PoW header. Failures are logged
        and swallowed so a cleanup error cannot replace an API response.
        Ids that this process did not record are ignored.
        """
        if not auto_delete_upstream_sessions():
            return
        allowed = self._deletable_session_ids(session_ids, account_id)
        if not allowed:
            return
        try:
            self._post_delete(allowed)
        except Exception as exc:
            log.warning(
                "upstream_session_delete_failed",
                extra={"count": len(allowed), "error": self._safe_delete_error(exc)},
            )
            return
        self.forget_created_sessions(allowed)
        REGISTRY.forget(allowed)
        log.debug("upstream_session_deleted", extra={"count": len(allowed)})

    def _post_delete(self, session_ids: list[str]) -> None:
        headers = dict(self._base_headers)
        cookie = self._cookie_header()
        if cookie:
            headers["Cookie"] = cookie
        # A fresh client avoids the account session left mid-stream.
        client = cffi_requests.Session(
            impersonate=self.impersonate,
            timeout=15,
            proxies={"all": self.proxy} if self.proxy else None,
        )
        try:
            resp = client.post(
                f"{BASE_URL}/api/v0/chat_session/delete",
                json={"chat_session_ids": session_ids},
                headers=headers,
            )
            status = getattr(resp, "status_code", 0) or 0
            if status >= 400:
                raise RuntimeError(f"http_{status}")
            try:
                data = resp.json()
            except Exception as exc:
                raise RuntimeError("invalid_json") from exc
            if not isinstance(data, dict) or data.get("code") != 0:
                raise RuntimeError("rejected")
            biz = data.get("data")
            if isinstance(biz, dict) and biz.get("biz_code") not in (0, None):
                raise RuntimeError("rejected")
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass

    def _parse_sse(self, text: str):
        """Parse SSE text into a list of events"""
        events = []
        current_event = ""
        for line in text.split("\n"):
            if not line.strip():
                # SSE event boundary: a blank line ends the current frame.
                current_event = ""
                continue
            if line.startswith("event: "):
                current_event = line[7:]
            elif line.startswith("data: "):
                data_str = line[6:]
                if data_str:
                    try:
                        events.append((current_event, json.loads(data_str)))
                    except json.JSONDecodeError:
                        events.append((current_event, data_str))
                current_event = ""
        return events

    @staticmethod
    def _scan_toast_errors(events):
        """Return the first upstream toast error in ``events`` as
        ``(message, finish_reason)``, or ``None`` if there is none.

        DeepSeek's web backend signals "this client is too old to use
        Expert / your account hit a content policy / etc." via an SSE
        ``toast`` event with ``type=error`` instead of a non-2xx HTTP
        status. Without this scan we silently turn that into an empty
        completion (issue #8) and the user has no idea why.
        """
        for event_type, data in events:
            if event_type != "toast" or not isinstance(data, dict):
                continue
            if str(data.get("type", "")).lower() != "error":
                continue
            content = data.get("content") or data.get("msg") or ""
            finish_reason = data.get("finish_reason") or "upstream_toast_error"
            return content, finish_reason
        return None

    @staticmethod
    def _scan_hint_errors(events):
        """Return the first upstream ``hint`` error in ``events`` as
        ``(message, finish_reason)`` or ``None``.

        Rate limiting arrives as an SSE ``event: hint`` frame with
        ``type=error`` and ``finish_reason=rate_limit_reached``
        ('消息发送过于频繁，请稍后重试'). Previously unparsed, so a
        rate-limited request looked like a successful empty completion.
        """
        for event_type, data in events:
            if event_type != "hint" or not isinstance(data, dict):
                continue
            if str(data.get("type", "")).lower() != "error":
                continue
            content = data.get("content") or data.get("msg") or ""
            finish_reason = data.get("finish_reason") or "upstream_hint_error"
            return content, finish_reason
        return None

    @staticmethod
    def _raise_hint_error(content: str, finish_reason: str):
        if finish_reason == "rate_limit_reached" or "频繁" in (content or ""):
            raise RateLimitError(content or "rate limited", finish_reason)
        raise UpstreamHintError(
            f"upstream_hint_error: {content or ''} ({finish_reason})"
        )

    def _send_completion(self, session_id: str, prompt: str, stream: bool = False,
                         model_type: str | None = None,
                         thinking_enabled: bool = False, search_enabled: bool = False,
                         parent_message_id: int | None = None,
                         ref_file_ids: list[str] | None = None):
        """Send a completion request, returns raw response.

        ``parent_message_id`` is the message id from the previous turn in
        this chat_session. Pass ``None`` to start a fresh thread. When the
        caller doesn't provide one, the per-session counter is used as a
        monotonically increasing fallback (legacy behavior).
        """
        headers = self._pow_headers("/api/v0/chat/completion")
        if parent_message_id is None:
            mid = self._msg_counters.get(session_id, 0) + 1
            self._msg_counters[session_id] = mid
            parent_message_id = mid - 1 if mid > 1 else None
        prompt, _cs = compress_prompt(prompt)
        if _cs["original_chars"] > _cs["limit"]:
            log.info("prompt_compressed", extra={"stream": stream,
                "original_chars": _cs["original_chars"], "final_chars": _cs.get("final_chars"),
                "lossless_only": _cs["lossless_only"], "dropped_turns": _cs["dropped_turns"],
                "truncated": _cs["truncated"]})
        body = {
            "chat_session_id": session_id,
            "parent_message_id": parent_message_id,
            "model_type": model_type,
            "prompt": prompt,
            "ref_file_ids": ref_file_ids or [],
            "stream": stream,
            "thinking_enabled": thinking_enabled,
            "search_enabled": search_enabled,
            "preempt": False,
        }
        # Non-streaming calls use a fresh Session: a pooled connection left
        # dirty by a previously streamed call (iter_lines abandoned on the
        # FINISHED status) could otherwise be reused here and return an
        # empty body. The extra TLS handshake is negligible for non-stream.
        owned_client = None
        resp = None
        if stream:
            client = self._client
        else:
            owned_client = cffi_requests.Session(
                impersonate=self.impersonate,
                timeout=120,
                proxies={"all": self.proxy} if self.proxy else None,
            )
            client = owned_client
        try:
            resp = client.post(
                f"{BASE_URL}/api/v0/chat/completion",
                json=body,
                headers=headers,
            )
            kind = self._detect_waf_challenge(resp.status_code, resp.headers)
            if kind:
                raise WAFChallengeError(kind, resp.status_code, resp.text)
            resp.raise_for_status()
            if owned_client is not None:
                # Caller must close the response; that also closes this session.
                # Transfer ownership only after the attachment succeeds so a
                # slotted/frozen response cannot leak the temporary Session.
                resp._ds_owned_session = owned_client
                owned_client = None
            return resp
        except BaseException:
            _close_quietly(resp)
            raise
        finally:
            _close_quietly(owned_client)

    def chat(self, session_id: str, prompt: str, model_type: str | None = None,
             thinking_enabled: bool = False, search_enabled: bool = False,
             parent_message_id: int | None = None,
             ready_out: dict | None = None, ref_file_ids: list[str] | None = None,
             retry_prompt: str | None = None,
             retry_ref_file_ids: list[str] | None = None) -> tuple[str, str]:
        """Send a non-streaming chat message.

        Returns ``(content, thinking)``:
          * ``content`` — the user-facing answer (concatenated text tokens).
          * ``thinking`` — the expert-mode reasoning chain (empty string in
            quick mode or when ``thinking_enabled`` is False).

        Previously this method silently discarded ``thinking_parts``,
        which meant the Anthropic ``/v1/messages`` non-streaming endpoint
        could never expose the ``thinking`` content block. Callers that
        only care about the visible text should unpack with
        ``content, _ = adapter.chat(...)``.

        ``ready_out`` is an optional dict the caller provides; when the
        upstream ``ready`` event is seen the adapter fills
        ``ready_out["response_message_id"]`` (and keys it by the session
        actually used). This maintains the multi-turn parent chain — the
        server caches this id and re-sends it as ``parent_message_id`` on
        the next turn.
        """
        for attempt in range(1, max(len(RATE_LIMIT_RETRY_DELAYS), 1) + 2):
            try:
                ret = self._chat_once(session_id, prompt, model_type=model_type,
                                      thinking_enabled=thinking_enabled,
                                      search_enabled=search_enabled,
                                      parent_message_id=parent_message_id,
                                      ready_out=ready_out, ref_file_ids=ref_file_ids)
                if ready_out is not None:
                    ready_out["session_id"] = session_id
                return ret
            except UserMutedError:
                # Account-level penalty: persists until mute_until, retrying
                # with backoff would only waste time. Surface immediately.
                raise
            except RateLimitError:
                idx = attempt - 1
                if idx >= len(RATE_LIMIT_RETRY_DELAYS):
                    raise
                delay = RATE_LIMIT_RETRY_DELAYS[idx]
                log.warning("upstream_rate_limit_retry_nonstream",
                            extra={"attempt": attempt, "delay": delay})
                time.sleep(delay)
                session_id = self.create_session()
                # Fresh session: no parent id from the stale session may be
                # re-sent, or the upstream replies empty again.
                parent_message_id = None
                if retry_prompt is not None:
                    prompt = retry_prompt
                    ref_file_ids = retry_ref_file_ids
            except UpstreamEmptyError:
                if attempt > 1:
                    raise
                log.warning("upstream_empty_retry_nonstream")
                session_id = self.create_session()
                # Fresh session: never re-send the stale parent id.
                parent_message_id = None
                if retry_prompt is not None:
                    prompt = retry_prompt
                    ref_file_ids = retry_ref_file_ids
        raise UpstreamEmptyError("upstream returned empty response")  # pragma: no cover

    def _chat_once(self, session_id: str, prompt: str, model_type: str | None = None,
                   thinking_enabled: bool = False, search_enabled: bool = False,
                   parent_message_id: int | None = None,
                   ready_out: dict | None = None,
                   ref_file_ids: list[str] | None = None) -> tuple[str, str]:
        resp = self._send_completion(session_id, prompt, stream=False,
                                     model_type=model_type,
                                     thinking_enabled=thinking_enabled,
                                     search_enabled=search_enabled,
                                     parent_message_id=parent_message_id, ref_file_ids=ref_file_ids)
        try:
            return self._parse_nonstream_response(resp, session_id, ready_out)
        finally:
            owned = getattr(resp, "_ds_owned_session", None)
            _close_quietly(resp)
            _close_quietly(owned)

    def _parse_nonstream_response(self, resp, session_id: str,
                                  ready_out: dict | None = None) -> tuple[str, str]:
        if not resp.text or not resp.text.strip():
            raise UpstreamEmptyError("upstream returned empty response body")

        # A mute/enforcement body is a plain JSON 200 (not SSE) — check it
        # before the SSE parse (which would silently drop it).
        try:
            raw = json.loads(resp.text)
        except json.JSONDecodeError:
            raw = None
        mute = _mute_msg(raw) if isinstance(raw, dict) else None
        if mute:
            raise UserMutedError(mute)

        events = self._parse_sse(resp.text)

        # Issue #8: upstream may reject with a `toast` event of type=error
        # instead of a non-2xx HTTP status. Surface that to the caller as
        # a real exception instead of silently returning empty content.
        toast = self._scan_toast_errors(events)
        if toast is not None:
            raise RuntimeError(f"upstream_toast_error: {toast[0]} ({toast[1]})")

        # Multi-turn parent chain: capture the upstream response message id
        # from the `event: ready` frame (or the response message_id field)
        # so the caller can cache it and send it as parent_message_id on
        # the next turn. Without this, reusing a cached session for a
        # second turn fails with an empty upstream response.
        if ready_out is not None:
            for event_type, data in events:
                if not isinstance(data, dict):
                    continue
                mid = None
                if event_type == "ready" and isinstance(data.get("response_message_id"), int):
                    mid = data["response_message_id"]
                elif isinstance(data.get("v"), dict) and 'response' in data["v"]:
                    r = data["v"]["response"]
                    if isinstance(r.get("message_id"), int):
                        mid = r["message_id"]
                if mid is not None:
                    ready_out["response_message_id"] = mid
                    ready_out["session_id"] = session_id
                    break

        # Rate limiting arrives as an `event: hint` with type=error
        # (finish_reason=rate_limit_reached). Surface it instead of
        # returning an empty completion.
        hint = self._scan_hint_errors(events)
        if hint is not None:
            self._raise_hint_error(hint[0], hint[1])

        # Collect all content from both normal mode and expert fragment mode
        content_parts = []
        thinking_parts = []
        fragments = _FragmentTracker()

        def _collect(piece):
            if not piece:
                return
            channel, text = piece
            (thinking_parts if channel == "thinking" else content_parts).append(text)

        for event_type, data in events:
            if not isinstance(data, dict):
                continue
            p = data.get("p", "")
            o = data.get("o") or ""
            v = data.get("v", "")

            # Expert mode: initial response with fragments
            if isinstance(v, dict) and 'response' in v:
                resp_data = v['response']
                initial = resp_data.get('fragments', [])
                if initial:
                    _collect(fragments.apply_fragments(initial))
                continue

            # Expert mode: fragment content append
            if p == "response/fragments/-1/content" and o == "APPEND":
                _collect(fragments.append_text(v))
                continue
            if p == "response/fragments/-1/content" and not o:
                # Frag content without o (happens after fragment switch)
                _collect(fragments.append_text(v))
                continue

            # Expert mode: fragment switch (plain SET, explicit SET, or APPEND)
            if p == "response/fragments" and o in _FRAGMENT_SWITCH_OPS:
                if isinstance(v, list) and v:
                    _collect(fragments.apply_fragments(v))
                continue

            # Normal mode
            if p == "response/content" and o == "APPEND":
                if isinstance(v, str) and v:
                    content_parts.append(v)
                continue

            # Plain token event — belongs to current fragment or normal mode
            if "v" in data and "p" not in data and "o" not in data:
                _collect(fragments.append_text(data["v"]))
                continue

        content = "".join(content_parts)
        thinking = "".join(thinking_parts)
        # Defense-in-depth: a response with neither visible content nor
        # reasoning is almost never legitimate (upstream occasionally
        # returns an empty SSE after a streamed call). Surface it as an
        # UpstreamEmptyError so the caller retries once with a fresh
        # session instead of silently returning empty content.
        if not content and not thinking:
            raise UpstreamEmptyError("upstream returned empty content")
        return content, thinking

    def chat_stream(self, session_id: str, prompt: str,
                    model_type: str | None = None,
                    thinking_enabled: bool = False, search_enabled: bool = False,
                    parent_message_id: int | None = None,
                    ready_out: dict | None = None, ref_file_ids: list[str] | None = None,
                    retry_prompt: str | None = None,
                    retry_ref_file_ids: list[str] | None = None):
        """Stream a chat message, yields content tokens.

        In expert mode (model_type='expert'), yields dicts with
        __type='thinking' for reasoning tokens and strings for final content.

        ``parent_message_id`` is the message id from the previous turn; pass
        ``None`` to start a fresh thread.

        ``ready_out`` is an optional dict filled with the upstream
        ``response_message_id`` (and the session id actually used) when the
        ``event: ready`` frame arrives. The caller caches it and re-sends it
        as ``parent_message_id`` on the next turn to keep multi-turn sessions
        working (a stale parent id makes the upstream reply empty).

        A completely empty upstream stream (no tokens at all) is retried
        once with a fresh session; if it is still empty an
        ``UpstreamEmptyError`` is raised.
        """
        for attempt in range(1, max(len(RATE_LIMIT_RETRY_DELAYS), 1) + 2):
            yielded = False
            pending: list = []
            try:
                for token in self._chat_stream_once(
                        session_id, prompt, model_type=model_type,
                        thinking_enabled=thinking_enabled,
                        search_enabled=search_enabled,
                        parent_message_id=parent_message_id,
                        ready_out=ready_out, ref_file_ids=ref_file_ids):
                    if _is_real_stream_chunk(token):
                        if not yielded:
                            for item in pending:
                                yield item
                            pending.clear()
                            yielded = True
                        yield token
                    elif yielded:
                        yield token
                    else:
                        # Hold status / empty chunks until real content
                        # arrives so a retry cannot splice a second answer
                        # after the caller has already seen FINISHED.
                        pending.append(token)
            except UserMutedError:
                # Account-level penalty: persists until mute_until — surface
                # immediately, no backoff retry.
                raise
            except RateLimitError:
                if yielded:
                    raise
                idx = attempt - 1
                if idx >= len(RATE_LIMIT_RETRY_DELAYS):
                    raise
                delay = RATE_LIMIT_RETRY_DELAYS[idx]
                log.warning("upstream_rate_limit_retry_stream",
                            extra={"attempt": attempt, "delay": delay})
                time.sleep(delay)
            except UpstreamEmptyError:
                if yielded or attempt > 1:
                    raise
            else:
                if yielded:
                    for item in pending:
                        yield item
                    return
                log.warning("upstream_empty_retry_stream")
            if attempt > max(len(RATE_LIMIT_RETRY_DELAYS), 1):
                break
            session_id = self.create_session()
            # The retry uses a brand-new session — a parent message id from
            # the stale session is invalid there and makes the upstream
            # reply empty again. Start a fresh thread.
            parent_message_id = None
            if retry_prompt is not None:
                prompt = retry_prompt
                ref_file_ids = retry_ref_file_ids
        raise UpstreamEmptyError("upstream returned empty response")  # pragma: no cover

    def _chat_stream_once(self, session_id: str, prompt: str,
                          model_type: str | None = None,
                          thinking_enabled: bool = False, search_enabled: bool = False,
                          parent_message_id: int | None = None,
                          ready_out: dict | None = None,
                          ref_file_ids: list[str] | None = None):
        headers = self._pow_headers("/api/v0/chat/completion")
        if parent_message_id is None:
            mid = self._msg_counters.get(session_id, 0) + 1
            self._msg_counters[session_id] = mid
            parent_message_id = mid - 1 if mid > 1 else None
        prompt, _cs = compress_prompt(prompt)
        if _cs["original_chars"] > _cs["limit"]:
            log.info("prompt_compressed", extra={"stream": True,
                "original_chars": _cs["original_chars"], "final_chars": _cs.get("final_chars"),
                "lossless_only": _cs["lossless_only"], "dropped_turns": _cs["dropped_turns"],
                "truncated": _cs["truncated"]})
        body = {
            "chat_session_id": session_id,
            "parent_message_id": parent_message_id,
            "model_type": model_type,
            "prompt": prompt,
            "ref_file_ids": ref_file_ids or [],
            "stream": True,
            "thinking_enabled": thinking_enabled,
            "search_enabled": search_enabled,
            "preempt": False,
        }
        resp = self._client.post(
            f"{BASE_URL}/api/v0/chat/completion",
            json=body, headers=headers, stream=True,
        )
        try:
            kind = self._detect_waf_challenge(resp.status_code, resp.headers)
            if kind:
                # Drain so the connection can be reused.
                try:
                    body_text = resp.text
                except Exception as e:
                    log.debug("waf_body_read_failed", extra={"error": str(e)})
                    body_text = ""
                raise WAFChallengeError(kind, resp.status_code, body_text)
            resp.raise_for_status()
            fragments = _FragmentTracker()
            current_event = ""  # tracks the most recent `event:` SSE field

            for line in resp.iter_lines():
                # curl_cffi yields bytes from iter_lines.
                if isinstance(line, (bytes, bytearray)):
                    try:
                        line = line.decode("utf-8")
                    except UnicodeDecodeError:
                        continue
                line = line.rstrip()
                if not line:
                    # SSE dispatches an event on a blank line; the next frame
                    # must not inherit this frame's `event:` field.
                    current_event = ""
                    continue
                if line.startswith("event: "):
                    current_event = line[7:]
                    continue
                if line.startswith("data: "):
                    data_str = line[6:]
                    if not data_str:
                        current_event = ""
                        continue
                    try:
                        data = json.loads(data_str)
                    except json.JSONDecodeError:
                        current_event = ""
                        continue
                else:
                    # Plain JSON body (non-SSE) — e.g. the account-mute
                    # enforcement payload. Try to parse it; if it doesn't
                    # look like our envelope, skip.
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                frame_event = current_event
                current_event = ""
                if not isinstance(data, dict):
                    continue

                p = data.get("p", "")
                o = data.get("o") or ""
                v = data.get("v", "")

                # Account-level mute enforcement arrives as a plain JSON
                # 200 body (no SSE channel) — surface it as a real error
                # instead of an empty response.
                mute = _mute_msg(data)
                if mute:
                    raise UserMutedError(mute)

                # Upstream may reject with a `toast` event of type=error
                # (issue #8). Surface it as a real error so the SSE
                # consumer sees the upstream message instead of empty
                # content. The `event: toast` line and the `toast`
                # payload both arrive as separate SSE frames, so we have
                # to check both — sometimes the server only sends the
                # data frame with the toast field inline.
                # Upstream error events (toast / hint). The payload may be the
                # top-level data dict itself ({type, content, finish_reason})
                # or wrapped as {"v": {...}} — check both.
                err = (data if isinstance(data, dict)
                       and str(data.get("type", "")).lower() == "error" else None)
                if err is None and isinstance(v, dict) \
                        and str(v.get("type", "")).lower() == "error":
                    err = v
                if frame_event == "toast" and err is not None:
                    raise RuntimeError(
                        f"upstream_toast_error: {err.get('content') or err.get('msg') or ''} "
                        f"({err.get('finish_reason') or 'upstream_toast_error'})"
                    )
                if frame_event == "hint" and err is not None:
                    self._raise_hint_error(
                        err.get("content") or err.get("msg") or "",
                        err.get("finish_reason") or "upstream_hint_error",
                    )

                # Multi-turn parent chain: record the upstream response
                # message id from the `event: ready` frame so the caller can
                # cache and re-send it as parent_message_id next turn.
                if ready_out is not None and frame_event == "ready":
                    if isinstance(data.get("response_message_id"), int):
                        ready_out["response_message_id"] = data["response_message_id"]
                        ready_out["session_id"] = session_id
                if isinstance(data.get("toast"), dict) and \
                        str(data["toast"].get("type", "")).lower() == "error":
                    t = data["toast"]
                    raise RuntimeError(
                        f"upstream_toast_error: {t.get('content') or t.get('msg') or ''} "
                        f"({t.get('finish_reason') or 'upstream_toast_error'})"
                    )

                # Initial response with fragments (expert mode)
                if isinstance(v, dict) and 'response' in v:
                    resp_data = v['response']
                    initial = resp_data.get('fragments', [])
                    if initial:
                        piece = fragments.apply_fragments(initial)
                        if piece:
                            channel, text = piece
                            if channel == "thinking":
                                yield {"__type": "thinking", "content": text}
                            else:
                                yield text
                    else:
                        fragments.frag_type = 'content'
                        content = resp_data.get('content', '')
                        if isinstance(content, str) and content:
                            yield content
                    continue

                # Fragment content append (expert mode)
                if p == "response/fragments/-1/content" and o == "APPEND":
                    piece = fragments.append_text(v)
                    if piece:
                        channel, text = piece
                        if channel == "thinking":
                            yield {"__type": "thinking", "content": text}
                        else:
                            yield text
                    continue

                # Fragment content without o (after fragment switch in batched responses)
                if p == "response/fragments/-1/content" and not o:
                    piece = fragments.append_text(v)
                    if piece:
                        channel, text = piece
                        if channel == "thinking":
                            yield {"__type": "thinking", "content": text}
                        else:
                            yield text
                    continue

                # Fragment switch (expert mode): plain SET, explicit SET, or APPEND.
                # The active fragment is the last dict in the list.
                if p == "response/fragments" and o in _FRAGMENT_SWITCH_OPS:
                    if isinstance(v, list) and v:
                        piece = fragments.apply_fragments(v)
                        if piece:
                            channel, text = piece
                            if channel == "thinking":
                                yield {"__type": "thinking", "content": text}
                            else:
                                yield text
                    continue

                # Normal mode content
                if p == "response/content" and o == "APPEND":
                    if isinstance(v, str) and v:
                        yield v
                    continue

                # Plain token event
                if "v" in data and "p" not in data and "o" not in data:
                    piece = fragments.append_text(data["v"])
                    if piece:
                        channel, text = piece
                        if channel == "thinking":
                            yield {"__type": "thinking", "content": text}
                        else:
                            yield text
                    continue

                # Status
                if p == "response/status":
                    yield {"__type": "status", "status": v}
                    continue
        finally:
            try:
                resp.close()
            except Exception as e:
                log.debug("response_close_failed", extra={"error": str(e)})
