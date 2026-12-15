"""MCP 工具接入：命名、曝光三档、content 转换、截断、落盘、tool_search。

一条 `McpRegistry` 归一条 Session 持有：会话建立时后台连所有 enabled 的 server，
工具进 `direct` 或 `deferred` 档；`deferred` 只由内置工具 `tool_search` 按需取出。
"""

import asyncio
import hashlib
import json
import math
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

from ..tools import AgentTool, ToolResult
from .client import McpError, McpTimeout, make_client
from .config import ConfigLoad, ServerConfig

MODEL_TEXT_BUDGET = 20 * 1024
DEFAULT_SEARCH_LIMIT = 8
FIRST_REQUEST_WAIT = 10.0
TOOL_SEARCH = "tool_search"
RESERVED_NAMES = {"read", "write", "edit", "bash", TOOL_SEARCH}
SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_]")
# 排序参数照 pi 的 Bm25Ranker：名字命中权重 3，namespace 命中 0.5
NAME_WEIGHT = 3.0
NAMESPACE_WEIGHT = 0.5
STOP_WORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in", "is", "it", "of", "on", "or",
    "that", "the", "this", "to", "with",
}
SEARCHABLE = ("deferred", "codemode")


@dataclass
class McpTool:
    server: str
    name: str
    full_name: str
    namespace: str
    description: str
    parameters: dict
    exposure: str
    removed: bool = False
    tool: AgentTool | None = None


class _Server:
    def __init__(self, config: ServerConfig):
        self.config = config
        self.client = None
        self.tools: list[McpTool] = []
        self.status = "connecting"
        self.error = ""
        self.ready = threading.Event()


