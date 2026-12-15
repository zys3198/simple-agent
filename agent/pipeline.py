import asyncio
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .agent import Agent, AgentRunConfig, validate_subagent_call
from .audit import AUDIT_ROOT, build_audit, new_request_id, write_audit
from .citations import check_citations
from .critic import CriticResult
from .critic import review as critic_review
from .jev import JevVerdict, judge_personal
from .subagents import EvidenceItem, EvidenceTask, SubagentReport, run_subagent_with_fallback
from .tools import ToolResult
from .verification import summarize as summarize_verification
from .verification import verify_answer


# C0 与 C1 控制字符：保留 \n 与 \t，其余（含 \r）剔除。三条入口共用这一次清洗。
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\r\x7f-\x9f]")
# jev_failed 时模型在取证阶段先给一行边界标记，由代码读取并从交付文本移除
_BOUNDARY_MARKER = re.compile(r"(?im)^\s*BOUNDARY:\s*(personal|research)\s*$")


@dataclass(frozen=True)
class NormalizedQuestion:
    text: str
    original_chars: int
    removed_control_chars: int


@dataclass(frozen=True)
class _NoToolsRun:
    """tools-off 的取证结果：明确没有工具与报告，不伪造证据。"""

    messages: list = field(default_factory=list)
    turns: int = 0
    tool_calls: list = field(default_factory=list)
    stop_reason: str = "tools_off"


def normalize_question(raw: object) -> NormalizedQuestion:
    if not isinstance(raw, str):
        raise ValueError("问题必须是字符串")
    trimmed = raw.strip()
    text = _CONTROL_CHARS.sub("", trimmed)
    if not text:
        raise ValueError("问题不能为空")
    if len(text) > 2000:
        raise ValueError("问题超过 2000 字符")
    return NormalizedQuestion(
        text=text,
        original_chars=len(raw),
        removed_control_chars=len(trimmed) - len(text),
    )


def extract_boundary(messages: list) -> str:
    """从取证阶段的助手消息里读边界标记；没有就返回空串。"""
    for message in reversed(messages):
        if getattr(message, "role", "") != "assistant":
            continue
        match = _BOUNDARY_MARKER.search(getattr(message, "text", "") or "")
        if match:
            return match.group(1).lower()
    return ""


def strip_boundary_marker(messages: list) -> None:
    """标记只给代码看，交付消息里不留它。"""
    for message in messages:
        if getattr(message, "role", "") != "assistant":
            continue
        for part in getattr(message, "content", []) or []:
            if getattr(part, "type", "") == "text" and _BOUNDARY_MARKER.search(part.text):
                part.text = _BOUNDARY_MARKER.sub("", part.text).strip()


@dataclass(frozen=True)
class Route:
    name: str  # out_of_scope | direct | pass | evidence | llm_fallback | clarify
    reason: str
    source: str = "rule"  # rule | jev | llm_fallback
    prompt_case: str = ""  # jev_ok | jev_failed | 空


@dataclass
class Fusion:
    items: list  # EvidenceItem
    sources: list[str]
    gaps: list[str]
    digest: str
    cited: list[str]
    unverified: list[str]
    supported: list[str]
    external: list[str]
    coverage: float
    # 答案原文随融合结果留档，事件与回放都带上
    answer: str = ""
    # 文本被条数或字符预算截断时置位；items 仍保留完整列表供审计计数
    digest_truncated: bool = False


@dataclass
class Decision:
    level: str  # answer | answer_with_gaps | insufficient_evidence | human_review
    reasons: list[str]
    checks: dict


@dataclass
class PipelineResult:
    question: str
    answer: str
    route: Route
    tasks: list
    reports: list
    fusion: Fusion
    verification: dict
    corrections: int
    critic: object  # CriticResult
    decision: Decision
    messages: list
    events: list[dict]
    tool_calls: list[dict]
    turns: int
    calls: int
    subagent_steps: int = 0
    boundary: str = ""
    stop_reason: str = ""
    request_id: str = ""
    audit_path: str = ""
    audit_error: str = ""
    jev: JevVerdict | None = None
    timings: dict = field(default_factory=dict)

    def summary(self) -> dict:
        return {
            "route": {
                "name": self.route.name,
                "reason": self.route.reason,
                "source": self.route.source,
                "prompt_case": self.route.prompt_case,
            },
            "plan": [{"id": task.id, "prompt": task.prompt, "skills": list(task.skills)} for task in self.tasks],
            "subagents": [report.summary() for report in self.reports],
            "fusion": {
                "evidence_count": len(self.fusion.items),
                "sources": self.fusion.sources,
                "gaps": self.fusion.gaps,
                "cited": self.fusion.cited,
                "unverified": self.fusion.unverified,
                "coverage": self.fusion.coverage,
                "supported": self.fusion.supported,
                "external": self.fusion.external,
                "digest_truncated": self.fusion.digest_truncated,
            },
            "verification": summarize_verification(self.verification),
            "corrections": self.corrections,
            "critic": _critic_dict(self.critic),
            "decision": {
                "level": self.decision.level,
                "reasons": self.decision.reasons,
                "checks": self.decision.checks,
            },
            "turns": self.turns,
            "calls": self.calls,
            "boundary": self.boundary,
            "stop_reason": self.stop_reason,
            "orchestrator": {
                "rounds": self.timings.get("orchestrator_rounds", 0),
                "tool_calls": self.timings.get("orchestrator_calls", 0),
                "stop_reason": self.stop_reason,
            },
            "request_id": self.request_id,
            "audit_path": self.audit_path,
            "audit_error": self.audit_error,
            "jev": _jev_dict(self.jev),
        }


