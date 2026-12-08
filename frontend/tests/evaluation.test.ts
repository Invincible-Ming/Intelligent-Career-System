// @vitest-environment jsdom
import { beforeEach, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";

vi.mock("../src/composables/session", () => ({
  session: { user: { id: "admin", is_admin: true }, options: {} },
  notify: vi.fn(),
}));
vi.mock("../src/lib/api", () => ({
  api: vi.fn(),
  qs: () => "",
  download: vi.fn(),
}));

import { api } from "../src/lib/api";
import EvaluationView from "../src/views/EvaluationView.vue";

const running = {
  experiment_id: "run-1",
  experiment_name: "exp_running",
  status: "running",
  progress: 0.42,
  started_at: 1762920000,
};
const paused = { ...running, experiment_id: "pause-1", status: "paused" };
const done = {
  experiment_id: "done-1",
  experiment_name: "exp_done",
  status: "completed",
  progress: 1,
  report_path: "evaluation_reports/a.html",
  started_at: 1762920000,
};
const datasets = [
  {
    filename: "public_regression_3.json",
    name: "公共回归",
    case_count: 3,
    description: "试跑",
    required_document_scope: "public",
  },
  {
    filename: "public_holdout_60.json",
    name: "公共知识库 · 60 题留出验证",
    case_count: 60,
    description: "已核对原文，待独立人工复核",
    required_document_scope: "public",
  },
];
const policy = {
  search_mode: "hybrid",
  context_mode: "chat",
  reference_window: "query",
  candidate_k: 20,
  fusion_k: 20,
  top_k: 4,
  enable_reranker: true,
  reranker_top_k: 5,
  rrf_dense_weight: 1,
  rrf_bm25_weight: 1,
  overlap_filter: true,
  overlap_threshold: 0.9,
  rerank_min_score: 0.01,
  rerank_keep_ratio: 0.15,
  reference_max_chars: 600,
  context_budget_bytes: 18000,
};

async function mountPage() {
  const w = mount(EvaluationView, {
    global: {
      stubs: {
        Icon: true,
        Modal: {
          props: ["title", "open", "payload"],
          emits: ["close"],
          template:
            '<section v-if="open" role="dialog"><h2>{{ title }}</h2><slot :payload="payload" /></section>',
        },
      },
    },
  });
  // History is collapsed by default; open it so the record assertions apply.
  await flushPromises();
  const toggle = w.find(".fold-toggle");
  if (toggle.exists()) await toggle.trigger("click");
  return w;
}
function respond(rows: unknown[]) {
  vi.mocked(api).mockImplementation(async (path: string) =>
    path === "/evaluation/datasets"
      ? datasets
      : path === "/evaluation/chat-policy"
        ? policy
        : rows,
  );
}
beforeEach(() => {
  vi.mocked(api).mockReset();
});

it("offers explicit retry only when a durable checkpoint has missing work", async () => {
  respond([{ ...done, can_retry: true, success_count: 79, failure_count: 1 }]);
  const w = await mountPage();
  await flushPromises();
  expect(w.text()).toContain("79 项成功 / 1 项失败");
  expect(w.text()).toContain("仅重试未完成项");
  expect(
    vi.mocked(api).mock.calls.some(([path]) => path.endsWith("/retry")),
  ).toBe(false);
  const retry = w.findAll("button").find((b) => b.text() === "补算失败项")!;
  await retry.trigger("click");
  await flushPromises();
  expect(api).toHaveBeenCalledWith(
    "/evaluation/experiments/done-1/retry",
    "POST",
  );
  w.unmount();
});

it("does not offer checkpoint retry for old reports or active experiments", async () => {
  respond([done, running, paused]);
  const w = await mountPage();
  await flushPromises();
  expect(w.findAll("button").some((b) => b.text() === "补算失败项")).toBe(
    false,
  );
  w.unmount();
});

it("shows frozen progress and offers confirmed deletion while paused", async () => {
  respond([paused]);
  const w = await mountPage();
  await flushPromises();
  const bar = w.find(".progress-line progress");
  expect(bar.exists()).toBe(true);
  expect(bar.classes()).toContain("frozen");
  expect(bar.attributes("value")).toBe("0.42");
  expect(w.find(".progress-line").text()).toContain("42%");
  expect(w.findAll("button").some((b) => b.text() === "继续评测")).toBe(true);
  await w.get('[aria-label="删除评测"]').trigger("click");
  expect(w.get('[role="dialog"]').text()).toContain("这会结束暂停中的任务");
  expect(api).not.toHaveBeenCalledWith("/evaluation/experiments/pause-1", "DELETE");
  await w.findAll("button").find((b) => b.text() === "确认删除")!.trigger("click");
  await flushPromises();
  expect(api).toHaveBeenCalledWith("/evaluation/experiments/pause-1", "DELETE");
  w.unmount();
});

it("shows a live bar but no delete for a running experiment", async () => {
  respond([running]);
  const w = await mountPage();
  await flushPromises();
  const bar = w.find(".progress-line progress");
  expect(bar.exists()).toBe(true);
  expect(bar.classes()).not.toContain("frozen");
  expect(w.find('[aria-label="删除评测"]').exists()).toBe(false);
  w.unmount();
});

it("offers delete only for a finished experiment", async () => {
  respond([done]);
  const w = await mountPage();
  await flushPromises();
  expect(w.find('[aria-label="删除评测"]').exists()).toBe(true);
  expect(w.find(".progress-line").exists()).toBe(false);
  expect(w.text()).toContain("已完成");
  expect(w.text()).toContain("实验 ID");
  expect(w.text()).not.toContain("刷新状态");
  w.unmount();
});

it("confirms deletion in the in-app dialog instead of a native confirm", async () => {
  const nativeConfirm = vi.fn(() => false);
  vi.stubGlobal("confirm", nativeConfirm);
  respond([done]);
  const w = await mountPage();
  await flushPromises();
  expect(w.find('[role="dialog"]').exists()).toBe(false);
  await w.get('[aria-label="删除评测"]').trigger("click");
  const dialog = w.find('[role="dialog"]');
  expect(dialog.exists()).toBe(true);
  expect(dialog.text()).toContain("会被永久删除");
  await w
    .findAll("button")
    .find((b) => b.text() === "确认删除")!
    .trigger("click");
  await flushPromises();
  expect(nativeConfirm).not.toHaveBeenCalled();
  expect(api).toHaveBeenCalledWith("/evaluation/experiments/done-1", "DELETE");
  expect(w.find('[role="dialog"]').exists()).toBe(false);
  w.unmount();
  vi.unstubAllGlobals();
});

it("keeps polling after one transient network failure", async () => {
  vi.useFakeTimers();
  let calls = 0;
  vi.mocked(api).mockImplementation(async (path: string) => {
    if (path === "/evaluation/datasets") return datasets;
    if (path === "/evaluation/chat-policy") return policy;
    if (path === "/evaluation/experiments") {
      calls += 1;
      // call 1 = the fold toggle's eager refresh, call 2 = the first poll,
      // call 3 = the scheduled poll that fails, call 4 = its backoff retry.
      if (calls === 3)
        throw Object.assign(new Error("网络异常"), { status: 503 });
      return [running];
    }
    return [];
  });
  const w = await mountPage();
  await vi.advanceTimersByTimeAsync(0);
  expect(calls).toBe(2);
  // Toggle 刷新与首次轮询各占一次；第三次失败后排 2.5s 退避重试，轮询不能就此停摆。
  await vi.advanceTimersByTimeAsync(5000);
  expect(calls).toBe(3);
  await vi.advanceTimersByTimeAsync(2500);
  expect(calls).toBe(4);
  w.unmount();
  vi.useRealTimers();
});

it("allows starting a new experiment while another one is paused", async () => {
  respond([paused]);
  const w = await mountPage();
  await flushPromises();
  const start = w.findAll("button").find((b) => b.text() === "启动评测实验");
  expect(start).toBeDefined();
  expect(start!.attributes("disabled")).toBeUndefined();
  expect(w.text()).toContain("已有暂停中的实验，新实验会并行运行");
  w.unmount();
});

it("defaults to the current RAG retrieval strategy as a single evaluation group", async () => {
  respond([]);
  const w = await mountPage();
  await flushPromises();
  await w.get("form").trigger("submit");
  await flushPromises();
  const call = vi
    .mocked(api)
    .mock.calls.find(
      (c) => c[0] === "/evaluation/experiments" && c[1] === "POST",
    )!;
  const config = (call[2] as any).experiment_config;
  expect(config.baseline.name).toBe("rag_current");
  expect(
    vi.mocked(api).mock.calls.filter((c) => c[0] === "/evaluation/chat-policy"),
  ).toHaveLength(2);
  expect(config.variants).toEqual([]);
  expect(config.baseline.search).toMatchObject({
    context_mode: "chat",
    reference_window: "query",
    candidate_k: 20,
    top_k: 4,
    rerank_min_score: 0.01,
    rerank_keep_ratio: 0.15,
    overlap_filter: true,
  });
  expect(w.text()).toContain("3 题 × 1 组");
  w.unmount();
});

it("offers the public comparison designs without the retired controls", async () => {
  respond([]);
  const w = await mountPage();
  expect(w.find('input[value="wiki_ablation"]').exists()).toBe(true);
  expect(w.find('input[value="topk_ablation"]').exists()).toBe(true);
  expect(w.text()).not.toContain("聊天引用窗口对比");
  expect(w.text()).not.toContain("聊天弱相关过滤对比");
  expect(w.text()).not.toContain("检索重叠过滤对比");
  w.unmount();
});

it("submits Top-4 and Top-6 with only the final evidence limits changed", async () => {
  respond([]);
  const w = await mountPage();
  await w.get('input[value="public_holdout_60.json"]').setValue(true);
  await w.get('input[value="topk_ablation"]').setValue(true);
  await w.get("form").trigger("submit");
  await flushPromises();
  const call = vi.mocked(api).mock.calls.find(
    ([path, method]) => path === "/evaluation/experiments" && method === "POST",
  )!;
  const config = (call[2] as any).experiment_config;
  expect(config).toMatchObject({
    design: "topk_ablation", case_limit: 60, document_scope: "public",
    baseline: { name: "Top-4", search: { top_k: 4, reranker_top_k: 4, rerank_keep_ratio: 0.15 } },
    variants: [{ name: "Top-6" }],
  });
  expect(config.variants[0].search).toEqual({ ...config.baseline.search, top_k: 6, reranker_top_k: 6 });
  w.unmount();
});

it("defaults the public holdout to two Wiki comparison arms with the same original retrieval", async () => {
  respond([]);
  const w = await mountPage();
  await flushPromises();
  await w.get('input[value="public_holdout_60.json"]').setValue(true);
  expect(w.text()).toContain("60 题 × 2 组");
  expect(w.text()).toContain("首字 P50/P95");
  await w.get("form").trigger("submit");
  await flushPromises();
  const call = vi.mocked(api).mock.calls.find(
    ([path, method]) => path === "/evaluation/experiments" && method === "POST",
  )!;
  const config = (call[2] as any).experiment_config;
  expect(config).toMatchObject({
    design: "wiki_ablation", document_scope: "public", case_limit: 60,
    test_dataset_path: "public_holdout_60.json",
    baseline: { name: "仅原文", search: { enable_reranker: true, rerank_keep_ratio: 0.15 } },
    variants: [{ name: "原文＋Wiki", search: { enable_reranker: true } }],
  });
  expect(config.variants[0].search).toEqual(config.baseline.search);
  w.unmount();
});

it("can still select the two-group rerank comparison", async () => {
  respond([]);
  const w = await mountPage();
  await w.get('input[value="public_holdout_60.json"]').setValue(true);
  await w.get('input[value="rerank_ablation"]').setValue(true);
  await w.get("form").trigger("submit");
  await flushPromises();
  const call = vi.mocked(api).mock.calls.find(
    ([path, method]) => path === "/evaluation/experiments" && method === "POST",
  )!;
  const config = (call[2] as any).experiment_config;
  expect(config.design).toBe("rerank_ablation");
  expect(config.baseline.search).toMatchObject({ enable_reranker: false, rerank_min_score: null, rerank_keep_ratio: 0 });
  expect(config.variants[0].search).toEqual({ ...config.baseline.search, enable_reranker: true });
  w.unmount();
});

it("ablation changes only the retrieval switches and uses the current RAG reference policy", async () => {
  respond([]);
  const w = await mountPage();
  await flushPromises();
  await w.get('input[value="ablation"]').setValue(true);
  expect(w.text()).toContain("四组统一关闭绝对与相对分数过滤");
  expect(w.text()).toContain("3 题 × 4 组");
  await w.get("form").trigger("submit");
  await flushPromises();
  const call = vi
    .mocked(api)
    .mock.calls.find(
      (c) => c[0] === "/evaluation/experiments" && c[1] === "POST",
    )!;
  const config = (call[2] as any).experiment_config;
  expect(config.design).toBe("retrieval_ablation");
  const groups = [config.baseline, ...config.variants];
  expect(
    groups.map((g: any) => [g.search.search_mode, g.search.enable_reranker]),
  ).toEqual([
    ["bm25", false],
    ["dense", false],
    ["hybrid", false],
    ["hybrid", true],
  ]);
  const common = groups.map((g: any) => {
    const { search_mode, enable_reranker, ...rest } = g.search;
    return rest;
  });
  expect(
    common.every(
      (row: any) => JSON.stringify(row) === JSON.stringify(common[0]),
    ),
  ).toBe(true);
  expect(common[0]).toMatchObject({
    context_mode: "chat",
    reference_window: "query",
    candidate_k: 20,
    top_k: 4,
    reranker_top_k: 4,
    overlap_filter: true,
    rerank_min_score: null,
    rerank_keep_ratio: 0,
  });
  w.unmount();
});
