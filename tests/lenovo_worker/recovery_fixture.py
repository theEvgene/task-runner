"""Native recovery fixtures need an absent tree, not just an exited root."""
import subprocess
import sys

import job_tree
import proc


def dead_pid(case):
    # Keep each Popen (and its Windows process handle) until test cleanup.
    # A Toolhelp row may still name an absent PID as its parent. Select
    # another fixture identity before signing anything, never retry recovery.
    for _ in range(8):
        process = subprocess.Popen([sys.executable, "-c", "pass"])
        case.addCleanup(process.wait, timeout=60)
        case.assertEqual(process.wait(timeout=60), 0)
        case.assertFalse(proc.is_alive(process.pid))
        descendants = job_tree.descendants(process.pid)
        if not descendants:
            return process.pid
    case.fail(f"No empty fixture tree, last PID {process.pid} has {descendants}")
