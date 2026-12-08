<script setup lang="ts">
import { ref, computed, watch, onUnmounted } from "vue";
import { useRoute, useRouter } from "vue-router";
import { api } from "../lib/api";
import { notify, session } from "../composables/session";
import { useJob } from "../composables/job";
import { reportOf, titleOf, date, statusName } from "../lib/format";
import type { Row } from "../lib/types";
import Icon from "../components/Icon.vue";
import Modal from "../components/Modal.vue";
import ChoiceField from "../components/ChoiceField.vue";
import Report from "../components/Report.vue";
import { preWarmAudio, discardWarmedAudio } from "../lib/audio";
const route = useRoute(),
  router = useRouter(),
  section = computed(() => String(route.params.section || "match")),
  runs = ref<Row[]>([]),
  docs = ref<Row[]>([]),
  practice = ref<Row[]>([]),
  selected = ref<Row>(),
  resumeId = ref(""),
  jdId = ref(""),
  jdText = ref(""),
  inputMode = ref("file"),
  approved = ref(false),
  source = ref(""),
  difficulty = ref("intermediate"),
  count = ref(8),
  weeks = ref(4),
  hours = ref(10),
  feedback = ref(""),
  bankCreatorOpen = ref(false),
  runsLoaded = ref(false),
  planId = ref(""),
  practiceCount = ref(5),
  creating = ref(false),
  // 继续面试时的模式选择弹层
  resumeTarget = ref<Row>(), // 待继续的面试 session
  resumeCreating = ref(false),
  matchHistoryOpen = ref(false),
  planHistoryOpen = ref(false),
  practiceHistoryOpen = ref(false),
  deletePrompt = ref<{ kind: "run" | "practice"; item: Row }>(),
  deletingRecord = ref(false);
let alive = true,
  selectionVersion = 0,
  loadVersion = 0;
let opening: AbortController | undefined, loading: AbortController | undefined;
const account = () => session.user?.id;
function closeReport() {
  ++selectionVersion;
  opening?.abort();
  opening = undefined;
  selected.value = undefined;
}
async function openReport(row: Row) {
  closeReport();
  const version = selectionVersion,
    owner = account();
  const controller = new AbortController();
  opening = controller;
  try {
    const record = await api(
      "/runs/" + encodeURIComponent(row.run_id),
      "GET",
      undefined,
      controller.signal,
    );
    if (alive && version === selectionVersion && owner === account()) {
      selected.value = {
        ...record,
        display_title: record.display_title || row.display_title,
      };
    }
  } catch (e) {
    if (
      alive &&
      version === selectionVersion &&
      owner === account() &&
      !controller.signal.aborted
    )
      notify(e);
  } finally {
    if (opening === controller) opening = undefined;
  }
}
const { job, pending, start, cancel, resume } = useJob(async (r) => {
  const version = selectionVersion,
    owner = account();
  await load();
  // A finished run lands in the collapsed history; open it so it stays visible.
  matchHistoryOpen.value = true;
  planHistoryOpen.value = true;
  if (!alive || version !== selectionVersion || owner !== account()) return;
  if (r.run_id) {
    if (plans.value.some((p) => p.run_id === r.run_id)) {
      planId.value = r.run_id;
      bankCreatorOpen.value = false;
    }
    await openReport({ run_id: r.run_id });
  }
  if (alive && owner === account() && r.error) notify(r.error);
});
const task = computed(() =>
    section.value === "learning"
      ? "learning_plan"
      : section.value === "interview"
        ? "interview"
        : "match",
  ),
  matches = computed(() =>
    runs.value.filter(
      (r) => r.task_type === "match" && r.status === "completed",
    ),
  ),
  plans = computed(() =>
    runs.value.filter(
      (r) => r.task_type === "interview" && r.status === "completed",
    ),
  ),
  history = computed(() =>
    runs.value.filter((r) => r.task_type === task.value),
  );
const runChoice = (r: Row) => ({
  value: r.run_id,
  label: `${titleOf(r)} · ${date(r.created_at)}`,
});
const planChoices = computed(() => plans.value.map(runChoice));
const matchChoices = computed(() => matches.value.map(runChoice));
const documentChoices = (kind: string) =>
  computed(() =>
    docs.value
      .filter((d) => d.document_type === kind && d.status === "ready")
      .map((d) => ({ value: d.id, label: d.filename })),
  );
