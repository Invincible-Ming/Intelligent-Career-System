import { ref } from "vue";

/** True while a native file picker is front-most. Modals must not dismiss
    themselves from the Escape / backdrop events that follow a cancel. */
export const filePickerOpen = ref(false);
let cooldown: ReturnType<typeof setTimeout> | undefined;

export function beginFilePicker() {
  clearTimeout(cooldown);
  filePickerOpen.value = true;
}

export function finishFilePicker() {
  if (!filePickerOpen.value) return;
  clearTimeout(cooldown);
  // Some browsers dispatch dialog.cancel after the input's cancel or change.
  cooldown = setTimeout(() => {
    filePickerOpen.value = false;
  }, 400);
}

// Older engines may not fire <input type=file>.cancel. Returning focus to the
// window always means the native panel is gone, so clear the guard there too.
if (typeof window !== "undefined") {
  window.addEventListener("focus", finishFilePicker);
}
