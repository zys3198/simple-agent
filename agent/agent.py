import asyncio
import threading
import time
from dataclasses import dataclass, field

from .budget import LoopBudget
from .config import context_window_tokens, gateway_config
from .context import build_status
from .llm import make_stream_fn
from .loop import AgentContext, AgentLoopConfig, TurnContext, agent_loop
from .messages import AssistantMessage, UserMessage, to_openai_messages
from .prompts import BASELINE_SYSTEM_PROMPT, build_system_prompt
from .skills import ROOT, Skill, load_skills
from .subagents import EVIDENCE_SKILLS
from .tools import AgentTool, ToolResult
from .tools_builtin import BuiltinTools


@dataclass
class AgentRunConfig:
    """一次 ask 的临时配置：限定工具、切提示词分支、给取证预算。

    不传这个对象时沿用会话上下文与默认工具，行为与原来的多轮对话一致。
    """

    tool_allowlist: list[str] | None = None
    prompt_case: str = ""
    max_tool_calls: int = 0
    # 绝对截止时间，单位与 time.monotonic() 一致；0 表示不设截止
    deadline: float = 0.0
    # 0 表示沿用 Agent 构造时的 max_turns
    max_turns: int = 0


@dataclass
class RunResult:
    question: str
    answer: str
    messages: list
    events: list[dict] = field(default_factory=list)
    tool_calls: list[dict] = field(default_factory=list)
    turns: int = 0
    stop_reason: str = ""
    context: AgentContext | None = None
    # 留给调用方填，agent 不读也不认这里面的字段
    verification: dict = field(default_factory=dict)


def _validate_prompt(prompt: object) -> tuple[str, str]:
    if not isinstance(prompt, str):
        return "", "prompt 必须是字符串"
    if not prompt.strip():
        return "", "prompt 不能为空"
    if len(prompt) > 300:
        return "", "prompt 超过 300 字，请缩短"
    if any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in prompt):
        return "", "prompt 不能包含控制字符"
    return prompt.strip(), ""


def _validate_skills(skills: object) -> tuple[list[str], str]:
    if not isinstance(skills, list):
        return [], "skills 必须是数组"
    if not 1 <= len(skills) <= 3:
        return [], f"skills 需要 1–3 个 skill，收到 {len(skills)} 个"
    for skill in skills:
        if not isinstance(skill, str) or skill not in EVIDENCE_SKILLS:
            return [], f"未知 skill：{skill!r}；可选 {'、'.join(EVIDENCE_SKILLS)}"
    if len(set(skills)) != len(skills):
        return [], "skills 不能重复"
    return list(skills), ""


def validate_subagent_call(prompt: object, skills: object) -> tuple[str, list[str], str]:
    """校验 subagent 工具参数，返回 (prompt, skills, 错误文案)；错误时前两项为空。"""
    clean_prompt, prompt_error = _validate_prompt(prompt)
    if prompt_error:
        return "", [], prompt_error
    clean_skills, skills_error = _validate_skills(skills)
    if skills_error:
        return "", [], skills_error
    return clean_prompt, clean_skills, ""


