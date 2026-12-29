"""Optional historical packing detector replay. No job is ever submitted."""
import subprocess
import sys
import types

from replay import ROOT

PINS = [
    ("ee2e9abc1801177bee8b3a6692c838a89d256934", "94de83cde0f7e405baa84696fbe3bb5bac2a712b", "FFFFT"),
    ("15c3c6b373156d430f3a4acd05b48b0143304cf8", "753283fe7a8d63fd84b18d4c9d08dfea1d958230", "TFFFT"),
    ("94e041ae148b5b743f7844829c1cf5b77543cf90", "81e757aa2ac158656b354c838587a534a9a06932", "TTFFT"),
    ("9d4239692840bf893a703a9de1af2b4b7d94f204", "4c3b23b8607853fa4a8a72902176d9c61db83783", "TTTFF"),
]
INPUTS = ["git config --local review.example value", "git remote set-head origin main",
          "git branch --color replay-branch", "git status", "git branch --color --list review-*"]


def check(detector, label, expected):
    actual = "".join("T" if detector(cmd) else "F" for cmd in INPUTS)
    print(label, actual)
    if actual != expected:
        raise SystemExit(1)


def main():
    sys.path.insert(0, str(ROOT / "scripts"))
    from t_lan.packing import _has_git_mutation
    for commit, blob, expected in PINS:
        ref = commit + ":scripts/t_lan/packing.py"
        source = subprocess.check_output(["git", "--no-replace-objects", "show", ref], cwd=ROOT)
        computed = subprocess.check_output(["git", "hash-object", "--stdin"], input=source, cwd=ROOT)
        if computed.decode().strip() != blob:
            raise SystemExit("INCOMPLETE: unexpected source")
        module = types.ModuleType("t_lan.historical")
        module.__package__ = "t_lan"
        exec(compile(source, ref, "exec"), module.__dict__)
        check(module._has_git_mutation, commit, expected)
    check(_has_git_mutation, "working tree", "TTTFF")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ImportError, subprocess.CalledProcessError) as error:
        print("INCOMPLETE", error)
        raise SystemExit(2)
