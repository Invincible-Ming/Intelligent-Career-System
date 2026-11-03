"""Local, format-specific artwork and escaped file metadata for the library."""
from base64 import b64encode
from html import escape
from pathlib import Path

from career_ui.config import DOCUMENT_TYPE_NAMES
from career_ui.documents import document_name_marker, document_upload_time

ICONS = {
    "pdf": '<path d="M7 3h7l4 4v14H5V3h2Zm7 0v5h4M8 16c4-1 5-5 4-6-1 0-1 5 3 7 2 1 3 0 1-1-2-1-6-1-8 2"/>',
    "markdown": '<rect x="2.5" y="5" width="19" height="14" rx="2"/><path d="M6 15V9l3 3 3-3v6m4-6v6m-2-2 2 2 2-2"/>',
    "word": '<path d="M7 3h7l4 4v14H5V3h2Zm7 0v5h4M8 11l1.5 6 2.5-4 2.5 4 1.5-6"/>',
    "sheet": '<rect x="4" y="3" width="16" height="18" rx="2"/><path d="M4 9h16M4 15h16M10 3v18"/>',
    "slides": '<rect x="3" y="4" width="18" height="14" rx="2"/><path d="M12 18v3m-4 0h8M7 8h5m-5 3h5m3-3v6h3V8h-3Z"/>',
    "text": '<path d="M7 3h7l4 4v14H5V3h2Zm7 0v5h4M8 11h7m-7 4h7m-7 3h4"/>',
    "image": '<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8" cy="8" r="1.5"/><path d="m4 18 5-5 3 3 4-6 5 8"/>',
    "file": '<path d="M7 3h7l4 4v14H5V3h2Zm7 0v5h4"/>',
}
FORMATS = {
    "pdf": ("pdf", "PDF"), "md": ("markdown", "MD"), "markdown": ("markdown", "MD"),
    "doc": ("word", "DOC"), "docx": ("word", "DOCX"),
    "xls": ("sheet", "XLS"), "xlsx": ("sheet", "XLSX"), "csv": ("sheet", "CSV"),
    "ppt": ("slides", "PPT"), "pptx": ("slides", "PPTX"), "txt": ("text", "TXT"),
    "png": ("image", "PNG"), "jpg": ("image", "JPG"), "jpeg": ("image", "JPG"),
    "webp": ("image", "WEBP"),
}
PROCESSING_STAGES = {"queued": "排队中", "parsing": "安全解析中", "ocr": "识别扫描页", "chunking": "结构分块中",
                     "indexing": "建立检索索引", "retrying": "等待自动重试", "failed": "处理失败"}


def document_is_processing(document):
    return document.get("status") == "processing" or document.get("processing_stage") in (
        "queued", "parsing", "ocr", "chunking", "indexing", "retrying")
ICON_IMAGES = {
    family: "data:image/svg+xml;base64," + b64encode((
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="#737982" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">'
        + paths + '</svg>'
    ).encode()).decode()
    for family, paths in ICONS.items()
}


def file_card_header(document):
    filename = str(document.get("filename") or "未命名文档")
    suffix = Path(filename).suffix.removeprefix(".").casefold()
    family, label = FORMATS.get(suffix, ("file", "FILE"))
    status, status_class = {
        "ready": ("可用", "ready"), "failed": ("处理失败", "failed"),
    }.get(document.get("status"), ("处理中", "pending"))
    if document_is_processing(document) or document.get("processing_stage") == "failed":
        status = PROCESSING_STAGES.get(document.get("processing_stage"), status)
        status_class = "failed" if document.get("processing_stage") == "failed" else "pending"
    kind = DOCUMENT_TYPE_NAMES.get(document.get("document_type"), "文件")
    marker = document_name_marker(document)
    return (
        '<div class="file-card-overview">'
        f'<div class="file-format file-format--{family}" aria-label="{label} 文件">'
        f'<img src="{ICON_IMAGES[family]}" width="28" height="28" alt="" aria-hidden="true">'
        f'<span>{label}</span></div><div class="file-card-copy">'
        f'<div class="file-card-title" title="{escape(filename, quote=True)}">{escape(filename)}</div>'
        f'<div class="file-card-meta"><span>{escape(kind)}</span>'
        + ('<span>公共资料</span>' if document.get('visibility') == 'public' else '')
        + f'<span class="file-card-status {status_class}">{status}</span>'
        + (f'<span>{escape(marker)}</span>' if marker else '')
        + f'</div><div class="file-card-time">{escape(document_upload_time(document))}</div></div></div>'
    )
