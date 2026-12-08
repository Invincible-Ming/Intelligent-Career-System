// @vitest-environment jsdom
import { expect, it, vi } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import { createRouter, createMemoryHistory } from "vue-router";
vi.mock("../src/composables/session", () => ({
  session: { user: { id: "u1", username: "demo" }, options: {}, notices: [] },
  notify: vi.fn(),
  refreshUser: vi.fn(async () => {}),
  logout: vi.fn(async () => {}),
}));
vi.mock("../src/lib/api", () => ({
  qs: () => "",
  api: vi.fn(async (path: string) =>
    path === "/chat/conversations"
      ? [{ id: "created-id", message_count: 2 }]
      : [],
  ),
  stream: vi.fn(async (_path, body, receive) => {
    receive({
      conversation_id: "created-id",
      choices: [{ delta: { content: "这是流式收到的回答[9]，还有[1]。" } }],
    });
    receive({ reply_stats: { duration_ms: 61000, credits_used: 0.1 } });
    receive({
      message_id: "answer1",
      sources: ["1", "4", "9"].map((id) => ({
        citation_id: id, document_id: id, title: `资料 ${id}`, excerpt: `原文 ${id}`,
        ...(id === "9" ? { title: "02-进程与线程.md", wiki_slug: "process-vs-thread", wiki_title: "进程与线程" } : {}),
      })),
      skill_acceptance: { status: "passed", checks: [], evidence: [] },
    });
  }),
}));
import App from "../src/App.vue";
import ChatView from "../src/views/ChatView.vue";
import { api, stream } from "../src/lib/api";
import { Capture, Speaker } from "../src/lib/audio";
it("adopts a new conversation URL without clearing the streamed reply or fetching history again", async () => {
  vi.stubGlobal("matchMedia", () => ({ matches: false }));
  HTMLElement.prototype.scrollTo = vi.fn();
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/chat/:id?", component: ChatView },
      { path: "/executions/:id", component: { template: "<div />" } },
      { path: "/knowledge", component: { template: "<div />" } },
    ],
  });
  await router.push("/chat");
  await router.isReady();
  const w = mount(ChatView, {
    global: {
      plugins: [router],
    },
  });
  await flushPromises();
  await w.get("textarea").setValue("你好");
  await w.get("form").trigger("submit");
  await flushPromises();
  expect(router.currentRoute.value.path).toBe("/chat/created-id");
  expect(w.text()).toContain("这是流式收到的回答");
  expect(w.text()).toContain("1 分 1 秒");
  expect(w.text()).toContain("已完成技能验收");
  expect(w.findAll(".citation").map((button) => button.text())).toEqual(["[1]", "[2]"]);
  expect(w.findAll(".reference strong").map((source) => source.text())).toEqual([
    "[1] 02-进程与线程.md", "[2] 资料 1", "资料 4",
  ]);
  expect(w.text()).toContain("引用参考资料 · 2 条");
  expect(w.text()).toContain("其他检索资料 · 1 条");
  expect(w.get(".skill-acceptance a").attributes("href")).toBe(
    "/executions/skill:answer1",
  );
  expect(
    vi.mocked(api).mock.calls.some(([path]) => path.includes("/messages")),
  ).toBe(false);
  expect(w.get(".reference .citation-wiki a").text()).toBe("进程与线程");
  await w.get(".citation").trigger("click");
  expect(w.get(".source-preview strong").text()).toBe("[1] 02-进程与线程.md");
  await w.get(".source-preview .citation-wiki a").trigger("click");
  await flushPromises();
  expect(router.currentRoute.value.fullPath).toBe("/knowledge?wiki=process-vs-thread");
  w.unmount();
  vi.unstubAllGlobals();
});