class McpRegistry:
    def __init__(self, config: ConfigLoad, root: Path, log=None):
        self.root = Path(root)
        self.config = config
        self.diagnostics: list[str] = list(config.diagnostics)
        self.log = log
        self.servers: dict[str, _Server] = {c.name: _Server(c) for c in config.servers}
        # tool_search 命中后进入下一轮工具清单的工具名
        self.surfaced: set[str] = set()
        self._lock = threading.RLock()
        self._first_visible = False
        self.started = False

    # ---- 生命周期 ----

    def start(self) -> None:
        self.started = True
        for state in self.servers.values():
            threading.Thread(target=self._connect, args=(state,), daemon=True).start()

    def close(self) -> None:
        for state in self.servers.values():
            client = state.client
            if client is not None:
                client.close()
            state.status = "closed"

    def _connect(self, state: _Server) -> bool:
        client = None
        try:
            client = make_client(state.config)
            client.on_notification = lambda method, params: self._on_notification(state, method, params)
            client.initialize()
            state.client = client
            raw_tools = client.list_tools()
            with self._lock:
                state.tools = self._build_tools(state, raw_tools)
            state.status = "connected"
            state.error = ""
            self.diagnostics.extend(client.diagnostics)
            return True
        except McpError as exc:
            state.status = "failed"
            state.error = str(exc)
            self.diagnostics.append(f"MCP server {state.config.name} 连接失败：{exc}")
            if client is not None:
                client.close()
            return False
        finally:
            state.ready.set()

    def _reconnect(self, state: _Server) -> None:
        if state.client is not None:
            state.client.close()
            state.client = None
        state.status = "connecting"
        state.ready.clear()
        self._connect(state)

    def _on_notification(self, state: _Server, method: str, params: dict) -> None:
        if method == "notifications/tools/list_changed":
            # 必须在别的线程重拉：当前线程正是读 stdout 的那个，同步发请求会自己等自己
            threading.Thread(target=self._refresh, args=(state,), daemon=True).start()

    def _refresh(self, state: _Server) -> None:
        if state.client is None:
            return
        try:
            raw_tools = state.client.list_tools()
        except McpError as exc:
            state.status = "failed"
            state.error = str(exc)
            self.diagnostics.append(f"MCP server {state.config.name} 重新拉取工具失败：{exc}")
            return
        with self._lock:
            fresh = self._build_tools(state, raw_tools)
            names = {t.full_name for t in fresh}
            gone = [t for t in state.tools if t.full_name not in names]
            for tool in gone:
                tool.removed = True  # 留下占位，模型再调用时回「该工具已不可用」
            known = {t.full_name: t for t in state.tools if not t.removed}
            for tool in fresh:
                old = known.get(tool.full_name)
                if old is not None:
                    tool.removed = False
            state.tools = fresh + gone

    def wait_ready(self, timeout: float = FIRST_REQUEST_WAIT, states: list[_Server] | None = None) -> None:
        deadline = time.time() + timeout
        for state in states if states is not None else self.servers.values():
            state.ready.wait(max(deadline - time.time(), 0))

    # ---- 工具清单 ----

    def _taken_names(self, server: str) -> set[str]:
        taken = set(RESERVED_NAMES)
        for other in self.servers.values():
            if other.config.name == server:
                continue
            for tool in other.tools:
                taken.add(tool.full_name)
        return taken

    def _build_tools(self, state: _Server, raw_tools: list[dict]) -> list[McpTool]:
        taken = self._taken_names(state.config.name)
        namespace = f"mcp__{_safe(state.config.name)}"
        out: list[McpTool] = []
        for raw in raw_tools:
            if not isinstance(raw, dict):
                continue
            name = str(raw.get("name") or "")
            if not name:
                continue
            full_name = build_tool_name(state.config.name, name, taken)
            taken.add(full_name)
            tool = McpTool(
                server=state.config.name,
                name=name,
                full_name=full_name,
                namespace=namespace,
                description=str(raw.get("description") or ""),
                parameters=raw.get("inputSchema") or {"type": "object", "properties": {}},
                exposure=resolve_exposure(state.config, name),
            )
            tool.tool = self._agent_tool(state, tool)
            out.append(tool)
        return out

    def _agent_tool(self, state: _Server, spec: McpTool) -> AgentTool:
        async def execute(args: dict) -> ToolResult:
            return await asyncio.to_thread(self._execute, state, spec, args)

        return AgentTool(name=spec.full_name, description=spec.description, parameters=spec.parameters, execute=execute)

    def all_tools(self) -> list[AgentTool]:
        """全部注册过的工具：执行与参数校验按这一份找，隐藏的也在。"""
        with self._lock:
            return [t.tool for s in self.servers.values() for t in s.tools if t.tool is not None]

    def catalog(self) -> list[dict]:
        """系统提示词 mcp_servers 段的 server 清单：取出方式与一行说明，不列具体工具。"""
        out = []
        for state in self.servers.values():
            config = state.config
            reaches = {config.exposure, *config.tool_exposure.values()}
            if not reaches & set(SEARCHABLE):
                continue
            client = state.client
            summary = getattr(client, "instructions", "") or config.description
            out.append({"name": config.name, "namespace": f"mcp__{_safe(config.name)}", "summary": _one_line(summary)})
        return out

    def visible_tools(self) -> list[AgentTool]:
        """本轮进工具清单的 MCP 工具：direct + tool_search 命中过的。"""
        if not self._first_visible:
            self._first_visible = True
            # 照 pi：首轮只等声明了 direct 的 server，其余等真正调用时再等
            self.wait_ready(
                states=[s for s in self.servers.values() if "direct" in {s.config.exposure, *s.config.tool_exposure.values()}]
            )
        with self._lock:
            return [
                t.tool
                for s in self.servers.values()
                for t in s.tools
                if t.tool is not None and not t.removed and (t.exposure == "direct" or t.full_name in self.surfaced)
            ]

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "servers": [
                    {
                        "name": s.config.name,
                        "kind": s.config.kind,
                        "status": s.status,
                        "error": s.error,
                        "exposure": s.config.exposure,
                        "tools": len([t for t in s.tools if not t.removed]),
                        "description": s.config.description,
                    }
                    for s in self.servers.values()
                ],
                "surfaced": sorted(self.surfaced),
                "diagnostics": list(self.diagnostics),
            }

    # ---- 调用 ----

    def _execute(self, state: _Server, spec: McpTool, args: dict) -> ToolResult:
        if spec.removed or spec.exposure == "hidden":
            return ToolResult(content=f"该工具已不可用：{spec.full_name}", is_error=True)
        if state.status != "connected":
            self._reconnect(state)
        if state.status != "connected":
            return ToolResult(
                content=f"MCP server {state.config.name} 连不上，{spec.name} 没有执行：{state.error}",
                is_error=True,
            )
        try:
            raw = state.client.call_tool(spec.name, args)
        except (McpTimeout, McpError) as exc:
            return self._call_failed(state, spec, exc)
        if not isinstance(raw, dict):
            raw = {"content": [{"type": "text", "text": json.dumps(raw, ensure_ascii=False)}]}

        stamp = self._stamp()
        self._dump_json(state, spec, raw, stamp)
        text = render_content(raw)
        visible, cut = truncate_middle(text)
        if cut is not None:
            relative = self._dump_text(state, spec, text, stamp)
            visible += f"\n\n[全文 {len(text)} 字符，已存 {relative}]"
        return ToolResult(content=visible or "（server 返回了空内容）", is_error=bool(raw.get("isError")))

    def _call_failed(self, state: _Server, spec: McpTool, exc: Exception) -> ToolResult:
        if isinstance(exc, McpTimeout):
            return ToolResult(
                content=f"MCP server {state.config.name} 调用 {spec.name} 超时（{state.config.timeout:g} 秒）",
                is_error=True,
            )
        state.status = "disconnected"
        state.error = str(exc)
        return ToolResult(
            content=f"MCP server {state.config.name} 调用 {spec.name} 失败：{exc}",
            is_error=True,
        )

    def _stamp(self) -> int:
        return int(time.time() * 1000)

    def _dump_json(self, state: _Server, spec: McpTool, raw: dict, stamp: int) -> Path:
        folder = self.root / ".tmp" / "responses"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"mcp-{_safe(state.config.name)}-{_safe(spec.name)}-{stamp}.json"
        path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def _dump_text(self, state: _Server, spec: McpTool, text: str, stamp: int) -> str:
        folder = self.root / ".tmp" / "mcp"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{_safe(state.config.name)}-{_safe(spec.name)}-{stamp}.txt"
        path.write_text(text, encoding="utf-8")
        return str(path.relative_to(self.root))

    # ---- tool_search ----

    def tool_search_tool(self) -> AgentTool:
        return AgentTool(
            name=TOOL_SEARCH,
            description=(
                "# Tool discovery\n\n"
                "Searches over deferred tool metadata with BM25 and exposes matching tools for the next model call.\n\n"
                "Some of the tools, such as tools of MCP servers, may not have been provided to you upfront, and you "
                "should use this tool (`tool_search`) to search for the required tools. For MCP tool discovery, always "
                "use `tool_search`."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query for deferred tools."},
                    "limit": {
                        "type": "number",
                        "description": f"Maximum number of tools to return. Defaults to {DEFAULT_SEARCH_LIMIT}.",
                    },
                },
                "required": ["query"],
            },
            execute=lambda args: asyncio.to_thread(self.search, args),
        )

    def search(self, args: dict) -> ToolResult:
        query, limit, error = _search_args(args)
        if error:
            return ToolResult(content=error, is_error=True)
        # 照 pi：tool_search 会等所有 server 连上再搜
        self.wait_ready()
        with self._lock:
            pool = [t for s in self.servers.values() for t in s.tools if not t.removed and t.exposure == "deferred"]
            documents = [_search_document(t, self.servers[t.server]) for t in pool]
            chosen = [pool[i] for i in bm25_rank(query, documents, limit)]
            self.surfaced.update(t.full_name for t in chosen)
        if not chosen:
            return ToolResult(content="No matching tools found.")
        lines = [f"- {t.full_name}: {_one_line(t.description) or '（无描述）'}" for t in chosen]
        return ToolResult(
            content="Loaded {} tool{}. They are available from your next call:\n{}".format(
                len(chosen), "" if len(chosen) == 1 else "s", "\n".join(lines)
            )
        )


