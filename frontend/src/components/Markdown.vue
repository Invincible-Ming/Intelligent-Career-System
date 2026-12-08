<script setup lang="ts">
import { computed, ref, shallowRef, watch, onBeforeUnmount } from "vue";
import { renderMarkdown } from "../lib/markdown";
import type { Source } from "../lib/types";
import { download } from "../lib/api";
import { notify } from "../composables/session";
import CitationHeading from "./CitationHeading.vue";
import Icon from "./Icon.vue";

const props = defineProps<{
  text: string;
  sources?: Source[];
  streaming?: boolean;
  wikiLinks?: boolean;
}>();
const emit = defineEmits<{
  "wiki-open": [slug: string];
}>();
const selectedId = ref<string>();
const position = ref({ left: "12px", top: "12px" });

// Throttle only streaming output. Static reports and the final result render immediately.
const rendered = shallowRef(
  renderMarkdown(props.text, props.sources, { wikiLinks: props.wikiLinks }),
);
const selected = computed(() =>
  rendered.value.citations.find(({ source }) => source.citation_id === selectedId.value),
);
let renderTimer: ReturnType<typeof setTimeout> | undefined;
const copyTimers = new Set<ReturnType<typeof setTimeout>>();
function render() {
  clearTimeout(renderTimer);
  renderTimer = undefined;
  rendered.value = renderMarkdown(props.text, props.sources, {
    wikiLinks: props.wikiLinks,
  });
}
watch(
  [
    () => props.text,
    () => props.sources,
    () => props.sources?.length,
    () => props.streaming,
    () => props.wikiLinks,
  ],
  () => {
    if (!props.streaming) render();
    else if (renderTimer === undefined) renderTimer = setTimeout(render, 100);
  },
);
async function handleClick(e: Event) {
  const target = e.target as HTMLElement;
  const wikiEl = target.closest("[data-wiki-slug]") as HTMLElement | null;
  if (wikiEl?.dataset.wikiSlug) {
    e.preventDefault();
    e.stopPropagation();
    emit("wiki-open", wikiEl.dataset.wikiSlug);
    return;
  }
  const copyBtn = target.closest("[data-copy]") as HTMLElement | null;
  if (copyBtn) {
    const code = copyBtn
      .closest(".code-block")
      ?.querySelector("pre code")?.textContent;
    if (code !== undefined && code !== null) {
      try {
        await navigator.clipboard.writeText(code);
        copyBtn.textContent = "已复制";
        const timer = setTimeout(() => {
          copyTimers.delete(timer);
          if (copyBtn.isConnected) copyBtn.textContent = "复制";
        }, 1500);
        copyTimers.add(timer);
      } catch {
        notify("复制失败，请手动选择文本");
      }
    }
    return;
  }
  const el = target.closest("[data-cite]") as HTMLElement | null;
  if (el) {
    e.preventDefault();
    e.stopPropagation();
    const match = rendered.value.citations[Number(el.dataset.cite) - 1];
    if (!match || selectedId.value === match.source.citation_id) {
      selectedId.value = undefined;
      return;
    }
    selectedId.value = match.source.citation_id;
    const rect = el.getBoundingClientRect();
    position.value = {
      left: Math.max(12, Math.min(rect.left, window.innerWidth - 380)) + "px",
      top:
        Math.max(12, Math.min(rect.bottom + 8, window.innerHeight - 320)) +
        "px",
    };
  }
}
function closeOnOutside(e: Event) {
  if (!selected.value) return;
  const target = e.target as HTMLElement;
  if (!target.closest(".source-preview") && !target.closest("[data-cite]"))
    selectedId.value = undefined;
}
function closeOnEsc(e: KeyboardEvent) {
  if (e.key === "Escape") selectedId.value = undefined;
}
function detach() {
  document.removeEventListener("click", closeOnOutside);
  document.removeEventListener("keydown", closeOnEsc);
}
watch(selected, (value) => {
  detach();
  if (value) {
    document.addEventListener("click", closeOnOutside);
    document.addEventListener("keydown", closeOnEsc);
  }
});
onBeforeUnmount(() => {
  detach();
  clearTimeout(renderTimer);
  copyTimers.forEach(clearTimeout);
});
</script>
<template>
  <div class="markdown" v-html="rendered.html" @click="handleClick" />
  <aside v-if="selected" class="source-preview" :style="position">
    <button
      class="icon-button float-right"
      aria-label="关闭引用"
      @click="selectedId = undefined"
    >
      <Icon name="close" :size="15" />
    </button>
    <CitationHeading :source="selected.source" :number="selected.number" />
    <small v-if="!selected.source.wiki_slug && selected.source.section">{{ selected.source.section }}</small>
    <p>{{ selected.source.excerpt }}</p>
    <a
      v-if="selected.source.url && /^https?:\/\//.test(selected.source.url)"
      :href="selected.source.url"
      target="_blank"
      rel="noopener noreferrer"
      >打开来源 ↗</a
    ><button
      v-else
      class="text-button"
      @click="download(selected!.source.document_id, selected!.source.title).catch(notify)"
    >
      下载原文 ↗
    </button>
  </aside>
  <slot
    name="after"
    :citations="rendered.citations"
    :uncited-sources="rendered.uncitedSources"
  />
</template>
