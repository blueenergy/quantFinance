"""模块授权：服务目录、用户申请、管理员审批与目录配置（2026-12-02）。

模型见 ``services/module_registry.py``：没有等级，只有模块；模块状态
default / quota / subscribable / closed 存在 ``finance.modules`` 集合里，
管理端可改。用户额外开通的模块记在 ``users.entitlements``。

越权边界（与 upgrade_requests 同样的修法）：
- username 一律从 token 取，不信 payload；
- 审批/直接授权/目录配置只能管理员。
"""
from datetime import datetime
from typing import Any, Dict, List, Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException

from auth import get_current_active_user, get_current_admin_user, log_admin_action
from db import get_db_collections
from services.module_registry import (
    MODULE_STATES,
    catalog_for_user,
    effective_module_keys,
    granted_module_keys,
    invalidate_cache,
    load_modules,
)

user_router = APIRouter(tags=["模块授权"])
admin_router = APIRouter(tags=["模块授权（管理）"])


def _now() -> datetime:
    return datetime.utcnow()


def _collections_required():
    collections = get_db_collections()
    modules_col = collections.get("modules")
    requests_col = collections.get("module_requests")
    users_col = collections.get("users")
    if modules_col is None or requests_col is None or users_col is None:
        raise HTTPException(status_code=500, detail="Collections not available")
    return modules_col, requests_col, users_col


# ── 用户侧 ────────────────────────────────────────────────────────────

@user_router.get("/entitlements/catalog")
def get_module_catalog(current_user: dict = Depends(get_current_active_user)) -> Dict[str, Any]:
    """服务目录：所有对外开放的模块 + 当前用户的开通状态。"""
    return {
        "success": True,
        "modules": catalog_for_user(current_user),
        "granted": sorted(granted_module_keys(current_user)),
        "effective": sorted(effective_module_keys(current_user)),
    }


@user_router.post("/entitlements/request")
def request_module(
    payload: Dict[str, Any],
    current_user: dict = Depends(get_current_active_user),
) -> Dict[str, Any]:
    """申请开通一个模块。只能为自己申请。"""
    _, requests_col, _ = _collections_required()

    module_key = str(payload.get("module_key") or "").strip()
    if not module_key:
        raise HTTPException(status_code=400, detail="module_key is required")

    module = load_modules().get(module_key)
    if module is None or module["state"] == "closed":
        raise HTTPException(status_code=404, detail="模块不存在或未对外开放")
    if module["state"] in ("default", "quota"):
        raise HTTPException(status_code=400, detail="该模块已默认开通，无需申请")

    username = current_user.get("username")
    if not username:
        raise HTTPException(status_code=401, detail="Invalid token")

    if module_key in granted_module_keys(current_user):
        raise HTTPException(status_code=400, detail="该模块已开通")

    pending = requests_col.find_one({
        "username": username,
        "module_key": module_key,
        "status": "pending",
    })
    if pending:
        raise HTTPException(status_code=400, detail="已有待审批的申请")

    result = requests_col.insert_one({
        "username": username,
        "module_key": module_key,
        "reason": str(payload.get("reason") or "")[:500],
        "status": "pending",
        "created_at": _now(),
        "updated_at": _now(),
    })
    return {
        "success": True,
        "request_id": str(result.inserted_id),
        "message": f"已提交「{module['title']}」的开通申请",
    }


@user_router.get("/entitlements/requests")
def list_my_module_requests(current_user: dict = Depends(get_current_active_user)) -> Dict[str, Any]:
    _, requests_col, _ = _collections_required()
    docs = list(requests_col.find(
        {"username": current_user.get("username")},
        {"_id": 1, "module_key": 1, "status": 1, "reason": 1, "created_at": 1, "updated_at": 1},
    ).sort("_id", -1))
    for doc in docs:
        doc["_id"] = str(doc["_id"])
    return {"success": True, "requests": docs}


# ── 管理侧 ────────────────────────────────────────────────────────────

@admin_router.get("/modules")
def admin_list_modules(admin_user: dict = Depends(get_current_admin_user)) -> Dict[str, Any]:
    """目录配置：包含 closed 在内的全部模块。"""
    modules = sorted(load_modules().values(), key=lambda d: d["order"])
    return {"success": True, "modules": modules}


