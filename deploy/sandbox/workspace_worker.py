"""One bounded export or document build per container; files live only in private tmpfs."""
import json
import sys
import tempfile
from pathlib import Path

from workspace_protocol import MAX_WIRE_BYTES
from workspace_renderer import execute_workspace_request


def main():
    raw = sys.stdin.buffer.readline(MAX_WIRE_BYTES + 1)
    if len(raw) > MAX_WIRE_BYTES:
        raise ValueError('Workspace request too large')
    with tempfile.TemporaryDirectory(prefix='workspace-', dir='/tmp') as directory:
        response = execute_workspace_request(json.loads(raw), Path(directory))
    print(json.dumps(response, ensure_ascii=False, separators=(',', ':')))


if __name__ == '__main__':
    try:
        main()
    except Exception:
        print('{"error":"workspace_export_failed"}')
        sys.exit(1)
