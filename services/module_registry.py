"""模块授权注册表 —— 用户能看见/使用哪些模块的唯一判定点。

模型（2026-12-02 定稿）：
- 没有等级（free/basic/vip/premium），只有模块。
- 每个模块一个状态：
    default       默认开通（所有用户可见）
    quota         可见但有额度（未订阅=基础额度，订阅=更高额度）
    subscribable  需申请/开通后才可见
    closed        不对外开放（不展示、不可申请、授权也不生效）
- 用户额外开通的模块记在 ``users.entitlements``（模块 key 数组）。
- 生效模块 = default ∪ quota ∪ 用户 entitlements（closed 一律排除）。
- 目录存 ``finance.modules`` 集合，管理端可改；集合缺失时退回内置目录。

配额复用 ``quota_usage``（QuotaManager 的 feature 计数），按模块 key 计。
"""
import logging
import os
import time
from typing import Any, Dict, Iterable, Optional, Set

from fastapi import HTTPException

log = logging.getLogger(__name__)

MODULE_STATES = ("default", "subscribable", "quota", "closed")
VISIBLE_STATES = ("default", "quota")  # 无需申请即可见

MODULE_CACHE_TTL = 60.0
_modules_cache: Optional[Dict[str, Dict[str, Any]]] = None
_modules_cache_ts = 0.0

# 两个受限策略归入「策略股池」模块（方案 a）。策略元数据里若带
# ``requires_module`` 则以它为准，这里只是缺省。
DEFAULT_STRATEGY_MODULES: Dict[str, str] = {
    "hidden_dragon": "strategy-pool",
    "single_yang": "strategy-pool",
}

