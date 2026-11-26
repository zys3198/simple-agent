"""MCP 客户端、配置、曝光层与轨迹事件的用例。

只用标准库，自带 stdio 与 HTTP fixture。跑法：
    python3 tests/test_mcp_client.py
每项打印 PASS，失败打印 FAIL 并以退出码 1 结束。反向验证时设 MCP_TEST_SLOW_DELAY=0.1
让「请求超时」那条用例的 fixture 立刻返回，断言随即失败。
"""

import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent.loop import AgentContext, AgentLoopConfig, agent_loop  # noqa: E402
from agent.mcp import McpRegistry, build_tool_name, load_config, render_content, truncate_middle  # noqa: E402
from agent.mcp.client import McpTimeout, make_client  # noqa: E402
from agent.mcp.config import ServerConfig  # noqa: E402
from agent.messages import AssistantMessage, TextContent, ToolCall, UserMessage  # noqa: E402
from agent.tools import AgentTool, ToolResult  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixture_server.py"
SLOW = float(os.environ.get("MCP_TEST_SLOW_DELAY", "2"))
CASES = []


def case(fn):
    CASES.append(fn)
    return fn


def check(condition, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def fixture_args(*extra: str) -> list[str]:
    return [str(FIXTURE), *extra]


def stdio_entry(server: str = "fx", **overrides) -> dict:
    entry = {
        "command": sys.executable,
        "args": fixture_args("--slow", str(SLOW)),
        "timeout": 10,
        "exposure": "deferred",
    }
    entry.update(overrides)
    return {server: entry}


def registry_with(tmp: Path, servers: dict) -> McpRegistry:
    path = tmp / "mcp.json"
    path.write_text(json.dumps({"mcpServers": servers}, ensure_ascii=False), encoding="utf-8")
    config = load_config(path)
    check(not config.diagnostics or "跳过" not in " ".join(config.diagnostics), f"配置诊断：{config.diagnostics}")
    registry = McpRegistry(config, tmp)
    registry.start()
    registry.wait_ready(10)
    return registry


def wait_for(predicate, timeout: float = 3.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def codemode_deferred_alias() -> str:
    """读一份 exposure 写 codemode-deferred 的配置，返回映射后的曝光。"""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "mcp.json"
        path.write_text(
            json.dumps({"mcpServers": {"alias": {"command": "true", "exposure": "codemode-deferred"}}}),
            encoding="utf-8",
        )
        loaded = load_config(path)
        return loaded.servers[0].exposure if loaded.servers else ""


def tool_named(registry: McpRegistry, raw: str, server: str = "fx") -> AgentTool:
    full = f"mcp__{server}__{raw}"
    tool = next((t for t in registry.all_tools() if t.name == full), None)
    check(tool is not None, f"没有 {full}；实际：{[t.name for t in registry.all_tools()]}")
    return tool


def call(tool: AgentTool, args: dict) -> ToolResult:
    return asyncio.run(tool.execute_safely(args))


# ---------------- 协议与传输 ----------------


@case
def case_handshake():
    config = ServerConfig(name="fx", kind="stdio", command=sys.executable, args=fixture_args(), timeout=10)
    client = make_client(config)
    try:
        result = client.initialize()
        check(result.get("serverInfo", {}).get("name") == "fixture", f"serverInfo={result.get('serverInfo')}")
        check(client.protocol_version == "2025-06-18", f"协商版本={client.protocol_version}")
    finally:
        client.close()


@case
def case_tools_list_pagination():
    config = ServerConfig(
        name="fx", kind="stdio", command=sys.executable, args=fixture_args("--page-size", "2"), timeout=10
    )
    client = make_client(config)
    try:
        client.initialize()
        tools = client.list_tools()
        names = [t["name"] for t in tools]
        check(len(names) == 7, f"分页后应有 7 个工具，实际 {len(names)}：{names}")
        check(len(set(names)) == 7, f"分页出现重复：{names}")
        check("progress" in names, f"最后一页没取到：{names}")
    finally:
        client.close()


@case
def case_call_tool_text():
    config = ServerConfig(name="fx", kind="stdio", command=sys.executable, args=fixture_args(), timeout=10)
    client = make_client(config)
    try:
        client.initialize()
        raw = client.call_tool("echo", {"text": "靶点关联"})
        check(raw.get("isError") is not True, f"不应是错误结果：{raw}")
        check(render_content(raw) == "靶点关联", f"content={raw.get('content')}")
    finally:
        client.close()


@case
def case_is_error_result():
    config = ServerConfig(name="fx", kind="stdio", command=sys.executable, args=fixture_args(), timeout=10)
    client = make_client(config)
    try:
        client.initialize()
        raw = client.call_tool("boom", {})
        check(raw.get("isError") is True, f"isError={raw.get('isError')}")
        check("样本库不可用" in render_content(raw), f"内容丢失：{raw}")
    finally:
        client.close()


@case
def case_request_timeout_keeps_connection():
    config = ServerConfig(name="fx", kind="stdio", command=sys.executable, args=fixture_args(), timeout=1)
    client = make_client(config)
    try:
        client.initialize()
        started = time.time()
        try:
            client.call_tool("slow", {"seconds": SLOW})
            raise AssertionError("slow 调用应超时")
        except McpTimeout as exc:
            check("tools/call" in str(exc), f"超时信息缺少方法名：{exc}")
        check(time.time() - started < 2.0, "超时没有在 1 秒量级返回")
        check(render_content(client.call_tool("echo", {"text": "after"})) == "after", "超时后连接不可用")
    finally:
        client.close()


@case
def case_reconnect_after_exit():
    with tempfile.TemporaryDirectory() as folder:
        registry = registry_with(Path(folder), stdio_entry())
        try:
            died = call(tool_named(registry, "die"), {})
            check(died.is_error, f"主动退出应返回错误：{died.content}")
            again = call(tool_named(registry, "echo"), {"text": "重连后"})
            check(not again.is_error, f"重连失败：{again.content}")
            check(registry.servers["fx"].status == "connected", f"状态={registry.servers['fx'].status}")
        finally:
            registry.close()


@case
def case_reconnect_failure_names_server():
    with tempfile.TemporaryDirectory() as folder:
        flag = str(Path(folder) / "dead.flag")
        entry = stdio_entry(args=fixture_args("--slow", str(SLOW), "--die-flag", flag))
        registry = registry_with(Path(folder), entry)
        try:
            died = call(tool_named(registry, "die"), {})
            check(died.is_error, "主动退出应返回错误")
            again = call(tool_named(registry, "echo"), {"text": "x"})
            check(again.is_error, f"重连失败应返回错误：{again.content}")
            check("fx" in again.content, f"错误文本缺少服务名：{again.content}")
        finally:
            registry.close()


@case
def case_list_changed_add_and_remove():
    with tempfile.TemporaryDirectory() as folder:
        registry = registry_with(Path(folder), stdio_entry())
        try:
            check(call(tool_named(registry, "mutate"), {}).content == "mutated", "mutate 没有返回")
            check(
                wait_for(lambda: any(t.name == "mcp__fx__extra" for t in registry.all_tools())),
                "tools/list_changed 之后没有注册新工具",
            )
            boom = tool_named(registry, "boom")
            removed = call(boom, {})
            check(removed.is_error and "已不可用" in removed.content, f"撤下的工具应不可用：{removed.content}")
            check(call(tool_named(registry, "extra"), {}).content == "extra ok", "新工具调用失败")
        finally:
            registry.close()


@case
def case_big_text_truncation_and_full_dump():
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        registry = registry_with(tmp, stdio_entry())
        try:
            result = call(tool_named(registry, "big"), {"lines": 400})
            check("中段截掉" in result.content, "模型可见结果没有截断标记")
            dumps = sorted((tmp / ".tmp" / "responses").glob("mcp-fx-big-*.json"))
            check(len(dumps) == 1, f"原始结果落盘文件数={len(dumps)}")
            original = render_content(json.loads(dumps[0].read_text(encoding="utf-8")))
            full = sorted((tmp / ".tmp" / "mcp").glob("fx-big-*.txt"))
            check(len(full) == 1, f"全文文件数={len(full)}")
            check(len(full[0].read_text(encoding="utf-8")) == len(original), "全文长度与原始文本不一致")
            check(len(original.encode()) > 20 * 1024, "fixture 文本没有超过 20KB，测不到截断")
            check(str(full[0].relative_to(tmp)) in result.content, "结果里没给全文相对路径")
            check("PMID" in result.content and "PMID" in original, "原始文本里应有 PMID 供台账登记")
        finally:
            registry.close()


@case
def case_each_call_writes_response_dump():
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        registry = registry_with(tmp, stdio_entry())
        try:
            for text in ("一", "二"):
                check(call(tool_named(registry, "echo"), {"text": text}).content == text, "回显内容不对")
            dumps = sorted((tmp / ".tmp" / "responses").glob("mcp-fx-echo-*.json"))
            check(len(dumps) == 2, f"两次调用应落两份原始结果，实际 {len(dumps)}")
            body = json.loads(dumps[0].read_text(encoding="utf-8"))
            check(body["content"][0]["type"] == "text", f"落盘内容不对：{body}")
        finally:
            registry.close()


# ---------------- 配置 ----------------


@case
def case_config_valid_and_exposure_mapping():
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "mcp.json"
        os.environ["MCP_TEST_TOKEN"] = "secret"
        path.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "bio-mcp": {
                            "command": "uvx",
                            "args": ["--from", "biomcp-cli", "biomcp", "serve"],
                            "env": {"TOKEN": "${MCP_TEST_TOKEN}"},
                            "exposure": "codemode",
                            "toolExposure": {"search": "direct"},
                            "timeout": 30,
                        },
                        "open_targets": {
                            "url": "https://mcp.platform.opentargets.org/mcp",
                            "headers": {"Authorization": "!printf 'Bearer abc'"},
                        },
                    }
                }
            ),
            encoding="utf-8",
        )
        config = load_config(path)
        check(len(config.servers) == 2, f"合法条目数={len(config.servers)} 诊断={config.diagnostics}")
        bio, http = config.servers
        check(bio.kind == "stdio" and bio.command == "uvx", f"stdio 解析错误：{bio}")
        check(bio.exposure == "deferred", f"codemode 应映射成 deferred，实际 {bio.exposure}")
        check(codemode_deferred_alias() == "deferred", "codemode-deferred 也该映射成 deferred")
        check(bio.tool_exposure.get("search") == "direct", f"toolExposure={bio.tool_exposure}")
        check(bio.env.get("TOKEN") == "secret", f"环境变量展开失败：{bio.env}")
        check(http.kind == "http" and http.headers.get("Authorization") == "Bearer abc", f"HTTP 条目={http}")


