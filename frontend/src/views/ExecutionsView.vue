<script setup lang="ts">
import { ref, watch, onUnmounted } from "vue";
import { useRoute, useRouter } from "vue-router";
import { api, qs } from "../lib/api";
import { date, duration, reportOf, statusName } from "../lib/format";
import { notify } from "../composables/session";
import type { Row } from "../lib/types";
import Icon from "../components/Icon.vue";
import LargeTitle from "../components/LargeTitle.vue";
import Report from "../components/Report.vue";
import SkillAcceptance from "../components/SkillAcceptance.vue";
import Markdown from "../components/Markdown.vue";
import WorkspaceFiles from "../components/WorkspaceFiles.vue";
import ExecutionTrace from "../components/ExecutionTrace.vue";
const route = useRoute();
const router = useRouter();
const items = ref<Row[]>([]),
  detail = ref<Row>(),
  kind = ref(""),
  offset = ref(0);
const hasMore = ref(false),
  loading = ref(false),
  detailLoading = ref(false),
  failed = ref(false);
const kinds: Record<string, string> = {
  preparation: "一站式准备",
  chat: "对话",
  match: "岗位匹配",
  interview: "面试题库",
  learning_plan: "学习计划",
  practice: "模拟面试",
  skill: "求职技能",
};
const toolNames: Record<string, string> = {
  search_web: "搜索公开网页",
  search_career_knowledge: "查找知识资料",
  fetch_webpage: "阅读网页",
};
const stepNames: Record<string, string> = {
  resume_agent: "简历分析",
  jd_agent: "岗位分析",
  merge_extraction: "汇总分析",
  match_agent: "匹配报告",
  verify_agent: "报告核对",
  fallback_node: "待确认事项",
  interview_agent: "面试题库",
  learning_agent: "学习计划",
};
const retrying = ref(false);
function needsPoll(record: Row) {
  return (
    ["running", "queued"].includes(record.status) ||
    ["queued", "processing"].includes(record.workspace?.status)
  );
}
async function retryJob(jobId: string, safe = false, versionChanged = false) {
  if (
    !safe &&
    !confirm(
      versionChanged
        ? "确认采用新运行版本？已完成阶段保留原结果；未确认的调用可能再次产生费用。"
        : "将保留已完成的步骤，并重试结果未确认的步骤。上一次模型调用可能已经产生费用，继续可能再次计费。确认重试？",
    )
  )
    return;
  retrying.value = true;
  try {
    await api("/mobile/jobs/" + jobId + "/retry", "POST", {
      accept_repeat_cost: !safe,
      ...(versionChanged ? { accept_configuration_change: true } : {}),
    });
    await refreshDetail();
    await load();
  } catch (e) {
    notify(e);
  } finally {
    retrying.value = false;
  }
}
let listVersion = 0,
  detailVersion = 0,
  timer: ReturnType<typeof setTimeout> | undefined;
