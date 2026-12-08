<script setup lang="ts">
import { computed, ref, watch, onBeforeUnmount } from "vue";
import { api, qs, download, request as rawRequest } from "../lib/api";
import {
  canSubscribeEvents,
  subscribeEvents,
  SseUnavailableError,
} from "../lib/events";
import { session, notify } from "../composables/session";
import { beginFilePicker, finishFilePicker } from "../composables/filePicker";
import { date } from "../lib/format";
import { documentState } from "../lib/document_state";
import type { Row } from "../lib/types";
import Icon from "../components/Icon.vue";
import Modal from "../components/Modal.vue";
import SpringProgress from "../components/SpringProgress.vue";
import SpringSegments from "../components/SpringSegments.vue";
import LargeTitle from "../components/LargeTitle.vue";
import ChoiceField from "../components/ChoiceField.vue";
import Markdown from "../components/Markdown.vue";
const props = defineProps<{ wikiSlug?: string }>();
let pendingWikiSlug = props.wikiSlug;
const tab = ref(pendingWikiSlug ? "public" : "mine"),
  page = ref(1),
  query = ref(""),
  type = ref("all"),
  data = ref<Row>({ items: [], pages: 0, total: 0 }),
  loading = ref(false),
  uploadOpen = ref(false),
  entryMode = ref<"file" | "paste">("file"),
  preview = ref<PreviewState>(),
  downloadingPreview = ref(false),
  deleteTarget = ref<Row>(),
  deleting = ref(false),
  busy = ref(false),
  files = ref<File[]>([]),
  documentType = ref("resume"),
  company = ref(""),
  title = ref(""),
  content = ref(""),
  pasteType = ref(""),
  pasteTitle = ref(""),
  results = ref<Row[]>([]),
  topK = ref(5),
  searching = ref(false),
  busyDocs = ref<Record<string, string>>({}),
  publish = ref(false),
  editingId = ref(""),
  uploading = ref<{ index: number; total: number; name: string } | null>(null);
let searchRequest: AbortController | undefined;
function openUpload() {
  if (busy.value) return;
  if (editingId.value) {
    company.value = "";
    title.value = "";
    content.value = "";
  }
  editingId.value = "";
  entryMode.value = "file";
  uploadOpen.value = true;
}
const docTypeLabel: Record<string, string> = {
  resume: "个人简历",
  job_description: "岗位描述",
  knowledge: "知识资料",
};
const RESUME_HINTS = /(简历|resume|cv|个人档案)/i;
const JD_HINTS = /(岗位|职位|招聘|任职|职责|jd)/i;

/** Filenames are the only signal available before parsing, so a resume named
    "我的简历.pdf" never lands in the knowledge pipeline by default. */
function detectDocumentType() {
  for (const file of files.value) {
    const guessed = JD_HINTS.test(file.name)
      ? "job_description"
      : RESUME_HINTS.test(file.name)
        ? "resume"
        : undefined;
    if (guessed && guessed !== documentType.value) {
      documentType.value = guessed;
      notify(`已根据文件名识别为「${docTypeLabel[guessed]}」`);
      break;
    }
  }
}
function selectFiles(event: Event) {
  finishFilePicker();
  const input = event.currentTarget as HTMLInputElement;
  const selected = Array.from(input.files ?? []);
  input.value = "";
  if (!selected.length) return;
  files.value = selected;
  detectDocumentType();
}
function removeSelectedFile(index: number) {
  if (!busy.value) files.value = files.value.filter((_, i) => i !== index);
}
const docTypes = Object.entries(docTypeLabel).map(([value, label]) => ({ value, label }));
const filterTypes = [{ value: "all", label: "全部类型" }, ...docTypes];
type PastePreview = {
  document_type: string;
  filename: string;
  chunks: { content: string; section_title: string }[];
};
const pastePreview = ref<PastePreview>();
const pasteTypes = computed(() => {
  const detected = pastePreview.value?.document_type;
  return [
    { value: "", label: detected ? `自动识别 · ${docTypeLabel[detected]}` : "自动识别" },
    ...docTypes,
  ];
});
const pendingDocs = computed(() =>
  (data.value.items || []).filter((d: Row) => documentState(d).pending),
);
const pendingSummary = computed(() => {
  const stages = new Set(
    pendingDocs.value.map((d: Row) => documentState(d).label),
  );
  return [...stages].join(" · ");
});
const previewPending = ref(false);
const previewError = ref("");
const previewRevision = ref(0);
const pasteDraft = computed(() => {
  if (
    !uploadOpen.value ||
    entryMode.value !== "paste" ||
    editingId.value ||
    !content.value.trim()
  )
    return;
  return {
    content: content.value,
    document_type: pasteType.value || null,
    title: pasteTitle.value,
    company_name: company.value,
    job_title: title.value,
  };
});
const isJobPaste = computed(
  () =>
    !!editingId.value ||
    (pasteType.value || pastePreview.value?.document_type) ===
      "job_description",
);
watch(
  [pasteDraft, previewRevision],
  ([draft], _, onCleanup) => {
    previewPending.value = !!draft;
    previewError.value = "";
    if (!draft) {
      pastePreview.value = undefined;
      return;
    }
    const controller = new AbortController();
    const timer = setTimeout(async () => {
      try {
        const result = await api<PastePreview>(
          "/documents/paste/preview",
          "POST",
          draft,
          controller.signal,
        );
        if (!controller.signal.aborted) pastePreview.value = result;
      } catch (error) {
        if (!controller.signal.aborted)
          previewError.value =
            error instanceof Error ? error.message : "预览暂时不可用";
      } finally {
        if (!controller.signal.aborted) previewPending.value = false;
      }
    }, 350);
    onCleanup(() => {
      clearTimeout(timer);
      controller.abort();
    });
  },
  { flush: "sync" },
);
let serial = 0,
  timer: ReturnType<typeof setTimeout> | undefined,
  queryTimer: ReturnType<typeof setTimeout> | undefined,
  active = true,
  failures = 0;
let listRequest: AbortController | undefined;
let docStream: AbortController | undefined,
  docStreamKey = "";
let wikiPollTimer: ReturnType<typeof setTimeout> | undefined;
const renameTarget = ref<Row>();
const renameFilename = ref("");
const renaming = ref(false);

type PublicView = "wiki" | "raw" | "graph" | "logs";
const publicView = ref<PublicView>("wiki");
const defaultWikiStats = () => ({
  total_pages: 0,
  public_docs_total: 0,
  compiled_docs: 0,
  pending_docs: 0,
  failed_docs: 0,
  orphan_pages: 0,
  unreferenced_pages: 0,
  broken_links: 0,
  contradictions_count: 0,
});
const defaultCompileJob = () => ({
  running: false,
  stop_requested: false,
  waiting_for_current: false,
  active: 0,
  total: 0,
  processed: 0,
  compiled: 0,
  failed: 0,
  last_error: "",
});
const wikiIndex = ref<{
  pages: Row[];
  categories: string[];
  category_counts: Record<string, number>;
  total: number;
  page: number;
  has_more: boolean;
  stats: ReturnType<typeof defaultWikiStats>;
  graph: {
    nodes: Row[];
    edges: Row[];
    focus_slug?: string | null;
    total_nodes?: number;
    total_edges?: number;
    truncated?: boolean;
  };
  compile_job: ReturnType<typeof defaultCompileJob>;
}>({
  pages: [],
  categories: [],
  category_counts: {},
  total: 0,
  page: 1,
  has_more: false,
  stats: defaultWikiStats(),
  graph: { nodes: [], edges: [], total_nodes: 0, total_edges: 0, truncated: false },
  compile_job: defaultCompileJob(),
});
const wikiLoading = ref(false);
const wikiLoadingMore = ref(false);
const wikiBusy = ref("");
const wikiSort = ref<"default" | "updated" | "sources" | "degree">("default");
const wikiPageSize = 40;
const wikiSortOptions = [
  { value: "default", label: "按分类浏览" },
  { value: "updated", label: "最近更新" },
  { value: "sources", label: "来源最多" },
  { value: "degree", label: "关联最密" },
];
const wikiCompileAvailable = computed(() => wikiIndex.value.stats.pending_docs + wikiIndex.value.stats.failed_docs);
const manualWikiCompile = ref<ReturnType<typeof defaultCompileJob> | null>(null);
const dismissedBatchKey = ref("");
function batchKey(job: ReturnType<typeof defaultCompileJob>) {
  return `${job.total}:${job.processed}:${job.compiled}:${job.failed}:${job.stop_requested}:${job.last_error}`;
}
const wikiCompileProgress = computed(() => {
  const full = wikiIndex.value.compile_job;
  const manual = full.running ? null : manualWikiCompile.value;
  const job = manual ?? full;
  const finishedSuccessfully = !job.running && job.processed >= job.total && !job.failed && !job.last_error;
  const staleHistorical = !manual && !full.running && !full.stop_requested
    && full.processed >= full.total && wikiCompileAvailable.value === 0;
  if (!job.total || finishedSuccessfully || staleHistorical) return null;
  if (!job.running && dismissedBatchKey.value === `${manual ? "m" : "f"}:${batchKey(job)}`) return null;

  const name = manual ? "增量编译" : "后台全量增量编译";
  const waiting = job.running && job.waiting_for_current && !job.stop_requested;
  const state = job.running
    ? (job.stop_requested ? "正在暂停" : "进行中")
    : (job.stop_requested ? "已暂停" : job.processed < job.total ? "已中断" : "已结束");
  return {
    ...job,
    manual: Boolean(manual),
    label: waiting ? `${name} · 等待当前资料完成`
      : job.running && !job.stop_requested ? `${name}中` : `${name} · ${state}`,
    percent: Math.floor((Math.min(job.processed, job.total) / job.total) * 100),
  };
});
function dismissCompileProgress() {
  if (!wikiCompileProgress.value || wikiCompileProgress.value.running) return;
  dismissedBatchKey.value = `${wikiCompileProgress.value.manual ? "m" : "f"}:${batchKey(wikiCompileProgress.value)}`;
}
const wikiCategory = ref("");
const wikiCategoryOptions = computed(() => [
  { value: "", label: `全部分类 (${wikiIndex.value.stats.total_pages})` },
  ...wikiIndex.value.categories.map((category) => ({
    value: category,
    label: wikiIndex.value.category_counts[category] != null
      ? `${category} (${wikiIndex.value.category_counts[category]})`
      : category,
  })),
]);
const activeWikiSlug = ref("");
const activeWikiPage = ref<Row | null>(null);
const wikiPageLoading = ref(false);
const wikiGraph = ref<{
  nodes: Row[];
  edges: Row[];
  focus_slug: string | null;
  total_nodes: number;
  total_edges: number;
  truncated: boolean;
}>({
  nodes: [],
  edges: [],
  focus_slug: null,
  total_nodes: 0,
  total_edges: 0,
  truncated: false,
});
const wikiGraphLoading = ref(false);
const wikiGraphFocusSlug = ref("");
const wikiGraphSelectedSlug = ref("");
const wikiGraphHoverSlug = ref("");
const wikiLogs = ref<Row[]>([]);
const wikiLogsMeta = ref({
  total_logs: 0,
  has_more_logs: false,
  total_ingestions: 0,
  has_more_ingestions: false,
  ingestion_counts: {} as Record<string, number>,
});
const wikiLogActionFilter = ref("");
const wikiIngestionStatusFilter = ref("");
const wikiIngestions = ref<Row[]>([]);
const wikiLogsLoading = ref(false);
const wikiLintReport = ref<Row | null>(null);
const wikiLintModalOpen = ref(false);
const activeLintModalReport = ref<Row | null>(null);
const expandedLogIds = ref<Record<string, boolean>>({});
const wikiEditOpen = ref(false);
const wikiEditForm = ref({
  slug: "",
  expected_version: 1,
  title: "",
  category: "",
  summary: "",
  content_md: "",
  contradictionsText: "",
});
const replaceTarget = ref<Row | null>(null);
const replaceInputRef = ref<HTMLInputElement | null>(null);
const wikiLogActionLabel: Record<string, string> = {
  ingest: "增量编译",
  compile_failed: "编译失败",
  merge: "合并词条",
  repair: "修复词条",
  lint: "一致性巡检",
  manual: "人工修订",
  unlink: "溯源解除",
};
const wikiSearchPlaceholder = computed(() => {
  if (tab.value === "search") return "搜索公共资料和自己的文件…";
  if (tab.value === "public") {
    if (publicView.value === "wiki") return "按标题、摘要或正文搜索百科词条…";
    if (publicView.value === "graph") return "筛选关系图谱中的核心词条…";
  }
  return "按文件名关键字查找…";
});
const filteredWikiPages = computed(() => {
  const cat = wikiCategory.value;
  return (wikiIndex.value.pages || []).filter((p: Row) => !cat || p.category === cat);
});
const activeGraphData = computed(() => {
  if (wikiGraph.value.nodes.length) return wikiGraph.value;
  const fallback = wikiIndex.value.graph;
  return {
    nodes: fallback?.nodes || [],
    edges: fallback?.edges || [],
    focus_slug: fallback?.focus_slug ?? null,
    total_nodes: fallback?.total_nodes ?? (fallback?.nodes?.length || 0),
    total_edges: fallback?.total_edges ?? (fallback?.edges?.length || 0),
    truncated: Boolean(fallback?.truncated),
  };
});
const wikiGraphLayout = computed(() => {
  const dataGraph = activeGraphData.value;
  const nodes = dataGraph.nodes || [];
  const edges = dataGraph.edges || [];
  const total = nodes.length;
  const cx = 380;
  const cy = 220;
  const pos = new Map<string, { x: number; y: number }>();
  const focus = dataGraph.focus_slug && nodes.some((n: Row) => n.slug === dataGraph.focus_slug)
    ? dataGraph.focus_slug
    : "";

  const positionedNodes: Row[] = [];
  if (focus) {
    const center = nodes.find((n: Row) => n.slug === focus)!;
    const ring = nodes.filter((n: Row) => n.slug !== focus);
    pos.set(center.slug, { x: cx, y: cy });
    positionedNodes.push({ ...center, x: cx, y: cy, isFocus: true, ring: 0 });
    const rx = ring.length <= 4 ? 190 : 275;
    const ry = ring.length <= 4 ? 120 : 162;
    ring.forEach((node: Row, idx: number) => {
      const angle = (Math.PI * 2 * idx) / Math.max(1, ring.length) - Math.PI / 2;
      const x = Math.round(cx + rx * Math.cos(angle));
      const y = Math.round(cy + ry * Math.sin(angle));
      pos.set(node.slug, { x, y });
      positionedNodes.push({ ...node, x, y, isFocus: false, ring: 1 });
    });
  } else if (total <= 1) {
    if (total === 1) {
      pos.set(nodes[0].slug, { x: cx, y: cy });
      positionedNodes.push({ ...nodes[0], x: cx, y: cy, isFocus: false, ring: 0 });
    }
  } else if (total <= 12) {
    const rx = Math.min(265, 115 + total * 16);
    const ry = Math.min(162, 82 + total * 9);
    nodes.forEach((node: Row, idx: number) => {
      const angle = (Math.PI * 2 * idx) / total - Math.PI / 2;
      const x = Math.round(cx + rx * Math.cos(angle));
      const y = Math.round(cy + ry * Math.sin(angle));
      pos.set(node.slug, { x, y });
      positionedNodes.push({ ...node, x, y, isFocus: false, ring: 0 });
    });
  } else {
    const innerCount = Math.min(8, Math.ceil(total * 0.34));
    const innerNodes = nodes.slice(0, innerCount);
    const outerNodes = nodes.slice(innerCount);
    innerNodes.forEach((node: Row, idx: number) => {
      const angle = (Math.PI * 2 * idx) / innerCount - Math.PI / 2;
      const x = Math.round(cx + 138 * Math.cos(angle));
      const y = Math.round(cy + 88 * Math.sin(angle));
      pos.set(node.slug, { x, y });
      positionedNodes.push({ ...node, x, y, isFocus: false, ring: 0 });
    });
    outerNodes.forEach((node: Row, idx: number) => {
      const angle = (Math.PI * 2 * idx) / Math.max(1, outerNodes.length) - Math.PI / 2 + Math.PI / Math.max(1, outerNodes.length);
      const x = Math.round(cx + 305 * Math.cos(angle));
      const y = Math.round(cy + 178 * Math.sin(angle));
      pos.set(node.slug, { x, y });
      positionedNodes.push({ ...node, x, y, isFocus: false, ring: 1 });
    });
  }

  const highlightSlug = wikiGraphHoverSlug.value || wikiGraphSelectedSlug.value || focus;
  const connected = new Set<string>();
  if (highlightSlug) connected.add(highlightSlug);
  const positionedEdges = edges
    .map((e: Row) => {
      const s = pos.get(e.source);
      const t = pos.get(e.target);
      if (!s || !t) return null;
      const activeEdge = Boolean(highlightSlug && (e.source === highlightSlug || e.target === highlightSlug));
      if (activeEdge) {
        connected.add(e.source);
        connected.add(e.target);
      }
      return { ...e, x1: s.x, y1: s.y, x2: t.x, y2: t.y, active: activeEdge };
    })
    .filter(Boolean) as Row[];

  return {
    nodes: positionedNodes.map((n): Row => ({
      ...n,
      highlighted: !highlightSlug || connected.has(n.slug),
    })),
    edges: positionedEdges,
    hasHighlight: Boolean(highlightSlug),
  };
});
const selectedGraphNode = computed(() => {
  const nodes = activeGraphData.value.nodes || [];
  const slug = wikiGraphSelectedSlug.value || activeGraphData.value.focus_slug || "";
  return nodes.find((n: Row) => n.slug === slug) || nodes[0] || null;
});

