"""证据子代理：按主 agent 选中的 skill 从关联、文献、遗传三类数据源取证。

主 agent 把 skill 名写进 subagent 参数；代码按名给出对应的查询工具、skill 正文与
只读文件访问。子代理在给定工具与 read 内选查询，模型失败或预算耗尽时回落到
确定性脚本。每个 skill 是一个独立 worker：自己的命令、原始响应与结构化结果。
它们不共享 MCP，命令只走参数列表，不经过 shell；证据条目由代码从输出解析。
主 agent 负责综合与表达。
"""

import asyncio
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from .messages import ToolResultMessage, UserMessage, to_openai_messages
from .skills import read_skill_body
from .tools import AgentTool, ToolResult, validate_tool_arguments
from .tools_builtin import truncate_head

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class SkillSpec:
    """一个证据 skill 的静态配置：脚本、SKILL.md、ReAct 工具名、合法 mode 与数据源名称。"""

    script: Path
    skill: Path
    react_tool: str
    modes: tuple[str, ...]
    source: str


SKILL_REGISTRY = {
    "open-targets-graphql": SkillSpec(
        script=ROOT / "skills" / "open-targets-graphql" / "scripts" / "ot.py",
        skill=ROOT / "skills" / "open-targets-graphql" / "SKILL.md",
        react_tool="open_targets_query",
        modes=("disease", "gene", "evidence"),
        source="Open Targets",
    ),
    "pubmed-eutils": SkillSpec(
        script=ROOT / "skills" / "pubmed-eutils" / "scripts" / "pubmed.py",
        skill=ROOT / "skills" / "pubmed-eutils" / "SKILL.md",
        react_tool="pubmed_query",
        modes=("search", "abstract"),
        source="PubMed",
    ),
    "gnomad-clinvar": SkillSpec(
        script=ROOT / "skills" / "gnomad-clinvar" / "scripts" / "gnomad.py",
        skill=ROOT / "skills" / "gnomad-clinvar" / "SKILL.md",
        react_tool="genomics_query",
        modes=("gene", "variant", "clinvar"),
        source="gnomAD 与 ClinVar",
    ),
}
SCRIPTS = {skill: spec.script for skill, spec in SKILL_REGISTRY.items()}
REACT_TOOLS = {skill: spec.react_tool for skill, spec in SKILL_REGISTRY.items()}
REACT_MODES = {skill: spec.modes for skill, spec in SKILL_REGISTRY.items()}
REACT_SOURCES = {skill: spec.source for skill, spec in SKILL_REGISTRY.items()}
REACT_DESCRIPTIONS = {
    "open-targets-graphql": (
        "查 Open Targets：disease 按疾病名取关联靶点，gene 按基因取关联疾病，"
        "evidence 按 disease_id 与 ensembl_id 取逐条证据。limit 取 1–10，默认 6。"
    ),
    "pubmed-eutils": (
        "查 PubMed：search 按检索式取 PMID、标题与期刊，abstract 按 PMID 取摘要。"
        "limit 取 1–10，默认 6。"
    ),
    "gnomad-clinvar": (
        "查 gnomAD 与 ClinVar：gene 取基因约束与 ClinVar 变异，variant 按 rsID 取人群频率，"
        "clinvar 按疾病名取临床分类。limit 取 1–10，默认 6。"
    ),
}
EVIDENCE_SKILLS = tuple(SKILL_REGISTRY)
RAW_LINE = re.compile(r"^(?:原始响应|渲染行)：(.+)$", re.MULTILINE)
PMID_LINE = re.compile(r"^PMID (\d{7,8})\t([^\t]*)\t([^\t]*)\t?(.*)$", re.MULTILINE)
GENE_TARGET = re.compile(r"^([A-Za-z0-9.\-]+)\t(ENSG\d{11})\tscore=([0-9.]+)\t?(.*)$", re.MULTILINE)
DISEASE_TARGET = re.compile(
    r"^((?:MONDO|EFO|Orphanet|HP)_?\d{4,7})\t(.+?)\tscore=([0-9.]+)$", re.MULTILINE
)
EVIDENCE_ROW = re.compile(r"^([A-Za-z0-9_]+)\t来源=([^\t]+)\tscore=([0-9.]+)\t年份=([^\t]*)\t(.*)$", re.MULTILINE)
GNOMAD_GENE = re.compile(
    r"^([A-Za-z0-9.\-]+)\t(ENSG\d{11})\tpLI=([^\t]+)\tLOEUF=([^\t]+)\tClinVar 变异 (\d+) 条$", re.MULTILINE
)
GNOMAD_VARIANT = re.compile(
    r"^(rs\d+)\t([^\t]+)\t([^\t]+)\t(ENSG\d{11})\t([^\t]+)\t([^\t]+)\t([^\t]+)\t(AC=[^\t]+)\t(AN=[^\t]+)\t(AF=[^\t]+)"
)
CLINVAR_ROW = re.compile(r"^(VCV\d+)\t([^\t]+)\t([^\t]+)\t([^\t]+)\t(.+)$", re.MULTILINE)
MAX_ARG = 300
MAX_STDOUT = 200_000
# max_turns 是查询轮数；查询轮用完后另有一次不带工具的收尾轮
SUBAGENT_MAX_TURNS = 3
SUBAGENT_MAX_CALLS = 4
# React 与回落共用这一个总预算
SUBAGENT_BUDGET_SEC = 90