let disposed = false;
function stopTimer() {
  clearTimeout(timer);
}
async function removeCurrent() {
  const current = detail.value;
  const id = String(current?.execution_id || route.params.id || "");
  if (!id) return;
  if (
    !confirm(
      `删除「${current?.title || "这条记录"}」？相关报告与派生计划会一并删除，无法恢复。`,
    )
  )
    return;
  try {
    await api("/executions/" + encodeURIComponent(id), "DELETE");
    notify("记录已删除");
    detail.value = undefined;
    await router.push("/executions");
    await load();
  } catch (e) {
    notify(e);
  }
}
async function load() {
  const version = ++listVersion;
  loading.value = true;
  failed.value = false;
  try {
    const r = await api(
      "/executions" +
        qs({ offset: offset.value, limit: 20, kind: kind.value || undefined }),
    );
    if (disposed || version !== listVersion) return;
    items.value = r.items;
    hasMore.value = r.has_more;
  } catch (e) {
    if (!disposed && version === listVersion) {
      failed.value = true;
      items.value = [];
      notify(e);
    }
  } finally {
    if (!disposed && version === listVersion) loading.value = false;
  }
}
async function loadDetail() {
  stopTimer();
  const id = String(route.params.id || ""),
    version = ++detailVersion;
  detail.value = undefined;
  if (!id) {
    detailLoading.value = false;
    return;
  }
  detailLoading.value = true;
  try {
    const r = await api("/executions/" + encodeURIComponent(id));
    if (disposed || version !== detailVersion) return;
    detail.value = r;
    if (needsPoll(r)) timer = setTimeout(refreshDetail, 5000);
  } catch (e) {
    if (!disposed && version === detailVersion) notify(e);
  } finally {
    if (!disposed && version === detailVersion) detailLoading.value = false;
  }
}
// Refresh an active record in place, keeping expanded sections stable.
async function refreshDetail() {
  stopTimer();
  const id = String(route.params.id || ""),
    version = ++detailVersion;
  if (!id) return;
  try {
    const r = await api("/executions/" + encodeURIComponent(id));
    if (disposed || version !== detailVersion) return;
    detail.value = r;
    items.value = items.value.map((item) =>
      [id, r.execution_id].includes(item.execution_id)
        ? { ...item, status: r.status }
        : item,
    );
    if (needsPoll(r)) timer = setTimeout(refreshDetail, 5000);
  } catch (e) {
    if (!disposed && version === detailVersion) notify(e);
  }
}
function filter() {
  offset.value = 0;
  void load();
}
function page(delta: number) {
  offset.value += delta * 20;
  void load();
}
watch(() => route.params.id, loadDetail, { immediate: true });
void load();
onUnmounted(() => {
  disposed = true;
  ++listVersion;
  ++detailVersion;
  stopTimer();
});
</script>
<template>
  <section class="page executions-page">
    <LargeTitle title="执行记录" description="从开始到结果，每一步都有迹可循。">
      <template #eyebrow>
        <RouterLink to="/account" class="text-button"
          ><Icon name="left" />我的账户</RouterLink
        >
      </template>
      <template #actions>
        <button
          class="button"
          :disabled="loading || detailLoading"
          @click="
            load();
            route.params.id && refreshDetail();
          "
        >
          <Icon name="refresh" />刷新
        </button>
      </template>
    <div class="execution-layout" :class="{ 'has-detail': route.params.id }">
      <section class="execution-list" aria-label="执行记录列表">
        <label class="execution-filter"
          >任务类型<select v-model="kind" @change="filter">
            <option value="">全部任务</option>
            <option v-for="(label, value) in kinds" :key="value" :value="value">
              {{ label }}
            </option>
          </select></label
        >
        <p v-if="loading" role="status" class="muted">正在读取执行记录…</p>
        <p v-else-if="failed" class="muted">暂时无法读取记录，请重试。</p>
        <p v-else-if="!items.length" class="empty">还没有执行记录</p>
        <RouterLink
          v-for="item in items"
          :key="item.execution_id"
          :to="'/executions/' + item.execution_id"
          class="execution-card"
          :class="{
            selected:
              detail?.execution_id === item.execution_id ||
              route.params.id === item.execution_id,
          }"
        >
            <div class="row spread">
              <span class="eyebrow">{{
                kinds[item.kind] || "求职任务"
              }}</span><span class="badge" :class="item.status">{{
                statusName(item.status)
              }}</span>
            </div>
            <h3>{{ item.title }}</h3>
            <small class="muted"
              >{{ date(item.created_at)
              }}<template v-if="item.progress">
                · {{ item.progress.done }} /
                {{ item.progress.total }} 题</template
              ></small
            >
          </RouterLink>
        <div class="row spread execution-pagination">
          <button
            class="text-button"
            :disabled="!offset || loading"
            @click="page(-1)"
          >
            <Icon name="left" />上一页</button
          ><small class="muted">{{ offset / 20 + 1 }}</small
          ><button
            class="text-button"
            :disabled="!hasMore || loading"
            @click="page(1)"
          >
            下一页<Icon name="right" />
          </button>
        </div>
      </section>
      <section
        class="execution-detail"
        aria-live="polite"
        aria-label="执行详情"
      >
        <p v-if="detailLoading" class="muted">正在读取详情…</p>
        <template v-else-if="detail">
          <div class="row spread">
            <span class="eyebrow">{{ kinds[detail.kind] }}</span><span
              class="badge"
              :class="detail.status"
              >{{ statusName(detail.status) }}</span
            >
          </div>
          <h2>{{ detail.title }}</h2>
          <p class="execution-stage">{{ detail.stage }}</p>
          <progress
            v-if="detail.progress"
            :value="detail.progress.done"
            :max="detail.progress.total || 1"
            aria-label="已回答题数"
          />
          <dl class="execution-meta">
            <dt>执行编号</dt>
            <dd>{{ detail.execution_id }}</dd>
            <dt>开始时间</dt>
            <dd>{{ date(detail.created_at) }}</dd>
            <template v-if="detail.updated_at"
              ><dt>状态更新时间</dt>
              <dd>{{ date(detail.updated_at) }}</dd></template
            >
          </dl>
          <div class="row execution-links">
            <RouterLink class="button" :to="detail.next_action.href"
              >{{ detail.next_action.label }}<Icon name="right" /></RouterLink
            ><RouterLink
              v-for="link in detail.related"
              :key="link.execution_id"
              class="text-button"
              :to="'/executions/' + link.execution_id"
              >{{ link.label }}<Icon name="right"
            /></RouterLink>
          </div>
          <button
            class="text-button execution-delete"
            @click="removeCurrent"
          >
            <Icon name="delete" :size="15" />删除这条记录
          </button>
          <section v-if="detail.skill_acceptance" class="execution-section">
            <SkillAcceptance :receipt="detail.skill_acceptance" />
            <Markdown v-if="detail.answer" :text="detail.answer" />
          </section>
          <WorkspaceFiles
            v-if="detail.workspace"
            :key="detail.execution_id"
            :workspace="detail.workspace"
            :execution-id="detail.execution_id"
            :run-status="detail.status"
            @refresh="refreshDetail"
          />
          <ExecutionTrace :trace="detail.trace" :manifest="detail.manifest" />
          <section v-if="detail.task_brief" class="execution-section">
            <h3>本次目标与验收要求</h3>
            <p>{{ (detail.task_brief.brief || detail.task_brief).goal }}</p>
            <ul>
              <li
                v-for="criterion in (
                  detail.task_brief.brief || detail.task_brief
                ).success_criteria"
                :key="criterion"
              >
                {{ criterion }}
              </li>
            </ul>
          </section>
          <section v-if="detail.task_memory" class="execution-section">
            <h3>任务记忆</h3>
            <p><strong>目标：</strong>{{ detail.task_memory.goal }}</p>
            <ul>
              <li
                v-for="constraint in detail.task_memory.task_brief?.constraints"
                :key="constraint"
              >
                约束：{{ constraint }}
              </li>
              <li
                v-for="criterion in detail.task_memory.task_brief
                  ?.success_criteria"
                :key="criterion"
              >
                用户验收要求：{{ criterion }}
              </li>
            </ul>
            <p><strong>接下来：</strong>{{ detail.task_memory.next_step }}</p>
            <p v-if="detail.task_memory.completed_steps?.length" class="muted">
              已保存：{{
                detail.task_memory.completed_steps
                  .map((s: string) => stepNames[s] || s)
                  .join("、")
              }}
            </p>
            <p
              v-for="issue in detail.task_memory.open_questions"
              :key="issue"
              class="muted"
            >
              {{ issue }}
            </p>
            <details v-if="detail.task_memory.decisions?.length">
              <summary>你的确认记录</summary>
              <p
                v-for="decision in detail.task_memory.decisions"
                :key="decision.id || decision.job_id"
              >
                {{ decision.feedback }}
              </p>
            </details>
          </section>
          <section v-if="detail.attempts.length" class="execution-section">
            <h3>执行与恢复记录</h3>
            <ol class="execution-timeline">
              <li v-for="attempt in detail.attempts" :key="attempt.job_id">
                <div class="row spread">
                  <strong>{{
                    attempt.kind === "resume" ? "审核后继续" : "开始执行"
                  }}</strong><span class="badge" :class="attempt.status">{{
                    statusName(attempt.status)
                  }}</span>
                </div>
                <p>{{ attempt.message }}</p>
                <button
                  v-if="attempt.retry_required && attempt.status === 'failed'"
                  class="button"
                  :disabled="retrying"
                  @click="
                    retryJob(
                      attempt.job_id,
                      ['insufficient_credits', 'daily_budget'].includes(
                        attempt.failure_code,
                      ),
                      attempt.failure_code === 'configuration_changed',
                    )
                  "
                >
                  {{
                    attempt.failure_code === "insufficient_credits"
                      ? "补充积分后继续"
                      : attempt.failure_code === "daily_budget"
                        ? "预算恢复后继续"
                        : "确认费用风险并继续"
                  }}
                </button>
                <small class="muted">{{ date(attempt.created_at) }}</small>
              </li>
            </ol>
            <small v-if="detail.attempts_has_more" class="muted"
              >仅显示最近 50 次执行。</small
            >
          </section>
          <details
            v-if="detail.tools.length"
            class="execution-section execution-tools"
          >
            <summary>查找与工具 · {{ detail.tools.length }} 次调用</summary>
            <ul class="execution-timeline">
              <li v-for="tool in detail.tools" :key="tool.attempt_id">
                <div class="row spread">
                  <strong>{{
                    toolNames[tool.tool] || tool.tool
                  }}</strong><span>{{ statusName(tool.status) }}</span>
                </div>
                <small class="muted"
                  >{{ date(tool.created_at)
                  }}<template v-if="tool.duration_ms != null">
                    · {{ duration(tool.duration_ms) }}</template
                  ><template v-if="tool.result_count != null">
                    · {{ tool.result_count }} 条结果</template
                  ></small
                >
                <p v-if="tool.error_code" class="muted">
                  {{ tool.error_code }}
                </p>
              </li>
            </ul>
            <small v-if="detail.tools_has_more" class="muted"
              >仅显示最近 100 次调用。</small
            >
          </details>
          <section
            v-if="detail.result || detail.partial_result"
            class="execution-section"
          >
            <h3>{{ detail.result ? "已保存的结果" : "已保存的阶段结果" }}</h3>
            <p v-if="!detail.result" class="muted">
              任务尚未完成，以下内容尚未完成后续核对。
            </p>
            <Report
              :report="
                reportOf({ result: detail.result || detail.partial_result })
              "
            />
          </section>
        </template>
        <div v-else class="execution-placeholder">
          <Icon name="chart" />
          <p>
            {{
              route.params.id
                ? "记录不存在或暂时无法读取。"
                : "选择一条记录，查看进度与结果。"
            }}
          </p>
        </div>
      </section>
    </div>
    </LargeTitle>
  </section>
</template>
