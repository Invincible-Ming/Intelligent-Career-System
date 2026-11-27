<script setup lang="ts">
import type { ResolvedSkillContext } from "../lib/chat_skills";
import type { Row } from "../lib/types";
import Icon from "./Icon.vue";

defineProps<{
  context: ResolvedSkillContext;
  preview?: Row;
  loading?: boolean;
  error?: string;
}>();

defineEmits<{
  dismiss: [];
}>();
</script>

<template>
  <div
    class="skill-context-card"
    role="status"
    aria-label="已关联上下文"
  >
    <div class="skill-context-main">
      <span class="skill-context-badge">
        <Icon
          :name="context.type === 'interview' ? 'mic' : 'career'"
          :size="14"
        />
        {{
          context.type === "interview"
            ? "已携带模拟面试上下文"
            : "已携带岗位匹配上下文"
        }}
      </span>
      <strong class="skill-context-title">
        {{
          preview?.title ||
          (loading
            ? "正在读取关联资料…"
            : context.type === "interview"
              ? "已关联模拟面试记录"
              : "已关联岗位匹配报告")
        }}
      </strong>
      <small v-if="error" class="skill-context-meta error-text">
        {{ error }}
      </small>
      <small v-else-if="preview" class="skill-context-meta">
        <template v-if="preview.context_type === 'match'">
          <span>简历：{{ preview.resume_filename || "未注明" }}</span>
          <span>· 岗位：{{ preview.jd_label || "目标岗位" }}</span>
          <span v-if="preview.total_score != null"
            >· 匹配度 {{ preview.total_score }} 分</span
          >
          <span v-if="preview.risks?.length || preview.suggestions?.length">
            · 含 {{ preview.risks?.length || 0 }} 项留意 /
            {{ preview.suggestions?.length || 0 }} 条建议
          </span>
        </template>
        <template v-else>
          <span>已作答 {{ preview.answered_count ?? 0 }} 题</span>
        </template>
      </small>
    </div>
    <button type="button" class="text-button" @click="$emit('dismiss')">
      取消关联
    </button>
  </div>
</template>
