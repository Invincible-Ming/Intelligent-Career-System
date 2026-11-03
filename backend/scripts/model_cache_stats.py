"""Aggregate content-free JSON model observations: python scripts/model_cache_stats.py LOG ..."""
import argparse
import json
import math
from collections import defaultdict
from pathlib import Path


def summarize(paths):
    groups = defaultdict(list)
    for path in paths:
        with Path(path).open(errors='replace') as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                if record.get('logger') == 'app.services.model_metrics' and record.get('msg') == '模型调用观测':
                    groups[(record.get('model'), record.get('transport'))].append(record)
    result = []
    for (model, transport), records in sorted(groups.items()):
        known = [r for r in records if type(r.get('input_tokens')) is int and type(r.get('cached_input_tokens')) is int]
        inputs = sum(r['input_tokens'] for r in known)
        cached = sum(r['cached_input_tokens'] for r in known)
        latency = sorted(r['ttft_ms'] for r in records if isinstance(r.get('ttft_ms'), (float, int)))
        search_usage = [r['web_search_requests'] for r in records if type(r.get('web_search_requests')) is int]
        result.append(dict(model=model, transport=transport, calls=len(records),
            completed_calls=sum(r.get('status') == 'completed' for r in records),
            truncated_calls=sum(r.get('finish_reason') == 'length' for r in records),
            web_search_requests=sum(search_usage) if search_usage else None,
            cache_usage_known_calls=len(known),
            input_tokens=sum(r.get('input_tokens') or 0 for r in records),
            output_tokens=sum(r.get('output_tokens') or 0 for r in records),
            cached_input_tokens=cached,
            cache_creation_input_tokens=sum(r.get('cache_creation_input_tokens') or 0 for r in records),
            cache_hit_ratio=round(cached / inputs, 4) if inputs else None,
            ttft_p50_ms=latency[math.ceil(len(latency)*.5)-1] if latency else None,
            ttft_p95_ms=latency[math.ceil(len(latency)*.95)-1] if latency else None))
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('logs', nargs='*', type=Path)
    parser.add_argument('--current', action='store_true', help='Read logs of the currently managed backend/workers')
    args = parser.parse_args()
    paths = list(args.logs)
    if args.current:
        root = Path(__file__).resolve().parents[2]
        state = json.loads((root / 'deploy/.local/launcher/state.json').read_text())
        paths.extend(Path(record['log']) for name, record in state.get('services', {}).items()
                     if name in ('backend', 'document_parse_worker', 'document_index_worker') and record.get('log'))
    if not paths:
        parser.error('Provide log paths or --current')
    print(json.dumps(summarize(dict.fromkeys(paths)), ensure_ascii=False, indent=2))
