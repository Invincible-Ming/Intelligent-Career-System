<script setup lang="ts">
import { ref, computed, watch, onBeforeUnmount } from "vue";
import { useRoute, useRouter } from "vue-router";
import { api } from "../lib/api";
import {
  canSubscribeEvents,
  subscribeEvents,
  SseUnavailableError,
} from "../lib/events";
import { notify } from "../composables/session";
import { statusName, date } from "../lib/format";
import type { Row } from "../lib/types";
import ChoiceField from "../components/ChoiceField.vue";
import Icon from "../components/Icon.vue";
const route = useRoute(),
  router = useRouter();
const docs = ref<Row[]>([]),
  plans = ref<Row[]>([]),
  selected = ref<Row>();
const resumeId = ref(""),
  jdId = ref(""),
  outputs = ref(["interview", "learning"]);
const fileOptions = (kind: string) =>
  computed(() =>
    docs.value
      .filter((d) => d.document_type === kind)
      .map((d) => ({ value: d.id, label: d.filename })),
  );
const resumeChoices = fileOptions("resume");
const jdChoices = fileOptions("job_description");
const brief = ref({
  goal: "为目标岗位完成匹配分析、面试题库与学习计划",
  constraints: ["只使用本人提供的经历，不补写成果或指标"],
  success_criteria: ["结合岗位要求给出具体差距与准备建议"],
});
const questionCount = ref(8),
  weeks = ref(4),
  hours = ref(10),
  creating = ref(false),
  acting = ref(false);
const feedback = ref(""),
  repeat = ref(false),
  adopt = ref(false),
  acceptOutputs = ref(false);
const actionIds = new Map<string, { id: string; signature: string }>();
const currentStep = computed(() =>
  selected.value?.stages?.find((step: Row) => step.status !== "completed"),
);
let alive = true,
  version = 0,
  timer: ReturnType<typeof setTimeout> | undefined,
  request: AbortController | undefined,
  streamRequest: AbortController | undefined,
  streamId = "";
let actionRequest: AbortController | undefined,
  failures = 0;
