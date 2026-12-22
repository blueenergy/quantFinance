"""Conversation persistence and deterministic suggestions for the in-page assistant.

Product collections (finance DB):
  assistant_chat_conversations — one document per conversation (per user)
  assistant_chat_messages      — user/assistant turns, cascade-deleted with conversation
  assistant_chat_preferences   — per-user drawer state (last active conversation)

All reads/writes are scoped by user_id. Suggestions are derived with plain
rules from the current page context; no LLM call is made for suggestions.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

DEFAULT_TITLE = "新对话"
MAX_TITLE_CHARS = 36
MAX_HISTORY_MESSAGES = 16

TAB_LABELS = {
    "stock-workbench": "个股工作台",
    "chart": "个股图表",
    "watchlist": "自选股",
    "history": "个股深度分析",
    "limit-up-ladder": "连板天梯",
    "market-analysis": "AI大盘分析",
    "market-insights": "火眼金睛",
    "portfolio-overview": "组合总览",
    "portfolio-plans": "组合交易计划",
    "portfolio-research": "组合研究",
    "strategies": "策略配置",
    "strategy-workers": "策略运行",
    "strategy-pool": "策略股池",
    "strategy-lab": "策略实验室",
    "model-training": "模型工厂",
    "securities": "账户工作台",
    "trading-manual": "交易执行",
}

_INDEX_READY = False


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: Any) -> str:
    if isinstance(dt, datetime):
        return dt.isoformat()
    return str(dt or "")


def ensure_indexes(conversations: Any, messages: Any) -> None:
    global _INDEX_READY
    if _INDEX_READY:
        return
    try:
        conversations.create_index([("user_id", 1), ("updated_at", -1)])
        messages.create_index([("conversation_id", 1), ("created_at", 1)])
        messages.create_index([("user_id", 1), ("updated_at", -1)])
        _INDEX_READY = True
    except Exception:
        # Index creation is best-effort; queries still enforce user scoping.
        pass


def _user_filter(user_id: str, **extra: Any) -> Dict[str, Any]:
    query: Dict[str, Any] = {"user_id": str(user_id or "")}
    query.update(extra)
    return query


def make_title(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "").strip())
    if not cleaned:
        return DEFAULT_TITLE
    if len(cleaned) <= MAX_TITLE_CHARS:
        return cleaned
    return cleaned[: MAX_TITLE_CHARS - 1] + "…"


def serialize_conversation(doc: Dict[str, Any]) -> Dict[str, Any]:
    out = {
        "id": str(doc.get("_id") or doc.get("id") or ""),
        "title": doc.get("title") or DEFAULT_TITLE,
        "created_at": iso(doc.get("created_at")),
        "updated_at": iso(doc.get("updated_at")),
        "message_count": int(doc.get("message_count") or 0),
    }
    if doc.get("dsh_session_id"):
        out["dsh_session_id"] = str(doc.get("dsh_session_id"))
    return out


def serialize_message(doc: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": str(doc.get("_id") or doc.get("id") or ""),
        "role": doc.get("role") or "assistant",
        "content": doc.get("content") or "",
        "created_at": iso(doc.get("created_at")),
    }


def create_conversation(
    conversations: Any,
    user_id: str,
    title: str = DEFAULT_TITLE,
    *,
    conversation_id: Optional[str] = None,
    dsh_session_id: Optional[str] = None,
    created_at: Optional[datetime] = None,
    updated_at: Optional[datetime] = None,
) -> Dict[str, Any]:
    now = now_utc()
    doc = {
        "_id": str(conversation_id or uuid.uuid4().hex),
        "user_id": str(user_id or ""),
        "title": make_title(title) if title else DEFAULT_TITLE,
        "message_count": 0,
        "created_at": created_at or now,
        "updated_at": updated_at or now,
    }
    if dsh_session_id:
        doc["dsh_session_id"] = str(dsh_session_id)
    conversations.insert_one(doc)
    return serialize_conversation(doc)


def set_dsh_session_id(
    conversations: Any,
    user_id: str,
    conversation_id: str,
    dsh_session_id: str,
) -> None:
    if not conversation_id or not dsh_session_id:
        return
    conversations.update_one(
        {"_id": str(conversation_id), "user_id": str(user_id or "")},
        {"$set": {"dsh_session_id": str(dsh_session_id), "updated_at": now_utc()}},
    )


def get_active_conversation_id(preferences: Any, user_id: str) -> str:
    if preferences is None:
        return ""
    doc = preferences.find_one({"user_id": str(user_id or "")})
    if not isinstance(doc, dict):
        return ""
    return str(doc.get("active_conversation_id") or "").strip()


def set_active_conversation_id(
    preferences: Any,
    user_id: str,
    conversation_id: str,
) -> str:
    """Persist the user's last active drawer conversation (empty clears it)."""
    if preferences is None:
        return ""
    now = now_utc()
    existing = preferences.find_one({"user_id": str(user_id or "")})
    cid = str(conversation_id or "").strip()
    update = {"active_conversation_id": cid, "updated_at": now}
    if existing:
        preferences.update_one(
            {"_id": existing.get("_id"), "user_id": str(user_id or "")},
            {"$set": update},
        )
    else:
        preferences.insert_one(
            {
                "_id": uuid.uuid4().hex,
                "user_id": str(user_id or ""),
                "created_at": now,
                **update,
            }
        )
    return cid


