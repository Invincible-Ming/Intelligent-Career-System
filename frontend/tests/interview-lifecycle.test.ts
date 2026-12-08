// @vitest-environment jsdom
import { beforeEach, afterEach, expect, it, vi } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import { createRouter, createMemoryHistory } from "vue-router";
const audio = vi.hoisted(() => ({
  cancel: vi.fn(),
  close: vi.fn(),
  start: vi.fn(async () => {}),
  unlock: vi.fn(async () => {}),
  speak: vi.fn(async (_p, _t, fn) => {
    fn();
    return true;
  }),
}));
vi.mock("../src/composables/session", () => ({
  session: { user: { id: "u", username: "demo" } },
  notify: vi.fn(),
}));
vi.mock("../src/lib/api", () => ({
  api: vi.fn(),
  stream: vi.fn(async () => {}),
}));
vi.mock("../src/lib/audio", () => ({
  Capture: class {
    cancel = audio.cancel;
    start = audio.start;
    sampleRate = 16000;
    stop() {
      return new Blob(["audio"]);
    }
  },
  takeWarmedSpeaker: () => ({
    unlock: audio.unlock,
    speak: audio.speak,
    cancel: audio.cancel,
    close: audio.close,
  }),
}));
vi.mock("../src/lib/live_captions", () => ({
  LiveCaptions: class {
    cancel = vi.fn();
    start = vi.fn();
    finish = vi.fn();
    push = vi.fn();
  },
}));
import { api, stream } from "../src/lib/api";
import InterviewView from "../src/views/InterviewView.vue";
let w: ReturnType<typeof mount>;
function deferred() {
  let resolve!: (x?: any) => void;
  const promise = new Promise<any>((r) => (resolve = r));
  return { promise, resolve };
}
const practice = (id: string) => ({
  id,
  title: "面试" + id,
  status: "active",
  version: 0,
  question: { text: "问题" + id },
  question_count: 5,
  answered_count: 0,
  progress: 0,
});
beforeEach(() => {
  sessionStorage.clear();
  vi.clearAllMocks();
  audio.unlock.mockResolvedValue();
  vi.mocked(api).mockImplementation(async (path) => {
    if (path.endsWith("/options"))
      return { tts: { provider: "qwen" }, live_asr: { enabled: false } };
    if (path.endsWith("/speech-ticket"))
      return { path: "/api/interview-sessions/a/speech" };
    return practice(path.split("/").pop()!);
  });
});
afterEach(() => w?.unmount());
async function page(path = "/interview/a?mode=text") {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: "/interview/:id", component: InterviewView }],
  });
  await router.push(path);
  await router.isReady();
  w = mount(InterviewView, {
    global: {
      plugins: [router],
      stubs: {
        Markdown: { props: ["text"], template: "<div>{{text}}</div>" },
        Modal: {
          props: ["title", "open", "payload"],
          emits: ["close"],
          template:
            '<section v-if="open" role="dialog"><h2>{{ title }}</h2><slot :payload="payload" /></section>',
        },
      },
    },
  });
  await flushPromises();
  return router;
}
it("keeps local TTS warm during an active voice interview and stops when it is paused", async () => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  try {
    await page("/interview/a?mode=voice");
    const keepalives = () => vi.mocked(api).mock.calls.filter(([p]) => p.endsWith("/voice-keepalive"));
    await vi.advanceTimersByTimeAsync(30_000);
    expect(keepalives()).toHaveLength(1);
    expect(keepalives()[0].slice(0, 2)).toEqual(["/interview-sessions/a/voice-keepalive", "POST"]);

    await w.findAll("button").find((b) => b.text().includes("暂停面试"))!.trigger("click");
    await vi.advanceTimersByTimeAsync(60_000);
    expect(keepalives()).toHaveLength(1);
    expect(keepalives()[0][3]?.aborted).toBe(true);
  } finally {
    vi.useRealTimers();
  }
});
it("reinitializes the reused room and ignores late data from the previous interview", async () => {
  const late = deferred(),
    original = vi.mocked(api).getMockImplementation()!;
  vi.mocked(api).mockImplementation(async (...args) =>
    args[0] === "/interview-sessions/a" ? late.promise : original(...args),
  );
  const router = await page();
  const signal = vi
    .mocked(api)
    .mock.calls.find(([p]) => p === "/interview-sessions/a")![3];
  await router.push("/interview/b?mode=text");
  await flushPromises();
  expect(signal?.aborted).toBe(true);
  expect(w.text()).toContain("面试b");
  late.resolve(practice("a"));
  await flushPromises();
  expect(w.text()).not.toContain("面试a");
  expect(w.text()).toContain("问题b");
});
it("aborts old review streams and ignores their result, error and finally after switching", async () => {
  const done = deferred();
  let receive!: (e: any) => void;
  vi.mocked(stream).mockImplementationOnce(async (_p, _b, fn) => {
    receive = fn;
    await done.promise;
  });
  const router = await page();
  await w.get("textarea").setValue("回答a");
  void w.get("form").trigger("submit");
  await flushPromises();
  const signal = vi.mocked(stream).mock.calls[0][3];
  await router.push("/interview/b?mode=text");
  await flushPromises();
  expect(signal?.aborted).toBe(true);
  receive({ type: "feedback", text: "旧点评" });
  receive({ type: "result", practice: practice("a") });
  done.resolve();
  await flushPromises();
  expect(w.text()).toContain("面试b");
  expect(w.text()).not.toContain("旧点评");
  expect(w.get("textarea").attributes("disabled")).toBeUndefined();
});
it("cancels old ASR and never submits its late transcript to the new room", async () => {
  const late = deferred(),
    original = vi.mocked(api).getMockImplementation()!;
  vi.mocked(api).mockImplementation(async (...args) =>
    args[0].endsWith("/transcribe") ? late.promise : original(...args),
  );
  const router = await page("/interview/a?mode=voice");
  await w
    .findAll("button")
    .find((b) => b.text().includes("回答完毕"))!
    .trigger("click");
  const signal = vi
    .mocked(api)
    .mock.calls.find(([p]) => p.endsWith("/transcribe"))![3];
  await router.push("/interview/b?mode=text");
  await flushPromises();
  expect(signal?.aborted).toBe(true);
  late.resolve({ text: "旧回答" });
  await flushPromises();
  expect(stream).not.toHaveBeenCalled();
  expect(w.get("textarea").element.value).toBe("");
  expect(w.text()).toContain("面试b");
});
it("does not request speech after leaving while the audio context unlock is pending", async () => {
  const late = deferred();
  audio.unlock.mockReturnValueOnce(late.promise);
  const router = await page("/interview/a?mode=voice");
  await router.push("/interview/b?mode=text");
  await flushPromises();
  late.resolve();
  await flushPromises();
  expect(
    vi.mocked(api).mock.calls.some(([p]) => p.endsWith("/speech-ticket")),
  ).toBe(false);
});
it("shows interview-retrospective link on completed mock interview report", async () => {
  vi.mocked(api).mockImplementation(async (path) => {
    if (path.endsWith("/options"))
      return { tts: { provider: "qwen" }, live_asr: { enabled: false } };
    return {
      id: "prac-88",
      title: "后端工程师模拟面试",
      status: "completed",
      version: 2,
      question: null,
      question_count: 3,
      answered_count: 3,
      turns: [],
      report: { score: 82, answered: 3, total: 3, improvements: ["补充量化延迟"] },
    };
  });
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/interview/:id", component: InterviewView },
      { path: "/chat/:id?", component: { template: "<div />" } },
    ],
  });
  await router.push("/interview/prac-88");
  await router.isReady();
  w = mount(InterviewView, {
    global: {
      plugins: [router],
      stubs: {
        Markdown: { props: ["text"], template: "<div>{{text}}</div>" },
        Modal: {
          props: ["title", "open", "payload"],
          emits: ["close"],
          template:
            '<section v-if="open" role="dialog"><h2>{{ title }}</h2><slot :payload="payload" /></section>',
        },
      },
    },
  });
  await flushPromises();
  const link = w.findAll("a").find((a) => a.text().includes("去对话复盘本次面试"));
  expect(link).toBeDefined();
  expect(link!.attributes("href")).toContain("/chat?skill=interview-retrospective&context=prac-88");
});

