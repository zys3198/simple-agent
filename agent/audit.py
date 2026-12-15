"""每请求一份审计 JSON：只放计数、标识符与路径，不放开密钥、消息全文或原始响应。"""

import json
import os
import uuid
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AUDIT_ROOT = ROOT / ".tmp" / "audit"
RAW_DIR = ROOT / ".tmp" / "responses"
PROMPT_VERSION = "p3"
SKILL_VERSIONS = {
    "evidence-orchestration": "s1",
    "evidence-discipline": "s1",
    "open-targets-graphql": "s1",
    "pubmed-eutils": "s1",
    "gnomad-clinvar": "s1",
}


def new_request_id(now: datetime | None = None) -> str:
    moment = now or datetime.now()
    return f"{moment.strftime('%Y%m%d')}-{uuid.uuid4().hex[:6]}"


def _jev_payload(jev) -> dict:
    if jev is None:
        return {
            "status": "skipped",
            "attempts": 0,
            "probability": None,
            "retrievable": None,
            "retrievable_verdict": "",
            "reason": "",
        }
    return {
        "status": getattr(jev, "status", ""),
        "attempts": int(getattr(jev, "attempts", 0) or 0),
        "probability": getattr(jev, "probability", None),
        "retrievable": getattr(jev, "retrievable", None),
        "retrievable_verdict": getattr(jev, "retrievable_verdict", ""),
        "reason": getattr(jev, "reason", ""),
    }


def build_audit(
    result,
    *,
    started_at: datetime,
    question_chars: int,
    removed_control_chars: int,
    timings: dict,
    raw_dir: Path = RAW_DIR,
) -> dict:
    """把 PipelineResult 压成审计载荷；字段与设计稿 2.9.4 对齐。"""
    fusion = result.fusion
    verification = result.verification or {}
    critic = result.critic
    decision = result.decision
    route = result.route
    subagents = []
    for report in result.reports:
        subagents.append(
            {
                "prompt": report.task.prompt,
                "skills": list(report.task.skills),
                "called_tools": list(report.called_tools),
                "mode": getattr(report, "mode", "script"),
                "fallback_reason": getattr(report, "fallback_reason", ""),
                "status": report.status,
                "items": len(report.items),
                "ms": report.ms,
                "raw_files": list(report.raw_files),
            }
        )
    return {
        "request_id": result.request_id,
        "started_at": started_at.astimezone().isoformat(timespec="seconds"),
        "question_chars": question_chars,
        "removed_control_chars": removed_control_chars,
        "route": {
            "name": route.name,
            "source": route.source,
            "reason": route.reason,
        },
        "prompt_case": route.prompt_case,
        "boundary": result.boundary,
        "jev": _jev_payload(result.jev),
        "orchestrator": {
            "rounds": int(result.timings.get("orchestrator_rounds", 0) or 0),
            "tool_calls": int(result.timings.get("orchestrator_calls", 0) or 0),
            "stop_reason": result.stop_reason,
            "ms": int(result.timings.get("gather_ms", 0) or 0),
        },
        "subagents": subagents,
        "fusion": {
            "evidence_count": len(fusion.items),
            "sources": list(fusion.sources),
            "supported": len(fusion.supported),
            "external": len(fusion.external),
            "unverified": len(fusion.unverified),
            "coverage": float(fusion.coverage or 0.0),
            "gaps": len(fusion.gaps),
            "digest_truncated": bool(fusion.digest_truncated),
        },
        "verification": {
            "cited": len(verification.get("cited") or []),
            "unverified": len(verification.get("unverified") or []),
            "verified_count": int(verification.get("verified_count") or 0),
            "coverage": float(verification.get("coverage") or 0.0),
            "citation_error": verification.get("citation_error", ""),
            "error": verification.get("error", ""),
        },
        "critic": {
            "status": getattr(critic, "status", ""),
            "verdict": getattr(critic, "verdict", ""),
            "blocking": bool(getattr(critic, "blocking", False)),
            "model": getattr(critic, "model", ""),
            "reason": getattr(critic, "reason", ""),
        },
        "decision": {
            "level": decision.level,
            "reasons": list(decision.reasons),
            "checks": decision.checks,
        },
        "timing": {
            "route_ms": int(timings.get("route_ms", 0) or 0),
            "gather_ms": int(timings.get("gather_ms", 0) or 0),
            "answer_ms": int(timings.get("answer_ms", 0) or 0),
            "verify_ms": int(timings.get("verify_ms", 0) or 0),
            "critic_ms": int(timings.get("critic_ms", 0) or 0),
            "total_ms": int(timings.get("total_ms", 0) or 0),
        },
        "versions": {
            "prompt": PROMPT_VERSION,
            "skills": dict(SKILL_VERSIONS),
            "code": os.environ.get("BIOAGENT_CODE_VERSION", "unknown"),
        },
        "raw_dir": str(raw_dir.relative_to(ROOT)) if raw_dir.is_relative_to(ROOT) else str(raw_dir),
        "error": verification.get("error", ""),
    }


def write_audit(payload: dict, root: Path = AUDIT_ROOT) -> Path:
    """写 `.tmp/audit/<日期>/<request_id>.json`；失败由调用方决定是否影响交付。"""
    day = datetime.now().strftime("%Y%m%d")
    target = Path(root) / day / f"{payload['request_id']}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return target
