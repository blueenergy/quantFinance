from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, EmailStr
from typing import Optional, List, Any, Dict
from datetime import datetime, timedelta
import jwt
import json
import os
import logging
import time
import requests
from auth import (
    get_current_active_user,
    users_collection,
    SECRET_KEY,
    ALGORITHM,
    EMAIL_VERIFICATION_SECRET,
)
from models.all_models import UpdateLLMConfigRequest
from bson.objectid import ObjectId
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

router = APIRouter()
_log = logging.getLogger(__name__)

# 邮箱验证 JWT 使用 auth.EMAIL_VERIFICATION_SECRET


def _llm_config_id_str(raw_id: Any) -> str:
    if raw_id is None:
        return ""
    return str(raw_id).strip()


def _llm_config_ids_equal(a: Any, b: Any) -> bool:
    """Match llm_configs._id whether stored as ObjectId or str (24-hex)."""
    sa = _llm_config_id_str(a)
    sb = _llm_config_id_str(b)
    if not sa or not sb:
        return False
    if sa == sb:
        return True
    try:
        return ObjectId(sa) == ObjectId(sb)
    except Exception:
        return False


def _safe_created_at_iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except Exception:
            return str(value)
    return str(value)


# ── LLM 账号有效性探测 ─────────────────────────────────────────────

_LLM_PROBE_TIMEOUT_SEC = 30.0
_LLM_PROBE_MAX_TOKENS = 16

_PROVIDER_BASE_URLS = {
    "openai": "https://api.openai.com/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "qwen": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "dashscope": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "minimax": "https://api.minimax.io/v1",
}

_PROVIDER_DEFAULT_MODELS = {
    "openai": "gpt-3.5-turbo",
    "deepseek": "deepseek-chat",
    "qwen": "qwen-plus",
    "dashscope": "qwen-plus",
    "minimax": "MiniMax-M2.7",
}


def _default_base_url_for_provider(provider: str) -> str:
    p = (provider or "").strip().lower()
    if p in _PROVIDER_BASE_URLS:
        return _PROVIDER_BASE_URLS[p]
    return (os.getenv("OPENAI_BASE_URL", "") or "https://api.openai.com/v1").rstrip("/")


def _default_model_for_provider(provider: str) -> str:
    p = (provider or "").strip().lower()
    return _PROVIDER_DEFAULT_MODELS.get(p, "gpt-3.5-turbo")


def _llm_probe_payload(model: str) -> Dict[str, Any]:
    """Minimal chat request; mirrors quantAnalyzer's per-family reasoning switches.

    MiniMax-M3 needs ``reasoning_effort=low`` or thinking eats the completion
    budget; deepseek/qwen get thinking turned off (same as suppress_thinking).
    """
    payload: Dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": _LLM_PROBE_MAX_TOKENS,
        "temperature": 0,
    }
    lowered = model.lower()
    if lowered.startswith("minimax-m3"):
        payload["reasoning_effort"] = os.getenv("LLM_REASONING_EFFORT", "low") or "low"
    elif lowered.startswith("deepseek"):
        payload["reasoning_effort"] = "none"
    elif lowered.startswith(("qwen", "qwq")):
        payload["enable_thinking"] = False
    return payload


def _llm_probe_error_label(status: int) -> str:
    if status in (401, 403):
        return "API 密钥无效或无权限"
    if status == 402:
        return "余额不足"
    if status == 429:
        return "额度用尽或触发限流"
    if status == 404:
        return "base_url 或模型名不存在"
    if status == 400:
        return "请求被拒绝（模型名或参数不兼容）"
    if status >= 500:
        return "上游服务异常"
    return f"HTTP {status}"


