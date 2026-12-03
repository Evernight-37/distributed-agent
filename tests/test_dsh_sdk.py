import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent_harness import dsh_sdk, executors
from agent_harness.codex_approvals import REQUEST_FILE, RESULT_FILE, operation_digest
from agent_harness.common import write_json


class DshSdkTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.server = Mock()
        self.turn = dsh_sdk.DshTurn(self.server, self.directory, str(self.directory), "root", True, Mock())

    def call(self, call_id, name, args, session="root"):
        self.turn.event(
            {
                "method": "session.event",
                "params": {
                    "sessionId": session,
                    "event": {
                        "type": "tool/call",
                        "data": {
                            "callId": call_id,
                            "name": name,
                            "arguments": json.dumps(args),
                        },
                    },
                },
            }
        )

    def ask(self, request_id, call_id, name, session="root"):
        self.turn.event(
            {
                "id": request_id,
                "method": "approval/request",
                "params": {"sessionId": session, "callId": call_id, "toolName": name},
            }
        )

    def test_separate_real_tool_parameters_and_one_time_reply(self):
        self.call("a", "pwsh", {"command": "echo test", "workdir": "work", "sandbox_permissions": "danger-full-access"})
        self.call("b", "write", {"file_path": "output.txt", "content": "test"})
        self.ask("one", "a", "pwsh")
        self.ask("two", "b", "write")
        self.server.send.assert_not_called()
        operations = {
            value["item_id"]: (match[1], value)
            for path in self.directory.iterdir()
            if (match := REQUEST_FILE.fullmatch(path.name))
            if (value := json.loads(path.read_text(encoding="utf-8"))["action"])
        }
        command = operations["a"][1]
        self.assertEqual(command["command"], "echo test")
        self.assertEqual(command["cwd"], str(self.directory / "work"))
        self.assertEqual(command["additional_permissions"], {"sandbox_mode": "danger-full-access"})
        self.assertEqual(operations["b"][1]["changes"], [str(self.directory / "output.txt")])
        token, operation = operations["a"]
        write_json(
            self.directory / RESULT_FILE.format(token), {"decision": "approved", "digest": operation_digest(operation)}
        )
        self.turn.mailbox.poll()
        self.server.send.assert_called_once_with({"id": "one", "result": {"outcome": "allowed-once"}})
        self.assertEqual(set(self.turn.mailbox.pending), {"two"})
        self.ask("reused", "a", "pwsh")
        self.server.send.assert_called_with({"id": "reused", "result": {"outcome": "rejected"}})

    def test_unknown_or_foreign_operation_is_rejected(self):
        self.call("shared", "write", {"file_path": "elsewhere"}, "descendant")
        self.ask("other", "shared", "write")
        self.call("a", "write", {"file_path": "some.txt"})
        self.ask("wrong", "a", "pwsh")
        self.call("b", "unknown", {"file_path": "some.txt"})
        self.ask("unsupported", "b", "unknown")
        self.assertEqual(
            [call.args[0]["result"]["outcome"] for call in self.server.send.call_args_list], ["rejected"] * 3
        )
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_resumed_turn_checks_permission_and_directory_before_sending_work(self):
        def rpc(method, params, **kwargs):
            if method == "session/query":
                self.assertEqual(params["contentBlocks"][0]["text"], "/permission workspace-write")
                return {"kind": "command", "execution": {"result": {"kind": "success"}}}
            if method == "session/working-directory/get":
                return {"cwd": str(self.directory)}
            return {}

        self.server.initialization = {"serverInfo": {"name": "deepseek-harness-sdk-runtime"}}
        self.server.call.side_effect = rpc
        self.server.request.return_value = 6
        self.server.event.side_effect = [
            {
                "method": "session.event",
                "params": {
                    "sessionId": "previous",
                    "event": {
                        "type": "turn/end",
                        "data": {
                            "reason": {"kind": "completed"},
                        },
                    },
                },
            },
            {"id": 6, "result": {}},
        ]
        with patch.object(dsh_sdk, "AppServer", return_value=self.server) as launcher:
            result = dsh_sdk.run(
                ["dsh"],
                str(self.directory),
                {},
                None,
                self.directory,
                "previous",
                "continue",
                provider="deepseek-official",
                model="deepseek-flash",
                effort=None,
                approvals=True,
                seconds=30,
                start=Mock(),
                emit=Mock(),
            )
        self.assertTrue(launcher.call_args.kwargs["initialize_params"]["approvalRequests"])
        self.assertEqual(result, (0, False, False))
        self.assertEqual(
            [call.args[0] for call in self.server.call.call_args_list],
            ["session/resume", "session/query", "session/working-directory/get", "session/prompt", "shutdown"],
        )

    def test_sdk_deployment_uses_workspace_write_and_ask_instead_of_headless(self):
        argv = executors.dsh_sdk_command(
            self.directory,
            "dsh",
            {"model": "deepseek-flash", "effort": "default"},
            self.directory,
            auth=("deepseek-official", None),
            approvals=True,
        )
        self.assertEqual(argv[1:3], ["--profile", "sdk"])
        patch = {row["id"]: row for row in json.loads(Path(argv[-1]).read_text(encoding="utf-8")) if "id" in row}
        self.assertEqual(patch["sandbox-policy"]["config"]["mode"], "workspace-write")
        self.assertEqual(patch["permission"]["config"]["presets"]["workspace-write"]["approval"], "ask")
        self.assertEqual(patch["permission"]["config"]["presets"]["danger-full-access"]["approval"], "never")
        self.assertTrue(patch["schedule"]["disabled"])
