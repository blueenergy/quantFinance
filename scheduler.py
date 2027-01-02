from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from datetime import datetime, timedelta, timezone
import logging
import os
import time
from pymongo.errors import DuplicateKeyError

from services.trading_calendar import is_sse_open_day

log = logging.getLogger(__name__)

# Define global scheduler
scheduler = BackgroundScheduler(timezone='Asia/Shanghai')
_SCHEDULER_INSTANCE_ID = f"{os.uname().nodename}:{os.getpid()}"
_SCHEDULER_PRIMARY_LOCK_ID = "scheduler_primary_lock"
_SCHEDULER_STATUS_ID = "primary"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _get_scheduler_status_collection():
    from db import get_db_collections

    return get_db_collections()["scheduler_status"]


def acquire_primary_scheduler_lock(ttl_seconds: int = 90) -> bool:
    """Acquire the single-runner lease for the standalone scheduler process."""
    now = time.time()
    try:
        result = _get_scheduler_status_collection().update_one(
            {
                "_id": _SCHEDULER_PRIMARY_LOCK_ID,
                "$or": [
                    {"locked_until": {"$lte": now}},
                    {"locked_until": {"$exists": False}},
                ],
            },
            {
                "$set": {
                    "locked_by": _SCHEDULER_INSTANCE_ID,
                    "locked_until": now + ttl_seconds,
                    "updated_at": _utc_now(),
                },
                "$setOnInsert": {"created_at": _utc_now()},
            },
            upsert=True,
        )
    except DuplicateKeyError:
        return False
    return bool(result.upserted_id or result.modified_count)


def renew_primary_scheduler_lock(ttl_seconds: int = 90) -> bool:
    """Renew the single-runner lease; returns False if another runner owns it."""
    now = time.time()
    result = _get_scheduler_status_collection().update_one(
        {"_id": _SCHEDULER_PRIMARY_LOCK_ID, "locked_by": _SCHEDULER_INSTANCE_ID},
        {
            "$set": {
                "locked_until": now + ttl_seconds,
                "updated_at": _utc_now(),
            }
        },
    )
    return bool(result.modified_count)


def release_primary_scheduler_lock() -> None:
    _get_scheduler_status_collection().update_one(
        {"_id": _SCHEDULER_PRIMARY_LOCK_ID, "locked_by": _SCHEDULER_INSTANCE_ID},
        {
            "$set": {
                "locked_until": time.time(),
                "updated_at": _utc_now(),
            }
        },
    )


def schedule_config_signature() -> str:
    """Return a compact signature for detecting schedule_config changes."""
    from db import get_db_collections

    config_coll = get_db_collections()["schedule_config"]
    parts = []
    for doc in config_coll.find({}, {"job_id": 1, "updated_at": 1, "is_active": 1, "type": 1, "seconds": 1, "hour": 1, "minute": 1, "day_of_week": 1}):
        updated = doc.get("updated_at")
        if hasattr(updated, "timestamp"):
            updated_value = str(updated.timestamp())
        else:
            updated_value = str(updated)
        parts.append(
            "|".join(
                [
                    str(doc.get("job_id", "")),
                    str(doc.get("is_active", "")),
                    str(doc.get("type", "")),
                    str(doc.get("seconds", "")),
                    str(doc.get("hour", "")),
                    str(doc.get("minute", "")),
                    str(doc.get("day_of_week", "")),
                    updated_value,
                ]
            )
        )
    return "\n".join(sorted(parts))


def scheduler_jobs_snapshot() -> dict:
    """Return the scheduler in-memory job state for admin/status APIs."""
    jobs = {}
    for job in scheduler.get_jobs():
        jobs[job.id] = {
            "id": job.id,
            "name": job.name,
            "next_run_time": job.next_run_time.isoformat() if job.next_run_time else None,
        }
    return jobs


def write_scheduler_status(state: str = "running", error: str = None) -> None:
    """Persist runner heartbeat and loaded APScheduler job snapshot."""
    _get_scheduler_status_collection().update_one(
        {"_id": _SCHEDULER_STATUS_ID},
        {
            "$set": {
                "instance_id": _SCHEDULER_INSTANCE_ID,
                "state": state,
                "heartbeat_at": _utc_now(),
                "heartbeat_ts": time.time(),
                "jobs": scheduler_jobs_snapshot(),
                "scheduler_running": scheduler.running,
                "error": error,
                "updated_at": _utc_now(),
            },
            "$setOnInsert": {"created_at": _utc_now()},
        },
        upsert=True,
    )


def _acquire_scheduler_job_lock(job_id: str, ttl_seconds: int = 1800) -> bool:
    """Best-effort Mongo lease so duplicated scheduler instances do not run the same job."""
    from db import get_db_collections

    now = time.time()
    lock_id = f"scheduler_lock:{job_id}"
    try:
        result = get_db_collections()["job_status"].update_one(
            {
                "_id": lock_id,
                "$or": [
                    {"locked_until": {"$lte": now}},
                    {"locked_until": {"$exists": False}},
                ],
            },
            {
                "$set": {
                    "job_id": lock_id,
                    "job_type": "scheduler_lock",
                    "date": lock_id,
                    "locked_by": _SCHEDULER_INSTANCE_ID,
                    "locked_until": now + ttl_seconds,
                    "updated_at": now,
                },
                "$setOnInsert": {"created_at": now},
            },
            upsert=True,
        )
    except DuplicateKeyError:
        return False
    return bool(result.upserted_id or result.modified_count)


def _release_scheduler_job_lock(job_id: str) -> None:
    from db import get_db_collections

    get_db_collections()["job_status"].update_one(
        {"_id": f"scheduler_lock:{job_id}", "locked_by": _SCHEDULER_INSTANCE_ID},
        {"$set": {"locked_until": time.time(), "updated_at": time.time()}},
    )

def generate_market_analysis_task(job_id: str):
    """Schedule AI market analysis task to MongoDB (picked up by quantAnalyzer).
    
    Job types:
    - market_analysis_1000: Intraday (早盘 10:00)
    - market_analysis_1130: Intraday (午盘 11:30)
    - market_analysis_1630: Post-market (收盘 16:30) - includes THS money flow
    """
    from db import get_data_db, get_db_collections
    from services.analysis_tasks import build_task_doc

    try:
        today_ymd = datetime.now().strftime('%Y%m%d')
        if not is_sse_open_day(get_data_db()["trade_calendar"], today_ymd):
            log.info(f"[Market Analysis] {today_ymd} is not an SSE trading day, skipping.")
            return

        collections = get_db_collections()
        tasks_col = collections["analysis_tasks"]
        users_coll = collections["users"]
        
        today_str = datetime.now().strftime('%Y-%m-%d')
        
        admin_user = users_coll.find_one({"username": "admin", "is_admin": True})
        if not admin_user:
            user_id = "system"
        else:
            user_id = str(admin_user["_id"])
            
        existing = tasks_col.find_one({
            "type": "market_analysis",
            "params.date": today_str,
            "params.job_id": job_id,
            "status": {"$in": ["pending", "processing"]}
        })
        
        if existing:
            log.info(f"[Market Analysis] Task '{job_id}' already pending for {today_str}, skipping schedule.")
            return
        
        # Determine analysis type based on job_id
        # 16:30 is post-market, others are intraday
        analysis_type = "post_market" if "1630" in job_id else "intraday"

        # Extract HHMM time slot from job_id suffix (e.g. "market_analysis_1130" → "1130").
        # Falls back to current local HHMM for any non-conformant id (e.g. manual triggers).
        time_slot = job_id.rsplit("_", 1)[-1] if job_id.rsplit("_", 1)[-1].isdigit() and len(job_id.rsplit("_", 1)[-1]) == 4 else datetime.now().strftime("%H%M")

        task_doc = build_task_doc(
            current_user={
                "id": user_id,
                "username": "system" if user_id == "system" else "admin",
            },
            task_type="market_analysis",
            priority=10,
            symbol="MARKET",
            stock_name="大盘指数",
            params={
                "date": today_str,
                "job_id": job_id,
                "analysis_type": analysis_type,
                "time_slot": time_slot,
            },
            source="scheduler",
        )
        
        result = tasks_col.insert_one(task_doc)
        log.info(f"[Market Analysis] Scheduled task {result.inserted_id} for {today_str} slot={time_slot} (type: {analysis_type})")
        
    except Exception as e:
        log.error(f"[Market Analysis] Scheduling failed: {e}", exc_info=True)


