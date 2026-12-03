"""Reuse a local Codex login without storing it in the receiver's Codex home."""

import base64
import hashlib
import json
import os
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

from agent_harness.appserver_client import AppServerRequestError


def personal_home():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()


def receiver_home(root):
    return Path(root).resolve() / "executor-state" / "codex"


def isolated_environment(root, env):
    home = receiver_home(root)
    if home.resolve() != home or home.is_relative_to(personal_home()):
        raise RuntimeError("Foolship 的 Codex 数据目录不能指向其他位置")
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    # App Server receives the login over its stdio protocol. Avoid inheriting
    # personal trace logging into the receiver's persistent diagnostic logs.
    child = dict(env, CODEX_HOME=str(home), CODEX_SQLITE_HOME=str(home), RUST_LOG="error")
    for name in ("CODEX_ACCESS_TOKEN", "OPENAI_API_KEY"):
        child.pop(name, None)
    return child


def windows_sandbox_configuration():
    """Carry only the native Windows backend selection across the home boundary."""
    if os.name != "nt":
        return None, False
    try:
        with (personal_home() / "config.toml").open("rb") as config_file:
            config = tomllib.load(config_file)
    except FileNotFoundError:
        config = {}
    except (OSError, ValueError):
        raise RuntimeError("无法读取 Codex 的 Windows 沙箱配置，请在 Codex 中检查设置") from None
    windows = config.get("windows", {})
    mode = windows.get("sandbox", "elevated") if isinstance(windows, dict) else None
    if not isinstance(mode, str) or mode not in {"elevated", "unelevated", "mxc"}:
        raise RuntimeError("Codex 的 Windows 沙箱设置无效，请在 Codex 中检查设置")
    features = config.get("features", {})
    # Match Codex Desktop's default while honoring an explicit local opt-out.
    prefer_mxc = not isinstance(features, dict) or features.get("prefer_mxc") is not False
    return mode, prefer_mxc


@dataclass(frozen=True, repr=False)
class LocalCodexLogin:
    account_id: str
    access_token: str

    @property
    def account_marker(self):
        return hashlib.sha256(self.account_id.encode("utf-8")).hexdigest()

    def payload(self):
        return {"accessToken": self.access_token, "chatgptAccountId": self.account_id}


def _expired(token):
    # This is an early check of a locally stored token. App Server authenticates
    # it with the provider. Opaque tokens and tokens without exp use that check.
    pieces = token.split(".")
    if len(pieces) != 3:
        return False
    try:
        payload = json.loads(base64.urlsafe_b64decode(pieces[1] + "==="))
    except (ValueError, UnicodeError):
        return False
    expiration = payload.get("exp") if isinstance(payload, dict) else None
    return type(expiration) in (float, int) and expiration <= time.time()


def read_local_login():
    try:
        with (personal_home() / "auth.json").open(encoding="utf-8") as stream:
            record = json.load(stream)
    except (OSError, ValueError):
        raise RuntimeError("未找到可复用的 Codex 本机登录，请在 Codex 中登录 ChatGPT 后重试") from None
    tokens = record.get("tokens") if isinstance(record, dict) else None
    access_token = tokens.get("access_token") if isinstance(tokens, dict) else None
    account_id = tokens.get("account_id") if isinstance(tokens, dict) else None
    if (
        not isinstance(access_token, str)
        or not access_token.strip()
        or not isinstance(account_id, str)
        or not account_id.strip()
    ):
        raise RuntimeError("未找到可复用的 Codex ChatGPT 凭据，请检查 Codex 的本机登录")
    if _expired(access_token):
        raise RuntimeError("Codex 本机登录凭据已过期，请在 Codex 中恢复登录后重试")
    return LocalCodexLogin(account_id, access_token)


class CodexLoginBridge:
    """Keep one app-server bound to the same account, including on refresh."""

    def __init__(self):
        self.current = None
        self.refresh_error = None

    def authorize(self, server, login):
        self.refresh_error = None
        if self.current != login:
            try:
                answer = server.call("account/login/start", {"type": "chatgptAuthTokens", **login.payload()}, 20)
            except (RuntimeError, TimeoutError):
                raise RuntimeError("Codex 无法复用本机登录，请检查 Codex 版本和本机登录状态") from None
            if not isinstance(answer, dict) or answer.get("type") != "chatgptAuthTokens":
                raise RuntimeError("当前 Codex 不支持复用本机登录")
            self.current = login

    def refresh(self, params):
        try:
            login = read_local_login()
            expected_account = params.get("previousAccountId") if isinstance(params, dict) else None
            if (
                not self.current
                or login.account_id != self.current.account_id
                or expected_account not in (None, login.account_id)
            ):
                raise RuntimeError("Codex 本机账户已切换，请重新发起任务")
            if login == self.current:
                raise RuntimeError("Codex 本机登录尚未更新凭据，请在 Codex 中恢复登录后重试")
        except RuntimeError as error:
            self.refresh_error = str(error)
            raise AppServerRequestError(self.refresh_error) from None
        self.current = login
        return login.payload()
