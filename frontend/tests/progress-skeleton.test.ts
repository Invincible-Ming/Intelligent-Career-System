// @vitest-environment jsdom
import { mount } from "@vue/test-utils";
import { expect, it } from "vitest";
import ProgressSkeleton from "../src/components/ProgressSkeleton.vue";

it("shows the SSE progress label and skeleton lines as a status region", () => {
  const w = mount(ProgressSkeleton, {
    props: { label: "正在检索知识库…" },
  });
  expect(w.get('[role="status"]').attributes("aria-label")).toBe(
    "正在检索知识库…",
  );
  expect(w.text()).toContain("正在检索知识库…");
  expect(w.findAll(".progress-skeleton-line")).toHaveLength(3);
  w.unmount();
});

it("falls back to a generic announcement when no progress event arrived", () => {
  const w = mount(ProgressSkeleton, { props: { lines: 2 } });
  expect(w.get('[role="status"]').attributes("aria-label")).toBe(
    "正在生成回答",
  );
  expect(w.find(".progress-skeleton-label").exists()).toBe(false);
  expect(w.findAll(".progress-skeleton-line")).toHaveLength(2);
  w.unmount();
});
