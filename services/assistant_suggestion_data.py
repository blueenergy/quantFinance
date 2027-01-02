"""Data-aware deterministic question templates for 「问小悟」 suggestions.

The base suggestions in ``services.assistant_chat.build_suggestions`` are
static per page profile. This module adds a thin, read-only layer on top: each
resolver reads a handful of authoritative documents (latest market regime,
current user's account/positions, watchlist quotes, latest stock score) and
returns 1-3 page-specific questions. Any failure / missing collection returns
``[]`` so callers fall back to the static questions unchanged.

Design constraints:
  - never call an LLM;
  - every user-scoped query filters by ``user_id``;
  - only small, bounded reads (``find_one`` or a single ``$in`` query);
  - all queries and formatting are fail-open (never raise to the endpoint).
"""

from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence

_CST = timezone(timedelta(hours=8))

_ALERT_LABELS = {
    "low": "低风险",
    "medium": "中等风险",
    "high": "高风险",
    "extreme": "极高风险",
}

_DIMENSION_LABELS = (
    ("technical_score", "技术面"),
    ("fundamental_score", "基本面"),
    ("money_flow_score", "资金面"),
)


def _item(slug: str, text: str) -> Dict[str, str]:
    return {"id": slug, "text": text}


def _text(value: Any, limit: int = 40) -> str:
    raw = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or ""))
    raw = re.sub(r"\s+", " ", raw).strip()
    if len(raw) > limit:
        raw = raw[: limit - 1] + "…"
    return raw


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _parse_date(value: Any) -> Optional[date]:
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())[:8]
    if len(digits) != 8:
        return None
    try:
        return datetime.strptime(digits, "%Y%m%d").date()
    except ValueError:
        return None


def _is_fresh(value: Any, max_days: int) -> bool:
    parsed = _parse_date(value)
    if parsed is None:
        return False
    delta = (datetime.now(_CST).date() - parsed).days
    return -1 <= delta <= max_days


def symbol_variants(symbol: Any) -> List[str]:
    value = str(symbol or "").strip().upper()
    if not value or value == "-":
        return []
    if re.fullmatch(r"\d{6}", value):
        return [value, f"{value}.SH", f"{value}.SZ", f"{value}.BJ"]
    return [value]


def _find_latest(
    collection: Any,
    query: Dict[str, Any],
    sort_spec: Sequence[Any],
    projection: Optional[Dict[str, int]] = None,
) -> Optional[Dict[str, Any]]:
    if collection is None:
        return None
    try:
        if projection is not None:
            row = collection.find_one(query, projection, sort=list(sort_spec))
        else:
            row = collection.find_one(query, sort=list(sort_spec))
    except TypeError:
        # Lightweight test doubles may not accept the sort kwarg.
        try:
            row = collection.find_one(query)
        except Exception:
            return None
    except Exception:
        return None
    return row if isinstance(row, dict) else None


def _name_map(collections: Iterable[Any], symbols: Sequence[str], key: str) -> Dict[str, str]:
    """Resolve names for watchlist symbols from stock_info / etf_basic."""
    wanted = [str(s) for s in symbols if s]
    if not wanted:
        return {}
    variants: List[str] = []
    for symbol in wanted:
        variants.extend(symbol_variants(symbol))
    variants = list(dict.fromkeys(variants))
    if not variants:
        return {}

    by_variant: Dict[str, str] = {}
    for collection in collections:
        if collection is None:
            continue
        try:
            rows = collection.find(
                {key: {"$in": variants}},
                {"symbol": 1, "ts_code": 1, "name": 1},
            )
        except Exception:
            continue
        try:
            for row in rows:
                if not isinstance(row, dict):
                    continue
                code = str(row.get("symbol") or row.get("ts_code") or "").strip().upper()
                name = _text(row.get("name"), 24)
                if code and name:
                    by_variant.setdefault(code, name)
        except Exception:
            continue

    out: Dict[str, str] = {}
    for symbol in wanted:
        resolved = str(symbol).upper()
        for variant in symbol_variants(symbol):
            if variant in by_variant:
                resolved = by_variant[variant]
                break
        out[symbol] = resolved
    return out


def _label(symbol: str, name: str = "") -> str:
    sym = str(symbol or "").strip().upper()
    label_name = _text(name, 24)
    if not sym:
        return label_name
    return f"{label_name}（{sym}）" if label_name and label_name != sym else sym


