// @vitest-environment jsdom
import { beforeEach, afterEach, expect, it, vi } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
vi.mock("../src/composables/session", () => ({
  session: { user: { id: "u", is_admin: false }, options: {} },
  notify: vi.fn(),
}));
vi.mock("../src/lib/api", () => ({
  api: vi.fn(),
  qs: (p: any) => "?" + new URLSearchParams(p),
  download: vi.fn(),
  request: vi.fn(),
}));
import { api } from "../src/lib/api";
import { documentState } from "../src/lib/document_state";
import KnowledgeView from "../src/views/KnowledgeView.vue";
let w: ReturnType<typeof mount>;
const doc = {
  id: "d",
  filename: "资料.md",
  document_type: "knowledge",
  status: "ready",
  processing_stage: "indexing",
  chunk_count: 1,
};
const page = (d = doc) => ({ items: [d], page: 1, pages: 2, total: 20 });
beforeEach(() => {
  vi.useFakeTimers();
  Object.defineProperty(document, "visibilityState", {
    value: "visible",
    configurable: true,
  });
  vi.mocked(api).mockReset().mockResolvedValue(page());
});
afterEach(() => {
  w?.unmount();
  vi.useRealTimers();
});
function mountPage() {
  w = mount(KnowledgeView, {
    global: { stubs: { Markdown: true, Modal: true } },
  });
  return w;
}
it("keeps polling ready documents until indexing is complete and shows the correct badge", async () => {
  mountPage();
  await flushPromises();
  expect(w.get(".badge").text()).toBe("索引构建中");
  await vi.advanceTimersByTimeAsync(2000);
  expect(api).toHaveBeenCalledTimes(2);
  vi.mocked(api).mockResolvedValue(
    page({ ...doc, processing_stage: "completed" }),
  );
  await vi.advanceTimersByTimeAsync(2000);
  expect(w.get(".badge").text()).toBe("检索就绪");
  await vi.advanceTimersByTimeAsync(30000);
  expect(api).toHaveBeenCalledTimes(3);
});
it("shows index failure separately without treating it as searchable", () => {
  expect(documentState({ ...doc, processing_stage: "failed" })).toEqual({
    status: "failed",
    pending: false,
    label: "索引失败",
  });
  expect(
    documentState({
      ...doc,
      document_type: "resume",
      processing_stage: "completed",
    }).label,
  ).toBe("解析完成");
});
it("switching filters on page 2 requests page 1 once and aborts the previous page", async () => {
  const signals: AbortSignal[] = [];
  vi.mocked(api).mockImplementation(async (path, _m, _b, signal) => {
    signals.push(signal!);
    if (path.includes("page=2&")) return new Promise(() => {});
    return page();
  });
  mountPage();
  await flushPromises();
  await w.get('[aria-label="下一页"]').trigger("click");
  await flushPromises();
  await w
    .findAll("button")
    .find((b) => b.text() === "公共资料")!
    .trigger("click");
  await flushPromises();
  expect(signals[1].aborted).toBe(true);
  const requests = vi.mocked(api).mock.calls.map(([path]) => path);
  expect(
    requests.filter((p) => p.startsWith("/knowledge/public-documents/page")),
  ).toHaveLength(1);
  expect(requests.at(-1)).toContain("page=1&");
});
it("backs off in hidden tabs, refreshes on return, and aborts on unmount", async () => {
  mountPage();
  await flushPromises();
  Object.defineProperty(document, "visibilityState", {
    value: "hidden",
    configurable: true,
  });
  document.dispatchEvent(new Event("visibilitychange"));
  await vi.advanceTimersByTimeAsync(29999);
  expect(api).toHaveBeenCalledTimes(1);
  await vi.advanceTimersByTimeAsync(1);
  expect(api).toHaveBeenCalledTimes(2);
  Object.defineProperty(document, "visibilityState", {
    value: "visible",
    configurable: true,
  });
  document.dispatchEvent(new Event("visibilitychange"));
  await flushPromises();
  expect(api).toHaveBeenCalledTimes(3);
  vi.mocked(api).mockImplementation(() => new Promise(() => {}));
  await vi.advanceTimersByTimeAsync(4000);
  const signal = vi.mocked(api).mock.calls.at(-1)![3];
  w.unmount();
  expect(signal?.aborted).toBe(true);
  await vi.advanceTimersByTimeAsync(60000);
  expect(api).toHaveBeenCalledTimes(4);
});

it("debounces filename filtering on page 2 and clears search results cleanly in search tab", async () => {
  vi.stubGlobal("prompt", vi.fn());
  vi.mocked(api).mockImplementation(async (path, method) => {
    if (path === "/search/hybrid" && method === "POST")
      return [{ content: "检索命中片段", score: 0.91, chunk_metadata: { title: "资料.md" } }];
    return page({ ...doc, processing_stage: "completed" });
  });
  mountPage();
  await flushPromises();
  const initialCalls = vi.mocked(api).mock.calls.length;

  await w.get(".search-field input").setValue("简历");
  expect(vi.mocked(api).mock.calls).toHaveLength(initialCalls);
  await vi.advanceTimersByTimeAsync(299);
  expect(vi.mocked(api).mock.calls).toHaveLength(initialCalls);
  await vi.advanceTimersByTimeAsync(1);
  await flushPromises();
  expect(vi.mocked(api).mock.calls).toHaveLength(initialCalls + 1);

  // Switch to search tab, run hybrid search, and clear search results with ×
  await w.findAll("button").find((b) => b.text() === "知识检索")!.trigger("click");
  await flushPromises();
  await w.get("form.filter-row").trigger("submit");
  await flushPromises();
  expect(w.findAll(".result-card")).toHaveLength(1);

  await w.get('[aria-label="清空搜索"]').trigger("click");
  await flushPromises();
  expect(w.findAll(".result-card")).toHaveLength(0);
  vi.unstubAllGlobals();
});