def _extract_llm_error(body_text: str) -> str:
    """Pull a human-readable message out of common provider error shapes."""
    text = (body_text or "").strip()
    if not text:
        return ""
    try:
        data = json.loads(text)
    except Exception:
        return text[:300]
    if isinstance(data, dict):
        err = data.get("error")
        candidates = [
            err.get("message") if isinstance(err, dict) else None,
            data.get("message"),
            (data.get("base_resp") or {}).get("status_msg")
            if isinstance(data.get("base_resp"), dict) else None,
            err if isinstance(err, str) else None,
            data.get("detail") if isinstance(data.get("detail"), str) else None,
        ]
        for item in candidates:
            if item:
                return str(item)[:300]
    return text[:300]


def probe_llm_config(config: Dict[str, Any]) -> Dict[str, Any]:
    """Verify a saved LLM config by sending one minimal chat completion.

    Never returns the api_key. Failure reasons are mapped from the HTTP status
    (401/402/429/404/...) so the UI can show why an account is unusable.
    """
    provider = str(config.get("provider") or "").strip()
    api_key = str(config.get("api_key") or "").strip()
    raw_model = str(config.get("model") or "")
    model = raw_model.strip() or _default_model_for_provider(provider)
    base_url = (
        str(config.get("base_url") or "").strip().rstrip("/")
        or _default_base_url_for_provider(provider)
    )
    result: Dict[str, Any] = {
        "success": False,
        "message": "",
        "provider": provider,
        "model": model,
        "base_url": base_url,
        "status_code": None,
        "latency_ms": None,
        "detail": None,
        "checked_at": datetime.utcnow().isoformat() + "Z",
    }
    if not api_key:
        result["message"] = "配置缺少 API 密钥"
        return result

    url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = _llm_probe_payload(model)

    started = time.perf_counter()
    try:
        response = requests.post(
            url, headers=headers, json=payload, timeout=_LLM_PROBE_TIMEOUT_SEC
        )
    except requests.exceptions.Timeout:
        result["latency_ms"] = int((time.perf_counter() - started) * 1000)
        result["message"] = f"请求超时（{_LLM_PROBE_TIMEOUT_SEC:.0f}s）：{url}"
        return result
    except requests.exceptions.RequestException as exc:
        result["latency_ms"] = int((time.perf_counter() - started) * 1000)
        result["message"] = f"网络请求失败：{str(exc)[:200]}"
        result["detail"] = str(exc)[:300]
        return result

    result["latency_ms"] = int((time.perf_counter() - started) * 1000)
    result["status_code"] = response.status_code
    body_text = (response.text or "")[:2000]
    if api_key:
        body_text = body_text.replace(api_key, "***")

    if response.status_code != 200:
        detail = _extract_llm_error(body_text)
        result["detail"] = detail
        result["message"] = (
            f"HTTP {response.status_code}"
            f"（{_llm_probe_error_label(response.status_code)}）：{detail}"
        )
        return result

    try:
        data = response.json()
    except Exception:
        result["message"] = "HTTP 200 但响应不是 JSON（base_url 可能指向了普通网页）"
        result["detail"] = body_text[:300]
        return result
    if not isinstance(data, dict) or not isinstance(data.get("choices"), list):
        result["message"] = "HTTP 200 但不是 OpenAI 兼容的 chat 响应（缺少 choices）"
        result["detail"] = body_text[:300]
        return result

    choice = data["choices"][0] if data["choices"] else {}
    finish_reason = choice.get("finish_reason") if isinstance(choice, dict) else None
    result["success"] = True
    message = f"连接成功（{model}，{result['latency_ms']}ms）"
    if finish_reason == "length":
        message += f"；finish_reason=length（输出吃满 max_tokens={_LLM_PROBE_MAX_TOKENS}）"
    if raw_model != model:
        message += f"；模型名首尾空格已忽略（{raw_model!r} → {model!r}）"
    result["message"] = message
    return result

class UpdateProfileRequest(BaseModel):
    full_name: Optional[str] = None

class UpdateEmailRequest(BaseModel):
    email: EmailStr

class ChangePasswordRequest(BaseModel):
    old_password: str
    new_password: str

class ForgotPasswordRequest(BaseModel):
    email: EmailStr

class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str

class TwoFactorRequest(BaseModel):
    enabled: bool

