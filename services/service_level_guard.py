"""服务级别闸门：判定用户能否执行某个策略。

前端的 VIP 限制只是把控件 disable 掉，HTTP 层从来没校验过 —— 免费用户直接
调 API 就能提交 VIP 策略的回测。这里是唯一判定点，供所有「真正会执行策略」的
入口复用（回测任务、回测批次、自选股策略）。

等级是**有序**的：free < basic < vip < premium。所以 premium 也能通过 vip 门槛；
旧实现用 ``service_level != "vip"`` 的等值比较，会把 premium 用户误拒。

每个策略的要求来自 ``strategy_metadata.min_service_level``（由 quant-strategies
发布）。该集合历史上一直没带这个字段，导致所有策略都被当成 free —— 所以内置
一份兜底映射；metadata 里有合法显式值时以它为准，缺失或读取失败时用兜底，
避免闸门因为「发布链路没跟上」而静默失效。
"""
import logging
from typing import Any, Dict, Iterable, Optional

from fastapi import HTTPException

log = logging.getLogger(__name__)

SERVICE_LEVELS = ("free", "basic", "vip", "premium")
DEFAULT_MIN_SERVICE_LEVEL = "free"

# metadata 缺字段 / 读不到时的兜底。与 strategy.py 的 fallback 映射保持一致
# （``_list_strategies_fallback`` 里 hidden_dragon / single_yang 标为 vip）。
BUILTIN_MIN_SERVICE_LEVEL: Dict[str, str] = {
    "hidden_dragon": "vip",
    "single_yang": "vip",
}


def level_rank(level: Optional[str]) -> int:
    """等级 → 序号。未知或缺失一律按最低等级（与后端 _resolve_user_level 一致）。"""
    text = str(level or "").strip().lower()
    try:
        return SERVICE_LEVELS.index(text)
    except ValueError:
        return 0


def user_level_rank(current_user: Optional[Dict[str, Any]]) -> int:
    """当前用户的等级序号。管理员直接给到最高等级，不参与比较。"""
    if not current_user:
        return 0
    if current_user.get("is_admin") is True:
        return len(SERVICE_LEVELS) - 1
    level = current_user.get("service_level")
    if level is None and current_user.get("is_vip"):
        level = "vip"
    return level_rank(level)


def load_min_service_level_map(collections: Dict[str, Any]) -> Dict[str, str]:
    """读每个策略的最低等级要求。

    读不到集合时退回内置映射（而不是退回「全部 free」）—— 否则一次集合丢失
    就会把 VIP 策略重新放给所有用户。metadata 里没有该字段的条目保持内置值。
    """
    mapping = dict(BUILTIN_MIN_SERVICE_LEVEL)

    collection = (collections or {}).get("strategy_metadata")
    if collection is None:
        return mapping

    try:
        docs = collection.find({}, {"_id": 0, "key": 1, "min_service_level": 1})
        for doc in docs:
            key = doc.get("key")
            level = str(doc.get("min_service_level") or "").strip().lower()
            if key and level in SERVICE_LEVELS:
                mapping[key] = level
    except Exception as exc:  # noqa: BLE001 - 兜底优先于抛错
        log.warning("strategy_metadata 读取失败，使用内置等级映射: %s", exc)

    return mapping


def required_level_for(strategy_key: str, mapping: Dict[str, str]) -> str:
    return mapping.get(strategy_key, DEFAULT_MIN_SERVICE_LEVEL)


def require_min_service_level(
    current_user: Optional[Dict[str, Any]],
    collections: Dict[str, Any],
    strategy_keys: Iterable[str],
) -> None:
    """任一策略超出用户等级时抛 403。通过则静默返回。"""
    keys = [key for key in (strategy_keys or []) if key]
    if not keys:
        return

    mapping = load_min_service_level_map(collections)
    rank = user_level_rank(current_user)

    for key in keys:
        required = required_level_for(key, mapping)
        if rank < level_rank(required):
            raise HTTPException(
                status_code=403,
                detail=f"策略 {key} 仅对 {required.upper()} 及以上等级用户开放",
            )
