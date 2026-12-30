#!/usr/bin/env python3
"""
Installs the proxy for the current user on Windows and Linux. Never needs admin or sudo.

    install.cmd [command]        (Windows)
    sh install.sh [command]      (Linux)

Commands: install (default), update, status, restart, stop, uninstall
Running install again upgrades the program and keeps your settings.
"""
import argparse
import csv
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from xml.sax.saxutils import escape

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)  # python.org's embeddable Python doesn't add it
import supervise  # noqa: E402

NAME = "copilot-retry-proxy"
ON_WINDOWS = os.name == "nt"
HOME = os.path.expanduser("~")
if ON_WINDOWS:
    LOCAL = os.environ.get("LOCALAPPDATA") or os.path.join(HOME, "AppData", "Local")
    PROGRAM_DIR = os.path.join(LOCAL, "Programs", NAME)
    STATE_DIR = os.path.join(LOCAL, NAME)
    SETTINGS = os.path.join(STATE_DIR, "settings.env")
    CONFIG_ROOT = os.environ.get("APPDATA") or os.path.join(HOME, "AppData", "Roaming")
else:
    PROGRAM_DIR = os.path.join(HOME, ".local", "share", NAME, "app")
    STATE_DIR = os.path.join(HOME, ".local", "state", NAME)
    SETTINGS = os.path.join(HOME, ".config", NAME, "settings.env")
    CONFIG_ROOT = os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config")
INSTALL_INFO = os.path.join(STATE_DIR, "install.json")

PROGRAM_FILES = (
    "copilot_retry_proxy.py", "supervise.py", "install.py", "install.cmd", "install.sh",
    "copilot-retry-proxy.service", "settings.env.example", "README.md",
    os.path.join("vscode", "chatLanguageModels.json"),
)
MIN_VSCODE = (1, 122)
VSCODE_API = "https://update.code.visualstudio.com/api/update/{}/stable/latest"


class InstallError(Exception):
    """Something the user has to fix; shown without a traceback."""


def say(msg: str = ""):
    try:
        print(msg, flush=True)
    except UnicodeEncodeError:
        print(msg.encode("ascii", "replace").decode("ascii"), flush=True)
    except BrokenPipeError:  # e.g. "status | head -1"
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def run(*args):
    """Run a command; returns (exit code, combined output)."""
    try:
        done = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError as e:
        return 127, str(e)
    return done.returncode, done.stdout.decode("utf-8", errors="replace").strip()


def write_file(path: str, data: bytes):
    """Replace a file in one step, so an interrupted run never leaves half of one."""
    path = os.path.realpath(path)  # keep a symlinked config a symlink
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".install-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if os.path.exists(path):
            shutil.copymode(path, tmp)
        elif not ON_WINDOWS:
            os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def read_bytes(path: str):
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


# ---------------------------------------------------------------------------
# Autostart
# ---------------------------------------------------------------------------
def supervisor_command():
    python = sys.executable
    if ON_WINDOWS:
        pythonw = os.path.join(os.path.dirname(python), "pythonw.exe")
        python = pythonw if os.path.isfile(pythonw) else python
    return [python, os.path.join(PROGRAM_DIR, "supervise.py"), "--state-dir", STATE_DIR, "--settings", SETTINGS]