def build_tool_name(server: str, tool: str, taken: set[str]) -> str:
    """`mcp__<server>__<tool>`，非 [A-Za-z0-9_] 换成 _；超 64 字符或撞车加 8 位哈希。"""
    base = f"mcp__{_safe(server)}__{_safe(tool)}"
    if len(base) <= 64 and base not in taken:
        return base
    digest = hashlib.sha1(base.encode()).hexdigest()[:8]
    name = f"{base[:55]}_{digest}"
    counter = 2
    while name in taken:
        suffix = f"_{digest}{counter}"
        name = f"{base[:64 - len(suffix)]}{suffix}"
        counter += 1
    return name


def render_content(raw: dict) -> str:
    """content 块转成模型可见文本；没有 content 时退回 structuredContent。"""
    parts = [_render_block(block) for block in raw.get("content") or []]
    text = "\n\n".join(part for part in parts if part)
    if not text and raw.get("structuredContent") is not None:
        return json.dumps(raw["structuredContent"], ensure_ascii=False)
    return text


def _render_block(block) -> str:
    if not isinstance(block, dict):
        return str(block)
    renderer = _BLOCK_RENDERERS.get(block.get("type"), _json_block)
    return renderer(block)


def _json_block(block: dict) -> str:
    return json.dumps(block, ensure_ascii=False)


