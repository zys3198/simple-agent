"""MCP stdio fixture：给 tests/test_mcp_client.py 当协议陪练。

标准库实现，按行收发 JSON-RPC。开关随命令行参数传入，用来造出用例需要的四种行为：
isError（boom）、超时（slow）、主动退出（die）、tools/list_changed（mutate）。
"""

import argparse
import json
import os
import sys
import threading
import time

PAGE_TOOLS = [
    ("echo", "回显给定文本", {"text": {"type": "string"}}, ["text"]),
    ("boom", "总是返回 isError 的工具", {}, []),
    ("slow", "先睡一会儿再返回", {"seconds": {"type": "number"}}, []),
    ("big", "返回一大段带 PMID 的记录", {"lines": {"type": "integer"}}, []),
    ("mutate", "触发一次 notifications/tools/list_changed", {}, []),
    ("die", "让进程主动退出", {}, []),
    ("progress", "先发一条进度通知再返回", {"token": {"type": "string"}}, []),
]


def tool_defs(mutated: bool) -> list[dict]:
    rows = [(name, desc, props, required) for name, desc, props, required in PAGE_TOOLS if not (mutated and name == "boom")]
    if mutated:
        rows.append(("extra", "mutate 之后新增的工具", {}, []))
    return [
        {
            "name": name,
            "description": desc,
            "inputSchema": {"type": "object", "properties": props, "required": required},
        }
        for name, desc, props, required in rows
    ]


class Fixture:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.page = 0
        self.mutated = False
        self._write_lock = threading.Lock()

    def send(self, message: dict) -> None:
        line = json.dumps(message, ensure_ascii=False)
        with self._write_lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()

    def notify(self, method: str, params: dict) -> None:
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def handle(self, message: dict) -> bool:
        method = message.get("method")
        request_id = message.get("id")
        params = message.get("params") or {}
        if method == "initialize":
            self.result(request_id, {
                "protocolVersion": params.get("protocolVersion") or "2025-06-18",
                "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {"name": "fixture", "version": "1.0"},
            })
        elif method == "notifications/initialized":
            pass
        elif method == "ping":
            self.result(request_id, {})
        elif method == "tools/list":
            self.list_tools(request_id, params.get("cursor"))
        elif method == "tools/call":
            return self.call_tool(request_id, params)
        elif request_id is not None:
            self.error(request_id, -32601, f"fixture 不支持 {method}")
        return True

    def result(self, request_id, result) -> None:
        self.send({"jsonrpc": "2.0", "id": request_id, "result": result})

    def error(self, request_id, code: int, text: str) -> None:
        self.send({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": text}})

    def list_tools(self, request_id, cursor) -> None:
        tools = tool_defs(self.mutated)
        size = max(int(self.args.page_size), 1)
        start = int(cursor or 0)
        chunk = tools[start:start + size]
        result = {"tools": chunk}
        if start + size < len(tools):
            result["nextCursor"] = str(start + size)
        self.result(request_id, result)

    def call_tool(self, request_id, params) -> bool:
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if name == "echo":
            self.result(request_id, {"content": [{"type": "text", "text": str(arguments.get("text", ""))}]})
        elif name == "boom":
            self.result(request_id, {"content": [{"type": "text", "text": "工具内部错误：样本库不可用"}], "isError": True})
        elif name == "slow":
            time.sleep(float(arguments.get("seconds") or self.args.slow))
            self.result(request_id, {"content": [{"type": "text", "text": "slow done"}]})
        elif name == "big":
            self.result(request_id, {"content": [{"type": "text", "text": big_text(int(arguments.get("lines") or 400))}]})
        elif name == "progress":
            self.notify("notifications/progress", {"progressToken": arguments.get("token", "t1"), "progress": 1})
            time.sleep(0.2)
            self.result(request_id, {"content": [{"type": "text", "text": "progress done"}]})
        elif name == "mutate":
            self.mutated = True
            self.result(request_id, {"content": [{"type": "text", "text": "mutated"}]})
            self.notify("notifications/tools/list_changed", {})
        elif name == "extra":
            self.result(request_id, {"content": [{"type": "text", "text": "extra ok"}]})
        elif name == "die":
            if self.args.die_flag:
                with open(self.args.die_flag, "w", encoding="utf-8") as handle:
                    handle.write("died")
            sys.stdout.flush()
            os._exit(3)
        else:
            self.error(request_id, -32602, f"没有工具 {name}")
        return True


def big_text(lines: int) -> str:
    return "\n".join(
        f"{i:05d}\tPMID {12300000 + i}\tENSG{i:011d}\t靶点关联记录：BRAF 与黑色素瘤的证据行，用来撑过 20KB 预算"
        for i in range(lines)
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="MCP stdio fixture")
    parser.add_argument("--page-size", type=int, default=2)
    parser.add_argument("--slow", type=float, default=5.0)
    parser.add_argument("--die-flag", default="")
    args = parser.parse_args()
    if args.die_flag and os.path.exists(args.die_flag):
        sys.stderr.write("fixture 拒绝启动：上次已经主动退出\n")
        return 1
    fixture = Fixture(args)
    for line in sys.stdin:
        text = line.strip()
        if not text:
            continue
        try:
            message = json.loads(text)
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict):
            continue
        # 工具调用单独开线程：slow、progress 这类要能同时响应后续请求，真实 server 也是并发处理
        if message.get("method") == "tools/call":
            threading.Thread(target=fixture.handle, args=(message,), daemon=True).start()
        else:
            fixture.handle(message)
    return 0


if __name__ == "__main__":
    sys.exit(main())