@dataclass(frozen=True)
class EvidenceTask:
    """一个子代理任务：prompt 说明要查什么，skills 给出选中的 skill，spec 是确定性回落的参数。"""

    id: str
    prompt: str
    skills: tuple[str, ...]
    spec: tuple[tuple[str, str], ...] = ()

    def get(self, key: str, default: str = "") -> str:
        return dict(self.spec).get(key, default)


@dataclass
class EvidenceItem:
    source: str
    identifier: str
    name: str
    detail: str
    raw_file: str
    kind: str
    note: str = ""

    def as_dict(self) -> dict:
        return {
            "source": self.source,
            "identifier": self.identifier,
            "name": self.name,
            "detail": self.detail,
            "raw_file": self.raw_file,
            "kind": self.kind,
            "note": self.note,
        }


@dataclass
class StepResult:
    argv: list[str]
    returncode: int
    stdout: str
    stderr: str
    ms: int
    timed_out: bool = False


@dataclass
class SubagentReport:
    task: EvidenceTask
    status: str
    items: list[EvidenceItem] = field(default_factory=list)
    steps: list[StepResult] = field(default_factory=list)
    raw_files: list[str] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    ms: int = 0
    mode: str = "script"
    fallback_reason: str = ""
    called_tools: list[str] = field(default_factory=list)

    @property
    def error(self) -> str:
        # 成功的一路常带说明性 gaps（如“命中 10 条，取第一条”），不能当成错误
        if self.status == "ok":
            return ""
        return "; ".join(self.gaps)[:500]

    def summary(self) -> dict:
        return {
            "id": self.task.id,
            "prompt": self.task.prompt,
            "skills": list(self.task.skills),
            "called_tools": self.called_tools,
            "mode": self.mode,
            "fallback_reason": self.fallback_reason,
            "status": self.status,
            "evidence_count": len(self.items),
            "identifiers": [item.identifier for item in self.items][:40],
            "raw_files": self.raw_files,
            "gaps": self.gaps,
            "error": self.error,
            "ms": self.ms,
            "commands": [step.argv for step in self.steps],
        }


def _safe_args(args: list[str]) -> bool:
    """命令参数只允许短文本，不带控制字符；任何一路都不拼 shell。"""
    for arg in args:
        if not isinstance(arg, str) or not arg or len(arg) > MAX_ARG:
            return False
        if any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in arg):
            return False
    return True


