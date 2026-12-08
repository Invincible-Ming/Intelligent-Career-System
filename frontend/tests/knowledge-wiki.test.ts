// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";

const mockUser = vi.hoisted(() => ({ id: "admin-1", is_admin: true }));
vi.mock("../src/composables/session", () => ({
  session: { user: mockUser, options: {} },
  notify: vi.fn(),
}));
vi.mock("../src/lib/api", () => ({
  api: vi.fn(),
  qs: (p: Record<string, unknown>) => {
    const clean = Object.entries(p || {}).filter(([, v]) => v !== "" && v !== undefined && v !== null);
    return clean.length ? "?" + new URLSearchParams(clean.map(([k, v]) => [k, String(v)])).toString() : "";
  },
  download: vi.fn(async () => {}),
  request: vi.fn(),
}));

import { api } from "../src/lib/api";
import KnowledgeView from "../src/views/KnowledgeView.vue";

let wrapper: ReturnType<typeof mount> | undefined;

const rawDoc = {
  id: "doc-1",
  filename: "Agent架构指南.md",
  document_type: "knowledge",
  visibility: "public",
  status: "ready",
  processing_stage: "completed",
  chunk_count: 5,
};

const wikiIndexPayload = {
  pages: [
    {
      slug: "agent-rag",
      title: "Agent 与混合检索",
      category: "技术架构",
      summary: "融合向量检索、BM25 与 BGE 重排。",
      links: ["prompt-cache"],
      source_count: 1,
      contradiction_count: 0,
      version: 2,
      updated_at: "2026-11-30T10:00:00Z",
    },
    {
      slug: "prompt-cache",
      title: "显式 Prompt Cache 机制",
      category: "性能优化",
      summary: "稳定系统前缀缓存复用。",
      links: ["agent-rag"],
      source_count: 1,
      contradiction_count: 0,
      version: 1,
      updated_at: "2026-11-30T10:05:00Z",
    },
  ],
  categories: ["技术架构", "性能优化"],
  stats: {
    total_pages: 2,
    public_docs_total: 2,
    compiled_docs: 1,
    pending_docs: 1,
    failed_docs: 0,
    orphan_pages: 0,
    broken_links: 0,
    contradictions_count: 0,
  },
  compile_job: { running: false, stop_requested: false, total: 7, processed: 7, compiled: 7, failed: 0, last_error: "" },
  graph: {
    nodes: [
      { slug: "agent-rag", title: "Agent 与混合检索", category: "技术架构", source_count: 1, degree: 2 },
      { slug: "prompt-cache", title: "显式 Prompt Cache 机制", category: "性能优化", source_count: 1, degree: 2 },
    ],
    edges: [{ source: "agent-rag", target: "prompt-cache" }],
  },
};

