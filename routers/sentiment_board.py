"""Sentiment board API — aggregate attention / institutional data from quant_data.

Data sources (written by ``quant-data-engine/tools/sentiment_demo.py``):
  * ``stock_comment_daily``         Eastmoney 千股千评 daily snapshot
  * ``stock_comment_detail_daily``  per-stock focus/desire/score/inst history
  * ``sentiment_docs_raw``          Eastmoney / Tushare news text

The board is descriptive only. It is not a trading signal.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Query

from db import get_analyzer_db, get_data_db, get_db_collections

router = APIRouter(prefix="/market", tags=["sentiment-board"])

COMMENT_COLLECTION = "stock_comment_daily"
DETAIL_COLLECTION = "stock_comment_detail_daily"
DOCS_COLLECTION = "sentiment_docs_raw"

KEYWORDS = [
    "涨停", "跌停", "央行", "降息", "降准", "政策", "并购", "重组",
    "回购", "减持", "增持", "业绩", "关税", "美联储", "AI", "算力",
    "机器人", "新能源", "医药", "白酒", "半导体", "军工", "地产",
]

_CACHE_TTL_SEC = 120.0
_cache: Dict[str, Any] = {}
_cache_ts: Dict[str, float] = {}


def _iso(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    return value


def _quantile(values: List[float], q: float) -> Optional[float]:
    if not values:
        return None
    vals = sorted(values)
    if len(vals) == 1:
        return vals[0]
    pos = (len(vals) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(vals) - 1)
    frac = pos - lo
    return vals[lo] * (1 - frac) + vals[hi] * frac


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _pick(doc: Dict[str, Any]) -> Dict[str, Any]:
    """Projection returned to the dashboard for one stock."""
    return {
        "ts_code": doc.get("ts_code"),
        "name": doc.get("name"),
        "attention_index": doc.get("attention_index"),
        "inst_participation": doc.get("inst_participation"),
        "pct_chg": doc.get("pct_chg"),
        "turnover_rate": doc.get("turnover_rate"),
        "composite_score": doc.get("composite_score"),
        "rank": doc.get("rank"),
        "rank_change_raw": doc.get("rank_change_raw"),
        "close": doc.get("close"),
        "pe": doc.get("pe"),
    }


def _keyword_counts(news: List[Dict[str, Any]]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for doc in news:
        text = f"{doc.get('title') or ''} {doc.get('content') or ''}"
        for kw in KEYWORDS:
            if kw.lower() in text.lower():
                counts[kw] = counts.get(kw, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: kv[1], reverse=True))


def _latest_trade_date(col) -> str:
    row = col.find_one({}, {"trade_date": 1}, sort=[("trade_date", -1)])
    return str((row or {}).get("trade_date") or "")


def _history(col, symbols: List[str]) -> List[Dict[str, Any]]:
    if not symbols:
        return []
    docs = list(
        col.find({"ts_code": {"$in": symbols}}, {"_id": 0})
        .sort("trade_date", 1)
        .limit(len(symbols) * 40)
    )
    by_symbol: Dict[str, List[Dict[str, Any]]] = {s: [] for s in symbols}
    for doc in docs:
        code = doc.get("ts_code")
        if code in by_symbol:
            by_symbol[code].append({
                "trade_date": doc.get("trade_date"),
                "focus": doc.get("focus"),
                "desire": doc.get("desire"),
                "desire_ma5": doc.get("desire_ma5"),
                "desire_delta": doc.get("desire_delta"),
                "score": doc.get("score"),
                "inst_participation": doc.get("inst_participation"),
            })
    out = []
    for code, series in by_symbol.items():
        if not series:
            continue
        out.append({
            "ts_code": code,
            "name": next((d.get("name") for d in docs if d.get("ts_code") == code), ""),
            "series": series[-30:],
        })
    return out


def query_sentiment_board(*, date: Optional[str] = None, top: int = 20) -> Dict[str, Any]:
    db = get_data_db()
    comment = db[COMMENT_COLLECTION]
    latest = _latest_trade_date(comment)
    if not latest:
        return {
            "success": False,
            "error": "暂无千股千评数据（data engine 尚未运行 sentiment_demo）",
        }

    date = (date or latest).strip()
    docs = list(comment.find({"trade_date": date}, {"_id": 0}))
    if not docs:
        return {
            "success": False,
            "error": f"{date} 无千股千评数据（可用最新日期: {latest}）",
            "latest_date": latest,
        }

    pct = [x for d in docs if (x := _num(d.get("pct_chg"))) is not None]
    attn = [x for d in docs if (x := _num(d.get("attention_index"))) is not None]
    inst = [x for d in docs if (x := _num(d.get("inst_participation"))) is not None]

    up = sum(1 for x in pct if x > 0)
    down = sum(1 for x in pct if x < 0)
    flat = len(docs) - up - down
    median_pct = _quantile(pct, 0.5)
    attention_p80 = _quantile(attn, 0.8)
    inst_p20 = _quantile(inst, 0.2)

    def attention_key(d: Dict[str, Any]) -> float:
        return _num(d.get("attention_index")) or -1.0

    top_docs = sorted(docs, key=attention_key, reverse=True)[:top]

    divergence: List[Dict[str, Any]] = []
    if attention_p80 is not None and inst_p20 is not None:
        divergence = [
            d for d in docs
            if (_num(d.get("attention_index")) or -1) >= attention_p80
            and (_num(d.get("inst_participation")) or 1) <= inst_p20
        ]
        divergence.sort(key=attention_key, reverse=True)
        divergence = divergence[:10]

    # Scatter: top 1,000 by attention is enough to show the shape; the long
    # tail would only add overplotting.
    scatter_docs = sorted(docs, key=attention_key, reverse=True)[:1000]

    docs_col = db[DOCS_COLLECTION]
    news = list(
        docs_col.find({"trade_date": date}, {"_id": 0})
        .sort("published_at", -1)
        .limit(40)
    )
    for item in news:
        item["published_at"] = _iso(item.get("published_at"))

    history = _history(
        db[DETAIL_COLLECTION],
        [d.get("ts_code") for d in top_docs[:10] if d.get("ts_code")],
    )

    fetched_at = next((d.get("fetched_at") for d in docs if d.get("fetched_at")), None)
    result = {
        "success": True,
        "date": date,
        "latest_date": latest,
        "summary": {
            "total": len(docs),
            "up": up,
            "down": down,
            "flat": flat,
            "median_pct_chg": median_pct,
            "attention_p80": attention_p80,
            "inst_p20": inst_p20,
            "fetched_at": _iso(fetched_at),
        },
        "top": [_pick(d) for d in top_docs],
        "divergence": [_pick(d) for d in divergence],
        "scatter": [
            {
                **_pick(d),
                "size": (_num(d.get("turnover_rate")) or 0),
            }
            for d in scatter_docs
        ],
        "news": news,
        "keywords": _keyword_counts(news),
        "history": history,
        "meta": {
            "source": "eastmoney_stock_comment + eastmoney_stock_news",
            "signal_note": "聚合情绪指标，仅作描述，不构成交易信号",
            "coverage_note": "论坛正文未采集；历史从采集日开始积累；散点展示关注度 Top 1000",
        },
    }
    return result


def _cached(date: Optional[str], top: int) -> Dict[str, Any]:
    key = f"{date or 'latest'}:{top}"
    now = time.monotonic()
    if key in _cache and now - _cache_ts.get(key, 0) < _CACHE_TTL_SEC:
        return _cache[key]
    result = query_sentiment_board(date=date, top=top)
    if result.get("success"):
        _cache[key] = result
        _cache_ts[key] = now
    return result


@router.get("/sentiment-board")
async def get_sentiment_board(
    date: Optional[str] = Query(None, description="Trade date YYYYMMDD；默认最新"),
    top: int = Query(20, ge=5, le=100),
) -> Dict[str, Any]:
    return _cached(date, top)


def clear_cache() -> None:
    _cache.clear()
    _cache_ts.clear()


@router.get("/sentiment-board/narrative")
async def get_sentiment_board_narrative(
    date: Optional[str] = Query(None, description="Trade date YYYYMMDD；默认最新"),
) -> Dict[str, Any]:
    return query_sentiment_board_narrative(date=date)


def query_sentiment_board_narrative(*, date: Optional[str] = None) -> Dict[str, Any]:
    db = get_data_db()
    latest = _latest_trade_date(db[COMMENT_COLLECTION])
    if not latest:
        return {
            "success": False,
            "error": "暂无千股千评数据（data engine 尚未运行 sentiment_demo）",
        }
    date = (date or latest).strip()

    doc = get_analyzer_db()["sentiment_board_narrative"].find_one({"trade_date": date})
    if not doc:
        task_col = get_db_collections()["analysis_tasks"]
        pending = task_col.find_one({
            "type": "sentiment_board_narrative",
            "params.trade_date": date,
            "status": {"$in": ["pending", "processing"]},
        })
        if pending:
            return {
                "success": False,
                "date": date,
                "status": "pending",
                "message": "AI 解读生成中，请稍后刷新",
            }

        latest_task = task_col.find_one(
            {"type": "sentiment_board_narrative", "params.trade_date": date},
            sort=[("created_at", -1)],
        )
        if latest_task and latest_task.get("status") == "failed":
            err = str(latest_task.get("error") or "")
            if any(k in err for k in ("429", "402", "Insufficient Balance", "rate_limit", "额度", "余额")):
                message = "AI 解读暂不可用：LLM 额度/余额不足，请充值或更换凭证后重试"
            else:
                message = "AI 解读生成失败，请稍后重试"
            return {
                "success": False,
                "date": date,
                "status": "failed",
                "message": message,
            }

        return {
            "success": False,
            "date": date,
            "status": "not_found",
            "message": f"{date} 暂无 AI 解读；16:15 采集后自动生成",
        }

    return {
        "success": True,
        "date": doc.get("trade_date"),
        "headline": doc.get("headline", ""),
        "bullets": doc.get("bullets", []),
        "caveat": doc.get("caveat", ""),
        "model": doc.get("model"),
        "created_at": _iso(doc.get("created_at")),
    }


@router.get("/irm-qa-summary")
async def get_irm_qa_summary(
    date: Optional[str] = Query(None, description="Trade date YYYYMMDD；默认最新"),
    scope: str = Query("all", description="all / holdings / watchlist"),
    symbol: Optional[str] = Query(None, description="单只股票代码"),
    limit: int = Query(50, ge=1, le=200),
) -> Dict[str, Any]:
    return query_irm_qa_summary(date=date, scope=scope, symbol=symbol, limit=limit)


def _query_irm_qa_raw(symbol: str, date: str, days: int = 7) -> Optional[Dict[str, Any]]:
    """Fallback: recent raw Q&A for a symbol without an LLM summary."""
    try:
        end = datetime.strptime(date, "%Y%m%d")
    except (TypeError, ValueError):
        end = datetime.now()
    start = (end - timedelta(days=days)).strftime("%Y%m%d")
    col = get_data_db()["irm_qa"]
    query = {"ts_code": symbol, "answer_date": {"$gte": start}}
    try:
        count = col.count_documents(query)
        if count <= 0:
            return None
        latest = col.find_one(
            query,
            {"_id": 0, "q": 1, "a": 1, "answer_date": 1, "url": 1},
            sort=[("answer_date", -1)],
        )
    except Exception:
        return None
    if not latest:
        return None
    return {
        "qa_count": count,
        "window_days": days,
        "latest_q": str(latest.get("q") or "")[:200],
        "latest_a": str(latest.get("a") or "")[:300],
        "answer_date": latest.get("answer_date"),
        "url": latest.get("url"),
    }


def query_irm_qa_summary(*, date: Optional[str] = None, scope: str = "all",
                         symbol: Optional[str] = None, limit: int = 50) -> Dict[str, Any]:
    analyzer = get_analyzer_db()
    col = analyzer["irm_qa_analysis"]

    if not date:
        row = col.find_one({}, {"trade_date": 1}, sort=[("trade_date", -1)])
        date = str((row or {}).get("trade_date") or "")
    if not date:
        date = _latest_trade_date(get_data_db()[COMMENT_COLLECTION])

    query: Dict[str, Any] = {"trade_date": date}
    if scope == "holdings":
        query["in_holdings"] = True
    elif scope == "watchlist":
        query["in_watchlist"] = True
    if symbol:
        query["ts_code"] = str(symbol).strip()

    docs = list(col.find(query, {"_id": 0}).sort("qa_count", -1).limit(limit))
    if not docs:
        task_col = get_db_collections()["analysis_tasks"]
        pending = task_col.find_one({
            "type": "irm_qa_summary",
            "params.trade_date": date,
            "status": {"$in": ["pending", "processing"]},
        })
        if pending:
            return {"success": False, "date": date, "status": "pending", "message": "AI 问答摘要生成中，请稍后刷新"}
        latest = task_col.find_one(
            {"type": "irm_qa_summary", "params.trade_date": date},
            sort=[("created_at", -1)],
        )
        if latest and latest.get("status") == "failed":
            err = str(latest.get("error") or "")
            if any(k in err for k in ("429", "402", "Insufficient Balance", "rate_limit", "额度", "余额")):
                message = "AI 问答摘要暂不可用：LLM 额度/余额不足"
            else:
                message = "AI 问答摘要生成失败，请稍后重试"
            return {"success": False, "date": date, "status": "failed", "message": message}
        if symbol:
            raw = _query_irm_qa_raw(str(symbol).strip(), date)
            if raw:
                return {
                    "success": False,
                    "date": date,
                    "status": "raw_only",
                    "message": f"暂无 AI 摘要；近 {raw['window_days']} 日有 {raw['qa_count']} 条问答",
                    "raw": raw,
                }
        return {"success": False, "date": date, "status": "not_found", "message": "暂无问答摘要"}

    meta = analyzer["irm_qa_summary_meta"].find_one({"trade_date": date}, {"_id": 0})
    if meta:
        meta["created_at"] = _iso(meta.get("created_at"))
    return {
        "success": True,
        "date": date,
        "scope": scope,
        "count": len(docs),
        "summaries": docs,
        "meta": meta,
    }
