"""Baseline comparison for the t-git agent evals.

A prior run is only comparable with a current one through scenario identity.
The scenario set grows as new journeys land, so aggregates taken over unlike
sets can flag a regression that never happened: four inherited scenarios at
100% against ten scenarios where the six new ones fail once reports a lower
rate, and a longer run always reports more calls.

This module therefore compares the common scenario IDs only, reports the
coverage it actually verified together with the unmatched IDs, keeps whole-run
aggregates as informational context, and keeps "not reported" (unavailable)
apart from an observed zero.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

# Per-scenario fields that carry a comparable ergonomics measurement. A field
# absent on either side stays unavailable: that is evidence never collected,
# never a zero we observed.
SCENARIO_FIELDS = ("ok", "calls", "cliCalls", "manualInputs", "recovered")

_FLAG_FIELDS = frozenset({"ok", "recovered"})

_NO_BASELINE = "no-baseline-requested"


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _number(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _field_value(field: str, value: Any) -> bool | int | None:
    return _flag(value) if field in _FLAG_FIELDS else _number(value)


def scenario_results(scenarios: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Reduce full scenario records to the comparable, persisted subset."""
    results: list[dict[str, Any]] = []
    for item in scenarios or []:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name:
            continue
        record: dict[str, Any] = {"name": name}
        for field in SCENARIO_FIELDS:
            value = _field_value(field, item.get(field))
            if value is not None:
                record[field] = value
        results.append(record)
    return results


def _index(results: Any) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    if not isinstance(results, list):
        return index
    for row in results:
        if isinstance(row, dict) and isinstance(row.get("name"), str):
            index[row["name"]] = row
    return index


def load_baseline(path: str | Path | None) -> dict[str, Any]:
    """Read a prior metrics record, payload, or JSONL last line.

    Never raises: an unreadable or malformed file becomes unavailable evidence
    that the caller reports, instead of a comparison the user cannot trust.
    """
    if path is None:
        return {"mode": "none", "results": [], "successRate": None, "calls": None,
                "reason": _NO_BASELINE}
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError:
        return {"mode": "unreadable", "results": [], "successRate": None,
                "calls": None, "reason": "baseline-unreadable"}
    try:
        data = json.loads(text)
    except ValueError:
        # `--metrics-out` appends one record per line; the newest comparable
        # record is the last parseable line.
        data = None
        for line in reversed([line for line in text.splitlines() if line.strip()]):
            try:
                data = json.loads(line)
                break
            except ValueError:
                continue
        if data is None:
            return {"mode": "unreadable", "results": [], "successRate": None,
                    "calls": None, "reason": "baseline-unreadable"}
    if isinstance(data, list):
        if not data:
            return {"mode": "empty", "results": [], "successRate": None,
                    "calls": None, "reason": "baseline-empty"}
        data = data[-1]
    if not isinstance(data, dict):
        return {"mode": "malformed", "results": [], "successRate": None,
                "calls": None, "reason": "baseline-malformed"}
    # A full eval payload keeps aggregates under `metrics` and the scenario
    # records under `scenarios`; a persisted metrics record keeps them flat.
    metrics = data.get("metrics") if isinstance(data.get("metrics"), dict) else data
    rows = data.get("results")
    if not isinstance(rows, list):
        rows = data.get("scenarios") if isinstance(data.get("scenarios"), list) else []
    results = scenario_results(rows)
    rate = metrics.get("successRate")
    calls = _number(metrics.get("calls"))
    if not results:
        return {"mode": "aggregate-only", "results": [],
                "successRate": rate if isinstance(rate, (int, float)) else None,
                "calls": calls, "reason": "baseline-without-scenario-ids"}
    return {"mode": "scenarios", "results": results,
            "successRate": rate if isinstance(rate, (int, float)) else None,
            "calls": calls, "reason": None}


def _scenario_diff(name: str, baseline_row: dict[str, Any],
                   current_row: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, dict[str, Any]] = {}
    reasons: list[str] = []
    for field in SCENARIO_FIELDS:
        old = _field_value(field, baseline_row.get(field))
        new = _field_value(field, current_row.get(field))
        available = old is not None and new is not None
        delta = None
        if available and field not in _FLAG_FIELDS:
            delta = int(new) - int(old)
        fields[field] = {"baseline": old, "current": new,
                         "available": available, "delta": delta}
        if not available:
            continue
        if field == "ok" and old is True and new is False:
            reasons.append("success-dropped")
        elif field == "calls" and int(new) > int(old):
            reasons.append("calls-increased")
        elif field == "cliCalls" and int(new) > int(old):
            reasons.append("cli-calls-increased")
        elif field == "manualInputs" and int(new) > int(old):
            reasons.append("manual-inputs-increased")
        elif field == "recovered" and old is True and new is False:
            reasons.append("recovery-dropped")
    return {"name": name, "fields": fields, "regressed": bool(reasons),
            "reasons": reasons}


