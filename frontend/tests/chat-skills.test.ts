import { expect, it } from "vitest";
import {
  resolveSkillContext,
  skillContextTypeFor,
} from "../src/lib/chat_skills";

it("resolves context type from loaded skills before falling back to static map", () => {
  const skills = [{ id: "custom-match", context: "match" }];
  expect(skillContextTypeFor(skills, "custom-match")).toBe("match");
  expect(skillContextTypeFor([], "interview-retrospective")).toBe("interview");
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
