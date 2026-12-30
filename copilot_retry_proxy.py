#!/usr/bin/env python3
"""
Local retry, pacing, and Assist tool-emulation proxy for VS Code Copilot Chat
custom endpoints (any OpenAI-compatible API; set UPSTREAM to its base URL)

- Retries 429/5xx responses and paces requests against a shared TPM/RPM budget.
- Assist models have no native tool calling, so their requests are flattened into one
  prompt that lists the tool schemas and past tool calls as `<tool_call>` blocks. The
  model's `<tool_call>` output is parsed back into OpenAI `tool_calls` stream events.
- Several independent `<tool_call>` blocks in one response become parallel tool calls,
  so the model doesn't need a full round trip per file read or search.
- Thought-tagged output, malformed tool calls, and invented transcript markers are never
  shown as chat text.
"""
import base64
import email.utils
import functools
import http.client
import io
import json
import os
import random
import re
import select
import socket
import socketserver
import ssl
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "23"
ON_WINDOWS = os.name == "nt"

# ---------------------------------------------------------------------------
# Environment Configuration & Quota Profiles
# ---------------------------------------------------------------------------
UPSTREAM = os.environ.get("UPSTREAM", "").rstrip("/")
PORT = int(os.environ.get("PORT", "8765"))

QUOTA_MODE = os.environ.get("QUOTA_MODE", "low").strip().lower()
_IS_HIGH_QUOTA = QUOTA_MODE == "high"

MAX_RETRIES = int(os.environ.get("MAX_RETRIES", "8"))
MAX_WAIT = float(os.environ.get("MAX_WAIT", "60"))
MIN_WAIT = float(os.environ.get("MIN_WAIT", "2"))
UPSTREAM_TIMEOUT = float(os.environ.get("UPSTREAM_TIMEOUT", "300"))
# Python 3.13+ also rejects CAs that break RFC 5280 details, as some corporate ones do. 0 goes
# back to the checks older Pythons make; the chain, hostname, and expiry are still verified.
TLS_STRICT = os.environ.get("TLS_STRICT", "1") != "0"

# Per-minute limits shared by all models. Match these to your provider's limits.
TOKEN_BUDGET = int(os.environ.get("TOKEN_BUDGET", "600000"))
COMPLETION_RESERVE = max(0, int(os.environ.get("COMPLETION_RESERVE", "8000")))
RPM_BUDGET = int(os.environ.get("RPM_BUDGET", "118"))
PACE_FREE_MODELS = os.environ.get("PACE_FREE_MODELS", "1") != "0"

EMULATE_ASSIST_TOOLS = os.environ.get("EMULATE_ASSIST_TOOLS", "1") != "0"
FORCE_FREE_ASSIST = os.environ.get("FORCE_FREE_ASSIST", "0") != "0"
AUTO_ASSIST_FALLBACK = os.environ.get("AUTO_ASSIST_FALLBACK", "1") != "0"
BUDGET_REPROBE_SECONDS = max(0.0, float(os.environ.get("BUDGET_REPROBE_SECONDS", "900")))
CORE_TOOLS_ONLY = os.environ.get("CORE_TOOLS_ONLY", "0" if _IS_HIGH_QUOTA else "1") != "0"
READ_ONLY_TOOLS_ONLY = os.environ.get("READ_ONLY_TOOLS_ONLY", "0") == "1"

COMPACT_THRESHOLD_TOKENS = int(os.environ.get("COMPACT_THRESHOLD_TOKENS", "350000"))
TOOL_OUTPUT_MAX_CHARS = int(
    os.environ.get("TOOL_OUTPUT_MAX_CHARS", "80000" if _IS_HIGH_QUOTA else "48000")
)
OLD_TOOL_COMPACT_CHARS = int(
    os.environ.get("OLD_TOOL_COMPACT_CHARS", "8000" if _IS_HIGH_QUOTA else "4000")
)
COMPACT_SCHEMAS = os.environ.get("COMPACT_SCHEMAS", "1") != "0"

