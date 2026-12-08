<script setup lang="ts">
import { ref, watch, nextTick, onBeforeUnmount, computed, onMounted } from "vue";
import { useRoute, useRouter } from "vue-router";
import { api, downloadResource, stream, qs, request } from "../lib/api";
import { session, notify, refreshUser } from "../composables/session";
import { date, duration, statusName } from "../lib/format";
import { createMotion } from "../lib/motion";
import { Capture, Speaker } from "../lib/audio";
import { getChatSpeechRate } from "../lib/speech-preferences";
import type { Row, Message } from "../lib/types";
import {
  CONTEXT_STARTER_PROMPTS,
  SKILL_ICONS,
  resolveSkillContext,
  skillContextTypeFor as resolveContextType,
} from "../lib/chat_skills";
import Icon from "../components/Icon.vue";
import ChatContextCard from "../components/ChatContextCard.vue";
import CitationHeading from "../components/CitationHeading.vue";
import Markdown from "../components/Markdown.vue";
import ProgressSkeleton from "../components/ProgressSkeleton.vue";
import SkillAcceptance from "../components/SkillAcceptance.vue";
import Modal from "../components/Modal.vue";
import SearchSwitch from "../components/SearchSwitch.vue";
import TaskBriefForm from "../components/TaskBriefForm.vue";
const route = useRoute(),
  router = useRouter(),
  history = ref<Row[]>([]),
  messages = ref<Message[]>([]),
  draft = ref(""),
  busy = ref(false),
  sidebar = ref(!window.matchMedia("(max-width: 640px)").matches),
  loading = ref(false),
  olderLoading = ref(false),
  web = ref(false),
  skills = ref<Row[]>([]),
  offset = ref(0),
  skill = ref(""),
  composerInput = ref<HTMLTextAreaElement>(),
  scrollEl = ref<HTMLElement>(),
  downloadingArtifact = ref("");
async function downloadArtifact(artifact: Row) {
  downloadingArtifact.value = artifact.id;
  try {
    await downloadResource(
      "/chat/artifacts/" + encodeURIComponent(artifact.id),
      artifact.filename || artifact.path?.split("/").pop() || "artifact",
    );
  } catch (e) {
    notify(e);
  } finally {
    downloadingArtifact.value = "";
  }
}
const chatLayout = ref<HTMLElement>();
const sidebarHidden = ref(!sidebar.value);
function paintSidebar(position: number) {
  chatLayout.value?.style.setProperty(
    "--chat-sidebar-position",
    String(position),
  );
}
const sidebarMotion = createMotion(
  sidebar.value ? 1 : 0,
  ({ position }) => paintSidebar(position),
  {
    restDistance: 0.0006,
    restSpeed: 0.0075,
    onRest: ({ position }) => {
      sidebarHidden.value = position === 0;
    },
  },
);
onMounted(() => paintSidebar(sidebarMotion.state.position));
function toggleSidebar() {
  sidebar.value = !sidebar.value;
  if (sidebar.value) sidebarHidden.value = false;
  sidebarMotion.springTo(sidebar.value ? 1 : 0);
}
function chooseSkill(id: string) {
  skill.value = skill.value === id ? "" : id;
  if (!skill.value && draft.value === autoPrefillText) {
    draft.value = "";
    autoPrefillText = "";
  }
  if (sidebar.value && window.matchMedia("(max-width: 640px)").matches) {
    toggleSidebar();
    void nextTick(() => composerInput.value?.focus({ preventScroll: true }));
  }
}
function removeSkill() {
  skill.value = "";
  skillMenuOpen.value = false;
  if (draft.value === autoPrefillText) {
    draft.value = "";
    autoPrefillText = "";
  }
}
function selectComposerSkill(id: string) {
  skill.value = skill.value === id ? "" : id;
  if (!skill.value && draft.value === autoPrefillText) {
    draft.value = "";
    autoPrefillText = "";
  }
  skillMenuOpen.value = false;
  void nextTick(() => composerInput.value?.focus({ preventScroll: true }));
}
function dismissContext() {
  const { id, type } = resolvedSkillContext.value;
  if (id) dismissedContextKey.value = `${type || skill.value}:${id}`;
  if (draft.value === autoPrefillText) {
    draft.value = "";
    autoPrefillText = "";
  }
}
const retryUser = ref<Message>();
let adoptRetryConfiguration = false;
const goalOpen = ref(false),
  clearGoal = ref(false),
  suggestingGoal = ref(false);
const brief = ref({
  goal: "",
  constraints: [] as string[],
  success_criteria: [] as string[],
});
const goalDraft = ref({
  goal: "",
  constraints: [] as string[],
  success_criteria: [] as string[],
});
function editGoal() {
  goalDraft.value = {
    goal: brief.value.goal,
    constraints: [...brief.value.constraints],
    success_criteria: [...brief.value.success_criteria],
  };
  goalOpen.value = true;
}
function applyGoal() {
  brief.value = {
    goal: goalDraft.value.goal,
    constraints: [...goalDraft.value.constraints],
    success_criteria: [...goalDraft.value.success_criteria],
  };
  clearGoal.value = !brief.value.goal.trim();
  goalOpen.value = false;
}
async function suggestGoal() {
  if (!current.value || suggestingGoal.value || busy.value) return;
  suggestingGoal.value = true;
  try {
    const res = await api(
      "/chat/conversations/" +
        encodeURIComponent(current.value) +
        "/task-brief/suggest",
      "POST",
    );
    if (res && typeof res === "object") {
      goalDraft.value = {
        goal: String(res.goal || ""),
        constraints: Array.isArray(res.constraints) ? res.constraints : [],
        success_criteria: Array.isArray(res.success_criteria)
          ? res.success_criteria
          : [],
      };
    }
  } catch (e) {
    notify(e);
  } finally {
    suggestingGoal.value = false;
  }
}
function clearGoalDraft() {
  goalDraft.value = { goal: "", constraints: [], success_criteria: [] };
  applyGoal();
}
let controller: AbortController | undefined,
  epoch = 0;
