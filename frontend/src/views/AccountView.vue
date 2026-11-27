<script setup lang="ts">
import { computed, ref, onMounted, onBeforeUnmount } from "vue";
import { useRouter } from "vue-router";
import {
  session,
  notify,
  refreshUser,
  logout,
  setTheme,
} from "../composables/session";
import { api, qs, request } from "../lib/api";
import { Speaker } from "../lib/audio";
import {
  chatSpeechRates,
  getChatSpeechRate,
  setChatSpeechRate,
} from "../lib/speech-preferences";
import type { Row } from "../lib/types";
import { date, statusName } from "../lib/format";
import Icon from "../components/Icon.vue";
import LargeTitle from "../components/LargeTitle.vue";
import Modal from "../components/Modal.vue";
import ChoiceField from "../components/ChoiceField.vue";
const router = useRouter(),
  entries = ref<Row>({ items: [] }),
  offset = ref(0),
  busy = ref(false),
  rulesOpen = ref(false),
  options = ref<Row>({}),
  usage = ref<Row>({}),
  adminOpen = ref(false),
  users = ref<Row>({ items: [] }),
  userQuery = ref(""),
  userOffset = ref(0),
  target = ref<Row>(),
  points = ref(10),
  reason = ref(""),
  grantId = ref(""),
  savingVoice = ref(""),
  ledgerOpen = ref(false),
  voiceLoading = ref(false);
const voiceChoices = computed(() =>
  (options.value.tts?.voices ?? []).map((v: Row | string) =>
    typeof v === "string"
      ? { value: v, label: v }
      : {
          value: v.id || v.voice,
          label: v.name || v.label || v.title || v.id || v.voice,
        },
  ),
);
const themeOptions = [
  { value: "system", label: "跟随系统" },
  { value: "light", label: "浅色模式" },
  { value: "dark", label: "深色模式" },
];
const speechRateIndex = ref(chatSpeechRates.indexOf(getChatSpeechRate()));
function changeSpeechRate(event: Event) {
  speechRateIndex.value = (event.target as HTMLInputElement).valueAsNumber;
  setChatSpeechRate(chatSpeechRates[speechRateIndex.value]);
}
const currentVoice = computed(() => {
  const saved = savingVoice.value || session.user?.tts_voice || "";
  return voiceChoices.value.some(
    (choice: { value: string }) => choice.value === saved,
  ) ? saved : options.value.tts?.default_voice || "";
});
const previewSpeaker = new Speaker();
let previewRun: symbol | undefined;
let loadingTimer: number | undefined;
/** Cold-starting the TTS model can take a while; a full-screen curtain tells
    users why nothing is audible yet. Delayed so warm switches never flash. */
