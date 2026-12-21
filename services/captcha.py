"""登录图形验证码。

生成一次性图形验证码（PNG），挑战状态存 MongoDB ``login_captchas``：
- 5 分钟过期，``expires_at`` TTL 索引自动清理；
- 校验采用 ``find_one_and_update`` 原子消费，多 uvicorn worker 下也只会
  成功使用一次；
- 只保存 ``sha256(captcha_id:code)``，不落明文答案。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import logging
import os
import random
import secrets
import threading
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from PIL import Image, ImageDraw, ImageFont

from db import db

logger = logging.getLogger(__name__)

CAPTCHA_TTL_SECONDS = int(os.getenv("LOGIN_CAPTCHA_TTL_SECONDS", "300"))
CAPTCHA_LENGTH = 4
CAPTCHA_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CAPTCHA_WIDTH = 120
CAPTCHA_HEIGHT = 44

captchas_collection = db["login_captchas"]

_index_lock = threading.Lock()
_index_ready = False
_font_cache: Dict[int, Any] = {}


def _ensure_indexes() -> None:
    global _index_ready
    if _index_ready:
        return
    with _index_lock:
        if _index_ready:
            return
        try:
            create_index = getattr(captchas_collection, "create_index", None)
            if callable(create_index):
                create_index("expires_at", expireAfterSeconds=0)
            _index_ready = True
        except Exception:
            logger.warning("captcha: failed to ensure TTL index", exc_info=True)


def _new_code() -> str:
    return "".join(secrets.choice(CAPTCHA_ALPHABET) for _ in range(CAPTCHA_LENGTH))


def _hash_code(captcha_id: str, code: str) -> str:
    normalized = code.strip().upper()
    return hashlib.sha256(f"{captcha_id}:{normalized}".encode("utf-8")).hexdigest()


def _get_font(size: int):
    if size in _font_cache:
        return _font_cache[size]
    try:
        font = ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1
        font = ImageFont.load_default()
    _font_cache[size] = font
    return font


def render_captcha_png(code: str) -> bytes:
    """用 Pillow 画一张带干扰线/噪点/旋转字符的验证码 PNG。"""
    rng = random.Random(secrets.randbits(64))
    bg = (rng.randint(235, 255), rng.randint(235, 255), rng.randint(235, 255))
    img = Image.new("RGB", (CAPTCHA_WIDTH, CAPTCHA_HEIGHT), bg)
    draw = ImageDraw.Draw(img)

    # 背景干扰线
    for _ in range(6):
        color = (rng.randint(150, 220), rng.randint(150, 220), rng.randint(150, 220))
        draw.line(
            [
                (rng.randint(0, CAPTCHA_WIDTH), rng.randint(0, CAPTCHA_HEIGHT)),
                (rng.randint(0, CAPTCHA_WIDTH), rng.randint(0, CAPTCHA_HEIGHT)),
            ],
            fill=color,
            width=rng.randint(1, 2),
        )

    # 噪点
    for _ in range(80):
        x = rng.randint(0, CAPTCHA_WIDTH - 1)
        y = rng.randint(0, CAPTCHA_HEIGHT - 1)
        color = (rng.randint(120, 210), rng.randint(120, 210), rng.randint(120, 210))
        draw.point((x, y), fill=color)

    font = _get_font(28)
    cell_w = (CAPTCHA_WIDTH - 10) // max(len(code), 1)
    for i, ch in enumerate(code):
        tile = Image.new("RGBA", (cell_w + 10, CAPTCHA_HEIGHT), (0, 0, 0, 0))
        tdraw = ImageDraw.Draw(tile)
        color = (
            rng.randint(20, 110),
            rng.randint(20, 110),
            rng.randint(20, 110),
            255,
        )
        bbox = tdraw.textbbox((0, 0), ch, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        tx = (tile.width - tw) / 2 - bbox[0]
        ty = (tile.height - th) / 2 - bbox[1]
        tdraw.text((tx, ty), ch, font=font, fill=color)
        tile = tile.rotate(
            rng.randint(-25, 25),
            resample=Image.Resampling.BICUBIC,
            expand=True,
        )
        x = 5 + i * cell_w + (cell_w - tile.width) // 2 + rng.randint(-2, 2)
        y = (CAPTCHA_HEIGHT - tile.height) // 2 + rng.randint(-3, 3)
        img.paste(tile, (x, y), tile)

    # 前景细干扰线
    for _ in range(2):
        color = (rng.randint(100, 190), rng.randint(100, 190), rng.randint(100, 190))
        draw.line(
            [
                (rng.randint(0, 20), rng.randint(0, CAPTCHA_HEIGHT)),
                (rng.randint(CAPTCHA_WIDTH - 20, CAPTCHA_WIDTH), rng.randint(0, CAPTCHA_HEIGHT)),
            ],
            fill=color,
            width=1,
        )

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def create_captcha() -> Dict[str, Any]:
    """生成并存储一道验证码，返回给前端的 challenge。"""
    _ensure_indexes()
    code = _new_code()
    captcha_id = secrets.token_urlsafe(24)
    now = datetime.utcnow()
    expires_at = now + timedelta(seconds=CAPTCHA_TTL_SECONDS)
    captchas_collection.insert_one(
        {
            "_id": captcha_id,
            "code_hash": _hash_code(captcha_id, code),
            "created_at": now,
            "expires_at": expires_at,
            "used": False,
        }
    )
    png = render_captcha_png(code)
    return {
        "captcha_id": captcha_id,
        "image": "data:image/png;base64," + base64.b64encode(png).decode("ascii"),
        "expires_in": CAPTCHA_TTL_SECONDS,
    }


def verify_captcha(captcha_id: Optional[str], captcha_code: Optional[str]) -> bool:
    """校验并一次性消费验证码；无论对错该 challenge 都会被作废。"""
    if not captcha_id or not captcha_code:
        return False
    if len(captcha_id) > 128 or len(captcha_code) > 16:
        return False

    now = datetime.utcnow()
    try:
        doc = captchas_collection.find_one_and_update(
            {
                "_id": captcha_id,
                "used": False,
                "expires_at": {"$gt": now},
            },
            {"$set": {"used": True, "used_at": now}},
        )
    except Exception:
        logger.warning("captcha: verify lookup failed", exc_info=True)
        return False

    if not doc:
        return False

    expected = str(doc.get("code_hash") or "")
    if not expected:
        return False
    provided = _hash_code(captcha_id, captcha_code)
    return hmac.compare_digest(expected, provided)
