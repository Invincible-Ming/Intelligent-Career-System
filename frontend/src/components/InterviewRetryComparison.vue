<script setup lang="ts">
type Coverage = {
  status: "covered" | "partial" | "missing" | "unverified";
  quote: string;
};

defineProps<{
  question: string;
  before: string;
  after: string;
  points: { point: string; before: Coverage; after: Coverage }[];
}>();

const statusText: Record<Coverage["status"], string> = {
  covered: "已覆盖",
  partial: "部分覆盖",
  missing: "未覆盖",
  unverified: "未核实",
};

function improvement(before: Coverage["status"], after: Coverage["status"]) {
  if (before === "unverified" || after === "unverified") return "待核对";
  if (before === "covered") return after === "covered" ? "保持覆盖" : "覆盖下降";
  if (after === "covered") return "已补上";
  if (after === "partial" && before === "missing") return "补上了一部分";
  return "仍需补充";
}
</script>

<template>
  <section class="setup-card retry-comparison" aria-labelledby="retry-comparison-title">
    <h2 id="retry-comparison-title">原题复练对照</h2>
    <p>{{ question }}</p>
    <div class="two-col">
      <div class="feedback-subcard">
        <h3>原回答</h3>
        <p class="answer-copy">{{ before }}</p>
      </div>
      <div class="feedback-subcard">
        <h3>复练回答</h3>
        <p class="answer-copy">{{ after }}</p>
      </div>
    </div>
    <h3 class="mt-lg">考察点对照</h3>
    <ul v-if="points.length" class="retry-points">
      <li v-for="(item, index) in points" :key="index">
        <div class="row spread wrap">
          <strong>{{ item.point }}</strong>
          <span class="badge">{{ improvement(item.before.status, item.after.status) }}</span>
        </div>
        <div class="two-col">
          <div>
            <small class="muted">原回答 · {{ statusText[item.before.status] }}</small>
            <blockquote v-if="item.before.quote">{{ item.before.quote }}</blockquote>
          </div>
          <div>
            <small class="muted">复练回答 · {{ statusText[item.after.status] }}</small>
            <blockquote v-if="item.after.quote">{{ item.after.quote }}</blockquote>
          </div>
        </div>
      </li>
    </ul>
    <p v-else class="muted">本次考察点未完成核对。</p>
  </section>
</template>

<style scoped>
.answer-copy {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.retry-points {
  list-style: none;
  padding: 0;
}

.retry-points li {
  border-top: 1px solid var(--border);
  padding: 0.85rem 0;
  overflow-wrap: anywhere;
}

.retry-points blockquote {
  margin: 0.3rem 0 0;
}
</style>
