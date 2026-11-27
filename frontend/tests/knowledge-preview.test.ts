// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";

vi.mock("../src/composables/session", () => ({
  session: { user: { id: "u1", is_admin: false }, options: {} },
  notify: vi.fn(),
}));
vi.mock("../src/lib/api", () => ({
  api: vi.fn(),
  qs: () => "",
  download: vi.fn(async () => {}),
  request: vi.fn(),
}));

import { api, download, request } from "../src/lib/api";
import KnowledgeView from "../src/views/KnowledgeView.vue";

const pdfDoc = {
  id: "pdf-1",
  filename: "余振铭的agent开发简历.pdf",
  document_type: "resume",
  status: "ready",
  chunk_count: 4,
};

const mdDoc = {
  id: "md-1",
  filename: "岗位要求.md",
  document_type: "job_description",
  status: "ready",
  chunk_count: 2,
};

let wrapper: ReturnType<typeof mount> | undefined;
let objectUrls: string[] = [];
let createObjectURLMock: ReturnType<typeof vi.fn>;
let revokeObjectURLMock: ReturnType<typeof vi.fn>;
const origCreateObjectURL = URL.createObjectURL;
const origRevokeObjectURL = URL.revokeObjectURL;

function mountKnowledge(items = [pdfDoc, mdDoc]) {
  vi.mocked(api).mockImplementation(async (path) => {
    if (path.endsWith("/text")) {
      return {
        id: path.split("/")[2],
        filename: path.includes("pdf-1") ? pdfDoc.filename : mdDoc.filename,
        content: path.includes("pdf-1") ? "解析出的简历纯文本" : "# 岗位描述\n负责 Agent 开发",
        truncated: path.includes("pdf-1"),
      };
    }
    return { items, page: 1, pages: 1, total: items.length };
  });
  wrapper = mount(KnowledgeView, {
    global: {
      stubs: {
        Modal: {
          props: ["title", "open", "wide", "payload"],
          emits: ["close"],
          template:
            '<section v-if="open" role="dialog" :data-wide="String(Boolean(wide))"><h2>{{ title }}</h2><button type="button" @click="$emit(\'close\')">关闭</button><slot :payload="payload" /></section>',
        },
        Markdown: {
          props: ["text"],
          template: '<div class="markdown-stub">{{ text }}</div>',
        },
      },
    },
  });
  return wrapper;
}

function findButton(w: ReturnType<typeof mount>, label: string) {
  return w.findAll("button").find((b) => b.text().trim() === label);
}

beforeEach(() => {
  objectUrls = [];
  let seq = 0;
  createObjectURLMock = vi.fn(() => {
    const url = `blob:http://localhost/pdf-${++seq}`;
    objectUrls.push(url);
    return url;
  });
  revokeObjectURLMock = vi.fn();
  Object.defineProperty(URL, "createObjectURL", {
    configurable: true,
    value: createObjectURLMock,
  });
  Object.defineProperty(URL, "revokeObjectURL", {
    configurable: true,
    value: revokeObjectURLMock,
  });
  vi.mocked(api).mockReset();
  vi.mocked(request).mockReset();
  vi.mocked(download).mockClear();
});

afterEach(() => {
  wrapper?.unmount();
  wrapper = undefined;
  Object.defineProperty(URL, "createObjectURL", {
    configurable: true,
    value: origCreateObjectURL,
  });
  Object.defineProperty(URL, "revokeObjectURL", {
    configurable: true,
    value: origRevokeObjectURL,
  });
});