class TestLLMRequest(BaseModel):
    provider: str
    api_key: str
    base_url: Optional[str] = None
    model: Optional[str] = None

class LLMConfigRequest(BaseModel):
    """创建或更新LLM配置"""
    name: str
    provider: str
    api_key: Optional[str] = None  # 更新时可选
    base_url: Optional[str] = None
    model: Optional[str] = None

class LLMConfigResponse(BaseModel):
    """LLM配置响应"""
    id: str
    name: str
    provider: str
    base_url: Optional[str] = None
    model: Optional[str] = None
    created_at: Optional[datetime] = None

security = HTTPBearer()

def send_verification_email(email: str, username: str):
    """发送邮箱验证邮件"""
    # 创建验证令牌
    verification_data = {
        "email": email,
        "username": username,
        "exp": datetime.utcnow() + timedelta(hours=24)  # 24小时有效
    }
    verification_token = jwt.encode(verification_data, EMAIL_VERIFICATION_SECRET, algorithm=ALGORITHM)
    
    # 与自助激活一样：可指向「前端 + 调 API」或直链 API；这里直链 API 以兼容无前端场景
    base = os.getenv("API_PUBLIC_URL", "").rstrip("/")
    if not base:
        use_https = os.getenv("USE_HTTPS", "false").lower() == "true"
        public_host = os.getenv("PUBLIC_HOST", "localhost")
        scheme = "https" if use_https else "http"
        port = os.getenv("PUBLIC_API_PORT", "").strip()
        host_part = f"{public_host}:{port}" if port else public_host
        base = f"{scheme}://{host_part}"
    verification_link = f"{base}/api/user/verify-email?token={verification_token}"
    
    # 发送邮件的逻辑 (这里使用伪代码，实际需要配置邮件服务器)
    try:
        # 邮件内容
        msg = MIMEMultipart()
        msg['Subject'] = '邮箱验证 - 请验证您的邮箱地址'
        msg['From'] = os.getenv('SMTP_FROM_EMAIL', 'noreply@yourdomain.com')
        msg['To'] = email
        
        body = f"""
        您好 {username}，
        
        感谢您注册我们的服务。请点击以下链接验证您的邮箱地址：
        
        {verification_link}
        
        此链接将在24小时后过期。
        
        如果您没有注册我们的服务，请忽略此邮件。
        
        此致，
        服务团队
        """
        
        msg.attach(MIMEText(body, 'plain', 'utf-8'))
        
        # 发送邮件 (需要配置SMTP服务器)
        smtp_server = os.getenv('SMTP_SERVER', 'localhost')
        smtp_port = int(os.getenv('SMTP_PORT', '587'))
        smtp_username = os.getenv('SMTP_USERNAME')
        smtp_password = os.getenv('SMTP_PASSWORD')
        
        with smtplib.SMTP(smtp_server, smtp_port) as server:
            server.starttls()
            server.login(smtp_username, smtp_password)
            server.send_message(msg)
            
        return True
    except Exception as e:
        print(f"发送验证邮件失败: {str(e)}")
        return False

@router.get("/profile")
def get_user_profile(current_user: dict = Depends(get_current_active_user)):
    """获取用户完整资料"""
    return {
        "success": True,
        "user": {
            "id": current_user.get("id"),
            "username": current_user.get("username"),
            "email": current_user.get("email"),
            "full_name": current_user.get("full_name"),
            "email_verified": current_user.get("email_verified", False),
            "is_active": current_user.get("is_active", True),
            "is_admin": current_user.get("is_admin", False),
            "created_at": current_user.get("created_at"),
            "last_login": current_user.get("last_login"),
            "llm_provider": current_user.get("llm_provider"),
            "llm_base_url": current_user.get("llm_base_url"),
            "llm_model": current_user.get("llm_model"),
            "enable_analytics": current_user.get("enable_analytics", True),
            # 库里可能是 ObjectId 也可能是 str（见 _llm_config_ids_equal 的兼容说明）：
            # 原样返回 ObjectId 会让 FastAPI 的 jsonable_encoder 抛
            # "'ObjectId' object is not iterable"，整个 /profile 变 500。
            "active_llm_config_id": _llm_config_id_str(current_user.get("active_llm_config_id")) or None,
            "service_level": current_user.get("service_level", "free"),
        }
    }

