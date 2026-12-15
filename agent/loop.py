import asyncio
import hashlib
import inspect
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace

from .budget import LoopBudget
from .context import StatusInfo, compress_tool_results
from .messages import (
    AgentMessage,
    AssistantMessage,
    ToolCall,
    ToolResultMessage,
    UserMessage,
    default_convert_to_llm,
    to_openai_messages,
)
from .tools import AgentTool, ToolResult, find_tool, validate_tool_arguments

# Agent Loop。对应 pi packages/agent/src/agent-loop.ts 的 runLoop 与 streamAssistantResponse。
# 保留：内层「调模型 -> 执行工具 -> 再调模型」循环、stopReason 硬停止、截断保护、
#       串行/并行工具执行、before/afterToolCall 钩子、turn 级事件、shouldStopAfterTurn 出口。
# 增加：每轮请求前的 Agent 状态栏、达到窗口阈值时的工具结果压缩、请求前缀哈希。
# 去掉：steering / follow-up 两级消息队列、扩展系统（生医场景不需要）。


StreamFn = Callable[[str, list[dict], list[AgentTool], Callable], Awaitable[AssistantMessage]]


@dataclass
class AgentContext:
    system_prompt: str
    messages: list[AgentMessage] = field(default_factory=list)
    tools: list[AgentTool] = field(default_factory=list)
    # MCP 工具随时会新增或撤下，所以执行与请求各留一个取当前清单的口子；不设就用 tools
    tool_provider: Callable[[], list[AgentTool]] | None = None
    visible_provider: Callable[[], list[AgentTool]] | None = None
    # 当前这一轮追加在轨迹尾部的状态消息；下一轮先删它再加新的，历史前缀不变
    status_message: UserMessage | None = None

    def all_tools(self) -> list[AgentTool]:
        return self.tool_provider() if self.tool_provider else self.tools

    def request_tools(self) -> list[AgentTool]:
        """本轮请求带给模型的工具：内置工具 + direct + tool_search 取出过的。"""
        return self.visible_provider() if self.visible_provider else self.all_tools()

    def set_status(self, content: str) -> None:
        self.clear_status()
        message = UserMessage(content=content, timestamp=time.time())
        self.status_message = message
        self.messages.append(message)

    def clear_status(self) -> None:
        """按对象身份删掉当前状态消息，不碰历史里同文的其他消息。"""
        current = self.status_message
        if current is None:
            return
        for index, message in enumerate(self.messages):
            if message is current:
                del self.messages[index]
                break
        self.status_message = None


@dataclass
class TurnContext:
    message: AssistantMessage
    tool_results: list[ToolResultMessage]
    new_messages: list[AgentMessage]


@dataclass
class AfterToolCallContext:
    """对应 pi types.d.ts 的 AfterToolCallContext。"""

    tool_call: ToolCall
    args: dict
    result: ToolResult


@dataclass
class AgentLoopConfig:
    model: str
    stream_fn: StreamFn
    tool_execution: str = "parallel"
    should_stop_after_turn: Callable[[TurnContext], str | None] | None = None
    # 中止信号：每轮开始前、每次工具调用前都查一次，置位后尽快停
    cancelled: Callable[[], bool] | None = None
    before_tool_call: Callable[[AgentTool, dict], ToolResult | None] | None = None
    # 对应 pi 的 afterToolCall：执行完、发 tool_execution_end 之前调用，可覆盖 content / details / is_error / terminate
    after_tool_call: Callable[[AfterToolCallContext], dict | None] | None = None
    # 状态栏：给了才在每轮请求前追加 <agent_status>；turn_budget 与 context_window 只用于文案与压缩阈值
    status_builder: Callable[[StatusInfo], str] | None = None
    turn_budget: int = 0
    context_window: int = 0
    # 上次请求的 prompt_tokens 达到 context_window 的这个比例，就开始折旧工具结果
    compress_threshold: float = 0.8
    # 取证预算：给了就用它判轮数、工具调用数与截止时间；不给走 should_stop_after_turn
    budget: LoopBudget | None = None


