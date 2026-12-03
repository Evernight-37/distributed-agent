import json
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent_harness import executors
from agent_harness.broker import PullBackend
from agent_harness.codex_approvals import ApprovalMailbox
from agent_harness.collaboration_store import Store
from agent_harness.coordinator import Coordinator
from agent_harness.native_approvals import APPROVAL_PREFIX, DSH_APPROVAL_FEATURE
from agent_harness.pull_worker import Connector
from tests.helpers import provision_account


class DshApprovalRelayTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(self.enterContext(tempfile.TemporaryDirectory()))
        self.owner = provision_account(self.store, "owner", bootstrap=True)["id"]
        self.project = self.store.project_create(self.owner, "Project")["id"]
        self.backend = PullBackend(self.store)
        self.token = secrets.token_urlsafe(32)
        pair = self.backend.create_pair(self.owner, "device")
        self.backend.device_api("/api/device/enroll", {"pair_code": pair["pair_code"], "device_token": self.token})
        self.binding = {
            "project_id": self.project,
            "backend_project": "workspace",
            "name": "DSH Agent",
            "model": "deepseek-v4-flash",
            "executor": "dsh",
            "effort": "medium",
            "timeout": 120,
            "enabled": True,
            "stages": ["discuss"],
        }
        self.operation = {"kind": "command", "item_id": "call-1", "command": "Get-Location", "cwd": "/workspace"}
        self.approval_id = secrets.token_hex(16)

    def advertise(self, native=False):
        binding = {**self.binding, **({"native_approvals": True} if native else {})}
        return self.backend.device_api("/api/device/poll", {"bindings": [binding]}, self.token)

    def assignment(self, native=False):
        snapshot = self.advertise(native)
        self.assertIn(DSH_APPROVAL_FEATURE, snapshot["features"])
        with self.store.connect() as db:
            agent_id = db.execute("SELECT id FROM agents WHERE node='device'").fetchone()["id"]
        task = self.store.task(
            self.owner,
            {
                "project": self.project,
                "agent": agent_id,
                "title": "Check status",
                "instructions": "Check status",
                "acceptance": "State the working directory",
                "validation": "Read the output",
            },
        )["id"]
        Coordinator(self.store, self.backend).dispatch(task)
        return self.backend.device_api("/api/device/poll", {}, self.token)["jobs"][0]

    def request(self, job):
        return self.backend.device_api(
            "/api/device/native-approval",
            {
                "job_id": job["id"],
                "lease_id": job["lease_id"],
                "approval_id": self.approval_id,
                "operation": self.operation,
            },
            self.token,
        )["decision"]

    def card(self):
        return next(
            message["permission_request"]
            for message in self.store.project_view(self.owner, self.project)["messages"]
            if "permission_request" in message
        )

    def receiver(self):
        connector = object.__new__(Connector)
        connector.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        connector.config = {}
        connector.bindings = lambda: [self.binding]
        connector.configure = Mock()
        connector.executor = Mock(return_value={"status": "running"})
        connector.transport = lambda config, operation, data: self.backend.device_api(
            f"/api/device/{operation}", data, self.token
        )
        return connector

    def test_later_advertisement_does_not_upgrade_a_legacy_job_lease(self):
        job = self.assignment()
        self.assertNotIn("dsh_native_approvals", job)
        self.assertEqual(self.request(job), "cancelled")
        upgraded = self.advertise(native=True)
        self.assertNotIn("dsh_native_approvals", upgraded["jobs"][0])
        self.assertEqual(self.request(job), "cancelled")

    def test_sdk_assignment_and_relay_bind_decision_to_one_operation(self):
        job = self.assignment(native=True)
        self.assertIs(job["dsh_native_approvals"], True)
        connector = self.receiver()
        with (
            patch.object(executors, "model_kind", return_value=executors.DSH),
            patch.object(executors, "status_of", return_value={"found": True, "version": "0.2.2"}),
        ):
            self.assertIs(connector.advertisements()[0]["native_approvals"], True)
            receipt = connector.advance(connector.accept(job), dsh_native_approvals=True)
        self.assertIs(receipt["dsh_native_approvals"], True)
        prompt = json.loads(connector.executor.call_args.args[0]["prompt"])
        self.assertIs(prompt["dsh_native_approvals"], True)
        mailbox_dir = connector.root / "jobs" / receipt["local_id"]
        response = Mock()
        mailbox = ApprovalMailbox(mailbox_dir, response)
        mailbox.submit(7, self.operation)
        connector._service_native_approvals(receipt, False)
        mailbox.poll()
        response.assert_not_called()
        card = self.card()
        self.assertEqual(card["operation"], self.operation)
        self.assertIsNone(self.store.permission_decide(self.owner, self.project, card["id"], True)["task_id"])
        connector._service_native_approvals(receipt, False)
        mailbox.poll()
        response.assert_called_once_with(7, "approved")
        mailbox.submit(8, {**self.operation, "item_id": "call-2"})
        connector._service_native_approvals(receipt, False)
        mailbox.poll()
        response.assert_called_once_with(7, "approved")
        second_request = APPROVAL_PREFIX + mailbox.pending[8][0]
        self.assertEqual(
            self.store.permission_decide(self.owner, self.project, second_request, False)["state"], "denied"
        )
        connector._service_native_approvals(receipt, False)
        mailbox.poll()
        response.assert_called_with(8, "denied")
        self.assertEqual(response.call_count, 2)

    def test_withdrawn_capability_cannot_reopen_a_pending_approval(self):
        job = self.assignment(native=True)
        self.assertEqual(self.request(job), "pending")
        card = self.card()
        self.assertIn(job["id"], self.advertise()["cancellations"])
        with self.store.connect() as db:
            agent = db.execute("SELECT * FROM agents WHERE id=?", (job["agent_id"],)).fetchone()
            self.assertEqual(agent["dsh_native_approvals"], 2)
        self.advertise(native=True)
        self.assertEqual(self.request(job), "cancelled")
        self.assertEqual(self.store.permission_decide(self.owner, self.project, card["id"], True)["state"], "cancelled")

    def test_upgrade_retires_an_already_approved_whole_run_continuation(self):
        source = self.assignment()
        self.backend.device_api(
            "/api/device/report",
            {
                "job_id": source["id"],
                "lease_id": source["lease_id"],
                "state": "needs_review",
                "result": {"report": json.dumps({"reply": "", "request": {"reason": "Need another directory"}})},
            },
            self.token,
        )
        coordinator = Coordinator(self.store, self.backend)
        coordinator.collect()
        card = self.card()
        continuation = self.store.permission_decide(self.owner, self.project, card["id"], True)["task_id"]
        self.assertTrue(continuation)
        coordinator.dispatch(continuation)
        with self.store.connect() as db:
            queued = db.execute("SELECT job FROM tasks WHERE id=?", (continuation,)).fetchone()["job"]
        self.assertEqual(self.advertise(native=True)["jobs"], [])
        self.assertEqual(self.backend.status(queued)["status"], "cancelled")
        self.assertEqual(self.advertise()["jobs"], [])
        self.assertEqual(self.backend.status(queued)["status"], "cancelled")

    def test_receiver_rejects_sdk_jobs_without_the_supported_cli(self):
        job = self.assignment(native=True)
        connector = self.receiver()
        with (
            patch.object(executors, "model_kind", return_value=executors.DSH),
            patch.object(executors, "status_of", return_value={"found": True, "version": "0.2.1"}),
        ):
            self.assertNotIn("native_approvals", connector.advertisements()[0])
            receipt = connector.advance(connector.accept(job), dsh_native_approvals=True)
        self.assertEqual(receipt["result"]["status"], "failed")
        self.assertIn("requires a compatible DSH SDK", receipt["result"]["error"])
        connector.executor.assert_not_called()