@router.put("/profile")
def update_user_profile(
    request: UpdateProfileRequest, 
    current_user: dict = Depends(get_current_active_user)
):
    """更新用户资料"""
    update_data = {}
    
    if request.full_name is not None:
        update_data["full_name"] = request.full_name
    
    result = users_collection.update_one(
        {"_id": ObjectId(current_user["id"])},
        {"$set": update_data}
    )
    
    if result.modified_count > 0:
        return {"success": True, "message": "个人资料更新成功"}
    else:
        return {"success": True, "message": "个人资料可能未发生改变"}

@router.put("/email")
def update_user_email(
    request: UpdateEmailRequest,
    current_user: dict = Depends(get_current_active_user),
    background_tasks: BackgroundTasks = BackgroundTasks()
):
    """更新用户邮箱并发送验证邮件"""
    # 检查邮箱是否已被其他用户使用
    existing_user = users_collection.find_one({"email": request.email})
    if existing_user and str(existing_user["_id"]) != current_user["id"]:
        raise HTTPException(status_code=400, detail="该邮箱已被其他用户使用")
    
    # 更新用户邮箱，标记为未验证
    result = users_collection.update_one(
        {"_id": ObjectId(current_user["id"])},
        {"$set": {
            "email": request.email,
            "email_verified": False
        }}
    )
    
    if result.modified_count > 0:
        # 在后台发送验证邮件
        background_tasks.add_task(send_verification_email, request.email, current_user["username"])
        return {
            "success": True, 
            "message": "邮箱地址已更新，请查收验证邮件",
            "email_verified": False
        }
    else:
        raise HTTPException(status_code=400, detail="邮箱更新失败")

@router.post("/resend-verification")
def resend_verification_email(
    current_user: dict = Depends(get_current_active_user),
    background_tasks: BackgroundTasks = BackgroundTasks()
):
    """重新发送验证邮件"""
    background_tasks.add_task(send_verification_email, current_user["email"], current_user["username"])
    return {"success": True, "message": "验证邮件已重新发送"}

@router.get("/verify-email")
def verify_email(token: str):
    """验证邮箱地址"""
    try:
        # 解码验证令牌
        payload = jwt.decode(token, EMAIL_VERIFICATION_SECRET, algorithms=[ALGORITHM])
        email = payload.get("email")
        username = payload.get("username")
        
        if not email or not username:
            raise HTTPException(status_code=400, detail="验证令牌无效")
        
        # 更新用户邮箱验证状态
        result = users_collection.update_one(
            {"username": username, "email": email},
            {"$set": {"email_verified": True}}
        )
        
        if result.modified_count > 0:
            return {"success": True, "message": "邮箱验证成功"}
        else:
            raise HTTPException(status_code=400, detail="用户信息不匹配，验证失败")
            
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=400, detail="验证链接已过期")
    except jwt.JWTError:
        raise HTTPException(status_code=400, detail="验证令牌无效")

