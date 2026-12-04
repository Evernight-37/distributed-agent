"""Run a managed DSH turn through its bidirectional SDK protocol."""

import json
import time
from pathlib import Path
from uuid import uuid4

from agent_harness.appserver_client import AppServer
from agent_harness.codex_approvals import ApprovalMailbox

APPROVAL_METHOD = "approval/request"
SESSION_PRESET = "workspace-write"


class _TurnStopped(Exception):
    def __init__(self, cancelled):
        self.outcome = (1, cancelled, not cancelled)


class _ExecutionBudget:
    def __init__(self, directory, seconds):
        self.cancel_file = directory / "cancel.json"
        self.deadline = time.monotonic() + seconds
        self.paused_at = None

    def check(self):
        if self.cancel_file.exists():
            raise _TurnStopped(cancelled=True)
        if self.paused_at is not None:
            return 0.1
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise _TurnStopped(cancelled=False)
        return min(0.1, remaining)

    def approval_wait(self, waiting):
        if waiting and self.paused_at is None:
            self.check()
            self.paused_at = time.monotonic()
        elif not waiting and self.paused_at is not None:
            self.deadline += time.monotonic() - self.paused_at
            self.paused_at = None


class DshTurn:
    def __init__(self, server, directory, cwd, session, approvals, emit, budget=None):
        self.server = server
        self.cwd = cwd
        self.session = session
        self.approvals = approvals
        self.emit = emit
        self.budget = budget
        self.mailbox = ApprovalMailbox(directory, self.respond)
        self.calls = {}
        self.requests = {}
        self.reason = None
        self.text = ""

    def respond(self, request, state):
        self.requests.pop(request, None)
        if self.budget is not None:
            self.budget.approval_wait(any(pending != request for pending in self.mailbox.pending))
        result = {"approved": "allowed-once", "denied": "rejected", "cancelled": "cancelled"}[state]
        self.server.send({"id": request, "result": {"outcome": result}})

    def approval(self, request, params):
        call = params.get("callId")
        record = (
            self.calls.pop(call, None) if isinstance(call, str) and params.get("sessionId") == self.session else None
        )
        if not self.approvals or not record or params.get("toolName") != record.get("name"):
            self.respond(request, "denied")
            return
        try:
            raw = record.get("arguments")
            if not isinstance(raw, str) or len(raw) > 24000:
                raise ValueError("Unreviewable tool arguments")
            args = json.loads(raw)
            if not isinstance(args, dict):
                raise ValueError("Invalid tool arguments")
            operation = self.operation(call, params, args)
        except (OSError, RuntimeError, TypeError, ValueError):
            self.respond(request, "denied")
            return
        self.mailbox.submit(request, operation)
        if request in self.mailbox.pending:
            self.requests[request] = call

    def operation(self, call, params, args):
        name = params["toolName"]
        operation = {"item_id": call}
        if reason := params.get("reason"):
            operation["reason"] = reason
        if mode := args.get("sandbox_permissions"):
            if mode not in ("workspace-write", "danger-full-access"):
                raise ValueError("Invalid requested sandbox mode")
            operation["additional_permissions"] = {"sandbox_mode": mode}
        if name in {"bash", "pwsh"} and isinstance(args.get("command"), str) and args["command"].strip():
            operation.update(kind="command", command=args["command"], cwd=self.path(args.get("workdir") or self.cwd))
            if args.get("run_in_background") is True:
                operation.setdefault("additional_permissions", {})["run_in_background"] = True
        elif name in {"edit", "write"}:
            operation.update(kind="file", changes=[self.path(args.get("file_path"))], cwd=self.cwd)
        else:
            raise ValueError("Unsupported approval operation")
        return operation

    def path(self, value):
        if not isinstance(value, str) or not value.strip():
            raise ValueError("The requested path is missing")
        path = Path(value)
        if path.drive and not path.is_absolute():
            raise ValueError("Drive-relative paths cannot be reviewed")
        # Keep relative paths relative to the current session's working directory.
        return str(path if path.is_absolute() else Path(self.cwd) / path)

    def event(self, frame):
        method, params = frame.get("method"), frame.get("params") or {}
        if method == APPROVAL_METHOD and "id" in frame:
            self.approval(frame["id"], params)
        if method != "session.event" or params.get("sessionId") != self.session:
            return
        event = params.get("event") or {}
        kind, data = event.get("type"), event.get("data") or {}
        if kind == "tool/call" and isinstance(data.get("callId"), str):
            self.calls[data["callId"]] = data
        elif kind in {"tool/result", "approval/decided"}:
            call = data.get("callId") or (data.get("message") or {}).get("toolCallId")
            self.calls.pop(call, None)
            for request, pending_call in list(self.requests.items()):
                if call == pending_call:
                    self.mailbox.cancel(request)
                    self.requests.pop(request)
        elif kind == "step/start":
            self.emit(dict(data, type="status", phase="step_start"))
        elif kind == "assistant/message":
            content = (data.get("message") or {}).get("content") or []
            text = "".join(block.get("text", "") for block in content if block.get("type") == "text")
            if text.strip():
                self.text = text
            self.emit({"type": "status", "phase": "step_end", **{k: data.get(k) for k in ("turn", "step", "usage")}})
        elif kind == "turn/end":
            self.reason = data.get("reason")
            self.calls.clear()
            self.mailbox.cancel_all()
            self.requests.clear()

    def response(self, request_id):
        while True:
            interval = self.budget.check()
            try:
                frame = self.server.event(interval)
            except TimeoutError:
                frame = {}
            self.budget.check()
            if frame.get("id") == request_id and ("result" in frame or "error" in frame):
                return frame
            self.event(frame)
            self.budget.approval_wait(bool(self.mailbox.pending))
            self.budget.check()
            self.mailbox.poll()

    def wait(self, wait_id):
        frame = self.response(wait_id)
        if "error" in frame:
            self.emit({"type": "error", "message": frame["error"].get("message")})
            return 1, False, False
        if self.text:
            self.emit({"type": "final", "text": self.text})
        reason = self.reason or {"kind": "missing_turn_result"}
        self.emit({"type": "status", "phase": "turn_end", "reason": reason})
        return int(reason.get("kind") != "completed"), False, False


