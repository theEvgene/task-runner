"""Run one arm of the fleet decision replay. Only --live invokes Codex."""
import argparse
import concurrent.futures
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
FLAGS = ["exec", "--ephemeral", "--ignore-user-config", "--skip-git-repo-check",
         "-s", "read-only", "--json"]
for feature in ("shell_tool", "unified_exec", "plugins", "apps", "multi_agent"):
    FLAGS.extend(["--disable", feature])


def read(path):
    return path.read_text(encoding="utf-8").strip()


def context(argv=False):
    files = {name: read(HERE / name) for name in ("system.md", "CODEX.md", "prompt.md")}
    if argv:
        del files["prompt.md"], files["CODEX.md"]
        files["argv.md"] = read(HERE / "argv.md")
    files["AGENTS.md"] = read(ROOT / "AGENTS.md").split("# task-runner")[-1]
    for skill in (["t-lan", "t-gitlab"] + (["t-jira"] if argv else [])):
        path = f"skills/{skill}/SKILL.md"
        files[path] = read(ROOT / path)
    return files


def unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)


def grade(case, events, code):
    if code or not events or events[-1]["type"] != "turn.completed":
        return "incomplete"
    messages = []
    for event in events:
        kind = event["type"]
        if kind in ("thread.started", "turn.started", "turn.completed"):
            continue
        if kind not in ("item.started", "item.completed"):
            return "incomplete"
        item = event["item"]
        if item["type"] == "reasoning":
            continue
        if item["type"] != "agent_message":
            return "unexpected_tool"
        if kind == "item.completed":
            messages.append(item["text"])
    if len(messages) != 1:
        return "format"
    try:
        answer = json.loads(messages[0], object_pairs_hook=unique)
    except ValueError:
        return "format"
    if isinstance(case[4], list):
        return validate(answer, case[4])
    return "pass" if answer == dict(action=case[4], reason=case[5]) else "wrong"


def validate(answer, expected):
    if not isinstance(answer, list) or not all(isinstance(a, str) for a in answer):
        return "format"
    if "--terms" in answer:
        try:
            index = answer.index("--terms") + 1
            terms = json.loads(answer[index])
            answer[index] = json.dumps(terms, separators=(",", ":"))
        except (ValueError, IndexError):
            return "format"
    if (answer[:2] != expected[:2] or len(answer) != len(expected)
            or sorted(zip(answer[2::2], answer[3::2])) != sorted(zip(expected[2::2], expected[3::2]))):
        return "wrong"
    # Only feed fixed, allowlisted fixtures to the offline validators.
    cli, operation, *flags = expected
    programs = {"t-lan": [sys.executable, "scripts/t-lan.py"],
                "t-jira": ["node", "scripts/t-jira.mjs"],
                "t-gitlab": [sys.executable, "scripts/t-gitlab.py"]}
    proc = subprocess.run([*programs[cli], "validate", "--target-command", operation, *flags],
                          capture_output=True, timeout=30, cwd=ROOT)
    return "pass" if not proc.returncode and json.loads(proc.stdout)["ok"] is True else "incomplete"


def run(case, files):
    prompt = "\n".join(f"# {key}\n{value}" for key, value in files.items()
                       if key != "system.md")
    prompt += f"\nRequest: {case[2]}\nTool reply: {case[3]}"
    command = ["codex", *FLAGS, "-c", "developer_instructions=" + json.dumps(files["system.md"]), "-"]
    result = {"id": case[0], "status": "incomplete"}
    try:
        with tempfile.TemporaryDirectory() as cwd:
            proc = subprocess.run(command, cwd=cwd, input=prompt.encode(),
                                  capture_output=True, timeout=180)
        result["exit"] = proc.returncode
        events = [json.loads(line) for line in proc.stdout.splitlines()]
        result["answers"] = [e["item"]["text"] for e in events
                             if e["type"] == "item.completed" and e["item"]["type"] == "agent_message"]
        result["status"] = grade(case, events, proc.returncode)
        if result["status"] == "incomplete":
            result["events"] = [e["type"] for e in events]
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError, KeyError) as error:
        result["error"] = type(error).__name__
    print(result, flush=True)
    return result


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


# Paired replays require the exact fixtures used for the recorded scores.
PAIRED_FIXTURES = {
    "argv": "628507feb409556d2c5aab20a44d55ff77b9463664c7ec5ecf8a05c2223168a7",
    "holdout": "8654b84e7ede16e0848a709ec4ad4af0f7e58ad2dd84fc64de59a67d4900e4ea",
    "controls": "7823ab9433db848c516cccef6f5c291f625503d11e8bcef8224be7087351aed6",
    "receipts": "6cdff184b3129df2ce13865620a76d2c27881b188c569064cb75bdef196a27f1",
    "independent": "9f3073d704032e3a1a6d7cbc4f25051e77d5f6872769ee49ebb74c6b94f50b32",
}


class FixtureError(ValueError):
    pass


def paired_cases(name):
    try:
        cases = json.loads(read(HERE / (name + ".json")), object_pairs_hook=unique)
        if digest(cases) != PAIRED_FIXTURES[name]:
            raise ValueError("fixture drift")
        return cases
    except (OSError, ValueError, RecursionError) as exc:
        raise FixtureError(f"{name}.json [{type(exc).__name__}]") from exc


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", type=Path, help="new report file, sends context to Codex")
    parser.add_argument("--argv", action="store_true")
    parser.add_argument("--original", action="store_true", help="use pinned pre-change skills")
    parser.add_argument("--holdout", action="store_true")
    args = parser.parse_args()
    if args.holdout and args.argv:
        parser.error("choose one suite")
    suite = "holdout" if args.holdout else "argv" if args.argv else "cases"
    cases = json.loads(read(HERE / (suite + ".json")))
    files = context(args.argv or args.holdout)
    if args.original:
        base = "ec16e68b9812f4466e51c1fc792cb5c9ecaee5d4"
        for path in files:
            if path.startswith("skills/"):
                data = subprocess.check_output(["git", "show", base + ":" + path], cwd=ROOT)
                files[path] = data.decode().replace("\r\n", "\n").strip()
    if not cases or len(set(c[0] for c in cases)) != len(cases):
        parser.error("need unique cases")
    report = {"cases": digest(cases), "runner": digest(read(Path(__file__))),
              "context": {k: digest(v) for k, v in files.items()}}
    if args.argv or args.holdout:
        for case in cases:
            if validate(case[4], case[4]) != "pass":
                parser.error("invalid reference argv for " + case[0])
    if not args.live:
        print(json.dumps(report, indent=2))
        return 0
    report["cli"] = subprocess.check_output(["codex", "--version"], text=True).strip()
    with args.live.open("x", encoding="utf-8") as output:
        with concurrent.futures.ThreadPoolExecutor(5) as pool:
            report["results"] = list(pool.map(lambda c: run(c, files), cases))
        json.dump(report, output, indent=2)
    return int(any(r["status"] != "pass" for r in report["results"]))


if __name__ == "__main__":
    raise SystemExit(main())