def generate_sector_concept_analysis_task(job_id: str):
    """Schedule daily DC/THS sector concept analysis after the close.

    The cache read by the MCP ``sector_latest`` tool is produced by this task;
    without a scheduler entry it only refreshes when someone hits the manual
    ``/sector-concept/analyze`` endpoint.
    """
    from db import get_db_collections
    from services.analysis_tasks import build_task_doc

    try:
        collections = get_db_collections()
        tasks_col = collections["analysis_tasks"]
        users_coll = collections["users"]

        today_str = datetime.now().strftime("%Y%m%d")
        source = "ths" if job_id.endswith("_ths") else "dc"
        admin_user = users_coll.find_one({"username": "admin", "is_admin": True})
        user_id = str(admin_user["_id"]) if admin_user else "system"

        existing = tasks_col.find_one({
            "type": "sector_concept_analysis",
            "params.date": today_str,
            "params.source": source,
            "status": {"$in": ["pending", "processing"]},
        })
        if existing:
            log.info(
                "[Sector Concept] Task '%s' already pending for %s, skipping.",
                job_id,
                today_str,
            )
            return

        task_doc = build_task_doc(
            current_user={
                "id": user_id,
                "username": "system" if user_id == "system" else "admin",
            },
            task_type="sector_concept_analysis",
            priority=20,
            params={"date": today_str, "source": source},
            source="scheduler",
        )
        result = tasks_col.insert_one(task_doc)
        log.info(
            "[Sector Concept] Scheduled task %s for %s source=%s",
            result.inserted_id,
            today_str,
            source,
        )
    except Exception as e:
        log.error("[Sector Concept] Scheduling failed: %s", e, exc_info=True)



def hot_topic_tree_intraday_task(job_id: str = None):
    """热点题材树 —— 盘中快照（每 15 分钟，仅交易时段）。

    同时落两份**互相隔离**的口径：
    - ``concept_intraday``：东财行业 → 东财概念（严格归因校验）；
    - ``intraday``：申万一级 → 申万二级（真实成分归属，独立行业图）。
    只读 quant_data 本地集合，无外部调用。
    """
    try:
        from db import get_data_db
        from services.trading_calendar import is_sse_open_day

        now = datetime.now()
        minutes = now.hour * 60 + now.minute
        in_morning = (9 * 60 + 35) <= minutes <= (11 * 60 + 30)
        in_afternoon = (13 * 60 + 5) <= minutes <= (15 * 60 + 5)
        if not (in_morning or in_afternoon):
            return

        trade_date = now.strftime("%Y%m%d")
        if not is_sse_open_day(get_data_db()["trade_calendar"], trade_date):
            return

        from services.hot_topic_tree import (
            build_concept_intraday_tree,
            build_sw_tree,
            save_tree,
        )

        concept_tree = build_concept_intraday_tree(trade_date)
        if concept_tree:
            save_tree(concept_tree)
        else:
            log.info("[HotTopicTree] 概念盘中快照跳过：%s 暂无概念快照", trade_date)

        sw_tree = build_sw_tree(trade_date, eod=False)
        if sw_tree:
            save_tree(sw_tree)
        else:
            log.info("[HotTopicTree] 行业盘中快照跳过：%s 暂无涨停/申万归属", trade_date)
    except Exception as e:
        log.error("[HotTopicTree] 盘中快照失败: %s", e, exc_info=True)


def hot_topic_tree_eod_task(job_id: str = None):
    """热点题材树 —— 收盘定稿（东财概念 + 申万行业两张独立图）。

    Tushare 的概念板块/资金流在收盘后约 15:30 才发布，16:20 跑一次；
    概念数据未到时登记一个 15 分钟后的单次重试，不阻塞调度线程。
    申万行业图只读本地数据，先落库，不随概念重试重复等待。
    """
    try:
        from db import get_data_db
        from services.trading_calendar import is_sse_open_day

        now = datetime.now()
        trade_date = now.strftime("%Y%m%d")
        if not is_sse_open_day(get_data_db()["trade_calendar"], trade_date):
            return

        from services.hot_topic_tree import build_eod_tree, build_sw_tree, save_tree

        sw_tree = build_sw_tree(trade_date, eod=True)
        if sw_tree:
            save_tree(sw_tree)

        tree = build_eod_tree(trade_date)
        if tree:
            save_tree(tree)
            return

        log.warning("[HotTopicTree] %s 收盘数据尚未发布，登记 15 分钟后重试", trade_date)
        run_at = datetime.now() + timedelta(minutes=15)
        scheduler.add_job(
            hot_topic_tree_eod_task,
            trigger="date",
            run_date=run_at,
            id="hot_topic_tree_eod_retry",
            name="热点题材树收盘定稿重试",
            replace_existing=True,
        )
    except Exception as e:
        log.error("[HotTopicTree] 收盘定稿失败: %s", e, exc_info=True)


def concept_follow_prediction_task(job_id: str = None):
    """概念跟涨 T+1 预测（15:20）：基于收盘前的概念盘中热度树生成全成员候选池。

    预测在 T 日盘后冻结，只依赖 T 日及之前的数据；T+1 验证由
    ``concept_follow_validation_task`` 在 EOD 行情落库后执行。
    """
    job_id = job_id or "concept_follow_prediction"
    if not _acquire_scheduler_job_lock(job_id, ttl_seconds=900):
        log.info("[ConceptFollow] another scheduler instance owns prediction lock, skip")
        return
    try:
        from services.concept_follow import run_daily_prediction

        result = run_daily_prediction()
        log.info("[ConceptFollow] 预测完成: %s", result)
    except Exception as e:
        log.error("[ConceptFollow] 预测失败: %s", e, exc_info=True)
    finally:
        _release_scheduler_job_lock(job_id)


def concept_follow_validation_task(job_id: str = None):
    """概念跟涨 T+1 验证（20:30）：扫描未验证预测，T+1 EOD 行情就绪后结算。"""
    job_id = job_id or "concept_follow_validation"
    if not _acquire_scheduler_job_lock(job_id, ttl_seconds=900):
        log.info("[ConceptFollow] another scheduler instance owns validation lock, skip")
        return
    try:
        from services.concept_follow import run_pending_validations

        result = run_pending_validations()
        log.info("[ConceptFollow] 验证完成: %s", result)
    except Exception as e:
        log.error("[ConceptFollow] 验证失败: %s", e, exc_info=True)
    finally:
        _release_scheduler_job_lock(job_id)