let historyFlight: Promise<void> | undefined;
let historyLoaded = false;
let autoPrefillText = "";
let contextPreviewSeq = 0;
let pageRequest: AbortController | undefined;
let olderRequest: AbortController | undefined;
let scrollFrame: number | undefined;
let following = true,
  forceBottom = false,
  disposed = false;
const dismissedContextKey = ref("");
const contextPreview = ref<Row>();
const contextPreviewLoading = ref(false);
const contextPreviewError = ref("");
const skillMenuOpen = ref(false);
const skillPickerEl = ref<HTMLElement>();
const showScrollBottom = ref(false);
function onDocumentPointerDown(event: PointerEvent) {
  const target = event.target as HTMLElement | null;
  if (
    skillMenuOpen.value &&
    !skillPickerEl.value?.contains(target) &&
    !target?.closest(".skill-note")
  ) {
    skillMenuOpen.value = false;
  }
}
function onDocumentKeydown(event: KeyboardEvent) {
  if (event.key === "Escape" && skillMenuOpen.value) {
    skillMenuOpen.value = false;
  }
}
function resizeComposer() {
  const el = composerInput.value;
  if (!el) return;
  el.style.height = "auto";
  if (el.scrollHeight > 0) {
    el.style.height = Math.max(54, Math.min(el.scrollHeight, 180)) + "px";
  } else {
    el.style.height = "";
  }
}
watch(draft, () => void nextTick(resizeComposer), { flush: "post" });
onMounted(() => {
  resizeComposer();
  document.addEventListener("pointerdown", onDocumentPointerDown);
  document.addEventListener("keydown", onDocumentKeydown);
});
const current = computed(() => String(route.params.id || "")),
  selectedSkill = computed(() =>
    skills.value.find((s) => s.id === skill.value),
  ),
  autoWebSkill = ref("");