def run(
    command, cwd, env, stderr, directory, thread, prompt, *, provider, model, effort, approvals, seconds, start, emit
):
    """Drive one task and return the same outcome tuple as the one-shot worker."""
    options = {"cwd": cwd, "provider": provider, "model": model, "approvalRequests": approvals}
    if effort:
        options["reasoningEffort"] = effort
    session = thread or "session-" + str(uuid4())
    server = turn = None
    graceful = False
    budget = _ExecutionBudget(directory, seconds)
    try:
        server = AppServer(
            command,
            cwd,
            env,
            stderr,
            initialize_params=options,
            initialize_timeout=None,
            deferred_requests=(APPROVAL_METHOD,),
            check_active=budget.check,
        )
        turn = DshTurn(server, directory, cwd, session, approvals, emit, budget)
        if server.initialization.get("serverInfo", {}).get("name") != "deepseek-harness-sdk-runtime":
            raise RuntimeError("The installed DSH CLI did not start its SDK runtime")
        if thread:
            server.call("session/resume", {"sessionId": session, "permissionMode": SESSION_PRESET}, timeout=None)
        # Older SDK versions accept permissionMode but do not apply it on resume.
        result = server.call(
            "session/query",
            {"sessionId": session, "contentBlocks": [{"type": "text", "text": f"/permission {SESSION_PRESET}"}]},
            timeout=None,
        )
        if result.get("kind") != "command" or result.get("execution", {}).get("result", {}).get("kind") != "success":
            raise RuntimeError("Could not apply the restricted DSH workspace permission preset")
        actual_cwd = server.call("session/working-directory/get", {"sessionId": session}, timeout=None).get("cwd")
        if not isinstance(actual_cwd, str) or Path(actual_cwd).resolve() != Path(cwd).resolve():
            raise RuntimeError("The DSH session's working directory does not match this task")
        budget.check()
        start(server.process.pid)
        prompt_id = server.request(
            "session/prompt", {"sessionId": session, "contentBlocks": [{"type": "text", "text": prompt}]}
        )
        response = turn.response(prompt_id)
        if "error" in response:
            raise RuntimeError("DSH SDK rejected session/prompt: " + str(response["error"].get("message", "error")))
        emit({"type": "session", "sessionId": session})
        outcome = turn.wait(server.request("session/wait", {"sessionId": session}))
        graceful = True
        return outcome
    except _TurnStopped as stop:
        return stop.outcome
    finally:
        if server is not None:
            try:
                if turn is not None:
                    turn.mailbox.cancel_all()
                if graceful:
                    server.call("shutdown", {}, timeout=0.5)
            except (OSError, RuntimeError, TimeoutError, _TurnStopped):
                graceful = False
            finally:
                server.close(timeout=0.5, abort=not graceful)
