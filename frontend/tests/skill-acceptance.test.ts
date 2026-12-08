// @vitest-environment jsdom
import { expect, it } from "vitest";
import { mount } from "@vue/test-utils";
import SkillAcceptance from "../src/components/SkillAcceptance.vue";

const routerLinkStub = {
  props: ["to"],
  template: '<a :href="to"><slot /></a>',
};

it.each([
  ["passed", "已完成技能验收"],
  ["needs_input", "需要补充材料"],
  ["needs_revision", "交付仍有待完善事项"],
  ["not_checked", "本次未完成验收"],
])(
  "shows the actual acceptance state %s without hiding limits",
  (status, label) => {
    const w = mount(SkillAcceptance, {
      props: {
        receipt: {
          status,
          corrections: 1,
          scope: "不代表经历已外部核实。",
          checks: [{ id: "quotes", status: "passed", label: "原文定位" }],
          evidence: [
            {
              claim: "我实现了任务队列",
              quote: "<img src=x onerror=alert(1)>",
              source_label: "简历.pdf",
              paragraph_id: "R2",
              truncated: true,
            },
          ],
          issues:
            status === "needs_input"
              ? [{ code: "missing_material", label: "缺少原文" }]
              : [],
        },
        recordId: "skill:123",
      },
      global: {
        stubs: {
          RouterLink: routerLinkStub,
        },
      },
    });
    expect(w.get("summary").text()).toContain(label);
    expect(w.get("summary").text()).toContain("已自动修正 1 次");
    expect(w.text()).toContain("不代表经历已外部核实");
    expect(w.text()).toContain("原文为节选");
    expect(w.text()).toContain("段落 R2");
    expect(w.find("img").exists()).toBe(false);
    expect(w.get("a").attributes("href")).toBe("/executions/skill:123");
    expect(w.get("details").attributes("open")).toBeUndefined();
    w.unmount();
  },
);

it("surfaces the concrete reason inside summary when acceptance is not_checked", () => {
  const w = mount(SkillAcceptance, {
    props: {
      receipt: {
        status: "not_checked",
        issues: [{ code: "review_timeout", label: "语义核对响应超时，未完成自动验收" }],
      },
    },
    global: {
      stubs: {
        RouterLink: routerLinkStub,
      },
    },
  });
  expect(w.get("summary").text()).toContain("本次未完成验收");
  expect(w.get("summary").text()).toContain("语义核对响应超时，未完成自动验收");
  w.unmount();
});

it("shows retained drafts, local title alignment and the exact missing sections", () => {
  const w = mount(SkillAcceptance, {
    props: {
      receipt: {
        status: "needs_revision",
        headings_aligned: true,
        draft_retained: true,
        missing_sections: ["本周期任务清单", "自测与验收标准"],
      },
    },
  });
  expect(w.get("summary").text()).toContain("已对齐章节标题");
  expect(w.get("summary").text()).toContain("已保留初稿");
  expect(w.text()).toContain("未通过的章节");
  expect(w.findAll("li").map((item) => item.text())).toEqual(["本周期任务清单", "自测与验收标准"]);
  w.unmount();
});

it("labels a retained draft with failed quote verification", () => {
  const w = mount(SkillAcceptance, {
    props: {
      receipt: {
        status: "needs_revision",
        draft_retained: true,
        quote_diagnostics: ["第 1 项：引文没有在对应来源中找到"],
      },
    },
  });
  expect(w.get("summary").text()).toContain("引用待核对");
  expect(w.text()).toContain("引文没有在对应来源中找到");
  expect(w.text()).toContain("建议核对原文后再使用这份初稿");
  w.unmount();
});