def list_conversations(conversations: Any, user_id: str, limit: int = 50) -> List[Dict[str, Any]]:
    docs = list(conversations.find(_user_filter(user_id)))
    docs.sort(key=lambda d: (d.get("updated_at") or datetime.min.replace(tzinfo=timezone.utc)), reverse=True)
    return [serialize_conversation(d) for d in docs[:limit]]


def get_conversation(conversations: Any, user_id: str, conversation_id: str) -> Optional[Dict[str, Any]]:
    if not conversation_id:
        return None
    return conversations.find_one(_user_filter(user_id, _id=str(conversation_id)))


def get_conversation_detail(
    conversations: Any,
    messages: Any,
    user_id: str,
    conversation_id: str,
) -> Optional[Dict[str, Any]]:
    conv = get_conversation(conversations, user_id, conversation_id)
    if not conv:
        return None
    out = serialize_conversation(conv)
    out["messages"] = [
        serialize_message(m)
        for m in get_messages(messages, user_id, conversation_id)
    ]
    return out


def get_messages(
    messages: Any,
    user_id: str,
    conversation_id: str,
    limit: Optional[int] = None,
) -> List[Dict[str, Any]]:
    docs = list(
        messages.find({"user_id": str(user_id or ""), "conversation_id": str(conversation_id)})
    )
    docs.sort(key=lambda d: (d.get("created_at") or datetime.min.replace(tzinfo=timezone.utc), str(d.get("_id") or "")))
    if limit and limit > 0:
        docs = docs[-limit:]
    return [serialize_message(d) for d in docs]


def get_recent_messages(
    messages: Any,
    user_id: str,
    conversation_id: str,
    limit: int = MAX_HISTORY_MESSAGES,
) -> List[Dict[str, Any]]:
    """Recent turns for LLM context (oldest first)."""
    docs = list(
        messages.find({"user_id": str(user_id or ""), "conversation_id": str(conversation_id)})
    )
    docs.sort(key=lambda d: (d.get("created_at") or datetime.min.replace(tzinfo=timezone.utc), str(d.get("_id") or "")))
    docs = docs[-limit:]
    return [
        {"role": d.get("role") or "user", "content": d.get("content") or ""}
        for d in docs
        if d.get("role") in ("user", "assistant") and d.get("content")
    ]


def add_message(
    messages: Any,
    conversations: Any,
    user_id: str,
    conversation_id: str,
    role: str,
    content: str,
    message_id: Optional[str] = None,
) -> Dict[str, Any]:
    now = now_utc()
    doc = {
        "_id": str(message_id or uuid.uuid4().hex),
        "user_id": str(user_id or ""),
        "conversation_id": str(conversation_id),
        "role": role,
        "content": str(content or ""),
        "created_at": now,
        "updated_at": now,
    }
    messages.insert_one(doc)

    conv = get_conversation(conversations, user_id, conversation_id)
    if conv:
        update: Dict[str, Any] = {
            "updated_at": now,
            "message_count": int(conv.get("message_count") or 0) + 1,
        }
        if role == "user" and (conv.get("title") in ("", None, DEFAULT_TITLE)):
            update["title"] = make_title(content)
        conversations.update_one(
            {"_id": str(conv.get("_id") or conv.get("id") or conversation_id), "user_id": str(user_id or "")},
            {"$set": update},
        )
        doc["conversation_title"] = update.get("title") or conv.get("title") or DEFAULT_TITLE

    return serialize_message(doc)


