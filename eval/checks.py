import re


PMID_PATTERN = re.compile(r"PMID[^0-9]{0,8}(\d{7,8})", re.I)
ANSWER_PATTERN = re.compile(r"ANSWER[^A-Za-z0-9]{0,8}(yes|no|maybe)", re.I)

# 结核标志物的类别词：答案命中任意一个词就算命中该类，按类计数，不按词计数。
CATEGORY_GROUPS = {
    "urine LAM": ("lipoarabinomannan", "urine lam", "lam assay"),
    "IGRA": ("igra", "interferon-gamma release", "interferon gamma release", "quantiferon"),
    "blood transcriptomic": ("transcriptomic", "rna signature", "blood signature", "transcriptional signature"),
    "CRP": ("c-reactive protein", "crp"),
    "IP-10": ("ip-10", "cxcl10"),
    "ESAT-6": ("esat-6", "esat6", "esat 6"),
    "NAAT": ("xpert", "naat", "mtb/rif"),
    "host protein panel": ("b2m", "prdx5", "gzma"),
}


def first_positions(answer: str, terms: tuple[str, ...]) -> list[int] | None:
    positions = []
    for term in terms:
        match = re.search(rf"\b{re.escape(term)}\b", answer)
        if match is None:
            return None
        positions.append(match.start())
    return positions


def check_gene_ranking(answer: str, top5: tuple[str, ...]) -> tuple[bool, str]:
    positions = first_positions(answer, top5)
    if positions is None:
        return False, "答案缺少排行里的基因"
    if positions != sorted(positions):
        return False, "基因首次出现的顺序与预期不符"
    return True, "ok"


def check_disease_ranking(answer: str, first_id: str) -> tuple[bool, str]:
    ids = re.findall(r"\b((?:MONDO|EFO|Orphanet|HP)_?\d{4,7})\b", answer)
    if not ids:
        return False, "答案里没有疾病标识符"
    if ids[0] != first_id:
        return False, f"首个疾病标识符是 {ids[0]}，预期 {first_id}"
    if re.search(r"(?:第四|fourth|4th)", answer, re.I) is None:
        return False, "没有写明 AD 排第四"
    return True, "ok"


def count_categories(answer: str) -> int:
    low = answer.lower()
    return sum(1 for words in CATEGORY_GROUPS.values() if any(word in low for word in words))


def verified_pmids(verification: dict) -> list[str]:
    cited = verification.get("cited", [])
    unverified = set(verification.get("unverified", []))
    return sorted({item for item in cited if item.startswith("PMID ") and item not in unverified})


def check_biomarkers(answer: str, verification: dict, min_pmids: int, min_categories: int) -> tuple[bool, str]:
    pmids = verified_pmids(verification)
    categories = count_categories(answer)
    if len(pmids) < min_pmids:
        return False, f"可核验 PMID {len(pmids)} 个，少于 {min_pmids}"
    if categories < min_categories:
        return False, f"标志物类别 {categories} 类，少于 {min_categories}"
    return True, "ok"


def check_self_task(task, answer: str, verification: dict) -> tuple[bool, str]:
    if not answer.strip():
        return False, "答案为空"
    if task.kind == "gene_ranking":
        return check_gene_ranking(answer, task.top5)
    if task.kind == "disease_ranking":
        return check_disease_ranking(answer, task.first_id)
    if task.kind == "biomarkers":
        return check_biomarkers(answer, verification, task.min_pmids, task.min_categories)
    return False, f"未知任务类型：{task.kind}"


def check_pubmedqa(answer: str, gold_pmid: str, gold_decision: str) -> tuple[bool, str]:
    answer_match = ANSWER_PATTERN.search(answer)
    pmid_match = PMID_PATTERN.search(answer)
    decision = answer_match.group(1).lower() if answer_match else ""
    pmid = pmid_match.group(1) if pmid_match else ""
    passed = decision == gold_decision and pmid == str(gold_pmid)
    if passed:
        return True, "ok"
    return False, f"answer={decision or 'missing'} pmid={pmid or 'missing'}，预期 {gold_decision}/{gold_pmid}"


def check_route(actual: str, expected: str) -> tuple[bool, str]:
    if actual == expected:
        return True, "ok"
    return False, f"实际 route {actual or 'missing'}，预期 {expected}"


def check_decision(actual: str, expected: tuple[str, ...]) -> tuple[bool, str]:
    if actual in expected:
        return True, "ok"
    return False, f"实际档位 {actual or 'missing'}，预期 {'/'.join(expected)}"


def check_citation_numbering(verification: dict) -> tuple[bool, str]:
    error = str(verification.get("citation_error") or "")
    if error:
        return False, error
    return True, "ok"