function tracking() {
  return plans.value.some((row) =>
    ["queued", "running", "needs_input"].includes(row.status),
  );
}
function schedulePoll() {
  clearTimeout(timer);
  if (alive && !streamRequest && tracking() && failures < 3)
    timer = setTimeout(
      () => void load(),
      document.visibilityState === "hidden"
        ? 30000
        : failures
          ? 2500 * failures
          : 5000,
    );
}
function stopStream() {
  streamId = "";
  streamRequest?.abort();
  streamRequest = undefined;
}
function applyPlanEvent(event: Row) {
  if (!alive || !event?.id) return;
  failures = 0;
  plans.value = plans.value.some((r) => r.id === event.id)
    ? plans.value.map((r) => (r.id === event.id ? event : r))
    : [event, ...plans.value];
  if (selected.value?.id === event.id) selected.value = event;
}
function syncStream() {
  if (
    !alive ||
    !canSubscribeEvents() ||
    !selected.value?.id ||
    !["queued", "running"].includes(selected.value.status)
  ) {
    stopStream();
    return;
  }
  const id = String(selected.value.id);
  if (streamRequest && streamId === id) return;
  stopStream();
  clearTimeout(timer);
  const controller = new AbortController();
  streamRequest = controller;
  streamId = id;
  let streamError: unknown;
  void (async () => {
    try {
      await subscribeEvents(
        "/preparations/" + encodeURIComponent(id) + "/events",
        (event) => {
          if (!alive || controller.signal.aborted || event?.id !== id) return;
          applyPlanEvent(event);
          if (!["queued", "running"].includes(event.status)) {
            if (streamRequest === controller) {
              streamRequest = undefined;
              streamId = "";
            }
            controller.abort();
            schedulePoll();
          }
        },
        controller.signal,
      );
    } catch (e) {
      streamError = e;
    } finally {
      if (streamRequest === controller) {
        streamRequest = undefined;
        streamId = "";
      }
      if (
        alive &&
        !controller.signal.aborted &&
        selected.value?.id === id &&
        ["queued", "running"].includes(selected.value.status)
      ) {
        if (streamError && !(streamError instanceof SseUnavailableError))
          ++failures;
        schedulePoll();
      }
    }
  })();
}
async function load(initial = false) {
  const v = ++version;
  clearTimeout(timer);
  request?.abort();
  const controller = (request = new AbortController());
  try {
    const [rows, documents] = await Promise.all([
      api("/preparations", "GET", undefined, controller.signal),
      initial
        ? api("/documents", "GET", undefined, controller.signal)
        : Promise.resolve(undefined),
    ]);
    if (!alive || v !== version) return;
    failures = 0;
    plans.value = rows;
    if (documents)
      docs.value = documents.filter((d: Row) => d.status === "ready");
    const id = String(route.query.task || selected.value?.id || "");
    let chosen = rows.find((r: Row) => r.id === id);
    if (id && !chosen)
      chosen = await api(
        "/preparations/" + encodeURIComponent(id),
        "GET",
        undefined,
        controller.signal,
      );
    if (!alive || v !== version) return;
    selected.value = chosen || rows[0];
  } catch (e) {
    if (alive && v === version && !controller.signal.aborted) {
      ++failures;
      notify(e);
    }
  } finally {
    if (alive && v === version) {
      request = undefined;
      syncStream();
      schedulePoll();
    }
  }
}
async function create() {
  if (creating.value || !resumeId.value || !jdId.value) return;
  creating.value = true;
  const controller = (actionRequest = new AbortController());
  const body = {
    match: {
      resume_document_id: resumeId.value,
      jd_document_id: jdId.value,
      research_approved: false,
      task_brief: brief.value,
    },
    outputs: outputs.value,
    question_count: questionCount.value,
    difficulty: "intermediate",
    available_weeks: weeks.value,
    hours_per_week: hours.value,
  };
  try {
    const signature = JSON.stringify(body),
      key = "jmzs.preparation.request";
    let saved: any;
    try {
      saved = JSON.parse(sessionStorage.getItem(key) || "null");
    } catch {}
    const id = saved?.signature === signature ? saved.id : crypto.randomUUID();
    sessionStorage.setItem(key, JSON.stringify({ id, signature }));
    const result = await api(
      "/preparations",
      "POST",
      { request_id: id, ...body },
      controller.signal,
    );
    if (!alive) return;
    sessionStorage.removeItem(key);
    selected.value = result;
    plans.value = [result, ...plans.value.filter((r) => r.id !== result.id)];
    await router.replace({ query: { task: result.id } });
    void load();
  } catch (e) {
    if (alive && !controller.signal.aborted) notify(e);
  } finally {
    if (alive) creating.value = false;
  }
}
async function action(cancel = false) {
  const id = selected.value?.id;
  if (!id || acting.value) return;
  if (cancel && !confirm("停止后续准备阶段？已产生的模型用量仍会结算。"))
    return;
  acting.value = true;
  const controller = (actionRequest = new AbortController());
  const key = "jmzs.preparation.action:" + id;
  try {
    let body;
    if (!cancel) {
      const inputs = {
        feedback: feedback.value || null,
        expected_job_id: currentStep.value?.job_id || null,
        accept_repeat_cost: repeat.value,
        accept_configuration_change: adopt.value,
        confirm_completion: acceptOutputs.value,
      };
      const signature = JSON.stringify(inputs);
      let saved = actionIds.get(id);
      try {
        saved = JSON.parse(sessionStorage.getItem(key) || "null") || saved;
      } catch {}
      const requestId =
        saved?.signature === signature ? saved.id : crypto.randomUUID();
      actionIds.set(id, { id: requestId, signature });
      try {
        sessionStorage.setItem(
          key,
          JSON.stringify({ id: requestId, signature }),
        );
      } catch {}
      body = { request_id: requestId, ...inputs };
    }
    const result = await api(
      "/preparations/" + id + (cancel ? "" : "/continue"),
      cancel ? "DELETE" : "POST",
      body,
      controller.signal,
    );
    if (!alive) return;
    actionIds.delete(id);
    try {
      sessionStorage.removeItem(key);
    } catch {}
    plans.value = plans.value.map((r) => (r.id === id ? result : r));
    if (selected.value?.id === id) selected.value = result;
    void load();
  } catch (e) {
    if (alive && !controller.signal.aborted) notify(e);
  } finally {
    if (alive) acting.value = false;
  }
}
watch(
  () =>
    [
      selected.value?.id,
      currentStep.value?.kind,
      currentStep.value?.status,
      currentStep.value?.failure_code,
      selected.value?.awaiting_acceptance,
    ].join(":"),
  () => {
    feedback.value = "";
    repeat.value = adopt.value = acceptOutputs.value = false;
  },
);
watch(
  () => [selected.value?.id, selected.value?.status],
  () => syncStream(),
);
watch(
  () => route.query.task,
  () => void load(),
);
function visible() {
  if (tracking() && !streamRequest) {
    if (document.visibilityState === "visible") void load();
    else {
      clearTimeout(timer);
      timer = setTimeout(() => void load(), 30000);
    }
  }
}
document.addEventListener("visibilitychange", visible);
onBeforeUnmount(() => {
  alive = false;
  ++version;
  clearTimeout(timer);
  stopStream();
  request?.abort();
  actionRequest?.abort();
  document.removeEventListener("visibilitychange", visible);
});
const prepHistoryOpen = ref(false);
function togglePrepHistory() {
  prepHistoryOpen.value = !prepHistoryOpen.value;
  // Opening the fold re-queries, so no dedicated refresh control is needed.
  void load();
}
void load(true);
</script>
<template>
  <section>
    <section class="setup-card">
      <h2>发起准备任务</h2>
      <form @submit.prevent="create">
        <div class="two-col">
          <ChoiceField
            v-model="resumeId"
            label="本人简历"
            variant="select"
            :options="resumeChoices"
            placeholder="选择已解析简历"
            required
          />
          <ChoiceField
            v-model="jdId"
            label="目标岗位材料"
            variant="select"
            :options="jdChoices"
            placeholder="选择岗位要求"
            required
          />
        </div>
        <div class="row wrap">
          <span>交付内容：岗位匹配报告</span
          ><label class="row"
            ><input
              type="checkbox"
              v-model="outputs"
              value="interview"
            />面试题库</label
          ><label class="row"
            ><input
              type="checkbox"
              v-model="outputs"
              value="learning"
            />学习计划</label
          >
        </div>
        <div class="two-col">
          <label v-if="outputs.includes('interview')"
            >面试题数<input
              type="number"
              v-model.number="questionCount"
              min="3"
              max="15" /></label
          ><label v-if="outputs.includes('learning')"
            >学习周期（周）<input
              type="number"
              v-model.number="weeks"
              min="1"
              max="24" /></label
          ><label v-if="outputs.includes('learning')"
            >每周可用小时<input
              type="number"
              v-model.number="hours"
              min="1"
              max="40"
          /></label>
        </div>
        <p class="muted">
          各阶段沿用现有模型计费与并发限制。完成阶段会保留；需要审核、补充积分或确认版本时暂停，不会自动重跑结果不确定的调用。
        </p>
        <button class="primary" :disabled="creating || !resumeId || !jdId">
          <span v-if="creating" class="spinner" />{{
            creating ? "正在安排…" : "开始分阶段准备"
          }}
        </button>
      </form>
    </section>
    <section class="fold-section">
      <div class="fold-head">
        <button
          type="button"
          class="fold-toggle"
          :aria-expanded="prepHistoryOpen"
          @click="togglePrepHistory"
        >
          <span class="fold-icon"><Icon name="career" :size="18" /></span>
          <span class="grow">
            <strong>准备进度</strong>
            <small>查看各阶段状态与交付记录</small>
          </span>
          <span v-if="plans.length" class="fold-count"
            >{{ plans.length }} 个任务</span
          >
          <Icon
            name="right"
            :size="16"
            class="fold-chevron"
            :class="{ open: prepHistoryOpen }"
          />
        </button>
      </div>
      <div v-if="prepHistoryOpen" class="fold-body">
        <div v-if="!plans.length" class="empty compact">
          创建任务后在这里查看阶段与交付记录。
        </div>
    <div class="row wrap">
      <button
        v-for="p in plans"
        :key="p.id"
        class="button"
        :class="{ active: selected?.id === p.id }"
        @click="router.replace({ query: { task: p.id } })"
      >
        {{ p.task_brief.goal }} · {{ date(p.created_at) }}
      </button>
    </div>
    <section v-if="selected" class="setup-card" aria-label="准备任务进度">
      <div class="row spread">
        <h3>{{ selected.task_brief.goal }}</h3>
        <span class="badge" :class="selected.status">{{
          statusName(selected.status)
        }}</span>
      </div>
      <p>{{ selected.message }}</p>
      <dl class="task-criteria">
        <template v-if="selected.task_brief.constraints?.length">
          <dt>本次约束</dt>
          <dd v-for="line in selected.task_brief.constraints" :key="line">
            {{ line }}
          </dd>
        </template>
        <template v-if="selected.task_brief.success_criteria?.length">
          <dt>完成标准</dt>
          <dd v-for="line in selected.task_brief.success_criteria" :key="line">
            {{ line }}
          </dd>
        </template>
      </dl>
      <progress
        :value="selected.progress.done"
        :max="selected.progress.total"
      />
      <ol>
        <li
          v-for="step in selected.stages"
          :key="step.kind"
          class="row spread wrap"
        >
          <span>{{ step.label }} · {{ statusName(step.status) }}</span
          ><RouterLink
            v-if="step.execution_id"
            class="text-button"
            :to="'/executions/' + step.execution_id"
            >查看阶段结果<Icon name="right"
          /></RouterLink>
        </li>
      </ol>
      <div v-if="selected.status === 'needs_input'">
        <template v-if="selected.awaiting_acceptance"
          ><p>
            各阶段已经交付。请结合上方完成标准检查报告，再确认本次准备完成。
          </p>
          <label class="row"
            ><input
              type="checkbox"
              v-model="acceptOutputs"
            />我已按本次目标核对交付内容</label
          ></template
        >
        <template v-else
          ><label v-if="currentStep?.status === 'paused'"
            >对当前报告的确认或修改意见<textarea
              v-model="feedback"
              maxlength="2000"
              rows="2"
            /></label
          ><label
            v-if="currentStep?.failure_code === 'configuration_changed'"
            class="row"
            ><input
              type="checkbox"
              v-model="adopt"
            />采用新的运行版本，保留已完成阶段结果</label
          ><label
            v-if="
              ['uncertain', 'invalid_output', 'configuration_changed'].includes(
                currentStep?.failure_code,
              )
            "
            class="row"
            ><input
              type="checkbox"
              v-model="repeat"
            />若存在未确认调用，同意可能再次产生费用</label
          ></template
        >
        <button
          class="primary"
          :disabled="
            acting ||
            (selected.awaiting_acceptance && !acceptOutputs) ||
            (['uncertain', 'invalid_output'].includes(
              currentStep?.failure_code,
            ) &&
              !repeat) ||
            (currentStep?.failure_code === 'configuration_changed' &&
              (!adopt || !repeat))
          "
          @click="action()"
        >
          {{
            selected.awaiting_acceptance
              ? "确认本次准备完成"
              : "确认当前阶段并继续"
          }}
        </button>
      </div>
      <div class="row wrap">
        <RouterLink
          class="button"
          :to="'/executions/preparation:' + selected.id"
          >查看全部调用与版本</RouterLink
        ><button
          v-if="['queued', 'running', 'needs_input'].includes(selected.status)"
          class="text-button danger"
          :disabled="acting"
          @click="action(true)"
        >
          停止后续阶段
        </button>
      </div>
    </section>
      </div>
    </section>
  </section>
</template>
