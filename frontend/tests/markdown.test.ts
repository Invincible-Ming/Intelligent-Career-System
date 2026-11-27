// @vitest-environment jsdom
import { expect, it, vi } from "vitest";
vi.mock("../src/composables/session", () => ({ notify: vi.fn() }));
import { mount } from "@vue/test-utils";
import Markdown from "../src/components/Markdown.vue";
it("renders untrusted Markdown without executable HTML or JavaScript links", () => {
  const w = mount(Markdown, {
    props: {
      text: "<img src=x onerror=alert(1)>\n\n[恶意链接](javascript:alert(1))",
    },
  });
  expect(w.find("img").exists()).toBe(false);
  expect(w.find('a[href^="javascript:"]').exists()).toBe(false);
});
it("adds citation buttons to prose, not code or link attributes", async () => {
  const w = mount(Markdown, {
    props: {
      text: '依据 [1]，代码 `[1]`。\n\n[原文](https://example.com "参考 [1]")',
      sources: [
        {
          citation_id: "1",
          document_id: "doc",
          title: "来源文章",
          excerpt: "有依据的正文",
        },
      ],
    },
  });
  expect(w.findAll("button.citation")).toHaveLength(1);
  expect(w.find("code").text()).toBe("[1]");
  expect(w.find("a").attributes("title")).toBe("参考 [1]");
  expect(w.find("a").attributes("rel")).toContain("noopener");
  await w.find("button.citation").trigger("click");
  expect(w.find(".source-preview").text()).toContain("有依据的正文");
});

it("shares one parser while keeping each message's citations isolated", async () => {
  const source = {
    citation_id: "1",
    document_id: "a",
    title: "A",
    excerpt: "A正文",
  };
  const a = mount(Markdown, { props: { text: "[1]", sources: [source] } });
  const b = mount(Markdown, {
    props: {
      text: "[1]",
      sources: [{ ...source, title: "B", excerpt: "B正文" }],
    },
  });
  await a.get(".citation").trigger("click");
  expect(a.get(".source-preview").text()).toContain("A正文");
  await b.get(".citation").trigger("click");
  expect(b.get(".source-preview").text()).toContain("B正文");
  a.unmount();
  b.unmount();
});

it("numbers citations by first appearance and still opens the original source", async () => {
  const sources = ["1", "4", "8", "9", "S10"].map((id) => ({
    citation_id: id,
    document_id: `doc-${id}`,
    title: `原始资料 ${id}`,
    excerpt: `正文 ${id}`,
  }));
  const w = mount(Markdown, {
    props: {
      text: "[原网页 [4]](https://example.com)\n\n先看[9]，再看[S10]，然后是[8][9]和[1]。编号[99]无来源。",
      sources,
    },
  });
  expect(w.findAll(".citation").map((button) => button.text())).toEqual([
    "[1]", "[2]", "[3]", "[1]", "[4]",
  ]);
  expect(w.get("a").text()).toContain("原网页 [4]");
  expect(w.text()).toContain("[99]");
  await w.findAll(".citation")[1].trigger("click");
  expect(w.get(".source-preview strong").text()).toBe("[2] 原始资料 S10");
  expect(sources.map((source) => source.citation_id)).toEqual(["1", "4", "8", "9", "S10"]);
  w.unmount();
});

it("coalesces streaming renders, flushes the final content, and cancels on unmount", async () => {
  vi.useFakeTimers();
  const module = await import("../src/lib/markdown");
  const render = vi.spyOn(module, "renderMarkdown");
  const w = mount(Markdown, { props: { text: "", streaming: true } });
  try {
    render.mockClear();
    for (let i = 1; i <= 50; i++)
      await w.setProps({ text: "新增内容".repeat(i) });
    expect(render).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(100);
    expect(render).toHaveBeenCalledTimes(1);
    expect(w.text()).toBe("新增内容".repeat(50));
    await w.setProps({ text: "**最终答案**", streaming: false });
    expect(w.get("strong").text()).toBe("最终答案");
    await w.setProps({ text: "不应在卸载后解析", streaming: true });
    const count = render.mock.calls.length;
    w.unmount();
    await vi.advanceTimersByTimeAsync(1000);
    expect(render).toHaveBeenCalledTimes(count);
  } finally {
    w.unmount();
    render.mockRestore();
    vi.useRealTimers();
  }
});
