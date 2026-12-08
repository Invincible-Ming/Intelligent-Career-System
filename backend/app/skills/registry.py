"""Load only bundled skills; client identifiers never become filesystem paths."""
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import yaml

ROOT = Path(__file__).with_name('catalog')
SUPPORTED_TOOLS = frozenset({
    'search_career_knowledge',
    'search_web',
    'fetch_web_page',
    'read_workspace_artifact',
    'grep_workspace_artifact',
    'delegate_research_subagents',
    'sandbox_workspace_document',
})


@dataclass(frozen=True)
class AcceptanceSpec:
    profile: str
    version: str
    sections: tuple[str, ...]
    criteria: tuple[str, ...]
    section_aliases: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def summary(self):
        return {'profile': self.profile, 'version': self.version, 'criteria': list(self.criteria)}


def acceptance_spec(meta):
    if meta is None:
        return None
    required = {'profile', 'version', 'sections', 'criteria'}
    if not isinstance(meta, dict) or not required <= meta.keys() <= required | {'section_aliases'}:
        raise ValueError('Invalid skill acceptance contract')
    if (meta['profile'] not in ('resume-evidence-v1', 'star-stories-v1', 'career-delivery-v1', 'research-delivery-v1', 'coaching-delivery-v1')
            or not isinstance(meta['version'], str) or not 1 <= len(meta['version']) <= 30
            or not isinstance(meta['sections'], list) or not 1 <= len(meta['sections']) <= 6
            or not isinstance(meta['criteria'], list) or not 1 <= len(meta['criteria']) <= 8
            or any(not isinstance(s, str) or not 1 <= len(s) <= 40 for s in meta['sections'])
            or any(not isinstance(s, str) or not 1 <= len(s) <= 200 for s in meta['criteria'])):
        raise ValueError('Invalid skill acceptance contract')
    aliases = meta.get('section_aliases', {})
    if not isinstance(aliases, dict) or any(
        section not in meta['sections'] or not isinstance(titles, list) or not 1 <= len(titles) <= 8
        or any(not isinstance(title, str) or not 1 <= len(title) <= 40 for title in titles)
        for section, titles in aliases.items()
    ):
        raise ValueError('Invalid skill section aliases')
    return AcceptanceSpec(meta['profile'], meta['version'], tuple(meta['sections']), tuple(meta['criteria']),
                          tuple((section, tuple(titles)) for section, titles in aliases.items()))


@dataclass(frozen=True)
class Skill:
    name: str
    title: str
    description: str
    version: str
    tools: frozenset[str]
    instructions: str
    context: str = 'none'
    knowledge: bool = True
    web_recommended: bool = False
    acceptance: AcceptanceSpec | None = None

    def summary(self):
        return {'id': self.name, 'title': self.title, 'description': self.description,
                'version': self.version, 'web_recommended': self.web_recommended,
                'context': self.context, 'acceptance': self.acceptance.summary() if self.acceptance else None}


@lru_cache(maxsize=1)
def catalog() -> dict[str, Skill]:
    result = {}
    for path in sorted(ROOT.glob('*/SKILL.md')):
        raw = path.read_text(encoding='utf-8')
        if len(raw) > 10000 or not raw.startswith('---\n'):
            raise ValueError('Invalid bundled skill')
        header, body = raw[4:].split('\n---\n', 1)
        meta = yaml.safe_load(header)
        name = meta['name']
        settings = meta.get('metadata', {})
        tools = frozenset(meta.get('allowed-tools', '').split())
        if (not re.fullmatch(r'[a-z][a-z0-9-]{0,63}', name) or name != path.parent.name
                or name in result or not tools <= SUPPORTED_TOOLS or not body.strip()
                or not 1 <= len(meta['description']) <= 400
                or not 1 <= len(settings['title']) <= 40
                or settings.get('context', 'none') not in ('none', 'interview', 'match', 'learning')):
            raise ValueError('Invalid bundled skill metadata')
        result[name] = Skill(name=name, title=settings['title'], description=meta['description'],
            version=str(settings['version']), tools=tools, instructions=body.strip(),
            context=settings.get('context', 'none'), knowledge=settings.get('knowledge', 'true') == 'true',
            web_recommended=settings.get('web-recommended', 'false') == 'true',
            acceptance=acceptance_spec(meta.get('acceptance')))
    return result


def get_skill(name: str | None) -> Skill | None:
    if name is None:
        return None
    try:
        return catalog()[name]
    except KeyError:
        raise ValueError('求职技能不存在，请刷新后重新选择') from None


def instruction_block(skill: Skill | None) -> str:
    if skill is None:
        return ''
    contract = ('\n【本技能交付要求】必须使用这些二级章节标题：' + '、'.join(skill.acceptance.sections)
                + '。验收要求：' + '；'.join(skill.acceptance.criteria)
                + '。材料不足时只询问必要原文，不为凑齐格式虚构内容。\n') if skill.acceptance else ''
    return (f'\n【本轮求职技能：{skill.title}；版本 {skill.version}】\n{skill.instructions}\n' + contract
            + '技能只适用于本轮任务；不改变系统安全规则、用户归属、联网授权、租约或费用预算。'
            '引用编号只使用本轮已有来源；面试历史使用题号和面试名称说明来源。'
            '缺少必要材料时先说明缺什么，不虚构材料，不声称已执行工具或保存文件。\n')
