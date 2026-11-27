// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import { reactive } from "vue";
const { route, replace } = vi.hoisted(() => ({
  route: { query: {} as Record<string, string> },
  replace: vi.fn(),
}));
vi.mock("vue-router", () => ({
  useRoute: () => route,
  useRouter: () => ({ replace }),
}));
vi.mock("../src/composables/session", () => ({ notify: vi.fn() }));
vi.mock("../src/lib/api", () => ({ api: vi.fn() }));
import { api } from "../src/lib/api";
import TaskBriefForm from "../src/components/TaskBriefForm.vue";
import ExecutionTrace from "../src/components/ExecutionTrace.vue";
import PreparationView from "../src/views/PreparationView.vue";
let wrapper: ReturnType<typeof mount>;
beforeEach(() => {
  vi.useFakeTimers();
  route.query = reactive({});
  sessionStorage.clear();
  vi.mocked(api).mockReset();
});
afterEach(() => {
  wrapper?.unmount();
  vi.useRealTimers();
  vi.restoreAllMocks();
});
const brief = {
  goal: "准备指定岗位面试",
  constraints: ["真实经历"],
  success_criteria: ["解释三项取舍"],
};
const plan = {
  id: "owned",
  status: "needs_input",
  message: "等待最终验收",
  task_brief: brief,
  awaiting_acceptance: true,
  progress: { done: 3, total: 3 },
  stages: ["match", "interview", "learning"].map((kind) => ({
    kind,
    label: kind,
    status: "completed",
    execution_id: "run:" + kind,
  })),
  created_at: "2026-11-15T10:00:00Z",
};
async function page() {
  wrapper = mount(PreparationView, {
    global: {
      stubs: {
        RouterLink: { props: ["to"], template: '<a :href="to"><slot/></a>' },
      },
    },
  });
  // Progress folds by default; open it so the stage assertions can find rows.
  await flushPromises();
  const toggle = wrapper.find(".fold-toggle");
  if (toggle.exists()) await toggle.trigger("click");
  return wrapper;
}
it("keeps the trailing newline while editing goal constraints, and handles external replacement", async () => {
  wrapper = mount(TaskBriefForm, {
    props: {
      modelValue: brief,
      "onUpdate:modelValue": (value: any) =>
        wrapper.setProps({ modelValue: value }),
    },
  });
  const field = wrapper.findAll("textarea")[1]!;
  await field.setValue("真实经历\n");
  await flushPromises();
  expect((field.element as HTMLTextAreaElement).value).toBe("真实经历\n");
  await field.setValue("真实经历\n限制时间");
  expect(wrapper.props("modelValue").constraints).toEqual([
    "真实经历",
    "限制时间",
  ]);
  await wrapper.setProps({
    modelValue: { ...brief, constraints: ["替换后的约束"] },
  });
  expect((field.element as HTMLTextAreaElement).value).toBe("替换后的约束");
});
it("shows unknown versus pending billing without inventing zero-cost completion", async () => {
  wrapper = mount(ExecutionTrace, {
    props: {
      trace: {
        charge_count: 0,
        credits_used: null,
        billing_status: "unavailable",
        spans: [],
      },
    },
  });
  expect(wrapper.text()).toContain("暂无可关联的计费收据");
  expect(wrapper.text()).not.toContain("已结算 0.000");
  await wrapper.setProps({
    trace: {
      charge_count: 2,
      credits_used: 0.03,
      billing_status: "pending",
      spans: [],
    },
  });
  expect(wrapper.text()).toContain("已结算 0.030");
  expect(wrapper.text()).toContain("部分用量待结算");
});
it("requires explicit final acceptance and shows persisted criteria instead of draft form criteria", async () => {
  vi.mocked(api).mockImplementation(async (path) =>
    path === "/documents" ? [] : [plan],
  );
  const w = await page();
  await flushPromises();
  const progress = w.get('[aria-label="准备任务进度"]');
  expect(progress.text()).toContain("解释三项取舍");
  const submit = progress
    .findAll("button")
    .find((b) => b.text() === "确认本次准备完成")!;
  expect(submit.attributes("disabled")).toBeDefined();
  await progress.get('input[type="checkbox"]').setValue(true);
  vi.mocked(api).mockImplementation(async (path, method) =>
    method === "POST"
      ? { ...plan, status: "completed" }
      : path === "/documents"
        ? []
        : [plan],
  );
  await submit.trigger("click");
  await flushPromises();
  const call = vi
    .mocked(api)
    .mock.calls.find(([, method]) => method === "POST")!;
  expect(call[0]).toBe("/preparations/owned/continue");
  expect(call[2]).toMatchObject({
    confirm_completion: true,
    accept_repeat_cost: false,
    accept_configuration_change: false,
  });
  w.unmount();
  const count = vi.mocked(api).mock.calls.length;
  await vi.advanceTimersByTimeAsync(30000);
  expect(api).toHaveBeenCalledTimes(count);
});
it("reuses the request identity after a lost create response and preserves fixed stage options", async () => {
  vi.mocked(api).mockImplementation(async (path, method) => {
    if (method === "POST") throw new Error("lost response");
    return path === "/documents"
      ? [
          {
            id: "resume",
            status: "ready",
            document_type: "resume",
            filename: "本人简历",
          },
          {
            id: "jd",
            status: "ready",
            document_type: "job_description",
            filename: "岗位",
          },
        ]
      : [];
  });
  const w = await page();
  await flushPromises();
  expect(w.text()).not.toContain("本次准备目标");
  expect(w.findComponent(TaskBriefForm).exists()).toBe(false);
  const pickers = w.findAll(".choice-field select");
  await pickers[0].setValue("resume");
  await pickers[1].setValue("jd");
  await w.get("form").trigger("submit");
  await flushPromises();
  await w.get("form").trigger("submit");
  await flushPromises();
  const calls = vi
    .mocked(api)
    .mock.calls.filter(([, method]) => method === "POST");
  expect(calls).toHaveLength(2);
  expect(calls[0]![2]).toEqual(calls[1]![2]);
  expect(calls[0]![2]).toMatchObject({
    match: {
      resume_document_id: "resume",
      jd_document_id: "jd",
      research_approved: false,
    },
    outputs: ["interview", "learning"],
  });
});