async function loadWikiGraph(focus = wikiGraphFocusSlug.value) {
  wikiGraphLoading.value = true;
  try {
    const r = await api(
      "/knowledge/wiki/graph" +
        qs({
          focus_slug: focus,
          category: focus ? "" : wikiCategory.value,
          query: focus ? "" : query.value,
          limit: 24,
        }),
    );
    if (Array.isArray(r?.nodes)) {
      wikiGraph.value = {
        nodes: r.nodes,
        edges: Array.isArray(r.edges) ? r.edges : [],
        focus_slug: r.focus_slug ?? null,
        total_nodes: Number(r.total_nodes ?? r.nodes.length),
        total_edges: Number(r.total_edges ?? (Array.isArray(r.edges) ? r.edges.length : 0)),
        truncated: Boolean(r.truncated),
      };
      if (r.focus_slug) wikiGraphSelectedSlug.value = r.focus_slug;
      else if (!r.nodes.some((n: Row) => n.slug === wikiGraphSelectedSlug.value)) {
        wikiGraphSelectedSlug.value = r.nodes[0]?.slug || "";
      }
    }
  } catch {
    // Fallback to wikiIndex.graph automatically via activeGraphData.
  } finally {
    wikiGraphLoading.value = false;
  }
}

function focusGraphOn(slug: string, switchView = true) {
  wikiGraphFocusSlug.value = slug;
  wikiGraphSelectedSlug.value = slug;
  if (switchView) publicView.value = "graph";
  void loadWikiGraph(slug);
}

function resetGraphOverview() {
  wikiGraphFocusSlug.value = "";
  wikiGraphSelectedSlug.value = "";
  void loadWikiGraph("");
}

async function selectWikiPage(slug: string, switchToWiki = true) {
  if (!slug) return;
  if (switchToWiki) publicView.value = "wiki";
  activeWikiSlug.value = slug;
  wikiPageLoading.value = true;
  try {
    const detail = await api(`/knowledge/wiki/pages/${encodeURIComponent(slug)}`);
    if (detail && detail.slug && activeWikiSlug.value === slug) {
      activeWikiSlug.value = detail.slug;
      activeWikiPage.value = detail;
      wikiPageLoading.value = false;
    }
  } catch (e) {
    if (activeWikiSlug.value === slug) {
      activeWikiPage.value = null;
      notify(e);
    }
  } finally {
    if (activeWikiSlug.value === slug) wikiPageLoading.value = false;
  }
}

function syncWikiPoll() {
  clearTimeout(wikiPollTimer);
  wikiPollTimer = undefined;
  if (active && tab.value === "public" && session.user?.is_admin && wikiIndex.value.compile_job?.running) {
    wikiPollTimer = setTimeout(() => {
      wikiPollTimer = undefined;
      if (active && tab.value === "public") void pollWikiCompile();
    }, 3500);
  }
}

async function pollWikiCompile() {
  try {
    const job = await api("/knowledge/wiki/compile-status");
    if (!active || tab.value !== "public" || !job) return;
    wikiIndex.value.compile_job = { ...defaultCompileJob(), ...job };
    if (!job.running) {
      await loadWikiIndex();
      if (publicView.value === "logs") await loadWikiLogs();
    }
  } catch {
    // Keep the last progress on a transient status request failure.
  } finally {
    syncWikiPoll();
  }
}

async function loadWikiIndex({ append = false } = {}) {
  const target = pendingWikiSlug;
  pendingWikiSlug = undefined;
  if (target) void selectWikiPage(target);
  const nextPage = append ? wikiIndex.value.page + 1 : 1;
  if (append) wikiLoadingMore.value = true;
  else wikiLoading.value = true;
  try {
    const r = await api(
      "/knowledge/wiki/index" +
        qs({
          query: query.value,
          category: wikiCategory.value,
          sort: wikiSort.value === "default" ? "" : wikiSort.value,
          page: nextPage,
          page_size: wikiPageSize,
          include_graph: false,
        }),
    );
    const incomingPages = Array.isArray(r?.pages) ? r.pages : [];
    const seen = new Set(append ? wikiIndex.value.pages.map((p: Row) => p.slug) : []);
    const pages = append
      ? [...wikiIndex.value.pages, ...incomingPages.filter((p: Row) => !seen.has(p.slug))]
      : incomingPages;
    wikiIndex.value = {
      pages,
      categories: Array.isArray(r?.categories) ? r.categories : [],
      category_counts: r?.category_counts && typeof r.category_counts === "object" ? r.category_counts : {},
      total: Number(r?.total ?? pages.length),
      page: Number(r?.page ?? nextPage),
      has_more: Boolean(r?.has_more),
      stats: { ...defaultWikiStats(), ...(r?.stats || {}) },
      graph: {
        nodes: Array.isArray(r?.graph?.nodes) ? r.graph.nodes : [],
        edges: Array.isArray(r?.graph?.edges) ? r.graph.edges : [],
        focus_slug: r?.graph?.focus_slug ?? null,
        total_nodes: Number(r?.graph?.total_nodes ?? (r?.graph?.nodes?.length || 0)),
        total_edges: Number(r?.graph?.total_edges ?? (r?.graph?.edges?.length || 0)),
        truncated: Boolean(r?.graph?.truncated),
      },
      compile_job: { ...defaultCompileJob(), ...(r?.compile_job || {}) },
    };
    if (!append && publicView.value === "graph") void loadWikiGraph();
    if (append || target || wikiPageLoading.value) return;
    if (pages.length > 0) {
      const selected = pages.find((p: Row) => p.slug === activeWikiSlug.value);
      if (!selected) void selectWikiPage(pages[0].slug, false);
      else if (selected.version !== activeWikiPage.value?.version) void selectWikiPage(selected.slug, false);
    } else {
      activeWikiSlug.value = "";
      activeWikiPage.value = null;
    }
  } catch {
    // Keep UI resilient if wiki endpoint is temporarily unavailable.
  } finally {
    wikiLoading.value = false;
    wikiLoadingMore.value = false;
    syncWikiPoll();
  }
}

async function loadWikiLogs({ moreLogs = false, moreIngestions = false } = {}) {
  const append = moreLogs || moreIngestions;
  if (!append) wikiLogsLoading.value = true;
  try {
    const params: Record<string, unknown> = {};
    if (wikiLogActionFilter.value) params.action = wikiLogActionFilter.value;
    if (wikiIngestionStatusFilter.value) params.ingestion_status = wikiIngestionStatusFilter.value;
    if (moreLogs) params.offset = wikiLogs.value.length;
    if (moreIngestions) params.ingestion_offset = wikiIngestions.value.length;
    const r = await api("/knowledge/wiki/logs" + qs(params));
    const logs = Array.isArray(r?.logs) ? r.logs : [];
    const ingestions = Array.isArray(r?.ingestions) ? r.ingestions : [];
    wikiLogs.value = moreLogs ? [...wikiLogs.value, ...logs] : moreIngestions ? wikiLogs.value : logs;
    wikiIngestions.value = moreIngestions
      ? [...wikiIngestions.value, ...ingestions]
      : moreLogs
        ? wikiIngestions.value
        : ingestions;
    wikiLogsMeta.value = {
      total_logs: Number(r?.total_logs ?? wikiLogs.value.length),
      has_more_logs: moreIngestions ? wikiLogsMeta.value.has_more_logs : Boolean(r?.has_more_logs),
      total_ingestions: Number(r?.total_ingestions ?? wikiIngestions.value.length),
      has_more_ingestions: moreLogs ? wikiLogsMeta.value.has_more_ingestions : Boolean(r?.has_more_ingestions),
      ingestion_counts:
        r?.ingestion_counts && typeof r.ingestion_counts === "object" ? r.ingestion_counts : {},
    };
  } catch (e) {
    notify(e);
  } finally {
    wikiLogsLoading.value = false;
  }
}

