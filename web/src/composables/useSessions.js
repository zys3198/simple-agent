/* 会话、模型与系统提示词：全站只有这一份状态 */
import { reactive } from 'vue';

export const state = reactive({
  list: [],       // [{id,title,updated,count,q,model}]
  current: null,  // 当前会话的 meta
  spec: null,     // /prompt 的返回
  model: '',
  mcp: null,      // /mcp 的返回：服务端连接状态、已取出的工具、配置诊断
  loading: true,  // 会话列表首帧还没到，侧栏画骨架行
});

export async function refresh() {
  try {
    const data = await (await fetch('/sessions')).json();
    state.list = data.sessions;
    if (!state.current && data.current) state.current = data.sessions.find(s => s.id === data.current) || null;
    if (state.current) state.model = state.current.model || state.model;
  } finally {
    state.loading = false;
  }
}

export async function loadSpec() {
  state.spec = state.spec || await (await fetch('/prompt')).json();
  state.model = (state.current && state.current.model) || state.spec.model;
}

/* MCP 连接归会话，所以每次换会话、问完一轮都重新取一次状态 */
export async function refreshMcp() {
  try {
    state.mcp = await (await fetch('/mcp')).json();
  } catch (err) {
    state.mcp = null;
  }
}

export async function createSession() {
  const data = await (await fetch('/sessions', { method: 'POST' })).json();
  state.current = data.session;
  await refresh();
  await refreshMcp();
  return state.current;
}

export async function selectSession(id) {
  const res = await fetch(`/sessions/${id}/select`, { method: 'POST' });
  if (!res.ok) { await refresh(); return null; }
  state.current = (await res.json()).session;
  await refresh();
  return state.current;
}

export async function fetchTurns(id) {
  const data = await (await fetch(`/sessions/${id}/turns`)).json();
  return data.turns || [];
}

export async function renameSession(id, title) {
  await fetch(`/sessions/${id}/rename`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ title }),
  });
  if (state.current && state.current.id === id) state.current.title = title;
  await refresh();
}

export async function deleteSession(id) {
  await fetch(`/sessions/${id}/delete`, { method: 'POST' });
  if (state.current && state.current.id === id) state.current = null;
  await refresh();
}

export async function pickModel(id) {
  const res = await fetch('/model', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ model: id }),
  });
  if (!res.ok) return;
  state.current = (await res.json()).session;
  state.model = state.current.model;
}

export async function clearContext() {
  await fetch('/clear', { method: 'POST' });
}
