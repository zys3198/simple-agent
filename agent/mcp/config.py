"""MCP 配置：单层文件，默认 <容器>/.pi/mcp.json，BIOAGENT_MCP_CONFIG 可指别处。

形状照 pi 的 mcp.json：`mcpServers` 下每条用 command/args/env/cwd 表示 stdio，
用 url/headers 表示 HTTP；两者都支持 enabled / description / timeout / exposure / toolExposure。
`env` 与 `headers` 的值支持 `${VAR}` 取环境变量、`!命令` 取命令输出。
坏条目跳过并记一行诊断，不打断其它条目。
"""

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
EXPOSURES = ("direct", "deferred", "hidden")
# 配置里写 codemode 按 deferred 处理；pi 里 codemode 是另一种曝光，本内核不做执行层
EXPOSURE_ALIASES = {"codemode": "deferred", "codemode-deferred": "deferred"}
DEFAULT_EXPOSURE = "deferred"
DEFAULT_TIMEOUT = 60.0
ROOT = Path(__file__).resolve().parents[2]
CONTAINER = ROOT.parent.parent


@dataclass(frozen=True)
class ServerConfig:
    name: str
    kind: str  # stdio | http
    command: str = ""
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    cwd: str = ""
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    timeout: float = DEFAULT_TIMEOUT
    exposure: str = DEFAULT_EXPOSURE
    tool_exposure: dict[str, str] = field(default_factory=dict)
    description: str = ""


@dataclass
class ConfigLoad:
    servers: list[ServerConfig] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)
    path: Path | None = None


def config_path() -> Path:
    override = os.environ.get("BIOAGENT_MCP_CONFIG")
    return Path(override) if override else CONTAINER / ".pi" / "mcp.json"


def load_config(path: Path | None = None) -> ConfigLoad:
    target = path or config_path()
    out = ConfigLoad(path=target)
    if not target.is_file():
        out.diagnostics.append(f"没有 MCP 配置文件：{target}（跳过全部 MCP server）")
        return out
    try:
        body = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        out.diagnostics.append(f"MCP 配置读取失败：{target}：{type(exc).__name__}: {exc}")
        return out
    entries = body.get("mcpServers") if isinstance(body, dict) else None
    if not isinstance(entries, dict):
        out.diagnostics.append(f"MCP 配置缺 mcpServers 对象：{target}")
        return out

    seen: dict[str, str] = {}
    for raw_name, entry in entries.items():
        server = _parse(raw_name, entry, out.diagnostics, seen)
        if server is not None:
            out.servers.append(server)
    return out


def _parse(name, entry, diagnostics: list[str], seen: dict[str, str]) -> ServerConfig | None:
    if _reject_name(name, diagnostics, seen) or not _usable(entry, name, diagnostics):
        return None
    where = f"MCP 服务 {name}"
    try:
        env = _expand_map(entry.get("env"))
        headers = _expand_map(entry.get("headers"))
    except ValueError as exc:
        diagnostics.append(f"{where}：{exc}，跳过")
        return None
    command, url = _endpoint(entry, where, diagnostics)
    if command is None:
        return None
    exposure, tool_exposure = _exposures(entry, where, diagnostics)
    args = _args(entry, where, diagnostics)
    if args is None:
        return None
    seen[name.replace("-", "_")] = name
    return ServerConfig(
        name=name,
        kind="stdio" if command else "http",
        command=command,
        args=args,
        env=env,
        cwd=str(entry.get("cwd") or ""),
        url=url,
        headers=headers,
        timeout=_timeout(entry, where, diagnostics),
        exposure=exposure,
        tool_exposure=tool_exposure,
        description=str(entry.get("description") or ""),
    )


def _usable(entry, name, diagnostics: list[str]) -> bool:
    """条目形状与开关：不是对象、被 disabled、写 sse 的都跳过。"""
    if not isinstance(entry, dict):
        diagnostics.append(f"MCP 服务 {name} 的配置不是对象，跳过")
        return False
    if entry.get("enabled") is False:
        return False
    if str(entry.get("type") or "").lower() == "sse":
        diagnostics.append(f"MCP 服务 {name}：sse 传输已不支持，跳过（改用 url 走 streamable HTTP）")
        return False
    return True


