"""One-time SSO codes for the DSH research workbench.

The dashboard (quant JWT) mints a short-lived code; the DSH gateway exchanges
it server-to-server with the internal key and creates its own poc_session.
The code is stored as a SHA-256 hash, is single-use, and expires in 60s.
"""

from __future__ import annotations

import hashlib
import os
import secrets
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from auth import (
    create_access_token,
    get_current_active_user,
    require_hermes_quant_internal_key,
)
from db import db

router = APIRouter()
_INDEX_READY = False
CODE_TTL_SECONDS = 60
MCP_ACCESS_TOKEN_EXPIRE_MINUTES = int(
    os.getenv("MCP_ACCESS_TOKEN_EXPIRE_MINUTES", "43200")
)
MAX_HANDOFF_PROMPT_CHARS = 32000


class CodeRequest(BaseModel):
    prompt: str = ""


class ExchangeRequest(BaseModel):
    code: str


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def _ensure_index() -> None:
    global _INDEX_READY
    if _INDEX_READY:
        return
    try:
        db["sso_codes"].create_index("expires_at", expireAfterSeconds=0)
        _INDEX_READY = True
    except Exception:
        # The exchange query still enforces expiry; the TTL index is cleanup.
        pass


@router.get("/system/dsh-url")
def get_dsh_url(
    request: Request,
    current_user: Dict[str, Any] = Depends(get_current_active_user),
):
    """Return the DSH gateway URL appropriate for the caller's host.

    Local dashboard users get 127.0.0.1:3090; remote users (MacBook/tailnet)
    must not be sent a loopback URL.
    """
    host = (
        request.headers.get("x-forwarded-host")
        or request.headers.get("host")
        or ""
    ).split(":")[0].strip().lower()
    local_hosts = {"localhost", "127.0.0.1", "::1", "host.docker.internal"}
    if host in local_hosts:
        url = os.getenv("DSH_LOCAL_URL", "http://127.0.0.1:3090/")
    else:
        url = os.getenv(
            "DSH_PUBLIC_URL", "https://quantworks.tail6f0fc3.ts.net/"
        )
    return {"success": True, "dsh_url": url.rstrip("/") + "/", "host": host}


@router.post("/sso/dsh-code")
def create_dsh_code(
    body: Optional[CodeRequest] = None,
    current_user: Dict[str, Any] = Depends(get_current_active_user),
):
    """Mint a one-time code the DSH gateway can exchange for a session.

    An optional ``prompt`` is handed to the DSH browser client so it can
    prefill a draft, and a fresh MCP user token is issued at exchange time so
    workspace (re)creation does not require a password login.
    """
    _ensure_index()
    code = secrets.token_urlsafe(32)
    now = datetime.utcnow()
    prompt = (body.prompt if body else "").strip()
    if len(prompt) > MAX_HANDOFF_PROMPT_CHARS:
        prompt = prompt[:MAX_HANDOFF_PROMPT_CHARS]
    db["sso_codes"].insert_one(
        {
            "code_hash": _hash(code),
            "username": current_user.get("username"),
            "user_id": str(current_user.get("id") or current_user.get("_id") or ""),
            "prompt": prompt,
            "created_at": now,
            "expires_at": now + timedelta(seconds=CODE_TTL_SECONDS),
            "used_at": None,
        }
    )
    return {"success": True, "code": code, "expires_in": CODE_TTL_SECONDS}


@router.post("/sso/dsh-exchange")
def exchange_dsh_code(
    body: ExchangeRequest,
    _: bool = Depends(require_hermes_quant_internal_key),
):
    """Consume a code (single-use) and return its username, prompt and MCP token."""
    now = datetime.utcnow()
    doc = db["sso_codes"].find_one_and_update(
        {
            "code_hash": _hash(body.code),
            "used_at": None,
            "expires_at": {"$gt": now},
        },
        {"$set": {"used_at": now}},
    )
    if not doc:
        return {"success": False, "error": "invalid_or_expired_code"}
    username = doc.get("username")
    if not username:
        return {"success": False, "error": "invalid_code_subject"}
    user_token = create_access_token(
        data={"sub": username},
        expires_delta=timedelta(minutes=MCP_ACCESS_TOKEN_EXPIRE_MINUTES),
    )
    return {
        "success": True,
        "username": username,
        "user_id": doc.get("user_id"),
        "user_token": user_token,
        "prompt": doc.get("prompt") or "",
    }