it("renders original formatted PDF inside a wide iframe viewer and lazy-loads parsed text on switch", async () => {
  vi.mocked(request).mockResolvedValue(
    new Response("%PDF-1.4 resume bytes", {
      status: 200,
      headers: { "Content-Type": "application/pdf" },
    }),
  );
  const w = mountKnowledge([pdfDoc]);
  await flushPromises();

  await findButton(w, "预览内容")!.trigger("click");
  await flushPromises();

  expect(request).toHaveBeenCalledWith("/documents/pdf-1/download", {
    signal: expect.any(AbortSignal),
  });
  expect(api).not.toHaveBeenCalledWith(
    "/documents/pdf-1/text",
    expect.anything(),
    expect.anything(),
    expect.anything(),
  );

  const dialog = w.get('[role="dialog"]');
  expect(dialog.attributes("data-wide")).toBe("true");
  expect(dialog.text()).toContain(pdfDoc.filename);

  const iframe = dialog.get("iframe.pdf-preview-frame");
  expect(iframe.attributes("src")).toBe("blob:http://localhost/pdf-1");
  expect(dialog.get("a.button").attributes("href")).toBe(
    "blob:http://localhost/pdf-1",
  );

  // Downloading from inside the modal uses download() directly.
  await findButton(w, "下载原件")!.trigger("click");
  await flushPromises();
  expect(download).toHaveBeenCalledWith("pdf-1", pdfDoc.filename);

  // Switch to parsed text mode: lazy-fetches /text once and displays truncation notice.
  await findButton(w, "解析文本")!.trigger("click");
  await flushPromises();
  expect(api).toHaveBeenCalledWith(
    "/documents/pdf-1/text",
    "GET",
    undefined,
    expect.any(AbortSignal),
  );
  expect(dialog.get(".preview-truncated-note").text()).toContain("内容较长");
  expect(dialog.get(".markdown-stub").text()).toBe("解析出的简历纯文本");

  // Switching back to original layout reuses the existing blob URL without re-fetching.
  await findButton(w, "原件排版")!.trigger("click");
  await flushPromises();
  expect(request).toHaveBeenCalledTimes(1);
  expect(dialog.get("iframe.pdf-preview-frame").attributes("src")).toBe(
    "blob:http://localhost/pdf-1",
  );

  // Closing revokes the created blob URL.
  await findButton(w, "关闭")!.trigger("click");
  expect(revokeObjectURLMock).toHaveBeenCalledWith("blob:http://localhost/pdf-1");
});

it("previews non-PDF documents as markdown without requesting the raw binary download", async () => {
  const w = mountKnowledge([mdDoc]);
  await flushPromises();

  await findButton(w, "预览内容")!.trigger("click");
  await flushPromises();

  expect(request).not.toHaveBeenCalled();
  expect(api).toHaveBeenCalledWith(
    "/documents/md-1/text",
    "GET",
    undefined,
    expect.any(AbortSignal),
  );

  const dialog = w.get('[role="dialog"]');
  expect(dialog.attributes("data-wide")).toBe("false");
  expect(dialog.find("iframe").exists()).toBe(false);
  expect(findButton(w, "原件排版")).toBeUndefined();
  expect(dialog.get(".markdown-stub").text()).toContain("岗位描述");
});

it("offers retry and parsed-text fallback on PDF load failure and aborts in-flight fetches on close", async () => {
  vi.mocked(request)
    .mockRejectedValueOnce(new Error("原件文件暂时不可用"))
    .mockImplementationOnce(
      (_path, init) =>
        new Promise((resolve) => {
          init?.signal?.addEventListener("abort", () => {
            resolve(new Response("%PDF-1.4 late"));
          });
        }),
    );

  const w = mountKnowledge([pdfDoc]);
  await flushPromises();

  await findButton(w, "预览内容")!.trigger("click");
  await flushPromises();

  const dialog = w.get('[role="dialog"]');
  expect(dialog.text()).toContain("原件文件暂时不可用");

  // Retry starts an in-flight download; closing immediately aborts it and prevents stale modal/blob leaks.
  await findButton(w, "重新加载")!.trigger("click");
  const retrySignal = vi.mocked(request).mock.calls[1]?.[1]?.signal as AbortSignal;
  expect(retrySignal.aborted).toBe(false);

  await findButton(w, "关闭")!.trigger("click");
  await flushPromises();
  expect(retrySignal.aborted).toBe(true);
  expect(w.find('[role="dialog"]').exists()).toBe(false);
  if (objectUrls.length) {
    expect(revokeObjectURLMock).toHaveBeenCalledWith(objectUrls[0]);
  }
});