class Background:
    """The supervisor as a plain background process: the base for Windows, and the
    fallback for Linux logins without a user systemd."""
    label = "background process (starts now, but not at your next login)"

    def install(self):
        pass

    def start(self):
        supervise.stop(STATE_DIR)
        options = {}
        if ON_WINDOWS:
            options["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            options["start_new_session"] = True
        subprocess.Popen(supervisor_command(), cwd=STATE_DIR, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options)

    def stop(self):
        supervise.stop(STATE_DIR)

    def remove(self):
        self.stop()

    def failure_details(self) -> str:
        data = read_bytes(os.path.join(STATE_DIR, "supervisor.log")) or b""
        return "\n".join(data.decode("utf-8", errors="replace").splitlines()[-15:])


TASK_XML = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Local retry proxy for VS Code Copilot Chat</Description></RegistrationInfo>
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled><UserId>{sid}</UserId></LogonTrigger>
    <TimeTrigger>
      <Repetition><Interval>PT5M</Interval></Repetition>
      <StartBoundary>2026-01-01T00:00:00</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{sid}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>5</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec><Command>{command}</Command><Arguments>{arguments}</Arguments></Exec>
  </Actions>
</Task>
"""


def task_xml(sid: str, command) -> str:
    return TASK_XML.format(
        sid=escape(sid), command=escape(command[0]), arguments=escape(subprocess.list2cmdline(command[1:])))


class WindowsLogon(Background):
    """A scheduled task limited to this user, which Windows allows without admin. If IT blocks
    that, the user's Run registry key. The task's 5-minute trigger revives a dead supervisor."""
    RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
    TASK_START_SECONDS = 15

    def __init__(self):
        system32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
        self.schtasks = os.path.join(system32, "schtasks.exe")
        self.whoami = os.path.join(system32, "whoami.exe")

    def has_task(self) -> bool:
        return not self.run_key() and run(self.schtasks, "/Query", "/TN", NAME)[0] == 0

    def run_key(self):
        """Our Run key command, or None. When it is set, any scheduled task is unusable."""
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self.RUN_KEY) as key:
                return winreg.QueryValueEx(key, NAME)[0]
        except FileNotFoundError:
            return None

    @property
    def label(self):
        return "Run registry key at logon" if self.run_key() else "scheduled task at logon"

    def install(self):
        code, output = run(self.whoami, "/user", "/fo", "csv", "/nh")
        if code == 0:
            sid = next(csv.reader([output.splitlines()[-1]]))[-1]
            xml_path = os.path.join(STATE_DIR, "task.xml")
            write_file(xml_path, task_xml(sid, supervisor_command()).encode("utf-16"))
            code, output = run(self.schtasks, "/Create", "/TN", NAME, "/XML", xml_path, "/F")
            os.unlink(xml_path)
        if code == 0:
            self._set_run_key(None)
            return
        say(f"  Windows refused the scheduled task ({output}).")
        self._use_run_key()

    def _use_run_key(self):
        say("  Using the Run registry key to start at logon instead.")
        self._set_run_key(subprocess.list2cmdline(supervisor_command()))

    def _set_run_key(self, value):
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, self.RUN_KEY) as key:
            if value is not None:
                winreg.SetValueEx(key, NAME, 0, winreg.REG_SZ, value)
                return
            try:
                winreg.DeleteValue(key, NAME)
            except FileNotFoundError:
                pass

    def start(self):
        if self.has_task():
            supervise.stop(STATE_DIR)
            run(self.schtasks, "/Change", "/TN", NAME, "/ENABLE")
            run(self.schtasks, "/Run", "/TN", NAME)
            deadline = time.monotonic() + self.TASK_START_SECONDS
            while time.monotonic() < deadline:
                if supervise.running_pid(STATE_DIR):
                    return
                time.sleep(0.2)
            say("  Windows accepted the scheduled task but didn't run it.")
            run(self.schtasks, "/Delete", "/TN", NAME, "/F")
            self._use_run_key()
        super().start()

    def stop(self):
        if self.has_task():
            run(self.schtasks, "/Change", "/TN", NAME, "/DISABLE")  # or its trigger restarts it
        supervise.stop(STATE_DIR)

    def remove(self):
        self.stop()
        self._set_run_key(None)
        if self.has_task() and run(self.schtasks, "/Delete", "/TN", NAME, "/F")[0] != 0:
            say(f"  Windows wouldn't delete the scheduled task. It's turned off; delete \"{NAME}\" in Task Scheduler.")


class Systemd:
    label = "systemd user service"
    unit = os.path.join(HOME, ".config", "systemd", "user", NAME + ".service")

    @staticmethod
    def available() -> bool:
        return run("systemctl", "--user", "show-environment")[0] == 0

    def install(self):
        template = read_bytes(os.path.join(PROGRAM_DIR, NAME + ".service")).decode("utf-8")
        new = render_unit(template, sys.executable, os.path.join(PROGRAM_DIR, "copilot_retry_proxy.py"))
        old = read_bytes(self.unit)
        if old is not None and old.decode("utf-8", errors="replace") != new:
            write_file(self.unit + ".bak", old)
        write_file(self.unit, new.encode("utf-8"))
        self._systemctl("daemon-reload")
        self._systemctl("enable", NAME)

    def _systemctl(self, *args):
        code, output = run("systemctl", "--user", *args)
        if code != 0:
            raise InstallError(f"systemctl --user {' '.join(args)} failed: {output}")

    def start(self):
        supervise.stop(STATE_DIR)  # left from a login that had no systemd
        run("systemctl", "--user", "reset-failed", NAME)
        self._systemctl("restart", NAME)

    def stop(self):
        self._systemctl("stop", NAME)

    def remove(self):
        if os.path.exists(self.unit):
            self._systemctl("disable", "--now", NAME)
            os.unlink(self.unit)
            self._systemctl("daemon-reload")
        supervise.stop(STATE_DIR)

    def failure_details(self) -> str:
        return run("journalctl", "--user", "-u", NAME, "-n", "15", "--no-pager")[1]


def render_unit(template: str, python: str, script: str) -> str:
    def quote(path):
        return '"' + path.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'
    line = f"ExecStart={quote(python)} {quote(script)}"
    return re.sub(r"(?m)^ExecStart=.*$", lambda _: line, template)


def pick_service():
    if ON_WINDOWS:
        return WindowsLogon()
    return Systemd() if Systemd.available() else Background()


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def unit_environment(text: str) -> dict:
    return dict(re.findall(r"(?m)^Environment=([A-Za-z_]\w*)=(.*?)\s*$", text))


def split_unit_settings(old_unit: str, shipped_unit: str):
    """Sort the Environment= lines of an earlier manual install into (settings to carry over,
    tuning values that differ from the shipped ones). The second kind may be a choice or just
    an old default, so those are reported, not carried over."""
    old, shipped = unit_environment(old_unit), unit_environment(shipped_unit)
    carry, differ = {}, {}
    for key, value in old.items():
        if shipped.get(key) == value:
            continue
        (carry if key not in shipped or key == "UPSTREAM" else differ)[key] = value
    return carry, differ


def create_settings():
    if os.path.exists(SETTINGS):
        return
    text = read_bytes(os.path.join(HERE, "settings.env.example")).decode("utf-8")
    old_unit = None if ON_WINDOWS else read_bytes(Systemd.unit)
    if old_unit:
        shipped = read_bytes(os.path.join(HERE, NAME + ".service")).decode("utf-8")
        carry, differ = split_unit_settings(old_unit.decode("utf-8", errors="replace"), shipped)
        if carry:
            text += "\n# Carried over from your earlier systemd unit:\n"
            text += "".join(f"{k}={v.replace('%h', HOME)}\n" for k, v in carry.items())
            say(f"  Kept from your earlier systemd unit: {', '.join(carry)}")
        for key, value in differ.items():
            say(f"  Your earlier unit had {key}={value}; the current default is used now. "
                f"To keep yours, add that line to {SETTINGS}")
    if ON_WINDOWS:
        text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    write_file(SETTINGS, text.encode("utf-8"))


def save_setting(key: str, value: str):
    """Set one line in settings.env and leave the rest as it is."""
    text = (read_bytes(SETTINGS) or b"").decode("utf-8", errors="surrogateescape")
    newline = "\r\n" if "\r\n" in text else "\n"
    line = f"{key}={value}"
    for pattern in (rf"(?m)^[ \t]*{key}[ \t]*=[^\r\n]*", rf"(?m)^#{key}=[^\r\n]*"):  # set, or the example
        text, found = re.subn(pattern, lambda _: line, text, count=1)
        if found:
            break
    else:
        text += ("" if not text or text.endswith("\n") else newline) + line + newline
    write_file(SETTINGS, text.encode("utf-8", errors="surrogateescape"))


def clean_upstream(url: str) -> str:
    url = url.strip().rstrip("/")
    url = re.sub(r"/v1(/chat/completions)?$", "", url if "://" in url else "https://" + url)
    if not re.fullmatch(r"https?://[A-Za-z0-9.\-\[\]:]+(/\S*)?", url):
        raise InstallError(f"{url} isn't a web address like https://api.example.com")
    return url


def ensure_upstream(given, running):
    """Save the API address the first time. Later runs and updates keep it."""
    current = supervise.load_settings(SETTINGS).get("UPSTREAM")
    url = given or current or (running or {}).get("upstream")
    if not url and sys.stdin and sys.stdin.isatty():
        try:
            url = input("  Address of your API (for example https://api.example.com): ")
        except EOFError:
            pass
    if not (url or "").strip():
        raise InstallError("the address of your API is needed. Run the installer again with "
                           "--upstream https://api.example.com")
    url = clean_upstream(url)
    if url != current:
        save_setting("UPSTREAM", url)


def proxy_port() -> int:
    value = supervise.load_settings(SETTINGS).get("PORT") or "8765"
    if not value.isdigit():
        raise InstallError(f"PORT={value} in {SETTINGS} isn't a number")
    return int(value)


# ---------------------------------------------------------------------------
# VS Code
# ---------------------------------------------------------------------------
def our_groups(port: int) -> list:
    text = read_bytes(os.path.join(HERE, "vscode", "chatLanguageModels.json")).decode("utf-8")
    return json.loads(text.replace("http://127.0.0.1:8765/", f"http://127.0.0.1:{port}/"))


def group_id(group):
    return (group.get("vendor"), group.get("name")) if isinstance(group, dict) else None


def local_model(model):
    return isinstance(model, dict) and re.fullmatch(
        r"http://(?:127\.0\.0\.1|localhost):\d+/v1/chat/completions/?", str(model.get("url", "")))


def extra_models(group, template):
    """Keep user-added models, including other Assist routes, across updates and uninstall."""
    ids = {model["id"] for model in template["models"]}
    return [m for m in group.get("models") or [] if not local_model(m) or m.get("id") not in ids]


def merge_groups(existing: list, ours: list):
    """Add or refresh our groups and keep everything else, including a saved API key.
    Returns None for a complete manual setup or a conflicting group."""
    merged = list(existing)
    for group in ours:
        for i, old in enumerate(merged):
            if group_id(old) == group_id(group):
                extras = extra_models(old, group)
                ids = {m["id"] for m in group["models"]}
                if (extras and not any(local_model(m) for m in old["models"])) or any(
                        isinstance(m, dict) and m.get("id") in ids for m in extras):
                    return None  # never repurpose another endpoint's key
                merged[i] = {**group, **old, "models": group["models"] + extras}
                break
        else:
            # Earlier releases split Native and Assist into separate groups. An
            # unrelated localhost endpoint should not prevent a fresh install.
            urls = {m["url"] for m in group["models"]}
            manual = {m.get("id") for g in existing if isinstance(g, dict)
                      for m in g.get("models") or [] if local_model(m) and m["url"] in urls}
            if {"gemini-4-neon-withtools", "gemini-4-neon"} <= manual:
                return None
            merged.append(group)
    return merged


def vscode_config_files() -> list:
    files = [os.path.join(CONFIG_ROOT, "Code", "User", "chatLanguageModels.json")]
    insiders = os.path.join(CONFIG_ROOT, "Code - Insiders")
    if os.path.isdir(insiders):
        files.append(os.path.join(insiders, "User", "chatLanguageModels.json"))
    return files


def load_groups(path: str) -> list:
    data = read_bytes(path)
    if not data or not data.strip():
        return []
    groups = json.loads(data.decode("utf-8-sig"))
    if not isinstance(groups, list):
        raise ValueError("it isn't a JSON list")
    return groups


def save_groups(path: str, groups: list):
    old = read_bytes(path)
    if old is not None:
        write_file(path + ".bak", old)
    write_file(path, (json.dumps(groups, indent=2) + "\n").encode("ascii"))


def configure_vscode(port: int):
    for path in vscode_config_files():
        try:
            existing = load_groups(path)
        except ValueError as e:  # comments, usually; VS Code allows them and json doesn't
            say(f"  Left {path} alone, because it can't be parsed safely ({e}).")
            say(f"  Add the group from {os.path.join(PROGRAM_DIR, 'vscode', 'chatLanguageModels.json')} by hand.")
            continue
        merged = merge_groups(existing, our_groups(port))
        if merged is None:
            say(f"  Left {path} unchanged. Check your existing Native Tools and FREE Assist entries.")
        elif merged == existing:
            say(f"  {path} is up to date.")
        else:
            save_groups(path, merged)
            say(f"  Wrote the models to {path}")


def unconfigure_vscode():
    templates = {group_id(g): g for g in our_groups(8765)}
    for path in vscode_config_files():
        try:
            existing = load_groups(path)
        except ValueError:
            continue
        kept = []
        for group in existing:
            template = templates.get(group_id(group))
            if not template or not group.get("models"):
                kept.append(group)
            else:
                extras = extra_models(group, template)
                if extras:
                    kept.append(dict(group, models=extras))
        if kept != existing:
            save_groups(path, kept)
            say(f"  Removed the models from {path}")


def find_vscode():
    if ON_WINDOWS:
        candidates = [os.path.join(root, "Microsoft VS Code", "bin", "code.cmd") for root in (
            os.path.join(LOCAL, "Programs"), os.environ.get("ProgramFiles", r"C:\Program Files"))]
    else:
        candidates = [os.path.join(HOME, ".local", "share", "VSCode-linux-" + d, "bin", "code") for d in ("x64", "arm64")]
    return next((c for c in candidates if os.path.isfile(c)), None) or shutil.which("code")


def check_vscode_version(code: str):
    output = run(code, "--version")[1]
    m = re.match(r"(\d+)\.(\d+)", output)
    if m and (int(m.group(1)), int(m.group(2))) < MIN_VSCODE:
        say(f"  VS Code {m.group(0)} is too old for custom models. Update it to {MIN_VSCODE[0]}.{MIN_VSCODE[1]} or later.")


def install_vscode():
    """Download VS Code for this user from Microsoft, check its hash, and install it."""
    arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"
    target = f"win32-{arch}-user" if ON_WINDOWS else f"linux-{arch}"
    with tempfile.TemporaryDirectory() as tmp:
        with urllib.request.urlopen(VSCODE_API.format(target), timeout=60) as resp:
            release = json.loads(resp.read())
        say(f"  Downloading VS Code {release.get('productVersion', '')}...")
        package = os.path.join(tmp, "vscode-setup.exe" if ON_WINDOWS else "vscode.tar.gz")
        digest = hashlib.sha256()
        with urllib.request.urlopen(release["url"], timeout=60) as resp, open(package, "wb") as f:
            for chunk in iter(lambda: resp.read(1 << 20), b""):
                digest.update(chunk)
                f.write(chunk)
        if digest.hexdigest() != release["sha256hash"].lower():
            raise InstallError("the VS Code download doesn't match Microsoft's published hash; nothing was installed")
        if ON_WINDOWS:
            code, output = run(package, "/VERYSILENT", "/NORESTART", "/MERGETASKS=!runcode")
            if code != 0:
                raise InstallError(f"the VS Code installer failed with code {code}: {output}")
        else:
            install_vscode_tarball(package, arch)
    say("  VS Code is installed.")


def install_vscode_tarball(package: str, arch: str):
    share = os.path.join(HOME, ".local", "share")
    os.makedirs(share, exist_ok=True)
    with tarfile.open(package) as tar:
        tar.extractall(share, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {}))
    root = os.path.join(share, "VSCode-linux-" + arch)
    link = os.path.join(HOME, ".local", "bin", "code")
    if not os.path.lexists(link):
        os.makedirs(os.path.dirname(link), exist_ok=True)
        os.symlink(os.path.join(root, "bin", "code"), link)
    write_file(os.path.join(share, "applications", "code.desktop"), (
        "[Desktop Entry]\nType=Application\nName=Visual Studio Code\n"
        f"Exec=\"{root}/bin/code\" %F\nIcon={root}/resources/app/resources/linux/code.png\n"
        "Categories=Development;IDE;\nStartupWMClass=Code\n").encode("utf-8"))
    if (read_bytes("/proc/sys/user/max_user_namespaces") or b"1").strip() == b"0":
        say("  Warning: this machine has user namespaces turned off, which VS Code's sandbox needs.")
        say("  If it won't start, ask your admin to install the VS Code RPM.")
    code, output = run(link, "--version")
    if code != 0:
        say(f"  Warning: VS Code doesn't start on this machine ({output.splitlines()[-1] if output else code}).")
        say("  If a library is missing, ask your admin to install the VS Code RPM, which brings them along.")
    say("  This copy of VS Code doesn't update itself. Run the installer with --with-vscode to update it.")


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
def health(port: int):
    """The proxy's /healthz answer, or None if it isn't running."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/healthz", timeout=2) as resp:
            answer = json.loads(resp.read())
    except (OSError, ValueError):
        return None
    return answer if isinstance(answer, dict) and answer.get("service") == NAME else None


