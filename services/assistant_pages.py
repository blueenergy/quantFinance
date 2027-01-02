"""Page profiles for the in-page assistant ("问小悟").

Each dashboard page maps to a profile with:
  - title: human-readable page name (server side source of truth)
  - group: sidebar group id (mirrors dashboard navCatalog)
  - focus: what the page is for (injected into the page context fragment)
  - data_hint: read-only data/tool hints for answering page questions
  - allowed_details: optional scalar entity ids/filters accepted from the page
  - questions: deterministic fallback suggested questions

Details are untrusted client input. They are allow-listed per page, coerced to
short single-line strings, and only used as prompt context; they never grant
permissions or trigger server-side queries.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

MAX_DETAIL_FIELDS = 12
MAX_DETAIL_VALUE_CHARS = 160


def _spec(
    title: str,
    group: str,
    focus: str,
    data_hint: str,
    *,
    allowed_details: Optional[Dict[str, int]] = None,
    questions: Optional[List[str]] = None,
) -> Dict[str, Any]:
    return {
        "title": title,
        "group": group,
        "focus": focus,
        "data_hint": data_hint,
        "allowed_details": allowed_details or {},
        "questions": list(questions or []),
    }


PAGE_PROFILES: Dict[str, Dict[str, Any]] = {
    # 总览
    "market-events": _spec(
        "交易日历",
        "overview",
        "A 股交易日历、休市安排与近期市场事件节点",
        "可读取市场事件周历（market_events_weekly）。",
        questions=[
            "最近一周有哪些重要的市场事件和交易日节点？",
            "接下来有哪些事件可能影响 A 股风险偏好？",
            "帮我梳理本周需要提前规避或观察的时间点",
        ],
    ),
    "corporate-events": _spec(
        "公司公告事件",
        "overview",
        "上市公司公告、业绩预告与重大事件跟踪",
        "可读取公司公告事件（corporate_events）与财报信号（earnings_signals）。",
        questions=[
            "最近有哪些重要公司公告或重大事件需要关注？",
            "帮我梳理近期业绩预告和财报信号变化最大的公司",
            "公司公告事件里有哪些可能影响持仓的风险点？",
        ],
    ),
    "global-market-brief": _spec(
        "全球市场简报",
        "overview",
        "海外主要市场、汇率与大宗商品的隔夜与近期表现",
        "可读取全球市场简报（global_market）。",
        questions=[
            "总结最新全球市场简报，对 A 股有哪些传导影响？",
            "隔夜美股、汇率和大宗商品有哪些关键变化？",
            "全球市场当前有哪些风险需要 A 股投资者警惕？",
        ],
    ),
    "news-flash": _spec(
        "新闻快讯",
        "overview",
        "市场新闻快讯与盘中重要资讯",
        "当前页最新快讯已注入页面摘要，可直接引用；需要按分类或时间筛选最新快讯时调用 data_pulse_news 工具，并结合 market_summary 分析今日盘面。",
        questions=[
            "总结最新新闻快讯里最重要的市场主线",
            "这些快讯里有哪些可能影响今天盘面的消息？",
            "帮我按利好/利空梳理近期新闻快讯",
        ],
    ),
    "market-analysis": _spec(
        "AI大盘分析",
        "overview",
        "大盘走势、板块主线与市场情绪综合分析",
        "可读取市场总结（market_summary）、宏观分析（macro_analysis）与连板天梯（ladder_daily）。",
    ),
    "market-risk": _spec(
        "风险预警",
        "overview",
        "市场风险偏好、恐慌指标与预警信号",
        "可读取宏观恐慌（macro_fear）、市场广度（market_regime_breadth）与市场总结。",
        questions=[
            "当前市场有哪些主要风险预警信号？",
            "帮我解读今天的恐慌指标和风险偏好变化",
            "这些风险信号对仓位和持仓结构意味着什么？",
        ],
    ),
    "market-regime": _spec(
        "广度估值",
        "overview",
        "市场广度、指数估值与牛熊状态判断",
        "可读取市场广度（market_regime_breadth）、指数估值（index_valuation）与宏观分析。",
        questions=[
            "当前市场广度和估值处于什么位置？",
            "结合宽度和估值，判断现在更接近牛熊哪个阶段？",
            "广度估值数据里有哪些背离需要关注？",
        ],
    ),
    "market-stats": _spec(
        "市场统计",
        "overview",
        "涨跌分布、成交额与市场统计指标",
        "可读取市场统计总览（market_stats_overview）与市场总结（market_summary）。",
        questions=[
            "总结今天市场统计里的涨跌分布和成交特征",
            "市场统计中哪些指标出现明显变化？",
            "结合市场统计解释今天的赚钱效应",
        ],
    ),
    "market-volume": _spec(
        "量能水位",
        "overview",
        "市场成交量能、量价关系与资金活跃度",
        "可读取市场总结（market_summary）与市场统计中的量能数据。",
        questions=[
            "当前市场量能水位处于什么水平？",
            "今天量价关系有哪些值得警惕或确认的信号？",
            "结合近期量能变化判断行情持续性",
        ],
    ),

    # 盘面
    "limit-up-ladder": _spec(
        "连板天梯",
        "market",
        "涨停梯队、连板高度与短线情绪结构",
        "服务端已可注入连板天梯数据；也可读取 ladder_daily、ladder_narrative、limit_up_reasoning。",
    ),
    "market-trend": _spec(
        "趋势全景",
        "market",
        "指数与个股趋势状态、均线结构和市场方向",
        "可读取指数 K 线（index_kline）与市场总结（market_summary）。",
        questions=[
            "当前市场趋势全景处于什么状态？",
            "哪些指数或板块的趋势出现了拐点？",
            "结合趋势全景给出当前市场的仓位建议",
        ],
    ),
    "market-intraday": _spec(
        "盘中强弱",
        "market",
        "盘中市场强弱、分时结构与实时情绪",
        "可读取分时市场谱（market_spectrum_minute）与市场谱（market_spectrum）。",
        questions=[
            "今天盘中强弱结构有什么特征？",
            "分时资金和情绪有哪些变化值得关注？",
            "结合盘中强弱判断尾盘可能的方向",
        ],
    ),
    "national-team": _spec(
        "国家队动向",
        "market",
        "国家队、机构资金与宽基 ETF 持仓动向",
        "可读取机构持仓摘要（institutional_holdings_summary）与相关资金数据。",
        questions=[
            "最近国家队和机构资金有哪些动向？",
            "持仓变化里有哪些值得跟踪的方向？",
            "如何理解当前国家队资金对市场的影响？",
        ],
    ),
    "sentiment-board": _spec(
        "舆情面板",
        "market",
        "市场情绪、热门个股与舆情热度变化",
        "可读取热股（hot_stock）、连板叙事（ladder_narrative）与市场总结。",
        questions=[
            "总结当前舆情面板里的市场情绪",
            "近期有哪些热股或题材舆情升温？",
            "舆情热度与盘面表现是否存在背离？",
        ],
    ),
    "market-insights": _spec(
        "火眼金睛",
        "market",
        "市场异动、主题机会与重点信号雷达",
        "可读取市场总结（market_summary）、热股（hot_stock）与连板天梯数据。",
    ),
    "spectrum": _spec(
        "阴阳谱",
        "market",
        "市场多空结构、涨跌谱与情绪分布",
        "可读取市场谱（market_spectrum）与市场统计。",
        questions=[
            "解读当前阴阳谱反映的多空结构",
            "市场谱中哪些象限或分布出现变化？",
            "结合阴阳谱判断短线情绪位置",
        ],
    ),
    "realtime-spectrum": _spec(
        "实时阴阳谱",
        "market",
        "盘中实时多空谱与分钟级市场结构",
        "可读取分时市场谱（market_spectrum_minute）与市场谱（market_spectrum）。",
        questions=[
            "实时阴阳谱当前显示什么市场结构？",
            "盘中多空力量发生了什么变化？",
            "结合实时谱线判断午后操作节奏",
        ],
    ),

    # 宏观
    "china-macro": _spec(
        "中国宏观",
        "macro",
        "国内宏观经济、政策与流动性环境",
        "可读取宏观分析（macro_analysis）与宏观恐慌（macro_fear）。",
        questions=[
            "总结当前中国宏观环境的关键变化",
            "宏观分析里有哪些政策或流动性信号？",
            "国内宏观变化对 A 股行业配置有什么影响？",
        ],
    ),
    "us-rates": _spec(
        "美国利率",
        "macro",
        "美国利率、美债收益率与海外流动性",
        "可读取宏观分析（macro_analysis）与全球市场（global_market）。",
        questions=[
            "当前美国利率和美债收益率处于什么位置？",
            "美国利率变化对 A 股和汇率有什么影响？",
            "近期海外流动性有哪些关键信号？",
        ],
    ),

    # 个股
    "watchlist": _spec(
        "自选股",
        "stock",
        "当前用户的自选股列表、异动与跟踪",
        "可读取用户自选股（user_watchlist_stocks）、自选股历史（user_watchlist_history）与个股行情。",
    ),
    "stock-workbench": _spec(
        "个股工作台",
        "stock",
        "单只股票的行情、估值、技术面、资金面与基本面",
        "可读取个股 K 线、估值、评分、行业对比、一致预期与公司公告等只读数据。",
    ),
    "history": _spec(
        "个股深度分析",
        "stock",
        "当前用户的深度分析历史报告与结论变化",
        "可读取当前用户的深度分析历史（analysis_history）；服务端也可能注入近期报告摘要。",
    ),
    "kline-comparison": _spec(
        "走势对比",
        "stock",
        "多只标的的 K 线与相对走势对比",
        "可读取个股 K 线（stock_kline）与指数 K 线（index_kline）。",
        questions=[
            "帮我分析当前对比标的的相对走势强弱",
            "这些标的在趋势和波动上有什么差异？",
            "从走势对比看，哪只标的更值得跟踪？",
        ],
    ),
    "index-kline": _spec(
        "指数K线",
        "stock",
        "主要指数行情、趋势与估值",
        "可读取指数 K 线（index_kline）与指数估值（index_valuation）。",
        questions=[
            "分析当前指数的趋势和关键支撑压力位",
            "指数估值现在处于历史什么分位？",
            "主要指数之间有哪些强弱分化？",
        ],
    ),
    "futures-kline": _spec(
        "期货K线",
        "stock",
        "期货品种行情与趋势",
        "可读取站内期货行情数据；数据不足时明确说明。",
        questions=[
            "总结当前期货品种的走势特征",
            "期货市场有哪些品种出现趋势或波动异常？",
            "期货走势对相关 A 股板块有什么映射？",
        ],
    ),
    "etf": _spec(
        "ETF淘金",
        "stock",
        "ETF 行情、筛选与配置机会",
        "可读取站内 ETF 行情与相关行业数据。",
        questions=[
            "当前 ETF 里有哪些值得关注的配置机会？",
            "帮我对比近期表现较强的 ETF 方向",
            "ETF 淘金页面有哪些资金流或折溢价信号？",
        ],
    ),
    "earnings-hunter": _spec(
        "财报猎手",
        "stock",
        "财报信号、业绩预期与超预期线索",
        "可读取财报信号（earnings_signals）、一致预期（stock_earnings_consensus）与公司公告。",
        questions=[
            "最近有哪些财报信号值得重点关注？",
            "帮我梳理业绩预期上修或超预期的公司",
            "财报猎手页面里有哪些业绩风险需要回避？",
        ],
    ),
    "shenwan-index": _spec(
        "申万行业研究",
        "stock",
        "申万行业指数、行业表现与横向对比",
        "可读取申万指数（shenwan_index / shenwan_index_kline）与行业对比（stock_industry_comparison）。",
        questions=[
            "当前申万行业里哪些表现最强或最弱？",
            "帮我分析行业指数趋势和轮动方向",
            "申万行业估值和景气度有哪些差异？",
        ],
    ),
    "hk-valuation": _spec(
        "港股估值",
        "stock",
        "港股估值、筛选与折溢价",
        "可读取港股估值最新数据（hk_valuation_latest）与筛选（hk_valuation_screen）。",
        questions=[
            "当前港股估值处于什么水平？",
            "帮我筛选港股里估值较低的标的",
            "港股与 A 股估值差异有哪些值得关注的机会？",
        ],
    ),
    "industry-chain": _spec(
        "产业链图谱",
        "stock",
        "产业链上下游、节点公司与传导关系",
        "可读取产业链列表、详情与模拟（industry_chain_list / get / simulate）。",
        questions=[
            "梳理当前产业链的上中下游结构",
            "产业链里哪些环节最近景气度变化最大？",
            "帮我模拟某个产业事件的产业链传导",
        ],
    ),

    # 选股
    "ranking": _spec(
        "金榜",
        "screening",
        "股票综合排名与榜单筛选",
        "可读取股票排名（stock_ranking）、选股器（stock_screen / run_stock_screen）。",
        questions=[
            "解读当前金榜排名靠前的股票特征",
            "榜单里有哪些标的值得进一步研究？",
            "帮我按不同维度对比金榜里的股票",
        ],
    ),
    "model-scores": _spec(
        "模型评分",
        "screening",
        "模型评分、分项得分与评分变化",
        "可读取评分详情（stock_score_detail）与股票排名（stock_ranking）。",
        questions=[
            "当前模型评分较高的股票有哪些？",
            "帮我分析某只股票的评分构成和变化原因",
            "模型评分里有哪些异常高分或低分标的？",
        ],
    ),
    "entropy-ranking": _spec(
        "熵值排名",
        "screening",
        "熵值因子排名与横截面筛选",
        "可读取股票排名（stock_ranking）与选股器（stock_screen）。",
        questions=[
            "当前熵值排名靠前的股票有哪些？",
            "熵值排名反映了哪些市场特征？",
            "如何结合熵值排名做选股过滤？",
        ],
    ),
    "chip-monitor": _spec(
        "筹码监控",
        "screening",
        "筹码分布、集中度与异动监控",
        "可读取最新筹码监控（chip_monitor_latest）。",
        questions=[
            "最近筹码监控有哪些异动标的？",
            "帮我解读筹码集中度变化较大的股票",
            "筹码监控里哪些信号值得重点跟踪？",
        ],
    ),
    "fund-inventory": _spec(
        "公募库存",
        "screening",
        "公募基金持仓、增减仓与行业分布",
        "可读取机构持仓摘要（institutional_holdings_summary）。",
        questions=[
            "公募基金最近有哪些增减仓动向？",
            "机构持仓集中在哪些行业或标的？",
            "帮我梳理公募库存里的主要变化",
        ],
    ),
    "fund-copywork": _spec(
        "抄作业",
        "screening",
        "机构与外资持仓跟踪、重仓股变化",
        "可读取北向/外资十大流通股东（foreign_top10_floatholders）与机构持仓摘要。",
        questions=[
            "最近有哪些机构或外资重仓股变化值得抄作业？",
            "帮我整理外资十大流通股东的增减持动向",
            "机构持仓变化里有哪些持续性线索？",
        ],
    ),
    "sector-concept": _spec(
        "概念板块",
        "screening",
        "概念板块、题材热度与板块内部结构",
        "可读取概念板块树（sector_concept_tree）与板块最新（sector_latest）。",
        questions=[
            "今天哪些概念板块表现最强？",
            "帮我梳理当前热点概念的内部结构",
            "概念板块里有哪些持续性较好或退潮的方向？",
        ],
    ),
    "hot-stock": _spec(
        "热股分析",
        "screening",
        "热门股票、涨停原因与短线资金关注",
        "可读取热股（hot_stock）与涨停原因（limit_up_reasoning）。",
        questions=[
            "今天热股有哪些？各自的核心逻辑是什么？",
            "热股分析里哪些标的正在走强或分歧？",
            "帮我梳理热股的涨停原因和持续性",
        ],
    ),
    "theme-lag-recommend": _spec(
        "主题补涨",
        "screening",
        "主题轮动中的补涨标的与滞后机会",
        "可读取板块最新（sector_latest）与股票排名（stock_ranking）。",
        questions=[
            "当前有哪些主题补涨机会？",
            "帮我筛选主线里还没充分上涨的标的",
            "主题补涨推荐里的逻辑和风险是什么？",
        ],
    ),
    "daily-gold-picks": _spec(
        "每日金股",
        "screening",
        "每日精选股票与选股逻辑",
        "可读取选股预设（stock_screen_presets）、选股结果与股票排名。",
        questions=[
            "今天每日金股有哪些？主要逻辑是什么？",
            "帮我分析每日金股的共同特征和风险",
            "如何结合当前市场环境理解每日金股？",
        ],
    ),

    # 策略
    "strategy-pool": _spec(
        "策略股池",
        "strategy",
        "策略选出的股票池与入选理由",
        "可读取策略列表（backtest_strategies）与相关评分数据。",
    ),
    "strategy-lab": _spec(
        "策略实验室",
        "strategy",
        "批量回测实验、策略对比、复盘与迭代",
        "可读取回测策略（backtest_strategies）与实验批次/迭代数据。",
        allowed_details={
            "view": 24,
            "batch_id": 64,
            "batch_name": 120,
            "batch_status": 32,
            "loop_id": 64,
            "strategy_key": 64,
            "preset": 120,
            "detail_tab": 24,
        },
    ),
    "factor-backtest": _spec(
        "因子回测",
        "strategy",
        "因子回测任务、结果与评价指标",
        "可读取因子回测任务/状态/结果（factor_backtest_jobs / status / result）。",
        questions=[
            "最近一次因子回测的结果和关键指标是什么？",
            "帮我对比几个因子的回测表现",
            "当前因子回测里有哪些异常或失效信号？",
        ],
    ),
    "factor-registry": _spec(
        "因子注册表",
        "strategy",
        "因子目录、注册信息与因子说明",
        "可读取因子目录（factor_catalog）、注册表列表/详情/摘要（factor_registry_*）。",
        questions=[
            "因子注册表里有哪些核心因子？",
            "帮我查询某个因子的定义、方向和用途",
            "因子注册表里有哪些因子需要重点关注或复核？",
        ],
    ),
    "portfolio-research": _spec(
        "组合研究",
        "strategy",
        "组合参数扫描、推荐组合、横向对比与 OOS 验证",
        "可读取组合研究任务/状态/结果（portfolio_research_jobs / status / result）与组合快照。",
        allowed_details={
            "view": 24,
            "job_id": 64,
            "job_name": 120,
            "job_status": 32,
            "result_id": 64,
            "prediction_kind": 48,
            "prediction_set_id": 64,
            "compare_count": 8,
            "status_filter": 32,
            "universe_filter": 64,
            "growth_cycle_weight_filter": 16,
        },
    ),
    "model-training": _spec(
        "模型工厂",
        "strategy",
        "模型目录、训练任务、周期任务与影子运行",
        "可读取模型训练任务/结果/快照（model_training_jobs / result / snapshots）与模型注册表条目。",
        allowed_details={
            "view": 24,
            "job_id": 64,
            "job_name": 120,
            "job_status": 32,
            "model_id": 120,
            "status_filter": 32,
            "index_filter": 32,
            "shadow_model_filter": 80,
            "shadow_status_filter": 32,
            "shadow_execution_filter": 32,
        },
    ),

    # 交易
    "portfolio-plans": _spec(
        "组合交易计划",
        "trading",
        "组合交易计划生成、审核、发布与执行跟踪",
        "可读取组合快照（portfolio_snapshot）与站内计划/执行记录；涉及写入或下单仅做说明，不直接执行。",
        allowed_details={
            "plan_id": 64,
            "plan_status": 32,
            "execution_mode": 32,
            "status_filter": 32,
            "generation_task_id": 64,
            "generation_task_status": 32,
            "strategy_key": 64,
            "preset": 120,
            "params_hash": 64,
        },
    ),
    "portfolio-overview": _spec(
        "组合总览",
        "trading",
        "当前组合持仓、收益、集中度与风险概览",
        "可读取组合快照（portfolio_snapshot）；用户持仓数据按当前账号权限读取。",
    ),
    "strategies": _spec(
        "策略配置",
        "trading",
        "交易策略参数、启用状态与配置管理",
        "可读取策略列表（backtest_strategies）与站内策略配置/运行状态。",
    ),
    "strategy-workers": _spec(
        "策略运行",
        "trading",
        "策略 Worker 运行状态、心跳、部署模式与信号执行",
        "可读取站内策略运行状态、心跳与信号执行记录；可辅助查询策略信息（backtest_strategies）。",
        questions=[
            "当前有哪些策略 Worker 在运行，心跳和状态是否正常？",
            "帮我检查策略运行中的异常、离线或需要处理的 Worker",
            "最近策略信号和交易执行有哪些异常？",
            "结合当前部署模式说明策略运行的主要风险",
        ],
    ),
    "trading-manual": _spec(
        "交易执行",
        "trading",
        "手动交易执行面板、待执行事项与风控提示",
        "可读取站内交易执行相关状态；任何下单/撤单动作都需用户在界面确认，不直接执行。",
        questions=[
            "当前交易执行面板有哪些待处理事项？",
            "帮我梳理当前交易执行流程和关键风控点",
            "最近交易执行里有哪些异常或未完成操作？",
        ],
    ),
    "trade-executions": _spec(
        "交易记录",
        "trading",
        "委托、成交、信号执行记录与筛选查询",
        "可读取站内交易执行记录（委托/成交/信号）；数据不足时明确说明。",
        allowed_details={
            "view_mode": 24,
            "symbol": 32,
            "strategy": 64,
            "status_filter": 32,
            "date_range": 24,
            "selected_date": 24,
            "start_date": 24,
            "end_date": 24,
        },
        questions=[
            "总结当前筛选条件下交易记录的整体情况",
            "最近交易执行里有哪些异常委托或未成交记录？",
            "帮我分析近期交易的胜率、盈亏和策略分布",
        ],
    ),
    "intraday-t0": _spec(
        "日内T+0",
        "trading",
        "日内 T+0 任务、执行信号与收益跟踪",
        "可读取站内 T+0 任务与执行记录；涉及交易动作仅说明。",
        questions=[
            "当前日内 T+0 任务和执行情况如何？",
            "今天 T+0 信号有哪些值得关注的变化？",
            "帮我复盘近期 T+0 执行效果和风险",
        ],
    ),
    "securities": _spec(
        "账户工作台",
        "trading",
        "证券账户资产、持仓、资金与账户风险",
        "可读取组合快照（portfolio_snapshot）与账户相关数据；仅按当前用户权限。",
        allowed_details={"securities_account_id": 64},
    ),

    # 数据
    "data-catalog": _spec(
        "数据目录",
        "data",
        "数据集合目录、字段说明、血缘、保留策略与治理状态",
        "可读取数据目录搜索/条目（data_catalog_search / data_catalog_entry）与指标定义。",
        allowed_details={
            "entry_key": 120,
            "entry_title": 120,
            "database": 64,
            "domain": 32,
            "layer": 32,
            "status": 32,
            "query": 80,
            "governance": 16,
        },
        questions=[
            "数据目录里有哪些核心行情、财务和研究数据集？",
            "帮我解释当前数据目录条目的字段、来源和更新频率",
            "数据目录里有哪些数据质量或治理风险需要注意？",
        ],
    ),

    # 系统
    "user-profile": _spec(
        "用户配置",
        "system",
        "当前用户资料、偏好与 LLM/通知等个人配置",
        "可读取当前用户资料（user_profile）。",
        questions=[
            "帮我查看当前账号的个人配置和偏好",
            "我的用户配置里有哪些需要注意的设置？",
            "如何调整我的使用偏好和通知设置？",
        ],
    ),
    "analysis-task-queue": _spec(
        "分析任务队列",
        "system",
        "分析任务排队、处理中与历史执行状态",
        "可读取当前用户的分析历史（analysis_history）与任务队列状态。",
        questions=[
            "分析任务队列现在有哪些排队或处理中的任务？",
            "最近有哪些分析任务失败或解析异常？",
            "帮我总结任务队列的整体积压和处理效率",
        ],
    ),
    "admin": _spec(
        "管理后台",
        "system",
        "系统管理、用户权限、运行状态与审计（仅管理员可见）",
        "仅按当前管理员权限读取可访问的只读数据；敏感配置与凭据不输出。",
        questions=[
            "管理后台当前有哪些系统状态或任务需要关注？",
            "帮我检查近期管理操作和异常记录",
            "当前系统配置里有哪些风险或待处理项？",
        ],
    ),

    # 非侧栏详情视图
    "chart": _spec(
        "个股图表",
        "stock",
        "个股 K 线图表、技术形态与相关行情",
        "可读取个股 K 线、估值、评分、公告与一致预期等只读数据。",
    ),
}


def get_profile(tab: Any) -> Optional[Dict[str, Any]]:
    key = str(tab or "").strip()
    if not key:
        return None
    return PAGE_PROFILES.get(key)


def page_label(tab: Any) -> str:
    key = str(tab or "").strip()
    profile = PAGE_PROFILES.get(key)
    return str(profile["title"]) if profile else key


def all_tab_ids() -> List[str]:
    return list(PAGE_PROFILES.keys())


def sanitize_details(tab: Any, details: Any) -> Dict[str, str]:
    """Keep only allow-listed scalar details for the page as short strings."""
    profile = get_profile(tab)
    if not profile or not isinstance(details, dict):
        return {}
    allowed = profile.get("allowed_details") or {}
    if not allowed:
        return {}
    out: Dict[str, str] = {}
    for key, raw_limit in allowed.items():
        if key not in details:
            continue
        value = details.get(key)
        if isinstance(value, bool):
            text = "true" if value else "false"
        elif isinstance(value, (int, float)):
            text = str(value)
        elif isinstance(value, str):
            text = value
        else:
            continue
        text = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            continue
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            limit = MAX_DETAIL_VALUE_CHARS
        limit = max(1, min(limit, MAX_DETAIL_VALUE_CHARS))
        if len(text) > limit:
            text = text[: max(0, limit - 1)] + "…"
        out[key] = text
        if len(out) >= MAX_DETAIL_FIELDS:
            break
    return out
