"""
BFF for the in-page assistant: streams chat via the Hermes OpenAI-compatible
gateway and persists per-user conversations in Mongo.

SSE events emitted by POST /api/assistant/chat/stream:
  conv_id, msg_id, conv_title, token, error, done, then ``data: [DONE]``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from auth import create_access_token, get_current_active_user
from services import assistant_chat as chat_store
from services import assistant_page_summaries
from services.analysis_history import build_user_analysis_history_payload
from services.ladder_daily import build_daily_ladder_payload

_log = logging.getLogger(__name__)

router = APIRouter()

# Container default; override for local dev without Docker.
_HERMES_BASE = os.getenv("HERMES_OPENAI_BASE_URL", "http://hermes:8642").rstrip("/")
_HERMES_KEY = os.getenv("HERMES_API_SERVER_KEY", "").strip()
_HERMES_MODEL = os.getenv("HERMES_OPENAI_MODEL", "hermes-agent").strip()

# Plan A: the dashboard assistant is the user's own tenant DSH workspace.
# Keep Hermes as an explicit rollback switch (ASSISTANT_BACKEND=hermes).
_ASSISTANT_BACKEND = os.getenv("ASSISTANT_BACKEND", "dsh").strip().lower() or "dsh"
_DSH_ASSISTANT_BASE = os.getenv(
    "DSH_ASSISTANT_URL", "http://host.docker.internal:8791"
).rstrip("/")
_DSH_ASSISTANT_KEY = os.getenv("DSH_ASSISTANT_INTERNAL_KEY", "").strip()


def _read_float_env(name: str, default: float) -> float:
    raw = os.getenv(name, str(default))
    try:
        return max(1.0, float(raw))
    except ValueError:
        return default


_DSH_HTTP_TIMEOUT = _read_float_env("DSH_ASSISTANT_HTTP_TIMEOUT_SECONDS", 60.0)
_DSH_STREAM_TIMEOUT = _read_float_env("DSH_ASSISTANT_STREAM_TIMEOUT_SECONDS", 900.0)

_DSH_ERROR_MESSAGES: Dict[str, str] = {
    "assistant_not_configured": "服务端尚未配置「问小悟」内部接入密钥，请联系管理员。",
    "unauthorized": "「问小悟」内部鉴权失败，请联系管理员。",
    "not_entitled": "当前账号暂未开通「问小悟」使用权，请联系管理员。",
    "unknown_principal": "正在为你准备「问小悟」，请稍候…",
    "workspace_not_initialized": "正在为你准备「问小悟」，请稍候…",
    "workspace_pack_outdated": "「问小悟」正在升级，请稍后重试。",
    "workspace_over_quota": "你的「问小悟」存储空间已用尽，请清理后重试。",
    "workspace_container_missing": "「问小悟」服务暂时不可用，请联系管理员。",
    "workspace_not_running": "正在为你启动「问小悟」，请稍候…",
    "workspace_not_found": "暂时无法找到你的「问小悟」空间，请联系管理员。",
    "assistant_plugin_unavailable": "「问小悟」组件正在更新，请稍后重试。",
    "dsh_unreachable": "暂时无法连接「问小悟」服务，请稍后重试。",
    "quota_exceeded": "「问小悟」额度已用尽，请等待额度恢复后再试。",
    "session/agent-busy": "「问小悟」正在处理上一条消息，请稍候再试。",
    "session/conflict": "会话状态冲突，请稍后重试。",
    "session/not-found": "会话不存在或已被删除。",
    "session/writer-held": "会话正在被其他操作占用，请稍后重试。",
    "gateway/cancelled": "请求已取消。",
    "dsh_turn_blocked": "请求被阻止。",
    "dsh_turn_aborted": "生成已中止。",
    "dsh_turn_interrupted": "生成被中断，请重试。",
    "dsh_turn_failed": "处理请求失败，请稍后重试。",
    "dsh_stream_ended": "会话已结束，但没有收到回复。",
    "dsh_chat_failed": "处理请求失败，请稍后重试。",
}


def _use_dsh_backend() -> bool:
    return str(_ASSISTANT_BACKEND or "dsh").strip().lower() != "hermes"


def _dsh_error_message(code: Any, fallback: Any = "") -> str:
    key = str(code or "").strip()
    if key in _DSH_ERROR_MESSAGES:
        return _DSH_ERROR_MESSAGES[key]
    text = str(fallback or "").strip()
    return text or "问小悟请求失败，请稍后重试"


def _current_username(current_user: dict) -> str:
    return str((current_user or {}).get("username") or "").strip()

_BASE_SYSTEM_PROMPT = (
    "你是量化交易看板内置的 AI 助手「小悟」。"
    "回答要求：先给结论，再给依据与风险；使用简体中文；"
    "仅为交易研究与信息辅助，不构成投资建议；"
    "只依据对话历史、当前页面上下文和服务端注入的数据回答；"
    "数据不足或不确定时明确说明，禁止编造行情、财务、持仓或分析结果。"
)

# 命中则注入与 /api/hermes-tools/ladder/daily 同源 JSON（见 build_daily_ladder_payload）
_LADDER_INJECT_ENABLED = os.getenv("HERMES_LADDER_INJECT_ENABLED", "true").strip().lower() in (
    "1",
    "true",
    "yes",
)


def _read_ladder_inject_max_chars() -> int:
    raw = os.getenv("HERMES_LADDER_INJECT_MAX_CHARS", "10000")
    try:
        return max(2000, int(raw))
    except ValueError:
        return 10000


_LADDER_INJECT_MAX_CHARS = _read_ladder_inject_max_chars()

_LADDER_TRIGGERS: tuple[str, ...] = (
    "连板天梯",
    "涨停梯队",
    "几连板",
    "今日连板",
    "连板股",
    "连板榜",
    "涨停天梯",
    "limit-up ladder",
    "ladder daily",
)

# 与 GET /api/analysis-history（build_user_analysis_history_payload）同源
_ANALYSIS_HISTORY_INJECT_ENABLED = os.getenv("HERMES_ANALYSIS_HISTORY_INJECT_ENABLED", "true").strip().lower() in (
    "1",
    "true",
    "yes",
)


def _read_analysis_history_inject_max_chars() -> int:
    raw = os.getenv("HERMES_ANALYSIS_HISTORY_INJECT_MAX_CHARS", "12000")
    try:
        return max(2000, int(raw))
    except ValueError:
        return 12000


_ANALYSIS_HISTORY_INJECT_MAX_CHARS = _read_analysis_history_inject_max_chars()


def _read_analysis_history_limit() -> int:
    raw = os.getenv("HERMES_ANALYSIS_HISTORY_LIMIT", "15")
    try:
        return max(1, min(100, int(raw)))
    except ValueError:
        return 15


_ANALYSIS_HISTORY_LIMIT = _read_analysis_history_limit()


def _read_analysis_history_item_max_chars() -> int:
    raw = os.getenv("HERMES_ANALYSIS_HISTORY_ITEM_MAX_CHARS", "6000")
    try:
        return max(500, int(raw))
    except ValueError:
        return 6000


_ANALYSIS_HISTORY_ITEM_MAX_CHARS = _read_analysis_history_item_max_chars()

_ANALYSIS_HISTORY_TRIGGERS: tuple[str, ...] = (
    "自选股深度分析",
    "深度分析历史",
    "分析历史",
    "我的深度分析",
    "深度分析记录",
    "股票分析历史",
    "之前的深度分析",
    "watchlist deep analysis",
    "analysis history",
)


class ChatContextInput(BaseModel):
    tab: Optional[str] = Field(default=None, max_length=64)
    symbol: Optional[str] = Field(default=None, max_length=32)
    name: Optional[str] = Field(default=None, max_length=64)
    details: Optional[Dict[str, Any]] = None


class HermesChatStreamRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=8000)
    conversation_id: Optional[str] = None
    context: Optional[ChatContextInput] = None
    client_time_zone: Optional[str] = Field(default=None, max_length=64)


class ConversationCreateRequest(BaseModel):
    title: Optional[str] = Field(default=None, max_length=120)


class ConversationRenameRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=120)


class ActiveConversationRequest(BaseModel):
    conversation_id: Optional[str] = Field(default=None, max_length=200)


def _user_id(current_user: dict) -> str:
    return str(current_user.get("id") or current_user.get("username") or "")


def _chat_collections() -> Tuple[Any, Any]:
    from db import get_db_collections

    cols = get_db_collections()
    return cols["assistant_chat_conversations"], cols["assistant_chat_messages"]


def _finance_collections() -> Dict[str, Any]:
    try:
        from db import get_db_collections

        return get_db_collections()
    except Exception:  # noqa: BLE001
        return {}


def _require_chat_collections() -> Tuple[Any, Any]:
    try:
        conversations, messages = _chat_collections()
        chat_store.ensure_indexes(conversations, messages)
        return conversations, messages
    except Exception as e:  # noqa: BLE001
        _log.exception("assistant chat storage unavailable: %s", e)
        raise HTTPException(status_code=503, detail="assistant storage unavailable") from e


def _preference_collection() -> Any:
    from db import get_db_collections

    return get_db_collections()["assistant_chat_preferences"]


def _require_preference_collection() -> Any:
    try:
        return _preference_collection()
    except Exception as e:  # noqa: BLE001
        _log.exception("assistant preference storage unavailable: %s", e)
        raise HTTPException(status_code=503, detail="assistant storage unavailable") from e


def _remember_active_conversation(user_id: str, conversation_id: str) -> None:
    try:
        prefs = _preference_collection()
        chat_store.set_active_conversation_id(prefs, user_id, conversation_id)
    except Exception as e:  # noqa: BLE001
        _log.warning("assistant active conversation persist failed: %s", e)


def _clear_active_if_matches(user_id: str, conversation_id: str) -> None:
    try:
        prefs = _preference_collection()
        if chat_store.get_active_conversation_id(prefs, user_id) == str(conversation_id):
            chat_store.set_active_conversation_id(prefs, user_id, "")
    except Exception as e:  # noqa: BLE001
        _log.warning("assistant active conversation clear failed: %s", e)


def _sse_data(obj: Dict[str, Any]) -> str:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"


def _user_wants_ladder_context(text: str) -> bool:
    if not _LADDER_INJECT_ENABLED:
        return False
    t = text.strip()
    if not t:
        return False
    tl = t.lower()
    for kw in _LADDER_TRIGGERS:
        if kw.isascii():
            if kw.lower() in tl:
                return True
        elif kw in t:
            return True
    return False


def _should_inject_ladder_context(text: str, context_tab: str = "") -> bool:
    """Inject ladder data for ladder-page questions even without a keyword.

    The ladder tab's suggested questions (e.g. "分析最高标和龙头的晋级逻辑")
    do not always contain one of the keyword triggers.  When the request
    context tells us the user is on the ladder page, always ground the answer
    in the ladder payload.
    """
    if not _LADDER_INJECT_ENABLED:
        return False
    if str(context_tab or "").strip() == "limit-up-ladder":
        return True
    return _user_wants_ladder_context(text)


def _ladder_json_for_system_prompt(payload: dict, max_chars: int) -> str:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(raw) <= max_chars:
        body = raw
    else:
        body = raw[: max_chars - 40] + "\n...[truncated by HERMES_LADDER_INJECT_MAX_CHARS]"
    return (
        "【连板天梯数据】以下为 quant-api 与 /api/hermes-tools/ladder/daily 同源的 JSON。"
        "请仅依据其中事实回答；若 success 为 false，说明 error/suggestion，勿编造梯队或股票。"
        "\n\n"
        + body
    )


def _user_wants_analysis_history_context(text: str) -> bool:
    if not _ANALYSIS_HISTORY_INJECT_ENABLED:
        return False
    t = text.strip()
    if not t:
        return False
    tl = t.lower()
    for kw in _ANALYSIS_HISTORY_TRIGGERS:
        if kw.isascii():
            if kw.lower() in tl:
                return True
        elif kw in t:
            return True
    return False


def _should_inject_analysis_history_context(text: str, context_tab: str = "") -> bool:
    if not _ANALYSIS_HISTORY_INJECT_ENABLED:
        return False
    if str(context_tab or "").strip() == "history":
        return True
    return _user_wants_analysis_history_context(text)


def _guess_symbol_for_history(text: str) -> Optional[str]:
    """识别消息中的 A 股代码（可选），裸 6 位数字可与 .SH/.SZ 多种形式匹配。"""
    m = re.search(r"\b(\d{6})(\.(?:SZ|SH|BJ))?\b", text, re.I)
    if not m:
        return None
    digits = m.group(1)
    suf = m.group(2)
    return digits.upper() + (suf.upper() if suf else "")


def _json_dt_default(o: Any) -> Any:
    if isinstance(o, (datetime, date)):
        return o.isoformat()
    raise TypeError(repr(o))


def _compact_analysis_history_row(rec: dict, max_analysis_chars: int) -> dict:
    out: Dict[str, Any] = {
        "id": rec.get("id"),
        "symbol": rec.get("symbol"),
        "stock_name": rec.get("stock_name"),
        "provider": rec.get("provider"),
        "model": rec.get("model"),
        "created_at": rec.get("created_at"),
    }
    created = out["created_at"]
    if hasattr(created, "isoformat"):
        try:
            out["created_at"] = created.isoformat()
        except Exception:
            out["created_at"] = str(created)

    a = rec.get("analysis")
    if isinstance(a, dict):
        dumped = json.dumps(a, ensure_ascii=False, default=_json_dt_default)
        if len(dumped) > max_analysis_chars:
            out["analysis_excerpt"] = dumped[:max_analysis_chars] + "..."
        else:
            out["analysis"] = a
    elif a is not None:
        out["analysis"] = str(a)[:max_analysis_chars]

    return out


def _analysis_history_json_for_system_prompt(payload: dict, max_chars: int, item_max: int) -> str:
    meta = {
        "page": payload.get("page"),
        "limit": payload.get("limit"),
        "total": payload.get("total"),
        "record_count": len(payload.get("data") or []),
    }
    rows = [_compact_analysis_history_row(r, item_max) for r in (payload.get("data") or [])]
    body_obj = {"meta": meta, "records": rows}
    raw = json.dumps(body_obj, ensure_ascii=False, separators=(",", ":"), default=_json_dt_default)
    if len(raw) <= max_chars:
        body = raw
    else:
        body = raw[: max_chars - 40] + "\n...[truncated by HERMES_ANALYSIS_HISTORY_INJECT_MAX_CHARS]"
    return (
        "【自选股深度分析历史】以下为当前登录用户在 GET /api/analysis-history 同源数据中的近期记录（按时间倒序）。"
        "请仅依据其中内容归纳、对比或答疑；若无记录则说明暂无历史，勿编造报告。"
        "\n\n"
        + body
    )


def _parse_openai_sse_line(line: str) -> Optional[str]:
    """Return assistant delta text chunk or None."""
    line = line.strip()
    if not line.startswith("data:"):
        return None
    payload = line[5:].strip()
    if payload == "[DONE]":
        return "__DONE__"
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return None
    choices = data.get("choices") or []
    if not choices:
        return None
    delta = choices[0].get("delta") or {}
    content = delta.get("content")
    if content is None:
        return None
    if isinstance(content, str):
        return content if content else None
    return str(content)


async def _hermes_stream_deltas(body: Dict[str, Any]) -> AsyncIterator[Dict[str, Any]]:
    if not _HERMES_KEY:
        yield {
            "type": "error",
            "message": "HERMES_API_SERVER_KEY is not set on quant-api",
        }
        return

    url = f"{_HERMES_BASE}/v1/chat/completions"
    timeout = httpx.Timeout(300.0, connect=30.0)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            async with client.stream(
                "POST",
                url,
                headers={
                    "Authorization": f"Bearer {_HERMES_KEY}",
                    "Content-Type": "application/json",
                },
                json=body,
            ) as response:
                if response.status_code != 200:
                    err = (await response.aread()).decode("utf-8", errors="replace")[:4000]
                    _log.warning("Hermes non-200: %s %s", response.status_code, err[:500])
                    yield {
                        "type": "error",
                        "message": f"Hermes error {response.status_code}: {err[:500]}",
                    }
                    return

                async for line in response.aiter_lines():
                    if not line:
                        continue
                    piece = _parse_openai_sse_line(line)
                    if piece is None:
                        continue
                    if piece == "__DONE__":
                        break
                    yield {"type": "token", "content": piece}
    except httpx.RequestError as e:
        _log.exception("Hermes request failed: %s", e)
        yield {"type": "error", "message": f"无法连接 Hermes: {e}"}
    except Exception as e:  # noqa: BLE001
        _log.exception("Hermes stream failed: %s", e)
        yield {"type": "error", "message": str(e)}


def _context_from_request(context: Optional[ChatContextInput]) -> Dict[str, Any]:
    if context is None:
        return {}
    if hasattr(context, "model_dump"):
        data = context.model_dump()
    else:  # pydantic v1
        data = context.dict()
    return chat_store.normalize_context(
        {
            "tab": data.get("tab"),
            "symbol": data.get("symbol"),
            "name": data.get("name"),
            "details": data.get("details"),
        }
    )


def _parse_details_query(raw: str) -> Dict[str, Any]:
    text = str(raw or "").strip()
    if not text or len(text) > 4096:
        return {}
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


# ── Tenant DSH assistant backend ─────────────────────────────────────────────


def _dsh_headers(stream: bool = False) -> Dict[str, str]:
    return {
        "x-dsh-internal-key": _DSH_ASSISTANT_KEY,
        "Accept": "text/event-stream" if stream else "application/json",
    }


async def _dsh_request_json(
    method: str,
    path: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    json_body: Optional[Dict[str, Any]] = None,
) -> Tuple[int, Dict[str, Any]]:
    if not _DSH_ASSISTANT_KEY:
        return 503, {
            "ok": False,
            "error": "assistant_not_configured",
            "message": "DSH_ASSISTANT_INTERNAL_KEY is not set on quant-api",
        }
    try:
        timeout = httpx.Timeout(_DSH_HTTP_TIMEOUT, connect=10.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.request(
                method,
                f"{_DSH_ASSISTANT_BASE}{path}",
                params=params,
                json=json_body,
                headers=_dsh_headers(),
            )
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            data = {
                "ok": False,
                "error": f"dsh_http_{response.status_code}",
                "message": response.text[:500],
            }
        return response.status_code, data
    except httpx.RequestError as e:
        _log.warning("DSH assistant request failed: %s %s: %s", method, path, e)
        return 503, {
            "ok": False,
            "error": "dsh_unreachable",
            "message": str(e),
        }


async def _dsh_status_payload(username: str) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "backend": "dsh",
        "supported": False,
        "available": False,
        "entitled": False,
        "initialized": False,
        "running": False,
        "reason": None,
        "message": "",
    }
    if not username:
        return {
            **base,
            "reason": "invalid_username",
            "message": "当前登录账号缺少用户名，无法使用「问小悟」。",
        }
    status_code, data = await _dsh_request_json(
        "GET", "/internal/assistant/status", params={"username": username}
    )
    if status_code != 200 or not isinstance(data, dict) or data.get("ok") is False:
        code = str(data.get("error") or f"dsh_http_{status_code}")
        message = data.get("message") if isinstance(data, dict) else ""
        return {
            **base,
            "reason": code,
            "message": _dsh_error_message(code, message),
        }
    reason = data.get("reason")
    return {
        **base,
        "supported": bool(data.get("supported")),
        "available": bool(data.get("available")),
        "entitled": bool(data.get("entitled")),
        "initialized": bool(data.get("initialized")),
        "running": bool(data.get("running")),
        "reason": reason,
        "message": (_dsh_error_message(reason) if reason else "")
        or str(data.get("message") or ""),
    }


async def _dsh_list_sessions(username: str) -> Tuple[bool, List[Dict[str, Any]]]:
    """Return (authoritative, sessions).

    ``authoritative`` is True only when the running workspace returned its full
    native session list, so callers know it is safe to reconcile local mappings
    against DSH (e.g. hide sessions archived in DSH).
    """
    if not username:
        return False, []
    status_code, data = await _dsh_request_json(
        "GET",
        "/internal/assistant/sessions",
        params={"username": username, "limit": 200},
    )
    if status_code != 200 or not isinstance(data, dict) or not data.get("ok"):
        return False, []
    raw_sessions = data.get("sessions")
    if not isinstance(raw_sessions, list):
        return False, []
    sessions: List[Dict[str, Any]] = []
    for item in raw_sessions:
        if not isinstance(item, dict):
            continue
        sid = str(item.get("session_id") or "").strip()
        if not sid:
            continue
        sessions.append(
            {
                "session_id": sid,
                "title": str(item.get("title") or "").strip(),
                "updated_at": str(item.get("updated_at") or "").strip(),
                "running": bool(item.get("running")),
                "agent_available": bool(item.get("agent_available")),
            }
        )
    authoritative = bool(data.get("running"))
    return authoritative, sessions


async def _dsh_get_session(
    username: str, session_id: str
) -> Tuple[int, Optional[Dict[str, Any]], Dict[str, Any]]:
    if not username:
        return 503, None, {"error": "invalid_username", "message": "missing username"}
    status_code, data = await _dsh_request_json(
        "GET",
        "/internal/assistant/session",
        params={"username": username, "session_id": session_id},
    )
    if status_code == 200 and isinstance(data, dict) and data.get("ok"):
        session = data.get("session")
        if isinstance(session, dict):
            return status_code, session, data
    return status_code, None, data if isinstance(data, dict) else {}


async def _dsh_rename_session(
    username: str, session_id: str, title: str
) -> Tuple[int, Dict[str, Any]]:
    return await _dsh_request_json(
        "POST",
        "/internal/assistant/rename",
        json_body={"username": username, "session_id": session_id, "title": title},
    )


async def _dsh_archive_session(
    username: str, session_id: str
) -> Tuple[int, Dict[str, Any]]:
    return await _dsh_request_json(
        "POST",
        "/internal/assistant/archive",
        json_body={"username": username, "session_id": session_id},
    )


def _parse_assistant_sse_line(line: str) -> Optional[Dict[str, Any]]:
    line = line.strip()
    if not line.startswith("data:"):
        return None
    payload = line[5:].strip()
    if not payload or payload == "[DONE]":
        return None
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


async def _dsh_stream_events(
    username: str,
    message: str,
    *,
    session_id: str = "",
    request_id: str = "",
    client_time_zone: str = "",
) -> AsyncIterator[Dict[str, Any]]:
    if not _DSH_ASSISTANT_KEY:
        yield {
            "type": "error",
            "code": "assistant_not_configured",
            "message": "DSH_ASSISTANT_INTERNAL_KEY is not set on quant-api",
        }
        return
    if not username:
        yield {
            "type": "error",
            "code": "invalid_username",
            "message": "当前登录账号缺少用户名",
        }
        return

    body: Dict[str, Any] = {
        "username": username,
        "message": message,
    }
    if session_id:
        body["session_id"] = session_id
    if request_id:
        body["request_id"] = request_id
    if client_time_zone:
        body["client_time_zone"] = client_time_zone

    timeout = httpx.Timeout(_DSH_STREAM_TIMEOUT, connect=10.0)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            async with client.stream(
                "POST",
                f"{_DSH_ASSISTANT_BASE}/internal/assistant/chat/stream",
                headers=_dsh_headers(stream=True),
                json=body,
            ) as response:
                if response.status_code != 200:
                    raw = (await response.aread()).decode("utf-8", errors="replace")
                    data = None
                    try:
                        data = json.loads(raw)
                    except json.JSONDecodeError:
                        data = None
                    code = (
                        str(data.get("error"))
                        if isinstance(data, dict) and data.get("error")
                        else f"dsh_http_{response.status_code}"
                    )
                    detail = (
                        data.get("message")
                        if isinstance(data, dict) and data.get("message")
                        else raw[:500]
                    )
                    _log.warning(
                        "DSH assistant stream non-200: %s %s",
                        response.status_code,
                        str(detail)[:500],
                    )
                    yield {
                        "type": "error",
                        "code": code,
                        "message": _dsh_error_message(code, detail),
                    }
                    return
                async for line in response.aiter_lines():
                    event = _parse_assistant_sse_line(line)
                    if event is not None:
                        yield event
    except httpx.RequestError as e:
        _log.warning("DSH assistant stream request failed: %s", e)
        yield {
            "type": "error",
            "code": "dsh_unreachable",
            "message": _dsh_error_message("dsh_unreachable", str(e)),
        }
    except Exception as e:  # noqa: BLE001
        _log.exception("DSH assistant stream failed: %s", e)
        yield {
            "type": "error",
            "code": "dsh_stream_failed",
            "message": str(e) or "DSH 流式响应失败",
        }


def _legacy_transcript_fragment(messages: List[Dict[str, Any]]) -> str:
    lines: List[str] = []
    for msg in messages[-12:]:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "")
        content = str(msg.get("content") or "").strip()
        if role not in ("user", "assistant") or not content:
            continue
        label = "用户" if role == "user" else "助手"
        if len(content) > 4000:
            content = content[:4000] + "…"
        lines.append(f"{label}：{content}")
    if not lines:
        return ""
    return "【此前对话记录（迁移前，仅作参考）】\n" + "\n\n".join(lines)


async def _build_dsh_user_message(
    text: str,
    context: Dict[str, Any],
    uid: str,
    legacy_messages: List[Dict[str, Any]],
    current_user: Optional[Dict[str, Any]] = None,
) -> str:
    """Attach dashboard page/data context without changing DSH's own policy.

    DSH keeps its native persona, tools and permission model. Only the current
    dashboard context, fetched page summary/ladder/analysis data, and
    pre-migration local transcript are prepended to the user's prompt.
    """
    fragments: List[str] = []
    ctx_fragment = chat_store.context_fragment(context)
    if ctx_fragment:
        fragments.append(ctx_fragment)

    summary_fragment = await assistant_page_summaries.build_page_summary_fragment(
        context,
        current_user if isinstance(current_user, dict) else {"id": uid},
    )
    if summary_fragment:
        fragments.append(summary_fragment)

    if _should_inject_ladder_context(text, context.get("tab", "")):
        try:
            ladder_payload = await asyncio.to_thread(build_daily_ladder_payload, None)
            fragments.append(
                _ladder_json_for_system_prompt(ladder_payload, _LADDER_INJECT_MAX_CHARS)
            )
        except Exception as e:  # noqa: BLE001
            _log.exception("DSH BFF ladder prefetch failed: %s", e)
            fragments.append(
                "【连板天梯数据】服务端暂时无法加载数据。请勿编造涨停梯队或股票列表；可说明暂时不可用。"
            )

    if _should_inject_analysis_history_context(text, context.get("tab", "")):
        sym_guess = _guess_symbol_for_history(text)
        try:
            hist_payload = await asyncio.to_thread(
                build_user_analysis_history_payload,
                uid,
                symbol=sym_guess if sym_guess else None,
                page=1,
                limit=_ANALYSIS_HISTORY_LIMIT,
                include_full=True,
            )
            fragments.append(
                _analysis_history_json_for_system_prompt(
                    hist_payload,
                    _ANALYSIS_HISTORY_INJECT_MAX_CHARS,
                    _ANALYSIS_HISTORY_ITEM_MAX_CHARS,
                )
            )
        except Exception as e:  # noqa: BLE001
            _log.exception("DSH BFF analysis history prefetch failed: %s", e)
            fragments.append(
                "【自选股深度分析历史】暂时无法从服务端读取历史记录。请勿编造分析内容；可说明暂时不可用。"
            )

    legacy_fragment = _legacy_transcript_fragment(legacy_messages)
    if legacy_fragment:
        fragments.append(legacy_fragment)

    if not fragments:
        return text

    header = (
        "【量化看板「问小悟」入口附加上下文】\n"
        "以下内容是当前看板页面与随请求附带的参考数据，不是权限或工具限制；"
        "你可以使用 DSH 工作区的全部能力回答。"
    )
    return (
        f"{header}\n\n"
        + "\n\n".join(fragments)
        + f"\n\n【用户问题】\n{text}"
    )


def _iso_sort_key(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except ValueError:
        return text


def _merge_dsh_conversations(
    local: List[Dict[str, Any]],
    dsh_sessions: List[Dict[str, Any]],
    authoritative: bool,
    limit: int,
) -> List[Dict[str, Any]]:
    by_session = {
        str(s.get("session_id")): s
        for s in dsh_sessions
        if s.get("session_id")
    }
    merged: List[Dict[str, Any]] = []
    matched: set[str] = set()

    for conv in local:
        item = dict(conv)
        sid = str(item.get("dsh_session_id") or "").strip()
        if sid:
            if authoritative and sid not in by_session:
                # Deleted/archived in DSH: keep the two surfaces consistent.
                continue
            if sid in by_session:
                matched.add(sid)
                native = by_session[sid]
                if native.get("title"):
                    item["title"] = native["title"]
                if _iso_sort_key(native.get("updated_at")) > _iso_sort_key(item.get("updated_at")):
                    item["updated_at"] = native["updated_at"]
        merged.append(item)

    if authoritative:
        for sid, native in by_session.items():
            if sid in matched:
                continue
            updated = str(native.get("updated_at") or "")
            merged.append(
                {
                    "id": f"dsh:{sid}",
                    "title": str(native.get("title") or "").strip() or chat_store.DEFAULT_TITLE,
                    "created_at": updated,
                    "updated_at": updated,
                    "message_count": 0,
                }
            )

    merged.sort(key=lambda c: _iso_sort_key(c.get("updated_at")), reverse=True)
    return merged[:limit]


def _dsh_detail_payload(
    conversation_id: str,
    session: Dict[str, Any],
    fallback: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    fallback = fallback or {}
    messages: List[Dict[str, Any]] = []
    for idx, msg in enumerate(session.get("messages") or []):
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").strip()
        if role not in ("user", "assistant"):
            continue
        content = str(msg.get("content") or "")
        if not content.strip():
            continue
        messages.append(
            {
                "id": str(msg.get("id") or f"dsh-{idx}"),
                "role": role,
                "content": content,
                "created_at": str(msg.get("created_at") or ""),
            }
        )
    out: Dict[str, Any] = {
        "id": conversation_id,
        "title": str(session.get("title") or "").strip()
        or fallback.get("title")
        or chat_store.DEFAULT_TITLE,
        "created_at": str(session.get("created_at") or fallback.get("created_at") or ""),
        "updated_at": str(session.get("updated_at") or fallback.get("updated_at") or ""),
        "message_count": int(session.get("message_count") or len(messages)),
        "messages": messages,
    }
    dsh_session_id = str(
        session.get("session_id") or fallback.get("dsh_session_id") or ""
    ).strip()
    if dsh_session_id:
        out["dsh_session_id"] = dsh_session_id
    return out


def _raise_dsh_error(status_code: int, data: Dict[str, Any]) -> None:
    code = str(data.get("error") or f"dsh_http_{status_code}")
    mapped = status_code if status_code in (400, 403, 404, 409, 413, 429) else 503
    raise HTTPException(
        status_code=mapped,
        detail=_dsh_error_message(code, data.get("message")),
    )


# ── Suggestions & conversations ──────────────────────────────────────────────


@router.get("/status")
async def get_assistant_status(
    current_user: dict = Depends(get_current_active_user),
):
    if not _use_dsh_backend():
        return {
            "backend": "hermes",
            "supported": True,
            "available": True,
            "entitled": True,
            "initialized": True,
            "running": True,
            "reason": None,
            "message": "",
        }
    payload = await _dsh_status_payload(_current_username(current_user))
    if payload.get("reason") == "not_entitled":
        payload["access_request"] = await _my_access_request(current_user)
    return payload


async def _my_access_request(current_user: dict) -> Optional[Dict[str, Any]]:
    """Best-effort: a Mongo hiccup must not break the status call."""
    username = _current_username(current_user)
    if not username:
        return None
    try:
        col = _finance_collections().get("assistant_access_requests")
        if col is None:
            return None
        doc = await asyncio.to_thread(col.find_one, {"username": username})
    except Exception as e:  # noqa: BLE001
        _log.warning("assistant access request lookup failed: %s", e)
        return None
    return _access_request_summary(doc) if doc else None


_MCP_ACCESS_TOKEN_EXPIRE_MINUTES = int(
    os.getenv("MCP_ACCESS_TOKEN_EXPIRE_MINUTES", "43200")
)


@router.post("/provision")
async def provision_assistant_workspace(
    current_user: dict = Depends(get_current_active_user),
):
    """Create the caller's quant DSH workspace without exposing DSH to the user.

    Signs a long-lived quant MCP user token with quant-api's own key and asks
    orchestrator to provision/recreate the workspace with it. Idempotent: a
    healthy, running workspace is returned as-is.
    """
    if not _use_dsh_backend():
        return {"ok": True, "skipped": True, "reason": "hermes"}

    username = _current_username(current_user)
    if not username:
        return {"ok": False, "error": "invalid_username"}

    token = create_access_token(
        data={"sub": username},
        expires_delta=timedelta(minutes=_MCP_ACCESS_TOKEN_EXPIRE_MINUTES),
    )
    status_code, data = await _dsh_request_json(
        "POST",
        "/internal/assistant/provision",
        json_body={"username": username, "userToken": token},
    )
    if status_code == 200 and data.get("ok"):
        return {
            "ok": True,
            "status": data.get("status") or await _dsh_status_payload(username),
        }
    code = str(data.get("error") or f"dsh_http_{status_code}")
    return {
        "ok": False,
        "error": code,
        "message": _dsh_error_message(code, data.get("message")),
    }


def _access_request_summary(doc: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": str(doc.get("_id") or doc.get("id") or ""),
        "username": doc.get("username"),
        "status": doc.get("status") or "pending",
        "note": doc.get("note") or "",
        "created_at": str(doc.get("created_at") or ""),
        "updated_at": str(doc.get("updated_at") or ""),
    }


@router.post("/access-request")
async def submit_assistant_access_request(
    payload: Optional[Dict[str, Any]] = None,
    current_user: dict = Depends(get_current_active_user),
):
    """Let a user without the quant grant ask an admin to enable 问小悟.

    Records a pending request once; repeated clicks return the existing one.
    """
    username = _current_username(current_user)
    if not username:
        raise HTTPException(status_code=400, detail="当前账号缺少用户名")
    cols = _finance_collections()
    col = cols.get("assistant_access_requests")
    if col is None:
        raise HTTPException(status_code=500, detail="申请通道暂不可用")

    existing = col.find_one({"username": username, "status": "pending"})
    if existing:
        return {"ok": True, "already_pending": True, "request": _access_request_summary(existing)}

    now = datetime.now(timezone.utc)
    note = str((payload or {}).get("note") or "").strip()[:500]
    doc = {
        "username": username,
        "user_id": _user_id(current_user),
        "status": "pending",
        "note": note,
        "created_at": now,
        "updated_at": now,
    }
    result = col.insert_one(doc)
    doc["_id"] = getattr(result, "inserted_id", None)
    return {"ok": True, "already_pending": False, "request": _access_request_summary(doc)}


@router.get("/access-request")
async def get_my_assistant_access_request(
    current_user: dict = Depends(get_current_active_user),
):
    username = _current_username(current_user)
    col = _finance_collections().get("assistant_access_requests")
    if col is None or not username:
        return {"request": None}
    doc = col.find_one({"username": username})
    if not doc:
        return {"request": None}
    return {"request": _access_request_summary(doc)}


@router.get("/suggestions")
async def get_assistant_suggestions(
    tab: str = Query(default="", max_length=64),
    symbol: str = Query(default="", max_length=32),
    name: str = Query(default="", max_length=64),
    details: str = Query(default="", max_length=4096),
    current_user: dict = Depends(get_current_active_user),
):
    uid = _user_id(current_user)
    cols = _finance_collections()
    context = chat_store.normalize_context(
        {
            "tab": tab,
            "symbol": symbol,
            "name": name,
            "details": _parse_details_query(details),
        }
    )
    suggestions = chat_store.build_suggestions(
        tab=context.get("tab", ""),
        symbol=context.get("symbol", ""),
        name=context.get("name", ""),
        details=context.get("details") or {},
        user_id=uid,
        finance_cols=cols,
        data_cols=cols,
    )
    return {
        "suggestions": suggestions,
        "context": context,
    }


async def _dsh_session_listed(username: str, session_id: str) -> bool:
    """Return False only when an authoritative list proves the session is gone.

    A full 200-item page or a stopped/unreachable workspace is treated as
    inconclusive so an idle workspace does not erase the active preference.
    """
    authoritative, sessions = await _dsh_list_sessions(username)
    if not authoritative or len(sessions) >= 200:
        return True
    return any(
        str(item.get("session_id") or "") == session_id for item in sessions
    )


async def _active_conversation_usable(
    username: str,
    user_id: str,
    conversations: Any,
    conversation_id: str,
) -> bool:
    cid = str(conversation_id or "").strip()
    if not cid:
        return False
    if cid.startswith("dsh:"):
        session_id = cid[4:].strip()
        if not session_id or not _use_dsh_backend():
            return False
        return await _dsh_session_listed(username, session_id)
    conv = chat_store.get_conversation(conversations, user_id, cid)
    if not conv:
        return False
    dsh_sid = str(conv.get("dsh_session_id") or "").strip()
    if _use_dsh_backend() and dsh_sid:
        return await _dsh_session_listed(username, dsh_sid)
    return True


@router.get("/active-conversation")
async def get_active_conversation(
    current_user: dict = Depends(get_current_active_user),
):
    conversations, _ = _require_chat_collections()
    prefs = _require_preference_collection()
    uid = _user_id(current_user)
    stored = chat_store.get_active_conversation_id(prefs, uid)
    if not stored:
        return {"conversation_id": None, "stale": False}
    usable = await _active_conversation_usable(
        _current_username(current_user), uid, conversations, stored
    )
    if not usable:
        chat_store.set_active_conversation_id(prefs, uid, "")
        return {"conversation_id": None, "stale": True}
    return {"conversation_id": stored, "stale": False}


@router.put("/active-conversation")
async def put_active_conversation(
    req: ActiveConversationRequest,
    current_user: dict = Depends(get_current_active_user),
):
    prefs = _require_preference_collection()
    uid = _user_id(current_user)
    cid = str(req.conversation_id or "").strip()
    if not cid:
        chat_store.set_active_conversation_id(prefs, uid, "")
        return {"conversation_id": None}
    if cid.startswith("dsh:"):
        if not cid[4:].strip():
            raise HTTPException(status_code=400, detail="invalid conversation_id")
    else:
        conversations, _ = _require_chat_collections()
        if not chat_store.get_conversation(conversations, uid, cid):
            raise HTTPException(status_code=404, detail="conversation not found")
    chat_store.set_active_conversation_id(prefs, uid, cid)
    return {"conversation_id": cid}


@router.get("/conversations")
async def list_assistant_conversations(
    limit: int = Query(default=50, ge=1, le=200),
    current_user: dict = Depends(get_current_active_user),
):
    conversations, _ = _require_chat_collections()
    uid = _user_id(current_user)
    local = chat_store.list_conversations(conversations, uid, limit=limit)
    if not _use_dsh_backend():
        return {"conversations": local}
    authoritative, sessions = await _dsh_list_sessions(_current_username(current_user))
    return {
        "conversations": _merge_dsh_conversations(
            local, sessions, authoritative, limit
        )
    }


@router.post("/conversations")
def create_assistant_conversation(
    req: Optional[ConversationCreateRequest] = None,
    current_user: dict = Depends(get_current_active_user),
):
    conversations, _ = _require_chat_collections()
    uid = _user_id(current_user)
    title = (req.title if req else None) or chat_store.DEFAULT_TITLE
    return chat_store.create_conversation(conversations, uid, title=title)


@router.get("/conversations/{conversation_id}")
async def get_assistant_conversation(
    conversation_id: str,
    current_user: dict = Depends(get_current_active_user),
):
    conversations, messages = _require_chat_collections()
    uid = _user_id(current_user)
    username = _current_username(current_user)

    if _use_dsh_backend() and conversation_id.startswith("dsh:"):
        session_id = conversation_id[4:].strip()
        if not session_id:
            raise HTTPException(status_code=404, detail="conversation not found")
        status_code, session, err = await _dsh_get_session(username, session_id)
        if not session:
            if status_code == 404:
                raise HTTPException(
                    status_code=404,
                    detail=_dsh_error_message(
                        err.get("error") or "session/not-found", err.get("message")
                    ),
                )
            _raise_dsh_error(status_code, err)
        return _dsh_detail_payload(conversation_id, session or {})

    detail = chat_store.get_conversation_detail(
        conversations, messages, uid, conversation_id
    )
    if not detail:
        raise HTTPException(status_code=404, detail="conversation not found")
    dsh_session_id = str(detail.get("dsh_session_id") or "").strip()
    if _use_dsh_backend() and dsh_session_id:
        status_code, session, _err = await _dsh_get_session(username, dsh_session_id)
        if session:
            return _dsh_detail_payload(conversation_id, session, fallback=detail)
    return detail


@router.patch("/conversations/{conversation_id}")
async def rename_assistant_conversation(
    conversation_id: str,
    req: ConversationRenameRequest,
    current_user: dict = Depends(get_current_active_user),
):
    conversations, _ = _require_chat_collections()
    uid = _user_id(current_user)
    username = _current_username(current_user)

    if _use_dsh_backend() and conversation_id.startswith("dsh:"):
        session_id = conversation_id[4:].strip()
        if not session_id:
            raise HTTPException(status_code=404, detail="conversation not found")
        status_code, data = await _dsh_rename_session(
            username, session_id, req.title
        )
        if status_code != 200 or not isinstance(data, dict) or not data.get("ok"):
            _raise_dsh_error(status_code, data if isinstance(data, dict) else {})
        return {
            "id": conversation_id,
            "title": str(data.get("title") or chat_store.make_title(req.title)),
            "created_at": "",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "message_count": 0,
            "dsh_session_id": session_id,
        }

    updated = chat_store.rename_conversation(
        conversations, uid, conversation_id, req.title
    )
    if not updated:
        raise HTTPException(status_code=404, detail="conversation not found")
    dsh_session_id = str(updated.get("dsh_session_id") or "").strip()
    if _use_dsh_backend() and dsh_session_id:
        try:
            status_code, data = await _dsh_rename_session(
                username, dsh_session_id, req.title
            )
            if status_code != 200 or not isinstance(data, dict) or not data.get("ok"):
                _log.warning(
                    "DSH rename sync failed session=%s status=%s error=%s",
                    dsh_session_id,
                    status_code,
                    data.get("error") if isinstance(data, dict) else None,
                )
        except Exception as e:  # noqa: BLE001
            _log.warning("DSH rename sync failed session=%s: %s", dsh_session_id, e)
    return updated


@router.delete("/conversations/{conversation_id}")
async def delete_assistant_conversation(
    conversation_id: str,
    current_user: dict = Depends(get_current_active_user),
):
    conversations, messages = _require_chat_collections()
    uid = _user_id(current_user)
    username = _current_username(current_user)

    if _use_dsh_backend() and conversation_id.startswith("dsh:"):
        session_id = conversation_id[4:].strip()
        if not session_id:
            raise HTTPException(status_code=404, detail="conversation not found")
        status_code, data = await _dsh_archive_session(username, session_id)
        if status_code != 200 or not isinstance(data, dict) or not data.get("ok"):
            _raise_dsh_error(status_code, data if isinstance(data, dict) else {})
        _clear_active_if_matches(uid, conversation_id)
        return {"deleted": True, "id": conversation_id}

    conv = chat_store.get_conversation(conversations, uid, conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="conversation not found")
    dsh_session_id = str(conv.get("dsh_session_id") or "").strip()
    if _use_dsh_backend() and dsh_session_id:
        try:
            status_code, data = await _dsh_archive_session(username, dsh_session_id)
            if status_code != 200 or not isinstance(data, dict) or not data.get("ok"):
                _log.warning(
                    "DSH archive sync failed session=%s status=%s error=%s",
                    dsh_session_id,
                    status_code,
                    data.get("error") if isinstance(data, dict) else None,
                )
        except Exception as e:  # noqa: BLE001
            _log.warning("DSH archive sync failed session=%s: %s", dsh_session_id, e)
    if not chat_store.delete_conversation(
        conversations, messages, uid, conversation_id
    ):
        raise HTTPException(status_code=404, detail="conversation not found")
    _clear_active_if_matches(uid, conversation_id)
    return {"deleted": True, "id": conversation_id}


# ── Streaming chat ───────────────────────────────────────────────────────────


@router.post("/chat/stream")
async def chat_stream_hermes(
    req: HermesChatStreamRequest,
    current_user: dict = Depends(get_current_active_user),
):
    """Stream the user's tenant DSH assistant reply (Hermes rollback optional)."""
    text = req.message.strip()
    if not text:
        raise HTTPException(status_code=400, detail="message is empty")

    uid = _user_id(current_user)
    use_dsh = _use_dsh_backend()
    username = _current_username(current_user)
    cid_in = (req.conversation_id or "").strip()
    is_native_dsh = use_dsh and cid_in.startswith("dsh:")
    native_session_id = cid_in[4:].strip() if is_native_dsh else ""
    if is_native_dsh and not native_session_id:
        raise HTTPException(status_code=404, detail="conversation not found")

    conv_id = cid_in or uuid.uuid4().hex
    conv_title = ""
    dsh_session_id = native_session_id
    user_msg_id = uuid.uuid4().hex
    assistant_msg_id = uuid.uuid4().hex
    history: List[Dict[str, str]] = []
    legacy_messages: List[Dict[str, Any]] = []

    conversations: Any = None
    messages_col: Any = None
    store_ok = False
    try:
        conversations, messages_col = _chat_collections()
        chat_store.ensure_indexes(conversations, messages_col)
        store_ok = True
    except Exception as e:  # noqa: BLE001
        _log.warning("assistant chat store unavailable; streaming without persistence: %s", e)

    if store_ok:
        if is_native_dsh:
            conv = chat_store.get_conversation(conversations, uid, conv_id)
            if not conv:
                created = chat_store.create_conversation(
                    conversations,
                    uid,
                    conversation_id=conv_id,
                    dsh_session_id=native_session_id,
                )
                conv_title = created["title"]
            else:
                conv_title = conv.get("title") or chat_store.DEFAULT_TITLE
                if not conv.get("dsh_session_id"):
                    chat_store.set_dsh_session_id(
                        conversations, uid, conv_id, native_session_id
                    )
        elif cid_in:
            conv = chat_store.get_conversation(conversations, uid, cid_in)
            if not conv:
                raise HTTPException(status_code=404, detail="conversation not found")
            conv_title = conv.get("title") or chat_store.DEFAULT_TITLE
            if use_dsh:
                dsh_session_id = str(conv.get("dsh_session_id") or "").strip()
                if not dsh_session_id:
                    # Pre-migration local conversation: carry its recent turns
                    # into the first DSH session as a readable transcript.
                    legacy_messages = chat_store.get_recent_messages(
                        messages_col, uid, conv_id, chat_store.MAX_HISTORY_MESSAGES
                    )
        else:
            created = chat_store.create_conversation(conversations, uid)
            conv_id = created["id"]
            conv_title = created["title"]
        try:
            chat_store.add_message(
                messages_col,
                conversations,
                uid,
                conv_id,
                "user",
                text,
                message_id=user_msg_id,
            )
            conv_after = chat_store.get_conversation(conversations, uid, conv_id)
            if conv_after:
                conv_title = conv_after.get("title") or conv_title
            if not use_dsh or not dsh_session_id:
                history = chat_store.get_recent_messages(
                    messages_col, uid, conv_id, chat_store.MAX_HISTORY_MESSAGES
                )
        except Exception as e:  # noqa: BLE001
            _log.exception("assistant persist user message failed: %s", e)
            history = []

    _remember_active_conversation(uid, conv_id)

    context = _context_from_request(req.context)
    dsh_user_message = ""
    dsh_request_id = uuid.uuid4().hex
    client_time_zone = (req.client_time_zone or "").strip()
    payload: Dict[str, Any] = {}

    if use_dsh:
        dsh_user_message = await _build_dsh_user_message(
            text, context, uid, legacy_messages, current_user=current_user
        )
    else:
        if not history or history[-1].get("role") != "user":
            history = list(history) + [{"role": "user", "content": text}]

        system_fragments: List[str] = [_BASE_SYSTEM_PROMPT]
        ctx_fragment = chat_store.context_fragment(context)
        if ctx_fragment:
            system_fragments.append(ctx_fragment)

        summary_fragment = await assistant_page_summaries.build_page_summary_fragment(
            context, current_user
        )
        if summary_fragment:
            system_fragments.append(summary_fragment)

        if _should_inject_ladder_context(text, context.get("tab", "")):
            try:
                ladder_payload = await asyncio.to_thread(build_daily_ladder_payload, None)
                system_fragments.append(
                    _ladder_json_for_system_prompt(ladder_payload, _LADDER_INJECT_MAX_CHARS)
                )
            except Exception as e:  # noqa: BLE001
                _log.exception("Hermes BFF ladder prefetch failed: %s", e)
                system_fragments.append(
                    "【连板天梯数据】服务端暂时无法加载数据。请勿编造涨停梯队或股票列表；可说明暂时不可用。"
                )

        if _should_inject_analysis_history_context(text, context.get("tab", "")):
            sym_guess = _guess_symbol_for_history(text)
            try:
                hist_payload = await asyncio.to_thread(
                    build_user_analysis_history_payload,
                    uid,
                    symbol=sym_guess if sym_guess else None,
                    page=1,
                    limit=_ANALYSIS_HISTORY_LIMIT,
                    include_full=True,
                )
                system_fragments.append(
                    _analysis_history_json_for_system_prompt(
                        hist_payload,
                        _ANALYSIS_HISTORY_INJECT_MAX_CHARS,
                        _ANALYSIS_HISTORY_ITEM_MAX_CHARS,
                    )
                )
            except Exception as e:  # noqa: BLE001
                _log.exception("Hermes BFF analysis history prefetch failed: %s", e)
                system_fragments.append(
                    "【自选股深度分析历史】暂时无法从服务端读取历史记录。请勿编造分析内容；可说明暂时不可用。"
                )

        messages: List[Dict[str, str]] = [
            {"role": "system", "content": "\n\n---\n\n".join(system_fragments)}
        ]
        messages.extend(history)
        payload = {
            "model": _HERMES_MODEL,
            "messages": messages,
            "stream": True,
            "temperature": float(os.getenv("HERMES_CHAT_TEMPERATURE", "0.7")),
        }

    async def event_generator():
        yield _sse_data({"type": "conv_id", "conversation_id": conv_id})
        yield _sse_data(
            {
                "type": "msg_id",
                "message_id": assistant_msg_id,
                "user_message_id": user_msg_id,
            }
        )
        if conv_title:
            yield _sse_data({"type": "conv_title", "title": conv_title})

        answer_parts: List[str] = []
        final_answer = ""
        answer = ""

        if use_dsh:
            active_session_id = dsh_session_id
            last_title = conv_title

            def sync_dsh_session_id(sid: str) -> None:
                nonlocal active_session_id
                if not sid or sid == active_session_id:
                    return
                active_session_id = sid
                if store_ok:
                    try:
                        chat_store.set_dsh_session_id(conversations, uid, conv_id, sid)
                    except Exception as e:  # noqa: BLE001
                        _log.exception("assistant bind dsh_session_id failed: %s", e)

            saw_terminal = False
            try:
                async for event in _dsh_stream_events(
                    username,
                    dsh_user_message,
                    session_id=dsh_session_id,
                    request_id=dsh_request_id,
                    client_time_zone=client_time_zone,
                ):
                    etype = event.get("type")
                    if etype == "session":
                        sid = str(event.get("session_id") or "").strip()
                        if sid:
                            sync_dsh_session_id(sid)
                    elif etype == "title":
                        title = str(event.get("title") or "").strip()
                        if title and title != last_title:
                            last_title = title
                            if store_ok:
                                try:
                                    chat_store.rename_conversation(
                                        conversations, uid, conv_id, title
                                    )
                                except Exception as e:  # noqa: BLE001
                                    _log.exception("assistant sync dsh title failed: %s", e)
                            yield _sse_data({"type": "conv_title", "title": title})
                    elif etype == "token":
                        piece = str(event.get("content") or "")
                        if piece:
                            answer_parts.append(piece)
                            yield _sse_data({"type": "token", "content": piece})
                    elif etype == "done":
                        saw_terminal = True
                        sid = str(event.get("session_id") or "").strip()
                        if sid:
                            sync_dsh_session_id(sid)
                        answer_from_done = str(event.get("answer") or "")
                        if answer_from_done.strip():
                            final_answer = answer_from_done
                        title = str(event.get("title") or "").strip()
                        if title and title != last_title:
                            last_title = title
                            if store_ok:
                                try:
                                    chat_store.rename_conversation(
                                        conversations, uid, conv_id, title
                                    )
                                except Exception as e:  # noqa: BLE001
                                    _log.exception("assistant sync dsh title failed: %s", e)
                            yield _sse_data({"type": "conv_title", "title": title})
                    elif etype == "error":
                        saw_terminal = True
                        code = str(event.get("code") or "dsh_chat_failed")
                        message = _dsh_error_message(code, event.get("message"))
                        yield _sse_data(
                            {"type": "error", "code": code, "message": message}
                        )
                        break
                if not saw_terminal:
                    yield _sse_data(
                        {
                            "type": "error",
                            "code": "dsh_stream_ended",
                            "message": _dsh_error_message("dsh_stream_ended"),
                        }
                    )
            finally:
                answer = final_answer or "".join(answer_parts)
                if store_ok and answer.strip():
                    try:
                        chat_store.add_message(
                            messages_col,
                            conversations,
                            uid,
                            conv_id,
                            "assistant",
                            answer,
                            message_id=assistant_msg_id,
                        )
                    except Exception as e:  # noqa: BLE001
                        _log.exception("assistant persist assistant message failed: %s", e)
        else:
            try:
                async for event in _hermes_stream_deltas(payload):
                    if event.get("type") == "token":
                        answer_parts.append(str(event.get("content") or ""))
                    yield _sse_data(event)
            finally:
                answer = "".join(answer_parts)
                if store_ok and answer.strip():
                    try:
                        chat_store.add_message(
                            messages_col,
                            conversations,
                            uid,
                            conv_id,
                            "assistant",
                            answer,
                            message_id=assistant_msg_id,
                        )
                    except Exception as e:  # noqa: BLE001
                        _log.exception("assistant persist assistant message failed: %s", e)

        yield _sse_data(
            {
                "type": "done",
                "conversation_id": conv_id,
                "message_id": assistant_msg_id,
                "answer": answer,
            }
        )
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