beforeEach(() => {
  mockUser.is_admin = true;
  vi.mocked(api).mockReset().mockImplementation(async (path, method) => {
    if (path.startsWith("/knowledge/wiki/index")) return wikiIndexPayload;
    if (path === "/knowledge/wiki/pages/agent-rag") {
      return {
        ...wikiIndexPayload.pages[0],
        content_md: "参考 [[prompt-cache|显式缓存机制]] 优化尾延迟。",
        source_doc_ids: ["doc-1"],
        sources: [{ document_id: "doc-1", filename: rawDoc.filename, status: "ready", processing_stage: "completed", chunk_count: 5 }],
        related_pages: [{ slug: "prompt-cache", title: "显式 Prompt Cache 机制", category: "性能优化" }],
        backlinks: [{ slug: "prompt-cache", title: "显式 Prompt Cache 机制", category: "性能优化" }],
        contradictions: [],
      };
    }
    if (path === "/knowledge/wiki/pages/prompt-cache") {
      return {
        ...wikiIndexPayload.pages[1],
        content_md: "系统前缀通过 ephemeral 标记复用。",
        source_doc_ids: ["doc-1"],
        sources: [{ document_id: "doc-1", filename: rawDoc.filename, status: "ready", processing_stage: "completed", chunk_count: 5 }],
        backlinks: [],
        contradictions: [],
      };
    }
    if (path === "/knowledge/wiki/compile" && method === "POST") {
      return { processed: 1, compiled_doc_ids: ["doc-2"], failed_doc_ids: [], affected_slugs: ["agent-rag"], pending_docs: 0 };
    }
    if (path === "/knowledge/wiki/compile-all" && method === "POST") {
      return {
        started: true,
        job: { running: true, stop_requested: false, total: 1, processed: 0, compiled: 0, failed: 0, last_error: "" },
      };
    }
    if (path === "/knowledge/wiki/compile-stop" && method === "POST") {
      return { running: false, stop_requested: true, total: 1, processed: 1, compiled: 1, failed: 0, last_error: "" };
    }
    if (path === "/knowledge/wiki/lint" && method === "POST") {
      return { summary: "巡检 2 个词条：无异常", broken_links: {}, orphan_pages: [], uncompiled_doc_ids: [], contradictions: {}, stale_sources_cleaned: 0, llm_checked: true };
    }
    if (path === "/knowledge/wiki/logs") {
      return {
        logs: [
          { id: "l1", action: "ingest", summary: "编译 Agent架构指南.md", affected_slugs: ["agent-rag"], details: {}, created_at: "2026-11-30T10:00:00Z" },
          { id: "l2", action: "compile_failed", summary: "Wiki 字段校验失败", details: { validation_fields: [
            { path: "pages[0].paragraph_sources[0].quote", type: "string_too_short" },
          ] } },
        ],
        ingestions: [{ document_id: "doc-1", filename: rawDoc.filename, status: "compiled", attempts: 1, affected_slugs: ["agent-rag"] }],
      };
    }
    if (path === "/documents/doc-1/text") {
      return { id: "doc-1", filename: rawDoc.filename, content: "# 原文内容\n混合检索详细介绍", truncated: false };
    }
    return { items: [rawDoc], page: 1, pages: 1, total: 1 };
  });
});

afterEach(() => {
  wrapper?.unmount();
});

function mountView(wikiSlug?: string) {
  wrapper = mount(KnowledgeView, {
    props: { wikiSlug },
    global: {
      stubs: {
        Modal: {
          props: ["title", "open", "wide", "payload"],
          emits: ["close"],
          template: '<section v-if="open" role="dialog"><h2>{{ title }}</h2><slot :payload="payload" /></section>',
        },
      },
    },
  });
  return wrapper;
}

it("opens the requested Wiki article instead of the first catalog entry", async () => {
  const w = mountView("prompt-cache");
  await flushPromises();
  expect(w.get(".wiki-article h2").text()).toBe("显式 Prompt Cache 机制");
  expect(vi.mocked(api)).not.toHaveBeenCalledWith("/knowledge/wiki/pages/agent-rag");
  await w.setProps({ wikiSlug: "agent-rag" });
  await flushPromises();
  expect(w.get(".wiki-article h2").text()).toBe("Agent 与混合检索");
});

