"""Futures K-line API routes."""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Query

from auth import get_current_active_user
from db import data_db
from services.commodity_futures import (
    DEFAULT_LOOKBACK_DAYS,
    DEFAULT_MOVE_THRESHOLD_PCT,
    DEFAULT_TOP_N,
    recent_commodity_moves,
)
from services.futures_varieties import list_futures_varieties

router = APIRouter()

_fut_daily = data_db["fut_daily"]


@router.get("/futures/varieties")
def get_futures_varieties(current_user: dict = Depends(get_current_active_user)):
    payload = list_futures_varieties()
    return {
        "success": True,
        "data": payload,
        "count": len(payload["all"]),
    }


@router.get("/futures/commodity-moves")
def get_futures_commodity_moves(
    lookback_days: int = Query(DEFAULT_LOOKBACK_DAYS, ge=1, le=30),
    move_threshold_pct: float = Query(DEFAULT_MOVE_THRESHOLD_PCT, ge=0.0, le=50.0),
    top_n: int = Query(DEFAULT_TOP_N, ge=1, le=50),
    as_of: Optional[str] = Query(None, description="截止日 YYYYMMDD，缺省取最新"),
    current_user: dict = Depends(get_current_active_user),
):
    moves = recent_commodity_moves(
        _fut_daily,
        as_of=as_of,
        lookback_days=lookback_days,
        move_threshold_pct=move_threshold_pct,
        top_n=top_n,
    )
    return {
        "success": True,
        "data": {
            "moves": moves,
            "lookback_days": lookback_days,
            "move_threshold_pct": move_threshold_pct,
            "as_of": as_of,
        },
        "count": len(moves),
    }
