"""按四段答案的固定标题检查引用编号。

只认 `**结论**` / `**证据**` / `**缺口**` / `**方法**` 四个标题，不假装解析完整
Markdown。编号从 1 连续，结论每条至少要有一个编号，编号必须落在证据段范围内。
"""

import re
from dataclasses import dataclass, field

_HEADING = re.compile(
    r"^\s*(?:\*\*\s*(结论|证据|缺口|方法)\s*\*\*|#{1,4}\s*(结论|证据|缺口|方法))(?=\s|[:：]|$)(.*)$"
)
_EVIDENCE_LINE = re.compile(r"^\s*(?:[-*]\s*)?\[(\d+)\]\s*(.*)$")
_MARKER = re.compile(r"\[(\d+)\]")


@dataclass
class CitationCheck:
    error: str = ""
    evidence_numbers: list[int] = field(default_factory=list)
    conclusion_lines: int = 0

    def as_dict(self) -> dict:
        return {
            "error": self.error,
            "evidence_numbers": self.evidence_numbers,
            "conclusion_lines": self.conclusion_lines,
        }


def _sections(answer: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {name: [] for name in ("结论", "证据", "缺口", "方法")}
    current = ""
    for raw in (answer or "").splitlines():
        match = _HEADING.match(raw)
        if match:
            current = match.group(1) or match.group(2)
            rest = (match.group(3) or "").lstrip(":：").strip()
            if rest:
                sections[current].append(rest)
            continue
        if current and raw.strip():
            sections[current].append(raw.strip())
    return sections


def _line_numbers(text: str) -> list[int]:
    return [int(value) for value in _MARKER.findall(text)]


def check_citations(answer: str) -> CitationCheck:
    """返回引用编号检查结果；error 为空表示通过。"""
    sections = _sections(answer)
    errors: list[str] = []

    conclusion = sections["结论"]
    evidence = sections["证据"]
    if not conclusion:
        errors.append("缺少结论段")
    if not evidence:
        errors.append("缺少证据段")

    evidence_numbers: list[int] = []
    unnumbered = 0
    for line in evidence:
        match = _EVIDENCE_LINE.match(line)
        if not match:
            if line.strip():
                unnumbered += 1
            continue
        evidence_numbers.append(int(match.group(1)))
    if unnumbered:
        errors.append(f"证据段有 {unnumbered} 行没有编号")
    unique = sorted(set(evidence_numbers))
    if evidence_numbers and (len(unique) != len(evidence_numbers) or unique != list(range(1, len(unique) + 1))):
        errors.append("证据段编号不是从 1 开始连续")
    if evidence and not evidence_numbers:
        errors.append("证据段没有 [n] 编号")

    if conclusion:
        for index, line in enumerate(conclusion, start=1):
            numbers = _line_numbers(line)
            if not numbers:
                errors.append(f"结论第 {index} 行缺编号")
                continue
            for number in numbers:
                if number not in unique:
                    errors.append(f"结论第 {index} 行引用 [{number}] 越界")
                    break

    if unique:
        for number in _line_numbers(answer):
            if number not in unique:
                errors.append(f"引用 [{number}] 越界")
                break

    return CitationCheck(
        error="；".join(dict.fromkeys(errors)),
        evidence_numbers=unique,
        conclusion_lines=len(conclusion),
    )
