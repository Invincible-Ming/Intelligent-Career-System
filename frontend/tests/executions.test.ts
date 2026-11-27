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
vi.mock("../src/lib/api", () => ({
  api: vi.fn(),
  qs: (p: any) =>
    "?" +
    new URLSearchParams(
      Object.entries(p).filter(([, v]) => v !== undefined) as string[][],
    ).toString(),
}));
import { api } from "../src/lib/api";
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
it("shows saved execution detail and polls active work without starting model requests", async () => {
  const w = page();
  await flushPromises();
  expect(w.text()).toContain("审核后继续");
  expect(w.text()).toContain("正在生成报告");
  expect(w.find('a[href="/career/match"]').exists()).toBe(true);
  vi.mocked(api).mockImplementation(async (path) =>
    path.includes("?")
      ? { items: [item], has_more: false }
      : { ...detail, status: "completed", stage: "结果已保存" },
  );
  await vi.advanceTimersByTimeAsync(5000);
  await flushPromises();
  expect(w.text()).toContain("结果已保存");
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
it("polls a finished report only until its workspace export is ready", async () => {
  const exported = {
    ...detail,
    status: "completed",
    workspace: { status: "processing", files: [] },
  };
  vi.mocked(api).mockImplementation(async (path) =>
    path.includes("?") ? { items: [item], has_more: false } : exported,
  );
  page();
  await flushPromises();
  vi.mocked(api).mockImplementation(async (path) =>
    path.includes("?")
      ? { items: [item], has_more: false }
      : { ...exported, workspace: { status: "ready", files: [] } },
  );
  await vi.advanceTimersByTimeAsync(5000);
  await flushPromises();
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
  expect(w.find('a[href="/chat/owned"]').exists()).toBe(true);
  expect(w.get('select option[value="skill"]').text()).toBe("求职技能");
  const calls = vi.mocked(api).mock.calls.length;
  await vi.advanceTimersByTimeAsync(10000);
  expect(api).toHaveBeenCalledTimes(calls);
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
