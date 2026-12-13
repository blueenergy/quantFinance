"""Read-only HK valuation screen API."""
from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from auth import get_current_active_user
from db import get_data_db
from services.hk_valuation import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    SORT_FIELDS,
    latest_payload,
    screen_hk,
)

router = APIRouter(prefix="/hk-valuation", tags=["港股估值"])


def _collection() -> Any:
    return get_data_db().get("hk_daily_basic")


@router.get("/latest", summary="港股估值快照的最新交易日与覆盖")
async def get_hk_valuation_latest(
    current_user: Dict[str, Any] = Depends(get_current_active_user),
):
    payload = latest_payload(_collection())
    return {"success": True, "data": payload}


@router.get("/screen", summary="港股 PE/PB 升序筛选（全市场快照）")
async def get_hk_valuation_screen(
    trade_date: Optional[str] = Query(None, description="YYYYMMDD；缺省取最新快照"),
    pe_ttm_max: Optional[float] = Query(None, description="PE TTM 上限；不传则不限"),
    pe_ttm_min: Optional[float] = Query(None, description="PE TTM 下限；不传则不限"),
    pb_max: Optional[float] = Query(
        None, description="PB 上限（仅东财 fallback 源有 PB；腾讯主源 pb 为 null）"
    ),
    min_market_cap: Optional[float] = Query(
        None, description="总市值下限（HKD）；如 5e9 = 50 亿 HKD"
    ),
    exclude_loss: bool = Query(True, description="剔除 PE<=0 / PE 缺失的亏损股"),
    sort: str = Query("pe_ttm", description=f"排序字段：{', '.join(SORT_FIELDS)}"),
    order: str = Query("asc", description="asc / desc"),
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT, description="返回条数"),
    offset: int = Query(0, ge=0, description="偏移"),
    current_user: Dict[str, Any] = Depends(get_current_active_user),
):
    try:
        payload = screen_hk(
            _collection(),
            trade_date=trade_date,
            pe_ttm_max=pe_ttm_max,
            pe_ttm_min=pe_ttm_min,
            pb_max=pb_max,
            min_market_cap=min_market_cap,
            exclude_loss=exclude_loss,
            sort=sort,
            order=order,
            limit=limit,
            offset=offset,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"success": True, "data": payload}
