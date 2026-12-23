"""
概念板块分析 API 路由

提供东方财富(DC)和同花顺(THS)概念板块分析的 REST API 接口。
异步任务模式：提交 → 轮询 → 获取结果。
"""

from datetime import datetime
from typing import Optional
from fastapi import APIRouter, Query, Depends, HTTPException
from pydantic import BaseModel
from auth import get_current_active_user
from db import get_db_collections, get_analyzer_db
from bson import ObjectId
from services.analysis_tasks import build_task_doc, can_access_task

router = APIRouter(prefix="/sector-concept", tags=["概念板块分析"])


class AnalyzeRequest(BaseModel):
    date: Optional[str] = None  # YYYYMMDD or YYYY-MM-DD, defaults to today
    source: str = "dc"          # "dc" or "ths"


def serialize_doc(doc: dict) -> dict:
    """Serialize MongoDB doc."""
    if doc is None:
        return None
    result = dict(doc)
    if "_id" in result:
        result["_id"] = str(result["_id"])
    for key in ("created_at", "completed_at", "failed_at", "started_at"):
        if key in result and isinstance(result[key], datetime):
            result[key] = result[key].isoformat()
    return result


@router.post("/analyze", summary="提交概念板块分析任务")
async def submit_sector_analysis(
    request: AnalyzeRequest,
    current_user: dict = Depends(get_current_active_user),
):
    """
    Submit a sector concept analysis task (async).
    
    - source: "dc" (东方财富) or "ths" (同花顺)
    - date: Trade date (YYYYMMDD), defaults to today
    """
    collections = get_db_collections()
    tasks_col = collections["analysis_tasks"]

    source = request.source.lower()
    if source not in ("dc", "ths"):
        raise HTTPException(400, "source must be 'dc' or 'ths'")

    trade_date = request.date
    if not trade_date:
        trade_date = datetime.now().strftime("%Y%m%d")
    trade_date = trade_date.replace("-", "")

    # Check if a task is already running for same date + source
    existing = tasks_col.find_one({
        "type": "sector_concept_analysis",
        "params.date": trade_date,
        "params.source": source,
        "status": {"$in": ["pending", "processing"]},
    })
    if existing:
        return {
            "success": True,
            "task_id": str(existing["_id"]),
            "message": "已有相同分析任务正在处理中",
            "status": existing["status"],
        }

    # Insert new task
    task_doc = build_task_doc(
        current_user=current_user,
        task_type="sector_concept_analysis",
        priority=20,
        params={
            "date": trade_date,
            "source": source,
        },
        source="manual_trigger",
    )
    result = tasks_col.insert_one(task_doc)

    return {
        "success": True,
        "task_id": str(result.inserted_id),
        "message": f"分析任务已提交 ({source.upper()}, {trade_date})",
        "status": "pending",
    }


@router.get("/task/{task_id}", summary="查询分析任务状态")
async def get_task_status(
    task_id: str,
    current_user: dict = Depends(get_current_active_user),
):
    """Poll task status and get result when completed."""
    collections = get_db_collections()
    tasks_col = collections["analysis_tasks"]

    try:
        task = tasks_col.find_one({"_id": ObjectId(task_id)})
    except Exception:
        raise HTTPException(400, "Invalid task_id")

    if not task:
        raise HTTPException(404, "Task not found")
    if not can_access_task(task, current_user):
        raise HTTPException(403, "无权访问此任务")

    response = {
        "success": True,
        "task_id": task_id,
        "status": task.get("status"),
        "created_at": task.get("created_at").isoformat() if task.get("created_at") else None,
    }

    if task["status"] == "completed":
        result = task.get("result", {})
        response["analysis"] = result.get("analysis")
        response["source"] = result.get("source")
        response["source_name"] = result.get("source_name")
        response["trade_date"] = result.get("trade_date")
        response["model"] = result.get("model")
        response["data_summary"] = result.get("data_summary")
        response["completed_at"] = (
            task.get("completed_at").isoformat() if task.get("completed_at") else None
        )
    elif task.get("status") == "completed_with_parse_error":
        result = task.get("result", {})
        response["analysis"] = result.get("analysis")
        response["source"] = result.get("source")
        response["source_name"] = result.get("source_name")
        response["trade_date"] = result.get("trade_date")
        response["model"] = result.get("model")
        response["data_summary"] = result.get("data_summary")
        response["error"] = (
            task.get("error") or result.get("error_detail") or result.get("error") or "结果解析失败"
        )
        response["completed_at"] = (
            task.get("completed_at").isoformat() if task.get("completed_at") else None
        )
    elif task.get("status") == "failed":
        response["error"] = task.get("error", "Unknown error")

    return response


