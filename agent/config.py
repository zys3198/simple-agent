import json
import os
from pathlib import Path

DEFAULT_CONTEXT_WINDOW = 128_000


def _provider() -> dict:
    models_json = Path.home() / ".pi" / "agent" / "models.json"
    providers = json.loads(models_json.read_text(encoding="utf-8"))["providers"]
    return providers[os.environ.get("BIOAGENT_PROVIDER", "magpie")]


def gateway_config() -> tuple[str, str]:
    """模型网关地址与凭据：优先环境变量，其次本机 pi 的 provider 配置。"""
    base_url = os.environ.get("BIOAGENT_BASE_URL")
    api_key = os.environ.get("BIOAGENT_API_KEY")
    if base_url and api_key:
        return base_url, api_key
    provider = _provider()
    return base_url or provider["baseUrl"], api_key or provider["apiKey"]


def context_window_tokens() -> int:
    """上下文窗口（token）：BIOAGENT_CONTEXT_WINDOW 覆盖，未设用默认值；值不合法就报错。"""
    raw = os.environ.get("BIOAGENT_CONTEXT_WINDOW")
    if raw is None or not raw.strip():
        return DEFAULT_CONTEXT_WINDOW
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"BIOAGENT_CONTEXT_WINDOW 应为正整数，实际是 {raw!r}") from exc
    if value <= 0:
        raise ValueError(f"BIOAGENT_CONTEXT_WINDOW 应为正整数，实际是 {value}")
    return value


def available_models() -> list[dict]:
    """同一网关下可切换的模型，取自同一份 provider 配置。"""
    return [{"id": m["id"], "name": m.get("name", m["id"])} for m in _provider().get("models") or []]