@dataclass
class _LoopState:
    """一次 ask 内部的进度账，只给状态栏用，不进消息历史。"""

    started: float
    turn: int = 0
    tool_counts: dict[str, int] = field(default_factory=dict)
    last_tool: str = ""
    last_tool_error: bool | None = None
    # 上一轮请求的 prompt_tokens，由网关回包的 usage 提供
    prompt_tokens: int | None = None

    def status(self, config: AgentLoopConfig, compressed: int) -> StatusInfo:
        return StatusInfo(
            turn=self.turn,
            turn_budget=config.turn_budget,
            tool_counts=dict(self.tool_counts),
            last_tool=self.last_tool,
            last_tool_error=self.last_tool_error,
            prompt_tokens=self.prompt_tokens,
            context_window=config.context_window,
            compressed=compressed,
            elapsed_sec=time.monotonic() - self.started,
        )


async def emit_event(emit: Callable, event: dict) -> None:
    out = emit(event)
    if inspect.isawaitable(out):
        await out


async def agent_loop(
    prompt: UserMessage,
    context: AgentContext,
    config: AgentLoopConfig,
    emit: Callable[[dict], object] = lambda event: None,
) -> list[AgentMessage]:
    prompt.timestamp = prompt.timestamp or time.time()
    context.messages.append(prompt)
    new_messages: list[AgentMessage] = [prompt]

    await emit_event(emit, {"type": "agent_start"})
    await emit_event(emit, {"type": "turn_start"})
    await emit_event(emit, {"type": "message_start", "message": prompt})
    await emit_event(emit, {"type": "message_end", "message": prompt})

    await run_loop(context, new_messages, config, emit)
    await emit_event(emit, {"type": "agent_end", "messages": new_messages})
    return new_messages


async def run_loop(context: AgentContext, new_messages: list[AgentMessage], config: AgentLoopConfig, emit: Callable) -> None:
    has_more_tool_calls = True
    first_turn = True
    state = _LoopState(started=time.monotonic())

    def record(results: list[ToolResultMessage]) -> None:
        for result in results:
            context.messages.append(result)
            new_messages.append(result)
            state.tool_counts[result.tool_name] = state.tool_counts.get(result.tool_name, 0) + 1
            state.last_tool = result.tool_name
            state.last_tool_error = result.is_error

    try:
        while has_more_tool_calls:
            if config.cancelled and config.cancelled():
                await emit_event(emit, {"type": "loop_stop", "reason": "用户中止"})
                return
            if config.budget:
                reason = config.budget.stop_reason(time.monotonic())
                if reason:
                    await emit_event(emit, {"type": "loop_stop", "reason": reason})
                    return
            if not first_turn:
                await emit_event(emit, {"type": "turn_start"})
            first_turn = False

            message = await stream_assistant_response(context, config, emit, state)
            # 助手消息必须进上下文：下一条 tool 消息要跟着带 tool_calls 的那条，否则下一轮线格式不成立
            context.messages.append(message)
            new_messages.append(message)
            if config.budget:
                config.budget.add_turn()

            # 硬停止：模型调用失败或中止，不再进入下一轮
            if message.stop_reason in ("error", "aborted"):
                await emit_event(emit, {"type": "turn_end", "message": message, "tool_results": []})
                return

            tool_calls = message.tool_calls
            tool_results: list[ToolResultMessage] = []
            executed = 0
            if tool_calls:
                # stop_reason == "length" 说明输出被截断，参数可能不完整，一律不执行
                if message.stop_reason == "length":
                    tool_results = [_error_result(c, "输出被长度上限截断，参数可能不完整，请重新发起调用") for c in tool_calls]
                    record(tool_results)
                else:
                    calls = tool_calls
                    if config.budget:
                        if config.budget.deadline and time.monotonic() >= config.budget.deadline:
                            tool_results = [_error_result(c, "取证截止时间已到，本次调用未执行") for c in tool_calls]
                            record(tool_results)
                            for call in tool_calls:
                                await emit_event(
                                    emit,
                                    {
                                        "type": "tool_call_skipped",
                                        "tool_call_id": call.id,
                                        "tool_name": call.name,
                                        "reason": "timeout",
                                    },
                                )
                            await emit_event(emit, {"type": "turn_end", "message": message, "tool_results": tool_results})
                            await emit_event(emit, {"type": "loop_stop", "reason": "timeout"})
                            return
                        remaining = config.budget.remaining_tool_calls()
                        if remaining == 0:
                            tool_results = [_error_result(c, "工具调用预算已用完，本次调用未执行") for c in tool_calls]
                            record(tool_results)
                            for call in tool_calls:
                                await emit_event(
                                    emit,
                                    {
                                        "type": "tool_call_skipped",
                                        "tool_call_id": call.id,
                                        "tool_name": call.name,
                                        "reason": "budget",
                                    },
                                )
                            await emit_event(emit, {"type": "turn_end", "message": message, "tool_results": tool_results})
                            await emit_event(emit, {"type": "loop_stop", "reason": "budget"})
                            return
                        if remaining is not None and len(calls) > remaining:
                            skipped = [_error_result(c, "工具调用预算已用完，本次调用未执行") for c in calls[remaining:]]
                            for call in calls[remaining:]:
                                await emit_event(
                                    emit,
                                    {
                                        "type": "tool_call_skipped",
                                        "tool_call_id": call.id,
                                        "tool_name": call.name,
                                        "reason": "budget",
                                    },
                                )
                            calls = calls[:remaining]
                        else:
                            skipped = []
                    else:
                        skipped = []
                    tool_results = await execute_tool_calls(context, message, config, emit, calls=calls)
                    executed = len(tool_results)
                    tool_results.extend(skipped)
                    record(tool_results)
                    if config.budget:
                        config.budget.add_tool_calls(executed)

            turn = TurnContext(message=message, tool_results=tool_results, new_messages=new_messages)
            await emit_event(emit, {"type": "turn_end", "message": message, "tool_results": tool_results})

            if config.should_stop_after_turn:
                reason = config.should_stop_after_turn(turn)
                if reason:
                    await emit_event(emit, {"type": "loop_stop", "reason": reason})
                    return
            # 自然结束时 budget 的轮数也已到限，但此时不该再报预算停止；只有还要继续时才判预算
            if config.budget and tool_calls:
                reason = config.budget.stop_reason(time.monotonic())
                if reason:
                    await emit_event(emit, {"type": "loop_stop", "reason": reason})
                    return

            # 上一轮有工具调用才有下一轮；没有工具调用就是自然结束
            has_more_tool_calls = bool(tool_calls)
    finally:
        # 状态栏只在请求期存在；循环结束先摘掉，收束请求与外部读取都看不到它
        context.clear_status()