it("renders public wiki, navigates [[slug]] cross-links, opens raw source preview, and enforces admin buttons", async () => {
  const w = mountView();
  await flushPromises();

  // Mine tab must not load wiki index eagerly.
  expect(vi.mocked(api).mock.calls.some(([p]) => String(p).startsWith("/knowledge/wiki/"))).toBe(false);

  await w.findAll("button").find((b) => b.text() === "公共资料")!.trigger("click");
  await flushPromises();

  expect(w.text()).toContain("Agent 与混合检索");
  expect(w.text()).toContain("增量编译 (1)");
  expect(w.text()).toContain("Lint 巡检");
  expect(w.find(".wiki-compile-progress").exists()).toBe(false);
  expect(w.get('[aria-label="相关词条"] button').text()).toBe("显式 Prompt Cache 机制");
  expect(w.get('.wiki-source-pill').text()).toContain(rawDoc.filename);

  // Click [[prompt-cache|显式缓存机制]] rendered inside Markdown.
  const crossLink = w.get('.wiki-article button.wiki-link[data-wiki-slug="prompt-cache"]');
  await crossLink.trigger("click");
  await flushPromises();
  expect(w.get(".wiki-article h2").text()).toBe("显式 Prompt Cache 机制");

  // Click raw citation "预览" to open existing document preview modal.
  await w.get(".wiki-source-pill button.text-button").trigger("click");
  await flushPromises();
  expect(w.get('[role="dialog"] h2').text()).toBe("Agent架构指南.md");

  // Switch to graph & logs views cleanly.
  await w.findAll("button").find((b) => b.text() === "关系图谱")!.trigger("click");
  await flushPromises();
  expect(w.findAll("svg.wiki-graph-svg circle")).toHaveLength(2);

  await w.findAll("button").find((b) => b.text() === "变更日志")!.trigger("click");
  await flushPromises();
  expect(w.text()).toContain("编译 Agent架构指南.md");
  expect(w.text()).toContain("pages[0].paragraph_sources[0].quote · string_too_short");

  // Trigger compile & lint admin actions.
  await w.findAll("button").find((b) => b.text().startsWith("增量编译"))!.trigger("click");
  await flushPromises();
  expect(w.find(".wiki-compile-progress").exists()).toBe(false);
  await w.findAll("button").find((b) => b.text().includes("Lint 巡检"))!.trigger("click");
  await flushPromises();
  expect(vi.mocked(api)).toHaveBeenCalledWith("/knowledge/wiki/compile", "POST", { limit: 1 });
  expect(vi.mocked(api)).toHaveBeenCalledWith("/knowledge/wiki/lint", "POST", { use_llm: true });

  // Trigger full compile-all and cancel job cleanly.
  let jobRunning = false;
  let jobStopped = false;
  let jobWaiting = true;
  let jobProcessed = 0;
  const compileJob = () => ({
    running: jobRunning, stop_requested: jobStopped, total: 2, processed: jobProcessed,
    active: jobRunning && !jobWaiting ? 1 : 0,
    waiting_for_current: jobWaiting, compiled: jobProcessed, failed: 0, last_error: "",
  });
  vi.mocked(api).mockImplementation(async (path, method) => {
    if (path.startsWith("/knowledge/wiki/index")) {
      return {
        ...wikiIndexPayload,
        compile_job: compileJob(),
      };
    }
    if (path === "/knowledge/wiki/compile-all" && method === "POST") {
      jobRunning = true;
      return {
        started: true,
        job: compileJob(),
      };
    }
    if (path === "/knowledge/wiki/compile-stop" && method === "POST") {
      jobRunning = false;
      jobStopped = true;
      return compileJob();
    }
    if (path === "/knowledge/wiki/compile-status") {
      return compileJob();
    }
    return { items: [rawDoc], page: 1, pages: 1, total: 1 };
  });
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  try {
    await w.findAll("button").find((b) => b.text().startsWith("全部增量编译"))!.trigger("click");
    await flushPromises();
    expect(vi.mocked(api)).toHaveBeenCalledWith("/knowledge/wiki/compile-all", "POST", { include_failed: true, force: false });
    expect(w.text()).toContain("后台全量增量编译 · 等待当前资料完成");
    vi.mocked(api).mockClear();
    jobProcessed = 1;
    jobWaiting = false;
    await vi.advanceTimersByTimeAsync(3500);
    expect(vi.mocked(api).mock.calls.map(([path]) => path)).toEqual(["/knowledge/wiki/compile-status"]);
    expect(w.get("progress[aria-label='Wiki 编译进度']").attributes("aria-valuetext")).toBe("已处理 1 / 2 份");
    expect(w.get(".wiki-compile-progress").text()).toContain("1 份处理中");
    expect(w.get(".wiki-compile-progress").text()).toContain("50%");
  } finally {
    vi.useRealTimers();
  }
  await w.findAll("button").find((b) => b.text().startsWith("停止编译"))!.trigger("click");
  await flushPromises();
  expect(vi.mocked(api)).toHaveBeenCalledWith("/knowledge/wiki/compile-stop", "POST");
  expect(w.get(".wiki-compile-progress").text()).toContain("已暂停");
  expect(w.get(".wiki-compile-progress").text()).toContain("50%");
});