function clearVoiceLoading() {
  window.clearTimeout(loadingTimer);
  voiceLoading.value = false;
}
function stopPreview() {
  previewRun = undefined;
  clearVoiceLoading();
  previewSpeaker.close();
}
/** Preview runs automatically after a voice change — no manual button. */
async function playPreview(voice: string) {
  stopPreview();
  const run = (previewRun = Symbol());
  loadingTimer = window.setTimeout(() => {
    if (previewRun === run) voiceLoading.value = true;
  }, 300);
  try {
    await previewSpeaker.play(
      (signal) => request("/interview-sessions/voice-preview", {
        method: "POST",
        headers: { Accept: "application/x-ndjson" },
        body: JSON.stringify({ voice }),
        signal,
      }),
      // Audio actually starts ⇒ the model is warm; drop the curtain.
      () => {
        if (previewRun === run) clearVoiceLoading();
      },
    );
  } catch (e) {
    if (previewRun === run) notify(e);
  } finally {
    if (previewRun === run) {
      clearVoiceLoading();
      previewRun = undefined;
    }
  }
}
onBeforeUnmount(stopPreview);
function openLedger() {
  ledgerOpen.value = true;
  offset.value = 0;
  void load();
}
const entryName: any = {
  initial: "注册赠送",
  checkin: "每日签到",
  usage: "模型使用",
  admin_grant: "管理员发放",
};
async function load() {
  try {
    await refreshUser();
    entries.value = await api(
      "/credits/entries" + qs({ offset: offset.value, limit: 20 }),
    );
    usage.value = await api("/auth/usage");
  } catch (e) {
    notify(e);
  }
}
async function checkin() {
  busy.value = true;
  try {
    await api("/credits/check-in", "POST");
    await load();
    notify("签到成功，积分已到账");
  } catch (e) {
    notify(e);
  } finally {
    busy.value = false;
  }
}
async function voice(value: string) {
  if (savingVoice.value) return;
  stopPreview();
  savingVoice.value = value;
  try {
    const r = await api("/auth/me/voice", "PUT", {
      voice: value,
    });
    if (session.user) session.user.tts_voice = r.tts_voice;
    notify("面试音色已保存");
    void playPreview(value);
  } catch (e) {
    notify(e);
  } finally {
    savingVoice.value = "";
  }
}
async function loadUsers() {
  try {
    users.value = await api(
      "/credits/admin/users" +
        qs({ query: userQuery.value, offset: userOffset.value, limit: 20 }),
    );
  } catch (e) {
    notify(e);
  }
}
async function grant() {
  if (!target.value) return;
  busy.value = true;
  grantId.value ||= crypto.randomUUID();
  try {
    await api(`/credits/admin/users/${target.value.id}/grants`, "POST", {
      request_id: grantId.value,
      points: points.value,
      reason: reason.value,
    });
    grantId.value = "";
    target.value = undefined;
    await loadUsers();
    await load();
    notify("积分已发放");
  } catch (e) {
    notify(e);
  } finally {
    busy.value = false;
  }
}
async function exit() {
  try {
    await logout();
    await router.replace("/login");
  } catch (e) {
    notify(e);
  }
}
onMounted(() => {
  void load();
  // Warm every voice preview in the background so switching voices is instant.
  void api("/interview-sessions/voice-preview/warm", "POST").catch(() => {});
  void api("/interview-sessions/options")
    .then((r) => (options.value = r))
    .catch(notify);
});
</script>
<template>
  <section class="page account-page">
    <LargeTitle title="我的账户">
      <div class="account-layout">
        <aside class="account-side">
          <header class="account-identity">
            <div class="avatar large" aria-hidden="true">
              {{ session.user?.username.slice(0, 1).toUpperCase() }}
            </div>
            <div class="grow">
              <h2>{{ session.user?.username }}</h2>
              <span class="account-role">{{
                session.user?.is_admin ? "管理员" : "个人账户"
              }}</span>
            </div>
          </header>
          <section class="account-summary" aria-labelledby="account-balance-label">
            <div class="account-wallet-top">
              <div class="grow">
                <h3 id="account-balance-label" class="account-label">可用积分</h3>
                <div class="account-balance">
                  {{ Number(session.wallet.available || 0).toFixed(3) }}
                </div>
              </div>
              <span class="account-icon account-wallet-icon"><Icon name="wallet" :size="21" /></span>
            </div>
            <div class="account-reserved">
              <span>冻结 / 待结算</span>
              <strong>{{ Number(session.wallet.reserved || 0).toFixed(3) }} 积分</strong>
            </div>
            <button
              class="primary account-checkin"
              :class="{ 'account-checked-in': session.wallet.checked_in_today }"
              :disabled="busy || session.wallet.checked_in_today"
              @click="checkin"
            >
              <Icon name="check" :size="17" />
              {{
                session.wallet.checked_in_today
                  ? "今日已签到"
                  : `每日签到 +${session.wallet.rules?.daily_checkin_points || 10}`
              }}
            </button>
            <div class="account-wallet-links">
              <button class="text-button" @click="openLedger">收支明细</button>
              <button class="text-button" @click="rulesOpen = true">积分规则</button>
            </div>
          </section>
          <section
            v-if="usage.generation_daily || usage.generation_minute"
            class="account-group"
            aria-labelledby="account-quota-label"
          >
            <h3 id="account-quota-label" class="account-group-title">生成额度</h3>
            <div class="account-quota">
              <div
                v-for="(u, label) in {
                  今日生成: usage.generation_daily,
                  每分钟生成: usage.generation_minute,
                }"
                :key="label"
                class="account-quota-item"
              >
                <div class="row spread">
                  <span>{{ label }}</span>
                  <strong>{{ u?.used || 0 }} / {{ u?.limit || 0 }}</strong>
                </div>
                <progress :aria-label="label" :value="u?.used || 0" :max="u?.limit || 1" />
              </div>
            </div>
          </section>
          <p v-else-if="usage.is_admin" class="account-hint account-quota-admin">
            管理员账户免生成频次限制
          </p>
        </aside>

        <div class="account-main">
          <section class="account-group" aria-labelledby="account-preferences-label">
            <h3 id="account-preferences-label" class="account-group-title">偏好设置</h3>
            <div class="account-rows">
              <div class="account-preference">
                <div class="account-row-label">
                  <span class="account-icon"><Icon name="sun" :size="18" /></span>
                  <strong>界面外观</strong>
                </div>
                <ChoiceField
                  class="account-select"
                  :model-value="session.theme"
                  label="界面外观"
                  hide-label
                  variant="select"
                  :options="themeOptions"
                  @change="setTheme"
                />
              </div>
              <div v-if="voiceChoices.length" class="account-preference">
                <div class="account-row-label">
                  <span class="account-icon"><Icon name="mic" :size="18" /></span>
                  <strong>AI 面试官音色</strong>
                </div>
                <ChoiceField
                  class="account-select"
                  :model-value="currentVoice"
                  label="AI 面试官音色"
                  hide-label
                  variant="select"
                  :options="voiceChoices"
                  :disabled="!!savingVoice"
                  @change="voice"
                />
              </div>
              <div class="account-preference">
                <label class="account-row-label" for="chat-speech-rate">
                  <span class="account-icon"><Icon name="volume" :size="18" /></span>
                  <strong>对话朗读语速</strong>
                </label>
                <div class="account-speech-rate">
                  <input
                    id="chat-speech-rate"
                    type="range"
                    min="0"
                    :max="chatSpeechRates.length - 1"
                    step="1"
                    :value="speechRateIndex"
                    :aria-valuetext="`${chatSpeechRates[speechRateIndex]} 倍速`"
                    @input="changeSpeechRate"
                  />
                  <div class="account-speech-ticks" aria-hidden="true">
                    <span
                      v-for="(rate, index) in chatSpeechRates"
                      :key="rate"
                      :class="{ selected: index === speechRateIndex }"
                    >{{ rate }}×</span>
                  </div>
                </div>
              </div>
            </div>
          </section>

          <section class="account-group" aria-labelledby="account-tools-label">
            <h3 id="account-tools-label" class="account-group-title">账户与记录</h3>
            <div class="account-rows">
              <RouterLink to="/executions" class="account-action">
                <span class="account-icon"><Icon name="chart" :size="18" /></span>
                <span class="account-action-copy grow">
                  <strong>执行记录</strong>
                  <small>匹配、题库、学习计划和模拟面试的进度与结果</small>
                </span>
                <Icon name="right" :size="16" class="account-chevron" />
              </RouterLink>
              <button
                v-if="session.user?.is_admin"
                class="account-action"
                @click="
                  adminOpen = true;
                  void loadUsers();
                "
              >
                <span class="account-icon"><Icon name="settings" :size="18" /></span>
                <strong class="grow">积分发放管理</strong>
                <Icon name="right" :size="16" class="account-chevron" />
              </button>
              <button class="account-action account-sign-out" @click="exit">
                <span class="account-icon"><Icon name="logout" :size="18" /></span>
                <strong>退出登录</strong>
              </button>
            </div>
          </section>
        </div>
      </div>
    </LargeTitle>
    <Transition name="voice-curtain">
      <div
        v-if="voiceLoading"
        class="voice-curtain"
        role="status"
        aria-live="polite"
      >
        <div class="voice-curtain-card">
          <div class="voice-bars" aria-hidden="true">
            <span /><span /><span /><span /><span />
          </div>
          <strong>正在准备音色…</strong>
          <small>首次切换需要加载语音模型，加载完会自动播放</small>
        </div>
      </div>
    </Transition>
    <Modal
      :open="rulesOpen"
      title="积分计算与结算规则"
      @close="rulesOpen = false"
      ><div class="rule-grid">
        <div>
          <strong>{{
            session.wallet.rules?.initial_points || 100
          }}</strong><span>新用户初始积分</span>
        </div>
        <div>
          <strong>{{
            session.wallet.rules?.daily_checkin_points || 10
          }}</strong><span>每日签到奖励</span>
        </div>
        <div>
          <strong>{{
            session.wallet.rules?.points_per_1000_tokens || 1
          }}</strong><span>每千 Token 消耗积分</span>
        </div>
      </div>
      <p class="muted">
        输入与输出 Token
        按实际用量累计结算，包含生成过程中发生的模型调用。管理员评测免应用积分，模型服务
        API 仍按实际用量计费。
      </p></Modal
    >
    <Modal
      :open="ledgerOpen"
      wide
      title="积分流水明细"
      @close="ledgerOpen = false"
    >
      <div class="row spread ledger-toolbar">
        <span class="account-hint">第 {{ offset / 20 + 1 }} 页</span>
      </div>
      <div class="ledger">
        <article v-for="e in entries.items" :key="e.id" class="ledger-row">
          <div>
            <strong>{{ entryName[e.kind] || e.kind }}</strong><small
              >{{ e.note || e.operation }} · {{ date(e.created_at) }} ·
              {{ statusName(e.status) }}</small
            >
          </div>
          <strong :class="e.kind === 'usage' ? 'muted' : 'positive'"
            >{{ e.kind === "usage" ? "-" : "+"
            }}{{ Math.abs(e.points || 0).toFixed(3) }}</strong
          >
        </article>
        <p v-if="!entries.items.length" class="empty compact">
          暂时没有积分记录
        </p>
      </div>
      <div class="pagination" v-if="offset > 0 || entries.has_more">
        <button
          class="button"
          :disabled="!offset"
          @click="
            offset -= 20;
            void load();
          "
        >
          上一页</button
        ><button
          class="button"
          :disabled="!entries.has_more"
          @click="
            offset += 20;
            void load();
          "
        >
          下一页
        </button>
      </div>
    </Modal>
    <Modal :open="adminOpen" title="积分发放管理" @close="adminOpen = false"
      ><form
        class="row"
        @submit.prevent="
          userOffset = 0;
          void loadUsers();
        "
      >
        <input
          v-model="userQuery"
          placeholder="搜索用户名…"
          maxlength="32"
        /><button class="button">查找</button>
      </form>
      <div class="ledger mt-md">
        <article v-for="u in users.items" :key="u.id" class="ledger-row">
          <div>
            <strong>{{ u.username }}</strong><small
              >当前可用 {{ u.available.toFixed(3) }} 积分</small
            >
          </div>
          <button
            class="button"
            @click="
              target = u;
              grantId = '';
              reason = '';
            "
          >
            发放积分
          </button>
        </article>
      </div>
      <div class="pagination" v-if="userOffset > 0 || users.has_more">
        <button
          class="button"
          :disabled="userOffset === 0"
          @click="
            userOffset -= 20;
            void loadUsers();
          "
        >
          上一页</button
        ><button
          class="button"
          :disabled="!users.has_more"
          @click="
            userOffset += 20;
            void loadUsers();
          "
        >
          下一页
        </button>
      </div>
      <form v-if="target" class="setup-card" @submit.prevent="grant">
        <h3>为 {{ target.username }} 发放积分</h3>
        <label
          >积分数量<input
            v-model.number="points"
            type="number"
            min="0.001"
            max="100000"
            step="0.001"
            required /></label
        ><label
          >发放原因<input
            v-model="reason"
            minlength="2"
            maxlength="200"
            placeholder="例如：活动奖励 / 测试补贴"
            required /></label
        ><button class="primary" :disabled="busy">
          {{ busy ? "正在发放…" : "确认发放" }}
        </button>
      </form></Modal
    >
  </section>
</template>
