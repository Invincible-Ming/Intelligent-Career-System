<script setup lang="ts">
import { computed } from "vue";
import { useRoute } from "vue-router";
import SpringSegments from "../components/SpringSegments.vue";

const route = useRoute();
const pages = {
  preparation: {
    label: "一站式准备",
    title: "一站式求职准备",
    description:
      "岗位匹配、面试题库与学习计划按顺序执行；需要你确认时会停下来。",
  },
  match: {
    label: "岗位匹配",
    title: "岗位匹配",
    description: "深度比对简历与目标岗位 JD，定位核心优势与补强方向。",
  },
  interview: {
    label: "面试准备",
    title: "面试准备",
    description: "针对目标岗位生成高频考题，开展文字或实时语音模拟对练。",
  },
  learning: {
    label: "学习计划",
    title: "学习计划",
    description: "围绕技能差距定制分阶段提升路线与实践任务。",
  },
};
const current = computed(() => {
  const section = route.path.split("/")[2];
  return Object.hasOwn(pages, section)
    ? (section as keyof typeof pages)
    : "match";
});
</script>

<template>
  <section class="page">
    <header class="page-heading">
      <div>
        <span class="eyebrow">{{
          current === "preparation"
            ? "明确目标，分阶段交付"
            : "每一步，都更有准备"
        }}</span>
        <h1>{{ pages[current].title }}</h1>
        <p class="muted">{{ pages[current].description }}</p>
      </div>
      <SpringSegments
        as="nav"
        class="subnav"
        aria-label="求职导航"
        :selection="current"
      >
        <RouterLink
          v-for="(page, key) in pages"
          :key="key"
          :to="'/career/' + key"
          :class="{ active: current === key }"
          :aria-current="current === key ? 'page' : undefined"
          >{{ page.label }}</RouterLink
        >
      </SpringSegments>
    </header>
    <RouterView />
  </section>
</template>