it("shows full timing aggregates, unknown waits and unfinished spans separately", () => {
  wrapper = mount(ExecutionTrace, {
    props: {
      trace: {
        charge_count: 0,
        credits_used: null,
        spans: [],
        timing: {
          total_spans: 206,
          unfinished_spans: 1,
          queue_ms: null,
          groups: [
            {
              kind: "model",
              name: "model",
              count: 206,
              timed_count: 205,
              average_ms: 100,
              p95_ms: 200,
              max_ms: 1000,
              total_ms: 20500,
            },
          ],
          scope: "父子调用和并行阶段存在重叠，不能相加为端到端耗时。",
        },
      },
    },
  });
  expect(wrapper.text()).toContain("206 条记录");
  expect(wrapper.text()).toContain("累计排队等待：未记录");
  expect(wrapper.text()).toContain("1 条尚未确认结束");
  expect(wrapper.text()).toContain("205 / 206");
  expect(wrapper.text()).toContain("P95");
  expect(wrapper.text()).toContain("不能相加为端到端耗时");
});

it.each([false, true])(
  "keeps confirmation identity after a lost response (storage blocked=%s)",
  async (blocked) => {
    if (blocked) {
      vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
        throw new DOMException("blocked", "SecurityError");
      });
      vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
        throw new DOMException("blocked", "SecurityError");
      });
    }
    vi.mocked(api).mockImplementation(async (path, method) => {
      if (method === "POST") throw new Error("response lost");
      return path === "/documents" ? [] : [plan];
    });
    const w = await page();
    await flushPromises();
    const progress = w.get('[aria-label="准备任务进度"]');
    await progress.get('input[type="checkbox"]').setValue(true);
    const submit = progress
      .findAll("button")
      .find((b) => b.text() === "确认本次准备完成")!;
    await submit.trigger("click");
    await flushPromises();
    await submit.trigger("click");
    await flushPromises();
    const posts = vi
      .mocked(api)
      .mock.calls.filter(([, method]) => method === "POST");
    expect(posts).toHaveLength(2);
    expect(posts[0]![2]).toEqual(posts[1]![2]);
  },
);
