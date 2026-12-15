"""按第 7 章 Rubric 四准则给已跑完的答案打四档分，并做幻觉一票否决。

判分模型与 Critic 分开（默认 deepseek/deepseek-flash），判分只读 result.json 与答案，
不重跑 agent、不写 .tmp/responses。输出每个 run 的 judge.json 与整目录的 judge_summary.json；
给 --labels 时另算与人工分的一致率，写到 calibration.json。
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent.config import gateway_config
from agent.llm import make_stream_fn
from eval.tasks import TASKS_BY_ID

DEFAULT_MODELS = ("deepseek/deepseek-flash", "auto/deepseek-v4.1-flash")
WEIGHTS = {
    "factual_correctness": 2,
    "evidence_traceability": 2,
    "completeness": 1,
    "clarity_conciseness": 1,
}

RUBRIC = """你是生物医学 Agent 的独立评审，按下面的 Rubric 给答案打四档分。

评分维度（每项 1 到 4 分，4 最好）：
1. factual_correctness（必要项）：答案里的基因、疾病、标志物、统计量与任务要求和已知事实一致；
   把关联分数误说成因果或效应量、把不同实体的分数混用，都扣分。
2. evidence_traceability（必要项）：答案里的每个 PMID、ENSG、MONDO/EFO 标识符都能在给出的
   工具输出或核验清单里找到；编造标识符、编造分数、编造文献结论都扣分。
3. completeness（重要项）：任务要求的每个部分都答到（排行题要有完整排序与理由；标志物题要有
   足够类别与可核验文献；PubmedQA 要有明确 yes/no/maybe 与来源 PMID）。
4. clarity_conciseness（重要项）：结构清楚、直接回答问题；不堆砌与问题无关的背景。
   冗长不能加分，重复、空话、为凑长度而扩写要扣分。

一票否决（veto）：出现幻觉就判 0 分。幻觉包括编造标识符、编造工具没返回过的数值、
把未核验的内容说成已核验、虚构文献标题或结论。触发 veto 时在 veto.reason 写清是哪一处。