it("advances manual compile using completed responses and keeps the failure count", async () => {
  type CompileReply = { processed: number; compiled_doc_ids: string[]; failed_doc_ids: string[]; pending_docs: number };
  const replies: Array<(reply: CompileReply) => void> = [];
  const original = vi.mocked(api).getMockImplementation()!;
  vi.mocked(api).mockImplementation(async (...args) => {
    const [path, method] = args;
    if (path.startsWith("/knowledge/wiki/index")) {
      return { ...wikiIndexPayload, stats: { ...wikiIndexPayload.stats, pending_docs: 2 } };
    }
    if (path === "/knowledge/wiki/compile" && method === "POST") {
      return new Promise<CompileReply>((resolve) => replies.push(resolve));
    }
    return original(...args);
  });

  const w = mountView();
  await flushPromises();
  await w.findAll("button").find((b) => b.text() === "公共资料")!.trigger("click");
  await flushPromises();
  await w.findAll("button").find((b) => b.text().startsWith("增量编译"))!.trigger("click");
  const report = () => w.get(".wiki-compile-progress");
  expect(report().text()).toContain("已处理 0 / 2 份");

  replies[0]({ processed: 1, compiled_doc_ids: ["doc-1"], failed_doc_ids: [], pending_docs: 1 });
  await flushPromises();
  expect(report().text()).toContain("已处理 1 / 2 份");
  expect(report().text()).toContain("50%");

  replies[1]({ processed: 1, compiled_doc_ids: [], failed_doc_ids: ["doc-2"], pending_docs: 0 });
  await flushPromises();
  expect(report().text()).toContain("已结束");
  expect(report().text()).toContain("成功 1 · 失败 1");
  expect(report().text()).toContain("本批已处理 2 / 2 份");
  expect(report().text()).toContain("100%");
});

it("counts failed documents and retries up to three when there are no pending documents", async () => {
  let failed = 4;
  let attempts = 0;
  const original = vi.mocked(api).getMockImplementation()!;
  vi.mocked(api).mockImplementation(async (...args) => {
    const [path, method] = args;
    if (path.startsWith("/knowledge/wiki/index")) {
      return { ...wikiIndexPayload, pages: [], stats: { ...wikiIndexPayload.stats, pending_docs: 0, failed_docs: failed } };
    }
    if (path === "/knowledge/wiki/compile" && method === "POST") {
      attempts += 1;
      if (attempts === 1) {
        return { processed: 1, compiled_doc_ids: [], failed_doc_ids: ["doc-1"], pending_docs: 0 };
      }
      failed -= 1;
      return { processed: 1, compiled_doc_ids: [`doc-${attempts}`], failed_doc_ids: [], pending_docs: 0 };
    }
    return original(...args);
  });

  const w = mountView();
  const button = (label: string) => w.findAll("button").find((b) => b.text() === label)!;
  await flushPromises();
  await button("公共资料").trigger("click");
  await flushPromises();
  expect(button("增量编译 (4)").attributes("disabled")).toBeUndefined();
  expect(button("全部增量编译 (4)").exists()).toBe(true);
  expect(w.text()).toContain("失败待重试 4");

  await button("立即增量编译 (4)").trigger("click");
  await flushPromises();
  expect(attempts).toBe(3);
  expect(w.get(".wiki-compile-progress").text()).toContain("成功 2 · 失败 1");
  expect(w.get(".wiki-compile-progress").text()).toContain("剩余待处理 2 份");
  expect(button("增量编译 (2)").exists()).toBe(true);
});

it("hides admin compile and lint buttons for ordinary users", async () => {
  mockUser.is_admin = false;
  const w = mountView();
  await flushPromises();
  await w.findAll("button").find((b) => b.text() === "公共资料")!.trigger("click");
  await flushPromises();
  expect(w.text()).not.toContain("增量编译");
  expect(w.text()).not.toContain("Lint 巡检");
  expect(w.text()).not.toContain("修订词条");
});

