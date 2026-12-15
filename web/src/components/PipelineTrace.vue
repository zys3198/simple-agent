<script setup>
import { computed } from 'vue';
import { ChevronRight } from 'lucide-vue-next';
import {
  blankPipeline, hasPipeline, skillLabel, levelLabel, verdictLabel, routeLabel,
  fixed, listOf, textOf, countOf, commandText, subState,
  verificationRows, revisionRows, revisionCount,
} from '../lib/pipeline.js';

const props = defineProps({ pipeline: Object, phase: String });

const p = computed(() => props.pipeline || blankPipeline());
const stage = computed(() => p.value.stage || '');
const empty = computed(() => !hasPipeline(p.value));
const emptyText = computed(() => (props.phase === 'running' ? '等待流水线事件…' : '流水线未运行'));

const subs = computed(() => listOf(p.value.subagents));
const verifications = computed(() => verificationRows(p.value));
const revisions = computed(() => revisionRows(p.value));
const retries = computed(() => revisionCount(p.value));
const latestVerify = computed(() => verifications.value[verifications.value.length - 1] || null);
const fusion = computed(() => p.value.fusion || null);
const critic = computed(() => p.value.critic || null);
const decision = computed(() => p.value.decision || null);

/* 计划里的子代理与到达的报告按 id 并成一行；只有报告没有计划也照常显示 */
const slots = computed(() => {
  const reports = subs.value.filter(report => report && typeof report === 'object');
  const byId = new Map();
  for (const report of reports) byId.set(report.id, report);
  const rows = [];
  const seen = new Set();
  for (const task of listOf(p.value.plan)) {
    if (!task || typeof task !== 'object') continue;
    const report = byId.get(task.id) || {};
    rows.push({
      ...task,
      ...report,
      prompt: report.prompt || task.prompt || '',
      skills: listOf(report.skills).length ? report.skills : listOf(task.skills),
    });
    seen.add(task.id);
  }
  for (const report of reports) if (!seen.has(report.id)) rows.push(report);
  return rows;
});

/* 子代理行的 skill 口径：skill 集用 + 连接，已查 skill 用 · 分隔 */
const skillsLabel = (row) => listOf(row.skills).map(skillLabel).join('+') || '证据';
const calledLabel = (row) => listOf(row.called_tools).map(skillLabel).join(' · ');

const currentKey = computed(() => {
  if (props.phase === 'failed') return '';   // 中断的轮次不再高亮某一步
  const value = stage.value;
  if (value === 'route') return 'route';
  if (value === 'subagents' || value === 'answer') return 'subagents';
  if (value === 'verify' || value === 'revision') return 'verify';
  if (value === 'fusion') return 'fusion';
  if (value === 'critic') return 'critic';
  if (value === 'decision') return 'decision';
  return '';
});

const evidenceState = computed(() => {
  const rows = slots.value;
  if (!rows.length) return currentKey.value === 'subagents' ? 'running' : 'idle';
  if (rows.some(row => subState(row) === 'error')) return 'bad';
  if (rows.some(row => subState(row) === 'partial')) return 'warn';
  if (rows.some(row => subState(row) !== 'ok')) return currentKey.value === 'subagents' ? 'running' : 'warn';
  return 'done';
});

const verifyState = computed(() => {
  const row = latestVerify.value;
  if (!row) return currentKey.value === 'verify' ? 'running' : 'idle';
  if (row.error) return 'bad';
  if (row.citation_error) return 'bad';
  if (listOf(row.unverified).length) return 'warn';
  return 'done';
});

const fusionState = computed(() => {
  if (!fusion.value) return currentKey.value === 'fusion' ? 'running' : 'idle';
  return listOf(fusion.value.gaps).length ? 'warn' : 'done';
});

const criticState = computed(() => {
  const row = critic.value;
  if (!row) return currentKey.value === 'critic' ? 'running' : 'idle';
  if (row.status === 'running') return 'running';
  if (row.status === 'unavailable' || row.verdict === 'unavailable' || row.verdict === 'reject') return 'bad';
  if (row.verdict === 'revise') return 'warn';
  return 'done';
});

const decisionState = computed(() => {
  const row = decision.value;
  if (!row) return currentKey.value === 'decision' ? 'running' : 'idle';
  if (row.level === 'human_review') return 'bad';
  if (row.level === 'answer_with_gaps' || row.level === 'insufficient_evidence') return 'warn';
  return 'done';
});

const short = (value, limit) => {
  const text = textOf(value).replace(/\s+/g, ' ');
  return text.length > limit ? `${text.slice(0, limit)}…` : text;
};

