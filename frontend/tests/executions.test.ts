// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { reactive } from "vue";
const { route } = vi.hoisted(() => ({
  route: { params: {} as Record<string, string> },
}));
vi.mock("vue-router", () => ({
  useRoute: () => route,
  useRouter: () => ({ push: vi.fn() }),
}));
vi.mock("../src/composables/session", () => ({ notify: vi.fn() }));
vi.mock("../src/lib/events", () => ({ canSubscribeEvents: vi.fn(), subscribeEvents: vi.fn() }));
vi.mock("../src/lib/api", () => ({
  api: vi.fn(),
  qs: (p: any) =>
    "?" +
    new URLSearchParams(
      Object.entries(p).filter(([, v]) => v !== undefined) as string[][],
    ).toString(),
}));
import { api } from "../src/lib/api";
import { canSubscribeEvents, subscribeEvents } from "../src/lib/events";
import ExecutionsView from "../src/views/ExecutionsView.vue";
const item = {
  execution_id: "run:demo",
  kind: "match",
  title: "示例公司 · 开发实习生",
  status: "running",
  created_at: "2026-11-13T09:00:00Z",
};
const detail = {
  ...item,
  stage: "正在生成报告",
  attempts: [
    {
      job_id: "job1",
      kind: "resume",
      status: "running",
      message: "审核后继续",
      created_at: item.created_at,
    },
  ],
  tools: [],
  related: [],
  result: null,
  next_action: { href: "/career/match", label: "打开岗位匹配" },
};
let wrapper: ReturnType<typeof mount>;
beforeEach(() => {
  vi.useFakeTimers();
  vi.mocked(canSubscribeEvents).mockReset().mockReturnValue(false);
  vi.mocked(subscribeEvents).mockReset();
  route.params = reactive({ id: "run:demo" });
  vi.mocked(api)
    .mockReset()
    .mockImplementation(async (path) =>
      path.includes("?") ? { items: [item], has_more: false } : detail,
    );
});
afterEach(() => {
  wrapper?.unmount();
  vi.useRealTimers();
  vi.restoreAllMocks();
});
function page() {
  wrapper = mount(ExecutionsView, {
    global: {
      stubs: {
        RouterLink: { props: ["to"], template: '<a :href="to"><slot /></a>' },
        Report: true,
      },
    },
  });
  return wrapper;
}
function enableEventStream() {
  const flights: { path: string; deliver: (state: any) => void; disconnect: () => void; signal?: AbortSignal }[] = [];
  vi.mocked(canSubscribeEvents).mockReturnValue(true);
  vi.mocked(subscribeEvents).mockImplementation((path, deliver, signal) => new Promise<void>((resolve) => {
    flights.push({ path, deliver, disconnect: resolve, signal });
    signal?.addEventListener("abort", () => resolve(), { once: true });
  }));
  return flights;
}

it("uses pushed status instead of polling and fetches the completed result once", async () => {
  const flights = enableEventStream();
  const path = "/executions/run%3Ademo";
  let resolveResult!: (row: any) => void;
  let opened = false;
  vi.mocked(api).mockImplementation(async (url) => {
    if (url.includes("?")) return { items: [item], has_more: false };
    expect(url).toBe(path);
    if (!opened) {
      opened = true;
      return detail;
    }
    return new Promise((resolve) => { resolveResult = resolve; });
  });
  const w = page();
  await flushPromises();
  expect(flights.map((f) => f.path)).toEqual([path + "/events"]);
  flights[0].deliver({ execution_id: item.execution_id, status: "running", stage: "收到进度推送" });
  await vi.advanceTimersByTimeAsync(20000);
  expect(w.text()).toContain("收到进度推送");
  expect(api).toHaveBeenCalledTimes(2);

  const completed = { execution_id: item.execution_id, status: "completed", stage: "结果已保存" };
  flights[0].deliver(completed);
  flights[0].deliver(completed);
  flights[0].disconnect();
  await flushPromises();
  resolveResult({ ...detail, ...completed, result: { synthetic_history: "x".repeat(1_000_000) } });
  await flushPromises();
  await vi.advanceTimersByTimeAsync(15000);
  expect(w.text()).toContain("已保存的结果");
  expect(vi.mocked(api).mock.calls.filter(([url]) => url === path)).toHaveLength(2);
  expect(vi.mocked(api).mock.calls.some(([url]) => url.endsWith("/status"))).toBe(false);
});