it("places the microphone transcript in the composer without sending a message", async () => {
  vi.stubGlobal("matchMedia", () => ({ matches: false }));
  const start = vi.spyOn(Capture.prototype, "start").mockResolvedValue();
  const stop = vi.spyOn(Capture.prototype, "stop").mockReturnValue(
    new Blob([new Uint8Array(100)], { type: "audio/wav" }),
  );
  vi.mocked(api).mockResolvedValueOnce([]).mockResolvedValueOnce([])
    .mockResolvedValueOnce({ text: " 这是我的语音输入。 " });
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: "/chat/:id?", component: ChatView }],
  });
  await router.push("/chat");
  const view = mount(ChatView, { global: { plugins: [router] } });
  try {
    await flushPromises();
    await view.get("textarea").setValue("现有草稿");
    await view.get('button[aria-label="语音输入"]').trigger("click");
    await view.get('button[aria-label="停止录音"]').trigger("click");
    await flushPromises();
    expect(api).toHaveBeenCalledWith("/chat/transcribe", "POST", expect.any(FormData), expect.any(AbortSignal));
    expect(view.get("textarea").element.value).toBe("现有草稿 这是我的语音输入。");
  } finally {
    view.unmount();
    start.mockRestore();
    stop.mockRestore();
    vi.unstubAllGlobals();
  }
});

it("selects a sidebar skill for the next message and leaves the draft intact", async () => {
  vi.stubGlobal("matchMedia", () => ({ matches: false }));
  vi.mocked(api).mockResolvedValueOnce([{ id: "old", title: "已有会话" }])
    .mockResolvedValueOnce([
      { id: "tailor-resume", title: "岗位定向简历优化" },
      { id: "resume-evidence-check", title: "简历经历证据检查" },
    ]);
  vi.mocked(stream).mockClear();
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/chat/:id?", component: ChatView },
      { path: "/executions/:id", component: { template: "<div />" } },
    ],
  });
  await router.push("/chat?skill=tailor-resume&context=old-match");
  const view = mount(ChatView, { global: { plugins: [router] } });
  try {
    await flushPromises();
    const skills = view.findAll(".sidebar-skill");
    expect(skills[0].attributes("aria-pressed")).toBe("true");
    expect(view.get(".history-list").text()).toContain("已有会话");
    await view.get("textarea").setValue("帮我检查这段经历");
    await skills[1].trigger("click");
    expect(skills[1].attributes("aria-pressed")).toBe("true");
    expect(view.get(".composer .skill-note").text()).toContain("简历经历证据检查");
    expect(view.get("textarea").element.value).toBe("帮我检查这段经历");
    expect(stream).not.toHaveBeenCalled();
    await view.get("form").trigger("submit");
    await flushPromises();
    expect(stream).toHaveBeenCalledWith("/chat/completions", expect.objectContaining({
      message: "帮我检查这段经历",
      skill_id: "resume-evidence-check",
      skill_context_id: null,
    }), expect.any(Function), expect.any(AbortSignal));
    await view.get(".skill-note button").trigger("click");
    expect(skills[1].attributes("aria-pressed")).toBe("false");
    expect(view.find(".skill-note").exists()).toBe(false);
  } finally {
    view.unmount();
    vi.unstubAllGlobals();
  }
});

it("keeps the chat sidebar collapsed inside App when a new conversation adopts its id after reply", async () => {
  vi.stubGlobal("matchMedia", () => ({ matches: false }));
  HTMLElement.prototype.scrollTo = vi.fn();
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/chat/:id?", component: ChatView },
      { path: "/knowledge", component: { template: "<div />" } },
      { path: "/career", component: { template: "<div />" } },
      { path: "/account", component: { template: "<div />" } },
    ],
  });
  await router.push("/chat");
  await router.isReady();
  const app = mount(App, { global: { plugins: [router] } });
  try {
    await flushPromises();
    const toggle = app.get(".sidebar-toggle");
    expect(toggle.attributes("aria-expanded")).toBe("true");
    await toggle.trigger("click");
    expect(toggle.attributes("aria-expanded")).toBe("false");
    await app.get("textarea").setValue("你好");
    await app.get("form").trigger("submit");
    await flushPromises();
    expect(router.currentRoute.value.path).toBe("/chat/created-id");
    expect(app.get(".sidebar-toggle").attributes("aria-expanded")).toBe("false");
  } finally {
    app.unmount();
    vi.unstubAllGlobals();
  }
});