watch([wikiCategory, wikiSort], () => {
  if (active && tab.value === "public") void loadWikiIndex();
});

async function compileWiki(docIds?: string[]) {
  if (wikiBusy.value || wikiIndex.value.compile_job.running) return;
  const selected = docIds?.slice(0, 10) ?? [];
  const total = selected.length || Math.min(3, wikiCompileAvailable.value);
  if (!total) return;
  wikiBusy.value = "compile";
  dismissedBatchKey.value = "";
  manualWikiCompile.value = { ...defaultCompileJob(), running: true, total };
  const progress = manualWikiCompile.value;

  try {
    const requests = selected.length ? 1 : total;
    for (let step = 0; step < requests; step++) {
      const r = await api("/knowledge/wiki/compile", "POST", selected.length
        ? { limit: selected.length, document_ids: selected, force: true }
        : { limit: 1 });
      const processed = Number(r?.processed || 0);
      progress.processed += processed;
      progress.compiled += Array.isArray(r?.compiled_doc_ids) ? r.compiled_doc_ids.length : 0;
      progress.failed += Array.isArray(r?.failed_doc_ids) ? r.failed_doc_ids.length : 0;
      if (processed === 0) break;
    }
    progress.total = progress.processed;
  } catch (e) {
    progress.last_error = "本批编译未继续，已处理的结果仍可查看。";
    notify(e);
    return;
  } finally {
    progress.running = false;
    await loadWikiIndex();
    if (publicView.value === "logs") await loadWikiLogs();
    wikiBusy.value = "";
  }
  notify(
    progress.failed && !progress.compiled
      ? `本批 ${progress.failed} 份文档编译失败，可在变更日志查看详情`
      : `已完成 ${progress.compiled} 份公开资料增量编译${progress.failed ? `（${progress.failed} 份失败）` : ""}，剩余待处理 ${wikiCompileAvailable.value} 份`,
  );
}

async function compileAllWiki(failedOnly = false) {
  if (wikiBusy.value) return;
  wikiBusy.value = "compile-all";
  dismissedBatchKey.value = "";
  manualWikiCompile.value = null;
  try {
    const payload = failedOnly
      ? { include_failed: true, force: false, failed_only: true }
      : { include_failed: true, force: false };
    const r = await api("/knowledge/wiki/compile-all", "POST", payload);
    if (r?.job) {
      wikiIndex.value.compile_job = { ...defaultCompileJob(), ...r.job };
      syncWikiPoll();
    }
    notify(
      r?.started
        ? r.job?.waiting_for_current
          ? `${failedOnly ? "失败重试" : "全量编译"}已排队（共 ${r.job.total} 份），当前资料处理完成后继续`
          : `已启动${failedOnly ? "失败文档重试" : "全量增量编译"}（共 ${r?.job?.total ?? 0} 份待处理）`
        : r?.job?.running
          ? "全量编译任务正在后台运行中"
          : "当前没有待编译或需重试的公开资料",
    );
    await loadWikiIndex();
  } catch (e) {
    notify(e);
  } finally {
    wikiBusy.value = "";
  }
}

async function stopFullCompile() {
  if (wikiBusy.value) return;
  wikiBusy.value = "stop-all";
  try {
    const job = await api("/knowledge/wiki/compile-stop", "POST");
    if (job) wikiIndex.value.compile_job = { ...defaultCompileJob(), ...job };
    notify("已请求停止全量编译，将在当前文档完成后安全暂停");
    await loadWikiIndex();
  } catch (e) {
    notify(e);
  } finally {
    wikiBusy.value = "";
  }
}

const wikiRepairAvailable = computed(() => {
  const report = wikiLintReport.value;
  if (!report) return false;
  return Boolean(
    Object.keys(report.duplicate_titles || {}).length
    || Object.keys(report.broken_links || {}).length
    || (report.missing_paragraph_evidence?.length || 0),
  );
});

function normalizeLintPayload(raw: Row | null | undefined, fallbackSummary = ""): Row | null {
  if (!raw || typeof raw !== "object") return null;
  return {
    summary: raw.summary || fallbackSummary,
    duplicate_titles: raw.duplicate_titles || {},
    broken_links: raw.broken_links || {},
    missing_paragraph_evidence: Array.isArray(raw.missing_paragraph_evidence) ? raw.missing_paragraph_evidence : [],
    orphan_pages: Array.isArray(raw.orphan_pages) ? raw.orphan_pages : [],
    unreferenced_pages: Array.isArray(raw.unreferenced_pages) ? raw.unreferenced_pages : [],
    uncompiled_doc_ids: Array.isArray(raw.uncompiled_doc_ids) ? raw.uncompiled_doc_ids : [],
    contradictions: raw.contradictions || {},
    semantic_suggestions: raw.semantic_suggestions || {},
    semantic_notes: Array.isArray(raw.semantic_notes) ? raw.semantic_notes : [],
    semantic_batches_total: Number(raw.semantic_batches_total || 0),
    semantic_batches_failed: Number(raw.semantic_batches_failed || 0),
    llm_checked: Boolean(raw.llm_checked),
  };
}

function openLintModal(report: Row | null | undefined, fallbackSummary = "") {
  const normalized = normalizeLintPayload(report, fallbackSummary);
  if (!normalized) return;
  activeLintModalReport.value = normalized;
  wikiLintModalOpen.value = true;
}

function openWikiFromLint(slug: string) {
  wikiLintModalOpen.value = false;
  void selectWikiPage(slug, true);
}

const activeLintRepairAvailable = computed(() => {
  const report = activeLintModalReport.value;
  if (!report) return false;
  return Boolean(
    Object.keys(report.duplicate_titles || {}).length
    || Object.keys(report.broken_links || {}).length
    || (report.missing_paragraph_evidence?.length || 0),
  );
});

async function lintWiki() {
  if (wikiBusy.value) return;
  wikiBusy.value = "lint";
  try {
    const r = await api("/knowledge/wiki/lint", "POST", { use_llm: true });
    const normalized = normalizeLintPayload(r);
    wikiLintReport.value = normalized;
    if (normalized) {
      activeLintModalReport.value = normalized;
      wikiLintModalOpen.value = true;
    }
    const semCount = Object.keys(normalized?.semantic_suggestions || {}).length;
    const failedBatches = Number(normalized?.semantic_batches_failed || 0);
    notify(
      normalized?.llm_checked
        ? `Wiki 巡检完成：语义发现 ${semCount} 项${failedBatches ? `（${failedBatches} 个分片跳过）` : ""}，已在报告窗口保留详情`
        : normalized?.summary || "Wiki 巡检完成",
    );
    await loadWikiIndex();
    if (publicView.value === "logs") await loadWikiLogs();
  } catch (e) {
    notify(e);
  } finally {
    wikiBusy.value = "";
  }
}

async function repairWiki() {
  if (wikiBusy.value || wikiIndex.value.compile_job?.running) return;
  wikiBusy.value = "repair";
  try {
    const r = await api("/knowledge/wiki/repair", "POST", { merge_duplicates: true });
    const merged = Array.isArray(r?.merges) ? r.merges.length : 0;
    const repaired = Number(r?.repaired_links || 0);
    const unwrapped = Number(r?.unwrapped_links || 0);
    const restored = Array.isArray(r?.restored_evidence) ? r.restored_evidence.length : 0;
    const totalChanged = merged + repaired + unwrapped + restored;
    notify(
      totalChanged
        ? `已修复：合并 ${merged} 组、修复断链 ${repaired} 处、解除无目标引用 ${unwrapped} 处、补全 ${restored} 篇证据`
        : "未发现可自动修复的目录问题",
    );
    const refreshed = normalizeLintPayload(await api("/knowledge/wiki/lint", "POST", { use_llm: false }));
    wikiLintReport.value = refreshed;
    if (wikiLintModalOpen.value && refreshed) activeLintModalReport.value = refreshed;
    await loadWikiIndex();
    if (publicView.value === "logs") await loadWikiLogs();
  } catch (e) {
    notify(e);
  } finally {
    wikiBusy.value = "";
  }
}

function openWikiEdit() {
  if (!activeWikiPage.value) return;
  wikiEditForm.value = {
    slug: activeWikiPage.value.slug,
    expected_version: activeWikiPage.value.version,
    title: activeWikiPage.value.title || "",
    category: activeWikiPage.value.category || "综合综述",
    summary: activeWikiPage.value.summary || "",
    content_md: activeWikiPage.value.content_md || "",
    contradictionsText: Array.isArray(activeWikiPage.value.contradictions)
      ? activeWikiPage.value.contradictions.join("\n")
      : "",
  };
  wikiEditOpen.value = true;
}

async function saveWikiEdit() {
  if (!wikiEditForm.value.slug || wikiBusy.value) return;
  wikiBusy.value = "save";
  try {
    const { slug, contradictionsText, ...values } = wikiEditForm.value;
    const contradictions = contradictionsText
      .split("\n")
      .map((line) => line.trim())
      .filter(Boolean);
    const updated = await api(
      `/knowledge/wiki/pages/${encodeURIComponent(slug)}`,
      "PUT",
      {
        ...values,
        contradictions,
      },
    );
    if (activeWikiSlug.value === slug) activeWikiPage.value = updated;
    wikiEditOpen.value = false;
    notify("Wiki 词条已保存并记录日志");
    await loadWikiIndex();
  } catch (e) {
    notify(e);
  } finally {
    wikiBusy.value = "";
  }
}

function previewWikiSource(src: Row) {
  void action(
    {
      id: src.document_id,
      filename: src.filename,
      document_type: "knowledge",
      status: src.status || "ready",
      processing_stage: src.processing_stage || "completed",
      chunk_count: src.chunk_count || 0,
    },
    "preview",
  );
}

