"""上下文工程：Agent 状态栏与工具结果压缩，对应《深入理解 AI Agent》第 2 章。

状态栏每轮请求前在轨迹尾部追加一条 <agent_status> 用户消息，下一轮先删旧的再加新的；
系统提示词一个字不动，工具声明也不动，历史前缀因此保持稳定。
压缩在上一轮请求的 prompt_tokens 达到窗口阈值时触发：较早的工具结果折成首尾两段，
最近两条保留原文，[COMPRESSED] 标记防止重复压缩。
"""

from dataclasses import dataclass

from .messages import AgentMessage, ToolResultMessage, UserMessage

COMPRESSED_MARK = "[COMPRESSED]"
KEEP_RECENT_RESULTS = 2
EDGE_CHARS = 240
MIN_COMPRESS_CHARS = 600


@dataclass
class StatusInfo:
    turn: int
    turn_budget: int
    tool_counts: dict[str, int]
    last_tool: str
    last_tool_error: bool | None
    prompt_tokens: int | None
    context_window: int
    compressed: int
    elapsed_sec: float


def build_status(info: StatusInfo) -> str:
    lines = [f"轮次：{info.turn} / {info.turn_budget}（上限）"]
    if info.tool_counts:
        counts = "，".join(f"{name} {count} 次" for name, count in info.tool_counts.items())
        lines.append(f"工具调用：{counts}")
    if info.last_tool:
        outcome = "失败" if info.last_tool_error else "成功"
        lines.append(f"最近一次：{info.last_tool}（{outcome}）")
    if info.prompt_tokens is not None:
        percent = round(info.prompt_tokens / info.context_window * 100) if info.context_window else 0
        lines.append(f"上下文：{info.prompt_tokens:,} / {info.context_window:,} tokens（{percent}%，上次请求）")
    else:
        lines.append(f"上下文：尚未取得用量 / {info.context_window:,} tokens")
    if info.compressed:
        lines.append(f"本轮折叠：{info.compressed} 条旧工具结果")
    lines.append(f"已用时：{int(info.elapsed_sec)} 秒")
    return "<agent_status>\n" + "\n".join(lines) + "\n</agent_status>"


def compress_tool_results(messages: list[AgentMessage]) -> int:
    """把除最近两条外、还没折过的长工具结果折成首尾两段，返回折了几条。"""
    targets = [
        message
        for message in messages
        if isinstance(message, ToolResultMessage)
        and not message.content.startswith(COMPRESSED_MARK)
        and len(message.content) >= MIN_COMPRESS_CHARS
    ]
    folded = 0
    for message in targets[:-KEEP_RECENT_RESULTS]:
        original = len(message.content)
        head = message.content[:EDGE_CHARS]
        tail = message.content[-EDGE_CHARS:]
        message.content = (
            f"{COMPRESSED_MARK} 原输出 {original:,} 字符，中段已折叠，仅保留首尾各 {EDGE_CHARS} 字符；"
            f"需要细节请重新调用工具。\n\n{head}\n\n…\n\n{tail}"
        )
        folded += 1
    return folded
