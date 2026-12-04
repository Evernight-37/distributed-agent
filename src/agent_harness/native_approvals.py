"""One-use decisions for live operations requested by an executor."""

import json
import re
import time


APPROVAL_PREFIX = "native-permission-"
APPROVAL_TTL = 300
DSH_APPROVAL_FEATURE = "dsh_native_approvals_v2"

# This check is shared by the device endpoint, the human decision, and the
# read-side views. A private turn may disclose its operation only to its owner.
LIVE_JOB = """
    FROM pull_jobs j
    JOIN tasks t ON t.job=j.id AND t.agent_id=j.agent_id
    JOIN agents a ON a.id=j.agent_id AND a.project_id=t.project_id AND a.node=j.node
    JOIN nodes n ON n.name=j.node AND n.owner_id=a.owner_id
    JOIN projects p ON p.id=a.project_id AND p.archived_at IS NULL
    JOIN project_users m ON m.project_id=p.id AND m.user_id=a.owner_id
    JOIN pull_bindings b ON b.agent_id=a.id
    WHERE j.kind='task' AND j.state IN ('claimed','running') AND j.cancel_requested=0
      AND t.state IN ('starting','running') AND t.cancel_requested=0
      AND (
        (a.executor='codex' AND j.dsh_native_approvals=0) OR
        (a.executor='dsh' AND a.dsh_native_approvals=1 AND j.dsh_native_approvals=1)
      ) AND a.enabled=1 AND a.configuring=0
      AND CASE WHEN json_valid(t.contract) THEN
        json_extract(t.contract,'$.reply_to')=a.owner_id OR (
          json_extract(t.contract,'$.reply_to') IS NULL AND coalesce(json_extract(t.contract,'$.private_turn'),0)=0
        ) ELSE 0 END
      AND NOT EXISTS (
        SELECT 1 FROM task_trace trace
        JOIN messages source ON source.id IN (trace.source_message_id,trace.wake_source_id)
        WHERE trace.task_id=t.id AND source.project_id=t.project_id
          AND (source.recipient_id IS NOT NULL OR source.conversation_id<>'group:' || t.project_id)
          AND source.sender_id<>a.owner_id AND coalesce(source.recipient_id,'')<>a.owner_id
      )
"""
SAME_JOB = "j.id=r.job_id AND t.id=r.source_task_id AND a.id=r.agent_id AND a.owner_id=r.owner_id"
OPEN_APPROVAL = "(state='pending' OR (state='approved' AND delivery IN ('waiting','issued')))"
APPROVAL_VIEW = f"""
    SELECT r.*, CASE
        WHEN r.delivery='delivered' THEN 'delivered'
        WHEN r.state='approved' AND r.delivery IS NULL THEN 'unconfirmed'
        WHEN r.state='cancelled' AND r.decided_at>=r.expires_at THEN 'expired'
        WHEN {OPEN_APPROVAL} THEN CASE
            WHEN r.expires_at<=? THEN 'expired'
            WHEN NOT EXISTS (SELECT 1 {LIVE_JOB} AND {SAME_JOB}) THEN 'cancelled'
            ELSE r.state
        END
        ELSE r.state
    END AS live_state, agent.name AS agent_name, project.name AS project_name
    FROM native_approvals r
    LEFT JOIN agents agent ON agent.id=r.agent_id
    LEFT JOIN projects project ON project.id=r.project_id
"""


def operation_json(value):
    if not isinstance(value, dict) or value.get("kind") not in ("command", "file"):
        raise ValueError("无效的操作申请")
    text_lengths = {"item_id": 512, "command": 16000, "cwd": 2048, "reason": 4000, "grant_root": 2048}
    if set(value) - (text_lengths.keys() | {"kind", "network", "additional_permissions", "changes"}):
        raise ValueError("操作申请包含未知字段")
    for key, limit in text_lengths.items():
        if key in value and (not isinstance(value[key], str) or not 1 <= len(value[key].strip()) <= limit):
            raise ValueError("操作申请的描述无效")
    if not value.get("item_id") or (value["kind"] == "command" and not (value.get("command") or value.get("network"))):
        raise ValueError("申请必须指明具体操作")
    network = value.get("network")
    if "network" in value and (
        not isinstance(network, dict)
        or set(network) != {"host", "protocol"}
        or not all(isinstance(part, str) and 1 <= len(part) <= 512 for part in network.values())
    ):
        raise ValueError("联网申请的目标无效")
    for optional, expected_type in (("additional_permissions", dict), ("changes", list)):
        if optional in value and not isinstance(value[optional], expected_type):
            raise ValueError("操作申请的范围无效")
    changes = value.get("changes", [])
    if value["kind"] == "file" and (not changes or not all(isinstance(path, str) and path.strip() for path in changes)):
        raise ValueError("文件申请必须提供待修改的文件")
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if len(encoded.encode("utf-8")) > 32000:
        raise ValueError("操作申请过长")
    return encoded


def _set_state(store, db, row, state, when):
    db.execute("UPDATE native_approvals SET state=?,decided_at=? WHERE id=?", (state, when, row["id"]))
    _approval_event(store, db, row)


def _approval_event(store, db, row):
    store.emit_account_event(db, [row["owner_id"]], "permission", row["project_id"])
    _emit_task_event(store, db, row["source_task_id"])


def _emit_task_event(store, db, task_id):
    task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if task:
        store.emit_task_event(db, task)