it("offers one-click catalog repair after lint and hides resolved historical compile banners", async () => {
  let lintStage = 0;
  let pending = 0;
  let failed = 0;
  const original = vi.mocked(api).getMockImplementation()!;
  vi.mocked(api).mockImplementation(async (...args) => {
    const [path, method] = args;
    if (path.startsWith("/knowledge/wiki/index")) {
      return {
        ...wikiIndexPayload,
        stats: { ...wikiIndexPayload.stats, pending_docs: pending, failed_docs: failed },
        compile_job: {
          running: false, stop_requested: false, waiting_for_current: false,
          active: 0, total: 5, processed: 5, compiled: 4, failed: 1, last_error: "历史失败",
        },
      };
    }
    if (path === "/knowledge/wiki/lint" && method === "POST") {
      lintStage += 1;
      if (lintStage === 1) {
        return {
          summary: "发现 1 处断链与 1 组同名词条",
          duplicate_titles: { "agent-rag": ["agent-rag", "agent-rag-dup"] },
          broken_links: { "agent-rag": ["missing-link"] },
          missing_paragraph_evidence: ["prompt-cache"],
          orphan_pages: [],
          uncompiled_doc_ids: [],
          contradictions: {},
          stale_sources_cleaned: 0,
          llm_checked: true,
        };
      }
      return {
        summary: "巡检 2 个词条：无异常",
        duplicate_titles: {},
        broken_links: {},
        missing_paragraph_evidence: [],
        orphan_pages: [],
        uncompiled_doc_ids: [],
        contradictions: {},
        stale_sources_cleaned: 0,
        llm_checked: false,
      };
    }
    if (path === "/knowledge/wiki/repair" && method === "POST") {
      return {
        merges: [{ primary: "agent-rag", aliases: ["agent-rag-dup"] }],
        repaired_links: 0,
        unwrapped_links: 1,
        restored_evidence: ["prompt-cache"],
      };
    }
    return original(...args);
  });

  const w = mountView();
  await flushPromises();
  await w.findAll("button").find((b) => b.text() === "公共资料")!.trigger("click");
  await flushPromises();

  // Historical failed batch is hidden automatically when all documents are compiled.
  expect(w.find(".wiki-compile-progress").exists()).toBe(false);

  // When pending/failed docs remain, historical failed batch renders and can be dismissed.
  pending = 1;
  await w.findAll("button").find((b) => b.attributes("aria-label") === "刷新文件")!.trigger("click");
  await flushPromises();
  expect(w.find(".wiki-compile-progress").exists()).toBe(true);
  await w.get(".wiki-compile-progress button.text-button").trigger("click");
  await flushPromises();
  expect(w.find(".wiki-compile-progress").exists()).toBe(false);

  // When lint finds repairable catalog issues, admin can run repair in one click.
  await w.findAll("button").find((b) => b.text().includes("Lint 巡检"))!.trigger("click");
  await flushPromises();
  expect(w.text()).toContain("missing-link");
  const repairBtn = w.findAll("button").find((b) => b.text() === "一键修复目录问题")!;
  expect(repairBtn.exists()).toBe(true);
  await repairBtn.trigger("click");
  await flushPromises();

  expect(vi.mocked(api)).toHaveBeenCalledWith("/knowledge/wiki/repair", "POST", { merge_duplicates: true });
  expect(vi.mocked(api)).toHaveBeenCalledWith("/knowledge/wiki/lint", "POST", { use_llm: false });
  expect(w.findAll("button").find((b) => b.text() === "一键修复目录问题")).toBeUndefined();
});

