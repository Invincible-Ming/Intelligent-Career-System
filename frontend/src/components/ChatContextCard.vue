<script setup lang="ts">
import { computed } from "vue";
import type { ResolvedSkillContext } from "../lib/chat_skills";
import type { Row } from "../lib/types";
import Icon from "./Icon.vue";

const props = defineProps<{
  context: ResolvedSkillContext;
  preview?: Row;
  loading?: boolean;
  error?: string;
}>();

defineEmits<{
  dismiss: [];
}>();

const kindLabel = computed(() =>
  props.context.type === "interview"
    ? "已携带模拟面试上下文"
    : props.context.type === "learning"
      ? "已携带学习计划上下文"
      : "已携带岗位匹配上下文",
);

const displayTitle = computed(
  () =>
    props.preview?.title ||
    (props.loading
      ? "正在读取关联资料…"
      : props.context.type === "interview"
        ? "已关联模拟面试记录"
        : props.context.type === "learning"
          ? "已关联学习计划记录"
          : "已关联岗位匹配报告"),
);

const compactMetric = computed(() => {
  if (props.error) return "";
  if (props.preview?.context_type === "match" && props.preview.total_score != null) {
    return `${props.preview.total_score}分`;
  }
  if (props.preview?.context_type === "learning" && props.preview.available_weeks != null) {
    return `${props.preview.available_weeks}周`;
  }
  if (props.preview && props.preview.context_type === "interview") {
    return `${props.preview.answered_count ?? 0}题`;
  }
  return "";
});

const detailItems = computed(() => {
  if (props.error) return [props.error];
  if (props.preview?.context_type === "match") {
    const items = [
      `简历：${props.preview.resume_filename || "未注明"}`,
      `岗位：${props.preview.jd_label || "目标岗位"}`,
    ];
    if (props.preview.total_score != null) {
      items.push(`匹配度 ${props.preview.total_score} 分`);
    }
    if (props.preview.risks?.length || props.preview.suggestions?.length) {
      items.push(
        `含 ${props.preview.risks?.length || 0} 项留意 / ${props.preview.suggestions?.length || 0} 条建议`,
      );
    }
    return items;
  }
  if (props.preview?.context_type === "learning") {
    const items = [`目标：${props.preview.target_role || "目标岗位"}`];
    if (props.preview.available_weeks != null && props.preview.hours_per_week != null) {
      items.push(`节奏 ${props.preview.available_weeks} 周 · 每周 ${props.preview.hours_per_week} 小时`);
    }
    if (props.preview.item_count != null) {
      items.push(`含 ${props.preview.item_count} 个补强模块`);
    }
    return items;
  }
  if (props.preview) {
    return [`已作答 ${props.preview.answered_count ?? 0} 题`];
  }
  return [];
});

const srSummary = computed(() =>
  [kindLabel.value, ...detailItems.value].join(" · "),
);

const fullSummary = computed(() =>
  [kindLabel.value, displayTitle.value, ...detailItems.value].join(" · "),
);
</script>

<template>
  <div
    class="skill-context-card"
    :class="{ 'is-error': !!error }"
    role="status"
    aria-label="已关联上下文"
    :title="fullSummary"
  >
    <Icon
      :name="
        context.type === 'interview'
          ? 'mic'
          : context.type === 'learning'
            ? 'book'
            : 'career'
      "
      :size="13"
      class="skill-context-icon"
    />
    <span class="skill-context-badge">{{ srSummary }}</span>
    <span class="skill-context-title">{{ displayTitle }}</span>
    <span v-if="compactMetric" class="skill-context-score">{{
      compactMetric
    }}</span>
    <span v-if="error" class="skill-context-error">{{ error }}</span>
    <button
      type="button"
      class="chip-close"
      aria-label="取消关联"
      title="取消关联"
      @click="$emit('dismiss')"
    >
      <Icon name="close" :size="12" />
    </button>
  </div>
</template>
