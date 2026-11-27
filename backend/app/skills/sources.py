"""Select only the exact bounded user material supplied to this skill turn."""
import json

from app.skills.contracts import Source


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
        is_research = bool(skill.acceptance and skill.acceptance.profile == 'research-delivery-v1')
        for doc in value.get('documents', []):
            text = doc.get('text', '')
            if not text.strip():
                continue
            kind = doc.get('kind')
            if kind == 'resume':
                sources.append(Source('document:' + doc['document_id'], doc['filename'], text, bool(doc.get('truncated'))))
            elif kind == 'job_description' and is_research:
                # 仅研究类技能（如企业与岗位调研）允许将绑定 JD 作为外部/目标参考材料，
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
    # At most 4 sources / 7000 chars. Keep current user data and selected resume.
    output, remaining = [], 7000
    ordered = sorted(reversed(sources), key=lambda s: 0 if s.id == 'message:' + str(current.id) else 1 if s.id.startswith('document:') else 2)
    for source in ordered:
        if len(output) >= 4 or remaining < 20:
            break
        text = source.text[:remaining]
        output.append(Source(source.id, source.label, text, source.truncated or len(text) < len(source.text), source.kind))
        remaining -= len(text)
    return output