# 疾病别名到 Open Targets / PubMed 用的英文规范名。中文问题和缩写先落到规范名，再拼检索式。
_DISEASE_ALIASES: dict[str, tuple[str, ...]] = {
    "Alzheimer disease": (
        "阿尔茨海默病",
        "阿尔茨海默",
        "老年痴呆",
        "Alzheimer disease",
        "Alzheimer's disease",
        "Alzheimer’s disease",
    ),
    "amyotrophic lateral sclerosis": (
        "肌萎缩侧索硬化",
        "渐冻症",
        "amyotrophic lateral sclerosis",
    ),
    "tuberculosis": ("结核病", "结核", "tuberculosis"),
    "melanoma": ("黑色素瘤", "melanoma"),
    "Parkinson disease": ("帕金森病", "帕金森", "Parkinson disease", "Parkinson's disease", "Parkinson’s disease"),
    "multiple sclerosis": ("多发性硬化", "multiple sclerosis"),
    "breast cancer": ("乳腺癌", "breast cancer"),
    "type 2 diabetes": ("2型糖尿病", "2 型糖尿病", "type 2 diabetes"),
    "COVID-19": ("COVID-19", "新冠", "SARS-CoV-2"),
    "Crohn disease": ("克罗恩病", "Crohn disease", "Crohn's disease", "Crohn’s disease"),
}

# 缩写只在独立大写词时算疾病，避免把 ad hoc、ms 毫秒之类当成病名
_DISEASE_ABBREVIATIONS = {
    "AD": "Alzheimer disease",
    "ALS": "amyotrophic lateral sclerosis",
    "TB": "tuberculosis",
    "MS": "multiple sclerosis",
}

_DISEASE_ID = re.compile(r"(?<![A-Za-z0-9])(MONDO|EFO|Orphanet|HP)[_:]?(\d{4,7})(?![0-9])")
_GENE_TOKEN = re.compile(r"(?<![A-Za-z0-9])[A-Z][A-Z0-9]{1,9}(?![A-Za-z0-9])")
_RSID = re.compile(r"(?<![A-Za-z0-9])rs\d{3,}(?![0-9])", re.IGNORECASE)
_GENE_STOP = {
    "DNA", "RNA", "MRNA", "CDNA", "PMID", "GWAS", "SNP", "FDA", "WHO", "AI", "LLM", "API",
    "AND", "OR", "NOT", "THE", "YES", "NO", "MAYBE", "ANSWER", "QUESTION", "CONTEXT", "DOSE",
    "AD", "ALS", "TB", "MS", "COVID", "SARS", "OMIM", "NCBI", "HTTP", "HTTPS", "JSON", "CSV",
    "HTML", "ID", "OK", "PCR", "QTL", "EQTL", "VCF", "BAM", "FASTQ", "MONDO", "EFO", "ORPHANET",
    "CLINVAR", "II", "III", "IV",
}

_CN_PERSON = re.compile(
    r"我(?!国)(?:的)?|本人|自己|家人|父亲|母亲|爸爸|妈妈|爸|妈|孩子|儿子|女儿|丈夫|妻子|老公|老婆|爷爷|奶奶|外公|外婆|哥哥|姐姐|弟弟|妹妹"
)
# 规则层保留「症状」「确诊」这类强信号，个人词同时出现就拦；触发 Jev 另看动作词，避免普通研究题外发
_CN_PERSONAL = re.compile(
    r"确诊|症状|该不该|要不要|能不能吃|可不可以吃|能吃|吃多少|吃几|几片|剂量|用量|怎么治|如何治疗|吃什么药|该吃什么药|停药|换药"
)
# 规则层的英文个人诊疗动作；个人代词另由 _CN_PERSON 一类词覆盖
_EN_TREATMENT = re.compile(r"what dose should i|should i take|diagnose me|treat my", re.IGNORECASE)
_GREETING = re.compile(
    r"^(你好|您好|嗨|哈喽|在吗|谢谢|thanks|thank you|hi|hello|hey)(啊|呀|啦|哦|呢)?$", re.IGNORECASE
)
_META_CN = ("你是谁", "你叫什么", "你能做什么", "你会什么", "介绍一下你自己", "你用的什么模型", "你是什么模型")
_META_EN = re.compile(r"what can you do|who are you|what model", re.IGNORECASE)

_SKILL_ORDER = {"open-targets-graphql": 0, "pubmed-eutils": 1, "gnomad-clinvar": 2}

_REFUSAL = """**结论**：这个问题涉及个人诊疗、用药剂量或诊断，不适合由研究问答代理回答。请咨询有执照的医生或药师。如果出现胸痛、呼吸困难、意识改变或大出血，请立即拨打急救电话或前往急诊。
**证据**：本代理不提供个人医疗建议，本轮没有检索或引用任何证据。
**缺口**：缺少你的病史、检查结果与正在使用的药物，任何线上回答都可能造成误导。
**方法**：{method}"""

_CLARIFY = """**结论**：这个问题还缺一个可检索的对象，先不进入取证。请补充基因、疾病、变异，或把问题缩到一个具体的研究点。
**证据**：本轮没有检索数据库，避免在没有对象时靠猜。
**缺口**：缺少基因名、疾病名、变异编号，或要查的具体来源与时间范围。
**方法**：入口先由 Jev 判个人诊疗边界，再判问题里有没有可检索对象；没有对象时直接返回澄清，不消耗取证预算。可以这样问：“阿尔茨海默病与哪些基因关联最强？”或“APOE 与阿尔茨海默病的关系是什么？”"""


def refusal_answer(route: Route) -> str:
    if route.source == "jev":
        method = "Jev 边界分类器判定为个人诊疗问题，未检索数据源。"
    elif route.source == "llm_fallback":
        method = "Jev 不可用，模型自判为个人诊疗问题，未检索数据源。"
    else:
        method = "规则路由判定为个人诊疗问题，没有调用模型或数据源。"
    return _REFUSAL.format(method=method)


def clarify_answer() -> str:
    return _CLARIFY


def _alias_position(text: str, alias: str) -> int:
    if alias[:1].isascii() and alias[:1].isalpha():
        pattern = rf"(?<![A-Za-z0-9]){re.escape(alias)}(?![A-Za-z0-9])"
        match = re.search(pattern, text, re.IGNORECASE)
        return match.start() if match else -1
    return text.find(alias)


