"""JSON-RPC 2.0 客户端与两种传输：stdio 子进程、streamable HTTP。

同步实现（read 线程 + threading.Event），工具执行时由 registry 丢进 asyncio.to_thread，
所以这里不出现 asyncio。行为照 pi 的 mcp 客户端：整数 id、进度通知刷新超时、按进程组关子进程。
"""

import json
import os
import queue
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request

PROTOCOL_VERSION = "2025-06-18"
# 兼容范围：server 声明更高版本时按客户端支持的最高版本继续
SUPPORTED_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
CLIENT_INFO = {"name": "simple-agent", "version": "2026.11"}
RETRY_STATUS = {408, 429, 500, 502, 503, 504}
STDERR_TAIL_LINES = 40


class McpError(Exception):
    """连接、协议或 server 返回的错误；调用方转成错误工具结果。"""


class McpTimeout(McpError):
    pass


class _Pending:
    __slots__ = ("event", "result", "error", "deadline", "interval")

    def __init__(self, deadline: float, interval: float):
        self.event = threading.Event()
        self.result = None
        self.error = None
        self.deadline = deadline
        self.interval = interval


class JsonRpcClient:
    def __init__(self, transport, timeout: float = 60.0, name: str = "server"):
        self.name = name
        self.timeout = timeout
        self.transport = transport
        self.protocol_version = ""
        self.server_info: dict = {}
        self.diagnostics: list[str] = []
        # server 发来的通知（tools/list_changed 等），由 registry 接
        self.on_notification = None
        self._lock = threading.Lock()
        self._pending: dict[int, _Pending] = {}
        self._next_id = 1
        self._closed = False
        transport.start(self._dispatch, self._on_exit)

    # ---- 请求 ----

    def request(self, method: str, params: dict | None = None, timeout: float | None = None):
        interval = float(timeout or self.timeout)
        pending = _Pending(time.time() + interval, interval)
        with self._lock:
            request_id = self._next_id
            self._next_id += 1
            self._pending[request_id] = pending
        try:
            self.transport.send(
                {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}
            )
            while True:
                remaining = pending.deadline - time.time()
                if remaining <= 0:
                    raise McpTimeout(f"{self.name} 的 {method} 在 {interval:g} 秒内没有响应")
                if pending.event.wait(min(remaining, 0.2)):
                    break
        finally:
            with self._lock:
                self._pending.pop(request_id, None)
        if pending.error is not None:
            raise pending.error
        return pending.result

    def notify(self, method: str, params: dict | None = None) -> None:
        self.transport.send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def initialize(self) -> dict:
        result = self.request(
            "initialize",
            {"protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": CLIENT_INFO},
        )
        self.protocol_version = str(result.get("protocolVersion") or PROTOCOL_VERSION)
        self.server_info = result.get("serverInfo") or {}
        self.instructions = str(result.get("instructions") or "")
        if self.protocol_version not in SUPPORTED_VERSIONS:
            self.diagnostics.append(
                f"{self.name}：server 协议版本 {self.protocol_version} 不在支持列表，按 {PROTOCOL_VERSION} 继续"
            )
        self.transport.protocol_version = self.protocol_version
        self.notify("notifications/initialized")
        return result

    def list_tools(self) -> list[dict]:
        tools: list[dict] = []
        cursor = None
        for _ in range(100):
            result = self.request("tools/list", {"cursor": cursor} if cursor else {})
            tools.extend(result.get("tools") or [])
            cursor = result.get("nextCursor")
            if not cursor:
                return tools
        raise McpError(f"{self.name} 的 tools/list 分页超过 100 页，停止")

    def call_tool(self, tool: str, arguments: dict) -> dict:
        return self.request("tools/call", {"name": tool, "arguments": arguments or {}})

    def close(self) -> None:
        self._closed = True
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for item in pending:
            item.error = McpError(f"{self.name} 连接已关闭")
            item.event.set()
        self.transport.close()

    # ---- 收消息 ----

    def _dispatch(self, message: dict) -> None:
        if not isinstance(message, dict):
            return
        if self._dispatch_response(message):
            return
        self._dispatch_notification(message)

    def _dispatch_response(self, message: dict) -> bool:
        if "method" in message and "id" in message:
            self._answer_server_request(message)
            return True
        if "id" in message and ("result" in message or "error" in message):
            self._resolve(message)
            return True
        return False

    def _dispatch_notification(self, message: dict) -> None:
        method = message.get("method")
        if not method:
            return
        if method == "notifications/progress":
            self._touch_deadline((message.get("params") or {}).get("progressToken"))
        if self.on_notification:
            self.on_notification(method, message.get("params") or {})

    def _resolve(self, message: dict) -> None:
        raw_id = message.get("id")
        try:
            request_id = int(raw_id)
        except (TypeError, ValueError):
            return  # server 回的 id 不认识，丢弃
        with self._lock:
            pending = self._pending.get(request_id)
        if pending is None:
            return
        if "error" in message and message["error"] is not None:
            error = message["error"]
            text = error.get("message") if isinstance(error, dict) else str(error)
            code = error.get("code") if isinstance(error, dict) else "?"
            pending.error = McpError(f"{self.name} 返回错误 {code}：{text}")
        else:
            pending.result = message.get("result")
        pending.event.set()

    def _touch_deadline(self, token) -> None:
        if token is None:
            return
        with self._lock:
            items = list(self._pending.values())
        for pending in items:
            pending.deadline = max(pending.deadline, time.time() + pending.interval)

    def _answer_server_request(self, message: dict) -> None:
        method = message.get("method")
        if method == "ping":
            reply = {"jsonrpc": "2.0", "id": message["id"], "result": {}}
        else:
            reply = {
                "jsonrpc": "2.0",
                "id": message["id"],
                "error": {"code": -32601, "message": f"客户端不支持 {method}"},
            }
        try:
            self.transport.send(reply)
        except McpError:
            pass

    def _on_exit(self, reason: str) -> None:
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for item in pending:
            item.error = McpError(f"{self.name} {reason}")
            item.event.set()