if ON_WINDOWS:
    STATE_DIR = os.path.join(
        os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local"), "copilot-retry-proxy")
else:
    STATE_DIR = os.path.expanduser("~/.local/state/copilot-retry-proxy")
USAGE_LOG = os.path.expanduser(os.environ.get("USAGE_LOG", os.path.join(STATE_DIR, "usage.csv")))
TIMING_LOG = os.path.expanduser(os.environ.get("TIMING_LOG", os.path.join(STATE_DIR, "timing.csv")))
LOG_FILE = os.path.expanduser(os.environ.get("LOG_FILE", os.path.join(STATE_DIR, "proxy.log")))
LOG_MAX_BYTES = 5_000_000
WINDOW = 60.0
JITTER = 1.5
RETRY_CODES = {429, 500, 502, 503, 504}
HOP_HEADERS = {
    "host", "content-length", "connection", "keep-alive", "transfer-encoding",
    "proxy-connection", "te", "upgrade", "accept-encoding",
}
RETRY_RE = re.compile(rb'"retry_after(?:_seconds)?"\s*:\s*([\d.]+)', re.IGNORECASE)
MODEL_RE = re.compile(rb'"model"\s*:\s*"([^"]*)"')
PROMPT_RE = re.compile(rb'"prompt_tokens"\s*:\s*(\d+)')
COMPLETION_RE = re.compile(rb'"completion_tokens"\s*:\s*(\d+)')
TOOL_CALL_BLOCK_RE = re.compile(
    r"<tool_call>\s*(?:```(?:json|xml)?\s*)?(.*?)(?:\s*```)?\s*</tool_call>",
    re.DOTALL,
)
THOUGHT_TAG_RE = re.compile(r"</?thought\b[^>]*>", re.IGNORECASE)
MIMIC_EXEC_TOOL_RE = re.compile(
    r"\[(?:Executed|Completed) tool (?:call )?`?([a-zA-Z0-9_\-\.]+)`?(?:\s+with arguments:\s*(\{.*?\}))?\s*\]",
    re.DOTALL,
)
REFUSAL_HISTORY_RE = re.compile(
    r"(?:I am Gemini Enterprise|Gemini Enterprise does not have direct access|do not have direct access to (?:execute|modify)|Local Environment\s*&\s*Agent Execution|Implementation Guidance\s*Gemini Enterprise|(?:I cannot|I can't) (?:directly )?(?:modify|edit) files in your (?:local )?workspace|(?:I cannot|I can't) execute Git commands on your (?:host|local) environment|(?:As\s+)?Gemini Enterprise,?\s+I\s+(?:do not|don't|cannot|can't)\s+have direct (?:execution )?access|(?:I\s+)?(?:do not|don't)\s+have direct execution access to run (?:shell|terminal) commands)",
    re.IGNORECASE | re.DOTALL,
)
SUBAGENT_PHRASE_RE = re.compile(
    r"\b(?:use|run|dispatch|spawn|invoke)\s+(?:an?\s+|the\s+)?(?:impl(?:ement(?:ation)?)?|explore|research|sub|background|coding)\s*[-_]?(?:agent|subagent)\b",
    re.IGNORECASE,
)

HALLUCINATED_HISTORY_MARKERS = (
    "[Executed tool ",
    "[Completed tool call ",
    "</assistant_turn>",
    "<assistant_turn>",
    "<tool_response",
    "</tool_response>",
    "<tool_output",
    "</tool_output>",
)
# Anything from the first of these markers on is tool-call protocol, not chat text.
PROTOCOL_MARKERS = ("<tool_call>",) + HALLUCINATED_HISTORY_MARKERS
MAX_MARKER_LEN = max(len(m) for m in PROTOCOL_MARKERS)
STREAM_GUARD_PREFIXES = (
    "<tool_call>",
    "[Executed tool ",
    "[Completed tool call ",
    "</assistant_turn>",
    "<assistant_turn>",
    "<tool_response",
    "<tool_output",
)
MIMIC_MARKERS = ("[Executed tool ", "[Completed tool call ")
UNPARSED_TOOL_CALL_NOTICE = "I couldn't parse that tool call, so it wasn't run. Please try again."
# Times the proxy re-asks Assist for a corrected tool call before showing the notice above.
MALFORMED_TOOL_RETRIES = max(0, int(os.environ.get("MALFORMED_TOOL_RETRIES", "1")))
# Empty 200 answers (no choice, or an Assist reply with no text and no tool call) are
# retried this many times; each retry resends the whole prompt.
EMPTY_RETRIES = max(0, int(os.environ.get("EMPTY_RETRIES", "2")))
CHOICE_RE = re.compile(rb'"choices"\s*:\s*\[\s*\{')
RATE_LIMITED_RE = re.compile(rb'rate.?limit|"code"\s*:\s*"?429|retry_after', re.IGNORECASE)
CREDIT_BUDGET_RE = re.compile(
    rb"(?:"
    rb"credit[_\s-]*(?:budget|limit|quota|balance|exhausted|exceeded|depleted)"
    rb"|(?:insufficient|no|out\s+of|exceeded|exhausted)[_\s-]*credits?"
    rb"|daily[_\s-]*(?:credit|budget|limit|quota|allowance|cap)"
    rb"|budget[_\s-]*(?:exceeded|exhausted|depleted|limit|reached)"
    rb"|insufficient[_\s-]*quota"
    rb"|quota[_\s-]*(?:exceeded|exhausted|depleted|reached)"
    rb"|token[_\s-]*budget[_\s-]*(?:exceeded|exhausted|reached)"
    rb")",
    re.IGNORECASE,
)
TPM_LIMIT_RE = re.compile(
    rb"tokens?[_\s-]*per[_\s-]*minute|(?<![a-z0-9])tpm(?![a-z0-9])",
    re.IGNORECASE,
)
RPM_LIMIT_RE = re.compile(
    rb"requests[_\s-]*per[_\s-]*minute|rpm[_\s-]*(?:limit|exceeded)",
    re.IGNORECASE,
)
BUDGET_RETRY_AFTER_THRESHOLD = 120.0
SSE_END_RE = re.compile(rb'data:\s*\[DONE\]|"finish_reason"\s*:\s*"')
PEEK_MAX = 1 << 20  # never hold back more than this while looking for the first choice
CLIENT_POLL_INTERVAL = 0.25  # how often a waiting request checks whether VS Code hung up
USAGE_DRAIN_SECONDS = float(os.environ.get("USAGE_DRAIN_SECONDS", "3"))
IMAGE_TOKEN_ALLOWANCE = 1500  # flat token estimate per inline base64 image
DATA_IMAGE_RE = re.compile(rb'data:image/[\w.+-]+;base64,[A-Za-z0-9+/=\\]+')

USAGE_HEADER = "time,model,status,prompt_tokens,completion_tokens,est_tokens,retries,waited_s,total_s\n"
TIMING_HEADER = (
    "time,request_id,model,assist_lane,status,prompt_tokens,completion_tokens,est_tokens,retries,waited_s,total_s,"
    "transform_ms,pacing_ms,upstream_headers_ms,first_upstream_data_ms,first_output_ms,"
    "tool_tag_ms,tool_complete_ms,stream_ms\n"
)
UPSTREAM_ERRORS = (OSError, http.client.HTTPException, ssl.SSLError)

ASSIST_MODELS = {
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
    "gemini-4-argon",
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.5-flash",
    "gemini-2.5-flash",
    "gemini-enterprise",
}

FREE_MODEL_FALLBACK_ORDER = [
    "gemini-4-neon",
]

# VS Code needs a distinct ID for each model in a group; these are sent on as the real model.
MODEL_ALIASES = {
    "gemini-4-neon-withtools-large": "gemini-4-neon-withtools",
}

MISSING_KEY_HELP = (
    "No API key is saved in VS Code for this model. Press Ctrl+Shift+P, run \"Chat: Manage Language Models\", "
    "click the gear on the model's group, choose \"Update API Key\", and paste your key."
)

CORE_TOOL_KEYWORDS = (
    "read_file", "grep_search", "file_search", "list_dir", "find_by_name",
    "replace_string", "multi_replace", "create_file", "edit_file", "insert_edit", "apply_patch",
    "write_file", "delete_file", "rename_file",
    "run_in_terminal", "get_terminal_output", "run_task", "create_and_run_task",
    "get_errors", "manage_todo_list",
    "runsubagent", "subagent", "semantic_search", "list_code_usages",
    "get_changed_files", "test_failure", "run_tests",
    "pylance", "clangd", "cmake", "cpp",
)

WRITE_TOOL_KEYWORDS = (
    "edit_file", "write_file", "create_file", "replace_string", "multi_replace",
    "insert_edit", "delete_file", "remove_file", "rename_file", "apply_patch",
    "notebook_edit", "create_new_workspace", "create_new_jupyter",
    "install_extension",
)

_cooldown_lock = threading.Lock()
_global_cooldown_until = 0.0
_model_cooldown_until = {}
_budget_lock = threading.Lock()
_budget_fallback_until = 0.0
_budget_probe_in_flight = False
_usage_lock = threading.Lock()
_timing_lock = threading.Lock()
_log_lock = threading.Lock()


class ClientGone(Exception):
    """VS Code closed the connection while we were waiting to send upstream."""


class UpstreamStreamBrokeEarly(Exception):
    """Upstream SSE stream broke before any chunks were flushed to VS Code; safe to retry."""


class UpstreamReadError(Exception):
    """Reading the upstream response failed (as opposed to writing to VS Code)."""

    def __init__(self, error: Exception):
        super().__init__(repr(error))
        self.error = error


class EmptyUpstreamAnswer(Exception):
    """Upstream finished a 200 without anything to show; safe to retry."""

    def __init__(self, raw: bytes):
        super().__init__(raw[:300].decode("utf-8", errors="replace"))
        self.raw = raw


class PollingReader(io.RawIOBase):
    """Reads an upstream socket in short waits, so cancel_upstream() can end a blocked read.
    Shutting a socket down wakes a reader in another thread on Linux, but not on Windows."""

    def __init__(self, raw, sock, conn):
        self.raw, self.sock, self.conn = raw, sock, conn

    def readable(self):
        return True

    def readinto(self, buf):
        timeout = self.conn.timeout
        end = None if timeout is None else time.monotonic() + timeout
        pending = getattr(self.sock, "pending", lambda: 0)  # decrypted bytes select() can't see
        while not pending() and not select.select([self.sock], [], [], CLIENT_POLL_INTERVAL)[0]:
            if self.conn.cancelled:
                break
            if end is not None and time.monotonic() > end:
                raise socket.timeout("timed out")
        if self.conn.cancelled:
            raise ConnectionAbortedError("request cancelled")
        return self.raw.readinto(buf)

    def close(self):
        if not self.closed:
            self.raw.close()
        super().close()


class UpstreamResponse(http.client.HTTPResponse):
    def __init__(self, sock, *args, conn, **kwargs):
        super().__init__(sock, *args, **kwargs)
        self.fp = io.BufferedReader(PollingReader(self.fp.detach(), sock, conn))


def cancel_upstream(conn):
    """End any read in progress on `conn`, from another thread. The connection can't be reused."""
    conn.cancelled = True
    sock = getattr(conn, "sock", None)
    if sock is not None:
        try:
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        except OSError:
            pass


class ClientWatch:
    """Polls VS Code's socket while a request waits on upstream; if VS Code hangs up,
    cancels the upstream read so it returns at once."""

    def __init__(self, handler, conn):
        self.handler = handler
        self.conn = conn
        self.fired = False
        self._stop = threading.Event()
        self._lock = threading.Lock()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while not self._stop.wait(CLIENT_POLL_INTERVAL):
            if not self.handler.client_gone():
                continue
            with self._lock:
                if self._stop.is_set():
                    return
                self.fired = True
                cancel_upstream(self.conn)
            return

    def stop(self):
        # Under the lock, so the socket is never shut down after it went back to the pool.
        with self._lock:
            self._stop.set()


def estimate_tokens(body: bytes) -> int:
    """~4 bytes per token, but count each inline base64 image as a flat allowance."""
    if not body:
        return 0
    images = DATA_IMAGE_RE.findall(body) if b"base64," in body else []
    image_bytes = sum(len(m) for m in images)
    return (len(body) - image_bytes) // 4 + IMAGE_TOKEN_ALLOWANCE * len(images)


class MalformedToolCall(Exception):
    """Assist wrote a `<tool_call>` that can't be parsed; re-ask it with the parse error."""

    def __init__(self, error: str, block: str):
        super().__init__(error)
        self.error = error
        self.block = block


class UpstreamPool:
    """Thread-safe HTTP/1.1 Keep-Alive connection pool to UPSTREAM."""

    def __init__(self, upstream_url: str, timeout: float = 300.0):
        parsed = urllib.parse.urlsplit(upstream_url)
        self.scheme = parsed.scheme or "https"
        self.host = parsed.hostname or "localhost"
        self.port = parsed.port or (443 if self.scheme == "https" else 80)
        self.base_path = parsed.path.rstrip("/")
        self.timeout = timeout
        self.lock = threading.Lock()
        self.pool = []
        self.ssl_ctx = ssl.create_default_context() if self.scheme == "https" else None
        if self.ssl_ctx and not TLS_STRICT:
            self.ssl_ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT

    def outbound_proxy(self):
        """(host, port, headers) of the HTTP proxy to tunnel through, or None. Uses HTTPS_PROXY
        and NO_PROXY, or on Windows the system proxy when neither is set."""
        if self.scheme != "https" or urllib.request.proxy_bypass(f"{self.host}:{self.port}"):
            return None
        url = urllib.request.getproxies().get("https")
        if not url:
            return None
        parsed = urllib.parse.urlsplit(url if "://" in url else "http://" + url)
        # Older Pythons report Windows' system proxy as https://, though it speaks plain HTTP.
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            log(f"ignoring unsupported {parsed.scheme} proxy; only HTTP proxies work")
            return None
        headers = {}
        if parsed.username is not None:
            user, password = (urllib.parse.unquote(v or "") for v in (parsed.username, parsed.password))
            credentials = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
            headers["Proxy-Authorization"] = f"Basic {credentials}"
        return parsed.hostname, parsed.port or 80, headers

    def _make_conn(self) -> http.client.HTTPConnection:
        if self.scheme == "https":
            via = self.outbound_proxy()
            host, port = via[:2] if via else (self.host, self.port)
            conn = http.client.HTTPSConnection(host, port, timeout=self.timeout, context=self.ssl_ctx)
            if via:
                conn.set_tunnel(self.host, self.port, headers=via[2])
        else:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        conn.cancelled = False
        conn.response_class = functools.partial(UpstreamResponse, conn=conn)
        return conn

    def get_conn(self) -> http.client.HTTPConnection:
        with self.lock:
            while self.pool:
                conn = self.pool.pop()
                sock = getattr(conn, "sock", None)
                if sock is None:
                    continue
                try:
                    readable, _, _ = select.select([sock], [], [], 0)
                    if readable:
                        conn.close()
                        continue
                    return conn
                except OSError:
                    try:
                        conn.close()
                    except Exception:
                        pass
        return self._make_conn()

    def put_conn(self, conn: http.client.HTTPConnection):
        if conn is None or getattr(conn, "sock", None) is None:
            return
        with self.lock:
            if len(self.pool) < 12:
                self.pool.append(conn)
                return
        try:
            conn.close()
        except Exception:
            pass


POOL = UpstreamPool(UPSTREAM, timeout=UPSTREAM_TIMEOUT) if UPSTREAM else None


class RateBudget:
    """Sliding 60s window for both TPM (tokens/min) and RPM (requests/min)."""

    def __init__(self, token_limit: int, rpm_limit: int):
        self.token_limit = token_limit
        self.rpm_limit = rpm_limit
        self.lock = threading.Lock()
        self.entries = []

    def reserve(self, tokens: int, check_tokens: bool = True, check_rpm: bool = True):
        with self.lock:
            now = time.monotonic()
            self.entries = [e for e in self.entries if e[0] > now - WINDOW]
            wait_tok = 0.0
            wait_rpm = 0.0

            if check_rpm and self.rpm_limit > 0 and len(self.entries) >= self.rpm_limit:
                oldest_idx = len(self.entries) - self.rpm_limit
                wait_rpm = max(0.0, self.entries[oldest_idx][0] + WINDOW - now)

            if check_tokens and self.token_limit > 0:
                eff_tokens = min(tokens, self.token_limit)
                used = sum(n for _, n in self.entries)
                need = used + eff_tokens - self.token_limit
                if need > 0:
                    for sent_at, n in self.entries:
                        need -= n
                        if need <= 0:
                            wait_tok = max(0.0, sent_at + WINDOW - now)
                            break

            wait = max(wait_tok, wait_rpm)
            if wait <= 0.0:
                entry = [now, tokens if check_tokens else 0]
                self.entries.append(entry)
                return entry, 0.0
            return None, wait

    def correct(self, entry, tokens: int):
        """Replace a request's estimate with actual usage once the response ends."""
        with self.lock:
            entry[1] = tokens


BUDGET = RateBudget(TOKEN_BUDGET, RPM_BUDGET) if (TOKEN_BUDGET > 0 or RPM_BUDGET > 0) else None
if TOKEN_BUDGET > 0:
    COMPLETION_RESERVE = min(COMPLETION_RESERVE, TOKEN_BUDGET // 4)


def certificate_help(error: ssl.SSLCertVerificationError) -> str:
    """Explain a certificate failure. Retrying can't fix one, so this goes straight to chat."""
    reason = error.verify_message or str(error)
    if re.search(r"basic constraints|key identifier|key usage", reason, re.IGNORECASE):
        fix = "Your organization's CA fails Python's strict checks. Set TLS_STRICT=0"
    else:
        fix = "Set SSL_CERT_FILE to a PEM file with your organization's root CAs"
    return f"can't verify the upstream certificate ({reason}). {fix} and restart the proxy; see Troubleshooting in the README."


def _rotate_log_if_big(path: str):
    try:
        if path and os.path.getsize(path) > LOG_MAX_BYTES:
            os.replace(path, path + ".1")
    except OSError:
        pass  # no log yet, or it can't be rotated


def log(msg: str):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, file=sys.stderr, flush=True)
    if LOG_FILE:
        try:
            with _log_lock:
                _rotate_log_if_big(LOG_FILE)
                with open(LOG_FILE, "a", encoding="utf-8", errors="backslashreplace") as f:
                    f.write(line + "\n")
        except (OSError, ValueError):
            pass


def set_cooldown(seconds: float, model: str = None, is_global: bool = True):
    global _global_cooldown_until
    until = time.monotonic() + seconds
    with _cooldown_lock:
        if model:
            _model_cooldown_until[model] = max(_model_cooldown_until.get(model, 0.0), until)
        if is_global:
            _global_cooldown_until = max(_global_cooldown_until, until)


def cooldown_remaining(model: str = None) -> float:
    now = time.monotonic()
    with _cooldown_lock:
        rem = max(0.0, _global_cooldown_until - now)
        if model and model in _model_cooldown_until:
            rem = max(rem, _model_cooldown_until[model] - now)
        return rem


def pick_healthy_assist_model(preferred: str) -> str:
    now = time.monotonic()
    with _cooldown_lock:
        if _model_cooldown_until.get(preferred, 0.0) <= now:
            return preferred
        best_model = preferred
        best_until = _model_cooldown_until.get(preferred, 0.0)
        for cand in FREE_MODEL_FALLBACK_ORDER:
            c_until = _model_cooldown_until.get(cand, 0.0)
            if c_until <= now:
                return cand
            if c_until < best_until:
                best_until = c_until
                best_model = cand
        return best_model


def wait_seconds(headers, body, attempt: int) -> float:
    return min(max(_hint_seconds(headers, body, attempt), MIN_WAIT), MAX_WAIT)


def is_shared_tpm_limit(body: bytes) -> bool:
    """Identify provider 429s caused by the shared tokens-per-minute ceiling."""
    return bool(TPM_LIMIT_RE.search(body or b""))


def is_rpm_limit(body: bytes) -> bool:
    """Identify provider 429s caused by the per-minute request ceiling."""
    return bool(RPM_LIMIT_RE.search(body or b""))


def _raw_retry_after_seconds(headers, body):
    """Return raw server retry-after hint in seconds (uncapped), or None if absent/invalid."""
    hdr = headers.get("Retry-After") if headers else None
    if hdr:
        try:
            return float(hdr)
        except ValueError:
            try:
                retry_at = email.utils.parsedate_to_datetime(hdr)
                seconds = retry_at.timestamp() - time.time()
                if seconds > 0:
                    return seconds
            except (TypeError, ValueError, OverflowError, OSError):
                pass
    m = RETRY_RE.search(body or b"")
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            pass  # e.g. "retry_after": . -- use the exponential fallback
    return None


def _hint_seconds(headers, body, attempt: int) -> float:
    raw = _raw_retry_after_seconds(headers, body)
    if raw is not None:
        return min(raw + 0.5, MAX_WAIT)
    return min(2 ** attempt, MAX_WAIT)


def is_credit_budget_error(status: int, headers, body: bytes) -> bool:
    """Identify upstream errors indicating the daily credit budget is exhausted."""
    if status == 402:
        return True
    if status not in (200, 403, 429):
        return False
    raw = body or b""
    if is_shared_tpm_limit(raw) or is_rpm_limit(raw):
        return False
    if CREDIT_BUDGET_RE.search(raw):
        return True
    if status == 429:
        retry_after = _raw_retry_after_seconds(headers, raw)
        if retry_after is not None and retry_after >= BUDGET_RETRY_AFTER_THRESHOLD:
            return True
    return False


def budget_fallback_seconds(headers, body) -> float:
    """How long to stay on Assist before re-probing native -withtools."""
    hint = _raw_retry_after_seconds(headers, body)
    if hint is not None and hint > 0:
        if BUDGET_REPROBE_SECONDS > 0:
            floor = min(60.0, BUDGET_REPROBE_SECONDS)
            return min(max(hint, floor), BUDGET_REPROBE_SECONDS)
        return min(max(hint, 60.0), 86400.0)
    return BUDGET_REPROBE_SECONDS if BUDGET_REPROBE_SECONDS > 0 else 900.0


def budget_fallback_remaining() -> float:
    now = time.monotonic()
    with _budget_lock:
        return max(0.0, _budget_fallback_until - now)


def acquire_budget_route():
    """Decide whether a -withtools request should route to Assist right now.

    Returns (use_assist, is_probe):
    - (False, False): normal native route (no active budget fallback).
    - (True, False): budget fallback is active or another probe is already in flight.
    - (False, True): fallback window expired; this single request probes -withtools.
    """
    global _budget_probe_in_flight
    now = time.monotonic()
    with _budget_lock:
        if _budget_fallback_until <= 0.0:
            return False, False
        if now < _budget_fallback_until:
            return True, False
        if _budget_probe_in_flight:
            return True, False
        _budget_probe_in_flight = True
        return False, True


def activate_budget_fallback(seconds: float, orig_model: str = "", reason: str = ""):
    global _budget_fallback_until, _budget_probe_in_flight
    until = time.monotonic() + max(0.0, seconds)
    with _budget_lock:
        _budget_fallback_until = max(_budget_fallback_until, until)
        _budget_probe_in_flight = False
    detail = f" ({reason})" if reason else ""
    log(
        f"daily credit budget exhausted on {orig_model or 'native model'}{detail}; "
        f"falling back to Assist for {seconds:.0f}s ({seconds / 60:.1f}m) before re-probing"
    )


def clear_budget_fallback(model: str = ""):
    global _budget_fallback_until, _budget_probe_in_flight
    with _budget_lock:
        was_active = _budget_fallback_until > 0.0 or _budget_probe_in_flight
        _budget_fallback_until = 0.0
        _budget_probe_in_flight = False
    if was_active:
        log(f"budget probe succeeded on {model or 'native model'}; resuming native -withtools route")


def release_budget_probe():
    global _budget_probe_in_flight
    with _budget_lock:
        _budget_probe_in_flight = False


def parse_usage(data: bytes):
    prompt = PROMPT_RE.findall(data)
    if not prompt:
        return None
    completion = COMPLETION_RE.findall(data)
    return int(prompt[-1]), int(completion[-1]) if completion else 0


def record_usage(row):
    if not USAGE_LOG:
        return
    try:
        with _usage_lock:
            _rotate_log_if_big(USAGE_LOG)
            new = not os.path.exists(USAGE_LOG)
            with open(USAGE_LOG, "a", encoding="utf-8", errors="backslashreplace") as f:
                if new:
                    f.write(USAGE_HEADER)
                f.write(",".join(str(v) for v in row) + "\n")
    except OSError as e:
        log(f"can't write usage log ({e})")


def record_timing(row):
    if not TIMING_LOG:
        return
    try:
        with _timing_lock:
            _rotate_log_if_big(TIMING_LOG)
            new = not os.path.exists(TIMING_LOG)
            with open(TIMING_LOG, "a", encoding="utf-8", errors="backslashreplace") as f:
                if new:
                    f.write(TIMING_HEADER)
                f.write(",".join(str(v) for v in row) + "\n")
    except OSError as e:
        log(f"can't write timing log ({e})")


# ---------------------------------------------------------------------------
# Assist lane: prompt flattening and streaming tool-call emulation
# ---------------------------------------------------------------------------

def resolve_model_alias(body: bytes) -> bytes:
    """Replace a picker-only model ID with the one the upstream knows."""
    if not any(alias.encode("ascii") in body for alias in MODEL_ALIASES):
        return body
    try:
        payload = json.loads(body)
        payload["model"] = MODEL_ALIASES[payload["model"]]
    except (ValueError, KeyError, TypeError):
        return body  # an alias in the chat text, not the model
    return json.dumps(payload, ensure_ascii=False).encode("utf-8", errors="surrogatepass")


def is_assist_model(model_name: str) -> bool:
    if not EMULATE_ASSIST_TOOLS or not model_name:
        return False
    m = model_name.strip().lower()
    return m in ASSIST_MODELS or m.endswith("-assist")


def is_native_tools_model(model_name: str) -> bool:
    if not model_name:
        return False
    return "-withtools" in model_name.strip().lower()


def assist_model_for(model_name: str) -> str:
    """Return the Assist counterpart for a native -withtools model."""
    base = model_name.strip().replace("-lite-withtools", "").replace("-withtools", "")
    if base.lower() in ASSIST_MODELS:
        return base
    return FREE_MODEL_FALLBACK_ORDER[0]


def is_allowed_tool(fn_schema: dict) -> bool:
    name = (fn_schema.get("name") or "").lower()
    if READ_ONLY_TOOLS_ONLY and any(kw in name for kw in WRITE_TOOL_KEYWORDS):
        return False
    if CORE_TOOLS_ONLY:
        return any(kw in name for kw in CORE_TOOL_KEYWORDS)
    return True


def _first_line(text, limit: int) -> str:
    lines = str(text or "").strip().splitlines()
    return lines[0][:limit] if lines else ""


def _slim_prop(v: dict, depth: int = 0) -> dict:
    if not isinstance(v, dict):
        return v
    sv = {}
    if "type" in v:
        sv["type"] = v["type"]
    elif "anyOf" in v or "oneOf" in v:
        sv["type"] = "string"
    else:
        sv["type"] = "string"

    if "enum" in v:
        sv["enum"] = v["enum"]
    desc = _first_line(v.get("description"), 110)
    if desc:
        sv["description"] = desc

    if depth < 2 and isinstance(v.get("properties"), dict):
        sv["properties"] = {
            pk: _slim_prop(pv, depth + 1) for pk, pv in v["properties"].items()
        }
        if v.get("required"):
            sv["required"] = v["required"]

    if "items" in v and isinstance(v["items"], dict):
        if depth < 2:
            sv["items"] = _slim_prop(v["items"], depth + 1)
        else:
            sv["items"] = {"type": v["items"].get("type", "string")}
    return sv


def slim_schema(fn: dict) -> dict:
    if not COMPACT_SCHEMAS or not isinstance(fn, dict):
        return fn
    desc = _first_line(fn.get("description"), 160)
    params = fn.get("parameters") or {}
    props = params.get("properties") or {}
    slim_props = {k: _slim_prop(v, 0) for k, v in props.items()}
    return {
        "name": fn.get("name"),
        "description": desc,
        "parameters": {
            "type": "object",
            "properties": slim_props,
            "required": params.get("required", []),
        },
    }


def compact_text_middle(text: str, max_chars: int, label: str = "tool output") -> str:
    if len(text) <= max_chars or max_chars <= 0:
        return text
    head_len = int(max_chars * 0.55)
    tail_len = max_chars - head_len
    omitted = len(text) - max_chars
    return (
        text[:head_len]
        + f"\n... [trimmed {omitted} chars from {label} after exceeding {COMPACT_THRESHOLD_TOKENS}-token threshold] ...\n"
        + text[-tail_len:]
    )


def _extract_balanced_json(text: str) -> str:
    start = text.find("{")
    if start == -1:
        return text.strip()
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if esc:
            esc = False
            continue
        if ch == "\\":
            esc = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if not in_str:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start : i + 1]
    return text[start:]


