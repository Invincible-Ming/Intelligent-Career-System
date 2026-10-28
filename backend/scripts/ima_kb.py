"""ima 知识库批量工具：导出订阅库清单 / 把本地文件批量上传到指定知识库。

为什么不能"直接复制订阅库资料"：
  · add_knowledge 传入其他知识库的 media_id 会返回 220030 权限不足（OpenAPI 与
    个人账号 MCP 都一样）；
  · 订阅库条目的 get_media_info 同样 220030，拿不到原文地址或文件字节；
  · 因此只能读清单（标题/摘要），正文必须由 ima 客户端导出后走 upload 重新上传。

用法：
  python scripts/ima_kb.py export --kb ima_kb_nkxx5XK6 --out /tmp/subscription.csv
  python scripts/ima_kb.py upload ./待导入资料 --dry-run          # 默认只打印计划
  python scripts/ima_kb.py upload ./待导入资料 --execute          # 真正写入
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import hmac
import json
import mimetypes
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings  # noqa: E402

BASE = "https://ima.qq.com/openapi/wiki/v1"
MEDIA_TYPES = {
    ".pdf": (1, "PDF"), ".doc": (3, "Word"), ".docx": (3, "Word"),
    ".ppt": (4, "PPT"), ".pptx": (4, "PPT"),
    ".xls": (5, "Excel"), ".xlsx": (5, "Excel"), ".csv": (5, "Excel"),
    ".md": (7, "Markdown"), ".markdown": (7, "Markdown"),
    ".png": (9, "图片"), ".jpg": (9, "图片"), ".jpeg": (9, "图片"), ".webp": (9, "图片"),
    ".txt": (13, "TXT"), ".xmind": (14, "Xmind"),
    ".html": (20, "HTML"), ".htm": (20, "HTML"), ".epub": (21, "EPUB"),
}
TYPE_NAMES = {value[0]: value[1] for value in MEDIA_TYPES.values()} | {2: "网页", 6: "公众号", 11: "笔记", 12: "AI会话", 99: "文件夹"}
BEIJING = timezone(timedelta(hours=8))


class ImaError(RuntimeError):
    pass


def read_credential(path: str, label: str) -> str:
    try:
        value = Path(path).expanduser().read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ImaError(f"无法读取 {label} 凭证文件：{path}") from exc
    if not value:
        raise ImaError(f"{label} 凭证为空：{path}")
    return value


class ImaClient:
    def __init__(self) -> None:
        self.client_id = read_credential(settings.IMA_CLIENT_ID_FILE, "client_id")
        self.api_key = read_credential(settings.IMA_API_KEY_FILE, "api_key")
        self.client = httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=30.0)

    async def close(self) -> None:
        await self.client.aclose()

    async def post(self, endpoint: str, body: dict) -> dict:
        headers = {"ima-openapi-clientid": self.client_id, "ima-openapi-apikey": self.api_key,
                   "ima-openapi-ctx": "skill_version=1.1.10"}
        response = await self.client.post(f"{BASE}/{endpoint}", headers=headers, json=body)
        if response.status_code in (401, 403):
            raise ImaError("ima 认证失败，请检查凭证文件")
        response.raise_for_status()
        payload = response.json()
        code = payload.get("code", payload.get("retcode"))
        if code != 0:
            if code == 220030:
                raise ImaError("权限不足：该资料不允许读取或复制（订阅库常见）")
            raise ImaError(f"ima 接口返回 {code}：{payload.get('msg') or payload.get('errmsg')}")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise ImaError("ima 返回数据格式异常")
        return data

    async def list_all(self, knowledge_base_id: str, folder_id: str = "", limit: int = 50) -> list[dict]:
        items: list[dict] = []
        cursor = ""
        while True:
            data = await self.post("get_knowledge_list", {
                "knowledge_base_id": knowledge_base_id, "folder_id": folder_id,
                "cursor": cursor, "limit": max(1, min(limit, 50)),
            })
            items.extend(x for x in data.get("knowledge_list", []) if isinstance(x, dict))
            cursor = data.get("next_cursor", "")
            if data.get("is_end", True) or not cursor:
                return items


async def export_tree(client: ImaClient, knowledge_base_id: str, out: Path, folder_id: str = "") -> None:
    """递归导出清单；只读，不改动远端。"""
    rows: list[dict] = []

    async def walk(folder_id: str, path: str) -> None:
        for item in await client.list_all(knowledge_base_id, folder_id):
            title = str(item.get("title", ""))[:200]
            if item.get("media_type") == 99 or item.get("folder_info"):
                sub_id = (item.get("folder_info") or {}).get("folder_id") or item.get("media_id", "")
                await walk(sub_id, f"{path}/{title}" if path else title)
                continue
                    # OpenAPI 的 get_knowledge_list 只返回 media_id/media_type/title/tags/parent_folder_id，
            # 大小、时间、摘要仅在客户端可见；有值时才写入，避免导出空列。
            row = {"folder": path, "title": title,
                   "type": TYPE_NAMES.get(item.get("media_type"), item.get("media_type")),
                   "media_id": item.get("media_id", "")}
            if item.get("file_size"):
                row["size_kb"] = round(int(item["file_size"]) / 1024, 1)
            if item.get("create_time"):
                row["created"] = datetime.fromtimestamp(int(item["create_time"]) / 1000, BEIJING).strftime("%Y-%m-%d")
            if item.get("introduction"):
                row["excerpt"] = str(item["introduction"])[:200].replace("\n", " ")
            rows.append(row)

    await walk(folder_id, "")
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.suffix.lower() == ".json":
        out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        with out.open("w", encoding="utf-8-sig", newline="") as handle:
            fieldnames = ["folder", "title", "type", "media_id", "size_kb", "created", "excerpt"]
            writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
    print(f"导出完成：{len(rows)} 条 → {out}")
    print("说明：OpenAPI 只返回标题、类型与文件夹；订阅库正文需在 ima 客户端里导出，"
          "再用 upload 子命令批量导入")


def cos_authorization(secret_id: str, secret_key: str, method: str, path: str, host: str,
                      start: int, end: int) -> str:
    """腾讯云 COS v5 签名（仅 host 头参与签名，不带 query）。"""
    key_time = f"{start};{end}"
    sign_key = hmac.new(secret_key.encode(), key_time.encode(), hashlib.sha1).hexdigest()
    http_string = f"{method.lower()}\n{path}\n\nhost={host}\n"
    string_to_sign = f"sha1\n{key_time}\n{hashlib.sha1(http_string.encode()).hexdigest()}\n"
    signature = hmac.new(sign_key.encode(), string_to_sign.encode(), hashlib.sha1).hexdigest()
    return (f"q-sign-algorithm=sha1&q-ak={secret_id}&q-sign-time={key_time}"
            f"&q-key-time={key_time}&q-header-list=host&q-url-param-list=&q-signature={signature}")


async def upload_file(client: ImaClient, path: Path, knowledge_base_id: str, folder_id: str) -> str:
    media_type, _ = MEDIA_TYPES[path.suffix.lower()]
    content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    data = path.read_bytes()
    created = await client.post("create_media", {
        "file_name": path.name[:1024], "file_size": len(data), "content_type": content_type,
        "knowledge_base_id": knowledge_base_id, "file_ext": path.suffix.lstrip("."),
    })
    media_id = created.get("media_id")
    credential = created.get("cos_credential") or {}
    if not media_id or not credential:
        raise ImaError("create_media 未返回 media_id 或上传凭证")

    host = f"{credential['bucket_name']}.cos.{credential['region']}.myqcloud.com"
    cos_key = credential["cos_key"]
    start = int(time.time()) - 60
    end = int(credential.get("expired_time") or start + 900)
    headers = {
        "Host": host,
        "Content-Type": content_type,
        "Authorization": cos_authorization(credential["secret_id"], credential["secret_key"],
                                          "put", f"/{cos_key}", host, start, end),
    }
    if credential.get("token"):
        headers["x-cos-security-token"] = credential["token"]
    response = await client.client.put(f"https://{host}/{cos_key}", content=data, headers=headers)
    if response.status_code >= 400:
        raise ImaError(f"COS 上传失败 HTTP {response.status_code}: {response.text[:120]}")

    body = {
        "media_type": media_type, "media_id": media_id, "title": path.name[:1024],
        "knowledge_base_id": knowledge_base_id,
        "file_info": {"cos_key": cos_key, "file_size": len(data),
                      "last_modify_time": int(path.stat().st_mtime), "file_name": path.name[:1024]},
    }
    if folder_id:
        body["folder_id"] = folder_id
    added = await client.post("add_knowledge", body)
    return str(added.get("media_id") or media_id)


def collect_files(targets: list[str]) -> tuple[list[Path], list[str], int]:
    """返回（可上传文件、不存在的路径、不支持的后缀数量）。"""
    files: list[Path] = []
    missing: list[str] = []
    unsupported = 0
    for raw in targets:
        path = Path(raw).expanduser()
        if not path.exists():
            missing.append(raw)
            continue
        candidates = sorted(path.rglob("*")) if path.is_dir() else [path]
        for item in candidates:
            if not item.is_file():
                continue
            if item.suffix.lower() in MEDIA_TYPES:
                files.append(item)
            else:
                unsupported += 1
    return files, missing, unsupported


async def run_upload(args) -> None:
    files, missing, unsupported = collect_files(args.paths)
    for raw in missing:
        print(f"路径不存在：{Path(raw).expanduser()}")
    if missing and not files:
        print("请先把 ima 客户端导出的文件放到上述目录，再执行本命令。"
              "（ima 不允许跨库复制，订阅库正文只能先导出成本地文件）")
        return
    if unsupported:
        print(f"已忽略 {unsupported} 个不支持的文件类型"
              "（支持 PDF/Word/PPT/Excel/Markdown/TXT/图片/HTML/EPUB）")
    if args.limit:
        files = files[:args.limit]
    if not files:
        scanned = "、".join(str(Path(raw).expanduser()) for raw in args.paths)
        print(f"没有可上传的文件：{scanned} 存在，但里面没有 PDF/Word/PPT/Excel/Markdown/TXT/图片/HTML/EPUB。")
        print("订阅库资料需要先在 ima 客户端导出/下载到该目录；如果只是文章，可以用 urls 子命令直接贴链接。")
        return
    client = ImaClient()
    try:
        existing = {str(x.get("title", "")) for x in await client.list_all(args.target)}
    finally:
        await client.close()
    client = ImaClient()
    ok = skipped = failed = 0
    try:
        for index, path in enumerate(files, 1):
            if not args.allow_duplicate and path.name in existing:
                skipped += 1
                print(f"[{index}/{len(files)}] 跳过（同名已存在）：{path.name}")
                continue
            if not args.execute:
                print(f"[{index}/{len(files)}] 计划上传：{path.relative_to(path.parent.parent) if path.parent.parent.exists() else path.name}")
                continue
            try:
                media_id = await upload_file(client, path, args.target, args.folder_id)
                ok += 1
                print(f"[{index}/{len(files)}] 已上传：{path.name} → {media_id}")
            except (ImaError, httpx.HTTPError, OSError) as exc:
                failed += 1
                print(f"[{index}/{len(files)}] 失败：{path.name} → {type(exc).__name__}: {exc}")
            await asyncio.sleep(0.3)
    finally:
        await client.close()
    if args.execute:
        print(f"完成：成功 {ok}，跳过 {skipped}，失败 {failed}")
    else:
        print(f"以上为预演（{len(files)} 个文件）。确认无误后加 --execute 真正写入。")


async def run_urls(args) -> None:
    if args.file:
        raw = Path(args.file).expanduser().read_text(encoding="utf-8").splitlines()
    else:
        raw = args.urls
    urls = [line.strip() for line in raw if line.strip() and not line.strip().startswith("#")]
    if not urls:
        print("没有可导入的链接：把链接一行一个写进文件，或直接作为参数传入")
        return
    if args.limit:
        urls = urls[:args.limit]
    batches = [urls[index:index + 10] for index in range(0, len(urls), 10)]
    print(f"待导入 {len(urls)} 个链接，分 {len(batches)} 批（每批最多 10 个）→ 目标库 {args.target}")
    if not args.execute:
        for index, batch in enumerate(batches, 1):
            print(f"  批次 {index}: " + "  ".join(batch))
        print("以上为预演。确认无误后加 --execute 真正导入。")
        return
    client = ImaClient()
    ok = failed = 0
    try:
        for index, batch in enumerate(batches, 1):
            try:
                data = await client.post("import_urls", {
                    "knowledge_base_id": args.target, "folder_id": args.folder_id, "urls": batch,
                })
            except (ImaError, httpx.HTTPError) as exc:
                failed += len(batch)
                print(f"批次 {index} 失败：{type(exc).__name__}: {exc}")
                continue
            rows = data.get("results")
            if isinstance(rows, dict):
                rows = list(rows.values())
            rows = rows or data.get("data_list") or data.get("url_list") or []
            if not rows:
                print(f"批次 {index} 返回无可解析结果，原始字段 {sorted(data.keys())}："
                      f"{json.dumps(data, ensure_ascii=False)[:160]}")
            for row in rows:
                if not isinstance(row, dict):
                    continue
                code = row.get("ret_code", row.get("code", 0))
                if code == 0:
                    ok += 1
                    print(f"  ✓ {row.get('url', '')[:90]} → {row.get('media_id', '')}")
                else:
                    failed += 1
                    print(f"  ✗ {row.get('url', '')[:90]} → ret_code={code}")
            await asyncio.sleep(0.3)
    finally:
        await client.close()
    print(f"完成：成功 {ok}，失败 {failed}")


async def main(args) -> None:
    if args.command == "export":
        client = ImaClient()
        try:
            await export_tree(client, args.kb, Path(args.out), args.folder_id)
        finally:
            await client.close()
    elif args.command == "urls":
        await run_urls(args)
    else:
        await run_upload(args)


def parse_args():
    parser = argparse.ArgumentParser(description="ima 知识库导出 / 批量上传")
    sub = parser.add_subparsers(dest="command", required=True)

    export = sub.add_parser("export", help="导出知识库清单（只读）")
    export.add_argument("--kb", default="", help="源知识库 ID，默认用 .env 里的 IMA_KNOWLEDGE_BASE_ID")
    export.add_argument("--out", default="ima-kb-export.csv", help="输出文件，.csv 或 .json")
    export.add_argument("--folder-id", default="", help="只导出某个文件夹（默认整库递归）")

    upload = sub.add_parser("upload", help="把本地文件批量上传到目标知识库")
    upload.add_argument("paths", nargs="+", help="文件或目录（可多个）")
    upload.add_argument("--target", default=settings.IMA_KNOWLEDGE_BASE_ID, help="目标知识库 ID")
    upload.add_argument("--folder-id", default="", help="目标文件夹 ID，留空为根目录")
    upload.add_argument("--limit", type=int, default=0, help="最多处理多少个文件")
    upload.add_argument("--allow-duplicate", action="store_true",
                        help="不跳过同名资料（默认会跳过目标库中已存在的同名文件）")
    upload.add_argument("--dry-run", action="store_true", help="只预演，不写入（默认行为，显式写出便于脚本调用）")
    upload.add_argument("--execute", action="store_true", help="真正写入；不加则只预演")
    urls = sub.add_parser("urls", help="把网页/公众号链接批量导入目标库（服务端抓正文）")
    urls.add_argument("urls", nargs="*", help="链接列表")
    urls.add_argument("--file", default="", help="从文本文件读取链接，一行一个")
    urls.add_argument("--target", default=settings.IMA_KNOWLEDGE_BASE_ID, help="目标知识库 ID")
    urls.add_argument("--folder-id", default="", help="目标文件夹 ID，留空为根目录")
    urls.add_argument("--limit", type=int, default=0, help="最多导入多少个链接")
    urls.add_argument("--execute", action="store_true", help="真正写入；不加则只预演")

    parsed = parser.parse_args()
    if getattr(parsed, "command", "") == "upload" and parsed.dry_run:
        parsed.execute = False
    if parsed.command == "export" and not parsed.kb:
        parsed.kb = settings.IMA_KNOWLEDGE_BASE_ID
    return parsed


if __name__ == "__main__":
    asyncio.run(main(parse_args()))