it("shows a loading spinner on the speak button until audio playback starts", async () => {
  vi.stubGlobal("matchMedia", () => ({ matches: false }));
  HTMLElement.prototype.scrollTo = vi.fn();
  let triggerStart: (() => void) | undefined;
  let finishPlay: ((ok: boolean) => void) | undefined;
  const playSpy = vi.spyOn(Speaker.prototype, "play").mockImplementation(
    async (_fetchAudio, onStart) => {
      triggerStart = onStart;
      return new Promise<boolean>((resolve) => {
        finishPlay = resolve;
      });
    },
  );
  const closeSpy = vi.spyOn(Speaker.prototype, "close").mockImplementation(() => {});
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/chat/:id?", component: ChatView },
      { path: "/executions/:id", component: { template: "<div />" } },
    ],
  });
  await router.push("/chat");
  const view = mount(ChatView, { global: { plugins: [router] } });
  try {
    await flushPromises();
    await view.get("textarea").setValue("你好");
    await view.get("form").trigger("submit");
    await flushPromises();

    const speakBtn = view.get('button[aria-label="朗读这条回复"]');
    await speakBtn.trigger("click");
    expect(view.find(".speech-spinner").exists()).toBe(true);
    expect(speakBtn.attributes("aria-label")).toBe("正在加载语音，点击取消");
    expect(speakBtn.classes()).toContain("is-loading");

    triggerStart?.();
    await flushPromises();
    expect(view.find(".speech-spinner").exists()).toBe(false);
    expect(speakBtn.attributes("aria-label")).toBe("停止朗读");
    expect(speakBtn.classes()).toContain("is-speaking");

    finishPlay?.(true);
    await flushPromises();
    expect(speakBtn.attributes("aria-label")).toBe("朗读这条回复");
    expect(speakBtn.classes()).not.toContain("is-loading");
    expect(speakBtn.classes()).not.toContain("is-speaking");
  } finally {
    view.unmount();
    playSpy.mockRestore();
    closeSpy.mockRestore();
    vi.unstubAllGlobals();
  }
});

it("shows the chat credit error inline and keeps it visible in history", async () => {
  vi.stubGlobal("matchMedia", () => ({ matches: false }));
  HTMLElement.prototype.scrollTo = vi.fn();
  const reason = "可用积分不足以预留本次模型调用，请签到领取积分后重试，或缩短输入。";
  vi.mocked(stream).mockImplementationOnce(async (_path, _body, receive) => {
    receive({
      conversation_id: "created-id",
      user_message_id: "user1",
      error: { type: "insufficient_credits", message: reason },
    });
    throw new Error(reason);
  });
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: "/chat/:id?", component: ChatView }],
  });
  await router.push("/chat");
  const view = mount(ChatView, { global: { plugins: [router] } });
  try {
    await flushPromises();
    await view.get("textarea").setValue("请查知识库");
    await view.get("form").trigger("submit");
    await flushPromises();
    expect(view.get(".reply-error").text()).toBe(reason);
    expect(view.get(".reply-interruption button").text()).toBe("重新生成");
    expect(router.currentRoute.value.path).toBe("/chat/created-id");

    vi.mocked(api).mockResolvedValueOnce({}).mockResolvedValueOnce([
        { id: "user1", role: "user", content: "请查知识库" },
        { id: "reply1", role: "assistant", content: "", incomplete: true, interruption_message: reason },
    ]);
    await router.push("/chat/reloaded");
    await flushPromises();
    expect(view.get(".reply-error").text()).toBe(reason);
  } finally {
    view.unmount();
    vi.unstubAllGlobals();
  }
});