def theme_registry_sync_task(job_id: str = None):
    """题材台账同步（16:45）：把题材树日度观测写入 finance.theme_observations /
    theme_registry，供跨日时间线、阶段标签与后续研究使用。

    幂等；回看最近 5 个交易日；只读本地快照，不调用 Tushare。
    """
    try:
        from services.theme_timeline import sync_all

        result = sync_all(max_days=5)
        log.info("[ThemeRegistry] 同步完成: %s", result)
    except Exception as e:
        log.error("[ThemeRegistry] 同步失败: %s", e, exc_info=True)


def generate_global_analysis_task(job_id: str):
    """Schedule Global Market Analysis task (Runs at 08:30 AM)."""
    from db import get_data_db, get_db_collections
    from services.analysis_tasks import build_task_doc

    try:
        today_ymd = datetime.now().strftime('%Y%m%d')
        if not is_sse_open_day(get_data_db()["trade_calendar"], today_ymd):
            log.info(f"[Global Analysis] {today_ymd} is not an SSE trading day, skipping.")
            return

        collections = get_db_collections()
        tasks_col = collections["analysis_tasks"]
        users_coll = collections["users"]
        
        today_str = datetime.now().strftime('%Y-%m-%d')
        admin_user = users_coll.find_one({"username": "admin", "is_admin": True})
        user_id = str(admin_user["_id"]) if admin_user else "system"
            
        existing = tasks_col.find_one({
            "type": "global_analysis",
            "params.date": today_str,
            "params.job_id": job_id,
            "status": {"$in": ["pending", "processing"]}
        })
        
        if existing:
            log.info(f"[Global Analysis] Task '{job_id}' already pending for {today_str}, skipping.")
            return
            
        task_doc = build_task_doc(
            current_user={
                "id": user_id,
                "username": "system" if user_id == "system" else "admin",
            },
            task_type="global_analysis",
            priority=15,
            symbol="GLOBAL",
            stock_name="全球市场联动",
            params={
                "date": today_str,
                "job_id": job_id,
            },
            source="scheduler",
        )
        
        result = tasks_col.insert_one(task_doc)
        log.info(f"[Global Analysis] Scheduled task {result.inserted_id} for {today_str}")
        
    except Exception as e:
        log.error(f"[Global Analysis] Scheduling failed: {e}", exc_info=True)


def generate_iv_analysis_task(job_id: str):
    """Schedule daily IV analysis (Runs at 15:10 after A-share close)."""
    from db import get_data_db, get_db_collections
    from services.analysis_tasks import build_task_doc

    try:
        today_ymd = datetime.now().strftime('%Y%m%d')
        if not is_sse_open_day(get_data_db()["trade_calendar"], today_ymd):
            log.info(f"[IV Analysis] {today_ymd} is not an SSE trading day, skipping.")
            return

        collections = get_db_collections()
        tasks_col = collections["analysis_tasks"]
        users_coll = collections["users"]

        admin_user = users_coll.find_one({"username": "admin", "is_admin": True})
        user_id = str(admin_user["_id"]) if admin_user else "system"

        existing = tasks_col.find_one({
            "type": "iv_analysis",
            "params.date": today_ymd,
            "params.job_id": job_id,
            "status": {"$in": ["pending", "processing"]}
        })
        if existing:
            log.info(f"[IV Analysis] Task '{job_id}' already pending for {today_ymd}, skipping.")
            return

        task_doc = build_task_doc(
            current_user={
                "id": user_id,
                "username": "system" if user_id == "system" else "admin",
            },
            task_type="iv_analysis",
            priority=3,
            params={
                "date": today_ymd,
                "with_llm": True,
                "job_id": job_id,
            },
            source="scheduler",
        )
        result = tasks_col.insert_one(task_doc)
        log.info(f"[IV Analysis] Scheduled task {result.inserted_id} for {today_ymd}")

    except Exception as e:
        log.error(f"[IV Analysis] Scheduling failed: {e}", exc_info=True)


def strategy_lab_loop_tick_task():
    """Advance Strategy Lab auto-iteration loops (batch → review → rerun)."""
    from services.strategy_lab_loop import advance_all_running_loops

    try:
        count = advance_all_running_loops()
        if count:
            log.info("[StrategyLabLoop] advanced %s loop(s)", count)
    except Exception as exc:
        log.error("[StrategyLabLoop] tick failed: %s", exc, exc_info=True)


def theme_lag_validation_subscription_scan_task(job_id: str):
    """按订阅扫描 theme_lag_candidate_validation，写入 notifications；邮件见用户通知设置。"""
    from services.theme_lag_validation_subscription_task import run_theme_lag_validation_subscription_scan

    run_theme_lag_validation_subscription_scan(job_id)


def market_insight_focus_review_task():
    """Run post-market validation for Fire Eye focus items."""
    from services.market_insight_engine import review_market_insight_focus

    job_id = "market_insight_focus_review_1530"
    if not _acquire_scheduler_job_lock(job_id):
        log.info("[Market Insight Review] Another scheduler instance owns the lock, skipping.")
        return
    try:
        result = review_market_insight_focus(horizon_minutes=60)
        log.info(
            "[Market Insight Review] Reviewed %s focus items for %s",
            result.get("written", 0),
            result.get("trade_date"),
        )
    except Exception as e:
        log.error(f"[Market Insight Review] Scheduling failed: {e}", exc_info=True)
    finally:
        _release_scheduler_job_lock(job_id)


def market_insight_expectancy_task():
    """Update multi-day forward-return expectancy for Fire Eye events."""
    from services.market_insight_expectancy import build_market_insight_expectancy

    job_id = "market_insight_expectancy_2030"
    if not _acquire_scheduler_job_lock(job_id):
        log.info("[Market Insight Expectancy] Another scheduler instance owns the lock, skipping.")
        return
    try:
        start_date = (datetime.now() - timedelta(days=20)).strftime("%Y%m%d")
        result = build_market_insight_expectancy(start_date=start_date, apply=True)
        log.info(
            "[Market Insight Expectancy] episodes=%s computed=%s expectancy=%s",
            result.get("episodes", 0),
            result.get("computed", 0),
            result.get("expectancy_count", 0),
        )
    except Exception as e:
        log.error(f"[Market Insight Expectancy] failed: {e}", exc_info=True)
    finally:
        _release_scheduler_job_lock(job_id)


def stock_rise_expectancy_task():
    """Rebuild conditional 1-5 day expectancy for risen stocks."""
    from services.stock_rise_expectancy import build_stock_rise_expectancy

    job_id = "stock_rise_expectancy_2040"
    if not _acquire_scheduler_job_lock(job_id):
        log.info("[Stock Rise Expectancy] Another scheduler instance owns the lock, skipping.")
        return
    try:
        result = build_stock_rise_expectancy(apply=True)
        log.info(
            "[Stock Rise Expectancy] rows=%s cells=%s written=%s",
            result.get("rows", 0),
            result.get("cells", 0),
            result.get("written", 0),
        )
    except Exception as e:
        log.error(f"[Stock Rise Expectancy] failed: {e}", exc_info=True)
    finally:
        _release_scheduler_job_lock(job_id)


def t0_signal_evaluation_task():
    """盘后评估 T+0 信号（5/15/30/60m、close、t1_open/t1_max，幂等 upsert）。

    回看最近 N 个有信号的交易日：次日运行时重算前一天可以补上 t1 字段，
    也顺带为 Phase 1 验收（15m/30m win_rate）积累历史基线（评审 P0-0b）。
    """
    from db import get_db_collections
    from services.intraday_t0_signals import (
        compact_trade_date,
        evaluate_signals_for_user,
        iter_users_with_intraday_positions,
    )

    lookback_dates = 10
    job_id = "t0_signal_evaluation"
    if not _acquire_scheduler_job_lock(job_id, ttl_seconds=600):
        log.info("[T0Eval] Another scheduler instance owns the lock, skipping.")
        return
    try:
        today = compact_trade_date()
        dates = sorted(
            {
                str(d)
                for d in get_db_collections()["intraday_t0_signals"].distinct("trade_date")
                if str(d) <= today
            }
        )[-lookback_dates:]
        users = list(iter_users_with_intraday_positions())
        written = 0
        for user_id in users:
            for td in dates:
                written += evaluate_signals_for_user(user_id, td).get("evaluations_written", 0)
        log.info("[T0Eval] users=%s dates=%s evaluations_written=%s", len(users), dates, written)
    except Exception as exc:
        log.error("[T0Eval] failed: %s", exc, exc_info=True)
    finally:
        _release_scheduler_job_lock(job_id)


