<script setup>
import Question from './Question.vue';
import ProcessBlock from './ProcessBlock.vue';
import Answer from './Answer.vue';
import EvidenceBadge from './EvidenceBadge.vue';

defineProps({ turn: Object });

/* 四档决策只有后三档需要在答案前明确提示；answer 或旧记录缺字段时不显示 */
const GATE = {
  human_review: '待人工复核：以下内容为系统草稿，不作为最终答案。',
  insufficient_evidence: '证据不足：本轮没有形成可交付结论。',
  answer_with_gaps: '带缺口作答：结论只在已核验证据范围内成立，缺口见下。',
};

function gateText(level) {
  return GATE[level] || '';
}
</script>

<template>
  <section class="turn">
    <Question :question="turn.question" />
    <div class="a">
      <ProcessBlock :turn="turn" />
      <div class="errs">
        <div v-for="(e, i) in turn.errors" :key="i" class="tool-err">{{ e }}</div>
      </div>
      <div v-if="turn.text" class="stream">{{ turn.text }}</div>
      <div v-if="turn.phase === 'failed'" class="alert" role="alert">
        <b>这一轮没有结果</b>
        <div>{{ turn.error }}</div>
      </div>
      <template v-if="turn.phase === 'done'">
        <div
          v-if="gateText(turn.decision)"
          class="decision-gate"
          :class="`decision-gate-${turn.decision}`"
          role="status"
        >{{ gateText(turn.decision) }}</div>
        <Answer :turn="turn" :class="{ draft: turn.decision === 'human_review' }" />
        <EvidenceBadge :verification="turn.verification" :answer="turn.answer" />
      </template>
    </div>
  </section>
</template>