def _signed_pct(value: float) -> str:
    return f"{value:+.1f}%"


# ── Market ───────────────────────────────────────────────────────────────────


def market_dynamic(extra_cols: Any) -> List[Dict[str, str]]:
    if not isinstance(extra_cols, dict):
        return []
    items: List[Dict[str, str]] = []

    regime_col = extra_cols.get("market_regime_reports")
    regime = _find_latest(
        regime_col,
        {},
        [("scan_date", -1)],
        {"scan_date": 1, "composite_alert": 1},
    )
    if regime and _is_fresh(regime.get("scan_date"), 10):
        alert = _text(regime.get("composite_alert"), 16).lower()
        if alert in _ALERT_LABELS:
            label = _ALERT_LABELS[alert]
            if alert in ("high", "extreme"):
                items.append(
                    _item(
                        "market-alert",
                        f"温度计显示「{label}」，当前仓位和结构该怎么收紧？",
                    )
                )
            elif alert == "medium":
                items.append(
                    _item(
                        "market-alert",
                        "温度计显示「中等风险」，哪些持仓或板块需要先降风险？",
                    )
                )
            else:
                items.append(
                    _item(
                        "market-alert",
                        "温度计处于「低风险」区间，现在更适合进攻还是等待？",
                    )
                )

    analysis_col = extra_cols.get("market_analysis_cache")
    doc = _find_latest(
        analysis_col,
        {},
        [("analysis_date", -1), ("time_slot", -1)],
        {"analysis_date": 1, "time_slot": 1, "analysis_result": 1},
    )
    if doc and _is_fresh(doc.get("analysis_date"), 10):
        result = doc.get("analysis_result")
        if isinstance(result, dict):
            mood = _text(result.get("mood") or result.get("sentiment"), 20)
            analysis_type = _text(result.get("analysisType"), 12)
            if mood:
                prefix = f"最新{analysis_type}" if analysis_type else "最新复盘"
                items.append(
                    _item(
                        "market-mood",
                        f"{prefix}情绪「{mood}」，接下来主线和仓位怎么把握？",
                    )
                )
    return items[:2]


# ── Portfolio ────────────────────────────────────────────────────────────────


def _position_market_value(row: Dict[str, Any]) -> float:
    mv = _num(row.get("market_value"))
    if mv is not None:
        return mv
    qty = _num(row.get("qty")) or _num(row.get("can_use_volume")) or 0.0
    price = _num(row.get("last_price")) or 0.0
    return qty * price


def _position_pnl_pct(row: Dict[str, Any]) -> Optional[float]:
    pct = _num(row.get("unrealized_pnl_pct"))
    if pct is not None:
        return pct
    avg = _num(row.get("avg_price"))
    last = _num(row.get("last_price"))
    if avg and last and avg > 0:
        return (last / avg - 1.0) * 100.0
    return None


