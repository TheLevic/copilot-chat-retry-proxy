"""The installer's decisions: settings, autostart definitions, and the VS Code model list."""
import argparse
import json
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest import mock

import tests.test_proxy as t

import install  # noqa: E402  (tests.test_proxy puts the repo root on sys.path)

proxy = t.proxy


class ModelListTest(unittest.TestCase):
    def setUp(self):
        self.ours = install.our_groups(8765)
        self.other = {"name": "Mine", "vendor": "customendpoint", "models": [{"id": "x", "url": "https://a.test/v1"}]}

    def test_adds_our_group_and_keeps_the_others(self):
        self.assertEqual(install.merge_groups([self.other], self.ours), [self.other] + self.ours)

    def test_refresh_keeps_the_saved_key_and_position(self):
        old = dict(self.ours[0], apiKey="${input:chat.lm.secret.mine}", models=[])
        merged = install.merge_groups([old, self.other], self.ours)
        self.assertEqual(merged[0]["apiKey"], "${input:chat.lm.secret.mine}")
        self.assertEqual(merged[0]["models"], self.ours[0]["models"])
        self.assertEqual(merged[1], self.other)
        self.assertEqual(install.merge_groups(merged, self.ours), merged)

    def test_leaves_an_earlier_manual_setup_alone(self):
        manual = dict(self.ours[0], name="My old group")
        self.assertIsNone(install.merge_groups([manual], self.ours))

    def test_custom_free_entry_survives_updates_and_uninstall(self):
        extra = dict(self.ours[0]["models"][-1], id="gemini-4-carbon", name="My free route")
        old = dict(self.ours[0], apiKey="saved-reference", models=self.ours[0]["models"] + [extra])
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(install, "CONFIG_ROOT", tmp), mock.patch.object(install, "say"):
            path = install.vscode_config_files()[0]
            install.save_groups(path, [old, self.other])
            for _ in range(2):
                install.configure_vscode(9012)
                updated, other = install.load_groups(path)
                self.assertEqual(updated["apiKey"], "saved-reference")
                self.assertEqual(updated["models"], install.our_groups(9012)[0]["models"] + [extra])
                self.assertEqual(other, self.other)
            install.unconfigure_vscode()
            self.assertEqual(install.load_groups(path), [dict(old, models=[extra]), self.other])

    def test_unrelated_local_endpoint_does_not_block_setup(self):
        local = dict(self.other, models=[{"id": "mine", "url": "http://localhost:9000/v1/chat/completions"}])
        self.assertEqual(install.merge_groups([local], self.ours), [local] + self.ours)

    def test_same_named_remote_group_is_not_repurposed(self):
        remote = dict(self.other, name=self.ours[0]["name"], apiKey="other-key")
        self.assertIsNone(install.merge_groups([remote], self.ours))

    def test_port_is_applied(self):
        self.assertTrue(all(":9001/" in m["url"] for m in install.our_groups(9001)[0]["models"]))

    def test_unparseable_file_is_not_touched(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "Code", "User", "chatLanguageModels.json")
            os.makedirs(os.path.dirname(path))
            with open(path, "w") as f:
                f.write("[ // my models\n]")
            with mock.patch.object(install, "CONFIG_ROOT", tmp), mock.patch.object(install, "say"):
                install.configure_vscode(8765)
                install.unconfigure_vscode()
            with open(path) as f:
                self.assertEqual(f.read(), "[ // my models\n]")

    def test_configure_then_unconfigure_restores_the_list(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(install, "CONFIG_ROOT", tmp), mock.patch.object(install, "say"):
            path = install.vscode_config_files()[0]
            os.makedirs(os.path.dirname(path))
            with open(path, "wb") as f:  # as Notepad might save it
                f.write(b"\xef\xbb\xbf" + json.dumps([self.other]).encode())
            install.configure_vscode(8765)
            self.assertEqual(install.load_groups(path), [self.other] + self.ours)
            install.unconfigure_vscode()
            self.assertEqual(install.load_groups(path), [self.other])

    def test_model_ids_are_unique_and_reach_a_real_model(self):
        ids = [m["id"] for g in self.ours for m in g["models"]]
        self.assertEqual(len(ids), len(set(ids)))
        for model in ids:
            body = json.dumps({"model": model, "messages": [{"role": "user", "content": "caf\u00e9"}]}).encode()
            sent = json.loads(proxy.resolve_model_alias(body))
            self.assertIn(sent["model"], ("gemini-4-neon", "gemini-4-neon-withtools"))
            self.assertEqual(sent["messages"][0]["content"], "caf\u00e9")

    def test_alias_in_chat_text_is_not_rewritten(self):
        body = json.dumps({"model": "gemini-4-neon", "messages": [
            {"role": "user", "content": "what is gemini-4-neon-withtools-large?"}]}).encode()
        self.assertEqual(proxy.resolve_model_alias(body), body)


class MissingKeyTest(unittest.TestCase):
    def post(self, headers):
        t.FakeUpstream.replies, t.FakeUpstream.requests = ["hi"], []
        conn = t.http.client.HTTPConnection("127.0.0.1", t.PROXY_SERVER.server_address[1], timeout=10)
        conn.request("POST", "/v1/chat/completions", headers=headers, body=json.dumps(
            {"model": "gemini-4-neon", "stream": False, "messages": [{"role": "user", "content": "x"}]}))
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, data

    def test_empty_key_explains_how_to_add_one(self):
        status, data = self.post({"Authorization": "Bearer "})
        self.assertEqual(status, 401)
        self.assertIn("Update API Key", json.loads(data)["error"]["message"])
        self.assertEqual(t.FakeUpstream.requests, [])

    def test_real_key_is_passed_on(self):
        self.assertEqual(self.post({"Authorization": "Bearer abc"})[0], 200)


class AutostartTest(unittest.TestCase):
    def test_task_is_limited_to_the_user_and_quotes_paths(self):
        command = [r"C:\Users\A & B\pythonw.exe", r"C:\Users\A & B\supervise.py", "--state-dir", r"C:\x"]
        root = ET.fromstring(install.task_xml("S-1-5-21-1", command).encode("utf-16"))
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        text = lambda path: root.find(path, ns).text  # noqa: E731
        self.assertEqual(text(".//t:LogonTrigger/t:UserId"), "S-1-5-21-1")
        self.assertEqual(text(".//t:Principal/t:UserId"), "S-1-5-21-1")
        self.assertEqual(text(".//t:RunLevel"), "LeastPrivilege")
        self.assertEqual(text(".//t:Command"), command[0])
        self.assertEqual(text(".//t:Arguments"), r'"C:\Users\A & B\supervise.py" --state-dir C:\x')

    def test_unit_runs_the_installed_copy_and_reads_settings(self):
        with open(os.path.join(install.HERE, "copilot-retry-proxy.service"), encoding="utf-8") as f:
            unit = install.render_unit(f.read(), "/usr/bin/python3", "/home/a b/50%/proxy.py")
        self.assertIn('ExecStart="/usr/bin/python3" "/home/a b/50%%/proxy.py"\n', unit)
        self.assertEqual(unit.count("ExecStart="), 1)
        self.assertIn("EnvironmentFile=-%h/.config/copilot-retry-proxy/settings.env", unit)

    def test_earlier_unit_settings(self):
        shipped = "Environment=UPSTREAM=https://a\nEnvironment=TOKEN_BUDGET=600000\n"
        old = shipped.replace("600000", "500000") + "Environment=HTTPS_PROXY=http://p:1\n"
        self.assertEqual(install.split_unit_settings(old, shipped),
                         ({"HTTPS_PROXY": "http://p:1"}, {"TOKEN_BUDGET": "500000"}))

    def test_user_service_and_example_keep_paid_first_and_one_shared_budget(self):
        expected = {"TOKEN_BUDGET": "600000", "RPM_BUDGET": "118", "PACE_FREE_MODELS": "1",
                    "FORCE_FREE_ASSIST": "0", "AUTO_ASSIST_FALLBACK": "1", "EMULATE_ASSIST_TOOLS": "1"}
        unit = install.read_bytes(os.path.join(install.HERE, install.NAME + ".service")).decode()
        settings = install.supervise.load_settings(os.path.join(install.HERE, "settings.env.example"))
        self.assertEqual({k: install.unit_environment(unit)[k] for k in expected}, expected)
        self.assertFalse(set(expected) & settings.keys())  # future defaults can take effect


class UpstreamTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, value in (("SETTINGS", os.path.join(tmp.name, "settings.env")), ("say", lambda msg="": None)):
            patcher = mock.patch.object(install, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def saved(self):
        return install.supervise.load_settings(install.SETTINGS)

    def test_address_is_saved_once_and_kept(self):
        install.write_file(install.SETTINGS, b"# note\r\n#UPSTREAM=https://api.example.com\r\nPORT=9000\r\n")
        install.ensure_upstream("https://a.test/v1/", None)
        self.assertEqual(install.read_bytes(install.SETTINGS), b"# note\r\nUPSTREAM=https://a.test\r\nPORT=9000\r\n")
        install.ensure_upstream(None, {"upstream": "https://other.test"})
        self.assertEqual(self.saved(), {"UPSTREAM": "https://a.test", "PORT": "9000"})
        install.ensure_upstream("b.test/api/v1/chat/completions", None)
        self.assertEqual(self.saved()["UPSTREAM"], "https://b.test/api")

    def test_address_comes_from_a_proxy_that_is_already_running(self):
        install.ensure_upstream(None, {"upstream": "https://a.test"})
        self.assertEqual(self.saved(), {"UPSTREAM": "https://a.test"})

    def test_missing_or_bad_address_stops_the_install(self):
        with mock.patch.object(install.sys, "stdin", None), self.assertRaisesRegex(install.InstallError, "--upstream"):
            install.ensure_upstream(None, None)
        with self.assertRaises(install.InstallError):
            install.ensure_upstream("not an address", None)
        self.assertFalse(os.path.exists(install.SETTINGS))


class InstallTest(unittest.TestCase):
    """A full install, upgrade, failed upgrade and uninstall in a temp folder, with the
    supervisor started directly instead of through systemd or Task Scheduler."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.port = t._free_port()
        paths = {"PROGRAM_DIR": "app dir", "STATE_DIR": "state", "SETTINGS": "conf/settings.env",
                 "INSTALL_INFO": "state/install.json", "CONFIG_ROOT": "config"}
        self.output = []
        for name, value in paths.items():
            self.patch(name, os.path.join(self.root, *value.split("/")))
        self.patch("say", lambda msg="": self.output.append(msg))
        self.patch("pick_service", install.Background)
        self.patch("find_vscode", lambda: None)
        install.write_file(install.SETTINGS, (
            f"PORT={self.port}\nUPSTREAM=http://127.0.0.1:{t.UPSTREAM_PORT}\n"
            + "".join(f"{n}={os.path.join(self.root, n)}\n" for n in ("LOG_FILE", "USAGE_LOG", "TIMING_LOG"))
        ).encode())
        self.addCleanup(lambda: install.supervise.stop(install.STATE_DIR))

    def patch(self, name, value):
        patcher = mock.patch.object(install, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_command(self, name, **options):
        args = argparse.Namespace(**dict({"upstream": None, "with_vscode": False, "no_vscode": False, "purge": False}, **options))
        return getattr(install, "cmd_" + name)(args)

    def test_installed_picker_routes_and_budget(self):
        # The in-process fake proxy disables pacing. Exercise the installed
        # supervisor with the same clean environment as a fresh user's login.
        with mock.patch.dict(os.environ):
            for key in ("TOKEN_BUDGET", "RPM_BUDGET", "PACE_FREE_MODELS", "FORCE_FREE_ASSIST",
                        "AUTO_ASSIST_FALLBACK", "EMULATE_ASSIST_TOOLS"):
                os.environ.pop(key, None)
            self.run_command("install")
        health = install.health(self.port)
        self.assertEqual(health["token_budget"], 600000)
        self.assertEqual(health["rpm_budget"], 118)
        self.assertTrue(health["pace_free_models"])
        self.assertFalse(health["force_free_assist"])
        self.assertTrue(health["auto_assist_fallback"])
        self.assertTrue(health["emulate_assist_tools"])
        self.output.clear()
        self.assertEqual(self.run_command("status"), 0)
        self.assertIn("600,000 tokens/min (shared by paid and free)", "\n".join(self.output))
        self.assertIn("paid Native Tools first", "\n".join(self.output))

        models = install.load_groups(install.vscode_config_files()[0])[0]["models"]
        self.assertEqual([m["id"] for m in models],
                         ["gemini-4-neon-withtools", "gemini-4-neon-withtools-large", "gemini-4-neon"])
        t.FakeUpstream.requests, t.FakeUpstream.replies = [], ["ok"]
        for model in models:
            conn = t.http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            self.addCleanup(conn.close)
            conn.request("POST", "/v1/chat/completions", body=json.dumps({
                "model": model["id"], "messages": [{"role": "user", "content": "test"}], "tools": [t.READ_TOOL],
            }))
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            response.read()
            conn.close()
        paid, large, free = t.FakeUpstream.requests
        self.assertEqual([paid["model"], large["model"]], ["gemini-4-neon-withtools"] * 2)
        self.assertIn("tools", paid)
        self.assertIn("tools", large)
        self.assertEqual(free["model"], "gemini-4-neon")
        self.assertNotIn("tools", free)
        self.assertIn("read_file", free["messages"][0]["content"])

    def test_whole_life(self):
        self.run_command("install")
        first = install.health(self.port)
        self.assertEqual(first["version"], proxy.VERSION)
        self.assertIn(f":{self.port}/", json.dumps(install.load_groups(install.vscode_config_files()[0])))
        self.assertEqual(self.run_command("status"), 0)

        self.run_command("install")  # an upgrade replaces the running process
        second = install.health(self.port)
        self.assertNotEqual(second["pid"], first["pid"])
        source = install.read_bytes(install.INSTALL_INFO)

        # A new version that can't start is rolled back.
        broken = os.path.join(self.root, "broken")
        for name in install.PROGRAM_FILES:
            install.write_file(os.path.join(broken, name), install.read_bytes(os.path.join(install.HERE, name)))
        install.write_file(os.path.join(broken, "copilot_retry_proxy.py"), b'VERSION = "99"\nraise SystemExit("boom")\n')
        original = install.start_and_check
        with mock.patch.object(install, "HERE", broken), mock.patch.object(
                install, "start_and_check", lambda *a: original(*a, timeout=4)):
            with self.assertRaisesRegex(install.InstallError, "boom"):
                self.run_command("install")
        self.assertEqual(install.read_bytes(install.INSTALL_INFO), source)
        original(install.Background(), self.port, proxy.VERSION)

        self.run_command("stop")
        self.assertEqual(self.run_command("status"), 1)
        self.run_command("uninstall")
        self.assertFalse(os.path.exists(install.PROGRAM_DIR))
        self.assertTrue(os.path.exists(install.SETTINGS))


if __name__ == "__main__":
    unittest.main()