async def stream_assistant_response(
    context: AgentContext, config: AgentLoopConfig, emit: Callable, state: _LoopState
) -> AssistantMessage:
    state.turn += 1
    compressed = 0
    if (
        config.context_window
        and state.prompt_tokens is not None
        and state.prompt_tokens >= config.context_window * config.compress_threshold
    ):
        compressed = compress_tool_results(context.messages)
    if config.status_builder:
        context.set_status(config.status_builder(state.status(config, compressed)))

    llm_messages = default_convert_to_llm(context.messages)
    wire = to_openai_messages(context.system_prompt, llm_messages)
    tools = context.request_tools()
    await emit_event(
        emit,
        {
            "type": "request_start",
            "ts": time.time(),
            "model": config.model,
            "message_count": len(wire),
            # 前缀哈希：系统提示词 + 工具声明的指纹，多轮之间不变才说明 KV 缓存能命中
            "prefix_hash": _prefix_hash(context.system_prompt, tools),
            # 上下文卡片另列工具定义长度，正文与工具参数都按序列化后长度计
            "tools_chars": sum(
                len(t.name) + len(t.description) + len(json.dumps(t.parameters, ensure_ascii=False)) for t in tools
            ),
            "tool_count": len(tools),
            # 给界面的上下文清单：每条只用角色、字数与开头一行，不把全文再传一遍
            "messages": [
                {
                    "role": m.get("role", "?"),
                    "chars": _message_chars(m),
                    "preview": " ".join(str(m.get("content") or "").split())[:60],
                }
                for m in wire
            ],
        },
    )
    if compressed:
        await emit_event(
            emit,
            {
                "type": "context_compressed",
                "ts": time.time(),
                "count": compressed,
                "prompt_tokens": state.prompt_tokens,
                "context_window": config.context_window,
            },
        )

    async def forward(delta: dict) -> None:
        await emit_event(emit, delta)

    message = await config.stream_fn(config.model, wire, tools, forward)
    message.timestamp = time.time()
    usage = message.usage
    if isinstance(usage, dict) and isinstance(usage.get("prompt_tokens"), int):
        state.prompt_tokens = usage["prompt_tokens"]
    await emit_event(emit, {"type": "message_start", "message": message})
    await emit_event(
        emit,
        {
            "type": "message_end",
            "ts": message.timestamp,
            "message": message,
            # 轨迹面板要的：字数、token、工具名、停因
            "summary": {
                "role": "assistant",
                "chars": len(message.text),
                "reasoning_chars": len(message.reasoning or ""),
                "tool_calls": [c.name for c in message.tool_calls],
                "stop_reason": message.stop_reason,
                "usage": message.usage,
            },
        },
    )
    return message


