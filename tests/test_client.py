"""测试客户端核心库，需先在 clients/ 运行 cargo build --release -p cloud-rvc-core。"""

import asyncio
import json
import re
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest

from cloud_rvc import protocol as P
from conftest import ROOT, free_port
from stream_client import StreamClient, read_audio, write_wav

EXE = ROOT / "clients" / "target" / "release" / ("cloud-rvc-file" + (".exe" if sys.platform == "win32" else ""))
pytestmark = pytest.mark.skipif(not EXE.exists(), reason="client not built")
STEP = 0.05  # 测试音每个采样的弧度


def stored(s, **changes):
    return {"host": "127.0.0.1", "port": s.port, "key": s.key, "pin": s.fingerprint, **changes}


def run(tmp_path, login, seconds=2.0, settings=None):
    (tmp_path / "login.json").write_text(json.dumps(login), "utf-8")
    (tmp_path / "settings.json").write_text(json.dumps(settings or {}))
    write_wav(str(tmp_path / "in.wav"), (0.3 * np.sin(np.arange(int(seconds * P.RATE)) * STEP)).astype(np.float32))
    names = ("login.json", "in.wav", "out.wav", "settings.json")
    done = subprocess.run([str(EXE), *(str(tmp_path / n) for n in names)], capture_output=True, timeout=90)
    report = done.stdout.decode("utf-8")
    print(report, done.stderr.decode("utf-8", "replace"))
    assert done.returncode == 0
    return report, tmp_path / "out.wav"


def assert_no_raw_voice(out):
    # 模拟推理会改变频率，原频率上有能量说明漏了原声
    pcm = read_audio(str(out))
    spectrum = np.abs(np.fft.rfft(pcm))
    f0 = round(STEP * len(pcm) / (2 * np.pi))
    assert spectrum.max() > 0
    assert spectrum[f0 - 3 : f0 + 4].max() < 0.05 * spectrum.max()


def test_converts(server, tmp_path):
    report, out = run(tmp_path, stored(server()), 4, {"params": {"block_ms": 100}})
    assert report.startswith("OK") and "over QUIC" in report and "underruns 0 reconnects 0" in report
    assert int(re.search(r"delay (\d+)", report)[1]) < 300
    pcm = read_audio(str(out))
    assert 0.05 < np.abs(pcm[24000:]).max() < 0.5
    assert_no_raw_voice(out)


def test_client_owns_settings(server, tmp_path):
    s = server(model=False)
    (s.models / "voice.pth").write_bytes(b"PK-fake")
    params = {"block_ms": 200, "pitch": 5, "threshold": -50, "input_denoise": True}
    report, _ = run(tmp_path, stored(s), 2, {"model": "voice.pth", "params": params})
    assert report.startswith("OK") and "model voice.pth" in report
    saved = json.loads((s.data / "settings.json").read_text("utf-8"))
    assert params.items() <= saved["params"].items()


@pytest.mark.parametrize("change, message", [
    ({"key": "wrong"}, "密码已更改"),
    ({"pin": "0" * 64}, "证书已更换"),
])
def test_refuses(server, tmp_path, change, message):
    report, _ = run(tmp_path, stored(server(), **change))
    assert report.startswith("FATAL") and message in report and "relogin true" in report


def test_login(server, tmp_path):
    s = server()

    def login(address, password):
        return run(tmp_path, {"address": address, "password": password}, 1)[0]

    assert login(f"https://127.0.0.1:{s.port}/", s.password.upper().replace("-", "")).startswith("OK")
    wrong = json.loads(login(f"127.0.0.1:{s.port}", "wrong password").removeprefix("LOGIN "))
    assert wrong["message"] == "密码错误" and wrong["field"] == "password" and not wrong["relogin"]
    assert "连接被拒绝" in login(f"127.0.0.1:{free_port()}", s.password)
    assert "地址格式" in login("a b:c", s.password)


def test_login_at_another_service(tmp_path):
    with socket.create_server(("127.0.0.1", 0)) as other:
        def serve():
            connection, _ = other.accept()
            connection.recv(100)
            connection.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
            connection.close()

        threading.Thread(target=serve, daemon=True).start()
        report, _ = run(tmp_path, {"address": f"127.0.0.1:{other.getsockname()[1]}", "password": "x"}, 1)
        assert "不是 cloud-rvc 服务" in report


class Cable:
    """转发到服务器的网线，可以拔掉。"""

    def __init__(self, port):
        self.port, self.plugged, self.pairs = port, True, []
        self.listener = socket.create_server(("127.0.0.1", 0))
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            near, _ = self.listener.accept()
            if not self.plugged:
                near.close()
                continue
            far = socket.create_connection(("127.0.0.1", self.port))
            self.pairs.append((near, far))
            for a, b in ((near, far), (far, near)):
                threading.Thread(target=self._copy, args=(a, b), daemon=True).start()

    @staticmethod
    def _copy(a, b):
        try:
            while data := a.recv(65536):
                b.sendall(data)
            b.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def unplug(self):
        self.plugged = False
        for pair in self.pairs:
            for end in pair:
                end.shutdown(socket.SHUT_RDWR)
        self.pairs.clear()


def test_waits_for_a_seat(server, tmp_path):
    """断线后名额被占用时等待空位，不会挤掉别人；第一次连接就满员时直接结束。"""
    s = server(MAX_CLIENTS="1", CLOUD_RVC_HOLD="0.5")
    cable, events = Cable(s.port), []

    async def other():
        await asyncio.sleep(6)
        cable.unplug()
        await asyncio.sleep(1.5)
        b = StreamClient(s.login(), lambda *x: None, on_state=lambda kind, info: events.append(kind))
        task = asyncio.create_task(b.run())
        await asyncio.wait_for(b.connected.wait(), 5)
        cable.plugged = True
        assert "FATAL 人数已满" in (await asyncio.to_thread(run, tmp_path / "late", stored(s), 1))[0]
        await asyncio.sleep(3)
        assert b.connected.is_set() and not task.done()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        events.append("left")

    (tmp_path / "late").mkdir()
    with ThreadPoolExecutor() as pool:
        waiting = pool.submit(lambda: asyncio.run(other()))
        report, out = run(tmp_path, stored(s, port=cable.listener.getsockname()[1]), 19)
        waiting.result()
    assert report.startswith("OK") and "reconnects 0" not in report and events[-1] == "left"
    pcm = np.abs(read_audio(str(out))).reshape(19, -1).max(axis=1)
    assert pcm[2] > 0.05 and not pcm[7] and pcm[-1] > 0.05  # 变声、静音、恢复
    assert_no_raw_voice(out)


def test_restart_and_crash(server, tmp_path):
    s = server(CLOUD_RVC_FAKE_FAULT="crash:30")

    def restart():
        time.sleep(5)
        s.stop()
        s.start()

    thread = threading.Thread(target=restart)
    thread.start()
    report, out = run(tmp_path, stored(s), 14)
    thread.join()
    assert report.startswith("OK") and "reconnects 0" not in report
    assert_no_raw_voice(out)
