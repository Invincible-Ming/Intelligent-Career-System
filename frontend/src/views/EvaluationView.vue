<script setup lang="ts">
import { computed, ref, onMounted, onBeforeUnmount } from "vue";
import { api, qs } from "../lib/api";
import { notify } from "../composables/session";
import { date } from "../lib/format";
import type { Row } from "../lib/types";
import Modal from "../components/Modal.vue";
import Icon from "../components/Icon.vue";
import LargeTitle from "../components/LargeTitle.vue";
import ChoiceField from "../components/ChoiceField.vue";
const datasets = ref<Row[]>([]),
  experiments = ref<Row[]>([]),
  dataset = ref("public_regression_3.json"),
  cases = ref(3),
  concurrency = ref(2),
  timeout = ref(600),
  hours = ref(8),
  name = ref(
    "exp_" + new Date().toISOString().replace(/[-:T]/g, "").slice(0, 12),
  ),
  preset = ref("chat_current"),
  chatPolicy = ref<Row | null>(null),
  report = ref(""),
  busy = ref(false),
  scope = ref("public"),
  candidate = ref(20),
  topK = ref(5),
  weight = ref(1),
  threshold = ref(0),
  pageError = ref(""),
  pendingActions = ref<string[]>([]),
  historyOpen = ref(false),
  deleteTarget = ref<Row | null>(null);
const runningCount = computed(
  () => experiments.value.filter((e) => e.status === "running").length,
);
const datasetChoices = computed(() => datasets.value.map((d) => ({
  value: d.filename,
  label: d.filename === "public_regression_3.json"
    ? "公共知识库 · 3 题快速试跑"
    : d.filename === "public_regression_20.json"
      ? "公共知识库 · 20 题标准对比"
      : d.filename === "public_holdout_60.json"
        ? d.name
        : `${d.name}（${d.case_count} 题）`,
})));
const selectedDataset = computed(() => datasets.value.find((d) => d.filename === dataset.value));
const requiredScope = computed(() => selectedDataset.value?.required_document_scope);
const scopeChoices = computed(() => [
  { value: "public", label: "管理员公共资料" },
  { value: "owner", label: "当前账号文件" },
].filter((option) => !requiredScope.value || option.value === requiredScope.value));
const isAblation = computed(() => ["ablation", "rerank_ablation"].includes(preset.value));
const usesRagPolicy = computed(() => preset.value.startsWith("chat_") || isAblation.value);
const groupCount = computed(() =>
  preset.value === "ablation" ? 4 : preset.value === "chat_current" ? 1 : 2,
);
let timer: ReturnType<typeof setTimeout> | undefined,
  active = true,
  failures = 0;

// 一个实验处于运行或暂停时都要继续轮询：暂停可能被别的标签页恢复或删除。
const tracking = (e: Row) => e.status === "running" || e.status === "paused";
const deletable = (e: Row) =>
  !["running", "queued"].includes(e.status);
const pct = (e: Row) => Math.round((Number(e.progress) || 0) * 100);

function schedule(delay: number) {
  clearTimeout(timer);
  if (active) timer = setTimeout(() => void refresh(), delay);
}

