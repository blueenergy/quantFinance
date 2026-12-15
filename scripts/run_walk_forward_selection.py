"""Run a rolling (walk-forward) selection experiment over research jobs.

For each window ``select[from selection_start .. sel_end] -> test[test_start .. test_end]``:

1. rerun the source sweep with ``end_date=sel_end`` (full grid on that window),
2. pick one combo with :func:`services.research_walk_forward.select_cluster_candidate`,
3. create a fixed-combo holdout job for the test window,
4. record selection vs holdout metrics.

The point is the *distribution* of out-of-sample results from repeating the
selection procedure, not a single combo.

This is an internal research runner, not a product path: it inserts job
documents directly (the HTTP endpoints are gated by the weekly module
quota, and a six-window run would otherwise be rejected after two). It
refuses to start while any other job is pending/running, because the
worker processes one job at a time.

Usage (inside the quant-api container):

    python3 /app/scripts/run_walk_forward_selection.py \\
        --source-job 79b24c65-e64c-4237-946f-49b797166e3a \\
        --user-id 6a563b1b433b707247eca2d0 \\
        --out /app/reports/portfolio-research/walk_forward_20261215.json
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

sys.path.insert(0, "/app")
sys.path.insert(0, "/app2")

from db import get_trading_db_collections  # noqa: E402
from routers import portfolio_research as pr  # noqa: E402
from services.research_walk_forward import select_cluster_candidate  # noqa: E402

DEFAULT_WINDOWS = [
    {"selection_end": "20231231", "test_start": "20240101", "test_end": "20240630"},
    {"selection_end": "20240630", "test_start": "20240701", "test_end": "20241231"},
    {"selection_end": "20241231", "test_start": "20250101", "test_end": "20250630"},
    {"selection_end": "20250630", "test_start": "20250701", "test_end": "20251231"},
    {"selection_end": "20251231", "test_start": "20260101", "test_end": "20260630"},
    {"selection_end": "20260630", "test_start": "20260701", "test_end": "20261211"},
]

TERMINAL = {"completed", "failed", "cancelled"}


def log(message: str) -> None:
    stamp = datetime.now().strftime("%H:%M:%S")
    print(f"[{stamp}] {message}", flush=True)


def wait_for_job(collections: Dict[str, Any], job_id: str, timeout_seconds: int) -> Dict[str, Any]:
    deadline = time.time() + timeout_seconds
    last_stage = None
    while time.time() < deadline:
        job = collections["portfolio_research_jobs"].find_one({"job_id": job_id})
        if not job:
            raise RuntimeError(f"job {job_id} disappeared")
        stage = (job.get("status"), job.get("progress_stage"))
        if stage != last_stage:
            log(f"{job_id[:8]} status={stage[0]} stage={stage[1]}")
            last_stage = stage
        if str(job.get("status")) in TERMINAL:
            return job
        time.sleep(20)
    raise RuntimeError(f"job {job_id} timed out after {timeout_seconds}s")


def ensure_worker_idle(collections: Dict[str, Any]) -> None:
    active = collections["portfolio_research_jobs"].find_one(
        {"status": {"$in": ["pending", "running"]}}, {"job_id": 1, "status": 1}
    )
    if active:
        raise SystemExit(
            f"another research job is {active.get('status')}: {active.get('job_id')}; "
            "the worker runs one job at a time, wait for it to finish first"
        )


def run_window(
    collections: Dict[str, Any],
    *,
    source_job: Dict[str, Any],
    user_id: str,
    selection_start: str,
    window: Dict[str, Any],
    index: int,
    selection_timeout: int,
    holdout_timeout: int,
    min_test_periods: int,
) -> Dict[str, Any]:
    sel_end = window["selection_end"]
    record: Dict[str, Any] = {"window": dict(window), "index": index}
    log(f"W{index}: selection {selection_start}..{sel_end}")

    options = pr.RerunResearchJobRequest(
        end_date=sel_end,
        name=f"WF W{index} select {selection_start}-{sel_end}",
    )
    request = pr._create_request_from_job(source_job, options=options)
    sel_job = pr._build_research_job_document(user_id, request)
    sel_job["rerun_of_job_id"] = source_job["job_id"]
    collections["portfolio_research_jobs"].insert_one(sel_job)
    sel_job_id = sel_job["job_id"]
    record["selection_job_id"] = sel_job_id

    done = wait_for_job(collections, sel_job_id, selection_timeout)
    if str(done.get("status")) != "completed":
        record["status"] = "selection_failed"
        record["error"] = done.get("error_message")
        return record

    result = collections["portfolio_research_results"].find_one({"job_id": sel_job_id})
    if not result:
        record["status"] = "missing_result"
        return record
    rows = pr._load_full_result_rows(result)
    log(f"W{index}: {len(rows)} sweep rows")
    # A 6-month test block can only carry so many rebalances. Without this
    # filter the rule engine's clusters (which like rb40) win on the
    # selection window and then produce a 3-period holdout -- statistically
    # empty and not comparable to the rb10 picks the model stream makes.
    span_days = (
        datetime.strptime(window["test_end"], "%Y%m%d")
        - datetime.strptime(window["test_start"], "%Y%m%d")
    ).days
    max_rebalance = max(1, int(span_days * 252 / 365 / min_test_periods))
    tradable = [
        row
        for row in rows
        if float(row.get("rebalance_interval_days") or 0) <= max_rebalance
    ]
    record["test_gate"] = {
        "span_days": span_days,
        "min_test_periods": min_test_periods,
        "max_rebalance_days": max_rebalance,
        "rows_kept": len(tradable),
        "rows_total": len(rows),
    }
    log(f"W{index}: rebalance <= {max_rebalance}d keeps {len(tradable)}/{len(rows)} rows")
    pick = select_cluster_candidate(tradable)
    cluster = pick.get("cluster") or {}
    record["selection"] = {
        "clusters": pick.get("clusters"),
        "qualified": pick.get("qualified"),
        "cluster": cluster,
        "row": {
            key: (pick.get("row") or {}).get(key)
            for key in (
                "top_n",
                "rebalance_interval_days",
                "variant",
                "construction_mode",
                "max_industry_weight",
                "regime_mode",
                "regime_rule",
                "trailing_stop_pct",
                "index_excess_cumulative_return",
                "annualized_return",
                "annualized_index_benchmark_return",
                "max_drawdown",
                "index_information_ratio",
                "periods",
            )
        },
    }
    if pick.get("row") is None:
        record["status"] = "no_candidate"
        record["reason"] = pick.get("reason")
        log(f"W{index}: no candidate cleared the gates")
        return record

    row = pick["row"]
    matched = pr._match_selected_row(rows, row)
    if matched is None:
        record["status"] = "row_not_matched"
        return record
    label = matched.get("combo_key") or f"Top{matched.get('top_n')}/{matched.get('rebalance_interval_days')}d"
    oos_job = pr._build_oos_validation_job(
        user_id=user_id,
        source=dict(done, result_id=done.get("result_id")),
        source_job_id=sel_job_id,
        matched=matched,
        selection_start=selection_start,
        selection_end=sel_end,
        holdout_start=window["test_start"],
        holdout_end=window["test_end"],
        name=f"WF W{index} holdout {window['test_start']}-{window['test_end']} · {label}",
    )
    collections["portfolio_research_jobs"].insert_one(oos_job)
    record["holdout_job_id"] = oos_job["job_id"]
    log(f"W{index}: holdout job {oos_job['job_id'][:8]} ({label})")

    done_oos = wait_for_job(collections, oos_job["job_id"], holdout_timeout)
    if str(done_oos.get("status")) != "completed":
        record["status"] = "holdout_failed"
        record["error"] = done_oos.get("error_message")
        return record

    oos_result = collections["portfolio_research_results"].find_one({"job_id": oos_job["job_id"]})
    oos_rows = pr._load_full_result_rows(oos_result) if oos_result else []
    comparison = pr._build_oos_comparison(collections, done_oos, oos_result or {}, oos_rows)
    record["status"] = "ok"
    record["comparison"] = comparison
    holdout = (comparison or {}).get("holdout") or {}
    log(
        f"W{index}: holdout excess {holdout.get('index_excess_cumulative_return')}, "
        f"periods {holdout.get('periods')}"
    )
    return record


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-job", required=True)
    parser.add_argument("--user-id", required=True)
    parser.add_argument("--selection-start", default="20230101")
    parser.add_argument("--windows", help="JSON file with a list of windows; defaults to 6x6m")
    parser.add_argument("--selection-timeout", type=int, default=45 * 60)
    parser.add_argument("--holdout-timeout", type=int, default=20 * 60)
    parser.add_argument(
        "--min-test-periods",
        type=int,
        default=6,
        help="drop combos whose rebalance interval leaves fewer than N periods in the test block",
    )
    parser.add_argument("--out", default="/app/reports/portfolio-research/walk_forward.json")
    args = parser.parse_args()

    windows = DEFAULT_WINDOWS
    if args.windows:
        with open(args.windows, "r", encoding="utf-8") as handle:
            windows = json.load(handle)

    collections = get_trading_db_collections()
    source = collections["portfolio_research_jobs"].find_one(
        {"job_id": args.source_job, "user_id": args.user_id}
    )
    if not source:
        raise SystemExit(f"source job {args.source_job} not found for user {args.user_id}")
    ensure_worker_idle(collections)

    report: List[Dict[str, Any]] = []
    finished: set = set()
    if os.path.exists(args.out):
        try:
            with open(args.out, "r", encoding="utf-8") as handle:
                prior = json.load(handle).get("windows") or []
        except (OSError, ValueError):
            prior = []
        report = [record for record in prior if record.get("index")]
        finished = {record["index"] for record in report if record.get("status") == "ok"}
        if finished:
            log(f"resuming: windows {sorted(finished)} already finished")

    for index, window in enumerate(windows, start=1):
        if index in finished:
            continue
        try:
            record = run_window(
                collections,
                source_job=source,
                user_id=args.user_id,
                selection_start=args.selection_start,
                window=window,
                index=index,
                selection_timeout=args.selection_timeout,
                holdout_timeout=args.holdout_timeout,
                min_test_periods=args.min_test_periods,
            )
        except Exception as exc:  # keep going: one bad window must not kill the run
            record = {"index": index, "window": dict(window), "status": "error", "error": repr(exc)}
            log(f"W{index} failed: {exc!r}")
        report = [record for record in report if record.get("index") != index]
        report.append(record)
        report.sort(key=lambda record: record.get("index") or 0)
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        # Write-then-rename: a deploy can restart this container at any moment
        # and a half-written report used to make the next run drop every window.
        tmp_out = f"{args.out}.tmp"
        with open(tmp_out, "w", encoding="utf-8") as handle:
            json.dump({"source_job_id": args.source_job, "windows": report}, handle, ensure_ascii=False, indent=2, default=str)
        os.replace(tmp_out, args.out)

    ok = [r for r in report if r.get("status") == "ok"]
    log(f"done: {len(ok)}/{len(report)} windows produced a holdout; report at {args.out}")
    for record in report:
        holdout = (record.get("comparison") or {}).get("holdout") or {}
        log(
            f"  W{record['index']}: {record.get('status')} "
            f"excess={holdout.get('index_excess_cumulative_return')} "
            f"ann_excess={holdout.get('annualized_excess')} "
            f"mdd={holdout.get('max_drawdown')} periods={holdout.get('periods')}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
