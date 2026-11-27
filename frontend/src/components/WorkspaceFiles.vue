<script setup lang="ts">
import { computed, ref } from "vue";
import { api, downloadResource } from "../lib/api";
import { notify } from "../composables/session";
import type { Row } from "../lib/types";
import Icon from "./Icon.vue";
const props = defineProps<{
  workspace: Row;
  executionId: string;
  runStatus: string;
}>();
const emit = defineEmits<{ refresh: [] }>();
const busy = ref(false),
  downloading = ref("");
const labels: Record<string, string> = {
  ready: "已保存",
  queued: "等待导出",
  processing: "正在导出",
  failed: "导出未完成",
  stale: "等待任务更新",
  not_created: "尚未导出",
};
const names: Record<string, string> = {
  "reports/report.md": "报告 · Markdown",
  "reports/report.json": "结构化结果 · JSON",
  "reports/report.docx": "报告 · Word (.docx)",
  "reports/report.pdf": "报告 · PDF (.pdf)",
  "reports/verification.json": "沙箱排版核验记录",
  "task/manifest.json": "任务清单",
  "task/memory.json": "任务记忆",
};
const files = computed(() => props.workspace.files || []);
const reports = computed(() =>
  files.value.filter((f: Row) => f.path.startsWith("reports/")),
);
const records = computed(() =>
  files.value.filter((f: Row) => f.path.startsWith("task/")),
);
const canExport = computed(
  () =>
    props.workspace.enabled &&
    ["completed", "paused"].includes(props.runStatus) &&
    ["not_created", "failed", "stale"].includes(props.workspace.status),
);
const canExportRich = computed(
  () =>
    props.workspace.enabled &&
    ["completed", "paused"].includes(props.runStatus) &&
    props.workspace.status === "ready" &&
    props.workspace.bundle !== "rich",
);
async function create(bundle: "core" | "rich" = "core") {
  busy.value = true;
  try {
    const path = "/executions/" + encodeURIComponent(props.executionId) + "/workspace";
    if (bundle === "rich") {
      await api(path, "POST", { bundle: "rich" });
    } else {
      await api(path, "POST");
    }
    emit("refresh");
  } catch (e) {
    notify(e);
  } finally {
    busy.value = false;
  }
}
async function save(file: Row) {
  downloading.value = file.id;
  try {
    await downloadResource(
      "/executions/" +
        encodeURIComponent(props.executionId) +
        "/workspace/files/" +
        file.id,
      file.path.split("/").pop(),
    );
  } catch (e) {
    notify(e);
  } finally {
    downloading.value = "";
  }
}
</script>
<template>
  <section class="execution-section workspace-files" aria-label="任务文件">
    <div class="row spread">
      <h3>任务文件</h3>
      <small class="muted" role="status">{{
        labels[workspace.status] || "等待准备"
      }}</small>
    </div>
    <p
      v-if="workspace.status === 'processing' || workspace.status === 'queued'"
      class="muted"
    >
      正在为这次任务准备独立的报告文件…
    </p>
    <p v-else-if="workspace.status === 'failed'" class="muted">
      导出暂未完成，已保存的报告不受影响。
    </p>
    <p
      v-if="
        files.length &&
        (workspace.ready_generation !== workspace.generation ||
          workspace.status === 'stale')
      "
      class="muted"
    >
      以下为上次导出的文件，新的任务结果尚未完成导出。
    </p>
    <ul v-if="reports.length" class="workspace-file-list">
      <li v-for="file in reports" :key="file.id">
        <Icon name="file" />
        <div>
          <strong>{{ names[file.path] || file.path }}</strong
          ><small class="muted">{{ (file.size / 1024).toFixed(1) }} KB</small>
        </div>
        <button
          class="text-button"
          :disabled="!!downloading"
          @click="save(file)"
          :aria-label="'下载' + (names[file.path] || file.path)"
        >
          <Icon name="download" />下载
        </button>
      </li>
    </ul>
    <details v-if="records.length" class="plain-details workspace-records">
      <summary>任务清单与记忆</summary>
      <ul class="workspace-file-list">
        <li v-for="file in records" :key="file.id">
          <span>{{ names[file.path] || file.path }}</span
          ><button
            class="text-button"
            :disabled="!!downloading"
            @click="save(file)"
          >
            <Icon name="download" />下载
          </button>
        </li>
      </ul>
    </details>
    <div v-if="canExport || canExportRich" class="workspace-actions">
      <button v-if="canExport" class="button" :disabled="busy" @click="create('core')">
        <Icon :name="workspace.status === 'failed' ? 'refresh' : 'file'" />{{
          busy
            ? "正在提交…"
            : workspace.status === "failed"
              ? "重试文件导出"
              : "准备任务文件"
        }}
      </button>
      <button v-if="canExportRich" class="text-button" :disabled="busy" @click="create('rich')">
        <Icon name="file" />{{ busy ? "正在提交…" : "生成 Word / PDF 版" }}
      </button>
    </div>
  </section>
</template>
