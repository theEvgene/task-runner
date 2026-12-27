"""Windows offline benchmark. Run from repo root with python -I and sample count."""
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

scripts = Path.cwd() / "scripts"
sys.path.insert(0, str(scripts / "lenovo_worker"))
import worker


def sample(root):
    queue = root / "queue"
    jobs = queue / "jobs"
    jobs.mkdir(parents=True)
    (queue / "results").mkdir()
    key = root / "fixture.bin"
    key.write_bytes(b"x" * 32)
    config = root / "config.json"
    config.write_text(json.dumps(dict(queue_dir=str(queue), key_file=str(key),
        dell_python=sys.executable, lenovo_jira_working_dir=str(root),
        jira_instance="offline.invalid", wait_seconds=8, poll_seconds=0.1)))
    env = {k: v for k, v in os.environ.items()
           if k.upper() in {"PATH", "SYSTEMROOT", "TEMP", "TMP", "COMSPEC", "PATHEXT"}}
    env.update(T_JIRA_BRIDGE_CONFIG=str(config), USERPROFILE=str(root),
               T_OPERATION_TIMINGS_FILE=str(root / "timings.jsonl"))
    marks = []
    original = worker.bridge.publish

    def publish(directory, *args):
        path = original(directory, *args)
        if Path(directory).name in ("claims", "starts"):
            marks.append(time.perf_counter())
        return path

    def observe():
        while time.perf_counter() - launch < 15:
            if any(jobs.glob("*.json")):
                visible.append(time.perf_counter())
                return
            time.sleep(.001)

    visible = []
    launch = time.perf_counter()
    cli = subprocess.Popen(["node", str(scripts / "t-jira.mjs"), "--mode", "bridge",
        "read-fields", "--issue", "LEL-9", "--fields", "summary"],
        env=env, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    observer = threading.Thread(target=observe)
    observer.start()
    # Never execute the submitted command. Keep real containment and start hook.
    scan = worker.run_once

    def bounded_scan(*args):
        if time.perf_counter() - launch > 15 or cli.poll() is not None:
            raise RuntimeError("CLI did not deliver a job")
        return scan(*args)

    try:
        with patch.object(worker, "_effective_command", return_value="echo {}"), \
                patch.object(worker, "run_once", bounded_scan), \
                patch.object(worker.bridge, "publish", publish):
            worker.main(["--queue", str(queue), "--key-file", str(key),
                         "--poll", "2", "--max-jobs", "1"])
    finally:
        output = cli.communicate(timeout=15)[0]
        observer.join()
    if len(marks) != 2 or not visible or visible[0] > marks[0]:
        raise RuntimeError(output)
    points = [launch, *visible, *marks]
    return [round(1000 * (b-a), 3) for a, b in zip(points, points[1:])]


if __name__ == "__main__":
    rows = []
    for _ in range(int(sys.argv[1])):
        with tempfile.TemporaryDirectory() as temp:
            rows.append(sample(Path(temp)))
    print(json.dumps(dict(samples_ms=rows, medians_ms=list(map(statistics.median, zip(*rows))))))
