// @vitest-environment jsdom
import { mount } from "@vue/test-utils";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { defineComponent, h, nextTick, ref } from "vue";
import Modal from "../src/components/Modal.vue";
import SearchSwitch from "../src/components/SearchSwitch.vue";
import SpringSegments from "../src/components/SpringSegments.vue";
import { installInteractionMotion } from "../src/lib/interaction_motion";
import { createMotion } from "../src/lib/motion";

let time: number;
let sequence: number;
let reduced: { matches: boolean };
const frames = new Map<number, FrameRequestCallback>();

beforeEach(() => {
  time = sequence = 0;
  reduced = { matches: false };
  vi.spyOn(performance, "now").mockImplementation(() => time);
  vi.stubGlobal("matchMedia", () => reduced);
  vi.stubGlobal("requestAnimationFrame", (callback: FrameRequestCallback) => {
    frames.set(++sequence, callback);
    return sequence;
  });
  vi.stubGlobal("cancelAnimationFrame", (id: number) => frames.delete(id));
});
afterEach(() => {
  frames.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function advance(ms = 16) {
  time += ms;
  for (const [id, callback] of [...frames]) {
    if (frames.delete(id)) callback(time);
  }
}

it("moves from rest and retains position and velocity when interrupted or redirected", () => {
  const motion = createMotion(0, () => {});
  motion.springTo(100);
  expect(motion.state).toEqual({ position: 0, velocity: 0 });
  advance();
  const first = { ...motion.state };
  expect(first.position).toBeGreaterThan(0);
  expect(first.position).toBeLessThan(100);
  expect(first.velocity).toBeGreaterThan(0);
  motion.pause();
  advance();
  expect(motion.state).toEqual(first);
  motion.springTo(-100);
  expect(motion.state).toEqual(first);
  advance(1);
  expect(motion.state.position).toBeGreaterThan(first.position);
  for (let i = 0; i < 160; i++) advance();
  expect(motion.state).toEqual({ position: -100, velocity: 0 });
  expect(frames.size).toBe(0);
});

it("substeps late frames, and uses bounce to control overshoot", () => {
  const critical = createMotion(0, () => {}, { duration: 0.15, bounce: 0 });
  const bouncy = createMotion(0, () => {}, { duration: 0.15, bounce: 0.3 });
  critical.springTo(100);
  bouncy.springTo(100);
  advance(1200);
  let peak = bouncy.state.position;
  for (let i = 0; i < 60; i++) {
    advance(8);
    expect(critical.state.position).toBeLessThanOrEqual(100);
    peak = Math.max(peak, bouncy.state.position);
  }
  expect(peak).toBeGreaterThan(100.5);
  expect(critical.state.position).toBeCloseTo(100);
  expect(bouncy.state.position).toBeCloseTo(100);
});

it("coasts from the dragged position and speed and stops at a boundary without rebounding", () => {
  const motion = createMotion(0, () => {});
  motion.beginDrag(0);
  motion.dragTo(20, 0.03);
  motion.endDrag(0.03);
  const released = { ...motion.state };
  motion.coast({ min: 0, max: 42 });
  expect(motion.state).toEqual(released);
  advance();
  expect(motion.state.position).toBeGreaterThan(released.position);
  expect(motion.state.velocity).toBeLessThan(released.velocity);
  for (let i = 0; i < 60; i++) advance();
  expect(motion.state).toEqual({ position: 42, velocity: 0 });
  expect(frames.size).toBe(0);
});

it("settles immediately when reduced motion is requested", () => {
  const motion = createMotion(0, () => {});
  motion.springTo(70);
  advance();
  reduced.matches = true;
  advance();
  expect(motion.state).toEqual({ position: 70, velocity: 0 });
  expect(frames.size).toBe(0);
});

it("slides and resizes one selection indicator through rapid tab reversals", async () => {
  vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockImplementation(
    function (this: HTMLElement) {
      return Number(this.dataset.width);
    },
  );
  vi.spyOn(HTMLElement.prototype, "offsetLeft", "get").mockImplementation(
    function (this: HTMLElement) {
      return Number(this.dataset.left);
    },
  );
  const selected = ref("first");
  const wrapper = mount(
    defineComponent(
      () => () =>
        h(
          SpringSegments,
          { selection: selected.value },
          {
            default: () =>
              ["first", "second"].map((id, index) =>
                h(
                  "button",
                  {
                    "data-left": [4, 84][index],
                    "data-width": [76, 112][index],
                    class: { active: selected.value === id },
                    onClick: () => (selected.value = id),
                  },
                  id,
                ),
              ),
          },
        ),
    ),
  );
  try {
    const indicator = wrapper.get<HTMLElement>(".segment-indicator").element;
    expect([indicator.style.translate, indicator.style.width]).toEqual([
      "4px",
      "76px",
    ]);
    const [first, second] = wrapper.findAll("button");
    await second.trigger("click");
    advance(32);
    const moving = parseFloat(indicator.style.translate);
    expect(moving).toBeGreaterThan(4);
    expect(moving).toBeLessThan(84);
    expect(parseFloat(indicator.style.width)).toBeGreaterThan(76);
    await first.trigger("click");
    expect(parseFloat(indicator.style.translate)).toBe(moving);
    advance(1);
    expect(parseFloat(indicator.style.translate)).toBeGreaterThan(moving);
    for (let i = 0; i < 100; i++) advance();
    expect([indicator.style.translate, indicator.style.width]).toEqual([
      "4px",
      "76px",
    ]);
  } finally {
    wrapper.unmount();
  }
});

it("provides spring press feedback on a fast tap of a link styled as a button", () => {
  const stop = installInteractionMotion();
  const link = document.createElement("a");
  link.href = "#";
  link.className = "button";
  document.body.append(link);
  try {
    for (const type of ["pointerdown", "pointerup"]) {
      const event = new MouseEvent(type, { bubbles: true, button: 0 });
      Object.defineProperty(event, "pointerId", { value: 1 });
      link.dispatchEvent(event);
    }
    advance(16);
    const scale = Number(link.style.getPropertyValue("--button-scale"));
    expect(scale).toBeGreaterThan(0.975);
    expect(scale).toBeLessThan(1);
    for (let i = 0; i < 100; i++) advance();
    expect(link.style.getPropertyValue("--button-scale")).toBe("");
  } finally {
    stop();
    link.remove();
  }
});

it("reverses the same dialog during dismissal and keeps its content until it closes", async () => {
  const proto = HTMLDialogElement.prototype;
  const descriptors = Object.getOwnPropertyDescriptors(proto);
  Object.defineProperties(proto, {
    showModal: {
      configurable: true,
      value(this: HTMLDialogElement) {
        this.open = true;
      },
    },
    close: {
      configurable: true,
      value(this: HTMLDialogElement) {
        this.open = false;
      },
    },
  });
  const wrapper = mount(Modal, {
    props: { open: false, title: "", payload: "" },
    slots: { default: ({ payload }) => String(payload) },
    attachTo: document.body,
    global: { stubs: { Icon: true } },
  });
  try {
    const dialog = document.querySelector("dialog")!;
    await wrapper.setProps({
      open: true,
      title: "结果",
      payload: "已完成的报告",
    });
    expect(dialog.open).toBe(true);
    const backdropOpacity = () =>
      Number(dialog.style.getPropertyValue("--modal-backdrop-opacity"));
    expect(backdropOpacity()).toBe(1);
    for (let i = 0; i < 15; i++) advance();
    await wrapper.setProps({ open: false, title: "", payload: "" });
    for (let i = 0; i < 8; i++) advance();
    expect(dialog.open).toBe(true);
    const fadingBackdrop = backdropOpacity();
    expect(fadingBackdrop).toBeGreaterThan(0);
    expect(fadingBackdrop).toBeLessThan(1 / 3);
    expect(dialog.textContent).toContain("已完成的报告");
    const progress = dialog.style.getPropertyValue("--modal-progress");
    await wrapper.setProps({
      open: true,
      title: "结果",
      payload: "已完成的报告",
    });
    expect(document.querySelector("dialog")).toBe(dialog);
    expect(dialog.style.getPropertyValue("--modal-progress")).toBe(progress);
    expect(backdropOpacity()).toBe(fadingBackdrop);
    for (let i = 0; i < 90; i++) advance();
    expect(dialog.style.getPropertyValue("--modal-progress")).toBe("1");
    expect(backdropOpacity()).toBe(1);
    await wrapper.setProps({ open: false });
    for (let i = 0; i < 90; i++) advance();
    expect(dialog.open).toBe(false);
  } finally {
    wrapper.unmount();
    for (const key of ["showModal", "close"]) {
      if (descriptors[key]) Object.defineProperty(proto, key, descriptors[key]);
      else Reflect.deleteProperty(proto, key);
    }
  }
});

it("keeps modal-wide class throughout dismissal until the closing animation finishes", async () => {
  const proto = HTMLDialogElement.prototype;
  const descriptors = Object.getOwnPropertyDescriptors(proto);
  Object.defineProperties(proto, {
    showModal: {
      configurable: true,
      value(this: HTMLDialogElement) {
        this.open = true;
      },
    },
    close: {
      configurable: true,
      value(this: HTMLDialogElement) {
        this.open = false;
      },
    },
  });
  const wrapper = mount(Modal, {
    props: { open: false, title: "", wide: false, payload: "" },
    slots: { default: ({ payload }) => String(payload ?? "") },
    attachTo: document.body,
    global: { stubs: { Icon: true } },
  });
  try {
    const dialog = document.querySelector("dialog")!;
    await wrapper.setProps({
      open: true,
      title: "简历.pdf",
      wide: true,
      payload: "PDF",
    });
    expect(dialog.open).toBe(true);
    expect(dialog.classList.contains("modal-wide")).toBe(true);
    for (let i = 0; i < 15; i++) advance();

    await wrapper.setProps({
      open: false,
      title: "",
      wide: false,
      payload: undefined,
    });
    for (let i = 0; i < 8; i++) advance();
    await nextTick();
    expect(dialog.open).toBe(true);
    expect(dialog.classList.contains("modal-wide")).toBe(true);

    for (let i = 0; i < 90; i++) advance();
    await nextTick();
    expect(dialog.open).toBe(false);
    expect(dialog.classList.contains("modal-wide")).toBe(false);
  } finally {
    wrapper.unmount();
    for (const key of ["showModal", "close"]) {
      if (descriptors[key]) Object.defineProperty(proto, key, descriptors[key]);
      else Reflect.deleteProperty(proto, key);
    }
  }
});

it("lets the networking switch drag and keeps the release click from toggling it twice", async () => {
  const wrapper = mount(SearchSwitch, {
    props: {
      modelValue: false,
      "onUpdate:modelValue": (value) =>
        void wrapper.setProps({ modelValue: value }),
    },
  });
  const track = wrapper.get(".toggle-dot");
  const knob = wrapper.get<HTMLElement>(".toggle-knob").element;
  await track.trigger("pointerdown", { pointerId: 1, clientX: 12, button: 0 });
  advance(25);
  await track.trigger("pointermove", { pointerId: 1, clientX: 19 });
  expect(knob.style.translate).toBe("7px");
  await track.trigger("pointerup", { pointerId: 1 });
  track.element.dispatchEvent(
    new MouseEvent("click", { bubbles: true, detail: 1 }),
  );
  await nextTick();
  expect(wrapper.attributes("aria-pressed")).toBe("true");
  for (let i = 0; i < 80; i++) advance();
  expect(knob.style.translate).toBe("9px");
  await wrapper.trigger("click");
  expect(wrapper.attributes("aria-pressed")).toBe("false");
  expect(knob.style.translate).toBe("9px");
  advance();
  expect(parseFloat(knob.style.translate)).toBeLessThan(9);
  wrapper.unmount();
});
