"""Conversation persistence and deterministic suggestions for the in-page assistant.

Product collections (finance DB):
  assistant_chat_conversations — one document per conversation (per user)
  assistant_chat_messages      — user/assistant turns, cascade-deleted with conversation
  assistant_chat_preferences   — per-user drawer state (last active conversation)

All reads/writes are scoped by user_id. Suggestions are derived with plain
rules from the current page context; no LLM call is made for suggestions.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from services import assistant_pages as chat_pages
from services import assistant_suggestion_data as suggestion_data

DEFAULT_TITLE = "新对话"
MAX_TITLE_CHARS = 36
MAX_HISTORY_MESSAGES = 16

TAB_LABELS = {
    tab: str(profile.get("title") or tab)
    for tab, profile in chat_pages.PAGE_PROFILES.items()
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


def _merge_suggestions(
    primary: List[Dict[str, str]],
    defaults: List[Dict[str, str]],
    limit: int = 4,
) -> List[Dict[str, str]]:
    """Put data-aware questions first, then fill from the static defaults."""
    out: List[Dict[str, str]] = []
    seen = set()
    for item in list(primary or []) + list(defaults or []):
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(item)
        if len(out) >= limit:
            break
    return out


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


def normalize_context(context: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Normalize untrusted page context, keeping only allow-listed details."""
    if not isinstance(context, dict):
        return {}
    tab = str(context.get("tab") or "").strip()[:64]
    symbol = normalize_symbol(context.get("symbol"))[:32]
    name = re.sub(r"\s+", " ", str(context.get("name") or "")).strip()[:64]
    out: Dict[str, Any] = {"tab": tab, "symbol": symbol, "name": name}
    details = chat_pages.sanitize_details(tab, context.get("details"))
    if details:
        out["details"] = details
    return out


def _profile_suggestions(tab_id: str, profile: Dict[str, Any]) -> List[Dict[str, str]]:
    questions = [
        str(q or "").strip()
        for q in (profile.get("questions") or [])
        if str(q or "").strip()
    ]
    if questions:
        return [
            _item(f"{tab_id}-{idx + 1}", question)
            for idx, question in enumerate(questions[:4])
        ]
    title = str(profile.get("title") or tab_id)
    focus = str(profile.get("focus") or title)
    return [
        _item(f"{tab_id}-summary", f"总结「{title}」页面当前最值得关注的信息"),
        _item(f"{tab_id}-changes", f"围绕{title}，最近有哪些变化或异常值得分析？"),
        _item(f"{tab_id}-next", f"结合{focus}，给我 3 条可执行的观察建议"),
        _item(f"{tab_id}-risk", f"{title}里有哪些风险点或容易误读的数据？"),
    ]