def show_routing(answer):
    """Show the running proxy's settings, including any user overrides."""
    if "token_budget" not in answer:  # an older proxy
        return
    if not answer["emulate_assist_tools"]:
        route = "Assist tool emulation disabled"
    elif answer["force_free_assist"]:
        route = "FREE Assist forced"
    elif not answer["auto_assist_fallback"]:
        route = "Native Tools or direct FREE Assist, automatic fallback disabled"
    elif answer["fallback_seconds"]:
        route = f"FREE Assist fallback active, retry paid in {answer['fallback_seconds']}s"
    else:
        route = "paid Native Tools first, automatic FREE Assist fallback"
    scope = "shared by paid and free" if answer["pace_free_models"] else "paid only"
    budget = answer["token_budget"]
    pacing = f"{budget:,} tokens/min ({scope})" if budget > 0 else "token pacing disabled"
    say(f"  Routing: {route}")
    say(f"  Pacing: {pacing}")


def source_version(folder: str) -> str:
    text = (read_bytes(os.path.join(folder, "copilot_retry_proxy.py")) or b"").decode("utf-8")
    m = re.search(r'(?m)^VERSION = "([^"]+)"', text)
    return m.group(1) if m else ""


def start_and_check(service, port: int, version: str, old_pid=None, timeout: float = 30.0):
    service.start()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        answer = health(port)
        if answer and answer["version"] == version and answer["pid"] != old_pid:
            return answer
        time.sleep(0.25)
    raise InstallError(
        f"the proxy didn't start on port {port}. If another program uses that port, set PORT in "
        f"{SETTINGS} and run the installer again.\n{service.failure_details()}")


