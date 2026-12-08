<script setup lang="ts">
import type { Row } from "../lib/types";
import Icon from "./Icon.vue";
defineProps<{ receipt: Row; recordId?: string }>();
const labels: Record<string, string> = {
  passed: "已完成技能验收",
  needs_input: "需要补充材料",
  needs_revision: "交付仍有待完善事项",
  not_checked: "本次未完成验收",
};
</script>
<template>
  <details class="plain-details skill-acceptance" :data-status="receipt.status">
    <summary>
      <Icon
        :name="receipt.status === 'passed' ? 'check' : 'alert'"
        :size="14"
      /><span>{{ labels[receipt.status] || "技能验收记录" }}</span
      ><small v-if="receipt.corrections"
        >已自动修正 {{ receipt.corrections }} 次</small
      ><small v-if="receipt.headings_aligned">已对齐章节标题</small
      ><small v-if="receipt.draft_retained">已保留初稿</small
      ><small v-if="receipt.draft_retained && receipt.quote_diagnostics?.length">引用待核对</small
      ><small v-if="receipt.status === 'not_checked' && receipt.issues?.length">
        · {{ receipt.issues[0].label }}
      </small>
    </summary>
    <div class="acceptance-body">
      <p class="muted">
        {{
          receipt.scope || "仅检查本次材料与交付要求，不代表经历已外部核实。"
        }}
      </p>
      <p
        v-if="receipt.status === 'not_checked' && !receipt.issues?.length"
        class="muted"
      >
        本轮因回答篇幅、剩余时间或核对条件限制未能完成自动核对，请结合原文复核关键内容。
      </p>
      <ul v-if="receipt.checks?.length" class="acceptance-checks">
        <li v-for="check in receipt.checks" :key="check.id">
          <Icon
            :name="check.status === 'passed' ? 'check' : 'alert'"
            :size="14"
          />{{ check.label
          }}<span class="muted">{{
            check.status === "passed" ? "符合要求" : "待完善"
          }}</span>
        </li>
      </ul>
      <ul v-if="receipt.issues?.length">
        <li v-for="issue in receipt.issues" :key="issue.code">
          {{ issue.label }}
        </li>
      </ul>
      <div v-if="receipt.missing_sections?.length">
        <p class="muted">未通过的章节</p>
        <ul>
          <li v-for="section in receipt.missing_sections" :key="section">{{ section }}</li>
        </ul>
      </div>
      <div v-if="receipt.quote_diagnostics?.length">
        <p class="muted">建议核对原文后再使用这份初稿。</p>
        <ul>
          <li v-for="diagnostic in receipt.quote_diagnostics" :key="diagnostic">{{ diagnostic }}</li>
        </ul>
      </div>
      <details v-if="receipt.evidence?.length" class="plain-details">
        <summary>原文依据 · {{ receipt.evidence.length }} 项代表性主张</summary>
        <article
          v-for="(proof, index) in receipt.evidence"
          :key="index"
          class="acceptance-proof"
        >
          <p>{{ proof.claim }}</p>
          <blockquote>{{ proof.quote }}</blockquote>
          <small class="muted"
            >{{ proof.source_label
            }}{{ proof.paragraph_id ? " · 段落 " + proof.paragraph_id : ""
            }}{{ proof.truncated ? " · 原文为节选" : "" }}</small
          >
        </article>
      </details>
      <RouterLink
        v-if="recordId"
        :to="'/executions/' + recordId"
        class="text-button"
        >查看执行记录<Icon name="right" :size="14"
      /></RouterLink>
    </div>
  </details>
</template>
