"""Summary and hypothesis computation for operation-timings events."""

from __future__ import annotations

from typing import Any

from operation_timings import (
    CLOCK_SKEW_TOLERANCE_MS,
    DEFAULT_LONG_WAIT_MS,
    STAGES,
    SUMMARY_SCHEMA,
    _parse_time,
)

def _interval(event: dict[str, Any]) -> tuple[float, float] | None:
    start = _parse_time(event.get("started_at"))
    duration = event.get("duration_ms")
    if start is None or isinstance(duration, bool) or not isinstance(duration, (int, float)) or duration < 0:
        return None
    return start, start + float(duration) / 1000.0


def _union_ms(intervals: list[tuple[float, float]]) -> float:
    if not intervals:
        return 0.0
    ordered = sorted(intervals)
    total = 0.0
    cur_start, cur_end = ordered[0]
    for start, end in ordered[1:]:
        if start <= cur_end:
            cur_end = max(cur_end, end)
        else:
            total += cur_end - cur_start
            cur_start, cur_end = start, end
    total += cur_end - cur_start
    return round(max(0.0, total) * 1000.0, 3)


def _is_recovered(event: dict[str, Any]) -> bool:
    return bool(
        event.get("recovered")
        or event.get("recovered_from")
        or event.get("resolved_from_unknown")
        or event.get("resumed")
        or event.get("cached")
        or event.get("reconciled")
    )


def _filter_events(
    events: list[dict[str, Any]],
    *,
    run_id: str | None = None,
    op_id: str | None = None,
    job_id: str | None = None,
) -> list[dict[str, Any]]:
    selected = []
    for event in events:
        if run_id and event.get("run_id") != run_id:
            continue
        if op_id and event.get("op_id") != op_id:
            continue
        if job_id and event.get("job_id") != job_id:
            continue
        selected.append(event)
    return selected