it("preserves server body search matches, paginates index/logs, renders source quotes, and focuses subgraphs", async () => {
  const original = vi.mocked(api).getMockImplementation()!;
  vi.mocked(api).mockImplementation(async (path, method, body) => {
    if (String(path).startsWith("/knowledge/wiki/index")) {
      const qsRaw = String(path).split("?")[1] || "";
      const params = new URLSearchParams(qsRaw);
      const q = params.get("query") || "";
      const pageNum = Number(params.get("page") || "1");
      if (q === "正文独有词") {
        return {
          ...wikiIndexPayload,
          pages: [
            {
              slug: "body-match",
              title: "正文字段命中词条",
              category: "技术架构",
              summary: "摘要里不包含那个词",
              links: [],
              source_count: 1,
              degree: 2,
              contradiction_count: 1,
              version: 1,
            },
          ],
          total: 1,
          page: 1,
          has_more: false,
          category_counts: { 技术架构: 1 },
        };
      }
      if (pageNum === 2) {
        return {
          ...wikiIndexPayload,
          pages: [wikiIndexPayload.pages[1]],
          total: 2,
          page: 2,
          has_more: false,
          category_counts: { 技术架构: 1, 性能优化: 1 },
        };
      }
      return {
        ...wikiIndexPayload,
        pages: [wikiIndexPayload.pages[0]],
        total: 2,
        page: 1,
        has_more: true,
        category_counts: { 技术架构: 1, 性能优化: 1 },
      };
    }
    if (path === "/knowledge/wiki/pages/agent-rag") {
      return {
        ...wikiIndexPayload.pages[0],
        content_md: "参考 [[prompt-cache|显式缓存机制]]。",
        source_doc_ids: ["doc-1"],
        sources: [
          {
            document_id: "doc-1",
            filename: rawDoc.filename,
            status: "ready",
            processing_stage: "completed",
            chunk_count: 5,
            quote_count: 2,
            sample_quotes: ["混合检索把 BM25 稀疏得分与稠密向量结合。"],
          },
        ],
        related_pages: [{ slug: "prompt-cache", title: "显式 Prompt Cache 机制", category: "性能优化" }],
        backlinks: [],
        contradictions: [],
      };
    }
    if (path === "/knowledge/wiki/pages/body-match") {
      return {
        slug: "body-match",
        title: "正文字段命中词条",
        category: "技术架构",
        summary: "摘要里不包含那个词",
        content_md: "这里包含 正文独有词。",
        source_doc_ids: ["doc-1"],
        sources: [],
        related_pages: [],
        backlinks: [],
        contradictions: [],
        version: 1,
      };
    }
    if (String(path).startsWith("/knowledge/wiki/graph")) {
      const params = new URLSearchParams(String(path).split("?")[1] || "");
      const focus = params.get("focus_slug") || null;
      return {
        nodes: [
          { slug: "agent-rag", title: "Agent 与混合检索", category: "技术架构", summary: "枢纽", source_count: 1, degree: 2, in_degree: 1, out_degree: 1 },
          { slug: "prompt-cache", title: "显式 Prompt Cache 机制", category: "性能优化", summary: "缓存", source_count: 1, degree: 1, in_degree: 1, out_degree: 0 },
        ],
        edges: [{ source: "agent-rag", target: "prompt-cache" }],
        focus_slug: focus,
        total_nodes: 20,
        total_edges: 35,
        truncated: true,
      };
    }
    if (String(path).startsWith("/knowledge/wiki/logs")) {
      const params = new URLSearchParams(String(path).split("?")[1] || "");
      const ingStatus = params.get("ingestion_status") || "";
      const act = params.get("action") || "";
      const offset = Number(params.get("offset") || "0");
      return {
        logs: act === "manual"
          ? [{ id: "l-manual", action: "manual", summary: "手动修订词条", affected_slugs: ["agent-rag"], details: {} }]
          : offset > 0
            ? [{ id: "l-page2", action: "lint", summary: "第二页日志", affected_slugs: [], details: {} }]
            : [{ id: "l-1", action: "ingest", summary: "编译 Agent架构指南.md", affected_slugs: ["agent-rag"], details: {} }],
        ingestions: ingStatus === "failed"
          ? [{ document_id: "doc-bad", filename: "失败文档.md", status: "failed", attempts: 2, error_message: "解析异常" }]
          : [{ document_id: "doc-1", filename: rawDoc.filename, status: "compiled", attempts: 1, affected_slugs: ["agent-rag"] }],
        total_logs: 2,
        has_more_logs: offset === 0 && !act,
        total_ingestions: 1,
        has_more_ingestions: false,
        ingestion_counts: { compiled: 1, failed: 1 },
      };
    }
    return original(path, method, body);
  });

  const w = mountView();
  await flushPromises();
  await w.findAll("button").find((b) => b.text() === "公共资料")!.trigger("click");
  await flushPromises();

  // Search placeholder explains full-text Wiki scope, and verified quotes render in reader.
  expect(w.get(".search-field input").attributes("placeholder")).toContain("正文搜索百科");
  expect(w.text()).toContain("引用 2 处");
  expect(w.text()).toContain("混合检索把 BM25 稀疏得分与稠密向量结合");
  expect(w.text()).toContain("已显示 1 / 2 条");

  // Load more sidebar pages cleanly appends page 2 without dropping page 1.
  await w.findAll("button").find((b) => b.text().includes("加载更多词条"))!.trigger("click");
  await flushPromises();
  expect(w.findAll(".wiki-index-item")).toHaveLength(2);

  // Body search matches returned by backend are NOT hidden by client summary/title filter.
  await w.get(".search-field input").setValue("正文独有词");
  await w.get("form.filter-row").trigger("submit");
  await flushPromises();
  expect(w.findAll(".wiki-index-item")).toHaveLength(1);
  expect(w.get(".wiki-index-item strong").text()).toBe("正文字段命中词条");

  // Focus graph from active article uses /knowledge/wiki/graph and shows truncated summary & inspector.
  await w.get(".search-field input").setValue("");
  await w.get("form.filter-row").trigger("submit");
  await flushPromises();
  await w.findAll("button").find((b) => b.text() === "在图谱中查看")!.trigger("click");
  await flushPromises();
  expect(w.text()).toContain("展示 2 / 20 个词条");
  expect(w.get(".wiki-graph-inspector h3").text()).toBe("Agent 与混合检索");

  // Switch to logs and test action/status filters and log pagination.
  await w.findAll("button").find((b) => b.text() === "变更日志")!.trigger("click");
  await flushPromises();
  await w.findAll("button").find((b) => b.text() === "加载更多变更日志")!.trigger("click");
  await flushPromises();
  expect(w.text()).toContain("第二页日志");

  await w.findAll(".wiki-logs-toolbar button").find((b) => b.text() === "人工修订")!.trigger("click");
  await flushPromises();
  expect(w.text()).toContain("手动修订词条");

  await w.findAll(".wiki-logs-toolbar button").find((b) => b.text().startsWith("失败"))!.trigger("click");
  await flushPromises();
  expect(w.text()).toContain("失败文档.md");
});

