#!/usr/bin/env python3
"""gnomAD 与 ClinVar 查询助手。只用标准库，任何 python3 都能跑。

用法：
  python3 skills/gnomad-clinvar/scripts/gnomad.py gene APOE
  python3 skills/gnomad-clinvar/scripts/gnomad.py variant rs429358
  python3 skills/gnomad-clinvar/scripts/gnomad.py clinvar "Alzheimer disease" 10
  python3 skills/gnomad-clinvar/scripts/gnomad.py clinvar-gene APOE 10

原始响应存进 .tmp/responses/，文件名打印在输出末尾，供核验脚本扫台账。
"""

import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

GNOMAD_URL = "https://gnomad.broadinstitute.org/api"
CLINVAR_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
OUT = Path(__file__).resolve().parents[3] / ".tmp" / "responses"
DATASET = "gnomad_r4"
GENOME = "GRCh38"

GENE_QUERY = """query($symbol:String!){
  gene(gene_symbol:$symbol, reference_genome:GRCh38){
    gene_id symbol name
    gnomad_constraint { pLI oe_lof oe_lof_upper }
    clinvar_variants { variant_id clinvar_variation_id clinical_significance gold_stars hgvsc hgvsp major_consequence }
  }
}"""
VARIANT_SEARCH = """query($q:String!){
  variant_search(query:$q, dataset:gnomad_r4){ variant_id }
}"""
VARIANT_QUERY = """query($id:String!){
  variant(variantId:$id, dataset:gnomad_r4){
    variantId rsid
    joint { ac an homozygote_count }
    transcript_consequences { gene_symbol gene_id major_consequence hgvsc hgvsp }
  }
}"""


def save(name: str, body: str) -> Path:
    """原始响应带毫秒时间戳落盘，多次查询不互相覆盖，台账只增不减。"""
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"{name}-{int(time.time() * 1000)}.json"
    path.write_text(body, encoding="utf-8")
    return path


def post_graphql(query: str, variables: dict, name: str) -> dict:
    request = urllib.request.Request(
        GNOMAD_URL,
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        raw = response.read().decode("utf-8", errors="replace")
    path = save(f"gnomad-{name}", raw)
    payload = json.loads(raw)
    if "errors" in payload:
        sys.exit(f"gnomAD 接口报错：{payload['errors'][0]['message']}\n原始响应：{path}")
    print(f"原始响应：{path}")
    return payload["data"]


def get_eutils(endpoint: str, params: dict, name: str) -> dict:
    url = f"{CLINVAR_BASE}/{endpoint}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(url, timeout=60) as response:
        raw = response.read().decode("utf-8", errors="replace")
    path = save(f"clinvar-{name}", raw)
    print(f"原始响应：{path}")
    return json.loads(raw)


def write_rows(rows: list[str], stem: str) -> None:
    """渲染出的行另存 .txt：台账扫文本里的 ENSG / MONDO，JSON 里的裸数字扫不到。"""
    if not rows:
        return
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"{stem}-{int(time.time() * 1000)}.txt"
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    print(f"渲染行：{path}")


def normalize_mondo(raw: str) -> str:
    """ClinVar 的 trait_xref 写 MONDO:0011913，台账匹配的是 MONDO_0011913。"""
    return raw.replace(":", "_")


def slug(text: str) -> str:
    """检索词进文件名前压成安全片段：只留 ASCII 字母数字与连字符，避免路径字符。"""
    kept = [c if c.isascii() and c.isalnum() else "-" for c in text]
    return "".join(kept).strip("-")[:60] or "query"


def trait_text(record: dict) -> str:
    parts = []
    for trait in (record.get("germline_classification") or {}).get("trait_set") or []:
        name = trait.get("trait_name") or ""
        mondo = [
            normalize_mondo(x["db_id"])
            for x in trait.get("trait_xrefs") or []
            if x.get("db_source") == "MONDO" and x.get("db_id")
        ]
        parts.append(f"{name} ({', '.join(mondo)})" if mondo else name)
    return "; ".join(p for p in parts if p) or "-"


def cmd_gene(symbol: str) -> None:
    data = post_graphql(GENE_QUERY, {"symbol": symbol}, f"gene-{symbol}")
    gene = data.get("gene")
    if not gene:
        sys.exit(f"gnomAD 没有找到基因 {symbol}")
    constraint = gene.get("gnomad_constraint") or {}
    variants = gene.get("clinvar_variants") or []
    p_li = constraint.get("pLI")
    loeuf = constraint.get("oe_lof_upper")
    header = (
        f"{gene['symbol']}\t{gene['gene_id']}\t"
        f"pLI={p_li if p_li is not None else '-'}\t"
        f"LOEUF={loeuf if loeuf is not None else '-'}\tClinVar 变异 {len(variants)} 条"
    )
    rows = [header]
    seen = set()
    for item in variants:
        key = (item.get("variant_id"), item.get("clinical_significance"))
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            f"{item.get('clinvar_variation_id') or item.get('variant_id')}\t{item.get('variant_id')}\t"
            f"{item.get('clinical_significance')}\tstars={item.get('gold_stars')}\t"
            f"{item.get('hgvsc') or '-'}\t{item.get('hgvsp') or '-'}\t{item.get('major_consequence') or '-'}"
        )
    print("\n".join(rows))
    write_rows(rows, f"gnomad-gene-{symbol}")