it("overlays an accessible arrow without replacing the chat text", async () => {
  vi.stubGlobal("matchMedia", () => ({ matches: false }));
  HTMLElement.prototype.scrollTo = vi.fn();
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/chat/:id?", component: ChatView },
      { path: "/executions/:id", component: { template: "<div />" } },
      { path: "/knowledge", component: { template: "<div />" } },
    ],
  });
  await router.push("/chat");
  const view = mount(ChatView, { global: { plugins: [router] } });
  try {
    await flushPromises();
    await view.get("textarea").setValue("你好");
    await view.get("form").trigger("submit");
    await flushPromises();
    const scroller = view.get(".chat-scroll").element as HTMLElement;
    const overlay = view.get(".chat-scroll-overlay").element;
    expect(scroller.nextElementSibling).toBe(overlay);
    expect(view.find(".scroll-bottom-btn").exists()).toBe(false);
    Object.defineProperty(scroller, "scrollHeight", { value: 2000, configurable: true });
    Object.defineProperty(scroller, "clientHeight", { value: 600, configurable: true });
    Object.defineProperty(scroller, "scrollTop", { value: 200, configurable: true });
    await view.get(".chat-scroll").trigger("scroll");
    const button = view.get('.scroll-bottom-btn[aria-label="回到底部"]');
    expect(button.text()).toBe("");
    expect(button.get("svg").classes()).toContain("lucide-arrow-down-icon");
    expect(overlay.contains(button.element)).toBe(true);
    expect(view.get(".chat-scroll").text()).toContain("这是流式收到的回答");
    await button.trigger("click");
    expect(scroller.scrollTo).toHaveBeenCalledWith({ top: 2000, behavior: "smooth" });
    expect(view.find(".scroll-bottom-btn").exists()).toBe(false);
    expect(view.get(".chat-scroll-overlay").element).toBe(overlay);
  } finally {
    view.unmount();
    vi.unstubAllGlobals();
  }
});

it("preserves skill_context_id across same-context skills without leaking across context types", async () => {
  vi.stubGlobal("matchMedia", () => ({ matches: false }));
  HTMLElement.prototype.scrollTo = vi.fn();
  vi.mocked(api)
    .mockResolvedValueOnce([{ id: "old", title: "已有会话" }])
    .mockResolvedValueOnce([
      { id: "tailor-resume", title: "岗位定向简历优化", context: "match" },
      { id: "resume-evidence-check", title: "简历经历证据检查", context: "match" },
      { id: "interview-retrospective", title: "面试复盘与补强", context: "interview" },
    ]);
  vi.mocked(stream).mockClear();
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/chat/:id?", component: ChatView },
      { path: "/executions/:id", component: { template: "<div />" } },
    ],
  });
  await router.push("/chat?skill=tailor-resume&context=match-99");
  const view = mount(ChatView, { global: { plugins: [router] } });
  try {
    await flushPromises();
    const skillButtons = view.findAll(".sidebar-skill");
    // 切换到同样依赖 match 上下文的 resume-evidence-check：保留 context
    await skillButtons[1].trigger("click");
    await view.get("textarea").setValue("帮我核对简历证据");
    await view.get("form").trigger("submit");
    await flushPromises();
    expect(stream).toHaveBeenLastCalledWith(
      "/chat/completions",
      expect.objectContaining({
        skill_id: "resume-evidence-check",
        skill_context_id: "match-99",
      }),
      expect.any(Function),
      expect.any(AbortSignal),
    );
    // 切换到 interview 上下文技能 interview-retrospective：不把 match-99 串给它
    await skillButtons[2].trigger("click");
    await view.get("textarea").setValue("帮我复盘上次面试");
    await view.get("form").trigger("submit");
    await flushPromises();
    expect(stream).toHaveBeenLastCalledWith(
      "/chat/completions",
      expect.objectContaining({
        skill_id: "interview-retrospective",
        skill_context_id: null,
      }),
      expect.any(Function),
      expect.any(AbortSignal),
    );
  } finally {
    view.unmount();
    vi.unstubAllGlobals();
  }
});

