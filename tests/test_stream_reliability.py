"""Stream reliability: upstream resets, empty answers, native-route cut-offs, cancellation
and usage capture. Run: python3 -m unittest"""
import http.client
import json
import socket
import struct
import threading
import time
import unittest

import tests.test_proxy as t

proxy = t.proxy
NATIVE_MODEL = "gemini-4-neon-withtools"
TOOL_CALL = '<tool_call>{"name": "read_file", "arguments": {"filePath": "/a"}}</tool_call>'


# --- scripted upstream ------------------------------------------------------------------

def sse_head(h):
    h.send_response(200)
    h.send_header("Content-Type", "text/event-stream")
    h.send_header("Transfer-Encoding", "chunked")
    h.end_headers()


def chunk(h, data: bytes):
    h.wfile.write(b"%X\r\n%s\r\n" % (len(data), data))
    h.wfile.flush()


def event(h, obj):
    chunk(h, f"data: {json.dumps(obj)}\n\n".encode())


def text_events(h, text, finish=None):
    for i in range(0, len(text), 5):
        event(h, {"choices": [{"index": 0, "delta": {"content": text[i:i + 5]}}]})
    if finish:
        event(h, {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})


def done(h):
    chunk(h, b"data: [DONE]\n\n")
    h.wfile.write(b"0\r\n\r\n")
    h.wfile.flush()


def reset(h):
    """Abort the upstream connection with an RST instead of a clean close."""
    time.sleep(0.2)  # let the proxy read (and relay) what was sent first
    h.close_connection = True
    h.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    h.connection.close()


def answer(text, usage=None):
    def run(h, body):
        sse_head(h)
        text_events(h, text)
        if usage:
            event(h, {"choices": [], "usage": usage})
        done(h)
    return run


def empty(extra=None):
    def run(h, body):
        sse_head(h)
        evt = {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 0}}
        if extra:
            evt.update(extra)
        event(h, evt)
        done(h)
    return run