def equity_snapshot_eod_task(account_only_if_absent: bool = False):
    """Persist account-level and live plan-level EOD equity snapshots.

    ``account_only_if_absent`` keeps these later runs from overwriting the
    close-time account row: the broker sweeps idle cash into overnight reverse
    repo around 20:40-20:50 (measured 2026-11-26), and that balance is not
    visible to QMT at all, so a post-sweep reading understates equity by the
    swept amount.
    """
    from db import get_data_db, get_db_collections, get_trading_db_collections
    from services.live_equity import ensure_live_equity_indexes, snapshot_account_equity, snapshot_live_plan_equity
    from services.portfolio_live_snapshot import ensure_live_snapshot_indexes, rebuild_all_live_snapshots

    job_id = "equity_snapshot_eod"
    if not _acquire_scheduler_job_lock(job_id):
        log.info("[EquitySnapshot] Another scheduler instance owns the lock, skipping.")
        return
    try:
        finance_collections = get_db_collections()
        trading_collections = get_trading_db_collections()
        data_collections = get_data_db()
        ensure_live_equity_indexes(finance_collections, trading_collections)
        ensure_live_snapshot_indexes(trading_collections, finance_collections)
        account_result = snapshot_account_equity(
            finance_collections, data_collections, only_if_absent=account_only_if_absent
        )
        plan_result = snapshot_live_plan_equity(trading_collections, finance_collections, data_collections)
        snapshot_result = rebuild_all_live_snapshots(trading_collections, finance_collections)
        log.info(
            "[EquitySnapshot] account=%s live_plan=%s lineage_snapshots=%s",
            account_result,
            plan_result,
            snapshot_result,
        )
    except Exception as exc:
        log.error("[EquitySnapshot] failed: %s", exc, exc_info=True)
    finally:
        _release_scheduler_job_lock(job_id)


def equity_snapshot_close_task():
    """Persist the account equity point right after the close.

    This is the authoritative account row for the day: it runs before the
    broker's overnight reverse-repo sweep, while cash is still visible.  The
    16:00 and 21:30 runs only fill a gap if this one missed.
    """
    from db import get_data_db, get_db_collections, get_trading_db_collections
    from services.live_equity import ensure_live_equity_indexes, snapshot_account_equity

    job_id = "equity_snapshot_close"
    if not _acquire_scheduler_job_lock(job_id):
        log.info("[EquitySnapshotClose] Another scheduler instance owns the lock, skipping.")
        return
    try:
        finance_collections = get_db_collections()
        trading_collections = get_trading_db_collections()
        data_collections = get_data_db()
        ensure_live_equity_indexes(finance_collections, trading_collections)
        account_result = snapshot_account_equity(finance_collections, data_collections)
        log.info("[EquitySnapshotClose] account=%s", account_result)
    except Exception as exc:
        log.error("[EquitySnapshotClose] failed: %s", exc, exc_info=True)
    finally:
        _release_scheduler_job_lock(job_id)


def live_snapshot_intraday_task():
    """Refresh materialized live lineage snapshots during market hours."""
    from db import get_db_collections, get_trading_db_collections
    from services.portfolio_live_snapshot import ensure_live_snapshot_indexes, rebuild_all_live_snapshots

    job_id = "live_snapshot_intraday"
    if not _acquire_scheduler_job_lock(job_id):
        log.info("[LiveSnapshot] Another scheduler instance owns the lock, skipping.")
        return
    try:
        finance_collections = get_db_collections()
        trading_collections = get_trading_db_collections()
        ensure_live_snapshot_indexes(trading_collections, finance_collections)
        result = rebuild_all_live_snapshots(trading_collections, finance_collections)
        log.info("[LiveSnapshot] intraday rebuild=%s", result)
    except Exception as exc:
        log.error("[LiveSnapshot] intraday failed: %s", exc, exc_info=True)
    finally:
        _release_scheduler_job_lock(job_id)


def live_snapshot_reconcile_task():
    """Reconcile materialized live snapshots against broker-synced positions."""
    from db import get_db_collections, get_trading_db_collections
    from services.portfolio_live_snapshot import reconcile_live_snapshots_with_broker_positions

    job_id = "live_snapshot_reconcile_intraday"
    if not _acquire_scheduler_job_lock(job_id):
        log.info("[LiveSnapshotReconcile] Another scheduler instance owns the lock, skipping.")
        return
    try:
        finance_collections = get_db_collections()
        trading_collections = get_trading_db_collections()
        result = reconcile_live_snapshots_with_broker_positions(
            trading_collections,
            finance_collections,
        )
        log.info("[LiveSnapshotReconcile] result=%s", result)
    except Exception as exc:
        log.error("[LiveSnapshotReconcile] failed: %s", exc, exc_info=True)
    finally:
        _release_scheduler_job_lock(job_id)


def live_snapshot_execution_backfill_task():
    """Rebuild stale live snapshots after direct-Mongo terminal executions."""
    from db import get_db_collections, get_trading_db_collections
    from services.portfolio_live_snapshot import rebuild_snapshots_for_recent_terminal_executions

    job_id = "live_snapshot_execution_backfill"
    if not _acquire_scheduler_job_lock(job_id, ttl_seconds=120):
        log.info("[LiveSnapshotExecutionBackfill] Another scheduler instance owns the lock, skipping.")
        return
    try:
        finance_collections = get_db_collections()
        trading_collections = get_trading_db_collections()
        result = rebuild_snapshots_for_recent_terminal_executions(
            trading_collections,
            finance_collections,
            lookback_seconds=900,
            limit=200,
        )
        if result.get("rebuilt") or result.get("errors"):
            log.info("[LiveSnapshotExecutionBackfill] result=%s", result)
    except Exception as exc:
        log.error("[LiveSnapshotExecutionBackfill] failed: %s", exc, exc_info=True)
    finally:
        _release_scheduler_job_lock(job_id)