const steps = computed(() => {
  const route = p.value.route;
  const rows = slots.value;
  const verify = latestVerify.value;
  const merged = fusion.value;
  const review = critic.value;
  const verdict = decision.value;
  return [
    {
      key: 'route',
      label: '路由',
      state: route ? 'done' : (currentKey.value === 'route' ? 'running' : 'idle'),
      current: currentKey.value === 'route',
      value: route ? (routeLabel(route.name) || '已选择路由') : '—',
      num: route && route.reason ? short(route.reason, 46) : '',
    },
    {
      key: 'subagents',
      label: '子代理',
      state: evidenceState.value,
      current: currentKey.value === 'subagents',
      value: rows.length ? rows.map(row => `${skillsLabel(row)} ${row.evidence_count ?? '…'}`).join(' · ') : '—',
      num: rows.length ? `${rows.length} 个` : '',
    },
    {
      key: 'verify',
      label: '核验',
      state: verifyState.value,
      current: currentKey.value === 'verify',
      value: verify ? `覆盖 ${fixed(verify.coverage)} · 未核验 ${listOf(verify.unverified).length}` : '—',
      num: verify && retries.value ? `回灌 ${retries.value} 次` : '',
    },
    {
      key: 'fusion',
      label: '融合',
      state: fusionState.value,
      current: currentKey.value === 'fusion',
      value: merged ? `${merged.evidence_count ?? 0} 条 · ${countOf(merged.sources)} 个来源` : '—',
      num: merged && listOf(merged.gaps).length
        ? `缺口 ${listOf(merged.gaps).length}`
        : (merged && countOf(merged.cited) ? `引用 ${countOf(merged.cited)}` : ''),
    },
    {
      key: 'critic',
      label: 'Critic',
      state: criticState.value,
      current: currentKey.value === 'critic',
      value: review ? verdictLabel(review.verdict, review.status) : '—',
      num: review && review.model ? review.model : '',
    },
    {
      key: 'decision',
      label: '决策',
      state: decisionState.value,
      current: currentKey.value === 'decision',
      value: verdict && verdict.level ? levelLabel(verdict.level) : '—',
      num: verdict && listOf(verdict.reasons).length ? `${listOf(verdict.reasons).length} 条理由` : '',
    },
  ];
});

/* 决策检查项可能是数组或对象，统一成一行一条；缺字段就少写，不报错 */
function checkLines(checks) {
  if (!checks) return [];
  if (Array.isArray(checks)) {
    return checks.map(item => {
      if (typeof item === 'string') return item;
      if (!item || typeof item !== 'object') return textOf(item);
      const name = item.name || item.check || item.id || '';
      const state = item.ok === false ? '未通过' : item.ok === true ? '通过' : textOf(item.status);
      return [name, state, textOf(item.detail || item.reason)].filter(Boolean).join(' · ');
    }).filter(Boolean);
  }
  if (typeof checks === 'object') {
    return Object.entries(checks).map(([key, value]) => `${key}：${textOf(value)}`);
  }
  return [textOf(checks)];
}

const rowText = (value) => listOf(value).map(textOf).filter(Boolean).join(' · ');
</script>

