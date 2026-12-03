"""Owner-signed device settings queue; ordinary project tasks cannot change devices."""

import json
import hashlib
import re
import time
from contextlib import nullcontext
from agent_harness.account_identity import verify_owner_command
from agent_harness.common import REASONING_LEVELS


def device_node(public):
    """Node address derived from a device public key."""
    return "device-" + hashlib.sha256(public.encode()).hexdigest()[:24]


def execution_project(identity, project):
    return "e-" + hashlib.sha256((identity + "\0" + project).encode()).hexdigest()[:56]


PROJECT_AGENT_ACTIONS = {"project-agent-create", "project-agent-configure", "project-agent-delete"}
PROJECT_AGENT_SETTINGS = {
    "model",
    "effort",
    "timeout",
    "stages",
    "enabled",
    "strict_worktree",
    "attachment_policy",
    "network",
    "model_config_version",
}
ACTIONS = {
    "create",
    "configure",
    "dispatch",
    "withdraw",
    "browse",
    "delete",
    "workspace-default",
    "workspace-set",
    "transfer-receive-directory",
    "model-capabilities",
} | PROJECT_AGENT_ACTIONS
TERMINAL = {"applied", "failed"}
WORKSPACE_ACTIONS = {"workspace-default", "workspace-set"}


def valid_sealed_workspace(value):
    return isinstance(value, dict) and set(value) == {"version", "epk", "nonce", "ciphertext"}


def project_agent_target(action, data):
    """Read the same clear identity and settings shape on Hub and device."""
    create = action == "project-agent-create"
    fields = {"project_id", "id"} if create else {"project_id", "agent_id", "backend_project"}
    if action != "project-agent-delete":
        fields |= {"name", "settings"}
    if action != "project-agent-delete" and "workspace_mode" in data:
        fields.add("workspace_mode")
        mode = data["workspace_mode"]
        if mode == "custom":
            fields.add("sealed_workspace")
            if not valid_sealed_workspace(data.get("sealed_workspace")):
                raise ValueError("无效的加密工作目录")
        elif mode not in ("shared", "dedicated"):
            raise ValueError("无效的 Agent 工作目录模式")
    if set(data) != fields:
        raise ValueError("无效的项目 Agent 操作参数")
    project = data["project_id"]
    identity = data["id" if create else "agent_id"]
    for value in (project, identity, data.get("backend_project", project)):
        if not isinstance(value, str) or not 1 <= len(value) <= 120 or "\0" in value:
            raise ValueError("无效的项目 Agent 标识")
    if action != "project-agent-delete":
        name, settings = data["name"], data["settings"]
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120:
            raise ValueError("Agent 名称必须为 1 到 120 个字符")
        if not isinstance(settings, dict) or set(settings) - PROJECT_AGENT_SETTINGS:
            raise ValueError("无效的项目 Agent 配置")
        if "model_config_version" in settings and settings["model_config_version"] != 2:
            raise ValueError("无效的模型配置版本")
    return project, identity, execution_project(identity, project) if create else data["backend_project"]


