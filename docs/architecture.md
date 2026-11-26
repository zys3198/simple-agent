# BioEvidence Agent 原理、架构与多轮会话

这一版把领域工具删掉了：agent 手上只剩 pi 的三个内置工具，专业知识搬进 skills 目录。本文讲清一套 pi 形状的 agent 怎么跑起来。数字在 `deliverables/生物信息/report.ipynb` 对应章节可复查。

---

## 1. 原理：为什么必须是 agent loop

一次 `chat/completions` 请求的答案只能来自两处：模型权重里的记忆，或这次请求里已有的文本。生物医学问题的证据不在权重里，所以要么现场查、要么编。

工具补的就是这一步。协议上工具不是「模型调用函数」，而是四种消息的往返：

```mermaid
flowchart LR
  A["user：问题"] --> B["assistant：tool_calls"]
  B --> C["tool：结果"]
  C --> D["assistant：答案或再调工具"]
  D -.->|"还有 tool_calls"| B
```

协议约束决定了循环的形状：`tool` 消息必须紧跟带 `tool_calls` 的 `assistant` 消息，顺序错了网关直接返回 400。模型给一次 tool_calls，代码必须执行完、把结果追加进消息列表，才能发下一次请求。「多轮」因此有两层：

| 层 | 含义 | 谁控制 | 出口 |
|---|---|---|---|
| 内层 | 同一个问题内的「模型 → 工具 → 模型」 | `agent/loop.py` 的 `run_loop` | 模型不再要工具，或轮次预算用尽 |
| 外层 | 用户视角的连续对话，第二问带着第一问的证据 | `agent/agent.py` 的 `ask` + 复用的 `context.messages` | 用户不再问，或新建会话 |

---

## 2. 架构：pi 的四层 + 两个目录

```mermaid
flowchart TD
  subgraph client["浏览器"]
    UI["web/dist（Vue 3 工程）<br/>会话栏 + 对话流 + 右栏"]
  end
  subgraph server["server.py"]
    H["HTTP 处理<br/>cookie 定位 Session"]
    S["Session<br/>agent + turns + 线程锁"]
    J[("会话记录 JSON")]
  end
  subgraph pkg["agent 包（通用，不含领域代码）"]
    AG["agent.py<br/>ask / reset / 收束"]
    LP["loop.py<br/>agent_loop / run_loop / afterToolCall"]
    TB["tools_builtin.py<br/>read / write / edit / bash"]
    SK["skills.py<br/>扫描 + 提示词注入"]
    PR["prompts.py<br/>分段系统提示词"]
    LLM["llm.py / messages.py"]
    MC["mcp/client.py<br/>JSON-RPC + stdio / HTTP"]
    MR["mcp/registry.py<br/>曝光三档 + tool_search + 落盘"]
  end
  subgraph res["资源"]
    DIR["skills/<名称>/SKILL.md<br/>references/ scripts/"]
    VFY["skills/evidence-discipline/scripts/verify.py<br/>台账 + 引用核验"]
    RE["openai 协议适配"]
  end
  MCFG[("<容器>/.pi/mcp.json")]
  EXT[["外部 MCP server<br/>stdio / streamable HTTP"]]
  OT[("Open Targets")]
  PM[("PubMed")]
  GW[["模型网关"]]

  UI -->|"POST /ask，NDJSON 流"| H
  H --> S --> AG
  AG --> LP
  AG -->|格式化提示词| PR
  AG -->|"扫描技能清单"| SK
  SK --> DIR
  LP -->|"要模型回复"| LLM --> GW
  LP -->|"执行工具"| TB
  S --> MR
  AG -->|"传 MCP 注册表"| MR
  MR --> MC
  MCFG --> MR
  MC -->|"握手 / tools/list / tools/call"| EXT
  MC -->|"原始结果落 .tmp/responses/"| VFY
  TB -->|"bash 跑技能脚本"| DIR
  DIR -->|"原始响应落 .tmp/responses/"| VFY
  DIR --> OT
  DIR --> PM
  VFY -->|"引用覆盖数字"| S
  S --> J
```