def portfolio_dynamic(
    user_id: str,
    finance_cols: Any,
    data_cols: Any,
    details: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, str]]:
    if not user_id or not isinstance(finance_cols, dict):
        return []
    accounts_col = finance_cols.get("trader_accounts")
    positions_col = finance_cols.get("trader_positions")
    if accounts_col is None or positions_col is None:
        return []

    uid = str(user_id)
    selected_sec_id = _text((details or {}).get("securities_account_id"), 64)
    query: Dict[str, Any] = {"user_id": uid}
    if selected_sec_id:
        query["securities_account_id"] = selected_sec_id
    account = _find_latest(accounts_col, query, [("synced_at", -1)])
    if not account and selected_sec_id:
        account = _find_latest(
            accounts_col,
            {"user_id": uid, "account_id": selected_sec_id},
            [("synced_at", -1)],
        )
    if not account:
        return []

    sec_id = str(account.get("securities_account_id") or selected_sec_id or "").strip()
    pos_query: Dict[str, Any] = {"user_id": uid}
    if sec_id:
        pos_query["securities_account_id"] = sec_id
    try:
        rows = [
            row
            for row in positions_col.find(
                pos_query,
                {
                    "symbol": 1,
                    "name": 1,
                    "stock_name": 1,
                    "qty": 1,
                    "can_use_volume": 1,
                    "market_value": 1,
                    "avg_price": 1,
                    "last_price": 1,
                    "unrealized_pnl_pct": 1,
                },
            )
            if isinstance(row, dict)
        ]
    except Exception:
        rows = []
    if not rows and sec_id:
        try:
            rows = [
                row
                for row in positions_col.find(
                    {"user_id": uid, "securities_account_id": None}
                )
                if isinstance(row, dict)
            ]
        except Exception:
            rows = []

    total_asset = _num(account.get("total_asset")) or 0.0
    cash = _num(account.get("cash")) or 0.0
    if total_asset <= 0:
        total_asset = sum(_position_market_value(row) for row in rows) + cash
    if total_asset <= 0:
        return []

    items: List[Dict[str, str]] = []
    cash_pct = cash / total_asset * 100.0 if total_asset > 0 else None

    if not rows:
        if cash_pct is not None:
            items.append(
                _item(
                    "portfolio-empty",
                    f"当前账户空仓，现金占比约 {cash_pct:.0f}%，现在要不要开始建仓？",
                )
            )
        return items[:2]

    rows.sort(key=_position_market_value, reverse=True)
    total_mv = sum(_position_market_value(row) for row in rows)
    top = rows[0]
    top_symbol = str(top.get("symbol") or "").strip().upper()
    stock_info = data_cols.get("stock_info") if isinstance(data_cols, dict) else None
    if stock_info is None and isinstance(finance_cols, dict):
        stock_info = finance_cols.get("stock_info")
    names = _name_map((stock_info,), [top_symbol], "symbol")
    top_name = _text(top.get("name") or top.get("stock_name"), 24) or names.get(top_symbol, "")
    top_label = _label(top_symbol, top_name)
    weight = (
        _position_market_value(top) / total_mv * 100.0 if total_mv > 0 else None
    )
    pnl_pct = _position_pnl_pct(top)
    used_concentration = False

    if pnl_pct is not None and pnl_pct <= -10:
        items.append(
            _item(
                "portfolio-holding",
                f"{top_label}当前浮亏约 {abs(pnl_pct):.0f}%，要不要止损或调仓？",
            )
        )
    elif pnl_pct is not None and pnl_pct >= 10:
        items.append(
            _item(
                "portfolio-holding",
                f"{top_label}当前浮盈约 {pnl_pct:.0f}%，要不要止盈或继续持有？",
            )
        )
    elif weight is not None and weight >= 25:
        used_concentration = True
        items.append(
            _item(
                "portfolio-holding",
                f"第一大持仓{top_label}占持仓约 {weight:.0f}%，集中度风险怎么看？",
            )
        )
    else:
        items.append(
            _item("portfolio-holding", f"第一大持仓是{top_label}，结合当前持仓该怎么看它？")
        )

    if cash_pct is not None:
        if cash_pct >= 25:
            items.append(
                _item(
                    "portfolio-cash",
                    f"账户现金占比约 {cash_pct:.0f}%，要不要提高仓位？",
                )
            )
        elif cash_pct <= 5:
            items.append(
                _item(
                    "portfolio-cash",
                    f"现金占比只有 {cash_pct:.0f}%，遇到回调还有补仓空间吗？",
                )
            )

    if weight is not None and weight >= 35 and not used_concentration:
        items.append(
            _item(
                "portfolio-concentration",
                f"第一大持仓{top_label}占持仓约 {weight:.0f}%，持仓集中度要不要降？",
            )
        )
    elif len(rows) >= 2:
        items.append(
            _item(
                "portfolio-breadth",
                f"当前持仓共 {len(rows)} 只，行业和风格分布均衡吗？",
            )
        )
    return items[:3]


# ── Stock detail ─────────────────────────────────────────────────────────────