def device_request(store, db, job, device, data):
    approval_id = data.get("approval_id")
    cancel = data.get("cancel", False)
    delivered = data.get("delivered", False)
    if (
        not isinstance(approval_id, str)
        or not re.fullmatch(r"[0-9a-f]{32}", approval_id)
        or type(cancel) is not bool
        or type(delivered) is not bool
        or cancel
        and delivered
    ):
        raise ValueError("无效的操作审批标识")
    approval_id = APPROVAL_PREFIX + approval_id
    operation = operation_json(data.get("operation"))
    now = time.time()
    same_node = (job["id"], device["node"], device["owner_id"])
    live = db.execute(
        "SELECT t.id AS source_task_id,a.project_id,a.id AS agent_id,a.name,a.executor "
        + LIVE_JOB
        + " AND j.id=? AND j.node=? AND a.owner_id=?",
        same_node,
    ).fetchone()
    row = db.execute("SELECT * FROM native_approvals WHERE id=?", (approval_id,)).fetchone()
    if row:
        if (row["job_id"], row["node"], row["owner_id"]) != same_node or row["operation"] != operation:
            raise PermissionError("申请标识已经绑定其他操作")
        if delivered:
            if row["delivery"] == "issued":
                # The receipt records a handoff that already happened, even
                # when the task finished before this request made it back.
                db.execute("UPDATE native_approvals SET delivery='delivered' WHERE id=?", (approval_id,))
                _approval_event(store, db, row)
                return {"decision": "delivered"}
            if row["delivery"] == "delivered":
                return {"decision": "delivered"}
            raise ValueError("此操作尚未获得可送达的批准")
        state = row["state"]
        if row["delivery"] == "delivered":
            return {"decision": "delivered"}
        if state == "approved" and row["delivery"] is None:
            return {"decision": "cancelled"}
        if state in ("cancelled", "denied"):
            expired = state == "cancelled" and (row["decided_at"] or 0) >= row["expires_at"]
            return {"decision": "expired" if expired else state}
        expired = now >= row["expires_at"]
        if cancel or not live or expired:
            _set_state(store, db, row, "cancelled", now)
            return {"decision": "expired" if expired else "cancelled"}
        if state == "approved" and row["delivery"] == "waiting":
            db.execute("UPDATE native_approvals SET delivery='issued' WHERE id=?", (approval_id,))
        return {"decision": state, "remaining_ms": int((row["expires_at"] - now) * 1000)}
    if delivered:
        raise ValueError("找不到可确认送达的操作申请")
    if not live or cancel:
        return {"decision": "cancelled"}
    db.execute(
        "INSERT INTO native_approvals(id,job_id,source_task_id,project_id,agent_id,owner_id,node,operation,state,created_at,expires_at,delivery) "
        "VALUES(?,?,?,?,?,?,?,?,'pending',?,?,'waiting')",
        (
            approval_id,
            job["id"],
            live["source_task_id"],
            live["project_id"],
            live["agent_id"],
            device["owner_id"],
            device["node"],
            operation,
            now,
            now + APPROVAL_TTL,
        ),
    )
    executor = "DSH" if live["executor"] == "dsh" else "Codex"
    store._message(
        db,
        live["project_id"],
        "scheduler",
        "system",
        f"「{live['name']}」申请批准一项 {executor} 操作。",
        recipient=device["owner_id"],
        causal_task="permission-request:" + approval_id,
        conversation_id=store._pair_conversation("human_agent", device["owner_id"], live["agent_id"]),
    )
    store.emit_account_event(db, [device["owner_id"]], "permission", live["project_id"])
    _emit_task_event(store, db, live["source_task_id"])
    return {"decision": "pending", "remaining_ms": APPROVAL_TTL * 1000}


def owner_decide(store, db, user, project, request_id, approve):
    now = time.time()
    row = db.execute(
        APPROVAL_VIEW + " WHERE r.id=? AND r.project_id=? AND r.owner_id=?", (now, request_id, project, user)
    ).fetchone()
    if not row:
        raise PermissionError("只有执行机器的所有者可以处理此申请")
    state = row["live_state"]
    if state == "pending":
        state = "approved" if approve else "denied"
        _set_state(store, db, row, state, now)
        store.log(db, user, "permission_decide", {"request": request_id, "state": state})
    elif state in ("cancelled", "expired"):
        if row["state"] != "cancelled":
            _set_state(store, db, row, "cancelled", now)
    elif approve != (state in ("approved", "delivered", "unconfirmed")):
        raise ValueError("此提权申请已经处理")
    return {"id": request_id, "agent_id": row["agent_id"], "state": state, "task_id": None}


def owner_view(db, owner, project=None, *, pending_only=False):
    rows = db.execute(
        APPROVAL_VIEW
        + " WHERE r.owner_id=? AND (? IS NULL OR r.project_id=?)"
        + (" AND r.state='pending'" if pending_only else ""),
        (time.time(), owner, project, project),
    )
    for row in rows:
        if not pending_only or row["live_state"] == "pending":
            operation = json.loads(row["operation"])
            yield {
                **{
                    k: row[k]
                    for k in (
                        "id",
                        "agent_id",
                        "agent_name",
                        "project_id",
                        "project_name",
                        "node",
                        "created_at",
                        "expires_at",
                    )
                },
                "state": row["live_state"],
                "reason": operation.get("reason", ""),
                "task_id": None,
                "operation": operation,
            }
