"""Real queues, HMAC keys and journals; only the PowerShell parser is a double.

These fixtures prove transport routing and readback on any host. They neither
execute a Lenovo job nor prove the native PowerShell parser or Windows locks.
The production syntax gate, envelope checks and StateStore locks are unchanged.
"""

from __future__ import annotations

import base64
import io
import json
import os
import sys
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT / "scripts", ROOT / "scripts/lan_bridge"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import lan_bridge as bridge
from t_gitlab.cli import main
from t_gitlab.state import StateStore

URL = "https://gitlab.tcsbank.ru/group/project/-/merge_requests/19"
SHA = "a" * 40


@contextmanager
def parser_double():
    """Keep the real submission path; replace only external parser discovery/probe."""
    with mock.patch.object(bridge._syn, "_find_powershell", return_value="fixture-parser"), \
            mock.patch.object(bridge._syn, "_parse_with_powershell", return_value=[]) as parser:
        yield parser


class TargetFixture:
    def __init__(self, root: Path):
        self.root = root
        self.state_dir = root / "gitlab-state"
        self.log_file = root / "events.jsonl"
        self.config_path = root / "targets.json"
        self.keys, self.queues, self.key_files, targets = {}, {}, {}, {}
        self.outputs = []
        for index, name in enumerate(("primary", "secondary")):
            queue = root / ("queue-" + name)
            for subdir in ("jobs", "results", "claims", "starts", "releases", "reservations"):
                (queue / subdir).mkdir(parents=True)
            key = os.urandom(32)
            key_file = root / "keys" / (name + ".key")
            key_file.parent.mkdir(exist_ok=True)
            key_format = "raw" if name == "primary" else "base64"
            key_file.write_bytes(key if key_format == "raw" else base64.b64encode(key) + b"\n")
            shared = root / ("shared-" + name)
            shared.mkdir()
            self.keys[name], self.queues[name], self.key_files[name] = key, queue, key_file
            targets[name] = {
                "queue_dir": str(queue), "key_file": str(key_file), "key_format": key_format,
                "lenovo_python": rf"C:\Python-{name}\python.exe",
                "lenovo_checkout": rf"C:\Targets\{name}",
                "shared_dell_dir": str(shared), "shared_lenovo_dir": rf"R:\Shared\{name}",
                "wait_seconds": 0.04, "poll_seconds": 0.005,
                "job_timeout_seconds": 47 + index * 26, "max_output_bytes": 40960 + index * 24576,
            }
        self.config = {"schema": "task-runner/lan-targets/1", "default_target": "primary", "targets": targets}
        self.write_config()

    @property
    def store(self):
        return StateStore(self.state_dir)

    def write_config(self):
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")

    def cli(self, *argv, with_state=True):
        output = io.StringIO()
        state_args = ["--state-dir", str(self.state_dir)] if with_state else []
        with redirect_stdout(output):
            code = main([*argv, *state_args, "--log-file", str(self.log_file)])
        self.outputs.append(output.getvalue())
        return code, json.loads(output.getvalue())

    def approve_args(self, op_id):
        return ["approve", "--url", URL, "--expected-sha", SHA, "--op-id", op_id]

    def named_args(self, target="secondary"):
        return ["--config", str(self.config_path), "--target", target]

    def submit(self, op_id, *, target="secondary", extra=()):
        with parser_double():
            return self.cli(*self.approve_args(op_id), *self.named_args(target), *extra)

    def job_files(self, target):
        return sorted((self.queues[target] / "jobs").glob("*.json"))

    def job(self, op_id, *, target="secondary"):
        record = self.store.get_operation(op_id)
        job_id = record["job_id"]
        raw = (self.queues[target] / "jobs" / f"{job_id}.json").read_bytes()
        return bridge.open_envelope(raw, self.keys[target], "job", job_id)

    def complete(self, op_id, *, target="secondary", signing_target=None):
        record = self.store.get_operation(op_id)
        job_id = record["job_id"]
        receipt = {"schema": "t-gitlab/1", "command": record["command"], "op_id": op_id,
                   "ok": True, "verified": True, "fixture_route": target}
        result = bridge.build_result_payload(job_id, "completed", exit_code=0, stdout=json.dumps(receipt))
        bridge.publish(str(self.queues[target] / "results"), job_id,
                       bridge.seal(result, self.keys[signing_target or target]))
        return job_id

    def queue_bytes(self):
        return {str(path.relative_to(self.root)): path.read_bytes()
                for queue in self.queues.values() for path in queue.rglob("*") if path.is_file()}

    def explicit_args(self, target="secondary"):
        block = self.config["targets"][target]
        result = []
        for name in ("queue_dir", "key_file", "key_format", "lenovo_python", "lenovo_checkout",
                     "shared_dell_dir", "shared_lenovo_dir"):
            flag = "--queue" if name == "queue_dir" else "--" + name.replace("_", "-")
            result += [flag, block[name]]
        return result