def stock_dynamic(
    symbol: str,
    name: str,
    user_id: str,
    finance_cols: Any,
    data_cols: Any,
) -> List[Dict[str, str]]:
    if not isinstance(finance_cols, dict):
        return []
    sym = str(symbol or "").strip().upper()
    variants = symbol_variants(sym)
    if not variants:
        return []

    resolved_name = _text(name, 24)
    items: List[Dict[str, str]] = []

    scores_col = finance_cols.get("stock_scores")
    score_doc = _find_latest(
        scores_col,
        {"symbol": {"$in": variants}},
        [("score_date", -1)],
        {
            "symbol": 1,
            "name": 1,
            "score_date": 1,
            "composite_score": 1,
            "overall_rating": 1,
            "technical_score": 1,
            "fundamental_score": 1,
            "money_flow_score": 1,
            "recommendations": 1,
        },
    )
    if score_doc and _is_fresh(score_doc.get("score_date"), 14):
        if not resolved_name:
            resolved_name = _text(score_doc.get("name"), 24)
        rec = score_doc.get("recommendations")
        rec = rec if isinstance(rec, dict) else {}
        composite = score_doc.get("composite_score")
        score = _num(composite.get("balanced")) if isinstance(composite, dict) else _num(composite)
        rating = _text(score_doc.get("overall_rating") or rec.get("overall_rating"), 24)
        label = _label(sym, resolved_name)
        if score is not None and rating:
            items.append(
                _item(
                    "stock-score",
                    f"{label}综合评分 {score:.0f} 分、评级「{rating}」，优势和短板各是什么？",
                )
            )
        elif score is not None:
            items.append(
                _item(
                    "stock-score",
                    f"{label}综合评分 {score:.0f} 分，当前主要优势和风险是什么？",
                )
            )
        dimensions: List[tuple[float, str]] = []
        for field, dim_label in _DIMENSION_LABELS:
            value = _num(score_doc.get(field))
            if value is not None:
                dimensions.append((value, dim_label))
        if dimensions:
            weak_value, weak_label = min(dimensions, key=lambda pair: pair[0])
            if weak_value < 55:
                items.append(
                    _item(
                        "stock-weak-dimension",
                        f"{label}的{weak_label}评分只有 {weak_value:.0f} 分，主要短板出在哪？",
                    )
                )

    positions_col = finance_cols.get("trader_positions")
    if user_id and positions_col is not None:
        try:
            held_rows = [
                row
                for row in positions_col.find(
                    {"user_id": str(user_id), "symbol": {"$in": variants}},
                    {
                        "symbol": 1,
                        "name": 1,
                        "stock_name": 1,
                        "qty": 1,
                        "can_use_volume": 1,
                        "market_value": 1,
                        "avg_price": 1,
                        "last_price": 1,
                        "unrealized_pnl_pct": 1,
                    },
                )
                if isinstance(row, dict)
            ]
        except Exception:
            held_rows = []
        if held_rows:
            held_rows.sort(key=_position_market_value, reverse=True)
            top = held_rows[0]
            held_symbol = str(top.get("symbol") or sym).strip().upper()
            if not resolved_name:
                resolved_name = _text(top.get("name") or top.get("stock_name"), 24)
            held_label = _label(held_symbol, resolved_name)
            pnl_pct = _position_pnl_pct(top)
            if pnl_pct is not None and pnl_pct <= -10:
                items.append(
                    _item(
                        "stock-holding",
                        f"你持有{held_label}，当前浮亏约 {abs(pnl_pct):.0f}%，要不要止损或补仓？",
                    )
                )
            elif pnl_pct is not None and pnl_pct >= 10:
                items.append(
                    _item(
                        "stock-holding",
                        f"你持有{held_label}，当前浮盈约 {pnl_pct:.0f}%，要不要止盈？",
                    )
                )
            else:
                items.append(
                    _item(
                        "stock-holding",
                        f"你持有{held_label}，结合当前评分该加仓还是继续持有？",
                    )
                )
    return items[:3]


# ── Watchlist ────────────────────────────────────────────────────────────────


def _watchlist_symbols(finance_cols: Any, user_id: str) -> List[str]:
    if not isinstance(finance_cols, dict) or not user_id:
        return []
    col = finance_cols.get("user_watchlists")
    if col is None:
        return []
    try:
        doc = col.find_one({"user_id": str(user_id)}, {"symbols": 1})
    except Exception:
        return []
    if not isinstance(doc, dict):
        return []
    symbols = doc.get("symbols")
    if not isinstance(symbols, list):
        return []
    return [str(s).strip().upper() for s in symbols if str(s or "").strip()]


def _quote_pct(doc: Dict[str, Any]) -> Optional[float]:
    pct = _num(doc.get("pct_chg"))
    if pct is not None:
        return pct
    close = _num(doc.get("close"))
    pre_close = _num(doc.get("pre_close"))
    if close is not None and pre_close and pre_close > 0:
        return (close / pre_close - 1.0) * 100.0
    return None


