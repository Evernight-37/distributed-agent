"""Local Codex app-server transport and a conservative public-reply decoder.

Only the JSON ``reply`` member may be previewed.  Other structured fields may
contain private messages or machine-owner actions and must never be streamed.
"""

import json
import os
import queue
import re
import signal
import subprocess
import threading
import time

from agent_harness.release_info import version as application_version


class PublicReplyDecoder:
    """Extract a growing first ``reply`` string from structured JSON deltas.

    If the model chooses another key order, no preview is emitted.  The final
    structured report is still handled normally after the turn completes.
    """

    _prefix = re.compile(r'^\s*\{\s*"reply"\s*:\s*"', re.DOTALL)

    def __init__(self):
        self.raw = ""

    def feed(self, delta):
        if len(self.raw) > 2_000_000:
            return ""
        self.raw += delta
        match = self._prefix.match(self.raw)
        if not match:
            return ""
        source = self.raw[match.end() :]
        index = 0
        safe_end = 0
        while index < len(source):
            ch = source[index]
            if ch == '"':
                break
            if ch == "\\":
                if index + 1 >= len(source):
                    break
                escaped = source[index + 1]
                if escaped == "u":
                    if index + 6 > len(source) or not re.fullmatch(r"[0-9a-fA-F]{4}", source[index + 2 : index + 6]):
                        break
                    index += 6
                elif escaped in '"\\/bfnrt':
                    index += 2
                else:
                    break
            else:
                if ord(ch) < 32:
                    break
                index += 1
            safe_end = index
        try:
            value = json.loads('"' + source[:safe_end] + '"')
            # Defer a split Unicode surrogate pair until its second half arrives.
            return value.encode("utf-16", "surrogatepass").decode("utf-16", "ignore")[:16000]
        except (ValueError, UnicodeError):
            return ""


class AppServerRequestError(RuntimeError):
    """A user-facing error safe to send from a registered request handler."""


