"""Verified inline citations. Markdown stays inert; source clicks return to Python."""
from __future__ import annotations

from html import escape
from pathlib import Path
import re
import uuid
from urllib.parse import urlsplit

from markdown_it import MarkdownIt
from markdown_it.token import Token
import streamlit as st
import streamlit.components.v2 as components

_ASSETS = Path(__file__).parent
_CSS = (_ASSETS / 'citations.css').read_text(encoding='utf-8')
_JS = (_ASSETS / 'citations.js').read_text(encoding='utf-8')


def _citation_component(**kwargs):
    # Register against the active runtime, including after a Streamlit restart.
    renderer = components.component('citation_answer', html='<div class="citation-answer"></div>',
                                    css=_CSS, js=_JS, isolate_styles=False)
    return renderer(**kwargs)


def citation_number(value):
    match = re.fullmatch(r'S?([1-9]\d{0,2})', str(value))
    return match.group(1) if match else None


def source_map(sources):
    mapped = {}
    for source in (sources or [])[:30]:
        if not isinstance(source, dict):
            continue
        number = citation_number(source.get('citation_id'))
        if number and number not in mapped:
            mapped[number] = source
    return mapped


def safe_link(value):
    try:
        url = urlsplit(value)
        return bool(url.scheme in ('http', 'https') and url.hostname and not url.username and not url.password
                    and not any(ord(c) <= 32 for c in value))
    except (ValueError, TypeError):
        return False


def answer_html(content, sources):
    """Only verified citations in ordinary text become controls, never code or URLs."""
    mapped = source_map(sources)
    md = MarkdownIt('commonmark', {'html': False}).enable(['table', 'strikethrough']).disable('image')
    tokens = md.parse(content)
    for token in tokens:
        if token.type != 'inline':
            continue
        children, link_depth = [], 0
        for child in token.children or []:
            if child.type == 'link_open':
                link_depth += 1
                href = child.attrGet('href') or ''
                if safe_link(href):
                    child.attrSet('target', '_blank')
                    child.attrSet('rel', 'noopener noreferrer')
                else:
                    child.attrSet('href', '#')
            if child.type == 'text' and not link_depth:
                pieces, offset = [], 0
                for match in re.finditer(r'\[S?([1-9]\d{0,2})\]', child.content):
                    number = match.group(1)
                    if number not in mapped:
                        continue
                    pieces.append(escape(child.content[offset:match.start()]))
                    title = escape(str(mapped[number].get('title') or '参考资料'), quote=True)
                    pieces.append(f'<button type="button" class="inline-citation" data-citation="{number}" '
                                  f'aria-label="引用 {number}：{title}">[{number}]</button>')
                    offset = match.end()
                if pieces:
                    pieces.append(escape(child.content[offset:]))
                    replacement = Token('html_inline', '', 0)
                    replacement.content = ''.join(pieces)
                    children.append(replacement)
                else:
                    children.append(child)
            else:
                children.append(child)
            if child.type == 'link_close':
                link_depth -= 1
        token.children = children
    return md.renderer.render(tokens, md.options, {})


def _queue_source(source):
    if source.get('source') in ('ima', 'web'):
        st.session_state['chat_citation_target'] = dict(source)
    else:
        try:
            identifier = str(uuid.UUID(str(source.get('document_id') or '')))
        except (ValueError, TypeError):
            return
        st.session_state['chat_citation_target'] = {**source, 'document_id': identifier}
    # Live answers are rendered inside a timed fragment. Open the dialog at
    # app scope so the next fragment refresh cannot close it.
    st.rerun(scope='app')


def render_answer(message, *, key):
    sources = source_map(message.get('sources'))
    if not sources:
        st.markdown(message.get('content') or '')
        return
    result = _citation_component(
        key=f'citation_answer_{key}',
        data={'html': answer_html(message.get('content') or '', list(sources.values())),
              'sources': {number: {'title': str(s.get('title') or '参考资料')[:300],
                  'excerpt': str(s.get('excerpt') or '')[:800],
                  'location': source_location(s), 'truncated': bool(s.get('excerpt_truncated')),
                  'local': s.get('source') not in ('ima', 'web')} for number, s in sources.items()}},
        on_open_change=lambda: None,
    )
    if isinstance(result.open, str) and result.open in sources:
        _queue_source(sources[result.open])


def source_location(source):
    parts = ['公开网页' if source.get('source') == 'web' else 'ima 知识库' if source.get('source') == 'ima' else '公共资料' if source.get('visibility') == 'public' else '我的文件']
    if type(source.get('page_start')) is int:
        start, end = source['page_start'], source.get('page_end')
        parts.append(f'第 {start}–{end} 页' if end and end != start else f'第 {start} 页')
    if source.get('section'):
        parts.append(str(source['section'])[:200])
    return ' · '.join(parts)


@st.dialog('引用详情', width='large')
def _show_remote_source(source):
    st.subheader(str(source.get('title') or 'ima 知识库资料'))
    st.caption(source_location(source))
    st.text(source.get('excerpt') or '暂无片段')
    if source.get('source') == 'web' and safe_link(source.get('url')):
        st.link_button('打开来源网页', source['url'], type='tertiary', icon=':material/open_in_new:')
    if source.get('excerpt_truncated'):
        st.caption('仅展示检索时保存的命中片段')


def render_pending_source():
    source = st.session_state.pop('chat_citation_target', None)
    if not isinstance(source, dict):
        return
    if source.get('source') in ('ima', 'web'):
        _show_remote_source(source)
    else:
        from career_ui.render import show_document_preview
        show_document_preview({'id': source['document_id'], 'filename': source.get('title'),
                               'citation_excerpt': source.get('excerpt'),
                               'citation_location': source_location(source)})
