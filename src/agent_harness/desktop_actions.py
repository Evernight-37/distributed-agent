"""Desktop identity, owner, and project business action groups."""

import hashlib
import json
import secrets
import socket
import sys
import uuid
from pathlib import Path

from agent_harness.account_identity import (
    approve_certificate,
    decrypt_identity,
    generate_identity,
    sign_envelope,
)
from agent_harness.common import read_json
from agent_harness.account_recovery import create_recovery_package, recover_device
from agent_harness.ai_setup import RUNBOOKS, render_setup_prompt
from agent_harness.desktop_runtime import web_assets
from agent_harness.pull_worker import validate_server


def sealed_workspace(bridge, node, project, identity, path, server):
    from agent_harness import sealing

    if not isinstance(path, str) or not path.strip() or len(path) > 4096 or "\0" in path:
        raise ValueError("请输入执行机器上的绝对路径")
    if node == bridge.profile["node"] and server not in bridge._attached_services():
        raise ValueError("请先把本机接收端接入该项目的协作服务")
    public = bridge._device_sealing_key(node, server)
    if not public:
        raise ValueError("请先将执行机器上线以获取目录加密密钥")
    return sealing.seal(public, {"path": path.strip()}, {"target": node, "id": identity, "project": project})


def workspace_command(bridge, node, project, path, server):
    command_id = "command-" + secrets.token_hex(16)
    return sign_envelope(
        bridge.identity,
        {
            "domain": "harness-owner-command-v1",
            "account_id": bridge.identity["account_id"],
            "target": node,
            "id": command_id,
            "action": "workspace-set",
            "data": {
                "project_id": project,
                "sealed_workspace": sealed_workspace(bridge, node, project, command_id, path, server),
            },
        },
    )


def hosting_url(root):
    """The HTTPS address this machine publishes for its own team service.

    Read from the service record rather than by asking Tailscale, because the
    prompt only needs the string and a probe would make this fail offline.
    """
    value = read_json(Path(root) / "team-service" / "team-service.json", {})
    url = value.get("url") if isinstance(value, dict) else None
    if not isinstance(url, str) or not url.startswith("https://"):
        return None
    return url.rstrip("/")


def setup_targets(bridge):
    """Every service address an install prompt may legitimately point at.

    A machine that hosts the team service keeps its own profile on the loopback
    address, so the published HTTPS address never enters ``_services()``; without
    it here, the machine that owns the team entry could not hand out a prompt.
    """
    targets = set(bridge._services())
    url = hosting_url(bridge.root)
    if url:
        targets.add(url)
    return targets