it("falls back to light polling on disconnect and resumes push delivery after backoff", async () => {
  const flights = enableEventStream();
  const path = "/executions/run%3Ademo";
  vi.mocked(api).mockImplementation(async (url) => {
    if (url.includes("?")) return { items: [item], has_more: false };
    if (url === path + "/status") return { execution_id: item.execution_id, status: "running", stage: "轮询恢复进度" };
    return detail;
  });
  const w = page();
  await flushPromises();
  flights[0].disconnect();
  await flushPromises();
  await vi.advanceTimersByTimeAsync(5000);
  expect(api).toHaveBeenLastCalledWith(path + "/status");
  expect(w.text()).toContain("轮询恢复进度");
  await vi.advanceTimersByTimeAsync(10000);
  expect(flights).toHaveLength(2);
  const calls = vi.mocked(api).mock.calls.length;
  flights[1].deliver({
    execution_id: item.execution_id, status: "paused", requires_confirmation: true, stage: "等待你确认后继续",
    latest_attempt: { ...detail.attempts[0], status: "completed" },
  });
  await flushPromises();
  expect(w.get(".execution-detail .badge").text()).toBe("待审核");
  expect(flights[1].signal?.aborted).toBe(true);
  await vi.advanceTimersByTimeAsync(15000);
  expect(api).toHaveBeenCalledTimes(calls);
});

it("loads detail only after selecting a card and keeps a paused run pending review", async () => {
  route.params = reactive({});
  const paused = { ...item, execution_id: "run:paused", title: "等待确认的任务", status: "paused" };
  vi.mocked(api).mockImplementation(async (path) => {
    if (path.includes("?")) return { items: [item, paused], has_more: false };
    return {
      ...detail,
      ...paused,
      stage: "等待你确认后继续",
      attempts: [{ ...detail.attempts[0], status: "completed" }],
      result: { synthetic_history: "x".repeat(1_000_000) },
      next_action: { href: "/career/match?run=paused", label: "返回岗位匹配审核" },
    };
  });
  const w = page();
  await flushPromises();
  await vi.advanceTimersByTimeAsync(10000);
  expect(vi.mocked(api).mock.calls.map(([path]) => path)).toEqual(["/executions?offset=0&limit=20"]);
  const card = w.get('a[href="/executions/run:paused"]');
  expect(card.get(".badge").text()).toBe("待审核");
  route.params.id = card.attributes("href").split("/").at(-1)!;
  await flushPromises();
  expect(api).toHaveBeenLastCalledWith("/executions/run%3Apaused");
  expect(w.text()).toContain("等待你确认后继续");
  expect(w.get('a[href="/career/match?run=paused"]').text()).toBe("返回岗位匹配审核");
  await vi.advanceTimersByTimeAsync(10000);
  expect(api).toHaveBeenCalledTimes(2);
});