def run_step(skill: str, args: list[str], timeout: int = 90) -> StepResult:
    script = SCRIPTS[skill]
    argv = [sys.executable, str(script), *args]
    started = time.monotonic()
    if not _safe_args(args):
        return StepResult(argv=argv, returncode=2, stdout="", stderr="参数未通过校验", ms=0)
    try:
        proc = subprocess.run(
            argv,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return StepResult(
            argv=argv,
            returncode=-1,
            stdout=(exc.stdout or "")[-MAX_STDOUT:] if isinstance(exc.stdout, str) else "",
            stderr=f"超时（{timeout}s）",
            ms=int((time.monotonic() - started) * 1000),
            timed_out=True,
        )
    except OSError as exc:
        return StepResult(argv=argv, returncode=-1, stdout="", stderr=str(exc), ms=0)
    return StepResult(
        argv=argv,
        returncode=proc.returncode,
        stdout=proc.stdout[-MAX_STDOUT:],
        stderr=proc.stderr[-4000:],
        ms=int((time.monotonic() - started) * 1000),
    )


def _step(
    skill: str,
    args: list[str],
    steps: list[StepResult],
    gaps: list[str],
    timeout: int = 90,
    *,
    deadline: float = 0.0,
) -> StepResult:
    if deadline > 0:
        timeout = _step_timeout(deadline, timeout)
    if timeout <= 0:
        step = StepResult(
            argv=[sys.executable, str(SCRIPTS[skill]), *args],
            returncode=-1,
            stdout="",
            stderr="预算已用尽",
            ms=0,
        )
        steps.append(step)
        gaps.append(f"{skill} 命令未执行（{args[0]}）：预算已用尽")
        return step
    step = run_step(skill, args, timeout=timeout)
    steps.append(step)
    if step.returncode != 0:
        detail = (step.stderr or step.stdout).strip().splitlines()
        gaps.append(f"{skill} 命令失败（{args[0]}）：{(detail[-1] if detail else '无输出')[:200]}")
    return step


def _skipped(step: StepResult) -> bool:
    """预算耗尽时 _step 只留占位记录，没有查询结果，不能再按「没找到」记缺口。"""
    return step.returncode == -1 and step.stderr == "预算已用尽"


def _raw_files(step: StepResult) -> list[str]:
    return [line.strip() for line in RAW_LINE.findall(step.stdout)]


def _last_raw(step: StepResult) -> str:
    found = _raw_files(step)
    return found[-1] if found else ""


def _dedupe(items: list[EvidenceItem]) -> list[EvidenceItem]:
    seen = set()
    out = []
    for item in items:
        key = (item.source, item.identifier, item.name)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def _search_hits(stdout: str, pattern: re.Pattern) -> list[tuple[str, str]]:
    hits = []
    for line in stdout.splitlines():
        match = pattern.match(line.strip())
        if match:
            hits.append((match.group(1), match.group(2).strip()))
    return hits


def _pick_hit(hits: list[tuple[str, str]], wanted: str) -> tuple[str, str] | None:
    if not hits:
        return None
    wanted_fold = wanted.casefold()
    for identifier, name in hits:
        if name.casefold() == wanted_fold:
            return identifier, name
    for identifier, name in hits:
        if wanted_fold in name.casefold():
            return identifier, name
    return hits[0]


def _association(
    task: EvidenceTask, steps: list[StepResult], gaps: list[str], deadline: float = 0.0
) -> list[EvidenceItem]:
    items: list[EvidenceItem] = []
    mode = task.get("mode", "disease")
    limit = task.get("limit", "6")
    disease_id = task.get("disease_id")
    disease_name = task.get("disease_name")
    gene = task.get("gene")

    if mode == "gene":
        search = _step("open-targets-graphql", ["search-target", gene], steps, gaps, deadline=deadline)
        if _skipped(search):
            return items
        hit = _pick_hit(_search_hits(search.stdout, re.compile(r"^(ENSG\d{11})\t(.+)$", re.MULTILINE)), gene)
        if not hit:
            gaps.append(f"Open Targets 没有找到基因 {gene}")
            return items
        ensembl, _ = hit
        target = _step("open-targets-graphql", ["target-diseases", ensembl, limit], steps, gaps, deadline=deadline)
        if _skipped(target):
            return items
        raw = _last_raw(target)
        for identifier, name, score in DISEASE_TARGET.findall(target.stdout):
            items.append(
                EvidenceItem("Open Targets", identifier, name, f"score={score}", raw, "association")
            )
        return items

    if not disease_id:
        search = _step("open-targets-graphql", ["search-disease", disease_name], steps, gaps, deadline=deadline)
        if _skipped(search):
            return items
        hits = _search_hits(search.stdout, re.compile(r"^((?:MONDO|EFO|Orphanet|HP)_?\d{4,7})\t(.+)$", re.MULTILINE))
        hit = _pick_hit(hits, disease_name)
        if not hit:
            gaps.append(f"Open Targets 没有找到疾病 {disease_name}")
            return items
        disease_id, hit_name = hit
        if len(hits) > 1:
            gaps.append(f"疾病检索命中 {len(hits)} 条，取「{hit_name}」({disease_id})")
    target = _step("open-targets-graphql", ["disease-targets", disease_id, limit], steps, gaps, deadline=deadline)
    if _skipped(target):
        return items
    raw = _last_raw(target)
    rows = GENE_TARGET.findall(target.stdout)
    for symbol, ensembl, score, extra in rows:
        items.append(
            EvidenceItem(
                "Open Targets",
                ensembl,
                symbol,
                f"score={score}" + (f" · {extra}" if extra else ""),
                raw,
                "association",
            )
        )
    chosen = None
    if gene:
        chosen = next((row for row in rows if row[0].casefold() == gene.casefold()), None)
        if chosen is None:
            search = _step("open-targets-graphql", ["search-target", gene], steps, gaps, deadline=deadline)
            hit = _pick_hit(
                _search_hits(search.stdout, re.compile(r"^(ENSG\d{11})\t(.+)$", re.MULTILINE)), gene
            )
            if hit:
                chosen = (gene, hit[0], "-", "")
    evidence_targets = [chosen] if chosen else rows[:2]
    for row in evidence_targets:
        if not row:
            continue
        symbol, ensembl = row[0], row[1]
        evidence = _step("open-targets-graphql", ["evidence", disease_id, ensembl, "5"], steps, gaps, deadline=deadline)
        evidence_raw = _last_raw(evidence)
        for datatype, source, score, year, tail in EVIDENCE_ROW.findall(evidence.stdout):
            pmids = re.findall(r"\d{7,8}", tail)
            for pmid in dict.fromkeys(pmids):
                items.append(
                    EvidenceItem(
                        "Open Targets",
                        f"PMID {pmid}",
                        f"{symbol} · {datatype}",
                        f"score={score} · 来源={source} · 年份={year or '-'}",
                        evidence_raw,
                        "association",
                    )
                )
    return items


def _literature(
    task: EvidenceTask, steps: list[StepResult], gaps: list[str], deadline: float = 0.0
) -> list[EvidenceItem]:
    items: list[EvidenceItem] = []
    term = task.get("term")
    search = _step("pubmed-eutils", ["search", term, "5"], steps, gaps, deadline=deadline)
    if _skipped(search):
        return items
    raw = _last_raw(search)
    rows = PMID_LINE.findall(search.stdout)
    if not rows:
        gaps.append(f"PubMed 检索「{term}」没有命中")
        return items
    for pmid, date, source, title in rows:
        items.append(
            EvidenceItem("PubMed", f"PMID {pmid}", title.strip() or f"PMID {pmid}", f"{date} · {source}", raw, "literature")
        )
    for pmid in [row[0] for row in rows[:2]]:
        abstract = _step("pubmed-eutils", ["abstract", pmid], steps, gaps, deadline=deadline)
        if _skipped(abstract):
            break
        text = abstract.stdout
        first, _, rest = text.partition("\n")
        body = rest if first.startswith("原始响应：") else text
        body = body.strip()[:600]
        if body:
            for item in items:
                if item.identifier == f"PMID {pmid}":
                    item.note = body
                    if _last_raw(abstract):
                        item.raw_file = _last_raw(abstract)
    return items


def _genetics(
    task: EvidenceTask, steps: list[StepResult], gaps: list[str], deadline: float = 0.0
) -> list[EvidenceItem]:
    items: list[EvidenceItem] = []
    mode = task.get("mode", "gene")
    if mode == "variant":
        rsid = task.get("variant")
        step = _step("gnomad-clinvar", ["variant", rsid], steps, gaps, deadline=deadline)
        if _skipped(step):
            return items
        raw = _last_raw(step)
        match = GNOMAD_VARIANT.search(step.stdout)
        if not match:
            gaps.append(f"gnomAD 没有找到变异 {rsid}")
            return items
        rs, variant_id, gene, _ensembl, consequence, hgvsc, hgvsp, ac, an, af = match.groups()
        items.append(
            EvidenceItem(
                "gnomAD",
                rs,
                f"{gene} {variant_id}",
                f"{consequence} · {hgvsc} {hgvsp} · {ac} {an} {af}",
                raw,
                "genetics",
            )
        )
        return items

    gene = task.get("gene")
    if mode == "disease":
        disease = task.get("disease_name")
        search = _step("gnomad-clinvar", ["clinvar", disease, "8"], steps, gaps, deadline=deadline)
        if _skipped(search):
            return items
        raw = _last_raw(search)
        rows = CLINVAR_ROW.findall(search.stdout)
        if not rows:
            gaps.append(f"ClinVar 检索「{disease}」没有命中")
            return items
        for vcv, symbol, classification, review, trait in rows:
            items.append(
                EvidenceItem(
                    "ClinVar",
                    vcv,
                    symbol,
                    f"{classification} · {review} · {trait[:160]}",
                    raw,
                    "genetics",
                )
            )
        counts: dict[str, int] = {}
        for _, symbol, _, _, _ in rows:
            if symbol and symbol != "-":
                counts[symbol] = counts.get(symbol, 0) + 1
        gene = max(counts, key=counts.get) if counts else ""
    if not gene:
        gaps.append("遗传子代理没有可查的基因")
        return items
    step = _step("gnomad-clinvar", ["gene", gene], steps, gaps, deadline=deadline)
    if _skipped(step):
        return items
    raw = _last_raw(step)
    header = GNOMAD_GENE.search(step.stdout)
    if not header:
        gaps.append(f"gnomAD 没有找到基因 {gene}")
        return items
    symbol, ensembl, p_li, loeuf, count = header.groups()
    items.append(
        EvidenceItem(
            "gnomAD",
            ensembl,
            symbol,
            f"pLI={p_li} · LOEUF={loeuf} · ClinVar 收录 {count} 条",
            raw,
            "genetics",
        )
    )
    for match in re.finditer(
        r"^(VCV\d+)\t([^\t]+)\t([^\t]+)\tstars=([^\t]+)\t([^\t]+)\t([^\t]+)\t([^\t]+)$",
        step.stdout,
        re.MULTILINE,
    ):
        vcv, variant_id, classification, stars, hgvsc, hgvsp, consequence = match.groups()
        items.append(
            EvidenceItem(
                "ClinVar",
                vcv,
                symbol,
                f"{classification} · stars={stars} · {hgvsc} {hgvsp} · {consequence}",
                raw,
                "genetics",
            )
        )
    return items


def _finish_report(
    task: EvidenceTask,
    items: list[EvidenceItem],
    steps: list[StepResult],
    gaps: list[str],
    started: float,
    *,
    mode: str = "script",
    fallback_reason: str = "",
    called_tools: list[str] | None = None,
) -> SubagentReport:
    items = _dedupe(items)
    raw_files = []
    for step in steps:
        for path in _raw_files(step):
            if path not in raw_files:
                raw_files.append(path)
    if not steps:
        status = "error" if gaps else "partial"
    elif not items:
        status = "partial"
    elif any(step.returncode != 0 for step in steps):
        status = "partial"
    else:
        status = "ok"
    return SubagentReport(
        task=task,
        status=status,
        items=items,
        steps=steps,
        raw_files=raw_files,
        gaps=gaps,
        ms=int((time.monotonic() - started) * 1000),
        mode=mode,
        fallback_reason=fallback_reason,
        called_tools=list(called_tools or []),
    )


class ReactFallback(RuntimeError):
    """小 ReAct 触发回落时抛出；只带原因，不把半成品报告交给编排器。"""


def _react_semantic_error(skill: str, args: dict) -> str:
    mode = str(args.get("mode") or "")
    allowed = REACT_MODES[skill]
    if mode not in allowed:
        return f"mode 必须是 {'、'.join(allowed)}（收到 {mode!r}）"
    query = args.get("query")
    if not isinstance(query, str):
        return "query 必须是字符串"
    if len(query) > MAX_ARG:
        return "query 超过 300 字"
    if any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in query):
        return "query 不能包含控制字符"
    limit = args.get("limit", 6)
    if not isinstance(limit, int) or not 1 <= limit <= 10:
        return f"limit 必须是 1–10 的整数（收到 {limit!r}）"
    if skill == "open-targets-graphql" and mode == "evidence":
        if not re.fullmatch(r"(?:MONDO|EFO|Orphanet|HP)_?\d{4,7}", str(args.get("disease_id") or "")):
            return "mode=evidence 需要合法的 disease_id"
        if not re.fullmatch(r"ENSG\d{11}", str(args.get("ensembl_id") or "")):
            return "mode=evidence 需要合法的 ensembl_id"
    if skill == "pubmed-eutils" and mode == "abstract" and not re.search(r"\b\d{7,8}\b", query):
        return f"mode=abstract 的 query 必须包含 PMID（收到 {query!r}）"
    if skill == "gnomad-clinvar" and mode == "variant" and not re.search(r"rs\d+", query, re.IGNORECASE):
        return f"mode=variant 的 query 必须包含 rsID（收到 {query!r}）"
    return ""


