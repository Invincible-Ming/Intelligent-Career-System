"""Owner-bound Web evaluation artifacts and a process-lifetime local run lock.

Reports and checkpoints already live on this host. flock protects the same
experiment across API workers and is released by the OS after a process crash.
No caller-supplied paths are accepted.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import uuid
from pathlib import Path

from app.evaluation.config import ExperimentConfig


class RunLease:
    def __init__(self, descriptor: int):
        self.descriptor = descriptor

    def close(self):
        if self.descriptor is not None:
            os.close(self.descriptor)
            self.descriptor = None


class WebEvaluationFiles:
    def __init__(self, root: Path, owner_id: str, experiment_id: str):
        owner = hashlib.sha256(owner_id.encode()).hexdigest()
        identifier = hashlib.sha256(experiment_id.encode()).hexdigest()
        self.directory = root / owner / 'checkpoints'
        self.owner_id = owner_id
        self.experiment_id = experiment_id
        self.request = self.directory / f'{identifier}.request.json'
        self.progress = self.directory / f'{identifier}.progress.json'
        self.lock = self.directory / f'{identifier}.lock'

    def acquire(self) -> RunLease | None:
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(self.lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(descriptor)
            return None
        except BaseException:
            os.close(descriptor)
            raise
        return RunLease(descriptor)

    def available(self) -> bool:
        lease = self.acquire()
        if lease is None:
            return False
        lease.close()
        return True

    def save_config(self, config: ExperimentConfig):
        value = {'owner_id': self.owner_id, 'experiment_id': self.experiment_id,
                 'config': config.model_dump(mode='json')}
        temporary = self.request.with_name('.' + uuid.uuid4().hex + '.tmp')
        try:
            fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump(value, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.request)
        finally:
            temporary.unlink(missing_ok=True)

    def read_config(self) -> ExperimentConfig:
        if self.request.is_symlink() or self.request.stat().st_size > 128 * 1024:
            raise ValueError('评测配置存档不可用')
        value = json.loads(self.request.read_text(encoding='utf-8'))
        if not isinstance(value, dict) or value.get('owner_id') != self.owner_id or value.get('experiment_id') != self.experiment_id:
            raise ValueError('评测配置存档不属于当前实验')
        return ExperimentConfig.model_validate(value['config'])

    def delete(self):
        self.request.unlink(missing_ok=True)
        self.progress.unlink(missing_ok=True)
        # Keep the tiny lock inode: unlinking a locked file allows a second
        # process to lock a replacement inode while this lease is still held.
