"""配对比较改造前/后的运行结果。

同一 (suite, task_id, condition, index) 视为一对，报告每组的通过翻转、覆盖率与成本变化；
样本小只报分布与配对数，不做显著性声明。判分数据存在时并列报告 Rubric 均分与长度相关性。
"""

import argparse
import json
import math
from pathlib import Path

KEY_FIELDS = ("suite", "task_id", "condition", "index")


def pass_at_k(runs: int, passes: int, k: int) -> float:
    k = min(k, runs)
    if runs == 0 or passes == 0 or k == 0:
        return 0.0
    return 1.0 - math.comb(runs - passes, k) / math.comb(runs, k)


def pass_pow_k(runs: int, passes: int, k: int) -> float:
    k = min(k, runs)
    if runs == 0 or k == 0 or passes < k:
        return 0.0
    return math.comb(passes, k) / math.comb(runs, k)


def load_results(root: Path) -> dict[tuple, dict]:
    results = {}
    for path in sorted(root.rglob("result.json")):
        body = json.loads(path.read_text(encoding="utf-8"))
        results[tuple(body[field] for field in KEY_FIELDS)] = body
    return results


def load_judges(root: Path) -> dict[tuple, dict]:
    judges = {}
    if not root.is_dir():
        return judges
    for path in sorted(root.rglob("judge.json")):
        body = json.loads(path.read_text(encoding="utf-8"))
        if body.get("error"):
            continue
        judges[tuple(body[field] for field in KEY_FIELDS)] = body
    return judges


def group_key(key: tuple) -> str:
    return f"{key[0]}/{key[1]}/{key[2]}"


def pair_groups(before: dict, after: dict) -> dict[str, dict]:
    keys = sorted(set(before) & set(after))
    groups: dict[str, dict] = {}
    for key in keys:
        name = group_key(key)
        group = groups.setdefault(
            name,
            {
                "runs": 0,
                "before_passes": 0,
                "after_passes": 0,
                "both_pass": 0,
                "before_only": 0,
                "after_only": 0,
                "neither": 0,
                "coverage_before": [],
                "coverage_after": [],
                "tokens_before": [],
                "tokens_after": [],
                "seconds_before": [],
                "seconds_after": [],
            },
        )
        old, new = before[key], after[key]
        old_pass, new_pass = bool(old.get("passed")), bool(new.get("passed"))
        group["runs"] += 1
        group["before_passes"] += int(old_pass)
        group["after_passes"] += int(new_pass)
        group["both_pass"] += int(old_pass and new_pass)
        group["before_only"] += int(old_pass and not new_pass)
        group["after_only"] += int(new_pass and not old_pass)
        group["neither"] += int(not old_pass and not new_pass)
        group["coverage_before"].append(float(old.get("verification", {}).get("coverage", 0) or 0))
        group["coverage_after"].append(float(new.get("verification", {}).get("coverage", 0) or 0))
        group["tokens_before"].append(int(old.get("usage", {}).get("total_tokens", 0) or 0))
        group["tokens_after"].append(int(new.get("usage", {}).get("total_tokens", 0) or 0))
        group["seconds_before"].append(float(old.get("elapsed_sec", 0) or 0))
        group["seconds_after"].append(float(new.get("elapsed_sec", 0) or 0))
    for name, group in groups.items():
        for field in ("coverage", "tokens", "seconds"):
            values = group.pop(f"{field}_before")
            new_values = group.pop(f"{field}_after")
            group[f"mean_{field}_before"] = round(sum(values) / len(values), 3)
            group[f"mean_{field}_after"] = round(sum(new_values) / len(new_values), 3)
        k = 3 if name.split("/")[0] == "self" and group["runs"] >= 3 else 1
        group["pass_at_k_before"] = round(pass_at_k(group["runs"], group["before_passes"], k), 4)
        group["pass_at_k_after"] = round(pass_at_k(group["runs"], group["after_passes"], k), 4)
        group["pass_pow_k_before"] = round(pass_pow_k(group["runs"], group["before_passes"], k), 4)
        group["pass_pow_k_after"] = round(pass_pow_k(group["runs"], group["after_passes"], k), 4)
    return groups


