"""音频编解码：48 kHz 单声道，每包 20 ms，PCM 为 [-1, 1] 的 float32。"""

from __future__ import annotations

import av
import numpy as np

from .protocol import FRAME, RATE, ProtocolError

CODECS = ("opus", "pcm")


def to_s16(pcm: np.ndarray) -> np.ndarray:
    return (np.clip(pcm, -1.0, 1.0) * 32767.0).astype("<i2")


class Encoder:
    def __init__(self, codec: str, bitrate: int = 64000):
        self.codec = codec
        self._pts = 0
        if codec == "opus":
            ctx = av.CodecContext.create("libopus", "w")
            ctx.sample_rate = RATE
            ctx.layout = "mono"
            ctx.format = "s16"
            ctx.bit_rate = bitrate
            ctx.options = {"application": "voip", "frame_duration": "20"}
            ctx.open()
            self._ctx = ctx
        elif codec != "pcm":
            raise ProtocolError(f"unsupported codec {codec!r}")

    def encode(self, pcm: np.ndarray) -> bytes:
        if len(pcm) != FRAME:
            raise ValueError("encoder needs exactly one 20 ms frame")
        samples = to_s16(pcm)
        if self.codec == "pcm":
            return samples.tobytes()
        frame = av.AudioFrame.from_ndarray(
            samples.astype(np.int16).reshape(1, -1), format="s16", layout="mono"
        )
        frame.sample_rate = RATE
        frame.pts = self._pts
        self._pts += FRAME
        packets = self._ctx.encode(frame)
        if len(packets) != 1:
            raise RuntimeError("Opus encoder did not return one packet per frame")
        return bytes(packets[0])


class Decoder:
    def __init__(self, codec: str):
        self.codec = codec
        if codec == "opus":
            ctx = av.CodecContext.create("libopus", "r")
            ctx.sample_rate = RATE
            ctx.layout = "mono"
            ctx.open()
            self._ctx = ctx
        elif codec != "pcm":
            raise ProtocolError(f"unsupported codec {codec!r}")
        self._head: int | None = None

    def conceal(self, count: int) -> list[np.ndarray]:
        """补出丢失的几包。Opus 收到没有内容的包时，会接着前面的声音生成，几包后改为静音。"""
        made = min(count, 5) if self._head is not None else 0
        empty = bytes([(self._head or 0) & 0xFC])
        return [self.decode(empty) for _ in range(made)] + [np.zeros(FRAME, np.float32)] * (count - made)

    def decode(self, payload: bytes) -> np.ndarray:
        if self.codec == "pcm":
            if len(payload) != FRAME * 2:
                raise ProtocolError("PCM payload must be 20 ms")
            return np.frombuffer(payload, dtype="<i2").astype(np.float32) / 32768.0
        self._head = payload[0]
        try:
            frames = self._ctx.decode(av.Packet(payload))
            parts = []
            for frame in frames:
                data = frame.to_ndarray().reshape(-1)
                if data.dtype == np.int16:
                    data = data.astype(np.float32) / 32768.0
                parts.append(data.astype(np.float32))
        except av.FFmpegError as exc:
            raise ProtocolError("invalid Opus packet") from exc
        pcm = np.concatenate(parts) if parts else np.zeros(0, np.float32)
        if len(pcm) != FRAME:
            raise ProtocolError("Opus packet must be 20 ms mono")
        return pcm
