import os
from bson import ObjectId
from fastapi import APIRouter, Depends, Query, HTTPException, Body
from typing import List, Optional
from pathlib import Path
from auth import (
    get_current_admin_user,
    log_admin_action,
    create_admin_user,
    revoke_all_refresh_tokens,
)
from db import get_db_collections, get_analyzer_db, get_data_db
from datetime import timedelta, datetime, timezone
from utils.stock_utils import serialize_doc
from services.email_service import email_service
from services.trading_readiness import (
    EXECUTOR_TRANSPORT_SHM,
    EXECUTOR_TRANSPORTS,
    executor_transport,
    mapping_complete as _account_mapping_complete,
)
import time
from models.all_models import (
    BrokerOptionCreate,
    BrokerOptionUpdate,
    TraderExecutorConfig,
    QmtClientCreate,
    QmtClientUpdate,
)



router = APIRouter()
collections = get_db_collections()
users_collection = collections["users"]
user_watchlists_collection = collections["user_watchlists"]
login_logs_collection = collections["login_logs"]
admin_logs_collection = collections["admin_logs"]
analysis_history_collection = get_analyzer_db()["analysis_history"]

BEIJING_TZ = timezone(timedelta(hours=8))


def _to_beijing_iso(dt):
    """将数据库中的UTC时间转换为北京时间ISO字符串。"""
    if not isinstance(dt, datetime):
        return dt
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BEIJING_TZ).isoformat()


def _convert_datetime_fields(doc: dict, fields: List[str]) -> dict:
    """按字段名将文档中的datetime转换为北京时间字符串。"""
    for field in fields:
        if field in doc and isinstance(doc.get(field), datetime):
            doc[field] = _to_beijing_iso(doc[field])
    return doc