def _reject_name(name, diagnostics: list[str], seen: dict[str, str]) -> bool:
    if not isinstance(name, str) or not NAME_RE.match(name):
        diagnostics.append(f"MCP 服务名不合法，跳过：{name!r}（只允许 A-Za-z0-9_-）")
        return True
    # 差异只在 - 与 _ 的两条视为同一个服务，后一条跳过
    key = name.replace("-", "_")
    if key in seen:
        diagnostics.append(f"MCP 服务 {name} 与已加载的 {seen[key]} 只差 - 与 _，跳过")
        return True
    return False


def _endpoint(entry: dict, where: str, diagnostics: list[str]) -> tuple[str | None, str]:
    command = str(entry.get("command") or "").strip()
    url = str(entry.get("url") or "").strip()
    if not command and not url:
        diagnostics.append(f"{where}：command 与 url 都没有，跳过")
        return None, ""
    if not command and not url.startswith(("http://", "https://")):
        diagnostics.append(f"{where}：url 不是 http(s) 地址，跳过：{url}")
        return None, ""
    return command, url


def _exposures(entry: dict, where: str, diagnostics: list[str]) -> tuple[str, dict[str, str]]:
    exposure = _exposure(entry.get("exposure"), f"{where} 的 exposure", diagnostics)
    tool_exposure: dict[str, str] = {}
    raw_tools = entry.get("toolExposure")
    if raw_tools is not None and not isinstance(raw_tools, dict):
        diagnostics.append(f"{where}：toolExposure 不是对象，已忽略")
        return exposure, tool_exposure
    for tool, value in (raw_tools or {}).items():
        tool_exposure[str(tool)] = _exposure(value, f"{where} 的工具 {tool}", diagnostics)
    return exposure, tool_exposure


def _args(entry: dict, where: str, diagnostics: list[str]) -> tuple[str, ...] | None:
    args = entry.get("args") or []
    if not isinstance(args, list):
        diagnostics.append(f"{where}：args 不是数组，跳过")
        return None
    return tuple(str(a) for a in args)


def _timeout(entry: dict, where: str, diagnostics: list[str]) -> float:
    timeout = entry.get("timeout", DEFAULT_TIMEOUT)
    if not isinstance(timeout, (int, float)) or timeout <= 0:
        diagnostics.append(f"{where}：timeout 不是正数（{timeout!r}），用 {DEFAULT_TIMEOUT:g} 秒")
        return DEFAULT_TIMEOUT
    return float(timeout)


def _exposure(value, where: str, diagnostics: list[str]) -> str:
    if value is None:
        return DEFAULT_EXPOSURE
    text = str(value).strip().lower()
    text = EXPOSURE_ALIASES.get(text, text)
    if text in EXPOSURES:
        return text
    diagnostics.append(f"{where} 不是 direct/deferred/hidden（{value!r}），按 {DEFAULT_EXPOSURE} 处理")
    return DEFAULT_EXPOSURE


def _expand_map(raw) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("env / headers 不是对象")
    return {str(k): _expand(str(v)) for k, v in raw.items()}


def _expand(value: str) -> str:
    if value.startswith("!"):
        completed = subprocess.run(
            ["bash", "-lc", value[1:]], capture_output=True, text=True, timeout=60, check=False
        )
        if completed.returncode != 0:
            raise ValueError(f"取值命令失败（{value}）：{completed.stderr.strip()[:200]}")
        return completed.stdout.rstrip("\n")

    def repl(match: re.Match) -> str:
        var = match.group(1)
        if var not in os.environ:
            raise ValueError(f"环境变量 {var} 未设置（{value}）")
        return os.environ[var]

    return VAR_RE.sub(repl, value)