@case
def case_config_bad_entries_skipped():
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "mcp.json"
        path.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "good": {"command": "true"},
                        "no_transport": {"enabled": True},
                        "bad name": {"command": "true"},
                        "bad_var": {"command": "true", "env": {"K": "${MCP_TEST_UNSET_VAR}"}},
                        "old_sse": {"url": "https://example.test/sse", "type": "sse"},
                    }
                }
            ),
            encoding="utf-8",
        )
        config = load_config(path)
        names = [s.name for s in config.servers]
        check(names == ["good"], f"应只保留 good，实际 {names}")
        text = " ".join(config.diagnostics)
        check("command 与 url" in text, f"缺传输的诊断缺失：{config.diagnostics}")
        check("服务名不合法" in text, f"非法服务名诊断缺失：{config.diagnostics}")
        check("MCP_TEST_UNSET_VAR" in text, f"坏变量诊断缺失：{config.diagnostics}")
        check("sse" in text, f"sse 诊断缺失：{config.diagnostics}")


# ---------------- 命名与内容转换 ----------------


@case
def case_tool_naming():
    check(build_tool_name("a-b", "t.x", set()) == "mcp__a_b__t_x", "非法字符没有换成 _")
    long_name = build_tool_name("server", "t" * 80, set())
    check(len(long_name) <= 64, f"名字超过 64 字符：{len(long_name)}")
    check(len(long_name.rsplit("_", 1)[-1]) == 8, f"没有 8 位哈希后缀：{long_name}")
    taken = {build_tool_name("a", "b", set())}
    other = build_tool_name("a", "b", taken)
    check(other != "mcp__a__b" and len(other) <= 64, f"撞车没有改名：{other}")


