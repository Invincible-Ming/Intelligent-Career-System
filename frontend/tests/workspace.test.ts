// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
vi.mock("../src/lib/api", () => ({
  api: vi.fn(async () => ({})),
  downloadResource: vi.fn(async () => {}),
}));
vi.mock("../src/composables/session", () => ({ notify: vi.fn() }));
import { api, downloadResource } from "../src/lib/api";
import WorkspaceFiles from "../src/components/WorkspaceFiles.vue";
afterEach(() => vi.clearAllMocks());
it("queues file export explicitly without regenerating the paid task", async () => {
  const w = mount(WorkspaceFiles, {
    props: {
      executionId: "run:123",
      runStatus: "completed",
      workspace: { enabled: true, status: "not_created", files: [] },
    },
  });
  await w.get("button").trigger("click");
  await flushPromises();
  expect(api).toHaveBeenCalledExactlyOnceWith(
    "/executions/run%3A123/workspace",
    "POST",
  );
  expect(w.emitted("refresh")).toHaveLength(1);
  w.unmount();
});
it("downloads owned artifacts and identifies older exports while a new generation is pending", async () => {
  const w = mount(WorkspaceFiles, {
    props: {
      executionId: "run:123",
      runStatus: "completed",
      workspace: {
        enabled: true,
        status: "queued",
        ready_generation: 1,
        generation: 2,
        files: [{ id: "owned", path: "reports/report.md", size: 1024 }],
      },
    },
  });
  expect(w.text()).toContain("上次导出的文件");
  expect(w.text()).toContain("1.0 KB");
  await w.get("button").trigger("click");
  await flushPromises();
  expect(downloadResource).toHaveBeenCalledWith(
    "/executions/run%3A123/workspace/files/owned",
    "report.md",
  );
  expect(api).not.toHaveBeenCalled();
  w.unmount();
});
it("keeps export failures separate from report generation", () => {
  const w = mount(WorkspaceFiles, {
    props: {
      executionId: "run:123",
      runStatus: "failed",
      workspace: { enabled: true, status: "failed", files: [] },
    },
  });
  expect(w.text()).toContain("已保存的报告不受影响");
  expect(w.find("button").exists()).toBe(false);
  w.unmount();
});
it("requests rich Word/PDF bundle explicitly and labels Word/PDF files", async () => {
  const w = mount(WorkspaceFiles, {
    props: {
      executionId: "run:123",
      runStatus: "completed",
      workspace: {
        enabled: true,
        status: "ready",
        bundle: "core",
        generation: 1,
        ready_generation: 1,
        files: [{ id: "md-1", path: "reports/report.md", size: 2048 }],
      },
    },
  });
  const btn = w.findAll("button").find((b) => b.text().includes("Word / PDF"));
  expect(btn).toBeTruthy();
  await btn!.trigger("click");
  await flushPromises();
  expect(api).toHaveBeenCalledExactlyOnceWith(
    "/executions/run%3A123/workspace",
    "POST",
    { bundle: "rich" },
  );
  w.unmount();
});
