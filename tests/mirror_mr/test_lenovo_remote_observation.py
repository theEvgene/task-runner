"""Exact remote observations and staged export cleanup, entirely offline."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "mirror_mr"))
import lenovo_mr_export as driver  # noqa: E402

SRC, DST = "Topic/X", "main"
S, T = "refs/heads/" + SRC, "refs/heads/" + DST
A, B, C = "a" * 40, "b" * 40, "c" * 40
PAIR = ("ls-remote", "--heads", "origin", S, T)
OBS = dict(sourceBranch=SRC, targetBranch=DST, sourceSha=A, targetSha=B,
           title="title", description="")


class RemoteObservation(unittest.TestCase):
    def test_exact_names_and_equal_tips(self):
        rows = (f"{C}\trefs/heads/x/{T}\n{C}\t{S.lower()}\n"
                f"{A}\t{T}\n{A.upper()}\t{S}\n{A}\t{S}")
        with patch.object(driver, "git_ok", return_value=(True, rows)) as git:
            refs = driver.resolve({"lenovoCheckout": "."}, dict(OBS, targetSha=A))
        git.assert_called_once_with(Path("."), *PAIR)
        self.assertEqual(refs, {SRC: A, DST: A})

    def test_refusals(self):
        for ok, rows, missing in [
            (True, "", S), (True, f"{B}\t{T}", S),
            (True, f"{C}\t{S}\n{B}\trefs/heads/x/{T}", T),
            (True, f"{A}\t{S.lower()}\n{B}\t{T}", S),
            (False, "x" * 5000, None), (True, f"invalid\t{S}", None),
            (True, f"{B}\t{T}\n{C}\t{T}", None),
        ]:
            with self.subTest(rows=rows[:100]), patch.object(
                    driver, "git_ok", return_value=(ok, rows)):
                with self.assertRaises(driver.Stop) as caught:
                    driver.resolve({"lenovoCheckout": "."}, OBS)
                stop = caught.exception
                if missing:
                    self.assertEqual(stop.reason, "branch-missing")
                    self.assertIn(missing, stop.detail)
                else:
                    self.assertEqual(stop.reason, "remote-unreadable")
                    self.assertLessEqual(len(stop.detail), driver.DETAIL_MAX)

    def test_export_observation_boundaries(self):
        for drift in ("none", "fetch-source", "fetch-target", "api",
                      "final-source", "final-target"):
            with self.subTest(drift=drift), tempfile.TemporaryDirectory() as root:
                self.check_export(Path(root), drift)

    def check_export(self, root, drift):
        request = dict(lenovoCheckout=root, shared=root, token="test", mrUrl="url",
                       mrIid=1, bundleName="bundle", manifestName="manifest")
        calls = []

        def git_ok(checkout, *args):
            if args[0] == "ls-remote":
                calls.append(args)
                src = C if len(calls) > 1 and drift == "final-source" else A
                dst = C if len(calls) > 1 and drift == "final-target" else B
                return True, f"{dst}\t{T}\n{src}\t{S}"
            if args[0] == "fetch":
                calls.append("fetch")
            if args[0] == "bundle":
                return True, f"{A} source\n{B} target"
            return True, ""

        def git(checkout, command, *args):
            if command == "rev-parse":
                side = "source" if "/source^" in args[-1] else "target"
                return C if drift == "fetch-" + side else (A if side == "source" else B)
            self.assertEqual(command, "bundle")
            Path(args[1]).write_bytes(b"fixture")

        after = dict(OBS, sourceSha=C) if drift == "api" else OBS
        with patch.object(driver, "validated", return_value=request), \
                patch.object(driver, "read_mr", side_effect=[OBS, after]) as read, \
                patch.object(driver, "git_ok", git_ok), patch.object(driver, "git", git), \
                patch.object(driver, "emit_result", return_value=0), \
                patch.object(driver, "emit_refused") as refusal:
            code = driver.main(["--request", "fixture", "--request-sha256", A],
                               transport=object())
        self.assertEqual(read.call_count, 1 if drift.startswith("fetch") else 2)
        final = drift == "none" or drift.startswith("final")
        self.assertEqual(calls, [PAIR, "fetch"] + ([PAIR] if final else []))
        if drift == "none":
            self.assertEqual(code, 0)
        else:
            self.assertEqual(code, 1)
            self.assertEqual(refusal.call_args.args[1], "mr-moved")
            self.assertEqual(list(root.iterdir()), [])