@case
def case_content_conversion():
    raw = {
        "content": [
            {"type": "text", "text": "正文"},
            {"type": "image", "mimeType": "image/png", "data": "AAAA"},
            {"type": "audio", "mimeType": "audio/wav", "data": "AAAA"},
            {"type": "resource_link", "name": "paper", "uri": "https://example.test/p/1"},
            {"type": "resource", "resource": {"mimeType": "text/plain", "text": "内嵌文本"}},
            {"type": "resource", "resource": {"mimeType": "application/pdf", "blob": "AAAA"}},
        ]
    }
    text = render_content(raw)
    check("[image image/png" in text, f"图片占位缺失：{text}")
    check("[audio audio/wav omitted]" in text, f"音频占位缺失：{text}")
    check("paper: https://example.test/p/1" in text, f"resource_link 转换错误：{text}")
    check("内嵌文本" in text, f"内嵌文本没有展开：{text}")
    check("二进制" in text, f"二进制没有占位：{text}")
    structured = render_content({"content": [], "structuredContent": {"hits": 2}})
    check(json.loads(structured) == {"hits": 2}, f"只有 structuredContent 时应序列化：{structured}")
    visible, marker = truncate_middle("头" * 12000 + "尾" * 12000)
    check(marker is not None and "中段截掉" in visible, "截断标记缺失")
    check(visible.startswith("头") and visible.endswith("尾"), "首尾没有保留")
    check("20 行" in visible or "1 行" in visible, "截断说明缺少总行数")


