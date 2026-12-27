"""Replay the three paired command suites. Default mode audits saved trials."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import random
import subprocess
import sys

import recovery
import replay

MODEL = "gpt-6.3-astra"
VERSIONS = {
    "ec16e68b": "ec16e68b9812f4466e51c1fc792cb5c9ecaee5d4",
    "0f7298d4": "0f7298d41dad6922f8c7a96bf3b77edd7bb04893",
    "d8faf1d5": "d8faf1d5cb4e2f7245ccbc6bad640bf981c37241",
}
RECOVERY = ("Return only one minimal JSON array of strings for the requested command starting "
            "with the logical t-* name, separate flag and value tokens, no wrapper or extra flags. "
            "Use validate only for explicit offline validation requests. Do not execute.")


def saved():
    return json.loads(replay.read(replay.HERE / "repeat-1227.json"), object_pairs_hook=replay.unique)


def fixtures():
    return dict(argv=replay.paired_cases("argv"), holdout=replay.paired_cases("holdout"),
                recovery=recovery.CASES)


def plan(inputs=None):
    jobs = []
    for suite, cases in (inputs or fixtures()).items():
        baseline = "0f7298d4" if suite == "recovery" else "ec16e68b"
        for i in range(3):
            for version in (baseline, "d8faf1d5"):
                jobs.extend((suite + "/" + version, i, case[0]) for case in cases)
    random.Random(1227).shuffle(jobs)
    return jobs


def audit(data, inputs=None):
    expected = {}
    for arm, _, key in plan(inputs):
        expected.setdefault(arm, set()).add(key)
    if data["model"] != MODEL:
        raise ValueError("model mismatch")
    arms = data["arms"]
    if not isinstance(arms, dict) or arms.keys() != expected.keys():
        raise ValueError("arm mismatch")
    counts = {}
    for arm, group in arms.items():
        cases = group["trials"]
        if not isinstance(cases, dict) or cases.keys() != expected[arm]:
            raise ValueError("case mismatch")
        counts[arm] = Counter()
        for trials in cases.values():
            if not isinstance(trials, list) or len(trials) != 3:
                raise ValueError("expected three trials")
            for status in trials:
                if status not in ("pass", "wrong", "operation", "arguments", "format"):
                    raise ValueError("invalid or incomplete result")
                counts[arm][status] += 1
    return counts


def contexts(data):
    result = {}
    for arm, group in data["arms"].items():
        suite, version = arm.split("/")
        files = replay.context(True)
        for path in files:
            if path.startswith("skills/"):
                raw = subprocess.check_output(["git", "show", VERSIONS[version] + ":" + path],
                                              cwd=replay.ROOT)
                files[path] = raw.decode().replace("\r\n", "\n").strip()
        if suite == "recovery":
            files["argv.md"] = RECOVERY
        if replay.digest(files) != group["context"]:
            raise ValueError("context drift " + arm)
        result[arm] = files
    return result


def compare(data, output, inputs=None):
    stage = "Git skill contexts"
    try:
        files = contexts(data)
        stage = "command fixtures"
        inputs = inputs or fixtures()
        jobs = plan(inputs)
        cases = {suite: {c[0]: c for c in inputs[suite]}
                 for suite in ("argv", "holdout")}
        cases["recovery"] = {}
        for case in recovery.CASES:
            stage = f"recovery {case[0]} (check Python and Node validators)"
            cases["recovery"][case[0]] = recovery.prepare(case)
    except (OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError) as exc:
        print(f"Incomplete preflight for {stage} [{type(exc).__name__}]", file=sys.stderr)
        return 2

    def run(job):
        arm, i, key = job
        suite = arm.split("/")[0]
        exercise = recovery.exercise if suite == "recovery" else replay.run
        row = exercise(cases[suite][key], files[arm])
        return dict(arm=arm, repeat=i, id=key, model=MODEL, context=replay.digest(files[arm]),
                    status=row["status"])

    statuses = set()
    original = replay.FLAGS
    try:
        replay.FLAGS = [*original, "-m", MODEL]
        with output.open("x", encoding="utf-8") as out, ThreadPoolExecutor(5) as pool:
            for index in range(0, len(jobs), 5):
                with redirect_stdout(io.StringIO()):
                    batch = list(pool.map(run, jobs[index:index+5]))
                for row in batch:
                    print(json.dumps(row), file=out, flush=True)
                    statuses.add(row["status"])
                if all(row["status"] == "incomplete" for row in batch):
                    return 2
    except OSError as exc:
        print(f"Incomplete trial output [{type(exc).__name__}]", file=sys.stderr)
        return 2
    finally:
        replay.FLAGS = original
    return 2 if statuses & {"incomplete", "unexpected_tool"} else int(statuses != {"pass"})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", type=Path)
    parser.add_argument("--check-context", action="store_true")
    args = parser.parse_args()
    stage = "command fixtures"
    try:
        inputs = fixtures()
        stage = "repeat-1227.json"
        evidence = saved()
        print(json.dumps(audit(evidence, inputs), indent=2))
        stage = "trial output"
        if args.live and args.live.exists():
            raise FileExistsError
        if args.check_context and not args.live:
            stage = "Git skill contexts"
            contexts(evidence)
    except (OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError,
            AttributeError, RecursionError) as exc:
        if isinstance(exc, replay.FixtureError):
            stage = str(exc)
        print(f"Incomplete preflight for {stage} [{type(exc).__name__}]", file=sys.stderr)
        raise SystemExit(2)
    if args.live:
        raise SystemExit(compare(evidence, args.live, inputs))