def trade_fill_notify_task():
    """Push a DingTalk message for each newly filled strategy signal.

    A watermark stored on this job's ``schedule_config`` row bounds the scan,
    so historical fills are never replayed: the first run only records the
    watermark. ``notified_at`` on the signal makes the send idempotent — it is
    stamped only after the webhook accepts the message, so a failure retries
    on the next tick.
    """
    from db import get_db_collections
    from services.event_notifications import notify_trade_execution
    from services.ops_notify import send_ops_alert

    job_id = "trade_fill_notify"
    if not _acquire_scheduler_job_lock(job_id, ttl_seconds=120):
        return
    try:
        collections = get_db_collections()
        config_coll = collections.get("schedule_config")
        signals = collections["trade_signals"]

        state = {}
        if config_coll is not None:
            state = config_coll.find_one({"job_id": job_id}) or {}
        watermark = float(state.get("last_fill_ts") or 0.0)
        if watermark <= 0:
            if config_coll is not None:
                config_coll.update_one(
                    {"job_id": job_id},
                    {"$set": {"last_fill_ts": time.time()}},
                    upsert=True,
                )
            log.info("[FillNotify] watermark initialised; historical fills are not replayed.")
            return

        pending = list(
            signals.find(
                {
                    "status": "filled",
                    "notified_at": {"$exists": False},
                    "updated_at": {"$gte": watermark},
                },
                {
                    "user_id": 1,
                    "name": 1,
                    "mode": 1,
                    "symbol": 1,
                    "action": 1,
                    "size": 1,
                    "filled_qty": 1,
                    "avg_price": 1,
                    "price": 1,
                    "strategy": 1,
                    "account_id": 1,
                    "order_id": 1,
                    "updated_at": 1,
                    "created_at": 1,
                },
            )
            .sort("updated_at", 1)
            .limit(20)
        )

        for doc in pending:
            try:
                user_result = notify_trade_execution(collections, doc)
                if user_result.get("notified"):
                    log.info(
                        "[FillNotify] user notified %s",
                        doc.get("order_id"),
                    )
            except Exception as notify_exc:  # noqa: BLE001 - DingTalk still runs
                log.error(
                    "[FillNotify] user notification failed: %s",
                    notify_exc,
                    exc_info=True,
                )
            price = doc.get("avg_price") or doc.get("price")
            size = int(doc.get("filled_qty") or doc.get("size") or 0)
            amount = float(price) * size if price else 0.0
            ts = doc.get("updated_at") or doc.get("created_at") or time.time()
            when = datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")
            lines = [
                "**%s**  %s %s @ %s" % (
                    doc.get("symbol"),
                    str(doc.get("action") or "").upper(),
                    size,
                    price,
                ),
                "",
                "- 成交金额: ¥%s" % format(amount, ",.0f"),
                "- 策略: %s" % (doc.get("strategy") or "-"),
                "- 账户: %s" % (doc.get("account_id") or "-"),
                "- order_id: %s" % (doc.get("order_id") or "-"),
                "- 时间: %s" % when,
            ]
            if not send_ops_alert("策略成交", lines):
                log.warning(
                    "[FillNotify] send failed for %s; will retry next tick",
                    doc.get("order_id"),
                )
                break

            signals.update_one(
                {"_id": doc["_id"], "notified_at": {"$exists": False}},
                {"$set": {"notified_at": time.time()}},
            )
            if config_coll is not None:
                config_coll.update_one(
                    {"job_id": job_id},
                    {"$max": {"last_fill_ts": float(ts)}},
                    upsert=True,
                )
            log.info("[FillNotify] sent %s", doc.get("order_id"))
    except Exception as exc:
        log.error("[FillNotify] failed: %s", exc, exc_info=True)
    finally:
        _release_scheduler_job_lock(job_id)


def _national_team_bar_fresh(as_of: str, hm: str) -> bool:
    """True when *as_of* is within 10 minutes of the expected latest 1m bar."""
    def minutes(value: str) -> int:
        return int(value[:2]) * 60 + int(value[2:4])

    try:
        expected = min(minutes(hm), 11 * 60 + 30) if hm < "1300" else minutes(hm)
        return expected - minutes(as_of) <= 10
    except (TypeError, ValueError):
        return False


def national_team_alert_task():
    """Push national-team ETF level upgrades to DingTalk.

    Runs every 5 minutes on weekdays.  The task starts at 09:45: the opening
    auction baseline is too small, and a 40-day replay showed 4 false
    "suspect" verdicts at 09:35/09:40 vs 1 at 09:45.  It also skips the lunch
    break and the 15:00-15:05 window (waiting for the closing bar); from 15:05
    it becomes the close-confirmation run.  Stale data is ignored so a broken
    minute bridge cannot replay yesterday's verdict as today's alert.
    """
    from db import data_db, db
    from services.etf_national_team import compute_snapshot
    from services.national_team_alert import evaluate_snapshot

    job_id = "national_team_alert"
    if not _acquire_scheduler_job_lock(job_id, ttl_seconds=240):
        return
    try:
        now = datetime.now()
        if now.weekday() >= 5:
            return
        hm = now.strftime("%H%M")
        if hm < "0945":
            return
        if "1130" < hm < "1300":
            return
        if "1500" <= hm < "1505":
            return
        if hm > "1555":
            return
        close = hm >= "1505"

        try:
            snapshot = compute_snapshot(data_db)
        except ValueError as exc:
            log.info("[NationalTeamAlert] snapshot unavailable: %s", exc)
            return

        today = now.strftime("%Y%m%d")
        if str(snapshot.get("trade_date")) != today:
            log.info(
                "[NationalTeamAlert] latest trade_date %s != today %s; skip",
                snapshot.get("trade_date"),
                today,
            )
            return

        as_of = str(snapshot.get("as_of") or "")
        if close:
            # Prefer the 15:00 bar (closing auction included).  If it never
            # arrives, accept >=14:55 after 15:15 rather than skipping the
            # whole close confirmation.
            if as_of < "1500" and not (hm >= "1515" and as_of >= "1455"):
                log.info("[NationalTeamAlert] close bars not ready (as_of=%s)", as_of)
                return
        elif not _national_team_bar_fresh(as_of, hm):
            log.info(
                "[NationalTeamAlert] stale bars (as_of=%s now=%s); skip", as_of, hm
            )
            return

        result = evaluate_snapshot(
            snapshot,
            db["national_team_alert_state"],
            close=close,
        )
        if result.get("sent"):
            try:
                from db import get_db_collections
                from services.event_notifications import notify_national_team_signal

                notify_result = notify_national_team_signal(
                    get_db_collections(), snapshot, close=close
                )
                log.info("[NationalTeamAlert] user notifications: %s", notify_result)
            except Exception as notify_exc:  # noqa: BLE001 - DingTalk already sent
                log.error(
                    "[NationalTeamAlert] user notification failed: %s",
                    notify_exc,
                    exc_info=True,
                )
    except Exception as exc:
        log.error("[NationalTeamAlert] failed: %s", exc, exc_info=True)
    finally:
        _release_scheduler_job_lock(job_id)


def market_stress_alert_task():
    """Push intraday market-stress L2+ alerts to DingTalk.

    Runs every minute during the session.  The detector is deterministic and
    cheap (no LLM); it only decides *when* the market deserves attention.
    Attribution is a separate Phase 2 task.
    """
    from db import data_db, db, realtime_db
    from services.market_stress_alert import compute_snapshot, evaluate_snapshot

    job_id = "market_stress_alert"
    if not _acquire_scheduler_job_lock(job_id, ttl_seconds=120):
        return
    try:
        now = datetime.now()
        if now.weekday() >= 5:
            return
        hm = now.strftime("%H%M")
        # 09:45 avoids the opening-auction noise; 15:00 is the last snapshot.
        if hm < "0945" or hm > "1500":
            return
        if "1130" < hm < "1300":
            return

        snapshot = compute_snapshot(data_db, realtime_db, now=now)
        if snapshot.get("stale"):
            log.info("[MarketStressAlert] skipped: %s", snapshot.get("reason"))
            return
        result = evaluate_snapshot(
            snapshot,
            db["market_stress_alert_state"],
            now=now,
        )
        log.info("[MarketStressAlert] %s", result)
        if result.get("sent"):
            try:
                from db import get_db_collections
                from services.event_notifications import notify_market_stress

                notify_result = notify_market_stress(
                    get_db_collections(), snapshot
                )
                log.info(
                    "[MarketStressAlert] user notifications: %s", notify_result
                )
            except Exception as notify_exc:  # noqa: BLE001 - DingTalk already sent
                log.error(
                    "[MarketStressAlert] user notification failed: %s",
                    notify_exc,
                    exc_info=True,
                )
    except Exception as exc:  # noqa: BLE001 - never kill the scheduler thread
        log.error("[MarketStressAlert] failed: %s", exc, exc_info=True)
    finally:
        _release_scheduler_job_lock(job_id)


