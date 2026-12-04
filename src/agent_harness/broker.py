"""Durable pull-only coordination. Device credentials confer no host execution access."""

import hmac
import base64
import hashlib
import json
import re
import secrets
import time
from agent_harness.collaboration_store import uid, digest
from agent_harness.codex_approvals import FEATURE as CODEX_APPROVAL_FEATURE
from agent_harness.protocol import hub_advertisement
from agent_harness.common import REASONING_LEVELS, read_json, write_json
from agent_harness.execution_approvals import execution_decisions, valid_execution_digest
from agent_harness.health import report as health_report
from agent_harness.native_approvals import (
    DSH_APPROVAL_FEATURE,
    OPEN_APPROVAL,
    device_request as native_approval_request,
)
from agent_harness.usage import execution_telemetry

TERMINAL = {
    "needs_review",
    "completed",
    "failed",
    "cancelled",
    "timed_out",
    "interrupted",
}


class PullBackend:
    durable_ids = True

    def __init__(self, store, node=None):
        self.store, self.node = store, node

    def for_node(self, node):
        return PullBackend(self.store, node)

    def create_pair(self, user, node):
        if not isinstance(node, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", node):
            raise ValueError("机器名称使用字母、数字、下划线或连字符")
        code = secrets.token_urlsafe(24)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM users WHERE id=?", (user,)).fetchone():
                raise PermissionError("未知用户")
            existing = db.execute("SELECT owner_id FROM nodes WHERE name=?", (node,)).fetchone()
            if existing and existing["owner_id"] != user:
                raise PermissionError("机器属于其他人")
            db.execute("INSERT OR IGNORE INTO nodes(name,owner_id) VALUES(?,?)", (node, user))
            db.execute("DELETE FROM pull_pairs WHERE node=? OR expires<?", (node, time.time()))
            db.execute(
                "INSERT INTO pull_pairs VALUES(?,?,?,?)",
                (digest(code), node, user, time.time() + 600),
            )
            self.store.log(db, user, "create_device_pair", {"node": node})
        return {"pair_code": code, "node": node, "expires_in": 600}

    def _device(self, db, token):
        if not isinstance(token, str) or not 32 <= len(token) <= 256:
            raise PermissionError("机器认证失败")
        device = db.execute(
            "SELECT d.node,n.owner_id FROM pull_devices d JOIN nodes n ON n.name=d.node WHERE d.token_hash=?",
            (digest(token),),
        ).fetchone()
        if not device:
            raise PermissionError("机器认证失败")
        return dict(device)

    def _projects(self, db, device):
        return [
            dict(r)
            for r in db.execute(
                "SELECT p.id,p.name,p.archived_at FROM projects p JOIN project_users m ON m.project_id=p.id WHERE m.user_id=?",
                (device["owner_id"],),
            )
        ]

    def _elevation(self, db, job_id, agent_id):
        return db.execute(
            "SELECT p.id,p.state,p.claimed_job_id,p.node,a.enabled,a.configuring,t.state AS task_state "
            "FROM permission_requests p JOIN tasks t ON t.id=p.continuation_task_id "
            "JOIN agents a ON a.id=p.agent_id JOIN nodes n ON n.name=a.node "
            "JOIN project_users m ON m.project_id=p.project_id AND m.user_id=p.owner_id "
            "WHERE t.job=? AND t.agent_id=? AND p.agent_id=t.agent_id AND p.project_id=t.project_id "
            "AND a.project_id=p.project_id AND a.node=p.node AND a.owner_id=p.owner_id AND n.owner_id=p.owner_id "
            "AND (a.executor IS NULL OR a.executor<>'codex') AND a.dsh_native_approvals=0",
            (job_id, agent_id),
        ).fetchone()

    @staticmethod
    def _can_claim_elevation(approval):
        return bool(
            approval
            and approval["state"] == "approved"
            and approval["task_state"] in {"starting", "running"}
            and approval["enabled"]
            and not approval["configuring"]
        )

    @staticmethod
    def _claimed_elevation(approval, job_id):
        return bool(approval and approval["state"] == "consumed" and approval["claimed_job_id"] == job_id)

    def _poll_snapshot(self, db, device, claim=True):
        rows = db.execute(
            "SELECT * FROM pull_jobs WHERE node=? AND state NOT IN "
            "('needs_review','completed','failed','cancelled','timed_out','interrupted') "
            "AND (state<>'queued' OR cancel_requested=1 OR NOT EXISTS ("
            "SELECT 1 FROM agents a JOIN projects p ON p.id=a.project_id "
            "WHERE a.id=pull_jobs.agent_id AND p.archived_at IS NOT NULL)) "
            "ORDER BY created_at LIMIT 20",
            (device["node"],),
        ).fetchall()
        jobs = []
        cancellations = [row["id"] for row in rows if row["cancel_requested"]]
        for row in rows:
            request = json.loads(row["request"])
            context = json.loads(request["prompt"]) if row["kind"] == "task" else {}
            elevated = "full_access" in (context.get("grants") or [])
            approval = self._elevation(db, row["id"], row["agent_id"]) if elevated else None
            if approval and (
                approval["node"] != device["node"] or approval["id"] != context.get("permission_request_id")
            ):
                approval = None
            if row["state"] != "queued" and elevated and not self._claimed_elevation(approval, row["id"]):
                # An old Hub may have delivered a standing grant already. Never
                # deliver it again, but keep the durable job until the owner or
                # receiver can confirm what happened to any local receipt.
                if not row["cancel_requested"]:
                    cancellations.append(row["id"])
                    if claim:
                        db.execute("UPDATE pull_jobs SET cancel_requested=1,state='unknown' WHERE id=?", (row["id"],))
                continue
            if claim and row["state"] == "queued":
                cancelled = row["cancel_requested"] or (
                    row["kind"] == "task"
                    and db.execute("SELECT 1 FROM tasks WHERE job=? AND cancel_requested=1", (row["id"],)).fetchone()
                )
                revoked = elevated and not self._can_claim_elevation(approval)
                if cancelled or revoked:
                    result = {
                        "error": "Cancelled before the device claimed this task"
                        if cancelled
                        else "No active one-time permission approval for this task"
                    }
                    db.execute(
                        "UPDATE pull_jobs SET state='cancelled',result=? WHERE id=? AND state='queued'",
                        (json.dumps(result), row["id"]),
                    )
                    continue
                if elevated:
                    consumed = db.execute(
                        "UPDATE permission_requests SET state='consumed',claimed_job_id=? "
                        "WHERE id=? AND state='approved' AND claimed_job_id IS NULL",
                        (row["id"], approval["id"]),
                    )
                    if consumed.rowcount != 1:
                        raise PermissionError("一次性任务授权已被领取")
                    self.store.emit_account_event(
                        db, [device["owner_id"]], "permission", self._job_binding(db, row)["project_id"]
                    )
                db.execute(
                    "UPDATE pull_jobs SET state='claimed' WHERE id=? AND state='queued'",
                    (row["id"],),
                )
            jobs.append(
                {
                    "id": row["id"],
                    "job_id": row["id"],
                    "lease_id": row["lease_id"],
                    "kind": row["kind"],
                    "agent_id": row["agent_id"],
                    **self._job_binding(db, row),
                    **({"dsh_native_approvals": True} if row["dsh_native_approvals"] else {}),
                    "request": request,
                }
            )
        from agent_harness.owner_backend import OwnerBackend
        from agent_harness.direct_signaling import Transfers

        controls = OwnerBackend.__new__(OwnerBackend)
        controls.store = self.store
        commands = (
            controls.poll(db, device, claim=claim)
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='owner_commands'").fetchone()
            else []
        )
        decisions = [
            dict(row)
            for row in db.execute(
                "SELECT a.job_id,a.id,a.digest,(a.state='approved') AS approved "
                "FROM attachment_approvals a JOIN pull_jobs j ON j.id=a.job_id "
                "WHERE a.node=? AND a.state IN ('approved','rejected') "
                "AND j.state NOT IN ('needs_review','completed','failed','cancelled','timed_out','interrupted')",
                (device["node"],),
            )
        ]
        return {
            "protocol": hub_advertisement(),
            "features": [
                "device_file_transfers_v1",
                "agent_chat_attachments_v1",
                "agent_attachment_approval_v1",
                "project_action_tools_v1",
                "project_file_delivery_v1",
                CODEX_APPROVAL_FEATURE,
                DSH_APPROVAL_FEATURE,
            ],
            "owner_commands": commands,
            "node": device["node"],
            "projects": self._projects(db, device),
            "jobs": jobs,
            "cancellations": cancellations,
            "attachment_decisions": decisions,
            "execution_decisions": execution_decisions(db, device["node"], device["owner_id"]),
            "transfers": Transfers(self.store).visible(db, device["node"]),
        }

    def _poll(self, data, bearer):
        wait_seconds = data.get("wait_seconds", 0)
        if isinstance(wait_seconds, bool) or not isinstance(wait_seconds, (int, float)) or not 0 <= wait_seconds <= 10:
            raise ValueError("wait_seconds must be between 0 and 10")
        deadline = time.monotonic() + wait_seconds
        first = True
        delay = 0.25
        while True:
            if first:
                # Only the first iteration has bookkeeping to write.
                with self.store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    device = self._device(db, bearer)
                    db.execute(
                        "UPDATE pull_devices SET last_seen=? WHERE node=?",
                        (time.time(), device["node"]),
                    )
                    if "bindings" in data:
                        self._advertise(db, device, data["bindings"])
                    self._record_health(device, data.get("health"))
                    self._record_encryption_key(
                        device,
                        data.get("encrypt_public_key"),
                        data.get("transfer_public_key"),
                    )
                    result = self._poll_snapshot(db, device)
                first = False
            else:
                # Idle waits are read-only: taking the write lock every 250ms made
                # every idle device contend with real writers for nothing.
                with self.store.connect() as db:
                    device = self._device(db, bearer)
                    result = self._poll_snapshot(db, device, claim=False)
                if (
                    result["jobs"]
                    or result["owner_commands"]
                    or result["cancellations"]
                    or result["attachment_decisions"]
                    or result["execution_decisions"]
                ):
                    with self.store.connect() as db:
                        db.execute("BEGIN IMMEDIATE")
                        device = self._device(db, bearer)
                        result = self._poll_snapshot(db, device)
            if (
                result["jobs"]
                or result["owner_commands"]
                or result["cancellations"]
                or result["attachment_decisions"]
                or result["execution_decisions"]
                or time.monotonic() >= deadline
            ):
                return result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return result
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, 1.0)

    def _record_encryption_key(self, device, value, transfer_value=None):
        """Remember the device's public keys. Only the public halves move."""
        if isinstance(transfer_value, str) and 0 < len(transfer_value) <= 128:
            path = self.store.root / "nodes" / (device["node"] + ".json")
            current = read_json(path, {}, tolerant=True)
            if not isinstance(current, dict):
                current = {}
            if current.get("transfer_public_key") != transfer_value:
                current["transfer_public_key"] = transfer_value
                write_json(path, current)
        if value is None:
            return
        if not isinstance(value, str) or len(value) > 128:
            raise ValueError("无效的设备加密公钥")
        try:
            raw = base64.b64decode(value.encode("ascii"), validate=True)
        except Exception:
            raise ValueError("无效的设备加密公钥") from None
        if len(raw) != 32:
            raise ValueError("无效的设备加密公钥")
        path = self.store.root / "nodes" / (device["node"] + ".json")
        current = read_json(path, {}, tolerant=True)
        if not isinstance(current, dict):
            current = {}
        if current.get("encrypt_public_key") != value:
            current["encrypt_public_key"] = value
            write_json(path, current)

    def _record_health(self, device, value):
        """Persist only the bounded health-v1 allowlist, never raw diagnostics."""
        if not isinstance(value, dict):
            return
        components = value.get("components")
        if not isinstance(components, list) or len(components) > 16:
            return
        try:
            safe = health_report(components, value.get("generated_at"))
        except (TypeError, ValueError):
            return
        path = self.store.root / "nodes" / (device["node"] + ".json")
        current = read_json(path, {}, tolerant=True)
        if not isinstance(current, dict):
            current = {}
        current["health"] = safe
        write_json(path, current)

    def device_api(self, path, data, bearer=None):
        if not isinstance(data, dict):
            raise ValueError("请求必须为对象")
        if path == "/api/device/enroll":
            token = data.get("device_token")
            if not isinstance(token, str) or not 32 <= len(token) <= 256:
                raise ValueError("无效的机器令牌")
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                pair = db.execute(
                    "SELECT * FROM pull_pairs WHERE hash=? AND expires>?",
                    (digest(data.get("pair_code", "")), time.time()),
                ).fetchone()
                if not pair:
                    raise PermissionError("配对码无效或过期")
                node = pair["node"]
                if db.execute(
                    "SELECT 1 FROM pull_jobs WHERE node=? AND state NOT IN ('needs_review','completed','failed','cancelled','timed_out','interrupted')",
                    (node,),
                ).fetchone():
                    raise PermissionError("机器仍有未核对的活动任务；请使用原连接器结束或核对后再配对")
                # A replacement connector must not inherit an unreconciled live lease.
                db.execute(
                    "INSERT INTO pull_devices VALUES(?,?,?) ON CONFLICT(node) DO UPDATE SET token_hash=excluded.token_hash,last_seen=excluded.last_seen",
                    (node, digest(token), time.time()),
                )
                db.execute("DELETE FROM pull_pairs WHERE node=?", (node,))
                self.store.log(db, pair["owner_id"], "device_enrolled", {"node": node})
                self._record_encryption_key({"node": node}, data.get("encrypt_public_key"))
                return {"node": node, "owner_id": pair["owner_id"]}
        if path == "/api/device/poll":
            return self._poll(data, bearer)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            device = self._device(db, bearer)
            db.execute(
                "UPDATE pull_devices SET last_seen=? WHERE node=?",
                (time.time(), device["node"]),
            )
            if path == "/api/device/projects":
                return {"projects": self._projects(db, device), "node": device["node"]}
            if path == "/api/device/transfer-respond":
                from agent_harness.direct_signaling import Transfers

                return Transfers(self.store).respond_db(
                    db,
                    device["owner_id"],
                    data.get("transfer_id"),
                    bool(data.get("accept")),
                    device["node"],
                    data.get("transfer_public_key"),
                )
            if path == "/api/device/transfer-progress":
                from agent_harness.direct_signaling import Transfers

                return Transfers(self.store).progress_db(
                    db,
                    device["owner_id"],
                    data.get("transfer_id"),
                    data.get("transferred"),
                    data.get("state"),
                    data.get("error"),
                )
            if path == "/api/device/task-attachment-request":
                job = db.execute("SELECT * FROM pull_jobs WHERE id=?", (data.get("job_id"),)).fetchone()
                if (
                    not job
                    or job["node"] != device["node"]
                    or job["kind"] != "task"
                    or not hmac.compare_digest(str(data.get("lease_id", "")), job["lease_id"])
                    or job["state"] in TERMINAL
                    or job["cancel_requested"]
                ):
                    raise PermissionError("无效或已结束的任务附件请求")
                agent = db.execute("SELECT * FROM agents WHERE id=?", (job["agent_id"],)).fetchone()
                if (
                    not agent
                    or not agent["enabled"]
                    or agent["owner_id"] != device["owner_id"]
                    or agent["node"] != device["node"]
                ):
                    raise PermissionError("Agent 已撤回或不属于当前设备")
                manifest = data.get("manifest")
                if not isinstance(manifest, list) or not 1 <= len(manifest) <= 5:
                    raise ValueError("附件清单无效")
                slots = set()
                for item in manifest:
                    if not isinstance(item, dict) or set(item) != {"slot", "path", "name", "size", "sha256"}:
                        raise ValueError("附件清单无效")
                    slot, relative, name, size, checksum = (
                        item[key] for key in ("slot", "path", "name", "size", "sha256")
                    )
                    if (
                        isinstance(slot, bool)
                        or not isinstance(slot, int)
                        or not 0 <= slot < 5
                        or slot in slots
                        or not isinstance(relative, str)
                        or not 1 <= len(relative) <= 4096
                        or relative.startswith(("/", "\\"))
                        or ":" in relative
                        or ".." in relative.replace("\\", "/").split("/")
                        or not isinstance(name, str)
                        or not 1 <= len(name) <= 180
                        or isinstance(size, bool)
                        or not isinstance(size, int)
                        or not 0 <= size <= 5 * 1024 * 1024
                        or not isinstance(checksum, str)
                        or not re.fullmatch(r"[0-9a-f]{64}", checksum)
                    ):
                        raise ValueError("附件清单无效")
                    slots.add(slot)
                encoded = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                digest_value = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
                existing = db.execute("SELECT * FROM attachment_approvals WHERE job_id=?", (job["id"],)).fetchone()
                if existing:
                    if existing["digest"] != digest_value or existing["state"] == "closed":
                        raise PermissionError("附件请求已变更或结束")
                    return {"id": existing["id"], "digest": existing["digest"], "state": existing["state"]}
                approval_id = "attachment-approval-" + secrets.token_hex(16)
                db.execute(
                    "INSERT INTO attachment_approvals VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        approval_id,
                        job["id"],
                        agent["owner_id"],
                        device["node"],
                        agent["id"],
                        agent["project_id"],
                        encoded,
                        digest_value,
                        "pending",
                        time.time(),
                        time.time(),
                    ),
                )
                self.store.emit_account_event(db, [agent["owner_id"]], "approval", agent["project_id"])
                return {"id": approval_id, "digest": digest_value, "state": "pending"}
            if path == "/api/device/task-inbound":
                from agent_harness.attachments import Attachments

                ids = Attachments(self.store).ids(data.get("ids") or [])
                files = []
                for aid in ids:
                    row = db.execute(
                        "SELECT a.*, p.owner_id AS project_owner FROM attachments a "
                        "JOIN projects p ON p.id=a.project_id WHERE a.id=?",
                        (aid,),
                    ).fetchone()
                    if not row or row["project_owner"] != device["owner_id"]:
                        raise PermissionError("附件不属于本账户的项目")
                    files.append(
                        {
                            "id": aid,
                            "name": row["name"],
                            "mime": row["mime"],
                            "size": row["size"],
                            "base64": base64.b64encode(row["content"]).decode("ascii"),
                        }
                    )
                return {"files": files}
            if path == "/api/device/task-attachment":
                from agent_harness.attachments import Attachments

                job = db.execute("SELECT * FROM pull_jobs WHERE id=?", (data.get("job_id"),)).fetchone()
                if (
                    not job
                    or job["node"] != device["node"]
                    or job["kind"] != "task"
                    or not hmac.compare_digest(str(data.get("lease_id", "")), job["lease_id"])
                ):
                    raise PermissionError("无效的任务附件租约")
                agent = db.execute("SELECT * FROM agents WHERE id=?", (job["agent_id"],)).fetchone()
                if (
                    not agent
                    or not agent["enabled"]
                    or agent["owner_id"] != device["owner_id"]
                    or agent["node"] != device["node"]
                ):
                    raise PermissionError("Agent 已撤回或不属于当前设备")
                return Attachments(self.store).upload_agent(
                    db,
                    agent,
                    job["id"],
                    data.get("slot"),
                    data.get("name"),
                    data.get("base64"),
                    allow_new=job["state"] not in TERMINAL and not job["cancel_requested"],
                )
            if path == "/api/device/owner-report":
                from agent_harness.owner_backend import OwnerBackend

                controls = OwnerBackend.__new__(OwnerBackend)
                controls.store = self.store
                return controls.report(db, device, data["id"], data["state"], data["result"])
            if path in {"/api/device/project-tool", "/api/device/native-approval"}:
                if not isinstance(data.get("job_id"), str):
                    raise PermissionError("无效的任务租约")
                job = db.execute("SELECT * FROM pull_jobs WHERE id=?", (data.get("job_id"),)).fetchone()
                if (
                    not job
                    or job["node"] != device["node"]
                    or job["kind"] != "task"
                    or not isinstance(data.get("lease_id"), str)
                    or not hmac.compare_digest(data["lease_id"], job["lease_id"])
                ):
                    raise PermissionError("无效的任务租约")
                if path == "/api/device/native-approval":
                    return native_approval_request(self.store, db, job, device, data)
                from agent_harness.coordinator import Coordinator

                result = Coordinator(self.store, self).submit_project_tool(db, job, data.get("action"))
                return {"result": result}
            if path == "/api/device/report":
                row = db.execute(
                    "SELECT * FROM pull_jobs WHERE id=?",
                    (data.get("job_id", data.get("job")),),
                ).fetchone()
                if (
                    not row
                    or row["node"] != device["node"]
                    or not hmac.compare_digest(str(data.get("lease_id", "")), row["lease_id"])
                ):
                    raise PermissionError("无效的任务租约")
                state = data.get("state", data.get("status"))
                allowed = {"running", "unknown"} | TERMINAL
                if state not in allowed or row["kind"] == "task" and state == "completed":
                    raise ValueError("无效的任务状态")
                result = data.get("result", {})
                if not isinstance(result, dict):
                    raise ValueError("结果必须为对象")
                telemetry = execution_telemetry(result)
                result = {
                    k: v
                    for k, v in result.items()
                    if k
                    in {
                        "report",
                        "reply_draft",
                        "error",
                        "local_status",
                        "exit_code",
                        "stdout",
                        "stderr",
                        "status",
                        "job",
                        "execution",
                        "requested_model",
                        "reasoning_effort",
                        "effective_reasoning_effort",
                        "effective_model",
                        "model_verified",
                        "execution_approval_digest",
                    }
                }
                result.update(telemetry)
                if "reply_draft" in result and (
                    not isinstance(result["reply_draft"], str) or len(result["reply_draft"]) > 16000
                ):
                    result.pop("reply_draft", None)
                for key in ("report", "error"):
                    if key in data:
                        result[key] = data[key]
                # effective_model is null when the executor cannot report which
                # model actually answered (the DeepSeek Harness CLI does not
                # expose it). Rejecting that made every such turn hang forever:
                # the device never got its completed report accepted.
                for key in ("requested_model", "effective_model"):
                    value = result.get(key)
                    if value is not None and (not isinstance(value, str) or len(value) > 120):
                        raise ValueError("无效的模型审计字段")
                for key in ("reasoning_effort", "effective_reasoning_effort"):
                    if key not in result or key == "effective_reasoning_effort" and result[key] is None:
                        continue
                    if not isinstance(result[key], str) or result[key] not in REASONING_LEVELS:
                        raise ValueError("无效的思考强度审计字段")
                if "model_verified" in result and not isinstance(result["model_verified"], bool):
                    raise ValueError("无效的模型核验字段")
                if "execution_approval_digest" in result and (
                    row["kind"] != "execution"
                    or state != "running"
                    or result.get("local_status") != "waiting_local_approval"
                    or not valid_execution_digest(result["execution_approval_digest"])
                ):
                    raise ValueError("无效的登记命令审批快照")
                previous = json.loads(row["result"] or "{}")
                old_approval = (
                    previous.get("local_status") == "waiting_local_approval",
                    previous.get("execution_approval_digest"),
                )
                new_approval = (
                    result.get("local_status") == "waiting_local_approval",
                    result.get("execution_approval_digest"),
                )
                result["status"] = state
                serialized = json.dumps(result, ensure_ascii=False, sort_keys=True)
                if len(serialized) > 1000000:
                    raise ValueError("结果过长")
                if row["state"] in TERMINAL:
                    if row["state"] != state or row["result"] != serialized:
                        raise ValueError("已结束的任务结果不可覆写")
                    return {"ok": True, "duplicate": True}
                # A device is responsible for stopping its processes before reporting cancellation.
                db.execute(
                    "UPDATE pull_jobs SET state=?,result=? WHERE id=?",
                    (state, serialized, row["id"]),
                )
                if row["kind"] == "execution" and old_approval != new_approval:
                    self.store.emit_account_event(
                        db, [device["owner_id"]], "approval", self._job_binding(db, row)["project_id"]
                    )
                task_status_changed = (previous.get("local_status") == "workspace_busy") != (
                    result.get("local_status") == "workspace_busy"
                )
                if state in TERMINAL:
                    closed = db.execute(
                        f"UPDATE native_approvals SET state='cancelled',decided_at=? WHERE job_id=? AND {OPEN_APPROVAL}",
                        (time.time(), row["id"]),
                    )
                    if closed.rowcount:
                        task_status_changed = True
                        self.store.emit_account_event(
                            db, [device["owner_id"]], "permission", self._job_binding(db, row)["project_id"]
                        )
                    db.execute(
                        "UPDATE attachment_approvals SET state='closed',updated_at=? WHERE job_id=?",
                        (time.time(), row["id"]),
                    )
                if row["kind"] == "task" and task_status_changed:
                    task = db.execute(
                        "SELECT * FROM tasks WHERE job=? AND agent_id=?", (row["id"], row["agent_id"])
                    ).fetchone()
                    if task:
                        self.store.emit_task_event(db, task)
                return {"ok": True}
            raise ValueError("未知机器接口")

    def _advertise(self, db, device, bindings):
        if not isinstance(bindings, list) or len(bindings) > 100:
            raise ValueError("无效的本机授权列表")
        prepared = []
        seen = set()
        for b in bindings:
            if not isinstance(b, dict):
                raise ValueError("无效的绑定")
            project = b.get("project_id")
            backend = b.get("backend_project")
            self.store.require_member(db, project, device["owner_id"])
            if (
                not isinstance(backend, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", backend)
                or backend in seen
            ):
                raise ValueError("本机执行项目必须唯一")
            seen.add(backend)
            stages = b.get("stages", ["discuss"])
            templates = b.get("templates", [])
            if (
                not isinstance(stages, list)
                or not set(stages) <= {"discuss", "review", "implement"}
                or not isinstance(templates, list)
                or any(not isinstance(x, str) or len(x) > 120 for x in templates)
            ):
                raise ValueError("无效的本机权限")
            name = b.get("name", backend)
            model = b.get("model", "")
            executor = b.get("executor")
            native_approvals = b.get("native_approvals", False)
            effort = b.get("effort", "medium")
            timeout = b.get("timeout", 120)
            if (
                not all(isinstance(x, str) and 1 <= len(x) <= 120 for x in (name, model, effort))
                or not isinstance(timeout, int)
                or not 1 <= timeout <= 86400
                or executor not in (None, "codex", "dsh")
                or type(native_approvals) is not bool
                or (native_approvals and executor != "dsh")
            ):
                raise ValueError("无效的本机设置摘要")
            old = db.execute(
                "SELECT * FROM agents WHERE node=? AND backend_project=?",
                (device["node"], backend),
            ).fetchone()
            if old and (old["owner_id"] != device["owner_id"] or old["project_id"] != project):
                raise PermissionError("执行项目已经绑定其他工作群；不可复用会话")
            prepared.append(
                (
                    b,
                    old,
                    project,
                    backend,
                    name,
                    model,
                    effort,
                    timeout,
                    stages,
                    templates,
                )
            )
        db.execute("UPDATE agents SET enabled=0 WHERE node=?", (device["node"],))
        pending_project_agents = set()
        removed_project_agents = set()
        for change in db.execute(
            "SELECT state,json_extract(envelope,'$.body.action') AS action,"
            "json_extract(envelope,'$.body.data.agent_id') AS agent_id FROM owner_commands "
            "WHERE node=? AND owner_id=? AND state IN ('queued','claimed','applied') "
            "AND json_extract(envelope,'$.body.action') IN ('project-agent-configure','project-agent-delete')",
            (device["node"], device["owner_id"]),
        ):
            if change["state"] != "applied":
                pending_project_agents.add(change["agent_id"])
            elif change["action"] == "project-agent-delete":
                removed_project_agents.add(change["agent_id"])
        for (
            b,
            old,
            project,
            backend,
            name,
            model,
            effort,
            timeout,
            stages,
            templates,
        ) in prepared:
            agent = old["id"] if old else uid("agent")
            enabled = int(agent not in removed_project_agents and bool(b.get("enabled", False)))
            # An outdated receiver cannot reopen whole-turn grants for a binding that used the SDK.
            native_approvals = 1 if b.get("native_approvals") else (2 if old and old["dsh_native_approvals"] else 0)
            if old:
                db.execute(
                    "UPDATE agents SET name=?,model=?,effort=?,timeout=?,enabled=?,configuring=?,"
                    "executor=coalesce(?,executor),dsh_native_approvals=? WHERE id=?",
                    (
                        name,
                        model,
                        effort,
                        timeout,
                        enabled,
                        int(agent in pending_project_agents),
                        b.get("executor"),
                        native_approvals,
                        agent,
                    ),
                )
                if old["dsh_native_approvals"] == 1 and native_approvals == 2:
                    db.execute(
                        "UPDATE pull_jobs SET cancel_requested=1 WHERE agent_id=? AND dsh_native_approvals=1 "
                        "AND state IN ('queued','claimed','running','unknown')",
                        (agent,),
                    )
            else:
                db.execute(
                    "INSERT INTO agents(id,project_id,name,owner_id,node,backend_project,model,effort,timeout,enabled,executor,dsh_native_approvals) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        agent,
                        project,
                        name,
                        device["owner_id"],
                        device["node"],
                        backend,
                        model,
                        effort,
                        timeout,
                        enabled,
                        b.get("executor"),
                        native_approvals,
                    ),
                )
            db.execute(
                "INSERT INTO pull_bindings VALUES(?,?,?) ON CONFLICT(agent_id) DO UPDATE SET stages=excluded.stages,templates=excluded.templates",
                (agent, json.dumps(stages), json.dumps(templates)),
            )
        closed = db.execute(
            "UPDATE native_approvals SET state='cancelled',decided_at=? "
            f"WHERE node=? AND {OPEN_APPROVAL} AND agent_id IN ("
            "SELECT id FROM agents WHERE node=? AND (enabled=0 OR configuring=1 OR dsh_native_approvals=2)) "
            "RETURNING source_task_id,project_id",
            (time.time(), device["node"], device["node"]),
        ).fetchall()
        for project in {row["project_id"] for row in closed}:
            self.store.emit_account_event(db, [device["owner_id"]], "permission", project)
        for task_id in {row["source_task_id"] for row in closed}:
            task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if task:
                self.store.emit_task_event(db, task)

    def _job_binding(self, db, row):
        a = db.execute(
            "SELECT project_id,backend_project FROM agents WHERE id=?",
            (row["agent_id"],),
        ).fetchone()
        if not a:
            raise ValueError("任务绑定不存在")
        return dict(a)

    def _enqueue(self, db, job, agent, kind, request):
        old = db.execute("SELECT * FROM pull_jobs WHERE id=?", (job,)).fetchone()
        serialized = json.dumps(request, ensure_ascii=False, sort_keys=True)
        if old:
            if old["agent_id"] != agent["id"] or old["kind"] != kind or old["request"] != serialized:
                raise ValueError("任务 ID 已用于其他请求")
            return
        if not db.execute("SELECT 1 FROM pull_devices WHERE node=?", (agent["node"],)).fetchone():
            raise ValueError("请先由机器所有者完成本机配对")
        if not agent["enabled"]:
            raise PermissionError("机器所有者未启用本机授权")
        db.execute(
            "INSERT INTO pull_jobs(id,node,agent_id,kind,request,state,lease_id,created_at,dsh_native_approvals) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (
                job,
                agent["node"],
                agent["id"],
                kind,
                serialized,
                "queued",
                secrets.token_urlsafe(24),
                time.time(),
                int(kind == "task" and agent["executor"] == "dsh" and agent["dsh_native_approvals"] == 1),
            ),
        )

    def submit(
        self,
        project,
        prompt,
        stage,
        scope,
        acceptance,
        validation,
        job_id=None,
        session_channel=None,
    ):
        context = json.loads(prompt)
        grants = context.get("grants", [])
        if not isinstance(grants, list) or any(grant != "full_access" for grant in grants):
            raise ValueError("无效的一次性任务授权")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            agent = db.execute(
                "SELECT * FROM agents WHERE id=?",
                (context.get("identity", {}).get("id"),),
            ).fetchone()
            if not agent or agent["backend_project"] != project or self.node and agent["node"] != self.node:
                raise PermissionError("无效任务绑定")
            binding = db.execute("SELECT * FROM pull_bindings WHERE agent_id=?", (agent["id"],)).fetchone()
            if not binding or stage not in json.loads(binding["stages"]):
                raise PermissionError("本机所有者未授权这个任务阶段")
            job = job_id or uid("job")
            if "full_access" in grants:
                approval = self._elevation(db, job, agent["id"])
                if (
                    not approval
                    or approval["id"] != context.get("permission_request_id")
                    or not (self._can_claim_elevation(approval) or self._claimed_elevation(approval, job))
                ):
                    raise PermissionError("此任务没有机器所有者批准的一次性授权")
            self._enqueue(
                db,
                job,
                agent,
                "task",
                {
                    "prompt": prompt,
                    "stage": stage,
                    "scope": scope,
                    "acceptance": acceptance,
                    "validation": validation,
                    "session_channel": session_channel or "group",
                },
            )
            return {"job": job, "status": "running"}

    def status(self, job, fetch=False):
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM pull_jobs WHERE id=?", (job,)).fetchone()
            if not row or self.node and row["node"] != self.node:
                raise ValueError("未知任务")
            result = json.loads(row["result"] or "{}")
            return {
                **result,
                "job": job,
                "status": "running" if row["state"] in {"queued", "claimed"} else row["state"],
            }

    def rpc(self, data):
        action = data.get("action")
        if action == "execution_start":
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                execution = db.execute(
                    "SELECT e.*,a.node,a.backend_project FROM executions e JOIN agents a ON a.id=e.agent_id WHERE e.id=?",
                    (data.get("execution"),),
                ).fetchone()
                if (
                    not execution
                    or execution["node"] != self.node
                    or execution["backend_project"] != data.get("project")
                    or execution["template"] != data.get("template")
                ):
                    raise PermissionError("无效的执行绑定")
                agent = db.execute("SELECT * FROM agents WHERE id=?", (execution["agent_id"],)).fetchone()
                binding = db.execute(
                    "SELECT templates FROM pull_bindings WHERE agent_id=?",
                    (agent["id"],),
                ).fetchone()
                if not binding or data["template"] not in json.loads(binding["templates"]):
                    raise PermissionError("本机未登记这个命令模板")
                self._enqueue(
                    db,
                    execution["id"],
                    agent,
                    "execution",
                    {"template": data["template"]},
                )
            return {
                "execution": execution["id"],
                "status": "running",
                "local_status": "waiting_local_approval",
            }
        if action in {"cancel", "execution_cancel"}:
            job = data.get("job", data.get("execution"))
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT node,state FROM pull_jobs WHERE id=?", (job,)).fetchone()
                if not row or self.node and row["node"] != self.node:
                    raise PermissionError("未知任务")
                if row["state"] == "queued":
                    db.execute(
                        "UPDATE pull_jobs SET state='cancelled',cancel_requested=1,result=? WHERE id=?",
                        (json.dumps({"error": "Cancelled before the device claimed this task"}), job),
                    )
                elif row["state"] not in TERMINAL:
                    db.execute("UPDATE pull_jobs SET cancel_requested=1 WHERE id=?", (job,))
            return self.status(job)
        if action == "execution_status":
            return self.status(data["execution"])
        if action == "execution_templates":
            if "templates" in data:
                raise PermissionError("命令模板只能在本机控制台设置")
            with self.store.connect() as db:
                rows = db.execute(
                    "SELECT b.templates FROM pull_bindings b JOIN agents a ON a.id=b.agent_id WHERE a.node=? AND a.backend_project=?",
                    (self.node, data.get("project")),
                ).fetchone()
                return {"templates": json.loads(rows["templates"]) if rows else []}
        raise PermissionError("执行和设置只能在机器所有者的本机控制台授权")

    def configure(self, *args, **kwargs):
        raise PermissionError("模型、思考强度和执行路径只能在本机控制台设置")

    def project(self, name):
        raise PermissionError("请在本机控制台接入执行项目")

    def snapshot_nodes(self, user):
        with self.store.connect() as db:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT n.name,n.owner_id,d.last_seen,CASE WHEN d.node IS NULL THEN 0 ELSE 1 END AS paired FROM nodes n LEFT JOIN pull_devices d ON d.node=n.name WHERE n.owner_id=?",
                    (user,),
                )
            ]
