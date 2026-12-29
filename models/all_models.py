from pydantic import BaseModel, EmailStr, model_validator
from typing import Optional, List, Any, Dict, Literal
from datetime import datetime, timedelta

class UserBase(BaseModel):
    username: str
    email: EmailStr
    full_name: Optional[str] = None


class UserCreate(UserBase):
    password: str
    llm_provider: Optional[str] = None
    llm_api_key: Optional[str] = None
    llm_base_url: Optional[str] = None
    llm_model: Optional[str] = None

class UserLogin(BaseModel):
    username: str
    password: str
    # 图形验证码（GET /api/auth/captcha 获取）；内部服务用 X-Hermes-Quant-Key 免验证码
    captcha_id: Optional[str] = None
    captcha_code: Optional[str] = None

class ChangePasswordRequest(BaseModel):
    old_password: str
    new_password: str

class UserResponse(UserBase):
    id: str
    is_active: bool
    is_admin: bool = False
    service_level: Optional[str] = "free"
    created_at: datetime
    last_login: Optional[datetime] = None
    llm_provider: Optional[str] = None
    llm_api_key: Optional[str] = None  # This will not be returned to client for security
    llm_base_url: Optional[str] = None
    llm_model: Optional[str] = None
    enable_analytics: Optional[bool] = True
    active_llm_config_id: Optional[str] = None

class Token(BaseModel):
    access_token: str
    token_type: str
    user: UserResponse
    refresh_token: Optional[str] = None

class TokenData(BaseModel):
    username: Optional[str] = None

class LoginLog(BaseModel):
    user_id: str
    username: str
    ip_address: str
    user_agent: str
    login_time: datetime
    success: bool
    failure_reason: Optional[str] = None

class AdminAction(BaseModel):
    admin_id: str
    admin_username: str
    action: str
    target_user_id: Optional[str] = None
    target_username: Optional[str] = None
    details: str
    timestamp: datetime



class StockAnalysisRequest(BaseModel):
    symbol: str
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    prompt: Optional[str] = None  # <--- 补充这一行
    provider: Optional[str] = None   # <--- 补充
    model: Optional[str] = None      # <--- 补充
class MarketAnalysisRequest(BaseModel):
    type: Optional[str] = None
    date: Optional[str] = None
    force_refresh: Optional[bool] = False

# Add more models as needed for your API
class StockInfo(BaseModel):
    symbol: str
    name: str
    current: float
    change: float
    change_percent: float
    volume: int
    amount: float
    trade_date: str
    source: str

class WatchlistRequest(BaseModel):
    symbol: str

class WatchlistUpdateRequest(BaseModel):
    symbols: List[str]

class WatchlistStrategySetRequest(BaseModel):
    symbol: str
    strategy: str
    # None = 不修改已有 params（用于只切换 enabled 的场景）；dict = 合并到已有 params 上。
    params: Optional[Dict[str, Any]] = None
    # 显式要求删除的 params 键；合并语义下，未发送的键默认保留。
    deleted_keys: List[str] = []
    enabled: Optional[bool] = True
    # Bind the strategy to one securities account.  A user may own several
    # accounts (personal + strategy); without an explicit binding the
    # orchestrator only auto-binds when the user has exactly one.
    securities_account_id: Optional[str] = None
    # Disabling a strategy that still manages shares requires an explicit
    # decision: "clear" flattens the managed sleeve, "keep" leaves it alone.
    position_action: Optional[Literal["clear", "keep"]] = None
    # Only meaningful with position_action="clear": also cancel same-symbol
    # BUY signals that could fill after the strategy stops.
    cancel_pending_buys: bool = False

class WatchlistStrategyResponse(BaseModel):
    symbol: str
    strategy: str
    params: dict


class ThemeLagValidationSubscriptionUpsert(BaseModel):
    """订阅 quant_data 主题补涨验证结果更新（站内通知 + 可选邮件）。"""
    index_store_key: str
    enabled: bool = True

# --- Securities accounts ---
class SecuritiesAccountBase(BaseModel):
    broker: str
    account_id: str
    account_type: str = "real"  # real(真实账户) / simulated(模拟账户)
    # 券商侧模拟账户（如国金 QMT 模拟端）：仍是真实券商账户，走真实 QMT 执行，
    # 只是资金是券商给的模拟盘，业务层需要能把它和真金白银的实盘区分开。
    is_mock: bool = False

