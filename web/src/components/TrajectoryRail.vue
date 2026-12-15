<script setup>
import { computed, nextTick, reactive, ref, watch } from 'vue';
import { PanelRightOpen, PanelRightClose, ChevronDown } from 'lucide-vue-next';
import { chat } from '../composables/useStream.js';
import { rail, openRail, closeRail } from '../composables/useRail.js';
import { state, refreshMcp } from '../composables/useSessions.js';
import RecordCard from './RecordCard.vue';
import FileView from './FileView.vue';
import PromptSheet from './PromptSheet.vue';
import PipelineTrace from './PipelineTrace.vue';

const body = ref(null);
const stepOpen = reactive({});   // `${turn}:${step}` → 展开；不落盘，刷新回到收起
const stripBtn = ref(null);      // 收起态的窄条按钮
const closeBtn = ref(null);      // 展开后的收起按钮
const floatOpenBtn = ref(null);  // 窄屏浮起的打开按钮

/* 触发按钮开合后会消失，焦点交给对面那个按钮，别掉到 body 上 */
async function handleOpen() {
  openRail();
  await nextTick();
  closeBtn.value?.focus();
}

async function handleClose() {
  const floating = rail.floating;
  closeRail();
  await nextTick();
  (floating ? floatOpenBtn.value : stripBtn.value)?.focus();
}

/* 窄屏覆盖层按 Esc 收起，焦点回到打开按钮 */
function onRailKey(e) {
  if (e.key !== 'Escape' || !rail.floating || !rail.open) return;
  e.preventDefault();
  handleClose();
}