def check_environment():
    if sys.version_info < (3, 9):
        raise InstallError(f"Python 3.9 or later is needed; this is {platform.python_version()}")
    for folder in (PROGRAM_DIR, STATE_DIR):
        os.makedirs(folder, exist_ok=True)
        if ON_WINDOWS:
            # Microsoft Store Python silently redirects new AppData files to a private copy.
            probe = os.path.join(folder, ".probe")
            with open(probe, "w"):
                pass
            real = os.path.realpath(probe)
            os.unlink(probe)
            if "\\packages\\" in real.lower():
                raise InstallError("this is the Microsoft Store version of Python, which can't be used here. "
                                   "Install Python from python.org (no admin needed) and try again.")


def copy_program() -> dict:
    """Copy the program files; returns what they replaced, for undoing."""
    replaced = {}
    if os.path.realpath(HERE) == os.path.realpath(PROGRAM_DIR):
        return replaced
    new = {name: read_bytes(os.path.join(HERE, name)) for name in PROGRAM_FILES}
    missing = [name for name, data in new.items() if data is None]
    if missing:
        raise InstallError(f"this download is incomplete; missing {', '.join(missing)}")
    for name, data in new.items():
        path = os.path.join(PROGRAM_DIR, name)
        replaced[name] = read_bytes(path)
        write_file(path, data)
    return replaced