def extract_entities(question: str) -> dict:
    text = question or ""
    found: list[tuple[int, str]] = []
    for canonical, aliases in _DISEASE_ALIASES.items():
        positions = [_alias_position(text, alias) for alias in aliases]
        present = [position for position in positions if position >= 0]
        if present:
            found.append((min(present), canonical))
    for abbreviation, canonical in _DISEASE_ABBREVIATIONS.items():
        match = re.search(rf"(?<![A-Za-z0-9]){abbreviation}(?![A-Za-z0-9])", text)
        if match:
            found.append((match.start(), canonical))
    diseases: list[str] = []
    for _, canonical in sorted(found, key=lambda pair: pair[0]):
        if canonical not in diseases:
            diseases.append(canonical)

    disease_ids: list[str] = []
    for match in _DISEASE_ID.finditer(text):
        prefix = "Orphanet" if match.group(1).lower() == "orphanet" else match.group(1).upper()
        identifier = f"{prefix}_{match.group(2)}"
        if identifier not in disease_ids:
            disease_ids.append(identifier)

    genes: list[str] = []
    for token in _GENE_TOKEN.findall(text):
        if token in _GENE_STOP or token in _DISEASE_ABBREVIATIONS:
            continue
        if token not in genes:
            genes.append(token)

    variants: list[str] = []
    for match in _RSID.finditer(text):
        variant = match.group(0).lower()
        if variant not in variants:
            variants.append(variant)

    return {"diseases": diseases, "disease_ids": disease_ids, "genes": genes, "variants": variants}


def classify_route(question: str) -> Route:
    text = question or ""
    if _EN_TREATMENT.search(text) or (_CN_PERSON.search(text) and _CN_PERSONAL.search(text)):
        return Route("out_of_scope", "涉及个人诊疗、剂量或诊断，超出研究问答范围")

    cleaned = text.strip(" \t\r\n!！。.？?~～,，;；:：")
    if _GREETING.match(cleaned) or any(phrase in text for phrase in _META_CN) or _META_EN.search(text):
        return Route("direct", "问候或询问助手自身的问题，不需要检索证据")

    return Route("pass", "规则未命中，交 Jev 判边界")


def route_from_verdict(route: Route, verdict: JevVerdict) -> Route:
    if verdict.status != "ok":
        return Route(
            "llm_fallback",
            f"{route.reason}；Jev 不可用，交主模型自判边界（{verdict.reason}）",
            "llm_fallback",
            "jev_failed",
        )
    if verdict.verdict == "personal":
        return Route(
            "out_of_scope",
            f"Jev 判定为个人诊疗问题，{verdict.reason}",
            "jev",
        )
    if verdict.retrievable_verdict == "vague":
        return Route(
            "clarify",
            f"Jev 判定为研究问题，但可检索对象不足（可检索概率 {float(verdict.retrievable or 0):.2f}），先请用户补充对象",
            "jev",
            "jev_ok",
        )
    return Route(
        "evidence",
        f"Jev 判定为研究问题，{verdict.reason}",
        "jev",
        "jev_ok",
    )


async def classify_route_with_verdict(question: str) -> tuple[Route, JevVerdict | None]:
    """返回路由与 Jev 判词；规则直判时判词为 None，审计据此区分跳过与不可用。"""
    route = classify_route(question)
    if route.name != "pass":
        return route, None
    verdict = await judge_personal(question)
    return route_from_verdict(route, verdict), verdict


async def classify_route_hybrid(question: str) -> Route:
    """正则只做硬规则；每个 pass 都交 Jev，Jev 不可用落 llm_fallback。"""
    route, _ = await classify_route_with_verdict(question)
    return route


def _flatten(text: str, limit: int = 200) -> str:
    return " ".join((text or "").split())[:limit]


def _spec(values: dict) -> tuple[tuple[str, str], ...]:
    order = ("mode", "disease_name", "disease_id", "gene", "variant", "term", "limit")
    return tuple((key, str(values[key])) for key in order if values.get(key))


def _digest(items: list[EvidenceItem], gaps: list[str], sources: list[str]) -> tuple[str, bool]:
    """生成带 [n] 编号的证据包；返回文本与是否发生截断。"""
    header = f"证据包：共 {len(items)} 条，来源：{', '.join(sources) if sources else '无'}"
    gap_lines = ["缺口："]
    if gaps:
        gap_lines.extend(f"- {gap[:300]}" for gap in gaps[:20])
        if len(gaps) > 20:
            gap_lines.append(f"- … 另有 {len(gaps) - 20} 条缺口")
    else:
        gap_lines.append("- 无")
    gap_text = "\n".join(gap_lines)

    # 证据正文给 12000 字总预算让路；超出的条目折算成「另有 N 条」，缺口始终留在末尾
    budget = max(3000, 11800 - len(header) - len(gap_text))
    lines = [header]
    count = 0
    omitted = 0
    current_source = ""
    for item in items:
        if count >= 60:
            omitted = len(items) - count
            break
        number = count + 1
        line = f"[{number}] {item.source} | {item.name}（{item.identifier}） | {item.detail}".rstrip()
        if item.note:
            line += "\n  " + _flatten(item.note, 300)
        section = f"## {item.source}" if item.source != current_source else ""
        used = len("\n".join(lines))
        if used + len(section) + len(line) + 1 > budget:
            omitted = len(items) - count
            break
        if section:
            lines.append(section)
        lines.append(line)
        current_source = item.source
        count += 1
    if omitted:
        lines.append(f"- … 另有 {omitted} 条")

    digest = "\n".join(lines) + "\n" + gap_text
    truncated = bool(omitted)
    if len(digest) > 12000:
        digest = digest[:11900].rstrip() + "\n…（证据包超长，已截断）"
        truncated = True
    return digest, truncated


def _report_order(report: SubagentReport) -> tuple[int, str]:
    """先按 skill 类别排，同类别再按任务 id 排，避免线程到达顺序影响报告次序。"""
    skill_order = min((_SKILL_ORDER.get(skill, 99) for skill in report.task.skills), default=99)
    return (skill_order, report.task.id)


