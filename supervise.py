#!/usr/bin/env python3
"""
Keeps the proxy running where systemd can't: on Windows, and in Linux logins without a
user systemd. Loads settings.env, starts the proxy with no window, and restarts it if it
exits. install.py sets this up; to run it by hand:

    python supervise.py --state-dir DIR [--settings FILE]
"""
import argparse
import collections
import os
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PROXY_SCRIPT = os.path.join(HERE, "copilot_retry_proxy.py")

# The same limits as copilot-retry-proxy.service: restart after 2s, and stop trying after
# 5 exits in 30s, which means a bad setting or a port that's already taken.
RESTART_DELAY = 2.0
MAX_FAST_EXITS = 5
FAST_EXIT_WINDOW = 30.0
LOG_MAX_BYTES = 1_000_000
LOCK_RETRY_SECONDS = 0.2


def load_settings(path: str) -> dict:
    """Read KEY=VALUE lines, the part of systemd's EnvironmentFile format that means the
    same thing on both platforms. A missing file means no settings."""
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return {}
    settings = {}
    for line in lines:
        line = line.strip()
        if not line or line[0] in "#;":
            continue
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        settings[key] = value
    return settings


class InstanceLock:
    """A file lock held for the life of the process. The OS drops it even after a crash or
    a forced kill, so a leftover file never looks like a running supervisor."""

    def __init__(self, state_dir: str):
        self.path = os.path.join(state_dir, "supervisor.lock")
        self._file = None

    def acquire(self) -> bool:
        f = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            return False
        self._file = f
        return True

    def release(self):
        if self._file is not None:
            self._file.close()
            self._file = None


def _pid_path(state_dir: str) -> str:
    return os.path.join(state_dir, "supervisor.pid")


def running_pid(state_dir: str):
    """The running supervisor's PID, or None. The PID is only trusted while the lock is
    held, so a stale file can't point at some other program that reused the number."""
    if not os.path.isdir(state_dir):
        return None
    for _ in range(20):
        lock = InstanceLock(state_dir)
        if lock.acquire():
            lock.release()
            return None
        try:
            with open(_pid_path(state_dir), encoding="ascii") as f:
                pid = int(f.read())
            if pid > 0:
                return pid
        except (OSError, ValueError):
            pass  # it has the lock but hasn't written its PID yet
        time.sleep(0.1)
    raise RuntimeError(f"a supervisor is running, but {_pid_path(state_dir)} has no usable PID")


def stop(state_dir: str, timeout: float = 10.0) -> bool:
    """Stop the supervisor and its proxy. Returns False if it wasn't running."""
    killed = free_since = None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pid = running_pid(state_dir)
        if pid is None:
            if killed is None:
                return False
            # One that was just starting may take over the lock, so make sure it stays free.
            free_since = free_since or time.monotonic()
            if time.monotonic() - free_since > 2 * LOCK_RETRY_SECONDS:
                return True
        else:
            free_since = None
            if pid != killed:
                killed = pid
                try:
                    os.kill(pid, signal.SIGTERM)  # TerminateProcess on Windows; the job ends the proxy
                except OSError:
                    pass  # already gone, or the timeout below reports it
        time.sleep(0.05)
    raise RuntimeError(f"supervisor (PID {killed}) didn't stop within {timeout:.0f}s")


def tie_children_to_this_process():
    """Windows: put this process in a job that is killed when its last handle closes. Only
    this process holds a handle, so the proxy can't outlive it, however it ends."""
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimits),
            ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    extended_limit_information = 9
    kill_on_job_close = 0x2000

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL

    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = kill_on_job_close
    if not kernel32.SetInformationJobObject(
            job, extended_limit_information, ctypes.byref(limits), ctypes.sizeof(limits)):
        raise ctypes.WinError(ctypes.get_last_error())
    if not kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess()):
        raise ctypes.WinError(ctypes.get_last_error())
    # `job` is left open on purpose: Windows closes it when this process ends.


def make_logger(state_dir: str):
    path = os.path.join(state_dir, "supervisor.log")

    def note(msg: str):
        try:
            if os.path.exists(path) and os.path.getsize(path) > LOG_MAX_BYTES:
                os.replace(path, path + ".1")
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
        except OSError:
            pass
    return note


def run_once(command, env):
    """Run the proxy until it exits. Returns (exit code, its last stderr lines)."""
    child = subprocess.Popen(
        command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    # The proxy keeps its own log. Only the last lines are kept here, to explain an exit
    # that happened before that log was open.
    tail = collections.deque(maxlen=20)
    try:
        for line in child.stderr:
            tail.append(line.decode("utf-8", errors="replace").rstrip())
        return child.wait(), list(tail)
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait()
        child.stderr.close()


def supervise(command, env, note, sleep=time.sleep, clock=time.monotonic) -> int:
    exits = collections.deque(maxlen=MAX_FAST_EXITS)
    while True:
        code, tail = run_once(command, env)
        note(f"proxy exited with code {code}" + "".join(f"\n    {line}" for line in tail))
        exits.append(clock())
        if len(exits) == MAX_FAST_EXITS and exits[-1] - exits[0] < FAST_EXIT_WINDOW:
            note(f"giving up: {MAX_FAST_EXITS} exits within {FAST_EXIT_WINDOW:.0f}s")
            return 1
        sleep(RESTART_DELAY)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Keep the proxy running.")
    parser.add_argument("--state-dir", required=True, help="folder for the lock, PID and log")
    parser.add_argument("--settings", help="settings.env to load")
    parser.add_argument("--script", default=PROXY_SCRIPT, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    os.makedirs(args.state_dir, exist_ok=True)
    note = make_logger(args.state_dir)
    lock = InstanceLock(args.state_dir)
    # Retry briefly: running_pid() takes the lock for a moment to test it.
    deadline = time.monotonic() + LOCK_RETRY_SECONDS
    while not lock.acquire():
        if time.monotonic() > deadline:
            return 0  # already running, which is normal for the periodic task trigger
        time.sleep(0.02)

    with open(_pid_path(args.state_dir), "w", encoding="ascii") as f:
        f.write(str(os.getpid()))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        tie_children_to_this_process()
    except OSError as e:
        note(f"can't create a job object ({e}); the proxy may outlive a forced stop")

    env = dict(os.environ)
    if args.settings:
        env.update(load_settings(args.settings))
    note(f"supervisor started (PID {os.getpid()}, Python {sys.version.split()[0]})")
    return supervise([sys.executable, args.script], env, note)


if __name__ == "__main__":
    sys.exit(main())