def rename_conversation(
    conversations: Any,
    user_id: str,
    conversation_id: str,
    title: str,
) -> Optional[Dict[str, Any]]:
    conv = get_conversation(conversations, user_id, conversation_id)
    if not conv:
        return None
    now = now_utc()
    conversations.update_one(
        {"_id": str(conv.get("_id") or conv.get("id") or conversation_id), "user_id": str(user_id or "")},
        {"$set": {"title": make_title(title), "updated_at": now}},
    )
    updated = dict(conv)
    updated["title"] = make_title(title)
    updated["updated_at"] = now
    return serialize_conversation(updated)


def delete_conversation(conversations: Any, messages: Any, user_id: str, conversation_id: str) -> bool:
    conv = get_conversation(conversations, user_id, conversation_id)
    if not conv:
        return False
    conversations.delete_one(
        {"_id": str(conv.get("_id") or conv.get("id") or conversation_id), "user_id": str(user_id or "")}
    )
    messages.delete_many({"user_id": str(user_id or ""), "conversation_id": str(conversation_id)})
    return True


# ── Suggestions ───────────────────────────────────────────────────────────────


def normalize_symbol(symbol: Any) -> str:
    value = str(symbol or "").strip().upper()
    if not value or value == "-":
        return ""
    return value


def symbol_variants(symbol: str) -> List[str]:
    value = normalize_symbol(symbol)
    if not value:
        return []
    if re.fullmatch(r"\d{6}", value):
        return [value, f"{value}.SH", f"{value}.SZ", f"{value}.BJ"]
    return [value]


def _lookup_stock_name(data_cols: Any, symbol: str) -> str:
    variants = symbol_variants(symbol)
    if not variants or not data_cols:
        return ""
    stock_info = data_cols.get("stock_info")
    if stock_info is None:
        return ""
    try:
        row = stock_info.find_one(
            {"symbol": {"$in": variants}},
            {"_id": 0, "name": 1},
        )
    except Exception:
        try:
            for variant in variants:
                row = stock_info.find_one({"symbol": variant}, {"_id": 0, "name": 1})
                if row:
                    break
        except Exception:
            row = None
    if isinstance(row, dict):
        return str(row.get("name") or "").strip()
    return ""


def _watchlist_count(finance_cols: Any, user_id: str) -> int:
    if not finance_cols:
        return 0
    col = finance_cols.get("user_watchlists")
    if col is None:
        return 0
    try:
        doc = col.find_one({"user_id": str(user_id or "")}, {"symbols": 1})
    except Exception:
        return 0
    if not isinstance(doc, dict):
        return 0
    symbols = doc.get("symbols")
    return len(symbols) if isinstance(symbols, list) else 0


def _item(slug: str, text: str) -> Dict[str, str]:
    return {"id": slug, "text": text}


def _stock_suggestions(symbol: str, name: str) -> List[Dict[str, str]]:
    sym = normalize_symbol(symbol)
    if not sym:
        return []
    label = f"{name}（{sym}）" if name else sym
    return [
        _item("stock-summary", f"用 3 句话总结 {label} 最近的变化"),
        _item("stock-three-sides", f"{label} 当前技术面、资金面和基本面各怎么看？"),
        _item("stock-events", f"{label} 最近有哪些公告或财报信号值得关注？"),
        _item("stock-risk", f"给出 {label} 的持有/加减仓判断，并说明主要风险和失效条件"),
    ]


