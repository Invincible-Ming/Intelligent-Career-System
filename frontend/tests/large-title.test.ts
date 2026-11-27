// @vitest-environment jsdom
import { mount } from "@vue/test-utils";
import { expect, it } from "vitest";
import LargeTitle from "../src/components/LargeTitle.vue";

it("renders the eyebrow, title, description and action slot", () => {
  const w = mount(LargeTitle, {
    props: {
      title: "资料库",
      eyebrow: "你的求职资料与知识底座",
      description: "存好每份简历、JD 与面经资料。",
    },
    slots: {
      actions: '<button class="primary">上传文件</button>',
      default: "<p>页面内容</p>",
    },
  });

  expect(w.get("h1").text()).toBe("资料库");
  expect(w.get(".eyebrow").text()).toBe("你的求职资料与知识底座");
  expect(w.get(".large-title-copy p").text()).toBe("存好每份简历、JD 与面经资料。");
  expect(w.get(".large-title-actions button").text()).toBe("上传文件");
  expect(w.get(".large-title-root > p").text()).toBe("页面内容");
  w.unmount();
});

it("lets the eyebrow slot replace the plain label", () => {
  const w = mount(LargeTitle, {
    props: { title: "执行记录" },
    slots: { eyebrow: '<a href="/account">我的账户</a>' },
  });

  expect(w.find(".eyebrow").exists()).toBe(false);
  expect(w.get(".large-title-copy a").attributes("href")).toBe("/account");
  expect(w.get("h1").text()).toBe("执行记录");
  w.unmount();
});

it("keeps the heading out of the sticky layer", () => {
  const w = mount(LargeTitle, { props: { title: "检索评测" } });
  // No observer scaffolding or scroll-driven classes should remain.
  expect(w.find(".large-title-sentinel").exists()).toBe(false);
  expect(w.get("header").classes()).toEqual(["page-heading"]);
  w.unmount();
});