const resumeChoices = documentChoices("resume");
const jdChoices = documentChoices("job_description");
function toggleHistory(kind: "match" | "plan" | "practice") {
  if (kind === "match") matchHistoryOpen.value = !matchHistoryOpen.value;
  else if (kind === "plan") planHistoryOpen.value = !planHistoryOpen.value;
  else practiceHistoryOpen.value = !practiceHistoryOpen.value;
  // Opening a fold always re-queries, so a dedicated refresh button is redundant.
  void load();
}
async function load() {
  const version = ++loadVersion,
    owner = account();
  loading?.abort();
  const controller = new AbortController();
  loading = controller;
  try {
    const [r, d, p] = await Promise.all([
      api(
        // An explicit empty task_type requests all types. Omitting it defaults to match.
        "/runs?limit=100&task_type=&summary=true",
        "GET",
        undefined,
        controller.signal,
      ),
      api("/documents", "GET", undefined, controller.signal),
      api("/interview-sessions", "GET", undefined, controller.signal),
    ]);
    if (!alive || version !== loadVersion || owner !== account()) return;
    runs.value = r;
    docs.value = d;
    practice.value = p;
    runsLoaded.value = true;
    if (!source.value) source.value = matches.value[0]?.run_id || "";
    if (!planId.value || !plans.value.some((p: Row) => p.run_id === planId.value)) {
      planId.value = plans.value[0]?.run_id || "";
    }
  } catch (e) {
    if (
      alive &&
      version === loadVersion &&
      owner === account() &&
      !controller.signal.aborted
    )
      notify(e);
  } finally {
    if (loading === controller) loading = undefined;
  }
}
async function generate() {
  if (section.value === "match") {
    if (
      !resumeId.value ||
      (inputMode.value === "file" && !jdId.value) ||
      (inputMode.value === "text" && !jdText.value.trim())
    ) {
      notify("请选择简历并提供岗位要求");
      return;
    }
    closeReport();
    await start("match", {
      resume_document_id: resumeId.value,
      ...(inputMode.value === "file"
        ? { jd_document_id: jdId.value }
        : { jd_text: jdText.value }),
      research_approved: approved.value,
    });
  } else if (source.value) {
    closeReport();
    if (section.value === "interview") bankCreatorOpen.value = false;
    await start(section.value === "learning" ? "learning" : "interview", {
      match_run_id: source.value,
      ...(section.value === "learning"
        ? { available_weeks: weeks.value, hours_per_week: hours.value }
        : { difficulty: difficulty.value, question_count: count.value }),
    });
  }
}
const showBankCreator = computed(
  () =>
    section.value === "interview" &&
    (bankCreatorOpen.value || (runsLoaded.value && !plans.value.length)),
);
function selectPlanForPractice(id: string) {
  planId.value = id;
  closeReport();
  window.scrollTo?.({ top: 0, behavior: "smooth" });
}
async function resumeMatch() {
  if (!selected.value) return;
  const id = selected.value.run_id;
  closeReport();
  await start("resume", {
    thread_id: id,
    run_id: id,
    human_feedback: feedback.value || null,
  });
}
function removeRun(r: Row) {
  deletePrompt.value = { kind: "run", item: r };
}
let entryVersion = 0,
  entryWarm: symbol | undefined,
  entryRequest: AbortController | undefined;
