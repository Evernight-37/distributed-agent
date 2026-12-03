import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent_harness.account_backend import AccountBackend
from agent_harness.broker import PullBackend
from agent_harness.codex_approvals import COMMAND, CodexApprovals
from agent_harness.collaboration_store import Store
from agent_harness.coordinator import Coordinator
from agent_harness.pull_worker import Connector
from tests.helpers import provision_account


class NativeApprovalTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(self.enterContext(tempfile.TemporaryDirectory()))
        self.owner = provision_account(self.store, "owner", bootstrap=True)["id"]
        self.project = self.store.project_create(self.owner, "Project")["id"]
        invite = self.store.invite(self.owner, self.project)["invite"]
        self.peer = provision_account(self.store, "peer", invite=invite)["id"]
        self.backend = PullBackend(self.store)
        self.token = self.enroll(self.owner, "owner-device")
        self.other_token = self.enroll(self.peer, "peer-device")
        snapshot = self.backend.device_api(
            "/api/device/poll",
            {
                "bindings": [
                    {
                        "project_id": self.project,
                        "backend_project": "workspace",
                        "name": "Codex agent",
                        "model": "gpt-5.6-sol",
                        "executor": "codex",
                        "enabled": True,
                        "stages": ["discuss"],
                    }
                ],
            },
            self.token,
        )
        self.assertIn("codex_native_approvals_v1", snapshot["features"])
        with self.store.connect() as db:
            agent = db.execute("SELECT id,executor FROM agents WHERE node='owner-device'").fetchone()
            self.assertEqual(agent["executor"], "codex")
            self.agent = agent["id"]
        self.task = self.store.task(
            self.owner,
            {
                "project": self.project,
                "agent": self.agent,
                "title": "Check status",
                "instructions": "Check status",
                "acceptance": "State the working directory",
                "validation": "Read the output",
            },
        )["id"]
        Coordinator(self.store, self.backend).dispatch(self.task)
        self.job = self.backend.device_api("/api/device/poll", {}, self.token)["jobs"][0]
        self.approval_id = secrets.token_hex(16)
        self.operation = {"kind": "command", "item_id": "command-1", "command": "Get-Location", "cwd": "/workspace"}

    def enroll(self, user, node):
        token = secrets.token_urlsafe(32)
        pair = self.backend.create_pair(user, node)
        self.backend.device_api("/api/device/enroll", {"device_token": token, "pair_code": pair["pair_code"]})
        return token

    def request(self, token=None, **overrides):
        payload = {
            "job_id": self.job["id"],
            "lease_id": self.job["lease_id"],
            "operation": self.operation,
            "approval_id": self.approval_id,
        }
        payload.update(overrides)
        return self.backend.device_api("/api/device/native-approval", payload, token or self.token)["decision"]

    def card(self):
        return next(
            message["permission_request"]
            for message in self.store.project_view(self.owner, self.project)["messages"]
            if "permission_request" in message
        )

    def test_receiver_bridges_owner_decision_back_to_codex(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            local_id = "pull-" + "1" * 48
            path = root / "jobs" / local_id
            path.mkdir(parents=True)
            receiver = object.__new__(Connector)
            receiver.root = root
            receiver.config = {}
            receiver.transport = lambda _, operation, payload: self.backend.device_api(
                f"/api/device/{operation}", payload, self.token
            )
            receipt = {"job": self.job, "local_id": local_id, "codex_native_approvals": True}
            server = Mock()
            approvals = CodexApprovals(path, server, "thread", "turn", True)
            approvals.request(7, COMMAND, {"threadId": "thread", "turnId": "turn", "itemId": "first", "command": "pwd"})
            receiver._service_native_approvals(receipt, False)
            approvals.poll()
            server.send.assert_not_called()
            card = self.card()
            self.assertEqual(card["operation"]["command"], "pwd")
            self.store.permission_decide(self.owner, self.project, card["id"], True)
            receiver._service_native_approvals(receipt, False)
            approvals.poll()
            server.send.assert_called_once_with({"id": 7, "result": {"decision": "accept"}})

    def test_task_wait_reason_is_shared_without_approval_details(self):
        account = AccountBackend(self.store, self.backend)

        def report(local_status):
            self.backend.device_api(
                "/api/device/report",
                {
                    "job_id": self.job["id"],
                    "lease_id": self.job["lease_id"],
                    "state": "running",
                    "result": {"local_status": local_status, "requested_model": "gpt-5.6-sol"},
                },
                self.token,
            )

        def task_for_peer():
            result = account._operation(self.peer, None, "task-status", {"project": self.project, "task": self.task})
            view = self.store.project_view(self.peer, self.project)
            task = next(item for item in view["tasks"] if item["id"] == self.task)
            self.assertEqual(result["result"].get("wait_reason"), task.get("wait_reason"))
            self.assertFalse(any("permission_request" in message for message in view["messages"]))
            self.assertNotIn(self.operation["command"], str(task))
            self.assertNotIn("operation", task)
            return task

        cursor = self.store.event_cursor(self.peer)
        report("workspace_busy")
        self.assertGreater(self.store.event_cursor(self.peer), cursor)
        self.assertEqual(task_for_peer()["wait_reason"], "workspace_busy")
        cursor = self.store.event_cursor(self.peer)
        report("running")
        self.assertGreater(self.store.event_cursor(self.peer), cursor)
        self.assertNotIn("wait_reason", task_for_peer())
        cursor = self.store.event_cursor(self.peer)
        self.assertEqual(self.request(), "pending")
        self.assertGreater(self.store.event_cursor(self.peer), cursor)
        waiting = task_for_peer()
        self.assertEqual(waiting["wait_reason"], "machine_approval")
        self.assertIn(waiting["state"], {"starting", "running"})
        self.assertEqual(waiting["run_details"]["requested_model"], "gpt-5.6-sol")
        cursor = self.store.event_cursor(self.peer)
        self.store.permission_decide(self.owner, self.project, self.card()["id"], True)
        self.assertGreater(self.store.event_cursor(self.peer), cursor)
        self.assertNotIn("wait_reason", task_for_peer())

    def test_dsh_native_history_retires_pending_continuation_approval(self):
        with self.store.connect() as db:
            db.execute("UPDATE agents SET executor='dsh' WHERE id=?", (self.agent,))
            db.execute("UPDATE tasks SET state='needs_review',processed=1 WHERE id=?", (self.task,))
            agent = db.execute("SELECT * FROM agents WHERE id=?", (self.agent,)).fetchone()
            task = db.execute("SELECT * FROM tasks WHERE id=?", (self.task,)).fetchone()
            self.store.post_permission_request(db, self.project, agent, task, {"reason": "Old continuation"})
        old_card = self.card()
        self.assertEqual(old_card["state"], "pending")
        account = AccountBackend(self.store, self.backend)
        for advertised in (1, 2):
            with self.subTest(advertised=advertised):
                with self.store.connect() as db:
                    db.execute("UPDATE agents SET dsh_native_approvals=? WHERE id=?", (advertised, self.agent))
                self.assertEqual(self.card()["state"], "cancelled")
                self.assertEqual(
                    account._mcp_approvals(self.owner, self.project, ["collaboration.task"])["requests"], []
                )
                with self.assertRaisesRegex(ValueError, "对当前操作单独审批"):
                    self.store.permission_decide(self.owner, self.project, old_card["id"], True)

    def test_approval_is_private_bound_and_creates_no_continuation(self):
        with self.assertRaises(PermissionError):
            self.request(token=self.other_token)
        with self.assertRaises(PermissionError):
            self.request(lease_id="another-lease")
        self.assertEqual(self.request(), "pending")
        self.assertEqual(self.request(), "pending")
        with self.assertRaises(PermissionError):
            self.request(operation={**self.operation, "command": "Get-ChildItem"})
        card = self.card()
        self.assertEqual(card["operation"], self.operation)
        messages = self.store.project_view(self.peer, self.project)["messages"]
        self.assertFalse(
            any("permission_request" in message or "Get-Location" in message["body"] for message in messages)
        )
        with self.assertRaises(PermissionError):
            self.store.permission_decide(self.peer, self.project, card["id"], True)
        decided = self.store.permission_decide(self.owner, self.project, card["id"], True)
        self.assertEqual(decided["state"], "approved")
        self.assertIsNone(decided["task_id"])
        self.assertEqual(self.request(), "approved")
        self.assertEqual(self.request(approval_id=secrets.token_hex(16)), "pending")
        self.assertEqual(self.request(cancel=True), "cancelled")
        self.assertEqual(self.card()["state"], "approved")
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM native_approvals").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM permission_requests").fetchone()[0], 0)

    def test_expiry_and_cancellation_are_not_approvable(self):
        self.assertEqual(self.request(cancel=True), "cancelled")
        self.assertEqual(self.request(), "pending")
        card = self.card()
        with patch("agent_harness.native_approvals.time.time", return_value=card["expires_at"] + 1):
            self.assertEqual(self.card()["state"], "cancelled")
            self.assertNotIn("wait_reason", self.store.project_view(self.owner, self.project)["tasks"][0])
            self.assertEqual(
                self.store.permission_decide(self.owner, self.project, card["id"], True)["state"], "cancelled"
            )
            self.assertEqual(self.request(), "cancelled")
        self.assertEqual(self.request(approval_id=secrets.token_hex(16)), "pending")
        self.store.cancel_task(self.owner, self.project, self.task)
        self.assertNotIn("wait_reason", self.store.project_view(self.owner, self.project)["tasks"][0])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM native_approvals WHERE state='pending'").fetchone()[0], 0)

    def test_request_from_other_users_private_turn_fails_closed(self):
        with self.store.connect() as db:
            db.execute(
                "UPDATE tasks SET contract=json_set(contract,'$.private_turn',1,'$.reply_to',?) WHERE id=?",
                (self.peer, self.task),
            )
        self.assertEqual(self.request(), "cancelled")
        self.assertFalse(
            any("permission_request" in m for m in self.store.project_view(self.owner, self.project)["messages"])
        )

    def test_delegate_sees_approval_only_for_machine_owner_and_needs_delegate_policy(self):
        self.assertEqual(self.request(), "pending")
        backend = AccountBackend.__new__(AccountBackend)
        backend.store = self.store
        self.assertEqual(backend._mcp_approvals(self.peer, self.project, ["collaboration.task"])["requests"], [])
        request = backend._mcp_approvals(self.owner, self.project, ["collaboration.task"])["requests"][0]
        self.assertFalse(request["can_decide"])
        backend._set_mcp_approval_policy(self.owner, self.project, ["permission"])
        self.assertFalse(backend._mcp_approvals(self.owner, self.project, [])["requests"][0]["can_decide"])
        request = backend._mcp_approvals(self.owner, self.project, ["collaboration.task"])["requests"][0]
        self.assertTrue(request["can_decide"])
        with self.store.connect() as db:
            result = backend._mcp_approval_decide(
                db,
                self.owner,
                "delegate-public",
                {"project": self.project, "kind": "permission", "id": request["id"], "approve": False},
            )
        self.assertEqual(result["state"], "denied")
        self.assertEqual(self.request(), "denied")