<template>
  <div v-if="empty" class="pipe-empty">{{ emptyText }}</div>
  <div v-else class="pipeline" :class="{ 'pipe-halted': phase === 'failed' }">
    <details
      v-for="step in steps"
      :key="step.key"
      class="pipe-step"
      :class="[`pipe-${step.key}`, `is-${step.state}`, { 'is-current': step.current }]"
    >
      <summary class="pipe-head">
        <span class="pipe-dot" aria-hidden="true"></span>
        <span class="pipe-body">
          <span class="pipe-name">{{ step.label }}</span>
          <span v-if="step.key === 'subagents' && slots.length" class="pipe-subs">
            <span v-for="(row, index) in slots" :key="row.id ?? index" class="pipe-sub" :title="`${skillsLabel(row)}：${subState(row)}`">
              <i class="pipe-subdot" :class="`st-${subState(row)}`"></i>
              {{ skillsLabel(row) }} {{ row.evidence_count ?? '…' }}
            </span>
          </span>
          <span v-else-if="step.key === 'decision' && decision && decision.level" class="pipe-level" :class="`lv-${decision.level}`">
            {{ levelLabel(decision.level) }}
          </span>
          <span v-else class="pipe-val">{{ step.value }}</span>
          <span v-if="step.num" class="pipe-num">{{ step.num }}</span>
        </span>
        <ChevronRight class="pipe-chev" :size="12" :stroke-width="2" />
      </summary>

      <div class="pipe-detail">
        <template v-if="step.key === 'route'">
          <template v-if="p.route">
            <div class="pipe-line"><span class="pipe-k">路由</span><span class="pipe-v">{{ routeLabel(p.route.name) || '—' }}</span></div>
            <div v-if="p.route.source || p.route.prompt_case" class="pipe-line">
              <span class="pipe-k">来源</span>
              <span class="pipe-v">{{ p.route.source || '—' }}<template v-if="p.route.prompt_case"> · {{ p.route.prompt_case }}</template></span>
            </div>
            <div v-if="p.route.reason" class="pipe-line"><span class="pipe-k">理由</span><span class="pipe-v">{{ p.route.reason }}</span></div>
          </template>
          <div v-else class="pipe-none">还没有路由结果</div>
        </template>

        <template v-else-if="step.key === 'subagents'">
          <div v-if="p.orchestrator" class="pipe-block">
            <div class="pipe-blockhead"><b>编排器</b><span class="pipe-muted">{{ p.orchestrator.stop_reason || '取证中' }}</span></div>
            <div class="pipe-line">
              <span class="pipe-k">预算</span>
              <span class="pipe-v">
                {{ p.orchestrator.rounds ?? 0 }}/{{ p.orchestrator.max_turns || 3 }} 轮 ·
                {{ p.orchestrator.tool_calls ?? 0 }}/{{ p.orchestrator.max_tool_calls || 6 }} 次
                <template v-if="p.skipped"> · 跳过 {{ p.skipped }} 次</template>
              </span>
            </div>
            <div v-if="p.orchestrator.boundary" class="pipe-line">
              <span class="pipe-k">边界</span><span class="pipe-v">{{ p.orchestrator.boundary }}</span>
            </div>
          </div>
          <template v-if="slots.length">
            <div v-for="(row, index) in slots" :key="row.id ?? index" class="pipe-block">
              <div class="pipe-blockhead">
                <i class="pipe-subdot" :class="`st-${subState(row)}`"></i>
                <b>{{ skillsLabel(row) }}</b>
                <span v-if="row.id !== undefined && row.id !== null" class="pipe-muted">#{{ row.id }}</span>
                <span class="pipe-muted">{{ row.status || '等待' }}</span>
                <span v-if="row.origin" class="pipe-muted">{{ row.origin }}</span>
              </div>
              <div class="pipe-line"><span class="pipe-k">任务</span><span class="pipe-v">{{ row.prompt || '—' }}</span></div>
              <div class="pipe-line"><span class="pipe-k">skill 集</span><span class="pipe-v">{{ skillsLabel(row) }}</span></div>
              <div class="pipe-line"><span class="pipe-k">已查 skill</span><span class="pipe-v">{{ calledLabel(row) || '—' }}</span></div>
              <div class="pipe-line">
                <span class="pipe-k">结果</span>
                <span class="pipe-v">{{ row.evidence_count ?? 0 }} 条 · {{ row.ms ?? 0 }}ms</span>
              </div>
              <div v-if="listOf(row.identifiers).length" class="pipe-line">
                <span class="pipe-k">标识符</span><span class="pipe-v">{{ rowText(row.identifiers) }}</span>
              </div>
              <div v-if="listOf(row.gaps).length" class="pipe-line">
                <span class="pipe-k">缺口</span><span class="pipe-v">{{ rowText(row.gaps) }}</span>
              </div>
              <div v-if="row.error" class="pipe-line">
                <span class="pipe-k">错误</span><span class="pipe-v pipe-bad">{{ row.error }}</span>
              </div>
              <div v-if="listOf(row.commands).length" class="pipe-line">
                <span class="pipe-k">命令</span>
                <span class="pipe-v pipe-code">{{ listOf(row.commands).map(commandText).join('\n') }}</span>
              </div>
              <div v-if="listOf(row.raw_files).length" class="pipe-line">
                <span class="pipe-k">原始文件</span>
                <span class="pipe-v pipe-code">{{ listOf(row.raw_files).map(textOf).join('\n') }}</span>
              </div>
            </div>
          </template>
          <div v-else class="pipe-none">还没有派发子代理</div>
        </template>

        <template v-else-if="step.key === 'verify'">
          <template v-if="verifications.length">
            <div v-for="(row, index) in verifications" :key="row.round ?? index" class="pipe-block">
              <div class="pipe-blockhead">
                <b>第 {{ row.round ?? index + 1 }} 轮</b>
                <span class="pipe-muted">覆盖 {{ fixed(row.coverage) }} · 台账 {{ row.ledger_size ?? 0 }}</span>
              </div>
              <div class="pipe-line"><span class="pipe-k">已核验</span><span class="pipe-v">{{ rowText(row.cited) || '无' }}</span></div>
              <div class="pipe-line">
                <span class="pipe-k">未核验</span>
                <span class="pipe-v" :class="{ 'pipe-bad': listOf(row.unverified).length }">{{ rowText(row.unverified) || '无' }}</span>
              </div>
              <div v-if="row.citation_error" class="pipe-line">
                <span class="pipe-k">编号</span><span class="pipe-v pipe-bad">{{ row.citation_error }}</span>
              </div>
              <div v-if="row.error" class="pipe-line">
                <span class="pipe-k">错误</span><span class="pipe-v pipe-bad">{{ row.error }}</span>
              </div>
            </div>
            <div v-if="revisions.length" class="pipe-block">
              <div class="pipe-blockhead"><b>回灌</b><span class="pipe-muted">{{ revisions.length }} 次</span></div>
              <div v-for="(row, index) in revisions" :key="row.round ?? index" class="pipe-line">
                <span class="pipe-k">第 {{ row.round ?? index + 1 }} 次</span>
                <span class="pipe-v">{{ listOf(row.unverified).length }} 个未核验{{ row.chars ? ` · ${row.chars} 字` : '' }}</span>
              </div>
            </div>
          </template>
          <div v-else class="pipe-none">还没有核验结果</div>
        </template>

        <template v-else-if="step.key === 'fusion'">
          <template v-if="fusion">
            <div class="pipe-line">
              <span class="pipe-k">证据</span>
              <span class="pipe-v">{{ fusion.evidence_count ?? 0 }} 条 · {{ countOf(fusion.sources) }} 个来源</span>
            </div>
            <div class="pipe-line">
              <span class="pipe-k">引用</span>
              <span class="pipe-v">{{ countOf(fusion.cited) }} 已引用 · {{ countOf(fusion.unverified) }} 未核验</span>
            </div>
            <div class="pipe-line">
              <span class="pipe-k">覆盖</span>
              <span class="pipe-v">覆盖 {{ fixed(fusion.coverage) }} · 支撑 {{ countOf(fusion.supported) }} · 外部 {{ countOf(fusion.external) }}</span>
            </div>
            <div v-if="fusion.digest_truncated" class="pipe-line">
              <span class="pipe-k">截断</span><span class="pipe-v pipe-bad">证据包超过 12000 字符或 60 条</span>
            </div>
            <div v-if="listOf(fusion.gaps).length" class="pipe-line">
              <span class="pipe-k">缺口</span><span class="pipe-v">{{ rowText(fusion.gaps) }}</span>
            </div>
          </template>
          <div v-else class="pipe-none">还没有融合结果</div>
        </template>

        <template v-else-if="step.key === 'critic'">
          <template v-if="critic">
            <div class="pipe-line">
              <span class="pipe-k">判词</span>
              <span class="pipe-v">{{ verdictLabel(critic.verdict, critic.status) }} · {{ critic.status || '—' }}</span>
            </div>
            <div v-if="critic.model" class="pipe-line"><span class="pipe-k">模型</span><span class="pipe-v">{{ critic.model }}</span></div>
            <div v-if="critic.reason" class="pipe-line"><span class="pipe-k">理由</span><span class="pipe-v">{{ critic.reason }}</span></div>
            <div v-if="listOf(critic.issues).length" class="pipe-line">
              <span class="pipe-k">问题</span><span class="pipe-v">{{ rowText(critic.issues) }}</span>
            </div>
            <div v-if="listOf(critic.missing).length" class="pipe-line">
              <span class="pipe-k">缺失</span><span class="pipe-v">{{ rowText(critic.missing) }}</span>
            </div>
          </template>
          <div v-else class="pipe-none">还没有 critic 结果</div>
        </template>

        <template v-else-if="step.key === 'decision'">
          <template v-if="decision">
            <div class="pipe-line">
              <span class="pipe-k">档位</span>
              <span class="pipe-v">
                <span v-if="decision.level" class="pipe-level" :class="`lv-${decision.level}`">{{ levelLabel(decision.level) }}</span>
                <span v-else>—</span>
              </span>
            </div>
            <div v-if="listOf(decision.reasons).length" class="pipe-line">
              <span class="pipe-k">理由</span><span class="pipe-v">{{ rowText(decision.reasons) }}</span>
            </div>
            <div v-for="(line, index) in checkLines(decision.checks)" :key="index" class="pipe-line">
              <span class="pipe-k">检查</span><span class="pipe-v">{{ line }}</span>
            </div>
          </template>
          <div v-else class="pipe-none">还没有决策结果</div>
        </template>
      </div>
    </details>
  </div>
</template>
