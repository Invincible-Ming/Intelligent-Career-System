<script setup lang="ts">
import type { Row } from "../lib/types";
import { computed } from "vue";
import { date, duration, statusName } from "../lib/format";
const props = defineProps<{ trace?: Row; manifest?: Row }>();
const names: Row = {
  model: "模型调用",
  resume_agent: "简历分析",
  jd_agent: "岗位分析",
  match_agent: "匹配报告",
  verify_agent: "报告核对",
  interview_agent: "面试题库",
  learning_agent: "学习计划",
  answer_review: "面试点评",
  speech: "题目朗读",
  transcribe: "语音转写",
  search_career_knowledge: "知识检索",
  search_web: "公开网页检索",
  fetch_web_page: "读取网页",
  worker_queue: "后台任务排队",
  retrieval_scope: "检索范围确认",
  retrieval_index: "关键词索引准备",
  retrieval_embedding: "问题向量生成",
  retrieval_vector: "向量检索",
  retrieval_keyword: "关键词检索",
  retrieval_rerank: "资料重排",
  retrieval_context: "读取命中上下文",
  retrieval_permissions: "资料权限复核",
  retrieval_fusion: "融合召回结果",
  retrieval_selection: "重叠过滤与选择",
};
for (const [kind, label] of Object.entries({
  asr: "语音转写",
  tts: "语音合成",
  embedding: "向量模型",
  rerank: "重排模型",
})) {
  names[`local_${kind}_queue`] = `${label}排队`;
  names[`local_${kind}_handoff`] = `${label}运行时切换`;
  names[`local_${kind}_inference`] = `${label}推理（含按需加载）`;
}
const timing = computed(() => props.trace?.timing);
const elapsed = (value: number | null | undefined) =>
  value == null ? "未记录" : duration(value);
</script>
<template>
  <section v-if="manifest?.fingerprint" class="execution-section">
    <details>
      <summary>本次运行版本 · {{ manifest.fingerprint.slice(0, 12) }}</summary>
      <p>模型：{{ manifest.models?.BAILIAN_CHAT_MODEL || "未记录" }}</p>
      <p v-if="manifest.adoptions?.length" class="muted">
        已确认切换运行版本；已完成阶段仍保留原版本结果。
      </p>
      <dl>
        <template v-for="(hash, name) in manifest.prompts" :key="name"
          ><dt>{{ name }}</dt>
          <dd>{{ String(hash).slice(0, 12) }}</dd></template
        >
      </dl>
    </details>
  </section>
  <section v-if="trace" class="execution-section">
    <h3>调用与用量</h3>
    <p>
      {{ trace.charge_count || 0 }} 笔计费收据 ·
      <template v-if="trace.credits_used != null"
        >已结算 {{ Number(trace.credits_used).toFixed(3) }} 积分</template
      ><template v-else>暂无可关联的计费收据</template
      ><span v-if="trace.billing_status === 'pending'"> · 部分用量待结算</span>
    </p>
    <details v-if="timing?.groups?.length" class="timing-summary">
      <summary>环节耗时 · {{ timing.total_spans }} 条记录</summary>
      <p class="muted">
        已记录的累计排队等待：{{ elapsed(timing.queue_ms) }}
        <template v-if="timing.unfinished_spans">
          · {{ timing.unfinished_spans }} 条尚未确认结束</template
        >
      </p>
      <div class="timing-scroll">
        <table class="timing-table">
          <thead>
            <tr>
              <th>环节</th>
              <th>耗时样本</th>
              <th>平均</th>
              <th>P95</th>
              <th>最长</th>
              <th>累计</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="group in timing.groups"
              :key="group.kind + ':' + group.name"
            >
              <th scope="row">{{ names[group.name] || group.name }}</th>
              <td>{{ group.timed_count }} / {{ group.count }}</td>
              <td>{{ elapsed(group.average_ms) }}</td>
              <td>{{ elapsed(group.p95_ms) }}</td>
              <td>{{ elapsed(group.max_ms) }}</td>
              <td>{{ elapsed(group.total_ms) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <small class="muted">{{ timing.scope }}</small>
      <p v-if="timing.has_more_groups" class="muted">
        最多展示 64 类环节，记录总数来自完整统计。
      </p>
    </details>
    <details v-if="trace.spans?.length">
      <summary>查看调用过程 · {{ trace.spans.length }} 条</summary>
      <ol class="trace-rows">
        <li v-for="span in trace.spans" :key="span.id">
          <div class="row spread wrap">
            <strong>{{ names[span.name] || span.name }}</strong><span
              >{{ statusName(span.status) }} ·
              {{
                span.duration_ms == null
                  ? "耗时未确认"
                  : duration(span.duration_ms)
              }}</span
            >
          </div>
          <small class="muted"
            >{{ span.model || span.kind }} · {{ date(span.started_at)
            }}<template v-if="span.cache_hit"> · 复用已完成结果</template
            ><template v-if="span.input_tokens != null">
              · 输入 {{ span.input_tokens }} / 输出
              {{ span.output_tokens }} Token</template
            ><template v-if="span.error_code">
              · {{ span.error_code }}</template
            ></small
          >
        </li>
      </ol>
      <p v-if="trace.has_more" class="muted">
        仅展示最近读取范围内的前 200 条调用。
      </p>
    </details>
    <small class="muted">{{ trace.scope }}</small>
  </section>
</template>
<style scoped>
.trace-rows {
  padding-left: 22px;
}
.trace-rows li {
  margin: 14px 0;
}
dd {
  overflow-wrap: anywhere;
}
.timing-summary {
  margin: 16px 0;
}
.timing-scroll {
  overflow-x: auto;
}
.timing-table {
  width: 100%;
  border-collapse: collapse;
  margin: 12px 0;
  font-size: 0.875rem;
}
.timing-table th,
.timing-table td {
  padding: 10px 12px;
  border-bottom: 1px solid var(--border);
  text-align: right;
  white-space: nowrap;
}
.timing-table th:first-child {
  text-align: left;
  white-space: normal;
  min-width: 130px;
}
</style>