function cancelEntry() {
  ++entryVersion;
  entryRequest?.abort();
  if (entryWarm) discardWarmedAudio(entryWarm);
  entryWarm = undefined;
  creating.value = resumeCreating.value = false;
}
async function begin(mode: string) {
  if (!planId.value || creating.value || resumeCreating.value) return;
  const version = ++entryVersion,
    owner = account(),
    warmKey = Symbol("interview-entry");
  const request = (entryRequest = new AbortController());
  entryWarm = warmKey;
  creating.value = true;
  try {
    const key = `jmzs.practice.${planId.value}.${mode}`,
      id = sessionStorage.getItem(key) || crypto.randomUUID();
    sessionStorage.setItem(key, id);
    const [r] = await Promise.all([
      api(
        "/interview-sessions",
        "POST",
        {
          request_id: id,
          plan_run_id: planId.value,
          question_count: practiceCount.value,
        },
        request.signal,
      ),
      mode === "voice" ? preWarmAudio(warmKey) : Promise.resolve(),
    ]);
    if (!alive || version !== entryVersion || owner !== account()) return;
    sessionStorage.removeItem(key);
    // Ownership now transfers to the room. Its setup consumes this exact Speaker.
    entryWarm = undefined;
    const failure = await router.push("/interview/" + r.id + "?mode=" + mode);
    if (failure) discardWarmedAudio(warmKey);
  } catch (e) {
    discardWarmedAudio(warmKey);
    if (alive && version === entryVersion && !request.signal.aborted) notify(e);
  } finally {
    if (entryWarm === warmKey) {
      discardWarmedAudio(warmKey);
      entryWarm = undefined;
    }
    if (alive && version === entryVersion) creating.value = false;
  }
}
function removePractice(p: Row) {
  deletePrompt.value = { kind: "practice", item: p };
}
async function confirmDeleteRecord() {
  const prompt = deletePrompt.value;
  if (!prompt || deletingRecord.value) return;
  deletingRecord.value = true;
  try {
    if (prompt.kind === "run") {
      closeReport();
      await api("/runs/" + prompt.item.run_id, "DELETE");
      deletePrompt.value = undefined;
      await load();
    } else {
      await api("/interview-sessions/" + prompt.item.id, "DELETE");
      practice.value = practice.value.filter((x) => x.id !== prompt.item.id);
      deletePrompt.value = undefined;
    }
  } catch (e) {
    notify(e);
  } finally {
    deletingRecord.value = false;
  }
}
// 继续已有面试：弹出模式选择框
function continuePractice(p: Row) {
  resumeTarget.value = p;
}
// 确认模式后跳转
async function doResume(mode: string) {
  if (!resumeTarget.value || resumeCreating.value || creating.value) return;
  const version = ++entryVersion,
    owner = account(),
    targetId = resumeTarget.value.id;
  const warmKey = (entryWarm = Symbol("interview-resume"));
  resumeCreating.value = true;
  try {
    if (mode === "voice") await preWarmAudio(warmKey);
    if (!alive || version !== entryVersion || owner !== account()) return;
    entryWarm = undefined;
    const failure = await router.push(
      "/interview/" + targetId + "?mode=" + mode,
    );
    if (failure) discardWarmedAudio(warmKey);
    if (alive && version === entryVersion) resumeTarget.value = undefined;
  } catch (e) {
    discardWarmedAudio(warmKey);
    if (alive && version === entryVersion) notify(e);
  } finally {
    if (entryWarm === warmKey) {
      discardWarmedAudio(warmKey);
      entryWarm = undefined;
    }
    if (alive && version === entryVersion) resumeCreating.value = false;
  }
}
watch(
  section,
  (next) => {
    closeReport();
    cancelEntry();
    if (next !== "interview") bankCreatorOpen.value = false;
  },
  { flush: "sync" },
);
watch(
  account,
  () => {
    closeReport();
    cancelEntry();
    bankCreatorOpen.value = false;
    runsLoaded.value = false;
    ++loadVersion;
    loading?.abort();
    runs.value = [];
    docs.value = [];
    practice.value = [];
    source.value = planId.value = resumeId.value = jdId.value = "";
    void load();
  },
  { flush: "sync" },
);
watch(
  () => route.query.run,
  (id) => {
    closeReport();
    if (id && typeof id === "string") void openReport({ run_id: id });
  },
  { immediate: true },
);
onUnmounted(() => {
  alive = false;
  cancelEntry();
  closeReport();
  ++loadVersion;
  loading?.abort();
});
void load();
resume();
</script>
<template>
  <section class="career-page">
    <div v-if="pending || job?.status === 'failed'" class="job-status">
      <div class="row spread">
        <span class="row"
          ><span v-if="pending" class="spinner" />{{
            job?.message || "正在提交任务…"
          }}</span
        ><RouterLink
          v-if="job?.job_id"
          class="text-button"
          :to="'/executions/job:' + job.job_id"
          >执行详情<Icon name="right" /></RouterLink
        ><button v-if="pending" class="text-button" @click="cancel">
          停止任务
        </button>
      </div>
      <p v-if="job?.error" class="error">{{ job.error }}</p>
      <progress v-if="pending" />
    </div>
    <template v-if="section === 'interview'">
      <section class="interview-intro">
        <div class="row spread wrap interview-intro-head">
          <div>
            <span class="eyebrow">先备题库，再实战对练</span>
            <h2>准备好，开始一场面试。</h2>
            <p class="muted m-0">
              在同一工作台准备针对性题库，随后直接开启文字或语音模拟面试。
            </p>
          </div>
          <div class="row wrap interview-intro-actions">
            <button
              v-if="planId"
              type="button"
              class="button"
              @click="openReport({ run_id: planId })"
            >
              <Icon name="file" :size="16" />查看题库详情
            </button>
            <button
              type="button"
              :class="plans.length ? 'button' : 'primary'"
              @click="bankCreatorOpen = !bankCreatorOpen"
            >
              <Icon :name="showBankCreator && plans.length ? 'close' : 'plus'" :size="16" />
              {{ showBankCreator && plans.length ? "收起题库生成" : "生成新题库" }}
            </button>
          </div>
        </div>

        <div class="interview-step">
          <span class="interview-step-badge">第 1 步 · 选择或生成面试题库</span>
          <div class="two-col mt-sm">
            <ChoiceField
              v-model="planId"
              label="面试题库"
              variant="select"
              :options="planChoices"
              placeholder="还没有题库，请在下方生成一份"
            />
            <label
              >本次抽题数量<input
                v-model.number="practiceCount"
                type="number"
                min="1"
                max="15"
            /></label>
          </div>
        </div>

        <form v-if="showBankCreator" class="bank-creator-panel" @submit.prevent="generate">
          <div class="row spread wrap mb-sm">
            <div>
              <h3 class="m-0">生成针对性面试题库</h3>
              <small class="muted">基于已完成的岗位匹配记录，自动生成含参考要点的高频考题。</small>
            </div>
            <button
              v-if="plans.length"
              type="button"
              class="text-button"
              @click="bankCreatorOpen = false"
            >
              收起
            </button>
          </div>
          <ChoiceField
            v-model="source"
            label="选择已完成的岗位匹配"
            variant="select"
            :options="matchChoices"
            placeholder="请先完成一次岗位匹配分析"
            required
          />
          <div class="two-col">
            <ChoiceField
              v-model="difficulty"
              label="面试难度"
              variant="select"
              :options="[
                { value: 'junior', label: '初级（校招 / 1-2 年）' },
                { value: 'intermediate', label: '中级（骨干 / 3-5 年）' },
                { value: 'senior', label: '高级（资深 / 架构视野）' },
              ]"
            /><label
              >题目数量<input
                v-model.number="count"
                type="number"
                min="3"
                max="15" /></label>
          </div>
          <div class="row spread wrap">
            <RouterLink v-if="!matchChoices.length" class="text-button" to="/career/match">
              还没有岗位匹配？去新建匹配 →
            </RouterLink>
            <button class="primary flush-auto" :disabled="pending || !source">
              <span v-if="pending" class="spinner" />{{
                pending ? "正在生成…" : "生成面试题库"
              }}
            </button>
          </div>
        </form>

        <div class="interview-step">
          <span class="interview-step-badge">第 2 步 · 开始模拟面试</span>
          <div class="mode-grid mt-sm">
            <button
              class="mode-card"
              :disabled="!planId || creating"
              @click="begin('text')"
            >
              <Icon name="edit" :size="26" />
              <h3>文字面试</h3>
              <p>逐题作答、打磨结构化表达，适合理清 STAR 叙事框架。</p>
              <span>{{
                creating ? "正在准备…" : "进入文字面试 →"
              }}</span></button
            ><button
              class="mode-card"
              :disabled="!planId || creating"
              @click="begin('voice')"
            >
              <Icon name="mic" :size="26" />
              <h3>语音面试</h3>
              <p>AI 面试官语音提问、实时字幕转写与多维评分反馈。</p>
              <span>{{ creating ? "正在初始化音频…" : "进入语音面试 →" }}</span>
            </button>
          </div>
        </div>
      </section>

      <section class="fold-section">
        <div class="fold-head">
          <button
            type="button"
            class="fold-toggle"
            :aria-expanded="practiceHistoryOpen"
            @click="toggleHistory('practice')"
          >
            <span class="fold-icon"><Icon name="mic" :size="18" /></span>
            <span class="grow">
              <strong>我的面试练习</strong>
              <small>查看历史练习记录与答题进度</small>
            </span>
            <span v-if="practice.length" class="fold-count"
              >{{ practice.length }} 场</span
            >
            <Icon
              name="right"
              :size="16"
              class="fold-chevron"
              :class="{ open: practiceHistoryOpen }"
            />
          </button>
        </div>
        <div v-if="practiceHistoryOpen" class="fold-body">
          <div v-if="!practice.length" class="empty compact">
            还没有模拟面试记录，选择或生成题库即可开始第一场练习。
          </div>
          <article v-for="p in practice" :key="p.id" class="history-card">
            <div>
              <h3>{{ p.title }}</h3>
              <p class="muted m-0">
                <span class="badge" :class="p.status">{{
                  statusName(p.status)
                }}</span>
                · 已答 {{ p.answered_count }} / {{ p.question_count }} 题 ·
                {{ date(p.created_at) }}
              </p>
            </div>
            <div class="row">
              <RouterLink
                v-if="p.answered_count > 0"
                class="button"
                :to="{
                  path: '/chat',
                  query: { skill: 'interview-retrospective', context: p.id },
                }"
              >
                复盘面试
              </RouterLink>
              <button
                v-if="p.status === 'active'"
                class="button"
                @click="continuePractice(p)"
              >
                继续面试
              </button>
              <RouterLink v-else class="button" :to="'/interview/' + p.id">
                查看总结
              </RouterLink>
              <button
                class="icon-button danger"
                aria-label="删除面试"
                title="删除记录"
                @click="removePractice(p)"
              >
                <Icon name="delete" />
              </button>
            </div>
          </article>
        </div>
      </section>
    </template>
    <template v-else>
      <section class="setup-card">
        <h2>
          {{
            section === "match"
              ? "新建岗位匹配分析"
              : "定制阶段性学习计划"
          }}
        </h2>
        <form @submit.prevent="generate">
          <template v-if="section === 'match'"
            ><div class="two-col">
              <ChoiceField
                v-model="resumeId"
                label="选择简历"
                variant="select"
                :options="resumeChoices"
                placeholder="选择已上传的简历"
                required
              />
              <ChoiceField
                v-model="inputMode"
                label="岗位来源"
                :options="[
                  { value: 'file', label: '已上传的岗位文件' },
                  { value: 'text', label: '直接粘贴岗位要求' },
                ]"
              />
            </div>
            <ChoiceField
              v-if="inputMode === 'file'"
              v-model="jdId"
              label="岗位文件"
              variant="select"
              :options="jdChoices"
              placeholder="选择岗位文件"
              required
            />
            <label v-else
              >岗位要求<textarea
                v-model="jdText"
                rows="7"
                maxlength="30000"
                placeholder="粘贴目标岗位的职责描述与任职要求…"
                required
              />
            </label>
            <div class="row spread wrap">
              <label class="row"
                ><input
                  type="checkbox"
                  v-model="approved"
                />允许联网查询公开岗位资料与行业背景</label
              ><RouterLink class="text-button flush-right" to="/knowledge"
                >去资料库上传简历或岗位文件 →</RouterLink
              >
            </div></template
          ><template v-else>
            <ChoiceField
              v-model="source"
              label="选择已完成的岗位匹配"
              variant="select"
              :options="matchChoices"
              placeholder="选择目标岗位匹配记录"
              required
            />
            <div class="two-col">
              <label
                >可用备战周数<input
                  v-model.number="weeks"
                  type="number"
                  min="1"
                  max="24" /></label
              ><label
                >每周投入小时<input
                  v-model.number="hours"
                  type="number"
                  min="1"
                  max="80" /></label>
            </div>
          </template>
          <div class="row end">
            <button class="primary" :disabled="pending">
              {{
                pending
                  ? "正在处理…"
                  : section === "match"
                    ? "开始岗位匹配"
                    : "生成学习计划"
              }}
            </button>
          </div>
        </form>
      </section>
    </template>
      <section v-if="section === 'match'" class="fold-section">
        <div class="fold-head">
          <button
            type="button"
            class="fold-toggle"
            :aria-expanded="matchHistoryOpen"
            @click="toggleHistory('match')"
          >
            <span class="fold-icon"><Icon name="chart" :size="18" /></span>
            <span class="grow">
              <strong>匹配历史</strong>
              <small>查看往期岗位匹配的报告与进度</small>
            </span>
            <span v-if="history.length" class="fold-count"
              >{{ history.length }} 条</span
            >
            <Icon
              name="right"
              :size="16"
              class="fold-chevron"
              :class="{ open: matchHistoryOpen }"
            />
          </button>
        </div>
        <div v-if="matchHistoryOpen" class="fold-body">
          <div v-if="!history.length" class="empty compact">
            从一次岗位匹配开始，全面了解你的优势与补强方向。
          </div>
          <article v-for="r in history" :key="r.run_id" class="history-card">
            <button class="history-title" @click="openReport(r)">
              <strong>{{ titleOf(r) }}</strong><small
                >{{ date(r.created_at) }} ·
                <span class="badge" :class="r.status">{{
                  statusName(r.status)
                }}</span></small
              >
            </button>
            <div class="row">
              <span v-if="r.summary_score != null" class="mini-score"
                >{{ r.summary_score }}<small>分</small></span
              ><button class="button" @click="openReport(r)">查看报告</button
              ><button
                class="icon-button danger"
                aria-label="删除匹配"
                title="删除记录"
                @click="removeRun(r)"
              >
                <Icon name="delete" />
              </button>
            </div>
          </article>
        </div>
      </section>
      <section v-if="section !== 'match'" class="fold-section">
        <div class="fold-head">
          <button
            type="button"
            class="fold-toggle"
            :aria-expanded="planHistoryOpen"
            @click="toggleHistory('plan')"
          >
            <span class="fold-icon"
              ><Icon
                :name="section === 'learning' ? 'book' : 'file'"
                :size="18"
            /></span>
            <span class="grow">
              <strong>{{
                section === "learning" ? "学习计划历史" : "面试题库历史"
              }}</strong>
              <small>{{
                section === "learning"
                  ? "查看已生成的阶段计划与进度"
                  : "查看已生成的题库与练习情况"
              }}</small>
            </span>
            <span v-if="history.length" class="fold-count"
              >{{ history.length }} 条</span
            >
            <Icon
              name="right"
              :size="16"
              class="fold-chevron"
              :class="{ open: planHistoryOpen }"
            />
          </button>
        </div>
        <div v-if="planHistoryOpen" class="fold-body">
          <div v-if="!history.length" class="empty compact">
            还没有生成记录，在上方选择岗位后即可一键生成。
          </div>
          <article v-for="r in history" :key="r.run_id" class="history-card">
            <div>
              <h3>{{ titleOf(r) }}</h3>
              <small class="muted"
                >{{ date(r.created_at) }} ·
                <span class="badge" :class="r.status">{{
                  statusName(r.status)
                }}</span></small
              >
            </div>
            <div class="row">
              <button
                v-if="section === 'interview' && r.status === 'completed'"
                class="button"
                :disabled="planId === r.run_id"
                @click="selectPlanForPractice(r.run_id)"
              >
                {{ planId === r.run_id ? "当前已选" : "用于模拟面试" }}
              </button>
              <button class="button" @click="openReport(r)">查看详情</button>
              <button
                class="icon-button danger"
                aria-label="删除方案"
                title="删除方案"
                @click="removeRun(r)"
              >
                <Icon name="delete" />
              </button>
          </div></article>
        </div>
      </section>
      <Modal :open="!!selected" :title="selected ? titleOf(selected) : ''" :payload="selected" wide @close="closeReport"
      v-slot="{ payload: selected }"
      ><template v-if="selected"><p v-if="selected.error_message" class="error">
        {{ selected.error_message }}
      </p>
      <Report :report="reportOf(selected)" />
      <section v-if="selected.status === 'paused'" class="setup-card">
        <h3>请确认后继续</h3>
        <p class="muted">确认后继续后续深度分析；可在下方补充修正意见。</p>
        <textarea
          v-model="feedback"
          rows="3"
          maxlength="2000"
          placeholder="补充修正意见（可选）"
        /><button
          class="primary mt-sm"
          :disabled="pending"
          @click="resumeMatch"
        >
          确认并继续
        </button>
      </section>
      <div
        v-if="selected.task_type === 'match' && selected.status === 'completed'"
        class="row wrap match-report-actions"
      >
        <RouterLink
          class="primary"
          to="/career/interview"
          @click="
            source = selected.run_id;
            bankCreatorOpen = true;
            closeReport();
          "
          >生成面试题库</RouterLink
        ><RouterLink
          class="button"
          to="/career/learning"
          @click="
            source = selected.run_id;
            closeReport();
          "
          >制定学习计划</RouterLink
        ><RouterLink
          class="button"
          :to="{
            path: '/chat',
            query: { skill: 'tailor-resume', context: selected.run_id },
          }"
          @click="closeReport()"
          >去对话优化简历</RouterLink
        ><RouterLink
          class="button"
          :to="{
            path: '/chat',
            query: { skill: 'resume-evidence-check', context: selected.run_id },
          }"
          @click="closeReport()"
          >检查经历证据</RouterLink
        ><RouterLink
          class="button"
          :to="{
            path: '/chat',
            query: { skill: 'learning-sprint-coach', context: selected.run_id },
          }"
          @click="closeReport()"
          >去对话拆解学习冲刺</RouterLink
        ><RouterLink
          class="button"
          :to="{
            path: '/chat',
            query: { skill: 'career-strategy-diagnosis', context: selected.run_id },
          }"
          @click="closeReport()"
          >诊断求职策略</RouterLink
        >
      </div>
      <div
        v-if="selected.task_type === 'learning_plan' && selected.status === 'completed'"
        class="row wrap match-report-actions"
      >
        <RouterLink
          class="primary"
          :to="{
            path: '/chat',
            query: { skill: 'learning-sprint-coach', context: selected.run_id },
          }"
          @click="closeReport()"
          >去对话开启冲刺教练</RouterLink
        >
      </div></template></Modal
    >

    <!-- 继续面试：模式选择弹层 -->
    <Modal
      :open="!!resumeTarget"
      :payload="resumeTarget"
      title="选择面试模式"
      @close="
        cancelEntry();
        resumeTarget = undefined;
      "
      v-slot="{ payload }"
    >
      <p v-if="payload" class="muted m-0">
        {{ payload.title }} · 已答 {{ payload.answered_count }} /
        {{ payload.question_count }} 题
      </p>
      <div class="mode-grid">
        <button
          class="mode-card"
          :disabled="resumeCreating"
          @click="doResume('text')"
        >
          <Icon name="edit" :size="26" />
          <h3>文字面试</h3>
          <p>逐题作答、打磨结构化表达，适合理清 STAR 叙事框架。</p>
          <span>{{ resumeCreating ? "正在进入…" : "继续文字面试 →" }}</span>
        </button>
        <button
          class="mode-card"
          :disabled="resumeCreating"
          @click="doResume('voice')"
        >
          <Icon name="mic" :size="26" />
          <h3>语音面试</h3>
          <p>AI 面试官语音提问、实时字幕转写与多维评分反馈。</p>
          <span>{{
            resumeCreating ? "正在初始化音频…" : "继续语音面试 →"
          }}</span>
        </button>
      </div>
    </Modal>

    <Modal
      :open="!!deletePrompt"
      :payload="deletePrompt"
      :title="deletePrompt?.kind === 'practice' ? '删除模拟面试记录' : '删除分析记录'"
      @close="!deletingRecord && (deletePrompt = undefined)"
      v-slot="{ payload }"
    >
      <p v-if="payload?.kind === 'practice'">
        确定删除模拟面试「{{ payload.item.title }}」及其全部点评？删除后无法恢复。
      </p>
      <p v-else-if="payload">
        确定删除分析记录「{{ titleOf(payload.item) }}」？删除后无法恢复。
      </p>
      <div class="row wrap modal-actions">
        <button type="button" class="button" :disabled="deletingRecord" @click="deletePrompt = undefined">
          取消
        </button>
        <button type="button" class="button danger-primary" :disabled="deletingRecord" @click="confirmDeleteRecord">
          {{ deletingRecord ? "正在删除…" : "确认删除" }}
        </button>
      </div>
    </Modal>
  </section>
</template>