function onWebToggle(value: boolean) {
  web.value = value;
  autoWebSkill.value = "";
}
watch(
  selectedSkill,
  (nextSkill) => {
    if (nextSkill?.web_recommended) {
      if (!web.value) {
        web.value = true;
        autoWebSkill.value = String(nextSkill.id || "");
      }
    } else if (autoWebSkill.value) {
      web.value = false;
      autoWebSkill.value = "";
    }
  },
  { flush: "sync" },
);
function skillContextTypeFor(id: string) {
  return resolveContextType(skills.value, id);
}
const resolvedSkillContext = computed(() =>
  resolveSkillContext({
    skill: skill.value,
    skills: skills.value,
    routeSkill: String(route.query.skill || ""),
    routeContext: String(route.query.context || ""),
    messages: messages.value,
    dismissedKey: dismissedContextKey.value,
  }),
);
const composerPlaceholder = computed(() =>
  resolvedSkillContext.value.id
    ? "已携带关联业务上下文，可直接输入具体修改要求或问题（Enter 发送，Shift + Enter 换行）…"
    : "输入你的求职问题、粘贴简历片段或面试题目（Enter 发送，Shift + Enter 换行）…",
);
function loadHistory(): Promise<void> {
  if (historyFlight) return historyFlight;
  const request = api("/chat/conversations")
    .then((rows) => {
      if (!disposed) {
        history.value = rows;
        historyLoaded = true;
      }
    })
    .finally(() => {
      if (historyFlight === request) historyFlight = undefined;
    });
  return (historyFlight = request);
}
async function open() {
  const e = ++epoch;
  cancelVoice();
  controller?.abort();
  pageRequest?.abort();
  olderRequest?.abort();
  olderRequest = undefined;
  olderLoading.value = false;
  cancelScroll();
  following = true;
  showScrollBottom.value = false;
  const request = (pageRequest = new AbortController());
  busy.value = false;
  loading.value = false;
  offset.value = 0;
  retryUser.value = undefined;
  adoptRetryConfiguration = false;
  messages.value = [];
  dismissedContextKey.value = "";
  skillMenuOpen.value = false;
  skill.value = String(route.query.skill || "");
  const querySkillId = String(route.query.skill || "");
  const queryContextId = String(route.query.context || "");
  if (!current.value && querySkillId && queryContextId) {
    const starter = CONTEXT_STARTER_PROMPTS[querySkillId] || "";
    if (starter && (!draft.value.trim() || draft.value === autoPrefillText)) {
      draft.value = starter;
      autoPrefillText = starter;
    }
  } else if (draft.value === autoPrefillText) {
    draft.value = "";
    autoPrefillText = "";
  }
  brief.value = { goal: "", constraints: [], success_criteria: [] };
  clearGoal.value = false;
  if (!current.value) return;
  loading.value = true;
  try {
    const [, savedGoal] = await Promise.all([
      historyLoaded ? Promise.resolve() : loadHistory(),
      api(
        "/chat/conversations/" + current.value + "/task-brief",
        "GET",
        undefined,
        request.signal,
      ),
    ]);
    if (e !== epoch) return;
    if (savedGoal?.brief?.goal) brief.value = savedGoal.brief;
    const c = history.value.find((c) => c.id === current.value);
    offset.value = Math.max(0, (c?.message_count || 0) - 50);
    const rows = await api(
      "/chat/conversations/" +
        current.value +
        "/messages" +
        qs({ offset: offset.value, limit: 50 }),
      "GET",
      undefined,
      request.signal,
    );
    if (e === epoch) {
      messages.value = rows;
      if (!route.query.skill && !skill.value && Array.isArray(rows)) {
        for (let idx = rows.length - 1; idx >= 0; --idx) {
          if (rows[idx]?.role !== "user") continue;
          const prevSkill = rows[idx]?.skill;
          if (prevSkill?.id && prevSkill?.applied !== false && prevSkill?.context_id) {
            skill.value = prevSkill.id;
          }
          break;
        }
      }
      await bottom(true);
    }
  } catch (err) {
    if (e === epoch) notify(err);
  } finally {
    if (e === epoch) loading.value = false;
  }
}
async function older() {
  if (!offset.value || olderLoading.value || loading.value) return;
  const id = current.value,
    e = epoch,
    next = Math.max(0, offset.value - 50);
  const request = (olderRequest = new AbortController());
  olderLoading.value = true;
  cancelScroll();
  following = false;
  try {
    const rows = await api(
      "/chat/conversations/" +
        id +
        "/messages" +
        qs({ offset: next, limit: offset.value - next }),
      "GET",
      undefined,
      request.signal,
    );
    if (e !== epoch || request.signal.aborted) return;
    const el = scrollEl.value,
      oldHeight = el?.scrollHeight || 0,
      oldTop = el?.scrollTop || 0;
    const ids = new Set(messages.value.map((m) => m.id).filter(Boolean));
    const fresh = rows.filter((m: Message) => {
      if (!m.id) return true;
      if (ids.has(m.id)) return false;
      ids.add(m.id);
      return true;
    });
    messages.value = [...fresh, ...messages.value];
    offset.value = next;
    await nextTick();
    if (e === epoch && el) el.scrollTop = oldTop + el.scrollHeight - oldHeight;
  } catch (err) {
    if (e === epoch && !request.signal.aborted) notify(err);
  } finally {
    if (olderRequest === request) {
      olderRequest = undefined;
      olderLoading.value = false;
    }
  }
}
function cancelScroll() {
  if (scrollFrame !== undefined) cancelAnimationFrame(scrollFrame);
  scrollFrame = undefined;
  forceBottom = false;
}
function onScroll() {
  const el = scrollEl.value;
  if (!el) return;
  const gap = el.scrollHeight - el.scrollTop - el.clientHeight;
  following = gap < 160;
  showScrollBottom.value = gap > 220;
}
function jumpToBottom() {
  following = true;
  showScrollBottom.value = false;
  scrollEl.value?.scrollTo({
    top: scrollEl.value.scrollHeight,
    behavior: "smooth",
  });
}
async function bottom(force = false) {
  const e = epoch;
  forceBottom ||= force;
  await nextTick();
  if (disposed || e !== epoch || scrollFrame !== undefined) return;
  scrollFrame = requestAnimationFrame(() => {
    scrollFrame = undefined;
    if (!disposed && e === epoch && (following || forceBottom)) {
      scrollEl.value?.scrollTo({
        top: scrollEl.value.scrollHeight,
        behavior: "auto",
      });
      following = true;
      showScrollBottom.value = false;
    }
    forceBottom = false;
  });
}
// 语音：录音转文字进输入框，朗读用于听回复。两者都走本地模型。
const recorder = new Capture();
const speaker = new Speaker();
const startingRecord = ref(false);
const recording = ref(false);
const transcribing = ref(false);
const voiceInputBusy = computed(() => startingRecord.value || recording.value || transcribing.value);
const recordSeconds = ref(0);
const speechLoading = ref(-1);
const speaking = ref(-1);
const copied = ref(-1);
let recordTimer: number | undefined;
let transcription: AbortController | undefined;
let speechRun = 0;

function stopSpeaking() {
  ++speechRun;
  speaker.close();
  speechLoading.value = -1;
  speaking.value = -1;
}

function cancelVoice() {
  window.clearInterval(recordTimer);
  recorder.cancel();
  transcription?.abort();
  transcription = undefined;
  startingRecord.value = recording.value = transcribing.value = false;
  stopSpeaking();
}

async function toggleRecord() {
  if (startingRecord.value || transcribing.value) return;
  if (recording.value) {
    await finishRecord();
    return;
  }
  stopSpeaking();
  const e = epoch;
  startingRecord.value = true;
  try {
    await recorder.start(() => {}, () => {}, () => {});
    if (e !== epoch) return;
    recording.value = true;
    recordSeconds.value = 0;
    recordTimer = window.setInterval(() => (recordSeconds.value += 1), 1000);
  } catch {
    if (e === epoch) notify("无法使用麦克风，请检查浏览器的麦克风授权");
  } finally {
    if (e === epoch) startingRecord.value = false;
  }
}

async function finishRecord() {
  window.clearInterval(recordTimer);
  recording.value = false;
  const blob = recorder.stop();
  if (blob.size <= 44) {
    notify("没有录到语音，请再说一次");
    return;
  }
  const task = (transcription = new AbortController());
  transcribing.value = true;
  try {
    const form = new FormData();
    form.append("file", blob, "speech.wav");
    const result = await api<{ text: string }>("/chat/transcribe", "POST", form, task.signal);
    if (task.signal.aborted) return;
    const text = result.text?.trim();
    if (!text) {
      notify("没有识别到语音，请再说一次");
      return;
    }
    draft.value = draft.value.trim() ? `${draft.value.trim()} ${text}` : text;
  } catch (e) {
    if (!task.signal.aborted) notify(e);
  } finally {
    if (transcription === task) {
      transcription = undefined;
      transcribing.value = false;
    }
  }
}

async function copyAnswer(text: string, index: number) {
  try {
    await navigator.clipboard.writeText(text);
    copied.value = index;
    window.setTimeout(() => {
      if (copied.value === index) copied.value = -1;
    }, 1600);
  } catch {
    notify("复制失败，请手动选择文本");
  }
}