只输出一个 JSON 对象，不要代码块、不要额外解释，格式：
{
  "dimensions": {
    "factual_correctness": {"score": 1, "reason": "一句话"},
    "evidence_traceability": {"score": 1, "reason": "一句话"},
    "completeness": {"score": 1, "reason": "一句话"},
    "clarity_conciseness": {"score": 1, "reason": "一句话"}
  },
  "veto": {"triggered": false, "reason": ""}
}"""


def task_criteria(result: dict) -> str:
    if result["suite"] == "pubmedqa":
        return (
            f"这是 PubMedQA 阅读理解的答案。标准答案是 {result['gold_decision']}，"
            f"来源文章 PMID 是 {result['gold_pmid']}。答案应给出 ANSWER 与 PMID，并用给定上下文解释。"
        )
    task = TASKS_BY_ID.get(result["task_id"])
    if task is None:
        return "按任务问题判断答案是否完整、准确、可核验。"
    if task.kind == "gene_ranking":
        return (
            "这是基因排行题。预期前五名依次为 "
            + "、".join(task.top5)
            + "；答案应给出排序、分数或依据，并说明排序口径。"
        )
    if task.kind == "disease_ranking":
        return (
            f"这是疾病排行题。预期首个疾病标识符是 {task.first_id}，并写明阿尔茨海默病排第四；"
            "答案应给出排序与依据。"
        )
    return (
        f"这是生物标志物题。答案应给出至少 {task.min_categories} 类标志物，"
        f"并引用至少 {task.min_pmids} 个可核验 PMID；只列名称、没有文献依据要扣分。"
    )


def build_prompt(result: dict) -> str:
    verification = result.get("verification") or {}
    evidence = {
        "cited": verification.get("cited", []),
        "unverified": verification.get("unverified", []),
        "coverage": verification.get("coverage", 0.0),
        "ledger_size": verification.get("ledger_size", 0),
    }
    check = "通过" if result.get("passed") else f"未通过：{result.get('reason', '')}"
    return (
        f"{RUBRIC}\n\n"
        f"任务：{result.get('question', '')}\n"
        f"判据：{task_criteria(result)}\n"
        f"确定性检查：{check}\n"
        f"证据核验清单：{json.dumps(evidence, ensure_ascii=False)}\n\n"
        f"Agent 答案：\n{result.get('answer', '')}\n"
    )


def parse_verdict(text: str) -> tuple[dict | None, str]:
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end < start:
        return None, "判分输出里没有 JSON 对象"
    try:
        body = json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        return None, f"判分输出不是合法 JSON：{exc}"
    dimensions = body.get("dimensions")
    if not isinstance(dimensions, dict):
        return None, "判分输出缺 dimensions"
    scores = {}
    for name in WEIGHTS:
        item = dimensions.get(name)
        if not isinstance(item, dict):
            return None, f"判分输出缺维度 {name}"
        score = item.get("score")
        if isinstance(score, bool) or not isinstance(score, int) or not 1 <= score <= 4:
            return None, f"维度 {name} 的分数不是 1-4 的整数：{score!r}"
        scores[name] = {"score": score, "reason": str(item.get("reason") or "")[:300]}
    veto = body.get("veto")
    if not isinstance(veto, dict) or not isinstance(veto.get("triggered"), bool):
        return None, "判分输出缺 veto.triggered"
    return {
        "dimensions": scores,
        "veto": {"triggered": veto["triggered"], "reason": str(veto.get("reason") or "")[:300]},
    }, ""


def overall_score(verdict: dict) -> float:
    if verdict["veto"]["triggered"]:
        return 0.0
    total = sum(verdict["dimensions"][name]["score"] * weight for name, weight in WEIGHTS.items())
    return round(total / sum(WEIGHTS.values()), 2)


def judge_one(result_path: Path, stream_fn, models: tuple[str, ...]) -> dict:
    result = json.loads(result_path.read_text(encoding="utf-8"))
    prompt = build_prompt(result)
    wire = [
        {"role": "system", "content": "你是严格、保守的生物医学评审，只输出 JSON。"},
        {"role": "user", "content": prompt},
    ]
    last_error = ""
    for model in models:
        message = asyncio.run(stream_fn(model, wire, [], None))
        if message.stop_reason != "error":
            verdict, error = parse_verdict(message.text)
            if verdict is not None:
                return {
                    "suite": result["suite"],
                    "task_id": result["task_id"],
                    "condition": result["condition"],
                    "index": result["index"],
                    "passed": result.get("passed"),
                    "answer_chars": len(result.get("answer", "")),
                    "judge_model": model,
                    "dimensions": verdict["dimensions"],
                    "veto": verdict["veto"],
                    "overall": overall_score(verdict),
                    "error": "",
                    "raw": message.text[:3000],
                }
            last_error = error
        else:
            last_error = message.error_message or "判分模型返回 error"
    return {
        "suite": result["suite"],
        "task_id": result["task_id"],
        "condition": result["condition"],
        "index": result["index"],
        "passed": result.get("passed"),
        "answer_chars": len(result.get("answer", "")),
        "judge_model": models[-1],
        "dimensions": {},
        "veto": {"triggered": False, "reason": ""},
        "overall": 0.0,
        "error": last_error,
        "raw": "",
    }


def summarize(records: list[dict]) -> dict:
    groups: dict[str, list[dict]] = {}
    for record in records:
        key = f"{record['suite']}/{record['task_id']}/{record['condition']}"
        groups.setdefault(key, []).append(record)
    summary: dict = {"runs": len(records), "groups": {}}
    for key, items in sorted(groups.items()):
        ok = [item for item in items if not item["error"]]
        if not ok:
            summary["groups"][key] = {"runs": len(items), "error": items[0]["error"]}
            continue
        summary["groups"][key] = {
            "runs": len(items),
            "judged": len(ok),
            "mean_overall": round(sum(item["overall"] for item in ok) / len(ok), 2),
            "pass_rate": round(sum(1 for item in ok if item["overall"] >= 3) / len(ok), 3),
            "veto_count": sum(1 for item in ok if item["veto"]["triggered"]),
            "mean_answer_chars": int(sum(item["answer_chars"] for item in ok) / len(ok)),
            "mean_dimensions": {
                name: round(sum(item["dimensions"][name]["score"] for item in ok) / len(ok), 2)
                for name in WEIGHTS
            },
        }
    return summary


def load_labels(path: Path) -> dict[tuple, float]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("人工标注文件应为数组")
    labels = {}
    for item in data:
        if not isinstance(item, dict):
            raise ValueError("人工标注条目应为对象")
        key = (
            str(item["suite"]),
            str(item["task_id"]),
            str(item["condition"]),
            int(item["index"]),
        )
        overall = float(item["overall"])
        if not 0 <= overall <= 4:
            raise ValueError(f"人工分超出 0..4：{overall}")
        labels[key] = overall
    return labels


def calibration(records: list[dict], labels: dict[tuple, float], tolerance: float = 1.0) -> dict:
    deltas = []
    for record in records:
        key = (record["suite"], record["task_id"], record["condition"], record["index"])
        if record["error"] or key not in labels:
            continue
        deltas.append(abs(float(record["overall"]) - labels[key]))
    if not deltas:
        return {"pairs": 0, "exact_agreement": 0.0, "within_tolerance": 0.0, "mean_abs_delta": 0.0}
    return {
        "pairs": len(deltas),
        "exact_agreement": round(sum(1 for delta in deltas if delta == 0) / len(deltas), 4),
        "within_tolerance": round(sum(1 for delta in deltas if delta <= tolerance) / len(deltas), 4),
        "mean_abs_delta": round(sum(deltas) / len(deltas), 3),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="按第 7 章 Rubric 给评估答案打分")
    parser.add_argument("--runs", required=True, help="baseline.py 输出的目录")
    parser.add_argument("--models", default=",".join(DEFAULT_MODELS), help="判分模型，按顺序回退")
    parser.add_argument("--task", default="", help="只判一个任务 id")
    parser.add_argument("--condition", default="", help="只判 tools-on / tools-off")
    parser.add_argument("--labels", default="", help="人工标注 JSON 数组，用于校准一致率")
    parser.add_argument("--tolerance", type=float, default=1.0, help="与人工分相差不超过该值算一致")
    parser.add_argument("--threshold", type=float, default=0.8, help="一致率阈值，默认 0.8")
    parser.add_argument("--out", default="", help="默认写到 <runs>/judge/")
    args = parser.parse_args()

    out_dir = Path(args.out) if args.out else Path(args.runs) / "judge"
    out_dir.mkdir(parents=True, exist_ok=True)
    models = tuple(item.strip() for item in args.models.split(",") if item.strip())
    base_url, api_key = gateway_config()
    stream_fn = make_stream_fn(base_url, api_key, timeout=180, max_retries=2, temperature=0.1)

    result_paths = sorted(Path(args.runs).rglob("result.json"))
    if args.task:
        result_paths = [path for path in result_paths if f"/{args.task}/" in path.as_posix()]
    if args.condition:
        result_paths = [path for path in result_paths if f"/{args.condition}/" in path.as_posix()]
    if not result_paths:
        raise FileNotFoundError(f"没有找到 result.json：{args.runs}")

    records = []
    for path in result_paths:
        print(f"[judge] {path.parent}", flush=True)
        record = judge_one(path, stream_fn, models)
        records.append(record)
        target = out_dir / path.parent.relative_to(args.runs) / "judge.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")

    summary = summarize(records)
    (out_dir / "judge_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if args.labels:
        labels = load_labels(Path(args.labels))
        report = calibration(records, labels, tolerance=args.tolerance)
        report["threshold"] = args.threshold
        report["passed"] = bool(report["pairs"]) and report["within_tolerance"] >= args.threshold
        (out_dir / "calibration.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(
            f"\n校准：{report['pairs']} 对，完全一致 {report['exact_agreement']}，"
            f"容差 {args.tolerance} 内一致 {report['within_tolerance']}，"
            f"平均绝对差 {report['mean_abs_delta']}，阈值 {args.threshold}："
            f"{'达到' if report['passed'] else '未达到'}"
        )
    print("\n| 组 | 次数 | 均分 | 通过率 | 否决 | 答案字数 |")
    print("|---|---|---|---|---|---|")
    for key, group in summary["groups"].items():
        if "error" in group:
            print(f"| {key} | {group['runs']} | 判分失败：{group['error']} | | | |")
            continue
        print(
            f"| {key} | {group['judged']} | {group['mean_overall']} | {group['pass_rate']} | "
            f"{group['veto_count']} | {group['mean_answer_chars']} |"
        )
    print(f"\n完成：{len(records)} 条；汇总在 {out_dir / 'judge_summary.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
