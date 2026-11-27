<script setup lang="ts">
import { computed } from "vue";
import { useRoute, useRouter } from "vue-router";
import { session, logout, notify } from "./composables/session";
import { activeModalNoticeHost } from "./composables/modalNotices";
import Icon from "./components/Icon.vue";
import SpringSegments from "./components/SpringSegments.vue";
const route = useRoute(),
  router = useRouter();

const nav = [
  ["/chat", "对话", "chat"],
  ["/knowledge", "资料", "book"],
  ["/career", "求职", "career"],
  ["/account", "我的", "user"],
  ["/evaluation", "评测", "chart"],
];
const activeNav = computed(() => {
  if (route.path.startsWith("/executions")) return "/account";
  if (route.path.startsWith("/interview")) return "/career";
  return nav.find(([path]) => route.path.startsWith(path))?.[0] ?? "";
});
async function exit() {
  try {
    await logout();
    await router.replace("/login");
  } catch (e) {
    notify(e);
  }
}
</script>
<template>
  <div class="app-shell">
    <header v-if="session.user" class="app-header">
      <div class="app-header-inner">
        <RouterLink to="/chat" class="brand"
          ><img src="/brand/logo-light.png" alt="简面职说"
        /></RouterLink>
        <SpringSegments as="nav" :selection="activeNav" aria-label="主导航">
          <RouterLink
            v-for="[path, label, icon] in nav.filter(
              (n) => n[0] !== '/evaluation' || session.user?.is_admin,
            )"
            :key="path"
            :to="path"
            :aria-label="label"
            :class="{ active: activeNav === path }"
            ><Icon :name="icon" /><span>{{ label }}</span></RouterLink
          >
        </SpringSegments>
        <div class="profile-actions">
          <RouterLink to="/account" class="user-pill" aria-label="个人账户">
            <span class="avatar">{{
              session.user.username[0].toUpperCase()
            }}</span>
            <span>{{ session.user.username }}</span>
          </RouterLink>
          <button
            class="icon-button desktop"
            aria-label="退出登录"
            title="退出登录"
            @click="exit"
          >
            <Icon name="logout" />
          </button>
        </div>
      </div>
    </header>
    <main
      :class="['main', { 'chat-main': route.path.startsWith('/chat') }]"
      :key="session.user?.id || 'guest'"
    >
      <RouterView v-slot="{ Component, route: r }">
        <Transition :name="r.path.startsWith('/chat') ? '' : 'page-slide'" mode="out-in">
          <component :is="Component" :key="r.matched[0]?.path ?? r.path" />
        </Transition>
      </RouterView>
    </main>
    <Teleport :to="activeModalNoticeHost ?? 'body'" :disabled="!activeModalNoticeHost">
      <TransitionGroup tag="div" class="toast-stack" role="status" name="toast">
        <div v-for="n in session.notices" :key="n.id" :class="['toast', n.kind]">
          {{ n.text }}
        </div>
      </TransitionGroup>
    </Teleport>
  </div>
</template>