def build_suggestions(
    *,
    tab: str,
    symbol: str = "",
    name: str = "",
    user_id: str = "",
    finance_cols: Any = None,
    data_cols: Any = None,
) -> List[Dict[str, str]]:
    """Return 3-4 deterministic questions for the current dashboard page."""
    tab_id = str(tab or "").strip()
    sym = normalize_symbol(symbol)
    stock_name = str(name or "").strip()
    if sym and not stock_name:
        stock_name = _lookup_stock_name(data_cols, sym)

    if tab_id in ("stock-workbench", "chart") and sym:
        return _stock_suggestions(sym, stock_name)

    if tab_id == "watchlist":
        count = _watchlist_count(finance_cols, user_id)
        count_text = f" {count} 只" if count > 0 else ""
        return [
            _item("watchlist-review", f"复盘我自选股池{count_text}今日整体表现"),
            _item("watchlist-movers", "自选股里哪些标的今天出现明显异动？"),
            _item("watchlist-pick", "结合评分和资金流，帮我挑出 3 只最值得跟踪的自选股"),
            _item("watchlist-risk", "自选股中有哪些触及止损或需要重新评估？"),
        ]

    if tab_id == "limit-up-ladder":
        return [
            _item("ladder-structure", "总结今天连板天梯的高度与梯队结构"),
            _item("ladder-divergence", "今天连板天梯的核心分歧和退潮信号是什么？"),
            _item("ladder-theme", "梳理今天涨停主线，哪些板块有持续性？"),
            _item("ladder-leader", "分析最高标和龙头的晋级逻辑"),
        ]

    if tab_id == "history":
        return [
            _item("history-summary", "总结我最近的深度分析结论"),
            _item("history-list", "我最近做过哪些自选股深度分析？"),
            _item("history-diff", "对比最近几份深度分析，有哪些观点变化？"),
        ]

    if tab_id in ("portfolio-overview", "portfolio-plans", "securities"):
        return [
            _item("portfolio-review", "帮我复盘当前持仓的集中度、浮盈亏和主要风险"),
            _item("portfolio-adjust", "结合最新策略信号，给出当前持仓的调整建议"),
            _item("portfolio-plan", "最近组合交易计划有哪些变化需要我确认？"),
        ]

    if tab_id == "portfolio-research":
        return [
            _item("research-latest", "组合研究里最近一次回测的结论是什么？"),
            _item("research-compare", "对比最近几次组合研究，哪组参数更稳健？"),
            _item("research-risk", "组合研究结果里有哪些风险点需要我注意？"),
        ]

    if tab_id in ("strategies", "strategy-workers", "strategy-pool", "strategy-lab"):
        return [
            _item("strategy-running", "现在有哪些策略在跑，状态如何？"),
            _item("strategy-signal", "最近策略信号和交易执行有哪些异常？"),
            _item("strategy-health", "帮我检查策略运行状态和心跳"),
        ]

    if tab_id == "model-training":
        return [
            _item("model-latest", "帮我诊断最近的模型训练任务"),
            _item("model-failed", "最近模型训练有哪些失败或异常？"),
            _item("model-metrics", "当前模型评估指标和历史相比如何？"),
        ]

    if tab_id in ("market-analysis", "market-insights"):
        return [
            _item("market-summary", "总结今天大盘和板块主线"),
            _item("market-risk", "今天市场有哪些需要警惕的风险？"),
            _item("market-ladder", "连板天梯和短线情绪现在什么情况？"),
        ]

    if sym:
        return _stock_suggestions(sym, stock_name)

    return [
        _item("home-market", "今天大盘和主线怎么样？"),
        _item("home-portfolio", "帮我复盘当前持仓和自选股"),
        _item("home-ladder", "连板天梯现在什么情况？"),
        _item("home-risk", "最近有哪些需要我关注的风险？"),
    ]


def context_fragment(context: Optional[Dict[str, Any]]) -> str:
    if not isinstance(context, dict):
        return ""
    tab = str(context.get("tab") or "").strip()
    symbol = normalize_symbol(context.get("symbol"))
    name = str(context.get("name") or "").strip()
    if not tab and not symbol:
        return ""
    lines = ["【当前页面上下文】"]
    if tab:
        label = TAB_LABELS.get(tab, tab)
        lines.append(f"页面：{label}（{tab}）")
    if symbol:
        lines.append(f"标的：{symbol}{f'（{name}）' if name else ''}")
    lines.append("说明：这是用户在量化看板当前停留的页面。回答时优先围绕该页面对象；数据不足时明确说明，不要编造。")
    return "\n".join(lines)