it("skips duplicate history loads on switch and uses in-app modals for rename/delete", async () => {
  vi.stubGlobal("matchMedia", () => ({ matches: false }));
  const nativePrompt = vi.fn();
  const nativeConfirm = vi.fn();
  vi.stubGlobal("prompt", nativePrompt);
  vi.stubGlobal("confirm", nativeConfirm);
  HTMLElement.prototype.scrollTo = vi.fn();
  vi.mocked(api)
    .mockReset()
    .mockImplementation(async (path: string) => {
      if (path === "/chat/conversations")
        return [
          { id: "conv-1", title: "会话一", message_count: 1 },
          { id: "conv-2", title: "会话二", message_count: 1 },
        ];
      if (path.endsWith("/task-brief")) return {};
      if (path.endsWith("/messages")) return [];
      return {};
    });
  vi.mocked(stream).mockClear();
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/chat/:id?", component: ChatView },
      { path: "/executions/:id", component: { template: "<div />" } },
    ],
  });
  await router.push("/chat");
  await router.isReady();
  const view = mount(ChatView, {
    global: {
      plugins: [router],
      stubs: {
        Modal: {
          props: ["title", "open", "payload"],
          emits: ["close"],
          template:
            '<section v-if="open" role="dialog"><h2>{{ title }}</h2><slot :payload="payload" /></section>',
        },
      },
    },
  });
  try {
    await flushPromises();
    expect(view.find(".starter-prompts").exists()).toBe(false);

    const historyBeforeSwitch = vi
      .mocked(api)
      .mock.calls.filter(([path]) => path === "/chat/conversations").length;
    await router.push("/chat/conv-1");
    await flushPromises();
    await router.push("/chat/conv-2");
    await flushPromises();
    const historyAfterSwitch = vi
      .mocked(api)
      .mock.calls.filter(([path]) => path === "/chat/conversations").length;
    expect(historyAfterSwitch).toBe(historyBeforeSwitch);

    // Trigger rename modal on first row
    await view.findAll(".history-row .menu button").find((b) => b.text() === "重命名")!.trigger("click");
    const renameDialog = view.get('[role="dialog"]');
    expect(renameDialog.text()).toContain("重命名对话");
    await renameDialog.get("input").setValue("新的会话名称");
    await renameDialog.get("form").trigger("submit");
    await flushPromises();
    expect(nativePrompt).not.toHaveBeenCalled();
    expect(api).toHaveBeenCalledWith("/chat/conversations/conv-1", "PATCH");

    // Trigger delete modal on second row
    await view.findAll(".history-row .menu button").filter((b) => b.text() === "删除")[1].trigger("click");
    const deleteDialog = view.get('[role="dialog"]');
    expect(deleteDialog.text()).toContain("删除对话");
    await deleteDialog.findAll("button").find((b) => b.text() === "确认删除")!.trigger("click");
    await flushPromises();
    expect(nativeConfirm).not.toHaveBeenCalled();
    expect(api).toHaveBeenCalledWith("/chat/conversations/conv-2", "DELETE");
  } finally {
    view.unmount();
    vi.unstubAllGlobals();
  }
});

