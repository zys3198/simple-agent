/* 一轮问答的状态与 NDJSON 流：聊天区与右栏都从这份 turns 渲染 */
import { reactive } from 'vue';
import { blankPipeline, normalizePipeline } from '../lib/pipeline.js';

export const chat = reactive({
  turns: [],
  busy: false,
  gen: 0,        // 换会话就加一，用来重建对话区做一次蒸入
  ctxBase: '',   // 上下文 N 条 · M 字
  ctxRound: '',  // 本轮 ↑p ↓c
});

/* 右栏轨迹只画这几类事件；delta 不进数组，否则每次追字都要重画整栏 */
const KEPT = new Set([
  'turn_start', 'request_start', 'context_compressed', 'message_end',
  'tool_execution_start', 'tool_execution_end', 'loop_stop', 'forced_final_answer',
  'route_decision', 'orchestrator_start', 'orchestrator_end', 'tool_call_skipped',
  'evidence_plan', 'subagent_start', 'subagent_end',
  'verification_result', 'revision_requested', 'revision_end', 'fusion_result',
  'critic_start', 'critic_result', 'decision', 'pipeline_end',
]);

function blankTurn(question) {
  return {
    question,
    reasoning: '',
    text: '',
    answer: '',
    verification: null,
    decision: '',
    pipeline: blankPipeline(),
    events: [],
    errors: [],          // 工具报错，在聊天区过程块下方露一行
    calls: 0,
    turns: 0,
    usage: { p: 0, c: 0 },
    phase: 'running',    // running | done | failed
    error: '',
    fold: true,          // 过程块展开状态
    railOpen: true,      // 右栏这一问的记录组展开状态
  };
}

export function applyEvent(turn, ev) {
  const pipe = turn.pipeline;
  if (KEPT.has(ev.type)) turn.events.push(ev);
  switch (ev.type) {
    case 'turn_start':
      turn.turns++;
      break;
    case 'reasoning_delta':
      turn.reasoning += ev.text;
      break;
    case 'text_delta':
      turn.text += ev.text;
      break;
    case 'request_start': {
      const chars = (ev.messages || []).reduce((a, m) => a + m.chars, 0);
      chat.ctxBase = `上下文 ${ev.message_count} 条 · ${chars} 字`;
      chat.ctxRound = '';
      break;
    }
    case 'context_compressed':
      chat.ctxBase += ` · 折叠 ${ev.count} 条旧工具结果`;
      break;
    case 'message_end': {
      const u = ev.summary && ev.summary.usage;
      if (u) {
        turn.usage.p += u.prompt_tokens || 0;
        turn.usage.c += u.completion_tokens || 0;
        chat.ctxRound = `本轮 ↑${u.prompt_tokens ?? '-'} ↓${u.completion_tokens ?? '-'}`;
      }
      break;
    }
    case 'tool_execution_start':
      turn.calls++;
      break;
    case 'tool_execution_end':
      if (ev.is_error) turn.errors.push(`${ev.tool_name} 返回错误，已记入右栏轨迹`);
      break;
    case 'route_decision':
      if (pipe) {
        pipe.route = {
          name: ev.route || '',
          reason: ev.reason || '',
          source: ev.source || '',
          prompt_case: ev.prompt_case || '',
        };
        pipe.stage = 'subagents';
      }
      break;
    case 'orchestrator_start':
      if (pipe) {
        pipe.orchestrator = { ...ev, rounds: 0, tool_calls: 0 };
        pipe.stage = 'subagents';
      }
      break;
    case 'orchestrator_end':
      if (pipe) {
        pipe.orchestrator = { ...(pipe.orchestrator || {}), ...ev };
        pipe.stage = 'answer';
      }
      break;
    case 'tool_call_skipped':
      if (pipe) pipe.skipped = (pipe.skipped || 0) + 1;
      break;
    case 'evidence_plan':
      if (pipe) pipe.plan = ev.tasks || [];
      break;
    case 'subagent_start':
      if (pipe) {
        if (!pipe.subagents.some(s => s.id === ev.id)) pipe.subagents.push({ ...ev });
        pipe.stage = 'subagents';
      }
      break;
    case 'subagent_end':
      if (pipe) {
        const row = pipe.subagents.find(s => s.id === ev.id);
        const merged = {
          ...(row || {}),
          ...ev,
          identifiers: ev.identifiers || (row && row.identifiers) || [],
          raw_files: ev.raw_files || (row && row.raw_files) || [],
          gaps: ev.gaps || (row && row.gaps) || [],
          commands: ev.commands || (row && row.commands) || [],
        };
        if (row) Object.assign(row, merged);
        else pipe.subagents.push(merged);
        pipe.stage = 'answer';
      }
      break;
    case 'verification_result':
      if (pipe) {
        pipe.verifications.push({ ...ev, round: ev.round ?? pipe.verifications.length + 1 });
        pipe.stage = 'verify';
      }
      break;
    case 'revision_requested':
      if (pipe) {
        pipe.revisions.push({
          round: ev.round ?? pipe.revisions.length + 1,
          unverified: ev.unverified || [],
          chars: 0,
        });
        pipe.stage = 'revision';
      }
      break;
    case 'revision_end':
      if (pipe) {
        const last = pipe.revisions[pipe.revisions.length - 1];
        if (last) {
          last.chars = ev.chars ?? last.chars ?? 0;
          if (ev.round !== undefined) last.round = ev.round;
        } else {
          pipe.revisions.push({ round: ev.round ?? 1, unverified: [], chars: ev.chars ?? 0 });
        }
        pipe.stage = 'verify';
      }
      break;
    case 'fusion_result':
      if (pipe) {
        pipe.fusion = { ...ev };
        pipe.stage = 'fusion';
      }
      break;
    case 'critic_start':
      if (pipe) {
        pipe.critic = { model: ev.model || '', status: 'running' };
        pipe.stage = 'critic';
      }
      break;
    case 'critic_result':
      if (pipe) {
        pipe.critic = { ...ev };
        pipe.stage = 'decision';
      }
      break;
    case 'decision':
      if (pipe) {
        pipe.decision = { level: ev.level || '', reasons: ev.reasons || [], checks: ev.checks || [] };
        pipe.stage = 'decision';
      }
      break;
    case 'pipeline_end':
      if (pipe) {
        pipe.ms = ev.ms ?? pipe.ms ?? 0;
        // 决策事件缺档位时用收尾事件补齐，细节里已有的理由与检查不丢
        if (ev.level && !(pipe.decision && pipe.decision.level)) {
          pipe.decision = {
            level: ev.level,
            reasons: (pipe.decision && pipe.decision.reasons) || [],
            checks: (pipe.decision && pipe.decision.checks) || [],
          };
        }
        pipe.stage = 'done';
      }
      break;
  }
}

