"""上下文工程、状态栏、压缩与参数保真的用例。

只用标准库，跑法：
    python tests/test_context.py
每项打印 PASS，失败打印 FAIL 并以退出码 1 结束。
"""

import asyncio
import os
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent.config import DEFAULT_CONTEXT_WINDOW, context_window_tokens  # noqa: E402
from agent.context import COMPRESSED_MARK, build_status, compress_tool_results  # noqa: E402
from agent.llm import read_stream  # noqa: E402
from agent.loop import AgentContext, AgentLoopConfig, agent_loop  # noqa: E402
from agent.messages import (  # noqa: E402
    AssistantMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
    to_openai_messages,
)
from agent.tools import AgentTool, ToolResult  # noqa: E402
from agent.tools_builtin import truncate_head, truncate_tail  # noqa: E402
from agent.mcp.registry import truncate_middle  # noqa: E402

CASES = []


def case(fn):
    CASES.append(fn)
    return fn


def check(condition, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def echo_tool() -> AgentTool:
    async def execute(args: dict) -> ToolResult:
        return ToolResult(content=str(args.get("text") or "ok"))

    return AgentTool(
        name="echo",
        description="回声",
        parameters={"type": "object", "properties": {"text": {"type": "string"}}},
        execute=execute,
    )


@case
def test_compress_keeps_recent_two() -> None:
    messages = [ToolResultMessage(tool_call_id=f"c{i}", tool_name="bash", content=str(i) * 800) for i in range(5)]
    folded = compress_tool_results(messages)
    check(folded == 3, f"应折 3 条，实际 {folded}")
    for index in range(3):
        check(messages[index].content.startswith(COMPRESSED_MARK), f"第 {index} 条没折：{messages[index].content[:20]}")
    for index in (3, 4):
        check(messages[index].content == str(index) * 800, f"最近第 {index} 条不应被折")
    check(compress_tool_results(messages) == 0, "已折过的结果不应重复折")


@case
def test_compress_skips_short_and_folded() -> None:
    short = [ToolResultMessage(tool_call_id=f"s{i}", tool_name="bash", content="短" * 100) for i in range(4)]
    check(compress_tool_results(short) == 0, "短结果不应折")


@case
def test_status_replaced_and_cleared() -> None:
    context = AgentContext(system_prompt="sys")
    context.set_status("first")
    context.set_status("second")
    statuses = [m for m in context.messages if isinstance(m, UserMessage)]
    check(len(statuses) == 1, f"状态消息应有 1 条，实际 {len(statuses)}")
    check(statuses[0].content == "second", "留下的应是新状态")
    context.clear_status()
    check(context.status_message is None, "clear_status 后引用应清空")
    check(not [m for m in context.messages if getattr(m, "content", "") == "second"], "状态消息应已从历史删除")


@case
def test_loop_status_and_prefix_hash() -> None:
    wires: list[list[dict]] = []

    async def stream_fn(model, wire, tools, on_delta=None):
        wires.append(wire)
        if len(wires) == 1:
            return AssistantMessage(
                content=[ToolCall(id="c1", name="echo", arguments={"text": "hi"})],
                stop_reason="toolUse",
                usage={"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            )
        return AssistantMessage(
            content=[TextContent(text="done")],
            stop_reason="end",
            usage={"prompt_tokens": 20, "completion_tokens": 3, "total_tokens": 23},
        )

    context = AgentContext(system_prompt="sys", tools=[echo_tool()])
    config = AgentLoopConfig(model="m", stream_fn=stream_fn, status_builder=build_status, turn_budget=3)
    events: list[dict] = []
    asyncio.run(agent_loop(UserMessage(content="q"), context, config, emit=events.append))

    check(len(wires) == 2, f"应有两次请求，实际 {len(wires)}")
    for index, wire in enumerate(wires, start=1):
        statuses = [m for m in wire if m["role"] == "user" and str(m["content"]).startswith("<agent_status>")]
        check(len(statuses) == 1, f"第 {index} 次请求状态消息数={len(statuses)}")
        check(wire[-1] is statuses[0], f"第 {index} 次请求的状态消息不在末尾")
        check(f"轮次：{index} / 3" in statuses[0]["content"], f"轮次文案不对：{statuses[0]['content']}")
    check("工具调用：echo 1 次" in wires[1][-1]["content"], "第二轮状态缺工具次数")
    check(context.status_message is None, "循环结束应摘掉状态消息")
    leftover = [
        m for m in context.messages if isinstance(m, UserMessage) and m.content.startswith("<agent_status>")
    ]
    check(not leftover, "历史里残留状态消息")
    starts = [e for e in events if e.get("type") == "request_start"]
    check(len(starts) == 2, f"request_start 数={len(starts)}")
    check(starts[0]["prefix_hash"] == starts[1]["prefix_hash"], "前缀哈希在多轮之间变了")
    check(not [e for e in events if e.get("type") == "context_compressed"], "未到阈值不应发压缩事件")


@case
def test_compression_at_threshold() -> None:
    wires: list[list[dict]] = []

    async def stream_fn(model, wire, tools, on_delta=None):
        wires.append(wire)
        if len(wires) == 1:
            calls = [ToolCall(id=f"c{i}", name="echo", arguments={"text": str(i) * 800}) for i in range(3)]
            return AssistantMessage(
                content=calls,
                stop_reason="toolUse",
                usage={"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105},
            )
        return AssistantMessage(
            content=[TextContent(text="done")],
            stop_reason="end",
            usage={"prompt_tokens": 120, "completion_tokens": 5, "total_tokens": 125},
        )

    context = AgentContext(system_prompt="sys", tools=[echo_tool()])
    config = AgentLoopConfig(
        model="m",
        stream_fn=stream_fn,
        status_builder=build_status,
        turn_budget=3,
        context_window=100,
        compress_threshold=0.8,
    )
    events: list[dict] = []
    asyncio.run(agent_loop(UserMessage(content="q"), context, config, emit=events.append))

    compressed = [e for e in events if e.get("type") == "context_compressed"]
    check(len(compressed) == 1, f"压缩事件数={len(compressed)}")
    check(compressed[0]["count"] == 1, f"应折 1 条，实际 {compressed[0]['count']}")
    tool_messages = [m for m in wires[1] if m["role"] == "tool"]
    folded = [m for m in tool_messages if str(m["content"]).startswith(COMPRESSED_MARK)]
    check(len(folded) == 1, f"第二次请求里折叠的工具消息数={len(folded)}")
    check("本轮折叠：1 条旧工具结果" in wires[1][-1]["content"], "状态栏没写折叠条数")


@case
def test_malformed_arguments_sent_as_object() -> None:
    message = AssistantMessage(
        content=[ToolCall(id="c", name="bash", arguments={}, arguments_error="bad json")],
        stop_reason="toolUse",
    )
    wire = to_openai_messages("sys", [message])
    check(wire[1]["tool_calls"][0]["function"]["arguments"] == "{}", f"线格式参数={wire[1]['tool_calls'][0]}")


@case
def test_truncate_middle_utf8() -> None:
    text = "中" * 30_000
    visible, marker = truncate_middle(text, budget=10_000)
    check(marker is not None, "超预算应截断")
    check("\ufffd" not in visible, "截断后出现 U+FFFD")
    check(len(visible.encode()) <= 10_000 + len(marker.encode()), f"截断后超出预算：{len(visible.encode())}")
    check("字节" in marker, f"标记没写字节口径：{marker}")


@case
def test_truncate_head_tail_utf8() -> None:
    text = "中" * 20_000
    head, cut_head = truncate_head(text, max_bytes=1_000)
    tail, cut_tail = truncate_tail(text, max_bytes=1_000)
    check(cut_head and cut_tail, "超字节上限应标记截断")
    for name, value in (("head", head), ("tail", tail)):
        check("\ufffd" not in value, f"{name} 出现 U+FFFD")
        check(len(value.encode()) <= 1_000, f"{name} 超上限：{len(value.encode())}")


class _FakeRaw:
    def __init__(self, lines: list[bytes]):
        self.lines = lines

    def readline(self) -> bytes:
        return self.lines.pop(0) if self.lines else b""


class _FakeResponse:
    def __init__(self, lines: list[bytes]):
        self.raw = _FakeRaw(lines)


@case
def test_read_stream_bad_json() -> None:
    message = asyncio.run(read_stream(_FakeResponse([b"data: {not json\n"]), None))
    check(message.stop_reason == "error", f"停因={message.stop_reason}")
    check("非 JSON" in (message.error_message or ""), f"错误信息={message.error_message}")


@case
def test_context_window_env() -> None:
    original = os.environ.pop("BIOAGENT_CONTEXT_WINDOW", None)
    try:
        check(context_window_tokens() == DEFAULT_CONTEXT_WINDOW, "未设置时应用默认值")
        os.environ["BIOAGENT_CONTEXT_WINDOW"] = "5000"
        check(context_window_tokens() == 5000, "环境变量没有覆盖默认值")
        for bad in ("abc", "-1", "0"):
            os.environ["BIOAGENT_CONTEXT_WINDOW"] = bad
            try:
                context_window_tokens()
            except ValueError:
                pass
            else:
                raise AssertionError(f"非法值 {bad} 没有报错")
    finally:
        os.environ.pop("BIOAGENT_CONTEXT_WINDOW", None)
        if original is not None:
            os.environ["BIOAGENT_CONTEXT_WINDOW"] = original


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
