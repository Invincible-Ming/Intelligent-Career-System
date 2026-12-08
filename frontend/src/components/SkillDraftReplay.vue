<script setup lang="ts">
import { onBeforeUnmount, ref } from "vue";
import { api } from "../lib/api";
import Markdown from "./Markdown.vue";

const props = defineProps<{ executionId: string }>();
type Replay = {
  draft: string;
  aligned_draft?: string | null;
  status: "passed" | "needs_revision" | "not_checked";
  issues: string[];
  missing_sections?: string[];
};
const labels: Record<Replay["status"], string> = {
  passed: "章节结构符合要求",
  needs_revision: "章节结构仍需完善",
  not_checked: "本次未能复验章节结构",
};
const result = ref<Replay>();
const loading = ref(false);
const error = ref("");
let controller: AbortController | undefined;
onBeforeUnmount(() => controller?.abort());

async function replay() {
  const request = (controller = new AbortController());
  loading.value = true;
  error.value = "";
  try {
    const replayed = await api<Replay>(
      "/executions/" + encodeURIComponent(props.executionId) + "/skill-draft",
      "GET",
      undefined,
      request.signal,
    );
    if (!request.signal.aborted) result.value = replayed;
  } catch (err) {
    if (!request.signal.aborted) error.value = err instanceof Error ? err.message : "未能重跑结构验收";
  } finally {
    if (!request.signal.aborted) loading.value = false;
  }
}
</script>

<template>
  <div class="execution-section">
    <button type="button" class="button" :disabled="loading" @click="replay">
      {{ loading ? "正在复验…" : "重跑结构验收" }}
    </button>
    <p v-if="error" class="muted" role="alert">{{ error }}</p>
    <template v-if="result">
      <p role="status">{{ labels[result.status] }} · 仅检查章节结构</p>
      <ul v-if="result.issues.length">
        <li v-for="issue in result.issues" :key="issue">{{ issue }}</li>
        <li v-if="result.missing_sections?.length">未通过的章节：{{ result.missing_sections.join("、") }}</li>
      </ul>
      <details class="plain-details">
        <summary>查看原始初稿</summary>
        <Markdown :text="result.draft" />
      </details>
      <details v-if="result.aligned_draft" class="plain-details">
        <summary>查看标题对齐后的初稿</summary>
        <Markdown :text="result.aligned_draft" />
      </details>
    </template>
  </div>
</template>