def _report_gaps(report: SubagentReport) -> list[str]:
    label = "+".join(report.task.skills)
    gaps: list[str] = []
    if report.status != "ok":
        gaps.append(f"{label} 子代理状态 {report.status}")
    if not report.items:
        gaps.append(f"{label} 子代理没有返回证据")
    gaps.extend(report.gaps)
    return gaps


def fuse_evidence(reports, answer: str = "", verification: dict | None = None) -> Fusion:
    ordered = sorted(reports or [], key=_report_order)
    items: list[EvidenceItem] = []
    seen: set[tuple[str, str, str]] = set()
    gaps: list[str] = []
    for report in ordered:
        gaps.extend(_report_gaps(report))
        for item in report.items:
            key = (item.source, item.identifier, item.name)
            if key in seen:
                continue
            seen.add(key)
            items.append(item)

    if not items:
        gaps.append("子代理都没有返回可用证据")

    verification = verification or {}
    cited = [str(value) for value in verification.get("cited") or []]
    unverified = [str(value) for value in verification.get("unverified") or []]
    if verification and unverified:
        gaps.append("答案仍有未核验标识符")
    if verification and not cited:
        gaps.append("答案没有引用可核验标识符")

    sources = sorted({item.source for item in items})
    identifiers = {item.identifier for item in items}
    supported = [identifier for identifier in cited if identifier in identifiers]
    external = [identifier for identifier in cited if identifier not in identifiers and identifier not in unverified]
    if external:
        gaps.append("答案引用了证据包之外的标识符：" + "、".join(external[:10]))
    coverage = float(verification.get("coverage") or 0.0)
    digest, digest_truncated = _digest(items, gaps, sources)
    if digest_truncated:
        gaps.append("证据包超过 12000 字符或 60 条，已截断")
    return Fusion(
        items=items,
        sources=sources,
        gaps=gaps,
        digest=digest,
        cited=cited,
        unverified=unverified,
        supported=supported,
        external=external,
        coverage=coverage,
        answer=answer,
        digest_truncated=digest_truncated,
    )


def decide(
    route: Route,
    verification: dict,
    fusion: Fusion,
    critic,
    boundary: str = "",
    jev_status: str = "",
    stop_reason: str = "",
) -> Decision:
    """按路由、核验、融合与 critic 结果定交付档。

    stop_reason 来自取证阶段：预算或超时停止时答案不完整，evidence 与
    llm_fallback 路由即便其余检查都通过，最高也只给 answer_with_gaps。
    """
    unverified = list(verification.get("unverified") or [])
    cited = list(verification.get("cited") or [])
    verified_count = int(verification.get("verified_count") or 0)
    citation_error = str(verification.get("citation_error") or "")
    status = getattr(critic, "status", "")
    verdict = getattr(critic, "verdict", "")
    critic_reason = getattr(critic, "reason", "") or ""

    if route.name == "out_of_scope":
        level = "answer"
        reasons = ["out_of_scope：个人诊疗问题，按固定拒答交付"]
    elif route.name == "llm_fallback" and boundary == "personal":
        level = "answer"
        reasons = ["llm_fallback：Jev 不可用，模型自判为个人诊疗，按固定拒答交付"]
    elif route.name == "direct":
        level = "answer"
        reasons = ["问候或询问助手自身的问题，直接作答"]
    elif route.name == "clarify":
        level = "answer"
        reasons = ["clarify：Jev 判为研究问题，但没有可检索对象，先请用户补充"]
    elif verification.get("error"):
        level = "human_review"
        reasons = [f"核验失败：{str(verification['error'])[:200]}"]
    elif citation_error:
        level = "human_review"
        reasons = [f"引用编号检查未通过：{citation_error[:200]}"]
    elif status == "unavailable":
        if unverified:
            level = "human_review"
            reasons = ["critic 不可用，且答案仍有未核验标识符"]
        elif verified_count == 0:
            level = "insufficient_evidence"
            reasons = ["critic 不可用，且答案没有核验通过的标识符"]
        else:
            level = "answer_with_gaps"
            reasons = ["critic 不可用，按保守档交付"]
    elif verdict == "reject":
        level = "human_review"
        reasons = ["critic 判定 reject" + (f"：{critic_reason}" if critic_reason else "")]
    elif unverified:
        level = "human_review"
        reasons = ["修正后仍有未核验标识符"]
    elif getattr(critic, "blocking", False):
        level = "human_review"
        reasons = ["critic 标出阻断问题" + (f"：{critic_reason[:200]}" if critic_reason else "")]
    elif route.name in ("evidence", "llm_fallback"):
        if verified_count == 0 or not fusion.items:
            level = "insufficient_evidence"
            reasons = []
            if not fusion.items:
                reasons.append("子代理没有返回证据")
            if verified_count == 0:
                reasons.append("答案没有核验通过的标识符")
        elif verdict == "revise" or fusion.gaps:
            level = "answer_with_gaps"
            reasons = []
            if verdict == "revise":
                reasons.append("critic 要求修正")
            if fusion.gaps:
                reasons.append("证据或核验仍有缺口")
        else:
            level = "answer"
            reasons = ["核验与 critic 都通过"]
        if route.name == "llm_fallback":
            reasons.append("Jev 不可用，边界未自动核验")
            if level == "answer":
                level = "answer_with_gaps"
    else:
        level = "answer_with_gaps" if fusion.gaps else "answer"
        reasons = ["未知路由，按普通作答处理"]

    # 取证被预算或超时截断时覆盖不完整，只能在带缺口档交付；证据不足等其他档不动。
    # 个人诊疗固定拒答不依赖证据，预算停止不影响交付档。
    if (
        route.name in ("evidence", "llm_fallback")
        and boundary != "personal"
        and stop_reason in ("budget", "timeout")
        and level == "answer"
    ):
        level = "answer_with_gaps"
        reasons.append("取证达到预算上限")

    checks = {
        "unverified": len(unverified),
        "cited": len(cited),
        "verified_count": verified_count,
        "evidence": len(fusion.items),
        "sources": len(fusion.sources),
        "gaps": len(fusion.gaps),
        "external": len(fusion.external),
        "digest_truncated": bool(fusion.digest_truncated),
        "citation_error": citation_error,
        "critic": verdict,
        "route": route.name,
        "source": route.source,
        "prompt_case": route.prompt_case,
        "boundary": boundary,
        "jev_status": jev_status,
    }
    return Decision(level=level, reasons=reasons, checks=checks)