def send_password_reset_email(email: str, username: str):
    """发送密码重置邮件"""
    # 创建重置令牌
    reset_data = {
        "email": email,
        "username": username,
        "purpose": "password_reset",
        "exp": datetime.utcnow() + timedelta(hours=1)  # 1小时有效
    }
    reset_token = jwt.encode(reset_data, EMAIL_VERIFICATION_SECRET, algorithm=ALGORITHM)
    
    # 构建重置链接
    frontend_url = os.getenv("FRONTEND_URL", "http://localhost:5173")
    reset_link = f"{frontend_url}/reset-password?token={reset_token}"
    
    try:
        msg = MIMEMultipart()
        msg['Subject'] = '密码重置 - 重置您的账户密码'
        msg['From'] = os.getenv('SMTP_FROM_EMAIL', 'noreply@yourdomain.com')
        msg['To'] = email
        
        body = f"""
        您好 {username}，
        
        我们收到了重置您账户密码的请求。请点击以下链接重置密码：
        
        {reset_link}
        
        此链接将在1小时后过期。
        
        如果您没有请求重置密码，请忽略此邮件，您的密码不会被更改。
        
        此致，
        服务团队
        """
        
        msg.attach(MIMEText(body, 'plain', 'utf-8'))
        
        smtp_server = os.getenv('SMTP_SERVER', 'localhost')
        smtp_port = int(os.getenv('SMTP_PORT', '587'))
        smtp_username = os.getenv('SMTP_USERNAME')
        smtp_password = os.getenv('SMTP_PASSWORD')
        
        with smtplib.SMTP(smtp_server, smtp_port) as server:
            server.starttls()
            server.login(smtp_username, smtp_password)
            server.send_message(msg)
            
        return True
    except Exception as e:
        print(f"发送密码重置邮件失败: {str(e)}")
        return False

@router.post("/forgot-password")
def forgot_password(
    request: ForgotPasswordRequest,
    background_tasks: BackgroundTasks = BackgroundTasks()
):
    """忘记密码 - 发送重置邮件"""
    # 查找用户
    user = users_collection.find_one({"email": request.email})
    
    # 无论用户是否存在，都返回成功（防止用户枚举攻击）
    if not user:
        return {"success": True, "message": "如果该邮箱已注册，您将收到密码重置邮件"}
    
    # 发送重置邮件
    background_tasks.add_task(send_password_reset_email, user["email"], user["username"])
    
    return {"success": True, "message": "如果该邮箱已注册，您将收到密码重置邮件"}

@router.post("/reset-password")
def reset_password(request: ResetPasswordRequest):
    """重置密码 - 通过邮件中的令牌"""
    from auth import get_password_hash
    
    try:
        # 解码重置令牌
        payload = jwt.decode(request.token, EMAIL_VERIFICATION_SECRET, algorithms=[ALGORITHM])
        
        # 验证令牌用途
        if payload.get("purpose") != "password_reset":
            raise HTTPException(status_code=400, detail="无效的重置令牌")
        
        email = payload.get("email")
        username = payload.get("username")
        
        if not email or not username:
            raise HTTPException(status_code=400, detail="重置令牌无效")
        
        # 检查新密码强度
        if len(request.new_password) < 8:
            raise HTTPException(status_code=400, detail="新密码长度不能少于8位")
        
        # 更新密码
        hashed_password = get_password_hash(request.new_password)
        result = users_collection.update_one(
            {"username": username, "email": email},
            {"$set": {"hashed_password": hashed_password}}
        )
        
        if result.modified_count > 0:
            return {"success": True, "message": "密码重置成功，请使用新密码登录"}
        else:
            raise HTTPException(status_code=400, detail="密码重置失败，用户信息不匹配")
            
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=400, detail="重置链接已过期，请重新申请")
    except jwt.JWTError:
        raise HTTPException(status_code=400, detail="重置令牌无效")

@router.post("/change-password")
def change_user_password(
    request: ChangePasswordRequest,
    current_user: dict = Depends(get_current_active_user)
):
    """修改用户密码"""
    from auth import verify_password, get_password_hash
    
    # 验证旧密码
    if not verify_password(request.old_password, current_user["hashed_password"]):
        raise HTTPException(status_code=400, detail="当前密码不正确")
    
    # 检查新密码强度
    if len(request.new_password) < 8:
        raise HTTPException(status_code=400, detail="新密码长度不能少于8位")
    
    # 更新密码
    hashed_new_password = get_password_hash(request.new_password)
    result = users_collection.update_one(
        {"_id": ObjectId(current_user["id"])},
        {"$set": {"hashed_password": hashed_new_password}}
    )
    
    if result.modified_count > 0:
        return {"success": True, "message": "密码修改成功"}
    else:
        raise HTTPException(status_code=400, detail="密码修改失败")