| 层 | 文件 | 职责 | 对应 pi |
|---|---|---|---|
| 消息层 | `messages.py` | 三种内部消息 + 转 OpenAI 线格式 | `types.ts`、`defaultConvertToLlm` |
| 工具层 | `tools_builtin.py` | `read` / `write` / `edit` / `bash`，即 pi 的 `DEFAULT_TOOL_NAMES`；含截断与全文落盘 | `dist/core/tools/{read,write,edit,bash}.js` |
| 循环层 | `loop.py` | 循环、硬停止、截断保护、并行执行、`before_tool_call` / `after_tool_call` | `agent-loop.ts` 的 `runLoop` |
| 接入层 | `llm.py` | HTTP、可重试状态码退避、SSE 逐块解析、边界解析 | `stream-fn.ts`、provider adapter |
| 提示词层 | `prompts.py` | 按段拼装系统提示词：preamble / 工具 / 规则 / 技能清单 / cwd；角色与输出格式由技能正文提供 | `dist/core/system-prompt.js` |
| 技能层 | `skills.py` | 递归发现 `SKILL.md`、按规范校验、拼 `<available_skills>` 清单 | `dist/core/skills.js` |
| MCP 层 | `agent/mcp/` | `config.py` 读配置；`client.py` JSON-RPC 与两种传输；`registry.py` 命名、曝光、`tool_search`、结果转换与落盘 | pi 的 `mcp` 客户端（只做 `tools` 能力） |
| 编排层 | `agent.py` | 会话状态、轮次预算、收束；不含任何领域判断 | `agent.ts` |
| 核验 | `skills/evidence-discipline/scripts/verify.py` | 扫本轮原始响应建台账，比对答案里的标识符 | 无，本项目特有 |

两个目录：

| 目录 | 内容 | 谁写 |
|---|---|---|
| `skills/` | `SKILL.md` + `references/` + `scripts/`，领域知识全在这里 | 人 |
| `.tmp/` | `responses/` 原始响应、`bash/` 超长输出全文、`sessions/` 会话记录 | 运行时 |

技能清单只把 `name` / `description` / `location` 注入系统提示词，正文与脚本不进上下文。这是 pi 的做法，也是「按需加载」的全部含义。

---

## 3. 一次提问的完整流程

以「AD 关联基因」为例：

```mermaid
sequenceDiagram
  autonumber
  participant U as 浏览器
  participant S as server.py
  participant A as agent.ask
  participant L as run_loop
  participant G as 模型网关
  participant T as 内置工具
  participant K as skills 目录
  U->>S: POST ask 带问题 JSON
  S->>S: cookie 定位会话，没有就新建
  S->>A: ask(question, on_event)
  A->>L: agent_loop(UserMessage)
  loop 每轮
    L->>L: 整段历史转成线格式
    L->>G: 请求，带四个工具声明 + 技能清单，stream 打开
    G-->>L: 增量块：思考文字、正文、工具调用片段
    L-->>U: 事件流：思考增量与正文增量
    L->>L: 拼回完整 assistant 消息
    alt 消息里有 tool_calls
      L->>T: 并行执行，先校验参数
      T->>K: read 读技能正文，bash 跑技能脚本
      K-->>T: 技能说明与脚本输出
      T-->>L: 工具结果
      L->>L: afterToolCall 扫描结果里出现的标识符
      L-->>U: 事件流：轮次开始、工具开始与结束    else 消息里没有 tool_calls
      L-->>A: 自然结束
    end
    L->>L: 检查轮次预算
  end
  opt 预算用尽且最后一条没有正文
    A->>G: 收束请求，不带工具
  end
  A->>A: verify_answer 比对答案与台账
  A-->>S: RunResult
  S->>S: 追加 Turn，写入会话记录
  S-->>U: final 消息，含答案、核验与会话元信息
```

工具的真实身份就是四个：`read` 读文件、`write` 写文件、`edit` 改一段、`bash` 跑命令。发网络请求没有专用工具，靠 `bash` 跑技能里的 `scripts/*.py`（只用标准库，任何 python3 都能跑）；搜文本靠 `bash` 里的 `grep`，不单独设工具。这是 pi 的形状——**网络访问与搜索都是命令的能力，不是工具列表里的一项**。

接了 MCP 之后多出两类工具：第五件内置工具 `tool_search`，以及每个 MCP server 用 `tools/list` 声明的工具（名字 `mcp__<server>__<tool>`）。外部工具默认不进工具清单，要 `tool_search` 取出来，见第 6 节。

四个机制：

| 机制 | 代码位置 | 为什么需要 |
|---|---|---|
| 参数先校验后执行 | `loop.py` 的 `execute_one` 调 `validate_tool_arguments` | schema 不符就不执行，回一条错误结果让模型自己改 |
| 截断保护 | `run_loop` 中 `stop_reason == "length"` 分支 | 输出被长度上限切掉时 tool_calls 的 JSON 可能不完整 |
| 并行与顺序回填 | `execute_tool_calls`：`asyncio.gather`，除非工具声明 `sequential` | 一次读技能 + 发请求很常见，并行省时间 |
| 预算与收束 | `agent.py` 的 `_turn_budget` 与 `force_final_answer` | 通用工具一轮做不完一件事，预算边界上必须能收住 |

