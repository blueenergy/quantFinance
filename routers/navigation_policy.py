"""
主导航可见性 —— 由模块授权决定（2026-12-02 起）。

每个模块在 ``finance.modules`` 里有一个状态（default / quota / subscribable /
closed），用户可见的 tab = default ∪ quota ∪ 用户已开通的 subscribable。
closed 一律不可见；管理员可见除 closed 外的全部。

`KNOWN_MAIN_TABS` 只保留 tab id 与顺序，第二列的 req_vip 已不再参与判定
（历史遗留，等级制下线后仅作注释）。
"""
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Response

from auth import get_current_active_user
from services.module_registry import effective_module_keys

# (tab_id, requires_vip_or_premium) — keep in sync with dashboard useNavigationShell baseTabs
KNOWN_MAIN_TABS: List[tuple] = [
    ("market-events", False),
    ("corporate-events", False),
    ("global-market-brief", False),
    ("news-flash", False),
    ("market-analysis", False),
    ("limit-up-ladder", False),
    ("market-risk", False),
    ("market-regime", False),
    ("market-stats", False),
    ("market-volume", False),
    ("market-trend", False),
    ("market-intraday", False),
    ("national-team", True),
    ("sentiment-board", False),
    ("china-macro", False),
    ("us-rates", False),
    ("x-influencer-voices", False),
    ("theme-lag-recommend", False),
    ("daily-gold-picks", False),
    ("sector-concept", True),
    ("concept-follow", False),
    ("hot-stock", True),
    ("etf", True),
    ("earnings-hunter", True),
    ("shenwan-index", True),
    ("hk-valuation", True),
    ("industry-chain", True),
    ("history", False),
    ("stock-workbench", False),
    ("fund-inventory", False),
    ("fund-copywork", False),
    ("strategy-pool", False),
    ("ranking", False),
    ("entropy-ranking", False),
    ("chip-monitor", False),
    ("watchlist", False),
    ("backtest", False),
    ("strategy-lab", False),
    ("factor-backtest", False),
    ("factor-registry", False),
    ("portfolio-research", False),
    ("model-training", False),
    ("model-scores", False),
    ("portfolio-plans", False),
    ("portfolio-overview", False),
    ("strategies", False),
    ("strategy-workers", False),
    ("trade-executions", False),
    ("trading-manual", False),
    ("analysis-task-queue", False),
    ("spectrum", False),
    ("realtime-spectrum", False),
    ("intraday-t0", False),
    ("market-insights", False),
    ("securities", False),
    ("user-profile", False),
    ("data-catalog", False),
    ("knowledge-base", False),
    ("chat", False),
    ("kline-comparison", False),
    ("index-kline", False),
    ("futures-kline", False),
]


def _known_tab_ids() -> List[str]:
    return [t[0] for t in KNOWN_MAIN_TABS]


def compute_visible_tab_ids(
    user: Dict[str, Any],
    cells: Optional[Dict[str, Dict[str, Any]]] = None,  # kept for callers/tests; unused
) -> List[str]:
    """Ordered list of main tab ids the user may see, from the module registry."""
    effective = effective_module_keys(user)
    return [tab_id for tab_id, _req_vip in KNOWN_MAIN_TABS if tab_id in effective]


user_router = APIRouter(tags=["主导航"])


@user_router.get("/navigation-tabs")
def get_my_navigation_tabs(
    response: Response,
    current_user: dict = Depends(get_current_active_user),
):
    """Return visible main tab ids for the current user (from entitlements matrix)."""
    # Per-user payload; avoid CDN/proxy/browser serving a stale list for another session.
    response.headers["Cache-Control"] = "private, no-store, max-age=0"
    visible = compute_visible_tab_ids(current_user)
    return {"success": True, "data": {"visible_tab_ids": visible}}
