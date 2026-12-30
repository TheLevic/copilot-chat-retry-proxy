"""The supervisor that replaces systemd on Windows: settings, single instance, restarts."""
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import supervise  # noqa: E402

# Stands in for the proxy: serves its PID on the port that settings.env gives it.
FAKE_PROXY = """
import os, socket
s = socket.socket()
if os.name != "nt":
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", int(os.environ["PORT"])))
s.listen(5)
while True:
    c, _ = s.accept()
    c.sendall(str(os.getpid()).encode())
    c.close()
"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def ask_pid(port: int):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2) as s:
            return int(s.recv(64) or 0) or None
    except (OSError, ValueError):
        return None


def wait_for(check, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out")


class LoadSettingsTest(unittest.TestCase):
    def load(self, data: bytes) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "settings.env")
            with open(path, "wb") as f:
                f.write(data)
            return supervise.load_settings(path)

    def test_reads_values_comments_and_quotes(self):
        self.assertEqual(
            self.load(b"# note\n; note\n\nPORT=9000\n A = b=c \nQ=\"x y\"\nEMPTY=\nnot a setting\n=x\n"),
            {"PORT": "9000", "A": "b=c", "Q": "x y", "EMPTY": ""},
        )

    def test_reads_a_file_saved_by_notepad(self):
        self.assertEqual(
            self.load(b"\xef\xbb\xbfPORT=9000\r\nSSL_CERT_FILE=C:\\certs\\new.pem\r\n"),
            {"PORT": "9000", "SSL_CERT_FILE": "C:\\certs\\new.pem"},
        )

    def test_missing_file_means_no_settings(self):
        self.assertEqual(supervise.load_settings(os.path.join("no", "such", "file")), {})


class RestartLimitTest(unittest.TestCase):
    def run_exits(self, seconds_between):
        now, notes, sleeps = [0.0], [], []

        def sleep(seconds):
            sleeps.append(seconds)
            now[0] += seconds_between
            if len(sleeps) == 8:
                raise KeyboardInterrupt

        command = [sys.executable, "-c", "import sys; sys.exit('port is taken')"]
        try:
            code = supervise.supervise(
                command, dict(os.environ), notes.append, sleep=sleep, clock=lambda: now[0])
        except KeyboardInterrupt:
            code = None
        return code, sleeps, notes

    def test_gives_up_on_a_proxy_that_keeps_failing_and_logs_why(self):
        code, sleeps, notes = self.run_exits(seconds_between=2)
        self.assertEqual(code, 1)
        self.assertEqual(sleeps, [supervise.RESTART_DELAY] * 4)
        self.assertIn("port is taken", notes[0])
        self.assertIn("giving up", notes[-1])

    def test_keeps_restarting_after_occasional_crashes(self):
        code, sleeps, _ = self.run_exits(seconds_between=60)
        self.assertIsNone(code)
        self.assertEqual(len(sleeps), 8)


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = os.path.join(tmp.name, "state dir")  # a space, as in many Windows paths
        self.port = free_port()
        self.script = os.path.join(tmp.name, "fake_proxy.py")
        self.settings = os.path.join(tmp.name, "settings.env")
        with open(self.script, "w") as f:
            f.write(FAKE_PROXY)
        with open(self.settings, "w") as f:
            f.write(f"PORT={self.port}\n")

    def start(self):
        process = subprocess.Popen([
            sys.executable, supervise.__file__, "--state-dir", self.state,
            "--settings", self.settings, "--script", self.script,
        ])

        def cleanup():
            if process.poll() is None:
                process.terminate()
            process.wait(10)
        self.addCleanup(cleanup)
        return process

    def test_stop_also_ends_a_supervisor_that_was_waiting_to_start(self):
        self.start()
        self.start()
        wait_for(lambda: ask_pid(self.port))
        self.assertTrue(supervise.stop(self.state))
        time.sleep(1.5)
        self.assertIsNone(supervise.running_pid(self.state))
        self.assertIsNone(ask_pid(self.port))

    def test_restart_single_instance_and_stop(self):
        self.assertIsNone(supervise.running_pid(self.state))
        self.assertFalse(supervise.stop(self.state))

        first = self.start()
        child = wait_for(lambda: ask_pid(self.port))
        self.assertEqual(supervise.running_pid(self.state), first.pid)

        # A second supervisor leaves at once and disturbs nothing.
        self.assertEqual(self.start().wait(15), 0)
        self.assertEqual(ask_pid(self.port), child)

        # A killed proxy comes back as a new process.
        os.kill(child, 9 if os.name != "nt" else 15)
        wait_for(lambda: ask_pid(self.port) not in (None, child))

        # Stopping the supervisor takes the proxy with it.
        self.assertTrue(supervise.stop(self.state))
        first.wait(10)
        wait_for(lambda: ask_pid(self.port) is None)
        self.assertIsNone(supervise.running_pid(self.state))


if __name__ == "__main__":
    unittest.main()
