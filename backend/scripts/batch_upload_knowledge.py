"""Admin batch import and Git/directory incremental knowledge sync."""
import argparse
import getpass
import hashlib
import json
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path

import httpx


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git_changed_files(directories: list[Path], base_ref: str | None) -> set[Path] | None:
    """Return modified/untracked Markdown files tracked in Git, or None if not Git-tracked."""
    changed: set[Path] = set()
    any_tracked = False
    for directory in directories:
        resolved = directory.resolve()
        probe = subprocess.run(
            ["git", "-C", str(resolved), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, check=False,
        )
        if probe.returncode != 0:
            continue
        root = Path(probe.stdout.strip())
        ignored = subprocess.run(
            ["git", "-C", str(root), "check-ignore", "-q", str(resolved)],
            capture_output=True, text=True, check=False,
        )
        if ignored.returncode == 0:
            print(f"提示：{directory} 当前被 .gitignore 忽略，--git-changed 自动回退到内容 SHA-256 增量比对", flush=True)
            continue
        any_tracked = True
        status = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "--", str(resolved)],
            capture_output=True, text=True, check=False,
        )
        for line in status.stdout.splitlines():
            if len(line) > 3 and not line[:2].strip().startswith("D"):
                rel = line[3:].split(" -> ")[-1].strip().strip('"')
                if rel.endswith(".md"):
                    changed.add((root / rel).resolve())
        if base_ref:
            diff = subprocess.run(
                ["git", "-C", str(root), "diff", "--name-only", "--diff-filter=AM", base_ref, "--", str(resolved)],
                capture_output=True, text=True, check=False,
            )
            for rel in diff.stdout.splitlines():
                if rel.strip().endswith(".md"):
                    changed.add((root / rel.strip()).resolve())
    return changed if any_tracked else None


def _wait_documents(client: httpx.Client, identifiers: list[str], manifest_path: Path, payload: dict, timeout: int):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows = []
        try:
            for start in range(0, len(identifiers), 100):
                status = client.get('/api/documents/status', params=[('document_ids', x) for x in identifiers[start:start + 100]])
                status.raise_for_status()
                rows.extend(status.json())
        except httpx.TransportError:
            print('状态连接暂不可用，稍后重试', flush=True)
            time.sleep(5)
            continue
        public = sum(r['visibility'] == 'public' and r['processing_stage'] == 'completed' for r in rows)
        failed = [r for r in rows if r['processing_stage'] == 'failed' or r['status'] == 'failed']
        print(f'已公开就绪 {public}/{len(identifiers)}；失败 {len(failed)}', flush=True)
        if public == len(identifiers):
            return
        if failed:
            manifest_path.write_text(json.dumps({'result': payload, 'statuses': rows}, ensure_ascii=False, indent=2))
            raise SystemExit('后台处理失败，详见结果文件')
        time.sleep(5)
    raise SystemExit('等待超时；任务仍在后台继续，文档 ID 已保存')


