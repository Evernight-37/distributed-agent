import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent_harness import codex_local_auth, warm_worker
from agent_harness.appserver_client import AppServerRequestError
from agent_harness.codex_local_auth import CodexLoginBridge, isolated_environment, read_local_login


class CodexLocalAuthTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.personal = self.root / "personal"
        self.personal.mkdir()
        self.auth = self.personal / "auth.json"
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(self.personal)}))

    def login(self, token="original", account="account"):
        self.auth.write_text(json.dumps({"tokens": {"access_token": token, "account_id": account}}), encoding="utf-8")

    def test_reads_existing_account_without_copying_auth(self):
        self.login()
        source = self.auth.read_bytes()
        env = isolated_environment(
            self.root, {**os.environ, "OPENAI_API_KEY": "ambient", "CODEX_ACCESS_TOKEN": "ambient"}
        )
        private = self.root / "executor-state" / "codex"
        self.assertEqual(env["CODEX_HOME"], str(private))
        self.assertEqual(env["CODEX_SQLITE_HOME"], str(private))
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("CODEX_ACCESS_TOKEN", env)
        bridge = CodexLoginBridge()
        server = Mock()
        server.call.return_value = {"type": "chatgptAuthTokens"}
        login = read_local_login()
        bridge.authorize(server, login)
        bridge.authorize(server, login)
        server.call.assert_called_once_with(
            "account/login/start",
            {"type": "chatgptAuthTokens", "accessToken": "original", "chatgptAccountId": "account"},
            20,
        )
        self.assertEqual(self.auth.read_bytes(), source)
        self.assertFalse((private / "auth.json").exists())

    def test_refresh_reads_new_token_for_same_account_only(self):
        self.login()
        bridge = CodexLoginBridge()
        bridge.current = read_local_login()
        with self.assertRaisesRegex(AppServerRequestError, "尚未更新"):
            bridge.refresh({})
        self.login("new")
        self.assertEqual(bridge.refresh({})["accessToken"], "new")
        self.login("other", "different-account")
        with self.assertRaisesRegex(AppServerRequestError, "账户已切换"):
            bridge.refresh({})
        self.auth.unlink()
        with self.assertRaisesRegex(AppServerRequestError, "未找到可复用"):
            bridge.refresh({})

    def test_windows_prefers_mxc_unless_locally_disabled(self):
        config = self.personal / "config.toml"
        with patch.object(codex_local_auth, "os", SimpleNamespace(name="nt", environ=os.environ)):
            self.assertEqual(codex_local_auth.windows_sandbox_configuration(), ("elevated", True))
            config.write_text('[windows]\nsandbox = "unelevated"\n', encoding="utf-8")
            self.assertEqual(codex_local_auth.windows_sandbox_configuration(), ("unelevated", True))
            config.write_text('[windows]\nsandbox = "elevated"\n[features]\nprefer_mxc = false\n', encoding="utf-8")
            self.assertEqual(codex_local_auth.windows_sandbox_configuration(), ("elevated", False))

    def test_receiver_restarts_app_server_on_directory_change(self):
        self.login()
        receiver = self.root / "receiver"
        receiver.mkdir()
        first_dir = self.root / "first"
        second_dir = self.root / "second"
        first_dir.mkdir()
        second_dir.mkdir()
        launched = []

        def fake_server(command, cwd, env, stderr, **options):
            self.assertIn('windows.sandbox="elevated"', command)
            self.assertIn("features.prefer_mxc=true", command)
            server = Mock()
            server.process.poll.return_value = None

            def call(method, params, timeout):
                if method == "account/login/start":
                    self.assertIn("account/chatgptAuthTokens/refresh", options["request_handlers"])
                    return {"type": "chatgptAuthTokens"}
                return {"config": {"mcp_servers": {}, "windows": {"sandbox": "elevated"}}}

            server.call.side_effect = call
            launched.append((cwd, env, server))
            return server

        with (
            patch.object(warm_worker, "ROOT", receiver),
            patch.object(warm_worker, "project_dir", return_value=receiver),
            patch.object(warm_worker, "mcp_names", return_value=[]),
            patch.object(warm_worker, "server_command", return_value=["codex"]),
            patch.object(warm_worker, "AppServer", side_effect=fake_server),
            patch.object(warm_worker, "windows_sandbox_configuration", return_value=("elevated", True)),
        ):
            manager = warm_worker.WarmManager("project")
            try:
                first = manager.ensure_server("discuss", str(first_dir), login=read_local_login())
                self.assertIs(manager.ensure_server("discuss", str(first_dir), login=read_local_login()), first)
                second = manager.ensure_server("discuss", str(second_dir), login=read_local_login())
                self.assertIsNot(first, second)
                first.close.assert_called_once()
                self.assertEqual(launched[-1][1]["CODEX_HOME"], str(receiver / "executor-state" / "codex"))
                self.assertEqual(launched[-1][0], str(second_dir))
                self.assertEqual(manager.windows_sandbox, ("elevated", True))
            finally:
                manager.close_server()

    def test_receiver_rejects_windows_server_without_the_required_sandbox(self):
        self.login()
        receiver = self.root / "receiver"
        receiver.mkdir()
        server = Mock()
        server.call.return_value = {"config": {"mcp_servers": {}}}
        with (
            patch.object(warm_worker, "ROOT", receiver),
            patch.object(warm_worker, "project_dir", return_value=receiver),
            patch.object(warm_worker, "mcp_names", return_value=[]),
            patch.object(warm_worker, "server_command", return_value=["codex"]),
            patch.object(warm_worker, "AppServer", side_effect=[Mock(), server]),
            patch.object(warm_worker, "windows_sandbox_configuration", return_value=("elevated", False)),
        ):
            manager = warm_worker.WarmManager("project")
            with self.assertRaisesRegex(RuntimeError, "未能启用要求的 Windows 沙箱"):
                manager.ensure_server("discuss", str(self.root), login=read_local_login())
            server.close.assert_called_once()
