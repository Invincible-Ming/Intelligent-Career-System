"""Admin batch import. Credentials are never included in the saved manifest."""
import argparse
import getpass
import json
import time
from contextlib import ExitStack
from pathlib import Path

import httpx


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path, nargs='+')
    parser.add_argument('--base-url', default='http://127.0.0.1:8000')
    parser.add_argument('--username', default='career_admin')
    parser.add_argument('--credentials-file', type=Path)
    parser.add_argument('--manifest', type=Path, default=Path('/tmp/knowledge_batch_manifest.json'))
    parser.add_argument('--wait', action='store_true')
    parser.add_argument('--resume', action='store_true', help='读取 manifest，仅继续查询状态，不重新上传')
    parser.add_argument('--exclude-name', action='append', default=[], help='跳过指定文件名，可重复使用')
    parser.add_argument('--timeout', type=int, default=1200)
    args = parser.parse_args()
    paths = sorted({p.resolve() for directory in args.directory for p in directory.rglob('*.md')
                    if p.name not in args.exclude_name})
    if not paths or len(paths) > 200 or any(p.stat().st_size > 10 * 1024**2 for p in paths) or sum(p.stat().st_size for p in paths) > 100 * 1024**2:
        raise SystemExit('需为 1–200 篇 Markdown，每篇 ≤10 MB，合计 ≤100 MB')
    credentials = (json.loads(args.credentials_file.read_text()) if args.credentials_file else
                   {'username': args.username, 'password': getpass.getpass('管理员密码：')})
    with httpx.Client(base_url=args.base_url, timeout=120, trust_env=False) as client:
        login = client.post('/api/auth/login', json=credentials)
        if login.status_code != 200:
            raise SystemExit(f'登录失败：HTTP {login.status_code}')
        client.headers['Authorization'] = 'Bearer ' + login.json()['access_token']
        if args.resume:
            result = json.loads(args.manifest.read_text())
            result = result.get('upload', result)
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
        if not args.wait:
            return
        identifiers = list(dict.fromkeys(item['document']['id'] for item in result['items']))
        deadline = time.monotonic() + args.timeout
        while time.monotonic() < deadline:
            rows = []
            try:
                for start in range(0, len(identifiers), 100):
                    status = client.get('/api/documents/status', params=[('document_ids', x) for x in identifiers[start:start+100]])
                    status.raise_for_status()
                    rows.extend(status.json())
            except httpx.TransportError:
                print('状态连接暂不可用，稍后重试', flush=True)
                time.sleep(5)
                continue
            public = sum(r['visibility'] == 'public' and r['processing_stage'] == 'completed' for r in rows)
            failed = [r for r in rows if r['processing_stage'] == 'failed' or r['status'] == 'failed']
            print(f'已公开 {public}/{len(identifiers)}；失败 {len(failed)}', flush=True)
            if public == len(identifiers):
                return
            if failed:
                args.manifest.write_text(json.dumps({'upload': result, 'statuses': rows}, ensure_ascii=False, indent=2))
                raise SystemExit('后台处理失败，详见结果文件')
            time.sleep(5)
        raise SystemExit('等待超时；任务仍在后台继续，文档 ID 已保存')


if __name__ == '__main__':
    main()
