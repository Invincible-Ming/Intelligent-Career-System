<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { createMotion } from '../lib/motion'

const props = withDefaults(
  defineProps<{ value: number; max?: number }>(),
  { max: 100 },
)

const el = ref<HTMLProgressElement>()
let started = false
let observer: IntersectionObserver | undefined

const motion = createMotion(
  0,
  ({ position }) => {
    if (el.value) el.value.value = Math.max(0, Math.min(props.max, position))
  },
  { duration: 0.72, bounce: 0.22 },
)

function start() {
  if (started) return
  started = true
  motion.springTo(props.value)
}

onMounted(() => {
  if (!el.value) return
  if ('IntersectionObserver' in globalThis) {
    observer = new IntersectionObserver(
      (entries) => {
        if (entries[0]?.isIntersecting) {
          start()
          observer?.disconnect()
        }
      },
      { threshold: 0.3 },
    )
    observer.observe(el.value)
  } else {
    start()
  }
})

watch(
  () => props.value,
  (v) => {
    if (started) motion.springTo(v)
  },
)

onBeforeUnmount(() => {
  observer?.disconnect()
  motion.pause()
})
</script>

<template>
  <progress ref="el" :max="max" :value="0" />
</template>