def watchlist_dynamic(
    user_id: str,
    finance_cols: Any,
    data_cols: Any,
    extra_cols: Any,
) -> List[Dict[str, str]]:
    symbols = _watchlist_symbols(finance_cols, user_id)
    if len(symbols) < 2 or not isinstance(extra_cols, dict):
        return []
    quotes_col = extra_cols.get("volume_price_realtime_latest")
    if quotes_col is None:
        return []

    variants: List[str] = []
    for symbol in symbols:
        variants.extend(symbol_variants(symbol))
    variants = list(dict.fromkeys(variants))
    if not variants:
        return []
    try:
        docs = list(
            quotes_col.find(
                {"symbol": {"$in": variants}},
                {
                    "symbol": 1,
                    "pct_chg": 1,
                    "close": 1,
                    "pre_close": 1,
                    "trade_date": 1,
                    "snapshot_time": 1,
                },
            )
        )
    except Exception:
        return []

    by_variant: Dict[str, Dict[str, Any]] = {}
    latest_date: Optional[str] = None
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        code = str(doc.get("symbol") or "").strip().upper()
        if not code:
            continue
        by_variant.setdefault(code, doc)
        trade_date = _text(doc.get("trade_date") or str(doc.get("snapshot_time") or "")[:8], 8)
        if trade_date and (latest_date is None or trade_date > latest_date):
            latest_date = trade_date
    if latest_date and not _is_fresh(latest_date, 10):
        return []

    resolved: List[tuple[float, str]] = []
    for symbol in symbols:
        doc = None
        for variant in symbol_variants(symbol):
            if variant in by_variant:
                doc = by_variant[variant]
                break
        if not doc:
            continue
        pct = _quote_pct(doc)
        if pct is not None:
            resolved.append((pct, symbol))
    if len(resolved) < 2:
        return []

    resolved.sort(key=lambda pair: pair[0])
    worst_pct, worst_symbol = resolved[0]
    best_pct, best_symbol = resolved[-1]
    if worst_symbol == best_symbol:
        return []

    stock_info = finance_cols.get("stock_info") if isinstance(finance_cols, dict) else None
    etf_basic = finance_cols.get("etf_basic") if isinstance(finance_cols, dict) else None
    if isinstance(data_cols, dict):
        stock_info = stock_info if stock_info is not None else data_cols.get("stock_info")
        etf_basic = etf_basic if etf_basic is not None else data_cols.get("etf_basic")
    names = _name_map((stock_info,), [best_symbol, worst_symbol], "symbol")
    etf_names = _name_map((etf_basic,), [best_symbol, worst_symbol], "ts_code")
    for symbol, name in etf_names.items():
        if name and names.get(symbol) == symbol:
            names[symbol] = name

    best_label = _label(best_symbol, names.get(best_symbol, ""))
    worst_label = _label(worst_symbol, names.get(worst_symbol, ""))

    items: List[Dict[str, str]] = []
    if best_pct >= 2:
        items.append(
            _item(
                "watchlist-leader",
                f"自选里领涨的是{best_label}（{_signed_pct(best_pct)}），上涨逻辑和持续性怎么看？",
            )
        )
    elif best_pct <= -2:
        items.append(
            _item(
                "watchlist-resilient",
                f"自选里相对抗跌的是{best_label}（{_signed_pct(best_pct)}），有什么值得跟踪的点？",
            )
        )
    else:
        items.append(
            _item(
                "watchlist-leader",
                f"自选里表现最好的是{best_label}（{_signed_pct(best_pct)}），值得重点跟踪吗？",
            )
        )

    if worst_pct <= -2:
        items.append(
            _item(
                "watchlist-laggard",
                f"自选里领跌的是{worst_label}（{_signed_pct(worst_pct)}），需要止损还是补仓？",
            )
        )
    elif worst_pct >= 2:
        items.append(
            _item(
                "watchlist-laggard",
                f"自选里表现最弱的是{worst_label}（{_signed_pct(worst_pct)}），要不要考虑切换？",
            )
        )
    else:
        items.append(
            _item(
                "watchlist-laggard",
                f"自选里表现最弱的是{worst_label}（{_signed_pct(worst_pct)}），要不要重新评估？",
            )
        )
    return items[:2]
