from dataclasses import dataclass


@dataclass
class LoopBudget:
    """一次取证的预算账：轮数、工具调用数与截止时间都用传入的时间戳判断。"""

    max_turns: int = 0
    max_tool_calls: int = 0
    deadline: float = 0.0
    turns: int = 0
    tool_calls: int = 0

    def stop_reason(self, now: float) -> str:
        if self.deadline and now >= self.deadline:
            return "timeout"
        if self.max_turns and self.turns >= self.max_turns:
            return "budget"
        if self.max_tool_calls and self.tool_calls >= self.max_tool_calls:
            return "budget"
        return ""

    def add_turn(self) -> None:
        self.turns += 1

    def add_tool_calls(self, count: int) -> None:
        self.tool_calls += max(0, count)

    def remaining_tool_calls(self) -> int | None:
        if not self.max_tool_calls:
            return None
        return max(0, self.max_tool_calls - self.tool_calls)