def _windows_job(process):
    """Keep ownership of SDK descendants even if a launcher exits first."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    kernel.TerminateJobObject.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.CreateJobObjectW(None, None)
    if handle:
        if kernel.AssignProcessToJobObject(handle, int(process._handle)):
            return kernel, handle
        kernel.CloseHandle(handle)
    return None


class AppServer:
    """One private stdio app-server process owned by a local worker manager."""

    def __init__(
        self,
        command,
        cwd,
        env,
        stderr,
        *,
        initialize_timeout=20,
        request_handlers=None,
        deferred_requests=(),
        initialize_params=None,
        check_active=None,
    ):
        self.sdk = initialize_params is not None
        self.name = "DSH SDK" if self.sdk else "Codex app-server"
        self.check_active = check_active
        self.inbox = queue.Queue()
        self.pending = []
        self.next_id = 1
        self.request_handlers = request_handlers or {}
        self.deferred_requests = frozenset(deferred_requests)
        self.reader = None
        self.writer = None
        self.job = None
        if check_active is not None:
            check_active()
        self.process = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            start_new_session=self.sdk and os.name != "nt",
        )
        try:
            if self.sdk and os.name == "nt":
                self.job = _windows_job(self.process)
            self.reader = threading.Thread(target=self._read, daemon=True)
            self.reader.start()
            self.initialization = self.call(
                "initialize",
                initialize_params
                if self.sdk
                else {
                    "clientInfo": {
                        "name": "distributed_foolship",
                        "title": "Distributed Foolship",
                        "version": application_version(),
                    },
                    **(
                        {"capabilities": {"experimentalApi": True}}
                        if self.request_handlers or self.deferred_requests
                        else {}
                    ),
                },
                initialize_timeout,
            )
            if not self.sdk:
                self.send({"method": "initialized", "params": {}})
        except BaseException:
            if self.sdk:
                self.close(timeout=0.5, abort=True)
            else:
                self.close(timeout=1)
            raise

    def _read(self):
        try:
            for line in self.process.stdout:
                try:
                    frame = json.loads(line)
                except ValueError:
                    continue
                if isinstance(frame, dict):
                    self.inbox.put(frame)
        finally:
            if self.sdk:
                self.process.stdout.close()
            self.inbox.put(None)

    def send(self, message):
        if self.check_active is not None:
            self.check_active()
        if self.process.poll() is not None:
            raise RuntimeError(self.name + " exited")
        if self.sdk:
            message = {"jsonrpc": "2.0", **message}
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        if self.check_active is None:
            self._write(data)
            return

        # A stalled SDK can block a large prompt write before we can read a reply.
        result = queue.Queue(1)

        def write():
            try:
                self.check_active()
                self._write(data)
            except Exception as exc:
                result.put(exc)
            else:
                result.put(None)

        self.writer = threading.Thread(target=write, daemon=True)
        self.writer.start()
        while True:
            try:
                error = result.get(timeout=self.check_active())
            except queue.Empty:
                continue
            self.check_active()
            if error is not None:
                raise error
            return

    def _write(self, data):
        self.process.stdin.write(data)
        self.process.stdin.flush()

    def event(self, timeout):
        if self.pending:
            return self.pending.pop(0)
        deadline = time.monotonic() + timeout
        while True:
            try:
                item = self.inbox.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                raise TimeoutError(self.name + " did not respond") from None
            if item is None:
                if self.check_active is not None:
                    self.check_active()
                raise RuntimeError(self.name + " disconnected")
            if "id" not in item or "method" not in item or item["method"] in self.deferred_requests:
                return item
            # Reply immediately: the peer can wait for us before finishing our call.
            handler = self.request_handlers.get(item["method"])
            if handler is None:
                answer = {"error": {"code": -32601, "message": "Method not supported by this client"}}
            else:
                try:
                    answer = {"result": handler(item.get("params") or {})}
                except AppServerRequestError as error:
                    answer = {"error": {"code": -32603, "message": str(error)}}
            self.send({"id": item["id"], **answer})
            if time.monotonic() >= deadline:
                raise TimeoutError(self.name + " did not respond")

    def request(self, method, params):
        request_id = self.next_id
        self.next_id += 1
        self.send({"id": request_id, "method": method, "params": params})
        return request_id

    def call(self, method, params, timeout=30):
        request_id = self.request(method, params)
        deadline = time.monotonic() + timeout if timeout is not None else None
        deferred = []
        try:
            while True:
                interval = self.check_active() if self.check_active is not None else 1
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(self.name + " request timed out: " + method)
                    interval = min(interval, remaining)
                try:
                    item = self.event(interval)
                except TimeoutError:
                    continue
                if self.check_active is not None:
                    self.check_active()
                if item.get("id") == request_id and ("result" in item or "error" in item):
                    if "error" in item:
                        raise RuntimeError(
                            self.name + " rejected " + method + ": " + str(item["error"].get("message", "error"))
                        )
                    return item["result"]
                deferred.append(item)
        finally:
            self.pending = deferred + self.pending

    def close(self, *, timeout=5, abort=False):
        if self.sdk:
            self._close_sdk(timeout, abort)
            return
        if self.process.poll() is None:
            try:
                self.process.stdin.close()
            except OSError:
                pass
            try:
                self.process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                try:
                    self.process.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=timeout)

    def _close_sdk(self, timeout, abort):
        process = self.process
        if not abort and process.poll() is None:
            try:
                process.stdin.close()
            except OSError:
                pass
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                pass
        self._kill_sdk_tree()
        if process.poll() is None:
            process.kill()
        process.wait(timeout=timeout)
        if self.writer is not None and self.writer.ident is not None:
            self.writer.join(timeout=timeout)
        if self.writer is None or not self.writer.is_alive():
            try:
                process.stdin.close()
            except OSError:
                pass
        if self.reader is not None and self.reader.ident is not None:
            self.reader.join(timeout=timeout)
        else:
            process.stdout.close()

    def _kill_sdk_tree(self):
        process = self.process
        if self.job is not None:
            kernel, handle = self.job
            self.job = None
            try:
                if kernel.TerminateJobObject(handle, 1):
                    return
            finally:
                kernel.CloseHandle(handle)
        if os.name == "nt":
            if process.poll() is None:
                try:
                    subprocess.run(
                        ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=1,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    pass
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
