"""Select only the exact bounded user material supplied to this skill turn."""
import json

from app.skills.contracts import Source


def _format_learning_source(value: dict) -> str:
    lines = [f"目标岗位：{value.get('target_role') or '目标岗位'}"]
    if value.get('available_weeks') is not None or value.get('hours_per_week') is not None:
        lines.append(
            f"计划节奏：{value.get('available_weeks') or '未指定'} 周，每周 {value.get('hours_per_week') or '未指定'} 小时"
        )
    if value.get('summary'):
        lines.append(f"计划摘要：{value['summary']}")
    for item in (value.get('items') or [])[:8]:
        tasks = '；'.join(str(t) for t in (item.get('tasks') or [])[:4])
        lines.append(
            f"- {item.get('skill')}（{item.get('priority', '')}，{item.get('estimated_days', '')}天）：{item.get('reason', '')}"
            + (f"｜任务：{tasks}" if tasks else "")
        )
    for week in (value.get('weekly_plan') or [])[:8]:
        lines.append(f"周安排：{week}")
    missing = (value.get('match_summary') or {}).get('missing_skills') or []
    if missing:
        lines.append("关联匹配缺口：" + '、'.join(str(x) for x in missing[:8]))
    return '\n'.join(lines)


def sources_for_turn(*, skill, context_block, current, history, messages, context_id):
    sources = []
    # Parse the exact bounded block used for generation, never the unbounded
    # original context or a different file from the same user's library.
    if context_block:
        try:
            value = json.loads(context_block[context_block.index('{'):]).get('skill_context', {})
        except (ValueError, AttributeError):
            value = {}
        if skill.name == 'interview-retrospective':
            for turn in value.get('turns', [])[-8:]:
                text = str(turn.get('answer') or '').strip()
                if text:
                    sources.append(Source('practice:' + str(context_id) + ':' + str(turn.get('number')),
                        '指定面试第' + str(turn.get('number')) + '题的用户回答', text, True))
        if value.get('learning_id'):
            plan_text = _format_learning_source(value)
            if plan_text.strip():
                sources.append(Source('learning:' + str(value['learning_id']),
                    str(value.get('display_title') or '指定学习计划')[:100], plan_text, bool(value.get('truncated'))))
        profile = skill.acceptance.profile if skill.acceptance else None
        allow_jd_reference = profile in ('research-delivery-v1', 'coaching-delivery-v1')
        for doc in value.get('documents', []):
            text = doc.get('text', '')
            if not text.strip():
                continue
            kind = doc.get('kind')
            if kind == 'resume':
                sources.append(Source('document:' + doc['document_id'], doc['filename'], text, bool(doc.get('truncated'))))
            elif kind == 'job_description' and allow_jd_reference:
                # 调研与学习/诊断类技能允许将绑定 JD 作为外部/目标参考材料，
                # 经历类技能严禁把 JD 要求当作候选人本人做过的证据。
                sources.append(Source('document:' + doc['document_id'], doc['filename'], text,
                                      bool(doc.get('truncated')), 'reference'))
    included = {m['content'] for m in messages if m['role'] == 'user'}
    for row in history:
        meta = row.meta_data or {}
        selected = meta.get('skill') or {}
        if row.role != 'user' or meta.get('context_excluded') or row.content not in included:
            continue
        if row.id == current.id or (selected.get('id') == skill.name and selected.get('context_id') == context_id):
            sources.append(Source('message:' + str(row.id), '本轮提供的原文' if row.id == current.id else '同一技能的前序补充', row.content))
    # At most 4 sources / 7000 chars. Keep current user data and selected resume/plan.
    output, remaining = [], 7000
    ordered = sorted(
        reversed(sources),
        key=lambda s: 0 if s.id == 'message:' + str(current.id) else 1 if s.id.startswith(('document:', 'learning:')) else 2,
    )
    for source in ordered:
        if len(output) >= 4 or remaining < 20:
            break
        text = source.text[:remaining]
        output.append(Source(source.id, source.label, text, source.truncated or len(text) < len(source.text), source.kind))
        remaining -= len(text)
    return output


