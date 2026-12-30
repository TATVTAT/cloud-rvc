"""测试用的音频流客户端。"""

from __future__ import annotations

import asyncio
import json
import time
import wave
from collections import deque
from collections.abc import Callable

import aiohttp
import av
import numpy as np

from cloud_rvc import protocol as P
from cloud_rvc.codec import Decoder, Encoder, to_s16


class Rejected(Exception):
    """被服务器拒绝，不应重连。"""


class StreamClient:
    def __init__(
        self,
        server: P.Server,
        on_audio: Callable[[np.ndarray, int, bool], None],
        *,
        codec: str = "opus",
        name: str = "pc",
        id: str = "",
        settings: dict | None = None,
        on_state: Callable[[str, dict], None] = lambda state, info: None,
    ):
        self.server, self.on_audio, self.on_state = server, on_audio, on_state
        self.codec, self.name, self.id, self.settings = codec, name, id, settings
        self.block_ms = 240
        self.rtt_ms: float | None = None
        self.connected = asyncio.Event()
        self._outbox: deque[tuple[np.ndarray, int]] = deque(maxlen=25)  # 0.5 秒
        self._wake = asyncio.Event()

    def send(self, pcm: np.ndarray, ts: int) -> None:
        if self.connected.is_set():
            self._outbox.append((pcm, ts))
            self._wake.set()

    async def run(self) -> None:
        delay = 0.5
        while True:
            started = time.monotonic()
            reason = "连接已断开"
            try:
                await self._session()
            except aiohttp.ServerFingerprintMismatch as exc:
                raise Rejected("certificate") from exc
            except aiohttp.WSServerHandshakeError as exc:
                if exc.status == 401:
                    raise Rejected("key") from exc
                reason = f"服务器返回 {exc.status}"
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError, ValueError) as exc:
                reason = f"连接失败：{exc or type(exc).__name__}"
            finally:
                self.connected.clear()
                self._outbox.clear()
            if time.monotonic() - started > 30:
                delay = 0.5
            self.on_state("reconnecting", {"reason": reason, "delay": delay})
            await asyncio.sleep(delay)
            delay = min(delay * 2, 10)

    async def _session(self) -> None:
        tls = aiohttp.Fingerprint(bytes.fromhex(self.server.fingerprint))
        timeout = aiohttp.ClientTimeout(total=None, connect=10)
        async with aiohttp.ClientSession(timeout=timeout) as http:
            async with http.ws_connect(
                self.server.stream_url,
                ssl=tls,
                headers={"Authorization": f"Bearer {self.server.key}"},
                heartbeat=5,
                max_msg_size=64 * 1024,
                compress=0,
            ) as ws:
                self.ws = ws
                await ws.send_json({"type": "hello", "v": P.VERSION, "client": self.name, "id": self.id,
                                    "codec": self.codec})
                if self.settings:
                    await ws.send_json({"type": "set", **self.settings})
                encoder, decoder = Encoder(self.codec), Decoder(self.codec)
                sender = asyncio.create_task(self._send_loop(ws, encoder))
                pinger = asyncio.create_task(self._ping_loop(ws))
                try:
                    await self._receive_loop(ws, decoder)
                finally:
                    for task in (sender, pinger):
                        task.cancel()
                    await asyncio.gather(sender, pinger, return_exceptions=True)

    async def _receive_loop(self, ws, decoder: Decoder) -> None:
        async for message in ws:
            if message.type == aiohttp.WSMsgType.BINARY:
                flags, _, ts, payload = P.unpack_audio(message.data)
                pcm = decoder.decode(payload)
                muted = bool(flags & P.FLAG_MUTED)
                self.on_audio(np.zeros_like(pcm) if muted else pcm, ts, muted)
            elif message.type == aiohttp.WSMsgType.TEXT:
                info = json.loads(message.data)
                kind = info.get("type")
                if kind in ("ready", "status", "set_ok"):
                    self.block_ms = info["params"]["block_ms"]
                    if kind == "ready":
                        self.connected.set()
                    self.on_state(kind, info)
                elif kind == "pong":
                    self.rtt_ms = (time.monotonic() - info["t"]) * 1000
        if ws.close_code == P.CLOSE_FULL:
            raise Rejected("full")
        if ws.close_code == P.CLOSE_REPLACED:
            raise Rejected("replaced")
        if ws.close_code == P.CLOSE_KEY_RESET:
            raise Rejected("key reset")
        if ws.close_code == P.CLOSE_BAD_MESSAGE:
            raise Rejected("bad message")

    async def _send_loop(self, ws, encoder: Encoder) -> None:
        seq = 0
        while True:
            while not self._outbox:
                self._wake.clear()
                await self._wake.wait()
            pcm, ts = self._outbox.popleft()
            await ws.send_bytes(P.pack_audio(seq, ts, encoder.encode(pcm)))
            seq += 1

    @staticmethod
    async def _ping_loop(ws) -> None:
        while True:
            await ws.send_json({"type": "ping", "t": time.monotonic()})
            await asyncio.sleep(2)


