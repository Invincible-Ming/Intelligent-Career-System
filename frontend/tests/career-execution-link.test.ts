// @vitest-environment jsdom
import { expect, it, vi, beforeEach, afterEach } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import { ref, nextTick } from "vue";
const callbacks = vi.hoisted(() => ({ complete: undefined as any }));
vi.mock("vue-router", async () => {
  const { reactive } = await import("vue");
  const route = reactive({
    params: { section: "match" },
    query: { run: "paused-run" },
  });
  return { useRoute: () => route, useRouter: () => ({ push: vi.fn() }) };
});
vi.mock("../src/composables/session", async () => {
  const { reactive } = await import("vue");
  return { session: reactive({ user: { id: "test" } }), notify: vi.fn() };
});
vi.mock("../src/lib/audio", () => ({
  Speaker: class {},
  preWarmAudio: vi.fn(),
  discardWarmedAudio: vi.fn(),
}));
vi.mock("../src/composables/job", () => ({
  useJob: (complete: any) => {
    callbacks.complete = complete;
    return {
      job: ref(undefined),
      pending: ref(false),
      resume: vi.fn(),
      start: vi.fn(),
      cancel: vi.fn(),
    };
  },
}));
vi.mock("../src/lib/api", () => ({
  api: vi.fn(),
}));
import { api } from "../src/lib/api";
import { useRoute } from "vue-router";
import { session } from "../src/composables/session";
import CareerView from "../src/views/CareerView.vue";
it("opens the linked review without executing it and requests all plan types in history", async () => {
  vi.mocked(api).mockImplementation(async (path) =>
    path === "/runs/paused-run"
      ? {
          run_id: "paused-run",
          task_type: "match",
          status: "paused",
          display_title: "示例公司 · 实习生",
          result: {},
        }
      : [],
  );
  const w = mount(CareerView, {
    global: {
      stubs: {
        RouterLink: true,
        Modal: {
          props: ["title", "open", "payload"],
          template:
            '<section v-if="open" role="dialog"><h2>{{title}}</h2><slot :payload="payload" /></section>',
        },
        Report: true,
      },
    },
  });
  await flushPromises();
  expect(w.get('[role="dialog"]').text()).toContain("请确认后继续");
  expect(api).toHaveBeenCalledWith(
    "/runs?limit=100&task_type=&summary=true",
    "GET",
    undefined,
    expect.any(AbortSignal),
  );
  w.unmount();
});

let wrapper: ReturnType<typeof mount> | undefined;
const route = useRoute() as any;
beforeEach(() => {
  route.params.section = "match";
  route.query.run = "paused-run";
  session.user!.id = "test";
  vi.mocked(api).mockReset();
});
afterEach(() => wrapper?.unmount());
function deferred() {
  let resolve!: (value: any) => void;
  const promise = new Promise<any>((r) => (resolve = r));
  return { promise, resolve };
}
const history = [
  {
    run_id: "new",
    display_title: "用户选择的新报告",
    task_type: "match",
    status: "completed",
  },
];
async function mountPage() {
  wrapper = mount(CareerView, {
    global: {
      stubs: {
        RouterLink: true,
        Report: true,
        Modal: {
          props: ["title", "open", "payload"],
          template:
            '<section v-if="open" role="dialog"><h2>{{title}}</h2><button aria-label="关闭" @click="$emit(\'close\')">关闭</button><slot :payload="payload" /></section>',
        },
      },
    },
  });
  // The match history is collapsed by default; open it so record assertions apply.
  await flushPromises();
  const toggle = wrapper.find(".fold-toggle");
  if (toggle.exists()) await toggle.trigger("click");
  return wrapper;
}
function responses(path: string) {
  if (path.startsWith("/runs?")) return history;
  if (path.startsWith("/runs/"))
    return {
      ...history[0],
      run_id: path.split("/").pop(),
      result: {},
      display_title: path.endsWith("/new") ? "用户选择的新报告" : "旧任务报告",
    };
  return [];
}
it("lists the saved question bank in mock interview and enables starting a session", async () => {
  route.params.section = "interview";
  route.query.run = undefined;
  const plan = {
    run_id: "saved-plan",
    task_type: "interview",
    status: "completed",
    display_title: "示例公司 · 算法实习生",
    created_at: "2026-11-20T15:43:00+08:00",
  };
  const match = {
    run_id: "done-match",
    task_type: "match",
    status: "completed",
    display_title: "示例公司 · 岗位匹配",
    created_at: "2026-11-20T15:00:00+08:00",
  };
  vi.mocked(api).mockImplementation(async (path) => {
    if (!path.startsWith("/runs?")) return [];
    const taskType = new URL(path, "http://localhost").searchParams.get("task_type") ?? "match";
    return [match, plan].filter((row) => !taskType || row.task_type === taskType);
  });
  const w = await mountPage();
  await flushPromises();
  expect(w.find('[aria-label="面试准备方式"]').exists()).toBe(false);
  const bank = w.get<HTMLSelectElement>(".choice-field select");
  expect(bank.get('option[value="saved-plan"]').text()).toContain(
    plan.display_title,
  );
  expect(bank.element.value).toBe("saved-plan");
  expect(w.findAll(".mode-grid button").every((button) => !button.element.disabled)).toBe(true);

  expect(w.find(".bank-creator-panel").exists()).toBe(false);
  await w.findAll("button").find((b) => b.text().includes("生成新题库"))!.trigger("click");
  expect(w.find(".bank-creator-panel").exists()).toBe(true);
  expect(w.get(".bank-creator-panel").text()).toContain("生成针对性面试题库");
});

