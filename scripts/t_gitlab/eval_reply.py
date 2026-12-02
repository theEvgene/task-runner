"""Offline agent scenarios for uncertain and acknowledged reply writes."""


def check_reply_recovery(harness, mr_url, call, record):
    harness.discussions[0]["notes"][0]["resolved"] = False
    harness.drop_next_reply_error = True
    c_drop, _ = call(["reply", "--url", mr_url, "--discussion-id", "d-open-1", "--body", "Unique reconciled message.", "--op-id", "op-eval-rec"])
    posts_before = harness.post_count
    c_rec, rec_out = call(["resume", "--op-id", "op-eval-rec"])
    posts_after = harness.post_count
    record(
        "op_id_reconcile_no_duplicate",
        c_drop == c_rec == 5 and rec_out.get("error", {}).get("code") == "reply_ownership_unconfirmed"
        and rec_out.get("applied") is None and not rec_out.get("verified")
        and not rec_out.get("note_url") and posts_after == posts_before,
        expected_calls=2, error_recovery=True,
    )

    acknowledged_id = harness.next_id + 1
    harness.delayed_reply_id = acknowledged_id
    posts_before = harness.post_count
    reply = ["reply", "--url", mr_url, "--discussion-id", "d-open-1", "--body", "Delayed readback.", "--op-id", "op-eval-ack"]
    delayed, _ = call(reply)
    recovered, receipt = call(["resume", "--op-id", "op-eval-ack"])
    replayed, cached = call(reply)
    record("acknowledged_reply_recovery", delayed == 5 and recovered == replayed == 0
           and all(r.get("verified") and r.get("acknowledged_note_id") == acknowledged_id
                   and r.get("note_url") == f"{mr_url}#note_{acknowledged_id}" for r in (receipt, cached))
           and harness.post_count == posts_before + 1, expected_calls=3, error_recovery=True)