it("displays carried match context preview and prefills contextual prompt on entry", async () => {
  vi.stubGlobal("matchMedia", () => ({ matches: false }));
  HTMLElement.prototype.scrollTo = vi.fn();
  vi.mocked(api).mockImplementation(async (path: string) => {
    if (path === "/chat/conversations") return [];
    if (path === "/chat/skills")
      return [
        { id: "tailor-resume", title: "岗位定向简历优化", context: "match" },
        { id: "resume-evidence-check", title: "简历经历证据检查", context: "match" },
      ];
    if (path.startsWith("/chat/context-preview"))
      return {
        context_type: "match",
        context_id: "match-100",
        title: "上海文枢信息科技有限公司 · RAG 应用开发工程师",
        resume_filename: "我的简历.pdf",
        jd_label: "匹配时粘贴的岗位描述",
        total_score: 84,
        risks: ["简历未直接写明 Python"],
        suggestions: ["补充 FastAPI 异步细节"],
      };
    return [];
  });
  vi.mocked(stream).mockClear();
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/chat/:id?", component: ChatView },
      { path: "/executions/:id", component: { template: "<div />" } },
    ],
  });
  await router.push("/chat?skill=tailor-resume&context=match-100");
  const view = mount(ChatView, { global: { plugins: [router] } });
  try {
    await flushPromises();
    const card = view.get(".skill-context-card");
    expect(card.text()).toContain("已携带岗位匹配上下文");
    expect(card.text()).toContain("上海文枢信息科技有限公司 · RAG 应用开发工程师");
    expect(card.text()).toContain("我的简历.pdf");
    expect(card.text()).toContain("84 分");
    expect(card.text()).toContain("1 项留意 / 1 条建议");
    const textarea = view.get("textarea");
    expect((textarea.element as HTMLTextAreaElement).value).toContain("岗位匹配报告");

    await view.get("form").trigger("submit");
    await flushPromises();
    expect(stream).toHaveBeenCalledWith(
      "/chat/completions",
      expect.objectContaining({
        skill_id: "tailor-resume",
        skill_context_id: "match-100",
      }),
      expect.any(Function),
      expect.any(AbortSignal),
    );

    await view.get(".skill-context-card button").trigger("click");
    expect(view.find(".skill-context-card").exists()).toBe(false);
    await view.get("textarea").setValue("只检查通用语法");
    await view.get("form").trigger("submit");
    await flushPromises();
    expect(stream).toHaveBeenLastCalledWith(
      "/chat/completions",
      expect.objectContaining({
        skill_id: "tailor-resume",
        skill_context_id: null,
      }),
      expect.any(Function),
      expect.any(AbortSignal),
    );
  } finally {
    view.unmount();
    vi.unstubAllGlobals();
  }
});

it("restores bound skill context when opening an existing conversation from history", async () => {
  vi.stubGlobal("matchMedia", () => ({ matches: false }));
  HTMLElement.prototype.scrollTo = vi.fn();
  vi.mocked(api).mockImplementation(async (path: string) => {
    if (path === "/chat/conversations")
      return [{ id: "conv-hist", title: "证据检查会话", message_count: 2 }];
    if (path === "/chat/skills")
      return [
        { id: "resume-evidence-check", title: "简历经历证据检查", context: "match" },
      ];
    if (path.includes("/task-brief")) return {};
    if (path.includes("/messages"))
      return [
        {
          id: "u1",
          role: "user",
          content: "帮我检查项目依据",
          skill: { id: "resume-evidence-check", applied: true, context_id: "match-hist" },
        },
        {
          id: "a1",
          role: "assistant",
          content: "检查完成",
          skill: { id: "resume-evidence-check", applied: true, context_id: "match-hist" },
        },
      ];
    if (path.startsWith("/chat/context-preview"))
      return {
        context_type: "match",
        context_id: "match-hist",
        title: "目标公司 · 后端实习生",
        resume_filename: "后端简历.pdf",
        jd_label: "岗位.pdf",
      };
    return [];
  });
  vi.mocked(stream).mockClear();
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/chat/:id?", component: ChatView },
      { path: "/executions/:id", component: { template: "<div />" } },
    ],
  });
  await router.push("/chat/conv-hist");
  const view = mount(ChatView, { global: { plugins: [router] } });
  try {
    await flushPromises();
    expect(view.get(".skill-note").text()).toContain("简历经历证据检查");
    expect(view.get(".skill-context-card").text()).toContain("目标公司 · 后端实习生");
    await view.get("textarea").setValue("继续追问第一个项目");
    await view.get("form").trigger("submit");
    await flushPromises();
    expect(stream).toHaveBeenCalledWith(
      "/chat/completions",
      expect.objectContaining({
        skill_id: "resume-evidence-check",
        skill_context_id: "match-hist",
      }),
      expect.any(Function),
      expect.any(AbortSignal),
    );
  } finally {
    view.unmount();
    vi.unstubAllGlobals();
  }
});