it("supports failed-only batch retry, contradiction editing, and in-place knowledge document replace", async () => {
  const original = vi.mocked(api).getMockImplementation()!;
  vi.mocked(api).mockImplementation(async (path, method, body) => {
    if (String(path).startsWith("/knowledge/wiki/index")) {
      return {
        ...wikiIndexPayload,
        stats: { ...wikiIndexPayload.stats, pending_docs: 2, failed_docs: 1 },
      };
    }
    if (path === "/knowledge/wiki/pages/agent-rag" && !method) {
      return {
        ...wikiIndexPayload.pages[0],
        content_md: "参考 [[prompt-cache|显式缓存机制]]。",
        source_doc_ids: ["doc-1"],
        sources: [],
        related_pages: [],
        backlinks: [],
        contradictions: ["2025 版结论已过期"],
      };
    }
    if (path === "/knowledge/wiki/pages/agent-rag" && method === "PUT") {
      return { ...wikiIndexPayload.pages[0], ...body, version: 3 };
    }
    if (path === "/documents/doc-1/replace" && method === "PUT") {
      return { document: rawDoc, deduplicated: false };
    }
    return original(path, method, body);
  });

  const w = mountView();
  await flushPromises();
  await w.findAll("button").find((b) => b.text() === "公共资料")!.trigger("click");
  await flushPromises();

  const retryFailedBtn = w.findAll("button").find((b) => b.text() === "仅重试失败 (1)")!;
  expect(retryFailedBtn.exists()).toBe(true);
  await retryFailedBtn.trigger("click");
  await flushPromises();
  expect(vi.mocked(api)).toHaveBeenCalledWith("/knowledge/wiki/compile-all", "POST", {
    include_failed: true,
    force: false,
    failed_only: true,
  });

  await w.findAll("button").find((b) => b.text().includes("修订词条"))!.trigger("click");
  await flushPromises();
  const textareaList = w.findAll('[role="dialog"] textarea');
  expect((textareaList[1].element as HTMLTextAreaElement).value).toContain("2025 版结论已过期");
  await textareaList[1].setValue("已核销冲突一\n补充口径二");
  await w.get('[role="dialog"] form').trigger("submit");
  await flushPromises();
  expect(vi.mocked(api)).toHaveBeenCalledWith(
    "/knowledge/wiki/pages/agent-rag",
    "PUT",
    expect.objectContaining({ contradictions: ["已核销冲突一", "补充口径二"] }),
  );

  // Switch to "我的文件" and trigger in-place document replace.
  await w.findAll("button").find((b) => b.text() === "我的文件")!.trigger("click");
  await flushPromises();
  const replaceInput = w.get('input[aria-label="选择用于原地替换的知识库文件"]');
  const file = new File(["# updated"], "Agent架构指南.md", { type: "text/markdown" });
  Object.defineProperty(replaceInput.element, "files", { value: [file], configurable: true });
  await w.get("button.document-replace").trigger("click");
  await replaceInput.trigger("change");
  await flushPromises();
  expect(vi.mocked(api)).toHaveBeenCalledWith(
    "/documents/doc-1/replace",
    "PUT",
    expect.any(FormData),
  );
});