def _text_block(block: dict) -> str:
    return str(block.get("text") or "")


def _image_block(block: dict) -> str:
    # shortcut: 工具消息只有文本位，图片给占位符；要真的看图时把图片块接进 llm 的线格式
    return f"[image {block.get('mimeType') or '未知类型'} {_b64_bytes(block.get('data'))} 字节]"


def _audio_block(block: dict) -> str:
    return f"[audio {block.get('mimeType') or '未知类型'} omitted]"


def _link_block(block: dict) -> str:
    label = block.get("name") or block.get("uri") or "resource"
    return f"{label}: {block.get('uri') or ''}"


def _resource_block(block: dict) -> str:
    resource = block.get("resource") or {}
    if resource.get("text") is not None:
        return str(resource["text"])
    if resource.get("blob") is None:
        return json.dumps(resource, ensure_ascii=False)
    return f"[resource {resource.get('mimeType') or '未知类型'} 二进制 {_b64_bytes(resource['blob'])} 字节]"


_BLOCK_RENDERERS = {
    "text": _text_block,
    "image": _image_block,
    "audio": _audio_block,
    "resource_link": _link_block,
    "resource": _resource_block,
}


def truncate_middle(text: str, budget: int = MODEL_TEXT_BUDGET) -> tuple[str, str | None]:
    """模型可见文本超预算时挖掉中段，保留首尾各一半，并写明截掉多少与总行数。

    预算按 UTF-8 字节算，切点也切在字节上；多字节字符被切开时丢掉残片，不产出 U+FFFD。
    """
    encoded = text.encode()
    if len(encoded) <= budget:
        return text, None
    half = budget // 2
    head = encoded[:half].decode("utf-8", errors="ignore")
    tail = encoded[-half:].decode("utf-8", errors="ignore")
    removed = len(encoded) - len(head.encode()) - len(tail.encode())
    lines = text.count("\n") + 1
    marker = f"\n\n…[中段截掉约 {removed} 字节；原文共 {len(encoded)} 字节、{lines} 行]…\n\n"
    return head + marker + tail, marker


def resolve_exposure(config: ServerConfig, tool: str) -> str:
    """照 pi：精确名字优先，其次是第一条匹配的 `*` 模式，最后用 server 的 exposure。"""
    if tool in config.tool_exposure:
        return config.tool_exposure[tool]
    for pattern, exposure in config.tool_exposure.items():
        if fnmatchcase(tool, pattern):
            return exposure
    return config.exposure


def _search_args(args: dict) -> tuple[str, int, str]:
    """校验 tool_search 参数，第三项非空就是给模型的错误文案。"""
    query = str(args.get("query") or "")
    if not query.strip():
        return query, 0, "query 不能为空"
    limit = args.get("limit")
    limit = DEFAULT_SEARCH_LIMIT if limit is None else limit
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        return query, 0, "limit 必须是正整数"
    return query, limit, ""


def _search_document(tool: McpTool, state: _Server) -> tuple[str, str, str]:
    """(名字, 正文, namespace 文本)；正文含描述与参数 schema 里的字，照 pi 的取法。"""
    parts = [tool.description]
    _schema_text(tool.parameters, parts)
    config = state.config
    namespace = " ".join([tool.namespace, config.name, config.description or ""])
    return tool.full_name, " ".join(p for p in parts if p and p.strip()), namespace


def _schema_text(schema, parts: list[str]) -> None:
    if not isinstance(schema, dict):
        return
    if isinstance(schema.get("description"), str):
        parts.append(schema["description"])
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for name, prop in properties.items():
            parts.append(str(name))
            _schema_text(prop, parts)
    _schema_text(schema.get("items"), parts)
    for key in ("anyOf", "oneOf", "allOf"):
        for variant in schema.get(key) or []:
            _schema_text(variant, parts)


