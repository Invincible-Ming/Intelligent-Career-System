"""In-container DOCX/PDF rendering and post-write verification (offline sandbox only)."""
from __future__ import annotations

import base64
import hashlib
import html
import json
from pathlib import Path

from workspace_protocol import (
    LABELS,
    TITLES,
    VERSION_RICH,
    decode_files,
    document_markdown,
    json_bytes,
    render_report,
    validate_document_spec,
)

_FONT_CANDIDATES = (
    '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
    '/usr/share/fonts/truetype/wqy/wqy-microhei.ttc',
)


def _find_cjk_font() -> str | None:
    for candidate in _FONT_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    for found in Path('/usr/share/fonts').rglob('*'):
        if found.suffix.lower() in ('.ttc', '.ttf', '.otf') and found.is_file():
            return str(found)
    return None


def _pack(data_map: dict[str, bytes], *, allowed_paths: dict[str, str], require_exact: bool) -> list[dict]:
    encoded = [
        {
            'path': path,
            'data': base64.b64encode(payload).decode('ascii'),
            'sha256': hashlib.sha256(payload).hexdigest(),
        }
        for path, payload in data_map.items()
    ]
    decode_files(encoded, allowed_paths=allowed_paths, require_exact=require_exact)
    return encoded


def _render_docx_bytes(spec: dict, workdir: Path, filename: str) -> bytes:
    from docx import Document
    from docx.oxml.ns import qn
    from docx.shared import Pt, RGBColor

    doc = Document()
    normal = doc.styles['Normal']
    normal.font.name = 'WenQuanYi Zen Hei'
    normal.font.size = Pt(10.5)
    normal._element.rPr.rFonts.set(qn('w:eastAsia'), 'WenQuanYi Zen Hei')

    title_p = doc.add_heading(spec['title'], level=0)
    if title_p.runs:
        title_p.runs[0].font.size = Pt(18)

    if spec.get('subtitle'):
        sub = doc.add_paragraph(spec['subtitle'])
        if sub.runs:
            sub.runs[0].font.color.rgb = RGBColor(0x4A, 0x55, 0x68)
            sub.runs[0].font.size = Pt(10)

    if spec.get('disclaimer'):
        note = doc.add_paragraph(spec['disclaimer'])
        if note.runs:
            note.runs[0].font.color.rgb = RGBColor(0x64, 0x74, 0x8B)
            note.runs[0].font.size = Pt(9)

    for sec in spec['sections']:
        doc.add_heading(sec['heading'], level=1)
        for para in sec['paragraphs']:
            doc.add_paragraph(para)
        for bullet in sec['bullets']:
            doc.add_paragraph(bullet, style='List Bullet')
        table = sec.get('table')
        if table and (table.get('headers') or table.get('rows')):
            headers = table.get('headers') or []
            rows = table.get('rows') or []
            cols = max(len(headers), max((len(r) for r in rows), default=0))
            if cols:
                tbl = doc.add_table(rows=1 + len(rows) if headers else len(rows), cols=cols)
                tbl.style = 'Table Grid'
                offset = 0
                if headers:
                    for col_idx, text_val in enumerate(headers):
                        cell = tbl.cell(0, col_idx)
                        cell.text = text_val
                        if cell.paragraphs and cell.paragraphs[0].runs:
                            cell.paragraphs[0].runs[0].bold = True
                    offset = 1
                for r_idx, row in enumerate(rows):
                    for col_idx in range(cols):
                        tbl.cell(r_idx + offset, col_idx).text = row[col_idx] if col_idx < len(row) else ''

    out_path = workdir / filename
    doc.save(out_path)
    return out_path.read_bytes()


