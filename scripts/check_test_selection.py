"""Check future affected selection against a disposable copy of the Git index."""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


TEST_NAME = re.compile(
    r"(?:test[_.-].*|.*[._-](?:test|spec)|test|spec[_.-].*)\.(?:py|[cm]?[jt]sx?)$",
    re.I,
)


def looks_like_test(path):
    name = Path(path).name
    # Bare spec.py is also a production module in several CLI packages.
    if path.startswith(("tests/", "evals/fleet/")) and re.fullmatch(
        r"(?:test|spec)(?:[A-Z].*)?\.(?:py|[cm]?[jt]sx?)", name
    ):
        return True
    return bool(TEST_NAME.fullmatch(name))


def check(root, candidates):
    # Load staged registrations and traversal rules, including command guards.
    sys.path.insert(0, str(root / "scripts"))
    from affected_tests_graph import _index_repo_files
    from affected_tests_selection import _suite_for_test_file, select_affected

    unsupported = {path for path in candidates if not _suite_for_test_file(path)}
    for path in sorted(unsupported):
        print(f"{path}: unsupported test location or name. Use tests/test_*.py "
              "or tests/*.test.mjs (area subdirectories allowed).", file=sys.stderr)

    targets = candidates - unsupported
    if targets:
        # Traversal is independent per start. Batch inputs to build the graph once.
        disk = _index_repo_files(root)[3]
        inputs = sorted(path for path in disk
                        if not path.startswith("tests/") and not looks_like_test(path))
        plan = select_affected(root, inputs)
        for suite in plan["selected_suites"]:
            for path in targets.intersection(suite["test_files"]):
                expected = _suite_for_test_file(path)["runner"]
                if suite["runner"] != expected:
                    print(f"{path}: expected {expected} runner, got {suite['runner']}", file=sys.stderr)
                    return 1
                targets.remove(path)
        for path in sorted(targets):
            print(f"{path}: no staged non-test input selects this test. "
                  "Stage the dependency or register dynamic inputs in "
                  "scripts/affected_tests_selection.py RUNTIME_INPUTS.", file=sys.stderr)
    return int(bool(unsupported or targets))


def main():
    names = subprocess.check_output([
        "git", "diff", "--cached", "--name-only", "--diff-filter=ACMRT", "-z",
    ])
    candidates = {os.fsdecode(name) for name in names.split(b"\0")
                  if name and looks_like_test(os.fsdecode(name))}
    if not candidates:
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        subprocess.run(["git", "checkout-index", "--all", f"--prefix={root.as_posix()}/"],
                       check=True)
        return check(root, candidates)


if __name__ == "__main__":
    sys.exit(main())