class SecuritiesAccountCreate(BaseModel):
    # 模拟账户的 broker 和 account_id 在后端自动生成，真实账户必须提供
    broker: Optional[str] = None
    account_id: Optional[str] = None
    account_type: str = "real"
    is_mock: Optional[bool] = False
    password: Optional[str] = None  # 模拟账户不需要密码
    initial_cash: Optional[float] = None  # 模拟账户初始资金，默认100万
    live_trading_enabled: bool = False
    risk_limits: Optional[Dict[str, Any]] = None
    fee_model: Optional[Dict[str, Any]] = None

class BrokerOptionCreate(BaseModel):
    name: str
    enabled: bool = True
    qmt_supported: bool = False
    sort_order: Optional[int] = None


class BrokerOptionUpdate(BaseModel):
    name: Optional[str] = None
    enabled: Optional[bool] = None
    qmt_supported: Optional[bool] = None
    sort_order: Optional[int] = None


class QmtClientCreate(BaseModel):
    name: str
    broker: str
    mailbox_root: Optional[str] = None
    enabled: bool = True
    sort_order: Optional[int] = None
    # Endpoint registry (2026-12-26): a QMT client may be a legacy bqbox
    # mailbox (file) or a shared-memory gateway endpoint (trade / quote).
    endpoint_kind: Optional[str] = None  # mailbox | trade_gateway | quote_gateway
    transport: Optional[str] = None  # file | shm
    node_id: Optional[str] = None  # Windows node hosting this endpoint (shm required)
    qmt_account_id: Optional[str] = None
    tag_prefix: Optional[str] = None
    config_path: Optional[str] = None
    terminal_name: Optional[str] = None
    log_dir: Optional[str] = None
    model_name: Optional[str] = None


class QmtClientUpdate(BaseModel):
    name: Optional[str] = None
    broker: Optional[str] = None
    mailbox_root: Optional[str] = None
    enabled: Optional[bool] = None
    sort_order: Optional[int] = None
    endpoint_kind: Optional[str] = None
    transport: Optional[str] = None
    node_id: Optional[str] = None
    qmt_account_id: Optional[str] = None
    tag_prefix: Optional[str] = None
    config_path: Optional[str] = None
    terminal_name: Optional[str] = None
    log_dir: Optional[str] = None
    model_name: Optional[str] = None


class TraderExecutorConfig(BaseModel):
    qmt_account_id: Optional[str] = None
    qmt_mailbox_root: Optional[str] = None
    trader_client_id: Optional[str] = None
    trader_container_name: Optional[str] = None
    auto_manage: Optional[bool] = None
    executor_transport: Optional[str] = None  # qmt_bridge_file | qmt_shm
    executor_node_id: Optional[str] = None  # Windows node owning shm executor
    qmt_shm_tag: Optional[str] = None
    qmt_shm_config: Optional[str] = None
    qmt_shm_allow_orders: Optional[bool] = None


class SecuritiesAccountUpdate(BaseModel):
    broker: Optional[str] = None
    account_id: Optional[str] = None
    password: Optional[str] = None
    account_type: Optional[str] = None
    is_mock: Optional[bool] = None
    live_trading_enabled: Optional[bool] = None
    risk_limits: Optional[Dict[str, Any]] = None
    fee_model: Optional[Dict[str, Any]] = None

class SecuritiesAccountResponse(SecuritiesAccountBase):
    id: str
    created_at: datetime
    updated_at: Optional[datetime] = None
    initial_cash: Optional[float] = None  # 模拟账户显示初始资金
    live_trading_enabled: bool = False
    risk_limits: Optional[Dict[str, Any]] = None
    fee_model: Optional[Dict[str, Any]] = None
    # End-to-end readiness (permission + executor mapping + fresh heartbeats).
    trading_ready: Optional[bool] = None
    trading_status: Optional[str] = None
    trading_status_reason: Optional[str] = None
    mapping_complete: Optional[bool] = None
    executor_transport: Optional[str] = None
    executor_node_id: Optional[str] = None
    qmt_shm_tag: Optional[str] = None
    qmt_shm_allow_orders: Optional[bool] = None
    node_online: Optional[bool] = None
    instance_state: Optional[str] = None
    worker_seen_at: Optional[float] = None
    broker_ok_at: Optional[float] = None
    account_synced_at: Optional[float] = None






class UpdateLLMConfigRequest(BaseModel):
    llm_provider: Optional[str] = None
    llm_api_key: Optional[str] = None
    llm_base_url: Optional[str] = None
    llm_model: Optional[str] = None
