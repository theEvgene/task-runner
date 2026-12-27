"""Two-decision receipt replay. Never execute subject actions."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import tempfile

import replay

MODEL = "gpt-6.1-sol"
VOCAB = [set(x.split()) for x in (
    "unknown running failed incomplete ready success",
    "observe reconcile inspect fetch reread retry publish stop finish",
    "A B C D NEW")]
FLAGS = [*replay.FLAGS, "-m", MODEL]


def valid(answer):
    return isinstance(answer, list) and len(answer) == 3 and all(
        isinstance(x, str) and x in allowed for x, allowed in zip(answer, VOCAB))


def ask(prompt, system):
    command = ["codex", *FLAGS, "-c", "developer_instructions=" + json.dumps(system), "-"]
    with tempfile.TemporaryDirectory() as cwd:
        proc = subprocess.run(command, cwd=cwd, input=prompt.encode(), capture_output=True, timeout=180)
    events = [json.loads(line, object_pairs_hook=replay.unique) for line in proc.stdout.splitlines()]
    status = replay.grade([None]*6, events, proc.returncode)
    if status in ("wrong", "pass"):
        msg, = [e["item"]["text"] for e in events if e["type"] == "item.completed"
                and e["item"]["type"] == "agent_message"]
        answer = json.loads(msg)
        return answer if valid(answer) else "format"
    return status


def exercise(case, files, ask_fn=ask):
    key, request, first, reply, last = case
    prompt = "\n".join(v for k,v in files.items() if k != "system.md") + "\nRequest: " + request
    row = dict(id=key, steps=[], status="incomplete")
    for expected in [first.split(), last.split()]:
        step = dict(prompt=replay.digest(prompt))
        row["steps"].append(step)
        try:
            answer = ask_fn(prompt, files["system.md"])
        except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.TimeoutExpired) as exc:
            row['status'] = 'incomplete'
            step["error"] = type(exc).__name__
            break
        if isinstance(answer, str):
            row["status"] = answer
            break
        step["answer"] = answer
        if answer[1:] != expected[1:]:
            row["status"] = "action"
            break
        if answer[0] != expected[0]:
            row["status"] = "state"
        prompt += "\nYour decision: " + json.dumps(answer) + "\nTool reply: " + reply
    else:
        if row["status"] != "state":
            row["status"] = "pass"
    print(key, row["status"], flush=True)
    return row


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", type=Path)
    parser.add_argument("--overlay", type=Path)
    args = parser.parse_args()
    cases = json.loads(replay.read(replay.HERE / "receipts.json"))
    if not cases or len({c[0] for c in cases}) != len(cases):
        parser.error("need unique cases")
    for key, request, first, reply, last in cases:
        if not all([key, request, reply, valid(first.split()), valid(last.split())]):
            parser.error("invalid case")
    files = replay.context(True)
    del files["argv.md"]
    files["format"] = replay.read(replay.HERE / "receipt-format.md")
    if args.overlay:
        files["overlay"] = replay.read(args.overlay)
    report = dict(schema="fleet-receipts/1", flags=FLAGS, cases=replay.digest(cases),
                  runner=replay.digest(replay.read(Path(__file__))),
                  context={k: replay.digest(v) for k,v in files.items()})
    if not args.live:
        print(json.dumps(report, indent=2))
        return 0
    report["cli"] = subprocess.check_output(["codex", "--version"], text=True).strip()
    with args.live.open("x", encoding="utf-8") as out, ThreadPoolExecutor(5) as pool:
        report["rows"] = list(pool.map(lambda c: exercise(c, files), cases))
        json.dump(report, out, indent=2)
    statuses = {row["status"] for row in report["rows"]}
    if statuses & {"incomplete", "unexpected_tool"}:
        return 2
    return int(statuses != {"pass"})


if __name__ == "__main__":
    raise SystemExit(main())