### 3.1 流式：两类增量分开走

`llm.py` 把请求里的 `stream` 打开，用 `requests` 逐行读 SSE：每一行 `data:` 解成一块，`delta.reasoning_content` 推向 `reasoning_delta`，`delta.content` 推向 `text_delta`，`delta.tool_calls` 按 `index` 攒起来。流结束时拼成一条完整的 `AssistantMessage`，后面所有代码看到的还是那条消息，与不分流时一模一样。

| 事件 | 含什么 | 前端拿它做什么 |
|---|---|---|
| `reasoning_delta` | 模型思考的一个片段 | 追进折叠块的灰字段，滚到底 |
| `text_delta` | 正文的一个片段 | 直接追进对话流，边生成边读 |
| `message_end` | 拼好的整条消息 | 不入库；正文在 `final` 里再来一份带格式的版本 |

两个边界：工具调用的参数是分片到达的，没拼完之前不执行；正文增量只是预览，答案的权威版本仍是 `final` 里的 `answer`。

### 3.2 系统提示词按段拼装

`prompts.py` 对应 pi 的 `buildSystemPrompt`：正文用 `<tools>` / `<rules>` / `<output_format>` 包段，末尾追加技能清单与 `<cwd>`。工具段与规则段不是常量，而是由「本次选了哪几个工具」推导：有 `bash` 而没 `grep` / `find` / `ls` 时，加一条「列目录、找文件都用 bash」。角色那段是本作业唯一改写的地方（pi 是编码助手，这里是生物医学研究助手）。

`GET /prompt` 把拼好的全文返回给浏览器，界面上看到的就是发给模型的原文。

### 3.3 斜杠命令

输入框打 `/` 弹出命令菜单：三个技能各自一项 `/<技能名>`，另加 `/clear` 与 `/new`，没有 `/skill` 子菜单。白名单内的命令键入回车直接执行：

| 输入 | 落到哪 | 发给模型的内容 |
|---|---|---|
| `/new` | `POST /ask` 开新会话，不跑模型、不落 turn | 无 |
| `/clear` | 调 `agent.reset()`，不跑模型、不落 turn | 无 |
| `/pubmed-eutils 查 …` | `expand_skill_prefix` 展开 | 「用技能 X（正文路径）回答下面的问题，先读该技能再动手」+ 原问题 |
| `/foobar 1/2` 等未知命令 | 当普通问题 | 原话，一字不改 |

落库的 `question` 保留用户原话，`prompt` 是真正发给模型的文本，只有技能那一条两者不同。

### 3.4 界面这一层的四个状态

聊天页能做的事对应四个服务端状态，界面本身不存状态：

| 界面 | 服务端 | 边界 |
|---|---|---|
| `/model` 弹窗选模型 | `POST /model` 改 `Session.model`，下一轮生效 | 不重开上下文，已发生的对话原样留着 |
| `/clear` 清上下文 | `POST /clear` 调 `agent.reset()` | 只清模型侧上下文，已落盘的问答记录不删 |
| 停止按钮与 Esc | `POST /abort` 置位 `Session.cancel` | 在轮次边界生效，不会切断已经发出的请求 |
| 右栏轨迹与文件 | `GET /sessions/<id>/turns`、`GET /files`、`GET /file` | 文件只读工作目录，越界一律 404 |
| 右栏 MCP 状态 | `GET /mcp` 回当前会话各 server 的连接状态、工具数与配置诊断 | 连不上的只影响该 server，其它照常 |

「过程可见程度」现在只有一种：聊天区只留思考块（运行中显示，完成后收起），上下文、工具、技能与 token 全部进右栏轨迹。轨迹面板读的是同一批落盘事件（`request_start` 带每条消息的角色、字数、工具定义长度与工具件数，`message_end` 带字数 / token / 停因，`tool_execution_end` 带参数、全文与耗时），分组是会话 → turn → step：一次请求加它带回来的全部工具结果算一个 step，并行多个调用仍算一个。turn 与 step 都能手动开合，默认历史 turn 收起、当前 turn 展开、step 收起成一行骨架；字数全由服务端算好写进事件，前端不自己数，所以刷新后看到的账本与运行中一致。