@router.put("/two-factor")
def update_two_factor(
    request: TwoFactorRequest,
    current_user: dict = Depends(get_current_active_user)
):
    """更新双因素认证设置"""
    result = users_collection.update_one(
        {"_id": ObjectId(current_user["id"])},
        {"$set": {"two_factor_enabled": request.enabled}}
    )
    
    status = "启用" if request.enabled else "禁用"
    if result.modified_count > 0:
        return {"success": True, "message": f"双因素认证{status}成功"}
    else:
        return {"success": True, "message": f"双因素认证{status}状态"}

@router.get("/security-settings")
def get_security_settings(current_user: dict = Depends(get_current_active_user)):
    """获取安全设置"""
    return {
        "success": True,
        "two_factor_enabled": current_user.get("two_factor_enabled", False)
    }

@router.put("/llm-config")
def update_llm_config(
    request: UpdateLLMConfigRequest,
    current_user: dict = Depends(get_current_active_user)
):
    """更新LLM配置"""
    update_data = {}
    
    if request.llm_provider is not None:
        update_data["llm_provider"] = request.llm_provider
    if request.llm_api_key is not None:
        update_data["llm_api_key"] = request.llm_api_key
    if request.llm_base_url is not None:
        update_data["llm_base_url"] = request.llm_base_url
    if request.llm_model is not None:
        update_data["llm_model"] = request.llm_model
    
    result = users_collection.update_one(
        {"_id": ObjectId(current_user["id"])},
        {"$set": update_data}
    )
    
    if result.modified_count > 0:
        return {"success": True, "message": "LLM配置更新成功"}
    else:
        return {"success": True, "message": "LLM配置可能未发生改变"}

# 同步版本的LLM配置测试
@router.post("/llm/test")
def test_llm_config_sync(request: TestLLMRequest):
    """测试LLM配置 - 同步版本"""
    try:
        # 验证基本参数
        if not request.provider or not request.api_key:
            return {"success": False, "message": "提供商和API密钥不能为空"}
        
        # 根据提供商设置API基础URL
        base_url = request.base_url
        if not base_url:
            if request.provider == "openai":
                base_url = "https://api.openai.com/v1"
            elif request.provider == "deepseek":
                base_url = "https://api.deepseek.com/v1"
            else:
                base_url = "https://api.openai.com/v1"  # 默认
        
        # 选择模型
        model = request.model
        if not model:
            if request.provider == "openai":
                model = "gpt-3.5-turbo"
            elif request.provider == "deepseek":
                model = "deepseek-chat"
            else:
                model = "gpt-3.5-turbo"
        
        # 发送测试请求
        import requests
        headers = {
            "Authorization": f"Bearer {request.api_key}",
            "Content-Type": "application/json"
        }
        
        payload = {
            "model": model,
            "messages": [
                {"role": "user", "content": "Hello, this is a test."}
            ],
            "max_tokens": 5
        }
        
        response = requests.post(
            f"{base_url}/chat/completions",
            headers=headers,
            json=payload,
            timeout=10
        )
        
        if response.status_code == 200:
            return {"success": True, "message": "LLM配置测试成功"}
        else:
            return {"success": False, "message": f"API调用失败: {response.status_code}"}
                
    except Exception as e:
        return {"success": False, "message": f"测试失败: {str(e)}"}


