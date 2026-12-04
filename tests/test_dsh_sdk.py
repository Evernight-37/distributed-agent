import json
import os
import subprocess
import sys
import tempfile
import time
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
            self.directory / RESULT_FILE.format(token),
            {"decision": "approved", "digest": operation_digest(operation), "valid_until": time.monotonic() + 30},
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
        self.server.request.side_effect = [5, 6]
        self.server.event.side_effect = [
            {"id": 5, "result": {}},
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
            ["session/resume", "session/query", "session/working-directory/get", "shutdown"],
        )
        self.assertEqual(
            [call.args[0] for call in self.server.request.call_args_list], ["session/prompt", "session/wait"]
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


SDK_PEER = r"""
import hashlib, json, os, subprocess, sys, time
from pathlib import Path

def send(message):
    print(json.dumps(message), flush=True)

def event(session_id, kind, data):
    send({"method": "session.event", "params": {
        "sessionId": session_id, "event": {"type": kind, "data": data},
    }})

mode = sys.argv[1]
for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    with Path("requests").open("a", encoding="utf-8") as log:
        print(method, file=log)
    if method == "initialize":
        if mode in {"cancel", "launcher_exit"}:
            child = 'from pathlib import Path; import time; Path("child-ready").touch(); time.sleep(1.25); Path("child-survived").touch()'
            subprocess.Popen([sys.executable, "-c", child])
            while not Path("child-ready").exists():
                time.sleep(0.01)
            Path("cancel.json").touch()
            if mode == "launcher_exit":
                break
            time.sleep(3)
        elif mode == "initialize":
            time.sleep(1.35)
        elif mode == "wait":
            time.sleep(0.55)
        result = {"serverInfo": {"name": "deepseek-harness-sdk-runtime"}}
    elif method == "session/query":
        result = {"kind": "command", "execution": {"result": {"kind": "success"}}}
    elif method == "session/working-directory/get":
        result = {"cwd": os.getcwd()}
    elif method == "session/prompt" and mode == "approval":
        session = request["params"]["sessionId"]
        event(session, "tool/call", {"callId": "c1", "name": "write", "arguments": '{"file_path":"example.txt"}'})
        send({"method": "approval/request", "id": "a1", "params": {
            "sessionId": session, "callId": "c1", "toolName": "write",
        }})
        time.sleep(1.25)
        path, = Path().glob("native-approval-*.json")
        operation = json.loads(path.read_text(encoding="utf-8"))["action"]
        digest = hashlib.sha256(json.dumps(operation, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
        result_path = path.with_name(path.stem + "-result.json")
        result_path.write_text(json.dumps({"decision": "denied", "digest": digest}), encoding="utf-8")
        assert json.loads(sys.stdin.readline())["result"]["outcome"] == "rejected"
        result = {}
    elif method == "session/wait":
        if mode == "wait":
            time.sleep(0.7)
        event(request["params"]["sessionId"], "turn/end", {"reason": {"kind": "completed"}})
        result = {}
    else:
        result = {}
    send({"id": request["id"], "result": result})
    if method == "session/working-directory/get" and mode == "blocked_write":
        time.sleep(3)
"""


class DshSdkProcessTests(unittest.TestCase):
    def run_peer(self, mode, prompt="do work"):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        started = Mock()
        before = time.monotonic()
        outcome = dsh_sdk.run(
            [sys.executable, "-u", "-c", SDK_PEER, mode],
            str(directory),
            os.environ,
            subprocess.DEVNULL,
            directory,
            "previous-session",
            prompt,
            provider="deepseek-official",
            model="deepseek-flash",
            effort=None,
            approvals=True,
            seconds=1,
            start=started,
            emit=Mock(),
        )
        return outcome, (directory / "requests").read_text().splitlines(), started, time.monotonic() - before, directory

    def test_slow_initialize_cannot_spend_a_second_budget_on_a_turn(self):
        outcome, requests, started, elapsed, _ = self.run_peer("initialize")
        self.assertEqual(outcome, (1, False, True))
        self.assertEqual(requests, ["initialize"])
        started.assert_not_called()
        self.assertLess(elapsed, 2.0)

    def test_cancel_during_initialize_reaps_the_sdk_tree_without_sending_a_turn(self):
        directories = []
        for mode in ("cancel", "launcher_exit"):
            with self.subTest(mode=mode):
                outcome, requests, started, elapsed, directory = self.run_peer(mode)
                self.assertEqual(outcome, (1, True, False))
                self.assertEqual(requests, ["initialize"])
                started.assert_not_called()
                self.assertLess(elapsed, 1.25)
                self.assertTrue((directory / "child-ready").exists())
                directories.append(directory)
        time.sleep(1.25)
        for directory in directories:
            self.assertFalse((directory / "child-survived").exists())

    def test_wait_uses_only_the_time_left_after_startup(self):
        outcome, requests, started, _, _ = self.run_peer("wait")
        self.assertEqual(outcome, (1, False, True))
        self.assertIn("session/wait", requests)
        started.assert_called_once()

    def test_unresponsive_peer_cannot_block_a_large_prompt_write_past_the_deadline(self):
        outcome, requests, started, elapsed, _ = self.run_peer("blocked_write", "x" * 1_000_000)
        self.assertEqual(outcome, (1, False, True))
        self.assertNotIn("session/prompt", requests)
        started.assert_called_once()
        self.assertLess(elapsed, 2.0)

    def test_approval_pending_before_prompt_ack_pauses_the_budget(self):
        outcome, requests, started, elapsed, _ = self.run_peer("approval")
        self.assertEqual(outcome, (0, False, False))
        self.assertEqual(requests[-3:], ["session/prompt", "session/wait", "shutdown"])
        started.assert_called_once()
        self.assertGreater(elapsed, 1.0)
