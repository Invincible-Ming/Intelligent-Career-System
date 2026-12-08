import type { Message, Row } from "./types";

export type SkillContextType = "match" | "interview" | "learning" | "";

export interface ResolvedSkillContext {
  id: string;
  type: SkillContextType;
}

export const SKILL_ICONS: Record<string, string> = {
  "behavioral-interview-stories": "chat",
  "career-strategy-diagnosis": "sparkles",
  "company-research": "career",
  "interview-retrospective": "refresh",
  "learning-sprint-coach": "book",
  "project-interview": "mic",
  "resume-evidence-check": "check",
  "system-design-drill": "target",
  "tailor-resume": "edit",
  "technical-fact-check": "search",
};

export const DEFAULT_SKILL_CONTEXT: Record<string, "match" | "interview" | "learning"> = {
  "tailor-resume": "match",
  "resume-evidence-check": "match",
  "behavioral-interview-stories": "match",
  "project-interview": "match",
  "career-strategy-diagnosis": "match",
  "interview-retrospective": "interview",
  "learning-sprint-coach": "learning",
};

export const CONTEXT_STARTER_PROMPTS: Record<string, string> = {
  "tailor-resume":
    "请结合本次岗位匹配报告，对照我的简历与目标岗位要求，指出重点改进项并给出可直接替换的简历段落。",
  "resume-evidence-check":
    "请结合本次岗位匹配对应的简历，检查我的项目与实习经历中有哪些职责、指标或成果缺少材料依据，并整理追问与补证清单。",
  "interview-retrospective":
    "请结合本次模拟面试的回答与点评，分析薄弱环节并制定针对性改进练习。",
  "project-interview":
    "请结合本次岗位匹配绑定的简历与目标岗位，围绕核心项目帮我梳理可能被深挖的技术追问与答题思路。",
  "behavioral-interview-stories":
    "请结合本次岗位匹配绑定的简历经历，帮我整理可用于该岗位的 STAR 行为面试故事与待补充事实。",
  "learning-sprint-coach":
    "请结合本次学习计划或匹配差距，帮我把重点缺口拆解为本周可执行的冲刺任务、知识精读重点与自测验收标准。",
  "career-strategy-diagnosis":
    "请结合本次岗位匹配信息与我当前的求职阶段，帮我诊断投递卡点、策略取舍和近期止损调整动作。",
};

/** Return the linked context category declared by a skill or its static default. */
export function skillContextTypeFor(
  skills: Row[],
  id: string,
): SkillContextType {
  const item = skills.find((sk) => sk.id === id);
  if (item) {
    return item.context === "match" ||
      item.context === "interview" ||
      item.context === "learning"
      ? item.context
      : "";
  }
  return DEFAULT_SKILL_CONTEXT[id] || "";
}

/** Resolve active match/interview context from route query or recent message metadata. */
export function resolveSkillContext(params: {
  skill: string;
  skills: Row[];
  routeSkill: string;
  routeContext: string;
  messages: Message[];
  dismissedKey: string;
}): ResolvedSkillContext {
  const { skill, skills, routeSkill, routeContext, messages, dismissedKey } =
    params;
  if (!skill) return { id: "", type: "" };
  const type = skillContextTypeFor(skills, skill);
  let id = "";
  if (skill === routeSkill) {
    id = routeContext;
  } else if (type) {
    if (routeContext && skillContextTypeFor(skills, routeSkill) === type) {
      id = routeContext;
    } else {
      for (let idx = messages.length - 1; idx >= 0; --idx) {
        const prev = messages[idx].skill;
        if (!prev?.context_id) continue;
        if (skillContextTypeFor(skills, prev.id) === type) {
          id = String(prev.context_id);
          break;
        }
      }
    }
  }
  if (!id) return { id: "", type: "" };
  const resolvedType = type || DEFAULT_SKILL_CONTEXT[skill] || "";
  if (dismissedKey === `${resolvedType || skill}:${id}`) {
    return { id: "", type: "" };
  }
  return { id, type: resolvedType };
}
