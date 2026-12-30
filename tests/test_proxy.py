"""Standard-library tests for the Assist tool-emulation lane. Run: python3 -m unittest"""
import http.client
import json
import os
import socket
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


UPSTREAM_PORT = _free_port()
os.environ.update({
    "UPSTREAM": f"http://127.0.0.1:{UPSTREAM_PORT}",
    "LOG_FILE": "", "USAGE_LOG": "", "TIMING_LOG": "",
    "TOKEN_BUDGET": "0", "RPM_BUDGET": "0",
})
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import copilot_retry_proxy as proxy  # noqa: E402

proxy.log = lambda msg: None


BREAK = "<<BREAK>>"  # in a fake reply: the upstream connection dies at this point


class FakeUpstream(BaseHTTPRequestHandler):
    """Streams the next reply in small pieces, like a real model, or returns it as JSON."""
    protocol_version = "HTTP/1.1"
    replies = [""]
    requests = []

    @classmethod
    def next_reply(cls) -> str:
        return cls.replies.pop(0) if len(cls.replies) > 1 else cls.replies[0]

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeUpstream.requests.append(body)
        reply_text = FakeUpstream.next_reply()
        if not body.get("stream"):
            data = json.dumps({
                "id": "x", "model": body["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": reply_text},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            text, broken = reply_text, BREAK in reply_text
            text = text.split(BREAK)[0]
            for i in range(0, len(text), 5):
                evt = {"model": body["model"], "choices": [{"index": 0, "delta": {"content": text[i:i + 5]}}]}
                self._chunk(f"data: {json.dumps(evt)}\n\n".encode())
            if broken:  # die mid-stream without ending the chunked body
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            self._chunk(b"data: [DONE]\n\n")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except ConnectionError:
            pass  # the proxy stops reading once the tool calls are complete

    def _chunk(self, data: bytes):
        self.wfile.write(b"%X\r\n%s\r\n" % (len(data), data))
        self.wfile.flush()

    def log_message(self, *args):
        pass


def _serve(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


UPSTREAM_SERVER = _serve(ThreadingHTTPServer(("127.0.0.1", UPSTREAM_PORT), FakeUpstream))
PROXY_SERVER = _serve(proxy.ProxyServer(("127.0.0.1", 0), proxy.Proxy))

READ_TOOL = {"type": "function", "function": {
    "name": "read_file", "description": "Read a file",
    "parameters": {"type": "object", "properties": {"filePath": {"type": "string"}}},
}}


def call_proxy(reply_text, stream: bool = True, tools=(READ_TOOL,), errors=None):
    """Send one Assist request through the proxy; return (content, tool_calls, finish_reason).

    Error events in the stream are appended to `errors` when a list is given."""
    FakeUpstream.replies = list(reply_text) if isinstance(reply_text, list) else [reply_text]
    FakeUpstream.requests = []
    conn = http.client.HTTPConnection("127.0.0.1", PROXY_SERVER.server_address[1], timeout=10)
    conn.request("POST", "/v1/chat/completions", body=json.dumps({
        "model": "gemini-3.8-flash", "stream": stream,
        "messages": [{"role": "user", "content": "read the files"}], "tools": list(tools),
    }), headers={"Content-Type": "application/json"})
    resp = conn.getresponse()
    raw = resp.read().decode()
    conn.close()
    if not stream:
        choice = json.loads(raw)["choices"][0]
        return choice["message"]["content"], choice["message"].get("tool_calls", []), choice["finish_reason"]
    content, calls, finish = "", {}, None
    for line in raw.splitlines():
        if not line.startswith("data: {"):
            continue
        evt = json.loads(line[6:])
        if "error" in evt:
            if errors is not None:
                errors.append(evt["error"])
            continue
        choice = evt["choices"][0]
        delta = choice["delta"]
        content += delta.get("content") or ""
        for tc in delta.get("tool_calls") or []:
            entry = calls.setdefault(tc["index"], {"name": "", "arguments": ""})
            entry["name"] += tc.get("function", {}).get("name", "")
            entry["arguments"] += tc.get("function", {}).get("arguments", "")
        finish = choice["finish_reason"] or finish
    return content, [calls[i] for i in sorted(calls)], finish


class StreamTests(unittest.TestCase):
    def test_parallel_tool_calls_are_all_returned(self):
        content, calls, finish = call_proxy(
            'Reading both. <tool_call>{"name": "read_file", "arguments": {"filePath": "/a"}}</tool_call>\n'
            '<tool_call>{"name": "read_file", "arguments": {"filePath": "/b"}}</tool_call>'
        )
        self.assertEqual(content.strip(), "Reading both.")
        self.assertEqual([json.loads(c["arguments"])["filePath"] for c in calls], ["/a", "/b"])
        self.assertEqual(finish, "tool_calls")

    def test_malformed_tool_call_is_re_asked_once(self):
        bad = '<tool_call>{"name": "read_file", "arguments": {"filePath": "/a" if False else "/b"}}</tool_call>'
        good = '<tool_call>{"name": "read_file", "arguments": {"filePath": "/b"}}</tool_call>'
        content, calls, finish = call_proxy(["Reading it. " + bad, good])
        self.assertEqual(content.strip(), "Reading it.")
        self.assertEqual(json.loads(calls[0]["arguments"]), {"filePath": "/b"})
        self.assertEqual(finish, "tool_calls")
        self.assertEqual(len(FakeUpstream.requests), 2)
        self.assertIn("<tool_call_error>", FakeUpstream.requests[1]["messages"][0]["content"])

    def test_malformed_tool_call_is_never_shown(self):
        bad = 'Let me read it. <tool_call>{"name": "read_file", "arguments": {"filePath": "/x" "oops": }</tool_call>'
        content, calls, finish = call_proxy([bad, bad])
        self.assertEqual(calls, [])
        self.assertNotIn("<tool_call>", content)
        self.assertTrue(content.startswith("Let me read it."))
        self.assertIn(proxy.UNPARSED_TOOL_CALL_NOTICE, content)
        self.assertEqual(finish, "stop")
        self.assertEqual(len(FakeUpstream.requests), 2)

    def test_invented_tool_output_after_call_is_dropped(self):
        content, calls, _ = call_proxy(
            '<tool_call>{"name": "read_file", "arguments": {"filePath": "/a"}}</tool_call>\n'
            '<tool_output id="1">fake file contents</tool_output> The file says hi.'
        )
        self.assertEqual(content, "")
        self.assertEqual(len(calls), 1)

    def test_thought_blocks_are_hidden(self):
        content, calls, finish = call_proxy("<thought>plan the answer</thought>Here is the answer.")
        self.assertEqual(content, "Here is the answer.")
        self.assertEqual(calls, [])
        self.assertEqual(finish, "stop")

    def test_plain_text_streams_unchanged(self):
        text = "Use [brackets] and <angle> text freely; nothing here is a tool call. " * 5
        content, calls, _ = call_proxy(text)
        self.assertEqual(content, text)
        self.assertEqual(calls, [])

    def test_unary_response_gets_parallel_tool_calls(self):
        content, calls, finish = call_proxy(
            '<tool_call>{"name": "read_file", "arguments": {"filePath": "/a"}}</tool_call>'
            '<tool_call>{"name": "read_file", "arguments": {"filePath": "/b"}}</tool_call>',
            stream=False,
        )
        self.assertEqual(content, "")
        self.assertEqual(len(calls), 2)
        self.assertEqual(finish, "tool_calls")

    def test_stream_broken_before_output_is_retried(self):
        content, calls, finish = call_proxy([
            '<tool_call>{"name": "read_file", "argum' + BREAK,
            '<tool_call>{"name": "read_file", "arguments": {"filePath": "/a"}}</tool_call>',
        ])
        self.assertEqual(len(FakeUpstream.requests), 2)
        self.assertEqual([json.loads(c["arguments"])["filePath"] for c in calls], ["/a"])
        self.assertEqual(finish, "tool_calls")

    def test_stream_broken_after_output_ends_with_error(self):
        errors = []
        content, calls, finish = call_proxy("Here is a long answer that gets cut" + BREAK, errors=errors)
        self.assertTrue(content.startswith("Here is"))
        self.assertIsNone(finish)  # never looks like a finished answer
        self.assertEqual(errors[0]["type"], "upstream_stream_broken")
        self.assertEqual(len(FakeUpstream.requests), 1)

    def test_tool_without_description_does_not_crash(self):
        bare = {"type": "function", "function": {"name": "list_dir", "parameters": {
            "type": "object", "properties": {"path": {"type": "string", "description": "  "}}}}}
        content, _, _ = call_proxy("ok", tools=(READ_TOOL, bare))
        self.assertEqual(content, "ok")


class ParsingTests(unittest.TestCase):
    def test_thought_filter_matches_batch_stripping_at_every_split(self):
        samples = [
            "a<thought>x</thought>b",
            "<thought>unfinished",
            "x<thought a='1'>y<thought>z</thought>w</thought>v",
            "less < than and <th not a tag",
            "</thought>stray close",
        ]
        for text in samples:
            for cut in range(len(text) + 1):
                f = proxy.ThoughtFilter()
                f.feed(text[:cut])
                f.feed(text[cut:])
                self.assertEqual(f.finish(), proxy.strip_thought_blocks(text), (text, cut))

    def test_mimicked_marker_is_rescued(self):
        _, calls = proxy.extract_tool_calls(
            '[Executed tool `read_file` with arguments: {"filePath": "/a"}]', {"read_file"})
        self.assertEqual(calls[0]["function"]["name"], "read_file")

    def test_truncated_tool_call_is_parsed(self):
        _, calls = proxy.extract_tool_calls(
            '<tool_call>{"name": "read_file", "arguments": {"filePath": "/a"}}', {"read_file"})
        self.assertEqual(len(calls), 1)

    def test_protocol_output_complete(self):
        done = proxy.protocol_output_complete
        self.assertFalse(done('<tool_call>{"name": "a"'))
        self.assertFalse(done('<tool_call>{}</tool_call>\n'))
        self.assertFalse(done('<tool_call>{}</tool_call>\n<tool_'))
        self.assertFalse(done('<tool_call>{}</tool_call><tool_call>{"na'))
        self.assertTrue(done('<tool_call>{}</tool_call> Now I will wait.'))
        self.assertTrue(done('</assistant_turn>'))


class PromptTests(unittest.TestCase):
    @staticmethod
    def _prompt(messages):
        body = json.dumps({"model": "gemini-3.8-flash", "messages": messages, "tools": [READ_TOOL]}).encode()
        out, is_assist, _, _ = proxy.transform_assist_request(body)
        assert is_assist
        return json.loads(out)["messages"][0]["content"]

    def test_prompt_prefix_is_stable_between_tool_steps(self):
        def step(n):
            msgs = [{"role": "user", "content": "read files"}]
            for i in range(n):
                msgs.append({"role": "assistant", "content": "", "tool_calls": [{
                    "id": f"c{i}", "type": "function",
                    "function": {"name": "read_file", "arguments": json.dumps({"filePath": f"/f{i}"})}}]})
                msgs.append({"role": "tool", "tool_call_id": f"c{i}", "content": f"contents {i}"})
            return self._prompt(msgs)

        first, second = step(1), step(2)
        stable = first[: first.index("</tool_output>") + len("</tool_output>")]
        self.assertTrue(second.startswith(stable))
        self.assertGreater(second.rindex("<already_executed_tool_calls>"), second.rindex("</tool_execution_history>"))

    def test_prompt_allows_batched_calls(self):
        self.assertIn("BATCH independent calls", self._prompt([{"role": "user", "content": "hi"}]))


if __name__ == "__main__":
    unittest.main()