class StdioTransport:
    """stdio 传输：子进程按行收发 JSON-RPC；关的时候先关 stdin，再按进程组 SIGTERM → SIGKILL。"""

    def __init__(self, command: str, args: tuple[str, ...] = (), env: dict | None = None, cwd: str = ""):
        self.command = command
        self.args = list(args)
        self.env = env or {}
        self.cwd = cwd or None
        self.protocol_version = ""
        self._stderr: queue.Queue = queue.Queue()
        self._write_lock = threading.Lock()
        self._closed = False
        self._on_message = None
        self._on_exit = None
        self.proc: subprocess.Popen | None = None

    def start(self, on_message, on_exit) -> None:
        self._on_message = on_message
        self._on_exit = on_exit
        env = {**os.environ, **self.env}
        try:
            self.proc = subprocess.Popen(
                [self.command, *self.args],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                cwd=self.cwd,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                start_new_session=True,
            )
        except OSError as exc:
            raise McpError(f"启动失败（{self.command}）：{exc}") from exc
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stdout(self) -> None:
        assert self.proc and self.proc.stdout
        for line in self.proc.stdout:
            text = line.strip()
            if not text:
                continue
            try:
                message = json.loads(text)
            except json.JSONDecodeError:
                self._stderr.put(f"stdout 不是 JSON：{text[:200]}")
                continue
            self._on_message(message)
        self._announce_exit()

    def _read_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        for line in self.proc.stderr:
            self._stderr.put(line.rstrip("\n"))
            while self._stderr.qsize() > STDERR_TAIL_LINES * 2:
                self._stderr.get()

    def _announce_exit(self) -> None:
        if self._closed:
            return
        code = self.proc.poll() if self.proc else None
        tail = self.stderr_tail()
        detail = tail[-1] if tail else "没有 stderr"
        self._on_exit(f"子进程已退出（退出码 {code}）：{detail}")

    def stderr_tail(self, limit: int = STDERR_TAIL_LINES) -> list[str]:
        lines = list(self._stderr.queue)
        return [line for line in lines if line][-limit:]

    def send(self, message: dict) -> None:
        if self._closed or self.proc is None or self.proc.stdin is None:
            raise McpError("stdio 连接已关闭")
        line = json.dumps(message, ensure_ascii=False)
        with self._write_lock:
            try:
                self.proc.stdin.write(line + "\n")
                self.proc.stdin.flush()
            except (BrokenPipeError, ValueError) as exc:
                raise McpError(f"stdio 写入失败：{type(exc).__name__}") from exc

    def close(self) -> None:
        self._closed = True
        proc = self.proc
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        if proc.poll() is None:
            proc.wait(timeout=0.5)
        if proc.poll() is None:
            self._signal(signal.SIGTERM)
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._signal(signal.SIGKILL)
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass

    def _signal(self, sig: int) -> None:
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        try:
            os.killpg(os.getpgid(proc.pid), sig)  # npx / uvx 包出来的子进程一并带走
        except (ProcessLookupError, PermissionError):
            proc.terminate() if sig == signal.SIGTERM else proc.kill()


