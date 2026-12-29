"""服务进程与推理进程之间的消息格式。"""

import json
import struct

HEADER = struct.Struct("<IB")
AUDIO = struct.Struct("<If")  # 块编号，推理耗时（毫秒）
JSON_MSG, AUDIO_MSG = 1, 2
MAX_BODY = 4 * 1024 * 1024


def pack(kind: int, body: bytes) -> bytes:
    return HEADER.pack(len(body), kind) + body


def pack_json(value: dict) -> bytes:
    return pack(JSON_MSG, json.dumps(value).encode())


def pack_audio(block_id: int, pcm, ms: float = 0.0) -> bytes:
    return pack(AUDIO_MSG, AUDIO.pack(block_id, ms) + pcm.astype("<f4").tobytes())
