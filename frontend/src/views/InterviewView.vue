<script setup lang="ts">
import { ref, computed, watch, onBeforeUnmount } from "vue";
import { useRoute, useRouter } from "vue-router";
import { api, stream } from "../lib/api";
import { session, notify } from "../composables/session";
import { Capture, takeWarmedSpeaker } from "../lib/audio";
import { LiveCaptions } from "../lib/live_captions";
import { encodeWav } from "../lib/wav";
import type { Row } from "../lib/types";
import Icon from "../components/Icon.vue";
import Markdown from "../components/Markdown.vue";
import AudioWaveform from "../components/AudioWaveform.vue";
import SpringProgress from "../components/SpringProgress.vue";
import Modal from "../components/Modal.vue";
import InterviewRetryComparison from "../components/InterviewRetryComparison.vue";
const route = useRoute(),
  router = useRouter(),
  id = computed(() => String(route.params.id || "")),
  practice = ref<Row>(),
  answer = ref(""),
  stage = ref("idle"),
  feedbackText = ref(""),
  captions = ref(""),
  captionState = ref(""),
  seconds = ref(0),
  level = ref(0),
  error = ref(""),
  options = ref<Row>({}),
  busy = ref(false),
  paused = ref(false),
  finishOpen = ref(false),
  finishing = ref(false),
  retryOpen = ref(false),
  retryQuestion = ref<number>(),
  retryStarting = ref(false),
  retryError = ref("");
const modeKey = computed(() => `jmzs.mode.${session.user?.id}.${id.value}`),
  voice = ref(false),
  preparation = ref("正在准备扬声器…"),
  capture = new Capture(),
  speaker = takeWarmedSpeaker();
let controller: AbortController | undefined,
  transcription: AbortController | undefined,
  active = true,
  sequence = 0,
  viewVersion = 0,
  viewRequest: AbortController | undefined,
  clock: ReturnType<typeof setInterval> | undefined;
const live = new LiveCaptions({
  encode: (parts, rate) => new Uint8Array(encodeWav(parts, rate)).slice(44),
  text: (value) => (captions.value = value),
  state: (value) => (captionState.value = value),
  interval: 300,
});
const latest = computed(() => practice.value?.turns?.at(-1)),
  retryChoices = computed(() =>
    ((practice.value?.turns || []) as Row[])
      .filter((turn) => Number.isInteger(turn.number) && turn.answer)
      .sort((a, b) => a.feedback.score - b.feedback.score || a.number - b.number)
  ),
  stageText = computed(
    () =>
      (
        ({
          idle: "准备好了，我们就开始",
          preparing: preparation.value,
          speaking: "请先听题，稍后轮到你作答",
          listening: "正在倾听，请慢慢讲清你的思路",
          transcribing: "正在核对你的完整回答…",
          reviewing: "正在整理多维点评反馈，请稍候…",
          paused: "面试已暂停",
          done: "这一场模拟面试已全部完成",
        }) as Row
      )[stage.value] || "",
  );
