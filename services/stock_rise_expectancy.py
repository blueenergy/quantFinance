"""Conditional forward-return expectancy for a stock that has already risen.

The swing decision card asks whether to chase, wait, or sell. The rule score is
only a prior; this module measures the historical answer:

    given (rise bucket, stock role, sector breadth, market breadth, trend),
    what did the stock do from the next open to 1/3/5-day close,
    relative to the all-stock mean, after costs?

Cells are stored in ``market_stock_rise_expectancy`` at several granularities
so the decision card can fall back when an exact cell is thin.
"""
from __future__ import annotations

import math
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import pandas as pd

from db import get_data_db, get_db_collections

COLLECTION = "market_stock_rise_expectancy"
HORIZONS = (1, 3, 5)
COST_PCT = 0.0015
MIN_EDGE_SAMPLES = 100
# A-share new listings and one-word boards produce implausible multi-day
# outliers; clip per horizon so a handful of names do not set the cell mean.
RETURN_CLIP = {1: 0.20, 3: 0.30, 5: 0.40}
DEFAULT_START_DATE = "20260801"
LOOKBACK_DAYS = 45


def _compact(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    text = str(value).strip().replace("-", "")
    return text[:8] if len(text) >= 8 else text


def _state(value: Optional[float]) -> str:
    if value is None or pd.isna(value):
        return "unknown"
    if value >= 0.55:
        return "strong"
    if value <= 0.35:
        return "weak"
    return "mixed"


def _rise_bucket(pct_chg: Optional[float]) -> str:
    if pct_chg is None or pd.isna(pct_chg):
        return "unknown"
    if pct_chg < 0:
        return "<0"
    if pct_chg < 3:
        return "0-3"
    if pct_chg < 5:
        return "3-5"
    if pct_chg < 7:
        return "5-7"
    return ">=7"


def _role_bucket(role: Optional[str]) -> str:
    return role if role in ("leader", "mid", "laggard") else "unknown"


def _load_bars(start_date: str, end_date: str) -> pd.DataFrame:
    coll = get_data_db().get("volume_price")
    if coll is None:
        return pd.DataFrame()
    rows = list(
        coll.find(
            {"trade_date": {"$gte": start_date, "$lte": end_date}},
            {
                "_id": 0,
                "symbol": 1,
                "trade_date": 1,
                "open": 1,
                "close": 1,
                "pct_chg": 1,
            },
        )
    )
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    for column in ("open", "close", "pct_chg"):
        df[column] = pd.to_numeric(df[column], errors="coerce")
    df = df.dropna(subset=["symbol", "trade_date", "open", "close"])
    df["trade_date"] = df["trade_date"].astype(str)
    df["symbol"] = df["symbol"].astype(str)
    return df


def _load_member_map() -> Dict[str, str]:
    coll = get_data_db().get("sw_index_member")
    if coll is None:
        return {}
    mapping: Dict[str, str] = {}
    for row in coll.find({"is_new": "Y"}, {"_id": 0, "ts_code": 1, "con_code": 1, "l3_code": 1}):
        symbol = str(row.get("con_code") or row.get("ts_code") or "")
        l3_code = str(row.get("l3_code") or "")
        if symbol and l3_code and symbol not in mapping:
            mapping[symbol] = l3_code
    return mapping


def _load_sector_close(dates: Sequence[str]) -> pd.DataFrame:
    coll = get_data_db().get("realtime_sector_strength")
    if coll is None:
        return pd.DataFrame()
    rows = []
    for trade_date in dates:
        docs = list(
            coll.find(
                {
                    "trade_date": trade_date,
                    "level": "L3",
                    "ma_period": 5,
                    # Restrict to the closing window so the compound index can
                    # skip the ~238 intraday snapshots; otherwise this scan is
                    # 80k docs/day and the full build takes minutes.
                    "snapshot_time": {"$gte": f"{trade_date}1455"},
                },
                {"_id": 0, "sector_code": 1, "positive_ratio": 1},
            )
            .sort("snapshot_time", -1)
            .limit(400)
        )
        seen = set()
        for doc in docs:
            code = str(doc.get("sector_code") or "")
            if not code or code in seen:
                continue
            seen.add(code)
            rows.append(
                {
                    "trade_date": trade_date,
                    "l3_code": code,
                    "sector_positive_ratio": pd.to_numeric(doc.get("positive_ratio"), errors="coerce"),
                }
            )
    return pd.DataFrame(rows)


def _load_market_close(dates: Sequence[str]) -> pd.DataFrame:
    coll = get_data_db().get("market_spectrum_realtime_daily")
    if coll is None:
        return pd.DataFrame()
    rows = []
    for trade_date in dates:
        doc = coll.find_one(
            {
                "snapshot_trade_date": trade_date,
                "ma_period": 5,
                "granularity": "daily_realtime",
                "snapshot_time": {"$gte": f"{trade_date}1455"},
            },
            {"_id": 0, "yang_spectrum": 1},
            sort=[("snapshot_time", -1)],
        )
        if doc:
            rows.append(
                {
                    "trade_date": trade_date,
                    "market_yang": pd.to_numeric(doc.get("yang_spectrum"), errors="coerce"),
                }
            )
    return pd.DataFrame(rows)


def _build_frame(start_date: str, end_date: str) -> pd.DataFrame:
    lookback_start = (
        pd.Timestamp(start_date) - pd.Timedelta(days=LOOKBACK_DAYS)
    ).strftime("%Y%m%d")
    bars = _load_bars(lookback_start, end_date)
    if bars.empty:
        return bars
    bars.sort_values(["symbol", "trade_date"], inplace=True)
    bars["ma20"] = bars.groupby("symbol")["close"].transform(
        lambda values: values.rolling(20, min_periods=20).mean()
    )
    bars["trend_state"] = "unknown"
    bars.loc[bars["close"] > bars["ma20"], "trend_state"] = "up"
    bars.loc[bars["close"] <= bars["ma20"], "trend_state"] = "down"

    bars["entry_open"] = bars.groupby("symbol")["open"].shift(-1)
    bars["entry_gap"] = bars["entry_open"] / bars["close"] - 1.0
    for horizon in HORIZONS:
        bars[f"exit_close_{horizon}"] = bars.groupby("symbol")["close"].shift(-horizon)
        bars[f"ret_{horizon}"] = bars[f"exit_close_{horizon}"] / bars["entry_open"] - 1.0
        # A next-day open at/near limit-up is not a buyable chase.
        bars.loc[bars["entry_gap"] >= 0.095, f"ret_{horizon}"] = float("nan")

    dates = sorted(
        date for date in bars["trade_date"].unique() if start_date <= str(date) <= end_date
    )
    sector = _load_sector_close(dates)
    market = _load_market_close(dates)
    member_map = _load_member_map()
    frame = bars[bars["trade_date"].isin(dates)].copy()
    frame["l3_code"] = frame["symbol"].map(member_map)
    frame["role"] = "unknown"
    ranked = frame.dropna(subset=["l3_code", "pct_chg"]).copy()
    if not ranked.empty:
        ranked["pct_rank"] = ranked.groupby(["trade_date", "l3_code"])["pct_chg"].rank(pct=True)
        leader_keys = set(
            zip(
                ranked.loc[ranked["pct_rank"] >= 0.8, "trade_date"],
                ranked.loc[ranked["pct_rank"] >= 0.8, "symbol"],
            )
        )
        laggard_keys = set(
            zip(
                ranked.loc[ranked["pct_rank"] <= 0.2, "trade_date"],
                ranked.loc[ranked["pct_rank"] <= 0.2, "symbol"],
            )
        )
        frame["role"] = [
            "leader" if (date, symbol) in leader_keys else "laggard" if (date, symbol) in laggard_keys else "mid"
            for date, symbol in zip(frame["trade_date"], frame["symbol"])
        ]
    if not sector.empty:
        frame = frame.merge(sector, on=["trade_date", "l3_code"], how="left")
    else:
        frame["sector_positive_ratio"] = float("nan")
    if not market.empty:
        frame = frame.merge(market, on="trade_date", how="left")
    else:
        frame["market_yang"] = float("nan")

    frame["rise_bucket"] = frame["pct_chg"].map(_rise_bucket)
    frame["role_bucket"] = frame["role"].map(_role_bucket)
    frame["sector_state"] = frame["sector_positive_ratio"].map(_state)
    frame["market_state"] = frame["market_yang"].map(_state)
    for horizon in HORIZONS:
        frame[f"base_{horizon}"] = frame.groupby("trade_date")[f"ret_{horizon}"].transform("mean")
        frame[f"rel_{horizon}"] = frame[f"ret_{horizon}"] - frame[f"base_{horizon}"]
    return frame


def _cell_keys(row: Dict[str, Any]) -> Dict[str, str]:
    base = (
        f"rise={row['rise_bucket']}|role={row['role_bucket']}|"
        f"sector={row['sector_state']}|market={row['market_state']}"
    )
    return {
        "full": f"{base}|trend={row['trend_state']}",
        "no_trend": base,
        "rise_role": f"rise={row['rise_bucket']}|role={row['role_bucket']}",
    }


def _feature_payload(row: Dict[str, Any]) -> Dict[str, str]:
    return {
        "rise_bucket": row["rise_bucket"],
        "role_bucket": row["role_bucket"],
        "sector_state": row["sector_state"],
        "market_state": row["market_state"],
        "trend_state": row["trend_state"],
    }


def _metrics_for_group(group: pd.DataFrame, horizon: int) -> Optional[Dict[str, Any]]:
    clip = RETURN_CLIP.get(horizon, 0.30)
    values = group[f"rel_{horizon}"].dropna().clip(lower=-clip, upper=clip)
    if values.empty:
        return None
    n = int(values.size)
    mean_rel = float(values.mean())
    std = float(values.std(ddof=1)) if n > 1 else 0.0
    t_stat = mean_rel / (std / math.sqrt(n)) if n > 1 and std > 0 else None
    net_rel = mean_rel - COST_PCT
    median_rel = float(values.median())
    net_median = median_rel - COST_PCT
    absolute = group[f"ret_{horizon}"].dropna().clip(lower=-clip, upper=clip)
    median_abs = float(absolute.median()) if not absolute.empty else None
    return {
        "n": n,
        "mean_abs": round(float(absolute.mean()), 6) if not absolute.empty else None,
        "median_abs": round(median_abs, 6) if median_abs is not None else None,
        "mean_rel": round(mean_rel, 6),
        "median_rel": round(median_rel, 6),
        "hit_rel": round(float((values > 0).mean()), 4),
        "net_rel": round(net_rel, 6),
        "net_median": round(net_median, 6),
        "net_median_abs": round(median_abs - COST_PCT, 6) if median_abs is not None else None,
        "net_hit": round(float((values > COST_PCT).mean()), 4),
        "t_stat": round(t_stat, 3) if t_stat is not None else None,
    }


def _direction(metrics: Dict[str, Any]) -> str:
    primary = metrics.get("1") or {}
    net = primary.get("net_median_abs")
    if net is None:
        net = primary.get("net_median")
    if net is None:
        net = primary.get("net_rel")
    n = primary.get("n") or 0
    if net is None or n < MIN_EDGE_SAMPLES:
        return "unknown"
    if net >= 0.001:
        return "opportunity"
    if net <= -0.001:
        return "risk"
    return "neutral"


def _aggregate(frame: pd.DataFrame) -> List[Dict[str, Any]]:
    if frame.empty:
        return []
    now = time.time()
    docs: List[Dict[str, Any]] = []
    frame = frame.copy()
    base = (
        "rise="
        + frame["rise_bucket"].astype(str)
        + "|role="
        + frame["role_bucket"].astype(str)
        + "|sector="
        + frame["sector_state"].astype(str)
        + "|market="
        + frame["market_state"].astype(str)
    )
    frame["full_key"] = base + "|trend=" + frame["trend_state"].astype(str)
    frame["no_trend_key"] = base
    frame["rise_role_key"] = (
        "rise=" + frame["rise_bucket"].astype(str) + "|role=" + frame["role_bucket"].astype(str)
    )
    dimension_specs = (
        ("full", "full_key"),
        ("no_trend", "no_trend_key"),
        ("rise_role", "rise_role_key"),
    )
    for dimension, key_column in dimension_specs:
        for dimension_key, group in frame.groupby(key_column, sort=False):
            metrics = {str(horizon): _metrics_for_group(group, horizon) for horizon in HORIZONS}
            primary = metrics.get("1") or {}
            n = int(primary.get("n") or 0)
            net_primary = primary.get("net_median_abs")
            if net_primary is None:
                net_primary = primary.get("net_median")
            score = round(float(net_primary) * n / (n + 200.0), 6) if net_primary is not None and n else None
            first = group.iloc[0]
            docs.append(
                {
                    "dimension": dimension,
                    "dimension_key": str(dimension_key),
                    "features": _feature_payload(first),
                    "n": n,
                    "score": score,
                    "direction": _direction(metrics),
                    "horizon": 1,
                    "metrics": metrics,
                    "cost_pct": COST_PCT,
                    "updated_at": now,
                }
            )
    docs.sort(key=lambda item: (item.get("score") if item.get("score") is not None else -1e9), reverse=True)
    return docs


def build_stock_rise_expectancy(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    *,
    apply: bool = True,
) -> Dict[str, Any]:
    start_date = _compact(start_date) or DEFAULT_START_DATE
    if not end_date:
        bars = get_data_db().get("volume_price")
        latest = bars.find_one({}, {"trade_date": 1}, sort=[("trade_date", -1)]) if bars is not None else None
        end_date = str((latest or {}).get("trade_date") or start_date)
    end_date = _compact(end_date) or start_date
    run_started = time.time()
    frame = _build_frame(start_date, end_date)
    docs = _aggregate(frame)
    written = 0
    if apply and docs:
        coll = get_db_collections()[COLLECTION]
        for doc in docs:
            coll.update_one({"dimension_key": doc["dimension_key"]}, {"$set": doc}, upsert=True)
        # ``_aggregate`` stamps updated_at after run_started, so older cells
        # from a previous build are removed while this build's rows survive.
        coll.delete_many({"updated_at": {"$lt": run_started}})
        coll.create_index([("dimension_key", 1)], unique=True, name="dimension_key_unique")
        coll.create_index([("dimension", 1), ("score", -1)], name="dimension_score_idx")
        written = len(docs)
    return {
        "success": True,
        "dry_run": not apply,
        "start_date": start_date,
        "end_date": end_date,
        "rows": int(frame.shape[0]) if not frame.empty else 0,
        "cells": len(docs),
        "written": written,
        "top": docs[:20],
    }


def feature_key_parts(
    *,
    pct_chg: Optional[float],
    role: Optional[str],
    sector_positive_ratio: Optional[float],
    market_yang: Optional[float],
    close: Optional[float],
    ma20: Optional[float],
) -> Dict[str, str]:
    return {
        "rise_bucket": _rise_bucket(pct_chg),
        "role_bucket": _role_bucket(role),
        "sector_state": _state(sector_positive_ratio),
        "market_state": _state(market_yang),
        "trend_state": (
            "unknown"
            if close is None or ma20 is None
            else "up"
            if close > ma20
            else "down"
        ),
    }


def get_stock_rise_edge(features: Dict[str, str]) -> Optional[Dict[str, Any]]:
    coll = get_db_collections().get(COLLECTION)
    if coll is None:
        return None
    # Missing breadth inputs produce unreliable cells; let the rule card carry
    # the warning instead of quoting an opportunity from an "unknown" bucket.
    if features.get("sector_state") == "unknown" or features.get("market_state") == "unknown":
        return None
    keys = _cell_keys(features)
    docs = list(coll.find({"dimension_key": {"$in": list(keys.values())}}))
    by_key = {str(doc.get("dimension_key")): doc for doc in docs}
    for dimension in ("full", "no_trend", "rise_role"):
        doc = by_key.get(keys[dimension])
        if doc and int(doc.get("n") or 0) >= MIN_EDGE_SAMPLES:
            return {
                "dimension": dimension,
                "key": doc.get("dimension_key"),
                "n": doc.get("n"),
                "score": doc.get("score"),
                "direction": doc.get("direction"),
                "metrics": doc.get("metrics") or {},
                "cost_pct": doc.get("cost_pct"),
            }
    return None