# 种子目录：仅用于首次写入 finance.modules，以及集合不可读时的兜底。
# 运行期的权威来源是数据库，管理端改这里不影响已部署配置。
DEFAULT_MODULE_CATALOG = [
    {"key": "market-events", "title": "📅 交易日历", "group": "overview", "order": 1, "description": "交易日、节假日与关键事件一览，帮助安排交易节奏。", "state": "default", "quota": None},
    {"key": "corporate-events", "title": "📢 公司公告事件", "group": "overview", "order": 2, "description": "全市场公告的事件流：回购、增减持、重组、业绩预告、处罚、解禁等。", "state": "default", "quota": None},
    {"key": "global-market-brief", "title": "🌍 全球市场简报", "group": "overview", "order": 2, "description": "隔夜外盘、汇率与大宗商品的要点摘要。", "state": "default", "quota": None},
    {"key": "news-flash", "title": "📰 新闻快讯", "group": "overview", "order": 2, "description": "国际与国内财经新闻快讯，按主题分类。", "state": "default", "admin_only": False, "quota": None},
    {"key": "data-pulse", "title": "🛰️ 数据脉搏", "group": "overview", "order": 3, "description": "已并入管理后台「数据脉搏」（数据合约与评分自查）。", "state": "closed", "admin_only": True, "quota": None},
    {"key": "market-analysis", "title": "🤖 AI大盘分析", "group": "overview", "order": 4, "description": "基于模型对当日大盘走势与热点给出解读。", "state": "default", "quota": None},
    {"key": "limit-up-ladder", "title": "📊 连板天梯", "group": "market", "order": 5, "description": "涨停梯队与连板高度分布，观察情绪强弱。", "state": "default", "quota": None},
    {"key": "market-risk", "title": "🚨 风险预警", "group": "overview", "order": 6, "description": "波动、资金与情绪的异常信号汇总。", "state": "default", "quota": None},
    {"key": "market-regime", "title": "📡 广度估值", "group": "overview", "order": 7, "description": "市场广度与估值分位，判断当前所处位置。", "state": "default", "quota": None},
    {"key": "market-stats", "title": "📉 市场统计", "group": "overview", "order": 8, "description": "涨跌家数、成交额、换手率等基础统计。", "state": "subscribable", "quota": None},
    {"key": "market-volume", "title": "🌊 量能水位", "group": "overview", "order": 9, "description": "成交量与资金水位的对比视图。", "state": "subscribable", "quota": None},
    {"key": "market-trend", "title": "🧭 趋势全景", "group": "market", "order": 10, "description": "指数与板块的中短期趋势刻画。", "state": "subscribable", "quota": None},
    {"key": "market-intraday", "title": "⚡ 盘中强弱", "group": "market", "order": 11, "description": "分时强弱对比，观察当日风格与资金方向。", "state": "subscribable", "quota": None},
    {"key": "national-team", "title": "🏛️ 国家队动向", "group": "market", "order": 12, "description": "国家队 ETF 申赎与持仓变化追踪。", "state": "subscribable", "quota": None},
    {"key": "sentiment-board", "title": "🌡️ 舆情面板", "group": "market", "order": 12, "description": "东财千股千评的聚合关注度、机构参与度与新闻关键词；仅描述，不构成交易信号。", "state": "subscribable", "quota": None},
    {"key": "china-macro", "title": "🇨🇳 中国宏观", "group": "macro", "order": 13, "description": "国内宏观指标与政策要点。", "state": "subscribable", "quota": None},
    {"key": "us-rates", "title": "🇺🇸 美国利率", "group": "macro", "order": 14, "description": "美债收益率与加息预期跟踪。", "state": "subscribable", "quota": None},
    {"key": "x-influencer-voices", "title": "🐦 X大V情报", "group": "market", "order": 15, "description": "X 平台大 V 观点情报（已退役）。", "state": "closed", "quota": None},
    {"key": "theme-lag-recommend", "title": "📌 主题补涨", "group": "screening", "order": 16, "description": "主题补涨候选（已关闭）。", "state": "closed", "quota": None},
    {"key": "daily-gold-picks", "title": "⭐ 每日金股", "group": "screening", "order": 17, "description": "每日金股推荐（已关闭）。", "state": "closed", "quota": None},
    {"key": "sector-concept", "title": "📈 概念板块", "group": "screening", "order": 18, "description": "概念板块的资金、涨幅与热度排行。", "state": "subscribable", "quota": None},
    {"key": "concept-follow", "title": "🧭 概念跟涨预测", "group": "screening", "order": 18, "description": "基于盘中概念热度树预测 T+1 同概念成员跟涨潜力，并展示事后验证与样本可靠性（规则基线 v1，非交易信号）。", "state": "default", "quota": None},
    {"key": "hot-stock", "title": "🔥 热股分析", "group": "screening", "order": 19, "description": "热门个股的资金流向、情绪与题材归因。", "state": "subscribable", "quota": None},
    {"key": "etf", "title": "💰 ETF淘金", "group": "stock", "order": 20, "description": "ETF 份额、资金流与轮动机会。", "state": "subscribable", "quota": None},
    {"key": "earnings-hunter", "title": "🎯 财报猎手", "group": "stock", "order": 21, "description": "财报季的业绩超预期与预告信号。", "state": "subscribable", "quota": None},
    {"key": "shenwan-index", "title": "📊 申万行业研究", "group": "stock", "order": 22, "description": "申万一级/二级行业表现与轮动。", "state": "subscribable", "quota": None},
    {"key": "hk-valuation", "title": "🇭🇰 港股估值", "group": "stock", "order": 22, "description": "港股全市场 PE TTM 升序筛选，定位低估值标的。", "state": "subscribable", "quota": None},
    {"key": "industry-chain", "title": "🕸️ 产业链图谱", "group": "stock", "order": 22.5, "description": "产品级产业链图谱：节点层级、上下游投入关系与公司映射。", "state": "subscribable", "quota": None},
    {"key": "history", "title": "🔍 个股深度分析", "group": "stock", "order": 23, "description": "单只个股的历史行情与多维数据回看。", "state": "default", "quota": None},
    {"key": "stock-workbench", "title": "🔬 个股工作台", "group": "stock", "order": 24, "description": "把一只股票的价量、资金与基本面集中呈现。", "state": "subscribable", "quota": None},
    {"key": "fund-inventory", "title": "🗃️ 公募库存", "group": "screening", "order": 25, "description": "公募基金的持仓与调仓观察。", "state": "subscribable", "quota": None},
    {"key": "fund-copywork", "title": "📝 抄作业", "group": "screening", "order": 26, "description": "跟随机构持仓变化的参考视图。", "state": "subscribable", "quota": None},
    {"key": "strategy-pool", "title": "🎯 策略股池", "group": "strategy", "order": 27, "description": "各策略当前选出的股票池。", "state": "subscribable", "quota": None},
    {"key": "ranking", "title": "🏆 金榜", "group": "screening", "order": 28, "description": "多因子综合排名榜单。", "state": "subscribable", "quota": None},
    {"key": "entropy-ranking", "title": "🎲 熵值排名", "group": "screening", "order": 29, "description": "按熵值刻画个股的不确定性与活跃度。", "state": "subscribable", "quota": None},
    {"key": "chip-monitor", "title": "🧩 筹码监控", "group": "screening", "order": 30, "description": "筹码分布与集中度变化。", "state": "subscribable", "quota": None},
    {"key": "watchlist", "title": "⭐ 自选股", "group": "stock", "order": 31, "description": "自选股列表与实时行情。", "state": "default", "quota": None},
    {"key": "backtest", "title": "📊 回测管理", "group": "strategy", "order": 32, "description": "回测管理（已退役，入口并入策略实验室）。", "state": "closed", "quota": None},
    {"key": "strategy-lab", "title": "🧪 策略实验室", "group": "strategy", "order": 33, "description": "提交批量回测实验，验证参数与组合（每周有额度）。", "state": "quota", "quota": {"default": {"limit": 2, "period": "week"}, "subscribed": {"limit": 20, "period": "week"}}},
    {"key": "factor-backtest", "title": "🧬 因子回测", "group": "strategy", "order": 34, "description": "验证单因子或因子组的横截面有效性（每周有额度）。", "state": "quota", "quota": {"default": {"limit": 2, "period": "week"}, "subscribed": {"limit": 20, "period": "week"}}},
    {"key": "factor-registry", "title": "📚 因子注册表", "group": "strategy", "order": 35, "description": "查看已发布因子的定义、口径与统计。", "state": "subscribable", "quota": None},
    {"key": "factor-incremental", "title": "🔬 因子增量 A/B", "group": "strategy", "order": 36, "description": "用配对 walk-forward 验证候选因子是否给模型带来增量（每周有额度）。", "state": "quota", "quota": {"default": {"limit": 2, "period": "week"}, "subscribed": {"limit": 10, "period": "week"}}},
    {"key": "portfolio-research", "title": "🧩 组合研究", "group": "strategy", "order": 36, "description": "对组合权重与参数做研究性扫描（每周有额度）。", "state": "quota", "quota": {"default": {"limit": 2, "period": "week"}, "subscribed": {"limit": 20, "period": "week"}}},
    {"key": "model-training", "title": "🧠 模型工厂", "group": "strategy", "order": 37, "description": "训练与评估自有模型（每周有额度）。", "state": "quota", "quota": {"default": {"limit": 2, "period": "week"}, "subscribed": {"limit": 20, "period": "week"}}},
    {"key": "model-scores", "title": "🧮 模型评分", "group": "screening", "order": 38, "description": "模型输出的个股评分与分档。", "state": "subscribable", "quota": None},
    {"key": "portfolio-plans", "title": "📋 组合交易计划", "group": "trading", "order": 39, "description": "由研究结果生成可执行的调仓计划。", "state": "subscribable", "quota": None},
    {"key": "portfolio-overview", "title": "📊 组合总览", "group": "trading", "order": 40, "description": "账户与策略组合的实时总览。", "state": "subscribable", "quota": None},
    {"key": "strategies", "title": "⚙️ 策略配置", "group": "trading", "order": 41, "description": "配置策略参数并绑定交易账户。", "state": "subscribable", "quota": None},
    {"key": "strategy-workers", "title": "🚀 策略运行", "group": "trading", "order": 42, "description": "查看策略实例的运行状态与心跳。", "state": "subscribable", "quota": None},
    {"key": "trade-executions", "title": "📜 交易记录", "group": "trading", "order": 43, "description": "成交与委托明细。", "state": "subscribable", "quota": None},
    {"key": "trading-manual", "title": "⚡ 交易执行", "group": "trading", "order": 44, "description": "人工下单与交易干预入口。", "state": "subscribable", "quota": None},
    {"key": "analysis-task-queue", "title": "🗂️ 分析任务队列", "group": "system", "order": 45, "description": "深度分析任务的排队与进度。", "state": "subscribable", "quota": None},
    {"key": "spectrum", "title": "☯️ 阴阳谱", "group": "market", "order": 46, "description": "用阴阳谱刻画市场结构。", "state": "default", "quota": None},
    {"key": "realtime-spectrum", "title": "⏱️ 实时阴阳谱", "group": "market", "order": 47, "description": "盘中实时版阴阳谱。", "state": "subscribable", "quota": None},
    {"key": "intraday-t0", "title": "🔄 日内T+0", "group": "trading", "order": 48, "description": "日内回转机会与信号。", "state": "subscribable", "quota": None},
    {"key": "market-insights", "title": "👀 火眼金睛", "group": "market", "order": 49, "description": "事件驱动的市场洞察。", "state": "subscribable", "quota": None},
    {"key": "securities", "title": "💼 账户工作台", "group": "trading", "order": 50, "description": "券商账户绑定、资金与持仓。", "state": "subscribable", "quota": None},
    {"key": "user-profile", "title": "👤 用户配置", "group": "system", "order": 51, "description": "个人资料、安全设置与 LLM 配置。", "state": "default", "quota": None},
    {"key": "chat", "title": "🤖 AI助手", "group": "system", "order": 52, "description": "AI 助手（已退役）。", "state": "closed", "quota": None},
    {"key": "kline-comparison", "title": "📈 走势对比", "group": "stock", "order": 53, "description": "多标的走势叠加对比。", "state": "default", "quota": None},
    {"key": "index-kline", "title": "📊 指数K线", "group": "stock", "order": 54, "description": "主要指数的 K 线与技术指标。", "state": "subscribable", "quota": None},
    {"key": "futures-kline", "title": "📉 期货K线", "group": "stock", "order": 55, "description": "股指期货等期货品种的 K 线。", "state": "subscribable", "quota": None},
    {"key": "data-catalog", "title": "🗂️ 数据目录", "group": "data", "order": 56, "description": "数据资产目录：集合用途、字段、来源、消费方与生命周期。", "state": "subscribable", "quota": None},
    {"key": "knowledge-base", "title": "📚 投研知识库", "group": "data", "order": 57, "description": "研报、公告与年报的检索问答、跨源对比与事实库（附页级引用）。", "state": "default", "quota": None},
    {"key": "assistant", "title": "🤖 问小悟", "group": "system", "order": 58, "description": "页面内的量化 AI 助手：结合当前页面与数据回答问题、做研究分析。", "state": "subscribable", "quota": None},
]