def wait_for_close(h, seconds=5.0):
    """Block like a slow upstream until the proxy closes this connection; True if it did."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if select_readable(h.connection) and not h.connection.recv(1, socket.MSG_PEEK):
                return True
        except OSError:
            return True
    return False


def select_readable(sock):
    import select
    return bool(select.select([sock], [], [], 0.05)[0])


# --- client side ------------------------------------------------------------------------

def request_bytes(model, stream=True):
    body = json.dumps({
        "model": model, "stream": stream,
        "messages": [{"role": "user", "content": "read the files"}], "tools": [t.READ_TOOL],
    }).encode()
    return body


def call_native(stream=True, path="/v1/chat/completions", method="POST"):
    """Send one native-route request; return (status, raw response text)."""
    conn = http.client.HTTPConnection("127.0.0.1", t.PROXY_SERVER.server_address[1], timeout=10)
    body = request_bytes(NATIVE_MODEL, stream) if method == "POST" else None
    conn.request(method, path, body=body, headers={"Content-Type": "application/json"})
    resp = conn.getresponse()
    raw = resp.read().decode()
    conn.close()
    return resp.status, raw


def parse_sse(raw):
    """Return (content, finish_reason, errors) from an SSE body."""
    content, finish, errors = "", None, []
    for line in raw.splitlines():
        if not line.startswith("data: {"):
            continue
        evt = json.loads(line[6:])
        if "error" in evt:
            errors.append(evt["error"])
            continue
        for choice in evt.get("choices") or []:
            content += choice.get("delta", {}).get("content") or ""
            finish = choice.get("finish_reason") or finish
    return content, finish, errors


def raw_request(model):
    """Open a raw socket to the proxy and send a streaming chat request on it."""
    sock = socket.create_connection(("127.0.0.1", t.PROXY_SERVER.server_address[1]), timeout=10)
    body = request_bytes(model)
    sock.sendall(
        b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
        b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
    )
    return sock


_in_flight = [0]
_in_flight_cond = threading.Condition()
_original_forward = proxy.Proxy.forward


def _counted_forward(handler):
    with _in_flight_cond:
        _in_flight[0] += 1
    try:
        _original_forward(handler)
    finally:
        with _in_flight_cond:
            _in_flight[0] -= 1
            _in_flight_cond.notify_all()


proxy.Proxy.forward = _counted_forward


class ReliabilityTest(unittest.TestCase):
    def setUp(self):
        # Earlier requests record their usage row after the reply; let them finish first.
        with _in_flight_cond:
            _in_flight_cond.wait_for(lambda: _in_flight[0] == 0, timeout=5)
        t.FakeUpstream.requests = []
        self.rows = []
        self._patch(proxy, "record_usage", self.rows.append)
        self._patch(proxy.Proxy, "pause", lambda handler, seconds: None)
        self.addCleanup(self._clear_cooldowns)

    def _patch(self, obj, name, value):
        old = getattr(obj, name)
        setattr(obj, name, value)
        self.addCleanup(setattr, obj, name, old)

    @staticmethod
    def _clear_cooldowns():
        proxy._global_cooldown_until = 0.0
        proxy._model_cooldown_until.clear()

    def script(self, *steps):
        """Serve each upstream request with the next step; the last one repeats."""
        steps = list(steps)

        def do_POST(h):
            body = json.loads(h.rfile.read(int(h.headers["Content-Length"])))
            t.FakeUpstream.requests.append(body)
            step = steps.pop(0) if len(steps) > 1 else steps[0]
            try:
                step(h, body)
            except ConnectionError:
                pass
        self._patch(t.FakeUpstream, "do_POST", do_POST)

    def wait_row(self, seconds=5.0):
        end = time.monotonic() + seconds
        while not self.rows and time.monotonic() < end:
            time.sleep(0.02)
        self.assertTrue(self.rows, "no usage row recorded")
        return self.rows[-1]


class UpstreamResetTests(ReliabilityTest):
    def test_reset_after_text_ends_with_error(self):
        def run(h, body):
            sse_head(h)
            text_events(h, "Here is a long partial answer that the upstream will cut off")
            reset(h)
        self.script(run)
        errors = []
        content, calls, finish = t.call_proxy("unused", errors=errors)
        self.assertTrue(content.startswith("Here is a long"))
        self.assertIsNone(finish)
        self.assertEqual(errors[0]["type"], "upstream_stream_broken")
        self.assertEqual(len(t.FakeUpstream.requests), 1)
        self.assertEqual(self.wait_row()[2], "stream-broken")

    def test_reset_before_anything_sent_is_retried(self):
        def broken(h, body):
            sse_head(h)
            text_events(h, '<tool_call>{"name": "read_file", "argum')
            reset(h)

        def good(h, body):
            sse_head(h)
            text_events(h, TOOL_CALL)
            done(h)
        self.script(broken, good)
        content, calls, finish = t.call_proxy("unused")
        self.assertEqual(len(t.FakeUpstream.requests), 2)
        self.assertEqual(json.loads(calls[0]["arguments"]), {"filePath": "/a"})
        self.assertEqual(finish, "tool_calls")

    def test_client_disconnect_is_client_closed(self):
        def slow(h, body):
            sse_head(h)
            for _ in range(100):
                text_events(h, "more words ")
                time.sleep(0.02)
            done(h)
        self.script(slow)
        sock = raw_request("gemini-3.8-flash")
        got = b""
        while b"data:" not in got:
            got += sock.recv(4096)
        sock.close()
        self.assertEqual(self.wait_row()[2], "client-closed")


class EmptyAnswerTests(ReliabilityTest):
    def test_assist_empty_answer_is_retried(self):
        self.script(empty(), answer("Hello there"))
        content, calls, finish = t.call_proxy("unused")
        self.assertEqual(content, "Hello there")
        self.assertEqual(finish, "stop")
        self.assertEqual(len(t.FakeUpstream.requests), 2)

    def test_assist_empty_answer_passes_through_after_retries(self):
        self.script(empty())
        content, calls, finish = t.call_proxy("unused")
        self.assertEqual((content, calls, finish), ("", [], "stop"))
        self.assertEqual(len(t.FakeUpstream.requests), 1 + proxy.EMPTY_RETRIES)
        self.assertEqual(self.wait_row()[2], "no-choices")

    def test_rate_limited_empty_does_not_use_empty_retries(self):
        self._patch(proxy, "EMPTY_RETRIES", 0)
        self.script(empty({"error": {"message": "rate limit exceeded"}}), answer("ok then"))
        content, _, _ = t.call_proxy("unused")
        self.assertEqual(content, "ok then")
        self.assertEqual(len(t.FakeUpstream.requests), 2)

    def test_native_empty_answer_is_retried(self):
        self.script(empty(), answer("Hello there"))
        status, raw = call_native()
        content, finish, errors = parse_sse(raw)
        self.assertEqual((status, content, errors), (200, "Hello there", []))
        self.assertEqual(len(t.FakeUpstream.requests), 2)

    def test_native_empty_answer_passes_through_after_retries(self):
        self.script(empty())
        status, raw = call_native()
        self.assertEqual(status, 200)
        self.assertIn('"choices": []', raw)
        self.assertIn("[DONE]", raw)
        self.assertEqual(len(t.FakeUpstream.requests), 1 + proxy.EMPTY_RETRIES)
        self.assertEqual(self.wait_row()[2], "no-choices")


class NativeStreamTests(ReliabilityTest):
    def test_native_stream_passes_through(self):
        self.script(answer("Plain native answer", usage={"prompt_tokens": 11, "completion_tokens": 3}))
        status, raw = call_native()
        content, finish, errors = parse_sse(raw)
        self.assertEqual((status, content, errors), (200, "Plain native answer", []))
        self.assertEqual(self.wait_row()[3:5], (11, 3))

    def test_native_break_before_first_choice_is_retried(self):
        def broken(h, body):
            sse_head(h)
            chunk(h, b": keep-alive\n\n")
            reset(h)
        self.script(broken, answer("second try"))
        status, raw = call_native()
        self.assertEqual(parse_sse(raw)[0], "second try")
        self.assertEqual(len(t.FakeUpstream.requests), 2)

    def test_native_break_after_data_ends_with_error(self):
        def broken(h, body):
            sse_head(h)
            text_events(h, "partial native answer")
            chunk(h, b'data: {"choices": [{"index": 0, "del')  # cut mid-event
            reset(h)
        self.script(broken)
        status, raw = call_native()
        content, finish, errors = parse_sse(raw)
        self.assertEqual(content, "partial native answer")
        self.assertIsNone(finish)
        self.assertEqual(errors[0]["type"], "upstream_stream_broken")
        self.assertEqual(len(t.FakeUpstream.requests), 1)
        self.assertEqual(self.wait_row()[2], "stream-broken")

    def test_native_eof_without_done_counts_as_broken(self):
        def cut(h, body):
            sse_head(h)
            text_events(h, "no ending here")
            h.wfile.write(b"0\r\n\r\n")  # a clean HTTP end, but no [DONE] or finish_reason
            h.wfile.flush()
        self.script(cut)
        content, finish, errors = parse_sse(call_native()[1])
        self.assertEqual(content, "no ending here")
        self.assertIsNone(finish)
        self.assertEqual(errors[0]["type"], "upstream_stream_broken")

    def test_native_json_response_passes_through(self):
        t.FakeUpstream.replies = ["native json"]
        status, raw = call_native(stream=False)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["choices"][0]["message"]["content"], "native json")

    def test_get_models_passes_through(self):
        data = json.dumps({"data": [{"id": NATIVE_MODEL}]}).encode()

        def do_GET(h):
            h.send_response(200)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", str(len(data)))
            h.end_headers()
            h.wfile.write(data)
        t.FakeUpstream.do_GET = do_GET
        self.addCleanup(delattr, t.FakeUpstream, "do_GET")
        for _ in range(2):  # the second call reuses the pooled upstream connection
            status, raw = call_native(method="GET", path="/v1/models")
            self.assertEqual((status, raw), (200, data.decode()))


class CancellationTests(ReliabilityTest):
    def _cancel_while(self, step_before_wait, model):
        closed = threading.Event()

        def stall(h, body):
            step_before_wait(h)
            if wait_for_close(h):
                closed.set()
        self.script(stall)
        sock = raw_request(model)
        time.sleep(0.3)
        started = time.monotonic()
        sock.close()
        self.assertTrue(closed.wait(3), "upstream request kept running after VS Code hung up")
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(len(t.FakeUpstream.requests), 1)
        return self.wait_row()

    def test_cancel_while_waiting_for_headers(self):
        row = self._cancel_while(lambda h: None, NATIVE_MODEL)
        self.assertEqual(row[2], "cancelled")

    def test_cancel_while_buffering_a_tool_call(self):
        def partial_tool_call(h):
            sse_head(h)
            text_events(h, '<tool_call>{"name": "read_file", "arguments": {"file')
        row = self._cancel_while(partial_tool_call, "gemini-3.8-flash")
        self.assertEqual(row[2], "cancelled")


class UsageTests(ReliabilityTest):
    def test_usage_after_tool_call_is_recorded(self):
        def run(h, body):
            sse_head(h)
            text_events(h, TOOL_CALL + " Now I will wait for the result.")
            event(h, {"choices": [], "usage": {"prompt_tokens": 1234, "completion_tokens": 56}})
            done(h)
        self.script(run)
        _, calls, finish = t.call_proxy("unused")
        self.assertEqual((len(calls), finish), (1, "tool_calls"))
        self.assertEqual(self.wait_row()[3:5], (1234, 56))

    def test_usage_drain_does_not_hold_the_client(self):
        self._patch(proxy, "USAGE_DRAIN_SECONDS", 0.3)
        release = threading.Event()
        self.addCleanup(release.set)

        def run(h, body):
            sse_head(h)
            text_events(h, TOOL_CALL + " Now I will wait for the result.")
            release.wait(5)  # usage never arrives in time
            done(h)
        self.script(run)
        started = time.monotonic()
        _, calls, finish = t.call_proxy("unused")
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual((len(calls), finish), (1, "tool_calls"))
        row = self.wait_row()
        self.assertEqual(row[2], "200")
        self.assertEqual(row[3], row[5])  # fell back to the estimate

    def test_usage_drain_does_not_delay_next_request(self):
        self._patch(proxy, "USAGE_DRAIN_SECONDS", 5)
        release = threading.Event()
        self.addCleanup(release.set)

        def stalled(h, body):
            sse_head(h)
            text_events(h, TOOL_CALL + " Now I will wait for the result.")
            release.wait(5)

        self.script(stalled, answer("next answer"))
        conn = http.client.HTTPConnection("127.0.0.1", t.PROXY_SERVER.server_address[1], timeout=10)
        self.addCleanup(conn.close)
        started = time.monotonic()
        for _ in range(2):  # both on the same keep-alive connection
            conn.request("POST", "/v1/chat/completions", body=request_bytes("gemini-3.8-flash"),
                         headers={"Content-Type": "application/json"})
            raw = conn.getresponse().read().decode()
        self.assertEqual(parse_sse(raw)[0], "next answer")
        self.assertLess(time.monotonic() - started, 2)

    def test_estimate_ignores_base64_images(self):
        image = "data:image/png;base64," + "A" * 400000
        body = json.dumps({"messages": [{"role": "user", "content": [
            {"type": "text", "text": "what is this"},
            {"type": "image_url", "image_url": {"url": image}}]}]}).encode()
        est = proxy.estimate_tokens(body)
        self.assertLess(est, 100 + proxy.IMAGE_TOKEN_ALLOWANCE)
        self.assertGreaterEqual(est, proxy.IMAGE_TOKEN_ALLOWANCE)
        self.assertEqual(proxy.estimate_tokens(b"x" * 400), 100)


if __name__ == "__main__":
    unittest.main()