def summarize(
    events: list[dict[str, Any]],
    *,
    run_id: str | None = None,
    op_id: str | None = None,
    job_id: str | None = None,
    long_wait_ms: float = DEFAULT_LONG_WAIT_MS,
) -> dict[str, Any]:
    """Build a machine-readable summary; measured causes stay separate from hypotheses."""
    selected = _filter_events(events, run_id=run_id, op_id=op_id, job_id=job_id)
    stage_intervals: dict[str, list[tuple[float, float]]] = {stage: [] for stage in STAGES}
    unknown_intervals: list[dict[str, Any]] = []
    all_intervals: list[tuple[float, float]] = []
    for event in selected:
        interval = _interval(event)
        if interval is None:
            unknown_intervals.append(
                {
                    "op_id": event.get("op_id"),
                    "attempt_id": event.get("attempt_id"),
                    "action_type": event.get("action_type"),
                    "stage": event.get("stage"),
                    "reason": "missing_or_invalid_start_or_duration",
                }
            )
            continue
        stage = event.get("stage") if event.get("stage") in stage_intervals else "other"
        stage_intervals[stage].append(interval)
        all_intervals.append(interval)

    stages: dict[str, Any] = {}
    for stage in STAGES:
        items = stage_intervals[stage]
        unknown_count = sum(1 for item in unknown_intervals if item["stage"] == stage)
        if items or unknown_count:
            stages[stage] = {
                "measured_ms": _union_ms(items),
                "event_count": len(items) + unknown_count,
                "unknown_count": unknown_count,
            }
        else:
            stages[stage] = {"measured_ms": 0.0, "event_count": 0, "unknown_count": 0}

    submissions = [
        event for event in selected
        if event.get("stage") == "submission" and not _is_recovered(event)
    ]
    recovered = [event for event in selected if _is_recovered(event)]
    retries = [event for event in selected if event.get("stage") == "retry"]
    job_ids = sorted({str(event["job_id"]) for event in selected if event.get("job_id")})
    # Deduplicate resumed/cached/reconciled/resolved-from-unknown work on the
    # original job id: one original job is never counted as a new submission.
    submission_keys = {
        str(event.get("job_id") or event.get("op_id") or event.get("run_id"))
        for event in submissions
    }
    calls = len(submission_keys)

    elapsed_ms = None
    coverage_ms = None
    gaps_ms = None
    if all_intervals:
        span_start = min(item[0] for item in all_intervals)
        span_end = max(item[1] for item in all_intervals)
        elapsed_ms = round(max(0.0, (span_end - span_start) * 1000.0), 3)
        coverage_ms = _union_ms(all_intervals)
        gaps_ms = round(max(0.0, elapsed_ms - coverage_ms), 3)

    # Clock skew: explicit measurements plus an inferred contradiction where a
    # Dell result-return interval starts before a Lenovo execution ends for one job.
    skew_values: list[dict[str, Any]] = []
    for event in selected:
        value = event.get("clock_skew_ms")
        if isinstance(value, (int, float)) and abs(value) > CLOCK_SKEW_TOLERANCE_MS:
            skew_values.append(
                {
                    "kind": "explicit",
                    "host": event.get("host"),
                    "job_id": event.get("job_id"),
                    "skew_ms": round(float(value), 3),
                }
            )
    job_groups: dict[str, list[dict[str, Any]]] = {}
    for event in selected:
        if event.get("job_id"):
            job_groups.setdefault(str(event["job_id"]), []).append(event)
    for job, group in job_groups.items():
        results = [e for e in group if e.get("stage") == "result_return"]
        executions = [e for e in group if e.get("stage") == "lenovo_exec"]
        for result in results:
            r_iv = _interval(result)
            for execution in executions:
                e_iv = _interval(execution)
                if r_iv and e_iv and r_iv[0] < e_iv[1] - CLOCK_SKEW_TOLERANCE_MS / 1000.0:
                    skew_values.append(
                        {
                            "kind": "inferred_from_overlap",
                            "host": execution.get("host"),
                            "job_id": job,
                            "skew_ms": round((e_iv[1] - r_iv[0]) * 1000.0, 3),
                        }
                    )
    hosts = sorted({str(event.get("host")) for event in selected if event.get("host") not in (None, "unknown")})
    if skew_values:
        skew_status = "detected"
        skew_measured = True
        skew_note = "Measured/inferred host clock discrepancy; cross-host wall-clock spans are unreliable."
    elif len(hosts) > 1:
        skew_status = "unknown"
        skew_measured = False
        skew_note = "Multiple hosts observed without a measured clock offset; cross-host wall-clock comparison is unknown. Same-clock duration_ms values are used where possible."
    else:
        skew_status = "not_measured_single_host"
        skew_measured = False
        skew_note = "No measured clock offset; durations are same-clock event duration_ms values."
    clock_skew = {
        "status": skew_status,
        "measured": skew_measured,
        "detected": bool(skew_values),
        "hosts": hosts,
        "tolerance_ms": CLOCK_SKEW_TOLERANCE_MS,
        "samples": skew_values,
        "note": skew_note,
    }

    measured_reasons: list[dict[str, Any]] = []
    external = [e for e in selected if e.get("stage") == "external_request"]
    read_groups: dict[str, list[dict[str, Any]]] = {}
    for event in external:
        action = str(event.get("action_type") or "").lower()
        if any(word in action for word in ("read", "get", "list", "fetch", "search", "view", "query")):
            key = event.get("resource_key") or event.get("action_type") or "unknown"
            read_groups.setdefault(str(key), []).append(event)
    repeated_reads = [
        {"resource_key": key, "count": len(group)}
        for key, group in sorted(read_groups.items())
        if len(group) > 1
    ]
    if repeated_reads:
        measured_reasons.append({"kind": "repeated_read", "details": repeated_reads})

    auth_events = [e for e in selected if e.get("stage") == "auth"]
    if len(auth_events) > 1:
        measured_reasons.append(
            {
                "kind": "repeated_authorization",
                "count": len(auth_events),
                "resources": sorted({str(e.get("resource_key") or "default") for e in auth_events}),
            }
        )

    long_waits = []
    for event in selected:
        if event.get("stage") != "queue_wait":
            continue
        duration = event.get("duration_ms")
        if isinstance(duration, (int, float)) and not isinstance(duration, bool) and duration >= long_wait_ms:
            long_waits.append(
                {
                    "op_id": event.get("op_id"),
                    "job_id": event.get("job_id"),
                    "duration_ms": duration,
                }
            )
    if long_waits:
        measured_reasons.append({"kind": "long_wait", "threshold_ms": long_wait_ms, "details": long_waits})

    hypotheses: list[dict[str, Any]] = []
    for item in repeated_reads:
        hypotheses.append(
            {
                "kind": "caching_candidate",
                "hypothesis": True,
                "resource_key": item["resource_key"],
                "basis": f"{item['count']} measured reads of the same resource key",
            }
        )
    # Sequential non-overlapping external requests in one operation are a
    # candidate for parallel execution, never a measured cause.
    by_op: dict[str, list[tuple[float, float, dict[str, Any]]]] = {}
    for event in external:
        interval = _interval(event)
        if interval is not None:
            by_op.setdefault(str(event.get("op_id") or ""), []).append((interval[0], interval[1], event))
    for op_key, items in sorted(by_op.items()):
        ordered = sorted(items, key=lambda item: item[0])
        sequential = []
        for first, second in zip(ordered, ordered[1:]):
            if second[0] >= first[1] - 0.001 and first[2].get("resource_key") != second[2].get("resource_key"):
                sequential.append(
                    {
                        "first": first[2].get("resource_key") or first[2].get("action_type"),
                        "second": second[2].get("resource_key") or second[2].get("action_type"),
                        "serial_ms": round((second[1] - first[0]) * 1000.0, 3),
                    }
                )
        if sequential:
            hypotheses.append(
                {
                    "kind": "parallelizable_sequence",
                    "hypothesis": True,
                    "op_id": op_key or None,
                    "pairs": sequential,
                    "basis": "sequential non-overlapping external requests with distinct resource keys",
                }
            )

    return {
        "schema": SUMMARY_SCHEMA,
        "filters": {"run_id": run_id, "op_id": op_id, "job_id": job_id},
        "event_count": len(selected),
        "incomplete": bool(unknown_intervals) or not selected,
        "run_ids": sorted({str(e["run_id"]) for e in selected if e.get("run_id")}),
        "op_ids": sorted({str(e["op_id"]) for e in selected if e.get("op_id")}),
        "job_ids": job_ids,
        "attempt_ids": sorted({str(e["attempt_id"]) for e in selected if e.get("attempt_id")}),
        "calls": calls,
        "recoveries": len(recovered),
        "recovery_is_not_new_submission": True,
        "retries": len(retries),
        "elapsed_ms": elapsed_ms,
        "covered_ms": coverage_ms,
        "uncovered_gap_ms": gaps_ms,
        "stages": stages,
        "unknown_intervals": unknown_intervals,
        "clock_skew": clock_skew,
        "measured_reasons": measured_reasons,
        "hypotheses": hypotheses,
        "events": selected,
    }