async function speak(text: string, index: number) {
  if (speaking.value === index || speechLoading.value === index) {
    stopSpeaking();
    return;
  }
  stopSpeaking();
  const run = speechRun;
  speechLoading.value = index;
  try {
    await speaker.play(
      (signal) =>
        request("/chat/speech", {
          method: "POST",
          headers: {
            Accept: "application/x-ndjson",
            "Content-Type": "application/json",
          },
          body: JSON.stringify({ text }),
          signal,
        }),
      () => {
        if (run !== speechRun) return;
        speechLoading.value = -1;
        speaking.value = index;
      },
      getChatSpeechRate(),
    );
  } catch (e) {
    if (run === speechRun) notify(e);
  } finally {
    if (run === speechRun) stopSpeaking();
  }
}

async function send() {
  if (busy.value || voiceInputBusy.value || !draft.value.trim()) return;
  const e = epoch;
  controller = new AbortController();
  busy.value = true;
  const text = draft.value;
  draft.value = "";
  autoPrefillText = "";
  const user = retryUser.value || { role: "user", content: text };
  const retryId = retryUser.value?.id;
  retryUser.value = undefined;
  if (!retryId) messages.value.push(user);
  const answer: Message = {
    role: "assistant",
    content: "",
    sources: [],
    tool_calls: [],
    created_at: new Date().toISOString(),
  };
  messages.value.push(answer);
  const target = messages.value[messages.value.length - 1];
  void bottom(true);
  let receivedId = "";
  try {
    await stream(
      "/chat/completions",
      {
        message: text,
        retry_message_id: retryId || null,
        ...(adoptRetryConfiguration && retryId ? {accept_configuration_change:true} : {}),
        conversation_id: current.value || null,
        web_search: web.value,
        skill_id: skill.value || null,
        skill_context_id: resolvedSkillContext.value.id || null,
        ...(brief.value.goal.trim()
          ? { task_brief: brief.value }
          : clearGoal.value
            ? { clear_task_brief: true }
            : {}),
      },
      (event) => {
        if (e !== epoch) return;
        receivedId = event.conversation_id || receivedId;
        if (event.user_message_id) user.id = event.user_message_id;
        if (event.error?.message) {
          target.interruption_reason = event.error.type;
          target.interruption_message = event.error.message;
        }
        const delta = event.choices?.[0]?.delta;
        if (delta?.content) target.content += delta.content;
        if (delta?.reasoning_content)
          target.reasoning = (target.reasoning || "") + delta.reasoning_content;
        if (event.content !== undefined) target.content = event.content;
        for (const key of [
          "sources",
          "tool_calls",
          "tool_execution",
          "subagents",
          "generated_artifacts",
          "reply_stats",
          "progress",
          "skill_acceptance",
          "created_at",
        ] as const)
          if (event[key] !== undefined) (target as Row)[key] = event[key];
        if (event.message_id) target.id = event.message_id;
        void bottom();
      },
      controller.signal,
    );
  } catch (err) {
    if (e === epoch) {
      target.incomplete = true;
      if (err instanceof Error && err.name !== "AbortError") {
        target.interruption_message ||= err.message;
      }
      void bottom();
    }
  } finally {
    if (e === epoch) {
      busy.value = false;
      await loadHistory().catch(notify);
      if (e !== epoch) return;
      void refreshUser().catch(() => {});
      if (!current.value && receivedId) {
        historyReplace(receivedId);
      }
    }
  }
}
function retry(index: number) {
  const user = messages.value[index - 1];
  if (!user || user.role !== "user") return;
  if (messages.value[index].configuration_changed && !confirm("运行版本已变化，确认采用当前版本重新生成？本次生成按实际用量计费。")) return;
  adoptRetryConfiguration = !!messages.value[index].configuration_changed;
  retryUser.value = user.id ? user : undefined;
  draft.value = user.content;
  void send();
}
let adoptingId = "";
function historyReplace(id: string) {
  adoptingId = id;
  void router.replace({ path: "/chat/" + id, query: route.query });
}
const renameTarget = ref<Row>();
const renameTitle = ref("");
const renaming = ref(false);
const deleteTarget = ref<Row>();
const deleting = ref(false);
function closeRowMenu(event?: Event) {
  (event?.currentTarget as HTMLElement | null)
    ?.closest("details")
    ?.removeAttribute("open");
}
function askRemove(c: Row, event?: Event) {
  closeRowMenu(event);
  deleteTarget.value = c;
}
async function confirmRemove() {
  const c = deleteTarget.value;
  if (!c || deleting.value) return;
  deleting.value = true;
  try {
    await api("/chat/conversations/" + c.id, "DELETE");
    history.value = history.value.filter((x) => x.id !== c.id);
    deleteTarget.value = undefined;
    if (current.value === c.id) await router.push("/chat");
  } catch (e) {
    notify(e);
  } finally {
    deleting.value = false;
  }
}
function askRename(c: Row, event?: Event) {
  closeRowMenu(event);
  renameTarget.value = c;
  renameTitle.value = c.title || "";
}
async function confirmRename() {
  const c = renameTarget.value;
  const title = renameTitle.value.trim();
  if (!c || !title || renaming.value) return;
  renaming.value = true;
  try {
    await api("/chat/conversations/" + c.id + qs({ title }), "PATCH");
    c.title = title;
    renameTarget.value = undefined;
  } catch (e) {
    notify(e);
  } finally {
    renaming.value = false;
  }
}
async function pin(c: Row, event?: Event) {
  closeRowMenu(event);
  try {
    await api(
      "/chat/conversations/" + c.id + qs({ pinned: !c.pinned }),
      "PATCH",
    );
    await loadHistory();
  } catch (e) {
    notify(e);
  }
}
void loadHistory().catch(notify);
const skillsReady = api("/chat/skills")
  .then((r) => (skills.value = Array.isArray(r) ? r : r.skills || []))
  .catch(notify);