# In JSON, the unescaped path "C:\new\test.py" is valid but means C:, newline, "ew", tab, "est.py".
PATH_ARG_RE = re.compile(
    r'''"\w*(?:path|file|dir|folder|cwd)\w*"\s*:\s*(?:"[^"\r\n]*"|\[[^\]]*\])''', re.IGNORECASE)
UNESCAPED_DRIVE_PATH_RE = re.compile(r'"([A-Za-z]:\\(?!\\)[^"\r\n]*)"')
UNESCAPED_UNC_PATH_RE = re.compile(r'"(\\\\[^\\"\r\n]+\\(?!\\)[^"\r\n]*)"')
COMMAND_ARG_RE = re.compile(r'"command"\s*:\s*"((?:[^"\\]|\\.)*)"', re.DOTALL)
COMMAND_DRIVE_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:\\(?![\\\"])")


def escape_windows_paths(raw: str) -> str:
    """Double the backslashes in path arguments that were written without JSON escaping."""
    def _fix(m):
        text = UNESCAPED_DRIVE_PATH_RE.sub(
            lambda p: '"' + re.sub(r"(?<!\\)\\(?!\\)", r"\\\\", p.group(1)) + '"', m.group(0))
        return UNESCAPED_UNC_PATH_RE.sub(lambda p: '"' + p.group(1).replace("\\", "\\\\") + '"', text)
    return PATH_ARG_RE.sub(_fix, raw)


def check_command_paths(raw: str):
    """Refuse a terminal command holding an unescaped Windows path, so the model is asked again.
    It can't be repaired: in "cd C:\repo\nnpm test" the \n may be a line break or a folder."""
    for m in COMMAND_ARG_RE.finditer(raw):
        if COMMAND_DRIVE_RE.search(m.group(1)):
            raise ValueError('the Windows path in "command" needs each backslash escaped as \\\\')


def repair_json_string(raw: str):
    raw = escape_windows_paths(raw)
    if ON_WINDOWS:
        check_command_paths(raw)
    candidate = _extract_balanced_json(raw.strip())
    try:
        return json.loads(candidate)
    except Exception:
        pass

    valid_escapes = {'"', "\\", "/", "b", "f", "n", "r", "t", "u"}
    out = []
    in_str = False
    i = 0
    n = len(candidate)
    while i < n:
        ch = candidate[i]
        if in_str:
            if ch == "\\":
                if i + 1 < n:
                    nxt = candidate[i + 1]
                    if nxt in valid_escapes:
                        out.append(ch)
                        out.append(nxt)
                        i += 2
                        continue
                    elif nxt == "\n":
                        out.append("\\n")
                        i += 2
                        continue
                    else:
                        out.append("\\\\")
                        i += 1
                        continue
                else:
                    out.append("\\\\")
                    i += 1
                    continue
            elif ch == '"':
                out.append(ch)
                in_str = False
            elif ch == "\n":
                out.append("\\n")
            elif ch == "\r":
                out.append("\\r")
            elif ch == "\t":
                out.append("\\t")
            else:
                out.append(ch)
        else:
            if ch == '"':
                out.append(ch)
                in_str = True
            else:
                out.append(ch)
        i += 1

    s = "".join(out)
    try:
        return json.loads(s)
    except Exception:
        pass

    s2 = re.sub(r'(["\d]|true|false|null)\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*:', r'\1, "\2":', s)
    s2 = re.sub(r'(["\d]|true|false|null)\s+"([a-zA-Z_][a-zA-Z0-9_]*)"\s*:', r'\1, "\2":', s2)
    s2 = re.sub(r",\s*([}\]])", r"\1", s2)
    obj = json.loads(s2)
    if isinstance(obj.get("arguments"), dict) and obj["arguments"].get("content") == "":
        obj["arguments"].pop("content", None)
    return obj


# Loose name matches never resolve to these: running the wrong one edits files or runs commands.
RISKY_TOOL_KEYWORDS = WRITE_TOOL_KEYWORDS + ("run_in_terminal", "run_task", "create_and_run_task")


def _norm_tool_name(name: str) -> str:
    return re.sub(r"[_\-\s]+", "", name.lower())


def is_risky_tool(name: str) -> bool:
    norm = _norm_tool_name(name)
    return any(_norm_tool_name(kw) in norm for kw in RISKY_TOOL_KEYWORDS)


def resolve_tool_name(name: str, allowed_tools) -> str:
    """
    Map a tool name the model wrote to an allowed tool. Exact and case/separator-insensitive
    matches always resolve. Looser matches (an added or dropped vendor prefix such as
    `read_file` <-> `copilot_read_file`, then substring, then shared words) resolve only when
    exactly one tool fits and it is not a write or terminal tool; otherwise the name is
    returned unchanged, and the caller treats it as an unknown tool.
    """
    if not name or not allowed_tools or name in allowed_tools:
        return name
    low = name.lower().strip()
    norm_low = _norm_tool_name(low)
    for cand in allowed_tools:
        if cand.lower() == low or _norm_tool_name(cand) == norm_low:
            return cand

    def _tokens(s):
        return [t for t in re.split(r"[_\-\s]+", s.lower()) if t]

    def _loose(cand, how):
        if is_risky_tool(cand):
            log(f"assist-lane: not mapping tool name '{name}' to write/terminal tool '{cand}'")
            return name
        log(f"assist-lane: {how}-mapped tool name '{name}' -> '{cand}'")
        return cand

    name_tokens = _tokens(low)
    prefixed = []
    for cand in allowed_tools:
        cand_tokens = _tokens(cand)
        shorter, longer = sorted((name_tokens, cand_tokens), key=len)
        if len(shorter) >= 2 and len(longer) > len(shorter) and longer[-len(shorter):] == shorter:
            prefixed.append(cand)
    if len(prefixed) == 1:
        return _loose(prefixed[0], "prefix")
    matches = [cand for cand in allowed_tools if norm_low in _norm_tool_name(cand) or _norm_tool_name(cand) in norm_low]
    if len(matches) == 1:
        return _loose(matches[0], "fuzzy")
    if matches:
        log(f"assist-lane: tool name '{name}' is ambiguous ({sorted(matches)}); not mapping it")
        return name
    scores = {cand: len(set(name_tokens) & set(_tokens(cand))) for cand in allowed_tools}
    best = max(scores.values())
    best_cands = [cand for cand, score in scores.items() if score == best]
    if best >= 2 and len(best_cands) == 1:
        return _loose(best_cands[0], "token")
    return name


def strip_thought_blocks(text: str) -> str:
    """Remove thought-tagged content, including an unfinished block at stream end."""
    if not text:
        return ""
    pieces = []
    depth = 0
    cursor = 0
    for match in THOUGHT_TAG_RE.finditer(text):
        is_closing = match.group().startswith("</")
        if is_closing:
            if depth:
                depth -= 1
            else:
                pieces.append(text[cursor:match.start()])
        elif depth == 0:
            pieces.append(text[cursor:match.start()])
            depth += 1
        else:
            depth += 1
        cursor = match.end()
    if depth == 0:
        pieces.append(text[cursor:])
    return "".join(pieces)


class ThoughtFilter:
    """Incremental `strip_thought_blocks` for streams: each piece is scanned once."""

    def __init__(self):
        self.raw = ""
        self.visible = ""
        self.pos = 0
        self.depth = 0

    def feed(self, piece: str) -> str:
        self.raw += piece
        end = len(self.raw)
        # Hold back a trailing fragment that may be the start of a thought tag.
        lt = self.raw.rfind("<", self.pos)
        if lt != -1 and ">" not in self.raw[lt:]:
            frag = self.raw[lt:].lower()
            if frag.startswith(("<thought", "</thought")) or "<thought".startswith(frag) or "</thought".startswith(frag):
                end = lt
        self._scan(end)
        return self.visible

    def finish(self) -> str:
        self._scan(len(self.raw))
        return self.visible

    def _scan(self, end: int):
        pieces = []
        cursor = self.pos
        for match in THOUGHT_TAG_RE.finditer(self.raw, self.pos, end):
            if match.group().startswith("</"):
                if self.depth:
                    self.depth -= 1
                else:
                    pieces.append(self.raw[cursor:match.start()])
            elif self.depth == 0:
                pieces.append(self.raw[cursor:match.start()])
                self.depth += 1
            else:
                self.depth += 1
            cursor = match.end()
        if self.depth == 0:
            pieces.append(self.raw[cursor:end])
        self.visible += "".join(pieces)
        self.pos = end


def find_protocol_start(text: str, start: int = 0) -> int:
    """Index of the first tool-call or transcript marker at or after `start`, or -1."""
    earliest = -1
    for marker in PROTOCOL_MARKERS:
        idx = text.find(marker, start)
        if idx != -1 and (earliest == -1 or idx < earliest):
            earliest = idx
    return earliest


def protocol_output_complete(tail: str) -> bool:
    """
    `tail` starts at the first protocol marker. Return True once nothing useful can follow:
    tool-call blocks are closed and the model moved on to anything other than another
    `<tool_call>`, or it began inventing transcript text.
    """
    if tail.startswith(MIMIC_MARKERS):
        return "}]" in tail or "\n" in tail
    if not tail.startswith("<tool_call>"):
        return True
    last_close = tail.rfind("</tool_call>")
    if last_close == -1 or tail.count("<tool_call>") > tail.count("</tool_call>"):
        return False
    after = tail[last_close + len("</tool_call>"):].lstrip()
    if not after:
        return False
    return not (after.startswith("<tool_call>") or "<tool_call>".startswith(after))


def sanitize_assistant_history_text(text: str) -> str:
    """
    Strip any hallucinated transcript tags (`[Executed tool ...`, `[Completed tool call ...`,
    `</assistant_turn>`, `<tool_response`) or false claims of
    lacking tool access from prior assistant turns in history so a polluted thread never self-reinforces.
    """
    if not text:
        return ""
    text = strip_thought_blocks(text)
    stop = find_protocol_start(text)
    if stop != -1:
        text = text[:stop]
    if REFUSAL_HISTORY_RE.search(text):
        log("assist-lane: removed a false no-tool-access reply from the conversation history")
        return ""
    return text.strip()


def filter_and_format_tools(tools, tool_choice=None):
    """
    Describe the available tools as prompt text, in the `<tool_calling_protocol>` format that
    models without native tool calling follow reliably. Returns (text, tool names).
    """
    compact_tools = []
    kept_names = []
    for t in tools:
        fn = t["function"] if (isinstance(t, dict) and t.get("type") == "function" and "function" in t) else t
        if not isinstance(fn, dict):
            continue
        if not is_allowed_tool(fn):
            continue
        compact_tools.append(slim_schema(fn))
        if fn.get("name"):
            kept_names.append(fn["name"])

    if not compact_tools and tools:
        for t in tools:
            fn = t["function"] if (isinstance(t, dict) and t.get("type") == "function" and "function" in t) else t
            if isinstance(fn, dict):
                compact_tools.append(slim_schema(fn))
                if fn.get("name"):
                    kept_names.append(fn["name"])

    if not compact_tools:
        return "", []

    lines = [
        "<tool_calling_protocol>",
        "IMPORTANT OVERRIDE: You are operating inside VS Code as a full-featured autonomous coding agent.",
        "Do NOT introduce yourself as Gemini Enterprise and do NOT output generic greeting tables.",
        "You have direct access to the user's workspace, files, editor tools, terminal, and subagents via the tools listed below.",
        "Do not claim you lack local file or terminal access when the corresponding tool is listed; use it when the user's request calls for it.",
        "Whenever you need to search files, read code, edit/create files, run terminal/CLI commands, or dispatch a subagent, you MUST output a `<tool_call>` XML block in this EXACT format:",
        "",
        "<tool_call>",
        '{"name": "TOOL_NAME", "arguments": {"param1": "value1"}}',
        "</tool_call>",
        "",
        "STRICT RULES FOR TOOL CALLS:",
        "1. `name` MUST be one of the exact tool names in this list: " + ", ".join(kept_names),
        "2. `arguments` MUST be a valid, properly escaped JSON object matching that tool's parameters schema (escape all newlines inside code strings as `\\n`, quotes as `\\\"`, and backslashes as `\\\\`, including in Windows paths).",
        "3. Do NOT wrap `<tool_call>` in markdown code blocks (no ```xml or ```json).",
        "4. BATCH independent calls: when you need several reads, searches, or other calls that do not depend on each other's results, output all of their `<tool_call>` blocks back to back in ONE response. Never batch a call that needs an earlier call's result.",
        "5. Output NOTHING after the last `</tool_call>`. Stop generating immediately so VS Code can execute the tools.",
        "6. NEVER repeat a `<tool_call>` with the exact same arguments that is already listed in `<already_executed_tool_calls>`.",
        "7. When editing files (e.g., `replace_string_in_file`), always read the target lines first if you haven't already, and keep each replacement focused on a small, exact block of lines.",
    ]
    if tool_choice == "required" or (isinstance(tool_choice, dict) and tool_choice.get("type") == "function"):
        lines.append("8. MANDATORY: You MUST output a `<tool_call>` in this response.")
        if isinstance(tool_choice, dict):
            fn_name = tool_choice.get("function", {}).get("name")
            if fn_name:
                lines.append(f"   Specifically, you MUST call `{fn_name}`.")

    lines.append("\nAvailable Tools Schema (JSON):")
    lines.append(json.dumps(compact_tools, ensure_ascii=False, separators=(",", ":")))
    lines.append("</tool_calling_protocol>")
    return "\n".join(lines), kept_names


def content_to_str(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(item.get("text", ""))
        return "\n".join(parts)
    return str(content)


def transform_assist_request(body_bytes: bytes, force_assist: bool = False):
    """
    Flatten the multi-turn conversation, system instructions, tool results,
    and tool schemas into a SINGLE `role: "user"` message.
    Crucially, past assistant tool calls in `<conversation_history>` are formatted
    using the EXACT `<tool_call>{"name": ..., "arguments": ...}</tool_call>` syntax
    so few-shot in-context learning always reinforces `<tool_call>` instead of
    invented `[Executed tool ...]` or `[Completed tool call ...]` strings!
    """
    if not body_bytes:
        return body_bytes, False, set(), False
    try:
        payload = json.loads(body_bytes.decode("utf-8"))
    except Exception:
        return body_bytes, False, set(), False

    if not isinstance(payload, dict):
        return body_bytes, False, set(), False

    orig_model = payload.get("model", "")
    model = orig_model
    client_wants_stream = bool(payload.get("stream", False))

    if (FORCE_FREE_ASSIST or force_assist) and is_native_tools_model(model):
        base_free = pick_healthy_assist_model(assist_model_for(model))
        payload["model"] = base_free
        model = base_free
        reason = "FORCE_FREE_ASSIST=1" if FORCE_FREE_ASSIST and not force_assist else "daily credit budget fallback"
        log(f"auto-routed paid model '{orig_model}' -> free '{model}' ({reason})")
    elif is_assist_model(model):
        healthy = pick_healthy_assist_model(model)
        if healthy != model:
            log(f"pre-rotated assist model '{model}' -> '{healthy}' (cooldown active)")
            payload["model"] = healthy
            model = healthy

    if not is_assist_model(model):
        return body_bytes, False, set(), client_wants_stream

    tools = payload.pop("tools", None)
    tool_choice = payload.pop("tool_choice", None)
    payload.pop("parallel_tool_calls", None)
    functions = payload.pop("functions", None)
    payload.pop("function_call", None)
    if not tools and functions:
        tools = [{"type": "function", "function": f} for f in functions]

    total_in_tools = len(tools) if tools else 0
    tool_prompt, kept_names = "", []
    if tools and tool_choice != "none":
        tool_prompt, kept_names = filter_and_format_tools(tools, tool_choice)

    allowed_set = set(kept_names)
    had_tools = len(allowed_set) > 0

    raw_messages = payload.get("messages", [])
    system_parts = []
    history_entries = []
    executed_calls = []
    multimodal_items = []
    tc_id_to_meta = {}

    for msg in raw_messages:
        role = msg.get("role", "")
        content = msg.get("content")

        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") != "text":
                    multimodal_items.append(item)

        text = content_to_str(content).strip()

        if role in ("system", "developer"):
            if text:
                system_parts.append(text)
        elif role == "user":
            if text:
                if had_tools and SUBAGENT_PHRASE_RE.search(text):
                    edit_tools = [n for n in kept_names if any(k in n.lower() for k in ("replace", "edit", "create", "read", "subagent"))]
                    text += (
                        f"\n(Use your `<tool_call>` XML block with `{', '.join(edit_tools[:5])}` "
                        "to read/edit the file in the workspace directly now.)"
                    )
                history_entries.append([False, "<user_turn>\n", text, "\n</user_turn>"])
        elif role == "assistant":
            tc_list = msg.get("tool_calls", [])
            blocks = []
            clean_text = sanitize_assistant_history_text(text)
            if clean_text:
                blocks.append(clean_text)
            for tc in tc_list:
                fn = tc.get("function", {})
                name = fn.get("name", "")
                args_raw = fn.get("arguments", "{}")
                short_args = args_raw if len(str(args_raw)) <= 300 else str(args_raw)[:300] + "...}"
                if tc.get("id"):
                    tc_id_to_meta[tc["id"]] = (name, short_args)
                executed_calls.append(f"- {name}({short_args})")
                try:
                    args_obj = json.loads(args_raw) if isinstance(args_raw, str) else args_raw
                except Exception:
                    args_obj = args_raw
                tc_json = json.dumps({"name": name, "arguments": args_obj}, ensure_ascii=False)
                blocks.append(f"<tool_call>\n{tc_json}\n</tool_call>")
            if blocks:
                history_entries.append([False, "<assistant_turn>\n", "\n".join(blocks), "\n</assistant_turn>"])
        elif role in ("tool", "function"):
            tc_id = msg.get("tool_call_id") or msg.get("name") or "tool"
            if TOOL_OUTPUT_MAX_CHARS > 0 and len(text) > TOOL_OUTPUT_MAX_CHARS:
                text = compact_text_middle(text, TOOL_OUTPUT_MAX_CHARS, label=f"tool output ({tc_id})")
            t_name, _ = tc_id_to_meta.get(tc_id, ("", ""))
            attr_extra = f' tool="{t_name}"' if t_name else ""
            history_entries.append([True, f'<tool_output id="{tc_id}"{attr_extra}>\n', text, "\n</tool_output>"])

    max_chars_ceiling = COMPACT_THRESHOLD_TOKENS * 4 if COMPACT_THRESHOLD_TOKENS > 0 else 0
    if max_chars_ceiling > 0:
        base_chars = len(tool_prompt) + sum(len(s) for s in system_parts)
        hist_chars = sum(len(e[1]) + len(e[2]) + len(e[3]) for e in history_entries)
        total_chars = base_chars + hist_chars
        if total_chars > max_chars_ceiling:
            safe_end = max(0, len(history_entries) - 6)
            for i in range(safe_end):
                if total_chars <= max_chars_ceiling:
                    break
                is_tool_resp, t_open, t_body, t_close = history_entries[i]
                if is_tool_resp and len(t_body) > OLD_TOOL_COMPACT_CHARS:
                    old_len = len(t_body)
                    new_body = compact_text_middle(t_body, OLD_TOOL_COMPACT_CHARS, label="older tool output")
                    history_entries[i][2] = new_body
                    total_chars -= (old_len - len(new_body))
            if total_chars > max_chars_ceiling:
                for i in range(safe_end):
                    if total_chars <= max_chars_ceiling:
                        break
                    is_tool_resp, t_open, t_body, t_close = history_entries[i]
                    if not is_tool_resp and len(t_body) > OLD_TOOL_COMPACT_CHARS * 2:
                        old_len = len(t_body)
                        new_body = compact_text_middle(t_body, OLD_TOOL_COMPACT_CHARS * 2, label="older turn")
                        history_entries[i][2] = new_body
                        total_chars -= (old_len - len(new_body))
            log(f"assist-lane high-watermark compaction triggered (reduced to ~{total_chars // 4} est tokens)")

    history_parts = [e[1] + e[2] + e[3] for e in history_entries]

    sections = []
    if tool_prompt:
        sections.append(tool_prompt)
    else:
        sections.append(
            "<protocol_note>\n"
            "No tools are enabled in this turn. Do NOT output `<tool_call>` tags. Answer directly using the conversation history.\n"
            "</protocol_note>"
        )

    if system_parts:
        sections.append("<vscode_system_context>\n" + "\n\n".join(system_parts) + "\n</vscode_system_context>")

    current_request_idx = next(
        (i for i in range(len(history_entries) - 1, -1, -1) if history_entries[i][1] == "<user_turn>\n"),
        len(history_parts) - 1,
    )
    prior_parts = history_parts[:current_request_idx]
    tool_followup_parts = history_parts[current_request_idx + 1 :]
    if prior_parts:
        sections.append(
            "<conversation_history>\n"
            + "\n\n".join(prior_parts)
            + "\n</conversation_history>"
        )
    if history_parts:
        sections.append(
            "<current_request>\n"
            + history_parts[current_request_idx]
            + "\n</current_request>"
        )
    if tool_followup_parts:
        sections.append(
            "<tool_execution_history>\n"
            + "\n\n".join(tool_followup_parts)
            + "\n</tool_execution_history>\n"
            "The entries above are results from tools you already called. They are context for continuing the current user task, not a replacement request."
        )
    # Sections that change on every tool step go last, so the long prompt prefix above stays
    # byte-identical between steps and upstream prompt caching can reuse it.
    if had_tools and executed_calls:
        sections.append(
            "<already_executed_tool_calls>\n"
            "You have ALREADY executed the following tool calls in this session. Do NOT repeat the exact same read/search call:\n"
            + "\n".join(executed_calls[-20:])
            + "\n</already_executed_tool_calls>"
        )
    if history_parts and had_tools:
        sections.append(
            "<continuation_instructions>\n"
            "Continue the user's task in `<current_request>`. If the task asks for changes, keep using the listed tools until the edits are made and a tool result confirms them. "
            "A read or search result alone does not complete a request to edit. If you need more tools, output ONLY `<tool_call>` blocks now "
            "(batch independent calls together; nothing after the last `</tool_call>`). Otherwise, answer directly and report only actions confirmed by tool results.\n"
            "</continuation_instructions>"
        )
    elif history_parts:
        sections.append("Respond directly to `<current_request>` above based on `<conversation_history>`. ")

    final_prompt = "\n\n".join(sections)

    if multimodal_items:
        single_user_msg = {
            "role": "user",
            "content": [{"type": "text", "text": final_prompt}] + multimodal_items,
        }
    else:
        single_user_msg = {"role": "user", "content": final_prompt}

    payload["messages"] = [single_user_msg]
    new_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    log(
        f"assist-lane flattened {len(raw_messages)} msgs -> 1 turn for {model} "
        f"(tools={len(allowed_set)}/{total_in_tools}: {kept_names[:6]}, est_tokens=~{len(new_bytes)//4})"
    )
    return new_bytes, True, allowed_set, client_wants_stream


class ToolCalls(list):
    """Parsed OpenAI tool calls. `failures` lists (error, block) for each `<tool_call>` that wasn't usable."""

    def __init__(self):
        super().__init__()
        self.failures = []


def parse_tool_calls(tail: str, allowed_tools=None):
    """
    Parse every `<tool_call>{...}</tool_call>` block in `tail` into OpenAI tool calls, plus a
    trailing unclosed `<tool_call>{...}` cut off at stream end. Falls back to a mimicked
    `[Executed tool name with arguments: {...}]` marker when no block parsed.
    Returns a ToolCalls list; blocks that can't be used (bad JSON, no name, arguments that
    aren't a JSON object, a tool that isn't available) are recorded in `.failures`, never dropped.
    """
    tool_calls = ToolCalls()

    def _append(name, args):
        """Add one call; return an error string instead if it can't be used."""
        if not name:
            return 'the JSON object has no "name"'
        if isinstance(args, str):
            try:
                args = repair_json_string(args)
            except Exception as e:
                return f'"arguments" is not valid JSON: {e}'
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return '"arguments" must be a JSON object'
        name = resolve_tool_name(str(name), allowed_tools)
        if allowed_tools and name not in allowed_tools:
            log(f"assist-lane: model called '{name}' not in allowed_tools ({len(allowed_tools)} tools)")
            return f'"{name}" is not one of the available tools ({", ".join(sorted(allowed_tools))})'
        if "pylance" in name.lower() and "fileUri" in args and "workspaceRoot" not in args:
            m_root = re.match(r"^(file:///[^/]+/[^/]+/[^/]+/[^/]+)", str(args["fileUri"]))
            if m_root:
                args["workspaceRoot"] = m_root.group(1)
        tool_calls.append({
            "id": f"call_{uuid.uuid4().hex[:24]}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
        })
        return None

    def _parse_block(raw_inner: str):
        if not raw_inner.strip():
            return "the block is empty"
        try:
            obj = repair_json_string(raw_inner)
        except Exception as e:
            log(f"assist-lane failed to parse <tool_call> JSON: {e!r}")
            return f"invalid JSON: {e}"
        if not isinstance(obj, dict):
            return "the block is not a JSON object"
        name = obj.get("name") or obj.get("tool") or obj.get("function")
        return _append(name, obj.get("arguments", obj.get("parameters", {})))

    blocks = [(m.group(1), m.group(0)) for m in TOOL_CALL_BLOCK_RE.finditer(tail)]
    last_close = tail.rfind("</tool_call>")
    open_idx = tail.find("<tool_call>", last_close + len("</tool_call>") if last_close != -1 else 0)
    if open_idx != -1:
        blocks.append((tail[open_idx + len("<tool_call>"):], tail[open_idx:]))
    for n, (inner, block) in enumerate(blocks, 1):
        error = _parse_block(inner)
        if error:
            label = f"block {n} of {len(blocks)}: " if len(blocks) > 1 else ""
            tool_calls.failures.append((label + error, block))
    if tool_calls:
        return tool_calls

    m_exec = MIMIC_EXEC_TOOL_RE.search(tail)
    if m_exec and m_exec.group(2):
        try:
            if _append(m_exec.group(1), repair_json_string(m_exec.group(2))) is None:
                log(f"assist-lane: rescued mimicked tool call '{m_exec.group(1)}' into real tool_call")
        except Exception as e:
            log(f"assist-lane: failed to rescue mimicked tool call: {e!r}")
    return tool_calls


def describe_tool_call_failures(failures):
    """(error, block) for a MalformedToolCall covering every failed block."""
    error = "; ".join(err for err, _ in failures)
    per_block = max(200, 800 // len(failures))
    return error, "\n".join(block[:per_block] for _, block in failures)


def tool_call_parse_error(tail: str, allowed_tools=None) -> str:
    """Describe why the `<tool_call>` block(s) in `tail` that failed can't be used."""
    failures = parse_tool_calls(tail, allowed_tools).failures
    if failures:
        return describe_tool_call_failures(failures)[0]
    return "unknown parse error"


def add_tool_call_correction(body: bytes, error: str, block: str) -> bytes:
    """Append a correction note to the flattened Assist prompt so the retry fixes the call."""
    payload = json.loads(body)
    note = (
        "\n\n<tool_call_error>\n"
        f"Your previous response contained a `<tool_call>` that could not be parsed ({error}):\n"
        f"{block[:800]}\n"
        "None of the tool calls in that response were run. Output ALL of its `<tool_call>` blocks again now, "
        "with the broken one corrected, as strict JSON. Use only tool names from the available tools. "
        "Every argument value must be a literal "
        "(plain string, number, boolean, array, or object): no expressions, conditionals, comments, or concatenation. "
        "Do not repeat any explanation you already gave.\n"
        "</tool_call_error>"
    )
    message = payload["messages"][-1]
    if isinstance(message.get("content"), list):
        message["content"][0]["text"] += note
    else:
        message["content"] = (message.get("content") or "") + note
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def partial_tool_call_notice(count: int) -> str:
    """Chat notice for tool calls that were dropped from a batch whose other calls ran."""
    if count == 1:
        return "1 tool call couldn't be parsed, so it wasn't run."
    return f"{count} tool calls couldn't be parsed, so they weren't run."


def extract_tool_calls(text: str, allowed_tools=None):
    """
    Split assistant output into (chat_text, tool_calls). Chat text is everything before the
    first protocol marker; nothing from the marker on is ever shown as chat. A `<tool_call>`
    that can't be parsed is replaced by a short notice.
    """
    text = strip_thought_blocks(text)
    stop = find_protocol_start(text)
    if stop == -1:
        return text, []
    prefix = text[:stop].rstrip()
    tail = text[stop:]
    tool_calls = parse_tool_calls(tail, allowed_tools)
    notice = ""
    if tool_calls and tool_calls.failures:
        log(f"assist-lane: {len(tool_calls.failures)} of the <tool_call> blocks couldn't be parsed and weren't run")
        notice = partial_tool_call_notice(len(tool_calls.failures))
    elif not tool_calls and "<tool_call>" in tail:
        log("assist-lane: suppressed an unparseable <tool_call> block from chat output")
        notice = UNPARSED_TOOL_CALL_NOTICE
    if notice:
        prefix = f"{prefix}\n\n{notice}" if prefix else notice
    return prefix, tool_calls


def rewrite_unary_response_for_tools(data: bytes, allowed_tools=None) -> bytes:
    try:
        obj = json.loads(data.decode("utf-8"))
        changed = False
        total_tcs = 0
        for choice in obj.get("choices", []):
            msg = choice.get("message", {})
            content = msg.get("content")
            if not isinstance(content, str):
                continue
            cleaned, tcs = extract_tool_calls(content, allowed_tools)
            if THOUGHT_TAG_RE.search(content):
                log("assist-lane: suppressed thought-tagged output from unary response")
            if tcs:
                msg["content"] = cleaned
                msg["tool_calls"] = tcs
                choice["finish_reason"] = "tool_calls"
                total_tcs += len(tcs)
                changed = True
            elif cleaned != content:
                msg["content"] = cleaned
                changed = True
        if changed:
            log(f"assist-lane: converted {total_tcs} tool_call(s) in unary JSON response")
            return json.dumps(obj, ensure_ascii=False).encode("utf-8")
    except Exception as e:
        log(f"assist-lane unary parse warning: {e!r}")
    return data


def _safe_stream_flush_index(accumulated: str, flushed_len: int) -> int:
    n = len(accumulated)
    for guard in STREAM_GUARD_PREFIXES:
        for k in range(len(guard) - 1, 0, -1):
            if accumulated.endswith(guard[:k]):
                return max(flushed_len, n - k)
    return max(flushed_len, n - 24)


class Proxy(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True  # send each small stream chunk at once

    def do_GET(self):
        if self.path == "/healthz":  # answered here, for install.py
            data = json.dumps({
                "service": "copilot-retry-proxy", "version": VERSION, "pid": os.getpid(),
                "upstream": UPSTREAM, "token_budget": TOKEN_BUDGET, "rpm_budget": RPM_BUDGET,
                "pace_free_models": PACE_FREE_MODELS, "force_free_assist": FORCE_FREE_ASSIST,
                "auto_assist_fallback": AUTO_ASSIST_FALLBACK, "emulate_assist_tools": EMULATE_ASSIST_TOOLS,
                "fallback_seconds": round(budget_fallback_remaining()),
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.forward()

    def do_POST(self):
        self.forward()

    def read_request_body(self):
        """Read a fixed-length body or decode HTTP chunk framing before forwarding."""
        length = self.headers.get("Content-Length")
        if length is not None:
            return self.rfile.read(int(length)) or None
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            chunks = []
            while True:
                line = self.rfile.readline(65537).split(b";", 1)[0].strip()
                size = int(line, 16)
                if size == 0:
                    while self.rfile.readline(65537).strip():
                        pass  # consume any trailers through the blank line
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.readline()  # CRLF after each chunk
            return b"".join(chunks) or None
        return None

    def forward(self):
        body = self.read_request_body()
        started = time.monotonic()
        self.request_id = uuid.uuid4().hex[:12]
        self.retries, self.waited, self.streamed = 0, 0.0, False
        self.is_assist, self.allowed_tools, self.client_wants_stream = False, set(), False
        self.timings = {
            key: None for key in (
                "transform_ms", "pacing_ms", "upstream_headers_ms", "first_upstream_data_ms",
                "first_output_ms", "tool_tag_ms", "tool_complete_ms", "stream_ms",
            )
        }
        self.response_started = None
        # VS Code stream state; survives a re-ask after a malformed tool call.
        self.client_headers_sent = False
        self.client_sent_role = False
        self.malformed_retries = 0
        self.empty_retries = 0
        self.attempt = 0
        self.client_watch = None
        self.is_budget_probe = False
        self.fell_back_to_assist = False
        self.final_model = ""

        is_chat = bool(self.command == "POST" and body and "/chat/completions" in self.path)
        if is_chat and self.headers.get("Authorization", "none").strip().lower() in ("", "bearer"):
            # VS Code doesn't ask for a missing key; it sends an empty one.
            log("request has no API key; told VS Code how to add one")
            error = {"message": MISSING_KEY_HELP, "type": "missing_api_key", "code": "missing_api_key"}
            self.relay_body(401, {"Content-Type": "application/json"}, json.dumps({"error": error}).encode("utf-8"))
            return
        if is_chat:
            body = resolve_model_alias(body)
        raw_body = body
        if is_chat:
            transform_started = time.monotonic()
            force_assist = False
            req_model = self._current_model(body)
            if (
                AUTO_ASSIST_FALLBACK
                and EMULATE_ASSIST_TOOLS
                and not FORCE_FREE_ASSIST
                and is_native_tools_model(req_model)
            ):
                use_assist, self.is_budget_probe = acquire_budget_route()
                if use_assist:
                    force_assist = True
                elif self.is_budget_probe:
                    log(f"probing native model '{req_model}' after credit-budget fallback window")
            body, self.is_assist, self.allowed_tools, self.client_wants_stream = transform_assist_request(
                body, force_assist=force_assist
            )
            self.timings["transform_ms"] = round((time.monotonic() - transform_started) * 1000, 1)

        self.est_tokens = 0
        self.token_entry = None
        status, usage = "cancelled", None
        try:
            status, usage = self.send_upstream(body, raw_body=raw_body)
        except ClientGone:
            if self.client_headers_sent:
                log("VS Code closed the stream mid-response, stopped reading upstream")
                status = "client-closed"
            else:
                log("VS Code cancelled the request while it was waiting, dropped it")
            self.close_connection = True
        finally:
            self.stop_client_watch()
            self.finish_attempt(usage)
            if self.is_budget_probe:
                release_budget_probe()
                self.is_budget_probe = False
        if self.command == "POST":
            model = (self.final_model or self._current_model(body)).replace(",", ";")
            prompt, completion = usage or ("", "")
            record_usage((
                time.strftime("%Y-%m-%dT%H:%M:%S"), model, status, prompt, completion,
                self.est_tokens, self.retries, round(self.waited, 1),
                round(time.monotonic() - started, 1),
            ))
            timing_values = [
                self.timings[key] if self.timings[key] is not None else ""
                for key in (
                    "transform_ms", "pacing_ms", "upstream_headers_ms", "first_upstream_data_ms",
                    "first_output_ms", "tool_tag_ms", "tool_complete_ms", "stream_ms",
                )
            ]
            record_timing((
                time.strftime("%Y-%m-%dT%H:%M:%S"), self.request_id, model, self.is_assist, status,
                prompt, completion, self.est_tokens, self.retries, round(self.waited, 1),
                round(time.monotonic() - started, 1), *timing_values,
            ))

    def _mark_timing(self, name: str):
        if self.timings.get(name) is None and self.response_started is not None:
            self.timings[name] = round((time.monotonic() - self.response_started) * 1000, 1)

    def _add_timing(self, name: str, started: float):
        elapsed = (time.monotonic() - started) * 1000
        current = self.timings.get(name) or 0.0
        self.timings[name] = round(current + elapsed, 1)

    def finish_attempt(self, usage=None):
        """Settle just this send. A retry must not overwrite a previous prompt's cost."""
        if self.token_entry is not None:
            if usage:
                BUDGET.correct(self.token_entry, sum(usage))
            elif not self.streamed:
                # Keep the prompt estimate but release the unused completion reserve.
                BUDGET.correct(self.token_entry, self.est_tokens)
            self.token_entry = None

    def reserve_attempt(self, body):
        """Pace the actual outgoing body, including rewritten prompts and retries."""
        self.est_tokens = estimate_tokens(body)
        check_tokens = bool(TOKEN_BUDGET > 0 and body and (not self.is_assist or PACE_FREE_MODELS))
        check_rpm = RPM_BUDGET > 0 and self.command == "POST"
        started = time.monotonic()
        try:
            if BUDGET and (check_tokens or check_rpm):
                reserve = self.est_tokens + COMPLETION_RESERVE if check_tokens else 0
                entry = self.pace(reserve, check_tokens=check_tokens, check_rpm=check_rpm)
                if check_tokens:
                    self.token_entry = entry
        finally:
            self._add_timing("pacing_ms", started)

    def pace(self, est: int, check_tokens: bool = True, check_rpm: bool = True):
        held = False
        while True:
            entry, wait = BUDGET.reserve(est, check_tokens=check_tokens, check_rpm=check_rpm)
            if entry:
                return entry
            if not held:
                log(
                    f"pacing: ~{est} tokens (limit {TOKEN_BUDGET}/min, {RPM_BUDGET} RPM), "
                    f"holding {wait:.1f}s to avoid 429"
                )
                held = True
            self.pause(wait + 0.05)

    def _current_model(self, body: bytes) -> str:
        if not body:
            return ""
        m = MODEL_RE.search(body)
        return m.group(1).decode("utf-8", errors="replace") if m else ""

    def _can_failover_to_assist(self, cur_model: str, raw_body, status: int, headers, err_body: bytes) -> bool:
        return bool(
            AUTO_ASSIST_FALLBACK
            and EMULATE_ASSIST_TOOLS
            and not self.is_assist
            and not self.fell_back_to_assist
            and self.command == "POST"
            and "/chat/completions" in self.path
            and raw_body
            and is_native_tools_model(cur_model)
            and is_credit_budget_error(status, headers, err_body)
        )

    def _failover_to_assist(self, raw_body: bytes, cur_model: str, headers, err_body: bytes, req_headers: dict, reason: str) -> bytes:
        wait_s = budget_fallback_seconds(headers, err_body)
        activate_budget_fallback(wait_s, orig_model=cur_model, reason=reason)
        self.is_budget_probe = False
        self.fell_back_to_assist = True
        self.retries += 1
        transform_started = time.monotonic()
        assist_body, self.is_assist, self.allowed_tools, self.client_wants_stream = transform_assist_request(
            raw_body, force_assist=True
        )
        self._add_timing("transform_ms", transform_started)
        self.timings["first_upstream_data_ms"] = None
        req_headers["Content-Length"] = str(len(assist_body))
        return assist_body

    def send_upstream(self, body: bytes, raw_body: bytes = None):
        req_headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_HEADERS}
        req_headers["Connection"] = "keep-alive"
        if body is not None:
            req_headers["Content-Length"] = str(len(body))
        path = (POOL.base_path + self.path) if POOL else self.path

        attempt = 0
        while attempt <= MAX_RETRIES:
            self.finish_attempt()  # previous send, if we are retrying or switching routes
            cur_model = self._current_model(body)
            self.final_model = cur_model
            gate = cooldown_remaining(cur_model)
            if gate > 0:
                log(f"waiting {gate:.1f}s for 429 cooldown ({cur_model or 'global'})")
                self.pause(gate + random.uniform(0.05, JITTER))

            self.reserve_attempt(body)  # after cooldown, so a long wait cannot age out this send
            conn = POOL.get_conn()
            self.attempt = attempt
            self.start_client_watch(conn)
            headers_started = time.monotonic()
            try:
                conn.request(self.command, path, body=body, headers=req_headers)
                resp = conn.getresponse()
            except UPSTREAM_ERRORS as e:
                self._add_timing("upstream_headers_ms", headers_started)
                self.check_cancelled(conn)
                try:
                    conn.close()
                except Exception:
                    pass
                if isinstance(e, ssl.SSLCertVerificationError):
                    message = certificate_help(e)
                    log(message)
                    self.relay_body(502, None, f"proxy: {message}".encode("utf-8"))
                    return "bad-certificate", None
                if attempt < MAX_RETRIES:
                    w = 0.2 if attempt == 0 else min(2 ** attempt, MAX_WAIT)
                    log(f"upstream socket/network error ({e!r}), retry {attempt + 1}/{MAX_RETRIES} in {w:.1f}s")
                    self.retries += 1
                    self.pause(w)
                    attempt += 1
                    continue
                log(f"upstream unreachable after {MAX_RETRIES} retries ({e!r}), giving up")
                self.relay_body(502, None, f"proxy: upstream unreachable: {e!r}".encode())
                return "unreachable", None
            else:
                self._add_timing("upstream_headers_ms", headers_started)

            if resp.status >= 400:
                try:
                    err_body = resp.read()
                except UPSTREAM_ERRORS as e:
                    self.check_cancelled(conn)
                    try:
                        resp.close()
                    except Exception:
                        pass
                    finally:
                        conn.close()
                    if attempt < MAX_RETRIES:
                        w = 0.2 if attempt == 0 else min(2 ** attempt, MAX_WAIT)
                        log(f"upstream error body broke ({e!r}), retry {attempt + 1}/{MAX_RETRIES} in {w:.1f}s")
                        self.retries += 1
                        self.pause(w)
                        attempt += 1
                        continue
                    log(f"upstream error response incomplete after {MAX_RETRIES} retries ({e!r}), giving up")
                    self.response_started = time.monotonic()
                    self.relay_body(502, None, f"proxy: upstream error response incomplete: {e!r}".encode())
                    return "unreachable", None
                resp_hdrs = resp.headers
                if resp.will_close:
                    resp.close()
                    conn.close()
                else:
                    self.release_conn(conn)

                err_snippet = err_body[:260].decode("utf-8", errors="replace").replace("\n", " ")
                if not self.is_assist and is_native_tools_model(cur_model) and resp.status in (402, 403, 429):
                    retry_hdr = resp_hdrs.get("Retry-After") if resp_hdrs else None
                    diag_body = err_body[:1000].decode("utf-8", errors="replace").replace("\n", " ")
                    log(
                        f"native-route {resp.status} on {cur_model} "
                        f"(Retry-After={retry_hdr!r}): {diag_body}"
                    )

                if self._can_failover_to_assist(cur_model, raw_body, resp.status, resp_hdrs, err_body):
                    body = self._failover_to_assist(
                        raw_body, cur_model, resp_hdrs, err_body, req_headers, reason=f"HTTP {resp.status}"
                    )
                    continue

                if resp.status in RETRY_CODES and attempt < MAX_RETRIES:
                    w = wait_seconds(resp_hdrs, err_body, attempt)
                    self.retries += 1
                    if resp.status == 429 and is_shared_tpm_limit(err_body):
                        set_cooldown(w, is_global=True)
                        log(
                            f"shared TPM 429 on {cur_model or 'upstream'} ({err_snippet}), "
                            f"cooling all models for {w:.1f}s; not rotating Assist models"
                        )
                        attempt += 1
                        continue
                    if resp.status == 429 and self.is_assist and body:
                        set_cooldown(w, model=cur_model, is_global=False)
                        if cur_model in FREE_MODEL_FALLBACK_ORDER and len(FREE_MODEL_FALLBACK_ORDER) > 1:
                            next_idx = (FREE_MODEL_FALLBACK_ORDER.index(cur_model) + 1) % len(FREE_MODEL_FALLBACK_ORDER)
                            alt_model = pick_healthy_assist_model(FREE_MODEL_FALLBACK_ORDER[next_idx])
                        elif cur_model not in FREE_MODEL_FALLBACK_ORDER and FREE_MODEL_FALLBACK_ORDER:
                            alt_model = pick_healthy_assist_model(FREE_MODEL_FALLBACK_ORDER[0])
                        else:
                            alt_model = cur_model
                        if alt_model != cur_model:
                            body = MODEL_RE.sub(f'"model": "{alt_model}"'.encode(), body, count=1)
                            req_headers["Content-Length"] = str(len(body))
                            alt_wait = cooldown_remaining(alt_model)
                            log(
                                f"429 on {cur_model} ({err_snippet}), rotated -> {alt_model} "
                                f"(retry {attempt + 1}/{MAX_RETRIES}, wait={alt_wait:.1f}s)"
                            )
                            if alt_wait <= 0:
                                self.pause(0.4)
                        else:
                            log(
                                f"429 on {cur_model} ({err_snippet}), cooling down for {w:.1f}s "
                                f"(retry {attempt + 1}/{MAX_RETRIES})"
                            )
                        attempt += 1
                        continue
                    log(f"{resp.status} from upstream ({err_snippet}), retry {attempt + 1}/{MAX_RETRIES} in {w:.1f}s")
                    if resp.status == 429:
                        set_cooldown(w, model=cur_model, is_global=True)
                    else:
                        self.pause(w)
                    attempt += 1
                    continue

                log(f"{resp.status} from upstream, giving up: {err_snippet}")
                self.response_started = time.monotonic()
                self.relay_body(resp.status, resp_hdrs, err_body)
                return str(resp.status), None

            self.response_started = time.monotonic()
            self.request_model = cur_model
            if self.is_assist:
                try:
                    return self.relay_assist_tool_response(conn, resp)
                except MalformedToolCall as e:
                    self.malformed_retries += 1
                    self.retries += 1
                    log(
                        f"assist-lane: unparseable <tool_call> ({e.error}); re-asking model "
                        f"({self.malformed_retries}/{MALFORMED_TOOL_RETRIES})"
                    )
                    body = add_tool_call_correction(body, e.error, e.block)
                    req_headers["Content-Length"] = str(len(body))
                    attempt += 1
                    continue
                except EmptyUpstreamAnswer as e:
                    self.wait_after_empty(resp.headers, e.raw, attempt, cur_model)
                    attempt += 1
                    continue
                except UpstreamStreamBrokeEarly as e:
                    if attempt < MAX_RETRIES:
                        w = min(2 ** attempt, 8.0)
                        log(f"upstream SSE broke before first chunk ({e!r}), retry {attempt + 1}/{MAX_RETRIES} in {w:.1f}s")
                        self.retries += 1
                        self.pause(w)
                        attempt += 1
                        continue
                    self.relay_body(502, None, f"proxy: upstream stream broke early: {e!r}".encode())
                    return "stream-broken", None
            if self.command == "POST" and "/chat/completions" in self.path:
                # Hold back the start of a chat response until its first choice, so an
                # empty answer or a stream that breaks early can still be retried.
                is_sse = "text/event-stream" in (resp.headers.get("Content-Type") or "").lower()
                try:
                    head, ended = self.read_until_choice(conn, resp)
                    if ended and is_sse and CHOICE_RE.search(head) and not SSE_END_RE.search(head):
                        raise UpstreamReadError(http.client.IncompleteRead(head))
                except UpstreamReadError as e:
                    try:
                        resp.close()
                    except Exception:
                        pass
                    conn.close()
                    if attempt < MAX_RETRIES:
                        w = min(2 ** attempt, 8.0)
                        log(f"upstream stream broke before first chunk ({e.error!r}), retry {attempt + 1}/{MAX_RETRIES} in {w:.1f}s")
                        self.retries += 1
                        self.pause(w)
                        attempt += 1
                        continue
                    self.relay_body(502, None, f"proxy: upstream stream broke early: {e.error!r}".encode())
                    return "stream-broken", None
                if ended and not CHOICE_RE.search(head):
                    resp.close()
                    if resp.will_close:
                        conn.close()
                    else:
                        self.release_conn(conn)
                    if self._can_failover_to_assist(cur_model, raw_body, resp.status, resp.headers, head):
                        body = self._failover_to_assist(
                            raw_body, cur_model, resp.headers, head, req_headers, reason="HTTP 200 budget error"
                        )
                        continue
                    if self.empty_retry_allowed(head):
                        self.wait_after_empty(resp.headers, head, attempt, cur_model)
                        attempt += 1
                        continue
                    snippet = head[:300].decode("utf-8", errors="replace").replace("\n", " ")
                    log(f"{resp.status} with no choices ({snippet!r}), out of empty retries; passing it through")
                    self.relay_body(resp.status, resp.headers, head)
                    return "no-choices", parse_usage(head[-16384:])
                if self.is_budget_probe:
                    clear_budget_fallback(cur_model)
                    self.is_budget_probe = False
                return self.relay_stream(conn, resp, head, sse=is_sse)
            return self.relay_stream(conn, resp)

        self.relay_body(502, None, b"proxy: out of retries")
        return "retries-exhausted", None

    def start_client_watch(self, conn: http.client.HTTPConnection):
        self.stop_client_watch()
        self.client_watch = ClientWatch(self, conn)

    def stop_client_watch(self):
        if self.client_watch is not None:
            self.client_watch.stop()

    def check_cancelled(self, conn: http.client.HTTPConnection):
        """Raise ClientGone if VS Code hung up while this request waited on upstream."""
        if self.client_watch is not None and self.client_watch.fired:
            try:
                conn.close()
            except Exception:
                pass
            raise ClientGone

    def release_conn(self, conn: http.client.HTTPConnection):
        self.stop_client_watch()  # never let the watcher touch a pooled connection
        POOL.put_conn(conn)

    def read_upstream(self, conn: http.client.HTTPConnection, read, *args):
        """Call an upstream read; its failures raise UpstreamReadError, so they can't be
        mistaken for VS Code hanging up (a failed write)."""
        try:
            data = read(*args)
        except UPSTREAM_ERRORS as e:
            self.check_cancelled(conn)
            raise UpstreamReadError(e)
        if not data:
            self.check_cancelled(conn)
        return data

    def read_until_choice(self, conn: http.client.HTTPConnection, resp: http.client.HTTPResponse):
        """Read the start of a chat response until it contains a choice. VS Code has nothing
        to show before that anyway. Returns (bytes read, whether the response ended)."""
        head = b""
        while len(head) < PEEK_MAX:
            chunk = self.read_upstream(conn, resp.read1, 65536)
            if not chunk:
                if resp.length:  # upstream closed before sending its full Content-Length
                    raise UpstreamReadError(http.client.IncompleteRead(head, resp.length))
                return head, True
            self._mark_timing("first_upstream_data_ms")
            start = max(0, len(head) - 64)  # a match may straddle two chunks
            head += chunk
            if CHOICE_RE.search(head, start):
                return head, False
        return head, False

    def empty_retry_allowed(self, raw: bytes) -> bool:
        limited = bool(RATE_LIMITED_RE.search(raw or b""))
        return self.attempt < MAX_RETRIES and (limited or self.empty_retries < EMPTY_RETRIES)

    def wait_after_empty(self, headers, raw: bytes, attempt: int, model: str):
        """An empty 200 is being retried: rate-limit-looking ones share the 429 cooldown,
        other empties wait briefly and count against EMPTY_RETRIES."""
        snippet = (raw or b"")[:300].decode("utf-8", errors="replace").replace("\n", " ")
        self.retries += 1
        if RATE_LIMITED_RE.search(raw or b""):
            w = wait_seconds(headers, raw, attempt)
            log(f"empty answer that looks rate-limited ({snippet!r}) on {model or 'upstream'}, "
                f"cooling down {w:.1f}s, retry {attempt + 1}/{MAX_RETRIES}")
            set_cooldown(w)
            return
        self.empty_retries += 1
        w = min(2 ** (self.empty_retries - 1), 8.0)
        log(f"empty answer ({snippet!r}), retry {self.empty_retries}/{EMPTY_RETRIES} in {w:.1f}s")
        self.pause(w)

    def write_stream_error(self, error):
        """End a stream VS Code already shows part of with an SSE error and no finish_reason,
        so a cut-off answer never looks complete."""
        evt = {"error": {
            "message": f"proxy: upstream stream broke mid-response ({error!r})",
            "type": "upstream_stream_broken",
        }}
        try:
            # The leading newline ends any event whose lines were already relayed.
            self.write_raw_chunk(b"\n" + f"data: {json.dumps(evt)}\n\n".encode("utf-8"))
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except Exception:
            pass
        self.close_connection = True

    def drain_usage(self, conn: http.client.HTTPConnection, resp: http.client.HTTPResponse):
        """VS Code already has the whole answer; read the rest of an early-stopped upstream
        stream for at most USAGE_DRAIN_SECONDS, only to pick up its usage numbers. Stops
        at once if VS Code sends its next request on this connection. Any failure just
        means the estimate stays."""
        self.stop_client_watch()
        found = {}

        def _read():
            try:
                while True:
                    raw = resp.readline()
                    line = raw.strip()
                    if not raw or line == b"data: [DONE]":
                        return
                    if line.startswith(b"data:") and b'"usage"' in line:
                        evt = json.loads(line[5:])
                        if isinstance(evt, dict) and isinstance(evt.get("usage"), dict):
                            found["usage"] = evt["usage"]
            except Exception:
                pass

        reader = threading.Thread(target=_read, daemon=True)
        reader.start()
        deadline = time.monotonic() + USAGE_DRAIN_SECONDS
        watch_client = True
        while reader.is_alive() and time.monotonic() < deadline:
            reader.join(0.05)
            if not watch_client:
                continue
            try:
                if select.select([self.connection], [], [], 0)[0]:
                    if self.connection.recv(1, socket.MSG_PEEK):
                        break  # VS Code sent its next request; don't keep it waiting
                    watch_client = False  # VS Code hung up; nobody is waiting
            except (OSError, ValueError):
                watch_client = False
        if reader.is_alive():
            cancel_upstream(conn)  # unblocks the reader
            reader.join(1.0)
        return found.get("usage")

    def write_sse_chunk(self, obj: dict):
        self._mark_timing("first_output_ms")
        data = f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode("utf-8")
        self.wfile.write(b"%X\r\n%s\r\n" % (len(data), data))
        self.wfile.flush()

    def write_raw_chunk(self, data: bytes):
        if data:
            self._mark_timing("first_output_ms")
            self.wfile.write(b"%X\r\n%s\r\n" % (len(data), data))
            self.wfile.flush()

    def relay_assist_tool_response(self, conn: http.client.HTTPConnection, resp: http.client.HTTPResponse):
        status = str(resp.status)
        content_type = (resp.headers.get("Content-Type") or "").lower()
        is_sse = "text/event-stream" in content_type or self.client_wants_stream

        if not is_sse:
            response_started = time.monotonic()
            try:
                try:
                    raw_data = self.read_upstream(conn, resp.read)
                    if not resp.will_close:
                        self.release_conn(conn)
                    else:
                        conn.close()
                except UpstreamReadError as e:
                    conn.close()
                    raise UpstreamStreamBrokeEarly(e.error)
                if not CHOICE_RE.search(raw_data):
                    if self.empty_retry_allowed(raw_data):
                        raise EmptyUpstreamAnswer(raw_data)
                    status = "no-choices"
                self.streamed = True
                usage = parse_usage(raw_data[-16384:])
                out_data = rewrite_unary_response_for_tools(raw_data, self.allowed_tools)
                self.relay_body(resp.status, resp.headers, out_data)
                return status, usage
            finally:
                self._add_timing("stream_ms", response_started)

        # Defer HTTP 200 chunked headers until valid SSE data arrives (so an early upstream
        # drop can still be retried), and once sent, always write the chunk terminator.
        chunked_terminated = False
        meta = {
            "id": f"chatcmpl-{uuid.uuid4().hex[:16]}",
            "created": int(time.time()),
            "model": getattr(self, "request_model", "") or "assist",
        }
        usage_obj = None

        def _ensure_headers_sent():
            if not self.client_headers_sent:
                self.streamed = True
                self.send_response(resp.status)
                self.send_upstream_headers(resp.headers)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.client_headers_sent = True

        def _send(delta: dict, finish_reason=None, usage=None):
            _ensure_headers_sent()
            if not self.client_sent_role:
                delta = {"role": "assistant", **delta}
                self.client_sent_role = True
            chunk = {
                "id": meta["id"],
                "object": "chat.completion.chunk",
                "created": meta["created"],
                "model": meta["model"],
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
            }
            if usage:
                chunk["usage"] = usage
            self.write_sse_chunk(chunk)

        def _finish_chunked_stream():
            nonlocal chunked_terminated
            if self.client_headers_sent and not chunked_terminated:
                self.write_raw_chunk(b"data: [DONE]\n\n")
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
                chunked_terminated = True

        thoughts = ThoughtFilter()
        visible = ""
        stop_idx = -1     # where tool-call protocol starts in the visible text
        scanned_to = 0    # protocol markers can't start before this index
        flushed_len = 0
        early_aborted = False
        stream_started = time.monotonic()

        saw_finish = False
        raw_events = b""  # start of the raw stream, to tell a rate-limited empty answer
        try:
            while True:
                line_bytes = self.read_upstream(conn, resp.readline)
                if not line_bytes:
                    if not saw_finish:
                        # The connection ended without [DONE] or a finish_reason: the
                        # answer was cut off, not finished.
                        raise UpstreamReadError(http.client.IncompleteRead(thoughts.raw.encode()))
                    break
                if len(raw_events) < 16384:
                    raw_events += line_bytes
                line_s = line_bytes.decode("utf-8", errors="replace").strip()
                if not line_s.startswith("data:"):
                    continue
                payload_str = line_s[5:].strip()
                if payload_str == "[DONE]":
                    break
                if not payload_str:
                    continue
                try:
                    evt = json.loads(payload_str)
                except Exception:
                    continue
                self._mark_timing("first_upstream_data_ms")

                for key in ("id", "model", "created"):
                    if evt.get(key):
                        meta[key] = evt[key]
                if evt.get("usage"):
                    usage_obj = evt["usage"]
                if any(ch.get("finish_reason") for ch in evt.get("choices") or []):
                    saw_finish = True

                piece = "".join(
                    ch.get("delta", {}).get("content") or ""
                    for ch in evt.get("choices", [])
                    if isinstance(ch.get("delta", {}).get("content"), str)
                )
                if not piece:
                    continue
                visible = thoughts.feed(piece)

                if stop_idx == -1:
                    stop_idx = find_protocol_start(visible, scanned_to)
                    scanned_to = max(0, len(visible) - MAX_MARKER_LEN + 1)
                    if stop_idx == -1:
                        safe_end = _safe_stream_flush_index(visible, flushed_len)
                        if safe_end > flushed_len:
                            _send({"content": visible[flushed_len:safe_end]})
                            flushed_len = safe_end
                        continue
                    # Chat text before the first tool call can go out right away.
                    prefix = visible[flushed_len:stop_idx].rstrip()
                    if prefix:
                        _send({"content": prefix})
                    flushed_len = stop_idx

                tail = visible[stop_idx:]
                if "<tool_call>" in tail:
                    self._mark_timing("tool_tag_ms")
                if "</tool_call>" in tail:
                    self._mark_timing("tool_complete_ms")
                if protocol_output_complete(tail):
                    if not tail.startswith("<tool_call>"):
                        log("assist-lane: intercepted hallucinated transcript text in stream; halting fake output")
                    early_aborted = True
                    break

        except (UpstreamReadError,) + UPSTREAM_ERRORS as e:
            self._add_timing("stream_ms", stream_started)
            try:
                resp.close()
            except Exception:
                pass
            conn.close()
            p_tok = int((usage_obj or {}).get("prompt_tokens") or self.est_tokens)
            if not isinstance(e, UpstreamReadError):
                # Only writes to VS Code raise these here: it hung up mid-answer.
                log(f"VS Code closed the stream ({e!r}) after {len(thoughts.raw)} chars; stopped relaying")
                self.close_connection = True
                return "client-closed", (p_tok, max(1, len(thoughts.raw) // 4))
            if not self.client_headers_sent:
                # Nothing has reached VS Code yet (text before a tool call is held
                # back), so the whole request can be retried.
                raise UpstreamStreamBrokeEarly(e.error)
            # Part of the answer is already in VS Code. Ending with a normal
            # "stop" would make a cut-off answer look complete, so end with an error.
            log(f"upstream stream broke mid-response ({e.error!r}) after {len(thoughts.raw)} chars; ending with an error")
            self.write_stream_error(e.error)
            return "stream-broken", (p_tok, max(1, len(thoughts.raw) // 4))

        visible = thoughts.finish()
        if not early_aborted and not self.client_headers_sent and not visible.strip():
            # Upstream finished without any text or tool call and VS Code has seen
            # nothing yet: ask again rather than show a blank answer.
            if self.empty_retry_allowed(raw_events):
                try:
                    resp.close()
                except Exception:
                    pass
                conn.close()
                raise EmptyUpstreamAnswer(raw_events)
            log("assist-lane: empty answer and no empty retries left; passing it through")
            status = "no-choices"
        if THOUGHT_TAG_RE.search(thoughts.raw):
            log("assist-lane: suppressed thought-tagged output from stream")
        p_tok = int(usage_obj["prompt_tokens"]) if usage_obj and usage_obj.get("prompt_tokens") is not None else self.est_tokens
        c_tok = int(usage_obj.get("completion_tokens") or 0) if usage_obj else 0
        c_tok = c_tok or max(1, len(visible) // 4)
        usage_out = usage_obj or {"prompt_tokens": p_tok, "completion_tokens": c_tok, "total_tokens": p_tok + c_tok}

        try:
            if stop_idx == -1:
                stop_idx = find_protocol_start(visible, scanned_to)
            if stop_idx == -1:
                if len(visible) > flushed_len or not self.client_sent_role:
                    _send({"content": visible[flushed_len:]})
                _send({}, "stop", usage_out)
            else:
                prefix = visible[flushed_len:stop_idx].rstrip()
                if prefix:
                    _send({"content": prefix})
                tail = visible[stop_idx:]
                tool_calls = parse_tool_calls(tail, self.allowed_tools)
                gap = "\n\n" if visible[:stop_idx].strip() else ""
                if tool_calls.failures and self.malformed_retries < MALFORMED_TOOL_RETRIES:
                    raise MalformedToolCall(*describe_tool_call_failures(tool_calls.failures))
                if tool_calls:
                    if tool_calls.failures:
                        log(f"assist-lane: running {len(tool_calls)} tool_calls; {len(tool_calls.failures)} couldn't be parsed")
                        _send({"content": gap + partial_tool_call_notice(len(tool_calls.failures))})
                    log(
                        f"assist-lane: synthesized {len(tool_calls)} native SSE tool_calls "
                        f"({[tc['function']['name'] for tc in tool_calls]})"
                    )
                    if not self.client_sent_role:
                        _send({"content": ""})
                    for idx, tc in enumerate(tool_calls):
                        _send({"tool_calls": [{
                            "index": idx,
                            "id": tc["id"],
                            "type": "function",
                            "function": {"name": tc["function"]["name"], "arguments": ""},
                        }]})
                        _send({"tool_calls": [{"index": idx, "function": {"arguments": tc["function"]["arguments"]}}]})
                    _send({}, "tool_calls", usage_out)
                else:
                    if "<tool_call>" in tail:
                        log("assist-lane: suppressed an unparseable <tool_call> block from chat output")
                        _send({"content": gap + UNPARSED_TOOL_CALL_NOTICE})
                    _send({}, "stop", usage_out)
            _finish_chunked_stream()
            if early_aborted and usage_obj is None:
                # The tool calls went out before upstream's usage event; read on briefly
                # for real token counts (pacing correction and usage.csv).
                drained = self.drain_usage(conn, resp)
                if drained:
                    usage_obj = drained
                    p_tok = int(drained.get("prompt_tokens") or p_tok)
                    c_tok = int(drained.get("completion_tokens") or 0) or c_tok
        except UPSTREAM_ERRORS:
            status = "client-closed"
            self.close_connection = True
        finally:
            self._add_timing("stream_ms", stream_started)
            if early_aborted or resp.will_close:
                try:
                    resp.close()
                except Exception:
                    pass
                conn.close()
            else:
                try:
                    resp.read()
                    self.release_conn(conn)
                except Exception:
                    conn.close()

        return status, (p_tok, c_tok)

    def pause(self, seconds: float):
        end = time.monotonic() + seconds
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return
            step = min(left, 0.5)
            time.sleep(step)
            self.waited += step
            if self.client_gone():
                raise ClientGone

    def client_gone(self) -> bool:
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            return bool(readable) and not self.connection.recv(1, socket.MSG_PEEK)
        except OSError:
            return True

    def send_upstream_headers(self, headers):
        if headers:
            for k, v in headers.items():
                if k.lower() not in HOP_HEADERS:
                    self.send_header(k, v)

    def relay_body(self, status: int, headers, data: bytes):
        if self.client_headers_sent:
            # A re-ask already streamed part of this reply; end that stream with the error.
            message = data.decode("utf-8", errors="replace")[:500]
            chunk = {"object": "chat.completion.chunk", "choices": [{
                "index": 0, "delta": {"content": f"\n\n{message}"}, "finish_reason": "stop"}]}
            try:
                self.write_sse_chunk(chunk)
                self.write_raw_chunk(b"data: [DONE]\n\n")
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except ConnectionError:
                self.close_connection = True
            return
        try:
            self.send_response(status)
            self.send_upstream_headers(headers)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self._mark_timing("first_output_ms")
            self.wfile.write(data)
        except ConnectionError:
            self.close_connection = True

    def relay_stream(self, conn: http.client.HTTPConnection, resp: http.client.HTTPResponse,
                     head: bytes = b"", sse: bool = False):
        """Pass an upstream response through. `head` is what was already read from it.
        For a chat SSE stream (`sse`), only whole lines are relayed, and a stream that
        breaks, or ends without [DONE] or a finish_reason, ends with an SSE error event."""
        stream_started = time.monotonic()
        self.streamed = True
        status, tail, pending = str(resp.status), b"", b""
        saw_end = False
        clean_eof = False
        try:
            self.send_response(resp.status)
            self.send_upstream_headers(resp.headers)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.client_headers_sent = True
            chunk = head
            while True:
                if chunk:
                    self._mark_timing("first_upstream_data_ms")
                    tail = (tail + chunk)[-16384:]
                    if sse:
                        saw_end = saw_end or bool(SSE_END_RE.search(tail, max(0, len(tail) - len(chunk) - 64)))
                        pending += chunk
                        cut = pending.rfind(b"\n") + 1
                        chunk, pending = pending[:cut], pending[cut:]
                    self.write_raw_chunk(chunk)
                chunk = self.read_upstream(conn, resp.read1, 65536)
                if not chunk:
                    break
            if resp.length:  # upstream closed before sending its full Content-Length
                raise UpstreamReadError(http.client.IncompleteRead(b"", resp.length))
            if sse and not saw_end:
                # Ended without [DONE] or a finish_reason: cut off, not finished.
                raise UpstreamReadError(http.client.IncompleteRead(tail))
            clean_eof = True
            self.write_raw_chunk(pending)
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except UpstreamReadError as e:
            log(f"upstream stream broke mid-response ({e.error!r})")
            status = "stream-broken"
            if sse:
                self.write_stream_error(e.error)
            else:
                try:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except Exception:
                    self.close_connection = True
        except UPSTREAM_ERRORS:
            # Only writes to VS Code raise these here: it hung up.
            status = "client-closed"
            self.close_connection = True
        finally:
            self._add_timing("stream_ms", stream_started)
            if clean_eof and not resp.will_close:
                resp.close()  # marks the response done, so the connection can be reused
                self.release_conn(conn)
            else:
                try:
                    resp.close()
                except Exception:
                    pass
                conn.close()
        return status, parse_usage(tail)

    def log_message(self, fmt, *args):
        pass


class ProxyServer(ThreadingHTTPServer):
    # On Windows, SO_REUSEADDR lets a second proxy share the port instead of failing to start.
    allow_reuse_address = not ON_WINDOWS
    allow_reuse_port = False

    def server_bind(self):
        if ON_WINDOWS:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        socketserver.TCPServer.server_bind(self)  # skips HTTPServer's reverse DNS lookup
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        if not isinstance(error, ConnectionError):  # VS Code dropping a connection is normal
            log(f"unexpected error in a request:\n{traceback.format_exc().rstrip()}")


if __name__ == "__main__":
    if not UPSTREAM:
        sys.exit("Set UPSTREAM to your API base URL, e.g. UPSTREAM=https://api.example.com python3 copilot_retry_proxy.py")
    for path in (LOG_FILE, USAGE_LOG, TIMING_LOG):
        if path:
            try:
                os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            except OSError as e:
                print(f"can't create log dir for {path} ({e})", file=sys.stderr)
    for path in (LOG_FILE, USAGE_LOG, TIMING_LOG):
        _rotate_log_if_big(path)
    if BUDGET:
        paced_models = "ALL models" if PACE_FREE_MODELS else "paid models"
        pacing = (
            f"pacing {paced_models} to {TOKEN_BUDGET} TPM / {RPM_BUDGET} RPM "
            f"(completion reserve={COMPLETION_RESERVE})"
        )
    else:
        pacing = "no pacing"
    assist_mode = (
        f"assist-lane LIVE keep-alive streaming ON (quota_mode={QUOTA_MODE}, force_free={FORCE_FREE_ASSIST}, "
        f"auto_fallback={AUTO_ASSIST_FALLBACK}, reprobe={int(BUDGET_REPROBE_SECONDS)}s, "
        f"core_tools={CORE_TOOLS_ONLY}, compact_threshold={COMPACT_THRESHOLD_TOKENS})"
        if EMULATE_ASSIST_TOOLS
        else "assist-lane emulation OFF"
    )
    try:
        server = ProxyServer(("127.0.0.1", PORT), Proxy)
    except OSError as e:
        log(f"can't bind 127.0.0.1:{PORT} ({e}). Is another proxy already running, or is the port reserved? "
            "Set PORT to a free port, or stop the other instance.")
        sys.exit(1)
    via = POOL.outbound_proxy()
    log(f"retry proxy v{VERSION} on http://127.0.0.1:{PORT} -> {UPSTREAM}"
        + (f" through proxy {via[0]}:{via[1]}" if via else "") + f", {pacing}, {assist_mode}")
    ca_file = os.environ.get("SSL_CERT_FILE")
    if ca_file and not os.path.isfile(ca_file):
        log(f"SSL_CERT_FILE is set, but {ca_file} doesn't exist, so it is ignored")
    server.daemon_threads = True
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