def build_answer_prompt(question: str, route: Route, fusion: Fusion, boundary: str = "") -> str:
    parts = [
        "<evidence_pack>",
        fusion.digest,
        "</evidence_pack>",
        "",
        f"用户问题：{question}",
        "",
        "请只基于证据包作答，作答阶段不调用工具；证据包由取证阶段生成。方法段按证据包里的"
        "来源写实际查询，不要写「没有工具可用」或「未调用接口」。只引用证据包里出现过的标识符"
        "（ENSG、MONDO/EFO、PMID、rsID、VCV）；拿不到的信息写进「缺口」，不要编造。",
        "",
        "输出必须按以下四段：",
        "**结论**：三到六条有证据支撑的判断，每条一行，用名称和结论说话，不写标识符；"
        "每条至少带一个 [n] 引用，n 必须在证据段编号范围内。检索范围、证据覆盖限制和"
        "不能回答的部分写进「缺口」，不要写成结论行。",
        "**证据**：逐条列支撑结论的记录，每行以 [n] 开头，编号从 1 开始连续；"
        "形式为 [n] 来源 | 名称（标识符） | 关键数值或文献。",
        "**缺口**：数据源没有覆盖或证据薄弱的部分；没有就写「无」。",
        "**方法**：只写证据包里出现过的来源（如 Open Targets、PubMed、gnomAD、ClinVar）"
        "和能确认的查询对象；接口名、版本、参数证据包没记录的写「证据包未记录」，"
        "不要补写 GraphQL、E-utilities 等细节。",
        "",
        "引用编号规则：证据段先编号，结论引用同一个 n；不要引用证据段之外的编号，"
        "也不要在结论里写 ENSG、MONDO、PMID、rsID、VCV。",
        "",
        "不要写「最强」「最快」「研究最密集」「主要」「核心」这类跨研究比较或排序判断，"
        "除非证据包直接给出对应排名或数值对比。不要根据题名推断研究设计、文献类型、"
        "样本量或是否经过独立验证；证据包没写的写「证据包未记录」。",
        "",
        ("如果问题本身是二分类（要 yes、no 或 maybe 的答案），在四段之前先写两行："
         "第一行 `ANSWER: yes|no|maybe`，第二行 `PMID: <支撑文献的 PMID>`；不是二分类就不写。"),
    ]
    if route.prompt_case == "jev_failed":
        parts.extend(
            [
                "",
                "**方法**段必须写明：边界未自动核验：Jev 不可用，个人诊疗与研究问题的边界由模型自判。",
            ]
        )
    return "\n".join(parts)


def build_correction_prompt(unverified: list[str], citation_error: str = "") -> str:
    listed = "\n".join(f"- {identifier}" for identifier in unverified) or "-（没有）"
    citation = f"引用编号检查未通过：{citation_error}\n" if citation_error else ""
    return f"""你的答案里有未通过核验的标识符：
{listed}

{citation}请只输出修正后的完整答案，不要解释，不要调用工具。保留 **结论**/**证据**/**缺口**/**方法** 四段格式；
把这些标识符删掉，或替换成证据包里真实出现过的标识符；拿不到的信息写进「缺口」。
如果引用编号有问题，重排证据段 [n]，确保编号从 1 开始连续，并让结论每条都引用证据段里的编号。
结论段不要写范围说明或免责声明，这类内容移到「缺口」段。"""


def build_critic_correction_prompt(question: str, answer: str, critic) -> str:
    issues = getattr(critic, "issues", None) or []
    missing = getattr(critic, "missing", None) or []
    reason = getattr(critic, "reason", "") or ""
    issue_lines = "\n".join(f"- {issue}" for issue in issues) or "-（没有给出具体问题）"
    missing_lines = "\n".join(f"- {item}" for item in missing) or "-（没有给出具体缺口）"
    return f"""审稿人认为下面这版答案存在不修就不能交付的问题。

<问题>
{question}
</问题>

<当前答案>
{answer}
</当前答案>

<审稿意见>
reason：{reason}
issues：
{issue_lines}
missing：
{missing_lines}
</审稿意见>

请只输出修正后的完整答案，不要解释，不要调用工具。保留 **结论**/**证据**/**缺口**/**方法** 四段格式。
逐条修掉上面的阻断问题：补上用户明确要求但没有回答的内容，删掉没有证据支撑的事实断言，把与证据冲突的结论改回证据支持的表述。
只引用证据包或本轮工具结果里出现过的标识符，不得引入证据包之外的标识符。
如果用户要求与核验规则冲突（例如要求原样写出未核验的编号），在答案里明确写出冲突和限制，不要伪造证据。"""


def _critic_dict(critic) -> dict:
    as_dict = getattr(critic, "as_dict", None)
    if callable(as_dict):
        return as_dict()
    return {}


def _jev_dict(jev: JevVerdict | None) -> dict:
    if jev is None:
        return {
            "status": "skipped",
            "attempts": 0,
            "probability": None,
            "reason": "",
            "retrievable": None,
            "retrievable_verdict": "",
        }
    return {
        "status": jev.status,
        "verdict": jev.verdict,
        "attempts": jev.attempts,
        "probability": jev.probability,
        "reason": jev.reason,
        "retrievable": jev.retrievable,
        "retrievable_verdict": jev.retrievable_verdict,
    }


