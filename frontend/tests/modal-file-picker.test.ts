// @vitest-environment jsdom
import { mount } from "@vue/test-utils";
import { expect, it, vi } from "vitest";
import Modal from "../src/components/Modal.vue";
import { beginFilePicker, finishFilePicker } from "../src/composables/filePicker";
import { activeModalNoticeHost } from "../src/composables/modalNotices";

it("keeps the upload dialog above the page after native picker cancellation", async () => {
  vi.useFakeTimers();
  const show = Object.getOwnPropertyDescriptor(HTMLDialogElement.prototype, "showModal");
  const close = Object.getOwnPropertyDescriptor(HTMLDialogElement.prototype, "close");
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", {
    configurable: true, value(this: HTMLDialogElement) { this.open = true; },
  });
  Object.defineProperty(HTMLDialogElement.prototype, "close", {
    configurable: true, value(this: HTMLDialogElement) { this.open = false; },
  });
  const wrapper = mount(Modal, { props: { open: true, title: "上传资料", keepOnBackdrop: true } });
  try {
    const dialog = document.querySelector<HTMLDialogElement>('dialog[aria-label="上传资料"]')!;
    expect(dialog.contains(activeModalNoticeHost.value!)).toBe(true);
    beginFilePicker();
    finishFilePicker();
    dialog.dispatchEvent(new Event("cancel", { cancelable: true }));
    dialog.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
    expect(wrapper.emitted("close")).toBeUndefined();
    vi.advanceTimersByTime(400);
    dialog.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
    expect(wrapper.emitted("close")).toBeUndefined();
    dialog.dispatchEvent(new Event("cancel", { cancelable: true }));
    expect(wrapper.emitted("close")).toHaveLength(1);
  } finally {
    wrapper.unmount();
    if (show) Object.defineProperty(HTMLDialogElement.prototype, "showModal", show);
    else Reflect.deleteProperty(HTMLDialogElement.prototype, "showModal");
    if (close) Object.defineProperty(HTMLDialogElement.prototype, "close", close);
    else Reflect.deleteProperty(HTMLDialogElement.prototype, "close");
    vi.useRealTimers();
  }
  expect(activeModalNoticeHost.value).toBeUndefined();
});
