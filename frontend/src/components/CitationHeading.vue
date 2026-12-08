<script setup lang="ts">
import { RouterLink } from "vue-router";
import type { Source } from "../lib/types";

defineProps<{ source: Source; number?: number }>();
</script>

<template>
  <div class="citation-heading">
    <strong>{{ number ? `[${number}] ${source.title}` : source.title }}</strong>
    <small v-if="source.wiki_slug" class="citation-wiki">
      命中 Wiki ·
      <RouterLink :to="{ path: '/knowledge', query: { wiki: source.wiki_slug } }">
        {{ source.wiki_title || source.wiki_slug }}
      </RouterLink>
    </small>
  </div>
</template>

<style scoped>
.citation-heading { overflow-wrap: anywhere; }
.citation-wiki {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  margin-top: 6px;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid rgba(37, 99, 235, 0.22);
  background: rgba(37, 99, 235, 0.08);
  color: var(--text-secondary, var(--muted));
  font-size: 12px;
}
.citation-wiki a {
  color: var(--accent);
  font-weight: 500;
  text-decoration: none;
}
.citation-wiki a:hover {
  text-decoration: underline;
  text-underline-offset: 2px;
}
</style>
