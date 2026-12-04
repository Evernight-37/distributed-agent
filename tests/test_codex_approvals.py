import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from agent_harness.appserver_client import AppServer
from agent_harness.codex_approvals import CANCEL_FILE, COMMAND, REQUEST_METHODS, RESULT_FILE, CodexApprovals
from agent_harness.common import write_json
from agent_harness.pull_worker import Connector


class CodexApprovalBridgeTests(unittest.TestCase):
    def test_native_command_waits_on_the_same_app_server_request(self):
        peer = """
import json, sys
def receive():
    return json.loads(sys.stdin.readline())
def send(**message):
    print(json.dumps(message), flush=True)
send(id=receive()['id'], result={})
assert receive()['method'] == 'initialized'
start = receive()
send(id=77, method='item/commandExecution/requestApproval', params={
    'threadId': 'thread', 'turnId': 'turn', 'itemId': 'operation', 'command': 'echo harmless', 'cwd': 'workspace',
})
send(id=start['id'], result={'turn': {'id': 'turn'}})
send(method='observed', params=receive())
"""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            local_id = "pull-" + "1" * 48
            path = root / "jobs" / local_id
            path.mkdir(parents=True)
            server = AppServer(
                [sys.executable, "-u", "-c", peer],
                None,
                os.environ,
                subprocess.DEVNULL,
                deferred_requests=REQUEST_METHODS,
            )
            try:
                turn_id = server.call("turn/start", {})["turn"]["id"]
                approvals = CodexApprovals(path, server, "thread", turn_id, True)
                self.assertTrue(approvals.handle(server.event(2)))
                connector = object.__new__(Connector)
                connector.root = root
                connector.config = {}
                connector.transport = Mock(
                    side_effect=[
                        {"decision": "pending", "remaining_ms": 300_000},
                        {"decision": "approved", "remaining_ms": 299_000},
                        TimeoutError("receipt was delayed"),
                        {"decision": "delivered"},
                    ]
                )
                receipt = {
                    "job": {"id": "job", "kind": "task", "lease_id": "lease"},
                    "local_id": local_id,
                    "codex_native_approvals": True,
                }
                connector._service_native_approvals(receipt, False)
                approvals.poll()
                self.assertEqual(len(approvals.pending), 1)
                connector._service_native_approvals(receipt, False)
                sent = connector.transport.call_args.args
                self.assertEqual(sent[1], "native-approval")
                self.assertEqual(sent[2]["operation"]["command"], "echo harmless")
                self.assertEqual(sent, connector.transport.call_args_list[0].args)
                approvals.poll()
                self.assertEqual(server.event(2)["params"], {"id": 77, "result": {"decision": "accept"}})
                self.assertFalse(approvals.pending)
                connector._service_native_approvals(receipt, True)
                self.assertTrue(receipt.pop("native_approval_updates_pending"))
                connector._service_native_approvals(receipt, True)
                self.assertTrue(connector.transport.call_args.args[2]["delivered"])
                self.assertNotIn("cancel", connector.transport.call_args.args[2])
                connector._service_native_approvals(receipt, True)
                self.assertEqual(connector.transport.call_count, 4)
            finally:
                server.close()
                server.process.stdout.close()

    def test_wrong_turn_session_only_and_late_grants_cannot_approve(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            server = Mock()
            approvals = CodexApprovals(path, server, "thread", "turn", True)
            params = {"threadId": "thread", "turnId": "turn", "itemId": "first", "command": "echo first"}
            approvals.request(1, COMMAND, {**params, "turnId": "other"})
            server.send.assert_called_once_with({"id": 1, "result": {"decision": "cancel"}})
            approvals.request(2, COMMAND, {**params, "availableDecisions": ["acceptForSession"]})
            server.send.assert_called_with({"id": 2, "result": {"decision": "decline"}})
            approvals.request(3, COMMAND, params)
            token, digest, _ = approvals.pending[3]
            write_json(path / RESULT_FILE.format(token), {"decision": "approved", "digest": "another-operation"})
            approvals.poll()
            self.assertEqual(server.send.call_count, 2)
            approvals.handle({"method": "serverRequest/resolved", "params": {"requestId": 3}})
            self.assertTrue((path / CANCEL_FILE.format(token)).exists())
            write_json(path / RESULT_FILE.format(token), {"decision": "approved", "digest": digest})
            approvals.poll()
            self.assertEqual(server.send.call_count, 2)

            approvals.request(4, COMMAND, params)
            token, digest, _ = approvals.pending[4]
            write_json(
                path / RESULT_FILE.format(token),
                {"decision": "approved", "digest": digest, "valid_until": time.monotonic() - 1},
            )
            approvals.poll()
            self.assertTrue((path / CANCEL_FILE.format(token)).is_file())
            self.assertEqual(server.send.call_args.args[0], {"id": 4, "result": {"decision": "cancel"}})
