"""Show actual lookup activity in everyday language, without duplicating receipts."""
import re
import uuid
from html import escape

import streamlit as st


_ACTIONS = {
    'search_career_knowledge': '我查了公共资料和你的文件',
    'search_web': '我搜索了公开网页',
    'fetch_web_page': '我尝试打开网页，查看正文',
}
_ERRORS = {
    'upstream_timeout': '这个来源回复得太慢，暂时没查到。',
    'local_search_timeout': '本机检索处理超时或仍在忙碌，不代表资料库里没有相关内容。请稍后再试。',
    'local_search_paused': '本轮已暂停知识库检索，相关信息未通过这次资料检索核实。',
    'knowledge_search_exhausted': '已完成一次关键词改写补查，不再继续重复查找。',
    'knowledge_query_rewrite_required': '相同关键词没有再次检索，需要改写关键词后才能补查。',
    'upstream_network': '暂时连不上这个来源。',
    'upstream_unavailable': '这个来源暂时不可用。',
    'tool_unavailable': '这个查询来源暂时不可用。',
    'native_search_failed': '这次网页搜索没有成功。',
    'url_blocked': '网页地址未通过安全检查，这次没有读取正文。',
    'budget_exceeded': '已到这轮查找的次数或时间上限。',
    'upstream_rate_limited': '这个来源访问较多，需要稍后再试。',
    'search_auth_error': '搜索服务的权限或账号需要检查。',
    'audit_unavailable': '查找记录暂时无法保存，已暂停继续查找。',
}


def tool_status(call, *, interrupted=False):
    status = call.get('status')
    if interrupted and status == 'running':
        status = 'interrupted'
    labels = {'running': '正在查找…', 'completed': '已查到信息', 'empty': '暂未找到相关资料',
              'failed': '这次没查到', 'interrupted': '查找已中断', 'blocked': '已停止查找',
              'unknown': '这次查找是否完成尚未确认', 'reused': '沿用本轮已有结果'}
    text = labels.get(status, '查找已结束')
    if status == 'failed' and call.get('error_code') == 'local_search_timeout':
        text = '本机检索未能及时完成'
    elif call.get('error_code') == 'local_search_paused':
        text = '本轮已暂停资料检索'
    elif call.get('error_code') == 'knowledge_search_exhausted':
        text = '已结束本轮补查'
    elif call.get('error_code') == 'knowledge_query_rewrite_required':
        text = '相同关键词未重复检索'
    count = call.get('result_count')
    name = call.get('name') or call.get('tool')
    if status == 'completed' and type(count) is int:
        text = ('暂未找到相关资料' if count == 0 else
                f'找到 {count} 个网页' if name == 'search_web' else f'找到 {count} 条参考内容')
    elif status == 'completed' and name == 'fetch_web_page':
        text = '已读到网页正文'
    if call.get('reused') and status != 'reused':
        text += ' · 沿用本轮已有结果'
    duration = call.get('duration_ms')
    if type(duration) in (int, float):
        text += f' · {duration / 1000:.1f} 秒'
    return text


def lookup_activity(message):
    """Receipts count actual attempts; model calls only enrich the matching row.

    Prefetch has a receipt but no model tool-call ID. Match completed model
    calls by tool and nearest measured duration, one-to-one. Keep old messages
    that predate the durable ledger readable too.
    """
    calls = [dict(row) for row in message.get('tool_calls') or []]
    receipts = [dict(row) for row in message.get('tool_execution') or []]
    if not receipts:
        return calls
    for call in reversed(calls):
        name = call.get('name')
        candidates = [r for r in receipts if r.get('tool') == name and not r.get('_matched')
                      and (r.get('status') == 'reused' and call.get('reused')
                           or r.get('status') == call.get('status') or call.get('status') == 'empty'
                           and r.get('status') == 'completed')]
        if not candidates:
            # Running/schema-rejected model calls may not have an execution receipt yet.
            if not any(r.get('tool') == name for r in receipts) or call.get('status') == 'running':
                receipts.append(call)
            continue
        def distance(row, call=call):
            a, b = row.get('duration_ms'), call.get('duration_ms')
            return abs(a - b) if type(a) in (int, float) and type(b) in (int, float) else 0
        row = min(reversed(candidates), key=distance)
        row['_matched'] = True
        if row.get('status') == 'reused' and call.get('status') == 'failed':
            row['status'] = 'failed'
        for field in ('query', 'web_results', 'filtered_count', 'error_label', 'reused'):
            if field in call:
                row[field] = call[field]
    return [{k: v for k, v in row.items() if k != '_matched'} for row in receipts]


def _lookup_title(row, seen):
    name = row.get('name') or row.get('tool')
    if row.get('status') == 'reused' or row.get('reused'):
        return '我沿用了这轮的查找结果'
    if row.get('fallback'):
        return '我换了一个来源，继续搜索网页'
    if name in seen:
        return {'search_career_knowledge': '我又查了一次资料', 'search_web': '我又搜索了一次网页',
                'fetch_web_page': '我继续尝试读取网页正文'}.get(name, '我又查询了一次地图信息')
    return _ACTIONS.get(name, '我查询了地图和地点信息')


def render_knowledge_notice(message):
    policy = message.get('knowledge_search') or {}
    if policy.get('paused') is True:
        st.caption('本轮资料库检索超时，相关信息未能通过这次检索核实。')


