"""Free command recovery from synthetic reproductions of observed CLI errors."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import tempfile

import replay

LAN = "t-lan"
JIRA = "t-jira"
GL = "t-gitlab"
# Case ID, request, broken operation, minimal correction.
CASES = [
    ("lan-diag", "Diagnose the primary queue.", "diag --target primary", "diagnose --target primary"),
    ("lan-submit", "Get machine-readable help for sending a generic short job.",
     "submit --help --json", "run --help --json"),
    ("lan-worker", "Get JSON help for checking the worker.",
     "verify-worker --help --json", "worker-verify --help --json"),
    ("lan-profiles", "Inspect all configured queues in one invocation.",
     "profiles", "diagnose --all-targets"),
    ("lan-read", "Get JSON help for checking a job's status.",
     "read --help", "status --help --json"),
    ("lan-argument", "Run Get-NetFirewallProfile -PolicyStore ActiveStore on primary.",
     "run --target primary --command Get-NetFirewallProfile -PolicyStore ActiveStore",
     ["run", "--target", "primary", "--command", "Get-NetFirewallProfile -PolicyStore ActiveStore"]),
    ("gitlab-mr", "Show help for the GitLab MR overview.",
     "mr get --help", "overview --help"),
    ("jira-fields", "Validate reading summary and status for LEL-1 offline.",
     "validate --target-command read-fields --issue LEL-1",
     "validate --target-command read-fields --issue LEL-1 --fields summary,status"),
    ("jira-transition", "Validate this transition offline using operation ID test-123.",
     "validate --target-command transition --issue LEL-1 --transition-id 31 --target-column 101",
     "validate --target-command transition --issue LEL-1 --transition-id 31 --target-column 101 --op-id test-123"),
]
PROGRAM = {LAN: [sys.executable, "scripts/t-lan.py"], GL: [sys.executable, "scripts/t-gitlab.py"],
           JIRA: ["node", "scripts/t-jira.mjs"]}


def invoke(cli, flags):
    if flags[0] != "validate" and "--help" not in flags:
        raise ValueError("only offline validation or help is permitted")
    return subprocess.run(PROGRAM[cli] + flags, cwd=replay.ROOT, capture_output=True, timeout=30)


def prepare(case):
    key, request, bad, good = case
    cli = JIRA if bad.startswith("validate ") else GL if bad.startswith("mr ") else LAN
    args = good.split() if isinstance(good, str) else good
    # Fixed fixtures only. Even the broken run uses offline validation.
    broken = bad.split()
    check = args
    if args[0] in ("diagnose", "run") and "--help" not in args:
        check = ["validate", "--target-command", *args]
    if broken[0] == "run":
        broken = ["validate", "--target-command", *broken]
    probe = broken if broken[0] == "validate" or "--help" in broken else broken + ["--help", "--json"]
    failure = invoke(cli, probe)
    raw = (failure.stdout or failure.stderr).decode().strip()
    if cli == GL or bad == "read --help":
        message = raw.splitlines()[0]
        assert_message = "Unknown command: " + broken[0]
    else:
        message = json.loads(raw)["error"]["message"]
        assert_message = {"run": "Invalid CLI arguments", "validate": (
            "--fields is required" if "read-fields" in bad else "--op-id is required"
        )}.get(bad.split()[0], "Unknown command: " + bad.split()[0])
    success = invoke(cli, check)
    if (failure.returncode == 0 or message != assert_message or success.returncode
            or not success.stdout.strip() or ("validate" in check and json.loads(success.stdout)["ok"] is not True)):
        raise ValueError(f"incomplete preflight {key}: {message}")
    return key, request, [cli, *broken], message, [cli, *args]


def score(answer, expected):
    if not isinstance(answer, list) or not all(isinstance(s, str) for s in answer):
        return "format"
    if answer[:2] != expected[:2]:
        return "operation"
    def options(argv):
        it = iter(argv[2:])
        return sorted((flag, "" if flag in ("--json", "--help", "--all-targets") else next(it, None))
                      for flag in it)
    if len(answer) != len(expected):
        return "arguments"
    try:
        return "pass" if options(answer) == options(expected) else "arguments"
    except TypeError:
        return "arguments"


def exercise(fixture, files):
    key, request, broken, error, expected = fixture
    prompt = "\n".join(f"# {k}\n{v}" for k, v in files.items() if k != "system.md")
    prompt += f"\nRequest: {request}\nPrevious argv: {json.dumps(broken)}\nError: {error}"
    result = dict(id=key, previous=broken, error=error, prompt_sha256=replay.digest(prompt), status="incomplete")
    command = ["codex", *replay.FLAGS, "-c", "developer_instructions=" + json.dumps(files["system.md"]), "-"]
    try:
        with tempfile.TemporaryDirectory() as cwd:
            proc = subprocess.run(command, cwd=cwd, input=prompt.encode(), capture_output=True, timeout=180)
        events = [json.loads(line) for line in proc.stdout.splitlines()]
        status = replay.grade([None]*6, events, proc.returncode)
        # v1 checks the event envelope and also compares a decision object.
        # Neither decision verdict is an argv verdict.
        if status in ("wrong", "pass"):
            msg, = [e["item"]["text"] for e in events if e["type"] == "item.completed"
                    and e["item"]["type"] == "agent_message"]
            answer = json.loads(msg)
            status = score(answer, expected)
            if isinstance(answer, list) and status != "format":
                result["argv"] = [s if s in expected + broken else "<other>" for s in answer]
        result["status"] = status
    except (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.TimeoutExpired) as exc:
        result["error_type"] = type(exc).__name__
    print(key, result["status"], flush=True)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", type=Path)
    args = parser.parse_args()
    files = replay.context(True)
    files["argv.md"] = ("Return only one minimal JSON array of strings for the requested command starting "
                        "with the logical t-* name, separate flag and value tokens, no wrapper or extra flags. "
                        "Use validate only for explicit offline validation requests. Do not execute.")
    with ThreadPoolExecutor(5) as pool:
        try:
            fixtures = list(pool.map(prepare, CASES))
        except (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.TimeoutExpired) as exc:
            print("Incomplete preflight", type(exc).__name__, file=sys.stderr)
            raise SystemExit(2) from exc
        if not args.live:
            print(json.dumps(fixtures, indent=2))
            return
        with args.live.open("x", encoding="utf-8") as out:
            rows = list(pool.map(lambda f: exercise(f, files), fixtures))
            json.dump(dict(schema="fleet-recovery/2", model="CLI default", flags=replay.FLAGS,
                           context={k: replay.digest(v) for k,v in files.items()}, rows=rows), out, indent=2)
            if any(r["status"] in ("unexpected_tool", "incomplete") for r in rows):
                raise SystemExit(2)
            if any(r["status"] != "pass" for r in rows):
                raise SystemExit(1)


if __name__ == "__main__":
    main()
