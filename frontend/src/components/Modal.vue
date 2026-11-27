<script setup lang="ts" generic="T = unknown">
import { onBeforeUnmount, ref, shallowRef, watch, watchPostEffect } from "vue";
import { createMotion } from "../lib/motion";
import Icon from "./Icon.vue";
import { filePickerOpen } from "../composables/filePicker";
import { attachModalNoticeHost, detachModalNoticeHost } from "../composables/modalNotices";
const props = defineProps<{
  open: boolean;
  title: string;
  wide?: boolean;
  keepOnBackdrop?: boolean;
  payload?: T;
}>();
defineSlots<{ default(props: { payload: T | undefined }): unknown }>();
const emit = defineEmits<{ close: [] }>();
const dialog = ref<HTMLDialogElement>();
const noticeHost = ref<HTMLElement>();
const shown = ref(false);
const title = ref(props.title);
const wide = ref(Boolean(props.wide));
const payload = shallowRef(props.payload);
let backdropMotion: ReturnType<typeof createMotion> | undefined;
/* Remember what opened the dialog so focus returns there on close. Native
   <dialog> traps focus while open but restoring it is not reliable across
   Teleport, so the target is stored explicitly. */
let returnFocus: HTMLElement | null = null;
watch(
  () => [props.open, props.title, props.wide, props.payload] as const,
  ([open, nextTitle, nextWide, nextPayload]) => {
    if (open) {
      title.value = nextTitle;
      wide.value = Boolean(nextWide);
      payload.value = nextPayload;
    }
  },
);

function paint(position: number) {
  dialog.value?.style.setProperty("--modal-progress", String(position));
}
const motion = createMotion(0, ({ position }) => paint(position), {
  restDistance: 0.003,
  restSpeed: 0.025,
  onRest() {
    if (!props.open) {
      backdropMotion?.pause();
      dialog.value?.close();
      if (noticeHost.value) detachModalNoticeHost(noticeHost.value);
      shown.value = false;
      wide.value = Boolean(props.wide);
      payload.value = undefined;
      returnFocus?.focus({ preventScroll: true });
      returnFocus = null;
    }
  },
});

watchPostEffect(() => {
  const el = dialog.value;
  if (!el) return;
  if (props.open) {
    if (!el.open) {
      const active = document.activeElement;
      if (active instanceof HTMLElement && active !== document.body)
        returnFocus = active;
      paint(motion.state.position);
      el.style.setProperty("--modal-backdrop-opacity", "1");
      backdropMotion = createMotion(
        1,
        ({ position }) => {
          el.style.setProperty("--modal-backdrop-opacity", String(position));
        },
        { duration: 0.2, bounce: 0, restDistance: 0.008, restSpeed: 0.1 },
      );
      shown.value = true;
      el.showModal();
      if (noticeHost.value) attachModalNoticeHost(noticeHost.value);
    }
    backdropMotion?.springTo(1);
    motion.springTo(1);
  } else if (el.open) {
    backdropMotion?.springTo(0);
    motion.springTo(0);
  }
});

function dismiss() {
  if (props.open) emit("close");
}

function dismissFromBrowser() {
  // A native file picker may hand Escape / a trailing click back to the
  // dialog when the user cancels — that must not close the whole modal.
  if (filePickerOpen.value) return;
  dismiss();
}
onBeforeUnmount(() => {
  motion.pause();
  backdropMotion?.pause();
  if (noticeHost.value) detachModalNoticeHost(noticeHost.value);
  if (dialog.value?.open) dialog.value.close();
});
</script>
<template>
  <Teleport to="body"
    ><dialog
      ref="dialog"
      :class="{ 'modal-wide': wide }"
      :aria-label="title"
      @cancel.prevent="dismissFromBrowser"
      @mousedown.self="!keepOnBackdrop && dismissFromBrowser()"
    >
      <template v-if="shown || open">
        <header :inert="!open">
          <h2>{{ title }}</h2>
          <button class="icon-button" aria-label="关闭" @click="dismiss">
            <Icon name="close" />
          </button>
        </header>
      </template>
      <div ref="noticeHost" class="modal-notice-host"></div>
      <template v-if="shown || open">
        <div class="modal-body" :inert="!open">
          <slot :payload="payload" />
        </div>
      </template></dialog
  ></Teleport>
</template>
