"""One-command Lenovo queue/worker screen (stdlib only).

Reads the existing signed queues and launcher state in one Queue-Status
table. Read-only: no stop, restart, retry, recovery or telemetry. Text
uses logical queue names, job ids, states and timings only; the legacy
single-queue JSON retains its watched queue field.

Usage (one command on Lenovo, same config file as the launcher)::

    python queue_screen.py --config %LOCALAPPDATA%\\task-runner\\lenovo-worker.json

or with explicit paths::

    python queue_screen.py --queue <queueDir> --key-file <keyFile>
        [--key-format raw|base64] [--state-dir <stateDir>]
        [--interval 5] [--recent 10] [--once] [--json]

Exit codes: 0 = screen shown (even with connection lost: the loss itself is
the truthful result); 1 = unexpected screen error (the watch aborts; the
queue is untouched); 2 = refused (bad config/key/args: nothing verifiable).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "lan_bridge"))

import queue_status as model  # noqa: E402
import queue_table as table  # noqa: E402
import operator_config  # noqa: E402

ROOT = HERE.parent.parent


def _fail(message: str) -> int:
    print(f"screen refused: {message}", file=sys.stderr)
    return 2


def _load_config(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("config-unavailable") from error
    if not isinstance(data, dict):
        raise ValueError("config must be a JSON object")
    return data


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="queue_screen.py",
        description="Queue-Status: local read-only single or dual queue table")
    parser.add_argument("--config", default=None,
                        help="legacy launcher JSON or lenovo-worker-queues/1 config")
    parser.add_argument("--queue", default=None)
    parser.add_argument("--key-file", default=None)
    parser.add_argument("--key-format", default=None,
                        choices=("raw", "base64"))
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--interval", type=float, default=5.0,
                        help="refresh seconds for watch mode (1..300)")
    parser.add_argument("--recent", type=int, default=10,
                        help="recent finished without release, across queues (0..50)")
    parser.add_argument("--once", action="store_true",
                        help="print once instead of watching")
    parser.add_argument("--json", action="store_true",
                        help="print the snapshot JSON instead of text")
    return parser


def validate_options(args):
    if (isinstance(args.interval, bool)
            or not 1 <= float(args.interval) <= 300):
        raise ValueError("interval must be within [1, 300] seconds")
    if (isinstance(args.recent, bool)
            or not 0 <= int(args.recent) <= 50):
        raise ValueError("recent must be within [0, 50]")


def resolve(args: argparse.Namespace, config=None) -> tuple:
    queue, key_file, key_format, state_dir = (
        args.queue, args.key_file, args.key_format, args.state_dir)
    if args.config:
        if config is None:
            config = _load_config(Path(args.config))
        queue = queue or config.get("queueDir")
        key_file = key_file or config.get("keyFile")
        key_format = key_format or config.get("keyFormat", "raw")
        state_dir = state_dir or config.get("stateDir")
    key_format = key_format or "raw"
    if not queue or not key_file:
        raise ValueError("queue and key file are required "
                         "(--queue/--key-file or --config)")
    if key_format not in ("raw", "base64"):
        raise ValueError("key_format must be raw or base64")
    validate_options(args)
    queue_path, key_path = Path(queue), Path(key_file)
    if config is not None:
        shared = config.get("sharedDir")
        trash = config.get("trashDir")
        worker_cwd = config.get("workerCwd")
        role_specs = model._proc.role_identities(
            config, worker_dir=Path(str(config.get("workerDir") or HERE)),
            queue=queue_path, key_file=key_path,
            shared=Path(str(shared)) if shared else None,
            trash=Path(str(trash)) if trash else None,
            key_format=key_format,
            worker_cwd=Path(str(worker_cwd)) if worker_cwd else None)
    else:
        role_specs = {
            "worker": {"marker": "worker.py",
                       "binding_subset": {"queue": str(queue_path),
                                          "key_file": str(key_path)}},
            "cleaner": {"marker": "cleaner.py"},
        }
    return (queue_path, key_path, key_format,
            Path(state_dir) if state_dir else None, role_specs)


def read_snapshot(queue, key, state_dir, recent, role_specs):
    return model.build_snapshot(queue, key, state_dir, recent_limit=recent,
                                role_specs=role_specs)


def show_once(queue: Path, key: bytes, state_dir: Path | None,
              recent: int, as_json: bool,
              interval: float | None = None,
              role_specs: dict | None = None) -> None:
    snapshot = read_snapshot(queue, key, state_dir, recent, role_specs)
    if as_json:
        print(model.snapshot_json(snapshot))
    else:
        print(table.render_table({"primary": snapshot}, table.checkout_revision(ROOT),
                                 recent, interval), end="")


def configured_inputs(args, raw):
    """Reuse the operator's pure config normalization, never its launch path."""
    if any(v is not None for v in (args.queue, args.key_file, args.key_format, args.state_dir)):
        raise ValueError("queue-set-config-does-not-accept-single-queue-overrides")
    configs, _ = operator_config.normalized(raw, ROOT.resolve())
    inputs = {}
    for name, config in configs.items():
        queue, key_file, state = map(Path, (config["queueDir"], config["keyFile"], config["stateDir"]))
        specs = model._proc.role_identities(
            config, worker_dir=Path(config["workerDir"]), queue=queue,
            key_file=key_file, shared=Path(config["sharedDir"]),
            trash=Path(config["trashDir"]), key_format=config["keyFormat"],
            worker_cwd=Path(config["workerCwd"]))
        key = model._bridge.load_key(str(key_file), config["keyFormat"], str(queue))
        inputs[name] = (queue, key, state, specs)
    return configs, inputs


