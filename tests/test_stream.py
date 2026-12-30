"""音频流的端到端测试。"""

import asyncio
import time

import aiohttp
import numpy as np
import pytest

from cloud_rvc import protocol as P
from cloud_rvc.codec import Encoder
from cloud_rvc.settings import Secrets

from stream_client import Rejected, StreamClient, read_audio, run_file, write_wav


@pytest.fixture
def speech(tmp_path):
    def make(seconds=2.0):
        t = np.arange(int(P.RATE * seconds)) / P.RATE
        path = tmp_path / "in.wav"
        write_wav(str(path), (0.4 * np.sin(2 * np.pi * 1000 * t)).astype(np.float32))
        return str(path)
    return make


def level(pcm, hz):
    window = pcm * np.hanning(len(pcm))
    spectrum = np.abs(np.fft.rfft(window))
    k = round(hz * len(pcm) / P.RATE)
    return spectrum[k - 3 : k + 4].max() / (len(pcm) / 4)


async def pump(client, seconds, start=0):
    """按实际速度发送 1 kHz 正弦波。"""
    n = int(seconds * 50)
    t0 = time.monotonic()
    for i in range(n):
        ts = start + i * P.FRAME
        t = (ts + np.arange(P.FRAME)) / P.RATE
        client.send((0.4 * np.sin(2 * np.pi * 1000 * t)).astype(np.float32), ts)
        await asyncio.sleep(max(0, t0 + (i + 1) / 50 - time.monotonic()))
    return start + n * P.FRAME


