// @vitest-environment jsdom
import { mount } from "@vue/test-utils";
import { expect, it } from "vitest";
import ChatContextCard from "../src/components/ChatContextCard.vue";
import {
  resolveSkillContext,
  skillContextTypeFor,
} from "../src/lib/chat_skills";

it("resolves context type from loaded skills before falling back to static map", () => {
  const skills = [{ id: "custom-match", context: "match" }];
  expect(skillContextTypeFor(skills, "custom-match")).toBe("match");
  expect(skillContextTypeFor([], "interview-retrospective")).toBe("interview");
  expect(skillContextTypeFor([], "learning-sprint-coach")).toBe("learning");
  expect(skillContextTypeFor([], "career-strategy-diagnosis")).toBe("match");
  expect(skillContextTypeFor([], "system-design-drill")).toBe("");
  expect(skillContextTypeFor([], "unknown-skill")).toBe("");
});

it("inherits compatible match context across sibling match skills and respects dismissal", () => {
  const skills = [
    { id: "tailor-resume", context: "match" },
    { id: "resume-evidence-check", context: "match" },
    { id: "company-research", context: "" },
  ];
  const inherited = resolveSkillContext({
    skill: "resume-evidence-check",
    skills,
    routeSkill: "tailor-resume",
    routeContext: "run-42",
    messages: [],
    dismissedKey: "",
  });
  expect(inherited).toEqual({ id: "run-42", type: "match" });

  const dismissed = resolveSkillContext({
    skill: "resume-evidence-check",
    skills,
    routeSkill: "tailor-resume",
    routeContext: "run-42",
    messages: [],
    dismissedKey: "match:run-42",
  });
  expect(dismissed).toEqual({ id: "", type: "" });

  const unrelated = resolveSkillContext({
    skill: "company-research",
    skills,
    routeSkill: "tailor-resume",
    routeContext: "run-42",
    messages: [],
    dismissedKey: "",
  });
  expect(unrelated).toEqual({ id: "", type: "" });
});

it("renders learning context badge, title, and schedule details in ChatContextCard", () => {
  const wrapper = mount(ChatContextCard, {
    props: {
      context: { id: "plan-1", type: "learning" },
      preview: {
        context_type: "learning",
        context_id: "plan-1",
        title: "AI Agent 后端研发 · 学习计划",
        target_role: "AI Agent 后端研发",
        available_weeks: 4,
        hours_per_week: 10,
        item_count: 5,
      },
    },
  });
  const text = wrapper.text();
  expect(text).toContain("已携带学习计划上下文");
  expect(text).toContain("AI Agent 后端研发 · 学习计划");
  expect(text).toContain("4周");
  expect(text).toContain("节奏 4 周 · 每周 10 小时");
  expect(text).toContain("含 5 个补强模块");
});