it("polls only status for active work and fetches one more full detail on completion", async () => {
  const path = "/executions/run%3Ademo";
  let completed = false;
  vi.mocked(api).mockImplementation(async (url) => {
    if (url.includes("?")) return { items: [item], has_more: false };
    if (url === path + "/status") return {
      execution_id: item.execution_id,
      status: completed ? "completed" : "running",
      stage: completed ? "结果已保存" : "正在核对报告",
    };
    return completed ? { ...detail, status: "completed", stage: "结果已保存",
      result: { synthetic_history: "x".repeat(1_000_000) } } : detail;
  });
  const w = page();
  await flushPromises();
  expect(w.text()).toContain("审核后继续");
  expect(w.text()).toContain("正在生成报告");
  expect(w.find('a[href="/career/match"]').exists()).toBe(true);
  await vi.advanceTimersByTimeAsync(10000);
  expect(w.text()).toContain("正在核对报告");
  expect(vi.mocked(api).mock.calls.filter(([url]) => url === path)).toHaveLength(1);
  expect(vi.mocked(api).mock.calls.filter(([url]) => url === path + "/status")).toHaveLength(2);
  completed = true;
  await vi.advanceTimersByTimeAsync(5000);
  await flushPromises();
  expect(w.text()).toContain("结果已保存");
  expect(w.text()).toContain("已保存的结果");
  expect(vi.mocked(api).mock.calls.filter(([url]) => url === path)).toHaveLength(2);
  const calls = vi.mocked(api).mock.calls.length;
  await vi.advanceTimersByTimeAsync(10000);
  expect(api).toHaveBeenCalledTimes(calls);
  expect(
    vi
      .mocked(api)
      .mock.calls.every(
        (args) => args.length === 1 && args[0].startsWith("/executions"),
      ),
  ).toBe(true);
});
it("updates a run to pending review even when its delivery completed", async () => {
  const path = "/executions/run%3Ademo";
  vi.mocked(api).mockImplementation(async (url) => {
    if (url.includes("?")) return { items: [item], has_more: false };
    if (url === path + "/status") return {
      execution_id: item.execution_id, status: "paused", stage: "等待你确认后继续",
      requires_confirmation: true,
      latest_attempt: { ...detail.attempts[0], status: "completed" },
      next_action: { href: "/career/match?run=demo", label: "返回岗位匹配审核" },
    };
    return detail;
  });
  const w = page();
  await flushPromises();
  await vi.advanceTimersByTimeAsync(15000);
  expect(w.get(".execution-card .badge").text()).toBe("待审核");
  expect(w.get(".execution-detail .badge").text()).toBe("待审核");
  expect(w.text()).toContain("等待你确认后继续");
  expect(w.get('a[href="/career/match?run=demo"]').text()).toBe("返回岗位匹配审核");
  expect(vi.mocked(api).mock.calls.filter(([url]) => url === path)).toHaveLength(1);
  expect(vi.mocked(api).mock.calls.filter(([url]) => url === path + "/status")).toHaveLength(1);
});
it("polls a finished report only until its workspace export is ready", async () => {
  const path = "/executions/run%3Ademo";
  const exported = {
    ...detail,
    status: "completed",
    workspace: { status: "processing", generation: 1, files: [] },
  };
  const ready = { status: "ready", generation: 1, ready_generation: 1, files: [] };
  vi.mocked(api).mockImplementation(async (url) => {
    if (url.includes("?")) return { items: [item], has_more: false };
    if (url === path + "/status") return { execution_id: item.execution_id, status: "completed", workspace: ready };
    if (url === path + "/workspace") return ready;
    return exported;
  });
  page();
  await flushPromises();
  await vi.advanceTimersByTimeAsync(5000);
  await flushPromises();
  expect(api).toHaveBeenCalledWith(path + "/workspace");
  expect(vi.mocked(api).mock.calls.filter(([url]) => url === path)).toHaveLength(1);
  const calls = vi.mocked(api).mock.calls.length;
  await vi.advanceTimersByTimeAsync(10000);
  expect(api).toHaveBeenCalledTimes(calls);
});
it("paginates server results and resets to the first page when filtering", async () => {
  vi.mocked(api).mockImplementation(async (path) =>
    path.includes("?") ? { items: [item], has_more: true } : detail,
  );
  const w = page();
  await flushPromises();
  await w
    .findAll("button")
    .find((b) => b.text().includes("下一页"))!
    .trigger("click");
  await flushPromises();
  expect(api).toHaveBeenCalledWith("/executions?offset=20&limit=20");
  await w.get("select").setValue("practice");
  await flushPromises();
  expect(api).toHaveBeenCalledWith(
    "/executions?offset=0&limit=20&kind=practice",
  );
});
it("shows a saved skill answer and acceptance receipt without replaying it", async () => {
  const saved = {
    ...detail,
    kind: "skill",
    status: "completed",
    result: null,
    answer: "这是验收后的交付",
    skill_acceptance: { status: "passed", evidence: [], checks: [] },
    next_action: { href: "/chat/owned", label: "返回对话" },
  };
  vi.mocked(api).mockImplementation(async (path) =>
    path.includes("?") ? { items: [], has_more: false } : saved,
  );
  const w = page();
  await flushPromises();
  expect(w.text()).toContain("已完成技能验收");
  expect(w.text()).toContain("这是验收后的交付");
  expect(w.text()).not.toContain("重跑结构验收");
  expect(w.find('a[href="/chat/owned"]').exists()).toBe(true);
  expect(w.get('select option[value="skill"]').text()).toBe("求职技能");
  const calls = vi.mocked(api).mock.calls.length;
  await vi.advanceTimersByTimeAsync(10000);
  expect(api).toHaveBeenCalledTimes(calls);
});
it("loads the original draft on demand and keeps its replay separate from the final receipt", async () => {
  const saved = {
    ...detail,
    kind: "skill",
    status: "completed",
    has_skill_draft: true,
    answer: "已保存的交付",
    skill_acceptance: { status: "passed", evidence: [], checks: [] },
  };
  vi.mocked(api).mockImplementation(async (path) => {
    if (path.includes("?")) return { items: [], has_more: false };
    if (path.endsWith("/skill-draft")) {
      return {
        draft: "本周任务清单",
        aligned_draft: "本周期任务清单",
        status: "needs_revision",
        issues: ["学习交付章节不完整"],
        missing_sections: ["自测与验收标准"],
      };
    }
    return saved;
  });
  const w = page();
  await flushPromises();
  expect(vi.mocked(api).mock.calls.some(([path]) => path.endsWith("/skill-draft"))).toBe(false);
  await w.findAll("button").find((button) => button.text() === "重跑结构验收")!.trigger("click");
  await flushPromises();
  expect(w.text()).toContain("查看原始初稿");
  expect(w.text()).toContain("查看标题对齐后的初稿");
  expect(w.text()).toContain("未通过的章节：自测与验收标准");
  expect(w.text()).toContain("已完成技能验收");
  expect(w.text()).toContain("已保存的交付");
});
it("ignores late detail responses after navigation and clears polling on leave", async () => {
  let resolve: (r: any) => void = () => {};
  vi.mocked(api).mockImplementation(async (path) =>
    path.includes("?")
      ? { items: [], has_more: false }
      : new Promise((r) => {
          resolve = r;
        }),
  );
  const w = page();
  await flushPromises();
  route.params.id = "";
  await flushPromises();
  resolve(detail);
  await flushPromises();
  expect(w.text()).not.toContain("正在生成报告");
  expect(w.text()).toContain("选择一条记录");
  w.unmount();
  const calls = vi.mocked(api).mock.calls.length;
  await vi.advanceTimersByTimeAsync(10000);
  expect(api).toHaveBeenCalledTimes(calls);
});