it("does not replace a manual report selection with a late completion response", async () => {
  const late = deferred();
  vi.mocked(api).mockImplementation(async (path) =>
    path === "/runs/old" ? late.promise : responses(path),
  );
  const w = await mountPage();
  await flushPromises();
  const completing = callbacks.complete({ run_id: "old" });
  await flushPromises();
  await w.get(".history-title").trigger("click");
  await flushPromises();
  expect(w.get('[role="dialog"]').text()).toContain("用户选择的新报告");
  const oldSignal = vi
    .mocked(api)
    .mock.calls.find(([p]) => p === "/runs/old")![3];
  expect(oldSignal?.aborted).toBe(true);
  late.resolve({ run_id: "old", display_title: "旧任务报告", result: {} });
  await completing;
  expect(w.get('[role="dialog"]').text()).toContain("用户选择的新报告");
});
it("closing a report while completion refreshes history prevents it reopening", async () => {
  const refresh = deferred();
  vi.mocked(api).mockImplementation(async (path) => responses(path));
  const w = await mountPage();
  await flushPromises();
  vi.mocked(api).mockImplementation(async (path) =>
    path.startsWith("/runs?") ? refresh.promise : responses(path),
  );
  const completing = callbacks.complete({ run_id: "old" });
  await w.get('[aria-label="关闭"]').trigger("click");
  refresh.resolve(history);
  await completing;
  expect(w.find('[role="dialog"]').exists()).toBe(false);
  expect(vi.mocked(api).mock.calls.some(([p]) => p === "/runs/old")).toBe(
    false,
  );
});
it.each(["section", "account", "unmount"])(
  "ignores stale detail after %s changes",
  async (change) => {
    const late = deferred();
    vi.mocked(api).mockImplementation(async (path) =>
      path === "/runs/old" ? late.promise : responses(path),
    );
    const w = await mountPage();
    await flushPromises();
    const completing = callbacks.complete({ run_id: "old" });
    await flushPromises();
    if (change === "section") route.params.section = "learning";
    else if (change === "account") session.user!.id = "other";
    else w.unmount();
    await nextTick();
    expect(
      vi.mocked(api).mock.calls.find(([p]) => p === "/runs/old")![3]?.aborted,
    ).toBe(true);
    late.resolve({ run_id: "old", result: {}, display_title: "不应打开" });
    await completing;
    if (change !== "unmount")
      expect(w.find('[role="dialog"]').exists()).toBe(false);
  },
);
it("hides missing summary scores but displays a real zero score", async () => {
  let score: number | null = null;
  vi.mocked(api).mockImplementation(async (path) =>
    path.startsWith("/runs?")
      ? history.map((r) => ({ ...r, summary_score: score }))
      : responses(path),
  );
  const w = await mountPage();
  await flushPromises();
  expect(w.find(".mini-score").exists()).toBe(false);
  score = 0;
  // 刷新按钮已并入折叠开关：收起再展开会重新拉取最新数据。
  await w.get(".fold-toggle").trigger("click");
  await flushPromises();
  await w.get(".fold-toggle").trigger("click");
  await flushPromises();
  expect(w.get(".mini-score").text()).toBe("0分");
});
it("renders tailor-resume and resume-evidence-check skill links in completed match report", async () => {
  route.query.run = "match-done";
  vi.mocked(api).mockImplementation(async (path) =>
    path === "/runs/match-done"
      ? {
          run_id: "match-done",
          task_type: "match",
          status: "completed",
          display_title: "目标公司 · RAG 研发",
          result: { summary: "匹配度良好" },
        }
      : [],
  );
  wrapper = mount(CareerView, {
    global: {
      stubs: {
        RouterLink: {
          props: ["to"],
          template: '<a :data-to="JSON.stringify(to)"><slot /></a>',
        },
        Modal: {
          props: ["title", "open", "payload"],
          template:
            '<section v-if="open" role="dialog"><slot :payload="payload" /></section>',
        },
        Report: true,
      },
    },
  });
  await flushPromises();
  const targets = wrapper
    .findAll('[role="dialog"] a')
    .map((a) => a.attributes("data-to"));
  expect(targets).toContain(
    JSON.stringify({
      path: "/chat",
      query: { skill: "tailor-resume", context: "match-done" },
    }),
  );
  expect(targets).toContain(
    JSON.stringify({
      path: "/chat",
      query: { skill: "resume-evidence-check", context: "match-done" },
    }),
  );
  expect(targets).toContain(
    JSON.stringify({
      path: "/chat",
      query: { skill: "learning-sprint-coach", context: "match-done" },
    }),
  );
  expect(targets).toContain(
    JSON.stringify({
      path: "/chat",
      query: { skill: "career-strategy-diagnosis", context: "match-done" },
    }),
  );
});

