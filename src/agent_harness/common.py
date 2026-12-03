"""Shared, dependency-free persistence and validation helpers."""

import contextlib
import json
import os
import re
import tempfile
import time
from pathlib import Path

PROXY_ENV_KEYS = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "WS_PROXY", "WSS_PROXY"})
LEGACY_REASONING_LEVELS = frozenset({"low", "medium", "high", "xhigh", "max", "ultra"})
REASONING_LEVELS = LEGACY_REASONING_LEVELS | {"default", "off", "none", "minimal"}


def identifier(value):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", value or ""):
        raise ValueError("Invalid identifier; use 1-64 letters, digits, underscores or hyphens")
    return value


def referenced_message_ids(contract):
    ids = contract.get("reference_message_ids")
    references = {value for value in ids if type(value) is int} if isinstance(ids, list) else set()
    if type(source := contract.get("source_message_id")) is int:
        references.add(source)
    return references


def read_json(path, default=None, *, tolerant=False):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return default
    except ValueError:
        # A file that exists but is not JSON (a crash mid-write, or the
        # filesystem handing back zeros) must not turn every later request into
        # a 400. Callers of cache-like files opt in; configuration that decides
        # behaviour keeps failing loudly.
        if tolerant:
            return default
        raise


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep the temporary basename short.  Windows may expose LocalAppData
    # through a much longer packaged-app redirection path; appending a UUID to
    # an already long receipt filename can cross MAX_PATH even when the final
    # JSON path itself is valid.  mkstemp also reserves the name atomically.
    fd, temporary = tempfile.mkstemp(prefix=".ah-", suffix=".tmp", dir=path.parent)
    tmp = Path(temporary)
    try:
        stream = os.fdopen(fd, "w", encoding="utf-8")
        fd = None
        with stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
        for attempt in range(20):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.05)
    finally:
        if fd is not None:
            os.close(fd)
        tmp.unlink(missing_ok=True)


def rotate_log(path, max_bytes=10 * 1024 * 1024, backups=5):
    """Rotate a private append-only log before a new writer opens it."""

    path = Path(path)
    if not isinstance(max_bytes, int) or max_bytes < 1024 or not isinstance(backups, int) or not 1 <= backups <= 20:
        raise ValueError("Invalid log rotation policy")
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size < max_bytes:
            return False
        for index in range(backups, 0, -1):
            source = path if index == 1 else path.with_name(path.name + f".{index - 1}")
            target = path.with_name(path.name + f".{index}")
            if source.is_symlink():
                return False
            if source.exists():
                os.replace(source, target)
        return True
    except OSError:
        # A still-running process may have the file open on Windows.  Logging
        # must continue even when that particular rotation is deferred.
        return False


def validate_local_proxy(value):
    """Validate the app-managed loopback proxy setting."""
    if not isinstance(value, dict) or set(value) != {"enabled", "port"}:
        raise ValueError("Invalid local proxy setting")
    enabled, port = value["enabled"], value["port"]
    if not isinstance(enabled, bool):
        raise ValueError("Proxy switch must be on or off")
    if port is not None and (isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535):
        raise ValueError("Proxy port must be between 1 and 65535")
    if enabled and port is None:
        raise ValueError("Enter a local proxy port")
    return {"enabled": enabled, "port": port}


def apply_local_proxy(env, setting):
    """Apply an explicit proxy setting to one executor child process environment."""
    setting = validate_local_proxy(setting)
    result = {key: value for key, value in env.items() if key.upper() not in PROXY_ENV_KEYS}
    if setting["enabled"]:
        address = f"http://127.0.0.1:{setting['port']}"
        result.update(HTTP_PROXY=address, HTTPS_PROXY=address, NO_PROXY="localhost,127.0.0.1,::1")
    return result


@contextlib.contextmanager
def lock(path):
    """OS-backed lock; a process crash releases it automatically."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        stream.seek(0, 2)
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        if os.name == "nt":
            import msvcrt

            # LK_NBLCK avoids the implicit ten-second timeout of LK_LOCK.
            deadline = time.monotonic() + 30
            while True:
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("State lock busy")
                    time.sleep(0.05)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def tail(path, limit=65536):
    try:
        with Path(path).open("rb") as stream:
            stream.seek(0, 2)
            length = stream.tell()
            stream.seek(max(0, length - limit))
            return stream.read().decode("utf-8", errors="replace")
    except FileNotFoundError:
        return ""


def events(text):
    result = []
    for line in text.splitlines():
        try:
            value = json.loads(line)
            if isinstance(value, dict) and isinstance(value.get("type"), str):
                result.append(value)
        except (ValueError, TypeError):
            pass
    return result


def outcome(exit_code, event_list, cancelled=False, timed_out=False):
    if cancelled:
        return "cancelled"
    if timed_out:
        return "timed_out"
    types = {e["type"] for e in event_list}
    # Codex may emit a recoverable transport error, switch from WebSocket to
    # HTTPS, and still complete the turn. Final completion and process exit are
    # authoritative; worker.run separately requires a final report.
    if exit_code == 0 and "turn.completed" in types and "turn.failed" not in types:
        return "needs_review"
    return "failed"


def validate_project(data):
    identifier(data["name"])
    if not isinstance(data.get("model"), str) or not re.fullmatch(r"[a-zA-Z0-9_.-]+", data["model"]):
        raise ValueError("An explicit model is required")
    if not isinstance(data.get("effort"), str) or data["effort"] not in REASONING_LEVELS:
        raise ValueError("Invalid reasoning effort")
    if "model_config_version" in data and data["model_config_version"] != 2:
        raise ValueError("Unsupported model configuration version")
    path = Path(data["remote_path"])
    if not path.is_absolute() or path == Path(path.anchor):
        raise ValueError("Remote project must be an absolute directory, not a drive root")
    if not path.is_dir():
        raise ValueError("Remote project directory does not exist")
    data["remote_path"] = str(path.resolve())
    timeout = data.get("timeout", 1800)
    if not isinstance(timeout, int) or not 30 <= timeout <= 86400:
        raise ValueError("Timeout must be between 30 and 86400 seconds")
    if not isinstance(data.get("strict_worktree", False), bool):
        raise ValueError("strict_worktree must be boolean")
    revision = data.get("workspace_revision", 0)
    if type(revision) is not int or not 0 <= revision <= 2**63 - 1:
        raise ValueError("Invalid workspace revision")
    return data