async function load() {
  const n = ++serial;
  clearTimeout(timer);
  clearTimeout(queryTimer);
  listRequest?.abort();
  if (tab.value === "search" || !active) {
    stopDocStream();
    loading.value = false;
    return;
  }
  if (tab.value === "public") {
    void loadWikiIndex();
    if (publicView.value === "logs") void loadWikiLogs();
  }
  const request = (listRequest = new AbortController());
  loading.value = true;
  try {
    const r = await api(
      (tab.value === "public"
        ? "/knowledge/public-documents/page"
        : "/documents/page") +
        qs({
          page: page.value,
          page_size: 12,
          query: query.value,
          document_type: type.value,
        }),
      "GET",
      undefined,
      request.signal,
    );
    if (!active || n !== serial) return;
    failures = 0;
    data.value = r;
    if (page.value !== r.page) page.value = r.page;
  } catch (e) {
    if (active && n === serial && !request.signal.aborted) {
      ++failures;
      notify(e);
    }
  } finally {
    if (active && n === serial) {
      listRequest = undefined;
      loading.value = false;
      syncDocStream();
      schedule();
    }
  }
}
function stopDocStream() {
  docStreamKey = "";
  docStream?.abort();
  docStream = undefined;
}
function applyDocEvents(rows: unknown) {
  if (!active || !Array.isArray(rows) || !rows.length) return;
  failures = 0;
  const byId = new Map(
    rows
      .filter((row): row is Row => Boolean(row && typeof row === "object"))
      .map((row) => [row.id, row]),
  );
  if (!byId.size) return;
  data.value = {
    ...data.value,
    items: data.value.items.map((item: Row) =>
      byId.has(item.id) ? { ...item, ...byId.get(item.id) } : item,
    ),
  };
  if (!data.value.items.some((d: Row) => documentState(d).pending))
    stopDocStream();
}
function syncDocStream() {
  const pendingIds =
    active && tab.value === "mine"
      ? data.value.items
          .filter((d: Row) => documentState(d).pending && d?.id)
          .map((d: Row) => String(d.id))
      : [];
  if (!canSubscribeEvents() || !pendingIds.length) {
    stopDocStream();
    return;
  }
  const key = pendingIds.join(",");
  if (docStream && docStreamKey === key) return;
  stopDocStream();
  clearTimeout(timer);
  const controller = (docStream = new AbortController());
  docStreamKey = key;
  let streamError: unknown;
  void (async () => {
    try {
      await subscribeEvents(
        "/documents/events" + qs({ document_ids: key }),
        (rows) => {
          if (active && !controller.signal.aborted) applyDocEvents(rows);
        },
        controller.signal,
      );
    } catch (e) {
      streamError = e;
    } finally {
      if (docStream === controller) {
        docStream = undefined;
        docStreamKey = "";
      }
      if (
        active &&
        !controller.signal.aborted &&
        tab.value === "mine" &&
        data.value.items.some((d: Row) => documentState(d).pending)
      ) {
        if (streamError && !(streamError instanceof SseUnavailableError))
          ++failures;
        schedule();
      }
    }
  })();
}
function schedule() {
  clearTimeout(timer);
  if (
    active &&
    !docStream &&
    tab.value !== "search" &&
    failures < 3 &&
    data.value.items.some((d: Row) => documentState(d).pending)
  )
    timer = setTimeout(
      () => void load(),
      document.visibilityState === "hidden"
        ? 30000
        : failures
          ? 2500 * failures
          : 2000,
    );
}
watch(() => props.wikiSlug, (slug) => {
  pendingWikiSlug = slug;
  if (!slug) return;
  if (tab.value === "public") void loadWikiIndex();
  else tab.value = "public";
});
watch(
  [tab, type, page],
  ([nextTab, nextType], previous) => {
    if (
      previous &&
      (nextTab !== previous[0] || nextType !== previous[1]) &&
      page.value !== 1
    ) {
      page.value = 1;
      return;
    }
    failures = 0;
    void load();
  },
  { immediate: true },
);
let suppressQueryWatch = false;
watch(query, (next, prev) => {
  if (suppressQueryWatch) {
    suppressQueryWatch = false;
    return;
  }
  clearTimeout(queryTimer);
  if (!active || tab.value === "search" || next === prev) return;
  queryTimer = setTimeout(() => {
    queryTimer = undefined;
    if (!active || tab.value === "search") return;
    if (page.value !== 1) page.value = 1;
    else void load();
  }, 300);
});
function submitFilter() {
  clearTimeout(queryTimer);
  if (tab.value === "search") {
    void search();
    return;
  }
  if (page.value !== 1) page.value = 1;
  else void load();
}
function clearQuery() {
  clearTimeout(queryTimer);
  if (query.value) {
    suppressQueryWatch = true;
    query.value = "";
  }
  if (tab.value === "search") {
    searchRequest?.abort();
    searchRequest = undefined;
    searching.value = false;
    results.value = [];
    return;
  }
  if (page.value !== 1) page.value = 1;
  else void load();
}
function visibilityChanged() {
  if (
    active &&
    !docStream &&
    tab.value !== "search" &&
    data.value.items.some((d: Row) => documentState(d).pending)
  ) {
    if (document.visibilityState === "hidden") schedule();
    else void load();
  }
}
document.addEventListener("visibilitychange", visibilityChanged);
async function upload() {
  if (busy.value) return;
  busy.value = true;
  try {
    if (!files.value.length) throw Error("请选择文件");
    const opts = session.options;
    if (publish.value && session.user?.is_admin) {
      const max = opts.document_batch_file_max_mb || 10,
        total = opts.document_batch_total_max_mb || 100;
      if (
        files.value.some((f) => f.size > max * 1048576) ||
        files.value.reduce((n, f) => n + f.size, 0) > total * 1048576
      )
        throw Error(`每篇不超过 ${max} MB，总计不超过 ${total} MB`);
      const form = new FormData();
      files.value.forEach((f) => form.append("files", f));
      form.append("publish_when_ready", "true");
      uploading.value = {
        index: 1,
        total: files.value.length,
        name: "批量提交中",
      };
      const r = await api("/documents/batch-upload", "POST", form);
      notify(`已接收 ${r.accepted}/${r.total} 份文件`);
    } else {
      const total = files.value.length;
      for (const [index, f] of files.value.entries()) {
        if (f.size > (opts.max_upload_size_mb || 10) * 1048576)
          throw Error("文件超过上传大小限制");
        uploading.value = { index: index + 1, total, name: f.name };
        const form = new FormData();
        form.append("file", f);
        form.append("document_type", documentType.value);
        await api("/documents/upload", "POST", form);
      }
    }
    uploadOpen.value = false;
    files.value = [];
    const listWillReload = tab.value !== "mine" || page.value !== 1 || type.value !== "all";
    if (query.value) {
      suppressQueryWatch = true;
      query.value = "";
    }
    clearTimeout(queryTimer);
    tab.value = "mine";
    page.value = 1;
    type.value = "all";
    if (!listWillReload) await load();
  } catch (e) {
    notify(e);
  } finally {
    busy.value = false;
    uploading.value = null;
  }
}
async function savePaste() {
  if (busy.value || !content.value.trim()) return;
  const draft = pasteDraft.value;
  const prepared = pastePreview.value;
  if (
    !editingId.value &&
    (!draft || !prepared || previewPending.value || previewError.value)
  )
    return;
  busy.value = true;
  try {
    if (editingId.value) {
      await api(`/documents/${editingId.value}/content`, "PUT", {
        content: content.value,
        company_name: company.value,
        job_title: title.value,
      });
    } else if (draft && prepared) {
      const result = await api("/documents/paste", "POST", {
        ...draft,
        document_type: prepared.document_type,
      });
      notify(result.deduplicated ? "已复用相同资料" : "资料已保存", "info");
    }
    uploadOpen.value = false;
    editingId.value = "";
    content.value = "";
    company.value = "";
    title.value = "";
    pasteTitle.value = "";
    pasteType.value = "";
    await load();
  } catch (e) {
    notify(e);
  } finally {
    busy.value = false;
  }
}
type PreviewState = {
  id: string;
  filename: string;
  isPdf: boolean;
  mode: "pdf" | "text";
  pdfUrl?: string;
  pdfLoading: boolean;
  pdfError?: string;
  content?: string;
  textLoading: boolean;
  textError?: string;
  truncated?: boolean;
};

let previewPdfRequest: AbortController | undefined;
let previewTextRequest: AbortController | undefined;

function isPdfFile(filename: string) {
  return filename.trim().toLowerCase().endsWith(".pdf");
}

function closePreview() {
  previewPdfRequest?.abort();
  previewPdfRequest = undefined;
  previewTextRequest?.abort();
  previewTextRequest = undefined;
  if (preview.value?.pdfUrl) URL.revokeObjectURL(preview.value.pdfUrl);
  preview.value = undefined;
}

async function loadPdfPreview(docId: string) {
  previewPdfRequest?.abort();
  const controller = (previewPdfRequest = new AbortController());
  if (!preview.value || preview.value.id !== docId) return;
  if (preview.value.pdfUrl) {
    URL.revokeObjectURL(preview.value.pdfUrl);
    preview.value.pdfUrl = undefined;
  }
  preview.value.pdfLoading = true;
  preview.value.pdfError = undefined;
  try {
    const response = await rawRequest(`/documents/${docId}/download`, {
      signal: controller.signal,
    });
    const rawBlob = await response.blob();
    if (!rawBlob.size) throw new Error("PDF 文件内容为空");
    const pdfBlob =
      rawBlob.type === "application/pdf"
        ? rawBlob
        : new Blob([rawBlob], { type: "application/pdf" });
    const url = URL.createObjectURL(pdfBlob);
    if (
      controller.signal.aborted ||
      !preview.value ||
      preview.value.id !== docId
    ) {
      URL.revokeObjectURL(url);
      return;
    }
    preview.value.pdfUrl = url;
  } catch (e: any) {
    if (controller.signal.aborted || e?.name === "AbortError") return;
    if (preview.value?.id === docId) {
      preview.value.pdfError = e?.message || "PDF 原件加载失败";
    }
  } finally {
    if (previewPdfRequest === controller) previewPdfRequest = undefined;
    if (preview.value?.id === docId) preview.value.pdfLoading = false;
  }
}

async function loadTextPreview(docId: string) {
  previewTextRequest?.abort();
  const controller = (previewTextRequest = new AbortController());
  if (!preview.value || preview.value.id !== docId) return;
  preview.value.textLoading = true;
  preview.value.textError = undefined;
  try {
    const r = await api(
      `/documents/${docId}/text`,
      "GET",
      undefined,
      controller.signal,
    );
    if (
      controller.signal.aborted ||
      !preview.value ||
      preview.value.id !== docId
    )
      return;
    preview.value.content = r.content ?? "";
    preview.value.truncated = Boolean(r.truncated);
  } catch (e: any) {
    if (controller.signal.aborted || e?.name === "AbortError") return;
    if (preview.value?.id === docId) {
      preview.value.textError = e?.message || "解析文本读取失败";
    }
  } finally {
    if (previewTextRequest === controller) previewTextRequest = undefined;
    if (preview.value?.id === docId) preview.value.textLoading = false;
  }
}

function switchPreviewMode(mode: "pdf" | "text") {
  if (!preview.value || preview.value.mode === mode) return;
  preview.value.mode = mode;
  if (mode === "pdf" && !preview.value.pdfUrl && !preview.value.pdfLoading) {
    void loadPdfPreview(preview.value.id);
  } else if (
    mode === "text" &&
    preview.value.content === undefined &&
    !preview.value.textLoading
  ) {
    void loadTextPreview(preview.value.id);
  }
}

async function downloadPreview(id: string, filename: string) {
  if (downloadingPreview.value) return;
  downloadingPreview.value = true;
  try {
    await download(id, filename);
  } catch (e) {
    notify(e);
  } finally {
    downloadingPreview.value = false;
  }
}

async function action(d: Row, kind: string) {
  if (busyDocs.value[d.id]) return;
  busyDocs.value = { ...busyDocs.value, [d.id]: kind };
  try {
    if (kind === "download") return await download(d.id, d.filename);
    if (kind === "preview") {
      closePreview();
      if (isPdfFile(d.filename)) {
        preview.value = {
          id: d.id,
          filename: d.filename,
          isPdf: true,
          mode: "pdf",
          pdfLoading: true,
          textLoading: false,
        };
        await loadPdfPreview(d.id);
        return;
      }
      previewTextRequest?.abort();
      const controller = (previewTextRequest = new AbortController());
      try {
        const r = await api(
          `/documents/${d.id}/text`,
          "GET",
          undefined,
          controller.signal,
        );
        if (controller.signal.aborted) return;
        preview.value = {
          id: d.id,
          filename: d.filename || r.filename || "",
          isPdf: false,
          mode: "text",
          pdfLoading: false,
          textLoading: false,
          content: r.content ?? "",
          truncated: Boolean(r.truncated),
        };
      } catch (e: any) {
        if (!controller.signal.aborted && e?.name !== "AbortError") throw e;
      } finally {
        if (previewTextRequest === controller) previewTextRequest = undefined;
      }
      return;
    }
    if (kind === "edit") {
      const r = await api(`/documents/${d.id}/text`);
      content.value = r.content;
      company.value = "";
      title.value = "";
      editingId.value = d.id;
      entryMode.value = "paste";
      uploadOpen.value = true;
      return;
    }
    if (kind === "rename") {
      renameTarget.value = d;
      renameFilename.value = d.filename || "";
      return;
    }
    if (kind === "retry") await api(`/documents/${d.id}/retry`, "POST");
    if (kind === "publish")
      await api(`/documents/${d.id}/publication`, "POST", {
        published: d.visibility !== "public",
      });
    await load();
  } catch (e) {
    notify(e);
  } finally {
    const next = { ...busyDocs.value };
    delete next[d.id];
    busyDocs.value = next;
  }
}

function startReplaceDocument(d: Row) {
  if (busyDocs.value[d.id]) return;
  replaceTarget.value = d;
  replaceInputRef.value?.click();
}