it("renders learning-sprint-coach link in completed learning plan modal", async () => {
  route.query.run = "plan-done";
  vi.mocked(api).mockImplementation(async (path) =>
    path === "/runs/plan-done"
      ? {
          run_id: "plan-done",
          task_type: "learning_plan",
          status: "completed",
          display_title: "Agent 后端研发 · 学习计划",
          result: { target_role: "Agent 后端研发", summary: "分四周补强", items: [] },
        }
      : [],
  );
  wrapper = mount(CareerView, {
    global: {
      stubs: {
        RouterLink: {
          props: ["to"],
          template: '<a :data-to="JSON.stringify(to)"><slot /></a>',
        },
        Modal: {
          props: ["title", "open", "payload"],
          template:
            '<section v-if="open" role="dialog"><slot :payload="payload" /></section>',
        },
        Report: true,
      },
    },
  });
  await flushPromises();
  const targets = wrapper
    .findAll('[role="dialog"] a')
    .map((a) => a.attributes("data-to"));
  expect(targets).toContain(
    JSON.stringify({
      path: "/chat",
      query: { skill: "learning-sprint-coach", context: "plan-done" },
    }),
  );
});

it("confirms match record deletion in the in-app modal instead of native confirm", async () => {
  route.query.run = undefined;
  const nativeConfirm = vi.fn(() => false);
  vi.stubGlobal("confirm", nativeConfirm);
  vi.mocked(api).mockImplementation(async (path, method) => {
    if (method === "DELETE") return {};
    if (path.startsWith("/runs?")) return history;
    return [];
  });
  const w = await mountPage();
  await flushPromises();
  await w.get('[aria-label="删除匹配"]').trigger("click");
  const dialog = w.get('[role="dialog"]');
  expect(dialog.text()).toContain("删除分析记录");
  expect(api).not.toHaveBeenCalledWith("/runs/new", "DELETE");
  await dialog.findAll("button").find((b) => b.text() === "确认删除")!.trigger("click");
  await flushPromises();
  expect(nativeConfirm).not.toHaveBeenCalled();
  expect(api).toHaveBeenCalledWith("/runs/new", "DELETE");
  vi.unstubAllGlobals();
});
