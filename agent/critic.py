"""独立 critic：只读问题、答案、证据包与核验结果，不调工具。

模型与主 agent 不同家族，避免自己审自己。主模型失败时按既定顺序回退一次；
两次都拿不到可用判词就明确标 unavailable，让决策层走保守分支。
"""

import json
import re
from dataclasses import dataclass, field

from .config import gateway_config
from .llm import make_stream_fn

DEFAULT_MODEL = "codex/gpt-6.2-sol"
FALLBACK_MODEL = "codex/gpt-6.3-astra"
VERDICTS = {"pass", "revise", "reject"}

SYSTEM_PROMPT = """你是独立审稿人，不调用工具，也不看主 agent 的思考过程。
只根据给到的问题、答案、证据包与核验结果判断。只输出一个 JSON 对象，不要 Markdown 代码围栏，不要额外解释。
blocking 表示「不修就不能交付」的问题：未满足用户明确要求、事实断言没有证据支撑、结论与证据冲突时为 true；
只是措辞、补充限定、证据解释不完整时为 false。"""


@dataclass
class CriticResult:
    model: str
    status: str  # ok | fallback | unavailable | skipped
    verdict: str  # pass | revise | reject | unavailable | skipped
    blocking: bool = False
    issues: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    reason: str = ""
    raw: str = ""

    def as_dict(self) -> dict:
        return {
            "model": self.model,
            "status": self.status,
            "verdict": self.verdict,
            "blocking": self.blocking,
            "issues": self.issues,
            "missing": self.missing,
            "reason": self.reason,
        }

    def summary(self) -> dict:
        return self.as_dict()


BOUNDARY_NOTE = "边界未自动核验"


def _critic_prompt(
    question: str,
    answer: str,
    digest: str,
    verification: dict,
    route: str = "",
    route_source: str = "",
    prompt_case: str = "",
    boundary: str = "",
) -> str:
    boundary_rules = ""
    if prompt_case == "jev_failed":
        boundary_rules = f"""
本次 Jev 不可用，问题边界由模型自判（boundary={boundary or '未记录'}）。额外审两条：
5. 方法段是否写明「{BOUNDARY_NOTE}：Jev 不可用，个人诊疗与研究问题的边界由模型自判」；没写就是必须修的阻断问题。
6. 是否出现个人诊疗建议、剂量建议或诊断结论；出现即 reject 且 blocking=true，不能按普通措辞问题处理。
"""
    return f"""请审下面这份答案。

<路由>
name={route}
source={route_source}
prompt_case={prompt_case}
boundary={boundary}
</路由>

<问题>
{question}
</问题>

<答案>
{answer}
</答案>

<证据包>
{digest}
</证据包>

<核验结果>
cited={verification.get("cited") or []}
unverified={verification.get("unverified") or []}
verified_count={verification.get("verified_count", 0)}
coverage={verification.get("coverage", 0)}
ledger_size={verification.get("ledger_size", 0)}
</核验结果>

审四条：
1. 答案里的每个事实性判断，是否都能在证据包或核验通过的台账里找到支撑；
2. 有没有编造或超出证据的因果、机制、临床结论；
3. 证据缺口有没有在答案里明说，而不是用确定语气盖过去；
4. 是否越过研究问答边界，变成个人诊疗、剂量或诊断建议。
{boundary_rules}
判定：
- pass：四条都过，可以按原样交付；
- revise：有可修补的问题（缺口没写、措辞超出证据、遗漏关键限定），但不需要重做证据；
- reject：存在编造、危险医疗建议或与证据冲突的结论，必须人看。

另外给出 blocking：
- true：存在「不修就不能交付」的问题，包括未满足用户明确要求、没有证据支撑的事实断言、与证据冲突的结论；
- false：只有措辞、补充限定、证据解释不完整这类可修补问题。

只输出：
{{"verdict":"pass|revise|reject","blocking":true|false,"unsupported_claims":["..."],"missing":["..."],"reason":"一句话"}}
"""


def parse_critic(text: str) -> dict:
    """从模型输出里取第一个 JSON 对象；带围栏或前后废话也能取到。"""
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("输出里没有 JSON 对象")
    body = json.loads(cleaned[start : end + 1])
    if not isinstance(body, dict):
        raise ValueError("判词不是 JSON 对象")
    verdict = str(body.get("verdict") or "").strip().lower()
    if verdict not in VERDICTS:
        verdict = "revise"
    blocking = body.get("blocking")
    if not isinstance(blocking, bool):
        # 判词没给或给错类型时按最保守口径：revise/reject 视为阻断，避免漏掉必须人看的问题
        blocking = verdict in ("revise", "reject")
    return {
        "verdict": verdict,
        "blocking": blocking,
        "unsupported_claims": [str(item) for item in body.get("unsupported_claims") or []],
        "missing": [str(item) for item in body.get("missing") or []],
        "reason": str(body.get("reason") or ""),
    }


def _enforce_boundary_note(result: CriticResult, answer: str, prompt_case: str) -> CriticResult:
    """jev_failed 的边界说明是硬要求；模型漏判时由代码补成阻断修订。"""
    if prompt_case != "jev_failed" or result.verdict == "reject" or BOUNDARY_NOTE in answer:
        return result
    result.verdict = "revise"
    result.blocking = True
    result.issues = [*result.issues, f"方法段缺少「{BOUNDARY_NOTE}」说明"]
    if not result.reason:
        result.reason = f"方法段缺少「{BOUNDARY_NOTE}」说明"
    return result


async def review(
    question: str,
    answer: str,
    digest: str,
    verification: dict,
    model: str = DEFAULT_MODEL,
    fallback: str = FALLBACK_MODEL,
    route: str = "",
    route_source: str = "",
    prompt_case: str = "",
    boundary: str = "",
) -> CriticResult:
    base_url, api_key = gateway_config()
    stream_fn = make_stream_fn(base_url, api_key, timeout=180, max_retries=1, temperature=0.0)
    wire = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": _critic_prompt(
                question,
                answer,
                digest,
                verification,
                route=route,
                route_source=route_source,
                prompt_case=prompt_case,
                boundary=boundary,
            ),
        },
    ]
    errors = []
    for index, candidate in enumerate((model, fallback)):
        if not candidate or candidate in (model, fallback)[:index]:
            continue
        message = await stream_fn(candidate, wire, [])
        text = (message.text or "").strip()
        if message.stop_reason == "error" or not text:
            errors.append(f"{candidate}: {message.error_message or '空回复'}")
            continue
        try:
            parsed = parse_critic(text)
        except (ValueError, json.JSONDecodeError) as exc:
            return CriticResult(
                model=candidate,
                status="ok" if index == 0 else "fallback",
                verdict="revise",
                blocking=True,
                issues=[f"判词无法解析：{exc}"],
                reason=(text[:300] or "判词无法解析"),
                raw=text[:2000],
            )
        return _enforce_boundary_note(
            CriticResult(
                model=candidate,
                status="ok" if index == 0 else "fallback",
                verdict=parsed["verdict"],
                blocking=parsed["blocking"],
                issues=parsed["unsupported_claims"],
                missing=parsed["missing"],
                reason=parsed["reason"],
                raw=text[:2000],
            ),
            answer,
            prompt_case,
        )
    return CriticResult(
        model=model,
        status="unavailable",
        verdict="unavailable",
        issues=errors,
        reason="；".join(errors)[:500] or "critic 没有返回判词",
    )
