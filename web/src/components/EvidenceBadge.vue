<script setup>
import { computed } from 'vue';
import { BookOpen, ExternalLink } from 'lucide-vue-next';
import { describeCitation, joinName } from '../lib/ids.js';

const props = defineProps({ verification: Object, answer: String });

const rows = computed(() => {
  const verification = props.verification || {};
  const cited = verification.cited || [];
  const byId = new Map((verification.ledger || []).map(r => [r.identifier, r]));
  const resolved = cited.map(id => {
    const hit = byId.get(id) || {};
    return describeCitation(id, hit.snippet || '', props.answer || '');
  });

  // 同一批引用里若只拿到「familial」「late-onset」这类亚型词，补上同批的主疾病名
  const counts = new Map();
  for (const r of resolved) {
    if (r.kind !== '疾病' || !r.named) continue;
    counts.set(r.title, (counts.get(r.title) || 0) + 1);
  }
  let main = '';
  let best = 0;
  for (const [name, count] of counts) {
    if (count > best || (count === best && name.length < main.length)) {
      main = name;
      best = count;
    }
  }
  if (!main) return resolved;
  return resolved.map(r => (r.qualifier ? { ...r, title: joinName(r.qualifier, main), sub: '' } : r));
});

const pageCount = computed(() => new Set(rows.value.map(r => r.url).filter(Boolean)).size);
</script>

<template>
  <div class="badges">
    <details class="badge cite-badge">
      <summary>
        <BookOpen :size="13" :stroke-width="1.75" />
        <span>引用了 {{ pageCount }} 个网页</span>
      </summary>
      <div v-if="rows.length" class="cite-list">
          <component
            :is="r.url ? 'a' : 'div'"
            v-for="(r, i) in rows"
            :key="r.id"
            class="cite-card"
            :href="r.url || undefined"
            :target="r.url ? '_blank' : undefined"
            :rel="r.url ? 'noopener' : undefined"
            :title="r.title"
          >
            <span class="cite-body">
              <span class="cite-head">
                <span class="cite-title">{{ r.title }}</span>
                <span class="cite-site" :class="r.siteKey">{{ r.site }}</span>
              </span>
              <span class="cite-meta">
                <span class="cite-num">{{ i + 1 }}</span>
                <span class="cite-kind">{{ r.kind }}</span>
                <span v-if="r.sub" class="cite-sub">{{ r.sub }}</span>
                <span class="cite-id">{{ r.id }}</span>
              </span>
              <span v-if="r.displayUrl" class="cite-url">{{ r.displayUrl }}</span>
            </span>
            <ExternalLink v-if="r.url" :size="12" :stroke-width="1.75" class="cite-open" />
          </component>
      </div>
      <div v-else class="badge-note">答案里没有可核验的标识符</div>
    </details>
  </div>
</template>
