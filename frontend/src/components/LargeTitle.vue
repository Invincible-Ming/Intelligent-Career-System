<script setup lang="ts">
/* Page heading block: eyebrow, title, description and an action slot.
   Deliberately not sticky — a full-width bar carrying a short title read as a
   slab cutting across the page, so it scrolls away with the content. */
defineProps<{
  title: string;
  eyebrow?: string;
  description?: string;
}>();
</script>

<template>
  <div class="large-title-root">
    <header class="page-heading">
      <div class="large-title-copy">
        <slot name="eyebrow">
          <span v-if="eyebrow" class="eyebrow">{{ eyebrow }}</span>
        </slot>
        <h1>{{ title }}</h1>
        <p v-if="description" class="muted">{{ description }}</p>
      </div>
      <div class="large-title-actions"><slot name="actions" /></div>
    </header>
    <slot />
  </div>
</template>

<style scoped>
.large-title-root {
  min-width: 0;
}

.large-title-copy {
  min-width: 0;
}

.large-title-actions {
  flex-shrink: 0;
}
</style>