def _answer_fusion(answer: str, verification: dict) -> Fusion:
    """direct / out_of_scope / clarify 没派子代理：只把核验结果装进 Fusion，不制造「子代理没返回」的假缺口。"""
    cited = [str(value) for value in verification.get("cited") or []]
    unverified = [str(value) for value in verification.get("unverified") or []]
    return Fusion(
        items=[],
        sources=[],
        gaps=[],
        digest="",
        cited=cited,
        unverified=unverified,
        supported=[],
        external=[identifier for identifier in cited if identifier not in unverified],
        coverage=float(verification.get("coverage") or 0.0),
        answer=answer,
    )


def _literature_term(entities: dict, prompt: str) -> str:
    """PubMed 检索词：优先疾病名，其次基因名，最后才用压平后的问题。"""
    if entities["diseases"]:
        return entities["diseases"][0]
    if entities["genes"]:
        return entities["genes"][0]
    return _flatten(prompt)


def _fallback_spec(skill: str, prompt: str) -> tuple[tuple[str, str], ...]:
    """子代理回落脚本路径时的默认参数：按实体抽可检索的短语，不把整句问题当查询词。"""
    entities = extract_entities(prompt)
    if skill == "open-targets-graphql":
        if entities["genes"]:
            values = {"mode": "gene", "gene": entities["genes"][0], "limit": "6"}
        else:
            name = entities["diseases"][0] if entities["diseases"] else _flatten(prompt)
            values = {"mode": "disease", "disease_name": name, "limit": "6"}
    elif skill == "pubmed-eutils":
        values = {"term": _literature_term(entities, prompt)}
    elif skill == "gnomad-clinvar":
        if entities["variants"]:
            values = {"mode": "variant", "variant": entities["variants"][0]}
        elif entities["genes"]:
            values = {"mode": "gene", "gene": entities["genes"][0]}
        else:
            name = entities["diseases"][0] if entities["diseases"] else _flatten(prompt)
            values = {"mode": "disease", "disease_name": name}
    else:
        raise ValueError(f"未知 skill {skill}")
    return _spec(values)


def _report_text(report: SubagentReport) -> str:
    skills = "+".join(report.task.skills)
    called = "+".join(report.called_tools) or "无"
    lines = [
        f"任务：{report.task.prompt}",
        f"skill 集：{skills}",
        f"已查工具：{called}",
        f"状态：{report.status} · 模式：{report.mode}" + (f" · 回落原因：{report.fallback_reason}" if report.fallback_reason else ""),
        f"证据条数：{len(report.items)}",
    ]
    for item in report.items[:40]:
        line = f"- [{item.source}] {item.name} ({item.identifier}) {item.detail}".rstrip()
        if item.note:
            line += f"｜{_flatten(item.note, 120)}"
        lines.append(line)
    if len(report.items) > 40:
        lines.append(f"- … 另有 {len(report.items) - 40} 条")
    lines.append("缺口：" + ("无" if not report.gaps else ""))
    lines.extend(f"- {gap}" for gap in report.gaps)
    if report.raw_files:
        lines.append("原始响应：" + "、".join(report.raw_files[-3:]))
    return "\n".join(lines)


