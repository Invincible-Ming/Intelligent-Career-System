// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import { createRouter, createMemoryHistory } from "vue-router";
vi.mock("../src/composables/session", () => ({
  session: { user: { id: "u", username: "demo" }, options: {} },
  notify: vi.fn(),
  refreshUser: vi.fn(async () => {}),
}));
vi.mock("../src/lib/api", () => ({
  api: vi.fn(),
  stream: vi.fn(async () => {}),
  qs: (p: any) => "?" + new URLSearchParams(p).toString(),
}));
import { api, stream } from "../src/lib/api";
import ChatView from "../src/views/ChatView.vue";
let w: ReturnType<typeof mount>;
let frames: FrameRequestCallback[];
const rows = (start: number, prefix = "a") =>
  Array.from({ length: 50 }, (_, i) => ({
    id: prefix + (start + i),
    role: "user",
    content: prefix + (start + i),
  }));
function deferred() {
  let resolve!: (value?: any) => void;
  const promise = new Promise<any>((r) => (resolve = r));
  return { promise, resolve };
}
beforeEach(() => {
  frames = [];
  vi.stubGlobal("matchMedia", () => ({ matches: false }));
  vi.stubGlobal("requestAnimationFrame", (fn: FrameRequestCallback) => {
    frames.push(fn);
    return frames.length;
  });
  vi.stubGlobal("cancelAnimationFrame", vi.fn());
  HTMLElement.prototype.scrollTo = vi.fn();
  vi.mocked(api)
    .mockReset()
    .mockImplementation(async (path) => {
      if (path === "/chat/conversations")
        return [
          { id: "a", message_count: 100 },
          { id: "b", message_count: 50 },
        ];
      if (path.includes("/messages"))
        return rows(50, path.includes("/b/") ? "b" : "a");
      return [];
    });
});
afterEach(() => {
  w?.unmount();
  vi.unstubAllGlobals();
});
async function page(path = "/chat/a") {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: "/chat/:id?", component: ChatView }],
  });
  await router.push(path);
  await router.isReady();
  w = mount(ChatView, {
    global: {
      plugins: [router],
      stubs: { Markdown: { props: ["text"], template: "<div>{{text}}</div>" } },
    },
  });
  await flushPromises();
  return router;
}
it("keeps the history toggle and panel while redirecting the moving spring", async () => {
  const time = vi.spyOn(performance, "now").mockReturnValue(0);
  try {
    await page("/chat");
    const toggle = w.get(".sidebar-toggle");
    const panel = w.get(".chat-sidebar").element;
    const list = w.get<HTMLElement>(".chat-sidebar-scroll").element;
    const layout = w.get<HTMLElement>(".chat-layout");
    const position = () =>
      Number(layout.element.style.getPropertyValue("--chat-sidebar-position"));
    list.scrollTop = 50;
    expect(position()).toBe(1);
    await toggle.trigger("click");
    expect(toggle.attributes("aria-expanded")).toBe("false");
    expect(position()).toBe(1);
    frames.shift()!(32);
    const closing = position();
    expect(closing).toBeLessThan(1);
    expect(closing).toBeGreaterThan(0);

    await toggle.trigger("click");
    expect(toggle.attributes("aria-expanded")).toBe("true");
    expect(w.get(".sidebar-toggle").element).toBe(toggle.element);
    expect(position()).toBe(closing);
    frames.shift()!(33);
    // The new target accelerates to the right, but the panel still has leftward speed.
    expect(position()).toBeLessThan(closing);
    for (let t = 49; frames.length && t <= 2000; t += 16) frames.shift()!(t);
    expect(position()).toBe(1);
    expect(frames).toHaveLength(0);
    expect(w.get(".chat-sidebar").element).toBe(panel);
    expect(w.get(".chat-sidebar-scroll").element.scrollTop).toBe(50);
  } finally {
    time.mockRestore();
  }
});

