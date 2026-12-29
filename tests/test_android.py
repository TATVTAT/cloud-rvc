"""测试手机后台程序，需先在 clients/ 运行 cargo build --release -p cloud-rvcd。"""

import base64
import json
import os
import signal
import subprocess
import sys
import time

import numpy as np
import pytest

from cloud_rvc import protocol as P
from cloud_rvc.settings import Secrets

from conftest import ROOT, Server

EXE = ROOT / "clients" / "target" / "release" / ("cloud-rvcd" + (".exe" if sys.platform == "win32" else ""))
pytestmark = pytest.mark.skipif(not EXE.exists(), reason="daemon not built")


def kill(pid):
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
    else:
        os.kill(pid, signal.SIGKILL)


class Phone:
    def __init__(self, data):
        self.data, self.folder = data, data / "phone"
        self.folder.mkdir(parents=True)
        # venv 的 python.exe 会再启动一个进程，这里直接用原解释器
        python = getattr(sys, "_base_executable", sys.executable)
        self.env = {**os.environ, "CLOUD_RVC_DATA": str(data), "CLOUD_RVC_DOWNLOADS": str(data), "PYTHONIOENCODING": "utf-8",
                    "CLOUD_RVC_BRIDGE": f"{python}|{ROOT / 'tests' / 'fake_bridge.py'}"}

    def __call__(self, cmd, **more):
        request = base64.b64encode(json.dumps({"cmd": cmd, **more}).encode()).decode()
        # 不用管道：Windows 上后台程序会继承并一直占用
        answer = self.data / "answer.json"
        with open(answer, "wb") as f:
            subprocess.run([str(EXE), "ctl", request], env=self.env, stdout=f, timeout=30, check=True)
        return json.loads(answer.read_text("utf-8"))

    def watch(self, name):
        out = self.data / name
        with open(out, "wb") as f:
            process = subprocess.Popen([str(EXE), "watch"], env=self.env, stdout=f)
        return process, lambda: [json.loads(line) for line in out.read_text("utf-8").splitlines(True) if line.endswith("\n")]

    def login(self, s, apps=("com.example.chat",)):
        assert self("login", address=f"127.0.0.1:{s.port}", password=s.password) is None
        self("set_config", config={"apps": list(apps), "settings": {}})

    def wait(self, test, seconds=15):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            status = self("status")
            if test(status):
                return status
            time.sleep(0.1)
        raise AssertionError(status)

    def ready(self):
        return self.wait(lambda s: s["converting"] and s["snapshot"] and s["snapshot"]["engine"] == "ready"
                         and s["snapshot"]["delay_ms"])

    def bridges(self):
        return json.loads((self.data / "session.json").read_text())["bridges"]

    def heard(self, pid, last=None):
        pcm = np.frombuffer((self.folder / f"{pid}.pcm").read_bytes(), "<i2")
        return pcm if last is None else pcm[-int(last * P.RATE):]

    def assert_never_raw(self):
        """模拟推理会改变频率，原频率上有能量说明漏了原声。"""
        for file in self.folder.glob("*.pcm"):
            pcm = np.frombuffer(file.read_bytes(), "<i2").astype(float)
            for at in range(0, len(pcm) - P.RATE // 2, P.RATE // 2):
                part = np.abs(np.fft.rfft(pcm[at : at + P.RATE // 2] * np.hanning(P.RATE // 2)))
                f0 = round(0.05 * (P.RATE // 2) / (2 * np.pi))
                if part.max() > 1e4:
                    # 声音较短时频谱会变宽，放宽限制
                    full = np.mean(pcm[at : at + P.RATE // 2] != 0) > 0.8
                    assert part[f0 - 3 : f0 + 4].max() < (0.1 if full else 0.5) * part.max(), file


@pytest.fixture
def phone(tmp_path):
    p = Phone(tmp_path / "data")
    yield p
    p("quit")
    p.assert_never_raw()


def test_converts_stops_and_quits(server, phone):
    assert phone("start")["error"] == "请先连接服务器"
    s = server()
    phone.login(s, apps=())
    assert "应用" in phone("start")["error"] and not phone("status")["holding"]
    assert phone("apps") == [{"id": "com.example.chat", "name": "聊天", "system": False}]
    phone.login(s)
    assert phone("start") is None
    phone.ready()
    time.sleep(1.5)
    standby, active = phone.bridges()
    assert np.abs(phone.heard(active, 0.5)).max() > 1000
    assert not phone.heard(standby).any()
    status = phone("status")
    heard, played = np.max(status["levels"], axis=0)
    assert heard > 1000 and played > 1000 and status["audio_error"] is None
    # 停止后仍不使用真实麦克风，只有静音
    phone("stop")
    time.sleep(0.8)
    status = phone("status")
    assert status["holding"] and not status["converting"]
    assert not phone.heard(active, 0.4).any()
    phone("quit")
    assert all((phone.folder / f"{pid}.quit").exists() for pid in (standby, active))
    for _ in range(3):  # 旧进程退出期间页面仍会查询
        assert not phone("status")["holding"]
        phone("quit")


def test_tells_the_page(server, phone):
    first, lines = phone.watch("first.txt")
    s = server()
    time.sleep(1)
    phone.login(s)
    time.sleep(6)
    states = [line["status"] for line in lines() if "status" in line]
    assert 20 < len(states) < 60 and states[-1]["upload"]["active"] is False
    answers = [line["server"] for line in lines() if "server" in line]
    assert answers and all(a["files"][0]["name"] == "voice.pth" for a in answers)
    # 新页面打开后，旧的结束
    second, more = phone.watch("second.txt")
    assert first.wait(3) == 0
    phone("start")
    phone.ready()
    time.sleep(1)
    assert more()[-1]["status"]["converting"]
    phone("quit")
    assert second.wait(3) == 0


def test_bridge_and_worker_crashes(server, phone):
    phone.login(server())
    phone("start")
    phone.ready()
    standby, active = phone.bridges()
    kill(active)
    phone.wait(lambda s: standby == phone.bridges()[-1] and len(phone.bridges()) == 2)
    time.sleep(1.5)
    assert np.abs(phone.heard(standby, 0.5)).max() > 1000  # 备用进程已接管
    # worker 崩溃时保持静音，直到新的接管
    before = phone.bridges()
    kill(int((phone.data / "worker.pid").read_text()))
    phone.wait(lambda s: s["converting"] and phone.bridges() != before)
    phone.ready()
    time.sleep(1.5)
    assert np.abs(phone.heard(phone.bridges()[-1], 0.5)).max() > 1000


def test_refused_by_the_system(server, phone):
    phone.login(server())
    (phone.folder / "refuse").touch()
    assert "拒绝" in phone("start")["error"]
    assert not phone("status")["holding"]
    (phone.folder / "refuse").unlink()
    (phone.folder / "refuse-shell").touch()  # 改用 root
    assert phone("start") is None
    assert (phone.folder / f"{phone.bridges()[-1]}.args").read_text().startswith("run 0 ")
    # 全部失效时关闭系统麦克风
    (phone.folder / "refuse").touch()
    for pid in phone.bridges():
        kill(pid)
    phone.wait(lambda s: s["audio_error"] and "失效" in s["audio_error"])
    assert (phone.folder / "mute").read_text() == "on"
    phone("quit")
    assert (phone.folder / "mute").read_text() == "off"


def test_new_password_keeps_silence(server, phone):
    s = server()
    phone.login(s)
    phone("start")
    phone.ready()
    active = phone.bridges()[-1]
    Secrets(s.data).reset()
    status = phone.wait(lambda st: st["snapshot"] and st["snapshot"]["fatal"] and not st["converting"])
    assert status["holding"] and status["snapshot"]["relogin"]
    time.sleep(0.8)
    assert not phone.heard(active, 0.4).any()
    # 重新登录期间同样保持静音
    wrong = phone("login", address=f"127.0.0.1:{s.port}", password="wrong password")["error"]
    assert wrong["password"] and wrong["message"] == "密码错误"
    s.password = Secrets(s.data).password
    phone.login(s)
    assert phone("status")["holding"] and phone.bridges()[-1] == active
    assert not phone.heard(active, 0.4).any()
    assert phone("start") is None
    phone.ready()


def test_other_server_keeps_silence(server, phone, tmp_path):
    phone.login(server())
    phone("start")
    phone.ready()
    active = phone.bridges()[-1]
    (tmp_path / "second").mkdir()
    other = Server(tmp_path / "second")
    try:
        phone.login(other)
        status = phone("status")
        assert status["holding"] and not status["converting"]
        time.sleep(0.8)
        assert not phone.heard(active, 0.4).any()
    finally:
        other.stop()


def test_model_files(server, phone):
    s = server(model=False)
    assert phone("server_state")["error"]["relogin"]
    phone.login(s)
    (phone.data / "新 模型#1.pth").write_bytes(b"PK" + b"0" * 5_000_000)
    (phone.data / "bad.pth").write_bytes(b"<html>")
    (phone.data / "private.txt").write_bytes(b"x")
    assert [f["name"] for f in phone("downloads")] == ["bad.pth", "新 模型#1.pth"]

    def upload(*names):
        assert phone("upload", files=names) is True
        end = time.monotonic() + 15
        while (status := phone("status")["upload"])["active"]:
            assert time.monotonic() < end
        return status

    assert upload("新 模型#1.pth")["done"] == ["新 模型#1.pth"]
    assert "无效" in upload("bad.pth")["failure"]
    assert phone("upload", files=["private.txt", "../secret.pth"])["error"]["message"] == "文件不存在"
    state = phone("server_state")
    assert state["files"] == [{"name": "新 模型#1.pth", "size": 5_000_002}] and state["gpu"] == "fake"
    assert phone("delete_file", name="新 模型#1.pth") is None
    assert phone("server_state")["files"] == []
