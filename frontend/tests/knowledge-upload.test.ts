// @vitest-environment jsdom
import { beforeEach, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
vi.mock("../src/composables/session", () => ({
  session: { user: { id: "demo", is_admin: false }, options: {} },
  notify: vi.fn(),
}));
vi.mock("../src/lib/api", () => ({
  api: vi.fn(),
  qs: () => "",
  download: vi.fn(),
  request: vi.fn(),
}));
import { api } from "../src/lib/api";
import KnowledgeView from "../src/views/KnowledgeView.vue";
const doc = {
  id: "jd-1",
  filename: "岗位.md",
  document_type: "job_description",
  status: "ready",
  chunk_count: 1,
};
beforeEach(() => {
  vi.mocked(api)
    .mockReset()
    .mockImplementation(async (path) =>
      path.endsWith("/text")
        ? { content: "已有岗位职责" }
        : { items: [doc], page: 1, pages: 1, total: 1 },
    );
});
function page() {
  return mount(KnowledgeView, {
    global: {
      stubs: {
        Modal: {
          props: ["title", "open", "payload"],
          emits: ["close"],
          template:
            '<section v-if="open" role="dialog"><h2>{{title}}</h2><button @click="$emit(\'close\')">关闭</button><slot :payload="payload" /></section>',
        },
        Markdown: true,
      },
    },
  });
}
function button(w: ReturnType<typeof page>, label: string) {
  return w.findAll("button").find((b) => b.text() === label)!;
}
it("previews pasted text before saving and refreshes the preview when its type changes", async () => {
  vi.mocked(api).mockImplementation(async (path, _method, body) => {
    if (path === "/documents/paste/preview") {
      const draft = body as { content: string; document_type: string | null };
      return {
        document_type: draft.document_type ?? "job_description",
        filename: "算法工程师.md",
        chunks: [{ section_title: "岗位职责", content: draft.content }],
      };
    }
    return { items: [doc], page: 1, pages: 1, total: 1 };
  });
  const w = page();
  await flushPromises();
  expect(button(w, "粘贴文字")).toBeUndefined();
  await button(w, "上传文件").trigger("click");
  await button(w, "粘贴文字").trigger("click");
  const save = button(w, "保存到我的资料");
  expect(save.element.disabled).toBe(true);
  await w.get("textarea").setValue("负责 Agent 开发，熟悉 Python 和 RAG。");
  expect(save.element.disabled).toBe(true);
  await vi.waitFor(() =>
    expect(w.get(".paste-chunks").text()).toContain("负责 Agent 开发"),
  );
  const type = w.get("#upload-paste-panel .choice-field");
  expect(type.text()).toContain("自动识别 · 岗位描述");
  // Four document types now render as a dropdown instead of radio pills.
  await type.get("select").setValue("knowledge");
  expect(save.element.disabled).toBe(true);
  await vi.waitFor(() => expect(save.element.disabled).toBe(false));
  expect(w.text()).not.toContain("公司名称");
  await w.get("#upload-paste-panel").trigger("submit");
  await flushPromises();
  expect(api).toHaveBeenCalledWith("/documents/paste", "POST", {
    content: "负责 Agent 开发，熟悉 Python 和 RAG。",
    document_type: "knowledge",
    title: "",
    company_name: "",
    job_title: "",
  });
  expect(w.find('[role="dialog"]').exists()).toBe(false);
  w.unmount();
});
it("keeps editing on the versioned endpoint and clears that context for a new upload", async () => {
  const w = page();
  await flushPromises();
  await button(w, "编辑新版本").trigger("click");
  await flushPromises();
  expect(w.get("textarea").element.value).toBe("已有岗位职责");
  await w.get("#upload-paste-panel").trigger("submit");
  await flushPromises();
  expect(api).toHaveBeenCalledWith("/documents/jd-1/content", "PUT", {
    content: "已有岗位职责",
    company_name: "",
    job_title: "",
  });
  await button(w, "编辑新版本").trigger("click");
  await flushPromises();
  await button(w, "关闭").trigger("click");
  await button(w, "上传文件").trigger("click");
  await button(w, "粘贴文字").trigger("click");
  expect(w.get("textarea").element.value).toBe("");
  expect(button(w, "另存为新版本")).toBeUndefined();
  w.unmount();
});

it("keeps the selection when the picker is canceled and removes individual files", async () => {
  const w = page();
  await button(w, "上传文件").trigger("click");
  const input = w.get<HTMLInputElement>('input[type="file"]');
  const first = new File(["1"], "first.txt");
  const second = new File(["2"], "second.txt");
  Object.defineProperty(input.element, "files", { configurable: true, value: [first, second] });
  await input.trigger("change");
  await input.trigger("cancel");
  expect(w.get(".selected-upload-files").text()).toContain("first.txt");
  await w.get('[aria-label="移除 first.txt"]').trigger("click");
  expect(w.get(".selected-upload-files").text()).toBe("second.txt");
  await w.get("#upload-file-panel").trigger("submit");
  await flushPromises();
  const uploads = vi.mocked(api).mock.calls.filter(([path]) => path === "/documents/upload");
  expect(uploads).toHaveLength(1);
  expect(((uploads[0]![2] as FormData).get("file") as File).name).toBe("second.txt");
  w.unmount();
});

it("offers confirmed deletion for uploaded documents that are still processing", async () => {
  const pending = { ...doc, status: "processing" };
  vi.mocked(api).mockImplementation(async (_path, method) =>
    method === "DELETE" ? { message: "文件已移除" }
      : { items: [pending], page: 1, pages: 1, total: 1 },
  );
  const w = page();
  await flushPromises();
  await w.get('[aria-label="删除 岗位.md"]').trigger("click");
  expect(w.get('[role="dialog"]').text()).toContain("删除资料");
  await button(w, "取消").trigger("click");
  expect(api).not.toHaveBeenCalledWith("/documents/jd-1", "DELETE");
  await w.get('[aria-label="删除 岗位.md"]').trigger("click");
  await button(w, "确认删除").trigger("click");
  await flushPromises();
  expect(api).toHaveBeenCalledWith("/documents/jd-1", "DELETE");
  w.unmount();
});
