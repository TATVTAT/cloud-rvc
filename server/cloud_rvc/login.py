"""密码登录（SPAKE2），见 docs/protocol.md。"""

from __future__ import annotations

import hashlib
import hmac
import re

from spake2 import SPAKE2_A, SPAKE2_B

IDS = {"idA": b"cloud-rvc client", "idB": b"cloud-rvc server"}
LETTERS = "abcdefghjkmnpqrstuvwxyz23456789"  # 不含易混淆的 i l o 0 1


def canonical(password: str) -> bytes:
    """自动生成的密码不区分大小写，可省略连字符。"""
    password = password.strip()
    plain = re.sub(r"[-\s]", "", password).lower()
    return (plain if re.fullmatch(f"[{LETTERS}]{{12}}", plain) else password).encode()


def confirmation(key: bytes, side: str, fingerprint: str) -> str:
    return hmac.new(key, f"cloud-rvc {side} {fingerprint}".encode(), hashlib.sha256).hexdigest()


def client_side(password: str) -> SPAKE2_A:
    return SPAKE2_A(canonical(password), **IDS)


def server_side(password: str) -> SPAKE2_B:
    return SPAKE2_B(canonical(password), **IDS)