def cmd_install(args):
    check_environment()
    say(f"Installing the proxy to {PROGRAM_DIR}")
    create_settings()
    port = proxy_port()
    before = health(port)
    ensure_upstream(args.upstream, before)
    replaced = copy_program()
    service = pick_service()
    try:
        service.install()
        answer = start_and_check(service, port, source_version(PROGRAM_DIR), (before or {}).get("pid"))
    except InstallError:
        if any(replaced.values()):
            say("The new version didn't start, so the previous one is being restored.")
            for name, data in replaced.items():
                if data is not None:
                    write_file(os.path.join(PROGRAM_DIR, name), data)
            service.start()
        raise
    if os.path.realpath(HERE) != os.path.realpath(PROGRAM_DIR):
        write_file(INSTALL_INFO, json.dumps({"source": HERE}).encode("utf-8"))
    say(f"  Running: version {answer['version']} on http://127.0.0.1:{port} -> {answer['upstream']}")
    show_routing(answer)
    say(f"  Starts with: {service.label}")

    if not args.no_vscode:
        say("Setting up VS Code")
        code = find_vscode()
        if args.with_vscode or (not code and ask("  VS Code isn't installed. Download it from Microsoft now?")):
            install_vscode()
        elif code:
            check_vscode_version(code)
        else:
            say("  VS Code isn't installed. Run the installer again with --with-vscode to add it.")
        configure_vscode(port)
        say("""
Last steps, once per machine, in VS Code (signing in to GitHub is optional):
  1. Press Ctrl+Shift+P and run "Chat: Manage Language Models".
  2. Click the gear on the "Copilot Retry Proxy" row, choose "Update API Key", and paste your key.
  3. Pick Neon Native Tools for paid first, or Neon Assist (FREE) to skip paid.""")
    say(f"\nSettings: {SETTINGS}\nLogs:     {STATE_DIR}")


