"""Compare the original final overlay with a task identity clarification."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import random
import sys
from functools import partial

import receipts
import replay


def cases(independent=False):
    if independent:
        return replay.paired_cases("independent")
    return [case for name in ("receipts", "controls")
            for case in replay.paired_cases(name)
            if case[0] in ("ready", "anchor", "swap", "reverse", "drift")]


def context(arm, *, historical=False):
    files = replay.historical() if historical else replay.context(True)
    read = replay.archived if historical else lambda name: replay.read(replay.HERE / name)
    del files["argv.md"]
    files["format"] = read("receipt-format.md")
    files["overlay"] = read("receipt-final.md")
    if arm == "target":
        files["overlay"] += "\n" + read("receipt-target.md")
    return files


def plan(independent=False):
    selected = cases(independent)
    jobs = [(arm, i, case) for arm in ("final", "target")
            for i in range(3) for case in selected]
    random.Random(1227).shuffle(jobs)
    return jobs


def exercise(job, contexts):
    arm, i, case = job
    files = contexts[arm]
    return dict(arm=arm, repeat=i, context=replay.digest(files), model=receipts.MODEL,
                **receipts.exercise(case, files))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", type=Path)
    parser.add_argument("--independent", action="store_true")
    args = parser.parse_args()
    stage = "receipt fixtures"
    try:
        jobs = plan(args.independent)
        stage = "trial output"
        if args.live and args.live.exists():
            raise FileExistsError
        stage = "receipt contexts"
        if args.live:
            contexts = {arm: context(arm) for arm in ("final", "target")}
    except (OSError, ValueError) as exc:
        stage = str(exc) if isinstance(exc, replay.FixtureError) else stage
        print(f"Incomplete preflight for {stage} [{type(exc).__name__}]", file=sys.stderr)
        return 2
    if not args.live:
        print(len(jobs), "trials", replay.digest(jobs))
        return 0
    statuses = set()
    try:
        with args.live.open("x", encoding="utf-8") as out, ThreadPoolExecutor(5) as pool:
            for index in range(0, len(jobs), 5):
                batch = list(pool.map(partial(exercise, contexts=contexts), jobs[index:index+5]))
                for row in batch:
                    print(json.dumps(row), file=out, flush=True)
                    statuses.add(row["status"])
                if all(row["status"] == "incomplete" for row in batch):
                    return 2
    except OSError as exc:
        print(f"Incomplete trial output [{type(exc).__name__}]", file=sys.stderr)
        return 2
    if statuses & {"incomplete", "unexpected_tool"}:
        return 2
    return int(statuses != {"pass"})


if __name__ == "__main__":
    raise SystemExit(main())
