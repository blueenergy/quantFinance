"""登录图形验证码。

生成一次性图形验证码（PNG），挑战状态存 MongoDB ``login_captchas``：
- 5 分钟过期，``expires_at`` TTL 索引自动清理；
- 校验采用 ``find_one_and_update`` 原子消费，多 uvicorn worker 下也只会
  成功使用一次；
- 只保存 ``sha256(captcha_id:code)``，不落明文答案。

渲染用纯标准库（5x7 点阵字模 + zlib 手写 PNG），不引入 Pillow 等新依赖。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import random
import secrets
import struct
import threading
import zlib
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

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

# 5x7 点阵字模（只覆盖 CAPTCHA_ALPHABET 里的字符）
_GLYPHS = {
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "C": ("01110", "10001", "10000", "10000", "10000", "10001", "01110"),
    "D": ("11110", "10001", "10001", "10001", "10001", "10001", "11110"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "G": ("01110", "10001", "10000", "10111", "10001", "10001", "01111"),
    "H": ("10001", "10001", "10001", "11111", "10001", "10001", "10001"),
    "J": ("00111", "00010", "00010", "00010", "00010", "10010", "01100"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "L": ("10000", "10000", "10000", "10000", "10000", "10000", "11111"),
    "M": ("10001", "11011", "10101", "10101", "10001", "10001", "10001"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "10001"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "Q": ("01110", "10001", "10001", "10001", "10101", "10010", "01101"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "V": ("10001", "10001", "10001", "10001", "10001", "01010", "00100"),
    "W": ("10001", "10001", "10001", "10101", "10101", "11011", "10001"),
    "X": ("10001", "10001", "01010", "00100", "01010", "10001", "10001"),
    "Y": ("10001", "10001", "01010", "00100", "00100", "00100", "00100"),
    "Z": ("11111", "00001", "00010", "00100", "01000", "10000", "11111"),
    "2": ("01110", "10001", "00001", "00010", "00100", "01000", "11111"),
    "3": ("11110", "00001", "00001", "01110", "00001", "00001", "11110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("00110", "01000", "10000", "11110", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00010", "01100"),
}
_GLYPH_SCALE = 4
_GLYPH_W = 5 * _GLYPH_SCALE
_GLYPH_H = 7 * _GLYPH_SCALE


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


def _set_pixel(rows, x: int, y: int, color) -> None:
    if 0 <= x < CAPTCHA_WIDTH and 0 <= y < CAPTCHA_HEIGHT:
        off = x * 3
        rows[y][off : off + 3] = bytes(color)


def _draw_line(rows, x0: int, y0: int, x1: int, y1: int, color, thickness: int = 1) -> None:
    dx = abs(x1 - x0)
    sx = 1 if x0 < x1 else -1
    dy = -abs(y1 - y0)
    sy = 1 if y0 < y1 else -1
    err = dx + dy
    while True:
        for t in range(thickness):
            _set_pixel(rows, x0 + t, y0, color)
        if x0 == x1 and y0 == y1:
            break
        e2 = 2 * err
        if e2 >= dy:
            err += dy
            x0 += sx
        if e2 <= dx:
            err += dx
            y0 += sy


def _draw_char(rows, ch: str, x: int, y: int, color, shear: float) -> None:
    glyph = _GLYPHS[ch]
    scale = _GLYPH_SCALE
    for gy, line in enumerate(glyph):
        shift = int(round((gy - 3) * shear))
        for gx, bit in enumerate(line):
            if bit != "1":
                continue
            px = x + gx * scale + shift
            py = y + gy * scale
            for dy in range(scale):
                for dx in range(scale):
                    _set_pixel(rows, px + dx, py + dy, color)


def _encode_png(rows) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    raw = b"".join(b"\x00" + bytes(row) for row in rows)
    header = struct.pack(">IIBBBBB", CAPTCHA_WIDTH, CAPTCHA_HEIGHT, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


def render_captcha_png(code: str) -> bytes:
    """画一张带干扰线/噪点/字符错位的验证码 PNG。"""
    rng = random.Random(secrets.randbits(64))
    bg = (rng.randint(235, 255), rng.randint(235, 255), rng.randint(235, 255))
    rows = [bytearray(bytes(bg) * CAPTCHA_WIDTH) for _ in range(CAPTCHA_HEIGHT)]

    # 背景干扰线
    for _ in range(6):
        color = (rng.randint(150, 220), rng.randint(150, 220), rng.randint(150, 220))
        _draw_line(
            rows,
            rng.randint(0, CAPTCHA_WIDTH - 1),
            rng.randint(0, CAPTCHA_HEIGHT - 1),
            rng.randint(0, CAPTCHA_WIDTH - 1),
            rng.randint(0, CAPTCHA_HEIGHT - 1),
            color,
            thickness=rng.randint(1, 2),
        )

    # 噪点
    for _ in range(80):
        color = (rng.randint(120, 210), rng.randint(120, 210), rng.randint(120, 210))
        _set_pixel(
            rows,
            rng.randint(0, CAPTCHA_WIDTH - 1),
            rng.randint(0, CAPTCHA_HEIGHT - 1),
            color,
        )

    # 字符：等距 + 随机抖动 / 倾斜 / 颜色
    gap = rng.randint(4, 7)
    total_w = len(code) * _GLYPH_W + max(len(code) - 1, 0) * gap
    start_x = max(3, (CAPTCHA_WIDTH - total_w) // 2 + rng.randint(-3, 3))
    for i, ch in enumerate(code):
        color = (
            rng.randint(20, 110),
            rng.randint(20, 110),
            rng.randint(20, 110),
        )
        x = start_x + i * (_GLYPH_W + gap) + rng.randint(-2, 2)
        y = rng.randint(3, CAPTCHA_HEIGHT - _GLYPH_H - 3)
        shear = rng.choice((-0.5, -0.25, 0.0, 0.25, 0.5))
        _draw_char(rows, ch, x, y, color, shear)

    # 前景细干扰线
    for _ in range(3):
        color = (rng.randint(110, 190), rng.randint(110, 190), rng.randint(110, 190))
        _draw_line(
            rows,
            rng.randint(0, 20),
            rng.randint(0, CAPTCHA_HEIGHT - 1),
            rng.randint(CAPTCHA_WIDTH - 20, CAPTCHA_WIDTH - 1),
            rng.randint(0, CAPTCHA_HEIGHT - 1),
            color,
            thickness=1,
        )

    return _encode_png(rows)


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
