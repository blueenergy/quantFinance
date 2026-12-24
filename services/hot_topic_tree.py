"""
热点题材树：把当日市场结构组织成「父层(东财行业) → 叶子(东财概念) → 催化事件」的树。

两套**互相隔离**的口径，同一套输出契约（``branches[]``），前端只认契约不认口径：

==================  ==============================  ==========================  ======================
口径                父层                            叶子                        数据源
==================  ==============================  ==========================  ======================
``eod``             东财行业板块（命中股众数）      东财概念板块                Tushare，收盘预生成
``concept_intraday``东财行业板块（命中股众数）      东财概念板块                本地 Mongo 概念快照，实时算
``intraday``        申万一级                        申万二级（真成分归属）      本地 Mongo，行业口径
``sw_eod``          申万一级                        申万二级（真成分归属）      本地 Mongo，收盘定稿
==================  ==============================  ==========================  ======================

- 东财概念与申万行业**不混用**：概念树只读 ``concept_board_intraday`` /
  ``concept_stock_map`` / 东财概念 EOD；行业树只读 ``sw_index_member``。
- 盘中概念命中一律**严格校验**：涨停股没有归因、或归因文本未命中概念名时，
  不展示该命中（宁缺勿错）。EOD 保留旧的「无归因股票兜底」口径。
- 归因更新时间读 ``finance.analysis_tasks.completed_at`` / ``params.bucket``，
  不读 ``limit_up_analysis.created_at``（它会被收盘 final pass 覆盖）。

设计约束：
- **API 路径永不调用 Tushare**。EOD 树由定时任务预生成落库，接口只读；
  EOD 缺失时降级到 concept_intraday 并在响应里标明降级原因。
- 热度分是**描述性**的（今天哪块在动），不是预测信号；权重未经回测，见
  ``docs`` 注释。
- 催化事件按**全局去重**：一条事件只挂给热度最高的那个叶子，避免「黄仁勋听证会」
  在多个叶子上重复出现。
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

log = logging.getLogger("quantFinance.hot_topic_tree")

# ── 树形状参数 ────────────────────────────────────────────────────
MAX_BRANCHES = 7            # 最多几个申万一级分支
MAX_LEAVES_PER_BRANCH = 2   # 每个分支最多几个叶子
MAX_EOD_CANDIDATES = 36     # EOD 口径要拉成分股的概念数上限（每个概念一次 Tushare 调用）
MAX_DRIVER_CANDIDATES = 20  # 归因文本命中概念名的额外候选上限（补 heat_pre 初筛的召回）
LEAF_CONTAINMENT_THRESHOLD = 0.5   # 叶子去重：被已选概念覆盖超过这个比例就跳过

# ── 热度权重（描述性，非预测；未回测，改动前先想清楚）──────────────
HEAT_LIMIT_UP = 2.0     # 每只涨停
HEAT_PCT = 0.8          # 板块涨幅每 1 个百分点
HEAT_NET = 0.35         # 资金净流入每 1 亿
HEAT_STREAK = 1.2       # 每 1 连板
HEAT_BREADTH = 0.03     # 涨跌家数差每 1 家


def _num(value: Any, default: float = 0.0) -> float:
    try:
        f = float(value)
        if f != f or f in (float("inf"), float("-inf")):  # NaN / inf
            return default
        return f
    except (TypeError, ValueError):
        return default


def _int(value: Any, default: int = 0) -> int:
    return int(_num(value, default))


def _iso_time(value: Any) -> Optional[str]:
    """datetime / 字符串 -> ISO 字符串；空值 -> None。"""
    if isinstance(value, datetime):
        return value.isoformat()
    text = str(value or "").strip()
    return text or None


# ── 技术性/统计性概念过滤（东财概念里混着大量这类）──────────────────
# 「昨日连板」「历史新高」「破增发价股」「融资融券」「HS300_」这类不是题材，
# 留着会把热度榜前排全占掉。
TECH_CONCEPT_PAT = (
    "昨日", "历史新", "破增发", "破净", "破发", "融资融券", "含一字", "一字",
    "中证", "上证", "深证", "沪深", "创业板", "科创", "北证", "样本股", "成分股",
    "MSCI", "标普", "富时", "沪股通", "深股通", "转债", "次新", "ST", "预盈",
    "HS300", "恒生", "上证50", "中证500", "深成500", "指数",
    # 东财把指数/基金类板块也放在「概念板块」里，靠名字剔除（数量有限、可枚举）。
    # 别改成按当日涨跌家数设阈值——那样会在普涨日误杀真题材。
    "普尔", "茅指数", "宁组合", "央企", "行业龙头",
    # 东财把「长江三角」这类地域指数也归在概念里（moneyflow 的 content_type
    # 只标了「XX板块」那批），只能按名字剔除。
    "三角", "京津冀", "环渤海", "成渝", "中原",
    # 市值/风格类
    "小盘", "中盘", "微盘",
    "预亏", "预增", "预减", "业绩预", "高送转", "举牌", "股权", "回购", "增持",
    "减持", "解禁", "创新高", "创新低", "尾盘", "早盘", "盘中", "开盘", "主力",
    "游资", "重仓", "基金", "社保", "QFII", "汇金", "证金", "券商金股", "保险新进",
    "北向", "低价", "高价", "超跌", "AH股", "B股", "GDR", "参股", "要约", "摘牌",
    "退市", "微盘", "新股", "IPO", "独角兽", "同花顺", "问财", "百元", "摘帽",
    "预热", "大盘", "权重", "风格", "龙头股", "红利", "周期股", "高成长", "指数",
    "亏损", "摘星", "股权激励", "分拆", "借壳", "贬值", "仙股", "东方财富", "板块",
    "题材", "概念股", "贬值受益",
    # 统计/风格类概念（2026-12-23 两次回填时发现有叶子露出：最近多板、趋势股、百日新高、
    # 近期新高/新低、股东户数增加/减少、低/高市净率、2026中报扭亏、定增预案/定向增发、
    # 低/高市盈率、近期强势/弱势、强势/弱势股、微利/绩优股、送转、员工持股、连板/涨停/炸板/触板、两融）
    "多板", "趋势股", "百日新", "新高", "新低", "股东户数", "市净率", "扭亏",
    "定增", "增发", "市盈率", "近期强", "近期弱", "强势股", "弱势股", "微利", "绩优",
    "送转", "员工持股", "连板", "涨停", "炸板", "触板", "两融",
)

# ── 涨停归因校验（2026-12-23）─────────────────────────────────────
# 东财概念成分非常宽泛（一只股票可以同时属于 40+ 个概念），单看「成分股 ∩ 涨停」
# 会把「彩票概念」「净水概念」「体外诊断概念」这类当日并未被资金炒作的标签挂到
# 涨停股上。这里用 quant_analyzer.limit_up_analysis 的 per-stock 涨停归因文本
# 做校验：只有归因文本命中概念关键词的涨停股，才算该概念的命中。

CONCEPT_SUFFIX_RE = re.compile(r"(概念|板块|指数|Ⅱ|Ⅲ|II|III)$")

# 概念名 -> 归因文本里可能出现的同义说法。只列容易与概念名不一致的；
# 其余概念用去掉「概念/板块/指数/Ⅱ」后的基础词做匹配。
THEME_DRIVER_ALIAS: Dict[str, List[str]] = {
    "水产概念": ["水产", "渔业", "海洋渔业", "海洋经济"],
    "华为概念": ["华为算力", "华为", "昇腾", "鲲鹏", "鸿蒙"],
    "华为昇腾": ["华为昇腾", "昇腾"],
    "算力概念": ["算力", "智算", "AIDC"],
    "算力租赁": ["算力租赁"],
    "体外诊断概念": ["体外诊断", "IVD", "诊断试剂"],
    "数字货币": ["数字货币", "数字人民币", "稳定币"],
    "机器人概念": ["机器人", "人形机器人"],
    "半导体概念": ["半导体", "芯片"],
    "芯片概念": ["芯片", "半导体"],
    "新能源车": ["新能源车", "新能源汽车"],
    "人工智能": ["人工智能", "大模型", "AI对话"],
    "CPO概念": ["CPO"],
    "光通信模块": ["光通信", "光模块"],
    "商业航天": ["商业航天", "卫星互联网"],
}

# 个股归因里出现这些词、且没有命中任何概念时，视为独立行情，不作为题材命中。
DRIVER_STANDALONE_PAT = re.compile(
    r"孤立|独立行情|独立封板|个股资金推动|个股行为|纯资金|资金推动|"
    r"无明确.*催化|未发现.*催化|未见.*催化|缺乏.*催化|无相关资讯催化|"
    r"妖股|放量异动"
)


def _concept_terms(name: str) -> List[str]:
    """把东财概念名转成归因文本匹配词：原名 + 去后缀基础名 + 别名。"""
    raw = (name or "").strip()
    if not raw:
        return []
    terms: List[str] = []

    def add(term: str) -> None:
        term = (term or "").strip()
        if len(term) >= 2 and term not in terms:
            terms.append(term)

    add(raw)
    base = raw
    while True:
        stripped = CONCEPT_SUFFIX_RE.sub("", base).strip()
        if stripped == base:
            break
        base = stripped
    add(base)
    for alias in THEME_DRIVER_ALIAS.get(raw, []) + THEME_DRIVER_ALIAS.get(base, []):
        add(alias)
    return terms


def _matched_terms(text: str, terms: Iterable[str]) -> List[str]:
    haystack = (text or "").lower()
    if not haystack:
        return []
    return [term for term in terms if term and term.lower() in haystack]


def _driver_matches_terms(text: str, terms: Iterable[str]) -> bool:
    return bool(_matched_terms(text, terms))


def _is_standalone_driver(text: str) -> bool:
    return bool(DRIVER_STANDALONE_PAT.search(text or ""))


def _load_limit_up_drivers(trade_date: str) -> Dict[str, Dict[str, Any]]:
    """读取 ``quant_analyzer.limit_up_analysis`` 的个股涨停归因。

    返回 ``{symbol: {tag, reason, core_reason, text, quality}}``；读不到时返回空 dict，
    调用方据此退回旧的「只看东财成分」口径。
    """
    try:
        from db import get_analyzer_db

        docs = list(
            get_analyzer_db()["limit_up_analysis"].find(
                {"date": trade_date, "stock_status": "limit_up"},
                {
                    "_id": 0,
                    "symbol": 1,
                    "reasoning": 1,
                    "result_quality": 1,
                },
            )
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("[HotTopicTree] 读取 limit_up_analysis 失败: %s", exc)
        return {}

    out: Dict[str, Dict[str, Any]] = {}
    for doc in docs:
        symbol = str(doc.get("symbol") or "")
        if not symbol:
            continue
        reasoning = doc.get("reasoning") or {}
        tag = str(reasoning.get("tag") or "").strip()
        reason = str(reasoning.get("reason") or "").strip()
        core_reason = str(reasoning.get("core_reason") or "").strip()
        if not tag or tag.upper() == "ERROR" or reason == "分析失败":
            continue
        text = " ".join(part for part in (tag, reason, core_reason) if part)
        if not text:
            continue
        out[symbol] = {
            "tag": tag,
            "reason": reason,
            "core_reason": core_reason,
            "text": text,
            "quality": reasoning.get("result_quality") or doc.get("result_quality"),
        }
    return out


def _select_eod_candidates(
    concepts: List[Dict[str, Any]],
    drivers: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """热度初筛 + 涨停归因召回。"""
    ordered = sorted(concepts, key=lambda c: -_num(c.get("heat_pre")))
    selected = ordered[:MAX_EOD_CANDIDATES]
    selected_codes = {c["code"] for c in selected}
    if not drivers:
        return selected

    driver_texts = {
        symbol: str(driver.get("text") or "")
        for symbol, driver in drivers.items()
        if driver.get("text")
    }
    driver_tags = {
        symbol: str(driver.get("tag") or "")
        for symbol, driver in drivers.items()
    }

    def score(concept: Dict[str, Any]) -> None:
        terms = _concept_terms(concept.get("name") or "")
        matches: List[str] = []
        best_text = 0
        best_tag = 0
        for symbol, text in driver_texts.items():
            matched = _matched_terms(text, terms)
            if not matched:
                continue
            matches.append(symbol)
            best_text = max(best_text, max(len(term) for term in matched))
            tag_matched = _matched_terms(driver_tags.get(symbol, ""), terms)
            if tag_matched:
                best_tag = max(best_tag, max(len(term) for term in tag_matched))
        concept["driver_match_symbols"] = matches
        concept["driver_tag_score"] = best_tag
        concept["driver_match_score"] = max(best_text, best_tag)

    extra: List[Dict[str, Any]] = []
    for concept in ordered:
        if concept["code"] in selected_codes:
            continue
        score(concept)
        if concept.get("driver_match_symbols"):
            extra.append(concept)

    # 优先看 tag（归因标题）里的具体匹配：「华为算力」命中 tag 的华为概念
    # 应排在只在正文里出现「算力概念」的算力概念之前。
    extra.sort(
        key=lambda c: (
            -_int(c.get("driver_tag_score")),
            -_int(c.get("driver_match_score")),
            -len(c.get("driver_match_symbols") or []),
            -_num(c.get("heat_pre")),
        )
    )
    for concept in extra[:MAX_DRIVER_CANDIDATES]:
        selected.append(concept)

    for concept in selected:
        if "driver_match_score" not in concept:
            score(concept)

    # 归因匹配越具体的概念先进入叶子去重，避免「算力租赁/算力概念」这类
    # 泛匹配抢走「华为概念」的唯一命中股。
    selected.sort(
        key=lambda c: (
            -_int(c.get("driver_tag_score")),
            -_int(c.get("driver_match_score")),
            -_num(c.get("heat_pre")),
        )
    )
    return selected


# ── 题材 → 事件关键词（人工别名表）────────────────────────────────
# 只列「同一件事」的显式映射；匹配不上的叶子退回盘面事实。
EVENT_ALIAS: Dict[str, List[str]] = {
    "通信技术": ["AI对话", "人工智能", "黄仁勋", "台积电"],
    "5G概念": ["AI对话", "人工智能", "黄仁勋", "6G"],
    "CPO概念": ["黄仁勋", "台积电", "AI对话"],
    "光通信模块": ["黄仁勋", "台积电", "AI对话"],
    "PCB": ["黄仁勋", "台积电", "摩尔线程"],
    "智算中心（AIDC）": ["AI对话", "黄仁勋", "数据中心"],
    "数据中心": ["AI对话", "黄仁勋", "台积电"],
    "算力概念": ["AI对话", "黄仁勋", "算力"],
    "算力租赁": ["AI对话", "黄仁勋"],
    "边缘计算": ["AI对话"],
    "华为概念": ["AI对话", "黄仁勋"],
    "华为昇腾": ["AI对话", "黄仁勋", "昇腾"],
    "英伟达概念": ["黄仁勋", "AI对话"],
    "商业航天": ["航展", "航天"],
    "卫星互联网": ["航展", "卫星", "航天"],
    "空间站概念": ["航展", "航天"],
    "央国企改革": ["证监会", "对外投资", "自贸区", "发改委"],
    "黄金概念": ["PMI", "工业企业利润"],
    "金属铜": ["PMI", "工业企业利润"],
    "金属镍": ["PMI", "工业企业利润"],
    "煤化工概念": ["工业企业利润", "PMI", "OPEC"],
    "钙钛矿电池": ["多晶硅", "光伏", "PMI"],
    "农业种植": ["农产品", "PMI", "自贸区"],
    "预制菜概念": ["农产品", "自贸区"],
    "海洋经济": ["OPEC", "自贸区"],
    "节能环保": ["PMI", "工业企业利润"],
    "汽车电子": ["特斯拉", "机器人", "PICO"],
    "智能驾驶": ["特斯拉", "机器人", "小米"],
    "水利建设": ["水利", "发改委", "对外投资"],
    "半导体": ["AI对话", "黄仁勋", "台积电", "摩尔线程"],
    "IT服务Ⅱ": ["AI对话", "黄仁勋"],
    "软件开发": ["AI对话", "黄仁勋"],
    "计算机设备": ["AI对话", "黄仁勋", "台积电"],
    "通信设备": ["AI对话", "黄仁勋", "台积电"],
    "消费电子": ["PICO", "AI对话", "机器人"],
    "光学光电子": ["PICO", "台积电"],
    "元件": ["AI对话", "台积电", "黄仁勋"],
    "汽车零部件": ["特斯拉", "机器人", "Optimus", "小米"],
    "通用设备": ["机器人", "特斯拉", "Optimus"],
    "自动化设备": ["机器人", "特斯拉", "Optimus"],
    "专用设备": ["机器人", "特斯拉", "水利", "发改委"],
    "军工电子Ⅱ": ["航展", "航天"],
    "化学原料": ["工业企业利润", "PMI", "OPEC"],
    "化学制品": ["工业企业利润", "PMI"],
    "工业金属": ["PMI", "工业企业利润", "OPEC"],
    "贵金属": ["PMI", "工业企业利润"],
    "光伏设备": ["多晶硅", "光伏", "PMI"],
    "电子化学品": ["台积电", "摩尔线程"],
    # 东财概念名（EOD 口径的叶子）——比父层兜底精确，避免张冠李戴
    "半导体概念": ["AI对话", "黄仁勋", "台积电", "摩尔线程"],
    "华为概念": ["AI对话", "黄仁勋", "昇腾", "WAIAC", "人工智能"],
    "人工智能": ["AI对话", "WAIAC", "人工智能", "黄仁勋"],
    "光通信模块": ["黄仁勋", "台积电", "AI对话"],
    "专精特新": ["机器人", "特斯拉", "Optimus", "制造业"],
    "机器人概念": ["机器人", "特斯拉", "Optimus"],
    "新能源车": ["特斯拉", "小米", "机器人"],
    "电池技术": ["PMI", "工业企业利润", "固态电池"],
    "新材料": ["PMI", "工业企业利润", "半导体"],
    "商业航天": ["航展", "航天"],
    "CPO概念": ["黄仁勋", "台积电", "AI对话"],
    "固态电池": ["PMI", "工业企业利润"],
    "充电桩": ["PMI", "工业企业利润", "充电"],
}

# ── 通用：树组装 ───────────────────────────────────────────────────

def _attach_events(
    leaves: List[Dict[str, Any]],
    events: List[Dict[str, Any]],
    max_events_per_leaf: int = 2,
) -> None:
    """给叶子挂催化事件，**全局去重**：一条事件只挂给热度最高的那个叶子。

    ``leaves`` 必须是按热度降序排列的（先到先得）。

    只用**叶子级**别名表。曾经有过父层兜底（建筑装饰 → 证监会/发改委），
    实测会把「装修装饰Ⅱ」挂上《证券行政处罚实施规则》这种完全无关的事件——
    泛宏观关键词对任何板块都能命中。宁可留空（前端退化成盘面事实），
    也不挂错。
    """
    used: set = set()
    for leaf in leaves:
        keys = EVENT_ALIAS.get(leaf["name"])
        if not keys:
            leaf["events"] = []   # 契约统一：没有别名就是空列表，不是缺键
            continue
        hits = []
        seen_here: set = set()
        for ev in events:
            title = ev.get("title") or ""
            if not title or title in used or title in seen_here:
                continue
            if any(k and k in title for k in keys):
                hits.append(ev)
                seen_here.add(title)
        hits.sort(key=lambda e: (e.get("date") or "", -_int(e.get("importance"))))
        picked = hits[:max_events_per_leaf]
        for ev in picked:
            used.add(ev.get("title") or "")
        leaf["events"] = [
            {"date": e.get("date") or "", "title": e.get("title") or ""} for e in picked
        ]


def _assemble(
    nodes: List[Dict[str, Any]],
    events: List[Dict[str, Any]],
    stats: Dict[str, Any],
    meta: Dict[str, Any],
) -> Dict[str, Any]:
    """把扁平叶子列表组装成 父层 -> 叶子 的树，并挂事件。

    ``nodes`` 已按热度降序；每支最多 ``MAX_LEAVES_PER_BRANCH`` 个叶子，
    最多 ``MAX_BRANCHES`` 个分支。
    """
    by_l1: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for node in nodes:
        l1 = node.get("l1") or "未分类"
        if len(by_l1[l1]) >= MAX_LEAVES_PER_BRANCH:
            continue
        by_l1[l1].append(node)

    # 分支顺序 = 该分支下热度最高的叶子的排名
    order = sorted(
        by_l1.items(),
        key=lambda kv: max(_num(n.get("heat")) for n in kv[1]),
        reverse=True,
    )[:MAX_BRANCHES]

    flat_leaves: List[Dict[str, Any]] = []
    for _, items in order:
        flat_leaves.extend(items)
    _attach_events(flat_leaves, events)

    branches = []
    for l1, items in order:
        branches.append({
            "name": l1,
            "heat": round(max(_num(n.get("heat")) for n in items), 2),
            "children": [
                {
                    **({"code": n["code"]} if n.get("code") else {}),
                    "name": n["name"],
                    "heat": round(_num(n.get("heat")), 2),
                    "limit_up_count": _int(n.get("limit_up_count")),
                    "max_streak": _int(n.get("max_streak")),
                    "broken_count": _int(n.get("broken_count")),
                    "pct_change": (round(_num(n["pct_change"]), 2) if n.get("pct_change") is not None else None),
                    "net_amount": (round(_num(n["net_amount"]), 2) if n.get("net_amount") is not None else None),
                    "leader": n.get("leader"),
                    "hit_symbols": n.get("hit_symbols") or [],
                    "hit_details": n.get("hit_details") or [],
                    "events": n.get("events") or [],
                    "facts": n.get("facts") or [],
                }
                for n in items
            ],
        })

    return {
        "branches": branches,
        "stats": stats,
        "meta": meta,
    }


# ── 盘中口径 ───────────────────────────────────────────────────────

_SW_MEMBER_CACHE: Dict[str, Any] = {"at": 0.0, "map": {}}
_SW_CACHE_TTL = 3600.0


def _sw_sector_to_l1() -> Dict[str, str]:
    """申万行业名(可能被截断到 4 字) -> 申万一级行业名。

    数据源 ``quant_data.sw_index_member``（每只股票的 l1/l2/l3 名）。
    涨停天梯的 sector 字段是 4 字截断的申万名，用前缀匹配还原。
    """
    now = time.time()
    if now - _SW_MEMBER_CACHE["at"] < _SW_CACHE_TTL and _SW_MEMBER_CACHE["map"]:
        return _SW_MEMBER_CACHE["map"]

    from db import get_data_db

    mapping: Dict[str, Counter] = defaultdict(Counter)
    projection = {"_id": 0, "l1_name": 1, "l2_name": 1, "l3_name": 1}
    for doc in get_data_db()["sw_index_member"].find({}, projection):
        l1 = doc.get("l1_name") or ""
        if not l1:
            continue
        for key in (doc.get("l2_name"), doc.get("l3_name")):
            if key:
                mapping[key][l1] += 1

    result: Dict[str, str] = {}
    for name, counter in mapping.items():
        result[name] = counter.most_common(1)[0][0]
    _SW_MEMBER_CACHE["at"] = now
    _SW_MEMBER_CACHE["map"] = result
    return result


def _resolve_l1(sector: str, exact: Dict[str, str]) -> Tuple[str, str]:
    """截断名 -> (全名, 申万一级)。精确命中优先，否则前缀匹配。

    「半导体」应命中申万 L2「半导体」，而不是 L3「半导体材料」。
    """
    if sector in exact:
        return sector, exact[sector]
    prefix_hits = sorted(
        (name for name in exact if name.startswith(sector)),
        key=len,
        reverse=True,
    )
    if prefix_hits:
        full = prefix_hits[0]
        return full, exact[full]
    return sector, ""


def build_intraday_tree(trade_date: str) -> Optional[Dict[str, Any]]:
    """盘中口径：全部来自 quant_data 本地集合，无需外部调用。

    叶子 = 涨停聚类出的申万行业；热度 = 涨停家数 + 最高连板 + 炸板 + 涨跌广度。
    """
    from db import get_data_db

    data = get_data_db()
    ladder = data["limit_up_ladder"].find_one({"date": trade_date})
    if not ladder:
        return None

    indicators = ladder.get("indicators") or {}
    ranking = ladder.get("sector_ranking") or []
    if not ranking:
        return None

    # 涨停/炸板明细
    limit_docs = list(data["daily_limit_up"].find({"date": trade_date}))
    by_sector: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    broken_by_sector: Counter = Counter()
    for doc in limit_docs:
        sector = doc.get("limit_reason") or doc.get("primary_sector") or ""
        status = doc.get("status") or doc.get("limit_up_status") or ""
        if status == "broken":
            broken_by_sector[sector] += 1
        else:
            by_sector[sector].append(doc)

    exact = _sw_sector_to_l1()

    nodes: List[Dict[str, Any]] = []
    for row in ranking:
        sector = row.get("sector") or ""
        if not sector:
            continue
        full_name, l1 = _resolve_l1(sector, exact)
        stocks = by_sector.get(sector, [])
        max_streak = max([_int(s.get("streak")) for s in stocks] or [0])
        count = _int(row.get("count"), len(stocks))
        leader = None
        if stocks:
            lead = sorted(
                stocks,
                key=lambda s: (-_int(s.get("streak")), -_num(s.get("seal_amount"))),
            )[0]
            leader = {
                "name": lead.get("name") or "",
                "symbol": lead.get("symbol") or "",
                "streak": _int(lead.get("streak")),
                "seal_amount": round(_num(lead.get("seal_amount")) / 1e8, 2),
                "limit_up_time": lead.get("limit_up_time") or "",
            }
        broken = broken_by_sector.get(sector, 0)
        heat = (
            count * HEAT_LIMIT_UP
            + max_streak * HEAT_STREAK
            - broken * 0.5
        )
        nodes.append({
            "name": full_name,
            "l1": l1 or "未分类",
            "heat": heat,
            "limit_up_count": count,
            "max_streak": max_streak,
            "broken_count": broken,
            "pct_change": None,
            "net_amount": None,
            "leader": leader,
            "facts": [
                f"{count}家涨停·最高{max(max_streak, 1)}板",
                (f"领涨 {leader['name']}（{leader['streak']}板 封单{leader['seal_amount']:.2f}亿）" if leader else ""),
                (f"炸板{broken}家" if broken else ""),
            ],
        })

    nodes.sort(key=lambda n: -n["heat"])
    stats = {
        "total_limit_up": _int(indicators.get("total_limit_up")),
        "max_streak": _int(indicators.get("max_streak")),
        "sentiment_score": _int(indicators.get("sentiment_score")),
        "promotion_rate_1to2": indicators.get("promotion_rate_1to2"),
        "high_tier_count": _int(indicators.get("high_tier_count")),
    }
    ladder_updated_at = _iso_time(ladder.get("created_at"))
    meta = {
        "mode": "intraday",
        "trade_date": trade_date,
        "data_source": "quant_data.limit_up_ladder / daily_limit_up / sw_index_member",
        "note": "盘中口径，申万行业聚类，随行情滚动变化",
        "data_updated_at": ladder_updated_at,
        "computed_at": datetime.now().isoformat(),
    }
    return _assemble(nodes, load_events(trade_date), stats, meta)


# ── 东财概念口径（盘中 + 收盘共用）────────────────────────────────

def _load_analysis_freshness(trade_date: str) -> Dict[str, Any]:
    """最近的涨停归因任务完成时间 / bucket。

    ``limit_up_analysis.created_at`` 会被每日 final pass 重写，不能当实时性指标；
    任务队列的 ``completed_at`` 才是真实的归因更新时间。
    """
    try:
        from db import get_db_collections

        coll = get_db_collections()["analysis_tasks"]
        doc = coll.find_one(
            {
                "type": "limit_up_sector_batch",
                "params.date": trade_date,
                "status": "completed",
            },
            {"_id": 0, "completed_at": 1, "params.bucket": 1},
            sort=[("completed_at", -1)],
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("[HotTopicTree] 读取 analysis_tasks 失败: %s", exc)
        return {}
    if not doc:
        return {}
    return {
        "analysis_updated_at": _iso_time(doc.get("completed_at")),
        "analysis_bucket": (doc.get("params") or {}).get("bucket"),
    }


def _industry_names(industry_boards: Iterable[Dict[str, Any]]) -> List[str]:
    """行业板块名称表。截断名做前缀还原时取**最短**匹配（非金属材料 → Ⅱ，不误落Ⅲ）。"""
    names = [str(b.get("name") or "").strip() for b in industry_boards]
    return sorted({name for name in names if name}, key=lambda n: (len(n), n))


def _resolve_industry_name(raw: str, names: List[str]) -> str:
    """东财涨停池 ``hybk`` 常被截断到 4 字（汽车零部），按前缀还原全名。"""
    raw = (raw or "").strip()
    if not raw:
        return ""
    if raw in names:
        return raw
    for name in names:
        if name.startswith(raw):
            return name
    return raw


def _stock_industry(doc: Dict[str, Any]) -> str:
    return str(
        doc.get("industry")
        or doc.get("primary_sector")
        or doc.get("limit_reason")
        or ""
    ).strip()


def build_concept_intraday_tree(trade_date: str) -> Optional[Dict[str, Any]]:
    """盘中概念口径：东财概念板块快照 + 涨停股 → 概念映射 + 严格归因校验。

    数据由 ``quant_data_engine.tasks.run_concept_intraday_sync`` 写入本地，本函数
    不调用任何外部接口。没有概念快照时返回 ``None``（概念盘中口径自新快照起可用）。
    """
    from db import get_data_db

    data = get_data_db()
    snap = data["concept_board_intraday"].find_one(
        {"date": trade_date}, sort=[("snapshot_at", -1)]
    )
    boards = (snap or {}).get("boards") or []
    if not snap or not boards:
        return None

    industry_names = _industry_names((snap or {}).get("industry_boards") or [])

    limit_docs = list(data["daily_limit_up"].find({"date": trade_date}))
    limit_up: Dict[str, Dict[str, Any]] = {}
    for doc in limit_docs:
        status = doc.get("status") or doc.get("limit_up_status") or ""
        if status == "broken":
            continue
        symbol = str(doc.get("symbol") or "")
        if not symbol:
            continue
        limit_up[symbol] = {
            "name": doc.get("name") or "",
            "industry": _stock_industry(doc),
            "fd_amount": _num(doc.get("seal_amount")) / 1e8,
            "open_times": _int(doc.get("open_count")),
            "limit_times": max(_int(doc.get("streak")), 1),
            "first_time": str(doc.get("limit_up_time") or ""),
        }
    if not limit_up:
        return None

    stock_concepts: Dict[str, List[Dict[str, str]]] = {}
    for doc in data["concept_stock_map"].find({"date": trade_date}):
        symbol = str(doc.get("symbol") or "")
        if symbol:
            stock_concepts[symbol] = list(doc.get("concepts") or [])

    drivers = _load_limit_up_drivers(trade_date)
    driver_enabled = bool(drivers)
    pending = sorted(s for s in limit_up if s not in drivers)
    by_symbol_concepts: Dict[str, Dict[str, Dict[str, str]]] = {}
    for symbol, items in stock_concepts.items():
        by_symbol_concepts[symbol] = {
            str(item.get("code") or ""): item for item in items if item.get("code")
        }

    concepts: List[Dict[str, Any]] = []
    for board in boards:
        code = str(board.get("code") or "")
        name = str(board.get("name") or "")
        if not code or not name:
            continue
        if any(p in name for p in TECH_CONCEPT_PAT):
            continue
        hits = [
            symbol for symbol in limit_up
            if code in by_symbol_concepts.get(symbol, {})
        ]
        if not hits:
            continue
        up_num = _int(board.get("up_num"))
        down_num = _int(board.get("down_num"))
        breadth = up_num - down_num
        pct = _num(board.get("pct_change"))
        net = _num(board.get("net_amount"))
        concepts.append({
            "code": code,
            "name": name,
            "pct_change": pct,
            "net_amount": net,
            "limit_up_count": 0,
            "up_num": up_num,
            "down_num": down_num,
            "breadth": breadth,
            "max_streak": 0,
            "leader": None,
            "l1": "",
            "heat_pre": pct + breadth * 0.06 + (net if net > 0 else net * 0.3),
            "all_hit_symbols": hits,
        })

    if not concepts:
        return None

    candidates = _select_eod_candidates(concepts, drivers)
    for concept in candidates:
        terms = _concept_terms(concept.get("name") or "")
        validated_hits = [
            symbol for symbol in concept.get("all_hit_symbols") or []
            if symbol in drivers
            and _driver_matches_terms(
                str((drivers.get(symbol) or {}).get("text") or ""), terms
            )
        ]
        concept["hit_symbols"] = validated_hits
        concept["limit_up_count"] = len(validated_hits)
        concept["max_streak"] = max(
            [limit_up[s]["limit_times"] for s in validated_hits] or [0]
        )
        industries = Counter(
            _resolve_industry_name(limit_up[s]["industry"], industry_names)
            for s in validated_hits
            if limit_up[s]["industry"]
        )
        concept["l1"] = industries.most_common(1)[0][0] if industries else ""
        if validated_hits:
            lead = sorted(
                validated_hits,
                key=lambda s: (-limit_up[s]["limit_times"], -limit_up[s]["fd_amount"]),
            )[0]
            concept["leader"] = {
                "name": limit_up[lead]["name"],
                "symbol": lead,
                "streak": limit_up[lead]["limit_times"],
                "seal_amount": round(limit_up[lead]["fd_amount"], 2),
                "limit_up_time": limit_up[lead]["first_time"],
                "driver_tag": str((drivers.get(lead) or {}).get("tag") or ""),
            }

    picked_codes: List[Dict[str, Any]] = []
    picked_sets: List[set] = []
    for concept in candidates:
        if concept["limit_up_count"] <= 0:
            continue
        hits = set(concept["hit_symbols"])
        if not hits:
            continue
        if any(
            len(hits & picked) / len(hits) > LEAF_CONTAINMENT_THRESHOLD
            for picked in picked_sets
        ):
            continue
        picked_codes.append(concept)
        picked_sets.append(hits)

    nodes: List[Dict[str, Any]] = []
    for concept in picked_codes:
        leader = concept["leader"]
        heat = (
            concept["limit_up_count"] * HEAT_LIMIT_UP
            + concept["pct_change"] * HEAT_PCT
            + max(concept["net_amount"], 0) * HEAT_NET
            + concept["max_streak"] * HEAT_STREAK
            + concept["breadth"] * HEAT_BREADTH
        )
        hit_details = []
        for symbol in sorted(
            concept["hit_symbols"],
            key=lambda s: (-limit_up[s]["limit_times"], -limit_up[s]["fd_amount"]),
        ):
            driver = drivers.get(symbol) or {}
            hit_details.append({
                "symbol": symbol,
                "name": limit_up[symbol]["name"],
                "streak": limit_up[symbol]["limit_times"],
                "driver_tag": str(driver.get("tag") or ""),
                "verified": True,
            })
        nodes.append({
            "code": concept["code"],
            "name": concept["name"],
            "l1": concept["l1"] or "未分类",
            "heat": heat,
            "limit_up_count": concept["limit_up_count"],
            "max_streak": concept["max_streak"],
            "broken_count": 0,
            "pct_change": concept["pct_change"],
            "net_amount": concept["net_amount"],
            "leader": leader,
            "hit_symbols": concept["hit_symbols"],
            "hit_details": hit_details,
            "facts": [
                f"{concept['limit_up_count']}家涨停·最高{max(concept['max_streak'], 1)}板",
                (f"领涨 {leader['name']}（{leader['streak']}板 封单{leader['seal_amount']:.2f}亿）" if leader else ""),
                (f"涨停归因：{leader['driver_tag']}" if leader and leader.get("driver_tag") else ""),
                f"板块{concept['pct_change']:+.1f}%·净流入{concept['net_amount']:+.0f}亿",
            ],
        })
    nodes.sort(key=lambda n: -n["heat"])

    ladder = data["limit_up_ladder"].find_one({"date": trade_date}) or {}
    indicators = ladder.get("indicators") or {}
    stats = {
        "total_limit_up": len(limit_up),
        "max_streak": max([v["limit_times"] for v in limit_up.values()] or [0]),
        "sentiment_score": _int(indicators.get("sentiment_score")),
    }
    freshness = _load_analysis_freshness(trade_date)
    quotes_available = bool(snap.get("quotes_available", True))
    meta = {
        "mode": "concept_intraday",
        "trade_date": trade_date,
        "data_source": (
            "quant_data.concept_board_intraday / concept_stock_map / daily_limit_up"
            " + quant_analyzer.limit_up_analysis"
        ),
        "data_updated_at": _iso_time(snap.get("snapshot_at")),
        "computed_at": datetime.now().isoformat(),
        "quotes_available": quotes_available,
        "quotes_updated_at": _iso_time(snap.get("quotes_updated_at")),
        "driver_validation": {
            "enabled": driver_enabled,
            "strict": True,
            "drivers": len(drivers),
            "limit_up": len(limit_up),
            "pending_symbols": pending,
            **freshness,
        },
        "note": (
            "盘中概念口径：东财概念板块，未校验命中不展示"
            if quotes_available
            else "盘中概念口径：东财概念板块，未校验命中不展示（实时板块行情暂缺）"
        ),
    }
    return _assemble(nodes, load_events(trade_date), stats, meta)


# ── 申万行业口径（独立图）────────────────────────────────────────

_SW_MEMBERSHIP_CACHE: Dict[str, Any] = {"at": 0.0, "map": {}}


def _sw_membership() -> Dict[str, Dict[str, str]]:
    """股票代码 -> {l1, l2}，来自 ``sw_index_member`` 的真实成分归属。"""
    now = time.time()
    if now - _SW_MEMBERSHIP_CACHE["at"] < _SW_CACHE_TTL and _SW_MEMBERSHIP_CACHE["map"]:
        return _SW_MEMBERSHIP_CACHE["map"]

    from db import get_data_db

    out: Dict[str, Dict[str, str]] = {}
    projection = {
        "_id": 0, "con_code": 1, "ts_code": 1,
        "l1_name": 1, "l2_name": 1, "in_date": 1, "out_date": 1,
    }
    try:
        cursor = get_data_db()["sw_index_member"].find(
            {"out_date": None},
            projection,
        )
        for doc in cursor:
            if doc.get("out_date"):
                continue
            symbol = doc.get("con_code") or doc.get("ts_code") or ""
            if symbol:
                out[symbol] = {
                    "l1": doc.get("l1_name") or "",
                    "l2": doc.get("l2_name") or "",
                }
    except Exception as exc:  # noqa: BLE001
        log.warning("[HotTopicTree] 读取 sw_index_member 失败: %s", exc)
        return {}
    _SW_MEMBERSHIP_CACHE["at"] = now
    _SW_MEMBERSHIP_CACHE["map"] = out
    return out


def build_sw_tree(trade_date: str, *, eod: bool = False) -> Optional[Dict[str, Any]]:
    """申万行业口径：父层申万一级 → 叶子申万二级（真成分归属）。

    ``eod=False`` 存 ``intraday``（与历史行业快照同一模式），``eod=True`` 存
    ``sw_eod``。只读本地集合。
    """
    from db import get_data_db

    data = get_data_db()
    limit_docs = list(data["daily_limit_up"].find({"date": trade_date}))
    if not limit_docs:
        return None

    membership = _sw_membership()
    by_leaf: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    leaf_l1: Dict[str, Counter] = defaultdict(Counter)
    broken_by_leaf: Counter = Counter()
    total_limit_up = 0
    for doc in limit_docs:
        symbol = str(doc.get("symbol") or "")
        if not symbol:
            continue
        sw = membership.get(symbol) or {}
        leaf = sw.get("l2") or ""
        if not leaf:
            raw = _stock_industry(doc)
            leaf = raw or "未分类"
        l1 = sw.get("l1") or ""
        if l1:
            leaf_l1[leaf][l1] += 1
        status = doc.get("status") or doc.get("limit_up_status") or ""
        if status == "broken":
            broken_by_leaf[leaf] += 1
            continue
        total_limit_up += 1
        by_leaf[leaf].append(doc)
    if not by_leaf:
        return None

    nodes: List[Dict[str, Any]] = []
    for leaf, stocks in by_leaf.items():
        count = len(stocks)
        max_streak = max([_int(s.get("streak")) for s in stocks] or [0])
        lead = sorted(
            stocks, key=lambda s: (-_int(s.get("streak")), -_num(s.get("seal_amount")))
        )[0]
        broken = broken_by_leaf.get(leaf, 0)
        heat = count * HEAT_LIMIT_UP + max_streak * HEAT_STREAK - broken * 0.5
        leader = {
            "name": lead.get("name") or "",
            "symbol": lead.get("symbol") or "",
            "streak": _int(lead.get("streak")),
            "seal_amount": round(_num(lead.get("seal_amount")) / 1e8, 2),
            "limit_up_time": lead.get("limit_up_time") or "",
        }
        l1_counter = leaf_l1.get(leaf) or Counter()
        nodes.append({
            "name": leaf,
            "l1": l1_counter.most_common(1)[0][0] if l1_counter else "未分类",
            "heat": heat,
            "limit_up_count": count,
            "max_streak": max_streak,
            "broken_count": broken,
            "pct_change": None,
            "net_amount": None,
            "leader": leader,
            "hit_symbols": [s.get("symbol") for s in stocks],
            "hit_details": [
                {
                    "symbol": s.get("symbol"),
                    "name": s.get("name") or "",
                    "streak": _int(s.get("streak")),
                    "driver_tag": "",
                    "verified": False,
                }
                for s in sorted(
                    stocks, key=lambda s: (-_int(s.get("streak")), -_num(s.get("seal_amount")))
                )
            ],
            "facts": [
                f"{count}家涨停·最高{max(max_streak, 1)}板",
                f"领涨 {leader['name']}（{leader['streak']}板 封单{leader['seal_amount']:.2f}亿）",
                (f"炸板{broken}家" if broken else ""),
            ],
        })
    nodes.sort(key=lambda n: -n["heat"])

    ladder = data["limit_up_ladder"].find_one({"date": trade_date}) or {}
    indicators = ladder.get("indicators") or {}
    meta = {
        "mode": "sw_eod" if eod else "intraday",
        "taxonomy": "shenwan",
        "trade_date": trade_date,
        "data_source": "quant_data.daily_limit_up / sw_index_member",
        "data_updated_at": _iso_time(ladder.get("created_at")),
        "computed_at": datetime.now().isoformat(),
        "note": (
            "收盘定稿口径，申万行业（真实成分归属）"
            if eod
            else "盘中口径，申万行业（真实成分归属），随涨停滚动变化"
        ),
    }
    stats = {
        "total_limit_up": total_limit_up,
        "max_streak": max([_int(v.get("streak")) for v in limit_docs] or [0]),
        "sentiment_score": _int(indicators.get("sentiment_score")),
    }
    return _assemble(nodes, load_events(trade_date), stats, meta)


# ── 收盘口径（Tushare）─────────────────────────────────────────────

class _RateLimiter:
    def __init__(self, per_sec: float = 3.0):
        self.interval = 1.0 / max(per_sec, 0.1)
        self._lock = threading.Lock()
        self._last = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.time()
            delta = now - self._last
            if delta < self.interval:
                time.sleep(self.interval - delta)
            self._last = time.time()


def _get_pro():
    token = os.getenv("TUSHARE_TOKEN")
    if not token:
        return None
    try:
        import tushare as ts
        ts.set_token(token)
        return ts.pro_api()
    except Exception as exc:  # pragma: no cover - 环境问题
        log.warning("[HotTopicTree] tushare 初始化失败: %s", exc)
        return None


def _limit_up_from_local(trade_date: str) -> Dict[str, Dict[str, Any]]:
    """本地 ``quant_data.daily_limit_up`` 兜底。

    Tushare ``limit_list_d`` 当日数据晚于收盘口径任务（16:20）才发布（实测 12-23 15:20
    仍为 0 行），当天 16:20 直接调用会得到空表并落一份 0 叶子的收盘树。本地
    ``daily_limit_up`` 由 data-engine 15:10 写入，字段语义与 ``limit_list_d`` 对齐。
    """
    try:
        from db import get_data_db

        docs = list(
            get_data_db()["daily_limit_up"].find(
                {"date": trade_date, "status": {"$ne": "broken"}},
                {
                    "symbol": 1,
                    "name": 1,
                    "limit_reason": 1,
                    "primary_sector": 1,
                    "industry": 1,
                    "seal_amount": 1,
                    "open_count": 1,
                    "streak": 1,
                    "limit_up_time": 1,
                },
            )
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("[HotTopicTree] 读取本地 daily_limit_up 失败: %s", exc)
        return {}

    out: Dict[str, Dict[str, Any]] = {}
    for doc in docs:
        symbol = str(doc.get("symbol") or "")
        if not symbol:
            continue
        out[symbol] = {
            "name": doc.get("name") or "",
            "industry": (
                doc.get("limit_reason")
                or doc.get("primary_sector")
                or doc.get("industry")
                or ""
            ),
            "fd_amount": _num(doc.get("seal_amount")) / 1e8,
            "open_times": _int(doc.get("open_count")),
            "limit_times": max(_int(doc.get("streak")), 1),
            "first_time": str(doc.get("limit_up_time") or ""),
        }
    return out


def build_eod_tree(trade_date: str) -> Optional[Dict[str, Any]]:
    """收盘口径：东财概念板块 + 资金流 + 涨停，按东财行业归父层。

    **只在定时任务里调用**（30+ 次 Tushare 请求，耗时几十秒）。
    """
    pro = _get_pro()
    if pro is None:
        return None

    limiter = _RateLimiter(3.0)
    try:
        idx_df = pro.dc_index(trade_date=trade_date, idx_type="概念板块")
        limiter.wait()
        if idx_df is None or idx_df.empty:
            log.info("[HotTopicTree] dc_index 无 %s 数据", trade_date)
            return None
        mf_df = pro.moneyflow_ind_dc(trade_date=trade_date)
        limiter.wait()
        lu_df = pro.limit_list_d(trade_date=trade_date)
        limiter.wait()
        # 东财行业板块名称表：涨停池 industry 常被截断到 4 字，用来还原父层全名。
        ind_df = pro.dc_index(trade_date=trade_date, idx_type="行业板块")
        limiter.wait()
    except Exception as exc:
        log.warning("[HotTopicTree] Tushare 拉取失败: %s", exc)
        return None
    industry_names = (
        _industry_names({"name": row.get("name") or ""} for _, row in ind_df.iterrows())
        if ind_df is not None and not ind_df.empty
        else []
    )

    # limit_list_d 同时返回 U(涨停)、D(跌停)、Z(炸板)；只保留涨停。
    if lu_df is not None and not lu_df.empty and "limit" in lu_df.columns:
        lu_df = lu_df[lu_df["limit"] == "U"]

    limit_up: Dict[str, Dict[str, Any]] = {}
    for _, row in lu_df.iterrows():
        limit_up[row["ts_code"]] = {
            "name": row.get("name") or "",
            "industry": row.get("industry") or "",
            "fd_amount": _num(row.get("fd_amount")) / 1e8,
            "open_times": _int(row.get("open_times")),
            "limit_times": _int(row.get("limit_times")),
            "first_time": str(row.get("first_time") or ""),
            "last_time": str(row.get("last_time") or ""),
            "turnover_ratio": _num(row.get("turnover_ratio")),
        }

    if not limit_up:
        limit_up = _limit_up_from_local(trade_date)
        if limit_up:
            log.info(
                "[HotTopicTree] %s limit_list_d 为空，改用本地 daily_limit_up（%d 只）",
                trade_date, len(limit_up),
            )
    if not limit_up:
        # 没有涨停数据无法算热度；返回 None 让调度登记 15 分钟重试，避免落空树
        log.warning("[HotTopicTree] %s 无涨停数据（Tushare/本地均为空），放弃本次生成", trade_date)
        return None

    drivers = _load_limit_up_drivers(trade_date)
    driver_enabled = bool(drivers)
    if not driver_enabled:
        log.info(
            "[HotTopicTree] %s 无可用涨停归因（limit_up=%d），退回旧口径",
            trade_date, len(limit_up),
        )

    mf_of: Dict[str, Dict[str, float]] = {}
    regional_codes: set = set()
    if mf_df is not None and not mf_df.empty:
        for _, row in mf_df.iterrows():
            code = row["ts_code"]
            mf_of[code] = {
                "net_amount": _num(row.get("net_amount")) / 1e8,
                "net_rate": _num(row.get("net_amount_rate")),
            }
            # 地域板块（长江三角/广东板块…）不是题材，靠 moneyflow 的 content_type 精确剔除
            if (row.get("content_type") or "") == "地域":
                regional_codes.add(code)

    concepts: List[Dict[str, Any]] = []
    for _, row in idx_df.iterrows():
        name = row.get("name") or ""
        code = row["ts_code"]
        if code in regional_codes:
            continue
        if any(p in name for p in TECH_CONCEPT_PAT):
            continue
        flow = mf_of.get(code, {})
        pct = _num(row.get("pct_change"))
        up_num = _int(row.get("up_num"))
        down_num = _int(row.get("down_num"))
        breadth = up_num - down_num
        net = flow.get("net_amount", 0.0)
        concepts.append({
            "code": code,
            "name": name,
            "pct_change": pct,
            "net_amount": net,
            "limit_up_count": 0,
            "up_num": up_num,
            "down_num": down_num,
            "breadth": breadth,
            "max_streak": 0,
            "leader": None,
            "l1": "",
            # 初筛：涨幅 + 广度 + 资金
            "heat_pre": pct + breadth * 0.06 + (net if net > 0 else net * 0.3),
        })
    concepts.sort(key=lambda c: -c["heat_pre"])
    candidates = _select_eod_candidates(concepts, drivers if driver_enabled else {})

    for concept in candidates:
        try:
            mem_df = pro.dc_member(ts_code=concept["code"], trade_date=trade_date)
            limiter.wait()
        except Exception as exc:
            log.warning("[HotTopicTree] dc_member(%s) 失败: %s", concept["name"], exc)
            continue
        members = list(mem_df["con_code"]) if (mem_df is not None and not mem_df.empty) else []
        hits = [s for s in members if s in limit_up]
        terms = _concept_terms(concept.get("name") or "")
        if driver_enabled:
            # 有归因数据的股票必须命中概念词；当日分析缺失/失败的股票
            # 无法校验，按旧口径保留为 fallback，避免部分日期分析失败导致空树。
            validated_hits = [
                s for s in hits
                if s not in drivers
                or _driver_matches_terms(
                    str((drivers.get(s) or {}).get("text") or ""), terms
                )
            ]
        else:
            validated_hits = list(hits)
        concept["member_count"] = len(members)
        concept["all_hit_symbols"] = hits
        concept["hit_symbols"] = validated_hits
        concept["limit_up_count"] = len(validated_hits)
        concept["standalone_symbols"] = [
            s for s in hits
            if driver_enabled
            and _is_standalone_driver(str((drivers.get(s) or {}).get("text") or ""))
        ]
        # 父层统一为东财行业（涨停池 industry / 本地 daily_limit_up.industry），
        # 不再混入申万一级；无校验命中时概念本来就会被丢弃，不做成分兜底。
        l1_counter = Counter(
            _resolve_industry_name(limit_up[s].get("industry") or "", industry_names)
            for s in validated_hits
            if limit_up[s].get("industry")
        )
        concept["l1"] = l1_counter.most_common(1)[0][0] if l1_counter else ""
        concept["max_streak"] = max(
            [limit_up[s]["limit_times"] for s in validated_hits] or [0]
        )
        if validated_hits:
            lead = sorted(
                validated_hits,
                key=lambda s: (-limit_up[s]["limit_times"], -limit_up[s]["fd_amount"]),
            )[0]
            driver = (drivers.get(lead) or {}) if driver_enabled else {}
            concept["leader"] = {
                "name": limit_up[lead]["name"],
                "symbol": lead,
                "streak": limit_up[lead]["limit_times"],
                "seal_amount": round(limit_up[lead]["fd_amount"], 2),
                "limit_up_time": limit_up[lead]["first_time"],
                "driver_tag": str(driver.get("tag") or ""),
            }

    # 叶子去重：东财概念高度重叠（"先进封装" 73% 的涨停股都在"高带宽内存"里、
    # "CPO概念" 60% 在"光通信模块"里）。判据是**两两包含度**：如果某个已选概念
    # 已经覆盖了本概念 50% 以上的涨停股，说明本概念没有新信息，跳过。
    #
    # 不用「并集」做分母——普涨日大概念（如华为概念 135 只）会把全市场涨停覆盖掉，
    # 并集口径会把所有其他主线误杀。
    picked_codes: List[Dict[str, Any]] = []
    picked_sets: List[set] = []
    for concept in candidates:
        if concept["limit_up_count"] <= 0:
            continue
        hits = set(concept["hit_symbols"])
        if not hits:
            continue
        redundant = any(
            len(hits & picked) / len(hits) > LEAF_CONTAINMENT_THRESHOLD
            for picked in picked_sets
        )
        if redundant:
            continue
        picked_codes.append(concept)
        picked_sets.append(hits)

    nodes: List[Dict[str, Any]] = []
    for concept in picked_codes:
        leader = concept["leader"]
        heat = (
            concept["limit_up_count"] * HEAT_LIMIT_UP
            + concept["pct_change"] * HEAT_PCT
            + max(concept["net_amount"], 0) * HEAT_NET
            + concept["max_streak"] * HEAT_STREAK
            + concept["breadth"] * HEAT_BREADTH
        )
        hit_details = []
        for symbol in sorted(
            concept["hit_symbols"],
            key=lambda s: (-limit_up[s]["limit_times"], -limit_up[s]["fd_amount"]),
        ):
            driver = (drivers.get(symbol) or {}) if driver_enabled else {}
            hit_details.append({
                "symbol": symbol,
                "name": limit_up[symbol]["name"],
                "streak": limit_up[symbol]["limit_times"],
                "driver_tag": str(driver.get("tag") or ""),
                "verified": bool(driver_enabled and driver),
            })
        nodes.append({
            "code": concept["code"],
            "name": concept["name"],
            "l1": concept["l1"] or "未分类",
            "heat": heat,
            "limit_up_count": concept["limit_up_count"],
            "max_streak": concept["max_streak"],
            "broken_count": 0,
            "pct_change": concept["pct_change"],
            "net_amount": concept["net_amount"],
            "leader": leader,
            "hit_symbols": concept["hit_symbols"],
            "hit_details": hit_details,
            "facts": [
                f"{concept['limit_up_count']}家涨停·最高{max(concept['max_streak'], 1)}板",
                (f"领涨 {leader['name']}（{leader['streak']}板 封单{leader['seal_amount']:.2f}亿）" if leader else ""),
                (f"涨停归因：{leader['driver_tag']}" if leader and leader.get("driver_tag") else ""),
                f"板块{concept['pct_change']:+.1f}%·净流入{concept['net_amount']:+.0f}亿",
            ],
        })
    nodes.sort(key=lambda n: -n["heat"])

    stats = {
        "total_limit_up": len(limit_up),
        "max_streak": max([_int(v["limit_times"]) for v in limit_up.values()] or [0]),
    }
    meta = {
        "mode": "eod",
        "trade_date": trade_date,
        "data_source": (
            "Tushare dc_index / dc_member / moneyflow_ind_dc / limit_list_d"
            " + quant_analyzer.limit_up_analysis"
            if driver_enabled
            else "Tushare dc_index / dc_member / moneyflow_ind_dc / limit_list_d"
        ),
        "driver_validation": {
            "enabled": driver_enabled,
            "drivers": len(drivers),
            "limit_up": len(limit_up),
            "fallback_symbols": (
                sorted(symbol for symbol in limit_up if symbol not in drivers)
                if driver_enabled else []
            ),
            "standalone_symbols": (
                sorted(
                    symbol
                    for symbol in limit_up
                    if _is_standalone_driver(
                        str((drivers.get(symbol) or {}).get("text") or "")
                    )
                )
                if driver_enabled else []
            ),
        },
        "note": (
            "收盘定稿口径，东方财富概念板块（父层东财行业）；涨停命中已按个股涨停归因校验"
            if driver_enabled
            else "收盘定稿口径，东方财富概念板块（父层东财行业）"
        ),
    }
    return _assemble(nodes, load_events(trade_date), stats, meta)


# ── 事件 ───────────────────────────────────────────────────────────

def _event_date_str(value: Any) -> str:
    """事件时间 -> ``MM-DD``。``event_time`` 存的是 datetime，也可能是字符串。"""
    if isinstance(value, datetime):
        return value.strftime("%m-%d")
    text = str(value or "")
    if len(text) >= 10 and text[4] == "-":
        return text[5:10]
    if len(text) >= 8 and text.isdigit():
        return f"{text[4:6]}-{text[6:8]}"
    return text[:10]


def _event_sort_date(value: Any) -> str:
    """事件时间 -> ``YYYY-MM-DD``，用于排序与窗口过滤。"""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    text = str(value or "")
    if len(text) >= 10 and text[4] == "-":
        return text[:10]
    if len(text) >= 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    return ""


def load_events(trade_date: str) -> List[Dict[str, Any]]:
    """当日附近的催化事件：市场事件日历（CN）+ 收盘分析 event_watch。

    窗口 = 交易日前 3 天 ~ 后 14 天（与「本周 + 未来两周」的日历口径一致）。
    事件时间在库里是 **datetime**，字符串操作数做不了类型匹配，
    所以这里取全量再在 Python 里过滤，避免 ``$gte`` 打空。
    """
    events: List[Dict[str, Any]] = []
    try:
        from db import get_data_db, get_analyzer_db

        try:
            base = datetime.strptime(trade_date, "%Y%m%d").date()
        except (TypeError, ValueError):
            base = datetime.now().date()
        window_start = (base - timedelta(days=3)).strftime("%Y-%m-%d")
        window_end = (base + timedelta(days=14)).strftime("%Y-%m-%d")

        data = get_data_db()
        for doc in data["market_events"].find(
            {"importance": {"$gte": 3}, "region": {"$in": ["CN", "中国"]}}
        ):
            day = _event_sort_date(doc.get("event_time"))
            if not day or not (window_start <= day <= window_end):
                continue
            events.append({
                "date": _event_date_str(doc.get("event_time")),
                "title": doc.get("title") or "",
                "importance": _int(doc.get("importance")),
            })

        analysis_date = f"{trade_date[:4]}-{trade_date[4:6]}-{trade_date[6:]}"
        doc = get_analyzer_db()["market_analysis_cache"].find_one(
            {"analysis_date": analysis_date}, sort=[("created_at", -1)]
        )
        if doc:
            for raw in (doc.get("analysis_result") or {}).get("event_watch") or []:
                date_part, _, rest = str(raw).partition(" ")
                title = rest.split("｜")[0].strip()
                if title:
                    events.append({"date": date_part, "title": title, "importance": 3})
    except Exception as exc:
        log.warning("[HotTopicTree] 事件加载失败: %s", exc)

    events.sort(key=lambda e: (e.get("date") or "", -_int(e.get("importance"))))
    return events


# ── 存取 ───────────────────────────────────────────────────────────

def collection():
    from db import get_db_collections

    return get_db_collections()["hot_topic_tree"]


def save_tree(tree: Dict[str, Any]) -> None:
    """落库。EOD 每天一份，其余（概念盘中 / 行业盘中）按快照时刻存多份。"""
    if not tree:
        return
    meta = tree.get("meta") or {}
    mode = meta.get("mode") or "intraday"
    trade_date = meta.get("trade_date") or ""
    now = datetime.now()
    doc = {
        "mode": mode,
        "trade_date": trade_date,
        "generated_at": now,
        "branches": tree.get("branches") or [],
        "stats": tree.get("stats") or {},
        "meta": meta,
    }
    if mode in ("eod", "sw_eod"):
        collection().replace_one(
            {"mode": mode, "trade_date": trade_date}, doc, upsert=True
        )
    else:
        # 同一天同一分钟只留一份（重试/重复触发时覆盖）
        collection().replace_one(
            {
                "mode": mode,
                "trade_date": trade_date,
                "snapshot_minute": now.strftime("%H%M"),
            },
            {**doc, "snapshot_minute": now.strftime("%H%M")},
            upsert=True,
        )
    log.info(
        "[HotTopicTree] 已保存 %s %s（%d 分支）",
        mode, trade_date, len(doc["branches"]),
    )


def load_tree(mode: str, trade_date: str) -> Optional[Dict[str, Any]]:
    query = {"mode": mode, "trade_date": trade_date}
    doc = collection().find_one(query, sort=[("generated_at", -1)])
    if not doc:
        return None
    doc.pop("_id", None)
    doc["generated_at"] = doc["generated_at"].isoformat() if doc.get("generated_at") else None
    return doc


def load_latest_available(mode: str, on_or_before: str) -> Optional[Dict[str, Any]]:
    """最近一份「日期 <= on_or_before」的快照。

    用于选了非交易日 / 当天还没生成时的回退（与 ``ladder_daily`` 的 is_fallback 同思路）。
    """
    return load_latest_available_any((mode,), on_or_before)


def load_latest_available_any(
    modes: Iterable[str], on_or_before: str
) -> Optional[Dict[str, Any]]:
    """跨多个 mode 取最近一份「日期 <= on_or_before」的快照。"""
    mode_list = list(modes)
    if not mode_list:
        return None
    doc = collection().find_one(
        {"mode": {"$in": mode_list}, "trade_date": {"$lte": on_or_before}},
        sort=[("trade_date", -1), ("generated_at", -1)],
    )
    if not doc:
        return None
    doc.pop("_id", None)
    doc["generated_at"] = doc["generated_at"].isoformat() if doc.get("generated_at") else None
    doc["is_fallback"] = True
    return doc


def list_snapshots(trade_date: str, modes: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    """列出当日已有的快照（盘中各时点 + 收盘定稿），用于前端切换与比对。"""
    query: Dict[str, Any] = {"trade_date": trade_date}
    if modes is not None:
        query["mode"] = {"$in": list(modes)}
    rows = []
    for doc in collection().find(query).sort("generated_at", 1):
        rows.append({
            "mode": doc.get("mode"),
            "snapshot_minute": doc.get("snapshot_minute"),
            "generated_at": doc.get("generated_at").isoformat() if doc.get("generated_at") else None,
            "branch_count": len(doc.get("branches") or []),
            "total_limit_up": (doc.get("stats") or {}).get("total_limit_up"),
        })
    return rows


def tree_freshness(tree: Dict[str, Any]) -> Dict[str, Any]:
    """响应时间字段：数据截止时间、本次计算/存储时间、快照分钟。"""
    meta = tree.get("meta") or {}
    generated_at = _iso_time(tree.get("generated_at"))
    computed_at = _iso_time(meta.get("computed_at")) or generated_at
    data_updated_at = _iso_time(meta.get("data_updated_at"))
    as_of = data_updated_at or generated_at or computed_at
    snapshot_minute = tree.get("snapshot_minute")
    if not snapshot_minute and meta.get("mode") in ("intraday", "concept_intraday") and computed_at:
        match = re.search(r"[T ](\d{2}):(\d{2})", str(computed_at))
        if match:
            snapshot_minute = f"{match.group(1)}{match.group(2)}"
    return {
        "as_of": as_of,
        "computed_at": computed_at,
        "data_updated_at": data_updated_at,
        "snapshot_minute": snapshot_minute,
    }


__all__ = [
    "build_intraday_tree",
    "build_concept_intraday_tree",
    "build_sw_tree",
    "build_eod_tree",
    "load_events",
    "save_tree",
    "load_tree",
    "load_latest_available",
    "load_latest_available_any",
    "list_snapshots",
    "tree_freshness",
    "collection",
]
