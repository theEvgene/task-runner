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
        [--interval 5] [--recent 10] [--scan-timeout 30] [--once] [--json]

Exit codes: 0 = screen shown (even with connection lost: the loss itself is
the truthful result); 1 = unexpected screen error or slow-scan timeout (the
watch aborts; the queue is untouched); 2 = refused (invalid configuration,
key unavailable/invalid, or share unavailable/SMB unreachable).
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "lan_bridge"))

import queue_status as model  # noqa: E402
import queue_table as table  # noqa: E402
import operator_config  # noqa: E402

ROOT = HERE.parent.parent
DEFAULT_SCAN_TIMEOUT = 30.0


class ConfigError(ValueError):
    """Invalid configuration or CLI options; message stays path-free."""


class ShareUnavailable(Exception):
    """Queue root missing or SMB share unreachable."""


def _fail(message: str) -> int:
    print(f"screen refused: {message}", file=sys.stderr)
    return 2


def _refuse(category: str, detail: str) -> int:
    return _fail(f"{category}: {detail}")


def _load_config(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ConfigError("config file is missing, unreadable, or not valid JSON") from error
    if not isinstance(data, dict):
        raise ConfigError("config must be a JSON object")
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
    parser.add_argument("--scan-timeout", "--timeout", dest="scan_timeout",
                        type=float, default=DEFAULT_SCAN_TIMEOUT,
                        help="seconds before a slow queue scan times out "
                             "(>0, default 30)")
    parser.add_argument("--once", action="store_true",
                        help="print once instead of watching")
    parser.add_argument("--json", action="store_true",
                        help="print the snapshot JSON instead of text")
    return parser


def validate_options(args):
    if (isinstance(args.interval, bool)
            or not 1 <= float(args.interval) <= 300):
        raise ConfigError("interval must be within [1, 300] seconds")
    if (isinstance(args.recent, bool)
            or not 0 <= int(args.recent) <= 50):
        raise ConfigError("recent must be within [0, 50]")
    timeout = getattr(args, "scan_timeout", DEFAULT_SCAN_TIMEOUT)
    if isinstance(timeout, bool) or not (0 < float(timeout) <= 3600):
        raise ConfigError("scan timeout must be within (0, 3600] seconds")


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
        raise ConfigError("queue and key file are required "
                          "(--queue/--key-file or --config)")
    if key_format not in ("raw", "base64"):
        raise ConfigError("key_format must be raw or base64")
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


class LoadingProgress:
    """Sanitized stderr progress: labels, phases and counts only."""

    def __init__(self, stream=None, min_interval: float = 0.2) -> None:
        self.stream = sys.stderr if stream is None else stream
        self.min_interval = min_interval
        try:
            self.tty = bool(self.stream.isatty())
        except (AttributeError, ValueError, OSError):
            self.tty = False
        self._last: dict = {}
        self._active = False

    def _write(self, text: str) -> None:
        try:
            if self.tty:
                self.stream.write("\r\x1b[2K" + text)
                self._active = True
            else:
                self.stream.write(text + "\n")
            self.stream.flush()
        except (AttributeError, OSError, ValueError):
            pass

    def line(self, text: str, *, key=None, force: bool = True) -> None:
        now = time.monotonic()
        if not force and key is not None:
            last = self._last.get(key)
            if last is not None and now - last < self.min_interval:
                return
        if key is not None:
            self._last[key] = now
        self._write(text)

    def finish(self, text: str | None = None) -> None:
        if self.tty:
            if text:
                self._write(text)
            self._write("\n") if self._active else None
            self._active = False
        elif text:
            self.line(text, force=True)

    def queue_start(self, name: str, index: int, total: int) -> None:
        if total > 1:
            self.line(f"Loading Queue Status: [{index}/{total}] {name} queue...", force=True)
        else:
            self.line("Loading queue status...", force=True)

    def queue_done(self, name: str, index: int, total: int, scan) -> None:
        prefix = f"[{index}/{total}] {name}: " if total > 1 else ""
        scan = scan if isinstance(scan, dict) else {}
        text = (f"{prefix}done: scanned {scan.get('scanned', 0)} of "
                f"{scan.get('candidates', 0)} queue entries")
        if scan.get("skipped"):
            text += f", {scan['skipped']} older skipped for speed"
        self.line(text, force=True)

    def for_queue(self, name: str, index: int, total: int):
        def on_event(event: dict) -> None:
            prefix = f"[{index}/{total}] {name}: " if total > 1 else ""
            phase = event.get("phase")
            if phase == "listing":
                self.line(f"{prefix}scanning: read directory {event.get('done')}/"
                          f"{event.get('total')} ({event.get('folder')})",
                          key=(name, "listing", event.get("folder")), force=True)
            elif phase == "selected":
                text = (f"{prefix}scanning: checking {event.get('scanned')} of "
                        f"{event.get('candidates')} queue entries")
                if event.get("skipped"):
                    text += f" ({event['skipped']} older skipped for speed)"
                self.line(text, force=True)
            elif phase == "scanning":
                done, total_items = event.get("done", 0), event.get("total", 0)
                self.line(f"{prefix}scanning: checked {done}/{total_items} entries",
                          key=(name, "scanning"),
                          force=done == 1 or done == total_items)
        return on_event


def _safe_label(value) -> str:
    text = str(value or "")
    return text if text and all(ch.isalnum() or ch in "_- " for ch in text) else "queue"


def _config_detail(error) -> str:
    if isinstance(error, ConfigError):
        return str(error)
    if isinstance(error, operator_config.Refused):
        reason = str(error)
        if reason and len(reason) <= 80 and all(
                ch.isalnum() or ch in "-_" for ch in reason):
            return f"config rejected ({reason})"
        return "config rejected"
    if isinstance(error, ValueError):
        text = str(error)
        if text and len(text) <= 160 and "\\" not in text:
            return text
    return "configuration structure is invalid"


def _key_detail(error) -> str:
    return {
        "cannot read key": "key file missing or unreadable",
        "invalid key": "key length or encoding is invalid",
        "refusing to use key inside queue or repository":
            "key file must be outside the queue and checkout",
        "key_format must be raw or base64": "key format must be raw or base64",
    }.get(str(error), "key unavailable or invalid")


def _run_bounded(work, timeout_s, label: str):
    if not timeout_s or timeout_s <= 0:
        return work()
    outcome = {}

    def target():
        try:
            outcome["value"] = work()
        except BaseException as error:
            outcome["error"] = error

    thread = threading.Thread(target=target, daemon=True, name="queue-screen-scan")
    thread.start()
    thread.join(float(timeout_s))
    if thread.is_alive():
        raise model.ScanTimeout(label)
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


def _check_queue_available(queue: Path, label: str, timeout_s) -> None:
    def probe():
        return os.stat(queue)

    try:
        info = _run_bounded(probe, timeout_s, label)
    except model.ScanTimeout:
        raise
    except OSError as error:
        raise ShareUnavailable(f"{label} queue path is missing or unreachable") from error
    if not stat.S_ISDIR(info.st_mode):
        raise ShareUnavailable(f"{label} queue path is not a directory")


def read_snapshot(queue, key, state_dir, recent, role_specs,
                  progress=None, timeout_s=None, label="queue"):
    def work():
        try:
            return model.build_snapshot(queue, key, state_dir, recent_limit=recent,
                                        role_specs=role_specs, progress=progress,
                                        timeout_s=timeout_s)
        except model.ScanTimeout as error:
            raise model.ScanTimeout(label) from error

    return _run_bounded(work, timeout_s, label)


def _scan_note(label: str, snapshot: dict) -> str:
    scan = snapshot.get("scan") if isinstance(snapshot, dict) else None
    if not isinstance(scan, dict) or not scan.get("skipped"):
        return ""
    return (f"Scan note: {label} checked {scan.get('scanned', 0)} of "
            f"{scan.get('candidates', 0)} queue entries; {scan['skipped']} older "
            "historical entries skipped for speed.\n")


def _read_single(queue, key, state_dir, recent, role_specs, progress, timeout_s):
    if progress is not None:
        progress.queue_start("queue", 1, 1)
    snapshot = read_snapshot(
        queue, key, state_dir, recent, role_specs,
        progress=None if progress is None else progress.for_queue("queue", 1, 1),
        timeout_s=timeout_s, label="queue")
    if progress is not None:
        progress.queue_done("queue", 1, 1, snapshot.get("scan"))
        progress.finish()
    return snapshot


def show_once(queue: Path, key: bytes, state_dir: Path | None,
              recent: int, as_json: bool,
              interval: float | None = None,
              role_specs: dict | None = None,
              progress=None, timeout_s=None) -> None:
    snapshot = _read_single(queue, key, state_dir, recent, role_specs,
                            progress, timeout_s)
    if as_json:
        print(model.snapshot_json(snapshot))
    else:
        text = table.render_table({"primary": snapshot}, table.checkout_revision(ROOT),
                                  recent, interval)
        print(text + _scan_note("primary", snapshot), end="")


def configured_inputs(args, raw):
    """Reuse the operator's pure config normalization, never its launch path."""
    if any(v is not None for v in (args.queue, args.key_file, args.key_format, args.state_dir)):
        raise ConfigError("queue-set config does not accept single-queue overrides")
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


def set_snapshot(configs, inputs, recent, progress=None, timeout_s=None):
    snapshots = {}
    names = list(inputs)
    for index, name in enumerate(names, 1):
        queue, key, state, specs = inputs[name]
        if progress is not None:
            progress.queue_start(name, index, len(names))
        snapshot = read_snapshot(
            queue, key, state, recent, specs,
            progress=None if progress is None else progress.for_queue(
                name, index, len(names)),
            timeout_s=timeout_s, label=name)
        if progress is not None:
            progress.queue_done(name, index, len(names), snapshot.get("scan"))
        snapshots[name] = snapshot
    return table.combined(snapshots, configs, table.checkout_revision(ROOT))


def _timeout_message(label: str, timeout_s: float) -> None:
    print(f"screen timeout: slow queue scan timed out for {_safe_label(label)} "
          f"(exceeded {timeout_s:g}s; nothing changed; check the share or "
          "raise --scan-timeout)", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        validate_options(args)
        raw = _load_config(Path(args.config)) if args.config else None
        multi = raw is not None and ("queues" in raw or "schema" in raw)
        if multi:
            configs, inputs = configured_inputs(args, raw)
            for name, (queue, _, _, _) in inputs.items():
                _check_queue_available(queue, name, args.scan_timeout)
        else:
            queue, key_file, key_format, state_dir, role_specs = resolve(args, raw)
            key = model._bridge.load_key(str(key_file), key_format, str(queue))
            _check_queue_available(queue, "queue", args.scan_timeout)
    except model.ScanTimeout as error:
        _timeout_message(str(error), args.scan_timeout)
        return 1
    except ShareUnavailable as error:
        return _refuse("share unavailable (SMB unreachable or queue path missing)",
                       str(error))
    except operator_config.Refused as error:
        return _refuse("invalid configuration", _config_detail(error))
    except ConfigError as error:
        return _refuse("invalid configuration", str(error))
    except ValueError as error:
        return _refuse("invalid configuration", _config_detail(error))
    except (TypeError, KeyError, AttributeError):
        return _refuse("invalid configuration", "configuration structure is invalid")
    except model._bridge.BridgeError as error:
        return _refuse("key unavailable or invalid", _key_detail(error))
    except OSError:
        return _refuse("share unavailable (SMB unreachable or queue path missing)",
                       "config or queue path is unreadable")
    progress = LoadingProgress()
    try:
        if multi:
            if args.json:
                result = set_snapshot(configs, inputs, args.recent,
                                      progress=progress, timeout_s=args.scan_timeout)
                progress.finish()
                print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
                return 0

            def frame():
                snap = set_snapshot(configs, inputs, args.recent,
                                    progress=progress, timeout_s=args.scan_timeout)
                progress.finish()
                text = table.render_table(snap["queues"], snap["revision"], args.recent,
                                          None if args.once else args.interval)
                notes = "".join(_scan_note(name, snap["queues"][name])
                                for name in sorted(snap["queues"]))
                return text + notes
        else:
            if args.once or args.json:
                show_once(queue, key, state_dir, args.recent, args.json,
                          role_specs=role_specs, progress=progress,
                          timeout_s=args.scan_timeout)
                return 0

            def frame():
                snapshot = _read_single(queue, key, state_dir, args.recent,
                                        role_specs, progress, args.scan_timeout)
                text = table.render_table({"primary": snapshot},
                                          table.checkout_revision(ROOT),
                                          args.recent, args.interval)
                return text + _scan_note("primary", snapshot)
        if args.once:
            print(frame(), end="")
        elif table.watch(frame, args.interval) is False:
            print("continuous refresh unavailable; one snapshot shown", file=sys.stderr)
        return 0
    except model.ScanTimeout as error:
        progress.finish()
        _timeout_message(str(error), args.scan_timeout)
        return 1
    except KeyboardInterrupt:
        progress.finish()
        print("screen stopped (queue untouched).", file=sys.stderr)
        return 0
    except (OSError, model._bridge.BridgeError):
        progress.finish()
        print("screen lost the queue: share unavailable or SMB unreachable; "
              "re-run to resume.", file=sys.stderr)
        return 0
    except Exception:
        progress.finish()
        # Never echo exception payloads, paths or private command diagnostics.
        print("screen error: unexpected observation failure", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
