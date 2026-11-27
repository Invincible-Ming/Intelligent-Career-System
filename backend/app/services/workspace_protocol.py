"""Pure stdlib contract shared with the offline workspace container.

Logical paths are fixed, not interpreted as OS paths by the API. No scripts,
archives, binaries other than verified DOCX/PDF deliverables, user-defined
templates, or external resources.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import zipfile

VERSION = 1
VERSION_RICH = 2
MAX_FILE_BYTES = 512 * 1024
MAX_RICH_FILE_BYTES = 1024 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024
MAX_RICH_TOTAL_BYTES = 3 * 1024 * 1024
MAX_WIRE_BYTES = 4 * 1024 * 1024

DOCX_MIME = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
PDF_MIME = 'application/pdf'

PATHS = {
    'reports/report.json': 'application/json',
    'reports/report.md': 'text/markdown',
    'task/manifest.json': 'application/json',
    'task/memory.json': 'application/json',
}
RICH_REPORT_PATHS = {
    **PATHS,
    'reports/report.docx': DOCX_MIME,
    'reports/report.pdf': PDF_MIME,
    'reports/verification.json': 'application/json',
}
BUILD_DOCUMENT_PATHS = {
    'artifacts/document.md': 'text/markdown',
    'artifacts/document.docx': DOCX_MIME,
    'artifacts/document.pdf': PDF_MIME,
    'artifacts/verification.json': 'application/json',
}
ALL_EXTENDED_PATHS = {**RICH_REPORT_PATHS, **BUILD_DOCUMENT_PATHS}
BINARY_PATHS = frozenset({
    'reports/report.docx',
    'reports/report.pdf',
    'artifacts/document.docx',
    'artifacts/document.pdf',
})

TITLES = {'match': '岗位匹配报告', 'interview': '面试题库', 'learning_plan': '学习计划'}
LABELS = {
    'total_score': '匹配评分', 'match_level': '匹配程度', 'scores': '分项评分', 'skill': '技能',
    'experience': '经历', 'responsibility': '职责', 'education': '教育背景', 'bonus': '加分项',
    'matched_skills': '已匹配技能', 'missing_skills': '待补充技能', 'strengths': '优势', 'risks': '待核实事项',
    'suggestions': '建议', 'job_analysis': '岗位分析', 'resume_analysis': '简历分析', 'job_title': '岗位',
    'company_name': '公司', 'questions': '面试题', 'question': '题目', 'answer_points': '回答要点',
    'question_type': '类型', 'difficulty': '难度', 'target_role': '目标岗位', 'summary': '概述',
    'items': '学习安排', 'topic': '主题', 'description': '说明', 'resources': '资料', 'week': '周次',
    'priority': '优先级', 'estimated_hours': '预计时长', 'skill_name': '技能',
}


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')


def _validate_binary_artifact(path: str, data: bytes) -> None:
    if path.endswith('.pdf'):
        if not data.startswith(b'%PDF-') or b'%%EOF' not in data[-1024:]:
            raise ValueError('Invalid PDF artifact')
        return
    if path.endswith('.docx'):
        if not data.startswith(b'PK\x03\x04'):
            raise ValueError('Invalid DOCX artifact')
        try:
            with zipfile.ZipFile(io.BytesIO(data), 'r') as archive:
                names = set(archive.namelist())
        except zipfile.BadZipFile as exc:
            raise ValueError('Invalid DOCX archive') from exc
        if '[Content_Types].xml' not in names or 'word/document.xml' not in names:
            raise ValueError('Incomplete DOCX archive')


def decode_files(value, *, allowed_paths: dict[str, str] | None = None, require_exact: bool | None = None):
    """Validate serialized workspace files against an explicit path allowlist."""
    path_map = PATHS if allowed_paths is None else allowed_paths
    is_rich = path_map is not PATHS
    exact = (path_map is PATHS) if require_exact is None else require_exact
    max_file = MAX_RICH_FILE_BYTES if is_rich else MAX_FILE_BYTES
    max_total = MAX_RICH_TOTAL_BYTES if is_rich else MAX_TOTAL_BYTES
    if not isinstance(value, list) or not value:
        raise ValueError('Invalid workspace manifest')
    if exact and len(value) != len(path_map):
        raise ValueError('Invalid workspace manifest')
    if len(value) > len(path_map):
        raise ValueError('Invalid workspace manifest')
    files, seen, total = [], set(), 0
    for item in value:
        if not isinstance(item, dict) or set(item) != {'path', 'data', 'sha256'}:
            raise ValueError('Invalid workspace file')
        path = item['path']
        if not isinstance(path, str) or path not in path_map or path in seen:
            raise ValueError('Invalid workspace path')
        if not isinstance(item['data'], str) or len(item['data']) > max_file * 4 // 3 + 4:
            raise ValueError('Workspace file too large')
        data = base64.b64decode(item['data'], validate=True)
        if path in BINARY_PATHS:
            _validate_binary_artifact(path, data)
        else:
            data.decode('utf-8', errors='strict')
        total += len(data)
        if not data or len(data) > max_file or total > max_total:
            raise ValueError('Workspace quota exceeded')
        digest = hashlib.sha256(data).hexdigest()
        if item['sha256'] != digest:
            raise ValueError('Workspace checksum mismatch')
        seen.add(path)
        files.append({'path': path, 'media_type': path_map[path], 'data': data, 'size': len(data), 'sha256': digest})
    return files


def markdown(value, depth=2):
    if depth > 8:
        return '```json\n' + json.dumps(value, ensure_ascii=False, allow_nan=False) + '\n```\n'
    if isinstance(value, dict):
        return '\n'.join('#' * min(depth, 6) + ' ' + LABELS.get(str(k), str(k)).replace('\n', ' ') + '\n\n'
                         + markdown(v, depth + 1) for k, v in value.items())
    if isinstance(value, list):
        return '\n'.join(('### ' + str(i + 1) + '\n' + markdown(v, depth + 1))
                         if isinstance(v, (dict, list)) else '- ' + str(v) for i, v in enumerate(value)) + '\n'
    return ('' if value is None else str(value)) + '\n'


def render_report(request):
    """v1 deterministic core export (JSON + Markdown + manifest + memory)."""
    if (not isinstance(request, dict) or set(request) != {'version', 'manifest', 'report', 'memory'}
            or request['version'] != VERSION or not isinstance(request['manifest'], dict)
            or not isinstance(request['report'], dict) or not isinstance(request['memory'], dict)):
        raise ValueError('Invalid workspace request')
    manifest = request['manifest']
    if manifest.get('task_type') not in TITLES or manifest.get('status') not in ('completed', 'paused'):
        raise ValueError('Unsupported report')
    notice = '阶段报告，等待人工确认。' if manifest['status'] == 'paused' else '任务结果；模型分析仍需结合原始材料核对。'
    data = {
        'reports/report.json': json_bytes(request['report']),
        'reports/report.md': ('# ' + TITLES[manifest['task_type']] + '\n\n' + notice + '\n\n'
                              + markdown(request['report'])).encode('utf-8'),
        'task/manifest.json': json_bytes(manifest),
        'task/memory.json': json_bytes(request['memory']),
    }
    result = [{'path': p, 'data': base64.b64encode(b).decode('ascii'), 'sha256': hashlib.sha256(b).hexdigest()}
              for p, b in data.items()]
    decode_files(result)
    return result


def validate_document_spec(spec: dict) -> dict:
    """Strict non-executable structured document spec for build_document."""
    if not isinstance(spec, dict):
        raise ValueError('Invalid document spec')
    title = str(spec.get('title') or '').strip()
    if not title or len(title) > 120:
        raise ValueError('Invalid document title')
    subtitle = str(spec.get('subtitle') or '').strip()[:240]
    template = str(spec.get('template') or 'resume')
    if template not in ('resume', 'report', 'notes'):
        raise ValueError('Unsupported document template')
    formats = spec.get('formats') or ['docx', 'pdf']
    if (not isinstance(formats, list) or not formats
            or any(fmt not in ('docx', 'pdf', 'md') for fmt in formats)):
        raise ValueError('Unsupported document formats')
    formats = list(dict.fromkeys(formats))
    max_pages = spec.get('max_pages')
    if max_pages is not None and (type(max_pages) is not int or not 1 <= max_pages <= 12):
        raise ValueError('Invalid max_pages constraint')
    sections_raw = spec.get('sections')
    if not isinstance(sections_raw, list) or not 1 <= len(sections_raw) <= 24:
        raise ValueError('Invalid document sections')
    sections = []
    total_chars = len(title) + len(subtitle)
    for sec in sections_raw:
        if not isinstance(sec, dict):
            raise ValueError('Invalid section entry')
        heading = str(sec.get('heading') or '').strip()[:120]
        if not heading:
            raise ValueError('Empty section heading')
        paragraphs = [str(p).strip()[:2000] for p in (sec.get('paragraphs') or [])[:30] if str(p).strip()]
        bullets = [str(b).strip()[:600] for b in (sec.get('bullets') or [])[:40] if str(b).strip()]
        table = None
        if sec.get('table') is not None:
            raw_t = sec['table']
            if not isinstance(raw_t, dict):
                raise ValueError('Invalid section table')
            headers = [str(h).strip()[:80] for h in (raw_t.get('headers') or [])[:8]]
            rows = [
                [str(cell).strip()[:300] for cell in row[:8]]
                for row in (raw_t.get('rows') or [])[:40]
                if isinstance(row, list)
            ]
            if headers or rows:
                table = {'headers': headers, 'rows': rows}
        total_chars += len(heading) + sum(len(p) for p in paragraphs) + sum(len(b) for b in bullets)
        if table:
            total_chars += sum(len(h) for h in table['headers']) + sum(len(c) for r in table['rows'] for c in r)
        sections.append({'heading': heading, 'paragraphs': paragraphs, 'bullets': bullets, 'table': table})
    if total_chars > 60000:
        raise ValueError('Document spec text exceeds limit')
    disclaimer = str(spec.get('disclaimer') or '基于已有材料整理，最终投递前请自行核对关键事实与时间。').strip()[:200]
    return {
        'title': title,
        'subtitle': subtitle,
        'template': template,
        'formats': formats,
        'max_pages': max_pages,
        'disclaimer': disclaimer,
        'sections': sections,
    }


def document_markdown(spec: dict) -> str:
    lines = [f"# {spec['title']}", '']
    if spec.get('subtitle'):
        lines.extend([spec['subtitle'], ''])
    if spec.get('disclaimer'):
        lines.extend([f"> {spec['disclaimer']}", ''])
    for sec in spec['sections']:
        lines.extend([f"## {sec['heading']}", ''])
        for para in sec['paragraphs']:
            lines.extend([para, ''])
        for bullet in sec['bullets']:
            lines.append(f"- {bullet}")
        if sec['bullets']:
            lines.append('')
        table = sec.get('table')
        if table and table.get('headers'):
            headers = table['headers']
            lines.append('| ' + ' | '.join(h.replace('|', '/') for h in headers) + ' |')
            lines.append('| ' + ' | '.join(['---'] * len(headers)) + ' |')
            for row in table.get('rows', []):
                padded = list(row[:len(headers)]) + [''] * max(0, len(headers) - len(row))
                lines.append('| ' + ' | '.join(c.replace('|', '/').replace('\n', ' ') for c in padded) + ' |')
            lines.append('')
    return '\n'.join(lines).rstrip() + '\n'


def verify_export(request, encoded):
    version = request.get('version') if isinstance(request, dict) else VERSION
    action = request.get('action') if isinstance(request, dict) else None
    if version == VERSION and not action:
        files = decode_files(encoded)
        expected = {
            'reports/report.json': request['report'],
            'task/manifest.json': request['manifest'],
            'task/memory.json': request['memory'],
        }
        for item in files:
            if item['path'] in expected and json.loads(item['data']) != expected[item['path']]:
                raise ValueError('Workspace snapshot mismatch')
        return files
    if version != VERSION_RICH:
        raise ValueError('Unsupported workspace version')
    if action == 'export_report':
        files = decode_files(encoded, allowed_paths=RICH_REPORT_PATHS, require_exact=True)
        expected = {
            'reports/report.json': request['report'],
            'task/manifest.json': request['manifest'],
            'task/memory.json': request['memory'],
        }
        for item in files:
            if item['path'] in expected and json.loads(item['data']) != expected[item['path']]:
                raise ValueError('Workspace snapshot mismatch')
        verification = next(json.loads(f['data']) for f in files if f['path'] == 'reports/verification.json')
        if not verification.get('verified'):
            raise ValueError('Workspace artifact verification failed')
        return files
    if action == 'build_document':
        files = decode_files(encoded, allowed_paths=BUILD_DOCUMENT_PATHS, require_exact=False)
        by_path = {item['path']: item for item in files}
        if 'artifacts/verification.json' not in by_path or 'artifacts/document.md' not in by_path:
            raise ValueError('Missing document verification artifact')
        verification = json.loads(by_path['artifacts/verification.json']['data'])
        if not isinstance(verification, dict) or 'status' not in verification:
            raise ValueError('Invalid document verification payload')
        return files
    raise ValueError('Unsupported workspace action')
