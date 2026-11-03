"""Bounded batch ingestion; validate all files before creating any records."""
from pathlib import Path

from app.core.config import settings
from app.services.document_service import ALLOWED_EXTENSIONS


async def validate_batch(files):
    if not 1 <= len(files) <= settings.DOCUMENT_BATCH_MAX_FILES:
        raise ValueError(f'每批需上传 1–{settings.DOCUMENT_BATCH_MAX_FILES} 个文件')
    total = 0
    cap = min(settings.DOCUMENT_BATCH_FILE_MAX_MB, settings.MAX_UPLOAD_SIZE_MB) * 1024**2
    for file in files:
        name = file.filename or ''
        if (not name or len(name) > 200 or '/' in name or '\\' in name
                or any(ord(c) < 32 for c in name) or Path(name).suffix.lower() not in ALLOWED_EXTENSIONS):
            raise ValueError('文件名或文件类型不受支持')
        size = 0
        await file.seek(0)
        while chunk := await file.read(65536):
            size += len(chunk)
            total += len(chunk)
            if size > cap:
                raise ValueError(f'单个文件不能超过 {cap // 1024**2} MB')
            if total > settings.DOCUMENT_BATCH_TOTAL_MAX_MB * 1024**2:
                raise ValueError(f'每批文件合计不能超过 {settings.DOCUMENT_BATCH_TOTAL_MAX_MB} MB')
        await file.seek(0)
        if not size:
            raise ValueError('不能上传空文件')
    return total