def ask(question: str) -> bool:
    if not (sys.stdin and sys.stdin.isatty()):
        return False
    try:
        return input(f"{question} [Y/n] ").strip().lower() in ("", "y", "yes")
    except EOFError:
        return False


def cmd_update(args):
    info = json.loads(read_bytes(INSTALL_INFO) or b"{}")
    source = info.get("source") if os.path.realpath(HERE) == os.path.realpath(PROGRAM_DIR) else HERE
    if not source or not os.path.exists(os.path.join(source, ".git")):
        raise InstallError("this copy didn't come from git. Download the repo's ZIP again, unzip it, "
                           "and run the installer in it; your settings are kept.")
    code, output = run("git", "-C", source, "pull", "--ff-only")
    say(output)
    if code != 0:
        raise InstallError(f"git pull failed in {source}")
    command = [sys.executable, os.path.join(source, "install.py"), "install"]
    if args.no_vscode:
        command.append("--no-vscode")
    elif args.with_vscode:
        command.append("--with-vscode")
    return subprocess.call(command)


def cmd_status(args):
    port = proxy_port()
    answer = health(port)
    if answer:
        say(f"Running: version {answer['version']} (PID {answer['pid']}) on http://127.0.0.1:{port} -> {answer['upstream']}")
        show_routing(answer)
    else:
        say(f"Not running: nothing answers on http://127.0.0.1:{port}")
    say(f"Starts with: {pick_service().label}\nSettings: {SETTINGS}\nLogs:     {STATE_DIR}")
    return 0 if answer else 1


