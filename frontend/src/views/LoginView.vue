<script setup lang="ts">
import { ref } from "vue";
import { useRouter, useRoute } from "vue-router";
import { login, session } from "../composables/session";
import { api } from "../lib/api";
const route = useRoute();
const router = useRouter(),
  username = ref(""),
  password = ref(""),
  registering = ref(false),
  busy = ref(false),
  error = ref("");
async function submit() {
  busy.value = true;
  error.value = "";
  try {
    if (registering.value)
      await api("/auth/register", "POST", {
        username: username.value,
        password: password.value,
      });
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
      <h1>{{ registering ? "一起，找到你的方向。" : "欢迎回来。" }}</h1>
      <p class="muted">简历怎么写，面试怎么说。</p>
      <div class="login-features">
        <span class="badge ready">岗位匹配分析</span>
        <span class="badge ready">语音模拟面试</span>
        <span class="badge ready">专属学习计划</span>
      </div>
      <form @submit.prevent="submit">
        <label
          >用户名<input
            v-model="username"
            autocomplete="username"
            required
            minlength="3"
            maxlength="32"
            pattern="[A-Za-z0-9_]+"
            placeholder="输入 3-32 位字母、数字或下划线" /></label
        ><label
          >密码<input
            v-model="password"
            type="password"
            :autocomplete="registering ? 'new-password' : 'current-password'"
            required
            minlength="12"
            maxlength="128"
            placeholder="请输入至少 12 位安全密码"
        /></label>
        <p v-if="error" class="error" role="alert">{{ error }}</p>
        <button class="primary full" :disabled="busy">
          {{ busy ? "请稍候…" : registering ? "注册并登录" : "进入工作台" }}
        </button>
      </form>
      <button
        v-if="session.options.registration_enabled"
        class="text-button full"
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