# ---------------- 曝光层与循环 ----------------


def run_loop_capture(registry: McpRegistry, script: list[AssistantMessage]) -> tuple[list[list[str]], list[dict]]:
    search = registry.tool_search_tool()
    base = [search]
    context = AgentContext(system_prompt="测试提示词", tools=base)
    context.tool_provider = lambda: base + registry.all_tools()
    context.visible_provider = lambda: base + registry.visible_tools()
    seen: list[list[str]] = []
    events: list[dict] = []
    pending = list(script)

    async def stream_fn(model, wire, tools, forward):
        seen.append([t.name for t in tools])
        return pending.pop(0)

    config = AgentLoopConfig(model="test", stream_fn=stream_fn)
    asyncio.run(agent_loop(UserMessage(content="问题"), context, config, emit=events.append))
    return seen, events


def assistant_tool(name: str, arguments: dict, call_id: str = "c1") -> AssistantMessage:
    return AssistantMessage(content=[ToolCall(id=call_id, name=name, arguments=arguments)], stop_reason="toolUse")


def assistant_text(text: str) -> AssistantMessage:
    return AssistantMessage(content=[TextContent(text=text)], stop_reason="end")


@case
def case_deferred_hidden_until_search():
    with tempfile.TemporaryDirectory() as folder:
        registry = registry_with(Path(folder), stdio_entry())
        try:
            seen, _ = run_loop_capture(
                registry,
                [
                    assistant_tool("tool_search", {"query": "echo"}),
                    assistant_text("拿到工具了"),
                ],
            )
            check(len(seen) == 2, f"请求次数={len(seen)}")
            check(
                not any(name.startswith("mcp__") for name in seen[0]),
                f"deferred 工具不该出现在首轮：{seen[0]}",
            )
            check("mcp__fx__echo" in seen[1], f"tool_search 命中后下一轮没有该工具：{seen[1]}")
        finally:
            registry.close()