async def execute_tool_calls(
    context: AgentContext,
    message: AssistantMessage,
    config: AgentLoopConfig,
    emit: Callable,
    calls: list[ToolCall] | None = None,
) -> list[ToolResultMessage]:
    calls = message.tool_calls if calls is None else calls
    sequential = config.tool_execution == "sequential" or any(
        (t := find_tool(context.tools, c.name)) is not None and t.execution_mode == "sequential" for c in calls
    )
    if sequential:
        return [await execute_one(context, c, config, emit) for c in calls]
    return list(await asyncio.gather(*(execute_one(context, c, config, emit) for c in calls)))


async def execute_one(context: AgentContext, call: ToolCall, config: AgentLoopConfig, emit: Callable) -> ToolResultMessage:
    started = time.time()
    if config.cancelled and config.cancelled():
        return ToolResultMessage(tool_call_id=call.id, tool_name=call.name, content="用户已中止，本次调用未执行", is_error=True)
    await emit_event(
        emit,
        {"type": "tool_execution_start", "ts": started, "tool_call_id": call.id, "tool_name": call.name, "args": call.arguments},
    )

    tool = find_tool(context.all_tools(), call.name)
    result: ToolResult
    if call.arguments_error:
        result = ToolResult(content=f"参数不是合法 JSON：{call.arguments_error}", is_error=True)
    elif tool is None:
        result = ToolResult(content=f"没有名为 {call.name} 的工具，可用工具：{', '.join(t.name for t in context.all_tools())}", is_error=True)
    else:
        invalid = validate_tool_arguments(tool, call.arguments)
        if invalid:
            result = ToolResult(content=f"参数不合法：{invalid}", is_error=True)
        else:
            blocked = config.before_tool_call(tool, call.arguments) if config.before_tool_call else None
            if blocked is not None:
                result = blocked
            else:
                # 对应 pi agent-loop.js 的 catch：工具抛异常变成一条错误结果，循环继续，模型能改参数重试
                try:
                    result = await tool.execute_safely(call.arguments)
                except Exception as exc:  # noqa: BLE001 —— 工具抛任何异常都转成错误结果，循环不能因此中断
                    result = ToolResult(content=f"{type(exc).__name__}: {exc}", is_error=True)

    if config.after_tool_call:
        override = config.after_tool_call(AfterToolCallContext(tool_call=call, args=call.arguments, result=result))
        if override:
            result = replace(result, **override)

    await emit_event(
        emit,
        {"type": "tool_execution_end", "ts": time.time(), "ms": int((time.time() - started) * 1000),
         "tool_call_id": call.id, "tool_name": call.name,
         "is_error": result.is_error, "content": result.content},
    )
    return ToolResultMessage(tool_call_id=call.id, tool_name=call.name, content=result.content, is_error=result.is_error)


def _prefix_hash(system_prompt: str, tools: list[AgentTool]) -> str:
    """系统提示词 + 工具声明的前 12 位 SHA-256，用来判断前缀缓存能否命中。"""
    declarations = [
        {"name": tool.name, "description": tool.description, "parameters": tool.parameters} for tool in tools
    ]
    body = system_prompt + "\n" + json.dumps(declarations, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()[:12]


def _message_chars(entry: dict) -> int:
    """一条线格式消息的字数：正文加上工具调用参数的序列化长度。"""
    total = len(str(entry.get("content") or ""))
    for call in entry.get("tool_calls") or []:
        total += len(json.dumps(call, ensure_ascii=False))
    return total


def _error_result(call: ToolCall, reason: str) -> ToolResultMessage:
    return ToolResultMessage(tool_call_id=call.id, tool_name=call.name, content=reason, is_error=True)
