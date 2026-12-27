"""Replay redacted Windows charmap failures without relying on process locale."""
import json
from pathlib import Path


def reproduce(case):
    n, value = case["offset"], case["value"]
    codec = case["codec"]
    if codec != "cp1252":
        raise ValueError("unexpected codec")
    if case["error"].startswith("UnicodeDecodeError:"):
        data = b"a" * (n - 1) + b"\xd0" + bytes([value])
        if data.decode("utf-8").encode("utf-8") != data:
            raise ValueError("lossy decode")
        operation = lambda: data.decode(codec)
    else:
        data = "a" * n + chr(value)
        if data.encode("utf-8").decode("utf-8") != data:
            raise ValueError("lossy encode")
        operation = lambda: data.encode(codec)
    try:
        operation()
    except UnicodeError as exc:
        if exc.start == n and f"{type(exc).__name__}: {exc}" == case["error"]:
            return
        raise
    raise ValueError("expected charmap failure")


def main():
    path = Path(__file__).with_name("encoding-cases.json")
    cases = json.loads(path.read_bytes())["cases"]
    if len(cases) != 5 or len({c["record_sha256"] for c in cases}) != 5:
        raise ValueError("need five independent records")
    for case in cases:
        reproduce(case)
    print("5 exact charmap failures reproduced, 5 UTF-8 round trips passed")


if __name__ == "__main__":
    main()