def cmd_restart(args):
    port = proxy_port()
    before = health(port)
    answer = start_and_check(pick_service(), port, source_version(PROGRAM_DIR), (before or {}).get("pid"))
    say(f"Restarted: version {answer['version']} on http://127.0.0.1:{port}")
    show_routing(answer)


def cmd_stop(args):
    pick_service().stop()
    say("Stopped. Run the restart command to start it again.")


def cmd_uninstall(args):
    pick_service().remove()
    if not args.no_vscode:
        unconfigure_vscode()
    folders = [PROGRAM_DIR]
    if args.purge:
        folders += [STATE_DIR, os.path.dirname(SETTINGS)]
    for folder in folders:
        shutil.rmtree(folder, ignore_errors=True)
        if os.path.isdir(folder):
            say(f"  Some files in {folder} are in use; delete that folder yourself.")
    say("Uninstalled." if args.purge else f"Uninstalled. Your settings and logs are still in {STATE_DIR}"
        + ("" if ON_WINDOWS else f" and {os.path.dirname(SETTINGS)}") + "; add --purge to delete them too.")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="install.cmd" if ON_WINDOWS else "install.sh",
        description="Install or manage the proxy for the current user. No admin or sudo needed.")
    parser.add_argument("command", nargs="?", default="install",
                        choices=("install", "update", "status", "restart", "stop", "uninstall"))
    parser.add_argument("--upstream", metavar="URL", help="with install: base URL of your API; asked for if it isn't set")
    parser.add_argument("--with-vscode", action="store_true", help="also download and install VS Code, or update it")
    parser.add_argument("--no-vscode", action="store_true", help="don't touch VS Code or its model list")
    parser.add_argument("--purge", action="store_true", help="with uninstall: delete settings and logs too")
    parser.add_argument("--pause", action="store_true", help=argparse.SUPPRESS)  # from install.cmd
    args = parser.parse_args(argv)
    code = run_command(args)
    if args.pause and sys.stdin and sys.stdin.isatty():
        try:
            input("\nPress Enter to close this window. ")
        except EOFError:
            pass
    return code


def run_command(args) -> int:
    if not ON_WINDOWS and os.geteuid() == 0 and not os.environ.get("ALLOW_ROOT"):
        say("Run this as your normal user, without sudo.")
        return 1
    try:
        return globals()["cmd_" + args.command](args) or 0
    except (InstallError, RuntimeError, OSError) as e:
        say(f"\nFailed: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
