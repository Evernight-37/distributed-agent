"""Trusted native bridge. Local unlock passwords never leave this process."""

import json
import hashlib
import logging
import os
import secrets
import socket
import sys
import time
import threading
import urllib.request
import urllib.error
from pathlib import Path
from agent_harness.common import lock, read_json, validate_local_proxy, write_json
from agent_harness.hub_api import account_response
from agent_harness.protocol import ensure_hub_compatible
from agent_harness.desktop_runtime import DesktopRuntime, assets, python_command
from agent_harness.desktop_api import (
    DesktopControlAPI,
    DesktopSessionActions,
    DesktopSettingsActions,
    DesktopTeamServiceActions,
)
from agent_harness.desktop_actions import (
    DesktopIdentityActions,
    DesktopOwnerActions,
    DesktopProjectActions,
    DesktopTransferActions,
)
from agent_harness.runtime_paths import default_state

# The Hub validates these fields to route and authorize an owner command. They
# stay readable; everything else in the payload is sealed to the target machine.
OWNER_ROUTING_FIELDS = ("id", "project_id", "name")
from agent_harness.pull_worker import validate_server
from agent_harness.broker_transport import broker_opener
from agent_harness.account_identity import (
    generate_identity,
    sign_envelope,
    encrypt_identity,
    approve_delegate,
)
from agent_harness.event_pump import DesktopEventPump, notify_webview

MCP_DELEGATE_SCOPES = [
    "collaboration.message",
    "collaboration.read",
    "collaboration.task",
]


def pick_host_state(default, saved, has_database, knows_account):
    """Choose the collaboration service's state directory.

    A saved path can outlive the data it pointed at: moving user data leaves the
    profile pointing at the old directory, and starting the service there creates
    an empty database whose account has no devices. Data that actually holds this
    account wins; a location the user deliberately chose is still honoured.
    """
    default = Path(default).expanduser().resolve()
    saved = Path(saved).expanduser().resolve() if saved else None
    if saved is None or saved == default:
        return default
    if knows_account(default):
        return default
    if knows_account(saved):
        return saved
    if has_database(default) and not has_database(saved):
        return default
    return saved


