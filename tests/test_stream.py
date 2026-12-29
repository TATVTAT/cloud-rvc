"""音频流的端到端测试。"""

import asyncio
import time

import numpy as np
import pytest

from cloud_rvc import protocol as P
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


def test_slow_engine_does_not_build_up_delay(server):
    """推理慢于实时：允许丢弃部分音频，延迟不能一直增加。"""
    async def go():
        delays, muted, sent = [], [], {}
        c = StreamClient(s.login(), lambda pcm, ts, m: (muted.append(m), delays.append(time.monotonic() - t0 - ts / P.RATE)))
        task = asyncio.create_task(c.run())
        await asyncio.wait_for(c.connected.wait(), 5)
        await asyncio.sleep(2)
        t0 = time.monotonic()
        await pump(c, 6)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return delays, muted

    s = server(CLOUD_RVC_FAKE_DELAY_MS="150")
    delays, muted = asyncio.run(go())
    assert any(muted) and not all(muted)
    assert max(delays) < 1.2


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


def test_newest_client_wins(server):
    async def go():
        a = StreamClient(s.login(), lambda *x: None)
        ta = asyncio.create_task(a.run())
        await asyncio.wait_for(a.connected.wait(), 5)
        b = StreamClient(s.login(), lambda *x: None)
        tb = asyncio.create_task(b.run())
        await asyncio.wait_for(b.connected.wait(), 5)
        with pytest.raises(Rejected):
            await asyncio.wait_for(ta, 5)
        await asyncio.sleep(0.5)
        assert b.connected.is_set()
        tb.cancel()
        await asyncio.gather(tb, return_exceptions=True)

    s = server()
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