@router.get("/users")
def get_all_users(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search: str = Query(""),
    admin_user: dict = Depends(get_current_admin_user)
):
    """管理员获取所有用户列表"""
    try:
        # 记录管理员操作
        log_admin_action(
            admin_user=admin_user,
            action="VIEW_USERS",
            details=f"Page: {page}, Search: {search}"
        )
        
        # 构建查询条件
        query = {}
        if search:
            query = {
                "$or": [
                    {"username": {"$regex": search, "$options": "i"}},
                    {"email": {"$regex": search, "$options": "i"}},
                    {"full_name": {"$regex": search, "$options": "i"}}
                ]
            }
        
        # 计算总数
        total = users_collection.count_documents(query)
        
        # 分页查询
        skip = (page - 1) * page_size
        users_cursor = users_collection.find(
            query,
            {"hashed_password": 0}  # 不返回密码哈希
        ).sort("created_at", -1).skip(skip).limit(page_size)
        
        # 处理用户数据，使用serialize_doc处理ObjectId和datetime
        users = []
        for user in users_cursor:
            user = _convert_datetime_fields(user, ["created_at", "last_login", "approved_at"])
            user_data = serialize_doc(user)
            user_data["id"] = user_data.pop("_id")  # 将_id重命名为id
            users.append(user_data)
        
        return {
            "success": True,
            "data": {
                "users": users,
                "pagination": {
                    "page": page,
                    "page_size": page_size,
                    "total": total,
                    "total_pages": (total + page_size - 1) // page_size
                }
            }
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取用户列表失败: {str(e)}")

@router.get("/users/{user_id}")
def get_user_detail(
    user_id: str,
    admin_user: dict = Depends(get_current_admin_user)
    ):
    """管理员获取用户详细信息"""
    try:
        collections = get_db_collections()
        users_collection = collections["users"]
        user_watchlists_collection = collections["user_watchlists"]
        login_logs_collection = collections["login_logs"]
        # 记录管理员操作
        log_admin_action(
            admin_user=admin_user,
            action="VIEW_USER_DETAIL",
            target_user_id=user_id,
            details=f"View user {user_id} details"
        )
        
        # 查找用户
        user = users_collection.find_one(
            {"_id": ObjectId(user_id)},
            {"hashed_password": 0}
        )
        
        if not user:
            raise HTTPException(status_code=404, detail="用户不存在")
        
        # 使用serialize_doc处理ObjectId和datetime
        user = _convert_datetime_fields(user, ["created_at", "last_login", "approved_at"])
        user_data = serialize_doc(user)
        user_data["id"] = user_data.pop("_id")
        
        # 获取用户的自选股信息
        watchlist_doc = user_watchlists_collection.find_one({"user_id": user_data["id"]})
        watchlist_count = len(watchlist_doc.get("symbols", [])) if watchlist_doc else 0
        
        # 获取用户的最近登录记录
        recent_logins_cursor = login_logs_collection.find(
            {"user_id": user_data["id"]},
            sort=[("login_time", -1)]
        ).limit(5)
        
        recent_logins = []
        for log in recent_logins_cursor:
            log = _convert_datetime_fields(log, ["login_time"])
            recent_logins.append(serialize_doc(log))
        
        return {
            "success": True,
            "data": {
                "user": user_data,
                "statistics": {
                    "watchlist_count": watchlist_count,
                    "recent_logins": recent_logins
                }
            }
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取用户详情失败: {str(e)}")

@router.get("/login-logs")
def get_login_logs(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    user_id: str = Query(""),
    success_only: bool = Query(False),
    admin_user: dict = Depends(get_current_admin_user)
    ):
    """管理员获取登录日志"""
    try:
        collections = get_db_collections()
        login_logs_collection = collections["login_logs"]
        # 记录管理员操作
        log_admin_action(
            admin_user=admin_user,
            action="VIEW_LOGIN_LOGS",
            details=f"Page: {page}, UserID: {user_id}, SuccessOnly: {success_only}"
        )
        
        # 构建查询条件
        query = {}
        if user_id:
            query["user_id"] = user_id
        if success_only:
            query["success"] = True
        
        # 计算总数
        total = login_logs_collection.count_documents(query)
        
        # 分页查询
        skip = (page - 1) * page_size
        logs_cursor = login_logs_collection.find(query).sort("login_time", -1).skip(skip).limit(page_size)
        
        # 处理日志数据，使用serialize_doc处理ObjectId和datetime
        logs = []
        for log in logs_cursor:
            log = _convert_datetime_fields(log, ["login_time"])
            logs.append(serialize_doc(log))
        
        return {
            "success": True,
            "data": {
                "logs": logs,
                "pagination": {
                    "page": page,
                    "page_size": page_size,
                    "total": total,
                    "total_pages": (total + page_size - 1) // page_size
                }
            }
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取登录日志失败: {str(e)}")


@router.get("/users/pending")
def get_pending_users(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    admin_user: dict = Depends(get_current_admin_user)
):
    """管理员获取待审批的用户列表"""
    try:
        # 记录管理员操作
        log_admin_action(
            admin_user=admin_user,
            action="VIEW_PENDING_USERS",
            details=f"Page: {page}"
        )
        
        # 查询待审批的用户
        query = {"approval_status": "pending"}
        
        # 计算总数
        total = users_collection.count_documents(query)
        
        # 分页查询
        skip = (page - 1) * page_size
        users_cursor = users_collection.find(
            query,
            {"hashed_password": 0}  # 不返回密码哈希
        ).sort("created_at", -1).skip(skip).limit(page_size)
        
        # 处理用户数据，使用serialize_doc处理ObjectId和datetime
        users = []
        for user in users_cursor:
            user = _convert_datetime_fields(user, ["created_at", "last_login", "approved_at"])
            user_data = serialize_doc(user)
            user_data["id"] = user_data.pop("_id")  # 将_id重命名为id
            users.append(user_data)
        
        return {
            "success": True,
            "data": {
                "users": users,
                "pagination": {
                    "page": page,
                    "page_size": page_size,
                    "total": total,
                    "total_pages": (total + page_size - 1) // page_size
                }
            }
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取待审批用户列表失败: {str(e)}")


@router.post("/users/{user_id}/approve")
def approve_user(
    user_id: str,
    admin_user: dict = Depends(get_current_admin_user)
):
    """管理员批准用户注册"""
    try:
        # 查找用户
        user = users_collection.find_one({"_id": ObjectId(user_id)})
        
        if not user:
            raise HTTPException(status_code=404, detail="用户不存在")
        
        if user.get("approval_status") == "approved":
            raise HTTPException(status_code=400, detail="用户已经被批准")
        
        # 更新用户状态
        now = datetime.utcnow()
        update_result = users_collection.update_one(
            {"_id": ObjectId(user_id)},
            {
                "$set": {
                    "approval_status": "approved",
                    "approved_by": admin_user["username"],
                    "approved_at": now,
                    "is_active": True  # 激活用户
                }
            }
        )
        
        if update_result.modified_count == 0:
            raise HTTPException(status_code=500, detail="更新用户状态失败")
        
        # 记录管理员操作
        log_admin_action(
            admin_user=admin_user,
            action="APPROVE_USER",
            target_user_id=user_id,
            details=f"Approved user {user.get('username')} ({user.get('email')})"
        )

        # 发送审批通过邮件通知（非阻断，失败不影响审批结果）
        try:
            use_https = os.getenv("USE_HTTPS", "false").lower() == "true"
            public_host = os.getenv("PUBLIC_HOST", "localhost")
            scheme = "https" if use_https else "http"
            login_url = f"{scheme}://{public_host}"
            email_service.send_account_approved_email(
                to_email=user.get("email", ""),
                username=user.get("username", ""),
                login_url=login_url
            )
        except Exception as email_err:
            import logging
            logging.getLogger(__name__).warning(f"审批通知邮件发送失败: {email_err}")

        return {
            "success": True,
            "message": f"已成功批准用户 {user.get('username')}",
            "data": {
                "user_id": user_id,
                "username": user.get("username"),
                "approved_at": now.isoformat()
            }
        }
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"批准用户失败: {str(e)}")


@router.post("/users/{user_id}/reject")
def reject_user(
    user_id: str,
    reason: str = Body("", embed=True),
    admin_user: dict = Depends(get_current_admin_user)
):
    """管理员拒绝用户注册"""
    try:
        # 查找用户
        user = users_collection.find_one({"_id": ObjectId(user_id)})
        
        if not user:
            raise HTTPException(status_code=404, detail="用户不存在")
        
        if user.get("approval_status") == "rejected":
            raise HTTPException(status_code=400, detail="用户已经被拒绝")
        
        # 更新用户状态
        now = datetime.utcnow()
        update_data = {
            "approval_status": "rejected",
            "approved_by": admin_user["username"],
            "approved_at": now,
            "is_active": False  # 保持未激活状态
        }
        
        if reason:
            update_data["rejection_reason"] = reason
        
        update_result = users_collection.update_one(
            {"_id": ObjectId(user_id)},
            {"$set": update_data}
        )
        
        if update_result.modified_count == 0:
            raise HTTPException(status_code=500, detail="更新用户状态失败")

        # 拒绝后撤销其 refresh token
        try:
            revoke_all_refresh_tokens(user_id=user_id)
        except Exception:
            pass

        # 记录管理员操作
        log_admin_action(
            admin_user=admin_user,
            action="REJECT_USER",
            target_user_id=user_id,
            details=f"Rejected user {user.get('username')} ({user.get('email')}). Reason: {reason}"
        )
        
        return {
            "success": True,
            "message": f"已拒绝用户 {user.get('username')}",
            "data": {
                "user_id": user_id,
                "username": user.get("username"),
                "rejected_at": now.isoformat(),
                "reason": reason
            }
        }
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"拒绝用户失败: {str(e)}")


@router.post("/users/notify-never-logged-in")
def notify_never_logged_in_users(
    admin_user: dict = Depends(get_current_admin_user)
):
    """批量给所有已审批但从未登录过的用户发送登录提醒邮件"""
    try:
        never_logged_in = list(users_collection.find({
            "approval_status": "approved",
            "is_active": True,
            "last_login": None
        }))

        use_https = os.getenv("USE_HTTPS", "false").lower() == "true"
        public_host = os.getenv("PUBLIC_HOST", "localhost")
        scheme = "https" if use_https else "http"
        login_url = f"{scheme}://{public_host}"

        total = len(never_logged_in)
        sent = 0
        failed_users = []

        for user in never_logged_in:
            to_email = user.get("email", "")
            username = user.get("username", "")
            if not to_email:
                failed_users.append({"username": username, "reason": "邮箱为空"})
                continue
            success = email_service.send_never_logged_in_reminder(
                to_email=to_email,
                username=username,
                login_url=login_url
            )
            if success:
                sent += 1
            else:
                failed_users.append({"username": username, "email": to_email, "reason": "SMTP发送失败"})

        log_admin_action(
            admin_user=admin_user,
            action="NOTIFY_NEVER_LOGGED_IN",
            target_user_id=None,
            details=f"Sent login reminders: {sent}/{total} succeeded"
        )

        return {
            "success": True,
            "message": f"提醒发送完成：{sent}/{total} 封成功",
            "data": {
                "total": total,
                "sent": sent,
                "failed": len(failed_users),
                "failed_users": failed_users
            }
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"批量发送提醒失败: {str(e)}")


@router.post("/users/{user_id}/send-reminder")
def send_user_reminder(
    user_id: str,
    admin_user: dict = Depends(get_current_admin_user)
):
    """给指定已审批但从未登录的用户发送登录提醒邮件"""
    try:
        user = users_collection.find_one({"_id": ObjectId(user_id)})
        if not user:
            raise HTTPException(status_code=404, detail="用户不存在")

        if user.get("approval_status") != "approved":
            raise HTTPException(status_code=400, detail="只能向已审批通过的用户发送提醒")

        if user.get("last_login") is not None:
            raise HTTPException(status_code=400, detail="该用户已经登录过，无需发送提醒")

        to_email = user.get("email", "")
        if not to_email:
            raise HTTPException(status_code=400, detail="用户邮箱为空，无法发送提醒")

        use_https = os.getenv("USE_HTTPS", "false").lower() == "true"
        public_host = os.getenv("PUBLIC_HOST", "localhost")
        scheme = "https" if use_https else "http"
        login_url = f"{scheme}://{public_host}"

        success = email_service.send_never_logged_in_reminder(
            to_email=to_email,
            username=user.get("username", ""),
            login_url=login_url
        )

        if not success:
            raise HTTPException(status_code=503, detail="邮件发送失败，请检查 SMTP 配置")

        log_admin_action(
            admin_user=admin_user,
            action="SEND_LOGIN_REMINDER",
            target_user_id=user_id,
            details=f"Sent login reminder to {user.get('username')} ({to_email})"
        )

        return {
            "success": True,
            "message": f"已向 {user.get('username')} 发送登录提醒",
            "data": {
                "user_id": user_id,
                "username": user.get("username"),
                "email": to_email
            }
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"发送提醒失败: {str(e)}")


@router.get("/statistics")
def get_admin_statistics(admin_user: dict = Depends(get_current_admin_user)):
    """管理员获取系统统计信息"""
    try:
        collections = get_db_collections()
        users_collection = collections["users"]
        login_logs_collection = collections["login_logs"]
        user_watchlists_collection = collections["user_watchlists"]
        # 记录管理员操作
        log_admin_action(
            admin_user=admin_user,
            action="VIEW_STATISTICS",
            details="View system statistics"
        )
        
        # 用户统计
        total_users = users_collection.count_documents({})
        active_users = users_collection.count_documents({"is_active": True})
        admin_users = users_collection.count_documents({"is_admin": True})
        
        # 今日新注册用户
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        today_new_users = users_collection.count_documents({
            "created_at": {"$gte": today}
        })
        
        # 登录统计
        total_logins = login_logs_collection.count_documents({})
        successful_logins = login_logs_collection.count_documents({"success": True})
        failed_logins = login_logs_collection.count_documents({"success": False})
        
        # 今日登录统计
        today_logins = login_logs_collection.count_documents({
            "login_time": {"$gte": today}
        })
        today_successful_logins = login_logs_collection.count_documents({
            "login_time": {"$gte": today},
            "success": True
        })
        
        # 自选股统计
        total_watchlists = user_watchlists_collection.count_documents({})
        
        # 最近7天的登录趋势
        seven_days_ago = datetime.now() - timedelta(days=7)
        daily_logins = []
        for i in range(7):
            day_start = seven_days_ago + timedelta(days=i)
            day_end = day_start + timedelta(days=1)
            day_count = login_logs_collection.count_documents({
                "login_time": {"$gte": day_start, "$lt": day_end},
                "success": True
            })
            daily_logins.append({
                "date": day_start.strftime("%Y-%m-%d"),
                "count": day_count
            })
        
        return {
            "success": True,
            "data": {
                "users": {
                    "total": total_users,
                    "active": active_users,
                    "admin": admin_users,
                    "today_new": today_new_users
                },
                "logins": {
                    "total": total_logins,
                    "successful": successful_logins,
                    "failed": failed_logins,
                    "today_total": today_logins,
                    "today_successful": today_successful_logins
                },
                "watchlists": {
                    "total": total_watchlists
                },
                "trends": {
                    "daily_logins": daily_logins
                }
            }
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取统计信息失败: {str(e)}")


# ── LLM Token 用量统计（admin） ──────────────────────────────────────────────

_LLM_TOKEN_USAGE_CACHE_TTL_SEC = 60.0
_llm_token_usage_cache = {}
_CST_OFFSET = timedelta(hours=8)


def _parse_ymd_date(value: str, field: str) -> datetime:
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d")
    except (ValueError, AttributeError):
        raise HTTPException(status_code=400, detail=f"{field} 格式应为 YYYY-MM-DD")


def _cst_naive_to_utc_aware(dt: datetime):
    """analysis_tasks 的时间写作本地 CST naive；ObjectId 时间戳是真实 UTC。"""
    return (dt - _CST_OFFSET).replace(tzinfo=timezone.utc)


def _llm_usage_match(days: int, start_date: Optional[str], end_date: Optional[str]):
    start = None
    end = None  # exclusive
    if start_date or end_date:
        if start_date:
            start = _parse_ymd_date(start_date, "start_date")
        if end_date:
            end = _parse_ymd_date(end_date, "end_date") + timedelta(days=1)
        if start and end and end <= start:
            raise HTTPException(status_code=400, detail="end_date 不能早于 start_date")
    elif days and days > 0:
        start = datetime.now() - timedelta(days=days)

    match = {"llm_audit.llm_calls": {"$gt": 0}}
    if start or end:
        id_range = {}
        if start:
            id_range["$gte"] = ObjectId.from_datetime(_cst_naive_to_utc_aware(start))
        if end:
            id_range["$lt"] = ObjectId.from_datetime(_cst_naive_to_utc_aware(end))
        match["_id"] = id_range
    return match, start, end


def _normalize_llm_user(raw_user, id_to_name, name_to_id):
    s = str(raw_user).strip() if raw_user is not None else ""
    if not s or s.lower() == "system":
        return "system", None
    if s in id_to_name:
        return id_to_name[s], s
    if s in name_to_id:
        return s, name_to_id[s]
    return s, None


def _fmt_naive_cst(dt):
    if not isinstance(dt, datetime):
        return None
    return dt.strftime("%Y-%m-%d %H:%M:%S")


@router.get("/llm-token-usage")
def get_llm_token_usage(
    days: int = Query(30, ge=0, le=3650, description="统计最近 N 天；0 表示全部"),
    start_date: Optional[str] = Query(None, description="YYYY-MM-DD（含），优先于 days"),
    end_date: Optional[str] = Query(None, description="YYYY-MM-DD（含），优先于 days"),
    admin_user: dict = Depends(get_current_admin_user),
):
    """管理员查看按任务发起用户聚合的 LLM token 用量。"""
    cache_key = (days, (start_date or "").strip(), (end_date or "").strip())
    cached = _llm_token_usage_cache.get(cache_key)
    if cached and time.monotonic() - cached[0] < _LLM_TOKEN_USAGE_CACHE_TTL_SEC:
        return {"success": True, "data": cached[1]}

    try:
        match, start, end = _llm_usage_match(days, start_date, end_date)
        collections = get_db_collections()
        tasks_col = collections["analysis_tasks"]
        users_col = collections["users"]

        id_to_name = {}
        name_to_id = {}
        for user in users_col.find({}, {"username": 1}):
            username = user.get("username")
            uid = str(user.get("_id"))
            if username:
                id_to_name[uid] = username
                name_to_id[username] = uid

        pipeline = [
            {"$match": match},
            {"$facet": {
                "by_user": [
                    {"$group": {
                        "_id": {"$ifNull": ["$user_id", "$llm_audit.task_user_id"]},
                        "tasks": {"$sum": 1},
                        "calls": {"$sum": {"$ifNull": ["$llm_audit.llm_calls", 0]}},
                        "prompt_tokens": {"$sum": {"$ifNull": ["$llm_audit.prompt_tokens", 0]}},
                        "completion_tokens": {"$sum": {"$ifNull": ["$llm_audit.completion_tokens", 0]}},
                        "total_tokens": {"$sum": {"$ifNull": ["$llm_audit.total_tokens", 0]}},
                        "last_used_at": {"$max": "$created_at"},
                    }},
                ],
                "by_account": [
                    {"$group": {
                        "_id": {
                            "user": {"$ifNull": ["$user_id", "$llm_audit.task_user_id"]},
                            "provider": {"$ifNull": ["$llm_audit.llm_provider_label", ""]},
                            "model": {"$ifNull": ["$llm_audit.llm_model_resolved", ""]},
                            "source": {"$ifNull": ["$llm_audit.credential_source", ""]},
                            "owner": "$llm_audit.credential_owner_user_id",
                        },
                        "tasks": {"$sum": 1},
                        "calls": {"$sum": {"$ifNull": ["$llm_audit.llm_calls", 0]}},
                        "prompt_tokens": {"$sum": {"$ifNull": ["$llm_audit.prompt_tokens", 0]}},
                        "completion_tokens": {"$sum": {"$ifNull": ["$llm_audit.completion_tokens", 0]}},
                        "total_tokens": {"$sum": {"$ifNull": ["$llm_audit.total_tokens", 0]}},
                    }},
                ],
            }},
        ]
        facet = (list(tasks_col.aggregate(pipeline)) or [{}])[0]
        by_user_rows = facet.get("by_user") or []
        by_account_rows = facet.get("by_account") or []

        by_user = {}
        for row in by_user_rows:
            username, uid = _normalize_llm_user(row.get("_id"), id_to_name, name_to_id)
            item = by_user.setdefault(username, {
                "username": username,
                "user_id": uid,
                "tasks": 0,
                "calls": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "last_used_at": None,
                "_last_dt": None,
                "accounts": [],
            })
            if not item["user_id"] and uid:
                item["user_id"] = uid
            for field in ("tasks", "calls", "prompt_tokens", "completion_tokens", "total_tokens"):
                item[field] += int(row.get(field) or 0)
            dt = row.get("last_used_at")
            if isinstance(dt, datetime) and (item["_last_dt"] is None or dt > item["_last_dt"]):
                item["_last_dt"] = dt

        account_map = {}
        for row in by_account_rows:
            raw = row.get("_id") or {}
            username, _ = _normalize_llm_user(raw.get("user"), id_to_name, name_to_id)
            provider = str(raw.get("provider") or "")
            model = str(raw.get("model") or "")
            source = str(raw.get("source") or "")
            raw_owner = raw.get("owner")
            owner = id_to_name.get(str(raw_owner)) or (str(raw_owner) if raw_owner else None)
            acct = account_map.setdefault((username, provider, model, source, owner), {
                "username": username,
                "provider": provider,
                "model": model,
                "credential_source": source,
                "credential_owner": owner,
                "tasks": 0,
                "calls": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
            })
            for field in ("tasks", "calls", "prompt_tokens", "completion_tokens", "total_tokens"):
                acct[field] += int(row.get(field) or 0)

        for acct in account_map.values():
            username = acct.pop("username")
            target = by_user.get(username)
            if target is not None:
                target["accounts"].append(acct)

        grand_total = sum(item["total_tokens"] for item in by_user.values())
        grand_prompt = sum(item["prompt_tokens"] for item in by_user.values())
        grand_completion = sum(item["completion_tokens"] for item in by_user.values())
        grand_calls = sum(item["calls"] for item in by_user.values())
        grand_tasks = sum(item["tasks"] for item in by_user.values())

        rows_out = []
        for item in by_user.values():
            item["accounts"].sort(key=lambda a: a["total_tokens"], reverse=True)
            item["last_used_at"] = _fmt_naive_cst(item.pop("_last_dt"))
            item["share_pct"] = round(item["total_tokens"] / grand_total * 100, 2) if grand_total else 0.0
            rows_out.append(item)
        rows_out.sort(key=lambda r: (r["total_tokens"], r["calls"]), reverse=True)

        now = datetime.now()
        result = {
            "summary": {
                "total_tokens": grand_total,
                "prompt_tokens": grand_prompt,
                "completion_tokens": grand_completion,
                "calls": grand_calls,
                "tasks": grand_tasks,
                "active_users": sum(
                    1 for r in rows_out if r["username"] != "system" and r["total_tokens"] > 0
                ),
                "period_days": None if (start_date or end_date) else days,
                "start_date": start_date or (start.strftime("%Y-%m-%d") if start else None),
                "end_date": end_date or (
                    (end - timedelta(days=1)).strftime("%Y-%m-%d") if end else now.strftime("%Y-%m-%d")
                ),
                "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
            },
            "rows": rows_out,
            "note": "仅统计 finance.analysis_tasks.llm_audit 已记录的调用（2026-11-14 起）；不含 evaluation / quant-assistant 路径。",
        }
        _llm_token_usage_cache[cache_key] = (time.monotonic(), result)
        log_admin_action(
            admin_user=admin_user,
            action="VIEW_LLM_TOKEN_USAGE",
            details=f"days={days}, start={start_date}, end={end_date}",
        )
        return {"success": True, "data": result}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取 LLM token 用量失败: {str(e)}")


@router.get("/data-collection/status", summary="获取数据采集状态")
def get_data_collection_status(admin_user: dict = Depends(get_current_admin_user)):
    """管理员查看数据采集状态
    
    返回：
    - 正在采集的股票列表
    - 每只股票的最新数据时间
    - 采集统计信息
    """
    try:
        data_collections = get_data_db()
        minute_bars_coll = data_collections["minute_bars"]
        
        # 记录管理员操作
        log_admin_action(
            admin_user=admin_user,
            action="VIEW_DATA_COLLECTION_STATUS",
            details="View data collection status"
        )
        
        # 统计每只股票的分钟K线数据
        pipeline = [
            {
                "$group": {
                    "_id": "$symbol",
                    "total_bars": {"$sum": 1},
                    "latest_date": {"$max": "$trade_date"},
                    "earliest_date": {"$min": "$trade_date"}
                }
            },
            {"$sort": {"latest_date": -1}}
        ]
        
        stocks_data = list(minute_bars_coll.aggregate(pipeline))
        
        # 处理数据
        stocks_list = []
        today = datetime.now().strftime("%Y%m%d")
        active_today = 0
        
        for stock in stocks_data:
            symbol = stock["_id"]
            total_bars = stock["total_bars"]
            latest_date = stock.get("latest_date", "")
            earliest_date = stock.get("earliest_date", "")
            
            # 判断是否今天有数据
            is_active_today = latest_date.startswith(today) if latest_date else False
            if is_active_today:
                active_today += 1
            
            # 计算最后更新时间距离现在多久
            if latest_date and len(latest_date) >= 12:
                try:
                    latest_dt = datetime.strptime(latest_date[:12], "%Y%m%d%H%M")
                    minutes_ago = int((datetime.now() - latest_dt).total_seconds() / 60)
                except:
                    minutes_ago = None
            else:
                minutes_ago = None
            
            stocks_list.append({
                "symbol": symbol,
                "total_bars": total_bars,
                "latest_date": latest_date,
                "earliest_date": earliest_date,
                "is_active_today": is_active_today,
                "minutes_since_update": minutes_ago
            })
        
        # 总体统计
        total_stocks = len(stocks_list)
        total_bars = sum(s["total_bars"] for s in stocks_list)
        
        # 今天的数据量
        today_bars = minute_bars_coll.count_documents({
            "trade_date": {"$regex": f"^{today}"}
        })
        
        return {
            "success": True,
            "data": {
                "summary": {
                    "total_stocks": total_stocks,
                    "active_today": active_today,
                    "total_bars": total_bars,
                    "today_bars": today_bars,
                    "last_update": datetime.now().isoformat()
                },
                "stocks": stocks_list
            }
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取数据采集状态失败: {str(e)}")


@router.get("/data-monitoring/overview", summary="数据采集监控总览（目录+job_status+新鲜度）")
def get_admin_data_monitoring_overview(admin_user: dict = Depends(get_current_admin_user)):
    """管线健康、各集合最新日期；与 data-pulse 使用同一套聚合。"""
    try:
        from services.data_monitoring import build_data_monitoring_overview, expected_latest_trade_date_hint

        log_admin_action(
            admin_user=admin_user,
            action="VIEW_DATA_MONITORING",
            details="View data monitoring overview",
        )
        dm = build_data_monitoring_overview()
        dm["expected_trade_date_hint"] = expected_latest_trade_date_hint()
        return {"success": True, "data": dm}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取数据监控总览失败: {str(e)}")


@router.put("/users/{user_id}/status")
def update_user_status(
    user_id: str,
    is_active: bool = Body(..., embed=True),
    admin_user: dict = Depends(get_current_admin_user)
    ):
    """管理员更新用户状态（激活/禁用）"""
    try:
        collections = get_db_collections()
        users_collection = collections["users"]
        try:
            oid = ObjectId(user_id)
        except Exception:
            raise HTTPException(status_code=400, detail="无效的用户ID")

        # 不能禁用自己
        if user_id == admin_user["id"]:
            raise HTTPException(status_code=400, detail="不能禁用自己的账户")
        
        # 查找目标用户
        target_user = users_collection.find_one({"_id": oid})
        if not target_user:
            raise HTTPException(status_code=404, detail="用户不存在")
        
        # 准备更新数据
        update_data = {"is_active": is_active}
        should_auto_approve = is_active and target_user.get("approval_status") == "pending"
        current_is_active = bool(target_user.get("is_active", False))
        if current_is_active == is_active and not should_auto_approve:
            return {
                "success": True,
                "message": f"用户已是{'激活' if is_active else '禁用'}状态，无需更新"
            }
        
        # 如果用户处于待审批状态，且正在激活，则自动批准
        if should_auto_approve:
            now = datetime.utcnow()
            update_data.update({
                "approval_status": "approved",
                "approved_by": admin_user["username"],
                "approved_at": now
            })
        
        # 更新用户状态
        result = users_collection.update_one(
            {"_id": oid},
            {"$set": update_data}
        )
        
        if result.matched_count == 0:
            raise HTTPException(status_code=404, detail="用户不存在")
        if result.modified_count == 0:
            raise HTTPException(status_code=400, detail="更新失败")

        # 禁用用户时撤销其全部 refresh token
        if not is_active:
            try:
                revoke_all_refresh_tokens(user_id=user_id)
            except Exception:
                pass

        # 记录管理员操作
        action_detail = f"Set user active status to {is_active}"
        if is_active and target_user.get("approval_status") == "pending":
            action_detail += " and approved user"
        
        log_admin_action(
            admin_user=admin_user,
            action="UPDATE_USER_STATUS",
            target_user_id=user_id,
            target_username=target_user.get("username"),
            details=action_detail
        )
        
        return {
            "success": True,
            "message": f"用户状态已更新为 {'激活' if is_active else '禁用'}"
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"更新用户状态失败: {str(e)}")


@router.get("/actions")
def get_admin_actions(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    admin_user: dict = Depends(get_current_admin_user)
):
    """管理员获取管理员操作日志"""
    try:
        collections = get_db_collections()
        admin_logs_collection = collections["admin_logs"]
        # 记录管理员操作
        log_admin_action(
            admin_user=admin_user,
            action="VIEW_ADMIN_LOGS",
            details=f"Page: {page}"
        )
        
        # 计算总数
        total = admin_logs_collection.count_documents({})
        
        # 分页查询
        skip = (page - 1) * page_size
        actions = list(admin_logs_collection.find({}).sort("timestamp", -1).skip(skip).limit(page_size))
        
        # 处理日志数据
        for action in actions:
            action["_id"] = str(action["_id"])
        
        return {
            "success": True,
            "data": {
                "actions": actions,
                "pagination": {
                    "page": page,
                    "page_size": page_size,
                    "total": total,
                    "total_pages": (total + page_size - 1) // page_size
                }
            }
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取管理员日志失败: {str(e)}")

@router.post("/init")
def initialize_admin():
    """初始化管理员账户（仅限初次使用）"""
    try:
        # 检查是否已有管理员
        existing_admin = users_collection.find_one({"is_admin": True})
        if existing_admin:
            raise HTTPException(status_code=400, detail="管理员账户已存在")
        
        # 创建默认管理员
        result = create_admin_user(
            username="admin",
            password="admin123",  # 默认密码，需要立即修改
            email="admin@quantfinance.com",
            full_name="系统管理员"
        )
        
        return {
            "success": True,
            "message": "管理员账户创建成功",
            "warning": "请立即修改默认密码！",
            "credentials": {
                "username": "admin",
                "password": "admin123"
            }
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"初始化管理员失败: {str(e)}")
    


# ==================== 任务管理 API ====================

@router.get("/brokers")
def list_brokers(admin_user: dict = Depends(get_current_admin_user)):
    """管理员查看全部券商选项（含停用）。"""
    col = get_db_collections()["brokers"]
    docs = list(col.find({}).sort([("sort_order", 1), ("name", 1)]))
    return {"success": True, "data": [_broker_payload(d) for d in docs]}


@router.post("/brokers")
def create_broker(payload: BrokerOptionCreate, admin_user: dict = Depends(get_current_admin_user)):
    """新增券商选项。名称唯一；默认排在最后。"""
    name = (payload.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="券商名称不能为空")
    col = get_db_collections()["brokers"]
    if col.find_one({"name": name}):
        raise HTTPException(status_code=409, detail=f"券商已存在：{name}")
    order = payload.sort_order
    if order is None:
        last = col.find_one({}, sort=[("sort_order", -1)])
        order = int((last or {}).get("sort_order") or 0) + 10
    now = datetime.now(timezone.utc)
    res = col.insert_one(
        {
            "name": name,
            "enabled": bool(payload.enabled),
            "qmt_supported": bool(payload.qmt_supported),
            "sort_order": order,
            "created_at": now,
            "updated_at": now,
        }
    )
    log_admin_action(
        admin_user=admin_user,
        action="CREATE_BROKER",
        details=f"Broker: {name}",
    )
    return {"success": True, "id": str(res.inserted_id)}


@router.put("/brokers/{broker_id}")
def update_broker(
    broker_id: str,
    payload: BrokerOptionUpdate,
    admin_user: dict = Depends(get_current_admin_user),
):
    """修改券商名称 / 启停 / 排序。"""
    col = get_db_collections()["brokers"]
    try:
        oid = ObjectId(broker_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid broker id")
    doc = col.find_one({"_id": oid})
    if not doc:
        raise HTTPException(status_code=404, detail="券商不存在")

    updates: dict = {"updated_at": datetime.now(timezone.utc)}
    if payload.name is not None:
        name = payload.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="券商名称不能为空")
        other = col.find_one({"name": name, "_id": {"$ne": oid}})
        if other:
            raise HTTPException(status_code=409, detail=f"券商已存在：{name}")
        updates["name"] = name
    if payload.enabled is not None:
        updates["enabled"] = bool(payload.enabled)
    if payload.qmt_supported is not None:
        updates["qmt_supported"] = bool(payload.qmt_supported)
    if payload.sort_order is not None:
        updates["sort_order"] = int(payload.sort_order)

    col.update_one({"_id": oid}, {"$set": updates})
    log_admin_action(
        admin_user=admin_user,
        action="UPDATE_BROKER",
        details=f"Broker: {doc.get('name')} -> {updates}",
    )
    return {"success": True, "data": _broker_payload({**doc, **updates})}


@router.delete("/brokers/{broker_id}")
def delete_broker(broker_id: str, admin_user: dict = Depends(get_current_admin_user)):
    """删除券商选项；已使用该券商名的证券账户不会被改动。"""
    col = get_db_collections()["brokers"]
    try:
        oid = ObjectId(broker_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid broker id")
    doc = col.find_one({"_id": oid})
    if not doc:
        raise HTTPException(status_code=404, detail="券商不存在")
    col.delete_one({"_id": oid})
    log_admin_action(
        admin_user=admin_user,
        action="DELETE_BROKER",
        details=f"Broker: {doc.get('name')}",
    )
    return {"success": True}


# ---------------------------------------------------------------------------
# 交易实例（executor 映射 + 实例状态）
# ---------------------------------------------------------------------------

QMT_NODE_STALE_SECONDS = 120

_EXECUTOR_FIELDS = (
    "qmt_account_id",
    "qmt_mailbox_root",
    "trader_client_id",
    "trader_container_name",
    "executor_transport",
    "executor_node_id",
    "qmt_shm_tag",
    "qmt_shm_config",
)


def _validate_executor_mapping(merged: dict) -> None:
    if executor_transport(merged) != EXECUTOR_TRANSPORT_SHM:
        return
    if not _opt_str(merged.get("qmt_shm_tag")):
        raise HTTPException(status_code=400, detail="qmt_shm 端点必须填写 qmt_shm_tag")
    if not _opt_str(merged.get("executor_node_id")):
        raise HTTPException(status_code=400, detail="qmt_shm 端点必须填写 executor_node_id")


def _node_online(doc: dict, now_ts: float):
    last_seen = doc.get("last_seen_at")
    if not isinstance(last_seen, (int, float)):
        return None, None
    age = max(0.0, now_ts - float(last_seen))
    return age <= QMT_NODE_STALE_SECONDS, age


@router.put("/securities-accounts/{account_id}/executor")
def update_trader_executor(
    account_id: str,
    payload: TraderExecutorConfig,
    admin_user: dict = Depends(get_current_admin_user),
):
    """管理员配置该证券账户的 quantTrader 执行端点（QMT 账户/信箱/client）。"""
    col = get_db_collections()["securities_accounts"]
    try:
        oid = ObjectId(account_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid account id")
    doc = col.find_one({"_id": oid})
    if not doc:
        raise HTTPException(status_code=404, detail="证券账户不存在")

    updates: dict = {}
    for field in _EXECUTOR_FIELDS:
        value = getattr(payload, field)
        if value is not None:
            updates[field] = (value or "").strip() or None
    if "executor_transport" in updates and updates["executor_transport"] not in EXECUTOR_TRANSPORTS:
        raise HTTPException(
            status_code=400,
            detail="executor_transport 必须是 qmt_bridge_file 或 qmt_shm",
        )
    merged = {**doc, **updates}
    _validate_executor_mapping(merged)
    if payload.auto_manage is not None:
        updates["auto_manage"] = bool(payload.auto_manage)
    if payload.qmt_shm_allow_orders is not None:
        updates["qmt_shm_allow_orders"] = bool(payload.qmt_shm_allow_orders)
    updates["updated_at"] = datetime.now(timezone.utc)
    col.update_one({"_id": oid}, {"$set": updates})
    log_admin_action(
        admin_user=admin_user,
        action="UPDATE_TRADER_EXECUTOR",
        details=f"Account: {doc.get('account_id')} -> {sorted(updates)}",
    )
    return {"success": True, "data": {**doc, **updates, "_id": str(oid)}}


def _mapping_complete(account: dict) -> bool:
    return _account_mapping_complete(account)


@router.get("/trader-instances")
def list_trader_instances(admin_user: dict = Depends(get_current_admin_user)):
    """账户 + quantTrader 实例状态（由 host reconciler 写回 trader_instance_status）。"""
    collections = get_db_collections()
    accounts = list(
        collections["securities_accounts"].find({"account_type": "real"}).sort("created_at", 1)
    )
    status_docs = {
        str(row.get("securities_account_id")): row
        for row in collections["trader_instance_status"].find({})
    }
    users = {
        str(row["_id"]): row.get("username")
        for row in collections["users"].find({}, {"username": 1})
    }
    nodes_by_id = {}
    node_coll = collections.get("qmt_nodes")
    if node_coll is not None:
        try:
            for row in node_coll.find({}):
                if row.get("node_id"):
                    nodes_by_id[str(row["node_id"])] = row
        except Exception:  # noqa: BLE001
            nodes_by_id = {}
    now_ts = time.time()
    data = []
    for account in accounts:
        sec_id = str(account["_id"])
        status = status_docs.get(sec_id) or {}
        executor_node_id = account.get("executor_node_id")
        node_doc = nodes_by_id.get(str(executor_node_id or "")) or {}
        node_online, node_age = _node_online(node_doc, now_ts)
        data.append(
            {
                "id": sec_id,
                "user_id": str(account.get("user_id") or ""),
                "username": users.get(str(account.get("user_id") or ""), ""),
                "account_id": account.get("account_id"),
                "broker": account.get("broker"),
                "live_trading_enabled": bool(account.get("live_trading_enabled")),
                "auto_manage": bool(account.get("auto_manage", False)),
                "qmt_account_id": account.get("qmt_account_id"),
                "qmt_mailbox_root": account.get("qmt_mailbox_root"),
                "trader_client_id": account.get("trader_client_id"),
                "trader_container_name": account.get("trader_container_name"),
                "executor_transport": executor_transport(account),
                "executor_node_id": executor_node_id,
                "qmt_shm_tag": account.get("qmt_shm_tag"),
                "qmt_shm_config": account.get("qmt_shm_config"),
                "qmt_shm_allow_orders": bool(account.get("qmt_shm_allow_orders", False)),
                "node_online": node_online,
                "node_last_seen_at": node_doc.get("last_seen_at"),
                "mapping_complete": _mapping_complete(account),
                "desired_running": bool(
                    account.get("live_trading_enabled")
                    and account.get("auto_manage", False)
                    and _mapping_complete(account)
                ),
                "runtime_kind": status.get("runtime_kind"),
                "container_state": status.get("container_state"),
                "gateway_ok": status.get("gateway_ok"),
                "broker_ok_at": status.get("broker_ok_at"),
                "account_synced_at": status.get("account_synced_at"),
                "worker_seen_at": status.get("worker_seen_at"),
                "health": status.get("health"),
                "health_reason": status.get("health_reason"),
                "updated_at": status.get("updated_at"),
            }
        )
    return {"success": True, "data": data}


# ---------------------------------------------------------------------------
# QMT 端点注册表（file 信箱 / shm 网关）
# ---------------------------------------------------------------------------

_QMT_ENDPOINT_KINDS = ("mailbox", "trade_gateway", "quote_gateway")
_QMT_TRANSPORTS = ("file", "shm")
_QMT_ENDPOINT_OPTIONAL_FIELDS = (
    "mailbox_root",
    "node_id",
    "qmt_account_id",
    "tag_prefix",
    "config_path",
    "terminal_name",
    "log_dir",
    "model_name",
)


def _opt_str(value) -> Optional[str]:
    text = str(value or "").strip()
    return text or None


def _qmt_client_payload(doc: dict) -> dict:
    transport = doc.get("transport") or ("file" if doc.get("mailbox_root") else "shm")
    endpoint_kind = doc.get("endpoint_kind") or (
        "mailbox" if transport == "file" else "trade_gateway"
    )
    payload = {
        "id": str(doc["_id"]),
        "name": doc.get("name"),
        "broker": doc.get("broker"),
        "mailbox_root": doc.get("mailbox_root"),
        "enabled": bool(doc.get("enabled", True)),
        "sort_order": int(doc.get("sort_order") or 0),
        "transport": transport,
        "endpoint_kind": endpoint_kind,
        "node_id": doc.get("node_id"),
        "qmt_account_id": doc.get("qmt_account_id"),
        "tag_prefix": doc.get("tag_prefix"),
        "config_path": doc.get("config_path"),
        "terminal_name": doc.get("terminal_name"),
        "log_dir": doc.get("log_dir"),
        "model_name": doc.get("model_name"),
    }
    status = doc.get("_status")
    if status is not None:
        payload["status"] = status
    return payload


def _validate_qmt_endpoint(merged: dict) -> None:
    transport = merged.get("transport")
    endpoint_kind = merged.get("endpoint_kind")
    if transport not in _QMT_TRANSPORTS:
        raise HTTPException(
            status_code=400, detail="transport 必须是 file 或 shm"
        )
    if endpoint_kind not in _QMT_ENDPOINT_KINDS:
        raise HTTPException(
            status_code=400,
            detail="endpoint_kind 必须是 mailbox / trade_gateway / quote_gateway",
        )
    if transport == "file" and endpoint_kind == "mailbox":
        mailbox_root = _opt_str(merged.get("mailbox_root"))
        if not mailbox_root:
            raise HTTPException(
                status_code=400, detail="file 型 mailbox 端点必须填写 mailbox_root"
            )
        if not Path(mailbox_root).is_dir():
            raise HTTPException(
                status_code=400, detail=f"mailbox_root 在 host 上不存在：{mailbox_root}"
            )
    if transport == "shm":
        if not _opt_str(merged.get("tag_prefix")):
            raise HTTPException(status_code=400, detail="shm 型端点必须填写 tag_prefix")
        if not _opt_str(merged.get("node_id")):
            raise HTTPException(status_code=400, detail="shm 型端点必须填写 node_id")


def _check_qmt_shm_tag_unique(col, candidate: dict, exclude_id: str | None = None) -> None:
    """A shm tag prefix is unique per Windows node (shared memory is node-local)."""
    if candidate.get("transport") != "shm":
        return
    node_id = _opt_str(candidate.get("node_id"))
    tag_prefix = _opt_str(candidate.get("tag_prefix"))
    if not node_id or not tag_prefix:
        return
    try:
        rows = col.find({"transport": "shm"})
    except Exception:  # noqa: BLE001
        return
    for row in rows:
        if row.get("transport") != "shm":
            continue
        if exclude_id and str(row.get("_id")) == str(exclude_id):
            continue
        if _opt_str(row.get("node_id")) != node_id:
            continue
        if _opt_str(row.get("tag_prefix")) == tag_prefix:
            raise HTTPException(
                status_code=409,
                detail=f"节点 {node_id} 下 shm tag_prefix 已存在：{tag_prefix}",
            )


@router.get("/qmt-clients")
def list_qmt_clients(
    broker: Optional[str] = Query(None),
    node_id: Optional[str] = Query(None),
    admin_user: dict = Depends(get_current_admin_user),
):
    cols = get_db_collections()
    col = cols["qmt_clients"]
    query = {}
    if broker:
        query["broker"] = broker
    if node_id:
        query["node_id"] = node_id
    docs = list(col.find(query).sort([("sort_order", 1), ("name", 1)]))
    status_by_key: dict = {}
    status_coll = cols.get("qmt_endpoint_status")
    if status_coll is not None:
        try:
            for row in status_coll.find({}):
                tag = row.get("tag_prefix")
                if not tag:
                    continue
                status_by_key[(str(row.get("node_id") or ""), str(tag))] = {
                    "gateway_ok": row.get("gateway_ok"),
                    "model_ok": row.get("model_ok"),
                    "map_ok": row.get("map_ok"),
                    "orders_enabled": row.get("orders_enabled"),
                    "last_hb_at": row.get("last_hb_at"),
                    "hb_age_seconds": row.get("hb_age_seconds"),
                    "updated_at": row.get("updated_at"),
                    "detail": row.get("detail"),
                }
        except Exception:  # noqa: BLE001 - status join must never break the registry
            status_by_key = {}
    data = [
        _qmt_client_payload(
            {
                **d,
                "_status": status_by_key.get(
                    (str(d.get("node_id") or ""), str(d.get("tag_prefix") or ""))
                ),
            }
        )
        for d in docs
    ]
    return {"success": True, "data": data}


@router.post("/qmt-clients")
def create_qmt_client(payload: QmtClientCreate, admin_user: dict = Depends(get_current_admin_user)):
    name = (payload.name or "").strip()
    broker = (payload.broker or "").strip()
    if not name or not broker:
        raise HTTPException(status_code=400, detail="name / broker 均不能为空")
    transport = (payload.transport or "file").strip().lower()
    endpoint_kind = (
        payload.endpoint_kind
        or ("mailbox" if transport == "file" else "trade_gateway")
    ).strip().lower()
    doc = {
        "name": name,
        "broker": broker,
        "endpoint_kind": endpoint_kind,
        "transport": transport,
        "enabled": bool(payload.enabled),
    }
    for field in _QMT_ENDPOINT_OPTIONAL_FIELDS:
        doc[field] = _opt_str(getattr(payload, field))
    _validate_qmt_endpoint(doc)
    col = get_db_collections()["qmt_clients"]
    if col.find_one({"name": name}):
        raise HTTPException(status_code=409, detail=f"QMT 客户端已存在：{name}")
    _check_qmt_shm_tag_unique(col, doc)
    order = payload.sort_order
    if order is None:
        last = col.find_one({}, sort=[("sort_order", -1)])
        order = int((last or {}).get("sort_order") or 0) + 10
    now = datetime.now(timezone.utc)
    res = col.insert_one(
        {
            **doc,
            "sort_order": order,
            "created_at": now,
            "updated_at": now,
        }
    )
    return {"success": True, "id": str(res.inserted_id)}


@router.put("/qmt-clients/{client_id}")
def update_qmt_client(
    client_id: str,
    payload: QmtClientUpdate,
    admin_user: dict = Depends(get_current_admin_user),
):
    col = get_db_collections()["qmt_clients"]
    try:
        oid = ObjectId(client_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid qmt client id")
    doc = col.find_one({"_id": oid})
    if not doc:
        raise HTTPException(status_code=404, detail="QMT 客户端不存在")
    updates: dict = {"updated_at": datetime.now(timezone.utc)}
    for field in ("name", "broker"):
        value = getattr(payload, field)
        if value is not None:
            text = value.strip()
            if not text:
                raise HTTPException(status_code=400, detail=f"{field} 不能为空")
            updates[field] = text
    for field in ("endpoint_kind", "transport"):
        value = getattr(payload, field)
        if value is not None:
            updates[field] = value.strip().lower() or None
    for field in _QMT_ENDPOINT_OPTIONAL_FIELDS:
        if field in ("endpoint_kind", "transport"):
            continue
        value = getattr(payload, field)
        if value is not None:
            updates[field] = _opt_str(value)
    if payload.enabled is not None:
        updates["enabled"] = bool(payload.enabled)
    if payload.sort_order is not None:
        updates["sort_order"] = int(payload.sort_order)
    merged = {**doc, **updates}
    merged.setdefault("transport", "file")
    merged.setdefault("endpoint_kind", "mailbox")
    _validate_qmt_endpoint(merged)
    _check_qmt_shm_tag_unique(col, merged, exclude_id=str(oid))
    col.update_one({"_id": oid}, {"$set": updates})
    return {"success": True, "data": _qmt_client_payload({**doc, **updates})}


@router.get("/qmt-nodes")
def list_qmt_nodes(admin_user: dict = Depends(get_current_admin_user)):
    """Windows QMT nodes (heartbeat written by supervisor/collector)."""
    coll = get_db_collections().get("qmt_nodes")
    rows = []
    if coll is not None:
        try:
            rows = list(coll.find({}).sort([("node_id", 1)]))
        except Exception:  # noqa: BLE001
            rows = []
    now_ts = time.time()
    data = []
    for row in rows:
        online, age = _node_online(row, now_ts)
        data.append(
            {
                **serialize_doc(row),
                "online": online,
                "last_seen_age_seconds": None if age is None else round(age, 1),
            }
        )
    return {"success": True, "data": data}


@router.get("/qmt-endpoint-status")
def list_qmt_endpoint_status(admin_user: dict = Depends(get_current_admin_user)):
    """Latest Windows-side collector status per QMT endpoint."""
    coll = get_db_collections().get("qmt_endpoint_status")
    rows = []
    if coll is not None:
        try:
            rows = list(coll.find({}).sort([("endpoint_name", 1)]))
        except Exception:  # noqa: BLE001
            rows = []
    return {"success": True, "data": [serialize_doc(row) for row in rows]}


@router.delete("/qmt-clients/{client_id}")
def delete_qmt_client(client_id: str, admin_user: dict = Depends(get_current_admin_user)):
    col = get_db_collections()["qmt_clients"]
    try:
        oid = ObjectId(client_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid qmt client id")
    res = col.delete_one({"_id": oid})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="QMT 客户端不存在")
    return {"success": True}
