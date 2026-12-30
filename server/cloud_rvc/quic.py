"""QUIC 传输。声音使用数据报，丢包时不必等待重传；控制消息使用可靠流，每行一条。"""

from __future__ import annotations

import asyncio
import json
from collections import deque
from pathlib import Path

from aiohttp import WSMessage, WSMsgType
from aioquic.asyncio import QuicConnectionProtocol, serve
from aioquic.quic import events
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.congestion.base import QuicCongestionControl, register_congestion_control

from . import protocol as P

SPACING = 0.005  # 一块声音同时生成，逐包错开发送，避免连续丢失
IDLE = 10
MAX_INBOX = 500


class FixedWindow(QuicCongestionControl):
    """固定的发送窗口。声音的码率低而稳定，丢包时减速只会增加延迟。"""

    def __init__(self, *, max_datagram_size: int):
        super().__init__(max_datagram_size=max_datagram_size)
        self.congestion_window = 128 * 1024

    def _done(self, packets) -> None:
        self.bytes_in_flight -= sum(p.sent_bytes for p in packets)

    def on_packet_sent(self, *, packet) -> None:
        self.bytes_in_flight += packet.sent_bytes

    def on_packet_acked(self, *, now, packet) -> None:
        self._done([packet])

    def on_packets_expired(self, *, packets) -> None:
        self._done(packets)

    def on_packets_lost(self, *, now, packets) -> None:
        self._done(packets)

    def on_persistent_congestion(self) -> None:
        pass

    def on_rtt_measurement(self, *, now, rtt) -> None:
        pass


register_congestion_control("fixed", FixedWindow)


class Socket:
    """一条 QUIC 连接，用法与 aiohttp 的 WebSocketResponse 相同。"""

    def __init__(self, protocol: Protocol):
        self.protocol = protocol
        self.lost = 0  # 没有补回的包数
        self._next = 0
        self._line = b""
        self._inbox: asyncio.Queue[WSMessage] = asyncio.Queue()
        self._outbox: deque[bytes] = deque()
        self._wake = asyncio.Event()
        self._closed = False

    def _deliver(self, kind: WSMsgType, data=None) -> None:
        if self._inbox.qsize() < MAX_INBOX or data is None:
            self._inbox.put_nowait(WSMessage(kind, data, None))

    def received(self, event: events.QuicEvent) -> None:
        if isinstance(event, events.StreamDataReceived) and event.stream_id == 0:
            *lines, self._line = (self._line + event.data).split(b"\n")
            for line in lines:
                self._deliver(WSMsgType.TEXT, line.decode("utf-8", "replace"))
            if len(self._line) > P.MAX_MESSAGE:
                self.protocol.close(P.CLOSE_BAD_MESSAGE, "消息格式不正确")
        elif isinstance(event, events.DatagramFrameReceived):
            for packet in P.unpack_group(event.data):
                seq = P.sequence(packet)
                if seq >= self._next:  # 其余的已经收到过
                    self.lost += seq - self._next
                    self._next = seq + 1
                    self._deliver(WSMsgType.BINARY, packet)
        elif isinstance(event, events.ConnectionTerminated):
            self._closed = True
            self._deliver(WSMsgType.CLOSED if event.error_code else WSMsgType.CLOSE)

    async def receive(self) -> WSMessage:
        return await self._inbox.get()

    async def send_json(self, message: dict) -> None:
        self._check()
        self.protocol.quic_connection.send_stream_data(0, json.dumps(message).encode() + b"\n")
        self.protocol.transmit()

    async def send_bytes(self, packet: bytes) -> None:
        self._check()
        self._outbox.append(packet)
        self._wake.set()

    async def close(self, *, code: int = 0, message: bytes = b"") -> None:
        self._closed = True
        self.protocol.close(code, message.decode())

    def _check(self) -> None:
        if self._closed:
            raise ConnectionResetError("连接已断开")

    async def send_audio(self) -> None:
        """发送声音。每个数据报附带前几包，最后一包之后再重复几次。"""
        recent: deque[bytes] = deque(maxlen=1 + P.REPEAT)
        left = 0
        while True:
            if self._outbox:
                recent.append(self._outbox.popleft())
                left = P.REPEAT
            elif left:
                left -= 1
            else:
                self._wake.clear()
                await self._wake.wait()
                continue
            if self._closed:
                return
            quic = self.protocol.quic_connection
            quic.send_datagram_frame(P.pack_group(recent, quic.get_datagram_frame_capacity()))
            self.protocol.transmit()
            await asyncio.sleep(SPACING)


class Protocol(QuicConnectionProtocol):
    def __init__(self, *args, handler, **kwargs):
        super().__init__(*args, **kwargs)
        self.handler, self.peer = handler, "?"
        self.socket = Socket(self)
        self.task: asyncio.Task | None = None

    def datagram_received(self, data, addr) -> None:
        self.peer = addr[0]
        super().datagram_received(data, addr)

    def quic_event_received(self, event: events.QuicEvent) -> None:
        if isinstance(event, events.HandshakeCompleted):
            self.task = asyncio.create_task(self._serve())
        self.socket.received(event)

    async def _serve(self) -> None:
        sender = asyncio.create_task(self.socket.send_audio())
        try:
            await self.handler(self.socket, self.peer)
        finally:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
            self.close()


async def listen(host: str, port: int, cert: Path, key: Path, handler):
    """`handler(连接, 对方地址)` 处理每条连接。"""
    config = QuicConfiguration(
        is_client=False, alpn_protocols=[P.ALPN], idle_timeout=IDLE,
        max_datagram_frame_size=65535, congestion_control_algorithm="fixed")
    config.load_cert_chain(cert, key)
    return await serve(
        host, port, configuration=config,
        create_protocol=lambda *args, **kwargs: Protocol(*args, handler=handler, **kwargs))
