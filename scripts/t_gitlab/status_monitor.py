"""Bounded polling for a SHA-pinned status observation."""


def monitor_status(observe, max_polls):
    """Return the first terminal observation, or the last running observation."""
    if max_polls < 1:
        raise ValueError("max_polls must be positive")
    for _ in range(max_polls):
        result = observe()
        if result.get("verdict") != "running":
            return result
    return result
