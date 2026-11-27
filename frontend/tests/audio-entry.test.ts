// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import { createRouter, createMemoryHistory, RouterView } from "vue-router";
import { defineComponent, ref } from "vue";
vi.mock("../src/composables/session", () => ({
  session: { user: { id: "u", username: "demo" }, options: {} },
  notify: vi.fn(),
}));
vi.mock("../src/composables/job", () => ({
  useJob: () => ({
    job: ref(),
    pending: ref(false),
    start: vi.fn(),
    cancel: vi.fn(),
    resume: vi.fn(),
  }),
}));
vi.mock("../src/lib/api", () => ({
  api: vi.fn(),
  qs: (p: any) => "?" + new URLSearchParams(p),
  stream: vi.fn(),
}));
import { api } from "../src/lib/api";
import { takeWarmedSpeaker } from "../src/lib/audio";
import CareerView from "../src/views/CareerView.vue";
import InterviewView from "../src/views/InterviewView.vue";
let w: ReturnType<typeof mount>;
afterEach(() => {
  w?.unmount();
  takeWarmedSpeaker().close();
  vi.unstubAllGlobals();
});
it("reuses the entry's audio context in the real room and closes it on exit", async () => {
  const contexts: any[] = [];
  vi.stubGlobal(
    "AudioContext",
    class {
      state = "running";
      resume = vi.fn(async () => {});
      close = vi.fn(async () => {
        this.state = "closed";
      });
      constructor() {
        contexts.push(this);
      }
    },
  );
  let ticketSignal: AbortSignal | undefined;
  vi.mocked(api).mockImplementation(async (path, method, _body, signal) => {
    if (path.startsWith("/runs?"))
      return [
        {
          run_id: "plan",
          task_type: "interview",
          status: "completed",
          display_title: "公司 · 岗位",
        },
      ];
    if (path === "/interview-sessions" && method === "POST")
      return { id: "room" };
    if (path === "/interview-sessions/options")
      return { tts: { provider: "qwen" } };
    if (path === "/interview-sessions/room")
      return {
        id: "room",
        title: "公司 · 岗位",
        status: "active",
        version: 0,
        question: { text: "请介绍项目" },
        question_count: 5,
        progress: 0,
        turns: [],
      };
    if (path.endsWith("/speech-ticket")) {
      ticketSignal = signal;
      return new Promise(() => {});
    }
    return [];
  });
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/career/:section", component: CareerView },
      { path: "/interview/:id", component: InterviewView },
      { path: "/chat", component: { template: "<div>chat</div>" } },
    ],
  });
  await router.push("/career/interview");
  await router.isReady();
  w = mount(
    defineComponent({ components: { RouterView }, template: "<RouterView />" }),
    { global: { plugins: [router], stubs: { Report: true, Markdown: true } } },
  );
  await flushPromises();
  await w
    .findAll("button.mode-card")
    .find((b) => b.text().includes("语音面试"))!
    .trigger("click");
  await flushPromises();
  expect(router.currentRoute.value.path).toBe("/interview/room");
  expect(contexts).toHaveLength(1);
  expect(contexts[0].state).toBe("running");
  expect(w.text()).toContain("正在连接语音服务");
  await router.push("/chat");
  await flushPromises();
  expect(ticketSignal?.aborted).toBe(true);
  expect(contexts[0].close).toHaveBeenCalledTimes(1);
});