def watchlist_mover_alert_task():
    """Push watchlist intraday movers to users' mobile notification center."""
    from db import data_db, db, get_db_collections, realtime_db
    from services.event_notifications import (
        WATCHLIST_ALERT_STATE,
        scan_watchlist_movers,
    )

    job_id = "watchlist_mover_alert"
    if not _acquire_scheduler_job_lock(job_id, ttl_seconds=120):
        return
    try:
        now = datetime.now()
        if now.weekday() >= 5:
            return
        result = scan_watchlist_movers(
            get_db_collections(),
            data_db,
            realtime_db,
            db[WATCHLIST_ALERT_STATE],
            now=now,
        )
        if result.get("notified") or result.get("skipped") != "outside_session":
            log.info("[WatchlistMover] %s", result)
    except Exception as exc:  # noqa: BLE001 - never kill the scheduler thread
        log.error("[WatchlistMover] failed: %s", exc, exc_info=True)
    finally:
        _release_scheduler_job_lock(job_id)


def portfolio_risk_alert_task():
    """Push holdings unrealized-loss threshold alerts to users."""
    from db import data_db, db, get_db_collections
    from services.event_notifications import (
        PORTFOLIO_RISK_ALERT_STATE,
        scan_portfolio_risks,
    )

    job_id = "portfolio_risk_alert"
    if not _acquire_scheduler_job_lock(job_id, ttl_seconds=240):
        return
    try:
        now = datetime.now()
        if now.weekday() >= 5:
            return
        result = scan_portfolio_risks(
            get_db_collections(),
            db[PORTFOLIO_RISK_ALERT_STATE],
            data_db=data_db,
            now=now,
        )
        if result.get("notified") or result.get("skipped") != "outside_session":
            log.info("[PortfolioRisk] %s", result)
    except Exception as exc:  # noqa: BLE001 - never kill the scheduler thread
        log.error("[PortfolioRisk] failed: %s", exc, exc_info=True)
    finally:
        _release_scheduler_job_lock(job_id)


def daily_report_push_task():
    """Send the daily close report to users whose configured time arrived."""
    from db import analyzer_db, data_db, db, get_db_collections
    from services.event_notifications import DAILY_REPORT_STATE, send_daily_reports

    job_id = "daily_report_push"
    if not _acquire_scheduler_job_lock(job_id, ttl_seconds=240):
        return
    try:
        now = datetime.now()
        if now.weekday() >= 5:
            return
        result = send_daily_reports(
            get_db_collections(),
            data_db,
            analyzer_db,
            db[DAILY_REPORT_STATE],
            now=now,
        )
        if result.get("sent") or result.get("skipped") not in (None, "outside_window"):
            log.info("[DailyReportPush] %s", result)
    except Exception as exc:  # noqa: BLE001 - never kill the scheduler thread
        log.error("[DailyReportPush] failed: %s", exc, exc_info=True)
    finally:
        _release_scheduler_job_lock(job_id)


def market_event_reminder_task():
    """Remind users 30 minutes before ★4+ scheduled market events."""
    from db import get_data_db, get_db_collections
    from services.event_notifications import scan_market_event_reminders

    job_id = "market_event_reminder"
    if not _acquire_scheduler_job_lock(job_id, ttl_seconds=120):
        return
    try:
        now = datetime.now().astimezone()
        result = scan_market_event_reminders(
            get_db_collections(), get_data_db(), now=now
        )
        if result.get("notified"):
            log.info("[MarketEventReminder] %s", result)
    except Exception as exc:  # noqa: BLE001 - never kill the scheduler thread
        log.error("[MarketEventReminder] failed: %s", exc, exc_info=True)
    finally:
        _release_scheduler_job_lock(job_id)


def hot_stock_poll_task(source: str):
    """热股分析任务 - 基于最新 THS / DC 热榜数据检查并提交分析。"""
    from db import get_db_collections, get_analyzer_db
    from services.analysis_tasks import build_task_doc

    try:
        collections = get_db_collections()
        tasks_col = collections["analysis_tasks"]
        analysis_col = get_analyzer_db()["hot_stock_analysis"]

        # Check already running task for this source
        existing = tasks_col.find_one({
            "type": "hot_stock_analysis",
            "params.source": source,
            "status": {"$in": ["pending", "processing"]},
        })
        if existing:
            log.info(f"[HotStock Poll] {source.upper()} task already in queue, skipping.")
            return

        # Get last known rank_time from analysis history
        last_doc = analysis_col.find_one({"source": source}, sort=[("created_at", -1)])
        last_rank_time = last_doc.get("rank_time") if last_doc else None

        task_doc = build_task_doc(
            current_user={"id": "system", "username": "system"},
            task_type="hot_stock_analysis",
            priority=20,
            params={
                "source": source,
                "last_rank_time": last_rank_time,
            },
            source="scheduler",
        )
        result = tasks_col.insert_one(task_doc)
        log.info(f"[HotStock Poll] {source.upper()} task submitted ({result.inserted_id}), last_rank_time={last_rank_time}")

    except Exception as e:
        log.error(f"[HotStock Poll] {source.upper()} scheduling failed: {e}", exc_info=True)


def live_plan_auto_publish_task():
    """Approve-and-publish live rebalance plans on opted-in lineages.

    Runs every five minutes in the 08:30-09:15 CN pre-open window. The service dry-runs
    first and only confirms clean plans; blockers and cutoff-overruns are
    pushed to DingTalk instead of forcing orders. The scheduler's Mongo lease
    plus a per-plan claim keep concurrent ticks from publishing twice.
    """
    from db import get_trading_db_collections
    from services.live_plan_auto_publish import run_auto_publish

    job_id = "live_plan_auto_publish"
    if not _acquire_scheduler_job_lock(job_id, ttl_seconds=240):
        return
    try:
        result = run_auto_publish(get_trading_db_collections())
        if result.get("phase") != "outside_window":
            log.info("[LiveAutoPublish] %s", result)
    except Exception as exc:  # noqa: BLE001 - never kill the scheduler thread
        log.error("[LiveAutoPublish] failed: %s", exc, exc_info=True)
    finally:
        _release_scheduler_job_lock(job_id)


def plan_generation_watchdog_task():
    """Alert on auto tasks that failed and never produced a plan for the same day.

    Runs after the 19:30 enqueue has had time to retry; one DingTalk message per
    (lineage, base_date) so a lineage-hash mismatch cannot go unnoticed.
    """
    from db import get_trading_db_collections
    from services.plan_generation_watchdog import run_generation_watchdog

    job_id = "plan_generation_watchdog"
    if not _acquire_scheduler_job_lock(job_id, ttl_seconds=300):
        return
    try:
        result = run_generation_watchdog(get_trading_db_collections())
        log.info("[PlanGenerationWatchdog] %s", {k: v for k, v in result.items() if k != "failures"})
    except Exception as exc:  # noqa: BLE001 - never kill the scheduler thread
        log.error("[PlanGenerationWatchdog] failed: %s", exc, exc_info=True)
    finally:
        _release_scheduler_job_lock(job_id)


