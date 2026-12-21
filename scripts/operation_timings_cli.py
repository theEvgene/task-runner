"""Read-only CLI and structured help for operation timings."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from operation_timings import (
    DEFAULT_LONG_WAIT_MS,
    SCHEMA,
    SUMMARY_SCHEMA,
    _ArgumentParser,
    default_journal_path,
    read_events,
)
from operation_timings_summary import summarize

def _load_and_summarize(args: argparse.Namespace) -> dict[str, Any]:
    events = read_events(args.journal)
    summary = summarize(
        events,
        run_id=args.run_id,
        op_id=args.op_id,
        job_id=args.job_id,
        long_wait_ms=getattr(args, "long_wait_ms", DEFAULT_LONG_WAIT_MS),
    )
    summary["journal"] = str(Path(args.journal).expanduser().absolute() if args.journal else default_journal_path())
    return summary


_HELP_COMMANDS = {
    "runs": {
        "description": "List run ids present in the timing journal.",
        "usage": "t-timings runs [--journal PATH] [--json]",
        "options": {
            "--journal": {"type": "string", "required": False, "description": "Journal path override."},
            "--json": {"type": "flag", "required": False, "description": "Machine-readable JSON help/output (default output is JSON)."},
        },
    },
    "summary": {
        "description": "Summarize measured stage intervals, unknown intervals, recoveries and hypotheses.",
        "usage": "t-timings summary [--journal PATH] [--run-id ID] [--op-id ID] [--job-id ID] [--long-wait-ms MS]",
        "options": {
            "--journal": {"type": "string", "required": False, "description": "Journal path override."},
            "--run-id": {"type": "string", "required": False, "description": "Filter by shared launch run id."},
            "--op-id": {"type": "string", "required": False, "description": "Filter by operation id."},
            "--job-id": {"type": "string", "required": False, "description": "Filter by signed job id."},
            "--long-wait-ms": {"type": "number", "required": False, "default": DEFAULT_LONG_WAIT_MS, "description": "Long-wait threshold."},
            "--json": {"type": "flag", "required": False, "description": "Machine-readable JSON help/output (default output is JSON)."},
        },
    },
    "events": {
        "description": "List sanitized timing events matching optional filters.",
        "usage": "t-timings events [--journal PATH] [--run-id ID] [--op-id ID] [--job-id ID]",
        "options": {
            "--journal": {"type": "string", "required": False, "description": "Journal path override."},
            "--run-id": {"type": "string", "required": False, "description": "Filter by shared launch run id."},
            "--op-id": {"type": "string", "required": False, "description": "Filter by operation id."},
            "--job-id": {"type": "string", "required": False, "description": "Filter by signed job id."},
            "--json": {"type": "flag", "required": False, "description": "Machine-readable JSON help/output (default output is JSON)."},
        },
    },
}


def _help_payload(command: str | None = None) -> dict[str, Any]:
    commands = ({command: _HELP_COMMANDS[command]} if command in _HELP_COMMANDS
                else dict(_HELP_COMMANDS))
    return {
        "schema": SCHEMA,
        "ok": True,
        "name": "t-timings",
        "summary": "Read-only, non-interactive timing summary for operations.",
        "usage": ("t-timings <command> [options]" if not command
                  else _HELP_COMMANDS[command]["usage"]),
        "instructions": [
            "Read-only: this CLI never mutates the timing journal or re-runs an operation.",
            "Passive discovery is offline: `--help --json` needs no credentials, host access or network.",
            "Use `runs` first to find a run id, then `summary --run-id <ID>` for measured causes.",
            "`clock_skew.status` and `unknown_intervals` are explicit; unknown intervals are gaps, not zero.",
            "Recovered/cached/reconciled work on the original job is not counted as a new submission.",
            "Output is machine-readable JSON; invalid arguments return JSON with exit code 2.",
        ],
        "commands": commands,
        "workflows": [
            {
                "name": "discover-and-summarize",
                "steps": [
                    "python scripts/t-timings.py --help --json",
                    "python scripts/t-timings.py runs --json",
                    "python scripts/t-timings.py summary --run-id <RUN_ID> --json",
                    "python scripts/t-timings.py events --run-id <RUN_ID> --json",
                ],
                "verification": "summary.ok is true and clock_skew/unknown_intervals are inspected explicitly",
            }
        ],
        "exit_codes": {
            "0": "Success (read-only summary, events, runs or help).",
            "2": "Invalid arguments (stable JSON error; no journal mutation).",
        },
        "permissions": {
            "interactive": False,
            "mutates": False,
            "network": False,
        },
    }


def _format_human_help(payload: dict[str, Any]) -> str:
    lines = [payload["usage"], "", payload["summary"], "", "Instructions:"]
    for item in payload["instructions"]:
        lines.append(f"  - {item}")
    lines.append("")
    lines.append("Commands:")
    for name, spec in payload["commands"].items():
        lines.append(f"  {name}: {spec['description']}")
        lines.append(f"    usage: {spec['usage']}")
        for flag, opt in spec["options"].items():
            tags = [opt["type"]]
            if opt.get("required"):
                tags.append("required")
            if "default" in opt:
                tags.append(f"default:{opt['default']}")
            lines.append(f"    {flag} ({', '.join(tags)})  {opt['description']}")
    lines.append("")
    lines.append("Workflows:")
    for workflow in payload["workflows"]:
        lines.append(f"  {workflow['name']}:")
        for step in workflow["steps"]:
            lines.append(f"    - {step}")
    lines.append("")
    lines.append("Exit codes:")
    for code, text in payload["exit_codes"].items():
        lines.append(f"  {code}: {text}")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(prog="t-timings", description="Read-only operation timing summary")
    parser.add_argument("--journal", help="Timing journal path override")
    parser.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    sub = parser.add_subparsers(dest="command")
    for name in ("summary", "events"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--journal", dest="journal_sub", help="Timing journal path override")
        cmd.add_argument("--run-id")
        cmd.add_argument("--op-id")
        cmd.add_argument("--job-id")
        cmd.add_argument("--json", action="store_true", help="Machine-readable JSON output")
        if name == "summary":
            cmd.add_argument("--long-wait-ms", type=float, default=DEFAULT_LONG_WAIT_MS)
    runs = sub.add_parser("runs")
    runs.add_argument("--journal", dest="journal_sub", help="Timing journal path override")
    runs.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    return parser


def main(argv: list[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if any(item in ("-h", "--help") for item in raw_args):
        command = next((item for item in raw_args if item in _HELP_COMMANDS), None)
        payload = _help_payload(command)
        if "--json" in raw_args:
            print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        else:
            print(_format_human_help(payload))
        return 0
    parser = _build_parser()
    try:
        args = parser.parse_args(raw_args)
    except ValueError as exc:
        print(json.dumps({"schema": SCHEMA, "ok": False, "error": {"code": "invalid_args", "message": str(exc)},
                          "help": "python scripts/t-timings.py --help --json"}))
        return 2
    if getattr(args, "journal_sub", None):
        args.journal = args.journal_sub
    if not args.command:
        args.command = "summary"
        args.run_id = args.op_id = args.job_id = None
        args.long_wait_ms = DEFAULT_LONG_WAIT_MS
    if args.command == "runs":
        events = read_events(args.journal)
        runs = sorted({str(e["run_id"]) for e in events if e.get("run_id")})
        print(json.dumps({"schema": SCHEMA, "ok": True, "runs": runs}, ensure_ascii=False))
        return 0
    summary = _load_and_summarize(args)
    if args.command == "events":
        payload = {"schema": SCHEMA, "ok": True, "filters": summary["filters"], "events": summary["events"]}
    else:
        payload = {**summary, "schema": SCHEMA, "ok": True, "summary_schema": SUMMARY_SCHEMA}
    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