function skillOf(args) {
  const path = (args && (args.path || args.command)) || '';
  const m = String(path).match(/skills\/([a-z0-9-]+)\//);
  return m ? m[1] : '';
}

/* 工具卡片上的名字取用户看得懂的参数：文件取末两级，命令取首行 */
function shortTarget(args) {
  if (args.path) return String(args.path).split('/').filter(Boolean).slice(-2).join('/');
  if (args.command) return String(args.command).split('\n')[0].slice(0, 60);
  if (args.query) return `「${String(args.query).slice(0, 40)}」`;
  return '';
}

function tokenText(usage, key) {
  const value = usage && usage[key];
  return value === undefined || value === null ? '' : `${value} tokens`;
}

/* 流水线事件由 PipelineTrace 展示，不在 step 里单独占一行 */
const PIPELINE_EVENTS = new Set([
  'route_decision', 'evidence_plan', 'subagent_start', 'subagent_end',
  'verification_result', 'revision_requested', 'revision_end', 'fusion_result',
  'critic_start', 'critic_result', 'decision', 'pipeline_end',
]);

/* 一次请求算一个 step：上下文 + 那条 assistant 消息 + 它带回来的全部工具结果 */
function stepsOf(turn) {
  const steps = [];
  const args = {};
  let current = null;
  const ensure = () => {
    if (!current) {
      current = { ctx: null, msg: null, tools: [], loose: [] };
      steps.push(current);
    }
    return current;
  };
  for (const ev of turn.events) {
    if (ev.type === 'request_start') {
      current = { ctx: ev, msg: null, tools: [], loose: [] };
      steps.push(current);
    } else if (ev.type === 'message_end') {
      if (ev.summary) ensure().msg = ev;
      else current = null;   // 用户提问那条 message_end 不属于任何 step；下条事件重新开一个
    } else if (ev.type === 'tool_execution_start') {
      args[ev.tool_call_id] = ev.args || {};
    } else if (ev.type === 'tool_execution_end') {
      ensure().tools.push({ ...ev, args: args[ev.tool_call_id] || {} });
    } else if (ev.type !== 'turn_start' && !PIPELINE_EVENTS.has(ev.type)) {
      ensure().loose.push(ev);
    }
  }
  return steps.map((step, index) => ({
    index,
    ctx: step.ctx,
    msg: step.msg,
    skeleton: skeletonOf(step),
    tokens: tokensOf(step),
    recs: cardsOf(step),
  }));
}

function skeletonOf(step) {
  const summary = (step.msg && step.msg.summary) || {};
  const names = summary.tool_calls || [];
  const tools = step.tools.map(t => t.tool_name);
  if (names.length) return `模型 → ${names.join(', ')}`;
  if (tools.length) return tools.join(', ');
  if (summary.chars) return `模型 · ${String(summary.chars)} 字`;
  return '上下文';
}

function tokensOf(step) {
  const usage = (step.msg && step.msg.summary && step.msg.summary.usage) || {};
  return tokenText(usage, 'completion_tokens');
}

function cardsOf(step) {
  const recs = [];
  if (step.ctx) {
    const usage = (step.msg && step.msg.summary && step.msg.summary.usage) || {};
    const ctx = step.ctx;
    const chars = (ctx.messages || []).reduce((a, m) => a + m.chars, 0);
    recs.push({
      kind: '上下文',
      tone: 'ctx',
      name: `${ctx.message_count} 条消息 · 工具 ${ctx.tool_count ?? '?'} 件`,
      // 首次请求还没有 usage，这一栏就留空，不显示 0；前缀哈希用来核对 KV 缓存是否命中
      num: [
        tokenText(usage, 'prompt_tokens'),
        ctx.prefix_hash ? `前缀 ${ctx.prefix_hash}` : '',
        ctx.tools_chars ? `工具定义 ${ctx.tools_chars} 字` : '',
        `${chars} 字`,
      ].filter(Boolean).join(' · '),
      body: (ctx.messages || []).map((m, i) => `${i + 1}. ${m.role} · ${m.chars} 字\n${m.preview}`).join('\n\n'),
    });
  }
  if (step.msg) {
    const s = step.msg.summary || {};
    const usage = s.usage || {};
    recs.push({
      kind: '模型',
      tone: s.tool_calls && s.tool_calls.length ? 'tool' : 'model',
      name: s.tool_calls && s.tool_calls.length ? s.tool_calls.join(', ') : '正文',
      num: [tokenText(usage, 'completion_tokens'), `${s.chars ?? 0} 字`, `思考 ${s.reasoning_chars ?? 0} 字`]
        .filter(Boolean).join(' · '),
      body: step.msg.message ? (step.msg.message.reasoning || step.msg.message.text || '') : '',
    });
  }
  for (const ev of step.tools) {
    const skill = skillOf(ev.args);
    recs.push({
      kind: `${ev.tool_name}${skill ? '·技能' : ''}`,
      tone: ev.is_error ? 'err' : skill ? 'skill' : 'tool',
      name: skill || shortTarget(ev.args) || ev.tool_name,
      num: `${ev.content.length} 字 · ${ev.ms ?? 0}ms`,
      body: `参数：${JSON.stringify(ev.args, null, 2)}\n\n${ev.is_error ? '报错' : '返回'}（${ev.content.length} 字）：\n${ev.content}`,
      err: !!ev.is_error,
    });
  }
  for (const ev of step.loose) {
    if (ev.type === 'loop_stop') recs.push({ kind: '停止', tone: 'err', name: ev.reason, num: '', body: '' });
    else if (ev.type === 'forced_final_answer') recs.push({ kind: '收束', tone: 'ctx', name: '预算用尽，要求不带工具作答', num: '', body: '' });
    else if (ev.type === 'context_compressed') {
      recs.push({
        kind: '压缩',
        tone: 'ctx',
        name: `折叠 ${ev.count} 条旧工具结果`,
        num: ev.prompt_tokens ? `${ev.prompt_tokens} tokens 触发` : '',
        body: '',
      });
    }
  }
  return recs;
}

/* 收在一轮末尾、又不属于某个 step 的卡片：答案 */
function tailOf(turn) {
  const recs = [];
  if (turn.phase === 'done') {
    recs.push({
      kind: '答案',
      tone: 'model',
      name: `${turn.answer.length} 字`,
      num: `${turn.turns} 轮 · ${turn.calls} 次工具调用`,
      body: turn.answer,
    });
  }
  return recs;
}

const groups = computed(() => chat.turns.map((t, i) => ({
  turn: t,
  index: i,
  title: `第 ${i + 1} 问：${(t.question || '').slice(0, 24)}`,
  user: { kind: '用户', tone: 'user', name: t.question, num: `${(t.question || '').length} 字`, body: t.question },
  steps: stepsOf(t),
  tail: tailOf(t),
  open: t.railOpen !== false,
})));

function stepKey(turnIndex, stepIndex) {
  return `${turnIndex}:${stepIndex}`;
}

function isOpen(turnIndex, stepIndex) {
  return stepOpen[stepKey(turnIndex, stepIndex)] === true;
}

function toggleStep(turnIndex, stepIndex) {
  const key = stepKey(turnIndex, stepIndex);
  stepOpen[key] = !stepOpen[key];
}

/* MCP 连接状态：配置里有几条 server、各自连上没 */
const mcpServers = computed(() => (state.mcp && state.mcp.servers) || []);

function statusText(server) {
  if (server.status === 'connected') return `已连接 · ${server.tools} 个工具`;
  if (server.status === 'connecting') return '连接中…';
  if (server.status === 'failed') return `失败：${(server.error || '').split('\n')[0]}`;
  if (server.status === 'disconnected') return `断线：${(server.error || '').split('\n')[0]}`;
  return server.status;
}

watch(() => rail.open, (open) => { if (open) refreshMcp(); });

/* 新记录进栏时跟到底，翻上去看旧记录时不打扰 */
watch(() => chat.turns.reduce((a, t) => a + t.events.length, 0), async () => {
  await nextTick();
  const el = body.value;
  if (el && el.scrollHeight - el.scrollTop - el.clientHeight < 160) el.scrollTop = el.scrollHeight;
});
</script>

<template>
  <aside id="rightbar" class="rightbar" :class="{ floating: rail.floating, closed: !rail.open }"
         :inert="rail.floating && !rail.open ? '' : null" @keydown="onRailKey">
    <div class="strip">
      <button ref="stripBtn" class="stripbtn" type="button" title="展开右栏" aria-label="展开右栏" @click="handleOpen()">
        <PanelRightOpen :size="16" :stroke-width="1.75" />
      </button>
    </div>
    <div class="tabs" role="tablist">
      <button role="tab" :aria-selected="rail.tab === 'trajectory'" @click="rail.tab = 'trajectory'">轨迹</button>
      <button role="tab" :aria-selected="rail.tab === 'files'" @click="rail.tab = 'files'">文件</button>
      <button ref="closeBtn" class="collapse" type="button" title="收起右栏" aria-label="收起右栏" @click="handleClose()">
        <PanelRightClose :size="16" :stroke-width="1.75" class="ico" />
      </button>
    </div>
    <div ref="body" class="tabbody">
      <div class="pane" v-show="rail.tab === 'trajectory'">
        <PromptSheet />
        <div v-if="mcpServers.length" class="mcp-line">
          <span>MCP</span>
          <span v-for="s in mcpServers" :key="s.name" class="mcp-item" :class="`mcp-${s.status}`">
            {{ s.name }} · {{ statusText(s) }}
          </span>
        </div>
        <template v-if="groups.length">
          <template v-for="g in groups" :key="g.index">
            <button class="turnmark" type="button" :aria-expanded="String(g.open)"
                    @click="g.turn.railOpen = !g.open">
              <ChevronDown class="ico chev" :size="14" :stroke-width="2" />
              <span>{{ g.title }}</span>
            </button>
            <div class="turngroup" v-show="g.open">
              <RecordCard :rec="g.user" />
              <PipelineTrace :pipeline="g.turn.pipeline" :phase="g.turn.phase" />
              <div v-for="(s, j) in g.steps" :key="j" class="step">
                <button class="stepmark" type="button" :aria-expanded="String(isOpen(g.index, j))"
                        @click="toggleStep(g.index, j)">
                  <ChevronDown class="ico chev" :size="12" :stroke-width="2" />
                  <span class="what">{{ s.skeleton }}</span>
                  <span class="num">{{ s.tokens }}</span>
                </button>
                <div v-show="isOpen(g.index, j)" class="stepcards">
                  <RecordCard v-for="(r, k) in s.recs" :key="k" :rec="r" />
                </div>
              </div>
              <RecordCard v-for="(r, k) in g.tail" :key="`tail-${k}`" :rec="r" />
            </div>
          </template>
        </template>
        <div v-else class="empty-note">还没有运行记录</div>
      </div>
      <div class="pane" v-show="rail.tab === 'files'">
        <FileView />
      </div>
    </div>
  </aside>
  <div class="backdrop" :class="{ shown: rail.floating && rail.open }" @click="handleClose()"></div>
  <button ref="floatOpenBtn" class="right-open" :class="{ shown: rail.floating && !rail.open }" type="button"
          title="打开右栏" aria-label="打开右栏" @click="handleOpen()">
    <PanelRightOpen :size="16" :stroke-width="1.75" class="ico" />
  </button>
</template>