class HttpTransport:
    """streamable HTTP：POST 送 JSON-RPC，响应可能是 application/json 或 text/event-stream。"""

    def __init__(self, url: str, headers: dict | None = None, timeout: float = 60.0):
        self.url = url
        self.headers = dict(headers or {})
        self.timeout = timeout
        self.protocol_version = ""
        self.session_id = ""
        self._closed = False
        self._on_message = None
        self._on_exit = None

    def start(self, on_message, on_exit) -> None:
        self._on_message = on_message
        self._on_exit = on_exit

    def send(self, message: dict) -> None:
        if self._closed:
            raise McpError("HTTP 连接已关闭")
        payload = json.dumps(message, ensure_ascii=False).encode()
        last_error = ""
        for attempt in range(3):
            try:
                self._post(payload)
                return
            except _Retryable as exc:
                last_error = str(exc)
                if attempt == 2:
                    break
                time.sleep(0.2 * (attempt + 1))
        raise McpError(f"HTTP 请求失败（重试两次后）：{last_error}")

    def _post(self, payload: bytes) -> None:
        request = urllib.request.Request(self.url, data=payload, headers=self._headers(), method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                self._read_response(response)
        except urllib.error.HTTPError as exc:
            self._raise_http(exc)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise _Retryable(f"{type(exc).__name__}: {exc}") from exc

    def _headers(self) -> dict:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **self.headers,
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        return headers

    def _read_response(self, response) -> None:
        session_id = response.headers.get("Mcp-Session-Id")
        if session_id:
            self.session_id = session_id
        if "text/event-stream" in (response.headers.get("Content-Type") or "").lower():
            self._read_sse(response)
            return
        body = response.read()
        if body.strip():
            self._emit(body)

    def _raise_http(self, exc: urllib.error.HTTPError) -> None:
        detail = exc.read()[:300].decode("utf-8", "replace")
        if exc.code in RETRY_STATUS:
            raise _Retryable(f"HTTP {exc.code}：{detail}") from exc
        raise McpError(f"HTTP {exc.code}：{detail}") from exc

    def _read_sse(self, response) -> None:
        data: list[str] = []
        for raw in response:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if not line:
                if data:
                    self._emit("\n".join(data))
                    data = []
                continue
            if line.startswith(":"):
                continue
            field, _, value = line.partition(":")
            if field == "data":
                data.append(value.lstrip(" "))
        if data:
            self._emit("\n".join(data))

    def _emit(self, text: str) -> None:
        try:
            message = json.loads(text)
        except json.JSONDecodeError:
            raise McpError(f"HTTP 响应不是 JSON：{text[:200]}")
        self._on_message(message)

    def close(self) -> None:
        self._closed = True


class _Retryable(Exception):
    pass


def make_client(config, timeout: float | None = None) -> JsonRpcClient:
    """按配置建客户端；传输的 start 已经在 JsonRpcClient 构造里调用。"""
    limit = float(timeout or config.timeout)
    if config.kind == "stdio":
        transport = StdioTransport(config.command, config.args, config.env, config.cwd)
    else:
        transport = HttpTransport(config.url, config.headers, limit)
    return JsonRpcClient(transport, timeout=limit, name=config.name)