@admin_router.post("/modules/seed")
def admin_seed_modules(admin_user: dict = Depends(get_current_admin_user)) -> Dict[str, Any]:
    """把内置目录写入 finance.modules（setOnInsert，不改已有条目）。"""
    modules_col, _, _ = _collections_required()
    from services.module_registry import DEFAULT_MODULE_CATALOG

    inserted = 0
    for row in DEFAULT_MODULE_CATALOG:
        result = modules_col.update_one(
            {"key": row["key"]},
            {"$setOnInsert": {**row, "created_at": _now(), "updated_at": _now()}},
            upsert=True,
        )
        if result.upserted_id:
            inserted += 1
    invalidate_cache()
    log_admin_action(admin_user, "seed_modules", details=f"inserted={inserted}")
    return {"success": True, "inserted": inserted}


@admin_router.put("/modules/{module_key}")
def admin_update_module(
    module_key: str,
    payload: Dict[str, Any],
    admin_user: dict = Depends(get_current_admin_user),
) -> Dict[str, Any]:
    """改一个模块的状态/额度/标题。目录以数据库为准，改完立即生效。"""
    modules_col, _, _ = _collections_required()
    if not modules_col.find_one({"key": module_key}):
        raise HTTPException(status_code=404, detail="模块不存在，请先 seed 或新增")

    update: Dict[str, Any] = {"updated_at": _now()}
    if "state" in payload:
        state = str(payload["state"] or "").strip().lower()
        if state not in MODULE_STATES:
            raise HTTPException(status_code=400, detail=f"state 必须是 {MODULE_STATES}")
        update["state"] = state
    if "title" in payload:
        update["title"] = str(payload["title"])
    if "quota" in payload:
        update["quota"] = payload["quota"] if isinstance(payload["quota"], dict) else None
    if "admin_only" in payload:
        update["admin_only"] = bool(payload["admin_only"])
    if "description" in payload:
        update["description"] = str(payload["description"])

    modules_col.update_one({"key": module_key}, {"$set": update})
    invalidate_cache()
    log_admin_action(admin_user, "update_module", details=f"module={module_key}; {update}")
    return {"success": True, "module": load_modules(force=True).get(module_key)}


@admin_router.get("/module-requests")
def admin_list_module_requests(
    status: Optional[str] = None,
    admin_user: dict = Depends(get_current_admin_user),
) -> Dict[str, Any]:
    _, requests_col, _ = _collections_required()
    query: Dict[str, Any] = {}
    if status:
        query["status"] = status
    docs = list(requests_col.find(query).sort("_id", -1).limit(200))
    for doc in docs:
        doc["_id"] = str(doc["_id"])
    return {"success": True, "requests": docs}