class DesktopIdentityActions:
    """Local identity unlock, device association, and host ownership."""

    actions = frozenset(
        {
            "register",
            "login",
            "device-request",
            "device-claim",
            "host-local-enable",
            "recovery-export",
            "recovery-import",
            "ai-setup-prompt",
        }
    )

    def __init__(self, bridge):
        self.bridge = bridge

    def invoke(self, action, data):
        bridge = self.bridge
        if action == "ai-setup-prompt":
            if not bridge.identity:
                raise PermissionError("请先登录")
            platform = data.get("platform")
            runbook = RUNBOOKS.get(platform)
            if runbook is None:
                raise ValueError("未知的目标平台")
            server = data["server"].strip().rstrip("/")
            validate_server(server)
            if server not in setup_targets(bridge):
                raise ValueError("只能为当前账户已接入的协作服务生成提示词")
            prompt = render_setup_prompt(web_assets() / runbook, server)
            return {"server": server, "platform": platform, "prompt": prompt}
        if action == "recovery-export":
            if not bridge.identity:
                raise PermissionError("请先登录")
            package = create_recovery_package(bridge.identity, data.get("recovery_password", ""))
            if not bridge.window:
                raise RuntimeError("恢复包只能在桌面应用中导出")
            import webview

            chosen = bridge.window.create_file_dialog(
                webview.FileDialog.SAVE,
                save_filename="Foolship-recovery.json",
                file_types=("Foolship recovery (*.json)",),
            )
            if not chosen:
                return {"saved": False}
            target = Path(chosen[0] if isinstance(chosen, (list, tuple)) else chosen)
            target.write_text(json.dumps(package, ensure_ascii=False, indent=2), encoding="utf-8")
            return {"saved": True, "name": target.name}
        if action == "recovery-import":
            if bridge.identity:
                raise ValueError("请先退出当前账户")
            if not bridge.window:
                raise RuntimeError("恢复包只能在桌面应用中导入")
            import webview

            chosen = bridge.window.create_file_dialog(
                webview.FileDialog.OPEN,
                file_types=("Foolship recovery (*.json)",),
            )
            if not chosen:
                return {"imported": False}
            source = Path(chosen[0] if isinstance(chosen, (list, tuple)) else chosen)
            if not source.is_file() or source.stat().st_size > 1024 * 1024:
                raise ValueError("恢复包无效或过大")
            try:
                package = json.loads(source.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                raise ValueError("恢复包不是有效的 JSON 文件") from None
            identity = recover_device(package, data.get("recovery_password", ""))
            server = bridge._server(data.get("server"))
            challenge = bridge._post(server, {"action": "challenge", "public_key": identity["public_key"]})
            body = {
                "domain": "harness-account-request-v1",
                "nonce": challenge["nonce"],
                "operation": "activate-device",
                "payload": {"device_name": socket.gethostname()},
            }
            activated = bridge._post(
                server,
                {"action": "activate-device", "envelope": sign_envelope(identity, body)},
            )
            bridge.identity = identity
            bridge.profile = {
                "id": secrets.token_hex(16),
                "username": activated.get("username", "已恢复账户"),
                "server": server,
                "node": activated["node"],
            }
            bridge.activated_services = {server}
            bridge._save_profile(data.get("password", ""))
            bridge._enroll()
            return {"imported": True}
        if action == "register":
            identity = generate_identity()
            server = bridge._server(data.get("server"))
            store = None
            if server == "http://127.0.0.1:8765":
                store = bridge._local_host_state(public_key=identity["public_key"])
                store.claim_local_host(
                    identity["account_id"],
                    "device-" + hashlib.sha256(identity["public_key"].encode()).hexdigest()[:24],
                )
            challenge = bridge._post(server, {"action": "challenge", "public_key": identity["public_key"]})
            body = {
                "domain": "harness-account-request-v1",
                "nonce": challenge["nonce"],
                "operation": "register",
                "payload": {
                    "name": data["username"],
                    "device_name": (data.get("device_name") or socket.gethostname()),
                },
            }
            bridge._post(
                server,
                {"action": "register", "envelope": sign_envelope(identity, body)},
            )
            bridge.identity = identity
            bridge.profile = {
                "id": secrets.token_hex(16),
                "username": data["username"],
                "server": server,
                "node": "device-" + hashlib.sha256(identity["public_key"].encode()).hexdigest()[:24],
                "local_host_enabled": server == "http://127.0.0.1:8765",
            }
            if store:
                bridge.profile["local_host_state"] = str(store.root)
            bridge._save_profile(data.get("password", ""))
            bridge._enroll()
            return {"created": True}
        if action == "login":
            profile = next((p for p in bridge._profiles() if p["id"] == data["profile"]), None)
            if not profile:
                raise ValueError("本地账户不存在")
            identity = decrypt_identity(profile["encrypted"], data.get("password", ""))
            bridge.identity = identity
            bridge.profile = profile
            if profile["encrypted"].get("version") == 1:
                bridge._save_profile(data.get("password", ""))
            if profile["server"] == "http://127.0.0.1:8765":
                try:
                    bridge._server(profile["server"])
                except (OSError, RuntimeError, ValueError):
                    bridge.identity = None
                    bridge.profile = None
                    raise
            bridge.activated_services = {bridge.profile["server"]}
            if (
                getattr(sys, "frozen", False)
                and bridge.profile["server"] == "http://127.0.0.1:8765"
                and not bridge.profile.get("local_host_state")
            ):
                try:
                    store = bridge._local_host_state()
                    bridge.profile["local_host_state"] = str(store.root)
                    bridge._save_public_profile()
                except (OSError, RuntimeError, ValueError, PermissionError):
                    pass
            bridge._dashboard()
            bridge._sync_service_links(force=True)
            for server in bridge._attached_services():
                try:
                    bridge._activate_service(server)
                    bridge._enroll() if server == bridge.profile["server"] else bridge._enroll(server)
                except (OSError, RuntimeError, ValueError):
                    pass
            bridge._ensure_receivers()
            try:
                bridge._retry_mcp_revocations()
            except (OSError, RuntimeError, ValueError, PermissionError):
                pass
            if bridge._mcp_grant_path().is_file():
                try:
                    bridge._sync_mcp_delegate()
                except (OSError, RuntimeError, ValueError, PermissionError):
                    pass
            # "Remember me" is one account at a time: checking it here replaces any
            # other remembered account, and leaving it unchecked forgets this one.
            from agent_harness import autologin

            if data.get("remember"):
                autologin.save(bridge.root, profile["id"], data.get("password", ""))
            else:
                autologin.clear(bridge.root)
            return {"unlocked": True}
        if action == "device-request":
            identity = generate_identity()
            server = bridge._server(data.get("server"))
            name = data.get("name") or socket.gethostname()
            result = bridge._post(
                server,
                {
                    "action": "request-device",
                    "public_key": identity["public_key"],
                    "name": name,
                },
            )
            bridge.pending = {
                "identity": identity,
                "server": server,
                "password": data.get("password", ""),
                "request": result,
            }
            return result
        if action == "device-claim":
            if not bridge.pending:
                raise ValueError("本机没有待关联请求")
            pending = bridge.pending
            result = bridge._post(
                pending["server"],
                dict(action="claim-device", **pending["request"]),
            )
            if result.get("status") != "approved":
                return result
            identity = pending["identity"]
            identity.update(account_id=result["account_id"], chain=result["chain"])
            from agent_harness.account_identity import verify_envelope

            verify_envelope(
                sign_envelope(identity, {"claim": True}),
                expected_account=result["account_id"],
            )
            bridge.identity = identity
            bridge.profile = {
                "id": secrets.token_hex(16),
                "username": result["username"],
                "server": pending["server"],
                "node": "device-" + hashlib.sha256(identity["public_key"].encode()).hexdigest()[:24],
            }
            bridge.activated_services = {bridge.profile["server"]}
            bridge._save_profile(pending["password"])
            bridge.pending = None
            bridge._sync_service_links(force=True)
            bridge._enroll()
            return {"status": "approved"}
        if not bridge.identity:
            raise PermissionError("请先登录")
        return bridge._enable_local_host()


class DesktopOwnerActions:
    """Machine-owner device, employee, file picker, and approval actions."""

    actions = frozenset(
        {
            "device-inspect",
            "device-approve",
            "device-revoke",
            "device-rename",
            "employee-create",
            "employee-delete",
            "employee-delete-preview",
            "employee-configure",
            "employee-dispatch",
            "employee-withdraw",
            "project-agent-create",
            "project-agent-configure",
            "project-agent-delete",
            "project-agent-models",
            "workspace-configure",
            "workspace-command",
            "workspace-picker",
            "attachment-save",
        }
    )

    def __init__(self, bridge):
        self.bridge = bridge

    def _agent_settings(self, data, *, local_model):
        settings = {key: data[key] for key in ("model", "effort", "enabled", "stages", "timeout")}
        settings["strict_worktree"] = data.get("strict_worktree", False)
        settings["attachment_policy"] = data.get("attachment_policy", "ask")
        if "model_config_version" in data:
            settings["model_config_version"] = data["model_config_version"]
        network = data.get("network") or {"mode": "machine"}
        if not isinstance(network, dict) or network.get("mode") not in {"machine", "direct", "custom"}:
            raise ValueError("无效的网络设置")
        settings["network"] = {"mode": network["mode"]}
        if network["mode"] == "custom":
            port = network.get("port")
            if type(port) is not int or not 1 <= port <= 65535:
                raise ValueError("代理端口必须在 1 到 65535 之间")
            settings["network"]["port"] = port
        settings["model"] = settings["model"].strip()
        if not settings["model"]:
            raise ValueError("请指定模型")
        if local_model and settings["enabled"]:
            from agent_harness import executors

            if executors.model_kind(self.bridge.root, settings["model"]) is None:
                raise ValueError("本机模型表里没有 " + settings["model"] + "；请先在本机可用模型设置中添加该模型")
        return settings

    def invoke(self, action, data):
        bridge = self.bridge
        if not bridge.identity:
            raise PermissionError("请先登录")
        if action == "device-inspect":
            request = bridge._rpc("inspect-device", {"code": data["code"]})
            request["public_key_fingerprint"] = hashlib.sha256(request["public_key"].encode()).hexdigest()[:16]
            bridge.inspected[request["id"]] = request
            return request
        if action == "device-approve":
            request = bridge.inspected.get(data["request_id"])
            if not request:
                raise ValueError("关联请求不存在")
            chain = approve_certificate(bridge.identity, request["public_key"])
            result = bridge._rpc("approve-device", {"request_id": request["id"], "chain": chain})
            bridge.inspected.pop(request["id"], None)
            return result
        if action == "device-revoke":
            server = data.get("server") or bridge.profile["server"]
            if server not in bridge._services():
                raise ValueError("未知服务")
            return bridge._rpc("revoke-device", data, server=server)
        if action == "device-rename":
            server = data.get("server") or bridge.profile["server"]
            if server not in bridge._services():
                raise ValueError("未知服务")
            return bridge._rpc(
                "rename-device",
                {"id": data.get("id"), "name": data.get("name")},
                server=server,
            )
        if action == "project-agent-models":
            project, node = data["project"], data["node"]
            server = bridge.project_servers.get(project, bridge.profile["server"])
            if data.get("command_id"):
                return bridge._rpc("command-status", {"id": data["command_id"]}, server=server)
            return bridge._owner("model-capabilities", node, {}, server)
        if action in {"project-agent-create", "project-agent-configure", "project-agent-delete"}:
            project = data["project"]
            server = bridge.project_servers.get(project, bridge.profile["server"])
            payload = {"project_id": project}
            if action == "project-agent-create":
                node = data["node"]
                if node == bridge.profile["node"] and server not in bridge._attached_services():
                    raise ValueError("请先把本机接收端接入该项目的协作服务")
                payload["id"] = "project-agent-" + secrets.token_hex(16)
            else:
                view = bridge._rpc("project", {"project": project}, server=server)
                member = next((agent for agent in view.get("members", []) if agent["id"] == data["agent_id"]), None)
                if not member or member["owner_id"] != bridge.identity["account_id"]:
                    raise PermissionError("只能配置或移除你在此项目里的 Agent")
                node = member["node"]
                payload.update(agent_id=member["id"], backend_project=member["backend_project"])
            if action != "project-agent-delete":
                mode = data.get("workspace_mode")
                # An omitted create mode is the existing share-directory wire format.
                if mode and (action != "project-agent-create" or mode != "shared"):
                    payload["workspace_mode"] = mode
                if mode == "custom":
                    payload["sealed_workspace"] = sealed_workspace(
                        bridge,
                        node,
                        project,
                        payload.get("id") or payload["agent_id"],
                        data.get("workspace_path"),
                        server,
                    )
                elif "workspace_path" in data:
                    raise ValueError("请先选择自定义工作目录")
                payload.update(
                    name=data["name"], settings=self._agent_settings(data, local_model=node == bridge.profile["node"])
                )
            return bridge._owner(action, node, payload, server)
        if action == "employee-create":
            server = data.get("server") or bridge.profile["server"]
            if server not in bridge._services():
                raise ValueError("请先加入该服务上的项目")
            if data["node"] == bridge.profile["node"] and server not in bridge._attached_services():
                raise ValueError("请先在设置中将本机 agent 接入该协作服务")
            return bridge._owner(
                "create",
                data["node"],
                {"id": "employee-" + secrets.token_hex(16), "name": data["name"]},
                server,
            )
        if action == "employee-delete-preview":
            employee = bridge._employee(data["id"])
            return bridge._rpc("employee-delete-preview", {"id": employee["id"]}, server=employee["server"], timeout=20)
        if action == "employee-delete":
            employee = bridge._employee(data["id"])
            return bridge._owner("delete", employee["node"], {"id": employee["id"]}, employee["server"])
        if action == "employee-configure":
            employee = bridge._employee(data["id"])
            settings = self._agent_settings(data, local_model=True)
            return bridge._owner(
                "configure",
                employee["node"],
                {"id": data["id"], "name": data["name"], "settings": settings},
                employee["server"],
                sealed=True,
            )
        if action in {"employee-dispatch", "employee-withdraw"}:
            employee = bridge._employee(data["id"])
            project_server = bridge.project_servers.get(data["project"])
            if project_server != employee["server"]:
                raise ValueError("只能派遣已接入这个项目服务的员工")
            return bridge._owner(
                "dispatch" if action.endswith("dispatch") else "withdraw",
                employee["node"],
                {"id": data["id"], "project_id": data["project"]},
                employee["server"],
            )
        if action == "workspace-command":
            server = data.get("server") or bridge.profile["server"]
            if server not in bridge._services():
                raise ValueError("未知服务")
            return bridge._rpc("workspace-command-status", {"id": data["command_id"]}, server=server)
        if action == "workspace-picker":
            if not bridge.window:
                raise RuntimeError("文件夹选择器尚未就绪")
            import webview

            chosen = bridge.window.create_file_dialog(webview.FileDialog.FOLDER)
            return {"path": chosen[0] if isinstance(chosen, (list, tuple)) and chosen else chosen or None}
        if action == "workspace-configure":
            server = bridge.project_servers.get(data["project"], data.get("server") or bridge.profile["server"])
            if "workspace_path" in data:
                envelope = workspace_command(bridge, data["node"], data["project"], data["workspace_path"], server)
                command = bridge._rpc("owner-command", {"envelope": envelope}, server=server)
                return {"configured": False, "pending": True, "command": command}
            if data["node"] != bridge.profile["node"]:
                command = bridge._owner(
                    "workspace-default",
                    data["node"],
                    {"project_id": data["project"]},
                    server=server,
                )
                return {"configured": False, "pending": True, "command": command}
            if not bridge.window:
                raise RuntimeError("文件夹选择器尚未就绪")
            import webview
            from agent_harness.owner_worker import OwnerControl
            from agent_harness.pull_worker import Connector

            chosen = bridge.window.create_file_dialog(webview.FileDialog.FOLDER)
            if not chosen:
                return {"configured": False}
            path = chosen[0] if isinstance(chosen, (list, tuple)) else chosen
            envelope = sign_envelope(
                bridge.identity,
                {
                    "domain": "harness-owner-command-v1",
                    "account_id": bridge.identity["account_id"],
                    "target": bridge.profile["node"],
                    "id": "local-workspace-" + secrets.token_hex(16),
                    "action": "workspace-configure",
                    "data": {"project_id": data["project"], "path": path},
                },
            )
            result = OwnerControl(Connector(bridge._runtime(server).config_path)).apply(envelope)
            if result["state"] != "applied":
                raise RuntimeError(result.get("result", {}).get("error", "项目工作目录配置失败"))
            status = bridge._rpc("workspace-ready", {"project": data["project"]}, server=server, timeout=20)
            return {"configured": True, "status": status}
        if not bridge.window:
            raise RuntimeError("文件保存窗口尚未就绪")
        from agent_harness.attachments import decode_file, safe_name
        import webview

        server = bridge.project_servers.get(data["project"], bridge.profile["server"])
        file = bridge._rpc("attachment-get", data, server=server, timeout=45)
        chosen = bridge.window.create_file_dialog(webview.FileDialog.SAVE, save_filename=safe_name(file["name"]))
        if not chosen:
            return {"saved": False}
        destination = Path(chosen if isinstance(chosen, str) else chosen[0])
        destination.write_bytes(decode_file(file["base64"]))
        return {"saved": True, "name": destination.name}


class DesktopTransferActions:
    """Account-level machine-to-machine file transfer controls."""

    actions = frozenset(
        {
            "file-transfer-dashboard",
            "file-transfer-receive-folder",
            "file-transfer-direct-send",
            "file-transfer-direct-cancel",
            "file-transfer-direct-respond",
            "file-transfer-open-folder",
        }
    )

    def __init__(self, bridge):
        self.bridge = bridge

    def _collect(self):
        """Direct transfers and reachable machines from every linked service."""
        bridge = self.bridge
        direct, contacts, devices, unavailable = [], [], [], []
        for server in (item["server"] for item in bridge._dashboard().get("services", [])):
            try:
                peers = bridge._rpc("transfer-peers", server=server, timeout=10)
            except (OSError, RuntimeError, ValueError, PermissionError):
                unavailable.append(server)
                continue
            contacts.extend(dict(item, server=server) for item in peers.get("contacts", []))
            devices.extend(dict(item, server=server) for item in peers.get("devices", []))
            direct.extend(self._direct_rows(server))
        return direct, contacts, devices, unavailable

    def _direct_rows(self, server):
        from agent_harness import direct_receive

        try:
            offered = direct_receive.incoming(self.bridge, server)
            sent = direct_receive.outgoing(self.bridge, server)
        except (OSError, RuntimeError, ValueError, PermissionError):
            return []
        return [dict(row, server=server, transport="direct", incoming=True) for row in offered] + [
            dict(row, server=server, transport="direct", incoming=False) for row in sent
        ]

    def _name(self, direct, contacts, devices):
        """Attach the peer's name, which is the only thing the page shows."""
        people = {(item["server"], item["id"]): item["username"] for item in contacts}
        machines = {(item["server"], item["node"]): item["name"] for item in devices}
        me = self.bridge.identity["account_id"]
        for item in direct:
            if item.get("owner_id") == me:
                node = item.get("from_node") if item.get("incoming") else item.get("to_node")
                item["peer_name"] = machines.get((item["server"], node), "我的另一台机器")
            else:
                peer = item.get("owner_id") if item.get("incoming") else item.get("recipient_id")
                item["peer_name"] = people.get((item["server"], peer), "协作成员")

    def _dashboard(self):
        from agent_harness import direct_receive

        direct, contacts, devices, unavailable = self._collect()
        self._name(direct, contacts, devices)
        folder = direct_receive.receive_folder(self.bridge)
        return {
            "direct": direct,
            "contacts": contacts,
            "devices": devices,
            "settings": {
                "receive_folder": str(folder) if folder else None,
                # Only a folder the user picked counts as configured; the built-in
                # default exists so receiving works without any setup.
                "receive_folder_configured": direct_receive.configured_folder(self.bridge) is not None,
                "receive_folder_default": direct_receive.configured_folder(self.bridge) is None,
            },
            "unavailable_services": unavailable,
        }

    def invoke(self, action, data):
        bridge = self.bridge
        if not bridge.identity:
            raise PermissionError("请先登录")
        if action == "file-transfer-dashboard":
            from agent_harness import direct_receive, direct_send

            server = data.get("server") or bridge.profile["server"]
            direct_send.observe(bridge, server)
            direct_receive.consume_all(bridge)
            return self._dashboard()
        if action == "file-transfer-open-folder":
            import subprocess
            import sys as _sys

            from agent_harness import direct_receive

            folder = direct_receive.receive_folder(bridge)
            if folder is None:
                raise ValueError("本机还没有接收目录")
            if _sys.platform == "win32":
                import os

                os.startfile(str(folder))  # noqa: S606 - opening one known folder
            elif _sys.platform == "darwin":
                subprocess.Popen(["open", str(folder)])
            else:
                subprocess.Popen(["xdg-open", str(folder)])
            return {"opened": str(folder)}
        if action == "file-transfer-receive-folder":
            node = data.get("node") or bridge.profile["node"]
            server = data.get("server") or bridge.profile["server"]
            if node != bridge.profile["node"]:
                remote_path = data.get("path")
                if not isinstance(remote_path, str) or not remote_path.strip():
                    raise ValueError("请填写目标机器上的绝对接收目录")
                command = bridge._owner(
                    "transfer-receive-directory",
                    node,
                    {"path": remote_path.strip()},
                    server=server,
                )
                return {"configured": False, "pending": True, "command": command}
            if not bridge.window:
                raise RuntimeError("文件夹选择器尚未就绪")
            import webview

            from agent_harness import direct_receive

            chosen = bridge.window.create_file_dialog(webview.FileDialog.FOLDER)
            if not chosen:
                return {"configured": False}
            folder = chosen[0] if isinstance(chosen, (list, tuple)) else chosen
            direct_receive.set_receive_folder(bridge, folder)
            return {"configured": True}
        if action == "file-transfer-direct-send":
            if not bridge.window:
                raise RuntimeError("文件选择器尚未就绪")
            import webview

            from agent_harness import direct_send

            server = data["server"]
            if server not in bridge._services():
                raise ValueError("请选择当前账户已接入的协作服务")
            chosen = bridge.window.create_file_dialog(webview.FileDialog.OPEN)
            if not chosen:
                return {"selected": False}
            source = Path(chosen[0] if isinstance(chosen, (list, tuple)) else chosen)
            return direct_send.send(
                bridge,
                source,
                to_node=data.get("to_node"),
                recipient=data.get("recipient"),
                server=server,
            )
        if action == "file-transfer-direct-cancel":
            from agent_harness import direct_send

            return direct_send.cancel(data["id"])
        if action == "file-transfer-direct-respond":
            from agent_harness import direct_receive

            server = data["server"]
            if data.get("accept"):
                return direct_receive.accept(bridge, server, data["id"])
            return direct_receive.reject(bridge, server, data["id"])
        raise ValueError("未知文件传输操作")


class DesktopProjectActions:
    """Project routing, messaging, receivers, and local execution approval."""

    actions = frozenset(
        {
            "dashboard",
            "new-project",
            "join-project",
            "project",
            "project-lifecycle",
            "invite",
            "message",
            "project-work",
            "task-cancel",
            "task-resolve-local",
            "agent-permission",
            "permission-decide",
            "mcp-approval-policy",
            "set-admin",
            "conversation-read",
            "memory-note-add",
            "memory-note-delete",
            "memory-note-review",
            "attachment-upload",
            "attachment-get",
            "receiver-attach",
            "receiver-start",
            "receiver-stop",
            "approve-execution",
            "attachment-decide",
        }
    )

    def __init__(self, bridge):
        self.bridge = bridge

    def invoke(self, action, data):
        bridge = self.bridge
        if not bridge.identity:
            raise PermissionError("请先登录")
        if action == "dashboard":
            result = bridge._dashboard()
            bridge.job_servers = {}
            for device in result.get("devices", []):
                device["local"] = device.get("node", device.get("id")) == bridge.profile["node"]
            for employee in result.get("employees", []):
                if not employee.get("pending"):
                    employee["pending"] = None
            result["pending_devices"] = list(bridge.inspected.values())
            result["pending_approvals"] = []
            result["attachment_approvals"] = []
            archived_projects = {
                project["id"] for project in result.get("projects", []) if project.get("archived_at") is not None
            }
            for server in bridge._services():
                try:
                    pending = bridge._rpc("attachment-approvals", server=server, timeout=10)
                except (OSError, RuntimeError, ValueError, PermissionError):
                    continue
                result["attachment_approvals"].extend(dict(item, server=server) for item in pending.get("requests", []))
            for server in bridge._attached_services():
                runtime = bridge._runtime(server)
                for receipt in (runtime.root / "pull-receipts").glob("*.json"):
                    value = read_json(receipt, {})
                    if value.get("phase") == "waiting_local_approval":
                        job = value["job"]
                        backend = job["backend_project"]
                        template_name = job["request"].get("template")
                        template = read_json(
                            runtime.root / "projects" / backend / "execution_templates.json",
                            {},
                        ).get(template_name)
                        project = read_json(runtime.root / "projects" / backend / "project.json", {})
                        bridge.job_servers[job["id"]] = server
                        result["pending_approvals"].append(
                            {
                                "job_id": job["id"],
                                "project_archived": value.get("project_archived", False)
                                or job.get("project_id") in archived_projects,
                                "template": template_name,
                                "expected_template": template,
                                "argv": (template or {}).get("argv"),
                                "cwd": project.get("remote_path"),
                                "node": bridge.profile["node"],
                                "server": server,
                            }
                        )
            return result
        if action == "attachment-decide":
            server = data.get("server")
            if server not in bridge._services():
                raise ValueError("协作服务未连接")
            return bridge._rpc(
                "attachment-decide",
                {"id": data.get("id"), "approve": data.get("approve")},
                server=server,
                timeout=20,
            )
        if action == "new-project":
            server = data.get("server") or bridge.profile["server"]
            if server == "http://127.0.0.1:8765" and not bridge.profile.get("local_host_enabled"):
                bridge._enable_local_host()
            if server not in bridge._services():
                raise ValueError("请先加入该协作服务")
            service = next(
                (item for item in bridge._dashboard()["services"] if item["server"] == server),
                {},
            )
            if not service.get("hosted_by_me"):
                raise PermissionError("只能在自己账户名下的协作服务创建项目")
            if service.get("workspace_capable") and not (data.get("node") and data.get("workspace_path")):
                raise ValueError("请选择执行机器和项目工作目录")
            bridge._activate_service(server)
            payload = {"name": data["name"]}
            if "node" in data or "workspace_path" in data:
                project = "project-" + secrets.token_hex(16)
                payload["workspace"] = workspace_command(
                    bridge, data.get("node"), project, data.get("workspace_path"), server
                )
            result = bridge._rpc("create-project", payload, server=server)
            bridge.project_servers[result["id"]] = server
            return dict(result, server=server)
        if action == "join-project":
            server = bridge._server(data.get("server") or bridge.profile["server"])
            if server in bridge._services():
                result = bridge._rpc("join-project", {"invite": data["invite"]}, server=server)
            else:
                challenge = bridge._post(
                    server,
                    {"action": "challenge", "public_key": bridge.identity["public_key"]},
                )
                payload = {
                    "invite": data["invite"],
                    "name": bridge.profile["username"],
                    "device_name": socket.gethostname(),
                }
                envelope = sign_envelope(
                    bridge.identity,
                    {
                        "domain": "harness-account-request-v1",
                        "nonce": challenge["nonce"],
                        "operation": "accept-project-invite",
                        "payload": payload,
                    },
                )
                result = bridge._post(
                    server,
                    {"action": "accept-project-invite", "envelope": envelope},
                )
                bridge.activated_services.add(server)
                bridge.profile.setdefault("services", []).append(server)
                bridge._save_public_profile()
                bridge._sync_service_links(force=True)
            if bridge._mcp_grant_path().is_file():
                bridge._sync_mcp_delegate([server])
            bridge.project_servers[result["project"]] = server
            return dict(result, server=server)
        if action == "task-resolve-local":
            if data.get("confirm_no_job") is not True:
                raise ValueError("请先确认本机原任务的进程已停止")
            project = data["project"]
            server = bridge.project_servers.get(project, bridge.profile["server"])
            task = bridge._rpc("task-status", {"task": data["task_id"]}, server=server)
            recovery = task.get("local_recovery") or {}
            node = bridge.profile["node"]
            job_id = recovery.get("job_id") if isinstance(recovery, dict) else None
            if (
                task.get("project_id") != project
                or task.get("id") != data["task_id"]
                or task.get("state") != "unknown"
                or not isinstance(job_id, str)
                or not 1 <= len(job_id) <= 160
                or recovery.get("node") != node
            ):
                raise PermissionError("只能在原设备上核对由你负责且状态未知的任务")
            runtime = bridge._runtime(server)
            config = read_json(runtime.config_path, {})
            server_urls = {server}
            hosted = bridge.profile.get("hosted_service_url")
            loopback = "http://127.0.0.1:8765"
            if hosted and server in {hosted, loopback}:
                server_urls.update((hosted, loopback))
            if (
                not isinstance(config, dict)
                or config.get("node") != node
                or config.get("owner_account_id") != bridge.identity["account_id"]
                or config.get("server") not in server_urls
            ):
                raise PermissionError("本机接收服务与该任务的协作服务或账户不匹配")
            return runtime._control("action", {"action": "resolve-task", "job_id": job_id, "confirm_no_job": True})
        if action in {
            "project",
            "project-lifecycle",
            "invite",
            "message",
            "project-work",
            "task-cancel",
            "agent-permission",
            "permission-decide",
            "mcp-approval-policy",
            "set-admin",
            "conversation-read",
            "memory-note-add",
            "memory-note-delete",
            "memory-note-review",
            "attachment-upload",
            "attachment-get",
        }:
            project = data.get("project", data.get("id"))
            server = bridge.project_servers.get(project, bridge.profile["server"])
            payload = dict(data)
            if action == "message":
                payload.setdefault("client_message_id", str(uuid.uuid4()))
            result = bridge._rpc(
                action,
                payload,
                server=server,
                timeout=45 if action.startswith("attachment-") else 15,
            )
            if action == "project":
                result["server"] = server
            if action == "invite":
                from agent_harness.team_service import TeamService

                entry = TeamService(bridge.root, server).status()
                result["server"] = entry.get("url") if entry["state"] == "ready" else server
            return result
        if action == "receiver-attach":
            server = bridge._server(data["server"])
            if server not in bridge._services():
                raise ValueError("请先接受这个服务的项目邀请")
            bridge._activate_service(server)
            bridge._rpc("dashboard", server=server)
            bridge._enroll(server)
            if server != bridge.profile["server"] and server not in bridge.profile.setdefault("attached_services", []):
                bridge.profile["attached_services"].append(server)
                bridge._save_public_profile()
            return {"attached": True, "server": server}
        if action == "receiver-start":
            started = []
            for server in bridge._attached_services():
                bridge._activate_service(server)
                bridge._enroll() if server == bridge.profile["server"] else bridge._enroll(server)
                started.append(server)
            return {"started": started}
        if action == "receiver-stop":
            for server in bridge._attached_services():
                bridge._runtime(server).stop_and_wait()
            return {"stopped": True}
        return bridge._runtime(bridge._execution_server(data["job_id"]))._control(
            "action", dict(action="approve-execution", **data)
        )
