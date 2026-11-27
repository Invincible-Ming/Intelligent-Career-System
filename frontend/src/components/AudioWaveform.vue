<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from "vue";
import { createMotion } from "../lib/motion";

const props = defineProps<{ level: number }>();
const wave = ref<HTMLElement>();
const motion = createMotion(
  0,
  ({ position }) => {
    wave.value?.style.setProperty(
      "--audio-level",
      String(Math.max(0, position)),
    );
  },
  { duration: 0.18, bounce: 0, restDistance: 0.001, restSpeed: 0.02 },
);
watch(
  () => [wave.value, props.level] as const,
  ([element, level]) => {
    if (element) motion.springTo(level);
  },
  { flush: "post" },
);
onBeforeUnmount(motion.pause);
</script>

<template>
  <div ref="wave" class="waveform" aria-hidden="true">
    <i
      v-for="n in 12"
      :key="n"
      :style="{ '--bar-amplitude': (34 - Math.abs(n - 6) * 3) / 6 }"
    />
  </div>
</template>