def data_catalog_snapshot_task():
    """Refresh the Data Catalog display snapshot (02:30, outside trading hours)."""
    from services.data_catalog_snapshot import run_snapshot

    job_id = "data_catalog_snapshot"
    if not _acquire_scheduler_job_lock(job_id, ttl_seconds=900):
        return
    try:
        result = run_snapshot()
        log.info(
            "[DataCatalog] snapshot: total=%s ok=%s warn=%s error=%s",
            result.get("total"),
            result.get("ok"),
            result.get("warn"),
            result.get("error"),
        )
    except Exception as exc:  # noqa: BLE001 - never kill the scheduler thread
        log.error("[DataCatalog] snapshot failed: %s", exc, exc_info=True)
    finally:
        _release_scheduler_job_lock(job_id)


# Map of configurable tasks to logic（启用/停用请用 Admin 与 DB 中的 is_active，勿在此注释注册项）
TASK_MAP = {
    'market_analysis_1000': generate_market_analysis_task,
    'market_analysis_1130': generate_market_analysis_task,
    'market_analysis_1630': generate_market_analysis_task,
    'global_analysis_0830': generate_global_analysis_task,
    'iv_analysis_1510': generate_iv_analysis_task,
    'sector_concept_analysis_dc': generate_sector_concept_analysis_task,
    'hot_topic_tree_intraday': hot_topic_tree_intraday_task,
    'hot_topic_tree_eod': hot_topic_tree_eod_task,
    'concept_follow_prediction': concept_follow_prediction_task,
    'concept_follow_validation': concept_follow_validation_task,
    'theme_registry_sync': theme_registry_sync_task,
    'hot_stock_poll_ths': lambda: hot_stock_poll_task('ths'),
    'hot_stock_poll_dc': lambda: hot_stock_poll_task('dc'),
    'theme_lag_validation_subscribe_1530': lambda: theme_lag_validation_subscription_scan_task(
        'theme_lag_validation_subscribe_1530'
    ),
    'theme_lag_validation_subscribe_1630': lambda: theme_lag_validation_subscription_scan_task(
        'theme_lag_validation_subscribe_1630'
    ),
    'market_insight_focus_review_1530': market_insight_focus_review_task,
    'market_insight_expectancy_2030': market_insight_expectancy_task,
    'stock_rise_expectancy_2040': stock_rise_expectancy_task,
    'strategy_lab_loop_tick': strategy_lab_loop_tick_task,
    't0_signal_evaluation': t0_signal_evaluation_task,
    'equity_snapshot_close': equity_snapshot_close_task,
    'equity_snapshot_eod': lambda: equity_snapshot_eod_task(account_only_if_absent=True),
    'equity_snapshot_final': lambda: equity_snapshot_eod_task(account_only_if_absent=True),
    'live_snapshot_intraday': live_snapshot_intraday_task,
    'live_snapshot_reconcile_intraday': live_snapshot_reconcile_task,
    'live_snapshot_execution_backfill': live_snapshot_execution_backfill_task,
    'trade_fill_notify': trade_fill_notify_task,
    'national_team_alert': national_team_alert_task,
    'market_stress_alert': market_stress_alert_task,
    'watchlist_mover_alert': watchlist_mover_alert_task,
    'portfolio_risk_alert': portfolio_risk_alert_task,
    'daily_report_push': daily_report_push_task,
    'market_event_reminder': market_event_reminder_task,
    'live_plan_auto_publish': live_plan_auto_publish_task,
    'plan_generation_watchdog': plan_generation_watchdog_task,
    'data_catalog_snapshot': data_catalog_snapshot_task,
}

