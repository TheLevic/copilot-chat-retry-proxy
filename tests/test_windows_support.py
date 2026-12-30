"""Behaviour that differs on Windows. Most of it is simulated, so it runs on every platform."""
import http.client
import json
import os
import socket
import ssl
import tempfile
import threading
import time
import unittest
from unittest import mock

import tests.test_proxy as t

proxy = t.proxy


def tool_block(arguments: str, name: str = "read_file") -> str:
    """A <tool_call> whose arguments are raw text, exactly as a model would write them."""
    return '<tool_call>{"name": "%s", "arguments": %s}</tool_call>' % (name, arguments)


def parse_args(arguments: str, name: str = "read_file"):
    calls = proxy.parse_tool_calls(tool_block(arguments, name), {name})
    return (json.loads(calls[0]["function"]["arguments"]) if calls else None), calls.failures


class WindowsPathTest(unittest.TestCase):
    def test_unescaped_paths_are_not_corrupted(self):
        for path in (
            r"C:\Users\me\new\test.py", r"C:\new\test.py", r"C:\repo\build\foo.py",
            r"c:\users\x\readme.md", "C:\\src\\", r"\\server\share\new\file.txt",
        ):
            for key in ("filePath", "path", "dirPath", "includeFile"):
                with self.subTest(path=path, key=key):
                    args, failures = parse_args('{"%s": "%s"}' % (key, path))
                    self.assertEqual((args, failures), ({key: path}, []))

    def test_correct_json_is_left_alone(self):
        for value in (
            r"C:\Users\me\new\test.py", r"\\server\share\new", "/home/me/new/test.py",
            "C:/Users/me/test.py", "src/new\ttab",
        ):
            with self.subTest(value=value):
                args, _ = parse_args(json.dumps({"filePath": value}))
                self.assertEqual(args, {"filePath": value})

    def test_path_lists_and_string_arguments(self):
        args, _ = parse_args(r'{"filePaths": ["C:\new\a.py", "C:\\ok\\b.py"]}')
        self.assertEqual(args, {"filePaths": [r"C:\new\a.py", r"C:\ok\b.py"]})
        args, _ = parse_args(json.dumps(r'{"filePath": "C:\new\a.py"}'))
        self.assertEqual(args, {"filePath": r"C:\new\a.py"})

    def test_file_content_keeps_its_escapes(self):
        content = "Q:\nWhat?\tA:\nC:\\new"
        args, _ = parse_args(json.dumps({"filePath": r"C:\new.txt", "content": content}))
        self.assertEqual(args["content"], content)

    def test_ambiguous_command_is_asked_again_on_windows(self):
        raw = r'{"command": "cd C:\repo\nnpm test"}'
        with mock.patch.object(proxy, "ON_WINDOWS", True):
            args, failures = parse_args(raw, "run_in_terminal")
            self.assertIsNone(args)
            self.assertIn("backslash", failures[0][0])
            for command in ("cd C:\\repo\nnpm test", 'dir "C:\\"', "echo done:\\n"):
                args, failures = parse_args(json.dumps({"command": command}), "run_in_terminal")
                self.assertEqual((args, failures), ({"command": command}, []))


class LoggingTest(unittest.TestCase):
    def test_rows_are_written_whatever_the_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "usage.csv")
            with mock.patch.object(proxy, "USAGE_LOG", path):
                proxy.record_usage(("now", "model-\u2192-\ud83d", 200))
            with open(path, encoding="utf-8") as f:
                self.assertIn("model-\u2192-", f.read())

    def test_aborted_client_still_gets_a_usage_row(self):
        # Windows reports a client that hung up as ConnectionAbortedError (WinError 10053).
        rows = []
        original = proxy.Proxy.send_response

        def aborted(handler, *args, **kwargs):
            original(handler, *args, **kwargs)
            raise ConnectionAbortedError(10053, "aborted")

        t.FakeUpstream.replies = ["hello"]
        with mock.patch.object(proxy.Proxy, "send_response", aborted), \
                mock.patch.object(proxy, "record_usage", rows.append):
            conn = http.client.HTTPConnection("127.0.0.1", t.PROXY_SERVER.server_address[1], timeout=10)
            conn.request("POST", "/v1/chat/completions", body=json.dumps({
                "model": "gemini-4-neon", "stream": False, "tools": [t.READ_TOOL],
                "messages": [{"role": "user", "content": "hi"}]}))
            with self.assertRaises((http.client.HTTPException, OSError)):
                conn.getresponse()
            conn.close()
            deadline = time.monotonic() + 5
            while not rows and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertEqual(len(rows), 1)


class ServerTest(unittest.TestCase):
    def test_second_instance_cannot_share_the_port(self):
        first = proxy.ProxyServer(("127.0.0.1", 0), proxy.Proxy)
        self.addCleanup(first.server_close)
        with self.assertRaises(OSError):
            proxy.ProxyServer(first.server_address, proxy.Proxy).server_close()

    def test_health_check_is_answered_locally(self):
        t.FakeUpstream.requests = []
        conn = http.client.HTTPConnection("127.0.0.1", t.PROXY_SERVER.server_address[1], timeout=10)
        conn.request("GET", "/healthz")
        health = json.loads(conn.getresponse().read())
        conn.close()
        self.assertEqual((health["service"], health["version"], health["pid"]),
                         ("copilot-retry-proxy", proxy.VERSION, os.getpid()))
        self.assertEqual(t.FakeUpstream.requests, [])