class AppBridge:
    def __init__(self, root=None):
        self.root = Path(root or default_state()).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.identity = None
        self.profile = None
        self.autologin_failed = False
        self.window = None
        self.pending = None
        self.pending_restore = None
        self.inspected = {}
        self.project_servers = {}
        self.employee_servers = {}
        self.job_servers = {}
        self.last_service_sync = 0
        self.activated_services = set()
        self.guard = threading.RLock()
        self.event_pump = DesktopEventPump(
            self._event_wait,
            lambda cursor, server: notify_webview(self.window, cursor, server),
        )
        self.control_api = DesktopControlAPI(
            self._invoke,
            (
                DesktopSessionActions(self),
                DesktopSettingsActions(self),
                DesktopTeamServiceActions(self),
                DesktopIdentityActions(self),
                DesktopOwnerActions(self),
                DesktopTransferActions(self),
                DesktopProjectActions(self),
            ),
        )
        self.allow_window_close = False
        self.on_background = None
        self.tray_attention = None
        self.broker_proxy = read_json(self.root / "broker-network.json", {}).get("proxy")

    def _profiles(self):
        return [read_json(p) for p in (self.root / "profiles").glob("*.json")]

    def _post(self, server, data, timeout=15):
        validate_server(server)
        req = urllib.request.Request(
            server.rstrip("/") + "/api/account",
            data=json.dumps(data, ensure_ascii=False).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with broker_opener(self.broker_proxy).open(req, timeout=timeout) as response:
                try:
                    result = json.load(response)
                except ValueError:
                    # A proxy or an instance that is still starting can answer
                    # with a page instead of JSON; "Expecting value: char 0" is
                    # not something a person can act on.
                    raise RuntimeError("协作服务返回了无法解析的响应，它可能正在启动或重启；稍后再试即可。") from None
        except urllib.error.HTTPError as exc:
            try:
                message = json.load(exc).get("error", "服务拒绝请求")
            except Exception:
                message = "协作服务暂时不可用（HTTP " + str(exc.code) + "），请稍后重试。"
            if exc.code == 403:
                raise PermissionError(message) from None
            raise RuntimeError(message) from None
        except urllib.error.URLError:
            raise RuntimeError(
                "无法连接协作服务 " + server + "。请检查该电脑的服务是否运行，以及 Tailscale 是否已连接。"
            ) from None
        value = account_response(data, result)
        if data.get("action") == "challenge":
            ensure_hub_compatible(value)
        return value

    def _server(self, server):
        server = (server or "http://127.0.0.1:8765").rstrip("/")
        validate_server(server)
        if server == "http://127.0.0.1:8765":
            desired = self._host_state_root()
            active = self._active_host_state()
            if active and active != desired:
                # A portable upgrade may have started its adjacent empty data
                # directory before the user selected an existing profile.
                # Stop only a verified Foolship-managed host, then reopen the
                # saved project database for that profile.
                from agent_harness.app_lifecycle import HostRuntime

                HostRuntime(active).stop_and_wait()
            if getattr(sys, "frozen", False) and not (self.profile or {}).get("local_host_state"):
                state = desired
                if state.is_symlink():
                    raise ValueError("应用 data 目录不能是链接")
                state.mkdir(parents=True, exist_ok=True)
                self._secure(state)
            DesktopRuntime(self.root / "host").start_workbench(open_browser=False, state_root=desired)
        return server

    def _host_state_root(self):
        default = self.root / "team-service"
        saved = (self.profile or {}).get("local_host_state")

        chosen = pick_host_state(
            default,
            saved,
            has_database=self._state_has_database,
            knows_account=self._state_knows_account,
        )
        if saved and chosen != Path(saved).expanduser().resolve() and self.profile is not None:
            # Remember the correction so the next start does not repeat the search.
            self.profile["local_host_state"] = str(chosen)
            try:
                self._save_public_profile()
            except (OSError, RuntimeError, ValueError):
                pass
        return chosen

    def _state_has_database(self, state):
        return (Path(state).expanduser().resolve() / "collaboration.sqlite3").is_file()

    def _state_knows_account(self, state):
        """Whether this state directory's database holds the signed-in account."""
        import sqlite3
        from contextlib import closing

        account = (self.identity or {}).get("account_id")
        database = Path(state).expanduser().resolve() / "collaboration.sqlite3"
        if not account or not database.is_file():
            return False
        try:
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
                return db.execute("SELECT 1 FROM account_devices WHERE account_id=?", (account,)).fetchone() is not None
        except (sqlite3.Error, TypeError):
            return False

    def _active_host_state(self):
        if os.name != "nt":
            return None
        import subprocess
        from agent_harness.app_lifecycle import split_windows_command

        script = (
            "[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false); "
            "$l=Get-NetTCPConnection -State Listen -LocalAddress 127.0.0.1 -LocalPort 8765 -ErrorAction SilentlyContinue | Select-Object -First 1; "
            "if($l){$p=Get-CimInstance Win32_Process -Filter ('ProcessId='+$l.OwningProcess); "
            "@{executable=$p.ExecutablePath;command=$p.CommandLine}|ConvertTo-Json -Compress}"
        )
        try:
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode:
                return None
            record = json.loads(result.stdout)
            argv = split_windows_command(record.get("command") or "")
            if len(argv) not in (6, 7) or argv[1:3] != ["-X", "utf8"] or argv[4] != "--state":
                return None
            if len(argv) == 7 and argv[6] != "--desktop-control":
                return None
            executable = Path(record.get("executable") or "").resolve()
            if executable.name.lower() != "python.exe" or Path(argv[0]).resolve() != executable:
                return None
            if Path(argv[3]).name.lower() != "panel.py" or not Path(argv[3]).is_file():
                return None
            return Path(argv[5]).resolve()
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def _local_host_state(self, public_key=None):
        import sqlite3
        from contextlib import closing
        from agent_harness.collaboration_store import Store

        challenge = self._post(
            "http://127.0.0.1:8765",
            {
                "action": "challenge",
                "public_key": public_key or self.identity["public_key"],
            },
        )

        def candidates():
            yield (self.profile or {}).get("local_host_state")
            yield self._host_state_root()
            yield self._active_host_state()

        seen = set()
        for candidate in candidates():
            if not candidate:
                continue
            state = Path(candidate).resolve()
            if state in seen:
                continue
            seen.add(state)
            database = state / "collaboration.sqlite3"
            if not database.is_file():
                continue
            try:
                with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
                    local_id = db.execute("SELECT service_id FROM service_metadata WHERE id=1").fetchone()[0]
            except (sqlite3.Error, TypeError, IndexError):
                continue
            if challenge.get("service_id") == local_id:
                return Store(state)
        raise ValueError("本机已有协作服务，但应用无法确认其数据目录。项目数据不会被覆盖；请更新服务后重试。")

    def _owned_local_store(self):
        if not self.identity or not self.profile:
            raise PermissionError("请先登录")
        if self._hosting_server() != "http://127.0.0.1:8765":
            raise PermissionError("只能在协作服务所在的电脑管理备份")
        store = self._local_host_state()
        owner = store.host_owner()
        if not owner or owner.get("owner_account_id") != self.identity["account_id"]:
            raise PermissionError("只有协作服务所属账户可以备份或恢复数据")
        return store

    def _enable_local_host(self):
        if not self.identity:
            raise PermissionError("请先解锁账户")
        local = self._server("http://127.0.0.1:8765")
        store = self._local_host_state()
        store.claim_local_host(self.identity["account_id"], self.profile["node"])
        challenge = self._post(local, {"action": "challenge", "public_key": self.identity["public_key"]})
        body = {
            "domain": "harness-account-request-v1",
            "nonce": challenge["nonce"],
            "operation": "register",
            "payload": {
                "name": self.profile["username"],
                "device_name": socket.gethostname(),
            },
        }
        self._post(
            local,
            {"action": "register", "envelope": sign_envelope(self.identity, body)},
        )
        self.activated_services.add(local)
        self.profile["local_host_enabled"] = True
        self.profile["local_host_state"] = str(store.root)
        if local != self.profile["server"]:
            self.profile.setdefault("attached_services", []).append(local)
        self._save_public_profile()
        self._enroll(local)
        if self._mcp_grant_path().is_file():
            self._sync_mcp_delegate([local])
        return {"enabled": True, "server": local}

    def _hosting_server(self):
        if self.profile and (
            self.profile["server"] == "http://127.0.0.1:8765" or self.profile.get("local_host_enabled")
        ):
            return "http://127.0.0.1:8765"
        return self.profile["server"]

    def _publish_hosted_service(self, status):
        self._record_team_origin(status)
        if not self.profile.get("local_host_enabled") or self.profile["server"] == "http://127.0.0.1:8765":
            return
        url = status.get("url") if isinstance(status, dict) and status.get("state") == "ready" else None
        if not isinstance(url, str) or not url.startswith("https://"):
            return
        if self.profile.get("hosted_service_url") == url:
            return
        try:
            self._rpc("link-service", {"server": url}, server=self.profile["server"])
        except (OSError, RuntimeError, PermissionError):
            return
        self.profile["hosted_service_url"] = url
        self.profile.setdefault("services", []).append(url)
        self.profile.setdefault("attached_services", []).append(url)
        self._save_public_profile()

    def _record_team_origin(self, status):
        """Persist only a locally verified Tailscale Serve origin for panel restarts."""
        if not isinstance(status, dict) or status.get("state") != "ready":
            return
        url = status.get("url")
        if not isinstance(url, str) or not url.startswith("https://"):
            return
        write_json(
            self._host_state_root() / "team-service.json",
            {
                "mode": "tailscale-serve",
                "url": url,
                "proxy": "http://127.0.0.1:8765",
                "tailnet_only": True,
            },
        )

    def _rpc(self, operation, payload=None, server=None, timeout=15):
        if not self.identity:
            raise PermissionError("请先解锁账户")
        server = server or self.profile["server"]
        challenge = self._post(
            server,
            {"action": "challenge", "public_key": self.identity["public_key"]},
            timeout,
        )
        features = set(challenge.get("features", []))
        owner_body = (payload or {}).get("envelope", {}).get("body", {}) if operation == "owner-command" else {}
        if "project_workspace_v1" not in features and (
            (operation == "create-project" and "workspace" in (payload or {}))
            or (operation == "owner-command" and owner_body.get("action") == "workspace-set")
            or (
                operation == "owner-command"
                and owner_body.get("action") == "project-agent-configure"
                and "workspace_mode" in (owner_body.get("data") or {})
            )
        ):
            raise RuntimeError("协作服务尚不支持此工作目录操作。请升级托管端和执行机器。")
        if (
            operation.startswith("attachment-") or (payload or {}).get("attachment_ids")
        ) and "chat_attachments_v1" not in features:
            raise RuntimeError("托管端尚不支持附件。请将协作服务升级到当前版本并重启后再试。")
        if operation.startswith("transfer-") and "device_file_transfers_v1" not in features:
            raise RuntimeError("协作服务尚不支持文件速传。请将托管端升级到当前版本并重启后再试。")
        if operation == "project-work" and "project_work_v1" not in features:
            raise RuntimeError("协作服务尚不支持项目任务。请升级托管端并重启协作服务。")
        if operation == "project-lifecycle" and "project_lifecycle_v1" not in features:
            raise RuntimeError("协作服务尚不支持项目归档。请升级托管端并重启协作服务。")
        if operation == "memory-note-review" and "project_memory_review_v1" not in features:
            raise RuntimeError("协作服务尚不支持审核项目记忆。请升级托管端并重启协作服务。")
        if (
            operation
            in {
                "project",
                "message",
                "conversation-read",
                "memory-note-add",
                "memory-note-delete",
            }
            and "conversation_privacy_v2" not in features
        ):
            raise RuntimeError("协作服务版本过旧，尚不能保护新会话的隐私。请让托管电脑更新应用并重启协作服务。")
        if operation == "message" and not {
            "mention_agent_id",
            "anchored_reply_draft",
        }.issubset(features):
            raise RuntimeError("协作服务版本过旧。请让托管电脑更新应用并重启协作服务后再发送消息。")
        envelope = sign_envelope(
            self.identity,
            {
                "domain": "harness-account-request-v1",
                "nonce": challenge["nonce"],
                "operation": operation,
                "payload": payload or {},
            },
        )
        result = self._post(server, {"action": "rpc", "envelope": envelope}, timeout)
        if operation in {"project", "dashboard"} and isinstance(result, dict):
            result["capabilities"] = sorted(features)
        return result

    def _event_wait(self, identity, server, cursor, wait_seconds):
        """Signed long wait using an immutable identity snapshot."""

        challenge = self._post(
            server,
            {"action": "challenge", "public_key": identity["public_key"]},
            min(10, wait_seconds + 5),
        )
        if "event_cursor_v1" not in set(challenge.get("features", [])):
            raise RuntimeError("协作服务尚不支持实时事件")
        attention = getattr(self, "tray_attention", None)
        payload = {"cursor": cursor, "wait_seconds": wait_seconds}
        if attention is not None:
            payload["attention"] = True
        envelope = sign_envelope(
            identity,
            {
                "domain": "harness-account-request-v1",
                "nonce": challenge["nonce"],
                "operation": "events-wait",
                "payload": payload,
            },
        )
        result = self._post(
            server,
            {"action": "rpc", "envelope": envelope},
            wait_seconds + 5,
        )
        if not isinstance(result, dict) or not isinstance(result.get("cursor"), int):
            raise RuntimeError("协作服务返回了无效事件游标")
        if attention is not None and self.tray_attention is attention and "attention" in result:
            attention(identity.get("account_id"), server, result["cursor"], result["attention"])
        return result

    def _sync_event_pump(self):
        identity = self.identity if self.window else None
        services = self._services() if identity and self.profile else ()
        self.event_pump.update(identity, services)

    def _save_profile(self, password):
        self.profile["encrypted"] = encrypt_identity(self.identity, password)
        path = self.root / "profiles" / (self.profile["id"] + ".json")
        write_json(path, self.profile)
        self._secure(path)

    def _save_public_profile(self):
        path = self.root / "profiles" / (self.profile["id"] + ".json")
        write_json(path, self.profile)
        self._secure(path)

    def _mcp_grant_path(self):
        if not self.profile:
            raise PermissionError("请先登录")
        return self.root / "mcp" / ("grant-" + self.profile["id"] + ".json")

    def _mcp_revocation_path(self):
        if not self.profile:
            raise PermissionError("请先登录")
        return self.root / "mcp" / ("revoke-" + self.profile["id"] + ".json")

    def _mcp_name(self):
        if not self.profile:
            raise PermissionError("请先登录")
        return "foolship-" + self.profile["id"].lower()

    def _register_mcp_delegate(self, server, grant, timeout=8):
        challenge = self._post(
            server,
            {"action": "challenge", "public_key": grant["identity"]["public_key"]},
            timeout,
        )
        if "codex_mcp_v1" not in set(challenge.get("features", [])):
            raise RuntimeError("协作服务版本过旧，尚未支持受限 Codex MCP 身份")
        body = {
            "domain": "harness-account-request-v1",
            "nonce": challenge["nonce"],
            "operation": "activate-device",
            "payload": {"device_name": socket.gethostname() + " · Codex MCP"},
        }
        self._post(
            server,
            {
                "action": "activate-device",
                "envelope": sign_envelope(grant["identity"], body),
            },
            timeout,
        )

    def _sync_mcp_delegate(self, servers=None):
        path = self._mcp_grant_path()
        grant = read_json(path)
        if not grant:
            return {"enabled": False, "warnings": []}
        if (
            grant.get("profile_id") != self.profile["id"]
            or grant.get("identity", {}).get("account_id") != self.identity["account_id"]
        ):
            raise PermissionError("Codex MCP 授权不属于当前账户")
        candidates = list(dict.fromkeys(servers or self._services()))
        warnings = []
        registered = []
        for server in candidates:
            try:
                self._register_mcp_delegate(server, grant)
                registered.append(server)
            except (OSError, RuntimeError, PermissionError, ValueError) as exc:
                warnings.append({"server": server, "error": str(exc)})
        grant["servers"] = list(dict.fromkeys([*grant.get("servers", []), *candidates]))
        write_json(path, grant)
        self._secure(path)
        return {"enabled": True, "registered": registered, "warnings": warnings}

    def _codex_path(self):
        saved = read_json(self.root / "codex-cli.json", {})
        selected = saved.get("path") if isinstance(saved, dict) else None
        if selected and Path(selected).is_file():
            return selected
        from agent_harness import executors

        status = executors.status_of(self._runtime().root, executors.CODEX)
        if not status.get("found"):
            raise RuntimeError("未找到可运行的 Codex CLI，请先在设置中完成检测")
        return status["path"]

    def _mcp_launcher_path(self):
        suffix = ".cmd" if os.name == "nt" else ".sh"
        return self.root / "mcp" / ("launch-" + self.profile["id"] + suffix)

    def _mcp_launch_command(self):
        return [
            python_command(),
            "-X",
            "utf8",
            str(assets() / "mcp_adapter.py"),
            "--grant",
            str(self._mcp_grant_path()),
            "--client",
            "codex",
        ]

    def _mcp_launch(self):
        # Codex stores the command it was given and compares it verbatim, so this
        # path has to survive an upgrade: the runtime it points at lives under a
        # content-addressed directory that changes on every release. Registering
        # that path made an update look like a stranger's entry.
        return [str(self._write_launcher(self._mcp_launcher_path(), self._mcp_launch_command()))]

    def _mcp_entry_is_ours(self, transport):
        """Whether an existing Codex entry was written by this application.

        Deliberately structural: the adapter and the grant path both move when the
        application data does, so an entry from an older layout must still be
        recognised as ours before it can be re-pointed. The caller has already
        checked that the entry name is this profile's.
        """
        parts = [str(transport.get("command") or "")] + [str(arg) for arg in transport.get("args") or []]
        joined = " ".join(parts).replace("\\", "/")
        if "mcp_adapter.py" in joined and "--grant" in joined:
            return True
        # The stable launcher this application registers, wherever it used to live.
        # Split on both separators: the entry is written on Windows but may be read
        # by a build running anywhere.
        name = str(transport.get("command") or "").replace("\\", "/").rsplit("/", 1)[-1].lower()
        return name.startswith("launch-") and name.endswith((".cmd", ".sh"))

    def _codex_mcp(self, *arguments, check=True):
        import subprocess

        result = subprocess.run(
            [self._codex_path(), "mcp", *arguments],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if check and result.returncode:
            raise RuntimeError((result.stderr or result.stdout or "Codex MCP 配置失败").strip()[:1000])
        return result

    def _configured_mcp(self):
        result = self._codex_mcp("get", self._mcp_name(), "--json", check=False)
        if result.returncode:
            return None
        value = json.loads(result.stdout)
        transport = value.get("transport", {})
        expected = self._mcp_launch()
        if (
            value.get("name") == self._mcp_name()
            and transport.get("type") == "stdio"
            and transport.get("command") == expected[0]
            and transport.get("args") == expected[1:]
        ):
            return value
        if (
            value.get("name") == self._mcp_name()
            and transport.get("type") == "stdio"
            and self._mcp_entry_is_ours(transport)
        ):
            # Our own entry, recorded against an older install layout. Re-point it
            # instead of refusing: after an upgrade it would otherwise look like a
            # stranger's configuration forever.
            self._codex_mcp("remove", self._mcp_name(), check=False)
            self._codex_mcp("add", self._mcp_name(), "--", *expected)
            refreshed = self._codex_mcp("get", self._mcp_name(), "--json", check=False)
            if refreshed.returncode == 0:
                return json.loads(refreshed.stdout)
        raise RuntimeError("Codex 中已有同名但来源不同的 MCP 配置；为避免覆盖，Foolship 未修改它")

    def _retry_mcp_revocations(self):
        path = self._mcp_revocation_path()
        pending = read_json(path, {})
        entries = pending.get("entries", []) if isinstance(pending, dict) else []
        retained = []
        warnings = []
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("public_key"):
                continue
            failed = []
            for server in list(dict.fromkeys(entry.get("servers", []))):
                try:
                    self._rpc(
                        "revoke-delegate",
                        {"public_key": entry["public_key"]},
                        server=server,
                        timeout=5,
                    )
                except (OSError, RuntimeError, PermissionError, ValueError) as exc:
                    failed.append(server)
                    warnings.append({"server": server, "error": str(exc)})
            if failed:
                retained.append({"public_key": entry["public_key"], "servers": failed})
        if retained:
            write_json(path, {"entries": retained})
            self._secure(path)
        else:
            path.unlink(missing_ok=True)
        return warnings

    def _queue_mcp_revocation(self, public, servers):
        path = self._mcp_revocation_path()
        pending = read_json(path, {})
        entries = pending.get("entries", []) if isinstance(pending, dict) else []
        merged = {
            entry["public_key"]: list(dict.fromkeys(entry.get("servers", [])))
            for entry in entries
            if isinstance(entry, dict) and entry.get("public_key")
        }
        merged[public] = list(dict.fromkeys([*merged.get(public, []), *servers]))
        write_json(
            path,
            {"entries": [{"public_key": key, "servers": value} for key, value in merged.items()]},
        )
        self._secure(path)

    def _mcp_status(self):
        path = self._mcp_grant_path()
        grant = read_json(path)
        configured = False
        warning = None
        try:
            entry = self._configured_mcp()
            configured = entry is not None
        except (OSError, RuntimeError, ValueError) as exc:
            warning = str(exc)
        pending = read_json(self._mcp_revocation_path(), {}) if self.identity else {}
        entries = pending.get("entries", []) if isinstance(pending, dict) else []
        pending_count = sum(len(entry.get("servers", [])) for entry in entries if isinstance(entry, dict))
        result = {
            "enabled": bool(grant),
            "configured": configured,
            "pending_revocations": pending_count,
        }
        if warning:
            result["warnings"] = [warning]
        if pending_count:
            result.setdefault("warnings", []).append("有离线协作服务尚未完成授权撤销；下次登录会自动重试")
        return result

    def _enable_mcp(self):
        self._retry_mcp_revocations()
        configured = self._configured_mcp()
        _, created = self._ensure_mcp_grant()
        synced = self._sync_mcp_delegate()
        if not synced["registered"]:
            if created:
                self._mcp_grant_path().unlink(missing_ok=True)
            raise RuntimeError("没有协作服务接受 Codex 授权；请先恢复服务连接再重试")
        # Codex owns config serialization. Only create this profile's unique
        # entry, and never replace a same-name entry whose command differs.
        if configured is None:
            self._codex_mcp("add", self._mcp_name(), "--", *self._mcp_launch())
        return {**self._mcp_status(), **synced}

    def _ensure_mcp_grant(self):
        """Create this profile's capability-scoped delegate once."""
        path = self._mcp_grant_path()
        grant = read_json(path)
        if grant:
            return grant, False
        delegate = generate_identity()
        delegate.update(
            account_id=self.identity["account_id"],
            chain=approve_delegate(self.identity, delegate["public_key"], MCP_DELEGATE_SCOPES),
        )
        grant = {
            "version": 1,
            "profile_id": self.profile["id"],
            "username": self.profile["username"],
            "identity": delegate,
            "scopes": list(MCP_DELEGATE_SCOPES),
            "servers": self._services(),
            "created_at": time.time(),
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json(path, grant)
        self._secure(path)
        return grant, True

    def _dsh_mcp_name(self):
        from agent_harness import dsh_mcp

        return dsh_mcp.server_name(self._mcp_name())

    def _dsh_mcp_command(self):
        return [
            python_command(),
            "-X",
            "utf8",
            str(assets() / "mcp_adapter.py"),
            "--grant",
            str(self._mcp_grant_path()),
            "--client",
            "dsh",
        ]

    def _dsh_mcp_launcher_path(self):
        # The trailing -dsh keeps this apart from the Codex launcher the same
        # profile may already have.
        suffix = ".cmd" if os.name == "nt" else ".sh"
        return self.root / "mcp" / ("launch-" + self.profile["id"] + "-dsh" + suffix)

    def refresh_mcp_launchers(self):
        """Repoint existing Codex/DSH launchers at this installation.

        The launcher is a stable file whose contents embed absolute paths to the
        runtime and the grant. A data-directory migration or a move of the
        program leaves those stale, so every start rewrites them (the writer is
        a no-op when nothing changed).
        """
        if not self.profile:
            return
        try:
            pairs = (
                (self._mcp_launcher_path(), self._mcp_launch_command()),
                (self._dsh_mcp_launcher_path(), self._dsh_mcp_command()),
            )
        except Exception:
            return
        for path, command in pairs:
            try:
                if path.is_file():
                    self._write_launcher(path, command)
            except Exception:
                continue

    def _write_launcher(self, path, command):
        """Write a launcher whose path is stable while its contents track the runtime."""
        import shlex
        import subprocess

        if os.name == "nt":
            body = "@echo off\r\n" + subprocess.list2cmdline(command) + "\r\n"
        else:
            body = "#!/bin/sh\nexec " + " ".join(shlex.quote(part) for part in command) + "\n"
        try:
            # newline="" keeps CRLF intact so an unchanged launcher is not
            # rewritten on every settings refresh.
            with path.open("r", encoding="utf-8", errors="replace", newline="") as stream:
                current = stream.read()
        except FileNotFoundError:
            current = None
        if current != body:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(path.name + ".tmp")
            temporary.write_text(body, encoding="utf-8", newline="")
            if os.name != "nt":
                temporary.chmod(0o700)
            os.replace(temporary, path)
        return path

    def _ensure_dsh_mcp_launcher(self):
        """Refresh the stable launcher the DeepSeek Harness entry points at.

        The runtime lives under a content-addressed directory, so pinning it in
        DeepSeek Harness's profile would break on every application upgrade. The
        launcher path is stable; only its contents are rewritten.
        """
        return self._write_launcher(self._dsh_mcp_launcher_path(), self._dsh_mcp_command())

    def _dsh_mcp_probe(self):
        """Fail unless DeepSeek Harness can still parse the profile patch.

        The desktop profile cannot be composed from the CLI (the Electron host
        owns it), so the written layer is applied as an overlay to the headless
        profile: a malformed document fails, unknown entry ids only warn.
        """
        import subprocess

        from agent_harness import dsh_mcp, executors

        status = executors.status_of(self._runtime().root, executors.DSH)
        if not status.get("found"):
            # Nothing to prove with; the entry stays removable from the UI.
            return
        path = dsh_mcp.patch_path(dsh_mcp.DEFAULT_PROFILE, self._dsh_home())
        if not path.exists():
            return
        result = subprocess.run(
            [status["path"], "--profile", "headless", "--patch", str(path), "--dump-config"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=90,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode:
            detail = (result.stderr or result.stdout or "").strip().splitlines()
            raise RuntimeError(detail[-1][:300] if detail else "配置无法解析")

    def _dsh_mcp_status(self):
        from agent_harness import dsh_mcp

        grant = read_json(self._mcp_grant_path())
        launch = [str(self._dsh_mcp_launcher_path())]
        # Self-heal after an upgrade: the launcher path is stable but its
        # contents track the current runtime. A failure here is reported rather
        # than swallowed: it makes the integration silently stop working.
        launcher_error = None
        try:
            self._ensure_dsh_mcp_launcher()
        except OSError as exc:
            launcher_error = str(exc)
        repaired = False
        state = dsh_mcp.status(launch=launch, name=self._dsh_mcp_name(), root_home=self._dsh_home())
        if state.get("stale") and launcher_error is None:
            # Moving user data leaves the entry pointing at a launcher that no
            # longer exists; re-point it when it is demonstrably dead.
            try:
                repaired = bool(
                    dsh_mcp.repair(
                        root_home=self._dsh_home(),
                        launch=launch,
                        name=self._dsh_mcp_name(),
                        probe=self._dsh_mcp_probe(),
                    ).get("repaired")
                )
            except (OSError, ValueError, RuntimeError):
                repaired = False
            state = dsh_mcp.status(launch=launch, name=self._dsh_mcp_name(), root_home=self._dsh_home())
        return {
            "enabled": bool(grant),
            "configured": state["installed"],
            "stale": state["stale"],
            "path": state["path"],
            "profile": state["profile"],
            "launcher": str(self._dsh_mcp_launcher_path()),
            "repaired": repaired,
            "launcher_error": launcher_error,
        }

    def _enable_dsh_mcp(self):
        from agent_harness import dsh_mcp

        self._retry_mcp_revocations()
        _, created = self._ensure_mcp_grant()
        synced = self._sync_mcp_delegate()
        if not synced["registered"]:
            if created:
                self._mcp_grant_path().unlink(missing_ok=True)
            raise RuntimeError("没有协作服务接受 DeepSeek Harness 授权；请先恢复服务连接再重试")
        launcher = self._ensure_dsh_mcp_launcher()
        installed = dsh_mcp.install(
            self._dsh_home(),
            [str(launcher)],
            self._dsh_mcp_name(),
            probe=self._dsh_mcp_probe,
        )
        return {**self._dsh_mcp_status(), **synced, **installed}

    def _disable_dsh_mcp(self):
        from agent_harness import dsh_mcp

        path = self._mcp_grant_path()
        grant = read_json(path)
        warnings = []
        if grant:
            public = grant.get("identity", {}).get("public_key")
            self._queue_mcp_revocation(public, list(dict.fromkeys(grant.get("servers", []))))
            warnings = self._retry_mcp_revocations()
        removed = dsh_mcp.remove(root_home=self._dsh_home())
        path.unlink(missing_ok=True)
        return {
            "enabled": False,
            "configured": False,
            "removed": removed["removed"],
            "warnings": warnings,
        }

    def _dsh_home(self):
        from agent_harness import dsh_mcp

        return dsh_mcp.home()

    def _disable_mcp(self):
        path = self._mcp_grant_path()
        grant = read_json(path)
        warnings = []
        if grant:
            public = grant.get("identity", {}).get("public_key")
            self._queue_mcp_revocation(public, list(dict.fromkeys(grant.get("servers", []))))
            warnings = self._retry_mcp_revocations()
        try:
            if self._configured_mcp() is not None:
                self._codex_mcp("remove", self._mcp_name(), check=False)
        except (OSError, RuntimeError, ValueError) as exc:
            warnings.append({"server": "Codex", "error": str(exc)})
        path.unlink(missing_ok=True)
        return {
            "enabled": False,
            "configured": False,
            "pending_revocations": len([w for w in warnings if w.get("server") != "Codex"]),
            "warnings": warnings,
        }

    def _services(self):
        if not self.profile:
            return []
        services = [self.profile["server"]]
        if self.profile.get("local_host_enabled"):
            services.append("http://127.0.0.1:8765")
        services.extend(self.profile.get("services", []))
        return list(dict.fromkeys(services))

    def _attached_services(self):
        services = [self.profile["server"], *self.profile.get("attached_services", [])]
        if self.profile.get("hosted_service_url") and self.profile["server"] != "http://127.0.0.1:8765":
            services = [server for server in services if server != self.profile["hosted_service_url"]]
        return list(dict.fromkeys(services))

    def _sync_service_links(self, force=False):
        if not self.profile or not self.identity:
            return
        if not force and time.monotonic() - self.last_service_sync < 30:
            return
        self.last_service_sync = time.monotonic()
        try:
            remote = self._rpc("service-links", timeout=5).get("servers", [])
        except (OSError, RuntimeError, ValueError, PermissionError):
            return
        changed = False
        for server in remote:
            try:
                validate_server(server)
            except (ValueError, TypeError):
                continue
            if server not in self._services():
                self.profile.setdefault("services", []).append(server)
                changed = True
        if changed:
            self._save_public_profile()
        for server in self._services()[1:]:
            if server == "http://127.0.0.1:8765":
                continue
            if server not in remote:
                try:
                    self._rpc("link-service", {"server": server})
                except (OSError, RuntimeError, ValueError):
                    pass

    def _activate_service(self, server, timeout=15):
        if server in self.activated_services:
            return
        challenge = self._post(
            server,
            {"action": "challenge", "public_key": self.identity["public_key"]},
            timeout,
        )
        envelope = sign_envelope(
            self.identity,
            {
                "domain": "harness-account-request-v1",
                "nonce": challenge["nonce"],
                "operation": "activate-device",
                "payload": {"device_name": socket.gethostname()},
            },
        )
        self._post(server, {"action": "activate-device", "envelope": envelope}, timeout)
        self.activated_services.add(server)

    def _secure(self, path):
        if os.name == "nt":
            import subprocess
            import csv

            no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            who = subprocess.check_output(
                ["whoami.exe", "/user", "/fo", "csv", "/nh"],
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=no_window,
            )
            sid = next(csv.reader(who.splitlines()))[-1]
            proc = subprocess.run(
                [
                    "icacls.exe",
                    str(path),
                    "/inheritance:r",
                    "/grant:r",
                    "*" + sid + ":F",
                    "*S-1-5-18:F",
                ],
                capture_output=True,
                timeout=15,
                creationflags=no_window,
            )
            if proc.returncode:
                raise RuntimeError("无法限制本地账户文件权限")
        else:
            path.chmod(0o700 if path.is_dir() else 0o600)

    def _runtime(self, server=None):
        if not self.profile:
            raise PermissionError("请先登录")
        server = server or self.profile["server"]
        if server == self.profile.get("hosted_service_url"):
            server = "http://127.0.0.1:8765"
        path = self.root / "receivers" / self.profile["node"]
        if server != self.profile["server"]:
            path = path.with_name(path.name + "-" + hashlib.sha256(server.encode()).hexdigest()[:16])
        return DesktopRuntime(path)

    def _execution_server(self, job_id):
        if not isinstance(job_id, str) or not 1 <= len(job_id) <= 160:
            raise ValueError("执行任务编号无效")
        cached = self.job_servers.get(job_id)
        if cached:
            return cached
        receipt_name = hashlib.sha256(job_id.encode()).hexdigest() + ".json"
        matches = []
        for server in self._attached_services():
            receipt = read_json(self._runtime(server).root / "pull-receipts" / receipt_name, {})
            job = receipt.get("job", {})
            if receipt.get("phase") == "waiting_local_approval" and isinstance(job, dict) and job.get("id") == job_id:
                matches.append(server)
        if len(matches) != 1:
            raise ValueError("找不到等待批准的本机执行任务" if not matches else "多个协作服务返回了相同的执行任务编号")
        self.job_servers[job_id] = matches[0]
        return matches[0]

    def _proxy_settings(self):
        saved = read_json(self.root / "codex-proxy.json")
        if saved is not None:
            return validate_local_proxy(saved)
        # Show an existing, simple loopback proxy in the UI before the first save.
        if self.profile:
            from urllib.parse import urlsplit

            network = read_json(self._runtime().root / "executor.json", {}).get("network_env", {})
            http, https = network.get("HTTP_PROXY"), network.get("HTTPS_PROXY")
            if isinstance(http, str) and http == https:
                try:
                    parsed = urlsplit(http)
                    if (
                        parsed.scheme == "http"
                        and parsed.hostname == "127.0.0.1"
                        and parsed.port
                        and not parsed.username
                        and not parsed.password
                        and not parsed.path
                        and not parsed.query
                        and not parsed.fragment
                    ):
                        return {"enabled": True, "port": parsed.port}
                except ValueError:
                    pass
        return {"enabled": False, "port": None}

    def _sync_proxy(self, runtime, setting):
        path = runtime.root / "executor.json"
        with lock(runtime.root / "executor.lock"):
            executor = read_json(path, {})
            network = dict(executor.get("network_env", {}))
            for key in (
                "HTTP_PROXY",
                "HTTPS_PROXY",
                "ALL_PROXY",
                "NO_PROXY",
                "WS_PROXY",
                "WSS_PROXY",
            ):
                network.pop(key, None)
                network.pop(key.lower(), None)
            if network:
                executor["network_env"] = network
            else:
                executor.pop("network_env", None)
            executor["proxy"] = setting
            write_json(path, executor)

    def _sync_cli(self, runtime, selected, kind="codex"):
        path = runtime.root / "executor.json"
        with lock(runtime.root / "executor.lock"):
            executor = read_json(path, {})
            paths = executor.get("cli_paths")
            paths = dict(paths) if isinstance(paths, dict) else {}
            if selected:
                paths[kind] = selected
            else:
                paths.pop(kind, None)
            if paths:
                executor["cli_paths"] = paths
            else:
                executor.pop("cli_paths", None)
            write_json(path, executor)

    def _executor(self):
        """The model table shared by every receiver of this desktop."""
        saved = read_json(self.root / "executor-choice.json", {})
        choice = {}
        if isinstance(saved, dict):
            models = saved.get("models")
            if isinstance(models, list) and models:
                choice["models"] = models
        if "models" not in choice:
            from agent_harness import executors

            choice["models"] = executors.default_models()
        return choice

    def _sync_executor(self, runtime, choice, reset_path=False):
        path = runtime.root / "executor.json"
        with lock(runtime.root / "executor.lock"):
            executor = read_json(path, {})
            if "executor" in choice:
                # The headless receiver's `executor set` command still writes a
                # machine-wide choice; the desktop decides per turn from the model
                # table and leaves these fields alone.
                kind = choice.get("executor")
                if kind == "dsh":
                    executor["executor"] = "dsh"
                else:
                    executor.pop("executor", None)
                for key in ("model", "provider"):
                    value = choice.get(key)
                    if isinstance(value, str) and value.strip():
                        executor[key] = value.strip()
                    else:
                        executor.pop(key, None)
            models = choice.get("models")
            if isinstance(models, list) and models:
                executor["models"] = models
            if reset_path:
                executor.pop("cli_paths", None)
            write_json(path, executor)

    def _idle_seconds(self):
        saved = read_json(self.root / "codex-warm-idle.json", {})
        value = saved.get("seconds", 300) if isinstance(saved, dict) else 300
        return value if isinstance(value, int) and not isinstance(value, bool) and 30 <= value <= 3600 else 300

    def _sync_idle(self, runtime, seconds):
        path = runtime.root / "executor.json"
        with lock(runtime.root / "executor.lock"):
            executor = read_json(path, {})
            executor["warm_idle_seconds"] = seconds
            write_json(path, executor)

    def _ensure_receivers(self):
        """Refresh stale receiver builds once their locally owned work ends."""
        identity = getattr(self, "identity", None)
        watcher = getattr(self, "_receiver_refresh", None)
        if watcher and watcher.is_alive() and getattr(self, "_receiver_refresh_identity", None) is identity:
            return

        def refresh(paths):
            pending = []
            for path in paths:
                try:
                    if DesktopRuntime(path).start(refresh_only=True).get("refresh_pending") is True:
                        pending.append(path)
                except (OSError, ValueError, RuntimeError):
                    logging.getLogger(__name__).exception("Automatic receiver refresh failed")
            return pending

        paths = sorted(path for path in (self.root / "receivers").glob("device-*") if path.is_dir())
        pending = refresh(paths)
        if not pending or identity is None:
            return

        def wait_for_idle():
            remaining = pending
            while remaining and self.identity is identity:
                time.sleep(2)
                if self.identity is identity:
                    remaining = refresh(remaining)

        self._receiver_refresh_identity = identity
        self._receiver_refresh = threading.Thread(target=wait_for_idle, name="receiver-refresh", daemon=True)
        self._receiver_refresh.start()

    def _enroll(self, server=None):
        server = server or self.profile["server"]
        runtime = self._runtime(server)
        if not runtime.config_path.exists():
            pair = self._rpc("pair-local", {"node": self.profile["node"]}, server=server)
            if self.broker_proxy:
                runtime.pair(
                    server,
                    pair.get("code", pair.get("pair_code")),
                    broker_proxy=self.broker_proxy,
                )
            else:
                runtime.pair(server, pair.get("code", pair.get("pair_code")))
            config = read_json(runtime.config_path)
            config["owner_account_id"] = self.identity["account_id"]
            write_json(runtime.config_path, config)
            self._secure(runtime.config_path)
        if (self.root / "codex-proxy.json").exists():
            self._sync_proxy(runtime, self._proxy_settings())
        choice = self._executor()
        self._sync_executor(runtime, choice)
        for kind, cache in (("codex", "codex-cli.json"), ("dsh", "dsh-cli.json")):
            saved = read_json(self.root / cache)
            if saved is not None:
                self._sync_cli(runtime, saved.get("path", ""), kind)
        self._sync_idle(runtime, self._idle_seconds())
        runtime.start()

    def _device_sealing_key(self, node, server=None):
        """The target machine's public sealing key, as published on its last poll."""
        data = self._dashboard()
        for device in data.get("devices", []):
            if device.get("node") == node and (server is None or device.get("server") == server):
                return device.get("encrypt_public_key")
        return None

    def _owner(self, action, node, data, server=None, sealed=False):
        if action == "delete":
            challenge = self._post(
                server or self.profile["server"],
                {"action": "challenge", "public_key": self.identity["public_key"]},
            )
            if "employee_delete_v1" not in challenge.get("features", []):
                raise ValueError("协作服务版本过旧，请先更新托管电脑和员工所在设备的应用，再删除员工。")
        command_id = "command-" + secrets.token_hex(16)
        body = {
            "domain": "harness-owner-command-v1",
            "account_id": self.identity["account_id"],
            "target": node,
            "id": command_id,
            "action": action,
            "data": data,
        }
        if sealed:
            from agent_harness import sealing

            public_key = self._device_sealing_key(node, server)
            if public_key:
                # The Hub validates the routing fields (which employee, which
                # project) and stores the envelope, so those stay readable; the rest
                # travels sealed and never appears in the Hub's database.
                body["data"] = {key: value for key, value in data.items() if key in OWNER_ROUTING_FIELDS}
                body["sealed"] = sealing.seal(public_key, data, {"target": node, "id": command_id})
            # Without a published key the machine is still on an older build; the
            # payload goes in the clear exactly as it used to, so an upgrade in
            # progress never blocks an owner action.
        envelope = sign_envelope(self.identity, body)
        return self._rpc("owner-command", {"envelope": envelope}, server=server)

    def _employee(self, eid):
        data = self._dashboard()
        return next((e for e in data["employees"] if e["id"] == eid), None) or self._missing()

    def _start_direct_receive(self):
        """Receiving lasts for the session, not only while the transfers page renders."""
        try:
            from agent_harness import direct_receive

            direct_receive.start(self)
        except Exception:  # file transfer must never break the dashboard
            pass

    def _dashboard(self):
        if not getattr(self, "_launchers_refreshed", False):
            self._launchers_refreshed = True
            self.refresh_mcp_launchers()
        self._sync_service_links()
        self._start_direct_receive()
        self.project_servers = {}
        self.employee_servers = {}
        result = None
        unavailable = []
        denied = []
        hosting = {}
        listed = []
        seen_services = set()
        services = self._services()
        fetched = {}
        from concurrent.futures import ThreadPoolExecutor, as_completed

        # The dashboard is fetched immediately after login, sometimes before the
        # local service has finished starting. Retry only for services this
        # machine runs; a remote service that is down should be reported at once.
        try:
            own = {self.profile["server"], self._hosting_server()}
        except Exception:
            own = {self.profile["server"]}

        def fetch(server):
            attempts = (0, 1) if server in own else (0,)
            for attempt in attempts:
                try:
                    self._activate_service(server, 5)
                    return self._rpc("dashboard", server=server, timeout=5)
                except PermissionError:
                    raise
                except (OSError, RuntimeError, ValueError):
                    if attempt == len(attempts) - 1:
                        raise
                    time.sleep(0.6)

        with ThreadPoolExecutor(
            max_workers=min(8, max(1, len(services))),
            thread_name_prefix="service-dashboard",
        ) as pool:
            futures = {pool.submit(fetch, server): server for server in services}
            for future in as_completed(futures):
                server = futures[future]
                try:
                    fetched[server] = future.result()
                except PermissionError as exc:
                    denied.append((server, str(exc)))
                except (OSError, RuntimeError, ValueError):
                    unavailable.append(server)
        for server in services:
            if server not in fetched:
                continue
            try:
                extra = fetched[server]
            except Exception:
                unavailable.append(server)
                continue
            service_id = extra.get("service_id")
            if service_id and service_id in seen_services:
                continue
            if service_id:
                seen_services.add(service_id)
            listed.append(server)
            hosting[server] = bool(extra.get("hosted_by_me"))
            if result is None:
                result = extra
            else:
                result["projects"].extend(extra.get("projects", []))
                result["employees"].extend(extra.get("employees", []))
                result["devices"].extend(extra.get("devices", []))
                result.setdefault("transfers", []).extend(extra.get("transfers", []))
            for project in extra.get("projects", []):
                project["server"] = server
                self.project_servers[project["id"]] = server
            for employee in extra.get("employees", []):
                employee["server"] = server
                self.employee_servers[employee["id"]] = server
            for device in extra.get("devices", []):
                device["server"] = server
        if result is None and denied:
            raise PermissionError("账户在协作服务上被拒绝：" + denied[0][1])
        if result is None:
            result = {
                "user": {
                    "id": self.identity["account_id"],
                    "username": self.profile["username"],
                },
                "projects": [],
                "employees": [],
                "devices": [],
            }
        result["unavailable_services"] = unavailable + [server for server, _ in denied]
        result["primary_server"] = self.profile["server"]
        result["local_node"] = self.profile.get("node")
        result["services"] = [
            {
                "server": server,
                "primary": server == self.profile["server"],
                "attached": server in self._attached_services(),
                "hosted_by_me": hosting.get(server, False),
                "workspace_capable": "project_workspace_v1" in fetched.get(server, {}).get("capabilities", []),
            }
            for server in listed
        ]
        return result

    def _missing(self):
        raise ValueError("员工不存在")

    def auto_login(self):
        """Unlock the remembered account at startup, when the user asked for it.

        The password comes from the OS-protected file written by the login action;
        only that one profile is unlocked, so another account always needs typing.
        """
        from agent_harness import autologin

        if not (self.root / autologin.FILE).is_file():
            return False
        remembered = autologin.load(self.root)
        if not remembered:
            self.autologin_failed = True
            return False
        profile_id, password = remembered
        if not any(profile["id"] == profile_id for profile in self._profiles()):
            autologin.clear(self.root)
            self.autologin_failed = True
            return False
        result = self.invoke("login", {"profile": profile_id, "password": password, "remember": True})
        if result.get("ok") and result.get("result", {}).get("unlocked"):
            return True
        if self.identity is not None:
            self.invoke("logout")
        self.autologin_failed = True
        return False

    def invoke(self, action, data=None):
        try:
            with self.guard:
                result = self.control_api.invoke(action, data)
                self._sync_event_pump()
                return {"ok": True, "result": result}
        except Exception as exc:
            logging.getLogger("agent_harness").exception("Application action failed: %s", action)
            return {"ok": False, "error": str(exc)}

    def _invoke(self, action, data):
        for group in self.control_api.action_groups:
            if action in group.actions:
                return group.invoke(action, data)
        raise ValueError("未知应用操作")

    def close(self):
        # All service operations happen before the user-approved window close.
        # The native closed event must never block on network/process cleanup.
        self.identity = None
        self.event_pump.stop()
        self.pending = None
        self.pending_restore = None
