<script setup lang="ts">
import { computed } from "vue";
import type { Row } from "../lib/types";
import Markdown from "./Markdown.vue";
import SpringProgress from "./SpringProgress.vue";
const props = defineProps<{ report: Row }>();
const labels: Record<string, string> = {
  skill: "技能匹配",
  experience: "项目与经历",
  responsibility: "职责匹配",
  education: "教育背景",
  bonus: "加分项",
  accuracy: "内容准确性",
  clarity: "表达清晰度",
  structure: "逻辑结构",
};
const matchSections = computed(() =>
  (
    [
      ["matched_skills", "已匹配技能", "positive"],
      ["missing_skills", "需要补充", "warning"],
      ["strengths", "你的优势", "positive"],
      ["risks", "需要留意", "warning"],
      ["suggestions", "下一步建议", "accent"],
    ] as const
  ).filter(([key]) => Array.isArray(props.report[key]) && props.report[key].length),
);
</script>
<template>
  <section v-if="report.total_score !== undefined" class="report">
    <div class="score-hero">
      <span class="score">{{ report.total_score }}</span>
      <div>
        <span class="eyebrow">岗位匹配评分 / 100</span>
        <h2>{{ report.match_level }}</h2>
        <p>
          {{ report.job_analysis?.company_name }}
          <template
            v-if="
              report.job_analysis?.company_name &&
              report.job_analysis?.job_title
            "
          >
            ·
          </template>
          {{ report.job_analysis?.job_title }}
        </p>
      </div>
    </div>
    <div v-if="report.scores" class="score-bars">
      <div v-for="(v, k) in report.scores" :key="k">
        <div class="row spread">
          <span>{{ labels[String(k)] || k }}</span
          ><strong>{{ v }}</strong>
        </div>
        <SpringProgress :value="v" :max="100" />
      </div>
    </div>
    <div v-if="matchSections.length" class="two-col">
      <div
        v-for="[key, label, tone] in matchSections"
        :key="key"
        :class="['report-section', tone]"
      >
        <h3>{{ label }}</h3>
        <ul>
          <li v-for="item in report[key]" :key="item">{{ item }}</li>
        </ul>
      </div>
    </div>
    <p
      v-if="report.verification?.summary"
      class="muted mt-md"
    >
      {{ report.verification.summary }}
    </p>
  </section>
  <section v-else-if="report.questions" class="report">
    <h2 class="mb-md">{{ report.job_title }}</h2>
    <details
      v-for="(q, i) in report.questions"
      :key="i"
      class="result-card"
      :open="i === 0"
    >
      <summary class="question-summary">
        <span>{{ Number(i) + 1 }} · {{ q.question }}</span>
        <span v-if="q.question_type" class="badge">{{ q.question_type }}</span>
      </summary>
      <div class="question-detail-body">
        <template
          v-for="[k, label] in [
            ['reference_answer', '参考回答'],
            ['answer_points', '回答要点'],
            ['key_points', '要点'],
            ['evaluation_criteria', '评价标准'],
          ]"
          :key="k"
        >
          <div v-if="q[k]" class="question-detail-block">
            <h4>{{ label }}</h4>
            <ul v-if="Array.isArray(q[k])">
              <li v-for="p in q[k]" :key="p">{{ p }}</li>
            </ul>
            <Markdown v-else :text="String(q[k])" />
          </div>
        </template>
      </div>
    </details>
  </section>
  <section v-else-if="report.items" class="report">
    <h2 class="mb-sm">{{ report.target_role }}</h2>
    <Markdown v-if="report.summary" :text="report.summary" />
    <article v-for="item in report.items" :key="item.skill" class="result-card">
      <div class="row spread">
        <h3 class="m-0">{{ item.skill }}</h3>
        <span class="badge active">{{ item.estimated_days }} 天</span>
      </div>
      <p class="muted mt-xs">{{ item.reason }}</p>
      <ul>
        <li v-for="task in item.tasks" :key="task">{{ task }}</li>
      </ul>
    </article>
    <template v-if="report.weekly_plan?.length">
      <h3 class="report-subheading">每周安排</h3>
      <article
        v-for="(week, i) in report.weekly_plan"
        :key="i"
        class="result-card"
      >
        <strong class="block mb-xs"
          >第 {{ Number(i) + 1 }} 周</strong
        >
        <Markdown :text="week" />
      </article>
    </template>
  </section>
  <p v-else class="muted">暂无完整报告，查看任务状态后重试。</p>
</template>