def _react_tool(skill: str, steps: list[StepResult], gaps: list[str], items: list[EvidenceItem], deadline: float) -> AgentTool:
    properties: dict = {
        "mode": {"type": "string", "enum": list(REACT_MODES[skill])},
        "query": {"type": "string", "maxLength": MAX_ARG},
        "limit": {"type": "integer", "minimum": 1, "maximum": 10, "default": 6},
    }
    if skill == "open-targets-graphql":
        properties["disease_id"] = {"type": "string"}
        properties["ensembl_id"] = {"type": "string"}

    async def execute(args: dict) -> ToolResult:
        return await asyncio.to_thread(_run_react_step, skill, args, steps, gaps, items, deadline)

    return AgentTool(
        name=REACT_TOOLS[skill],
        description=REACT_DESCRIPTIONS[skill],
        parameters={"type": "object", "properties": properties, "required": ["mode", "query"]},
        execute=execute,
    )


def _real_items(items: list[EvidenceItem], before: int) -> list[EvidenceItem]:
    return items[before:]


def _step_timeout(deadline: float, default: int = 90) -> int:
    left = deadline - time.monotonic()
    if left <= 0:
        return 0
    return max(1, min(default, int(left)))


def _run_react_step(
    skill: str,
    args: dict,
    steps: list[StepResult],
    gaps: list[str],
    items: list[EvidenceItem],
    deadline: float,
) -> ToolResult:
    timeout = _step_timeout(deadline)
    if timeout <= 0:
        return ToolResult(content="预算已用尽，停止查询", is_error=True)
    mode = str(args.get("mode") or "")
    query = str(args.get("query") or "").strip()
    if skill == "gnomad-clinvar" and mode == "variant":
        found = re.search(r"rs\d+", query, re.IGNORECASE)
        if found:
            query = found.group(0)
    elif skill == "pubmed-eutils" and mode == "abstract":
        found = re.search(r"\b\d{7,8}\b", query)
        if found:
            query = found.group(0)
    limit = int(args.get("limit", 6))
    before_items = len(items)
    before_gaps = len(gaps)

    def done() -> ToolResult:
        lines = [f"{skill} 查询：mode={mode} query={query}", f"新增证据 {len(items) - before_items} 条"]
        for item in _real_items(items, before_items)[:40]:
            line = f"- [{item.source}] {item.name} ({item.identifier}) {item.detail}".rstrip()
            if item.note:
                line += f"｜{item.note[:120]}"
            lines.append(line)
        for gap in gaps[before_gaps:]:
            lines.append(f"- 缺口：{gap}")
        if len(items) == before_items:
            lines.append("- 本轮没有新增证据")
        return ToolResult(content="\n".join(lines)[:6000])

    if skill == "open-targets-graphql":
        if mode == "disease":
            search = _step("open-targets-graphql", ["search-disease", query], steps, gaps, deadline=deadline)
            hits = _search_hits(search.stdout, re.compile(r"^((?:MONDO|EFO|Orphanet|HP)_?\d{4,7})\t(.+)$", re.MULTILINE))
            hit = _pick_hit(hits, query)
            if not hit:
                gaps.append(f"Open Targets 没有找到疾病 {query}")
                return done()
            disease_id, hit_name = hit
            if len(hits) > 1:
                gaps.append(f"疾病检索命中 {len(hits)} 条，取「{hit_name}」({disease_id})")
            target = _step("open-targets-graphql", ["disease-targets", disease_id, str(limit)], steps, gaps, deadline=deadline)
            raw = _last_raw(target)
            for symbol, ensembl, score, extra in GENE_TARGET.findall(target.stdout):
                items.append(
                    EvidenceItem("Open Targets", ensembl, symbol, f"score={score}" + (f" · {extra}" if extra else ""), raw, "association")
                )
            return done()
        if mode == "gene":
            search = _step("open-targets-graphql", ["search-target", query], steps, gaps, deadline=deadline)
            hit = _pick_hit(
                _search_hits(search.stdout, re.compile(r"^(ENSG\d{11})\t(.+)$", re.MULTILINE)), query
            )
            if not hit:
                gaps.append(f"Open Targets 没有找到基因 {query}")
                return done()
            ensembl, _ = hit
            target = _step("open-targets-graphql", ["target-diseases", ensembl, str(limit)], steps, gaps, deadline=deadline)
            raw = _last_raw(target)
            for identifier, name, score in DISEASE_TARGET.findall(target.stdout):
                items.append(EvidenceItem("Open Targets", identifier, name, f"score={score}", raw, "association"))
            return done()
        disease_id = str(args.get("disease_id") or "")
        ensembl_id = str(args.get("ensembl_id") or "")
        evidence = _step("open-targets-graphql", ["evidence", disease_id, ensembl_id, "5"], steps, gaps, deadline=deadline)
        raw = _last_raw(evidence)
        for datatype, source, score, year, tail in EVIDENCE_ROW.findall(evidence.stdout):
            for pmid in dict.fromkeys(re.findall(r"\d{7,8}", tail)):
                items.append(
                    EvidenceItem(
                        "Open Targets",
                        f"PMID {pmid}",
                        f"{ensembl_id} · {datatype}",
                        f"score={score} · 来源={source} · 年份={year or '-'}",
                        raw,
                        "association",
                    )
                )
        return done()

    if skill == "pubmed-eutils":
        if mode == "search":
            search = _step("pubmed-eutils", ["search", query, str(limit)], steps, gaps, deadline=deadline)
            raw = _last_raw(search)
            rows = PMID_LINE.findall(search.stdout)
            if not rows:
                gaps.append(f"PubMed 检索「{query}」没有命中")
                return done()
            for pmid, date, source, title in rows:
                items.append(
                    EvidenceItem("PubMed", f"PMID {pmid}", title.strip() or f"PMID {pmid}", f"{date} · {source}", raw, "literature")
                )
            return done()
        abstract = _step("pubmed-eutils", ["abstract", query], steps, gaps, deadline=deadline)
        text = abstract.stdout
        first, _, rest = text.partition("\n")
        body = rest if first.startswith("原始响应：") else text
        body = body.strip()[:600]
        raw = _last_raw(abstract)
        target = next((item for item in items if item.identifier == f"PMID {query}"), None)
        if target is None:
            name = first.strip() if first.strip() and not first.startswith("原始响应：") else f"PMID {query}"
            target = EvidenceItem("PubMed", f"PMID {query}", name, "摘要", raw, "literature")
            items.append(target)
        target.note = body
        if raw:
            target.raw_file = raw
        return done()

    if mode == "gene":
        step = _step("gnomad-clinvar", ["gene", query], steps, gaps, deadline=deadline)
        raw = _last_raw(step)
        header = GNOMAD_GENE.search(step.stdout)
        if not header:
            gaps.append(f"gnomAD 没有找到基因 {query}")
            return done()
        symbol, ensembl, p_li, loeuf, count = header.groups()
        items.append(
            EvidenceItem("gnomAD", ensembl, symbol, f"pLI={p_li} · LOEUF={loeuf} · ClinVar 收录 {count} 条", raw, "genetics")
        )
        for match in re.finditer(
            r"^(VCV\d+)\t([^\t]+)\t([^\t]+)\tstars=([^\t]+)\t([^\t]+)\t([^\t]+)\t([^\t]+)$",
            step.stdout,
            re.MULTILINE,
        ):
            vcv, variant_id, classification, stars, hgvsc, hgvsp, consequence = match.groups()
            items.append(
                EvidenceItem(
                    "ClinVar",
                    vcv,
                    symbol,
                    f"{classification} · stars={stars} · {hgvsc} {hgvsp} · {consequence}",
                    raw,
                    "genetics",
                )
            )
        return done()
    if mode == "variant":
        step = _step("gnomad-clinvar", ["variant", query], steps, gaps, deadline=deadline)
        raw = _last_raw(step)
        match = GNOMAD_VARIANT.search(step.stdout)
        if not match:
            gaps.append(f"gnomAD 没有找到变异 {query}")
            return done()
        rs, variant_id, gene, _ensembl, consequence, hgvsc, hgvsp, ac, an, af = match.groups()
        items.append(
            EvidenceItem(
                "gnomAD",
                rs,
                f"{gene} {variant_id}",
                f"{consequence} · {hgvsc} {hgvsp} · {ac} {an} {af}",
                raw,
                "genetics",
            )
        )
        return done()
    search = _step("gnomad-clinvar", ["clinvar", query, str(limit)], steps, gaps, deadline=deadline)
    raw = _last_raw(search)
    rows = CLINVAR_ROW.findall(search.stdout)
    if not rows:
        gaps.append(f"ClinVar 检索「{query}」没有命中")
        return done()
    for vcv, symbol, classification, review, trait in rows:
        items.append(
            EvidenceItem("ClinVar", vcv, symbol, f"{classification} · {review} · {trait[:160]}", raw, "genetics")
        )
    return done()


