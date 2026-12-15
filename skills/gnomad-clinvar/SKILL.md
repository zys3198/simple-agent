---
name: gnomad-clinvar
description: 查基因约束、变异人群频率与 ClinVar 临床分类时读。gnomAD（GRCh38，r4）走 GraphQL，ClinVar 走 NCBI E-utilities，脚本只用标准库；含命令、字段与判读边界。
---

# gnomAD 与 ClinVar

遗传证据分两问：这个基因 tolerate 功能缺失吗（gnomAD 约束），这个变异被临床怎么分类（ClinVar）。两个数据源回答的不是同一件事，答案里要分开写。

## 命令

脚本在 `skills/gnomad-clinvar/scripts/gnomad.py`，只用标准库，任何 python3 都能跑。原始响应落 `.tmp/responses/`，渲染后的表格另存 `.txt`，路径都会打印出来。

```bash
# 基因：gnomAD 约束（pLI / LOEUF）+ 该基因的 ClinVar 变异分类
python3 skills/gnomad-clinvar/scripts/gnomad.py gene APOE

# 变异：先按 rsID 搜 gnomAD variant id，再取频率与后果
python3 skills/gnomad-clinvar/scripts/gnomad.py variant rs429358

# 疾病或任意词：ClinVar 检索 + 摘要（基因、分类、trait、MONDO）
python3 skills/gnomad-clinvar/scripts/gnomad.py clinvar "Alzheimer disease" 10

# 基因：ClinVar 检索（等价于 clinvar "APOE[gene]"）
python3 skills/gnomad-clinvar/scripts/gnomad.py clinvar-gene APOE 10
```

## 字段

| 命令 | 输出行（tab 分隔） |
|---|---|
| `gene` | `symbol  ENSG  pLI=…  LOEUF=…  ClinVar 变异数`，随后每个变异一行 `VCV  variant_id  significance  stars  hgvsc  hgvsp  consequence` |
| `variant` | `rsID  variant_id  gene  ENSG  consequence  hgvsc  hgvsp  AC  AN  AF` |
| `clinvar` | `VCV  gene  classification  review_status  trait (MONDO_…)` |

`AF = AC / AN`，来自 gnomAD joint 数据集；`LOEUF` 是 `oe_lof_upper`，越小越不耐受功能缺失。

## 判读边界

- 人群频率不是致病性：常见变异也可以有临床分类，罕见也不等于致病。结论里写「频率」或「关联」，不写「导致」。
- ClinVar 分类可能互相冲突（`Conflicting classifications of pathogenicity`），这时把冲突写进证据，不替它选边。
- 坐标与数据集固定为 GRCh38、gnomAD r4；换数据集要在方法段写明。
- gnomAD 的 ClinVar 列表是「该基因已收录的变异」，不是「该基因的全部变异」；没有收录不代表阴性。
- 疾病检索命中的变异可能来自多个基因，选哪条要在证据段写清基因与 VCV。

## 交卷

答案里的 ENSG 与 `MONDO_…` 只要出现在本次脚本输出或落盘原始响应里，就能被外部核验脚本查到。不要把记忆里的变异 id 写进答案。