@router.get("/latest", summary="获取最新分析结果")
async def get_latest_analysis(
    source: str = Query("dc", description="数据源: dc 或 ths"),
    date: str = Query(None, description="交易日期 YYYYMMDD，不传则返回最近一条"),
    current_user: dict = Depends(get_current_active_user),
):
    """Get the latest completed analysis for a given source, optionally filtered by date."""
    analysis_col = get_analyzer_db()["sector_concept_analysis"]

    source = source.lower()
    if source not in ("dc", "ths"):
        raise HTTPException(400, "source must be 'dc' or 'ths'")

    query = {"source": source}
    if date:
        trade_date = date.replace("-", "")
        query["trade_date"] = trade_date

    doc = analysis_col.find_one(query, sort=[("created_at", -1)])

    if not doc:
        date_hint = f" for {date}" if date else ""
        return {
            "success": False,
            "error": f"No {source.upper()} analysis found{date_hint}. Please trigger an analysis first.",
        }

    return {
        "success": True,
        "source": source,
        "trade_date": doc.get("trade_date"),
        "analysis": doc.get("analysis"),
        "model": doc.get("model"),
        "data_summary": doc.get("data_summary"),
        "created_at": doc.get("created_at").isoformat() if doc.get("created_at") else None,
    }


@router.get("/tree", summary="获取热点题材树（东财概念口径）")
async def get_hot_topic_tree(
    mode: str = Query("auto", description="口径: auto / intraday / eod"),
    date: str = Query(None, description="交易日期 YYYYMMDD，不传则取最近交易日"),
    current_user: dict = Depends(get_current_active_user),
):
    """热点题材树：父层(东财行业) -> 叶子(东财概念) -> 催化事件。

    口径：
    - ``intraday``：盘中实时概念（``concept_intraday``，严格归因校验）；
    - ``eod``：收盘定稿（``eod``，Tushare 东财概念，定时任务预生成）；
    - ``auto``：优先 eod，没有就降级 concept_intraday，并标明降级原因。

    东财概念与申万行业**严格隔离**；申万行业图见 ``GET /sector-concept/sw-tree``。
    """
    from services.hot_topic_tree import (
        build_concept_intraday_tree,
        load_latest_available,
        load_tree,
        tree_freshness,
    )

    mode = (mode or "auto").lower()
    if mode not in ("auto", "intraday", "eod"):
        raise HTTPException(400, "mode must be 'auto', 'intraday' or 'eod'")

    trade_date = (date or "").replace("-", "")

    # 未指定日期时，取最近的交易日（有快照的那个）
    if not trade_date:
        today = datetime.now().strftime("%Y%m%d")
        from db import get_data_db

        cal = get_data_db()["trade_calendar"]
        try:
            from utils.latest_sse_open_day import latest_sse_open_day

            trade_date = latest_sse_open_day(cal, today)
        except Exception:
            trade_date = today

    fallback_reason = ""
    tree = None
    if mode in ("auto", "eod"):
        tree = load_tree("eod", trade_date)
        if tree is not None and mode == "auto" and not _tree_has_leaves(tree):
            # 收盘树存在但为空（历史 bug 落的空档）：auto 自动降级到概念盘中口径
            tree = None
            fallback_reason = "收盘口径树为空，先用概念盘中口径"
        if tree is None and mode == "eod":
            return {
                "success": False,
                "error": f"{trade_date} 暂无收盘口径题材树（定时任务 16:20 生成）",
                "trade_date": trade_date,
                "mode": "eod",
            }
        if tree is None and not fallback_reason:
            fallback_reason = "收盘口径尚未生成，先用概念盘中口径"

    if tree is None:
        tree = load_tree("concept_intraday", trade_date)
        if tree is None:
            tree = build_concept_intraday_tree(trade_date)
        if tree is None:
            # 当天没有（可能选到非交易日，或概念盘中快照尚未落库）→ 回退最近一份
            tree = load_latest_available("concept_intraday", trade_date)
            if tree is None:
                return {
                    "success": False,
                    "error": (
                        f"{trade_date} 暂无概念口径题材树数据"
                        "（概念盘中口径自新快照启用后可用；历史日期可看收盘口径）"
                    ),
                    "trade_date": trade_date,
                    "mode": mode,
                }
            fallback_reason = f"{trade_date} 无数据，显示最近一份（{tree.get('trade_date')}）"
            tree = {**tree, "meta": {**(tree.get("meta") or {}), "trade_date": tree.get("trade_date")}}
            trade_date = tree.get("trade_date") or trade_date
        else:
            tree = {**tree, "meta": {**(tree.get("meta") or {}), "trade_date": trade_date}}

    meta = tree.get("meta") or {}
    resolved_td = meta.get("trade_date") or trade_date
    resolved_mode = meta.get("mode") or ("eod" if mode == "eod" else "concept_intraday")
    try:
        from services.theme_timeline import annotate_tree

        annotate_tree(tree, resolved_mode, resolved_td)
        meta = tree.get("meta") or meta
    except Exception:
        pass
    freshness = tree_freshness(tree)
    from services.hot_topic_tree import list_snapshots

    validation = (meta.get("driver_validation") or {})
    return {
        "success": True,
        "mode": meta.get("mode"),
        "trade_date": resolved_td,
        "branches": tree.get("branches") or [],
        "stats": tree.get("stats") or {},
        "meta": meta,
        "generated_at": tree.get("generated_at"),
        "as_of": freshness["as_of"],
        "computed_at": freshness["computed_at"],
        "data_updated_at": freshness["data_updated_at"],
        "snapshot_minute": freshness["snapshot_minute"],
        "analysis_updated_at": validation.get("analysis_updated_at"),
        "analysis_bucket": validation.get("analysis_bucket"),
        "pending_symbols": validation.get("pending_symbols") or [],
        "fallback_reason": fallback_reason,
        "snapshots": list_snapshots(trade_date, modes=("eod", "concept_intraday")),
    }


