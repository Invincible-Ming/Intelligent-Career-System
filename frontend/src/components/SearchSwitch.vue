<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from "vue";
import { createMotion } from "../lib/motion";
import Icon from "./Icon.vue";

const enabled = defineModel<boolean>({ required: true });
const knob = ref<HTMLElement>();
const travel = 9;
const target = () => (enabled.value ? travel : 0);
function paint(position: number) {
  if (knob.value)
    knob.value.style.translate =
      Math.max(-1.5, Math.min(travel + 1.5, position)) + "px";
}
const motion = createMotion(target(), ({ position }) => paint(position), {
  duration: 0.34,
  restDistance: 0.04,
  restSpeed: 0.4,
});
let gesture:
  | {
      id: number;
      x: number;
      position: number;
      startedAt: number;
      dragging: boolean;
    }
  | undefined;
let suppressPointerClick = false;

watch(enabled, () => {
  if (!gesture?.dragging) motion.springTo(target());
});
onMounted(() => paint(motion.state.position));
onBeforeUnmount(motion.pause);

function start(event: PointerEvent) {
  if (gesture || event.button !== 0 || event.isPrimary === false) return;
  const track = event.currentTarget as HTMLElement;
  track.setPointerCapture?.(event.pointerId);
  gesture = {
    id: event.pointerId,
    x: event.clientX,
    position: motion.state.position,
    startedAt: event.timeStamp / 1000,
    dragging: false,
  };
}

function move(event: PointerEvent) {
  if (gesture?.id !== event.pointerId) return;
  const dx = event.clientX - gesture.x;
  if (!gesture.dragging) {
    if (Math.abs(dx) < 3) return;
    gesture.dragging = true;
    motion.beginDrag(gesture.startedAt);
    gesture.position = motion.state.position;
  }
  motion.dragTo(
    Math.max(0, Math.min(travel, gesture.position + dx)),
    event.timeStamp / 1000,
  );
}

function finish(event: PointerEvent, cancelled = false) {
  if (gesture?.id !== event.pointerId) return;
  const { dragging } = gesture;
  gesture = undefined;
  if (!dragging) return;
  motion.endDrag(event.timeStamp / 1000);
  let destination = target();
  if (!cancelled) {
    suppressPointerClick = true;
    const { position, velocity } = motion.state;
    const next = position + velocity * 0.035 >= travel / 2;
    enabled.value = next;
    destination = next ? travel : 0;
  }
  motion.springTo(destination);
}

function toggle(event: MouseEvent) {
  if (event.detail !== 0 && suppressPointerClick) {
    suppressPointerClick = false;
    return;
  }
  enabled.value = !enabled.value;
}
</script>

<template>
  <button
    type="button"
    class="web-switch"
    :class="{ on: enabled }"
    :aria-pressed="enabled"
    @pointerdown="suppressPointerClick = false"
    @click="toggle"
  >
    <Icon name="globe" :size="16" />联网搜索
    <span
      class="toggle-dot"
      aria-hidden="true"
      @pointerdown="start"
      @pointermove="move"
      @pointerup="finish($event)"
      @pointercancel="finish($event, true)"
      @lostpointercapture="finish($event, true)"
      ><span ref="knob" class="toggle-knob"
    /></span>
  </button>
</template>
