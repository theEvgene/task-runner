"""Focused tests for t-gitlab update-mr and mr_advisory."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

import pytest

from t_gitlab import bridge_stage, cli, core_mr, core_reconcile, mr_advisory, validate
from t_gitlab.models import EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN_MUTATION, TGitlabError


MR_URL = "https://gitlab.example.com/group/proj/-/merge_requests/42"


class _FakeClient:
    def __init__(self, initial_mr: dict[str, Any], *, readback_override: dict[str, Any] | None = None) -> None:
        self.mr = dict(initial_mr)
        self.readback_override = readback_override
        self.puts: list[tuple[str, str, dict[str, Any]]] = []

    def get(self, host: str, path: str) -> dict[str, Any]:
        if self.puts and self.readback_override is not None:
            return dict(self.readback_override)
        return dict(self.mr)

    def put(self, host: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.puts.append((host, path, dict(payload)))
        self.mr.update(payload)
        if "title" in payload:
            self.mr["draft"] = str(payload["title"]).lstrip().lower().startswith("draft:")
        return dict(self.mr)


def test_update_mr_title_only_preserves_description_and_draft() -> None:
    client = _FakeClient(
        {
            "iid": 42,
            "title": "Draft: Old title",
            "description": "Keep me",
            "draft": True,
            "state": "opened",
            "web_url": MR_URL,
        }
    )
    res, code = core_mr.update_mr(client, mr_url=MR_URL, title="New title")
    assert code == EXIT_OK
    assert res["ok"] is True
    assert res["verified"] is True
    assert res["command"] == "update-mr"
    assert client.puts == [("gitlab.example.com", "/projects/group%2Fproj/merge_requests/42", {"title": "Draft: New title"})]
    assert res["mr"]["title"] == "Draft: New title"
    assert res["mr"]["draft"] is True
    assert client.mr["description"] == "Keep me"
    assert isinstance(res["diagnostics"]["issues"], list)
    assert isinstance(res["diagnostics"]["unknown"], list)


def test_update_mr_empty_description_file_preserves_title_and_draft(tmp_path: Path) -> None:
    desc_file = tmp_path / "desc.md"
    desc_file.write_text("", encoding="utf-8")
    client = _FakeClient(
        {
            "iid": 42,
            "title": "Ready title",
            "description": "Old description",
            "draft": False,
            "state": "opened",
            "web_url": MR_URL,
        }
    )
    res, code = core_mr.update_mr(client, mr_url=MR_URL, description="")
    assert code == EXIT_OK
    assert client.puts == [("gitlab.example.com", "/projects/group%2Fproj/merge_requests/42", {"description": ""})]
    assert client.mr["title"] == "Ready title"
    assert client.mr["description"] == ""
    assert res["mr"]["draft"] is False


def test_update_mr_plan_only_makes_no_writes() -> None:
    client = _FakeClient({"iid": 42, "title": "T", "description": "D", "draft": False})
    res, code = core_mr.update_mr(client, mr_url=MR_URL, title="New", description="Body", plan_only=True)
    assert code == EXIT_OK
    assert res["planned"] is True
    assert res["command"] == "update-mr"
    assert res["fields"] == {"title": "New", "description": "Body"}
    assert client.puts == []


def test_update_mr_readback_mismatch_raises_unknown_mutation() -> None:
    client = _FakeClient(
        {"iid": 42, "title": "Old", "description": "Keep", "draft": False},
        readback_override={"iid": 42, "title": "New", "description": "Mutated!", "draft": False},
    )
    with pytest.raises(TGitlabError) as exc:
        core_mr.update_mr(client, mr_url=MR_URL, title="New")
    assert exc.value.exit_code == EXIT_UNKNOWN_MUTATION


def test_mr_advisory_collect_fails_soft() -> None:
    class _BrokenMR(dict):
        def get(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("boom")

    diag = mr_advisory.collect(None, MR_URL, _BrokenMR())  # type: ignore[arg-type]
    assert isinstance(diag, dict)
    assert isinstance(diag["issues"], list)
    assert isinstance(diag["unknown"], list)
    assert diag["unknown"]


def test_update_mr_cli_validation_and_help_schema(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code = cli.main(["--help", "--json"])
    assert code == EXIT_OK
    schema = json.loads(capsys.readouterr().out)
    names = {c["name"] for c in schema["commands"]}
    assert "update-mr" in names

    code_missing = cli.main(["update-mr", "--url", MR_URL])
    assert code_missing == EXIT_INVALID
    capsys.readouterr()

    desc_file = tmp_path / "empty.md"
    desc_file.write_text("", encoding="utf-8")
    code_plan = cli.main(["update-mr", "--url", MR_URL, "--description-file", str(desc_file), "--plan"])
    assert code_plan == EXIT_OK
    planned = json.loads(capsys.readouterr().out)
    assert planned["planned"] is True
    assert planned["fields"] == {"description": ""}


def test_update_mr_reconcile_op_id() -> None:
    client = _FakeClient({"iid": 42, "title": "Draft: Updated", "description": "", "draft": True})
    res, code = core_reconcile.reconcile_mutation_readback(
        client,  # type: ignore[arg-type]
        {
            "op_id": "op-123",
            "command": "update-mr",
            "params": {"url": MR_URL, "title": "Updated", "description": ""},
            "pre_write": {"was_draft": True},
        },
    )
    assert code == EXIT_OK
    assert res["verified"] is True
    assert res["command"] == "update-mr"


class UpdateMrRegressionTests(unittest.TestCase):
    def _run_plan(self, argv: list[str]) -> tuple[int, dict[str, Any]]:
        import contextlib
        import io

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli.main(argv + ["--plan"])
        return code, json.loads(buf.getvalue())

    def test_title_and_title_file_mutually_exclusive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tf = Path(td) / "title.txt"
            tf.write_text("From file", encoding="utf-8")
            import contextlib
            import io

            with contextlib.redirect_stdout(io.StringIO()):
                code = cli.main(["update-mr", "--url", MR_URL, "--title", "Inline", "--title-file", str(tf)])
            self.assertEqual(code, EXIT_INVALID)

    def test_staged_dell_argv_parsed_on_lenovo_title_clear_and_combined(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dell_dir = root / "dell"
            dell_dir.mkdir()
            desc_file = root / "empty.md"
            desc_file.write_text("", encoding="utf-8")
            cfg = {
                "lenovo_checkout": str(root),
                "lenovo_python": "python",
                "shared_dell_dir": str(dell_dir),
                "shared_lenovo_dir": str(dell_dir),
            }

            cases = [
                (["update-mr", "--url", MR_URL, "--title", "Staged title"], {"title": "Staged title"}),
                (["update-mr", "--url", MR_URL, "--description-file", str(desc_file)], {"description": ""}),
                (
                    ["update-mr", "--url", MR_URL, "--title", "Both title", "--description-file", str(desc_file)],
                    {"title": "Both title", "description": ""},
                ),
            ]
            for idx, (dell_argv, expected_fields) in enumerate(cases):
                code_dell, planned_dell = self._run_plan(dell_argv)
                self.assertEqual(code_dell, EXIT_OK)
                params: dict[str, Any] = {"url": MR_URL, **planned_dell["fields"]}
                if params.get("description") == "":
                    params["explicit_empty_description"] = True
                staged_files: list[Path] = []
                lenovo_argv, _ = bridge_stage.build_lenovo_argv(
                    "update-mr",
                    params,
                    cfg=cfg,
                    op_id=f"op-stage-{idx}",
                    staged_out=staged_files,
                )
                code_lenovo, planned_lenovo = self._run_plan(lenovo_argv[4:])
                self.assertEqual(code_lenovo, EXIT_OK)
                self.assertEqual(planned_lenovo["fields"], expected_fields)

    def test_pre_put_persisted_and_missing_evidence_stays_unknown(self) -> None:
        client = _FakeClient(
            {"iid": 42, "title": "Draft: Old", "description": "Keep", "draft": True, "state": "opened", "web_url": MR_URL}
        )
        captured: list[dict[str, Any]] = []
        _, code = core_mr.update_mr(client, mr_url=MR_URL, title="New", on_before_put=captured.append)
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(captured, [{"was_draft": True, "preserved_description": "Keep"}])

        # Missing pre_write evidence stays unknown
        res_missing, code_missing = core_reconcile.reconcile_mutation_readback(
            client,  # type: ignore[arg-type]
            {"op_id": "op-miss", "command": "update-mr", "params": {"url": MR_URL, "title": "New"}},
        )
        self.assertEqual(code_missing, EXIT_UNKNOWN_MUTATION)
        self.assertFalse(res_missing["ok"])

    def test_mismatch_through_resume_returns_unknown_mutation(self) -> None:
        client = _FakeClient(
            {"iid": 42, "title": "Draft: New", "description": "Mutated!", "draft": True}
        )
        res, code = core_reconcile.reconcile_mutation_readback(
            client,  # type: ignore[arg-type]
            {
                "op_id": "op-mismatch",
                "command": "update-mr",
                "params": {"url": MR_URL, "title": "New"},
                "pre_write": {"was_draft": True, "preserved_description": "Keep"},
            },
        )
        self.assertEqual(code, EXIT_UNKNOWN_MUTATION)
        self.assertFalse(res["ok"])