---

## 4. 台账：从「工具内部登记」改成「工具出口扫描」

领域工具里有 `ledger.add(...)`，删掉工具就一起没了。现在的登记点对齐 pi 的 `afterToolCall` 钩子：工具执行完、发 `tool_execution_end` 之前，把结果文本扫一遍，凡出现 `PMID` / `ENSG` / `MONDO` 就登记。

```mermaid
flowchart LR
  X["工具执行完"] --> Y["afterToolCall"]
  Y --> Z["正则扫标识符"]
  Z --> W["写入台账"]
  Y --> V["原样返回结果，不修改"]
```

`bash` 超限时只把末尾回给模型，被截掉的头部仍算「工具输出过」，所以钩子还会读 `details.full_output_path` 把全文一起扫——否则答案引用真实出现在头部里的 PMID 会被误判未核验。

**这条设计的攻击面要说清**：台账记录的是「工具输出里出现过」，不是「数据库真的返回过」。`bash` 里 `echo ENSG00000000000` 同样会进台账，核验就会放过它。前一版把登记写在领域工具内部，模型伪造不了；这一版换来了通用性，丢掉了这层防伪。对课程作业来说这仍然是有效检查——它挡住了最常见的失败（模型凭记忆写出没人返回过的 id）——但它不是密码学意义的证明。

---

## 5. 多轮会话

### 5.1 三份状态

| 状态 | 存在哪 | 内容 | 生命周期 |
|---|---|---|---|
| 模型侧上下文 | `agent.context.messages`（内存） | user / assistant / toolResult 全量消息 | 进程存活期；`reset()` 清；不落盘 |
| 证据台账 | `agent.ledger`（内存） | 工具输出里出现过的标识符 | 同一会话内跨轮累积 |
| 问答记录 | `Session.turns` + `.tmp/sessions/<id>.json` | 问题、剪裁后的事件、答案、核验结果 | 落盘，重启可回放 |
| MCP 连接 | `Session.mcp`（内存） | 每个 enabled server 一个子进程或 HTTP 会话，加各 server 的工具清单 | 会话被淘汰或服务停止时关；断线后下一次调用重连一次 |

三份状态由同一个 `Session` 持有（`server.py`），一个浏览器标签的 cookie 对应一个 `Session`，`Session` 内的锁保证同一会话不会同时跑两个循环。

### 5.2 追问时发生的事

`ask()` 的 `_build()` 只在 `context is None` 时新建，否则复用。第二问的请求是「旧历史 + 新问题」：

```mermaid
flowchart TD
  Q1["第 1 问（user）"] --> M["context.messages"]
  C1["assistant：调工具"] --> M
  R1["tool：技能正文与脚本输出"] --> M
  A1["assistant：第 1 答案"] --> M
  Q2["第 2 问（user）"] --> M
  M -->|"整段序列化"| REQ["下一次请求"]
```

数字见 `deliverables/生物信息/report.ipynb` 第 6.2 节。两处容易误解的地方：

1. 轮次预算每次提问重置，`_turn_budget` 数的是本轮新增的 assistant 条数，不是全会话累计。
2. 台账不重置，核验是全会话口径：第二问引用第一问查到的 id 仍算可核验，`ledger_size` 是累计数。

### 5.3 会话的四种状态迁移

| 动作 | 服务端做什么 | 浏览器看到什么 |
|---|---|---|
| 新建 | `POST /sessions` 造空 Session，cookie 指过去，落盘空记录 | 对话清空，左栏置顶一条「新会话」 |
| 提问 | 跑循环，完成后追加 Turn 并落盘，标题为空时取问题前 40 字 | 过程块流式滚行；`final` 回带的 session 用来改标题与排序 |
| 切换 | `POST /sessions/<id>/select` 改 cookie，`GET /sessions/<id>/turns` 取记录 | 用存储的事件重放，折叠块默认收起 |
| 重启 | `load_all()` 扫会话文件恢复记录；agent 是新构造的空对象 | 列表与回放正常；旧会话能看不能接着问 |

---

## 6. MCP 工具接入

MCP server 在 agent 眼里就是「一批带 JSON Schema 的工具，走 JSON-RPC 2.0 调用」。实现分三层：

