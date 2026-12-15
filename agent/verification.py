"""核验答案的标识符是否来自本轮原始响应。

包一层技能脚本 `skills/evidence-discipline/scripts/verify.py`：写临时答案文件、用参数列表
调脚本、把 JSON 读回来。子进程不经过 shell，答案内容不会变成命令。
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERIFY_SCRIPT = ROOT / "skills" / "evidence-discipline" / "scripts" / "verify.py"
DEFAULT_RESPONSES = ROOT / ".tmp" / "responses"


def verify_answer(answer: str, since: float, responses: Path | None = None, timeout: int = 120) -> dict:
    """返回 verify.py 的 JSON；脚本失败时给 error 字段，不抛异常打断闭环。"""
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as handle:
        handle.write(answer or "")
        path = Path(handle.name)
    command = [sys.executable, str(VERIFY_SCRIPT), "--answer-file", str(path), "--since", str(since)]
    if responses is not None:
        command.extend(["--responses", str(responses)])
    try:
        proc = subprocess.run(
            command,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "error": f"{type(exc).__name__}: {exc}",
            "cited": [],
            "unverified": [],
            "verified_count": 0,
            "coverage": 0.0,
            "ledger_size": 0,
            "ledger": [],
        }
    finally:
        path.unlink(missing_ok=True)
    if proc.returncode != 0:
        return {
            "error": (proc.stderr or proc.stdout or "").strip()[:500],
            "cited": [],
            "unverified": [],
            "verified_count": 0,
            "coverage": 0.0,
            "ledger_size": 0,
            "ledger": [],
        }
    try:
        result = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return {
            "error": f"核验输出不是 JSON：{exc}",
            "cited": [],
            "unverified": [],
            "verified_count": 0,
            "coverage": 0.0,
            "ledger_size": 0,
            "ledger": [],
        }
    for key in ("cited", "unverified", "ledger"):
        result.setdefault(key, [])
    result.setdefault("verified_count", 0)
    result.setdefault("coverage", 0.0)
    result.setdefault("ledger_size", len(result.get("ledger", [])))
    return result


def summarize(verification: dict) -> dict:
    """事件与界面只带摘要，不把整本台账塞进每一条事件。"""
    return {
        "cited": list(verification.get("cited") or []),
        "unverified": list(verification.get("unverified") or []),
        "verified_count": int(verification.get("verified_count") or 0),
        "coverage": float(verification.get("coverage") or 0.0),
        "ledger_size": int(verification.get("ledger_size") or 0),
        "citation_error": verification.get("citation_error", ""),
        "citation_numbers": list(verification.get("citation_numbers") or []),
        "error": verification.get("error", ""),
    }