watch(
  [() => route.params.id, () => route.query.skill, () => route.query.context],
  ([id]) => {
    if (id && id === adoptingId) {
      adoptingId = "";
      return;
    }
    void open();
  },
  { immediate: true },
);
watch(
  resolvedSkillContext,
  ({ id: targetId, type: targetType }) => {
    const seq = ++contextPreviewSeq;
    if (!targetId || !targetType) {
      contextPreview.value = undefined;
      contextPreviewError.value = "";
      contextPreviewLoading.value = false;
      return;
    }
    contextPreviewLoading.value = true;
    contextPreviewError.value = "";
    void (async () => {
      try {
        await skillsReady.catch(() => {});
        if (disposed || seq !== contextPreviewSeq) return;
        const data = await api(
          "/chat/context-preview" +
            qs({ context_type: targetType, context_id: targetId }),
          "GET",
        );
        if (disposed || seq !== contextPreviewSeq) return;
        if (
          data &&
          typeof data === "object" &&
          !Array.isArray(data) &&
          data.context_id
        ) {
          contextPreview.value = data;
        } else {
          contextPreview.value = undefined;
        }
      } catch (err) {
        if (disposed || seq !== contextPreviewSeq) return;
        contextPreview.value = undefined;
        contextPreviewError.value =
          err instanceof Error ? err.message : "上下文记录暂不可用";
      } finally {
        if (!disposed && seq === contextPreviewSeq)
          contextPreviewLoading.value = false;
      }
    })();
  },
  { immediate: true },
);
onBeforeUnmount(() => {
  disposed = true;
  ++epoch;
  document.removeEventListener("pointerdown", onDocumentPointerDown);
  document.removeEventListener("keydown", onDocumentKeydown);
  cancelVoice();
  controller?.abort();
  pageRequest?.abort();
  olderRequest?.abort();
  cancelScroll();
  sidebarMotion.pause();
});
</script>
<template>
  <div
    ref="chatLayout"
    class="chat-layout"
    :class="{ 'sidebar-hidden': sidebarHidden }"
  >
    <button
      type="button"
      class="icon-button sidebar-toggle"
      :aria-label="sidebar ? '收起侧栏' : '展开侧栏'"
      :title="sidebar ? '收起侧栏' : '展开侧栏'"
      :aria-expanded="sidebar"
      aria-controls="chat-history"
      @click="toggleSidebar"
    >
      <Icon :name="sidebar ? 'panel' : 'menu'" />
    </button>
    <aside
      id="chat-history"
      class="chat-sidebar"
      aria-label="对话侧栏"
      :inert="!sidebar"
    >
      <strong class="chat-sidebar-title">工作台对话</strong>
      <RouterLink class="button new-chat" to="/chat">
        <Icon name="plus" />开启新对话
      </RouterLink>
      <div class="chat-sidebar-scroll">
        <details v-if="skills.length" class="sidebar-skills" open>
          <summary class="eyebrow sidebar-section-title">
            求职技能 <Icon name="right" :size="14" />
          </summary>
          <button
            v-for="s in skills"
            :key="s.id"
            type="button"
            class="sidebar-skill"
            :aria-pressed="skill === s.id"
            :title="s.description"
            @click="chooseSkill(s.id)"
          >
            <Icon :name="SKILL_ICONS[s.id] || 'file'" :size="16" />
            <span>{{ s.name || s.title }}</span>
            <Icon v-if="skill === s.id" class="sidebar-skill-check" name="check" :size="14" />
          </button>
        </details>
        <h2 class="eyebrow sidebar-section-title">最近会话 ({{ history.length }})</h2>
        <div class="history-list">
          <div
            v-for="c in history"
            :key="c.id"
            class="history-row"
            :class="{ selected: c.id === current }"
          >
            <RouterLink :to="'/chat/' + c.id">
              {{ c.pinned ? "📌 " : "" }}{{ c.title || "新对话" }}
            </RouterLink>
            <details class="history-menu">
              <summary aria-label="会话操作">
                <Icon name="more" :size="17" />
              </summary>
              <div class="menu">
                <button type="button" @click="pin(c, $event)">{{ c.pinned ? "取消置顶" : "置顶会话" }}</button>
                <button type="button" @click="askRename(c, $event)">重命名</button>
                <button type="button" class="danger" @click="askRemove(c, $event)">删除</button>
              </div>
            </details>
          </div>
        </div>
      </div>
    </aside>
    <section class="chat-workspace">
      <div ref="scrollEl" class="chat-scroll" @scroll.passive="onScroll">
        <div class="chat-content">
          <button
            v-if="offset > 0 && messages.length"
            class="text-button full"
            @click="older"
            :disabled="olderLoading || loading"
          >
            {{ olderLoading ? "正在读取…" : "加载更早的消息" }}
          </button>
          <div v-if="loading" class="empty">
            <span class="spinner" />正在读取对话记录…
          </div>
          <div v-else-if="!messages.length" class="welcome">
            <!-- Apple-style hero illustration -->
            <div class="welcome-hero" aria-hidden="true">
              <svg class="welcome-orb" viewBox="0 0 120 120" fill="none" xmlns="http://www.w3.org/2000/svg">
                <defs>
                  <radialGradient id="orb-g1" cx="38%" cy="32%" r="62%">
                    <stop offset="0%" stop-color="var(--accent)" stop-opacity="0.22"/>
                    <stop offset="100%" stop-color="var(--accent)" stop-opacity="0"/>
                  </radialGradient>
                  <radialGradient id="orb-g2" cx="62%" cy="68%" r="55%">
                    <stop offset="0%" stop-color="var(--system-indigo)" stop-opacity="0.16"/>
                    <stop offset="100%" stop-color="var(--system-indigo)" stop-opacity="0"/>
                  </radialGradient>
                  <filter id="orb-blur">
                    <feGaussianBlur stdDeviation="3"/>
                  </filter>
                </defs>
                <circle cx="60" cy="60" r="56" fill="url(#orb-g1)"/>
                <circle cx="60" cy="60" r="56" fill="url(#orb-g2)"/>
                <!-- Chat bubbles inside orb -->
                <rect x="22" y="38" width="52" height="18" rx="9" fill="var(--accent)" opacity="0.18"/>
                <rect x="22" y="38" width="52" height="18" rx="9" fill="var(--accent)" opacity="0.5"/>
                <rect x="46" y="62" width="52" height="18" rx="9" fill="var(--surface)" opacity="0.9"/>
                <!-- Dots in left bubble -->
                <circle cx="36" cy="47" r="2.5" fill="var(--surface)"/>
                <circle cx="44" cy="47" r="2.5" fill="var(--surface)"/>
                <circle cx="52" cy="47" r="2.5" fill="var(--surface)"/>
                <!-- Lines in right bubble -->
                <rect x="54" y="68" width="28" height="2.5" rx="1.25" fill="var(--accent)" opacity="0.5"/>
                <rect x="54" y="73.5" width="18" height="2.5" rx="1.25" fill="var(--accent)" opacity="0.3"/>
                <!-- Sparkle top-right -->
                <path d="M94 26 L96 20 L98 26 L104 28 L98 30 L96 36 L94 30 L88 28 Z" fill="var(--accent)" opacity="0.5"/>
                <!-- Sparkle bottom-left -->
                <path d="M20 86 L21.5 82 L23 86 L27 87.5 L23 89 L21.5 93 L20 89 L16 87.5 Z" fill="var(--system-indigo)" opacity="0.4"/>
              </svg>
            </div>
            <span class="eyebrow">简历怎么写 · 面试怎么说</span>
            <h1>你好，{{ session.user?.username }}。</h1>
            <p>在侧栏选择求职技能，或直接在下方提问。</p>
          </div>
          <article
            v-for="(m, i) in messages"
            :key="m.id || i"
            :class="['message', m.role]"
          >
            <div v-if="m.role === 'user'" class="user-bubble">
              {{ m.content }}
            </div>
            <template v-else
              ><div class="message-body"
              ><details v-if="m.reasoning" class="plain-details">
                <summary>深度思考过程</summary>
                <p>{{ m.reasoning }}</p>
              </details>
              <details
                v-if="m.tool_calls?.length || m.progress"
                class="plain-details"
              >
                <summary>
                  {{
                    busy && i === messages.length - 1
                      ? m.progress?.label || "正在检索知识库…"
                      : m.tool_calls?.length
                        ? "资料查找与处理"
                        : "回答过程"
                  }}
                </summary>
                <div v-for="t in m.tool_calls" :key="t.id" class="tool-line">
                  <Icon name="search" :size="15" /><span
                    >{{ t.label || "查找资料" }} ·
                    {{
                      t.result_count == null
                        ? statusName(t.status)
                        : `匹配 ${t.result_count} 条`
                    }}
                    · {{ duration(t.duration_ms) }}</span
                  ><small>{{ t.query }}</small>
                </div>
              </details>
              <Markdown
                :text="m.content"
                :sources="m.sources"
                :streaming="busy && i === messages.length - 1"
              >
                <template #after="{ citations, uncitedSources }">
                  <SkillAcceptance
                    v-if="m.skill_acceptance"
                    :receipt="m.skill_acceptance"
                    :record-id="m.id ? 'skill:' + m.id : undefined"
                  />
                  <ProgressSkeleton
                    v-if="busy && i === messages.length - 1 && !m.content"
                    :label="m.progress?.label"
                  />
                  <details
                    v-if="m.generated_artifacts?.length"
                    class="plain-details chat-artifacts"
                    open
                  >
                    <summary>
                      沙箱生成与排版校验文件 · {{ m.generated_artifacts.length }} 份
                    </summary>
                    <ul class="workspace-file-list">
                      <li v-for="art in m.generated_artifacts" :key="art.id">
                        <Icon name="file" />
                        <div>
                          <strong>{{ art.filename || art.title }}</strong>
                          <small class="muted">
                            {{ (art.size / 1024).toFixed(1) }} KB
                            <template v-if="art.verification?.pdf?.page_count">
                              · {{ art.verification.pdf.page_count }} 页 PDF
                              ({{ art.verification.status === "layout_overflow" ? "超出目标页数" : "已通过排版校验" }})
                            </template>
                            <template v-else-if="art.verification?.status === 'passed'">
                              · 已通过沙箱校验
                            </template>
                          </small>
                        </div>
                        <button
                          type="button"
                          class="text-button"
                          :disabled="!!downloadingArtifact"
                          @click="downloadArtifact(art)"
                        >
                          <Icon name="download" />下载
                        </button>
                      </li>
                    </ul>
                  </details>
                  <details v-if="citations.length" class="plain-details">
                    <summary>引用参考资料 · {{ citations.length }} 条</summary>
                    <div
                      v-for="{ number, source } in citations"
                      :key="source.citation_id"
                      class="reference"
                    >
                      <CitationHeading :source="source" :number="number" />
                      <p>{{ source.excerpt }}</p>
                    </div>
                  </details>
                  <details
                    v-if="uncitedSources.length && !(busy && i === messages.length - 1)"
                    class="plain-details"
                  >
                    <summary>
                      {{ citations.length ? "其他检索资料" : "检索资料" }} · {{ uncitedSources.length }} 条
                    </summary>
                    <div v-for="source in uncitedSources" :key="source.citation_id" class="reference">
                      <CitationHeading :source="source" />
                      <p>{{ source.excerpt }}</p>
                    </div>
                  </details>
                </template>
              </Markdown>
              </div>
              <div class="message-footer">
              <div
                v-if="m.role === 'assistant' && !(busy && i === messages.length - 1)"
                class="message-actions"
              >
                <button
                  type="button"
                  class="icon-button"
                  :aria-label="copied === i ? '已复制' : '复制这条回复'"
                  :title="copied === i ? '已复制' : '复制'"
                  @click="copyAnswer(m.content, i)"
                >
                  <Icon :name="copied === i ? 'check' : 'copy'" :size="15" />
                </button>
                <button
                  type="button"
                  class="icon-button"
                  :class="{
                    'is-loading': speechLoading === i,
                    'is-speaking': speaking === i,
                  }"
                  :aria-label="
                    speechLoading === i
                      ? '正在加载语音，点击取消'
                      : speaking === i
                        ? '停止朗读'
                        : '朗读这条回复'
                  "
                  :title="
                    speechLoading === i
                      ? '正在加载语音，点击取消'
                      : speaking === i
                        ? '停止朗读'
                        : '朗读'
                  "
                  :aria-busy="speechLoading === i"
                  :disabled="voiceInputBusy"
                  @click="speak(m.content, i)"
                >
                  <span
                    v-if="speechLoading === i"
                    class="spinner speech-spinner"
                    aria-hidden="true"
                  />
                  <Icon
                    v-else
                    :name="speaking === i ? 'stop' : 'volume'"
                    :size="15"
                  />
                </button>
              </div>
              <small v-if="m.created_at || m.reply_stats" class="reply-stats"
                ><template v-if="m.created_at"
                  >{{ date(m.created_at)
                  }}<template v-if="m.reply_stats"> · </template></template
                ><template v-if="m.reply_stats"
                  >耗时 {{ duration(m.reply_stats.duration_ms)
                  }}<template v-if="m.reply_stats.credits_used != null">
                    · 消耗
                    {{ Number(m.reply_stats.credits_used).toFixed(3) }}
                    积分</template
                  ></template
                ></small
              ><div v-if="m.incomplete" class="reply-interruption">
                <small :class="m.interruption_message ? 'reply-error' : 'muted'" role="status">{{
                  m.interruption_message || (m.content || m.sources?.length
                    ? "本次回复已中断，已保留收到的内容。"
                    : "本次回复已中断。")
                }}</small>
                <button
                  v-if="!busy && i === messages.length - 1"
                  type="button"
                  class="text-button"
                  @click="retry(i)"
                >
                  重新生成
                </button></div
              ></div></template
            >
          </article>
        </div>
      </div>
      <div class="chat-scroll-overlay">
        <Transition name="toast">
          <button
            v-if="showScrollBottom && messages.length"
            type="button"
            class="scroll-bottom-btn"
            aria-label="回到底部"
            title="回到底部"
            @click="jumpToBottom"
          >
            <Icon name="arrow-down" :size="18" />
          </button>
        </Transition>
      </div>
      <form class="composer" @submit.prevent="send">
        <div
          v-if="selectedSkill || resolvedSkillContext.id || brief.goal.trim()"
          class="composer-chips"
        >
          <div
            v-if="selectedSkill"
            class="skill-note"
            title="点击切换或移除求职技能"
            @click="skillMenuOpen = !skillMenuOpen"
          >
            <Icon name="wand" :size="14" />
            <span>{{ selectedSkill.name || selectedSkill.title }}</span>
            <button
              type="button"
              class="chip-close"
              aria-label="移除技能"
              title="移除技能"
              @click.stop="removeSkill"
            >
              <Icon name="close" :size="12" />
            </button>
          </div>
          <button
            v-if="selectedSkill?.web_recommended && !web"
            type="button"
            class="web-hint-chip"
            title="开启联网搜索以查询公开信息"
            @click="onWebToggle(true)"
          >
            <Icon name="globe" :size="13" />
            <span>需开启联网检索 · 点击开启</span>
          </button>
          <ChatContextCard
            v-if="resolvedSkillContext.id"
            :context="resolvedSkillContext"
            :preview="contextPreview"
            :loading="contextPreviewLoading"
            :error="contextPreviewError"
            @dismiss="dismissContext"
          />
          <button
            v-if="brief.goal.trim()"
            type="button"
            class="goal-note"
            :title="brief.goal"
            @click="editGoal"
          >
            <Icon name="target" :size="14" />
            <span>目标：{{ brief.goal }}</span>
          </button>
        </div>
        <textarea
          ref="composerInput"
          v-model="draft"
          :maxlength="session.options.chat_max_input_chars || 4000"
          aria-label="消息"
          :placeholder="composerPlaceholder"
          rows="2"
          @keydown.enter.exact="
            (e) => {
              if (!e.isComposing) {
                e.preventDefault();
                void send();
              }
            }
          "
        />
        <div class="row spread">
          <div class="composer-tools">
            <div ref="skillPickerEl" class="skill-picker">
              <button
                type="button"
                class="composer-plus"
                :class="{ on: skillMenuOpen || !!selectedSkill || !!brief.goal.trim() }"
                aria-label="技能与目标"
                title="选择求职技能或设置任务目标"
                :aria-expanded="skillMenuOpen"
                aria-haspopup="menu"
                @click="skillMenuOpen = !skillMenuOpen"
              >
                <Icon name="plus" :size="17" />
              </button>
              <div
                v-if="skillMenuOpen"
                class="skill-popover"
                role="menu"
                aria-label="求职技能与任务目标"
              >
                <template v-if="skills.length">
                  <div class="skill-popover-label">求职技能</div>
                  <button
                    v-for="s in skills"
                    :key="s.id"
                    type="button"
                    role="menuitemradio"
                    :aria-checked="skill === s.id"
                    class="skill-popover-item"
                    :class="{ active: skill === s.id }"
                    @click="selectComposerSkill(s.id)"
                  >
                    <Icon :name="SKILL_ICONS[s.id] || 'file'" :size="15" />
                    <span class="skill-popover-copy">
                      <strong>{{ s.name || s.title }}</strong>
                      <small v-if="s.description">{{ s.description }}</small>
                    </span>
                    <Icon
                      v-if="skill === s.id"
                      class="skill-popover-check"
                      name="check"
                      :size="14"
                    />
                  </button>
                  <button
                    v-if="selectedSkill"
                    type="button"
                    role="menuitem"
                    class="skill-popover-clear"
                    @click="removeSkill"
                  >
                    <Icon name="close" :size="14" />
                    <span>不使用技能（恢复自由对话）</span>
                  </button>
                </template>
                <button
                  type="button"
                  role="menuitem"
                  class="skill-popover-goal"
                  :class="{ active: !!brief.goal.trim() }"
                  @click="
                    skillMenuOpen = false;
                    editGoal();
                  "
                >
                  <Icon name="target" :size="15" />
                  <span class="skill-popover-copy">
                    <strong>任务目标</strong>
                    <small>{{
                      brief.goal.trim() || "选填 · 为长对话固定目标与约束"
                    }}</small>
                  </span>
                </button>
              </div>
            </div>
            <SearchSwitch :model-value="web" @update:model-value="onWebToggle" />
          </div>
          <div class="composer-actions">
          <button
            v-if="!busy"
            type="button"
            class="mic"
            :class="{ recording, transcribing }"
            :aria-label="recording ? '停止录音' : '语音输入'"
            :title="recording ? '停止录音' : '语音输入'"
            :disabled="startingRecord || transcribing"
            @click="toggleRecord"
          >
            <Icon name="mic" :size="17" />
            <span v-if="recording || transcribing" class="mic-status">{{
              transcribing ? "识别中" : recordSeconds + "s"
            }}</span>
          </button>
          <button
            v-if="busy"
            type="button"
            class="send"
            aria-label="停止生成"
            title="停止生成"
            @click="controller?.abort()"
          >
            <Icon name="stop" :size="17" /></button
          ><button
            v-else
            class="send"
            aria-label="发送消息"
            title="发送消息"
            :disabled="voiceInputBusy || !draft.trim()"
          >
            <Icon name="send" />
          </button>
          </div>
        </div>
      </form>
      <Modal
        :open="goalOpen"
        title="对话任务目标（选填）"
        @close="goalOpen = false"
      >
        <div v-if="current && messages.length" class="row spread wrap mb-sm">
          <small class="muted">可由 AI 先总结当前对话再自行微调</small>
          <button
            type="button"
            class="button"
            :disabled="suggestingGoal || busy"
            @click="suggestGoal"
          >
            <Icon name="sparkles" :size="15" />
            {{ suggestingGoal ? "正在提炼…" : "AI 从当前对话提炼" }}
          </button>
        </div>
        <TaskBriefForm v-model="goalDraft" :disabled="suggestingGoal" />
        <p class="muted">
          随下一条消息保存，长对话触发压缩后仍会持续遵守；平时不填也可直接对话。
        </p>
        <div class="row wrap modal-actions">
          <button
            v-if="brief.goal.trim() || goalDraft.goal.trim()"
            type="button"
            class="button"
            :disabled="suggestingGoal"
            @click="clearGoalDraft"
          >
            清空目标
          </button>
          <RouterLink
            v-if="current"
            class="text-button"
            :to="'/executions/chat:' + current"
            >查看对话调用记录</RouterLink
          >
          <button
            type="button"
            class="primary"
            :disabled="suggestingGoal"
            @click="applyGoal"
          >
            应用到下一条消息
          </button>
        </div>
      </Modal>
      <Modal
        :open="!!renameTarget"
        title="重命名对话"
        :payload="renameTarget"
        @close="!renaming && (renameTarget = undefined)"
      >
        <form @submit.prevent="confirmRename">
          <label>
            对话名称
            <input
              v-model="renameTitle"
              required
              maxlength="100"
              placeholder="输入新的对话名称…"
              :disabled="renaming"
            />
          </label>
          <div class="row wrap modal-actions">
            <button type="button" class="button" :disabled="renaming" @click="renameTarget = undefined">
              取消
            </button>
            <button class="primary" :disabled="renaming || !renameTitle.trim()">
              {{ renaming ? "正在保存…" : "保存名称" }}
            </button>
          </div>
        </form>
      </Modal>
      <Modal
        :open="!!deleteTarget"
        title="删除对话"
        :payload="deleteTarget"
        @close="!deleting && (deleteTarget = undefined)"
        v-slot="{ payload }"
      >
        <p>确定删除对话「{{ payload?.title || "新对话" }}」？相关聊天记录与来源引用将被永久清除。</p>
        <div class="row wrap modal-actions">
          <button type="button" class="button" :disabled="deleting" @click="deleteTarget = undefined">
            取消
          </button>
          <button type="button" class="button danger-primary" :disabled="deleting" @click="confirmRemove">
            {{ deleting ? "正在删除…" : "确认删除" }}
          </button>
        </div>
      </Modal>
    </section>
  </div>
</template>