def _skill_files(skill: str) -> list[str]:
    """列出 skill 目录内可用 read 读取的文件，路径相对仓库根，排除缓存。"""
    root = SKILL_REGISTRY[skill].skill.parent
    files = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        if path.name == "SKILL.md":
            continue
        files.append(f"skills/{skill}/{path.relative_to(root).as_posix()}")
    return files


def _read_tool(skills: tuple[str, ...]) -> AgentTool:
    """只读选中 skill 目录；相对路径先按仓库根解析，再按各 skill 目录解析。"""
    roots = tuple(SKILL_REGISTRY[skill].skill.parent.resolve() for skill in skills)

    def read(args: dict) -> ToolResult:
        raw = str(args["path"])
        path = Path(raw)
        if not path.is_absolute():
            candidates = [ROOT / path, *(root / path for root in roots)]
            path = next((item for item in candidates if item.is_file()), candidates[0])
        path = path.resolve()
        if not any(path == root or root in path.parents for root in roots):
            return ToolResult(content=f"只能读选中的 skill 目录：{raw}", is_error=True)
        if not path.is_file():
            return ToolResult(content=f"文件不存在：{raw}", is_error=True)
        lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
        start = max(int(args.get("offset", 1)) - 1, 0)
        limit = args.get("limit")
        selected = lines[start : start + int(limit)] if limit else lines[start:]
        text, truncated = truncate_head("\n".join(selected))
        notice = f"\n\n[已截断，原文共 {len(lines)} 行]" if truncated else ""
        return ToolResult(content=text + notice, details={"lines": len(lines)})

    return AgentTool(
        name="read",
        description=(
            "读取选中 skill 目录内的文件（references、scripts）；SKILL.md 正文已附在系统提示里，"
            "需要字段细节或脚本用法时再读这些文件。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path to the file (relative to repository or absolute)"},
                "offset": {"type": "integer", "description": "Line number to start reading from (1-indexed)"},
                "limit": {"type": "integer", "description": "Maximum number of lines to read"},
            },
            "required": ["path"],
        },
        execute=read,
    )