@router.get("/sw-tree", summary="获取申万行业题材树（独立口径）")
async def get_sw_hot_topic_tree(
    mode: str = Query("auto", description="口径: auto / intraday / eod"),
    date: str = Query(None, description="交易日期 YYYYMMDD，不传则取最近交易日"),
    current_user: dict = Depends(get_current_active_user),
):
    """申万行业口径题材树：父层申万一级 -> 叶子申万二级。

    与东财概念树完全隔离：盘中存 ``intraday``，收盘定稿存 ``sw_eod``。
    历史旧盘中快照（同为行业口径）继续作为行业图历史展示。
    """
    from services.hot_topic_tree import (
        build_sw_tree,
        list_snapshots,
        load_latest_available_any,
        load_tree,
        tree_freshness,
    )

    mode = (mode or "auto").lower()
    if mode not in ("auto", "intraday", "eod"):
        raise HTTPException(400, "mode must be 'auto', 'intraday' or 'eod'")

    trade_date = (date or "").replace("-", "")
    if not trade_date:
        today = datetime.now().strftime("%Y%m%d")
        from db import get_data_db

        cal = get_data_db()["trade_calendar"]
        try:
            from utils.latest_sse_open_day import latest_sse_open_day

            trade_date = latest_sse_open_day(cal, today)
        except Exception:
            trade_date = today

    fallback_reason = ""
    tree = None
    if mode in ("auto", "eod"):
        tree = load_tree("sw_eod", trade_date)
        if tree is None:
            fallback_reason = "申万收盘定稿尚未生成，先用行业盘中口径"
        if tree is None:
            tree = load_tree("intraday", trade_date)
            if tree is None:
                tree = build_sw_tree(trade_date, eod=False)
            if tree is None:
                tree = load_latest_available_any(("sw_eod", "intraday"), trade_date)
            if tree is None:
                return {
                    "success": False,
                    "error": f"{trade_date} 暂无申万行业题材树数据",
                    "trade_date": trade_date,
                    "mode": mode,
                }
            if tree.get("trade_date") != trade_date:
                fallback_reason = (
                    fallback_reason
                    or f"{trade_date} 无行业快照，显示最近一份（{tree.get('trade_date')}）"
                )
                trade_date = tree.get("trade_date") or trade_date
    else:
        tree = load_tree("intraday", trade_date)
        if tree is None:
            tree = build_sw_tree(trade_date, eod=False)
        if tree is None:
            tree = load_latest_available_any(("intraday",), trade_date)
            if tree is None:
                return {
                    "success": False,
                    "error": f"{trade_date} 暂无申万行业盘中数据",
                    "trade_date": trade_date,
                    "mode": mode,
                }
            fallback_reason = f"{trade_date} 无数据，显示最近一份（{tree.get('trade_date')}）"
            trade_date = tree.get("trade_date") or trade_date

    meta = tree.get("meta") or {}
    resolved_td = meta.get("trade_date") or trade_date
    freshness = tree_freshness(tree)
    return {
        "success": True,
        "mode": meta.get("mode"),
        "taxonomy": "shenwan",
        "trade_date": resolved_td,
        "branches": tree.get("branches") or [],
        "stats": tree.get("stats") or {},
        "meta": meta,
        "generated_at": tree.get("generated_at"),
        "as_of": freshness["as_of"],
        "computed_at": freshness["computed_at"],
        "data_updated_at": freshness["data_updated_at"],
        "snapshot_minute": freshness["snapshot_minute"],
        "fallback_reason": fallback_reason,
        "snapshots": list_snapshots(trade_date, modes=("sw_eod", "intraday")),
    }