def render_chat_details(message, *, key, section='all'):
    plan = message.get('research_plan') if section in ('all', 'tools') else None
    activity = lookup_activity(message) if section in ('all', 'tools') else []
    if activity or plan:
        with st.container(key=f'chat_activity_{key}'):
            with st.expander('查找过程', expanded=False, key=f'chat_lookup_toggle_{key}', type='compact'):
                if plan:
                    with st.expander('按步骤查找资料', icon=':material/checklist:', type='compact'):
                        for step in plan.get('steps') or []:
                            status = {'pending': '还没开始', 'running': '正在查找', 'completed': '已完成',
                                      'failed': '没能完成', 'skipped': '本轮已跳过'}.get(step.get('status'), '还没开始')
                            st.caption(f"{step.get('label', '查找参考资料')} · {status}")
                        if plan.get('gaps'):
                            st.caption('部分核查尚未完成，回答中会说明证据不足的地方。')
                seen = set()
                for index, row in enumerate(activity[-16:], start=1):
                    name = row.get('name') or row.get('tool')
                    title = _lookup_title(row, seen)
                    if row.get('status') == 'running' and not message.get('incomplete'):
                        title = {'search_career_knowledge': '正在查找公共资料和你的文件',
                                 'search_web': '正在搜索公开网页',
                                 'fetch_web_page': '正在打开网页，查看正文'}.get(name, '正在查询地点信息')
                    seen.add(name)
                    status = tool_status(row, interrupted=bool(message.get('incomplete')))
                    icon = ':material/menu_book:' if name == 'fetch_web_page' else ':material/search:'
                    with st.container(key=f'lookup_{key}_{row.get("id") or index}'):
                        with st.expander(f'{title} · {status}', expanded=False, icon=icon, type='compact'):
                            if row.get('query'):
                                st.caption('查找的关键词：' + row['query'])
                            for stage in row.get('retrieval_stages') or []:
                                stage_status = {'running': '正在处理', 'completed': '已完成',
                                                'failed': '未完成', 'interrupted': '等待已中断'}.get(stage.get('status'), '未确认')
                                elapsed = stage.get('duration_ms')
                                timing = f' · {elapsed / 1000:.2f} 秒' if type(elapsed) in (int, float) else ''
                                st.caption(f"{stage.get('label', '查找资料')} · {stage_status}{timing}")
                            if row.get('error_code') or row.get('error_label'):
                                st.caption(_ERRORS.get(row.get('error_code'), row.get('error_label') or '这个来源暂时没能返回可用资料。'))
                            if not row.get('query') and not row.get('retrieval_stages') and not row.get('error_code'):
                                st.caption(status)
                            for result in row.get('web_results') or []:
                                label = re.sub(r'([\\`*_{}\[\]()#+.!|<>])', r'\\\1', result['title'])
                                st.link_button(label, result['url'], icon=':material/open_in_new:', type='tertiary')
                # Found excerpts are not claims that we read whole documents or
                # used every candidate in the answer. Full citations remain below.
                seen_sources = set()
                for source in (message.get('sources') or []):
                    identity = source.get('document_id') or source.get('url') or source.get('title')
                    if identity in seen_sources or len(seen_sources) >= 3:
                        continue
                    seen_sources.add(identity)
                    title = str(source.get('title') or '未命名资料')
                    label = re.sub(r'([\\`*_{}\[\]()#+.!|<>])', r'\\\1', title)
                    with st.expander(f'已找到《{label}》中的相关片段', icon=':material/menu_book:', type='compact'):
                        st.text(source.get('excerpt') or '片段详情见回答下方的参考资料。')
    sources = (message.get('sources') or []) if section in ('all', 'sources') else []
    if sources:
        cited = sum(bool(source.get('cited')) for source in sources)
        with st.expander(f'参考资料 · {len(sources)} 条', expanded=False):
            st.caption(f'回答中标注了 {cited} 条资料的引用编号。下方可以查看片段和出处。' if cited
                       else '这些是查到的参考片段，回答中尚未标注引用编号。')
            for source in sources:
                citation_id = str(source.get('citation_id') or '')
                display_id = citation_id.removeprefix('S')
                title = str(source.get('title') or '未命名资料')
                origin = ('公开网页' if source.get('source') == 'web' else 'ima 知识库' if source.get('source') == 'ima'
                          else '公共资料' if source.get('visibility') == 'public' else '我的文件')
                st.html(f'<div class="chat-source-title"><span>[{escape(display_id)}]</span>{escape(title)}</div>')
                location = [origin, '回答中已标注引用' if source.get('cited') else '供你参考，回答中未标注引用']
                if source.get('page_start'):
                    start, end = source['page_start'], source.get('page_end')
                    location.append(f'第 {start}–{end} 页' if end and end != start else f'第 {start} 页')
                if source.get('section'):
                    location.append(str(source['section']))
                st.caption(' · '.join(location))
                st.text(source.get('excerpt') or '')
                if source.get('excerpt_truncated'):
                    st.caption('这里展示的是当时查到的部分原文')
                if source.get('source') == 'web':
                    from career_ui.citations import safe_link
                    if safe_link(source.get('url')):
                        st.link_button('打开来源网页', source['url'], type='tertiary', icon=':material/open_in_new:')
                elif source.get('source') != 'ima':
                    try:
                        identifier = str(uuid.UUID(source.get('document_id', '')))
                    except (ValueError, TypeError, AttributeError):
                        continue
                    if st.button('查看文件原文', key=f'chat_source_{key}_{citation_id}',
                                 type='tertiary', icon=':material/description:'):
                        from career_ui.render import show_document_preview
                        show_document_preview({'id': identifier, 'filename': title})
