"""测试 QUIC 传输：丢包、UDP 不通和中断。"""

import asyncio
import json
import random
import re
import socket
import ssl
import threading
import time

import numpy as np
import pytest
from aioquic.asyncio import QuicConnectionProtocol, connect
from aioquic.quic import events
from aioquic.quic.configuration import QuicConfiguration

from cloud_rvc import protocol as P
from cloud_rvc.codec import Decoder, Encoder
from stream_client import read_audio
from test_client import EXE, Cable, assert_no_raw_voice, run, stored

client = pytest.mark.skipif(not EXE.exists(), reason="client not built")
FAST = {"params": {"block_ms": 100}}


class Relay(Cable):
    """同时转发 TCP 和 UDP。`drop(已用秒数)` 返回 True 时丢弃这个 UDP 包。"""

    def __init__(self, port, drop):
        super().__init__(port)
        self.drop, self.began, self.dropped = drop, time.monotonic(), 0
        self.near = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.near.bind(self.listener.getsockname())
        self.far = {}
        threading.Thread(target=self._send, daemon=True).start()

    def _pass(self, send, data):
        if self.drop(time.monotonic() - self.began):
            self.dropped += 1
        else:
            send(data)

    def _send(self):
        while True:
            try:
                data, client = self.near.recvfrom(65536)
            except OSError:  # 对方已关闭
                continue
            if client not in self.far:
                far = self.far[client] = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                far.connect(("127.0.0.1", self.port))
                threading.Thread(target=self._return, args=(far, client), daemon=True).start()
            self._pass(self.far[client].send, data)

    def _return(self, far, client):
        while True:
            try:
                self._pass(lambda data: self.near.sendto(data, client), far.recv(65536))
            except OSError:
                time.sleep(0.01)


def convert(s, drop, tmp_path, seconds, settings=FAST):
    relay = Relay(s.port, drop)
    report, out = run(tmp_path, {**stored(s), "port": relay.listener.getsockname()[1]}, seconds, settings)
    assert report.startswith("OK")
    assert_no_raw_voice(out)
    return report, relay


@client
def test_repairs_lost_packets(server, tmp_path):
    """零星丢包和连续丢两包都能补回。"""
    state = {"left": 0, "clean": 0}

    def drop(_):
        if state["left"]:
            state["left"] -= 1
            return True
        state["clean"] += 1
        if state["clean"] > 6 and random.random() < 0.1:
            state.update(left=random.choice((0, 1)), clean=0)
            return True
        return False

    report, relay = convert(server(), drop, tmp_path, 10)
    assert relay.dropped > 50
    assert "underruns 0 reconnects 0" in report and "over QUIC" in report
    level = np.sqrt((read_audio(str(tmp_path / "out.wav"))[48000:].reshape(-1, 480) ** 2).mean(1))
    assert (level > 0.1).all()


@client
def test_without_udp(server, tmp_path):
    report, _ = convert(server(), lambda _: True, tmp_path, 3)
    assert "underruns 0 reconnects 0" in report and "over WebSocket" in report


@client
def test_leaves_a_lossy_network(server, tmp_path):
    """每次连续丢约 5 个包，总量为一半。"""
    report, _ = convert(server(), lambda t: t > 6 and t % 0.2 < 0.1, tmp_path, 40)
    assert "over WebSocket" in report


@client
def test_udp_stops_working(server, tmp_path):
    """连上后 UDP 中断：先重试一次，再改用 WebSocket。"""
    report, _ = convert(server(), lambda t: t > 5 and t % 12 > 3, tmp_path, 40)
    assert "over WebSocket" in report
    assert 1 <= int(re.search(r"reconnects (\d+)", report)[1]) <= 3


def test_requires_key(server):
    """没有正确的密钥时，除关闭码外不返回任何内容。"""
    async def hello(port, **fields):
        config = QuicConfiguration(alpn_protocols=[P.ALPN], verify_mode=ssl.CERT_NONE, max_datagram_frame_size=65535)
        seen = []

        class Client(QuicConnectionProtocol):
            def quic_event_received(self, event):
                if isinstance(event, (events.StreamDataReceived, events.DatagramFrameReceived)):
                    seen.append(event.data)
                if isinstance(event, events.ConnectionTerminated):
                    seen.append(event.error_code)

        async with connect("127.0.0.1", port, configuration=config, create_protocol=Client) as client:
            message = {"type": "hello", "v": P.VERSION, "codec": "opus", **fields}
            client._quic.send_stream_data(0, json.dumps(message).encode() + b"\n")
            client.transmit()
            for _ in range(50):
                await asyncio.sleep(0.1)
                if seen:
                    break
        return seen[0]

    s = server()
    assert asyncio.run(hello(s.port)) == P.CLOSE_KEY_RESET
    assert asyncio.run(hello(s.port, key="0" * len(s.key))) == P.CLOSE_KEY_RESET
    assert json.loads(asyncio.run(hello(s.port, key=s.key)))["type"] == "ready"


def test_group():
    packets = [P.pack_audio(i, i * P.FRAME, bytes(200)) for i in range(3)]
    data = P.pack_group(packets, 1200)
    assert P.unpack_group(data) == packets
    assert P.unpack_group(P.pack_group(packets, 500)) == packets[1:]
    assert P.unpack_group(P.pack_group(packets, 10)) == packets[2:]
    assert P.unpack_group(data[:-1]) == packets[:2]
    assert [P.sequence(p) for p in packets] == [0, 1, 2]


def test_conceal():
    encoder, decoder = Encoder("opus"), Decoder("opus")
    tone = (0.3 * np.sin(np.arange(P.FRAME * 20) * 0.03)).astype(np.float32).reshape(-1, P.FRAME)
    assert not np.concatenate(decoder.conceal(2)).any()
    for frame in tone:
        decoder.decode(encoder.encode(frame))
    made = decoder.conceal(8)
    level = [float(np.sqrt((frame**2).mean())) for frame in made]
    assert len(made) == 8 and level[0] > 0.1 and level[5:] == [0, 0, 0]