class CancelTest(unittest.TestCase):
    def test_blocked_read_ends_even_if_shutdown_does_not_wake_it(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            pool = proxy.UpstreamPool(f"http://127.0.0.1:{listener.getsockname()[1]}", timeout=30)
            conn = pool.get_conn()
            conn.request("GET", "/")
            silent_upstream, _ = listener.accept()
            self.addCleanup(silent_upstream.close)
            self.addCleanup(conn.close)
            # As on Windows: shutting down from another thread doesn't end the read.
            timer = threading.Timer(0.3, setattr, (conn, "cancelled", True))
            timer.start()
            started = time.monotonic()
            with self.assertRaises(ConnectionAbortedError):
                conn.getresponse()
            self.assertLess(time.monotonic() - started, 5)

    def test_silent_upstream_still_times_out(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            pool = proxy.UpstreamPool(f"http://127.0.0.1:{listener.getsockname()[1]}", timeout=0.5)
            conn = pool.get_conn()
            self.addCleanup(conn.close)
            conn.request("GET", "/")
            with self.assertRaises(socket.timeout):
                conn.getresponse()


class OutboundProxyTest(unittest.TestCase):
    def via(self, proxies, bypass=False):
        pool = proxy.UpstreamPool("https://api.example.test")
        with mock.patch("urllib.request.getproxies", return_value=proxies), \
                mock.patch("urllib.request.proxy_bypass", return_value=bypass):
            return pool.outbound_proxy()

    def test_which_proxy_is_used(self):
        self.assertIsNone(self.via({}))
        self.assertIsNone(self.via({"https": "http://proxy.test:8080"}, bypass=True))
        self.assertIsNone(self.via({"https": "socks5://proxy.test:1080"}))
        self.assertEqual(self.via({"https": "http://proxy.test:8080"}), ("proxy.test", 8080, {}))
        self.assertEqual(self.via({"https": "proxy.test:8080"}), ("proxy.test", 8080, {}))
        self.assertEqual(
            self.via({"https": "http://me:p%40ss@proxy.test:8080"})[2],
            {"Proxy-Authorization": "Basic bWU6cEBzcw=="})

    def test_request_is_tunnelled_through_the_proxy(self):
        seen = []
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)

            def serve():
                client, _ = listener.accept()
                with client:
                    seen.append(client.recv(4096).split(b"\r\n")[0])
                    client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            url = f"http://127.0.0.1:{listener.getsockname()[1]}"
            pool = proxy.UpstreamPool("https://api.example.test", timeout=5)
            with mock.patch("urllib.request.getproxies", return_value={"https": url}), \
                    mock.patch("urllib.request.proxy_bypass", return_value=False):
                conn = pool.get_conn()
            with self.assertRaises(OSError):  # our fake proxy refuses the tunnel
                conn.request("GET", "/")
            conn.close()
            thread.join(5)
        self.assertTrue(seen[0].startswith(b"CONNECT api.example.test:443 "), seen)


class CertificateTest(unittest.TestCase):
    def test_help_names_the_setting_that_fixes_it(self):
        for reason, setting in (
            ("Basic Constraints of CA cert not marked critical", "TLS_STRICT=0"),
            ("Missing Authority Key Identifier", "TLS_STRICT=0"),
            ("unable to get local issuer certificate", "SSL_CERT_FILE"),
        ):
            error = ssl.SSLCertVerificationError(1, "failed")
            error.verify_message = reason
            self.assertIn(setting, proxy.certificate_help(error))

    def test_bad_certificate_is_reported_without_retrying(self):
        error = ssl.SSLCertVerificationError(1, "failed")
        error.verify_message = "unable to get local issuer certificate"
        attempts = []

        def fail(*args, **kwargs):
            attempts.append(args)
            raise error

        with mock.patch.object(http.client.HTTPConnection, "connect", fail), \
                mock.patch.object(proxy.POOL, "pool", []):  # no reused connection
            sock = socket.create_connection(("127.0.0.1", t.PROXY_SERVER.server_address[1]), timeout=10)
            with sock:
                body = json.dumps({"model": "m", "messages": []}).encode()
                sock.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nConnection: close\r\n"
                             b"Content-Length: %d\r\n\r\n%s" % (len(body), body))
                reply = b"".join(iter(lambda: sock.recv(4096), b""))
        self.assertIn(b"502", reply.split(b"\r\n")[0])
        self.assertIn(b"SSL_CERT_FILE", reply)
        self.assertEqual(len(attempts), 1)

    def test_relaxed_mode_still_verifies(self):
        with mock.patch.object(proxy, "TLS_STRICT", False):
            context = proxy.UpstreamPool("https://api.example.test").ssl_ctx
        self.assertFalse(context.verify_flags & ssl.VERIFY_X509_STRICT)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)


if __name__ == "__main__":
    unittest.main()