def canonical(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


class OwnerBackend:
    def __init__(self, store):
        self.store = store

    def snapshot(self, user):
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT * FROM employees WHERE owner_id=? AND status<>'deleted' ORDER BY name,id",
                (user,),
            ).fetchall()
            return {"employees": [dict(r, settings=json.loads(r["settings"])) for r in rows]}

    def command(self, user, command_id, *, actions=None):
        with self.store.connect() as db:
            row = db.execute(
                "SELECT id,state,result,json_extract(envelope,'$.body.action') AS action "
                "FROM owner_commands WHERE id=? AND owner_id=?",
                (command_id, user),
            ).fetchone()
            if not row or (actions is not None and row["action"] not in actions):
                raise PermissionError("Unknown owner command")
            return {
                "id": row["id"],
                "state": row["state"],
                "result": json.loads(row["result"]) if row["result"] else None,
            }

    def create_project_with_workspace(self, user, name, envelope):
        verify_owner_command(envelope, expected_account=user)
        body = envelope["body"]
        data = body.get("data")
        project = data.get("project_id") if isinstance(data, dict) else None
        if (
            body.get("action") != "workspace-set"
            or not isinstance(project, str)
            or not re.fullmatch(r"project-[0-9a-f]{32}", project)
        ):
            raise ValueError("无效的新项目工作目录配置")
        return self.store.project_create(
            user, name, project=project, setup=lambda db: self.enqueue(user, envelope, db=db)
        )

    def enqueue(self, user, envelope, *, db=None):
        verify_owner_command(envelope, expected_account=user)
        body = envelope["body"]
        if body.get("domain") != "harness-owner-command-v1" or body.get("account_id") != user:
            raise PermissionError("Invalid command identity")
        action, target, cid, data = (body.get(k) for k in ("action", "target", "id", "data"))
        if action not in ACTIONS or not isinstance(data, dict):
            raise ValueError("Invalid owner action")
        if not isinstance(cid, str) or not 1 <= len(cid) <= 120:
            raise ValueError("Invalid command id")
        encoded = canonical(envelope)
        if len(encoded) > 100000:
            raise ValueError("Owner command too large")
        with self.store.connect() if db is None else nullcontext(db) as conn:
            if db is None:
                conn.execute("BEGIN IMMEDIATE")
            db = conn
            node = db.execute("SELECT owner_id FROM nodes WHERE name=?", (target,)).fetchone()
            if not node or node["owner_id"] != user:
                raise PermissionError("Device belongs to another account")
            previous = db.execute("SELECT * FROM owner_commands WHERE id=?", (cid,)).fetchone()
            if previous:
                if previous["owner_id"] != user or canonical(json.loads(previous["envelope"])["body"]) != canonical(
                    body
                ):
                    raise ValueError("Command id already used")
                return {"id": cid, "state": previous["state"], "duplicate": True}
            if action in WORKSPACE_ACTIONS:
                project_id = data.get("project_id")
                if not isinstance(project_id, str) or not 1 <= len(project_id) <= 120:
                    raise ValueError("Invalid shared project")
                self.store.require_member(db, project_id, user, active=True)
                if action == "workspace-set":
                    if (
                        set(data) != {"project_id", "sealed_workspace"}
                        or body.get("sealed") is not None
                        or not valid_sealed_workspace(data["sealed_workspace"])
                    ):
                        raise ValueError("无效的加密工作目录")
                    if not self._live_node(db, user, target):
                        raise ValueError("执行设备已撤销关联")
                    if self._pending_project_settings(db, target, project_id):
                        raise ValueError("此设备还有待确认的项目目录或 Agent 配置")
                    agents = self._inheriting_agents(db, target, project_id)
                    for agent in agents:
                        self._require_agent_idle(db, agent)
                    db.executemany("UPDATE agents SET configuring=1 WHERE id=?", ((agent,) for agent in agents))
                elif self._pending_project_settings(db, target, project_id, workspaces_only=True):
                    raise ValueError("工作目录正在等待设备确认")
            elif action in PROJECT_AGENT_ACTIONS:
                if body.get("sealed") is not None:
                    raise ValueError("项目 Agent 操作必须使用可核对的项目标识")
                project, identity, backend = project_agent_target(action, data)
                self.store.require_member(db, project, user, active=True)
                if self._pending_project_settings(db, target, project, workspaces_only=True):
                    raise ValueError("工作目录正在等待设备确认")
                agent = db.execute(
                    "SELECT * FROM agents WHERE node=? AND backend_project=?", (target, backend)
                ).fetchone()
                if action == "project-agent-create":
                    if (
                        agent
                        or db.execute(
                            "SELECT 1 FROM owner_commands WHERE node=? AND state IN ('queued','claimed','applied') "
                            "AND json_extract(envelope,'$.body.action')='project-agent-create' "
                            "AND json_extract(envelope,'$.body.data.project_id')=? "
                            "AND json_extract(envelope,'$.body.data.id')=?",
                            (target, project, identity),
                        ).fetchone()
                    ):
                        raise ValueError("这个项目 Agent 已经创建或正在创建")
                else:
                    if not agent or (agent["id"], agent["project_id"], agent["owner_id"]) != (identity, project, user):
                        raise PermissionError("项目 Agent 不属于这个项目或设备")
                    if self._agent_removed(db, target, identity):
                        raise ValueError("项目 Agent 已经移除")
                    if self._pending_agent_change(db, target, identity):
                        raise ValueError("该项目 Agent 还有待确认的配置操作")
                    self._require_agent_idle(db, identity)
                    if action == "project-agent-delete" and not self._live_node(db, user, target):
                        self._remove_agent(db, agent, user)
                        result = {"project_id": project, "backend_project": backend, "enabled": False}
                        db.execute(
                            "INSERT INTO owner_commands VALUES(?,?,?,?,?,?,?)",
                            (cid, user, target, encoded, "applied", canonical(result), time.time()),
                        )
                        self.store.emit_project_event(db, project, "agent")
                        return {"id": cid, "state": "applied", "applied": True}
                    db.execute("UPDATE agents SET configuring=1 WHERE id=?", (identity,))
            elif action == "transfer-receive-directory":
                path = data.get("path")
                if not isinstance(path, str) or not 1 <= len(path) <= 4096 or "\0" in path:
                    raise ValueError("Invalid receive directory")
            elif action == "model-capabilities":
                if data or body.get("sealed") is not None:
                    raise ValueError("无效的设备模型查询参数")
                seen = db.execute("SELECT last_seen FROM pull_devices WHERE node=?", (target,)).fetchone()
                if not seen or seen["last_seen"] < time.time() - 45 or not self._live_node(db, user, target):
                    return {"state": "offline"}
                existing = self._recent_models(db, user, target)
                if existing:
                    return existing
            elif action != "browse":
                employee = data.get("id")
                if not isinstance(employee, str) or not 1 <= len(employee) <= 120:
                    raise ValueError("Invalid employee id")
                old = db.execute("SELECT * FROM employees WHERE id=?", (employee,)).fetchone()
                if action == "create":
                    if old:
                        raise ValueError("Employee already exists")
                    name = data.get("name")
                    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120:
                        raise ValueError("Invalid employee name")
                    db.execute(
                        "INSERT INTO employees(id,name,owner_id,node,settings,status) VALUES(?,?,?,?,?,?)",
                        (employee, name.strip(), user, target, "{}", "pending"),
                    )
                elif not old or old["owner_id"] != user or old["node"] != target:
                    raise PermissionError("Employee ownership mismatch")
                elif old["status"] == "deleted" and action != "delete":
                    raise ValueError("员工已删除")
                if action == "delete":
                    for agent in self._employee_agents(db, employee, user, target):
                        self._require_agent_idle(db, agent["id"])
                if action in {"dispatch", "withdraw"}:
                    self.store.require_member(db, data.get("project_id"), user, active=True)
                if action == "delete" and not self._live_node(db, user, target):
                    # That machine is no longer an active device, so no command can
                    # ever be delivered; waiting for its acknowledgement is what
                    # kept such an employee undeletable.
                    self._apply_delete(db, employee, user, target)
                    db.execute(
                        "DELETE FROM owner_commands WHERE owner_id=? AND node=? AND state IN ('queued','claimed')",
                        (user, target),
                    )
                    self.store.emit_account_event(db, [user], "owner-command")
                    return {"id": None, "state": "applied", "applied": True}
            db.execute(
                "INSERT INTO owner_commands VALUES(?,?,?,?,?,?,?)",
                (cid, user, target, encoded, "queued", None, time.time()),
            )
            self.store.emit_account_event(db, [user], "owner-command")
            return {"id": cid, "state": "queued"}

    @staticmethod
    def _pending_project_settings(db, node, project, *, workspaces_only=False):
        actions = sorted(WORKSPACE_ACTIONS if workspaces_only else WORKSPACE_ACTIONS | PROJECT_AGENT_ACTIONS)
        return db.execute(
            "SELECT 1 FROM owner_commands WHERE node=? AND state IN ('queued','claimed') "
            "AND json_extract(envelope,'$.body.data.project_id')=? "
            "AND json_extract(envelope,'$.body.action') IN (" + ",".join("?" for _ in actions) + ") LIMIT 1",
            (node, project, *actions),
        ).fetchone()

    def _inheriting_agents(self, db, node, project):
        modes = {}
        for row in db.execute(
            "SELECT envelope FROM owner_commands WHERE node=? AND state='applied' "
            "AND json_extract(envelope,'$.body.data.project_id')=? "
            "AND json_extract(envelope,'$.body.action') IN "
            "('project-agent-create','project-agent-configure','project-agent-delete') ORDER BY created_at,rowid",
            (node, project),
        ):
            body = json.loads(row["envelope"])["body"]
            action, data = body["action"], body["data"]
            _, _, backend = project_agent_target(action, data)
            if action == "project-agent-delete":
                modes[backend] = "deleted"
            elif "workspace_mode" in data:
                modes[backend] = data["workspace_mode"]
        return [
            row["id"]
            for row in db.execute(
                "SELECT id,backend_project FROM agents WHERE node=? AND project_id=?", (node, project)
            )
            if modes.get(row["backend_project"], "shared") == "shared"
        ]

    def _invalidate_workspace_permissions(self, db, user, agent):
        rows = db.execute(
            "SELECT * FROM permission_requests WHERE agent_id=? AND owner_id=? AND state='pending'", (agent, user)
        ).fetchall()
        for row in rows:
            self.store._decide_permission(db, user, row, False)

    @staticmethod
    def _recent_models(db, user, node):
        row = db.execute(
            "SELECT id,state,result FROM owner_commands WHERE owner_id=? AND node=? AND created_at>? "
            "AND json_extract(envelope,'$.body.action')='model-capabilities' "
            "ORDER BY created_at DESC,rowid DESC LIMIT 1",
            (user, node, time.time() - 120),
        ).fetchone()
        if row:
            return {"id": row["id"], "state": row["state"], "result": json.loads(row["result"] or "{}")}
        return None

    def _live_node(self, db, owner, node):
        """Whether a command to this node can still be delivered.

        A re-associated machine keeps nothing of its old identity: the old node is
        still a row in ``nodes`` but its device entry is revoked, so the queue has
        nowhere to go.
        """
        if not db.execute(
            "SELECT 1 FROM nodes WHERE name=? AND owner_id=?",
            (node, owner),
        ).fetchone():
            return False
        for row in db.execute(
            "SELECT public_key, revoked FROM account_devices WHERE account_id=?",
            (owner,),
        ):
            if device_node(row["public_key"]) == node:
                return not row["revoked"]
        return True

    def _apply_delete(self, db, employee, owner, node):
        for agent in self._employee_agents(db, employee, owner, node):
            self._remove_agent(db, agent, owner)
        db.execute(
            "UPDATE employees SET status='deleted',revision=revision+1 WHERE id=?",
            (employee,),
        )

    def _employee_agents(self, db, employee, owner, node):
        return [
            a
            for a in db.execute("SELECT * FROM agents WHERE owner_id=? AND node=?", (owner, node))
            if a["backend_project"] == execution_project(employee, a["project_id"])
            and not db.execute(
                "SELECT 1 FROM owner_commands WHERE node=? AND state IN ('queued','claimed','applied') "
                "AND json_extract(envelope,'$.body.action') IN ('project-agent-configure','project-agent-delete') "
                "AND json_extract(envelope,'$.body.data.agent_id')=?",
                (node, a["id"]),
            ).fetchone()
        ]

    @staticmethod
    def _agent_removed(db, node, agent):
        return db.execute(
            "SELECT 1 FROM owner_commands WHERE node=? AND state='applied' "
            "AND json_extract(envelope,'$.body.action')='project-agent-delete' "
            "AND json_extract(envelope,'$.body.data.agent_id')=?",
            (node, agent),
        ).fetchone()

    @staticmethod
    def _pending_agent_change(db, node, agent):
        return db.execute(
            "SELECT 1 FROM owner_commands WHERE node=? AND state IN ('queued','claimed') "
            "AND json_extract(envelope,'$.body.action') IN ('project-agent-configure','project-agent-delete') "
            "AND json_extract(envelope,'$.body.data.agent_id')=?",
            (node, agent),
        ).fetchone()

    @staticmethod
    def _require_agent_idle(db, agent):
        if db.execute(
            "SELECT 1 FROM tasks WHERE agent_id=? AND state IN ('queued','starting','running','unknown')", (agent,)
        ).fetchone():
            raise ValueError("Agent 有未完成任务，请等待任务结束后再操作")
        if db.execute(
            "SELECT 1 FROM executions WHERE agent_id=? AND state IN ('approved','starting','running','unknown')",
            (agent,),
        ).fetchone():
            raise ValueError("Agent 有未完成执行，请等待执行结束后再操作")

    def _remove_agent(self, db, agent, owner):
        for scope in self.store.grants(agent["id"]):
            self.store.set_grant(agent["id"], scope, False, actor=owner, db=db)
        db.execute("UPDATE agents SET enabled=0,configuring=0 WHERE id=?", (agent["id"],))
        db.execute("UPDATE projects SET admin_agent_id=NULL WHERE admin_agent_id=?", (agent["id"],))

    def poll(self, db, device, claim=True):
        # Revalidate ownership on every poll; no trust in a caller-supplied node alone.
        self._device(db, device)
        rows = db.execute(
            "SELECT c.* FROM owner_commands c WHERE c.node=? AND c.owner_id=? AND (c.state='claimed' OR "
            "(c.state='queued' AND NOT EXISTS (SELECT 1 FROM projects p WHERE p.archived_at IS NOT NULL "
            "AND p.id=json_extract(c.envelope,'$.body.data.project_id')))) ORDER BY c.created_at,c.id LIMIT 20",
            (device["node"], device["owner_id"]),
        ).fetchall()
        if claim:
            for row in rows:
                db.execute(
                    "UPDATE owner_commands SET state='claimed' WHERE id=? AND state='queued'",
                    (row["id"],),
                )
        return [json.loads(row["envelope"]) for row in rows]

    def _device(self, db, device):
        row = db.execute("SELECT owner_id FROM nodes WHERE name=?", (device.get("node"),)).fetchone()
        if not row or row["owner_id"] != device.get("owner_id"):
            raise PermissionError("Invalid owner device")

    def report(self, db, device, command_id, state, result):
        self._device(db, device)
        row = db.execute("SELECT * FROM owner_commands WHERE id=?", (command_id,)).fetchone()
        if not row or row["node"] != device["node"] or row["owner_id"] != device["owner_id"]:
            raise PermissionError("Invalid owner command lease")
        if state not in TERMINAL or not isinstance(result, dict):
            raise ValueError("Invalid command result")
        encoded = canonical(result)
        if len(encoded) > 100000:
            raise ValueError("Command result too large")
        if row["state"] in TERMINAL:
            if row["state"] != state or row["result"] != encoded:
                raise ValueError("Terminal result cannot change")
            return {"ok": True, "duplicate": True}
        if row["state"] != "claimed":
            raise ValueError("Command has not been claimed")
        body = json.loads(row["envelope"])["body"]
        data = body["data"]
        action = body["action"]
        if action in PROJECT_AGENT_ACTIONS:
            project, identity, backend = project_agent_target(action, data)
            if state == "applied":
                if result.get("project_id") != project or result.get("backend_project") != backend:
                    raise ValueError("设备报告的项目 Agent 身份不一致")
                if action != "project-agent-delete":
                    settings = result.get("settings")
                    required = PROJECT_AGENT_SETTINGS - {"model_config_version"}
                    if (
                        not isinstance(settings, dict)
                        or not required <= set(settings) <= PROJECT_AGENT_SETTINGS
                        or settings.get("model_config_version") != data["settings"].get("model_config_version")
                    ):
                        raise ValueError("设备报告的项目 Agent 配置无效")
                    if result.get("name") != data["name"].strip() or type(result.get("enabled")) is not bool:
                        raise ValueError("设备报告的项目 Agent 名称或状态无效")
                if action == "project-agent-create" and data.get("workspace_mode", "shared") == "shared":
                    db.execute(
                        "INSERT INTO project_workspaces(project_id,owner_id,node,status,write_policy,updated_at) "
                        "VALUES(?,?,?,?,?,?) ON CONFLICT(project_id,node) DO UPDATE SET "
                        "owner_id=excluded.owner_id,status=excluded.status,updated_at=excluded.updated_at",
                        (project, row["owner_id"], row["node"], "ready", "single_writer", time.time()),
                    )
                elif action == "project-agent-delete":
                    agent = db.execute("SELECT * FROM agents WHERE id=?", (identity,)).fetchone()
                    if agent:
                        self._remove_agent(db, agent, row["owner_id"])
                elif action == "project-agent-configure":
                    model, stages, effort, timeout = (settings[k] for k in ("model", "stages", "effort", "timeout"))
                    if (
                        not isinstance(model, str)
                        or not 1 <= len(model) <= 120
                        or effort not in REASONING_LEVELS
                        or type(timeout) is not int
                        or not 30 <= timeout <= 86400
                        or not isinstance(stages, list)
                        or not stages
                        or any(stage not in ("discuss", "review", "implement") for stage in stages)
                        or settings.get("enabled") is not result["enabled"]
                    ):
                        raise ValueError("设备报告的项目 Agent 配置无效")
                    db.execute(
                        "UPDATE agents SET name=?,model=?,effort=?,timeout=?,enabled=? WHERE id=?",
                        (result["name"], model, effort, timeout, int(result["enabled"]), identity),
                    )
                    db.execute("UPDATE pull_bindings SET stages=? WHERE agent_id=?", (json.dumps(stages), identity))
                    if data.get("workspace_mode") and result.get("workspace_changed") is True:
                        self._invalidate_workspace_permissions(db, row["owner_id"], identity)
            if action != "project-agent-create":
                db.execute("UPDATE agents SET configuring=0 WHERE id=?", (identity,))
            self.store.emit_project_event(db, project, "agent")
        elif action in WORKSPACE_ACTIONS:
            if action == "workspace-set":
                if state == "applied" and (
                    set(result) != {"project_id", "configured", "workspace_changed"}
                    or result["project_id"] != data["project_id"]
                    or result["configured"] is not True
                    or type(result["workspace_changed"]) is not bool
                ):
                    raise ValueError("设备报告的项目目录配置无效")
                agents = self._inheriting_agents(db, row["node"], data["project_id"])
                db.executemany("UPDATE agents SET configuring=0 WHERE id=?", ((agent,) for agent in agents))
                if state == "applied" and result["workspace_changed"]:
                    for agent in agents:
                        self._invalidate_workspace_permissions(db, row["owner_id"], agent)
                self.store.emit_project_event(db, data["project_id"], "project")
            if state == "applied":
                db.execute(
                    "INSERT INTO project_workspaces(project_id,owner_id,node,status,write_policy,updated_at) "
                    "VALUES(?,?,?,?,?,?) ON CONFLICT(project_id,node) DO UPDATE SET "
                    "owner_id=excluded.owner_id,status=excluded.status,updated_at=excluded.updated_at",
                    (data["project_id"], row["owner_id"], row["node"], "ready", "single_writer", time.time()),
                )
        elif action not in {"browse", "transfer-receive-directory", "model-capabilities"}:
            if state == "applied" and action == "dispatch":
                db.execute(
                    "INSERT INTO project_workspaces(project_id,owner_id,node,status,write_policy,updated_at) "
                    "VALUES(?,?,?,?,?,?) ON CONFLICT(project_id,node) DO UPDATE SET "
                    "owner_id=excluded.owner_id,status=excluded.status,updated_at=excluded.updated_at",
                    (data["project_id"], row["owner_id"], row["node"], "ready", "single_writer", time.time()),
                )
            elif state == "applied" and action == "delete":
                self._apply_delete(db, data["id"], row["owner_id"], row["node"])
            elif state == "applied" and action in {"create", "configure"}:
                settings = result.get("settings", {})
                if not isinstance(settings, dict):
                    raise ValueError("Invalid applied settings")
                db.execute(
                    "UPDATE employees SET settings=?,name=?,status=?,revision=revision+1 WHERE id=? AND status<>'deleted'",
                    (
                        canonical(settings),
                        result.get("name", data.get("name", ""))
                        or db.execute("SELECT name FROM employees WHERE id=?", (data["id"],)).fetchone()["name"],
                        "idle",
                        data["id"],
                    ),
                )
            elif state == "failed" and action == "create":
                db.execute(
                    "UPDATE employees SET status='failed' WHERE id=? AND status<>'deleted'",
                    (data["id"],),
                )
        if action == "transfer-receive-directory":
            # The trusted relay must see the signed path while delivering the
            # command, but it has no reason to retain that filesystem detail
            # after the target machine reports a terminal result.
            envelope = json.loads(row["envelope"])
            envelope["body"]["data"] = {"path": "[redacted]"}
            db.execute(
                "UPDATE owner_commands SET state=?,result=?,envelope=? WHERE id=?",
                (state, encoded, canonical(envelope), command_id),
            )
        else:
            db.execute(
                "UPDATE owner_commands SET state=?,result=? WHERE id=?",
                (state, encoded, command_id),
            )
        self.store.emit_account_event(db, [row["owner_id"]], "owner-command")
        return {"ok": True}
