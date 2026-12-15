/* 多代理流水线的共用口径：空结构、标签、数字格式与纯文本摘要。
   useStream 用它初始化与回放，PipelineTrace 与右栏摘要用同一套词。 */

const SKILL = {
  'open-targets-graphql': '靶点关联',
  'pubmed-eutils': '文献',
  'gnomad-clinvar': '遗传',
};
const ROUTE = {
  out_of_scope: '范围外',
  direct: '直接作答',
  pass: '待判',
  evidence: '证据取证',
  llm_fallback: '模型兜底',
  clarify: '澄清',
};
const LEVEL = {
  answer: '作答',
  answer_with_gaps: '带缺口作答',
  insufficient_evidence: '证据不足',
  human_review: '人工复核',
};
const VERDICT = { pass: 'pass', revise: 'revise', reject: 'reject', unavailable: '不可用', skipped: '跳过' };

export function blankPipeline() {
  return {
    route: null,
    plan: [],
    subagents: [],
    verifications: [],
    revisions: [],
    fusion: null,
    critic: null,
    decision: null,
    orchestrator: null,
    skipped: 0,
    stage: 'route',
    ms: 0,
    requestId: '',
  };
}

export function skillLabel(skill) {
  return SKILL[skill] || skill || '证据';
}

export function levelLabel(level) {
  return LEVEL[level] || level || '';
}

export function routeLabel(name) {
  return ROUTE[name] || name || '';
}

export function verdictLabel(verdict, status) {
  if (status === 'running') return '审核中';
  return VERDICT[verdict] || verdict || '—';
}

/* 旧记录没有 pipeline 时渲染空提示；有任何一步结果就算跑过 */
export function hasPipeline(p) {
  if (!p) return false;
  return Boolean(
    p.route || (p.plan || []).length || (p.subagents || []).length
      || (p.verifications || []).length || (p.revisions || []).length
      || p.verification || p.corrections || p.fusion || p.critic || p.decision,
  );
}

export function fixed(value, digits = 1) {
  const n = Number(value);
  return Number.isFinite(n) ? n.toFixed(digits) : '—';
}

export function listOf(value) {
  if (Array.isArray(value)) return value;
  return value === undefined || value === null || value === '' ? [] : [value];
}

export function textOf(value) {
  if (value === undefined || value === null) return '';
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

export function countOf(value) {
  if (Array.isArray(value)) return value.length;
  const n = Number(value);
  return Number.isFinite(n) ? n : 0;
}

export function commandText(command) {
  return Array.isArray(command) ? command.join(' ') : textOf(command);
}

/* 子代理状态点：没有报告就算还在跑，未知状态原样交给 CSS */
export function subState(sub) {
  if (!sub || !sub.status) return 'running';
  return sub.status;
}

/* 保存的 final.pipeline 只带最终一轮 verification，没有实时事件累积的数组；
   读核验时统一成行，数组优先，缺数组时用单条最终结果兜底。 */
export function verificationRows(p) {
  const rows = listOf(p && p.verifications);
  if (rows.length) return rows;
  const single = p && p.verification;
  if (!single || typeof single !== 'object') return [];
  return [{
    round: (Number(p.corrections) || 0) + 1,
    cited: single.cited || [],
    unverified: single.unverified || [],
    verified_count: single.verified_count ?? 0,
    coverage: single.coverage ?? 0,
    ledger_size: single.ledger_size ?? 0,
    citation_error: single.citation_error || '',
    error: single.error || '',
  }];
}

/* 回灌次数以 corrections 为准；数组缺轮次时按 corrections 补占位 */
export function revisionRows(p) {
  const rows = listOf(p && p.revisions);
  const corrections = Number(p && p.corrections) || 0;
  if (rows.length >= corrections) return rows;
  const fill = Array.from(
    { length: corrections - rows.length },
    (_, index) => ({ round: rows.length + index + 2, chars: 0 }),
  );
  return [...rows, ...fill];
}

export function revisionCount(p) {
  return revisionRows(p).length;
}

/* 回放与收尾共用：把最终载荷补齐成组件能直接读的形状。
   实时事件里已经有数组时优先保留，避免用单条最终结果覆盖掉过程细节。 */
export function normalizePipeline(pipeline, fallback) {
  const chosen = pipeline && typeof pipeline === 'object' ? pipeline : fallback;
  const p = chosen && typeof chosen === 'object' ? { ...chosen } : {};
  const base = fallback && typeof fallback === 'object' ? fallback : {};

  if (!listOf(p.verifications).length) {
    const live = listOf(base.verifications);
    p.verifications = live.length ? live.map(row => ({ ...row })) : verificationRows(p);
  }
  if (!listOf(p.revisions).length) {
    const live = listOf(base.revisions);
    p.revisions = live.length ? live.map(row => ({ ...row })) : revisionRows(p);
  }
  return p;
}

export function evidenceCount(p) {
  if (!p) return 0;
  if (p.fusion && p.fusion.evidence_count !== undefined && p.fusion.evidence_count !== null) {
    return p.fusion.evidence_count;
  }
  return listOf(p.subagents).reduce((sum, sub) => sum + (Number(sub && sub.evidence_count) || 0), 0);
}

/* 右栏的纯文本摘要：只写这一问实际走到的步骤 */
export function pipelineSummary(p) {
  if (!p) return '';
  const lines = [];
  if (p.route) {
    const reason = p.route.reason ? ` · ${p.route.reason}` : '';
    lines.push(`路由：${routeLabel(p.route.name) || '—'}${reason}`);
  }
  const subagents = listOf(p.subagents).filter(sub => sub && typeof sub === 'object');
  if (subagents.length) {
    const subs = subagents.map(sub => {
      const skills = (sub.skills || []).map(skillLabel).join('+') || '证据';
      return `${skills} ${sub.status || '等待'} ${sub.evidence_count ?? 0} 条`;
    });
    lines.push(`子代理：${subs.join(' · ')}`);
  }
  const verifications = verificationRows(p);
  const ver = verifications[verifications.length - 1];
  const retryCount = revisionCount(p);
  if (ver) {
    const retry = retryCount ? ` · 回灌 ${retryCount} 次` : '';
    lines.push(`核验：覆盖 ${fixed(ver.coverage)} · 未核验 ${listOf(ver.unverified).length} · 台账 ${ver.ledger_size ?? 0}${retry}`);
  }
  if (p.fusion) {
    const f = p.fusion;
    lines.push(`融合：${f.evidence_count ?? 0} 条 · ${countOf(f.sources)} 个来源 · 引用 ${countOf(f.cited)} · 缺口 ${listOf(f.gaps).length}`);
  }
  if (p.critic) {
    const c = p.critic;
    const model = c.model ? ` · ${c.model}` : '';
    const reason = c.reason ? ` · ${c.reason}` : '';
    lines.push(`Critic：${verdictLabel(c.verdict, c.status)}${model}${reason}`);
  }
  if (p.decision) {
    const d = p.decision;
    const reasons = listOf(d.reasons).map(textOf).join('；');
    lines.push(`决策：${levelLabel(d.level) || d.level || '—'}${reasons ? ` · ${reasons}` : ''}`);
  }
  return lines.join('\n');
}
