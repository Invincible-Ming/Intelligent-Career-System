<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { useRouter, useRoute } from "vue-router";
import Icon from "../components/Icon.vue";
import { login, session } from "../composables/session";
import { api, ApiError } from "../lib/api";
const route = useRoute();
const router = useRouter(),
  username = ref(""),
  password = ref(""),
  registering = ref(false),
  busy = ref(false),
  error = ref("");
const normalizedUsername = computed(() =>
  /^[A-Za-z0-9_]{3,32}$/.test(username.value)
    ? username.value.toLowerCase()
    : "",
);
type Availability = "idle" | "checking" | "available" | "taken" | "unavailable";
const availability = ref<Availability>("idle");
const availabilityMessage: Record<Availability, string> = {
  idle: "3–32 位字母、数字或下划线",
  checking: "正在检查用户名…",
  available: "用户名可用",
  taken: "该用户名已被占用",
  unavailable: "暂时无法检查，提交时会验证用户名",
};
let usernameRequest: AbortController | undefined;

watch(
  [registering, normalizedUsername],
  ([isRegistration, name], _, onCleanup) => {
    availability.value = "idle";
    if (!isRegistration || !name) return;
    const check = (usernameRequest = new AbortController());
    const timer = window.setTimeout(async () => {
      if (check.signal.aborted || busy.value) return;
      availability.value = "checking";
      try {
        const result = await api<{ available: boolean }>(
          "/auth/username-availability",
          "POST",
          { username: name },
          check.signal,
        );
        if (!check.signal.aborted) {
          availability.value = result.available ? "available" : "taken";
        }
      } catch {
        if (!check.signal.aborted) availability.value = "unavailable";
      }
    }, 450);
    onCleanup(() => {
      window.clearTimeout(timer);
      check.abort();
    });
  },
  { flush: "sync" },
);

async function submit() {
  if (busy.value || (registering.value && availability.value === "taken"))
    return;
  usernameRequest?.abort();
  if (availability.value === "checking") availability.value = "idle";
  busy.value = true;
  error.value = "";
  try {
    if (registering.value) {
      try {
        await api("/auth/register", "POST", {
          username: username.value,
          password: password.value,
        });
      } catch (err) {
        if (err instanceof ApiError && err.status === 409) {
          availability.value = "taken";
          return;
        }
        throw err;
      }
    }
    await login(username.value, password.value);
    const next = String(route.query.next || "/chat");
    await router.replace(
      next.startsWith("/") && !next.startsWith("//") ? next : "/chat",
    );
  } catch (e) {
    error.value = (e as Error).message;
  } finally {
    busy.value = false;
  }
}
</script>
<template>
  <section class="login-screen">
    <img class="login-brand" src="/brand/logo-light.png" alt="简面职说" />
    <div class="login-panel">
      <span class="eyebrow">你的下一步，从这里开始</span>
      <h1>{{ registering ? "创建账号" : "欢迎回来。" }}</h1>
      <p class="muted">简历怎么写，面试怎么说。</p>
      <div class="login-features">
        <span class="badge ready">岗位匹配分析</span>
        <span class="badge ready">语音模拟面试</span>
        <span class="badge ready">专属学习计划</span>
      </div>
      <form @submit.prevent="submit">
        <div class="login-username">
          <label for="auth-username">用户名</label>
          <input
            id="auth-username"
            v-model="username"
            autocomplete="username"
            required
            :disabled="busy"
            aria-describedby="auth-username-availability"
            :aria-invalid="
              registering && availability === 'taken' ? 'true' : undefined
            "
            minlength="3"
            maxlength="32"
            pattern="[A-Za-z0-9_]+"
            placeholder="输入用户名"
          />
          <p
            id="auth-username-availability"
            class="username-availability"
            :data-status="availability"
            role="status"
          >
            <span
              v-if="availability === 'checking'"
              class="spinner username-availability-spinner"
              aria-hidden="true"
            />
            <Icon
              v-else-if="availability === 'available'"
              name="check"
              :size="14"
            />
            <Icon
              v-else-if="
                availability === 'taken' || availability === 'unavailable'
              "
              name="alert"
              :size="14"
            />
            <span>{{ availabilityMessage[availability] }}</span>
          </p>
        </div>
        <label
          >密码<input
            v-model="password"
            type="password"
            :disabled="busy"
            :autocomplete="registering ? 'new-password' : 'current-password'"
            required
            minlength="12"
            maxlength="128"
            placeholder="请输入至少 12 位安全密码"
        /></label>
        <p v-if="error" class="error" role="alert">{{ error }}</p>
        <button
          class="primary full"
          :disabled="busy || (registering && availability === 'taken')"
        >
          {{ busy ? "请稍候…" : registering ? "注册并登录" : "进入工作台" }}
        </button>
      </form>
      <button
        v-if="session.options.registration_enabled"
        class="text-button full"
        :disabled="busy"
        @click="
          registering = !registering;
          error = '';
        "
      >
        {{ registering ? "已有账号？返回登录" : "还没有账号？立即创建一个" }}
      </button>
    </div>
    <small class="login-footer">简面职说 · 让每一次准备，都更接近机会。</small>
  </section>
</template>