it("starts with a hidden history panel on mobile and respects reduced motion", async () => {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches:
      query === "(max-width: 640px)" ||
      query === "(prefers-reduced-motion: reduce)",
  }));
  await page("/chat");
  const layout = w.get<HTMLElement>(".chat-layout");
  const toggle = w.get(".sidebar-toggle");
  expect(layout.classes()).toContain("sidebar-hidden");
  expect(toggle.attributes("aria-expanded")).toBe("false");
  await toggle.trigger("click");
  expect(layout.classes()).not.toContain("sidebar-hidden");
  expect(layout.element.style.getPropertyValue("--chat-sidebar-position")).toBe(
    "1",
  );
  await toggle.trigger("click");
  expect(layout.classes()).toContain("sidebar-hidden");
  expect(layout.element.style.getPropertyValue("--chat-sidebar-position")).toBe(
    "0",
  );
  expect(frames).toHaveLength(0);
});

it("coalesces older-page clicks, deduplicates rows and preserves the reading anchor", async () => {
  const old = deferred();
  const original = vi.mocked(api).getMockImplementation()!;
  vi.mocked(api).mockImplementation(async (...args) =>
    args[0].includes("/a/messages") && args[0].includes("offset=0&")
      ? old.promise
      : original(...args),
  );
  await page();
  const el = w.get(".chat-scroll").element as HTMLElement;
  Object.defineProperty(el, "scrollHeight", {
    get: () => w.findAll("article.message").length * 10,
  });
  el.scrollTop = 100;
  const button = w
    .findAll("button")
    .find((b) => b.text() === "加载更早的消息")!;
  await Promise.all([button.trigger("click"), button.trigger("click")]);
  expect(
    vi.mocked(api).mock.calls.filter(([p]) => p.includes("offset=0&")),
  ).toHaveLength(1);
  old.resolve([...rows(0), rows(50)[0]]); // An overlapping boundary must not duplicate an existing message.
  await flushPromises();
  expect(w.findAll("article.message")).toHaveLength(100);
  expect(el.scrollTop).toBe(600);
});
it("aborts an old page on conversation changes and ignores late data", async () => {
  const old = deferred();
  const original = vi.mocked(api).getMockImplementation()!;
  vi.mocked(api).mockImplementation(async (...args) =>
    args[0].includes("/a/messages") && args[0].includes("offset=0&")
      ? old.promise
      : original(...args),
  );
  const router = await page();
  await w
    .findAll("button")
    .find((b) => b.text() === "加载更早的消息")!
    .trigger("click");
  const signal = vi
    .mocked(api)
    .mock.calls.find(([p]) => p.includes("offset=0&"))![3];
  await router.push("/chat/b");
  await flushPromises();
  expect(signal?.aborted).toBe(true);
  old.resolve(rows(0));
  await flushPromises();
  expect(w.findAll("article.message")).toHaveLength(50);
  expect(w.text()).not.toContain("a0");
});
it("scrolls at most once per animation frame and respects scrolling up", async () => {
  const completion = deferred();
  let receive!: (event: any) => void;
  vi.mocked(stream).mockImplementationOnce(async (_path, _body, fn) => {
    receive = fn;
    await completion.promise;
  });
  await page("/chat");
  await w.get("textarea").setValue("你好");
  const submitted = w.get("form").trigger("submit");
  await flushPromises();
  for (let i = 0; i < 100; i++)
    receive({ choices: [{ delta: { content: "字" } }] });
  await flushPromises();
  expect(frames).toHaveLength(1);
  frames.shift()!(0);
  const el = w.get(".chat-scroll").element as HTMLElement;
  Object.defineProperties(el, {
    scrollHeight: { value: 2000, configurable: true },
    clientHeight: { value: 400, configurable: true },
  });
  el.scrollTop = 0;
  await w.get(".chat-scroll").trigger("scroll");
  const count = vi.mocked(HTMLElement.prototype.scrollTo).mock.calls.length;
  receive({ choices: [{ delta: { content: "不会拉回底部" } }] });
  await flushPromises();
  frames.shift()!(0);
  expect(vi.mocked(HTMLElement.prototype.scrollTo).mock.calls).toHaveLength(
    count,
  );
  completion.resolve();
  await submitted;
  await flushPromises();
});