def _wait_wiki(client: httpx.Client, doc_ids: list[str], timeout: int):
    target_set = set(doc_ids)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        logs = client.get('/api/knowledge/wiki/logs', params={'ingestion_limit': 200})
        logs.raise_for_status()
        ingestions = {item['document_id']: item for item in logs.json().get('ingestions', [])}
        done = sum(ingestions.get(doc_id, {}).get('status') == 'compiled' for doc_id in target_set)
        failed = [doc_id for doc_id in target_set if ingestions.get(doc_id, {}).get('status') == 'failed']
        print(f'Wiki 增量编译：{done}/{len(target_set)} 已编译；失败 {len(failed)}', flush=True)
        if failed:
            raise SystemExit(f'部分 Wiki 编译失败：{failed}')
        if done == len(target_set):
            return
        time.sleep(4)
    raise SystemExit('等待 Wiki 增量编译超时')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path, nargs='+')
    parser.add_argument('--base-url', default='http://127.0.0.1:8000')
    parser.add_argument('--username', default='career_admin')
    parser.add_argument('--credentials-file', type=Path)
    parser.add_argument('--manifest', type=Path, default=Path('/tmp/knowledge_batch_manifest.json'))
    parser.add_argument('--sync', action='store_true', help='按 SHA-256 增量同步：跳过未改文档，修改走原地替换，新增走批量上传')
    parser.add_argument('--git-changed', action='store_true', help='仅筛选 Git 变更的 Markdown 文件（被忽略时回退至 SHA-256 全目录比对）')
    parser.add_argument('--git-base', default=None, help='与 --git-changed 配合使用的 Git 基准提交/分支（如 HEAD~1）')
    parser.add_argument('--wait', action='store_true')
    parser.add_argument('--wait-wiki', action='store_true', help='等待触发的 Wiki 自动增量编译完成')
    parser.add_argument('--resume', action='store_true', help='读取 manifest，仅继续查询状态，不重新上传')
    parser.add_argument('--exclude-name', action='append', default=[], help='跳过指定文件名，可重复使用')
    parser.add_argument('--exclude-prefix', action='append', default=[], help='跳过指定文件名前缀，可重复使用')
    parser.add_argument('--timeout', type=int, default=1200)
    args = parser.parse_args()
    paths = sorted({
        p.resolve() for directory in args.directory for p in directory.rglob('*.md')
        if p.name not in args.exclude_name and not any(p.name.startswith(prefix) for prefix in args.exclude_prefix)
    })
    if args.git_changed:
        git_paths = _git_changed_files(args.directory, args.git_base)
        if git_paths is not None:
            paths = [p for p in paths if p in git_paths]
            if not paths:
                print('Git 检出范围内无变更 Markdown 文件', flush=True)
                return
    if not paths or (not args.sync and (len(paths) > 200 or sum(p.stat().st_size for p in paths) > 100 * 1024**2)) or any(p.stat().st_size > 10 * 1024**2 for p in paths):
        raise SystemExit('需为合法 Markdown 文件，单篇 ≤10 MB（非 --sync 单批 ≤200 篇/100 MB）')
    credentials = (json.loads(args.credentials_file.read_text()) if args.credentials_file else
                   {'username': args.username, 'password': getpass.getpass('管理员密码：')})
    with httpx.Client(base_url=args.base_url, timeout=120, trust_env=False) as client:
        login = client.post('/api/auth/login', json=credentials)
        if login.status_code != 200:
            raise SystemExit(f'登录失败：HTTP {login.status_code}')
        client.headers['Authorization'] = 'Bearer ' + login.json()['access_token']
        if args.resume:
            result = json.loads(args.manifest.read_text())
            result = result.get('upload', result.get('result', result))
            identifiers = list(dict.fromkeys(
                [item['document']['id'] for item in result.get('items', []) if item.get('document')]
                + [item['document_id'] for item in result.get('replaced', [])]
            ))
        elif args.sync:
            pub_resp = client.get('/api/knowledge/public-documents')
            pub_resp.raise_for_status()
            existing = {doc['filename']: doc for doc in pub_resp.json()}
            unchanged, to_replace, to_create = [], [], []
            for p in paths:
                digest = _sha256(p)
                remote = existing.get(p.name)
                if remote is None:
                    to_create.append(p)
                elif remote.get('file_hash') == digest and remote.get('status') == 'ready':
                    unchanged.append(p.name)
                else:
                    to_replace.append((remote['id'], p))
            replaced_items = []
            for doc_id, p in to_replace:
                with p.open('rb') as handle:
                    resp = client.put(
                        f'/api/documents/{doc_id}/replace',
                        files={'file': (p.name, handle, 'text/markdown')},
                    )
                if resp.status_code not in (200, 202):
                    raise SystemExit(f'原地替换 {p.name} 失败：HTTP {resp.status_code} {resp.text[:300]}')
                body = resp.json()
                replaced_items.append({'filename': p.name, 'document_id': body['document']['id'], 'deduplicated': body['deduplicated']})
            created_items = []
            for start in range(0, len(to_create), 200):
                batch = to_create[start:start + 200]
                with ExitStack() as stack:
                    files = [('files', (p.name, stack.enter_context(p.open('rb')), 'text/markdown')) for p in batch]
                    resp = client.post('/api/documents/batch-upload', files=files, data={'publish_when_ready': 'true'})
                if resp.status_code != 202:
                    raise SystemExit(f'批量上传失败：HTTP {resp.status_code} {resp.text[:300]}')
                created_items.extend(resp.json().get('items', []))
            result = {
                'unchanged': len(unchanged),
                'replaced': replaced_items,
                'items': created_items,
            }
            args.manifest.write_text(json.dumps(result, ensure_ascii=False, indent=2))
            identifiers = list(dict.fromkeys(
                [item['document_id'] for item in replaced_items if not item['deduplicated']]
                + [item['document']['id'] for item in created_items if item.get('document')]
            ))
            print(f'同步完成：未改跳过 {len(unchanged)} 篇，原地更新 {len(replaced_items)} 篇，新增 {len(created_items)} 篇；清单：{args.manifest}', flush=True)
        else:
            with ExitStack() as stack:
                files = [('files', (p.name, stack.enter_context(p.open('rb')), 'text/markdown')) for p in paths]
                response = client.post('/api/documents/batch-upload', files=files, data={'publish_when_ready': 'true'})
            if response.status_code != 202:
                raise SystemExit(f'上传失败：HTTP {response.status_code}，{response.text[:500]}')
            result = response.json()
            args.manifest.write_text(json.dumps(result, ensure_ascii=False, indent=2))
            print(f"接收 {result['accepted']}/{result['total']}；结果：{args.manifest}", flush=True)
            if result['failed']:
                raise SystemExit('部分接收失败，请查看结果文件；重新提交会复用已有文档')
            identifiers = list(dict.fromkeys(item['document']['id'] for item in result['items']))
        if (args.wait or args.wait_wiki) and identifiers:
            _wait_documents(client, identifiers, args.manifest, result, args.timeout)
        if args.wait_wiki and identifiers:
            _wait_wiki(client, identifiers, args.timeout)


if __name__ == '__main__':
    main()
