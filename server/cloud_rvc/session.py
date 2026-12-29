"""单个客户端的音频流。每个输入块对应一个输出块：变声结果，或带标记的静音。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import deque

import numpy as np
from aiohttp import WSMsgType, web

from . import __version__
from . import protocol as P
from .codec import CODECS, Decoder, Encoder

log = logging.getLogger(__name__)
MAX_QUEUE = 200


class Session:
    def __init__(self, service, ws: web.WebSocketResponse, peer: str):
        self.service, self.ws, self.peer = service, ws, peer
        self.key = service.secrets.key
        self.blocks = self.muted_blocks = 0
        self._queue: deque[tuple[np.ndarray | None, int, int]] = deque()
        self._wake = asyncio.Event()
        self._seq = 0
        self._was_muted = True
        self._kicked = asyncio.Event()
        self._kick_args = (1000, "")
        self._finished = asyncio.Event()

    async def kick(self, code: int, reason: str) -> None:
        """从外部结束会话。由 run() 负责关闭，否则客户端可能收不到关闭码。"""
        self._kick_args = (code, reason)
        self._kicked.set()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._finished.wait(), 2)

    async def run(self) -> None:
        try:
            await self._run()
            if self._kicked.is_set():
                code, reason = self._kick_args
                with contextlib.suppress(ConnectionError):
                    await self.ws.close(code=code, message=reason.encode())
        finally:
            self._finished.set()

    async def _run(self) -> None:
        try:
            message = await asyncio.wait_for(self.ws.receive(), 5)
            hello = json.loads(message.data) if message.type == WSMsgType.TEXT else {}
            if hello.get("type") != "hello" or hello.get("v") != P.VERSION:
                raise P.ProtocolError(f"需要 v{P.VERSION} hello 消息")
            codec = hello.get("codec", "opus")
            if codec not in CODECS:
                raise P.ProtocolError("不支持的编码")
            self.decoder, self.encoder = Decoder(codec), Encoder(codec)
            self.service.engine.reset()
            await self.ws.send_json(
                {"type": "ready", "v": P.VERSION, "server": __version__, "codec": codec, **self.service.status()}
            )
        except (asyncio.TimeoutError, ValueError, AttributeError, TypeError) as exc:
            await self._reject(exc)
            return
        tasks = [asyncio.create_task(t) for t in (self._receive(), self._convert(), self._report(), self._kicked.wait())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                error = task.exception()
                if isinstance(error, ValueError):
                    await self._reject(error)
                elif error and not isinstance(error, ConnectionError):
                    log.error("session failed", exc_info=error)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _reject(self, exc: Exception) -> None:
        reason = str(exc)[:80] if isinstance(exc, P.ProtocolError) else "消息格式不正确"
        with contextlib.suppress(ConnectionError):
            await self.ws.close(code=P.CLOSE_BAD_MESSAGE, message=reason.encode()[:120])

    def _backlog_limit(self) -> int:
        """允许积压的块数，超出后丢弃最旧的：不超过 1 秒音频，且能在 400 ms 内处理完。"""
        by_audio = P.RATE // self.service.block_frames
        by_speed = int(400 / max(self.service.engine.infer_ms, 1))
        return max(3, min(by_audio, by_speed))

    async def _receive(self) -> None:
        parts: list[np.ndarray] = []
        first_ts = have = 0
        async for message in self.ws:
            if message.type == WSMsgType.TEXT:
                await self._control(json.loads(message.data))
                continue
            if message.type != WSMsgType.BINARY:
                break
            _, _, ts, payload = P.unpack_audio(message.data)
            pcm = self.decoder.decode(payload)
            self.service.touch()
            if not parts:
                first_ts = ts
            parts.append(pcm)
            have += len(pcm)
            if have >= self.service.block_frames:
                self._enqueue(np.concatenate(parts), first_ts)
                parts, have = [], 0

    def _enqueue(self, block: np.ndarray, ts: int) -> None:
        if len(self._queue) >= MAX_QUEUE:
            raise P.ProtocolError("发送速度超过实时")
        self._queue.append((block, len(block), ts))
        waiting = [i for i, item in enumerate(self._queue) if item[0] is not None]
        if len(waiting) > self._backlog_limit():
            i = waiting[0]
            self._queue[i] = (None, *self._queue[i][1:])
        self._wake.set()

    async def _convert(self) -> None:
        while True:
            while not self._queue:
                self._wake.clear()
                await self._wake.wait()
            block, length, ts = self._queue.popleft()
            out = None
            if block is not None and length == self.service.block_frames:
                out = await self.service.engine.process(block)
            muted = out is None or len(out) != length
            if muted:
                out = np.zeros(length, np.float32)
                self.muted_blocks += 1
            elif self._was_muted:
                out[:480] *= np.linspace(0, 1, 480, dtype=np.float32)
            self._was_muted = muted
            self.blocks += 1
            flags = P.FLAG_MUTED if muted else 0
            for offset in range(0, length, P.FRAME):
                packet = self.encoder.encode(out[offset : offset + P.FRAME])
                await self.ws.send_bytes(P.pack_audio(self._seq, ts + offset, packet, flags))
                self._seq += 1

    async def _report(self) -> None:
        while True:
            await asyncio.sleep(1)
            if self.service.secrets.key != self.key:
                self._kick_args = (P.CLOSE_KEY_RESET, "密码已更改")
                self._kicked.set()
                return
            await self.ws.send_json({"type": "status", "backlog": len(self._queue), **self.service.status()})

    async def _control(self, message: dict) -> None:
        if not isinstance(message, dict):
            raise P.ProtocolError("控制消息必须是对象")
        kind = message.get("type")
        if kind == "ping":
            await self.ws.send_json({"type": "pong", "t": message.get("t")})
        elif kind == "set":
            try:
                self.service.update(message.get("params", {}), message.get("model"), message.get("index"))
                await self.ws.send_json({"type": "set_ok", **self.service.status()})
            except ValueError as exc:
                await self.ws.send_json({"type": "error", "message": str(exc)})