it.each(["text", "voice"] as const)("can choose and redo a report question in %s mode", async (mode) => {
  const selected = mode === "text" ? 1 : 2;
  const originalPractice = {
    ...practice("a"),
    status: "completed",
    question: null,
    question_count: 2,
    answered_count: 2,
    turns: [
      { number: 1, question: "解释检索融合", answer: "第一次只讲了向量召回", feedback: { score: 80 } },
      { number: 2, question: "解释重排", answer: "第一次只介绍了模型", feedback: { score: 50 } },
    ],
    report: { score: 65, answered: 2, total: 2, improvements: [] },
  };
  const turn = originalPractice.turns[selected - 1];
  const nextAnswer = "我的新回答补上了延迟的取舍";
  const retry = {
    ...practice("retry"),
    question_count: 1,
    question: { number: 1, text: turn.question },
    retry: { session_id: "a", question_number: selected },
    turns: [],
  };
  const completed = {
    ...retry,
    status: "completed",
    question: null,
    report: { score: 90, answered: 1, total: 1, improvements: [] },
    retry_comparison: {
      question: turn.question,
      before_answer: turn.answer,
      after_answer: nextAnswer,
      points: [{
        point: "说明延迟取舍",
        before: { status: "missing", quote: "" },
        after: { status: "covered", quote: "延迟的取舍" },
      }],
    },
  };
  const originalApi = vi.mocked(api).getMockImplementation()!;
  vi.mocked(api).mockImplementation(async (...args) => {
    switch (args[0]) {
      case "/interview-sessions/a": return originalPractice;
      case "/interview-sessions/a/retry-question":
      case "/interview-sessions/retry": return retry;
      case "/interview-sessions/retry/transcribe": return { text: nextAnswer };
      default: return originalApi(...args);
    }
  });
  vi.mocked(stream).mockImplementationOnce(async (_path, _body, receive) => {
    receive({ type: "result", practice: completed });
  });

  const router = await page();
  await w.findAll("button").find((button) => button.text() === "针对弱项继续练")!.trigger("click");
  const dialog = w.get('[role="dialog"]');
  const choices = dialog.findAll<HTMLInputElement>('input[type="radio"]');
  expect(choices[0].element.checked).toBe(true);
  expect(choices[0].element.value).toBe("2");
  if (selected === 1) await choices[1].setValue(true);
  await dialog.findAll("button").find((button) => button.text() === (mode === "text" ? "文字复练" : "语音复练"))!.trigger("click");
  await flushPromises();
  expect(api).toHaveBeenCalledWith("/interview-sessions/a/retry-question", "POST", {
    request_id: expect.any(String), question_number: selected,
  }, expect.any(AbortSignal));
  expect(router.currentRoute.value.fullPath).toBe(`/interview/retry?mode=${mode}`);
  expect(w.text()).toContain(turn.question);
  expect(w.text()).not.toContain(turn.answer);

  if (mode === "text") {
    await w.get("textarea").setValue(nextAnswer);
    await w.get("form").trigger("submit");
  } else {
    await w.findAll("button").find((button) => button.text().includes("回答完毕"))!.trigger("click");
    expect(api).toHaveBeenCalledWith("/interview-sessions/retry/transcribe", "POST", expect.any(FormData), expect.any(AbortSignal));
  }
  await flushPromises();
  expect(stream).toHaveBeenCalledWith("/interview-sessions/retry/answers/stream", expect.objectContaining({ answer: nextAnswer }), expect.any(Function), expect.any(AbortSignal));
  expect(w.text()).toContain(turn.answer);
  expect(w.text()).toContain(nextAnswer);
  expect(w.text()).toContain("已补上");
});

