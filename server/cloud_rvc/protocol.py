"""通信格式，见 docs/protocol.md。"""

from __future__ import annotations

import struct
from dataclasses import dataclass

VERSION = 1
RATE = 48000
FRAME = 960  # 20 ms
STREAM_PATH = "/v1/stream"
MAX_MESSAGE = 16 * 1024

KIND_AUDIO = 1
FLAG_MUTED = 1  # 没有变声结果，内容为静音

_HEADER = struct.Struct(">BBIQ")
HEADER_SIZE = _HEADER.size

CLOSE_REPLACED = 4001
CLOSE_BAD_MESSAGE = 4002
CLOSE_KEY_RESET = 4003


class ProtocolError(ValueError):
    pass


def pack_audio(seq: int, ts: int, payload: bytes, flags: int = 0) -> bytes:
    return _HEADER.pack(KIND_AUDIO, flags, seq & 0xFFFFFFFF, ts) + payload


def unpack_audio(data: bytes) -> tuple[int, int, int, bytes]:
    if len(data) <= HEADER_SIZE:
        raise ProtocolError("audio message too short")
    kind, flags, seq, ts = _HEADER.unpack_from(data)
    if kind != KIND_AUDIO:
        raise ProtocolError(f"unknown binary message {kind}")
    return flags, seq, ts, data[HEADER_SIZE:]


@dataclass(frozen=True)
class Server:
    """客户端登录后保存的内容。"""

    host: str
    port: int
    key: str
    fingerprint: str  # 证书（DER）的 SHA-256

    @property
    def stream_url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"wss://{host}:{self.port}{STREAM_PATH}"