@admin_router.put("/module-requests/{request_id}")
def admin_decide_module_request(
    request_id: str,
    payload: Dict[str, Any],
    admin_user: dict = Depends(get_current_admin_user),
) -> Dict[str, Any]:
    """审批模块申请。批准即把模块写进该用户的 entitlements。"""
    _, requests_col, users_col = _collections_required()
    status = str(payload.get("status") or "").strip().lower()
    if status not in ("approved", "rejected"):
        raise HTTPException(status_code=400, detail="status 必须是 approved 或 rejected")

    try:
        obj_id = ObjectId(request_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid request ID")

    request = requests_col.find_one({"_id": obj_id})
    if not request:
        raise HTTPException(status_code=404, detail="Request not found")
    if request.get("status") != "pending":
        raise HTTPException(status_code=400, detail="Request already processed")

    requests_col.update_one({"_id": obj_id}, {"$set": {
        "status": status,
        "processed_by": admin_user.get("username"),
        "processed_at": _now(),
        "updated_at": _now(),
    }})

    if status == "approved":
        user = users_col.find_one({"username": request["username"]})
        if not user:
            raise HTTPException(status_code=404, detail=f"User {request['username']} not found")
        # 模块授权与 service_level 解耦：开通某个模块不改等级，模块自带的资源
        # 配额（如问小悟的 DSH 磁盘/LLM token）由配额解析按模块计算，见
        # hermes_quant_tools._dsh_quota_tier。
        users_col.update_one(
            {"username": request["username"]},
            {"$addToSet": {"entitlements": request["module_key"]}, "$set": {"updated_at": _now()}},
        )

    log_admin_action(
        admin_user,
        "decide_module_request",
        target_username=request.get("username"),
        details=f"module={request.get('module_key')}; status={status}",
    )
    return {"success": True, "status": status}


@admin_router.get("/entitlements/matrix")
def admin_entitlements_matrix(
    search: str = "",
    include_closed: bool = False,
    limit: int = 200,
    admin_user: dict = Depends(get_current_admin_user),
) -> Dict[str, Any]:
    """用户 × 模块 布尔矩阵，供管理端格子打勾/取消。

    每行一个用户（含 ``service_level``），每列一个模块；格子三态：

    - ``default`` / ``quota``：模块本身对所有人开放，格子恒为真（不可改）；
    - ``granted``：靠 ``users.entitlements`` 显式开通；
    - ``admin``：管理员在运行时全开（不可改）。

    ``usage`` 对 quota 型模块给出本周已用次数（``feature = module:<key>``）。
    列只包含「有意义的格子」非空的模块（default/quota、或至少一人开通），
    ``include_closed=true`` 时连 closed / 无人开通的模块也列出。
    """
    _, _, users_col = _collections_required()
    limit = min(max(int(limit or 200), 1), 1000)

    query: Dict[str, Any] = {"is_active": {"$ne": False}}
    if search:
        query["username"] = {"$regex": search, "$options": "i"}
    cursor = (
        users_col.find(query, {"username": 1, "is_admin": 1, "service_level": 1, "entitlements": 1, "_id": 0})
        .sort("username", 1)
        .limit(limit)
    )
    user_docs = list(cursor)

    modules = load_modules()
    base_states = ("default", "quota")
    used: Dict[str, int] = {}
    for doc in user_docs:
        for key in granted_module_keys(doc):
            if key in modules:
                used[key] = used.get(key, 0) + 1

    columns = []
    for key, doc in sorted(modules.items(), key=lambda kv: kv[1]["order"]):
        explicit_users = used.get(key, 0)
        if not include_closed and doc["state"] not in base_states and explicit_users == 0:
            continue
        columns.append({
            "key": key,
            "title": doc["title"],
            "group": doc.get("group"),
            "order": doc["order"],
            "state": doc["state"],
            "admin_only": bool(doc.get("admin_only")),
            "explicit_users": explicit_users,
        })

    quota_keys = {key for key, doc in modules.items() if doc["state"] == "quota"}
    usage: Dict[str, Dict[str, int]] = {}
    if quota_keys:
        usage = _quota_usage_counts([doc.get("username") for doc in user_docs], quota_keys)

    rows = []
    for doc in user_docs:
        granted = granted_module_keys(doc) & set(modules)
        is_admin = doc.get("is_admin") is True
        username = doc.get("username")
        cells = {}
        for col in columns:
            key = col["key"]
            if is_admin and col["state"] != "closed":
                mark = "admin"
            elif col["state"] in base_states:
                mark = col["state"]
            elif key in granted:
                mark = "granted"
            else:
                mark = ""
            if not mark:
                continue
            cell = {"mark": mark, "revocable": mark == "granted"}
            if key in quota_keys and username in usage:
                cell["used"] = usage[username].get(key, 0)
            cells[key] = cell
        rows.append({
            "username": username,
            "service_level": doc.get("service_level"),
            "is_admin": is_admin,
            "granted_count": len(granted),
            "cells": cells,
        })

    return {
        "success": True,
        "columns": columns,
        "rows": rows,
        "total_users": len(rows),
        "truncated": len(rows) >= limit,
    }


def _quota_usage_counts(usernames: List[Optional[str]], module_keys: set) -> Dict[str, Dict[str, int]]:
    """本周 quota_usage：{username: {module_key: used}}。按 user_id 关联。"""
    collections = get_db_collections()
    quota_col = collections.get("quota_usage")
    users_col = collections.get("users")
    if quota_col is None or users_col is None:
        return {}
    features = [f"module:{key}" for key in module_keys]
    period = datetime.now().strftime("%Y-W%W")  # 与 QuotaManager._period_key_weekly 一致
    names = [u for u in usernames if u]
    if not names:
        return {}
    user_ids = {}
    col_users = users_col.find({"username": {"$in": names}}, {"username": 1})
    for doc in col_users:
        user_ids[str(doc.get("_id"))] = doc.get("username")
    if not user_ids:
        return {}

    result: Dict[str, Dict[str, int]] = {}
    cursor = quota_col.find(
        {"user_id": {"$in": list(user_ids)}, "period": period, "feature": {"$in": features}},
        {"user_id": 1, "feature": 1, "count": 1, "_id": 0},
    )
    for doc in cursor:
        username = user_ids.get(str(doc.get("user_id")))
        feature = str(doc.get("feature") or "")
        if not username or not feature.startswith("module:"):
            continue
        result.setdefault(username, {})[feature[len("module:"):]] = int(doc.get("count") or 0)
    return result


@admin_router.get("/entitlements/users")
def admin_list_user_entitlements(
    page: int = 1,
    page_size: int = 50,
    search: str = "",
    base_only: bool = False,
    admin_user: dict = Depends(get_current_admin_user),
) -> Dict[str, Any]:
    """用户 × 模块 总览：每个用户显式开通的模块与生效模块。

    生效模块按 ``effective_module_keys`` 计算（与运行时判定同一个函数），
    列表里看到的就是该用户实际能进的模块。``base_only=True`` 只返回没有
    任何显式开通的账号。系统管理员（``is_admin``）可访问除 closed 外全部模块，
    ``granted`` 对它只是「额外记录」，不改变可访问范围。
    """
    _, _, users_col = _collections_required()
    page = max(int(page or 1), 1)
    page_size = min(max(int(page_size or 50), 1), 200)
    skip = (page - 1) * page_size

    query: Dict[str, Any] = {"is_active": {"$ne": False}}
    if search:
        query["username"] = {"$regex": search, "$options": "i"}
    if base_only:
        query["$or"] = [
            {"entitlements": {"$exists": False}},
            {"entitlements": {"$size": 0}},
        ]

    total = users_col.count_documents(query)
    cursor = (
        users_col.find(
            query,
            {"username": 1, "is_admin": 1, "service_level": 1, "entitlements": 1},
        )
        .sort("username", 1)
        .skip(skip)
        .limit(page_size)
    )

    modules = load_modules()
    rows: List[Dict[str, Any]] = []
    for user in cursor:
        granted = sorted(granted_module_keys(user))
        effective = sorted(effective_module_keys(user))
        rows.append({
            "username": user.get("username"),
            "is_admin": user.get("is_admin") is True,
            "service_level": user.get("service_level"),
            "granted_count": len(granted),
            # 显式开通（users.entitlements）；state 便于看出失效 / 已 closed 的记录
            "granted": [
                {
                    "key": key,
                    "title": (modules.get(key) or {}).get("title", key),
                    "state": (modules.get(key) or {}).get("state", "unknown"),
                }
                for key in granted
            ],
            "effective_count": len(effective),
            # 生效模块（运行时同一判定）；via=granted 表示靠显式开通获得
            "effective": [
                {
                    "key": key,
                    "title": modules[key]["title"],
                    "state": modules[key]["state"],
                    "via": "granted" if key in granted else modules[key]["state"],
                }
                for key in effective
            ],
        })

    return {
        "success": True,
        "total_modules": len(modules),
        "users": rows,
        "pagination": {
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": (total + page_size - 1) // page_size,
        },
    }


@admin_router.put("/entitlements/user/{username}")
def admin_set_user_entitlement(
    username: str,
    payload: Dict[str, Any],
    admin_user: dict = Depends(get_current_admin_user),
) -> Dict[str, Any]:
    """直接开通/撤销某用户的模块（线下收款后的手工授权走这里）。"""
    _, _, users_col = _collections_required()
    module_key = str(payload.get("module_key") or "").strip()
    granted = bool(payload.get("granted", True))
    if not module_key:
        raise HTTPException(status_code=400, detail="module_key is required")

    module = load_modules().get(module_key)
    if module is None:
        raise HTTPException(status_code=404, detail="模块不存在")

    user = users_col.find_one({"username": username})
    if not user:
        raise HTTPException(status_code=404, detail=f"User {username} not found")

    if granted:
        users_col.update_one({"username": username}, {
            "$addToSet": {"entitlements": module_key},
            "$set": {"updated_at": _now()},
        })
    else:
        users_col.update_one({"username": username}, {
            "$pull": {"entitlements": module_key},
            "$set": {"updated_at": _now()},
        })

    log_admin_action(
        admin_user,
        "set_user_entitlement",
        target_username=username,
        details=f"module={module_key}; granted={granted}",
    )
    return {"success": True, "module_key": module_key, "granted": granted}