it("confirms early finish in the in-app modal instead of native confirm", async () => {
  const nativeConfirm = vi.fn(() => false);
  vi.stubGlobal("confirm", nativeConfirm);
  const original = vi.mocked(api).getMockImplementation()!;
  vi.mocked(api).mockImplementation(async (path, method, ...rest) => {
    if (path.endsWith("/finish") && method === "POST") {
      return {
        ...practice("a"),
        status: "completed",
        question: null,
        report: { score: 85, answered: 0, total: 5, improvements: [] },
      };
    }
    return original(path, method, ...rest);
  });
  await page("/interview/a?mode=text");
  await w.findAll("button").find((b) => b.text().includes("提前结束并查看总结"))!.trigger("click");
  const dialog = w.get('[role="dialog"]');
  expect(dialog.text()).toContain("提前结束模拟面试");
  expect(api).not.toHaveBeenCalledWith("/interview-sessions/a/finish", "POST", undefined, expect.anything());
  await dialog.findAll("button").find((b) => b.text() === "结束并查看总结")!.trigger("click");
  await flushPromises();
  expect(nativeConfirm).not.toHaveBeenCalled();
  expect(api).toHaveBeenCalledWith(
    "/interview-sessions/a/finish",
    "POST",
    undefined,
    expect.any(AbortSignal),
  );
  expect(w.text()).toContain("本次面试总结报告");
  vi.unstubAllGlobals();
});