def bm25_rank(query: str, documents: list[tuple[str, str, str]], limit: int, k1: float = 1.2, b: float = 0.75) -> list[int]:
    """照 pi 的 Bm25Ranker 排序，返回命中的下标；分数为 0 的不返回。"""
    query_terms = set(_tokens(query))
    if not (query_terms and documents) or limit <= 0:
        return []
    indexed = [_index_document(doc) for doc in documents]
    average = sum(doc["length"] for doc in indexed) / len(indexed) or 1.0
    idf = _idf(indexed, query_terms)
    bonus = sum(idf.values())
    normalized = _normalize_name(query)
    scored: list[tuple[int, int, float, int]] = []
    for index, doc in enumerate(indexed):
        score, covered = _score_document(doc, query_terms, idf, k1, b, average, bonus)
        if score == 0:
            continue
        scored.append((1 if _is_exact_name_query(normalized, doc["raw_name"]) else 0, covered, score, index))
    scored.sort(key=lambda item: (-item[0], -item[1], -item[2], item[3]))
    return [item[3] for item in scored[:limit]]


def _idf(indexed: list[dict], query_terms: set[str]) -> dict[str, float]:
    total = len(indexed)
    out = {}
    for term in query_terms:
        frequency = sum(1 for doc in indexed if term in doc["name"] or term in doc["text"] or term in doc["namespace"])
        out[term] = math.log(1 + (total - frequency + 0.5) / (frequency + 0.5))
    return out


def _score_document(
    doc: dict, query_terms: set[str], idf: dict[str, float], k1: float, b: float, average: float, bonus: float
) -> tuple[float, int]:
    norm = k1 * (1 - b + b * doc["length"] / average)
    score = 0.0
    covered = 0
    for term in query_terms:
        count = doc["text"].get(term, 0)
        weight = (NAME_WEIGHT if term in doc["name"] else 0.0) + (NAMESPACE_WEIGHT if term in doc["namespace"] else 0.0)
        weight += count * (k1 + 1) / (count + norm)
        if weight > 0:
            covered += 1
        score += idf[term] * weight
    # 名字最后一段全部命中时加分，跟 pi 一样让 mcp__server__tool 按全名排前
    if doc["local"] and doc["local"] <= query_terms:
        score += bonus
    return score, covered


def _index_document(document: tuple[str, str, str]) -> dict:
    name, text, namespace = document
    counts = Counter(_tokens(text))
    segments = name.split("__")
    return {
        "raw_name": name,
        "name": set(_tokens(name)),
        "local": set(_tokens(segments[-1])),
        "text": counts,
        "length": sum(counts.values()),
        "namespace": set(_tokens(namespace)),
    }


def _normalize_name(name: str) -> str:
    return re.sub(r"[^a-z0-9_$]", "_", str(name).strip().lower())


def _is_exact_name_query(query: str, name: str) -> bool:
    normalized = _normalize_name(name)
    return normalized == query or normalized.endswith(f"__{query}")


def _stem(term: str) -> str:
    if len(term) > 4 and term.endswith("ies"):
        return term[:-3] + "y"
    if len(term) > 4 and re.search(r"(ches|shes|sses|xes)$", term):
        return term[:-2]
    if len(term) > 3 and term.endswith("s") and not term.endswith("ss"):
        return term[:-1]
    return term


def _tokens(text: str) -> list[str]:
    """照 pi 的分词：驼峰拆词、转小写、非字母数字当分隔、去停用词、英文词干化。"""
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(text))
    value = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", value).lower()
    value = re.sub(r"[^\w]+|_", " ", value, flags=re.UNICODE)
    words = [w for w in value.split(" ") if w and w not in STOP_WORDS]
    return [_stem(w) if w.isascii() and re.fullmatch(r"[a-z0-9]+", w) else w for w in words]


def _one_line(text: str) -> str:
    return " ".join(str(text).split())[:160]


def _safe(name: str) -> str:
    return SAFE_NAME_RE.sub("_", str(name))


def _b64_bytes(data) -> int:
    return len(str(data or "")) * 3 // 4