def _spec_to_html(spec: dict, font_name: str | None) -> str:
    compact = spec.get('template') == 'resume'
    font_rule = ''
    if font_name:
        font_rule = (
            f"@font-face {{ font-family: 'AppCJK'; src: url('{font_name}'); }}\n"
        )
    parts = [
        '<!DOCTYPE html><html><head><meta charset="utf-8"><style>',
        font_rule,
        "body { font-family: 'AppCJK', sans-serif; color: #1e293b; "
        + ('font-size: 9.6pt; line-height: 1.42;' if compact else 'font-size: 10.5pt; line-height: 1.55;')
        + ' }',
        'h1 { font-size: ' + ('15pt' if compact else '18pt') + '; margin: 0 0 4pt 0; color: #0f172a; }',
        '.subtitle { color: #475569; font-size: 9.5pt; margin: 0 0 6pt 0; }',
        '.disclaimer { color: #64748b; font-size: 8.5pt; background: #f8fafc; '
        'border-left: 2pt solid #cbd5e1; padding: 4pt 8pt; margin: 0 0 10pt 0; }',
        'h2 { font-size: ' + ('11pt' if compact else '12.5pt')
        + '; color: #0f172a; border-bottom: 0.75pt solid #cbd5e1; padding-bottom: 2pt; margin: 10pt 0 4pt 0; }',
        'p { margin: 2pt 0 5pt 0; }',
        'ul { margin: 2pt 0 6pt 0; padding-left: 16pt; }',
        'li { margin: 1.5pt 0; }',
        'table { width: 100%; border-collapse: collapse; margin: 4pt 0 8pt 0; font-size: 9pt; }',
        'th, td { border: 0.5pt solid #cbd5e1; padding: 3pt 5pt; text-align: left; vertical-align: top; }',
        'th { background: #f1f5f9; font-weight: bold; }',
        '</style></head><body>',
        f"<h1>{html.escape(spec['title'])}</h1>",
    ]
    if spec.get('subtitle'):
        parts.append(f"<div class='subtitle'>{html.escape(spec['subtitle'])}</div>")
    if spec.get('disclaimer'):
        parts.append(f"<div class='disclaimer'>{html.escape(spec['disclaimer'])}</div>")
    for sec in spec['sections']:
        parts.append(f"<h2>{html.escape(sec['heading'])}</h2>")
        for para in sec['paragraphs']:
            parts.append(f"<p>{html.escape(para)}</p>")
        if sec['bullets']:
            parts.append('<ul>' + ''.join(f"<li>{html.escape(b)}</li>" for b in sec['bullets']) + '</ul>')
        table = sec.get('table')
        if table and (table.get('headers') or table.get('rows')):
            parts.append('<table>')
            if table.get('headers'):
                parts.append('<thead><tr>' + ''.join(f"<th>{html.escape(h)}</th>" for h in table['headers']) + '</tr></thead>')
            if table.get('rows'):
                parts.append('<tbody>')
                for row in table['rows']:
                    parts.append('<tr>' + ''.join(f"<td>{html.escape(c)}</td>" for c in row) + '</tr>')
                parts.append('</tbody>')
            parts.append('</table>')
    parts.append('</body></html>')
    return '\n'.join(parts)


def _render_pdf_bytes(spec: dict, workdir: Path, filename: str) -> bytes:
    import pymupdf

    pymupdf.TOOLS.mupdf_display_errors(False)
    font_path = _find_cjk_font()
    fp = Path(font_path) if font_path else None
    archive = pymupdf.Archive(str(fp.parent)) if fp else None
    html_text = _spec_to_html(spec, fp.name if fp else None)
    raw_path = workdir / (filename + '.raw.pdf')
    out_path = workdir / filename
    story = pymupdf.Story(html=html_text, archive=archive) if archive else pymupdf.Story(html=html_text)
    writer = pymupdf.DocumentWriter(str(raw_path))
    mediabox = pymupdf.paper_rect('a4')
    where = mediabox + (36, 36, -36, -36)
    more = True
    pages = 0
    while more and pages < 40:
        device = writer.begin_page(mediabox)
        more, _ = story.place(where)
        story.draw(device, None)
        writer.end_page()
        pages += 1
    writer.close()
    doc = pymupdf.open(str(raw_path))
    try:
        doc.subset_fonts()
        compressed = doc.tobytes(garbage=4, deflate=True)
    finally:
        doc.close()
        raw_path.unlink(missing_ok=True)
    out_path.write_bytes(compressed)
    return compressed


def _verify_artifacts(workdir: Path, *, docx_name: str | None, pdf_name: str | None, spec: dict) -> dict:
    import pymupdf
    from docx import Document

    result: dict = {
        'verified': True,
        'status': 'passed',
        'title': spec['title'],
        'template': spec['template'],
        'max_pages': spec.get('max_pages'),
        'warnings': [],
    }
    if docx_name and (workdir / docx_name).is_file():
        doc = Document(workdir / docx_name)
        para_chars = sum(len(p.text.strip()) for p in doc.paragraphs)
        table_chars = sum(len(cell.text.strip()) for t in doc.tables for row in t.rows for cell in row.cells)
        result['docx'] = {
            'paragraphs': len(doc.paragraphs),
            'tables': len(doc.tables),
            'extracted_chars': para_chars + table_chars,
        }
        if result['docx']['extracted_chars'] <= 0:
            result['verified'] = False
            result['status'] = 'invalid_artifact'
            result['warnings'].append('DOCX 正文提取为空')
    if pdf_name and (workdir / pdf_name).is_file():
        pdf = pymupdf.open(workdir / pdf_name)
        try:
            page_texts = [page.get_text('text').strip() for page in pdf]
            page_count = pdf.page_count
        finally:
            pdf.close()
        total_chars = sum(len(t) for t in page_texts)
        max_pages = spec.get('max_pages')
        fits = max_pages is None or page_count <= max_pages
        overflow_pages = max(0, page_count - max_pages) if max_pages is not None else 0
        result['pdf'] = {
            'page_count': page_count,
            'extracted_chars': total_chars,
            'fits_max_pages': fits,
            'overflow_pages': overflow_pages,
            'page_chars': [len(t) for t in page_texts],
        }
        if total_chars <= 0 or page_count <= 0:
            result['verified'] = False
            result['status'] = 'invalid_artifact'
            result['warnings'].append('PDF 正文提取为空')
        elif not fits:
            result['status'] = 'layout_overflow'
            result['warnings'].append(
                f'当前 PDF 共 {page_count} 页，超出 {max_pages} 页目标（多出 {overflow_pages} 页，末尾页含 {page_texts[-1][:40]!r}…），建议精简条目后重新排版'
            )
    return result


