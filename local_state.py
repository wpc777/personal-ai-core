"""Shared locks and atomic writes for local state in the personal library."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile


@contextmanager
def exclusive(path):
    # Lock a stable sibling. Replacing a JSON receipt changes its file identity.
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as lock:
        try:
            if os.name == 'nt':
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ValueError(f'已有任务占用或无法取得本机锁 {path.name}') from error
        yield


def save_json(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    output = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(output.name)
    try:
        with output:
            output.write(json.dumps(record, ensure_ascii=False, indent=2).encode())
            output.flush()
            os.fsync(output.fileno())
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