@case
def case_direct_tool_on_first_request():
    with tempfile.TemporaryDirectory() as folder:
        registry = registry_with(
            Path(folder), stdio_entry("dx", exposure="direct", toolExposure={"echo": "direct", "boom": "hidden"})
        )
        try:
            seen, _ = run_loop_capture(registry, [assistant_text("直接可用")])
            check("mcp__dx__echo" in seen[0], f"direct 工具应首轮可用：{seen[0]}")
            check("mcp__dx__boom" not in seen[0], f"hidden 工具不该出现：{seen[0]}")
            hidden = next(t for t in registry.all_tools() if t.name == "mcp__dx__boom")
            result = call(hidden, {})
            check(result.is_error and "已不可用" in result.content, f"hidden 工具应不可达：{result.content}")
        finally:
            registry.close()


@case
def case_tool_exposure_patterns():
    # 照 pi：精确名字赢过模式，模式按声明顺序第一条命中
    with tempfile.TemporaryDirectory() as folder:
        registry = registry_with(
            Path(folder),
            stdio_entry("pt", toolExposure={"b*": "hidden", "boom": "direct", "ech?": "direct"}),
        )
        try:
            seen, _ = run_loop_capture(registry, [assistant_text("看清单")])
            check("mcp__pt__boom" in seen[0], f"精确名字应赢过模式：{seen[0]}")
            check("mcp__pt__echo" in seen[0], f"通配模式应命中 echo：{seen[0]}")
            check("mcp__pt__big" not in seen[0], f"b* 应把 big 藏起来：{seen[0]}")
        finally:
            registry.close()


@case
def case_prompt_lists_only_indirect_servers():
    from agent.prompts import build_system_prompt

    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "mcp.json"
        entry = {"command": sys.executable, "args": fixture_args(), "timeout": 10}
        path.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "deferred-one": {**entry, "exposure": "deferred", "description": "靶点与疾病关联"},
                        "direct-one": {**entry, "exposure": "direct"},
                    }
                }
            ),
            encoding="utf-8",
        )
        registry = McpRegistry(load_config(path), Path(folder))
        registry.start()
        registry.wait_ready(10)
        try:
            prompt = build_system_prompt(tools=["read", "bash", "edit", "write", "tool_search"], mcp_servers=registry.catalog())
            check("<mcp_servers>" in prompt and "mcp__deferred_one (tool_search)" in prompt, prompt)
            check("靶点与疾病关联" in prompt, f"server 一行说明应在：{prompt}")
            check("direct_one" not in prompt, f"direct server 不该进 mcp_servers 段：{prompt}")
        finally:
            registry.close()


# ---------------- HTTP 传输 ----------------