def set_snapshot(configs, inputs, recent):
    snapshots = {name: read_snapshot(queue, key, state, recent, specs)
                 for name, (queue, key, state, specs) in inputs.items()}
    return table.combined(snapshots, configs, table.checkout_revision(ROOT))


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        validate_options(args)
        raw = _load_config(Path(args.config)) if args.config else None
        multi = raw is not None and ("queues" in raw or "schema" in raw)
        if multi:
            configs, inputs = configured_inputs(args, raw)
        else:
            queue, key_file, key_format, state_dir, role_specs = resolve(args, raw)
            key = model._bridge.load_key(str(key_file), key_format, str(queue))
    except (ValueError, TypeError, KeyError, OSError, model._bridge.BridgeError):
        return _fail("configuration or key unavailable/invalid")
    try:
        if multi:
            if args.json:
                print(json.dumps(set_snapshot(configs, inputs, args.recent),
                                 ensure_ascii=False, indent=2, sort_keys=True))
                return 0
            def frame():
                snap = set_snapshot(configs, inputs, args.recent)
                return table.render_table(snap["queues"], snap["revision"], args.recent,
                                          None if args.once else args.interval)
        else:
            if args.once or args.json:
                show_once(queue, key, state_dir, args.recent, args.json, role_specs=role_specs)
                return 0
            def frame():
                snapshot = read_snapshot(queue, key, state_dir, args.recent, role_specs)
                return table.render_table({"primary": snapshot}, table.checkout_revision(ROOT),
                                          args.recent, args.interval)
        if args.once:
            print(frame(), end="")
        elif table.watch(frame, args.interval) is False:
            print("continuous refresh unavailable; one snapshot shown", file=sys.stderr)
        return 0
    except KeyboardInterrupt:
        print("screen stopped (queue untouched).", file=sys.stderr)
        return 0
    except (OSError, model._bridge.BridgeError):
        print("screen lost the queue; re-run to resume.", file=sys.stderr)
        return 0
    except Exception:
        # Never echo exception payloads, paths or private command diagnostics.
        print("screen error: unexpected observation failure", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
