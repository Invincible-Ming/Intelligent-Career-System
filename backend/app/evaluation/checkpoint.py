"""Local, explicitly resumed evaluation progress, bound to corpus and settings."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import uuid
from pathlib import Path

# Accept larger version-1 files written before finished cases were compacted.
MAX_CHECKPOINT_BYTES = 64 * 1024 * 1024


def fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), default=str).encode()).hexdigest()


class EvaluationCheckpoint:
    def __init__(self, path: Path, manifest: dict, *, resume: Path | None = None):
        self.path = path
        self.resumed = resume is not None
        self.data = {"version": 1, "signature": fingerprint(manifest), "manifest": copy.deepcopy(manifest), "cases": {}}
        if resume is not None:
            self.data["cases"] = self.read_resume(resume, manifest)
        self._write()

    @staticmethod
    def read_resume(path: Path, manifest: dict):
        if path.is_symlink() or path.stat().st_size > MAX_CHECKPOINT_BYTES:
            raise ValueError("评测进度文件过大")
        previous = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(previous, dict) or previous.get("version") != 1
                or previous.get("signature") != fingerprint(manifest) or previous.get("manifest") != manifest
                or not isinstance(previous.get("cases"), dict)):
            raise ValueError("进度与当前用户、文档、题库、模型或评测配置不一致，不能复用")
        cases = previous["cases"]
        for key, case in cases.items():
            if not isinstance(case, dict):
                raise ValueError("评测进度文件包含无效的样本记录")
            result = case.get("result")
            if result is not None and not isinstance(result, dict):
                raise ValueError("评测进度文件包含无效的结果记录")
            if result is not None and result.get("status") == "success":
                cases[key] = {"result": result}
            elif isinstance(case.get("wiki_answer"), dict):
                cases[key] = {"wiki_answer": case["wiki_answer"]}
        return cases

    def case(self, config: dict, test_case: dict):
        key = fingerprint({"config": config, "test_case": test_case})
        return CaseCheckpoint(self, key)

    def _write(self):
        # No await between mutation and replacement: concurrent evaluation tasks
        # cannot interleave writes. An interrupted write leaves the last file intact.
        temp = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(self.data, stream, ensure_ascii=False, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self.path)
        finally:
            temp.unlink(missing_ok=True)


class CaseCheckpoint:
    def __init__(self, checkpoint: EvaluationCheckpoint, key: str):
        self.checkpoint, self.key = checkpoint, key

    def get(self, stage: str):
        return copy.deepcopy(self.checkpoint.data["cases"].get(self.key, {}).get(stage))

    def save(self, stage: str, value):
        cases = self.checkpoint.data["cases"]
        value = copy.deepcopy(value)
        if stage == "result" and value.get("status") == "success":
            # A successful result already carries its answer, references, trace
            # and metrics. The intermediate state is only needed for retries.
            cases[self.key] = {"result": value}
        else:
            cases.setdefault(self.key, {})[stage] = value
        self.checkpoint._write()