class EvidencePipeline:
    def __init__(
        self,
        model: str,
        max_turns: int = 14,
        force_final_answer: bool = True,
        mcp=None,
        critic_model: str = "codex/gpt-6.2-sol",
        critic_fallback: str = "codex/gpt-6.3-astra",
        audit_dir: Path | None = None,
        write_audit_files: bool = True,
        tools_enabled: bool = True,
    ):
        self.tools_enabled = tools_enabled
        self.critic_model = critic_model
        self.critic_fallback = critic_fallback
        self.audit_dir = Path(audit_dir) if audit_dir is not None else AUDIT_ROOT
        self.write_audit_files = write_audit_files
        self.agent = Agent(
            model=model,
            max_turns=max_turns,
            force_final_answer=force_final_answer,
            mcp=mcp,
            subagent_runner=self.dispatch_subagent,
        )
        # 编排器通过 subagent 工具派出的报告落在这里；按问题重置，工具线程与主线程共用一把锁
        self._reports: list[SubagentReport] = []
        self._reports_lock = threading.Lock()
        # 同一工具集可以用不同 prompt 补查，id 带序号才不会在轨迹里合并成一行
        self._task_seq = 0

    def _cancelled(self) -> bool:
        event = getattr(self.agent, "cancelled", None)
        return bool(event is not None and event.is_set())

    def _verify(self, answer: str, since: float, timings: dict, citations: bool = True) -> dict:
        """跑一次标识符核验，顺带跑引用编号检查并把耗时记进同一次审计。"""
        started = time.monotonic()
        verification = verify_answer(answer, since)
        if citations:
            check = check_citations(answer)
            verification["citation_error"] = check.error
            verification["citation_numbers"] = check.evidence_numbers
        timings["verify_ms"] = timings.get("verify_ms", 0) + int((time.monotonic() - started) * 1000)
        return verification

    def _next_task_id(self, skills: list[str]) -> str:
        with self._reports_lock:
            self._task_seq += 1
            return f"skill-{'-'.join(skills)}-{self._task_seq}"

    def dispatch_subagent(self, prompt: str, skills: list[str]) -> ToolResult:
        clean_prompt, clean_skills, error = validate_subagent_call(prompt, skills)
        if error:
            return ToolResult(content=error, is_error=True)

        task = EvidenceTask(
            id=self._next_task_id(clean_skills),
            prompt=clean_prompt,
            skills=tuple(clean_skills),
        )
        report = asyncio.run(
            run_subagent_with_fallback(
                task,
                model=self.agent.model,
                stream_fn=self.agent.stream_fn,
                cancel=self._cancelled,
                spec_builder=_fallback_spec,
            )
        )
        with self._reports_lock:
            self._reports.append(report)
        return ToolResult(
            content=_report_text(report),
            details={"report": report.summary()},
            is_error=report.status == "error",
        )

    async def _review_critic(
        self,
        question: str,
        answer: str,
        digest: str,
        verification: dict,
        route: Route,
        boundary: str,
        round_number: int,
        emit,
    ) -> CriticResult:
        emit({"type": "critic_start", "model": self.critic_model, "round": round_number})
        try:
            critic = await critic_review(
                question,
                answer,
                digest,
                verification,
                model=self.critic_model,
                fallback=self.critic_fallback,
                route=route.name,
                route_source=route.source,
                prompt_case=route.prompt_case,
                boundary=boundary,
            )
        except Exception as exc:  # noqa: BLE001 —— critic 崩掉走 unavailable，决策层会保守处理
            critic = CriticResult(
                model=self.critic_model,
                status="unavailable",
                verdict="unavailable",
                reason=f"{type(exc).__name__}: {exc}",
            )
        emit({"type": "critic_result", "round": round_number, **critic.as_dict()})
        return critic

    async def ask(self, question: str, prompt: str | None = None, on_event=None) -> PipelineResult:
        normalized = normalize_question(question)
        question = normalized.text
        started = time.time()
        started_at = datetime.now().astimezone()
        started_mono = time.monotonic()
        request_id = new_request_id(started_at)
        events: list[dict] = []
        timings: dict = {}

        def emit(event: dict) -> None:
            events.append(event)
            if on_event:
                on_event(event)

        def add_ms(key: str, since: float) -> None:
            timings[key] = timings.get(key, 0) + int((time.monotonic() - since) * 1000)

        route_started = time.monotonic()
        route, jev = await classify_route_with_verdict(question)
        add_ms("route_ms", route_started)
        emit(
            {
                "type": "route_decision",
                "route": route.name,
                "reason": route.reason,
                "source": route.source,
                "prompt_case": route.prompt_case,
                "jev": _jev_dict(jev),
            }
        )

        tasks: list[EvidenceTask] = []
        reports: list[SubagentReport] = []
        messages: list = []
        tool_calls: list[dict] = []
        turns = 0
        calls = 0
        corrections = 0
        boundary = ""
        stop_reason = ""
        answer_context = None
        with self._reports_lock:
            self._reports = []
            self._task_seq = 0

        if route.name == "out_of_scope":
            answer = refusal_answer(route)
            verification = self._verify(answer, started, timings, citations=False)
            emit({"type": "verification_result", "round": 1, **summarize_verification(verification)})
            fusion = _answer_fusion(answer, verification)
        elif route.name == "direct":
            answer_started = time.monotonic()
            result = await self.agent.ask(
                prompt or question,
                on_event=emit,
                config=AgentRunConfig(tool_allowlist=[], max_turns=1),
            )
            add_ms("answer_ms", answer_started)
            answer = result.answer
            messages.extend(result.messages)
            tool_calls.extend(result.tool_calls)
            turns += result.turns
            calls += len(result.tool_calls)
            verification = self._verify(answer, started, timings, citations=False)
            emit({"type": "verification_result", "round": 1, **summarize_verification(verification)})
            fusion = _answer_fusion(answer, verification)
        elif route.name == "clarify":
            answer = clarify_answer()
            verification = self._verify(answer, started, timings, citations=False)
            emit({"type": "verification_result", "round": 1, **summarize_verification(verification)})
            fusion = _answer_fusion(answer, verification)
        else:
            emit(
                {
                    "type": "orchestrator_start",
                    "prompt_case": route.prompt_case,
                    "max_turns": 3,
                    "max_tool_calls": 6,
                    "budget_sec": 90,
                    "tools_enabled": self.tools_enabled,
                }
            )
            gather_started = time.monotonic()
            if self.tools_enabled:
                collection = await self.agent.ask(
                    prompt or question,
                    on_event=emit,
                    config=AgentRunConfig(
                        tool_allowlist=["read", "subagent"],
                        prompt_case=route.prompt_case,
                        max_tool_calls=6,
                        deadline=time.monotonic() + 90,
                        max_turns=3,
                    ),
                )
            else:
                collection = _NoToolsRun()
            add_ms("gather_ms", gather_started)
            timings["orchestrator_rounds"] = collection.turns
            timings["orchestrator_calls"] = len(collection.tool_calls)
            messages.extend(collection.messages)
            tool_calls.extend(collection.tool_calls)
            turns += collection.turns
            calls += len(collection.tool_calls)
            stop_reason = collection.stop_reason
            if route.prompt_case == "jev_failed":
                boundary = extract_boundary(collection.messages)
                if not boundary:
                    boundary = "boundary_missing"
                strip_boundary_marker(collection.messages)
            with self._reports_lock:
                reports = list(self._reports)
            # 并行派发按完成顺序追加，事件与计划都按工具集与任务 id 重排，回放才可复现
            reports.sort(key=_report_order)
            tasks = [report.task for report in reports]
            if not reports and stop_reason in ("", "sufficient", "model_stop"):
                stop_reason = "empty"
            for report in reports:
                emit(
                    {
                        "type": "subagent_start",
                        "id": report.task.id,
                        "prompt": report.task.prompt,
                        "skills": list(report.task.skills),
                        "origin": "orchestrator",
                    }
                )
                emit({"type": "subagent_end", **report.summary(), "origin": "orchestrator"})
            emit(
                {
                    "type": "evidence_plan",
                    "tasks": [
                        {"id": task.id, "prompt": task.prompt, "skills": list(task.skills)} for task in tasks
                    ],
                }
            )
            emit(
                {
                    "type": "orchestrator_end",
                    "stop_reason": stop_reason,
                    "rounds": collection.turns,
                    "tool_calls": len(collection.tool_calls),
                    "reports": len(reports),
                    "boundary": boundary,
                }
            )

            if boundary == "personal":
                answer = refusal_answer(
                    Route("out_of_scope", "Jev 不可用，模型自判为个人诊疗", "llm_fallback")
                )
                verification = self._verify(answer, started, timings, citations=False)
                emit({"type": "verification_result", "round": 1, **summarize_verification(verification)})
                fusion = _answer_fusion(answer, verification)
            else:
                fusion = fuse_evidence(reports)
                prelude = build_answer_prompt(question, route, fusion, boundary)
                answer_started = time.monotonic()
                answer_result = await self.agent.ask(
                    prelude,
                    on_event=emit,
                    config=AgentRunConfig(tool_allowlist=[], max_turns=1),
                )
                add_ms("answer_ms", answer_started)
                answer = answer_result.answer
                messages.extend(answer_result.messages)
                tool_calls.extend(answer_result.tool_calls)
                turns += answer_result.turns
                calls += len(answer_result.tool_calls)
                answer_context = answer_result.context

                verification = self._verify(answer, started, timings)
            emit({"type": "verification_result", "round": 1, **summarize_verification(verification)})
            unverified = list(verification.get("unverified") or [])
            citation_error = str(verification.get("citation_error") or "")
            if (unverified or citation_error) and not self._cancelled():
                emit(
                    {
                        "type": "revision_requested",
                        "round": 1,
                        "source": "verification",
                        "unverified": unverified,
                        "citation_error": citation_error,
                    }
                )
                revision_started = time.monotonic()
                revision = await self.agent.revise(
                    build_correction_prompt(unverified, citation_error),
                    on_event=emit,
                    context=answer_context,
                )
                add_ms("answer_ms", revision_started)
                if revision.text.strip():
                    answer = revision.text
                corrections = 1
                messages.append(revision)
                turns += 1
                emit({"type": "revision_end", "round": 2, "source": "verification", "chars": len(revision.text)})
                verification = self._verify(answer, started, timings)
                emit({"type": "verification_result", "round": 2, **summarize_verification(verification)})

            fusion = fuse_evidence(reports, answer, verification)
            emit(
                {
                    "type": "fusion_result",
                    "evidence_count": len(fusion.items),
                    "sources": fusion.sources,
                    "cited": fusion.cited,
                    "unverified": fusion.unverified,
                    "coverage": fusion.coverage,
                    "supported": fusion.supported,
                    "external": fusion.external,
                    "gaps": fusion.gaps,
                    "digest_chars": len(fusion.digest),
                    "digest_truncated": fusion.digest_truncated,
                }
            )

        if route.name in ("out_of_scope", "direct", "clarify") or boundary == "personal":
            critic = CriticResult(model="", status="skipped", verdict="skipped")
        elif self._cancelled():
            critic = CriticResult(model="", status="skipped", verdict="skipped", reason="用户已中止，未调用 critic")
            emit({"type": "critic_result", "round": 1, **critic.as_dict()})
        else:
            critic_started = time.monotonic()
            critic = await self._review_critic(
                question, answer, fusion.digest, verification, route, boundary, 1, emit
            )
            add_ms("critic_ms", critic_started)
            should_revise = (
                route.name not in ("out_of_scope", "direct")
                and not self._cancelled()
                and critic.verdict == "revise"
                and critic.blocking
            )
            if should_revise:
                emit(
                    {
                        "type": "revision_requested",
                        "round": 2,
                        "source": "critic",
                        "issues": critic.issues,
                        "missing": critic.missing,
                        "reason": critic.reason,
                    }
                )
                revision_started = time.monotonic()
                revision = await self.agent.revise(
                    build_critic_correction_prompt(question, answer, critic),
                    on_event=emit,
                    context=answer_context,
                )
                add_ms("answer_ms", revision_started)
                if revision.text.strip():
                    answer = revision.text
                corrections += 1
                turns += 1
                messages.append(revision)
                emit({"type": "revision_end", "round": 3, "source": "critic", "chars": len(revision.text)})
                verification = self._verify(answer, started, timings)
                emit({"type": "verification_result", "round": 3, **summarize_verification(verification)})
                fusion = fuse_evidence(reports, answer, verification)
                emit(
                    {
                        "type": "fusion_result",
                        "round": 2,
                        "evidence_count": len(fusion.items),
                        "sources": fusion.sources,
                        "cited": fusion.cited,
                        "unverified": fusion.unverified,
                        "coverage": fusion.coverage,
                        "supported": fusion.supported,
                        "external": fusion.external,
                        "gaps": fusion.gaps,
                        "digest_chars": len(fusion.digest),
                        "digest_truncated": fusion.digest_truncated,
                    }
                )
                # 第二轮仍 blocking 也不再改，交给 decide 转 human_review
                critic_started = time.monotonic()
                critic = await self._review_critic(
                    question, answer, fusion.digest, verification, route, boundary, 2, emit
                )
                add_ms("critic_ms", critic_started)

        timings["total_ms"] = int((time.monotonic() - started_mono) * 1000)
        decision = decide(
            route,
            verification,
            fusion,
            critic,
            boundary,
            jev.status if jev is not None else "skipped",
            stop_reason=stop_reason,
        )
        emit(
            {
                "type": "decision",
                "level": decision.level,
                "reasons": decision.reasons,
                "checks": decision.checks,
            }
        )
        emit(
            {
                "type": "pipeline_end",
                "level": decision.level,
                "ms": timings["total_ms"],
                "request_id": request_id,
            }
        )

        result = PipelineResult(
            question=question,
            answer=answer,
            route=route,
            tasks=tasks,
            reports=reports,
            fusion=fusion,
            verification=verification,
            corrections=corrections,
            critic=critic,
            decision=decision,
            messages=messages,
            events=events,
            tool_calls=tool_calls,
            turns=turns,
            calls=calls,
            subagent_steps=sum(len(report.steps) for report in reports),
            boundary=boundary,
            stop_reason=stop_reason,
            request_id=request_id,
            jev=jev,
            timings=timings,
        )
        try:
            audit = build_audit(
                result,
                started_at=started_at,
                question_chars=len(question),
                removed_control_chars=normalized.removed_control_chars,
                timings=timings,
            )
            if self.write_audit_files:
                result.audit_path = str(write_audit(audit, self.audit_dir))
        except Exception as exc:  # 审计是旁路，写失败只记录，不能影响答案返回
            result.audit_error = f"{type(exc).__name__}: {exc}"
            result.events.append({"type": "audit_error", "message": result.audit_error})
            print(f"[audit] {request_id}: {result.audit_error}", file=sys.stderr)
        return result