def _report_to_spec(manifest: dict, report: dict) -> dict:
    task_type = manifest['task_type']
    title = TITLES[task_type]
    notice = '阶段报告，等待人工确认。' if manifest['status'] == 'paused' else '任务结果；模型分析仍需结合原始材料核对。'
    sections = []

    def add_kv_value(heading: str, value):
        if isinstance(value, dict):
            rows = [[LABELS.get(str(k), str(k)), json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)]
                    for k, v in value.items()]
            sections.append({'heading': heading, 'paragraphs': [], 'bullets': [],
                             'table': {'headers': ['字段', '内容'], 'rows': rows}})
        elif isinstance(value, list):
            if value and all(isinstance(item, dict) for item in value):
                keys = list(dict.fromkeys(k for item in value[:12] for k in item.keys()))[:6]
                rows = [[json.dumps(item.get(k), ensure_ascii=False) if isinstance(item.get(k), (dict, list))
                         else str(item.get(k) or '') for k in keys] for item in value]
                sections.append({'heading': heading, 'paragraphs': [], 'bullets': [],
                                 'table': {'headers': [LABELS.get(str(k), str(k)) for k in keys], 'rows': rows}})
            else:
                sections.append({'heading': heading, 'paragraphs': [], 'bullets': [str(x) for x in value], 'table': None})
        elif value is not None:
            sections.append({'heading': heading, 'paragraphs': [str(value)], 'bullets': [], 'table': None})

    for key, value in report.items():
        add_kv_value(LABELS.get(str(key), str(key)), value)
    if not sections:
        sections.append({'heading': '报告概述', 'paragraphs': ['暂无结构化条目。'], 'bullets': [], 'table': None})
    return validate_document_spec({
        'title': title,
        'subtitle': f"任务编号：{manifest.get('run_id', '-')}",
        'template': 'report',
        'formats': ['docx', 'pdf'],
        'disclaimer': notice,
        'sections': sections,
    })


def execute_workspace_request(request: dict, workdir: Path) -> dict:
    """Execute one allowlisted offline workspace operation inside workdir."""
    if not isinstance(request, dict):
        raise ValueError('Invalid workspace request')
    version = request.get('version')
    action = request.get('action')
    if version == 1 and not action:
        files = render_report(request)
        for item in decode_files(files):
            target = workdir / item['path']
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(item['data'])
            if target.read_bytes() != item['data']:
                raise ValueError('Workspace write failed')
        return {'version': 1, 'files': files}

    if version != VERSION_RICH:
        raise ValueError('Unsupported workspace version')

    from workspace_protocol import BUILD_DOCUMENT_PATHS, RICH_REPORT_PATHS

    if action == 'export_report':
        core = render_report({
            'version': 1,
            'manifest': request.get('manifest'),
            'report': request.get('report'),
            'memory': request.get('memory'),
        })
        data_map = {item['path']: base64.b64decode(item['data']) for item in core}
        spec = _report_to_spec(request['manifest'], request['report'])
        data_map['reports/report.docx'] = _render_docx_bytes(spec, workdir, 'report.docx')
        data_map['reports/report.pdf'] = _render_pdf_bytes(spec, workdir, 'report.pdf')
        verification = _verify_artifacts(workdir, docx_name='report.docx', pdf_name='report.pdf', spec=spec)
        data_map['reports/verification.json'] = json_bytes(verification)
        files = _pack(data_map, allowed_paths=RICH_REPORT_PATHS, require_exact=True)
        for item in decode_files(files, allowed_paths=RICH_REPORT_PATHS, require_exact=True):
            target = workdir / item['path']
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(item['data'])
        return {'version': VERSION_RICH, 'files': files, 'verification': verification}

    if action == 'build_document':
        spec = validate_document_spec(request.get('spec'))
        data_map = {'artifacts/document.md': document_markdown(spec).encode('utf-8')}
        docx_name = 'document.docx' if 'docx' in spec['formats'] else None
        pdf_name = 'document.pdf' if 'pdf' in spec['formats'] else None
        if docx_name:
            data_map['artifacts/document.docx'] = _render_docx_bytes(spec, workdir, docx_name)
        if pdf_name:
            data_map['artifacts/document.pdf'] = _render_pdf_bytes(spec, workdir, pdf_name)
        verification = _verify_artifacts(workdir, docx_name=docx_name, pdf_name=pdf_name, spec=spec)
        data_map['artifacts/verification.json'] = json_bytes(verification)
        files = _pack(data_map, allowed_paths=BUILD_DOCUMENT_PATHS, require_exact=False)
        for item in decode_files(files, allowed_paths=BUILD_DOCUMENT_PATHS, require_exact=False):
            target = workdir / item['path']
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(item['data'])
        return {'version': VERSION_RICH, 'files': files, 'verification': verification}

    raise ValueError('Unsupported workspace action')