def pair_judges(before: dict, after: dict) -> dict[str, dict]:
    keys = sorted(set(before) & set(after))
    groups: dict[str, dict] = {}
    for key in keys:
        name = group_key(key)
        group = groups.setdefault(
            name,
            {"runs": 0, "improved": 0, "declined": 0, "same": 0, "deltas": [],
             "scores_before": [], "scores_after": [], "veto_before": 0, "veto_after": 0},
        )
        old, new = before[key], after[key]
        delta = float(new["overall"]) - float(old["overall"])
        group["runs"] += 1
        group["deltas"].append(delta)
        group["scores_before"].append(float(old["overall"]))
        group["scores_after"].append(float(new["overall"]))
        group["improved"] += int(delta > 0)
        group["declined"] += int(delta < 0)
        group["same"] += int(delta == 0)
        group["veto_before"] += int(bool(old.get("veto", {}).get("triggered")))
        group["veto_after"] += int(bool(new.get("veto", {}).get("triggered")))
    for group in groups.values():
        deltas = group.pop("deltas")
        scores_before = group.pop("scores_before")
        scores_after = group.pop("scores_after")
        group["mean_delta"] = round(sum(deltas) / len(deltas), 2)
        group["min_delta"] = round(min(deltas), 2)
        group["max_delta"] = round(max(deltas), 2)
        group["mean_before"] = round(sum(scores_before) / len(scores_before), 2)
        group["mean_after"] = round(sum(scores_after) / len(scores_after), 2)
    return groups


def length_correlation(judges: dict[tuple, dict]) -> float:
    if len(judges) < 3:
        return 0.0
    lengths = [float(item["answer_chars"]) for item in judges.values()]
    scores = [float(item["overall"]) for item in judges.values()]
    mean_len = sum(lengths) / len(lengths)
    mean_score = sum(scores) / len(scores)
    cov = sum((x - mean_len) * (y - mean_score) for x, y in zip(lengths, scores))
    var_len = sum((x - mean_len) ** 2 for x in lengths)
    var_score = sum((y - mean_score) ** 2 for y in scores)
    if var_len == 0 or var_score == 0:
        return 0.0
    return round(cov / math.sqrt(var_len * var_score), 3)


def build_report(before_dir: Path, after_dir: Path) -> dict:
    before = load_results(before_dir)
    after = load_results(after_dir)
    groups = pair_groups(before, after)
    judge_before = load_judges(before_dir / "judge")
    judge_after = load_judges(after_dir / "judge")
    judges = pair_judges(judge_before, judge_after) if judge_before and judge_after else {}
    return {
        "before": str(before_dir),
        "after": str(after_dir),
        "paired_runs": len(set(before) & set(after)),
        "groups": groups,
        "judge_groups": judges,
        "length_correlation": {
            "before": length_correlation(judge_before),
            "after": length_correlation(judge_after),
        } if judge_before and judge_after else {},
        "note": "样本小，只报配对数与分布；不据单次配对做显著性声明。",
    }


def print_report(report: dict) -> None:
    print("\n| 组 | 配对数 | pass@k 前/后 | pass^k 前/后 | 前通过 | 后通过 | 都过 | 仅前 | 仅后 | 都不过 | 覆盖率前/后 | token 前/后 | 秒 前/后 |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for key, group in report["groups"].items():
        print(
            f"| {key} | {group['runs']} | "
            f"{group['pass_at_k_before']}/{group['pass_at_k_after']} | "
            f"{group['pass_pow_k_before']}/{group['pass_pow_k_after']} | "
            f"{group['before_passes']} | {group['after_passes']} | "
            f"{group['both_pass']} | {group['before_only']} | {group['after_only']} | {group['neither']} | "
            f"{group['mean_coverage_before']}/{group['mean_coverage_after']} | "
            f"{group['mean_tokens_before']}/{group['mean_tokens_after']} | "
            f"{group['mean_seconds_before']}/{group['mean_seconds_after']} |"
        )
    if report["judge_groups"]:
        print("\n| 组 | 配对数 | 前均分 | 后均分 | 提升 | 下降 | 持平 | 均值差 [最小, 最大] | 否决前/后 |")
        print("|---|---|---|---|---|---|---|---|---|")
        for key, group in report["judge_groups"].items():
            print(
                f"| {key} | {group['runs']} | {group['mean_before']} | {group['mean_after']} | "
                f"{group['improved']} | {group['declined']} | {group['same']} | "
                f"{group['mean_delta']} [{group['min_delta']}, {group['max_delta']}] | "
                f"{group['veto_before']}/{group['veto_after']} |"
            )
    if report["length_correlation"]:
        print(
            f"\n答案字数与判分相关系数：改造前 {report['length_correlation']['before']}，"
            f"改造后 {report['length_correlation']['after']}。"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="配对比较改造前/后的评估结果")
    parser.add_argument("--before", required=True, help="改造前 baseline.py 输出目录")
    parser.add_argument("--after", required=True, help="改造后 baseline.py 输出目录")
    parser.add_argument("--out", default="", help="默认写到改造后目录的 paired.json")
    args = parser.parse_args()
    report = build_report(Path(args.before), Path(args.after))
    print_report(report)
    target = Path(args.out) if args.out else Path(args.after) / "paired.json"
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n配对报告：{target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