async function initialize() {
  const version = ++viewVersion;
  viewRequest?.abort();
  controller?.abort();
  stopMedia();
  const request = (viewRequest = new AbortController());
  practice.value = undefined;
  answer.value = feedbackText.value = error.value = "";
  seconds.value = 0;
  busy.value = paused.value = false;
  retryOpen.value = retryStarting.value = false;
  retryError.value = "";
  stage.value = "idle";
  voice.value =
    route.query.mode === "voice" ||
    (route.query.mode !== "text" &&
      sessionStorage.getItem(modeKey.value) === "voice");
  sessionStorage.setItem(modeKey.value, voice.value ? "voice" : "text");
  try {
    const [p, info] = await Promise.all([
      api("/interview-sessions/" + id.value, "GET", undefined, request.signal),
      api(
        "/interview-sessions/options",
        "GET",
        undefined,
        request.signal,
      ).catch((e) => {
        if (active && version === viewVersion && !request.signal.aborted)
          notify(e);
        return {};
      }),
    ]);
    if (!active || version !== viewVersion) return;
    practice.value = p;
    options.value = info;
    if (p.status !== "active") stage.value = "done";
    else if (voice.value) await speakQuestion();
  } catch (e) {
    if (active && version === viewVersion && !request.signal.aborted)
      error.value = (e as Error).message;
  }
}
function stopMedia() {
  ++sequence;
  capture.cancel();
  speaker.cancel();
  window.speechSynthesis?.cancel();
  live.cancel();
  transcription?.abort();
  clearInterval(clock);
  level.value = 0;
}
async function listen() {
  if (!active || paused.value) return;
  const seq = sequence;
  captions.value = "";
  seconds.value = 0;
  try {
    await capture.start(
      (frame, rate) => live.push(frame),
      () => {
        if (active && seq === sequence) void finishAnswer();
      },
      (value) => (level.value = value),
    );
    if (!active || paused.value || seq !== sequence) {
      capture.cancel();
      return;
    }
    stage.value = "listening";
    clock = setInterval(() => seconds.value++, 1000);
    if (options.value.live_asr?.enabled) {
      try {
        const t = await api(
          `/interview-sessions/${id.value}/live-ticket`,
          "POST",
          {
            version: practice.value!.version,
          },
          viewRequest?.signal,
        );
        if (seq === sequence && stage.value === "listening")
          live.start(t.path, capture.sampleRate);
      } catch {
        if (active && seq === sequence)
          captionState.value = "实时字幕暂不可用，结束后仍可完整转写";
      }
    }
  } catch (e) {
    if (active && seq === sequence) {
      capture.cancel();
      stage.value = "idle";
      error.value = ["NotAllowedError", "PermissionDeniedError"].includes(
        (e as Error).name,
      )
        ? "请在浏览器中允许麦克风权限"
        : (e as Error).message;
    }
  }
}
async function speakQuestion() {
  if (!active || !practice.value?.question || busy.value) return;
  paused.value = false;
  stopMedia();
  const seq = sequence;
  stage.value = "preparing";
  preparation.value = "正在准备扬声器…";
  error.value = "";
  try {
    await speaker.unlock();
    if (!active || seq !== sequence) return;
    preparation.value = "正在连接语音服务…";
    const text = practice.value.question.text;
    const t = await api(
      `/interview-sessions/${id.value}/speech-ticket`,
      "POST",
      {
        text,
        voice: session.user?.tts_voice || null,
      },
      viewRequest?.signal,
    );
    if (seq !== sequence || !active) return;
    preparation.value =
      options.value.tts?.provider === "qwen"
        ? "正在准备本地模型与题目音频…"
        : "正在生成题目语音…";
    const completed = await speaker.speak(t.path, text, () => {
      if (active && seq === sequence) stage.value = "speaking";
    });
    if (completed && seq === sequence && !paused.value) await listen();
  } catch (e) {
    if (active && seq === sequence) {
      speaker.cancel();
      stage.value = "idle";
      error.value = (e as Error).message;
    }
  }
}
async function finishAnswer() {
  if (stage.value !== "listening") return;
  const seq = sequence;
  clearInterval(clock);
  live.finish();
  stage.value = "transcribing";
  transcription = new AbortController();
  try {
    const blob = capture.stop(),
      form = new FormData();
    form.append("file", blob, "answer.wav");
    const r = await api(
      `/interview-sessions/${id.value}/transcribe`,
      "POST",
      form,
      transcription.signal,
    );
    if (!active || seq !== sequence) return;
    answer.value = r.text;
    if (!answer.value.trim()) throw Error("没有识别到有效回答，请再试一次");
    stage.value = "idle";
    await submit();
  } catch (e) {
    if (active && seq === sequence) {
      error.value = (e as Error).message;
      stage.value = "idle";
    }
  }
}
async function submit() {
  if (
    !practice.value ||
    !active ||
    !answer.value.trim() ||
    busy.value ||
    stage.value === "transcribing"
  )
    return;
  busy.value = true;
  stage.value = "reviewing";
  error.value = "";
  feedbackText.value = "";
  const request = (controller = new AbortController());
  const view = viewVersion,
    sessionId = id.value;
  const version = practice.value!.version,
    key = `jmzs.answer.${sessionId}.${version}`,
    requestId = sessionStorage.getItem(key) || crypto.randomUUID();
  sessionStorage.setItem(key, requestId);
  try {
    await stream(
      `/interview-sessions/${sessionId}/answers/stream`,
      { request_id: requestId, version, answer: answer.value },
      (e) => {
        if (!active || view !== viewVersion) return;
        if (e.type === "feedback") feedbackText.value = e.text;
        if (e.type === "result") {
          practice.value = e.practice;
          feedbackText.value = "";
          answer.value = "";
          sessionStorage.removeItem(key);
        }
      },
      request.signal,
    );
    if (!active || view !== viewVersion) return;
    stage.value =
      practice.value?.status === "active"
        ? paused.value
          ? "paused"
          : "idle"
        : "done";
  } catch (e) {
    if (active && view === viewVersion && (e as Error).name !== "AbortError") {
      error.value = (e as Error).message;
      stage.value = "idle";
    }
  } finally {
    if (active && view === viewVersion) busy.value = false;
  }
}
function pause() {
  paused.value = !paused.value;
  if (paused.value) {
    stopMedia();
    stage.value = busy.value ? "reviewing" : "paused";
  } else if (!busy.value) void speakQuestion();
}
function chooseRetry() {
  retryQuestion.value = retryChoices.value[0]?.number;
  retryError.value = "";
  retryOpen.value = true;
}
async function startRetry(mode: "text" | "voice") {
  if (!practice.value?.report || !retryQuestion.value || retryStarting.value) return;
  const view = viewVersion;
  const key = `jmzs.question-retry.${session.user?.id}.${id.value}.${retryQuestion.value}`;
  const requestId = sessionStorage.getItem(key) || crypto.randomUUID();
  sessionStorage.setItem(key, requestId);
  retryStarting.value = true;
  retryError.value = "";
  if (mode === "voice") void speaker.unlock().catch(() => {});
  try {
    const retry = await api(`/interview-sessions/${id.value}/retry-question`, "POST", {
      request_id: requestId,
      question_number: retryQuestion.value,
    }, viewRequest?.signal);
    if (!active || view !== viewVersion) return;
    const failure = await router.push({ path: `/interview/${retry.id}`, query: { mode } });
    if (!failure) sessionStorage.removeItem(key);
  } catch (e) {
    if (active && view === viewVersion) retryError.value = (e as Error).message;
  } finally {
    if (active && view === viewVersion) retryStarting.value = false;
  }
}
async function finish() {
  if (finishing.value) return;
  finishing.value = true;
  stopMedia();
  const view = viewVersion;
  try {
    const result = await api(
      `/interview-sessions/${id.value}/finish`,
      "POST",
      undefined,
      viewRequest?.signal,
    );
    if (!active || view !== viewVersion) return;
    practice.value = result;
    stage.value = "done";
    finishOpen.value = false;
  } catch (e) {
    if (active && view === viewVersion) notify(e);
  } finally {
    finishing.value = false;
  }
}
watch(
  [id, () => route.query.mode, () => session.user?.id],
  () => void initialize(),
  { immediate: true, flush: "sync" },
);
watch(
  [id, () => voice.value && !paused.value && practice.value?.status === "active" && options.value.tts?.provider === "qwen"],
  ([sessionId, keepWarm], _, onCleanup) => {
    if (!keepWarm) return;
    const request = new AbortController();
    const timer = setInterval(() => {
      void api(`/interview-sessions/${sessionId}/voice-keepalive`, "POST", undefined, request.signal).catch(() => {});
    }, 30_000);
    onCleanup(() => {
      clearInterval(timer);
      request.abort();
    });
  },
);
onBeforeUnmount(() => {
  active = false;
  ++viewVersion;
  viewRequest?.abort();
  stopMedia();
  controller?.abort();
  speaker.close();
});
</script>
<template>
  <section class="page interview-page">
    <div class="row spread wrap">
      <RouterLink class="button" to="/career/interview"
        ><Icon name="left" />返回面试准备</RouterLink
      ><button
        v-if="practice?.status === 'active'"
        class="button danger"
        :disabled="busy"
        @click="finishOpen = true"
      >
        提前结束并查看总结
      </button>
    </div>
    <div v-if="!practice" class="empty mt-lg">
      <span v-if="!error" class="spinner" />{{ error || "正在准备面试环境…" }}
    </div>
    <template v-else
      ><header class="interview-heading">
        <span class="eyebrow">{{
          practice.retry ? "面试弱项复练" : voice ? "实时语音模拟面试" : "结构化文字模拟面试"
        }}</span>
        <h1>{{ practice.title }}</h1>
        <div class="row spread">
          <span class="muted"
            >当前进度：已完成 {{ practice.answered_count }} /
            {{ practice.question_count }} 题</span
          ><span v-if="practice.question" class="badge active">{{
            practice.question.type
          }}</span>
        </div>
        <progress
          :value="practice.answered_count"
          :max="practice.question_count"
        />
      </header>
      <div v-if="error" class="error" role="alert">{{ error }}</div>
      <template v-if="practice.question"
        ><section class="question-stage">
          <div
            v-if="voice"
            class="interviewer-avatar"
            :class="{
              speaking: stage === 'speaking',
              listening: stage === 'listening',
            }"
          >
            <Icon name="mic" :size="34" /><span />
          </div>
          <div class="grow">
            <span class="eyebrow"
              >AI 面试官 · 第 {{ practice.retry?.question_number ?? practice.question.number }} 题</span
            >
            <h2>{{ practice.question.text }}</h2>
          </div>
        </section>
        <section v-if="voice" class="voice-stage">
          <div class="voice-state" aria-live="polite">
            <span
              v-if="['preparing', 'transcribing', 'reviewing'].includes(stage)"
              class="spinner"
            /><span class="status-dot" v-else />{{ stageText }}
          </div>
          <AudioWaveform v-if="stage === 'listening'" :level="level" />
          <p v-if="captions" class="live-caption">{{ captions }}</p>
          <small v-if="captionState" class="muted">{{ captionState }}</small>
          <div class="voice-controls">
            <button class="button" :disabled="busy" @click="pause">
              <Icon :name="paused ? 'play' : 'pause'" />{{
                paused ? "继续面试" : "暂停面试"
              }}</button
            ><button
              v-if="stage === 'listening'"
              class="primary"
              @click="finishAnswer"
            >
              <Icon name="check" />回答完毕，提交点评</button
            ><button
              v-else-if="stage === 'preparing'"
              class="primary"
              :disabled="preparation !== '正在准备扬声器…'"
              @click="speaker.unlock()"
            >
              <span v-if="preparation !== '正在准备扬声器…'" class="spinner" />
              {{
                preparation === "正在准备扬声器…"
                  ? "启用扬声器声音"
                  : "正在准备题目音频…"
              }}</button
            ><button
              v-else
              class="primary"
              :disabled="
                busy ||
                ['preparing', 'speaking', 'transcribing'].includes(stage)
              "
              @click="speakQuestion"
            >
              <Icon name="play" />{{ latest ? "听下一题" : "开始听题" }}</button
            ><span class="muted timer"
              >{{
                Math.floor(seconds / 60)
                  .toString()
                  .padStart(2, "0")
              }}:{{ (seconds % 60).toString().padStart(2, "0") }}</span
            >
          </div>
          <button class="text-button" :disabled="busy" @click="speakQuestion">
            重播当前题目语音
          </button>
        </section>
        <form v-if="!voice" class="answer-form" @submit.prevent="submit">
          <label
            >你的回答<textarea
              v-model="answer"
              required
              maxlength="4000"
              rows="8"
              placeholder="结合真实项目或实习经历，按背景（Situation）、任务（Task）、行动（Action）与结果（Result）清晰作答…"
              :disabled="busy"
            />
          </label>
          <div class="row spread">
            <small class="muted">{{ answer.length }} / 4000 字</small
            ><button class="primary" :disabled="busy || !answer.trim()">
              {{ busy ? "正在整理反馈…" : "提交回答并获取点评" }}
            </button>
          </div>
        </form>
        <details v-else class="plain-details">
          <summary>改用文字补充或修正回答</summary>
          <form @submit.prevent="submit" class="mt-sm">
            <textarea
              v-model="answer"
              maxlength="4000"
              rows="5"
              placeholder="在这里直接输入或修改你的回答文本…"
            />
            <div class="row end">
              <button class="button" :disabled="busy || !answer.trim()">
                提交文字回答
              </button>
            </div>
          </form>
        </details></template
      >
      <section v-if="feedbackText" class="feedback">
        <span class="eyebrow">实时生成中</span>
        <h3>本题点评反馈</h3>
        <Markdown :text="feedbackText" :streaming="busy" />
      </section>
      <section v-else-if="latest && !practice.retry" class="feedback">
        <div class="feedback-heading">
          <div class="mini-score big">
            {{ latest.feedback.score }}<small>/ 100</small>
          </div>
          <div>
            <span class="eyebrow"
              >第 {{ practice.answered_count }} 题综合点评</span
            >
            <p>{{ latest.feedback.comment }}</p>
          </div>
        </div>
        <div class="score-bars">
          <div
            v-for="[key, label] in [
              ['accuracy', '内容准确性'],
              ['clarity', '表达清晰度'],
              ['structure', '逻辑结构性'],
            ]"
            :key="key"
          >
            <div class="row spread">
              <span>{{ label }}</span><strong
                >{{ latest.feedback[key] }} 分</strong
              >
            </div>
            <SpringProgress :value="latest.feedback[key]" :max="100" />
          </div>
        </div>
        <div class="two-col mb-lg">
          <div class="feedback-subcard">
            <h3>亮点与优势</h3>
            <ul>
              <li v-for="s in latest.feedback.strengths" :key="s">{{ s }}</li>
            </ul>
          </div>
          <div class="feedback-subcard">
            <h3>下一次可以这样改进</h3>
            <ul>
              <li v-for="s in latest.feedback.improvements" :key="s">
                {{ s }}
              </li>
            </ul>
          </div>
        </div>
        <h3>高分参考表达</h3>
        <Markdown :text="latest.feedback.example_answer" />
      </section>
      <InterviewRetryComparison
        v-if="practice.retry_comparison"
        :question="practice.retry_comparison.question"
        :before="practice.retry_comparison.before_answer"
        :after="practice.retry_comparison.after_answer"
        :points="practice.retry_comparison.points"
      />
      <div v-if="practice.report && practice.retry" class="row end mt-lg">
        <p v-if="!practice.retry_comparison" class="muted">本次复练尚未提交回答。</p>
        <RouterLink class="button" :to="'/interview/' + practice.retry.session_id">返回原场面试报告</RouterLink>
      </div>
      <section v-else-if="practice.report" class="setup-card">
        <span class="eyebrow">本次面试总结报告</span>
        <div class="score-hero">
          <span class="score">{{ practice.report.score ?? "—" }}</span>
          <div>
            <h2>每次练习，都比上一次更从容。</h2>
            <p>
              共完成 {{ practice.report.answered }} /
              {{ practice.report.total }} 题深度作答
            </p>
          </div>
        </div>
        <h3>核心提升建议</h3>
        <ul>
          <li v-for="s in practice.report.improvements" :key="s">{{ s }}</li>
        </ul>
        <h3 class="mt-lg">逐题回顾</h3>
        <details
          v-for="(t, i) in practice.turns"
          :key="i"
          class="plain-details"
        >
          <summary>
            第 {{ Number(i) + 1 }} 题 · 得分 {{ t.feedback.score }} 分
          </summary>
          <Markdown
            :text="t.feedback.comment + '\n\n' + t.feedback.example_answer"
          />
        </details>
        <div class="row end wrap mt-lg">
          <button v-if="retryChoices.length" class="primary" type="button" @click="chooseRetry">
            针对弱项继续练
          </button>
          <RouterLink
            class="button"
            :to="{
              path: '/chat',
              query: { skill: 'interview-retrospective', context: practice.id },
            }"
          >
            去对话复盘本次面试
          </RouterLink>
          <button class="button" @click="router.push('/career/interview')">
            开始下一场面试
          </button>
        </div>
      </section></template
    >
    <Modal
      :open="retryOpen"
      title="针对弱项继续练"
      @close="!retryStarting && (retryOpen = false)"
    >
      <fieldset class="retry-choices" :disabled="retryStarting">
        <legend>选择一道题重答</legend>
        <label v-for="turn in retryChoices" :key="turn.number" class="retry-choice">
          <input v-model="retryQuestion" type="radio" name="retry-question" :value="turn.number" />
          <span>
            <small class="muted">第 {{ turn.number }} 题 · 上次 {{ turn.feedback.score }} 分</small>
            <span>{{ turn.question }}</span>
          </span>
        </label>
      </fieldset>
      <p v-if="retryError" class="error" role="alert">{{ retryError }}</p>
      <div class="row end wrap modal-actions">
        <button type="button" class="button" :disabled="retryStarting || !retryQuestion" @click="startRetry('text')">
          文字复练
        </button>
        <button type="button" class="primary" :disabled="retryStarting || !retryQuestion" @click="startRetry('voice')">
          语音复练
        </button>
      </div>
    </Modal>
    <Modal
      :open="finishOpen"
      title="提前结束模拟面试"
      @close="!finishing && (finishOpen = false)"
    >
      <p>确定提前结束本次模拟面试并生成综合总结报告？已作答题目将一并纳入评价。</p>
      <div class="row wrap modal-actions">
        <button type="button" class="button" :disabled="finishing" @click="finishOpen = false">
          继续作答
        </button>
        <button type="button" class="button danger-primary" :disabled="finishing" @click="finish">
          {{ finishing ? "正在总结…" : "结束并查看总结" }}
        </button>
      </div>
    </Modal>
  </section>
</template>

<style scoped>
.retry-choices {
  border: 0;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 0.5rem;
  max-height: 50vh;
  overflow: auto;
}

.retry-choice {
  display: flex;
  align-items: flex-start;
  gap: 0.65rem;
  padding: 0.75rem;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  cursor: pointer;
}

.retry-choice span,
.retry-choice small {
  display: block;
}
</style>
