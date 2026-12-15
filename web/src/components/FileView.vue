<script setup>
import { onMounted, provide, ref } from 'vue';
import FileNode from './FileNode.vue';

const entries = ref([]);
const treeLoading = ref(true);
const preview = ref(null);   // {path, text} / {path, loading} / {path, error}

async function openFile(path) {
  preview.value = { path, loading: true };
  try {
    const res = await fetch(`/file?path=${encodeURIComponent(path)}`);
    const data = await res.json();
    preview.value = res.ok ? { path, text: data.text } : { path, error: data.error || '读不了这个文件' };
  } catch (err) {
    preview.value = { path, error: `读不了这个文件：${err}` };
  }
}

provide('openFile', openFile);

onMounted(async () => {
  try {
    entries.value = (await (await fetch('/files?path=')).json()).entries || [];
  } finally {
    treeLoading.value = false;
  }
});
</script>

<template>
  <div>
    <div v-if="treeLoading" class="empty-note" role="status">正在读取文件列表…</div>
    <template v-else>
      <FileNode v-for="e in entries" :key="e.path" :node="e" />
    </template>
    <div id="fileview">
      <template v-if="preview">
        <div class="empty-note">{{ preview.path }}</div>
        <div v-if="preview.loading" class="empty-note" role="status">正在读取文件…</div>
        <pre v-else-if="preview.text !== undefined">{{ preview.text }}</pre>
        <div v-else class="empty-note">{{ preview.error }}</div>
      </template>
    </div>
  </div>
</template>
