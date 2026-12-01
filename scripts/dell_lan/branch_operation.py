"""Durable, single-writer identity for one branch publication intent."""
import contextlib
import hashlib
import json
import os
import tempfile
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from t_gitlab.state import _acquire_file_lock
from dell_lan_common import Stop


def binding(config):
    intent = {key: value for key, value in config.items()
              if key not in ('operation_id', 'fetch_timeout')}
    raw = json.dumps(intent, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf8')
    digest = hashlib.sha256(raw).hexdigest()
    operation = str(config.get('operation_id') or digest)
    if not operation or len(operation) > 256:
        raise Stop('operation-id-invalid', code=2)
    return hashlib.sha256(operation.encode('utf8')).hexdigest(), digest


def write_record(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.branch-operation-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf8') as handle:
            json.dump(data, handle, sort_keys=True, separators=(',', ':'))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name): os.unlink(name)


@contextlib.contextmanager
def locked(config):
    operation, digest = binding(config)
    directory = Path(config['receipt_dir'])
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f'branch-operation-{operation}.json'
    with _acquire_file_lock(directory / f'.branch-operation-{operation}.lock'):
        record = json.loads(path.read_text(encoding='utf8')) if path.exists() else None
        if record is not None and record.get('binding') != digest:
            raise Stop('operation-intent-mismatch', code=2)
        yield path, digest, record