function finish(turn, data) {
  turn.fold = false;   // 完成后收起，需要时点标题展开
  turn.text = '';      // 流式文本已经被带格式的答案取代
  turn.answer = data.answer || '（没有返回正文）';
  turn.verification = data.verification || {};
  const rebuilt = turn.pipeline;
  turn.pipeline = normalizePipeline(data.pipeline || rebuilt, rebuilt);
  if (turn.pipeline) turn.pipeline.requestId = data.request_id || (turn.pipeline.requestId || '');
  turn.decision = data.decision || '';
  if (turn.pipeline) {
    // 最终载荷没带 decision 时用顶层档位补齐，流程条仍能显示决策步
    if (turn.decision && !turn.pipeline.decision) {
      turn.pipeline.decision = { level: turn.decision, reasons: [], checks: [] };
    }
    turn.pipeline.stage = 'done';
  }
  turn.phase = 'done';
}

function fail(turn, message) {
  turn.fold = false;
  turn.error = message;
  turn.phase = 'failed';
}

function usageOf(events) {
  const usage = { p: 0, c: 0 };
  for (const ev of events || []) {
    const u = ev.type === 'message_end' && ev.summary && ev.summary.usage;
    if (!u) continue;
    usage.p += u.prompt_tokens || 0;
    usage.c += u.completion_tokens || 0;
  }
  return usage;
}

/* 回放：把落盘的记录装成同一套 turns，聊天区与右栏都走同一份渲染。
   旧记录没有 pipeline 时，用同一套 applyEvent 从事件里重建一份。 */
export function replay(rows) {
  chat.turns = (rows || []).map(r => {
    const events = (r.events || []).filter(ev => KEPT.has(ev.type));
    const turn = blankTurn(r.question);
    const base = chat.ctxBase;
    const round = chat.ctxRound;
    for (const ev of events) applyEvent(turn, ev);
    chat.ctxBase = base;   // 历史事件不该改写页脚的当前上下文计量
    chat.ctxRound = round;
    turn.events = events;
    turn.reasoning = r.reasoning || '';
    turn.answer = r.answer;
    turn.verification = r.verification || {};
    turn.turns = r.turns ?? turn.turns;
    turn.calls = r.calls ?? turn.calls;
    turn.usage = usageOf(events);
    turn.phase = 'done';
    turn.fold = false;
    turn.railOpen = false;   // 历史轮默认收起，当前轮问的时候才展开
    const rebuilt = turn.pipeline;
    turn.pipeline = normalizePipeline(r.pipeline || rebuilt, rebuilt);   // 落盘的 pipeline 优先，缺核验数组时用事件或最终结果补齐
    turn.decision = r.decision || '';
    if (turn.pipeline) {
      if (turn.decision && !turn.pipeline.decision) {
        turn.pipeline.decision = { level: turn.decision, reasons: [], checks: [] };
      }
      turn.pipeline.stage = 'done';
    }
    return turn;
  });
  chat.busy = false;
  chat.gen++;
}

/* 返回 final 载荷（含 session meta），调用方据此刷新会话列表 */
export async function ask(question) {
  question = String(question).trim();
  if (!question || chat.busy) return null;
  chat.busy = true;
  chat.turns.push(blankTurn(question));
  const turn = chat.turns[chat.turns.length - 1];   // 取回代理，直接改裸对象不会触发重绘
  let final = null;
  try {
    const res = await fetch('/ask', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ question }),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const reader = res.body.getReader();
    const dec = new TextDecoder();
    let buf = '';
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let nl;
      while ((nl = buf.indexOf('\n')) >= 0) {
        const line = buf.slice(0, nl).trim();
        buf = buf.slice(nl + 1);
        if (!line) continue;
        const msg = JSON.parse(line);
        if (msg.type === 'event') applyEvent(turn, msg.event);
        else if (msg.type === 'final') final = msg;
        else if (msg.type === 'failure') fail(turn, msg.message);
      }
    }
    if (final) finish(turn, final);
    else if (turn.phase === 'running') fail(turn, '连接在给出答案前结束。');
  } catch (err) {
    fail(turn, String(err));
  } finally {
    chat.busy = false;
  }
  return final;
}

export async function abort() {
  if (!chat.busy) return;
  await fetch('/abort', { method: 'POST' });
}