def read_audio(path: str) -> np.ndarray:
    resampler = av.AudioResampler(format="flt", layout="mono", rate=P.RATE)
    parts = []
    with av.open(path) as source:
        for frame in source.decode(audio=0):
            parts += [f.to_ndarray().reshape(-1) for f in resampler.resample(frame)]
    parts += [f.to_ndarray().reshape(-1) for f in resampler.resample(None)]
    return np.concatenate(parts).astype(np.float32) if parts else np.zeros(0, np.float32)


def write_wav(path: str, pcm: np.ndarray) -> None:
    with wave.open(path, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(P.RATE)
        out.writeframes(to_s16(pcm).tobytes())


async def run_file(server: P.Server, source: str, target: str, codec: str) -> dict:
    """按实际速度发送文件，统计返回结果。"""
    pcm = read_audio(source)
    if not len(pcm):
        raise SystemExit("输入文件里没有声音")
    state: dict = {}
    ready = asyncio.Event()
    output: dict[int, np.ndarray] = {}
    captured: dict[int, float] = {}
    delays, muted_frames = [], 0

    def on_audio(chunk, ts, muted):
        nonlocal muted_frames
        output[ts] = chunk
        muted_frames += muted
        if not muted and ts in captured:
            delays.append((time.monotonic() - captured[ts]) * 1000)

    def on_state(kind, info):
        if kind == "reconnecting":
            return
        state.update(info)
        if info["engine"] == "ready":
            ready.set()

    client = StreamClient(server, on_audio, codec=codec, on_state=on_state)
    task = asyncio.create_task(client.run())
    try:
        waiting = asyncio.create_task(ready.wait())
        await asyncio.wait({task, waiting}, timeout=300, return_when=asyncio.FIRST_COMPLETED)
        waiting.cancel()
        if task.done():
            task.result()
        if not ready.is_set():
            raise SystemExit("等待变声服务就绪超时")
        block = client.block_ms * P.RATE // 1000
        total = -(-len(pcm) // block) * block  # 补齐最后一块
        pcm = np.pad(pcm, (0, total - len(pcm)))
        started = time.monotonic()
        for ts in range(0, total, P.FRAME):
            if task.done():
                task.result()
            due = started + (ts + P.FRAME) / P.RATE
            await asyncio.sleep(max(0, due - time.monotonic()))
            captured[ts] = due - P.FRAME / P.RATE
            client.send(pcm[ts : ts + P.FRAME], ts)
        deadline = time.monotonic() + 5
        while len(output) < total // P.FRAME and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    result = np.zeros(total, np.float32)
    for ts, chunk in output.items():
        result[ts : ts + P.FRAME] = chunk
    write_wav(target, result)
    frames = total // P.FRAME
    report = {
        "frames": frames,
        "missing": frames - len(output),
        "muted": muted_frames,
        "delay_median": float(np.median(delays)) if delays else None,
        "delay_p95": float(np.percentile(delays, 95)) if delays else None,
        "rtt": client.rtt_ms,
        "infer": state.get("infer_ms"),
    }
    return report