def _react_system_prompt(task: EvidenceTask) -> str:
    skills = tuple(dict.fromkeys(task.skills))
    lines = [
        "你是证据子代理，只负责查证据，不写面向用户的答案。",
        "可用工具：",
    ]
    for skill in skills:
        lines.append(
            f"- {REACT_TOOLS[skill]}（skill {skill}）：数据源 {REACT_SOURCES[skill]}；"
            f"允许 mode：{'、'.join(REACT_MODES[skill])}"
        )
    lines.append("- read：读取选中 skill 目录内的 references 与 scripts")
    lines.append(
        "工具由你选，mode、query、limit 也由你定；证据条目由代码从工具输出解析，你不要写条目。"
    )
    lines.append(
        "每轮只调用一个工具；拿到结果后可以换词、缩小范围或补查，最多 3 个查询轮、4 次工具调用。"
    )
    lines.append(
        "查询轮用完后不能再调用工具，必须停止调用工具并输出一行 DONE；查询轮用完时系统还会再给一次"
        "不带工具的机会，这次只能直接输出 DONE。信息足够或无法继续时也按同样方式停止。"
        "不要编造标识符，不要请求未提供的工具。"
    )
    lines.append(
        "下面是选中 skill 的正文与可读文件。你没有 bash，不能写文件，也不能读选中 skill 目录之外的文件；"
        "正文里的命令行示例说明工具内部会执行什么，不要照抄命令，查询参数只用工具 schema 里列出的字段。"
    )
    for skill in skills:
        body = read_skill_body(SKILL_REGISTRY[skill].skill)
        if body:
            lines.extend(["", f'<skill name="{skill}">', body])
            files = _skill_files(skill)
            if files:
                lines.append("可读文件：" + "、".join(files))
            lines.append("</skill>")
    return "\n".join(lines)