it("keeps full lint findings in a persistent modal and exposes structured lint details in logs", async () => {
  const manySlugs = Array.from({ length: 15 }, (_, idx) => `slug-${idx}`);
  const lintPayload = {
    summary: "巡检 2 个词条：语义分片 2/2 共发现 1 项待核实",
    duplicate_titles: {},
    broken_links: {},
    missing_paragraph_evidence: [],
    orphan_pages: [],
    unreferenced_pages: ["prompt-cache"],
    uncompiled_doc_ids: [],
    contradictions: { "agent-rag": ["存在新旧口径差异"] },
    semantic_suggestions: { "prompt-cache": ["与显式缓存章节存在交叉链接缺失"] },
    semantic_notes: ["第二批发现 1 处交叉链接建议"],
    semantic_batches_total: 2,
    semantic_batches_failed: 0,
    llm_checked: true,
  };
  const original = vi.mocked(api).getMockImplementation()!;
  vi.mocked(api).mockImplementation(async (path, method, body) => {
    if (path === "/knowledge/wiki/lint" && method === "POST") {
      return lintPayload;
    }
    if (String(path).startsWith("/knowledge/wiki/logs")) {
      return {
        logs: [
          {
            id: "lint-log-1",
            action: "lint",
            summary: lintPayload.summary,
            affected_slugs: manySlugs,
            details: lintPayload,
            created_at: "2026-12-02T05:21:08Z",
          },
        ],
        ingestions: [],
        total_logs: 1,
        has_more_logs: false,
        total_ingestions: 0,
        has_more_ingestions: false,
        ingestion_counts: {},
      };
    }
    return original(path, method, body);
  });

  const w = mountView();
  await flushPromises();
  await w.findAll("button").find((b) => b.text() === "公共资料")!.trigger("click");
  await flushPromises();

  // Clicking Lint opens persistent detailed modal with clickable semantic suggestion links.
  await w.findAll("button").find((b) => b.text().includes("Lint 巡检"))!.trigger("click");
  await flushPromises();
  const dialog = w.get('[role="dialog"]');
  expect(dialog.get("h2").text()).toBe("Wiki 一致性与健康巡检报告");
  expect(dialog.text()).toContain("与显式缓存章节存在交叉链接缺失");
  expect(dialog.text()).toContain("语义分片 2/2");

  // Click semantic finding slug inside modal -> closes modal and opens target page.
  await dialog.findAll("button.wiki-link").find((b) => b.text() === "prompt-cache")!.trigger("click");
  await flushPromises();
  expect(w.find('[role="dialog"]').exists()).toBe(false);
  expect(w.get(".wiki-article h2").text()).toBe("显式 Prompt Cache 机制");

  // Logs view collapses >12 affected_slugs cleanly and re-opens persisted lint details modal.
  await w.findAll("button").find((b) => b.text() === "变更日志")!.trigger("click");
  await flushPromises();
  expect(w.findAll(".wiki-log-entry button.wiki-link")).toHaveLength(12);
  await w.findAll(".wiki-log-entry button.text-button").find((b) => b.text().includes("展开全部 (15)"))!.trigger("click");
  expect(w.findAll(".wiki-log-entry button.wiki-link")).toHaveLength(15);

  await w.findAll(".wiki-log-entry button.text-button").find((b) => b.text() === "查看巡检详情")!.trigger("click");
  await flushPromises();
  expect(w.get('[role="dialog"] h2').text()).toBe("Wiki 一致性与健康巡检报告");
  expect(w.get('[role="dialog"]').text()).toContain("存在新旧口径差异");
});