class HttpFixture:
    """streamable HTTP 陪练：initialize 回 JSON，tools/list 与 tools/call 回 SSE。"""

    def __init__(self):
        self.session_headers: list[str] = []
        self.methods: list[str] = []
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                method = body.get("method", "")
                fixture.session_headers.append(self.headers.get("Mcp-Session-Id", ""))
                fixture.methods.append(method)
                if method == "notifications/initialized":
                    self.send_response(202)
                    self.end_headers()
                    return
                if method == "initialize":
                    payload = {
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "protocolVersion": "2025-06-18",
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "http-fixture", "version": "1"},
                        },
                    }
                    self._send(json.dumps(payload).encode(), "application/json", session="sess-1")
                    return
                if method == "tools/list":
                    payload = {
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "tools": [
                                {
                                    "name": "echo",
                                    "description": "HTTP 回显",
                                    "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}},
                                }
                            ]
                        },
                    }
                    self._send_sse(payload)
                    return
                if method == "tools/call":
                    payload = {
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {"content": [{"type": "text", "text": "http ok"}]},
                    }
                    self._send_sse(payload)
                    return
                self.send_error(400)

            def _send(self, data: bytes, ctype: str, session: str = "") -> None:
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                if session:
                    self.send_header("Mcp-Session-Id", session)
                self.end_headers()
                self.wfile.write(data)

            def _send_sse(self, payload: dict) -> None:
                data = f"event: message\ndata: {json.dumps(payload)}\n\n".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(data)
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/mcp"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@case
def case_http_json_and_sse():
    fixture = HttpFixture()
    config = ServerConfig(name="ot", kind="http", url=fixture.url, timeout=10)
    client = make_client(config)
    try:
        client.initialize()
        tools = client.list_tools()
        check([t["name"] for t in tools] == ["echo"], f"SSE 响应解析失败：{tools}")
        check(render_content(client.call_tool("echo", {"text": "x"})) == "http ok", "SSE tools/call 解析失败")
        check(fixture.session_headers[0] == "", f"首个请求不该带会话 id：{fixture.session_headers}")
        check(
            all(value == "sess-1" for value in fixture.session_headers[2:]),
            f"后续请求没有带上 Mcp-Session-Id：{fixture.session_headers}",
        )
    finally:
        client.close()
        fixture.close()


# ---------------- 轨迹事件 ----------------


@case
def case_request_events_carry_token_fields():
    dummy = AgentTool(
        name="dummy",
        description="回声",
        parameters={"type": "object", "properties": {"payload": {"type": "string"}}, "required": ["payload"]},
        execute=lambda args: ToolResult(content=args["payload"]),
    )
    context = AgentContext(system_prompt="测试提示词", tools=[dummy])
    pending = [
        AssistantMessage(
            content=[ToolCall(id="c1", name="dummy", arguments={"payload": "p" * 40})],
            stop_reason="toolUse",
            usage={"prompt_tokens": 11, "completion_tokens": 7},
        ),
        AssistantMessage(content=[TextContent(text="结束")], stop_reason="end", usage={"prompt_tokens": 21, "completion_tokens": 5}),
    ]
    events: list[dict] = []

    async def stream_fn(model, wire, tools, forward):
        return pending.pop(0)

    asyncio.run(
        agent_loop(
            UserMessage(content="问题"),
            context,
            AgentLoopConfig(model="test", stream_fn=stream_fn),
            emit=events.append,
        )
    )
    starts = [e for e in events if e.get("type") == "request_start"]
    check(len(starts) == 2, f"request_start 事件数={len(starts)}")
    check("tools_chars" in starts[0] and starts[0]["tools_chars"] > 0, "request_start 缺工具定义长度")
    assistant_entry = next(
        (m for m in starts[1]["messages"] if m["role"] == "assistant"), None
    )
    check(assistant_entry is not None, f"上下文明细里没有 assistant：{starts[1]['messages']}")
    check(assistant_entry["chars"] >= 40, f"字数没有算进工具参数：{assistant_entry}")
    summaries = [e["summary"] for e in events if e.get("type") == "message_end" and "summary" in e]
    check(
        any(s["usage"] and s["usage"]["prompt_tokens"] == 11 for s in summaries),
        f"message_end 缺 usage：{summaries}",
    )
    check(
        any(s["usage"] and s["usage"]["completion_tokens"] == 5 for s in summaries),
        f"message_end 缺 completion_tokens：{summaries}",
    )


def main() -> int:
    failures = 0
    for fn in CASES:
        try:
            fn()
        except Exception:  # noqa: BLE001 —— 一条用例失败要继续跑完，最后按退出码汇总
            failures += 1
            print(f"FAIL {fn.__name__}")
            traceback.print_exc()
        else:
            print(f"PASS {fn.__name__}")
    print(f"\n{len(CASES) - failures}/{len(CASES)} 通过，跳过 0")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
