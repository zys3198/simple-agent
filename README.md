# simple-agent

一个通用 agent 内核 + 领域技能 + 对话界面。内核不认识任何领域；领域知识全在 `skills/` 目录里，改领域只加技能目录，不改内核。

工具只有默认四件： `read` / `write` / `edit` / `bash`；接了 MCP 之后多一件内置的 `tool_search`（按关键词取出外部工具），见下面的「MCP 工具」。

自带三个生物医学技能，用两个一手数据库回答「基因与疾病关联」类问题，并核验答案里每个标识符是不是真被工具返回过：

| 技能 | 做什么 |
|---|---|
| `skills/open-targets-graphql` | Open Targets Platform 的 GraphQL 查询脚本：名称转 id、疾病→靶点、靶点→疾病、一对关联的逐条证据（含 PMID） |
| `skills/pubmed-eutils` | NCBI E-utilities：检索、摘要、文献元数据 |
| `skills/evidence-discipline` | 输出格式与判据；`scripts/verify.py` 拿本轮落盘的原始响应与答案比对，给出引用数、未核验数、覆盖率 |

## 目录

```
agent/            内核：loop、消息、工具、技能发现、提示词、LLM 接入（OpenAI 兼容 SSE）
skills/           领域技能，每个目录一份 SKILL.md + references/ + scripts/
server.py         最小 web 服务：起 agent、把事件按 NDJSON 逐条推给浏览器、会话落盘
web/              Vue 3 + Vite 前端（三栏、流式渲染、右栏轨迹账本）
docs/             架构与实现说明、动效规范、界面走查清单、两份课程报告
```

## 跑起来

### Docker（默认）

双击 `启动.cmd`，或在 WSL 里执行：

```bash
bash docker-up.sh
```

脚本会构建 `simple-agent:local`（Node 阶段构建前端，Python 阶段装运行依赖），启动容器 `simple-agent`，并输出 `http://<WSL 地址>:8765`。停止用 `停止.cmd` 或 `docker stop simple-agent`。

容器挂载三处：`~/.pi/agent/models.json`（模型网关配置）、容器根 `.pi/mcp.json`（MCP 配置）、仓库 `.tmp/`（会话与运行产物）。模型网关地址与凭据也可以直接用环境变量覆盖；构建和运行默认走 `http://172.20.0.1:7890` 代理，换机器时用 `SIMPLE_AGENT_PROXY` 改。

### 本地 Python（开发用）

需要 Python 3.10+ 与 PyYAML；前端需要 Node 18+。

```bash
pip install pyyaml

# 前端（产物进 web/dist，server.py 直接发它）
cd web && npm install && npm run build && cd ..

# 起服务
./run_server.sh          # http://localhost:8765
```

模型走 OpenAI 兼容网关。可以用环境变量直接给：

```bash
export BIOAGENT_BASE_URL=https://your-gateway/v1
export BIOAGENT_API_KEY=
export BIOAGENT_PROVIDER=      # 换用 models.json 里的别的 provider
python3 server.py
```

`run_server.sh` 用 `PYTHON` 环境变量指定解释器（默认 `python3`）。

## MCP 工具

配置文件放 `<容器>/.pi/mcp.json`（容器目录是 `.mainlines` 的上一级，不进 git），或用 `BIOAGENT_MCP_CONFIG` 指到别处。stdio 与 HTTP 的例子：

```json
{
  "mcpServers": {
    "biomcp": {
      "command": "uvx",
      "args": ["--from", "biomcp-cli", "biomcp", "serve"],
      "exposure": "deferred",
      "timeout": 60
    },
    "open-targets": {
      "url": "https://mcp.platform.opentargets.org/mcp",
      "exposure": "direct",
      "toolExposure": { "search_entities": "direct" }
    },
    "gnomad": {
      "url": "https://gnomad-genetics.caseyjhand.com/mcp",
      "exposure": "deferred",
      "timeout": 90
    }
  }
}
```

- `command` / `args` / `env` / `cwd` 是 stdio，`url` / `headers` 是 streamable HTTP；`env` 与 `headers` 的值支持 `${VAR}` 取环境变量、`!命令` 取命令输出。
- `exposure` 三档：`direct` 进本轮工具清单、`deferred`（默认，靠 `tool_search` 按需取出）、`hidden` 不可调用；写 `codemode` 按 `deferred` 处理。`toolExposure` 可以按工具名单条指定。
- `enabled: false` 跳过该条；坏条目跳过并在服务端日志给一行诊断，其它条目照常连。
- gnomAD MCP 提供人群等位基因频率、LoF 约束与 ClinVar 临床意义；上面的配置用社区托管的 streamable HTTP 端点，也可以本地 `npx -y @cyanheads/gnomad-genetics-mcp-server` 启动同一 server。
- 连接归每条会话：会话建时后台连，右栏顶部一行显示各 server 的连接状态。每次调用的原始结果落 `.tmp/responses/mcp-*.json`，答案里的引用照旧由 `verify.py` 核验。

## 一次提问发生了什么

1. 模型拿到系统提示词（工具清单 + 技能清单 + cwd），自己决定先读哪份 `SKILL.md`。
2. 用 `bash` 跑技能自带的查询脚本，原始响应落 `.tmp/responses/`。
3. 循环继续，直到拿到足够证据或轮次预算用完。
4. 答案里的每个标识符交给 `skills/evidence-discipline/scripts/verify.py`，与本轮原始响应比对；结论段只写名称与判断，标识符与原始分数留在证据段；正文里的「名称（标识符，score=…）」在界面上收成上标数字角标，编号与答案下方「引用了 N 个网页」角标一一对应，展开是网页名、站点与链接。

证据链是这个项目的主线：让「模型说的」变成「工具真返回过的」，并且可计数。它有边界——台账记的是「工具输出里出现过」，`bash` 里 `echo` 一个 id 同样能进台账，所以它是有效检查，不是密码学证明。