@pytest.mark.parametrize("codec", ["opus", "pcm"])
def test_file_is_converted(server, speech, tmp_path, codec):
    s, out = server(), str(tmp_path / "out.wav")
    r = asyncio.run(run_file(s.login(), speech(), out, codec))
    assert r["missing"] == 0 and r["muted"] == 0
    assert r["delay_median"] < 400
    pcm = read_audio(out)[P.RATE // 2 :]
    # 模拟推理把 1000 Hz 变为 880 和 1120 Hz，原声不应出现
    assert level(pcm, 1120) > 0.1 and level(pcm, 880) > 0.1 and level(pcm, 1000) < 0.01


@pytest.mark.parametrize("fault", ["crash:5", "hang:5"])
def test_engine_fault_gives_silence_then_recovers(server, fault):
    errors = set()

    async def go():
        got, states = [], []
        c = StreamClient(s.login(), lambda pcm, ts, muted: got.append((pcm, ts, muted)),
                         on_state=lambda k, i: (states.append((k, i.get("engine"))), errors.add(i.get("error"))))
        task = asyncio.create_task(c.run())
        while ("status", "ready") not in states:
            await asyncio.sleep(0.05)
        await pump(c, 7)
        await asyncio.sleep(0.5)
        connected = c.connected.is_set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return got, states, connected

    s = server(CLOUD_RVC_FAKE_FAULT=fault)
    got, states, connected = asyncio.run(go())
    assert connected and not any(k == "reconnecting" for k, _ in states)
    if fault.startswith("crash"):
        assert "推理进程意外退出" in errors
    muted = [m for _, _, m in got]
    first = muted.index(True)
    assert False in muted[first:], "did not recover"
    assert all(not pcm.any() for pcm, _, m in got if m)
    # 输出中不能有原声
    voiced = np.concatenate([pcm for pcm, _, m in got if not m][10:20])
    assert level(voiced, 1000) < 0.02
    assert [ts for _, ts, _ in got] == [i * P.FRAME for i in range(len(got))]


@pytest.mark.parametrize("kwargs", [{"model": False}, {"CLOUD_RVC_FAKE_FAULT": "load"}])
def test_no_engine_means_silence(server, kwargs):
    async def go():
        got = []
        c = StreamClient(s.login(), lambda pcm, ts, muted: got.append((pcm, muted)))
        task = asyncio.create_task(c.run())
        await asyncio.wait_for(c.connected.wait(), 5)
        await pump(c, 1)
        await asyncio.sleep(0.3)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return got

    s = server(**kwargs)
    got = asyncio.run(go())
    assert len(got) >= 45 and all(m and not pcm.any() for pcm, m in got)


async def loaded(states, block):
    """等待以指定的采样长度加载完成。"""
    for _ in range(200):
        if states and states[-1].get("engine") == "ready" and states[-1]["params"]["block_ms"] == block:
            return
        await asyncio.sleep(0.1)
    raise AssertionError("engine not ready")


def test_slow_engine_does_not_build_up_delay(server):
    """推理慢于实时：允许丢弃部分音频，延迟不能一直增加。"""
    async def go():
        delays, muted, states = [], [], []
        c = StreamClient(s.login(), lambda pcm, ts, m: (muted.append(m), delays.append(time.monotonic() - t0 - ts / P.RATE)),
                         settings={"params": {"block_ms": 100}}, on_state=lambda kind, info: states.append(info))
        task = asyncio.create_task(c.run())
        await loaded(states, 100)
        t0 = time.monotonic()
        await pump(c, 6)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return delays, muted, [info.get("slow") for info in states]

    s = server(CLOUD_RVC_FAKE_DELAY_MS="150")
    delays, muted, slow = asyncio.run(go())
    assert any(muted) and not all(muted)
    assert max(delays) < 1.2
    assert slow[0] is False and slow[-1] is True


@pytest.mark.parametrize("block", [30, 250])
def test_timestamps(server, block):
    """采样长度不是 20 ms 的倍数时，返回的声音也不缺不重；缺少的输入由服务器补齐。"""
    async def go():
        got, states = [], []
        c = StreamClient(s.login(), lambda pcm, ts, m: got.append((ts, m)),
                         settings={"params": {"block_ms": block}}, on_state=lambda kind, info: states.append(info))
        task = asyncio.create_task(c.run())
        await loaded(states, block)
        end = await pump(c, 1)
        end = await pump(c, 1, end + 3 * P.FRAME)
        await pump(c, 1, end + 5 * P.RATE)  # 间隔过长，从新的位置开始
        await asyncio.sleep(1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return got, end // P.FRAME

    s = server(CLOUD_RVC_FAKE_DELAY_MS="3")
    got, end = asyncio.run(go())
    assert not any(muted for _, muted in got)
    frames = [ts // P.FRAME for ts, _ in got]
    first = [n for n in frames if n < end]
    assert first == list(range(len(first))) and end - len(first) <= (block + 19) // 20
    after = frames[len(first):]
    assert after == list(range(end + 250, end + 250 + len(after))) and 50 - len(after) <= (block + 19) // 20


def test_reconnects_after_server_restart(server):
    async def go():
        got, events = [], []
        c = StreamClient(s.login(), lambda pcm, ts, m: got.append(m), on_state=lambda k, i: events.append(k))
        task = asyncio.create_task(c.run())
        await asyncio.wait_for(c.connected.wait(), 5)
        await asyncio.to_thread(s.stop)
        await asyncio.sleep(0.5)
        assert not c.connected.is_set() and "reconnecting" in events
        await asyncio.to_thread(s.start)
        await asyncio.wait_for(c.connected.wait(), 15)
        await asyncio.sleep(1.5)
        await pump(c, 1)
        await asyncio.sleep(0.3)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return got

    s = server()
    assert False in asyncio.run(go())


def test_wrong_key_and_wrong_certificate(server):
    s = server()
    for change in ({"key": "wrong"}, {"fingerprint": "00" * 32}):
        c = StreamClient(s.login(**change), lambda *a: None)
        with pytest.raises(Rejected):
            asyncio.run(asyncio.wait_for(c.run(), 10))


class Voice(StreamClient):
    """记录收到的声音和状态。"""

    def __init__(self, s, **more):
        self.got, self.states = [], []
        super().__init__(s.login(), lambda pcm, ts, muted: self.got.append((pcm, muted)),
                         on_state=lambda kind, info: self.states.append((kind, info)), **more)
        self.task = asyncio.create_task(self.run())

    async def ready(self):
        async def wait():
            while not (self.states and self.states[-1][1].get("engine") == "ready"):
                if self.task.done():
                    self.task.result()
                await asyncio.sleep(0.02)
        await asyncio.wait_for(wait(), 10)

    async def leave(self):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


async def server_state(s, id=""):
    tls = aiohttp.Fingerprint(bytes.fromhex(s.fingerprint))
    async with aiohttp.ClientSession(headers={"Authorization": f"Bearer {s.key}"}) as http:
        async with http.get(f"https://127.0.0.1:{s.port}/v1/state", params={"id": id}, ssl=tls) as r:
            return await r.json()


async def cut(client, s):
    """断网：不发送关闭消息，直接断开。"""
    client.task.cancel()
    client.ws._response.connection.transport.abort()
    await asyncio.gather(client.task, return_exceptions=True)
    await asyncio.sleep(0.2)


def test_clients_do_not_affect_each_other(server):
    async def go():
        a = Voice(s, settings={"model": "voice.pth", "params": {"pitch": 0}})
        await a.ready()
        b = Voice(s, settings={"model": "other.pth", "params": {"pitch": 10, "block_ms": 200}})
        await b.ready()
        assert (await server_state(s))["clients"] == {"used": 2, "limit": 4, "full": False}
        await asyncio.gather(pump(a, 3), pump(b, 3))
        await asyncio.sleep(0.4)
        # 模拟推理的频率由音调决定
        for client, near, far in ((a, 1120, 1220), (b, 1220, 1120)):
            assert not any(muted for _, muted in client.got)
            pcm = np.concatenate([pcm for pcm, _ in client.got])[P.RATE :]
            assert level(pcm, near) > 0.1 and level(pcm, far) < 0.01 and level(pcm, 1000) < 0.01
        # b 更换模型时，a 不受影响
        a.got.clear()
        b.settings = {"model": "voice.pth"}
        await b.ws.send_json({"type": "set", **b.settings})
        await pump(a, 1.5)
        await asyncio.sleep(0.3)
        assert len(a.got) == 75 and not any(muted for _, muted in a.got)
        assert a.states[-1][1]["params"]["pitch"] == 0 and a.states[-1][1]["params"]["block_ms"] == 250
        await asyncio.gather(a.leave(), b.leave())

    s = server()
    (s.models / "other.pth").write_bytes(b"PK-fake")
    asyncio.run(go())


def test_full(server):
    async def go():
        a, b = Voice(s, id="a"), Voice(s)
        await asyncio.gather(a.ready(), b.ready())
        assert (await server_state(s))["clients"] == {"used": 2, "limit": 2, "full": True}
        assert not (await server_state(s, "a"))["clients"]["full"]  # 已有名额
        with pytest.raises(Rejected, match="full"):
            await Voice(s).ready()
        assert a.connected.is_set() and b.connected.is_set()
        await b.leave()
        await asyncio.sleep(0.3)
        c = Voice(s)
        await c.ready()
        await asyncio.gather(a.leave(), c.leave())

    s = server(MAX_CLIENTS="2")
    asyncio.run(go())


def test_seat_is_kept_after_losing_the_connection(server):
    async def go():
        a = Voice(s, id="a", settings={"params": {"pitch": 3}})
        await a.ready()
        await cut(a, s)
        assert (await server_state(s))["clients"]["used"] == 1
        with pytest.raises(Rejected, match="full"):
            await Voice(s, id="b").ready()
        a = Voice(s, id="a")  # 接回名额，模型和参数都还在
        await asyncio.wait_for(a.connected.wait(), 5)
        first = a.states[0][1]
        assert first["engine"] == "ready" and first["params"]["pitch"] == 3
        # 旧连接还没有断开时重连，由新连接接替
        again = Voice(s, id="a")
        await again.ready()
        with pytest.raises(Rejected, match="replaced"):
            await asyncio.wait_for(a.task, 5)
        assert again.connected.is_set() and (await server_state(s))["clients"]["used"] == 1
        # 超时后让出
        await cut(again, s)
        await asyncio.sleep(2)
        b = Voice(s, id="b")
        await b.ready()
        # 主动停止时立即让出
        await b.leave()
        await asyncio.sleep(0.2)
        assert (await server_state(s))["clients"]["used"] == 0

    s = server(MAX_CLIENTS="1", CLOUD_RVC_HOLD="1.5")
    asyncio.run(go())


def test_files_in_use_are_kept(server):
    async def go():
        a = Voice(s, id="a", settings={"model": "voice.pth", "index": "auto"})
        await a.ready()
        used = {f["name"]: f["used"] for f in (await server_state(s, "b"))["files"]}
        assert used == {"other.pth": False, "voice.pth": True, "voice.index": True}
        assert not any(f["used"] for f in (await server_state(s, "a"))["files"])
        tls = aiohttp.Fingerprint(bytes.fromhex(s.fingerprint))
        async with aiohttp.ClientSession(f"https://127.0.0.1:{s.port}", headers={"Authorization": f"Bearer {s.key}"}) as http:
            for name, status in (("voice.pth", 400), ("voice.index", 400), ("other.pth", 200)):
                async with http.delete("/v1/files", params={"name": name}, ssl=tls) as r:
                    assert r.status == status, name
            # 上传对应的索引不会打断正在变声的客户端
            a.states.clear()
            async with http.post("/v1/files", params={"name": "voice2.index"}, data=b"x", ssl=tls) as r:
                assert r.status == 200
        await asyncio.sleep(1.5)
        assert a.states and all(info["engine"] == "ready" for _, info in a.states)
        await a.leave()

    s = server()
    (s.models / "other.pth").write_bytes(b"PK-fake")
    (s.models / "voice.index").write_bytes(b"x")
    asyncio.run(go())


def test_new_password_disconnects_the_client(server):
    async def go():
        c = StreamClient(s.login(), lambda *x: None)
        task = asyncio.create_task(c.run())
        await asyncio.wait_for(c.connected.wait(), 5)
        Secrets(s.data).reset()
        with pytest.raises(Rejected, match="key reset"):
            await asyncio.wait_for(task, 5)

    s = server()
    asyncio.run(go())


def test_long_burst_keeps_the_connection(server):
    """采样长度很小时，网络停顿后一次到达几百块。"""
    s = server()

    async def go():
        got, ready = [], asyncio.Event()
        c = StreamClient(s.login(), lambda pcm, ts, muted: got.append((ts, muted)),
                         settings={"params": {"block_ms": 20}, "model": "voice.pth"},
                         on_state=lambda k, i: ready.set() if i.get("engine") == "ready" else None)
        task = asyncio.create_task(c.run())
        await asyncio.wait_for(ready.wait(), 20)
        encoder = Encoder("opus")
        for i in range(400):
            await c.ws.send_bytes(P.pack_audio(i, i * P.FRAME, encoder.encode(np.zeros(P.FRAME, np.float32))))
        end = time.monotonic() + 10
        while (not got or got[-1][0] < 399 * P.FRAME) and time.monotonic() < end and not task.done():
            await asyncio.sleep(0.05)
        assert not task.done(), task.exception()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return got

    got = asyncio.run(go())
    assert got[-1] == (399 * P.FRAME, False)


def test_network_burst_is_not_muted(server):
    """一次到达 0.5 秒音频时不应丢弃。"""
    async def go():
        got, ready = [], asyncio.Event()
        c = StreamClient(s.login(), lambda pcm, ts, m: got.append(m),
                         on_state=lambda k, i: i.get("engine") == "ready" and ready.set())
        task = asyncio.create_task(c.run())
        await asyncio.wait_for(ready.wait(), 10)
        ts = await pump(c, 1)
        for i in range(25):
            c.send(np.ones(P.FRAME, np.float32) * 0.1, ts + i * P.FRAME)
        await asyncio.sleep(1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return got

    s = server()
    got = asyncio.run(go())
    assert len(got) == 75 and not any(got)