it("shows durable memory and requires explicit confirmation before retrying uncertain work", async () => {
  const uncertain = {
    ...detail,
    status: "failed",
    task_memory: {
      goal: "根据简历评估岗位匹配",
      next_step: "等待确认后重试",
      completed_steps: ["resume_agent", "jd_agent"],
      open_questions: ["上次调用结果未确认"],
      decisions: [],
    },
    attempts: [
      { ...detail.attempts[0], status: "failed", retry_required: true },
    ],
  };
  vi.mocked(api).mockImplementation(async (path) =>
    path.includes("?") ? { items: [item], has_more: false } : uncertain,
  );
  const confirmation = vi.spyOn(window, "confirm").mockReturnValue(false);
  const w = page();
  await flushPromises();
  expect(w.text()).toContain("根据简历评估岗位匹配");
  expect(w.text()).toContain("简历分析、岗位分析");
  const retry = w
    .findAll("button")
    .find((b) => b.text() === "确认费用风险并继续")!;
  await retry.trigger("click");
  expect(vi.mocked(api).mock.calls.some((args) => args[1] === "POST")).toBe(
    false,
  );
  confirmation.mockReturnValue(true);
  await retry.trigger("click");
  await flushPromises();
  expect(api).toHaveBeenCalledWith("/mobile/jobs/job1/retry", "POST", {
    accept_repeat_cost: true,
  });
  expect(confirmation.mock.calls[0][0]).toContain("可能再次计费");
});
it.each([
  ["insufficient_credits", "补充积分后继续", false],
  ["daily_budget", "预算恢复后继续", false],
  ["uncertain", "确认费用风险并继续", true],
])("retries %s with the correct consent requirement", async (code, label, needsConsent) => {
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
  vi.mocked(api).mockImplementation(async (path) =>
    path.includes("?") ? { items: [item], has_more: false } : {
      ...detail,
      status: "failed",
      attempts: [{ ...detail.attempts[0], status: "failed", retry_required: true, failure_code: code }],
    },
  );
  const w = page();
  await flushPromises();
  await w.findAll("button").find((b) => b.text() === label)!.trigger("click");
  await flushPromises();
  expect(confirm).toHaveBeenCalledTimes(needsConsent ? 1 : 0);
  expect(api).toHaveBeenCalledWith("/mobile/jobs/job1/retry", "POST", { accept_repeat_cost: needsConsent });
});