function choose() {
  const d = selectedDataset.value;
  cases.value = Math.min(100, d?.case_count || 3);
  scope.value = d?.required_document_scope || "owner";
  if (d?.filename === "public_holdout_60.json") preset.value = "rerank_ablation";
}
async function refresh() {
  clearTimeout(timer);
  try {
    experiments.value = await api("/evaluation/experiments");
    pageError.value = "";
    failures = 0;
    if (active && experiments.value.some(tracking)) schedule(5000);
  } catch (e) {
    pageError.value = (e as Error).message;
    // 一次网络抖动不能让自动刷新永久停摆；退避重试，401 交给全局会话事件。
    // 三次失败后停下并保留错误提示，错误条上的「重试」按钮可手动恢复。
    if (active && (e as { status?: number })?.status !== 401 && ++failures < 3)
      schedule(2500 * failures);
  }
}
function askDelete(e: Row) {
  if (!deletable(e)) return notify("请先暂停进行中的评测");
  deleteTarget.value = e;
}
async function confirmDelete() {
  const target = deleteTarget.value;
  deleteTarget.value = null;
  if (!target || pendingActions.value.includes(target.experiment_id)) return;
  pendingActions.value.push(target.experiment_id);
  try {
    await api("/evaluation/experiments/" + target.experiment_id, "DELETE");
    await refresh();
    notify(
      `已删除「${target.experiment_name || target.experiment_id.slice(0, 8)}」`,
    );
  } catch (err) {
    notify(err);
  } finally {
    pendingActions.value = pendingActions.value.filter((id) => id !== target.experiment_id);
  }
}
async function action(e: Row, action: string) {
  if (pendingActions.value.includes(e.experiment_id)) return;
  pendingActions.value.push(e.experiment_id);
  try {
    await api(`/evaluation/experiments/${e.experiment_id}/${action}`, "POST");
    await refresh();
  } catch (err) {
    notify(err);
  } finally {
    pendingActions.value = pendingActions.value.filter(
      (id) => id !== e.experiment_id,
    );
  }
}
async function show(e: Row) {
  try {
    report.value = (
      await api("/evaluation/report" + qs({ path: e.report_path }))
    ).html;
  } catch (err) {
    notify(err);
  }
}
async function start() {
  busy.value = true;
  try {
    const search = {
      search_mode: "hybrid",
      candidate_k: candidate.value,
      top_k: topK.value,
      enable_reranker: true,
      reranker_top_k: Math.min(10, topK.value),
      rrf_dense_weight: 1,
      rrf_bm25_weight: weight.value,
      rerank_min_score: threshold.value > 0 ? threshold.value : null,
      overlap_filter: false,
    };
    const group = (n: string, changes: Row) => ({
      name: n,
      search: { ...search, ...changes },
      reflection: { enable_reflection: false },
    });
    let groups = [
      group("hybrid_rerank_original", {}),
      group("hybrid_rerank_distinct", { overlap_filter: true }),
    ];
    if (usesRagPolicy.value) {
      const current = await api("/evaluation/chat-policy");
      if (!current || Array.isArray(current) || current.context_mode !== "chat")
        throw new Error("无法读取当前 RAG 检索配置，请重试");
      chatPolicy.value = current;
      if (!chatPolicy.value)
        throw new Error("尚未取得聊天检索配置，请刷新页面重试");
      if (!chatPolicy.value.enable_reranker)
        throw new Error("当前聊天未启用重排，暂不支持此对照");
      const { reference_max_chars, context_budget_bytes, ...policy } =
        chatPolicy.value;
      if (isAblation.value) {
        const finalK = Math.min(policy.top_k, policy.reranker_top_k);
        const shared = {
          ...policy,
          top_k: finalK,
          reranker_top_k: finalK,
          rerank_min_score: null,
          rerank_keep_ratio: 0,
        };
        groups = [
          group("hybrid", {
            ...shared,
            search_mode: "hybrid",
            enable_reranker: false,
          }),
          group("hybrid_rerank", {
            ...shared,
            search_mode: "hybrid",
            enable_reranker: true,
          }),
        ];
        if (preset.value === "ablation") {
          groups.unshift(
            group("bm25", { ...shared, search_mode: "bm25", enable_reranker: false }),
            group("dense", { ...shared, search_mode: "dense", enable_reranker: false }),
          );
        }
      } else
        groups =
          preset.value === "chat_current"
            ? [group("rag_current", policy)]
            : preset.value === "chat_window"
              ? [
                  group("chat_prefix_600", {
                    ...policy,
                    reference_window: "prefix",
                  }),
                  group("chat_query_window_600", {
                    ...policy,
                    reference_window: "query",
                  }),
                ]
              : [
                  group("chat_filter_off", {
                    ...policy,
                    rerank_min_score: 0,
                    rerank_keep_ratio: 0,
                  }),
                  group("chat_filter_current", policy),
                ];
    }
    await api("/evaluation/experiments", "POST", {
      experiment_config: {
        experiment_name: name.value,
        design: preset.value === "ablation" ? "retrieval_ablation"
          : preset.value === "rerank_ablation" ? "rerank_ablation" : "custom",
        test_dataset_path: dataset.value,
        document_scope: scope.value,
        case_limit: cases.value,
        max_concurrency: concurrency.value,
        timeout_seconds: timeout.value,
        experiment_timeout_seconds: hours.value * 3600,
        baseline: groups[0],
        variants: groups.slice(1),
      },
    });
    await refresh();
    // The list is collapsed by default; open it so the new run is visible.
    historyOpen.value = true;
    notify("评测已启动，可在列表查看进度");
  } catch (e) {
    notify(e);
  } finally {
    busy.value = false;
  }
}
onMounted(async () => {
  try {
    datasets.value = (await api("/evaluation/datasets")).filter(
      (d: Row) =>
        !["test_dataset_30.json", "test_dataset_hybrid_80_lc12.json"].includes(
          d.filename,
        ),
    );
    if (!datasets.value.find((d) => d.filename === dataset.value))
      dataset.value = datasets.value[0]?.filename || "";
    try {
      const policy = await api("/evaluation/chat-policy");
      if (policy && !Array.isArray(policy) && policy.context_mode === "chat")
        chatPolicy.value = policy;
      else throw new Error("聊天检索配置无效，请刷新页面重试");
    } catch (error) {
      notify(error);
    }
    choose();
    await refresh();
  } catch (e) {
    notify(e);
  }
});
onBeforeUnmount(() => {
  active = false;
  clearTimeout(timer);
});
</script>
<template>
  <section class="page evaluation-page">
    <LargeTitle
      title="检索评测"
      eyebrow="管理员工作台 · RAG 质量监控"
      description="不扣应用积分 · 模型服务 API 按实际用量计费"
    >
      <template #actions>
        <button v-if="pageError" class="button" @click="refresh">
          <Icon name="refresh" />重试
        </button>
      </template>
    <p v-if="pageError" class="error">{{ pageError }}</p>
    <section class="setup-card eval-form">
      <h2>新建对比实验</h2>
      <form @submit.prevent="start">
        <ChoiceField v-model="dataset" label="测试数据集" :options="datasetChoices" @change="choose" />
        <p v-if="dataset === 'public_holdout_60.json'" class="muted eval-dataset-note">
          {{ selectedDataset?.description }}
        </p>
        <p v-else class="muted eval-dataset-note">
          参考答案尚待独立人工复核，用于开发回归与策略对比，不代表独立测试集准确率。
        </p>
        <div class="two-col">
          <label
            >抽取题数<input
              v-model.number="cases"
              type="number"
              min="1"
              :max="
                Math.min(
                  100,
                  datasets.find((d) => d.filename === dataset)?.case_count ||
                    100,
                )
              " /></label
          ><label
            >实验名称<input v-model="name" required maxlength="120" /></label
          ><label
            >并发数<input
              v-model.number="concurrency"
              type="number"
              min="1"
              max="20" /></label
          ><label
            >单题超时（秒）<input
              v-model.number="timeout"
              type="number"
              min="10"
              max="600" /></label
          ><label
            >实验最长运行（小时）<input
              v-model.number="hours"
              type="number"
              min="1"
              max="24" /></label>
          <ChoiceField v-model="scope" label="检索范围" :options="scopeChoices" :disabled="!!requiredScope" />
        </div>
        <label
          >对比方案<select v-model="preset">
            <option value="chat_current">当前 RAG 检索策略</option>
            <option value="chat_window">
              聊天引用窗口对比（前600字 / 问题窗口）
            </option>
            <option value="chat_filter">
              聊天弱相关过滤对比（关闭 / 当前策略）
            </option>
            <option value="overlap">检索重叠过滤对比（原始上下文）</option>
            <option value="rerank_ablation">Hybrid / Hybrid＋重排（两组消融）</option>
            <option value="ablation">检索四组消融（统一 RAG 引用策略）</option>
          </select></label
        >
        <div v-if="usesRagPolicy" class="muted eval-policy-note">
          <template v-if="chatPolicy">
            使用当前聊天检索配置：候选 {{ chatPolicy.candidate_k }} / 融合
            {{ chatPolicy.fusion_k }}， Top-{{
              Math.min(chatPolicy.top_k, chatPolicy.reranker_top_k)
            }}，每条最多 {{ chatPolicy.reference_max_chars }} 字。
            <template v-if="preset === 'ablation'">
              四组统一关闭绝对与相对分数过滤，只比较召回、融合与重排的贡献。
            </template>
            <template v-else-if="preset === 'rerank_ablation'">
              两组统一关闭绝对与相对分数过滤，仅切换重排开关。
            </template>
            <template v-else>
              绝对下限 {{ chatPolicy.rerank_min_score }}，相对首条
              {{ Math.round(chatPolicy.rerank_keep_ratio * 100) }}%。
            </template>
            共用父段验证、引用和 UTF-8
            预算；仅同步检索与片段处理，回答生成和裁判沿用评测流程。
          </template>
          <template v-else>未取得聊天检索配置，请刷新页面后重试。</template>
        </div>
        <details v-else class="plain-details">
          <summary>高级召回与融合参数配置</summary>
          <div class="two-col eval-advanced-grid">
            <label
              >每路候选数<input
                v-model.number="candidate"
                type="number"
                :min="topK"
                max="100" /></label
            ><label
              >最终 Top-K<input
                v-model.number="topK"
                type="number"
                min="1"
                max="10" /></label
            ><label
              >BM25 融合权重<input
                v-model.number="weight"
                type="number"
                min="0"
                max="10"
                step="0.1" /></label
            ><label
              >最低重排分（0 为关闭）<input
                v-model.number="threshold"
                type="number"
                min="0"
                max="1"
                step="0.01"
            /></label>
          </div>
        </details>
        <div class="row spread wrap">
          <small class="muted"
            >预计执行：{{ cases }} 题 × {{ groupCount }} 组 =
            {{ cases * groupCount }}
            次问答评测，另含裁判模型调用。<span
              v-if="experiments.some((e) => e.status === 'paused')"
              >已有暂停中的实验，新实验会并行运行。</span
            ></small
          ><button
            class="primary"
            :disabled="
              busy ||
              !dataset ||
              (usesRagPolicy && !chatPolicy) ||
              experiments.some((e) => e.status === 'running')
            "
          >
            {{ busy ? "正在提交…" : "启动评测实验" }}
          </button>
        </div>
      </form>
    </section>
    <section class="fold-section">
      <button
        type="button"
        class="fold-toggle"
        :aria-expanded="historyOpen"
        @click="
            historyOpen = !historyOpen;
            void refresh();
          "
      >
        <span class="grow">
          <strong>实验记录</strong>
          <small>{{ experiments.length ? `共 ${experiments.length} 条，展开查看报告与操作` : "还没有评测实验" }}</small>
        </span>
        <span v-if="runningCount" class="badge active">{{ runningCount }} 个进行中</span>
        <Icon name="right" :size="16" class="fold-chevron" :class="{ open: historyOpen }" />
      </button>
      <div v-if="historyOpen" class="fold-body">
      <div v-if="!experiments.length" class="empty compact">
        还没有评测实验，在下方配置数据集后即可启动对比实验。
      </div>
      <article
        v-for="e in experiments"
        :key="e.experiment_id"
        class="history-card align-top"
      >
        <div class="grow">
          <div class="row wrap mb-2xs">
            <h3 class="m-0">
              {{ e.experiment_name || e.experiment_id.slice(0, 8) }}
            </h3>
            <span
              class="badge"
              :class="
                e.status === 'running'
                  ? 'active'
                  : e.status === 'completed'
                    ? 'completed'
                    : e.status
              "
            >
              {{
                e.status === "completed"
                  ? "已完成"
                  : e.status === "running"
                    ? "进行中"
                    : e.status === "paused"
                      ? "已暂停"
                      : e.status === "failed"
                        ? "运行失败"
                        : e.status
              }}
            </span>
          </div>
          <small class="muted"
            >启动时间：{{ date(e.started_at) }} · 实验 ID
            {{ e.experiment_id.slice(0, 8) }}…<template
              v-if="e.status === 'completed'"
            >
              · {{ e.success_count ?? "—" }} 项成功 /
              {{ e.failure_count ?? "—" }} 项失败</template
            ></small
          >
          <small
            v-if="e.can_retry"
            class="muted block mt-2xs"
          >
            补算会复用已有答案与评分，仅重试未完成项；不扣应用积分，仍消耗模型 API
            额度。
          </small>
          <div v-if="tracking(e)" class="progress-line">
            <progress
              :class="{ frozen: e.status === 'paused' }"
              :value="e.progress"
              max="1"
            />
            <span class="muted">{{ pct(e) }}%</span>
          </div>
          <p v-if="e.error" class="error mt-xs">
            {{ e.error }}
          </p>
        </div>
        <div class="row wrap">
          <button
            v-if="e.can_retry"
            class="button"
            :disabled="pendingActions.includes(e.experiment_id)"
            @click="action(e, 'retry')"
          >
            补算失败项
          </button>
          <button v-if="e.report_path" class="primary" @click="show(e)">
            查看评测报告</button
          ><button
            v-if="e.status === 'running'"
            class="button"
            @click="action(e, 'pause')"
          >
            暂停评测</button
          ><button
            v-if="e.status === 'paused'"
            class="button"
            :disabled="pendingActions.includes(e.experiment_id)"
            @click="action(e, 'resume')"
          >
            继续评测</button
          ><button
            v-if="deletable(e)"
            class="icon-button danger"
            aria-label="删除评测"
            title="删除评测记录"
            :disabled="pendingActions.includes(e.experiment_id)"
            @click="askDelete(e)"
          >
            <Icon name="delete" />
          </button>
        </div>
      </article>
      </div>
    </section>
    <Modal :open="!!report" :payload="report" title="评测对比报告" wide @close="report = ''" v-slot="{ payload }"
      ><iframe
        class="report-frame"
        :srcdoc="payload"
        sandbox="allow-scripts"
        title="评测结果报告"
    /></Modal>
    <Modal
      :open="!!deleteTarget"
      :payload="deleteTarget"
      title="删除评测记录"
      @close="deleteTarget = null"
      v-slot="{ payload }"
    >
      <p class="mb-xs">
        确定删除「{{
          payload?.experiment_name ||
          payload?.experiment_id?.slice(0, 8)
        }}」？
      </p>
      <p class="muted m-0">
        <template v-if="payload?.status === 'paused'">这会结束暂停中的任务。</template>
        这条记录及其检查点和报告文件会被永久删除，无法恢复。
      </p>
      <div class="row wrap modal-actions">
        <button class="button" @click="deleteTarget = null">取消</button>
        <button class="button danger-primary" @click="confirmDelete">
          确认删除
        </button>
      </div>
    </Modal>
    </LargeTitle>
  </section>
</template>