def _tree_has_leaves(tree: dict) -> bool:
    for branch in tree.get("branches") or []:
        if branch.get("children"):
            return True
    return False


@router.get("/theme/{name}/timeline", summary="题材跨日时间线与阶段")
async def get_theme_timeline(
    name: str,
    mode: str = Query("auto", description="口径: auto / eod / intraday"),
    days: int = Query(60, ge=5, le=250, description="回看交易日数"),
    date: str = Query(None, description="截止交易日期 YYYYMMDD，不传则取最近"),
    current_user: dict = Depends(get_current_active_user),
):
    """跨日题材时间线 + 描述性阶段标签（不调用 Tushare；规则未回测，非交易信号）。"""
    from services.theme_timeline import build_timeline

    trade_date = (date or "").replace("-", "") or None
    # 概念树的口径已统一为东财概念：intraday 映射到 concept_intraday，
    # 避免把申万行业盘中台账混进概念时间线。
    timeline_mode = "concept_intraday" if (mode or "").lower() == "intraday" else mode
    return build_timeline(name, mode=timeline_mode, days=days, on_or_before=trade_date)


@router.get("/tree/snapshots", summary="列出当日题材树快照")
async def get_hot_topic_tree_snapshots(
    date: str = Query(None, description="交易日期 YYYYMMDD，不传则取今天"),
    current_user: dict = Depends(get_current_active_user),
):
    """列出某日已有的题材树快照（盘中各时点 + 收盘定稿），用于切换与比对。"""
    from services.hot_topic_tree import list_snapshots

    trade_date = (date or datetime.now().strftime("%Y%m%d")).replace("-", "")
    return {
        "success": True,
        "trade_date": trade_date,
        "snapshots": list_snapshots(trade_date),
    }
