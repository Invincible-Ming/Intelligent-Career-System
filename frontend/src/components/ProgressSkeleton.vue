<script setup lang="ts">
withDefaults(
  defineProps<{
    label?: string;
    lines?: number;
  }>(),
  { label: "", lines: 3 },
);
</script>

<template>
  <div class="progress-skeleton" role="status" :aria-label="label || '正在生成回答'">
    <p v-if="label" class="progress-skeleton-label">
      <span class="progress-skeleton-dot" aria-hidden="true" />{{ label }}
    </p>
    <div
      v-for="line in lines"
      :key="line"
      class="progress-skeleton-line"
      :class="`line-${line}`"
      aria-hidden="true"
    />
  </div>
</template>

<style scoped>
.progress-skeleton {
  display: grid;
  gap: 9px;
  max-width: 440px;
  padding: 4px 0 8px;
}

.progress-skeleton-label {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 0;
  font-size: 12.5px;
  color: var(--muted);
}

.progress-skeleton-dot {
  width: 7px;
  height: 7px;
  flex: none;
  border-radius: var(--radius-circle);
  corner-shape: round;
  background: var(--accent);
  animation: progress-pulse 1.2s var(--ease-in-out) infinite;
}

.progress-skeleton-line {
  height: 11px;
  border-radius: var(--radius-pill);
  corner-shape: round;
  background: linear-gradient(
    90deg,
    var(--subtle) 20%,
    var(--subtle-hover) 50%,
    var(--subtle) 80%
  );
  background-size: 200% 100%;
  animation: progress-shimmer 1.6s var(--ease-in-out) infinite;
}

.line-1 {
  width: 92%;
}
.line-2 {
  width: 76%;
}
.line-3 {
  width: 58%;
}

@keyframes progress-pulse {
  50% {
    opacity: 0.35;
  }
}

@keyframes progress-shimmer {
  to {
    background-position: -200% 0;
  }
}

@media (prefers-reduced-motion: reduce) {
  .progress-skeleton-dot,
  .progress-skeleton-line {
    animation: none;
  }
}
</style>
