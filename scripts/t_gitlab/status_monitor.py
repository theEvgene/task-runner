"""Bounded polling for a SHA-pinned status observation."""

import time


def monitor_status(observe, max_polls):
    """Return the first terminal observation, or the last running observation."""
    if max_polls < 1:
        raise ValueError("max_polls must be positive")
    for _ in range(max_polls):
        result = observe()
        if result.get("verdict") != "running":
            return result
    return result


def monitor_gate(observe, max_polls, interval_seconds):
    """Pace gate observations and stop immediately at a terminal result."""
    def paced():
        nonlocal first
        if not first:
            time.sleep(interval_seconds)
        first = False
        result, code = observe()
        verdict = result.get("verdict")
        state = "running" if verdict == "pending" else "terminal"
        return {"verdict": state, "result": result, "code": code}
    first = True
    observation = monitor_status(paced, max_polls)
    return observation["result"], observation["code"]