def _total(rows: dict[str, dict[str, Any]], names: list[str],
           field: str) -> int | None:
    values = [_number(rows[name].get(field)) for name in names]
    if not values or any(value is None for value in values):
        return None
    return sum(value for value in values if value is not None)


def _rate(rows: dict[str, dict[str, Any]], names: list[str]) -> float | None:
    flags = [_flag(rows[name].get("ok")) for name in names]
    if not flags or any(flag is None for flag in flags):
        return None
    return round(sum(1 for flag in flags if flag) / len(names), 4)


def _delta(current: float | int | None,
           baseline: float | int | None) -> float | int | None:
    if current is None or baseline is None:
        return None
    return round(current - baseline, 4)


def _covered_comparison(covered: list[str], base: dict[str, dict[str, Any]],
                        current: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Compare aggregates over the common scenario IDs only."""
    if not covered:
        return {"available": False, "baseline": None, "current": None,
                "delta": None}
    baseline_side = {"successRate": _rate(base, covered),
                     "calls": _total(base, covered, "calls"),
                     "manualInputs": _total(base, covered, "manualInputs")}
    current_side = {"successRate": _rate(current, covered),
                    "calls": _total(current, covered, "calls"),
                    "manualInputs": _total(current, covered, "manualInputs")}
    return {"available": True, "baseline": baseline_side, "current": current_side,
            "delta": {key: _delta(current_side[key], baseline_side[key])
                      for key in baseline_side}}


def _regression(covered: dict[str, Any],
                details: list[dict[str, Any]]) -> str | None:
    if not covered.get("available"):
        return None
    delta = covered["delta"]
    if delta.get("successRate") is not None and delta["successRate"] < 0:
        return "success-rate-dropped"
    if delta.get("calls") is not None and delta["calls"] > 0:
        return "call-count-increased"
    reasons = {reason for item in details for reason in item["reasons"]}
    for reason in ("manual-inputs-increased", "cli-calls-increased", "recovery-dropped"):
        if reason in reasons:
            return reason
    return None


def compare(scenarios: list[dict[str, Any]], metrics: dict[str, Any],
            baseline: dict[str, Any]) -> dict[str, Any]:
    """Return the reported baseline block and the regression verdict."""
    base = _index(baseline.get("results"))
    current = _index(scenario_results(scenarios))
    has_ids = bool(base)
    covered = [name for name in current if name in base]
    details = [_scenario_diff(name, base[name], current[name]) for name in covered]
    covered_block = _covered_comparison(covered, base, current)
    if not has_ids:
        covered_block["reason"] = baseline.get("reason")
    elif not covered:
        covered_block["reason"] = "no-common-scenario-ids"
    return {
        "baseline": {
            "mode": baseline.get("mode"),
            "informational": True,
            "successRate": baseline.get("successRate"),
            "calls": baseline.get("calls"),
            "coverage": {
                "baseline": len(base) if has_ids else None,
                "current": len(current),
                "covered": len(covered) if has_ids else None,
                "baselineOnly": sorted(set(base) - set(current)) if has_ids else None,
                "currentOnly": sorted(set(current) - set(base)) if has_ids else None,
            },
            "scenarios": details,
            "covered": covered_block,
            # Whole-run aggregates cover unlike sets; they stay context only.
            "aggregates": {
                "informational": True,
                "baseline": {key: baseline.get(key)
                             for key in ("successRate", "calls")},
                "current": {key: metrics.get(key)
                            for key in ("successRate", "calls")},
            },
        },
        "regression": _regression(covered_block, details),
    }


def recovery_summary(scenarios: list[dict[str, Any]]
                     ) -> tuple[bool | None, dict[str, Any]]:
    """Recovery is reported only from explicit per-scenario evidence.

    A scenario name mentioning recovery is not evidence: a refusal scenario can
    pass without any recovery attempt, so name matching would report the wrong
    journey as a successful recovery.
    """
    observed = [_flag(item.get("recovered")) for item in scenarios
                if isinstance(item, dict)]
    evidence = [value for value in observed if value is not None]
    if not evidence:
        return None, {"observed": 0, "recovered": 0, "rate": None}
    recovered = sum(1 for value in evidence if value)
    return (all(evidence),
            {"observed": len(evidence), "recovered": recovered,
             "rate": round(recovered / len(evidence), 4)})