| 文件 | 做什么 |
|---|---|
| `agent/mcp/config.py` | 读 `<容器>/.pi/mcp.json`（`BIOAGENT_MCP_CONFIG` 可覆盖）；校验服务名与传输；`env` / `headers` 的值支持 `${VAR}` 与 `!命令`；坏条目跳过并记一行诊断 |
| `agent/mcp/client.py` | JSON-RPC 2.0 客户端；stdio 子进程与 streamable HTTP 两种传输；默认 60 秒超时（server 配置的 `timeout` 覆盖），`notifications/progress` 刷新计时；`tools/list` 分页跟到底 |
| `agent/mcp/registry.py` | 命名、曝光三档、`tool_search`（BM25）、结果转换、截断与落盘、断线重连 |

连接归每条 `Session`：会话建时后台连所有 `enabled` 的 server，`tools/list` 完成后注册工具；server 宣布 `notifications/tools/list_changed` 时重拉一次，新增的注册，消失的标成不可用。`Agent` 构造与 `GET /prompt` 都不连 server。

### 6.1 曝光三档

| 档 | 出现在本轮工具清单 | 能被调用 | 从哪来 |
|---|---|---|---|
| `direct` | 是 | 是 | 配置里写 `exposure: "direct"`，或 `toolExposure` 单条指定 |
| `deferred` | 否；`tool_search` 命中后从下一轮起是 | 是 | 默认档；配置写 `codemode` 也按这一档处理 |
| `hidden` | 否 | 否，返回「该工具已不可用」 | 配置指定，或 `tools/list_changed` 撤下的工具 |

`tool_search` 是第五件内置工具，参数 `query` 与可选 `limit`，对全部 `deferred` 工具的名字与描述做 BM25 排序，命中的工具名进注册表的 `surfaced` 集合，下一次模型请求把它们带进 `tools`。

工具名是 `mcp__<server>__<tool>`：除 `[A-Za-z0-9_]` 外一律换成 `_`；超过 64 字符或改名后撞车时追加 8 位哈希后缀。

### 6.2 结果与落盘

content 块转成模型可见文本：`text` 原样；`image` 给占位符（工具消息只有文本位）；`audio` 变 `[audio <mime> omitted]`；`resource_link` 变 `<name>: <uri>`；内嵌 resource 的文本展开，二进制给占位符；只有 `structuredContent` 时序列化成 JSON。`isError` 为真时结果是错误工具结果，内容照给。

模型可见文本超过 20KB 时挖掉中段、保留首尾各一半，并写明截掉多少字符与总行数；全文落 `.tmp/mcp/<server>-<tool>-<毫秒时间戳>.txt`。每次调用的原始结果都落 `.tmp/responses/mcp-<server>-<tool>-<毫秒时间戳>.json`——`verify.py` 扫的就是这个目录，MCP 返回的 PMID / ENSG 因此同样进台账。

### 6.3 断线与失败

单次请求超时返回错误工具结果，文本写明 server、工具与超时秒数，连接保留。连接断了标成 `disconnected`，下一次调用该 server 的工具时重连一次；重连失败就返回错误结果，文本带 server 名与原因，不无限重试。配置里的坏条目跳过，其余 server 与会话照常。会话创建时 server 可能还没连完，首个请求最多等 10 秒，超时就按「尚未连上」处理，右栏状态行会标出来。

---

## 7. 四条第不变量

1. 上下文里只有工具真的返回过的文本。模型要写标识符，只能从这些文本里抄。
2. 台账由钩子在工具出口登记，不在提示词里约定。
3. 核验是程序判定：三条正则扫答案并逐条查台账，得出 `cited / unverified / coverage`。
4. 收束保证边界行为：预算用尽且最后一条没有正文时，补一次不带工具的请求。

第 2 条比前一版弱，原因见第 4 节最后一段。

---

## 8. 代价与边界

| 代价 | 现在的情况 | 依据 |
|---|---|---|
| 轮次更多 | 一件事要「读技能 → 跑脚本 → 读结果」，8 轮预算不够，实测需要 12–14 | 报告第 6、8 节 |
| 上下文线性增长 | 每轮重发全量历史，聊得越久越贵 | 报告第 6.2 节 |
| 没有压缩 | 长会话最终会撞模型窗口 | `loop.py` 头部注释列明去掉的部分 |
| 台账可被 `bash` 伪造 | `echo` 一个 id 也能进台账 | 第 4 节末段 |
| 单数据源 | 结论正确性依赖 Open Targets 一家 | 报告局限 |
| 稳定性靠技能质量 | 技能里没写清的字段名，模型会连错两三次 | 报告第 8 节 |

模型窗口的具体上限没有实测，上表「会撞窗口」是按「全量历史重发」推的。
