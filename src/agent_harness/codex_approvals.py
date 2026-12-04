"""Bridge native operation approvals to the receiver's leased task mailbox."""

import hashlib
import json
import re
import time
from uuid import uuid4

from agent_harness.common import read_json, write_json

FEATURE = "codex_native_approvals_v2"
COMMAND = "item/commandExecution/requestApproval"
FILE = "item/fileChange/requestApproval"
REQUEST_METHODS = (COMMAND, FILE)
REQUEST_FILE = re.compile(r"native-approval-([0-9a-f]{32})\.json")
RESULT_FILE = "native-approval-{}-result.json"
CANCEL_FILE = "native-approval-{}-cancel.json"
DELIVERED_FILE = "native-approval-{}-delivered.json"
ACKED_FILE = "native-approval-{}-acked.json"
MAX_BYTES = 24_000
REGISTRATION_TIMEOUT_SECONDS = 30


def operation_digest(operation):
    encoded = json.dumps(operation, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_BYTES:
        raise ValueError("Approval operation is too large to review")
    return hashlib.sha256(encoded).hexdigest()


class ApprovalMailbox:
    def __init__(self, directory, respond):
        self.directory = directory
        self.respond = respond
        self.pending = {}

    def cancel(self, request_id):
        token, _, _ = self.pending.pop(request_id)
        write_json(self.directory / CANCEL_FILE.format(token), True)

    def cancel_all(self):
        for request_id in list(self.pending):
            self.cancel(request_id)

    def poll(self):
        for request_id, (token, digest, expires) in list(self.pending.items()):
            path = self.directory / RESULT_FILE.format(token)
            result = read_json(path, {}, tolerant=True) if not path.is_symlink() else {}
            if not isinstance(result, dict) or result.get("digest") != digest:
                result = {}
            decision = result.get("decision")
            valid_until = result.get("valid_until")
            has_deadline = type(valid_until) in (int, float) and 0 < valid_until < float("inf")
            if decision in ("pending", "approved") and has_deadline:
                expires = valid_until
                self.pending[request_id] = (token, digest, expires)
            if time.monotonic() >= expires:
                self.cancel(request_id)
                self.respond(request_id, "cancelled")
            elif decision in ("denied", "cancelled", "expired") or decision == "approved" and has_deadline:
                self.respond(request_id, "cancelled" if decision == "expired" else decision)
                self.pending.pop(request_id)
                if decision == "approved":
                    write_json(self.directory / DELIVERED_FILE.format(token), {"digest": digest})

    def submit(self, request_id, operation):
        if request_id in self.pending:
            return
        if len(self.pending) >= 16:
            self.respond(request_id, "cancelled")
            return
        try:
            digest = operation_digest(operation)
            token = uuid4().hex
            write_json(self.directory / f"native-approval-{token}.json", {"action": operation})
        except (OSError, TypeError, ValueError, UnicodeError):
            self.respond(request_id, "denied")
            return
        self.pending[request_id] = (token, digest, time.monotonic() + REGISTRATION_TIMEOUT_SECONDS)


class CodexApprovals(ApprovalMailbox):
    def __init__(self, directory, server, thread_id, turn_id, enabled):
        super().__init__(directory, self.send_decision)
        self.server = server
        self.thread_id = thread_id
        self.turn_id = turn_id
        self.enabled = enabled
        self.items = {}

    def send_decision(self, request_id, state):
        decision = {"approved": "accept", "denied": "decline", "cancelled": "cancel"}[state]
        self.server.send({"id": request_id, "result": {"decision": decision}})

    def handle(self, event):
        method, params = event.get("method"), event.get("params") or {}
        if method == "serverRequest/resolved" and params.get("requestId") in self.pending:
            self.cancel(params["requestId"])
        if method in REQUEST_METHODS:
            self.request(event["id"], method, params)
            return True
        if params.get("turnId") == self.turn_id and params.get("threadId") == self.thread_id:
            item = params.get("item") or {}
            if method == "item/started" and item.get("type") in {"commandExecution", "fileChange"}:
                self.items[item["id"]] = item
            elif method == "item/completed":
                self.items.pop(item.get("id"), None)
        return False

    def request(self, request_id, method, params):
        if not self.enabled or params.get("threadId") != self.thread_id or params.get("turnId") != self.turn_id:
            self.respond(request_id, "cancelled")
            return
        if request_id in self.pending:
            return
        try:
            operation = self.operation(method, params)
        except (TypeError, ValueError):
            self.respond(request_id, "denied")
        else:
            self.submit(request_id, operation)

    def operation(self, method, params):
        item_id = params.get("itemId")
        if not isinstance(item_id, str) or not item_id:
            raise ValueError("Approval missing item identity")
        item = self.items.get(item_id, {})
        kind = "command" if method == COMMAND else "file"
        operation = {"kind": kind, "item_id": item_id}
        if reason := params.get("reason"):
            operation["reason"] = reason
        if kind == "command":
            allowed = params.get("availableDecisions")
            if allowed is not None and "accept" not in allowed:
                raise ValueError("This command does not support a one-time grant")
            network = params.get("networkApprovalContext")
            if network is not None:
                if not isinstance(network, dict) or not network.get("host") or not network.get("protocol"):
                    raise ValueError("Approval missing network destination")
                operation["network"] = {"host": network["host"], "protocol": network["protocol"]}
            elif command := params.get("command") or item.get("command"):
                operation["command"] = command
            else:
                raise ValueError("Approval missing command or network destination")
            if cwd := params.get("cwd") or item.get("cwd"):
                operation["cwd"] = cwd
            if permissions := params.get("additionalPermissions"):
                operation["additional_permissions"] = permissions
        else:
            changes = [change["path"] for change in item.get("changes", []) if isinstance(change.get("path"), str)]
            if changes:
                operation["changes"] = changes
            if root := params.get("grantRoot"):
                operation["grant_root"] = root
            if not changes:
                raise ValueError("Approval missing affected files")
        return operation
