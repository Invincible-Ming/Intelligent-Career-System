<script setup lang="ts">
import { computed, ref, watch, onBeforeUnmount } from "vue";
import { api, qs, download, request as rawRequest } from "../lib/api";
import { session, notify } from "../composables/session";
import { beginFilePicker, finishFilePicker } from "../composables/filePicker";
import { date } from "../lib/format";
import { documentState } from "../lib/document_state";
import type { Row } from "../lib/types";
import Icon from "../components/Icon.vue";
import Modal from "../components/Modal.vue";
import SpringSegments from "../components/SpringSegments.vue";
import LargeTitle from "../components/LargeTitle.vue";
import ChoiceField from "../components/ChoiceField.vue";
import Markdown from "../components/Markdown.vue";
const tab = ref("mine"),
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
const renameTarget = ref<Row>();
const renameFilename = ref("");
const renaming = ref(false);
async function load() {
  const n = ++serial;
  clearTimeout(timer);
  clearTimeout(queryTimer);
  listRequest?.abort();
  if (tab.value === "search" || !active) {
    loading.value = false;
    return;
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
      schedule();
    }
  }
}
function schedule() {
  clearTimeout(timer);
  if (
    active &&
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
          :placeholder="
            tab === 'search'
              ? '搜索公共资料和自己的文件…'
              : '按文件名关键字查找…'
          "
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
    <template v-if="tab !== 'search'"
      ><div class="section-label">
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
        </button></div></template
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
    </LargeTitle>
  </section>
</template>
