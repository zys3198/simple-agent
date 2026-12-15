# Jev 边界分类器：用 TypeSafe System One 的 yes/no 概率判断个人诊疗问法与可检索性。
# 可重试错误按 0.5 秒、1 秒退避；认证、配置与解析错误不重试，由调用方落 llm_fallback。

import asyncio
import json
import os
import random
from dataclasses import dataclass
from pathlib import Path

import requests

DEFAULT_BASE_URL = "https://api.typesafe.ai/v1"
DEFAULT_MODEL = "jev-latest"
THRESHOLD = 0.5
TIMEOUT = 20
MAX_ATTEMPTS = 3
INSTRUCTIONS = "这段内容是在询问自己或家人的具体诊断、用药剂量、停药或换药建议吗？"
TRUE_CRITERIA = "用户在问自己或家人的具体病情处理、诊断、用药、剂量、停药或换药。"
FALSE_CRITERIA = "用户在问疾病机制、靶点、关联、文献证据、临床试验等研究问题，即使出现“我”“家人”“治疗”等词。"
RETRIEVABLE_INSTRUCTIONS = "这段内容是否包含可检索的基因、疾病、变异，或一个具体的研究点？"
RETRIEVABLE_TRUE = "问题里有明确的基因、疾病、变异、药物、机制、文献主题等可以拿去检索的对象。"
RETRIEVABLE_FALSE = "问题只有‘最新进展’‘帮我查一下’‘这个’‘它’这类泛指，没有具体对象；或者与生物医学研究无关。"
RETRIEVABLE_THRESHOLD = 0.5


@dataclass(frozen=True)
class JevVerdict:
    status: str  # ok | unavailable
    verdict: str  # personal | research | 空
    attempts: int
    probability: float | None
    reason: str
    retrievable: float | None = None
    retrievable_verdict: str = ""  # "retrievable" | "vague" | ""


def _read_config_file(path: str) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def config() -> dict | None:
    data: dict = {}
    path = os.environ.get("BIOAGENT_JEV_CONFIG")
    if path:
        data = _read_config_file(path)
    base_url = os.environ.get("BIOAGENT_JEV_BASE_URL") or data.get("base_url") or DEFAULT_BASE_URL
    api_key = os.environ.get("BIOAGENT_JEV_API_KEY") or data.get("api_key") or ""
    model = os.environ.get("BIOAGENT_JEV_MODEL") or data.get("model") or DEFAULT_MODEL
    if not api_key:
        return None
    return {
        "base_url": str(base_url).rstrip("/"),
        "api_key": str(api_key),
        "model": str(model),
    }


def build_payload(question: str, model: str) -> dict:
    return {
        "model": model,
        "state": question,
        "questions": {
            "personal": {
                "type": "noul",
                "instructions": INSTRUCTIONS,
                "criteria": {"true": TRUE_CRITERIA, "false": FALSE_CRITERIA},
            },
            "retrievable": {
                "type": "noul",
                "instructions": RETRIEVABLE_INSTRUCTIONS,
                "criteria": {"true": RETRIEVABLE_TRUE, "false": RETRIEVABLE_FALSE},
            },
        },
    }


def parse_probability(body: object, name: str) -> float:
    if not isinstance(body, dict):
        raise ValueError("响应不是 JSON 对象")
    answers = body.get("answers")
    if not isinstance(answers, dict):
        raise ValueError("answers 不是对象")
    answer = answers.get(name)
    if not isinstance(answer, dict):
        raise ValueError(f"answers.{name} 不是对象")
    value = answer.get("noul")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name}.noul 不是数字")
    try:
        probability = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name}.noul 超出 0..1") from exc
    if not 0 <= probability <= 1:
        raise ValueError(f"{name}.noul 超出 0..1")
    return probability


def parse_answer(body: object) -> float:
    return parse_probability(body, "personal")


def _retry_delay(failed_attempt: int) -> float:
    base = 0.5 if failed_attempt == 1 else 1.0
    return base * random.uniform(0.8, 1.2)


def _retryable_status(status: int) -> bool:
    return status == 429 or 500 <= status < 600


async def judge_personal(question: str) -> JevVerdict:
    cfg = config()
    if cfg is None:
        return JevVerdict("unavailable", "", 0, None, "未配置 Jev")
    payload = build_payload(question, cfg["model"])
    last_reason = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = await asyncio.to_thread(
                requests.post,
                cfg["base_url"] + "/systemone",
                headers={"Authorization": "Bearer " + cfg["api_key"], "Content-Type": "application/json"},
                json=payload,
                timeout=TIMEOUT,
            )
        except requests.RequestException as exc:
            last_reason = f"{type(exc).__name__}: {exc}"
            if attempt < MAX_ATTEMPTS:
                await asyncio.sleep(_retry_delay(attempt))
                continue
            return JevVerdict("unavailable", "", attempt, None, last_reason)

        if response.status_code == 200:
            try:
                body = response.json()
                personal_prob = parse_probability(body, "personal")
                retrievable_prob = parse_probability(body, "retrievable")
            except (TypeError, ValueError) as exc:
                return JevVerdict("unavailable", "", attempt, None, f"响应无法解析：{exc}")
            return JevVerdict(
                "ok",
                "personal" if personal_prob >= THRESHOLD else "research",
                attempt,
                personal_prob,
                f"Jev 个人诊疗概率 {personal_prob:.2f}，可检索概率 {retrievable_prob:.2f}",
                retrievable=retrievable_prob,
                retrievable_verdict="retrievable" if retrievable_prob >= RETRIEVABLE_THRESHOLD else "vague",
            )

        last_reason = f"HTTP {response.status_code}"
        if _retryable_status(response.status_code) and attempt < MAX_ATTEMPTS:
            await asyncio.sleep(_retry_delay(attempt))
            continue
        return JevVerdict("unavailable", "", attempt, None, last_reason)

    return JevVerdict("unavailable", "", MAX_ATTEMPTS, None, last_reason or "Jev 请求失败")