def _react_task_prompt(task: EvidenceTask) -> str:
    return f"任务：{task.prompt}\n可用 skill：{'、'.join(task.skills)}"


def _react_tool_set(task: EvidenceTask) -> tuple[str, ...]:
    skills = tuple(dict.fromkeys(task.skills))
    if not skills:
        raise ReactFallback("子代理 skill 集为空")
    unknown = [skill for skill in skills if skill not in REACT_TOOLS]
    if unknown:
        raise ReactFallback(f"未知子代理 skill {'、'.join(unknown)}")
    return skills


async def _execute_react_call(
    call, tools_by_name, steps, gaps, items, deadline, called_tools
) -> ToolResultMessage:
    if call.arguments_error:
        raise ReactFallback(f"模型输出不合契约：{call.arguments_error}")
    found = tools_by_name.get(call.name)
    if found is None:
        raise ReactFallback(f"模型请求了未提供的工具 {call.name}")
    skill, tool = found
    error = validate_tool_arguments(tool, call.arguments)
    if error:
        raise ReactFallback(f"模型输出不合契约：{error}")
    if skill is not None:
        error = _react_semantic_error(skill, call.arguments)
        if error:
            raise ReactFallback(f"模型输出不合契约：{error}")
    result = await tool.execute_safely(call.arguments)
    if skill is not None and skill not in called_tools:
        called_tools.append(skill)
    return ToolResultMessage(
        tool_call_id=call.id,
        tool_name=call.name,
        content=result.content,
        is_error=result.is_error,
        timestamp=time.time(),
    )


def _finish_react_report(
    task, items, steps, gaps, started, *, finished, skills, called_tools
) -> SubagentReport:
    if not finished:
        raise ReactFallback("轮次预算耗尽")
    if not steps:
        raise ReactFallback("模型没有调用查询工具")
    for skill in skills:
        if skill not in called_tools:
            gaps.append(f"{skill} 在 skill 集内但没有被查询")
    if not items:
        gaps.append("小 ReAct 没有解析到证据条目")
    return _finish_report(
        task, items, steps, gaps, started, mode="react", called_tools=called_tools
    )


