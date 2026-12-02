import json
from unittest.mock import patch

import pytest

from test_slice_discussions_reply import FakeGitLabAPI, _run_cli
from t_gitlab.bridge_runner import fetch_and_reconcile_job, fetch_pending_reconcile_job
from t_gitlab.gitlab_client import GitLabClient
from t_gitlab.state import StateStore

URL = "https://gitlab.corp.internal/platform/task-runner/-/merge_requests/88"


@pytest.mark.parametrize("field", ["op_id", "command", "params"])
def test_foreign_snapshot_never_reads_or_changes_state(tmp_path, field):
    fake = FakeGitLabAPI()
    client = GitLabClient(runner=fake)
    common = ["--state-dir", str(tmp_path), "--log-file", str(tmp_path / "log")]
    for op in ("op-one", "op-two"):
        code, _ = _run_cli(["reply", "--url", URL, "--discussion-id", "disc-bot-1", "--body", op, "--op-id", op] + common, client)
        assert code == 0
    store = StateStore(tmp_path)
    before = store.get_operation("op-one")
    snapshot = {k: before[k] for k in ("op_id", "command", "params", "pre_write")}
    foreign = store.get_operation("op-two")
    snapshot[field] = foreign[field] if field != "command" else "resolve"
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    calls = len(fake.calls)
    code, _ = _run_cli(["resume", "--op-id", "op-one", "--reconcile-file", str(path)] + common, client)
    assert code != 0
    assert len(fake.calls) == calls
    assert store.get_operation("op-one") == before


@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("exit_code", [2, 5])
def test_foreign_error_receipt_is_unknown_without_url_or_resubmit(tmp_path, pending, exit_code):
    store = StateStore(tmp_path)
    rec = store.upsert_operation("op-one", {"command": "reply", "params": {"url": URL, "discussion_id": "disc-bot-1"}, "status": "unknown"})
    receipt = {"command": "reply", "op_id": "op-two", "mr_url": URL, "ok": False, "exit_code": exit_code, "verified": True, "note_url": URL + "#note_902", "note_id": 902}
    args = dict(cfg={"queue_dir": str(tmp_path), "wait": 1, "poll": 1}, store=store, key=b"test")
    with patch("t_gitlab.bridge_runner.bridge.fetch_result", return_value={"status": "completed", "exit_code": 0, "stdout": json.dumps(receipt)}), patch("t_gitlab.bridge_runner.bridge.submit_job") as submit:
        if pending:
            result, code = fetch_pending_reconcile_job(rec_job_id="b" * 32, op_record=rec, **args)
        else:
            result, code = fetch_and_reconcile_job(job_id="b" * 32, op_id="op-one", **args)
    assert code == 5
    assert "note_url" not in result
    assert store.get_operation("op-one")["status"] == "unknown"
    submit.assert_not_called()