def cmd_variant(rsid: str) -> None:
    search = post_graphql(VARIANT_SEARCH, {"q": rsid}, f"variant-search-{rsid}")
    hits = search.get("variant_search") or []
    if not hits:
        sys.exit(f"gnomAD 没有找到变异 {rsid}")
    variant_id = hits[0]["variant_id"]
    data = post_graphql(VARIANT_QUERY, {"id": variant_id}, f"variant-{variant_id}")
    variant = data.get("variant")
    if not variant:
        sys.exit(f"gnomAD 没有找到变异 {variant_id}")
    joint = variant.get("joint") or {}
    ac, an = joint.get("ac"), joint.get("an")
    af = round(ac / an, 6) if isinstance(ac, int) and isinstance(an, int) and an else None
    consequences = variant.get("transcript_consequences") or []
    first = consequences[0] if consequences else {}
    row = "\t".join(
        [
            variant.get("rsid") or rsid,
            variant.get("variantId") or variant_id,
            first.get("gene_symbol") or "-",
            first.get("gene_id") or "-",
            first.get("major_consequence") or "-",
            first.get("hgvsc") or "-",
            first.get("hgvsp") or "-",
            f"AC={ac if ac is not None else '-'}",
            f"AN={an if an is not None else '-'}",
            f"AF={af if af is not None else '-'}",
            f"homozygotes={joint.get('homozygote_count') if joint.get('homozygote_count') is not None else '-'}",
        ]
    )
    print(row)
    write_rows([row], f"gnomad-variant-{variant_id}")


def cmd_clinvar(term: str, limit: int) -> None:
    name = slug(term)
    search = get_eutils(
        "esearch.fcgi",
        {"db": "clinvar", "term": term, "retmode": "json", "retmax": limit, "sort": "relevance"},
        f"search-{name}",
    )
    ids = (search.get("esearchresult") or {}).get("idlist") or []
    print(f"ClinVar 检索「{term}」命中 {search['esearchresult'].get('count')} 条，本次取 {len(ids)} 条")
    if not ids:
        return
    summary = get_eutils(
        "esummary.fcgi", {"db": "clinvar", "id": ",".join(ids), "retmode": "json"}, f"summary-{name}"
    )
    result = summary.get("result") or {}
    rows = []
    for uid in result.get("uids") or []:
        record = result.get(uid) or {}
        genes = record.get("genes") or []
        gene = genes[0].get("symbol") if genes else "-"
        classification = (record.get("germline_classification") or {}).get("description") or "-"
        review = (record.get("germline_classification") or {}).get("review_status") or "-"
        rows.append(
            f"{record.get('accession') or uid}\t{gene}\t{classification}\t{review}\t{trait_text(record)}"
        )
    print("\n".join(rows))
    write_rows(rows, f"clinvar-summary-{name}")


def main(argv: list[str]) -> None:
    if len(argv) < 2:
        sys.exit(__doc__)
    cmd, args = argv[1], argv[2:]

    if cmd == "gene":
        cmd_gene(args[0])
    elif cmd == "variant":
        cmd_variant(args[0])
    elif cmd == "clinvar":
        cmd_clinvar(args[0], int(args[1]) if len(args) > 1 else 10)
    elif cmd == "clinvar-gene":
        cmd_clinvar(f"{args[0]}[gene]", int(args[1]) if len(args) > 1 else 10)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