async def run_subagent_react(
    task: EvidenceTask,
    *,
    model: str,
    stream_fn,
    cancel=None,
    max_turns: int = SUBAGENT_MAX_TURNS,
    max_calls: int = SUBAGENT_MAX_CALLS,
    budget_sec: int = SUBAGENT_BUDGET_SEC,
) -> SubagentReport:
    """先跑 max_turns 个查询轮；查询轮用完仍想调工具时，再给一次不带工具的收尾轮。

    收尾轮只许返回文本，仍返回 tool_calls 视为契约失败，抛 ReactFallback 交给回落。
    """
    skills = _react_tool_set(task)
    if max_turns <= 0 or max_calls <= 0 or budget_sec <= 0:
        raise ReactFallback("预算耗尽")
    started = time.monotonic()
    deadline = started + budget_sec
    steps: list[StepResult] = []
    gaps: list[str] = []
    items: list[EvidenceItem] = []
    called_tools: list[str] = []
    agent_tools = [_react_tool(skill, steps, gaps, items, deadline) for skill in skills]
    read_tool = _read_tool(skills)
    tools_by_name = {tool.name: (skill, tool) for skill, tool in zip(skills, agent_tools)}
    tools_by_name[read_tool.name] = (None, read_tool)
    messages = [UserMessage(content=_react_task_prompt(task))]
    calls = 0
    finished = False
    for _ in range(max_turns):
        if cancel is not None and cancel():
            raise ReactFallback("用户已中止")
        if time.monotonic() >= deadline:
            raise ReactFallback("超时")
        reply = await stream_fn(
            model,
            to_openai_messages(_react_system_prompt(task), messages),
            agent_tools,
        )
        if getattr(reply, "stop_reason", "") == "error":
            raise ReactFallback(f"模型失败：{getattr(reply, 'error_message', '') or '无错误信息'}")
        messages.append(reply)
        if not reply.tool_calls:
            finished = True
            break
        if calls + len(reply.tool_calls) > max_calls:
            raise ReactFallback("工具调用预算耗尽")
        for call in reply.tool_calls:
            messages.append(
                await _execute_react_call(
                    call, tools_by_name, steps, gaps, items, deadline, called_tools
                )
            )
            calls += 1
        if time.monotonic() >= deadline:
            raise ReactFallback("超时")
    if not finished:
        # 查询轮用完：收尾轮不带工具，只能出文本；仍请求工具即契约失败，走回落
        if cancel is not None and cancel():
            raise ReactFallback("用户已中止")
        if time.monotonic() >= deadline:
            raise ReactFallback("超时")
        reply = await stream_fn(
            model,
            to_openai_messages(_react_system_prompt(task), messages),
            [],
        )
        if getattr(reply, "stop_reason", "") == "error":
            raise ReactFallback(f"模型失败：{getattr(reply, 'error_message', '') or '无错误信息'}")
        messages.append(reply)
        if reply.tool_calls:
            raise ReactFallback("收尾轮仍请求工具（契约失败）")
        finished = True
    return _finish_react_report(
        task,
        items,
        steps,
        gaps,
        started,
        finished=finished,
        skills=skills,
        called_tools=called_tools,
    )


async def run_subagent_with_fallback(
    task: EvidenceTask,
    *,
    model: str,
    stream_fn,
    cancel=None,
    max_turns: int = SUBAGENT_MAX_TURNS,
    max_calls: int = SUBAGENT_MAX_CALLS,
    budget_sec: int = SUBAGENT_BUDGET_SEC,
    spec_builder=None,
) -> SubagentReport:
    """React 失败或超预算时回落到确定性脚本，回落沿用进入时的同一个总预算。"""
    deadline = time.monotonic() + budget_sec
    try:
        return await run_subagent_react(
            task,
            model=model,
            stream_fn=stream_fn,
            cancel=cancel,
            max_turns=max_turns,
            max_calls=max_calls,
            budget_sec=budget_sec,
        )
    except ReactFallback as exc:
        reason = str(exc)
    except Exception as exc:  # noqa: BLE001 —— 子代理失败必须回落，不能把异常抛给编排器
        reason = f"{type(exc).__name__}: {exc}"
    report = await asyncio.to_thread(run_subagent, task, cancel, spec_builder, deadline)
    report.mode = "fallback"
    report.fallback_reason = reason
    return report


def _subtask_spec(
    task: EvidenceTask, skill: str, spec_builder
) -> tuple[tuple[str, str], ...]:
    if len(task.skills) == 1 and task.spec:
        return task.spec
    if spec_builder is not None:
        return tuple(spec_builder(skill, task.prompt))
    return ()


def run_subagent(
    task: EvidenceTask,
    cancel=None,
    spec_builder=None,
    deadline: float = 0.0,
) -> SubagentReport:
    """按 skill 逐路执行确定性脚本。失败不抛异常，转成 status=error 的报告。

    deadline 是绝对截止时间，单位同 time.monotonic()；0 表示不限。
    """
    started = time.monotonic()
    steps: list[StepResult] = []
    gaps: list[str] = []
    items: list[EvidenceItem] = []
    called_tools: list[str] = []
    try:
        if cancel is not None and cancel():
            gaps.append("用户已中止，子代理未执行")
        else:
            for skill in dict.fromkeys(task.skills):
                if skill not in SCRIPTS:
                    gaps.append(f"未知子代理 skill {skill}")
                    continue
                called_tools.append(skill)
                try:
                    subtask = EvidenceTask(
                        id=f"{task.id}-{skill}",
                        prompt=task.prompt,
                        skills=(skill,),
                        spec=_subtask_spec(task, skill, spec_builder),
                    )
                    if skill == "open-targets-graphql":
                        items.extend(_association(subtask, steps, gaps, deadline))
                    elif skill == "pubmed-eutils":
                        items.extend(_literature(subtask, steps, gaps, deadline))
                    else:
                        items.extend(_genetics(subtask, steps, gaps, deadline))
                except Exception as exc:  # noqa: BLE001 —— 单个工具崩掉不能伤及其他工具
                    gaps.append(f"{type(exc).__name__}: {exc}")
    except Exception as exc:  # noqa: BLE001 —— 任何一路崩掉都要变成缺口，不能掀翻主流程
        gaps.append(f"{type(exc).__name__}: {exc}")
    return _finish_report(task, items, steps, gaps, started, called_tools=called_tools)
