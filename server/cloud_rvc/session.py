"""单个客户端的音频流。每个输入块对应一个输出块：变声结果，或带标记的静音。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import time
from collections import deque

import numpy as np
from aiohttp import WSMsgType, web

from . import __version__
from . import protocol as P
from .codec import CODECS, Decoder, Encoder
from .quic import Socket

log = logging.getLogger(__name__)
MAX_QUEUE = 200
MAX_GAP = 50  # 最多补 1 秒，更长时从新的位置开始


class Session:
    def __init__(self, service, ws: web.WebSocketResponse | Socket, peer: str):
        self.service, self.ws, self.peer = service, ws, peer
        self.quic = isinstance(ws, Socket)
        self.key = service.secrets.key
        self.seat = None
        self.keep = False  # 结束后是否保留名额
        self.blocks = self.muted_blocks = 0
        self._queue: deque[tuple[np.ndarray | None, int, int]] = deque()
        self._wake = asyncio.Event()
        self._seq = 0
        self._was_muted = True
        self._rest = np.zeros(0, np.float32), 0, True  # 不足一包、尚未发送的部分
        self._dropped = -1e9  # 上次因推理过慢而丢弃声音的时间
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
            if self.quic and not self.service.secrets.check_key(str(hello.get("key", ""))):
                await self.ws.close(code=P.CLOSE_KEY_RESET, message="请重新登录".encode())
                return
            codec = hello.get("codec", "opus")
            if codec not in CODECS or self.quic and codec == "pcm":  # 数据报放不下 PCM
                raise P.ProtocolError("不支持的编码")
            self.decoder, self.encoder = Decoder(codec), Encoder(codec)
            client = hello.get("id") or ""
            if not isinstance(client, str) or len(client) > 64:
                raise P.ProtocolError("id 不正确")
        except (asyncio.TimeoutError, ValueError, AttributeError, TypeError) as exc:
            await self._reject(exc)
            return
        seats = self.service.seats
        seat = self.seat = seats.enter(client or secrets.token_hex(16))
        if seat is None:
            await self.ws.close(code=P.CLOSE_FULL, message="人数已满".encode())
            return
        old, seat.session = seat.session, self
        self.keep = bool(client)
        log.info("client connected from %s over %s", self.peer, "QUIC" if self.quic else "WebSocket")
        try:
            if old:  # 切换网络后重连时，旧连接可能还没有断开
                await old.kick(P.CLOSE_REPLACED, "已重新连接")
            await self._serve(codec)
        finally:
            if seat.session is self:
                seats.leave(seat, self.keep and not self._kicked.is_set())
            log.info("client disconnected, %d blocks (%d muted), %d in use", self.blocks, self.muted_blocks, seats.used)

    async def _serve(self, codec: str) -> None:
        await self.ws.send_json(
            {"type": "ready", "v": P.VERSION, "server": __version__, "codec": codec, **self._status()})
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
        self.keep = False
        reason = str(exc)[:80] if isinstance(exc, P.ProtocolError) else "消息格式不正确"
        with contextlib.suppress(ConnectionError):
            await self.ws.close(code=P.CLOSE_BAD_MESSAGE, message=reason.encode()[:120])

    @property
    def _block_frames(self) -> int:
        return self.seat.block_ms * P.RATE // 1000

    def _backlog_limit(self) -> int:
        """允许积压的块数，超出后丢弃最旧的：不超过 1 秒音频，且能在 400 ms 内处理完。"""
        by_audio = 1000 // self.seat.block_ms
        by_speed = int(400 / max(self.seat.engine.infer_ms, 1))
        return max(3, min(by_audio, by_speed))

    async def _receive(self) -> None:
        held: list[np.ndarray] = []  # 不满一块的声音，start 为开头的位置
        start, expected = 0, None
        while True:
            message = await self.ws.receive()
            if message.type == WSMsgType.TEXT:
                await self._control(json.loads(message.data))
                continue
            if message.type != WSMsgType.BINARY:
                if message.type == WSMsgType.CLOSE:  # 客户端主动结束，不是断线
                    self.keep = False
                return
            _, _, ts, payload = P.unpack_audio(message.data)
            lost = (ts - expected) // P.FRAME if expected is not None else 0
            if 0 < lost <= MAX_GAP:
                held += self.decoder.conceal(lost)
            elif ts != expected:  # 第一包，或中断较久
                held, start = [], ts
            held.append(self.decoder.decode(payload))
            expected = ts + P.FRAME
            self.service.touch()
            size = self._block_frames
            if sum(map(len, held)) >= size:
                whole = np.concatenate(held)
                while len(whole) >= size:
                    self._enqueue(whole[:size], start)
                    whole, start = whole[size:], start + size
                held = [whole] if len(whole) else []

    def _enqueue(self, block: np.ndarray, ts: int) -> None:
        if len(self._queue) >= MAX_QUEUE:
            raise P.ProtocolError("发送速度超过实时")
        self._queue.append((block, len(block), ts))
        waiting = [i for i, item in enumerate(self._queue) if item[0] is not None]
        if len(waiting) > self._backlog_limit():
            i = waiting[0]
            self._queue[i] = (None, *self._queue[i][1:])
            if self.seat.engine.infer_ms > 0.8 * self.seat.block_ms:  # 否则是网络恢复后集中到达
                self._dropped = time.monotonic()
        self._wake.set()

    async def _convert(self) -> None:
        while True:
            while not self._queue:
                self._wake.clear()
                await self._wake.wait()
            block, length, ts = self._queue.popleft()
            out = None
            if block is not None and length == self._block_frames:
                out = await self.seat.engine.process(block)
            muted = out is None or len(out) != length
            if muted:
                out = np.zeros(length, np.float32)
                self.muted_blocks += 1
            elif self._was_muted:
                out[:480] *= np.linspace(0, 1, 480, dtype=np.float32)
            self._was_muted = muted
            self.blocks += 1
            await self._send(out, ts, muted)

    async def _send(self, out: np.ndarray, ts: int, muted: bool) -> None:
        """每 20 ms 一包，不足一包的部分与下一块一起发送。"""
        rest, start, silent = self._rest
        if len(rest) and start + len(rest) == ts:
            out, ts, muted = np.concatenate([rest, out]), start, muted and silent
        whole = len(out) // P.FRAME * P.FRAME
        for offset in range(0, whole, P.FRAME):
            packet = self.encoder.encode(out[offset : offset + P.FRAME])
            await self.ws.send_bytes(P.pack_audio(self._seq, ts + offset, packet, P.FLAG_MUTED if muted else 0))
            self._seq += 1
        self._rest = out[whole:], ts + whole, muted

    async def _report(self) -> None:
        while True:
            await asyncio.sleep(1)
            if self.service.secrets.key != self.key:
                self._kick_args = (P.CLOSE_KEY_RESET, "密码已更改")
                self._kicked.set()
                return
            if not self.seat.loaded:  # 客户端没有发送设置
                self.seat.load()
            await self.ws.send_json({"type": "status", **self._status()})

    def _status(self) -> dict:
        return {
            "backlog": len(self._queue), "slow": time.monotonic() - self._dropped < 5,
            "lost": self.ws.lost if self.quic else 0, **self.seat.status()}

    async def _control(self, message: dict) -> None:
        if not isinstance(message, dict):
            raise P.ProtocolError("控制消息必须是对象")
        kind = message.get("type")
        if kind == "ping":
            await self.ws.send_json({"type": "pong", "t": message.get("t")})
        elif kind == "set":
            try:
                self.seat.update(message.get("params", {}), message.get("model"), message.get("index"))
                await self.ws.send_json({"type": "set_ok", **self._status()})
            except ValueError as exc:
                await self.ws.send_json({"type": "error", "message": str(exc)})