async function submitReplaceFile(event: Event) {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0];
  const target = replaceTarget.value;
  replaceTarget.value = null;
  if (!file || !target || busyDocs.value[target.id]) {
    input.value = "";
    return;
  }
  busyDocs.value = { ...busyDocs.value, [target.id]: "replace" };
  try {
    const form = new FormData();
    form.append("file", file);
    const res = await api(`/documents/${target.id}/replace`, "PUT", form);
    notify(
      res?.deduplicated
        ? "文件内容与当前版本一致，已跳过重建"
        : target.visibility === "public"
          ? "已提交新版本解析与重建，完成后自动增量同步百科"
          : "已提交新版本解析与索引",
      "info",
    );
    await load();
  } catch (e) {
    notify(e);
  } finally {
    input.value = "";
    const next = { ...busyDocs.value };
    delete next[target.id];
    busyDocs.value = next;
  }
}
async function renameDocument() {
  const target = renameTarget.value;
  const filename = renameFilename.value.trim();
  if (!target || !filename || renaming.value) return;
  renaming.value = true;
  try {
    await api("/documents/" + target.id, "PATCH", { filename });
    renameTarget.value = undefined;
    notify("文件名已更新", "info");
    await load();
  } catch (error) {
    notify(error);
  } finally {
    renaming.value = false;
  }
}
async function deleteDocument() {
  const target = deleteTarget.value;
  if (!target || deleting.value) return;
  deleting.value = true;
  try {
    const result = await api(`/documents/${target.id}`, "DELETE");
    deleteTarget.value = undefined;
    notify(result.message ?? "资料已删除");
    await load();
  } catch (error) {
    notify(error);
  } finally {
    deleting.value = false;
  }
}
async function search() {
  if (!query.value.trim()) return;
  searchRequest?.abort();
  const request = (searchRequest = new AbortController());
  searching.value = true;
  try {
    // The product always uses hybrid retrieval; dense/BM25 stay reachable
    // only through the evaluation ablation configs.
    results.value = await api(
      "/search/hybrid",
      "POST",
      {
        query: query.value,
        top_k: topK.value,
        document_type: type.value === "all" ? null : type.value,
      },
      request.signal,
    );
  } catch (e) {
    if (!request.signal.aborted) notify(e);
  } finally {
    if (searchRequest === request) {
      searchRequest = undefined;
      searching.value = false;
    }
  }
}
onBeforeUnmount(() => {
  active = false;
  ++serial;
  clearTimeout(timer);
  clearTimeout(queryTimer);
  clearTimeout(wikiPollTimer);
  stopDocStream();
  listRequest?.abort();
  searchRequest?.abort();
  closePreview();
  document.removeEventListener("visibilitychange", visibilityChanged);
});
</script>
<template>
  <section class="page">
    <LargeTitle
      title="资料库"
      eyebrow="你的求职资料与知识底座"
      description="存好每份简历、JD 与面经资料，用好每一次机会。"
    >
      <template #actions>
        <button class="primary" @click="openUpload" :disabled="busy">
          <Icon name="plus" />上传文件
        </button>
      </template>
    <SpringSegments
      class="tabs"
      :selection="tab"
      role="group"
      aria-label="资料视图"
    >
      <button
        v-for="[value, label] in [
          ['mine', '我的文件'],
          ['public', '公共资料'],
          ['search', '知识检索'],
        ]"
        :key="value"
        :class="{ active: tab === value }"
        :aria-pressed="tab === value"
        @click="tab = value"
      >
        {{ label }}
      </button>
    </SpringSegments>
    <form
      class="filter-row"
      @submit.prevent="submitFilter"
    >
      <div class="search-field">
        <Icon name="search" /><input
          v-model="query"
          :placeholder="wikiSearchPlaceholder"
        /><button
          v-if="query"
          type="button"
          class="icon-button"
          aria-label="清空搜索"
          @click="clearQuery"
        >
          ×
        </button>
      </div>
      <ChoiceField v-model="type" label="文档类型" hide-label :options="filterTypes" />
      <template v-if="tab === 'search'">
        <label class="filter-label" for="search-top-k">返回条数</label>
        <input
          id="search-top-k"
          v-model.number="topK"
          class="number-small"
          type="number"
          min="1"
          max="20"
          aria-label="返回结果条数"
        /></template
      ><button
        :disabled="searching"
        :class="tab === 'search' ? 'primary' : 'button'"
      >
        {{
          tab === "search" ? (searching ? "查找中…" : "执行检索") : "筛选"
        }}</button
      ><button
        v-if="tab !== 'search'"
        type="button"
        class="icon-button"
        aria-label="刷新文件"
        title="刷新列表"
        @click="load"
      >
        <Icon name="refresh" />
      </button>
    </form>
    <template v-if="tab !== 'search'">
      <div v-if="tab === 'public'" class="wiki-toolbar">
        <SpringSegments
          class="tabs wiki-subtabs"
          :selection="publicView"
          role="group"
          aria-label="共享知识库视图"
        >
          <button
            v-for="[viewKey, viewLabel] in [
              ['wiki', `百科 Wiki (${wikiIndex.stats.total_pages})`],
              ['raw', `原始资料 (${data.total})`],
              ['graph', '关系图谱'],
              ['logs', '变更日志'],
            ]"
            :key="viewKey"
            type="button"
            :class="{ active: publicView === viewKey }"
            :aria-pressed="publicView === viewKey"
            @click="
              publicView = viewKey as PublicView;
              viewKey === 'logs' && void loadWikiLogs();
              viewKey === 'graph' && void loadWikiGraph();
            "
          >
            {{ viewLabel }}
          </button>
        </SpringSegments>
        <div v-if="session.user?.is_admin" class="wiki-admin-actions">
          <button
            v-if="wikiIndex.compile_job?.running"
            type="button"
            class="button"
            :disabled="Boolean(wikiBusy) || wikiIndex.compile_job.stop_requested"
            @click="stopFullCompile()"
          >
            {{
              wikiIndex.compile_job.stop_requested
                ? "正在停止…"
                : `停止编译 (${wikiIndex.compile_job.processed}/${wikiIndex.compile_job.total})`
            }}
          </button>
          <template v-else>
            <button
              type="button"
              class="button"
              :disabled="Boolean(wikiBusy) || wikiCompileAvailable === 0"
              title="每次最多处理 3 篇，包含失败待重试的资料"
              @click="compileWiki()"
            >
              {{
                wikiBusy === "compile"
                  ? "编译中…"
                  : `增量编译 (${wikiCompileAvailable})`
              }}
            </button>
            <button
              v-if="wikiCompileAvailable > 0"
              type="button"
              class="primary"
              :disabled="Boolean(wikiBusy)"
              @click="compileAllWiki()"
            >
              {{
                wikiBusy === "compile-all"
                  ? "启动中…"
                  : `全部增量编译 (${wikiCompileAvailable})`
              }}
            </button>
            <button
              v-if="wikiIndex.stats.failed_docs > 0 && wikiIndex.stats.pending_docs > 0"
              type="button"
              class="button"
              :disabled="Boolean(wikiBusy)"
              @click="compileAllWiki(true)"
            >
              仅重试失败 ({{ wikiIndex.stats.failed_docs }})
            </button>
          </template>
          <button
            type="button"
            class="button"
            :disabled="Boolean(wikiBusy) || wikiIndex.compile_job?.running"
            @click="lintWiki()"
          >
            {{ wikiBusy === "lint" ? "巡检中…" : "Lint 巡检" }}
          </button>
        </div>
      </div>

      <section v-if="tab === 'public' && session.user?.is_admin && wikiCompileProgress" class="progress-banner wiki-compile-progress">
        <div class="wiki-compile-progress-row">
          <strong>{{ wikiCompileProgress.label }}</strong>
          <div class="row">
            <span>{{ wikiCompileProgress.percent }}%</span>
            <button
              v-if="!wikiCompileProgress.running"
              type="button"
              class="text-button"
              @click="dismissCompileProgress"
            >
              关闭
            </button>
          </div>
        </div>
        <SpringProgress
          :value="wikiCompileProgress.processed"
          :max="wikiCompileProgress.total"
          aria-label="Wiki 编译进度"
          :aria-valuetext="`已处理 ${wikiCompileProgress.processed} / ${wikiCompileProgress.total} 份`"
        />
        <div class="wiki-compile-progress-row muted" role="status">
          <span>本批已处理 {{ wikiCompileProgress.processed }} / {{ wikiCompileProgress.total }} 份<span v-if="wikiCompileProgress.active"> · {{ wikiCompileProgress.active }} 份处理中</span><span v-else-if="!wikiCompileProgress.running && wikiCompileAvailable"> · 剩余待处理 {{ wikiCompileAvailable }} 份</span></span>
          <span>成功 {{ wikiCompileProgress.compiled }} · 失败 {{ wikiCompileProgress.failed }}</span>
        </div>
        <small v-if="wikiCompileProgress.stop_requested && wikiCompileProgress.running" class="muted">
          正在处理的资料完成后暂停。
        </small>
        <small v-if="wikiCompileProgress.last_error" class="muted">{{ wikiCompileProgress.last_error }}</small>
      </section>

      <template v-if="tab === 'public' && publicView === 'wiki'">
        <div class="wiki-stats-row">
          <span class="wiki-stat-chip">词条 {{ wikiIndex.stats.total_pages }}</span>
          <span class="wiki-stat-chip">
            已编译资料 {{ wikiIndex.stats.compiled_docs }} / {{ wikiIndex.stats.public_docs_total }}
          </span>
          <span v-if="wikiIndex.stats.pending_docs" class="wiki-stat-chip">
            待编译 {{ wikiIndex.stats.pending_docs }}
          </span>
          <span v-if="session.user?.is_admin && wikiIndex.stats.failed_docs" class="wiki-stat-chip">
            失败待重试 {{ wikiIndex.stats.failed_docs }}
          </span>
          <span v-if="wikiIndex.stats.contradictions_count" class="wiki-stat-chip">
            冲突标注 {{ wikiIndex.stats.contradictions_count }}
          </span>
        </div>
        <div v-if="wikiLintReport" class="wiki-lint-banner" role="status">
          <div class="row spread wrap">
            <span><strong>最近巡检结论：</strong>{{ wikiLintReport.summary }}</span>
            <div class="row wrap">
              <button
                type="button"
                class="button"
                @click="openLintModal(wikiLintReport)"
              >
                查看完整报告
              </button>
              <button
                v-if="session.user?.is_admin && wikiRepairAvailable"
                type="button"
                class="button"
                :disabled="Boolean(wikiBusy) || wikiIndex.compile_job?.running"
                @click="repairWiki()"
              >
                {{ wikiBusy === "repair" ? "修复中…" : "一键修复目录问题" }}
              </button>
              <button
                type="button"
                class="text-button"
                @click="wikiLintReport = null"
              >
                收起
              </button>
            </div>
          </div>
          <p v-if="wikiLintReport.semantic_batches_failed" class="wiki-meta-warn">
            注意：共 {{ wikiLintReport.semantic_batches_total }} 个语义巡检分片，其中 {{ wikiLintReport.semantic_batches_failed }} 个分片因超时或格式异常被跳过。
          </p>
          <ul v-if="Object.keys(wikiLintReport.duplicate_titles || {}).length">
            <li v-for="(slugs, main) in wikiLintReport.duplicate_titles" :key="main">
              同名词条：<button v-for="slug in slugs" :key="slug" type="button" class="wiki-link" @click="selectWikiPage(slug)">{{ slug }}</button>
            </li>
          </ul>
          <ul v-if="Object.keys(wikiLintReport.broken_links || {}).length">
            <li v-for="(targets, slug) in wikiLintReport.broken_links" :key="slug">
              断链：<button type="button" class="wiki-link" @click="selectWikiPage(String(slug))">{{ slug }}</button> → {{ Array.isArray(targets) ? targets.join('、') : '' }}
            </li>
          </ul>
          <p v-if="wikiLintReport.missing_paragraph_evidence?.length">
            缺少段落证据：<button v-for="slug in wikiLintReport.missing_paragraph_evidence" :key="slug" type="button" class="wiki-link" @click="selectWikiPage(slug)">{{ slug }}</button>
          </p>
          <ul v-if="Object.keys(wikiLintReport.semantic_suggestions || {}).length">
            <li v-for="[slug, issues] in Object.entries(wikiLintReport.semantic_suggestions || {}).slice(0, 4)" :key="slug">
              <button type="button" class="wiki-link" @click="selectWikiPage(String(slug))">{{ slug }}</button>
              · 待核实：{{ Array.isArray(issues) ? issues.join('；') : '' }}
            </li>
          </ul>
          <small v-if="Object.keys(wikiLintReport.semantic_suggestions || {}).length > 4" class="muted">
            共有 {{ Object.keys(wikiLintReport.semantic_suggestions || {}).length }} 项语义发现，点击上方“查看完整报告”逐条核对与跳转。
          </small>
        </div>
        <div v-if="wikiLoading && !wikiIndex.pages.length" class="empty">
          <span class="spinner" />正在加载知识百科…
        </div>
        <div v-else-if="!wikiIndex.pages.length && !activeWikiSlug" class="empty">
          <Icon name="book" :size="36" />
          <h3>公开资料尚未编译为结构化 Wiki</h3>
          <p>
            管理员发布的公开原始文档会作为不可变 Raw 层保留；编译后会自动生成互链 Wiki 词条与变更日志。
          </p>
          <div class="row wrap modal-actions">
            <button
              v-if="session.user?.is_admin && !wikiIndex.compile_job.running && wikiCompileAvailable > 0"
              type="button"
              class="primary"
              :disabled="Boolean(wikiBusy)"
              @click="compileWiki()"
            >
              {{ wikiBusy === "compile" ? "编译中…" : `立即增量编译 (${wikiCompileAvailable})` }}
            </button>
            <button type="button" class="button" @click="publicView = 'raw'">
              查看原始资料 ({{ data.total }})
            </button>
          </div>
        </div>
        <div v-else class="wiki-layout">
          <aside class="wiki-sidebar">
            <div class="wiki-sidebar-controls">
              <ChoiceField
                v-model="wikiSort"
                label="排序方式"
                hide-label
                variant="select"
                :options="wikiSortOptions"
              />
              <small v-if="wikiIndex.total" class="muted">
                已显示 {{ filteredWikiPages.length }} / {{ wikiIndex.total }} 条
              </small>
            </div>
            <ChoiceField v-if="wikiIndex.categories.length > 8" v-model="wikiCategory" label="词条分类"
              variant="select" :options="wikiCategoryOptions" />
            <div v-else-if="wikiIndex.categories.length" class="wiki-cat-pills">
              <button
                type="button"
                class="wiki-cat-pill"
                :class="{ active: !wikiCategory }"
                @click="wikiCategory = ''"
              >
                全部分类
              </button>
              <button
                v-for="cat in wikiIndex.categories"
                :key="cat"
                type="button"
                class="wiki-cat-pill"
                :class="{ active: wikiCategory === cat }"
                @click="wikiCategory = cat"
              >
                {{ cat }}<span v-if="wikiIndex.category_counts[cat] != null"> ({{ wikiIndex.category_counts[cat] }})</span>
              </button>
            </div>
            <div class="wiki-index-list">
              <button
                v-for="item in filteredWikiPages"
                :key="item.slug"
                type="button"
                class="wiki-index-item"
                :class="{ active: activeWikiSlug === item.slug }"
                @click="selectWikiPage(item.slug)"
              >
                <strong>{{ item.title }}</strong>
                <small>{{ item.summary }}</small>
                <div class="wiki-index-meta">
                  <span>{{ item.category }} · v{{ item.version }}</span>
                  <span v-if="item.source_count">{{ item.source_count }} 篇来源</span>
                  <span v-if="item.degree">{{ item.degree }} 关联</span>
                  <span v-if="item.contradiction_count" class="wiki-meta-warn">冲突 {{ item.contradiction_count }}</span>
                </div>
              </button>
              <button
                v-if="wikiIndex.has_more"
                type="button"
                class="button wiki-load-more"
                :disabled="wikiLoadingMore"
                @click="loadWikiIndex({ append: true })"
              >
                {{ wikiLoadingMore ? "加载中…" : `加载更多词条（剩余 ${Math.max(0, wikiIndex.total - filteredWikiPages.length)} 条）` }}
              </button>
            </div>
          </aside>
          <article class="wiki-article">
            <div v-if="wikiPageLoading" class="empty">
              <span class="spinner" />正在加载词条内容…
            </div>
            <template v-else-if="activeWikiPage">
              <header class="wiki-article-header">
                <div>
                  <span class="badge active">{{ activeWikiPage.category }}</span>
                  <h2>{{ activeWikiPage.title }}</h2>
                  <small class="muted">
                    slug: {{ activeWikiPage.slug }} · v{{ activeWikiPage.version }} · 更新于 {{ date(activeWikiPage.updated_at) }}
                  </small>
                </div>
                <div class="row wrap">
                  <button
                    type="button"
                    class="text-button"
                    @click="focusGraphOn(activeWikiPage.slug, true)"
                  >
                    在图谱中查看
                  </button>
                  <button
                    v-if="session.user?.is_admin"
                    type="button"
                    class="text-button"
                    @click="openWikiEdit"
                  >
                    <Icon name="edit" :size="15" />修订词条
                  </button>
                </div>
              </header>
              <p v-if="activeWikiPage.summary" class="muted">{{ activeWikiPage.summary }}</p>
              <div v-if="activeWikiPage.contradictions?.length" class="wiki-contradictions">
                <strong>待核查 / 资料口径差异标注：</strong>
                <ul>
                  <li v-for="(c, idx) in activeWikiPage.contradictions" :key="idx">{{ c }}</li>
                </ul>
              </div>
              <Markdown
                :text="activeWikiPage.content_md || ''"
                wiki-links
                @wiki-open="selectWikiPage($event)"
              />
              <section v-if="activeWikiPage.related_pages?.length" class="wiki-meta-section" aria-label="相关词条">
                <small class="muted">相关词条</small>
                <div class="wiki-chip-row">
                  <button
                    v-for="item in activeWikiPage.related_pages"
                    :key="item.slug"
                    type="button"
                    class="wiki-link"
                    @click="selectWikiPage(item.slug)"
                  >
                    {{ item.title }}
                  </button>
                </div>
              </section>
              <section v-if="activeWikiPage.backlinks?.length" class="wiki-meta-section">
                <small class="muted">被以下词条引用：</small>
                <div class="wiki-chip-row">
                  <button
                    v-for="bl in activeWikiPage.backlinks"
                    :key="bl.slug"
                    type="button"
                    class="wiki-link"
                    @click="selectWikiPage(bl.slug)"
                  >
                    [[{{ bl.title }}]]
                  </button>
                </div>
              </section>
              <section v-if="activeWikiPage.sources?.length" class="wiki-meta-section">
                <small class="muted">原始资料 · 段落证据</small>
                <div class="wiki-source-list">
                  <div
                    v-for="src in activeWikiPage.sources"
                    :key="src.document_id"
                    class="wiki-source-card"
                  >
                    <div class="wiki-source-pill">
                      <strong>{{ src.filename }}</strong>
                      <small v-if="src.quote_count" class="muted">引用 {{ src.quote_count }} 处</small>
                      <button
                        type="button"
                        class="text-button"
                        @click="previewWikiSource(src)"
                      >
                        预览
                      </button>
                      <button
                        type="button"
                        class="text-button"
                        @click="download(src.document_id, src.filename)"
                      >
                        下载
                      </button>
                    </div>
                    <ul v-if="src.sample_quotes?.length" class="wiki-source-quotes">
                      <li v-for="(q, qIdx) in src.sample_quotes" :key="qIdx">“{{ q }}”</li>
                    </ul>
                  </div>
                </div>
              </section>
            </template>
            <div v-else-if="activeWikiSlug" class="empty">此 Wiki 词条暂时无法打开。</div>
          </article>
        </div>
      </template>

      <div v-else-if="tab === 'public' && publicView === 'graph'" class="wiki-panel">
        <div class="wiki-graph-bar">
          <div class="wiki-cat-pills">
            <button
              type="button"
              class="wiki-cat-pill"
              :class="{ active: !wikiGraphFocusSlug }"
              @click="resetGraphOverview"
            >
              核心枢纽概览
            </button>
            <button
              v-if="activeWikiPage"
              type="button"
              class="wiki-cat-pill"
              :class="{ active: wikiGraphFocusSlug === activeWikiPage.slug }"
              @click="focusGraphOn(activeWikiPage.slug, false)"
            >
              聚焦《{{ activeWikiPage.title }}》邻域
            </button>
          </div>
          <small class="muted">
            展示 {{ activeGraphData.nodes.length }} / {{ activeGraphData.total_nodes || activeGraphData.nodes.length }} 个词条 ·
            {{ activeGraphData.edges.length }} / {{ activeGraphData.total_edges || activeGraphData.edges.length }} 条引用关系
            <span v-if="activeGraphData.truncated">（点击节点可展开邻域）</span>
          </small>
        </div>
        <div v-if="wikiGraphLoading && !wikiGraphLayout.nodes.length" class="empty">
          <span class="spinner" />正在构建关系子图…
        </div>
        <div v-else-if="!wikiGraphLayout.nodes.length" class="empty">
          <p>暂无已编译 Wiki 词条，编译后将自动展示词条双向引用关系图谱。</p>
        </div>
        <div v-else class="wiki-graph-stage">
          <svg
            class="wiki-graph-svg"
            viewBox="0 0 760 440"
            role="img"
            aria-label="共享知识库 Wiki 关系图谱"
          >
            <defs>
              <marker
                id="wiki-arrow"
                viewBox="0 0 10 10"
                refX="18"
                refY="5"
                markerWidth="5"
                markerHeight="5"
                orient="auto-start-reverse"
              >
                <path d="M 0 1.5 L 9 5 L 0 8.5 z" fill="currentColor" fill-opacity="0.45" />
              </marker>
            </defs>
            <line
              v-for="(edge, idx) in wikiGraphLayout.edges"
              :key="idx"
              :x1="edge.x1"
              :y1="edge.y1"
              :x2="edge.x2"
              :y2="edge.y2"
              stroke="var(--accent, #2563eb)"
              :stroke-opacity="wikiGraphLayout.hasHighlight ? (edge.active ? 0.65 : 0.08) : 0.24"
              :stroke-width="edge.active ? 2.2 : 1.3"
              marker-end="url(#wiki-arrow)"
            />
            <g
              v-for="node in wikiGraphLayout.nodes"
              :key="node.slug"
              class="wiki-graph-node"
              :style="{
                cursor: 'pointer',
                opacity: node.highlighted ? 1 : 0.35,
              }"
              @mouseenter="wikiGraphHoverSlug = node.slug"
              @mouseleave="wikiGraphHoverSlug = ''"
              @click="wikiGraphSelectedSlug = node.slug"
              @dblclick="selectWikiPage(node.slug, true)"
            >
              <circle
                :cx="node.x"
                :cy="node.y"
                :r="node.isFocus ? 22 : Math.min(20, 10 + Math.sqrt(node.degree || 0) * 3)"
                fill="var(--accent, #2563eb)"
                :fill-opacity="node.isFocus || node.slug === wikiGraphSelectedSlug ? 0.28 : 0.14"
                stroke="var(--accent, #2563eb)"
                :stroke-width="node.isFocus || node.slug === wikiGraphSelectedSlug ? 2.5 : 1.4"
              />
              <text
                :x="node.x"
                :y="node.y + (node.isFocus ? 35 : 30)"
                text-anchor="middle"
                font-size="11.5"
                :font-weight="node.isFocus || node.slug === wikiGraphSelectedSlug ? '600' : '400'"
                fill="currentColor"
              >
                {{ node.title.slice(0, 14) }}
              </text>
            </g>
          </svg>
          <aside v-if="selectedGraphNode" class="wiki-graph-inspector">
            <span class="badge active">{{ selectedGraphNode.category }}</span>
            <h3>{{ selectedGraphNode.title }}</h3>
            <p v-if="selectedGraphNode.summary" class="muted">{{ selectedGraphNode.summary }}</p>
            <small class="muted">
              入链 {{ selectedGraphNode.in_degree ?? 0 }} · 出链 {{ selectedGraphNode.out_degree ?? 0 }} · 来源 {{ selectedGraphNode.source_count || 0 }} 篇
            </small>
            <div class="row wrap">
              <button
                type="button"
                class="primary"
                @click="selectWikiPage(selectedGraphNode.slug, true)"
              >
                打开词条正文
              </button>
              <button
                v-if="wikiGraphFocusSlug !== selectedGraphNode.slug"
                type="button"
                class="button"
                @click="focusGraphOn(selectedGraphNode.slug, false)"
              >
                聚焦邻域
              </button>
            </div>
          </aside>
        </div>
      </div>

      <div v-else-if="tab === 'public' && publicView === 'logs'" class="wiki-panel">
        <div class="wiki-logs-toolbar">
          <div class="wiki-cat-pills">
            <button
              v-for="[actKey, actLabel] in [
                ['', '全部操作'],
                ['ingest', '增量编译'],
                ['manual', '人工修订'],
                ['lint', '一致性巡检'],
                ['repair', '修复词条'],
                ['merge', '合并词条'],
                ...(session.user?.is_admin ? [['compile_failed', '编译失败']] : []),
              ]"
              :key="actKey"
              type="button"
              class="wiki-cat-pill"
              :class="{ active: wikiLogActionFilter === actKey }"
              @click="
                wikiLogActionFilter = actKey;
                void loadWikiLogs();
              "
            >
              {{ actLabel }}
            </button>
          </div>
          <small v-if="wikiLogsMeta.total_logs" class="muted">
            已展示 {{ wikiLogs.length }} / {{ wikiLogsMeta.total_logs }} 条日志
          </small>
        </div>
        <div v-if="wikiLogsLoading" class="empty">
          <span class="spinner" />正在读取 Wiki 日志…
        </div>
        <template v-else>
          <div v-if="wikiLogs.length" class="wiki-log-list">
            <article v-for="log in wikiLogs" :key="log.id" class="wiki-log-entry">
              <div class="row spread">
                <span class="badge">{{ wikiLogActionLabel[log.action] || log.action }}</span>
                <small class="muted">{{ date(log.created_at) }}</small>
              </div>
              <p>{{ log.summary }}</p>
              <div v-if="log.action === 'lint' && log.details && Object.keys(log.details).length" class="row wrap wiki-lint-log-actions">
                <span v-if="Object.keys(log.details.semantic_suggestions || {}).length" class="wiki-stat-chip">
                  语义发现 {{ Object.keys(log.details.semantic_suggestions || {}).length }} 项
                </span>
                <span v-if="(log.details.unreferenced_pages || []).length" class="wiki-stat-chip">
                  未互链 {{ (log.details.unreferenced_pages || []).length }} 个
                </span>
                <span v-if="log.details.semantic_batches_failed" class="wiki-meta-warn">
                  {{ log.details.semantic_batches_failed }} 个语义分片跳过
                </span>
                <button
                  type="button"
                  class="text-button"
                  @click="openLintModal(log.details, log.summary)"
                >
                  查看巡检详情
                </button>
              </div>
              <ul v-if="log.action === 'compile_failed' && log.details?.validation_fields?.length" class="muted">
                <li v-for="(field, index) in log.details.validation_fields" :key="index">
                  <code>{{ field.path }}</code> · {{ field.type }}
                </li>
              </ul>
              <div v-if="log.affected_slugs?.length" class="wiki-chip-row">
                <button
                  v-for="slug in expandedLogIds[log.id] ? log.affected_slugs : log.affected_slugs.slice(0, 12)"
                  :key="slug"
                  type="button"
                  class="wiki-link"
                  @click="selectWikiPage(slug, true)"
                >
                  [[{{ slug }}]]
                </button>
                <button
                  v-if="log.affected_slugs.length > 12"
                  type="button"
                  class="text-button"
                  @click="expandedLogIds[log.id] = !expandedLogIds[log.id]"
                >
                  {{ expandedLogIds[log.id] ? "收起" : `展开全部 (${log.affected_slugs.length})` }}
                </button>
              </div>
            </article>
            <button
              v-if="wikiLogsMeta.has_more_logs"
              type="button"
              class="button wiki-load-more"
              @click="loadWikiLogs({ moreLogs: true })"
            >
              加载更多变更日志
            </button>
          </div>
          <div v-else class="empty">
            <p>暂无符合条件的 Wiki 编译或巡检记录。</p>
          </div>
          <div v-if="session.user?.is_admin && (wikiIngestions.length || Object.keys(wikiLogsMeta.ingestion_counts).length)" class="wiki-meta-section">
            <div class="wiki-logs-toolbar">
              <small class="muted">公开资料编译队列状态：</small>
              <div class="wiki-cat-pills">
                <button
                  v-for="[stKey, stLabel] in [
                    ['', '全部'],
                    ['failed', '失败'],
                    ['processing', '处理中'],
                    ['pending', '待编译'],
                    ['compiled', '已编译'],
                  ]"
                  :key="stKey"
                  type="button"
                  class="wiki-cat-pill"
                  :class="{ active: wikiIngestionStatusFilter === stKey }"
                  @click="
                    wikiIngestionStatusFilter = stKey;
                    void loadWikiLogs();
                  "
                >
                  {{ stLabel }}<span v-if="stKey && wikiLogsMeta.ingestion_counts[stKey]"> ({{ wikiLogsMeta.ingestion_counts[stKey] }})</span>
                </button>
              </div>
            </div>
            <div v-if="wikiIngestions.length" class="wiki-log-list">
              <div v-for="ing in wikiIngestions" :key="ing.document_id" class="wiki-log-entry row spread">
                <div>
                  <strong>{{ ing.filename }}</strong>
                  <small class="muted"> · {{ ing.status }} · 尝试 {{ ing.attempts }} 次</small>
                  <p v-if="ing.error_message" class="muted">{{ ing.error_message }}</p>
                </div>
                <button
                  type="button"
                  class="text-button"
                  :disabled="Boolean(wikiBusy) || wikiIndex.compile_job.running"
                  @click="compileWiki([ing.document_id])"
                >
                  重新编译
                </button>
              </div>
              <button
                v-if="wikiLogsMeta.has_more_ingestions"
                type="button"
                class="button wiki-load-more"
                @click="loadWikiLogs({ moreIngestions: true })"
              >
                加载更多队列条目
              </button>
            </div>
            <p v-else class="muted">当前状态筛选下暂无队列记录。</p>
          </div>
        </template>
      </div>

      <template v-else>
        <div class="section-label">
          <span>共 {{ data.total }} 份资料</span>
          <span v-if="tab === 'mine'"
            >支持 PDF / DOCX / MD / TXT / XLSX / CSV</span
          >
        </div>
        <div v-if="loading && !data.items.length" class="empty">
          <span class="spinner" />正在读取资料…
        </div>
        <div v-else-if="!data.items.length" class="empty">
          <Icon name="book" :size="36" />
          <h3>这里还有很多可能</h3>
          <p>上传简历、岗位要求或学习资料，开始积累你的专属知识库。</p>
        </div>
      <div v-if="pendingDocs.length" class="progress-banner" role="status">
        <span class="spinner" />
        <span
          >正在处理 {{ pendingDocs.length }} 份文档<template
            v-if="pendingSummary"
            > · {{ pendingSummary }}</template
          ></span
        >
      </div>
      <div class="file-grid">
        <article v-for="d in data.items" :key="d.id" class="file-card">
          <div class="row">
            <div
              class="file-icon"
              :class="d.filename.split('.').pop()?.toLowerCase()"
            >
              <small>{{
                d.filename.split(".").pop()?.toUpperCase() || "FILE"
              }}</small>
            </div>
            <div class="grow">
              <h3 :title="d.filename">{{ d.filename }}</h3>
              <small class="muted"
                >{{ docTypeLabel[d.document_type] || "文档" }} ·
                {{ date(d.created_at) }} · {{ d.chunk_count }} 个知识切片</small
              >
            </div>
            <span class="badge" :class="documentState(d).status">{{
              documentState(d).label
            }}</span>
          </div>
          <p v-if="d.error_message" class="error">{{ d.error_message }}</p>
          <div class="file-actions">
            <button
              class="text-button"
              :disabled="Boolean(busyDocs[d.id])"
              @click="action(d, 'preview')"
            >
              {{ busyDocs[d.id] === 'preview' ? '读取中…' : '预览内容' }}</button
            ><button
              class="text-button"
              :disabled="Boolean(busyDocs[d.id])"
              @click="action(d, 'download')"
            >
              {{ busyDocs[d.id] === 'download' ? '下载中…' : '下载原件' }}</button
            ><template v-if="tab === 'mine'"
              ><button
                class="text-button"
                :disabled="Boolean(busyDocs[d.id])"
                @click="action(d, 'rename')"
              >
                重命名</button
              ><button
                v-if="
                  d.document_type === 'job_description' && d.status === 'ready'
                "
                class="text-button"
                :disabled="Boolean(busyDocs[d.id])"
                @click="action(d, 'edit')"
              >
                编辑新版本</button
              ><button
                v-if="d.status === 'failed'"
                class="text-button"
                :disabled="Boolean(busyDocs[d.id])"
                @click="action(d, 'retry')"
              >
                重新解析</button
              ><button
                v-if="d.document_type === 'knowledge' && d.status !== 'processing'"
                type="button"
                class="text-button document-replace"
                :disabled="Boolean(busyDocs[d.id])"
                @click="startReplaceDocument(d)"
              >
                {{ busyDocs[d.id] === "replace" ? "替换中…" : "更新替换" }}</button
              ><button
                v-if="session.user?.is_admin && d.document_type === 'knowledge'"
                class="text-button"
                :disabled="Boolean(busyDocs[d.id])"
                @click="action(d, 'publish')"
              >
                {{
                  d.visibility === "public" ? "取消公开" : "发布到公共库"
                }}</button
              ><button
                type="button"
                class="text-button danger document-delete"
                :disabled="Boolean(busyDocs[d.id])"
                :aria-label="`删除 ${d.filename}`"
                @click="deleteTarget = d"
              >
                <Icon name="delete" :size="15" />删除
              </button></template
            >
          </div>
        </article>
      </div>
      <div class="pagination" v-if="data.pages > 1 || data.total > 0">
        <button
          class="icon-button"
          :disabled="page <= 1"
          aria-label="上一页"
          @click="page--"
        >
          <Icon name="left" /></button
        ><span>第 {{ page }} / {{ Math.max(1, data.pages) }} 页</span
        ><button
          class="icon-button"
          :disabled="page >= data.pages"
          aria-label="下一页"
          @click="page++"
        >
          <Icon name="right" />
        </button></div></template></template
    ><template v-else
      ><p class="muted">
        当前检索管线：Milvus 语义检索 ＋ BM25 → RRF 融合 → 本地重排
        · 模型相关性分数仅供参考
      </p>
      <details v-for="(r, i) in results" :key="i" class="result-card">
        <summary>
          #{{ i + 1 }} · {{ r.chunk_metadata?.title || "相关知识片段"
          }}<span class="badge active"
            >相关度 {{ Number(r.score).toFixed(4) }}</span
          >
        </summary>
        <Markdown :text="r.content" />
      </details>
      <div v-if="!results.length" class="empty">
        <Icon name="search" :size="34" />
        <h3>输入问题，查找有依据的答案</h3>
        <p>支持跨个人简历、岗位要求与公共知识库进行混合语义检索。</p>
      </div></template
    ><Modal
      :open="uploadOpen"
      :title="editingId ? '编辑岗位新版本' : '上传资料'"
      keep-on-backdrop
      @close="!busy && (uploadOpen = false)"
    >
      <SpringSegments
        v-if="!editingId"
        class="tabs upload-methods"
        :selection="entryMode"
        role="tablist"
        aria-label="添加资料方式"
      >
        <button
          type="button"
          role="tab"
          :aria-selected="entryMode === 'file'"
          aria-controls="upload-file-panel"
          :class="{ active: entryMode === 'file' }"
          :disabled="busy"
          @click="entryMode = 'file'"
        >
          <Icon name="upload" :size="17" />选择文件
        </button>
        <button
          type="button"
          role="tab"
          :aria-selected="entryMode === 'paste'"
          aria-controls="upload-paste-panel"
          :class="{ active: entryMode === 'paste' }"
          :disabled="busy"
          @click="entryMode = 'paste'"
        >
          <Icon name="edit" :size="17" />粘贴文字
        </button>
      </SpringSegments>
      <form
        v-if="entryMode === 'file'"
        id="upload-file-panel"
        @submit.prevent="upload"
      >
        <ChoiceField v-model="documentType" label="资料类型" :options="docTypes" />
        <label class="drop-zone"
          ><Icon name="upload" :size="30" /><strong>点击或拖拽文件到此处</strong
          ><small
            >支持 PDF、Word (.docx)、Markdown、纯文本或 Excel/CSV 表格</small
          ><input
            type="file"
            multiple
            accept=".pdf,.docx,.md,.txt,.xlsx,.csv"
            :disabled="busy"
            @click="beginFilePicker"
            @cancel="finishFilePicker"
            @change="selectFiles"
        /></label>
        <ul v-if="files.length" class="selected-upload-files" aria-label="已选择的文件">
          <li v-for="(file, index) in files" :key="index">
            <span>{{ file.name }}</span>
            <button
              type="button"
              class="icon-button"
              :aria-label="`移除 ${file.name}`"
              :title="`移除 ${file.name}`"
              :disabled="busy"
              @click="removeSelectedFile(index)"
            ><Icon name="close" :size="16" /></button>
          </li>
        </ul>
        <label v-if="session.user?.is_admin" class="row"
          ><input
            type="checkbox"
            v-model="publish"
          />批量上传并自动发布为公共知识资料</label
        >        <p v-if="uploading" class="upload-progress" role="status">
          <span class="spinner" />
          <span class="upload-progress-text"
            >正在上传 {{ uploading.index }}/{{ uploading.total }} ·
            {{ uploading.name }}</span
          >
        </p>
        <button class="primary full" :disabled="busy || !files.length">
          {{
            uploading
              ? `上传中 ${uploading.index}/${uploading.total}`
              : "上传并处理"
          }}
        </button>
      </form>
      <form v-else id="upload-paste-panel" @submit.prevent="savePaste">
        <label>
          {{ editingId ? "岗位正文" : "资料正文" }}
          <textarea
            v-model="content"
            rows="7"
            :maxlength="session.options.jd_max_input_chars || 30000"
            :placeholder="
              editingId
                ? '粘贴岗位职责与任职要求'
                : '粘贴岗位要求、简历正文、面经或学习笔记'
            "
            required
          />
        </label>
        <div v-if="!editingId && content.trim()" class="two-col">
          <ChoiceField v-model="pasteType" label="资料类型" :options="pasteTypes" />
          <label>
            资料标题
            <input
              v-model="pasteTitle"
              maxlength="100"
              :placeholder="
                pastePreview?.filename.replace(/\.md$/, '') || '自动命名'
              "
            />
          </label>
        </div>
        <div v-if="isJobPaste" class="two-col">
          <label
            >公司名称<input
              v-model="company"
              maxlength="100"
              placeholder="例如：字节跳动（可选）" /></label
          ><label
            >岗位名称<input
              v-model="title"
              maxlength="100"
              placeholder="例如：后端开发工程师（可选）"
          /></label>
        </div>
        <p v-if="previewPending" class="muted" role="status">正在识别并切分…</p>
        <div v-else-if="previewError" class="row spread">
          <span class="error" role="alert">{{ previewError }}</span>
          <button type="button" class="text-button" @click="previewRevision++">
            重试预览
          </button>
        </div>
        <details v-else-if="pastePreview" class="plain-details" open>
          <summary>切分预览 · {{ pastePreview.chunks.length }} 段</summary>
          <div class="paste-chunks">
            <article v-for="(chunk, index) in pastePreview.chunks" :key="index">
              <small
                >第 {{ index + 1 }} 段{{
                  chunk.section_title ? ` · ${chunk.section_title}` : ""
                }}</small
              >
              <p>{{ chunk.content }}</p>
            </article>
          </div>
        </details>
        <button
          class="primary full"
          :disabled="
            busy ||
            !content.trim() ||
            (!editingId && (!pastePreview || previewPending || !!previewError))
          "
        >
          {{
            busy ? "正在保存…" : editingId ? "另存为新版本" : "保存到我的资料"
          }}
        </button>
      </form></Modal
    ><Modal
      :open="!!preview"
      :title="preview?.filename ?? ''"
      :wide="Boolean(preview?.isPdf)"
      :payload="preview"
      @close="closePreview"
      v-slot="{ payload }"
      ><template v-if="payload">
        <div v-if="payload.isPdf" class="pdf-preview-toolbar">
          <SpringSegments
            class="tabs pdf-preview-tabs"
            :selection="payload.mode"
            role="group"
            aria-label="预览模式"
          >
            <button
              type="button"
              :class="{ active: payload.mode === 'pdf' }"
              :aria-pressed="payload.mode === 'pdf'"
              @click="switchPreviewMode('pdf')"
            >
              原件排版
            </button>
            <button
              type="button"
              :class="{ active: payload.mode === 'text' }"
              :aria-pressed="payload.mode === 'text'"
              @click="switchPreviewMode('text')"
            >
              解析文本
            </button>
          </SpringSegments>
          <div class="pdf-preview-actions">
            <a
              v-if="payload.pdfUrl"
              class="button"
              :href="payload.pdfUrl"
              target="_blank"
              rel="noopener noreferrer"
            >
              新窗口打开
            </a>
            <button
              type="button"
              class="button"
              :disabled="downloadingPreview"
              @click="downloadPreview(payload.id, payload.filename)"
            >
              <Icon name="download" :size="15" />
              {{ downloadingPreview ? "下载中…" : "下载原件" }}
            </button>
          </div>
        </div>
        <template v-if="payload.isPdf && payload.mode === 'pdf'">
          <div
            v-if="payload.pdfLoading"
            class="empty pdf-preview-empty"
            role="status"
          >
            <span class="spinner" />正在加载 PDF 原件排版…
          </div>
          <div
            v-else-if="payload.pdfError"
            class="empty pdf-preview-empty"
            role="alert"
          >
            <Icon name="alert" :size="30" />
            <p>{{ payload.pdfError }}</p>
            <div class="row">
              <button
                type="button"
                class="primary"
                @click="loadPdfPreview(payload.id)"
              >
                重新加载
              </button>
              <button
                type="button"
                class="button"
                @click="switchPreviewMode('text')"
              >
                查看解析文本
              </button>
            </div>
          </div>
          <iframe
            v-else-if="payload.pdfUrl"
            class="pdf-preview-frame"
            :src="payload.pdfUrl"
            :title="`${payload.filename} 原件预览`"
          />
        </template>
        <template v-else>
          <div
            v-if="payload.textLoading"
            class="empty pdf-preview-empty"
            role="status"
          >
            <span class="spinner" />正在读取解析文本…
          </div>
          <div
            v-else-if="payload.textError"
            class="empty pdf-preview-empty"
            role="alert"
          >
            <Icon name="alert" :size="30" />
            <p>{{ payload.textError }}</p>
            <button
              type="button"
              class="button"
              @click="loadTextPreview(payload.id)"
            >
              重试
            </button>
          </div>
          <template v-else>
            <p v-if="payload.truncated" class="muted preview-truncated-note">
              内容较长，以下仅展示前部分已解析文本；完整内容可下载原件查看。
            </p>
            <Markdown :text="payload.content ?? ''" />
          </template>
        </template>
      </template></Modal>
    <Modal
      :open="!!deleteTarget"
      title="删除资料"
      :payload="deleteTarget"
      @close="!deleting && (deleteTarget = undefined)"
      v-slot="{ payload }"
    >
      <p>确定删除「{{ payload?.filename }}」？相关检索索引也会被清理。</p>
      <div class="row wrap modal-actions">
        <button class="button" :disabled="deleting" @click="deleteTarget = undefined">取消</button>
        <button class="button danger-primary" :disabled="deleting" @click="deleteDocument">
          {{ deleting ? "正在删除…" : "确认删除" }}
        </button>
      </div>
    </Modal>
    <Modal
      :open="!!renameTarget"
      title="重命名资料"
      :payload="renameTarget"
      @close="!renaming && (renameTarget = undefined)"
    >
      <form @submit.prevent="renameDocument">
        <label>
          新的文件名
          <input
            v-model="renameFilename"
            required
            maxlength="200"
            placeholder="输入新的文件名…"
            :disabled="renaming"
          />
        </label>
        <div class="row wrap modal-actions">
          <button type="button" class="button" :disabled="renaming" @click="renameTarget = undefined">
            取消
          </button>
          <button class="primary" :disabled="renaming || !renameFilename.trim()">
            {{ renaming ? "正在保存…" : "保存文件名" }}
          </button>
        </div>
      </form>
    </Modal>
    <Modal
      :open="wikiEditOpen"
      title="修订 Wiki 词条"
      wide
      @close="wikiBusy !== 'save' && (wikiEditOpen = false)"
    >
      <form @submit.prevent="saveWikiEdit">
        <div class="two-col">
          <label>
            词条标题
            <input v-model="wikiEditForm.title" required maxlength="200" />
          </label>
          <label>
            分类目录
            <input v-model="wikiEditForm.category" required maxlength="80" />
          </label>
        </div>
        <label>
          目录摘要（用于 index 与检索）
          <input v-model="wikiEditForm.summary" maxlength="600" />
        </label>
        <label>
          Markdown 正文（支持 [[slug|标题]] 双链）
          <textarea v-model="wikiEditForm.content_md" rows="12" required />
        </label>
        <label>
          资料口径差异 / 冲突标注（每行一条，留空表示已核销）
          <textarea
            v-model="wikiEditForm.contradictionsText"
            rows="3"
            placeholder="例如：2026版规范要求开启重排，旧版文档未提及"
          />
        </label>
        <div class="row wrap modal-actions">
          <button
            type="button"
            class="button"
            :disabled="wikiBusy === 'save'"
            @click="wikiEditOpen = false"
          >
            取消
          </button>
          <button class="primary" :disabled="wikiBusy === 'save'">
            {{ wikiBusy === "save" ? "正在保存…" : "保存修订" }}
          </button>
        </div>
      </form>
    </Modal>
    <Modal
      :open="wikiLintModalOpen"
      title="Wiki 一致性与健康巡检报告"
      wide
      @close="wikiLintModalOpen = false"
    >
      <div v-if="activeLintModalReport" class="wiki-lint-modal">
        <p>{{ activeLintModalReport.summary }}</p>
        <div class="wiki-stats-row">
          <span class="wiki-stat-chip">同名词条 {{ Object.keys(activeLintModalReport.duplicate_titles || {}).length }} 组</span>
          <span class="wiki-stat-chip">断链 {{ Object.keys(activeLintModalReport.broken_links || {}).length }} 篇</span>
          <span class="wiki-stat-chip">缺证据 {{ (activeLintModalReport.missing_paragraph_evidence || []).length }} 篇</span>
          <span class="wiki-stat-chip">冲突标注 {{ Object.keys(activeLintModalReport.contradictions || {}).length }} 篇</span>
          <span class="wiki-stat-chip">语义待核实 {{ Object.keys(activeLintModalReport.semantic_suggestions || {}).length }} 项</span>
          <span v-if="activeLintModalReport.semantic_batches_total" class="wiki-stat-chip">
            语义分片 {{ activeLintModalReport.semantic_batches_total - activeLintModalReport.semantic_batches_failed }}/{{ activeLintModalReport.semantic_batches_total }}
          </span>
        </div>
        <p v-if="activeLintModalReport.semantic_batches_failed" class="wiki-meta-warn">
          部分语义分片未完成（跳过 {{ activeLintModalReport.semantic_batches_failed }}/{{ activeLintModalReport.semantic_batches_total }}），建议重新执行一次巡检。
        </p>
        <section v-if="activeLintModalReport.semantic_notes?.length" class="wiki-meta-section">
          <strong>分片巡检总览</strong>
          <ul>
            <li v-for="(note, nIdx) in activeLintModalReport.semantic_notes" :key="nIdx">{{ note }}</li>
          </ul>
        </section>
        <section v-if="Object.keys(activeLintModalReport.semantic_suggestions || {}).length" class="wiki-meta-section">
          <strong>语义冲突 / 重复合并与补链建议（点击词条可直达正文）</strong>
          <ul class="wiki-lint-findings">
            <li v-for="(issues, slug) in activeLintModalReport.semantic_suggestions" :key="slug">
              <button type="button" class="wiki-link" @click="openWikiFromLint(String(slug))">{{ slug }}</button>
              <span>{{ Array.isArray(issues) ? issues.join('；') : '' }}</span>
            </li>
          </ul>
        </section>
        <section v-if="Object.keys(activeLintModalReport.contradictions || {}).length" class="wiki-meta-section">
          <strong>已记录的资料口径差异</strong>
          <ul class="wiki-lint-findings">
            <li v-for="(notes, slug) in activeLintModalReport.contradictions" :key="slug">
              <button type="button" class="wiki-link" @click="openWikiFromLint(String(slug))">{{ slug }}</button>
              <span>{{ Array.isArray(notes) ? notes.join('；') : '' }}</span>
            </li>
          </ul>
        </section>
        <section v-if="Object.keys(activeLintModalReport.duplicate_titles || {}).length" class="wiki-meta-section">
          <strong>同名词条</strong>
          <ul>
            <li v-for="(slugs, main) in activeLintModalReport.duplicate_titles" :key="main">
              <button v-for="slug in slugs" :key="slug" type="button" class="wiki-link" @click="openWikiFromLint(slug)">{{ slug }}</button>
            </li>
          </ul>
        </section>
        <section v-if="Object.keys(activeLintModalReport.broken_links || {}).length" class="wiki-meta-section">
          <strong>断链</strong>
          <ul>
            <li v-for="(targets, slug) in activeLintModalReport.broken_links" :key="slug">
              <button type="button" class="wiki-link" @click="openWikiFromLint(String(slug))">{{ slug }}</button>
              → {{ Array.isArray(targets) ? targets.join('、') : '' }}
            </li>
          </ul>
        </section>
        <section v-if="activeLintModalReport.missing_paragraph_evidence?.length" class="wiki-meta-section">
          <strong>缺少段落证据</strong>
          <div class="wiki-chip-row">
            <button v-for="slug in activeLintModalReport.missing_paragraph_evidence" :key="slug" type="button" class="wiki-link" @click="openWikiFromLint(slug)">{{ slug }}</button>
          </div>
        </section>
        <details v-if="activeLintModalReport.unreferenced_pages?.length" class="wiki-meta-section">
          <summary>未被其他词条引用的条目（{{ activeLintModalReport.unreferenced_pages.length }} 个，仅展示前 50 项）</summary>
          <div class="wiki-chip-row">
            <button
              v-for="slug in activeLintModalReport.unreferenced_pages.slice(0, 50)"
              :key="slug"
              type="button"
              class="wiki-link"
              @click="openWikiFromLint(slug)"
            >
              {{ slug }}
            </button>
          </div>
        </details>
        <div class="row wrap modal-actions">
          <button
            v-if="session.user?.is_admin && activeLintRepairAvailable"
            type="button"
            class="primary"
            :disabled="Boolean(wikiBusy) || wikiIndex.compile_job?.running"
            @click="repairWiki()"
          >
            {{ wikiBusy === "repair" ? "修复中…" : "一键修复目录问题" }}
          </button>
          <button type="button" class="button" @click="wikiLintModalOpen = false">关闭</button>
        </div>
      </div>
    </Modal>
    <input
      ref="replaceInputRef"
      type="file"
      accept=".pdf,.docx,.md,.txt,.xlsx,.csv"
      hidden
      aria-label="选择用于原地替换的知识库文件"
      @change="submitReplaceFile"
    />
    </LargeTitle>
  </section>
</template>
