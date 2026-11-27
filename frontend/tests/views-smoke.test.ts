// @vitest-environment jsdom
// Every view must be mountable after a refactor. These are smoke tests, not
// business assertions: a page that crashes on its first render is caught here,
// while the per-view behaviour tests live next to their subjects.
import { beforeEach, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createMemoryHistory, createRouter } from "vue-router";

vi.mock("../src/composables/session", () => ({
  session: {
    user: { id: "u1", username: "demo", is_admin: true },
    ready: true,
    options: { registration_enabled: false },
    wallet: {},
    theme: "light",
    fontScale: "normal",
    notices: [],
  },
  notify: vi.fn(),
  refreshUser: vi.fn(async () => {}),
  login: vi.fn(async () => {}),
  logout: vi.fn(async () => {}),
  bootstrap: vi.fn(async () => {}),
  setTheme: vi.fn(),
  setFontScale: vi.fn(),
  applyTheme: vi.fn(),
}));
vi.mock("../src/lib/api", () => ({
  api: vi.fn(),
  qs: () => "",
  download: vi.fn(),
  stream: vi.fn(async () => {}),
  checked: (r: Response) => r,
  request: vi.fn(),
  ApiError: class extends Error {},
}));
vi.stubGlobal("matchMedia", (query: string) => ({
  matches: false,
  media: query,
  addEventListener: vi.fn(),
  removeEventListener: vi.fn(),
}));

import { setTheme } from "../src/composables/session";
import { api, request } from "../src/lib/api";
import { Speaker } from "../src/lib/audio";
import { getChatSpeechRate, setChatSpeechRate } from "../src/lib/speech-preferences";
import LoginView from "../src/views/LoginView.vue";
import ChatView from "../src/views/ChatView.vue";
import KnowledgeView from "../src/views/KnowledgeView.vue";
import CareerView from "../src/views/CareerView.vue";
import InterviewView from "../src/views/InterviewView.vue";
import AccountView from "../src/views/AccountView.vue";
import ExecutionsView from "../src/views/ExecutionsView.vue";

const routes = [
  { path: "/login", component: LoginView },
  { path: "/chat/:id?", component: ChatView },
  { path: "/knowledge", component: KnowledgeView },
  { path: "/career/:section?", component: CareerView },
  { path: "/interview/:id", component: InterviewView },
  { path: "/account", component: AccountView },
  { path: "/executions", component: ExecutionsView },
];

const views: [string, string, any][] = [
  ["LoginView", "/login", LoginView],
  ["ChatView", "/chat", ChatView],
  ["KnowledgeView", "/knowledge", KnowledgeView],
  ["CareerView", "/career/match", CareerView],
  ["InterviewView", "/interview/i1", InterviewView],
  ["AccountView", "/account", AccountView],
  ["ExecutionsView", "/executions", ExecutionsView],
];

beforeEach(() => {
  vi.mocked(api)
    .mockReset()
    .mockImplementation(async (path: string) => {
      if (path.startsWith("/evaluation/datasets")) return [];
      if (path.startsWith("/evaluation/experiments")) return [];
      if (path.startsWith("/chat/conversations")) return [];
      if (path.startsWith("/chat/skills")) return [];
      if (path === "/documents") return [];
      if (path.startsWith("/documents") || path.startsWith("/knowledge/"))
        return { items: [], page: 1, pages: 1, total: 0 };
      if (path.startsWith("/runs")) return [];
      if (path.startsWith("/executions"))
        return { items: [], has_more: false };
      if (path.startsWith("/interview-sessions/options")) return {};
      if (path.startsWith("/interview-sessions")) return [];
      if (path.startsWith("/credits/entries"))
        return { items: [], has_more: false };
      if (path.startsWith("/credits/")) return { balance: 0 };
      if (path.startsWith("/auth/")) return {};
      if (path.startsWith("/mobile/jobs")) return {};
      return [];
    });
});

for (const [name, path, component] of views) {
  it(`${name} renders without crashing`, async () => {
    const router = createRouter({ history: createMemoryHistory(), routes });
    await router.push(path);
    await router.isReady();
    const w = mount(component, {
      global: {
        plugins: [router],
        stubs: {
          Icon: true,
          Modal: {
            props: ["title", "open", "payload"],
            template: '<div v-if="open"><slot :payload="payload" /></div>',
          },
          Markdown: { props: ["text"], template: "<div>{{ text }}</div>" },
          Report: true,
        },
      },
    });
    await flushPromises();
    expect(w.html()).toBeTruthy();
    expect(w.find("body").exists()).toBe(false);
    w.unmount();
  });
}

it("AccountView selects appearance and previews a voice on change", async () => {
  vi.mocked(api).mockImplementation(async (path) => {
    if (path === "/interview-sessions/options") {
      return {
        tts: {
          voices: [
            { id: "vivian", name: "明亮女声 · Vivian" },
            { id: "yunjian", name: "沉稳男声 · 云健" },
          ],
          default_voice: "vivian",
        },
      };
    }
    if (path === "/auth/me/voice") return { tts_voice: "yunjian" };
    return {};
  });
  let finish: (() => void) | undefined;
  const play = vi.spyOn(Speaker.prototype, "play").mockImplementation(async (fetchAudio, onStart) => {
    await fetchAudio(new AbortController().signal);
    onStart();
    return new Promise<boolean>((resolve) => {
      finish = () => resolve(false);
    });
  });
  const close = vi.spyOn(Speaker.prototype, "close").mockImplementation(() => finish?.());
  const router = createRouter({ history: createMemoryHistory(), routes });
  await router.push("/account");
  const view = mount(AccountView, { global: { plugins: [router] } });
  try {
    await flushPromises();
    await view.get(".account-preference select").setValue("dark");
    expect(setTheme).toHaveBeenCalledWith("dark");
    const speed = view.get<HTMLInputElement>("#chat-speech-rate");
    expect(speed.attributes("aria-valuetext")).toBe("1 倍速");
    await speed.setValue("3");
    expect(speed.attributes("aria-valuetext")).toBe("1.3 倍速");
    expect(getChatSpeechRate()).toBe(1.3);
    expect(localStorage.getItem("jmzs.chat-speech-rate")).toBe("1.3");
    // 选音色即试听：第二个下拉框是音色，选完自动请求预览音频。
    const selects = view.findAll(".account-preference select");
    expect(selects.length).toBe(2);
    await selects[1].setValue("yunjian");
    await flushPromises();
    expect(request).toHaveBeenCalledWith("/interview-sessions/voice-preview", expect.objectContaining({
      method: "POST",
      body: JSON.stringify({ voice: "yunjian" }),
    }));
    expect(play).toHaveBeenCalled();
    expect(close).toHaveBeenCalled();
  } finally {
    setChatSpeechRate(1);
    localStorage.removeItem("jmzs.chat-speech-rate");
    view.unmount();
    play.mockRestore();
    close.mockRestore();
  }
});