def build_suggestions(
    *,
    tab: str,
    symbol: str = "",
    name: str = "",
    details: Optional[Dict[str, Any]] = None,
    user_id: str = "",
    finance_cols: Any = None,
    data_cols: Any = None,
    extra_cols: Any = None,
) -> List[Dict[str, str]]:
    """Return 3-4 deterministic questions for the current dashboard page."""
    tab_id = str(tab or "").strip()
    sym = normalize_symbol(symbol)
    stock_name = str(name or "").strip()
    if sym and not stock_name:
        stock_name = _lookup_stock_name(data_cols, sym)
    detail_map = chat_pages.sanitize_details(tab_id, details)
    profile = chat_pages.get_profile(tab_id)

    if tab_id in ("stock-workbench", "chart") and sym:
        defaults = _stock_suggestions(sym, stock_name)
        dynamic = suggestion_data.stock_dynamic(
            sym, stock_name, user_id, finance_cols, data_cols
        )
        return _merge_suggestions(dynamic, defaults) if dynamic else defaults

    if tab_id == "watchlist":
        count = _watchlist_count(finance_cols, user_id)
        count_text = f" {count} 只" if count > 0 else ""
        defaults = [
            _item("watchlist-review", f"复盘我自选股池{count_text}今日整体表现"),
            _item("watchlist-movers", "自选股里哪些标的今天出现明显异动？"),
            _item("watchlist-pick", "结合评分和资金流，帮我挑出 3 只最值得跟踪的自选股"),
            _item("watchlist-risk", "自选股中有哪些触及止损或需要重新评估？"),
        ]
        dynamic = suggestion_data.watchlist_dynamic(
            user_id, finance_cols, data_cols, extra_cols
        )
        return _merge_suggestions(dynamic, defaults) if dynamic else defaults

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

    if tab_id == "strategy-lab" and (detail_map.get("batch_id") or detail_map.get("loop_id")):
        parts = []
        if detail_map.get("batch_id"):
            parts.append(f"实验批次 {detail_map['batch_id']}")
        if detail_map.get("loop_id"):
            parts.append(f"迭代 Loop {detail_map['loop_id']}")
        label = "、".join(parts)
        return [
            _item("lab-summary", f"总结{label} 的回测结果、核心指标和结论"),
            _item("lab-config", f"解释{label} 当前的策略、参数和股票池配置是否合理"),
            _item("lab-risk", f"分析{label} 的回测风险、过拟合迹象和改进方向"),
            _item("lab-next", f"基于{label} 的结果，给出下一轮实验建议"),
        ]

    if tab_id == "portfolio-plans" and detail_map.get("plan_id"):
        plan_id = detail_map["plan_id"]
        return [
            _item("plan-status", f"检查组合交易计划 {plan_id} 当前的审核、发布和执行状态"),
            _item("plan-risk", f"分析组合交易计划 {plan_id} 的持仓集中度、主要风险和执行前检查项"),
            _item("plan-compare", "结合最新策略信号，说明该计划与最近其他计划的主要差异"),
            _item("plan-explain", "解释当前组合交易计划的关键参数和生成逻辑"),
        ]

    if tab_id in ("portfolio-overview", "portfolio-plans", "securities"):
        defaults = [
            _item("portfolio-review", "帮我复盘当前持仓的集中度、浮盈亏和主要风险"),
            _item("portfolio-adjust", "结合最新策略信号，给出当前持仓的调整建议"),
            _item("portfolio-plan", "最近组合交易计划有哪些变化需要我确认？"),
        ]
        if tab_id == "securities":
            dynamic = suggestion_data.portfolio_dynamic(
                user_id, finance_cols, data_cols, detail_map
            )
            return _merge_suggestions(dynamic, defaults) if dynamic else defaults
        return defaults

    if tab_id == "portfolio-research" and detail_map.get("job_id"):
        job_id = detail_map["job_id"]
        job_name = detail_map.get("job_name")
        label = f"组合研究任务 {job_id}" + (f"（{job_name}）" if job_name else "")
        return [
            _item("research-selected-summary", f"总结{label} 的扫描结果和推荐组合"),
            _item("research-selected-config", f"解释{label} 的参数配置、约束条件和风险点"),
            _item("research-selected-compare", "对比该任务与其他近期组合研究，哪组参数更稳健？"),
            _item("research-selected-next", f"基于{label} 的结果，给出下一步验证建议"),
        ]

    if tab_id == "portfolio-research":
        return [
            _item("research-latest", "组合研究里最近一次回测的结论是什么？"),
            _item("research-compare", "对比最近几次组合研究，哪组参数更稳健？"),
            _item("research-risk", "组合研究结果里有哪些风险点需要我注意？"),
        ]

    if tab_id == "strategy-workers":
        return _profile_suggestions(tab_id, profile or {})

    if tab_id in ("strategies", "strategy-pool", "strategy-lab"):
        return [
            _item("strategy-running", "现在有哪些策略在跑，状态如何？"),
            _item("strategy-signal", "最近策略信号和交易执行有哪些异常？"),
            _item("strategy-health", "帮我检查策略运行状态和心跳"),
        ]

    if tab_id == "model-training" and (
        detail_map.get("job_id") or detail_map.get("model_id") or detail_map.get("view")
    ):
        view = detail_map.get("view", "")
        job_id = detail_map.get("job_id", "")
        model_id = detail_map.get("model_id", "")
        if job_id:
            return [
                _item("model-job-summary", f"总结模型训练任务 {job_id} 的参数、指标和结论"),
                _item("model-job-diagnose", f"诊断模型训练任务 {job_id} 是否存在失败、过拟合或数据问题"),
                _item("model-job-compare", "把这个训练任务和近期同类型任务做对比，哪次更优？"),
                _item("model-job-next", f"基于任务 {job_id} 的结果，给出下一步改进建议"),
            ]
        if model_id:
            return [
                _item("model-registry-summary", f"解释模型 {model_id} 的用途、版本和当前状态"),
                _item("model-registry-risk", f"检查模型 {model_id} 的评估指标和上线风险"),
                _item("model-registry-compare", f"把模型 {model_id} 与同目录其他模型做对比"),
            ]
        if view == "periodic":
            return [
                _item("model-periodic-summary", "当前有哪些周期训练任务，运行状态如何？"),
                _item("model-periodic-risk", "周期训练任务里有哪些失败、延迟或配置风险？"),
                _item("model-periodic-next", "帮我评估当前周期训练安排是否合理"),
            ]
        if view == "shadow-runs":
            return [
                _item("model-shadow-summary", "总结当前影子运行的模型和最新结果"),
                _item("model-shadow-risk", "影子运行里有哪些异常、回撤或偏差需要关注？"),
                _item("model-shadow-compare", "对比影子运行模型与线上模型的表现差异"),
            ]
        return [
            _item("model-catalog-summary", "总结当前模型目录和已注册模型的状态"),
            _item("model-catalog-latest", "模型目录里最近有哪些新增或变更需要关注？"),
            _item("model-catalog-risk", "模型目录里有哪些模型指标异常或需要复核？"),
        ]

    if tab_id == "model-training":
        return [
            _item("model-latest", "帮我诊断最近的模型训练任务"),
            _item("model-failed", "最近模型训练有哪些失败或异常？"),
            _item("model-metrics", "当前模型评估指标和历史相比如何？"),
        ]

    if tab_id in ("market-analysis", "market-insights"):
        defaults = [
            _item("market-summary", "总结今天大盘和板块主线"),
            _item("market-risk", "今天市场有哪些需要警惕的风险？"),
            _item("market-ladder", "连板天梯和短线情绪现在什么情况？"),
        ]
        dynamic = suggestion_data.market_dynamic(extra_cols)
        return _merge_suggestions(dynamic, defaults) if dynamic else defaults

    if tab_id == "data-catalog":
        entry_key = detail_map.get("entry_key", "")
        if entry_key:
            return [
                _item("catalog-entry-explain", f"解释数据目录条目 {entry_key} 的用途、字段、来源和更新频率"),
                _item("catalog-entry-risk", f"检查数据目录条目 {entry_key} 的数据质量、保留策略和下游消费方"),
                _item("catalog-entry-use", f"使用数据目录条目 {entry_key} 时有哪些注意事项和风险？"),
            ]
        filters = [
            f"{key}={detail_map[key]}"
            for key in ("database", "domain", "layer", "status", "query")
            if detail_map.get(key)
        ]
        if filters:
            scope = "、".join(filters)
            return [
                _item("catalog-filter-list", f"总结数据目录在筛选条件 {scope} 下的主要数据集"),
                _item("catalog-filter-choice", f"筛选条件 {scope} 下哪些数据集最适合投研分析？"),
                _item("catalog-filter-risk", "这些数据集在使用前有哪些口径或质量风险？"),
            ]
        return _profile_suggestions(tab_id, profile or {})

    if tab_id == "trade-executions":
        filters = [
            f"{label}={detail_map[key]}"
            for key, label in (
                ("view_mode", "视图"),
                ("symbol", "标的"),
                ("strategy", "策略"),
                ("status_filter", "状态"),
                ("date_range", "日期范围"),
                ("selected_date", "日期"),
            )
            if detail_map.get(key)
        ]
        if filters:
            scope = "、".join(filters)
            return [
                _item("executions-summary", f"总结当前交易记录筛选条件（{scope}）下的整体情况"),
                _item("executions-issues", f"在筛选条件（{scope}）下，有哪些异常委托或未成交记录？"),
                _item("executions-pnl", f"结合筛选条件（{scope}），分析交易执行效果和风险"),
            ]
        return _profile_suggestions(tab_id, profile or {})

    if profile:
        return _profile_suggestions(tab_id, profile)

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
    name = re.sub(r"\s+", " ", str(context.get("name") or "")).strip()
    details = chat_pages.sanitize_details(tab, context.get("details"))
    if not tab and not symbol:
        return ""
    profile = chat_pages.get_profile(tab)
    lines = ["【当前页面上下文】"]
    if tab:
        label = chat_pages.page_label(tab) or tab
        lines.append(f"页面：{label}（{tab}）")
        if profile and profile.get("focus"):
            lines.append(f"页面定位：{profile['focus']}")
    if symbol:
        lines.append(f"标的：{symbol}{f'（{name}）' if name else ''}")
    if details:
        lines.append(
            "页面参数：" + json.dumps(details, ensure_ascii=False, sort_keys=True)
        )
    if profile and profile.get("data_hint"):
        lines.append(
            f"数据提示：{profile['data_hint']} 仅使用当前账号有权限的只读数据。"
        )
    lines.append("说明：这是用户在量化看板当前停留的页面。回答时优先围绕该页面对象；数据不足时明确说明，不要编造。")
    return "\n".join(lines)