# Default trigger configurations
DEFAULT_SCHEDULES = {
    'market_analysis_1000': {
        'name': "早盘市场分析 (10:00)",
        'type': "cron",
        'hour': 10,
        'minute': 0,
        'day_of_week': 'mon-fri',
        'is_active': False,  # 默认关闭省 token；可在管理后台开启
    },
    'market_analysis_1130': {
        'name': "午盘市场分析 (11:30)",
        'type': "cron",
        'hour': 11,
        'minute': 30,
        'day_of_week': 'mon-fri'
    },
    'market_analysis_1630': {
        'name': "收盘市场分析 (16:30)",
        'type': "cron",
        'hour': 16,
        'minute': 30,
        'day_of_week': 'mon-fri'
    },
    'global_analysis_0830': {
        'name': "盘前全球市场分析 (08:30)",
        'type': "cron",
        'hour': 8,
        'minute': 30,
        'day_of_week': 'mon-fri'
    },
    'iv_analysis_1510': {
        'name': "A股波动率分析 (15:10)",
        'type': "cron",
        'hour': 15,
        'minute': 10,
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'sector_concept_analysis_dc': {
        'name': "板块/概念 AI 分析 (16:10)",
        'type': "cron",
        'hour': 16,
        'minute': 10,
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'hot_topic_tree_intraday': {
        'name': "热点题材树盘中快照 (每15分钟)",
        'type': "cron",
        'hour': '9-11,13-15',
        'minute': '*/15',
        'is_active': True,
    },
    'hot_topic_tree_eod': {
        'name': "热点题材树收盘定稿 (16:20)",
        'type': "cron",
        'hour': 16,
        'minute': 20,
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'concept_follow_prediction': {
        'name': "概念跟涨 T+1 预测 (15:20)",
        'type': "cron",
        'hour': 15,
        'minute': 20,
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'concept_follow_validation': {
        'name': "概念跟涨 T+1 验证 (20:30)",
        'type': "cron",
        'hour': 20,
        'minute': 30,
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'theme_registry_sync': {
        'name': "题材台账同步 (16:45)",
        'type': "cron",
        'hour': 16,
        'minute': 45,
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'hot_stock_poll_ths': {
        'name': "同花顺热股每日分析 (23:05)",
        'type': "cron",
        'hour': 23,
        'minute': 5,
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'hot_stock_poll_dc': {
        'name': "东方财富热股每日分析 (23:05)",
        'type': "cron",
        'hour': 23,
        'minute': 5,
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'theme_lag_validation_subscribe_1530': {
        'name': "主题补涨验证订阅扫描 (15:30)",
        'type': "cron",
        'hour': 15,
        'minute': 30,
        'day_of_week': 'mon-fri',
        'is_active': False,  # 默认关闭；避免首次落库即跑扫描导致意外通知/邮件，在管理后台再启用
    },
    'theme_lag_validation_subscribe_1630': {
        'name': "主题补涨验证订阅扫描 (16:30)",
        'type': "cron",
        'hour': 16,
        'minute': 30,
        'day_of_week': 'mon-fri',
        'is_active': False,  # 同上
    },
    'market_insight_focus_review_1530': {
        'name': "火眼金睛焦点盘后验证 (15:30)",
        'type': "cron",
        'hour': 15,
        'minute': 30,
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'market_insight_expectancy_2030': {
        'name': "火眼金睛多日 expectancy 更新 (20:30)",
        'type': "cron",
        'hour': 20,
        'minute': 30,
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'stock_rise_expectancy_2040': {
        'name': "个股上涨条件 expectancy 更新 (20:40)",
        'type': "cron",
        'hour': 20,
        'minute': 40,
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'strategy_lab_loop_tick': {
        'name': "Strategy Lab 自动迭代推进",
        'type': "interval",
        'seconds': 45,
        'is_active': True,
    },
    't0_signal_evaluation': {
        'name': "T+0 信号盘后评估 (16:15)",
        'type': "cron",
        'hour': 16,
        'minute': 15,
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'equity_snapshot_close': {
        'name': "实盘资金曲线收盘快照 (15:05, 逆回购扫款前)",
        'type': "cron",
        'hour': 15,
        'minute': 5,
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'equity_snapshot_eod': {
        'name': "实盘资金曲线盘后初值 (16:00)",
        'type': "cron",
        'hour': 16,
        'minute': 0,
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'equity_snapshot_final': {
        'name': "实盘资金曲线收盘终值快照 (21:30)",
        'type': "cron",
        'hour': 21,
        'minute': 30,
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'live_snapshot_intraday': {
        'name': "实盘组合快照盘中刷新 (每10分钟)",
        'type': "cron",
        'hour': '9-15',
        'minute': '*/10',
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'live_snapshot_reconcile_intraday': {
        'name': "实盘组合快照券商持仓对账 (每10分钟)",
        'type': "cron",
        'hour': '9-15',
        'minute': '*/10',
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'live_snapshot_execution_backfill': {
        'name': "实盘成交后快照补偿刷新 (每30秒)",
        'type': "interval",
        'seconds': 30,
        'is_active': True,
    },
    'live_plan_auto_publish': {
        'name': "实盘计划自动发布 (开盘前 08:30-09:15 每5分钟)",
        'type': "cron",
        'hour': '8-9',
        'minute': '*/5',
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'plan_generation_watchdog': {
        'name': "组合计划生成失败告警 (每30分钟)",
        'type': "cron",
        'minute': '*/30',
        'is_active': True,
    },
    'trade_fill_notify': {
        'name': "策略成交通知 (每30秒)",
        'type': "interval",
        'seconds': 30,
        'is_active': True,
    },
    'national_team_alert': {
        'name': "国家队 ETF 信号钉钉提醒 (每5分钟)",
        'type': "cron",
        'hour': '9-15',
        'minute': '*/5',
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'market_stress_alert': {
        'name': "市场异动扫描 (每1分钟)",
        'type': "cron",
        'hour': '9-15',
        'minute': '*',
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'watchlist_mover_alert': {
        'name': "自选异动提醒 (交易时段每1分钟)",
        'type': "cron",
        'hour': '9-15',
        'minute': '*',
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'portfolio_risk_alert': {
        'name': "持仓风险提醒 (交易时段每5分钟)",
        'type': "cron",
        'hour': '9-15',
        'minute': '*/5',
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'daily_report_push': {
        'name': "收盘日报推送 (16-23点每5分钟)",
        'type': "cron",
        'hour': '16-23',
        'minute': '*/5',
        'day_of_week': 'mon-fri',
        'is_active': True,
    },
    'market_event_reminder': {
        'name': "重要事件提前30分钟提醒 (每5分钟)",
        'type': "cron",
        'hour': '0-23',
        'minute': '*/5',
        'is_active': True,
    },
    'data_catalog_snapshot': {
        'name': "数据目录夜间快照 (02:30)",
        'type': "cron",
        'hour': 2,
        'minute': 30,
        'is_active': True,
    },
}

def get_trigger_from_config(config_data):
    """Create an APScheduler trigger from a config dict."""
    config_type = config_data.get('type')
    if config_type == 'interval':
        return IntervalTrigger(seconds=config_data.get('seconds', 60))
    elif config_type == 'cron':
        return CronTrigger(
            hour=config_data.get('hour'),
            minute=config_data.get('minute'),
            day_of_week=config_data.get('day_of_week')
        )
    return None

def sync_job(job_id, config_data):
    """Sync a single job to the scheduler based on config."""
    task_func = TASK_MAP.get(job_id)
    if not task_func:
        # DEFAULT_SCHEDULES 与 TASK_MAP 应保持一致；若仅有配置无执行函数，清掉陈旧 job 并视为已持久化。
        if scheduler.get_job(job_id):
            scheduler.remove_job(job_id)
            log.warning(f"No TASK_MAP entry for {job_id}; removed stale scheduler job if any.")
        return True

    trigger = get_trigger_from_config(config_data)
    if not trigger:
        return False
        
    is_active = config_data.get('is_active', True)
    
    # Remove existing job if it exists to cleanly replace it
    if scheduler.get_job(job_id):
        scheduler.remove_job(job_id)
        
    if is_active:
        import functools
        
        # Pass job_id if the function expects it (by name match)
        if (
            "market_analysis_" in job_id
            or "global_analysis" in job_id
            or "iv_analysis" in job_id
            or "sector_concept_analysis_" in job_id
        ):
            task_callable = functools.partial(task_func, job_id=job_id)
        else:
            task_callable = task_func

        scheduler.add_job(
            task_callable,
            trigger=trigger,
            id=job_id,
            name=config_data.get('name', job_id),
            replace_existing=True
        )
        log.info(f"Loaded schedule task: {job_id} ({config_data.get('name')})")
    else:
        log.info(f"Task disabled: {job_id} ({config_data.get('name')})")
        
    return True

def _migrate_legacy_hot_stock_schedule(job_id: str, db_config: dict, default_config: dict) -> dict:
    """Move old disabled interval hot-stock jobs to the new daily analysis default."""
    legacy_defaults = {
        "hot_stock_poll_ths": {1800, 3600},
        "hot_stock_poll_dc": {1800},
    }
    legacy_seconds_set = legacy_defaults.get(job_id)
    if not legacy_seconds_set:
        return db_config

    is_legacy_default = (
        db_config.get("type") == "interval"
        and int(db_config.get("seconds") or 0) in legacy_seconds_set
        and db_config.get("is_active") is False
    )
    if not is_legacy_default:
        return db_config

    migrated = default_config.copy()
    migrated["job_id"] = job_id
    migrated["updated_at"] = datetime.now()
    return migrated

def apply_schedule_config():
    """Load config from DB and apply to scheduler."""
    from db import get_db_collections
    collections = get_db_collections()
    config_coll = collections.get("schedule_config")
    
    if config_coll is None:
        log.error("Failed to get schedule_config collection")
        return False
        
    # Get all customized configs
    custom_configs = {doc['job_id']: doc for doc in config_coll.find({})}
    
    # Process all default jobs
    for job_id, default_config in DEFAULT_SCHEDULES.items():
        if job_id in custom_configs:
            # Use combined config (db overrides defaults)
            db_config = _migrate_legacy_hot_stock_schedule(
                job_id,
                custom_configs[job_id],
                default_config,
            )
            if db_config is not custom_configs[job_id]:
                config_coll.update_one({"job_id": job_id}, {"$set": db_config})
                log.info("Migrated legacy hot stock schedule: %s", job_id)
            merged_config = {**default_config, **db_config}
            sync_job(job_id, merged_config)
        else:
            # First time: Save default to DB and use it（copy 避免修改模块内 DEFAULT_SCHEDULES）
            row = default_config.copy()
            row["job_id"] = job_id
            row.setdefault("is_active", True)
            row["updated_at"] = datetime.now()
            config_coll.insert_one(row)
            sync_job(job_id, row)

    stale_job_ids = sorted(set(custom_configs) - set(DEFAULT_SCHEDULES))
    if stale_job_ids:
        config_coll.delete_many({"job_id": {"$in": stale_job_ids}})
        for job_id in stale_job_ids:
            if scheduler.get_job(job_id):
                scheduler.remove_job(job_id)
        log.info("Removed stale schedule configs: %s", ", ".join(stale_job_ids))
            
    return True

def start_scheduler():
    """Initialize and start the scheduler with configured jobs."""
    try:
        scheduler.start()
        log.info("APScheduler started successfully. Now applying configurations from database.")
        apply_schedule_config()
    except Exception as e:
        log.error(f"Failed to start APScheduler: {e}")

def stop_scheduler():
    """Graceful shutdown for scheduler."""
    if scheduler.running:
        scheduler.shutdown()
        log.info("APScheduler stopped.")
