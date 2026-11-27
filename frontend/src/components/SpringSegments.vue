<script setup lang="ts">
import { onBeforeUnmount, ref, watchPostEffect } from "vue";
import { createMotion } from "../lib/motion";

const props = defineProps<{ selection: string; as?: "nav" | "div" }>();
const group = ref<HTMLElement>();
const indicator = ref<HTMLElement>();
let x: ReturnType<typeof createMotion> | undefined;
let width: ReturnType<typeof createMotion> | undefined;

function followSelection() {
  const container = group.value;
  const pill = indicator.value;
  const active = container?.querySelector<HTMLElement>(":scope > .active");
  // Offset measurements are independent of a pressed control's visual scale.
  if (!container || !pill || !active?.offsetWidth) return;
  const left = active.offsetLeft;
  const targetWidth = active.offsetWidth;
  if (!x || !width) {
    pill.style.translate = left + "px";
    pill.style.width = targetWidth + "px";
    x = createMotion(left, ({ position }) => {
      pill.style.translate = position + "px";
    });
    width = createMotion(targetWidth, ({ position }) => {
      pill.style.width = Math.max(0, position) + "px";
    });
    container.dataset.motion = "ready";
  } else {
    x.springTo(left);
    width.springTo(targetWidth);
  }
}

watchPostEffect(() => {
  if (props.selection) followSelection();
});
watchPostEffect((onCleanup) => {
  const container = group.value;
  if (!container || !globalThis.ResizeObserver) return;
  const observer = new ResizeObserver(followSelection);
  observer.observe(container);
  // Breakpoint and font changes can resize an item without resizing its group.
  for (const item of container.children)
    if (item !== indicator.value) observer.observe(item);
  onCleanup(() => observer.disconnect());
});
onBeforeUnmount(() => {
  x?.pause();
  width?.pause();
});
</script>

<template>
  <component :is="as ?? 'div'" ref="group" class="spring-segments">
    <span ref="indicator" class="segment-indicator" aria-hidden="true" />
    <slot />
  </component>
</template>