it("allows picking skills and setting a task goal from aligned composer pills", async () => {
  vi.stubGlobal("matchMedia", () => ({ matches: false }));
  HTMLElement.prototype.scrollTo = vi.fn();
  vi.mocked(api).mockImplementation(async (path: string) => {
    if (path === "/chat/conversations") return [];
    if (path === "/chat/skills")
      return [
        {
          id: "tailor-resume",
          title: "岗位定向简历优化",
          description: "对照 JD 给出简历替换段落",
          context: "match",
        },
      ];
    return [];
  });
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/chat/:id?", component: ChatView },
      { path: "/executions/:id", component: { template: "<div />" } },
    ],
  });
  await router.push("/chat");
  const view = mount(ChatView, {
    global: {
      plugins: [router],
      stubs: {
        Modal: {
          props: ["title", "open", "payload"],
          emits: ["close"],
          template:
            '<section v-if="open" role="dialog"><h2>{{ title }}</h2><slot :payload="payload" /></section>',
        },
      },
    },
  });
  try {
    await flushPromises();
    const plusBtn = view.get('.composer-tools button[aria-haspopup="menu"]');
    await plusBtn.trigger("click");
    await view.get(".skill-popover-item").trigger("click");
    expect(view.find(".skill-popover").exists()).toBe(false);
    expect(view.get(".composer .skill-note").text()).toContain("岗位定向简历优化");

    await plusBtn.trigger("click");
    await view.get(".skill-popover-goal").trigger("click");
    const modal = view.get('[role="dialog"]');
    await modal.get("textarea").setValue("两周内准备 Agent 实习面试");
    await modal.findAll("button").find((b) => b.text() === "应用到下一条消息")!.trigger("click");
    expect(view.get(".goal-note").text()).toContain("目标：两周内准备 Agent 实习面试");
  } finally {
    view.unmount();
    vi.unstubAllGlobals();
  }
});

it("distills an editable task goal draft from current conversation via AI", async () => {
  vi.stubGlobal("matchMedia", () => ({ matches: false }));
  HTMLElement.prototype.scrollTo = vi.fn();
  vi.mocked(api).mockImplementation(async (path: string, method?: string) => {
    if (path === "/chat/conversations")
      return [{ id: "conv-goal", title: "面试冲刺", message_count: 2 }];
    if (path === "/chat/skills") return [];
    if (path.includes("/task-brief/suggest") && method === "POST")
      return {
        goal: "一周内完成 RAG 岗位模拟面试与项目深挖",
        constraints: ["只使用简历已有经历"],
        success_criteria: ["覆盖混合检索与评测追问"],
      };
    if (path.includes("/task-brief")) return {};
    if (path.includes("/messages"))
      return [
        { id: "u1", role: "user", content: "我想一周内准备 RAG 岗面试，别编造我没做过的项目" },
        { id: "a1", role: "assistant", content: "好的，我们先梳理混合检索和评测。" },
      ];
    return [];
  });
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/chat/:id?", component: ChatView },
      { path: "/executions/:id", component: { template: "<div />" } },
    ],
  });
  await router.push("/chat/conv-goal");
  const view = mount(ChatView, {
    global: {
      plugins: [router],
      stubs: {
        Modal: {
          props: ["title", "open", "payload"],
          emits: ["close"],
          template:
            '<section v-if="open" role="dialog"><h2>{{ title }}</h2><slot :payload="payload" /></section>',
        },
      },
    },
  });
  try {
    await flushPromises();
    await view.get('.composer-tools button[aria-haspopup="menu"]').trigger("click");
    await view.get(".skill-popover-goal").trigger("click");
    const modal = view.get('[role="dialog"]');
    await modal.findAll("button").find((b) => b.text().includes("AI 从当前对话提炼"))!.trigger("click");
    await flushPromises();
    expect((modal.get("textarea").element as HTMLTextAreaElement).value).toBe(
      "一周内完成 RAG 岗位模拟面试与项目深挖",
    );
    await modal.findAll("button").find((b) => b.text() === "应用到下一条消息")!.trigger("click");
    expect(view.get(".goal-note").text()).toContain("一周内完成 RAG 岗位模拟面试与项目深挖");
  } finally {
    view.unmount();
    vi.unstubAllGlobals();
  }
});