def _normalize_doc(doc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    key = str(doc.get("key") or "").strip()
    state = str(doc.get("state") or "").strip().lower()
    if not key or state not in MODULE_STATES:
        return None
    quota = doc.get("quota") if isinstance(doc.get("quota"), dict) else None
    return {
        "key": key,
        "title": doc.get("title") or key,
        "group": doc.get("group") or "system",
        "order": doc.get("order") if isinstance(doc.get("order"), int) else 999,
        "description": str(doc.get("description") or ""),
        "state": state,
        "admin_only": bool(doc.get("admin_only")),
        "quota": quota,
    }


def _unit_test_mode() -> bool:
    """单测/CI 模式：没有 Mongo 可用，直接用内置目录，避免 30 秒连接超时。

    ``tests/conftest.py`` 会设置 ``USE_IN_MEMORY_DB=1``。生产环境不设该变量，
    因此仍然以 ``finance.modules`` 为准。
    """
    return str(os.getenv("USE_IN_MEMORY_DB", "")).lower() in ("1", "true", "yes")


def load_modules(force: bool = False) -> Dict[str, Dict[str, Any]]:
    """模块目录：优先读数据库，读不到用内置目录（而不是抛错）。"""
    global _modules_cache, _modules_cache_ts
    now = time.monotonic()
    if not force and _modules_cache is not None and now - _modules_cache_ts < MODULE_CACHE_TTL:
        return _modules_cache

    if _unit_test_mode():
        _modules_cache = {row["key"]: dict(row) for row in DEFAULT_MODULE_CATALOG}
        _modules_cache_ts = now
        return _modules_cache

    # 内置目录做底，数据库逐条覆盖（与 entitlements_matrix._merge_cells 同一思路）：
    # 库里只改了一部分时，其余模块仍然存在，不会因为一次部分写入而消失。
    # 要停用某个模块请把 state 改为 closed，而不是删文档。
    mapping: Dict[str, Dict[str, Any]] = {row["key"]: dict(row) for row in DEFAULT_MODULE_CATALOG}
    try:
        from db import get_db_collections  # 延迟导入，避免模块加载期建连接
        collection = get_db_collections().get("modules")
        if collection is not None:
            for doc in collection.find({}):
                norm = _normalize_doc(doc)
                if norm:
                    mapping[norm["key"]] = norm
    except Exception as exc:  # noqa: BLE001 - 兜底优先于抛错
        log.warning("modules 集合读取失败，使用内置目录: %s", exc)

    _modules_cache = mapping
    _modules_cache_ts = now
    return mapping


def invalidate_cache() -> None:
    global _modules_cache, _modules_cache_ts
    _modules_cache = None
    _modules_cache_ts = 0.0


def get_module(module_key: str) -> Optional[Dict[str, Any]]:
    return load_modules().get(module_key)


def module_state(module_key: str) -> str:
    module = get_module(module_key)
    return module["state"] if module else "closed"


def all_known_module_keys() -> Set[str]:
    return set(load_modules().keys())


def granted_module_keys(user: Optional[Dict[str, Any]]) -> Set[str]:
    """用户显式开通的模块（``users.entitlements``）。"""
    raw = (user or {}).get("entitlements")
    if not isinstance(raw, (list, tuple, set)):
        return set()
    return {str(item).strip() for item in raw if str(item or "").strip()}


def effective_module_keys(user: Optional[Dict[str, Any]]) -> Set[str]:
    """生效模块 = default ∪ quota ∪ 用户 entitlements；closed 一律排除。"""
    modules = load_modules()
    known = set(modules.keys())
    base = {key for key, doc in modules.items() if doc["state"] in VISIBLE_STATES}

    if (user or {}).get("is_admin") is True:
        return {key for key, doc in modules.items() if doc["state"] != "closed"}

    granted = granted_module_keys(user) & known
    visible = base | granted
    return {
        key for key in visible
        if modules[key]["state"] != "closed" and not modules[key].get("admin_only")
    }


def can_access_module(user: Optional[Dict[str, Any]], module_key: str) -> bool:
    return module_key in effective_module_keys(user)


def require_module(user: Optional[Dict[str, Any]], module_key: str) -> None:
    if not can_access_module(user, module_key):
        raise HTTPException(
            status_code=403,
            detail=f"模块 {module_key} 未开通，请到「服务目录」申请",
        )


def strategy_required_module(strategy_key: str) -> Optional[str]:
    if not strategy_key:
        return None
    return DEFAULT_STRATEGY_MODULES.get(strategy_key)


def require_strategy_access(
    user: Optional[Dict[str, Any]],
    strategy_keys: Iterable[str],
) -> None:
    """受限策略需要对应模块。未受限的策略一律放行。"""
    for key in strategy_keys or []:
        module_key = strategy_required_module(key)
        if module_key:
            require_module(user, module_key)


def quota_profile(user: Optional[Dict[str, Any]], module_key: str) -> Dict[str, Any]:
    """返回 ``{"limit": n, "period": "week"|"month", "subscribed": bool}``。

    非 quota 型模块返回 ``{"limit": 0, ...}``，调用方据此视为不限。
    """
    module = get_module(module_key)
    if not module or module["state"] != "quota":
        return {"limit": 0, "period": "week", "subscribed": False}

    subscribed = module_key in granted_module_keys(user)
    quota = module.get("quota") or {}
    slot = quota.get("subscribed" if subscribed else "default") or {}
    limit = slot.get("limit")
    period = slot.get("period") or "week"
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 0
    return {"limit": limit, "period": period, "subscribed": subscribed}


def check_module_quota(user: Optional[Dict[str, Any]], module_key: str) -> bool:
    """额度是否还够。非 quota 型模块恒为 True。"""
    profile = quota_profile(user, module_key)
    if not profile["limit"]:
        return True
    from services.quota_manager import QuotaManager
    from db import get_db_collections

    user_id = str((user or {}).get("id") or "")
    if not user_id:
        return True
    manager = QuotaManager(get_db_collections())
    return manager.check_feature_weekly_quota(user_id, f"module:{module_key}", profile["limit"])


def consume_module_quota(user: Optional[Dict[str, Any]], module_key: str) -> None:
    profile = quota_profile(user, module_key)
    if not profile["limit"]:
        return
    user_id = str((user or {}).get("id") or "")
    if not user_id:
        return
    from services.quota_manager import QuotaManager
    from db import get_db_collections

    QuotaManager(get_db_collections()).consume_feature_weekly_quota(user_id, f"module:{module_key}")


def require_module_quota(user: Optional[Dict[str, Any]], module_key: str) -> None:
    if not check_module_quota(user, module_key):
        raise HTTPException(
            status_code=429,
            detail=f"模块 {module_key} 本周额度已用完，开通可提高额度",
        )


def catalog_for_user(user: Optional[Dict[str, Any]]) -> list:
    """服务目录：列出非 closed 模块 + 当前用户的可见/开通状态。"""
    modules = sorted(load_modules().values(), key=lambda d: d["order"])
    effective = effective_module_keys(user)
    granted = granted_module_keys(user)
    out = []
    is_admin = (user or {}).get("is_admin") is True
    for doc in modules:
        if doc["state"] == "closed":
            continue
        if doc.get("admin_only") and not is_admin:
            continue
        key = doc["key"]
        out.append({
            "key": key,
            "title": doc["title"],
            "group": doc["group"],
            "order": doc["order"],
            "description": doc.get("description") or "",
            "state": doc["state"],
            "available": key in effective,
            "granted": key in granted,
            "quota": doc.get("quota"),
        })
    return out
