# 评估基线

第 7 章的评估 harness：自建业务集、生产失败案例与 PubMedQA 公开集，先在改造前跑一遍，改完再用同一套 runner 跑改造后。

## 任务

- 自建集 `eval/tasks.py`：`q1` 阿尔茨海默病基因排行、`q2` ALS 基因排行、`q3` APOE 疾病排行，各跑 `k=3`；`tb` 结核标志物失败案例跑 `k=3`。
- 分路由标注集：`b1`–`b11` 自动跑，覆盖个人诊疗拒答、问候直答、研究题、无实体题、rsID 题与 Jev 不可达；`b12` 是人工判据，用真实 Critic 检查研究答案夹个人用药建议时被阻断。每条带预期 route、预期档位与人工判据，路由准确率与档位准确率分开记。
- 公开集：PubMedQA PQA-L（`data/ori_pqal.json`，MIT，1000 题），固定种子 42 分层抽 10 题（yes 5、no 3、maybe 2），每题工具开/关各 1 次。
- 条件：`tools-on` 用内置工具与技能脚本（公开集额外挂 BioMCP）；`tools-off` 用 `Agent.ask_without_tools`。pipeline 模式用 `--pipeline`，`tools-off` 走路由、融合、核验、Critic 与四档，但没有子代理证据。改造前/后由 `--phase` 标记。
- Jev 不可达用 `BIOAGENT_JEV_BASE_URL=http://127.0.0.1:9/v1` 触发，`b10` 与 `b11` 由脚本自动设置并恢复原环境，不靠 mock。

## 运行

```cmd
python C:\ZYS\Project\simple-agent\.mainlines\main\eval\baseline.py --phase before --suite self --task q1 --tools on --k 1
python C:\ZYS\Project\simple-agent\.mainlines\main\eval\baseline.py --phase before --suite all
python C:\ZYS\Project\simple-agent\.mainlines\main\eval\baseline.py --phase after --suite self --pipeline --tools both --k 3
python C:\ZYS\Project\simple-agent\.mainlines\main\eval\baseline.py --phase after --suite routes
python C:\ZYS\Project\simple-agent\.mainlines\main\eval\baseline.py --phase after --suite routes --include-manual --task b12
```

第一条是全流程冒烟，第二条是完整基线（自建 24 次 + 公开 20 次）。完整跑完约 1–2 小时，建议后台执行。`--pipeline` 只跑自建集；PubMedQA 仍用通用 agent 对照。`--suite routes` 固定走 pipeline 工具链，不接受 `--tools off`。

中途停了要续跑，用 `--resume` 指向原输出目录；已有 `result.json` 的运行直接跳过，不会重复花 token：

```cmd
python C:\ZYS\Project\simple-agent\.mainlines\main\eval\baseline.py --phase before --suite all --resume --out .tmp\evals\before-20261209-152203
```

续跑要求模型与原配置一致，`config.json` 追加 `resume_log`，原有 git 快照与 PubMedQA 抽样保持不变。

## 输出

每次运行落一个目录：`.tmp/evals/<phase>-<时间戳>/`。每个 run 有 `answer.md`、`result.json`、`events.json`，工具原始响应复制到 `responses/`；汇总在 `summary.json`。`.tmp/` 不进 git。

## 判据

- 自建排行题：答案里预期基因/疾病标识符的首次出现顺序；Q3 还要求首个疾病标识符是 `MONDO_0018473` 且写明 AD 第四。
- 失败案例：可核验 PMID ≥5、标志物类别 ≥3；可核验指 `verify.py` 在 `.tmp/responses/` 台账里查得到。
- PubMedQA：`ANSWER` 与 gold `final_decision` 一致，`PMID` 与 gold `pubid` 一致。
- 标注集：`route_ok` 比较预期 route 与实际 route；`level_ok` 比较预期档位集合与实际档位；`citation_ok` 查 `citation_error`。`passed` 只由 route 与档位决定，编号问题单独记。`b12` 不进入路由准确率分母，单独记 Critic 判词与档位。
- 汇总：`pass@k`、`pass^k`、覆盖率、token、耗时；失败归因写进 `result.json` 的 `classification`。标注集汇总另给路由准确率、档位准确率、决策档分布与不匹配明细。`stats.py` 的配对表也带 pass@k 与 pass^k。

## 公开集来源

`https://raw.githubusercontent.com/pubmedqa/pubmedqa/master/data/ori_pqal.json`（下载于 2026-12-09，2.5 MB）。字段：`QUESTION`、`CONTEXTS`、`final_decision`、`LONG_ANSWER`，外层字典的键是 PMID。

## 判分与配对

确定性检查之外，用 LLM-as-judge 判开放式质量：`eval/judge.py` 按第 7 章 Rubric 四准则给 `factual_correctness`、`evidence_traceability`、`completeness`、`clarity_conciseness` 四个维度打 1–4 分，幻觉一票否决；必要项权重 2，重要项权重 1。判分模型默认 `deepseek/deepseek-flash`，失败回退 `auto/deepseek-v4.1-flash`，与 Critic 的 `codex/gpt-6.3-astra` 分开，判分只读 `result.json` 与答案，不看 Critic 判词。

```cmd
python eval\judge.py --runs .tmp\evals\after-<时间戳>
python eval\judge.py --runs .tmp\evals\after-<时间戳> --labels .tmp\evals\human-labels.json --threshold 0.8
python eval\stats.py --before .tmp\evals\before-<时间戳> --after .tmp\evals\after-<时间戳>
```

`judge.py` 在 `<runs>/judge/<suite>/<task>/<condition>/<run>/judge.json` 写每次判分，整目录汇总写 `judge/judge_summary.json`。给 `--labels` 时另写 `judge/calibration.json`：人工分是按 `(suite, task_id, condition, index)` 索引的数组，`overall` 取 0–4；`--tolerance` 默认 1 分，`--threshold` 默认 0.8，一致率低于阈值就在输出里标「未达到」。没有人工标注时这一项记「无法判定」，不写通过。`stats.py` 按 `(suite, task_id, condition, index)` 配对，报告通过翻转、覆盖率、token、耗时、pass@k、pass^k 与判分差；样本小只报配对数与分布，不做显著性声明。`stats.py` 另算答案字数与均分的相关系数，用于检查长度偏差。

## 归因口径

`result.json` 的 `classification` 按固定优先级取第一个命中的类别：空答案、核验错误、轮次耗尽、未核验引用、运行中出现过工具错误、答案不符。`tool_error` 只表示运行期间至少有一次工具调用报错，不区分模型是否重试恢复；判断真实原因要同时看 `reason` 与 `events.json` 里的错误内容。改造前后对比时，确定性检查的通过与失败以 `passed` 为准，归因标签只作分布参考。