# LLM 配置管理端点
@router.get("/llm-configs")
def get_llm_configs(current_user: dict = Depends(get_current_active_user)):
    """获取用户的所有LLM配置"""
    try:
        # current_user["id"] 是字符串，需要转换为 ObjectId
        user = users_collection.find_one({"_id": ObjectId(current_user["id"])})
        if not user:
            raise HTTPException(status_code=404, detail="用户不存在")
        
        configs = user.get("llm_configs", [])
        if not isinstance(configs, list):
            configs = []

        result: List[Dict[str, Any]] = []
        for idx, config in enumerate(configs):
            if not isinstance(config, dict):
                _log.warning("llm_configs[%s] is not a dict, skipped", idx)
                continue
            rid = _llm_config_id_str(config.get("_id"))
            if not rid:
                _log.warning("llm_configs[%s] missing _id, skipped name=%r", idx, config.get("name"))
                continue
            item = {
                "id": rid,
                "name": config.get("name", ""),
                "provider": config.get("provider", ""),
                "base_url": config.get("base_url"),
                "model": config.get("model"),
            }
            ca = _safe_created_at_iso(config.get("created_at"))
            if ca:
                item["created_at"] = ca
            result.append(item)

        _log.debug("get_llm_configs: %s entries -> %s rows", len(configs), len(result))
        return result
    except HTTPException:
        raise
    except Exception as e:
        print(f"获取LLM配置失败: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"获取配置失败: {str(e)}")


@router.post("/llm-configs", response_model=LLMConfigResponse)
def create_llm_config(
    request: LLMConfigRequest,
    current_user: dict = Depends(get_current_active_user)
):
    """创建新的LLM配置"""
    try:
        if not request.name or not request.provider or not request.api_key:
            raise HTTPException(status_code=400, detail="配置名称、提供商和API密钥不能为空")
        
        new_config = {
            "_id": ObjectId(),
            "name": request.name,
            "provider": request.provider,
            "api_key": request.api_key,
            "base_url": request.base_url,
            "model": request.model,
            "created_at": datetime.utcnow()
        }
        
        result = users_collection.update_one(
            {"_id": ObjectId(current_user["id"])},
            {"$push": {"llm_configs": new_config}}
        )
        
        if result.modified_count > 0:
            return {
                "id": str(new_config["_id"]),
                "name": new_config["name"],
                "provider": new_config["provider"],
                "base_url": new_config["base_url"],
                "model": new_config["model"],
                "created_at": new_config["created_at"]
            }
        else:
            raise HTTPException(status_code=400, detail="创建配置失败")
    except HTTPException:
        raise
    except Exception as e:
        print(f"创建配置失败: {e}")
        raise HTTPException(status_code=500, detail=f"创建配置失败: {str(e)}")


@router.put("/llm-configs/{config_id}", response_model=LLMConfigResponse)
def update_llm_config(
    config_id: str,
    request: LLMConfigRequest,
    current_user: dict = Depends(get_current_active_user)
):
    """更新指定的LLM配置"""
    try:
        config_oid = ObjectId(config_id)
    except:
        raise HTTPException(status_code=400, detail="无效的配置ID")
    
    # 获取用户和配置
    user = users_collection.find_one({"_id": ObjectId(current_user["id"])})
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    
    # 查找配置（子文档 _id 可能是 ObjectId 或 str）
    config_index = None
    for i, cfg in enumerate(user.get("llm_configs", [])):
        if isinstance(cfg, dict) and _llm_config_ids_equal(cfg.get("_id"), config_id):
            config_index = i
            break

    if config_index is None:
        raise HTTPException(status_code=404, detail="配置不存在")
    
    # 准备更新数据
    update_data = {
        "name": request.name,
        "provider": request.provider,
    }
    
    if request.api_key:
        update_data["api_key"] = request.api_key
    
    if request.base_url is not None:
        update_data["base_url"] = request.base_url
    
    if request.model is not None:
        update_data["model"] = request.model
    
    # 按数组下标更新，避免子文档 _id 类型与查询条件不一致导致 matched=0
    result = users_collection.update_one(
        {"_id": ObjectId(current_user["id"])},
        {"$set": {f"llm_configs.{config_index}.{k}": v for k, v in update_data.items()}},
    )
    
    if result.modified_count > 0:
        # 获取更新后的配置
        user = users_collection.find_one({"_id": ObjectId(current_user["id"])})
        updated_config = None
        for cfg in user.get("llm_configs", []):
            if isinstance(cfg, dict) and _llm_config_ids_equal(cfg.get("_id"), config_id):
                updated_config = cfg
                break

        return {
            "id": _llm_config_id_str(updated_config["_id"]),
            "name": updated_config["name"],
            "provider": updated_config["provider"],
            "base_url": updated_config.get("base_url"),
            "model": updated_config.get("model"),
            "created_at": updated_config.get("created_at")
        }
    else:
        raise HTTPException(status_code=400, detail="更新配置失败")


@router.delete("/llm-configs/{config_id}")
def delete_llm_config(
    config_id: str,
    current_user: dict = Depends(get_current_active_user)
):
    """删除指定的LLM配置"""
    try:
        ObjectId(config_id)
    except Exception:
        raise HTTPException(status_code=400, detail="无效的配置ID")

    user = users_collection.find_one({"_id": ObjectId(current_user["id"])})
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")

    configs = list(user.get("llm_configs") or [])
    new_cfgs = [
        c
        for c in configs
        if isinstance(c, dict) and not _llm_config_ids_equal(c.get("_id"), config_id)
    ]
    if len(new_cfgs) == len(configs):
        raise HTTPException(status_code=404, detail="配置不存在")

    set_doc: Dict[str, Any] = {"llm_configs": new_cfgs}
    if _llm_config_ids_equal(user.get("active_llm_config_id"), config_id):
        set_doc["active_llm_config_id"] = None

    result = users_collection.update_one(
        {"_id": ObjectId(current_user["id"])},
        {"$set": set_doc},
    )

    if result.modified_count > 0 or result.matched_count > 0:
        return {"success": True, "message": "配置删除成功"}
    raise HTTPException(status_code=404, detail="配置不存在")


@router.post("/llm-configs/{config_id}/activate")
def activate_llm_config(
    config_id: str,
    current_user: dict = Depends(get_current_active_user)
):
    """激活指定的LLM配置"""
    try:
        ObjectId(config_id)
    except Exception:
        raise HTTPException(status_code=400, detail="无效的配置ID")

    # 验证配置存在
    user = users_collection.find_one({"_id": ObjectId(current_user["id"])})
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    
    config_exists = any(
        isinstance(cfg, dict) and _llm_config_ids_equal(cfg.get("_id"), config_id)
        for cfg in user.get("llm_configs", [])
    )
    if not config_exists:
        raise HTTPException(status_code=404, detail="配置不存在")

    # 检查是否已经激活（兼容 active_llm_config_id 存 ObjectId / str）
    if _llm_config_ids_equal(user.get("active_llm_config_id"), config_id):
        return {"success": True, "message": "该配置已经是激活状态"}
    
    # 激活配置
    result = users_collection.update_one(
        {"_id": ObjectId(current_user["id"])},
        {"$set": {"active_llm_config_id": config_id}}
    )
    
    if result.modified_count > 0:
        return {"success": True, "message": "配置激活成功"}
    else:
        raise HTTPException(status_code=400, detail="激活配置失败")

@router.post("/llm-configs/{config_id}/test")
def test_saved_llm_config(
    config_id: str,
    current_user: dict = Depends(get_current_active_user),
):
    """用已保存的配置真实调用一次 chat completion，验证账号是否有效。

    返回 ``success`` + 可读的 ``message``（401 密钥无效 / 402 余额不足 /
    429 额度限流 / 404 模型或 base_url 错等），API 密钥不会出现在响应里。
    """
    try:
        ObjectId(config_id)
    except Exception:
        raise HTTPException(status_code=400, detail="无效的配置ID")

    user = users_collection.find_one({"_id": ObjectId(current_user["id"])})
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")

    config = None
    for cfg in user.get("llm_configs") or []:
        if isinstance(cfg, dict) and _llm_config_ids_equal(cfg.get("_id"), config_id):
            config = cfg
            break
    if config is None:
        raise HTTPException(status_code=404, detail="配置不存在")

    return probe_llm_config(config)