class Agent:
    """通用 agent：循环、工具、技能。

    领域知识全在 skills 目录里，这一类只认工具与消息，不含任何具体领域的判断。
    """

    def __init__(
        self,
        model: str,
        max_turns: int = 12,
        tool_execution: str = "parallel",
        force_final_answer: bool = False,
        mcp=None,
        subagent_runner=None,
    ):
        base_url, api_key = gateway_config()
        self.model = model
        self.max_turns = max_turns
        self.tool_execution = tool_execution
        self.force_final_answer = force_final_answer
        # MCP 连接归调用方（Session）持，构造 agent 不连 server，/prompt 的原型因此也不连
        self.mcp = mcp
        # 由闭环层注入：给主 agent 一个 subagent 工具，按需补证据缺口；不注入就没有这件工具
        self.subagent_runner = subagent_runner
        self.stream_fn = make_stream_fn(base_url, api_key)
        loaded = load_skills()
        self.skills: list[Skill] = loaded.skills
        self.skill_diagnostics = loaded.diagnostics
        # 同一个 context 反复用 → 多轮对话：上一轮的工具结果留在 messages 里，下一轮能接着问。
        self.context: AgentContext | None = None
        # 置位后，下一轮开始前停下来（中止只在轮次边界生效，不会切断正在跑的请求）
        self.cancelled: threading.Event | None = None
        self.turns_done = 0

    def reset(self) -> None:
        """开一轮新会话：清掉消息，工具重新按新上下文构建。"""
        self.context = None

    def _build(self, config: AgentRunConfig | None = None) -> tuple[AgentContext, AgentLoopConfig]:
        self.turns_done = 0
        if config is not None:
            # 每次临时配置都建新上下文：取证与作答的历史分开，不污染会话里下一轮要用的工具与消息
            context = self._build_context(config)
        else:
            if self.context is None:
                self.context = self._build_context(AgentRunConfig())
            context = self.context
        budget = None
        if config is not None:
            budget = LoopBudget(
                max_turns=config.max_turns or self.max_turns,
                max_tool_calls=config.max_tool_calls,
                deadline=config.deadline,
            )
        loop_config = AgentLoopConfig(
            model=self.model,
            stream_fn=self.stream_fn,
            tool_execution=self.tool_execution,
            should_stop_after_turn=None if budget is not None else self._turn_budget,
            cancelled=self._is_cancelled,
            status_builder=build_status,
            turn_budget=config.max_turns if config is not None and config.max_turns else self.max_turns,
            context_window=context_window_tokens(),
            budget=budget,
        )
        return context, loop_config

    def _build_context(self, config: AgentRunConfig) -> AgentContext:
        allow = config.tool_allowlist
        tools = [tool for tool in BuiltinTools(ROOT).as_tools() if allow is None or tool.name in allow]
        has_tool_search = self.mcp is not None and (allow is None or "tool_search" in allow)
        if has_tool_search:
            tools.append(self.mcp.tool_search_tool())
        if self.subagent_runner is not None and (allow is None or "subagent" in allow):
            tools.append(self._subagent_tool())
        context = AgentContext(
            system_prompt=build_system_prompt(
                self.skills,
                [tool.name for tool in tools],
                str(ROOT),
                self.mcp.catalog() if has_tool_search else None,
                prompt_case=config.prompt_case,
            ),
            tools=tools,
        )
        if has_tool_search:
            context.tool_provider = lambda: tools + self.mcp.all_tools()
            context.visible_provider = lambda: tools + self.mcp.visible_tools()
        return context

    def _is_cancelled(self) -> bool:
        return self.cancelled is not None and self.cancelled.is_set()

    def _turn_budget(self, turn: TurnContext) -> str | None:
        """对应 pi 配置里的 shouldStopAfterTurn：轮次预算用完就停，避免无界循环。

        turn.new_messages 只是本圈新增的消息，拿它算不出总轮次，所以自己累加。
        """
        if self._is_cancelled():
            return "用户中止"
        self.turns_done += 1
        return f"达到轮次上限 {self.max_turns}" if self.turns_done >= self.max_turns else None

    def _subagent_tool(self) -> AgentTool:
        """把闭环层的子代理包装成工具，主 agent 按问题选工具集，子代理在集合内选查询。"""

        async def execute(args: dict) -> ToolResult:
            prompt, skills, error = validate_subagent_call(args.get("prompt"), args.get("skills"))
            if error:
                return ToolResult(content=error, is_error=True)
            result = await asyncio.to_thread(self.subagent_runner, prompt, skills)
            return result if isinstance(result, ToolResult) else ToolResult(content=str(result))

        return AgentTool(
            name="subagent",
            description=(
                "派证据子代理查一组 skill：主 agent 按问题选 1–3 个 skill，子代理拿到对应的查询工具、"
                "skill 正文与只读文件访问，在集合内选查询与参数，拿回结构化证据与缺口。"
                "open-targets-graphql 查靶点-疾病关联，pubmed-eutils 查 PubMed，"
                "gnomad-clinvar 查 gnomAD/ClinVar。prompt 写要什么证据，不写查询参数。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "maxLength": 300},
                    "skills": {
                        "type": "array",
                        "items": {"type": "string", "enum": list(EVIDENCE_SKILLS)},
                        "minItems": 1,
                        "maxItems": 3,
                        "uniqueItems": True,
                    },
                },
                "required": ["prompt", "skills"],
            },
            execute=execute,
        )

    async def ask(
        self,
        question: str,
        on_event=None,
        config: AgentRunConfig | None = None,
    ) -> RunResult:
        context, loop_config = self._build(config)
        events: list[dict] = []

        def sink(event: dict) -> None:
            events.append(event)
            if on_event:
                on_event(event)

        messages = await agent_loop(UserMessage(content=question), context, loop_config, emit=sink)
        finished = messages[-1].role == "assistant" and bool(messages[-1].text)
        if self.force_final_answer and config is None and not finished and not self._is_cancelled():
            messages.append(await self._final_answer(context, events))
        answer = next((m.text for m in reversed(messages) if m.role == "assistant" and m.text), "")
        return RunResult(
            question=question,
            answer=answer,
            messages=messages,
            events=events,
            tool_calls=[
                {"tool": e["tool_name"], "args": e.get("args", {})}
                for e in events
                if e.get("type") == "tool_execution_start"
            ],
            turns=sum(1 for m in messages if m.role == "assistant"),
            stop_reason=_stop_reason(messages, events),
            context=context,
        )

    async def revise(self, instruction: str, on_event=None, context: AgentContext | None = None) -> AssistantMessage:
        """按核验结果改一版答案：只带历史与指令，不给工具，避免它再去补证据。"""
        if context is None:
            context, _ = self._build()
        message = UserMessage(content=instruction, timestamp=time.time())
        context.messages.append(message)
        if on_event:
            on_event({"type": "message_start", "message": message})
            on_event({"type": "message_end", "ts": message.timestamp, "message": message})
        wire = [m for m in context.messages if m.role in ("user", "assistant", "toolResult")]
        reply = await self.stream_fn(self.model, to_openai_messages(context.system_prompt, wire), [])
        reply.timestamp = time.time()
        context.messages.append(reply)
        if on_event:
            on_event(
                {"type": "message_end", "ts": reply.timestamp, "message": reply, "summary": _summary(reply)}
            )
        return reply

    async def _final_answer(self, context: AgentContext, events: list[dict]) -> AssistantMessage:
        """轮次预算耗尽时收束：再要一次回复，但不给工具，逼它基于已有工具结果作答。"""
        context.messages.append(
            UserMessage(content="轮次预算已用完。不要调用工具，立刻按输出格式，用已有工具结果作答；拿不到的部分写进「缺口」。")
        )
        messages = [m for m in context.messages if m.role in ("user", "assistant", "toolResult")]
        message = await self.stream_fn(self.model, to_openai_messages(context.system_prompt, messages), [])
        context.messages.append(message)
        events.append({"type": "forced_final_answer"})
        events.append({"type": "message_end", "ts": message.timestamp, "message": message, "summary": _summary(message)})
        return message

    async def ask_without_tools(self, question: str) -> RunResult:
        """对照组：同一个模型、同样的问题，但没有工具。"""
        wire = [{"role": "system", "content": BASELINE_SYSTEM_PROMPT}, {"role": "user", "content": question}]
        message: AssistantMessage = await self.stream_fn(self.model, wire, [])
        message.timestamp = time.time()
        # 工具关的 token 成本只能从事件里取，补一条与循环内同形状的 message_end
        events = [{"type": "message_end", "ts": message.timestamp, "message": message, "summary": _summary(message)}]
        return RunResult(
            question=question,
            answer=message.text,
            messages=[message],
            events=events,
            turns=1,
            stop_reason="sufficient",
        )


def _stop_reason(messages: list, events: list[dict]) -> str:
    for event in reversed(events):
        if event.get("type") == "loop_stop":
            return str(event.get("reason") or "")
    last = messages[-1] if messages else None
    if last is not None and getattr(last, "stop_reason", "") in ("error", "aborted"):
        return last.stop_reason
    if last is not None and last.role == "assistant" and not last.tool_calls:
        return "sufficient"
    return "model_stop"


def _summary(message: AssistantMessage) -> dict:
    return {
        "role": "assistant",
        "chars": len(message.text),
        "reasoning_chars": len(message.reasoning or ""),
        "tool_calls": [call.name for call in message.tool_calls],
        "stop_reason": message.stop_reason,
        "usage": message.usage,
    }


def run(coro):
    """notebook 里直接跑协程。"""
    return asyncio.run(coro)
