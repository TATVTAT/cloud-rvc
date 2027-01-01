"""测试手机后台程序，需先在 clients/ 运行 cargo build --release -p cloud-rvcd。"""

import base64
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request

import numpy as np
import pytest

from cloud_rvc import protocol as P
from cloud_rvc.settings import Secrets

from conftest import COMMAND, ROOT, Server, Ssh, free_port
from test_quic import Relay

EXE = ROOT / "clients" / "target" / "release" / ("cloud-rvcd" + (".exe" if sys.platform == "win32" else ""))
pytestmark = pytest.mark.skipif(not EXE.exists(), reason="daemon not built")


def kill(pid):
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
    else:
        os.kill(pid, signal.SIGKILL)


def alive(pid):
    if sys.platform == "win32":
        found = subprocess.run(["tasklist", "/NH", "/FI", f"PID eq {pid}"], capture_output=True)
        return b"cloud-rvcd" in found.stdout
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


class Phone:
    def __init__(self, data):
        self.data, self.folder = data, data / "phone"
        self.folder.mkdir(parents=True)
        self.prop = data / "module.prop"
        self.prop.write_text("id=cloud_rvc\ndescription=RVC\nversion=1\n", "utf-8", newline="\n")
        # venv 的 python.exe 会再启动一个进程，这里直接用原解释器
        python = getattr(sys, "_base_executable", sys.executable)
        self.env = {**os.environ, "CLOUD_RVC_DATA": str(data), "CLOUD_RVC_DOWNLOADS": str(data),
                    "CLOUD_RVC_MODULE": str(data), "CLOUD_RVC_LANGUAGE": "zh-CN", "PYTHONIOENCODING": "utf-8",
                    "CLOUD_RVC_BRIDGE": f"{python}|{ROOT / 'tests' / 'fake_bridge.py'}"}

    def __call__(self, cmd, **more):
        request = base64.b64encode(json.dumps({"cmd": cmd, **more}).encode()).decode()
        # 不用管道：Windows 上后台程序会继承并一直占用
        answer = self.data / "answer.json"
        with open(answer, "wb") as f:
            subprocess.run([str(EXE), "ctl", request], env=self.env, stdout=f, timeout=60, check=True)
        return json.loads(answer.read_text("utf-8"))

    def watch(self, name):
        out = self.data / name
        with open(out, "wb") as f:
            process = subprocess.Popen([str(EXE), "watch"], env=self.env, stdout=f)
        return process, lambda: [json.loads(line) for line in out.read_text("utf-8").splitlines(True) if line.endswith("\n")]

    def connect(self, s, **changes):
        form = {"way": "password", "address": f"127.0.0.1:{s.port}", "password": s.password}
        if isinstance(s, Ssh):
            form = {"way": "ssh", "address": "127.0.0.1", "port": s.port, "user": s.user, "password": s.password}
        return self("login", form={**form, **changes})

    def login(self, s, apps=("com.example.chat",)):
        assert self.connect(s) is None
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

    def description(self, state, about="RVC 实时变声麦克风，需连接 cloud-rvc 服务端", seconds=5):
        """root 管理器模块列表中显示的说明。"""
        expected = f"[{state}] {about}"
        end = time.monotonic() + seconds
        while (lines := self.prop.read_text("utf-8").splitlines())[1] != f"description={expected}":
            assert time.monotonic() < end, lines
            time.sleep(0.05)
        assert (lines[0], *lines[2:]) == ("id=cloud_rvc", "version=1")

    def notice(self, test, seconds=10):
        """等待通知的内容满足条件。"""
        end, cards = time.monotonic() + seconds, []
        while time.monotonic() < end:
            file = self.folder / "notice.txt"
            cards = [line for line in file.read_text("utf-8").splitlines(True) if line.endswith("\n")] if file.exists() else []
            if cards and cards[-1] != "closed\n" and test(card := json.loads(cards[-1])):
                return card
            time.sleep(0.05)
        raise AssertionError(cards[-3:])

    def click(self, text):
        card = self.notice(lambda c: text in [name for _, name in c["buttons"]])
        (self.folder / f"{next(id for id, name in card['buttons'] if name == text)}.click").touch()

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


def test_app_opens_the_microphone_early(server, phone):
    phone.login(server())
    phone("start")
    before = phone.ready()["snapshot"]["delay_ms"]
    (phone.folder / "stuck").touch()
    phone.wait(lambda s: s["snapshot"]["delay_ms"] is None)
    phone("status")
    time.sleep(3)
    # 延迟不会一直增加，仍显示麦克风的音量
    status = phone("status")
    heard, played = np.max(status["levels"], axis=0)
    assert status["snapshot"]["delay_ms"] is None and heard > 1000 and played == 0
    (phone.folder / "stuck").unlink()
    phone.ready()
    time.sleep(1)
    assert phone("status")["snapshot"]["delay_ms"] <= before + 100


def test_recorder(server, phone):
    phone.login(server())
    config, mic = {"apps": ["com.example.chat"], "settings": {}}, phone.folder / "mic"
    assert phone("get_config")["recorder"] == "mic"
    phone("set_config", config={**config, "recorder": "call"})
    phone("start")
    phone.ready()
    time.sleep(1)
    assert mic.read_text() == "7" and phone("get_config")["recorder"] == "call"
    # 自动补回音量
    phone("status")
    time.sleep(0.5)
    assert np.max(phone("status")["levels"], axis=0)[0] > 90
    # 切换到备用进程后仍然有效，变声中可以更换
    mic.unlink()
    kill(phone.bridges()[1])
    phone.wait(lambda _: mic.exists() and mic.read_text() == "7")
    phone("set_config", config={**config, "recorder": "mic"})
    phone.wait(lambda _: mic.read_text() == "1")
    time.sleep(1)
    assert np.abs(phone.heard(phone.bridges()[1], 0.5)).max() > 1000


def test_unknown_recorder(server, phone):
    """设置中有不认识的录音方式时，其他设置和登录信息不受影响。"""
    phone.login(server())
    phone("set_config", config={"apps": ["com.example.chat"], "settings": {}, "recorder": "call"})
    phone("quit")
    time.sleep(1)
    path = phone.data / "config.json"
    saved = json.loads(path.read_text("utf-8"))
    path.write_text(json.dumps({**saved, "recorder": "raw"}), "utf-8")
    config = phone("get_config")
    assert config["recorder"] == "mic" and config["address"] and config["apps"] == ["com.example.chat"]


def test_effects(phone):
    assert [e["kind"] for e in phone("effects")] == ["aec", "ns"]
    (phone.folder / "refuse-effects").touch()
    assert phone("effects") is None


def test_stop(server, phone):
    def stop():
        return subprocess.run([str(EXE), "stop"], env=phone.env, timeout=20).returncode == 0

    assert not stop() and not (phone.data / "log.txt").exists()
    s = server()
    phone.login(s)
    phone("start")
    phone.ready()
    worker, bridges = int((phone.data / "worker.pid").read_text()), phone.bridges()
    assert stop() and not alive(worker)
    assert all((phone.folder / f"{pid}.quit").exists() for pid in bridges)
    phone.description("未开始")
    assert not stop() and (phone.data / "worker.pid").read_text() == str(worker)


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


def test_start_restores_the_system_microphone(server, phone):
    phone.login(server())
    phone("start")
    (phone.folder / "refuse").touch()
    for pid in phone.bridges():
        kill(pid)
    phone.wait(lambda s: s["audio_error"] and "失效" in s["audio_error"])
    assert "拒绝" in phone("start")["error"]
    assert not phone("status")["converting"]
    (phone.folder / "refuse").unlink()
    assert phone("start") is None
    phone.ready()
    assert (phone.folder / "mute").read_text() == "off"


def test_reinstalled_app(server, phone):
    phone.login(server())
    phone("start")
    phone.ready()
    old = phone.bridges()
    (phone.folder / "refuse").touch()
    (phone.folder / "reinstalled").touch()
    phone.wait(lambda s: s["audio_error"] and "部分应用未替换麦克风" in s["audio_error"])
    assert phone.bridges() == old
    (phone.folder / "refuse").unlink()
    phone.wait(lambda s: not s["audio_error"])
    assert not set(old) & set(phone.bridges())
    assert all((phone.folder / f"{pid}.quit").exists() for pid in old)
    phone.ready()


def test_refused_after_choosing_another_app(server, phone):
    phone.login(server())
    phone("start")
    (phone.folder / "refuse").touch()
    both = {"apps": ["com.example.chat", "com.example.new"], "settings": {}}
    assert "拒绝" in phone("set_config", config=both)["error"]
    assert "部分应用未替换麦克风" in phone("status")["audio_error"]
    phone("set_config", config={**both, "apps": ["com.example.chat"]})  # 取消选择
    assert not phone("status")["audio_error"]
    assert "拒绝" in phone("set_config", config=both)["error"]
    (phone.folder / "refuse").unlink()
    phone.wait(lambda s: not s["audio_error"])
    assert all("com.example.new" in (phone.folder / f"{pid}.args").read_text() for pid in phone.bridges())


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
    wrong = phone.connect(s, password="wrong password")["error"]
    assert wrong["field"] == "password" and wrong["message"] == "密码错误"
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
    assert [(f["name"], f["size"]) for f in state["files"]] == [("新 模型#1.pth", 5_000_002)] and state["gpu"] == "fake"
    assert phone("delete_file", name="新 模型#1.pth") is None
    assert phone("server_state")["files"] == []


def test_picked_files(server, phone):
    """系统文件选择器选中的文件由页面发到本机端口。"""
    s = server(model=False)
    phone.login(s)
    body = b"PK" + np.random.default_rng(1).bytes(5_000_000)

    def send(url, data, method="POST"):
        request = urllib.request.Request(url, data, method=method, headers={"Origin": "https://mui.kernelsu.org"})
        with urllib.request.urlopen(request, timeout=20) as answer:
            assert answer.headers["Access-Control-Allow-Origin"] == "*"
            return answer.status

    def finish():
        end = time.monotonic() + 20
        while (status := phone("status")["upload"])["active"]:
            assert time.monotonic() < end
        return status

    url = phone("receive", files=["新 模型#1.pth", "二.index"])
    assert "正在上传" in str(phone("receive", files=["x.pth"])["error"])
    with pytest.raises(OSError):  # 其他应用不知道随机编号
        send(url.rsplit("/", 1)[0] + "/guess/0", b"PK" + b"x" * 5_000_000)
    assert send(url + "/0", None, "OPTIONS") == 204
    assert send(url + "/0", body) == 200 and send(url + "/1", b"index") == 200
    assert finish()["done"] == ["新 模型#1.pth", "二.index"]
    assert (s.models / "新 模型#1.pth").read_bytes() == body
    with pytest.raises(OSError):  # 上传结束后端口关闭
        send(url + "/0", b"x")
    # 服务器拒绝、页面中途关闭
    url = phone("receive", files=["bad.pth"])
    send(url + "/0", b"<html>")
    assert "无效" in finish()["failure"]
    url = phone("receive", files=["cut.pth"])
    with socket.create_connection(("127.0.0.1", int(url.split(":")[2].split("/")[0]))) as page:
        page.sendall(f"POST /{url.rsplit('/', 1)[1]}/0 HTTP/1.1\r\nContent-Length: 9000000\r\n\r\nPK".encode())
        time.sleep(0.5)
    assert finish()["failure"]
    # 取消
    url = phone("receive", files=["cancel.pth"])
    with socket.create_connection(("127.0.0.1", int(url.split(":")[2].split("/")[0]))) as page:
        page.sendall(f"POST /{url.rsplit('/', 1)[1]}/0 HTTP/1.1\r\nContent-Length: 9000000\r\n\r\nPK".encode())
        time.sleep(0.5)
        phone("upload_cancel")
        assert finish()["done"] == []
    assert [f["name"] for f in phone("server_state")["files"]] == ["新 模型#1.pth", "二.index"]


def test_ssh_login(ssh, phone):
    def login(**changes):
        return phone.connect(ssh, **changes)

    def refused(**changes):
        error = login(**changes)["error"]
        return error["field"], error["message"]

    assert refused(password="wrong") == ("password", "用户名或 SSH 密码错误")
    assert refused(user="ubuntu") == ("password", "用户名或 SSH 密码错误")
    ssh.refused = 2
    assert refused(password="wrong")[1] == "服务器不支持 SSH 密码登录"
    ssh.refused = 1
    assert refused(port=free_port()) == ("port", "连接被拒绝，请检查端口和服务器")
    assert refused(port=ssh.service.port) == ("port", "SSH 连接失败，请检查端口和服务器")
    # 误填的密码不能用来解析域名
    assert refused(address="example-password") == ("address", "地址格式不正确")
    ssh.installed = False
    assert "未找到 cloud-rvc" in refused()[1]
    ssh.installed = True
    assert login() is None
    config = phone("get_config")
    assert (config["way"], config["address"]) == ("ssh", f"root@127.0.0.1:{ssh.port}")
    assert config["defaults"]["block_ms"] == 250
    assert phone("server_state")["files"][0]["name"] == "voice.pth"
    # 会话可以重复使用，不必每次登录
    logins = len([q for q in ssh.asked if q.startswith("password ")])
    for _ in range(3):
        assert phone("server_state")["gpu"] == "fake"
    assert len([q for q in ssh.asked if q.startswith("password ")]) == logins
    # 上传和删除
    (phone.data / "新.pth").write_bytes(b"PK" + b"0" * 5_000_000)
    assert phone("upload", files=["新.pth"]) is True
    end = time.monotonic() + 15
    while (status := phone("status")["upload"])["active"]:
        assert time.monotonic() < end
    assert status["done"] == ["新.pth"]
    assert phone("delete_file", name="新.pth") is None
    # 服务器换了密钥时需要确认
    ssh.disconnect()
    ssh.seed = 2
    ssh.connect()
    assert "身份已变更" in phone("server_state")["error"]["message"]
    assert login()["error"]["changed"]
    assert login(trust=True) is None and login() is None
    assert phone("server_state")["files"]
    # SSH 密码更改后需要重新登录
    ssh.password = "another"
    ssh.disconnect()
    ssh.connect()
    error = phone("server_state")["error"]
    assert error["relogin"] and "SSH 密码已更改" in error["message"]
    assert "ssh password" not in (phone.data / "log.txt").read_text("utf-8")


def test_ssh_user(ssh, phone):
    ssh.user = "ubuntu"
    for code, text in ((1, "sudo: a terminal is required\nsudo: a password is required\n"),
                       (127, f"{COMMAND.strip()}: line 1: exec: sudo: not found\n")):
        ssh.sudo = code, text
        error = phone.connect(ssh)["error"]
        assert (error["field"], error["message"]) == ("user", "没有权限，请使用 root")
    # 服务未运行时退出码为 3，sudo 的警告不影响登录
    ssh.sudo, ssh.running = (0, "sudo: unable to resolve host example\n"), False
    ssh.service.stop()
    assert phone.connect(ssh) is None
    assert phone("get_config")["address"] == f"ubuntu@127.0.0.1:{ssh.port}"
    assert phone("server_state")["error"]["stopped"]
    assert phone("service", action="start") is None
    assert phone("server_state")["files"]


def test_ssh_service(ssh, phone):
    phone.login(ssh)
    assert phone("service", action="stop") is None
    assert phone("server_state")["error"]["stopped"]
    ssh.broken = "RuntimeError: No CUDA GPUs are available"
    assert phone("service", action="start")["error"]["message"] == ssh.broken
    ssh.broken = ""
    assert phone("service", action="start") is None
    assert phone("server_state")["files"]
    assert phone("service", action="password")["error"]["message"] == "不支持的操作"
    # 服务的端口和密码改变后自动更新
    ssh.service.port = free_port()
    Secrets(ssh.service.data).reset()
    ssh.service.password = Secrets(ssh.service.data).password
    assert phone("service", action="restart") is None
    assert phone("server_state")["files"]


def test_ssh_converts(ssh, phone):
    ssh.service.port = Relay(ssh.service.port, lambda _: True).listener.getsockname()[1]  # UDP 不通
    phone.login(ssh)
    assert phone("start") is None
    assert phone.ready()["snapshot"]["protocol"] == "WebSocket"
    time.sleep(1.5)
    active = phone.bridges()[-1]
    assert np.abs(phone.heard(active, 0.5)).max() > 1000
    # 断网时静音，恢复后自动重连
    ssh.disconnect()
    phone.wait(lambda s: not s["snapshot"]["connected"])
    time.sleep(1)
    assert not phone.heard(active, 0.4).any()
    ssh.connect()
    phone.ready()
    # 变声期间更改密码，重启后自动更新登录信息
    Secrets(ssh.service.data).reset()
    ssh.service.password = Secrets(ssh.service.data).password
    phone.wait(lambda s: not s["snapshot"]["connected"])
    phone.ready()
    time.sleep(1.5)
    assert np.abs(phone.heard(active, 0.5)).max() > 1000 and phone("status")["snapshot"]["reconnects"]


def test_ssh_with_udp(ssh, phone):
    """UDP 可用时直接使用 QUIC，不受 SSH 中断影响。"""
    phone.login(ssh)
    assert phone("start") is None
    before = phone.ready()["snapshot"]
    assert before["protocol"] == "QUIC"
    active = phone.bridges()[-1]
    ssh.disconnect()
    time.sleep(3)
    after = phone("status")["snapshot"]
    assert after["connected"] and after["reconnects"] == before["reconnects"]
    assert np.abs(phone.heard(active, 0.5)).max() > 1000
    ssh.connect()
    # 更改密码后经 SSH 取得新的登录信息
    Secrets(ssh.service.data).reset()
    ssh.service.password = Secrets(ssh.service.data).password
    phone.wait(lambda s: not s["snapshot"]["connected"])
    assert phone.ready()["snapshot"]["protocol"] == "QUIC"
    time.sleep(1.5)
    assert np.abs(phone.heard(active, 0.5)).max() > 1000


def test_reset(server, phone):
    s = server()
    phone.login(s)
    phone("start")
    phone.ready()
    assert phone("reset")["error"]["message"] == "变声中不可清除数据"
    phone("stop")
    assert phone("status")["holding"]
    assert phone("reset") is None
    assert not phone("status")["holding"]
    assert not any((phone.data / name).exists() for name in ("config.json", "log.old.txt"))
    config = phone("get_config")
    assert config["address"] is None and config["apps"] == [] and config["settings"]["model"] == ""
    assert phone("server_state")["error"]["relogin"]
    assert (s.models / "voice.pth").exists()


def test_log(server, phone):
    log, old = phone.data / "log.txt", phone.data / "log.old.txt"
    choices = {"apps": ["com.example.chat"], "settings": {}}
    phone.login(server())
    assert phone("start") is None
    assert "microphone for com.example.chat" in log.read_text("utf-8")
    # 关闭后不再写入，包括正在运行的虚拟麦克风进程
    phone("set_config", config={**choices, "silent": True})
    before, bridges = log.read_bytes(), phone.bridges()
    kill(bridges[-1])
    phone.wait(lambda _: len(phone.bridges()) == 2 and phone.bridges() != bridges)
    assert log.read_bytes() == before
    phone("quit")
    assert phone("get_config")["silent"]
    assert log.read_bytes() == before
    old.write_bytes(before)
    # 清空日志，并记下最近一条服务端错误的时间
    assert phone("clear_log", last=12.5) is None
    assert not old.exists() and phone("get_config")["cleared"] == 12.5
    phone("clear_log", last=0)
    phone("set_config", config={**choices, "silent": False})
    assert phone("get_config")["cleared"] == 12.5
    assert phone("start") is None
    assert "microphone for" in log.read_text("utf-8")
    phone("clear_log", last=0)
    assert "microphone for" not in log.read_text("utf-8")


def test_describes_itself(server, phone):
    """模块列表中的说明随状态变化。"""
    phone("status")
    phone.description("未连接")
    phone.login(server())
    phone.description("未开始")
    phone("set_config", config={"apps": ["com.example.chat"], "settings": {"model": "voice.pth"}})
    phone("start")
    phone.ready()
    phone.description("正在变声：voice")
    phone("stop")
    phone.description("已停止，已静音")
    phone("quit")
    phone.description("未开始")
    # 断电重启后不保留上次的状态
    phone.prop.write_text(phone.prop.read_text("utf-8").replace("未开始", "正在变声：voice"), "utf-8", newline="\n")
    subprocess.run([str(EXE), "boot"], env=phone.env, timeout=30, check=True)
    phone.description("未开始")
    assert not (phone.folder / "notice.txt").exists()


def test_english(server, phone):
    """系统语言不是中文时，通知和模块说明显示英文。"""
    phone.env["CLOUD_RVC_LANGUAGE"] = "en-US"
    about = "Real-time RVC voice changer for the microphone, requires a cloud-rvc server"
    s = server()
    phone.login(s)
    phone.description("Not started", about)
    phone("set_config", config={"apps": ["com.example.chat"], "settings": {"model": "voice.pth"}, "notice": True})
    phone("start")
    phone.ready()
    phone.description("Converting: voice", about)
    card = phone.notice(lambda c: c["title"] == "Converting")
    assert [name for _, name in card["buttons"]] == ["Stop", "Model", "Pitch"]
    phone.click("Pitch")
    assert phone.notice(lambda c: c["title"] == "Pitch settings 0")["text"] == "Converting"
    phone.click("+1")
    phone.click("Done")
    phone.notice(lambda c: c["text"].endswith(" · Pitch +1"))
    phone.click("Model")
    phone.notice(lambda c: c["title"] == "voice" and c["text"] == "1/1")
    phone.click("Done")
    s.stop()
    phone.notice(lambda c: c["text"].startswith("Muted, "))
    phone.click("Stop")
    phone.description("Stopped, muted", about)


def test_notice(server, phone):
    s = server()
    (s.models / "other.pth").write_bytes((s.models / "voice.pth").read_bytes())
    phone.connect(s)

    def configure(**changes):
        config = {"apps": ["com.example.chat"], "settings": {"model": "voice.pth"}, "notice": True, **changes}
        assert phone("set_config", config=config) is None

    # 未运行时不显示
    configure()
    time.sleep(0.5)
    assert not (phone.folder / "notice.txt").exists()
    assert phone("start") is None
    card = phone.notice(lambda c: c["title"] == "正在变声" and c["brief"])
    assert card["text"].startswith("voice · ") and card["brief"] in card["text"]
    assert abs(card["since"] / 1000 - time.time()) < 30
    # 音调立即生效，界面重新读取设置
    phone.click("音调")
    for pitch in ("+1", "+2"):
        phone.click("+1")
        phone.notice(lambda c: c["title"] == f"音调设置 {pitch}")
    phone.click("−1")
    phone.notice(lambda c: c["title"] == "音调设置 +1" and c["text"] == "正在变声" and c["main"] == "higher")
    phone.click("完成")
    phone.notice(lambda c: "音调 +1" in c["text"])
    assert phone("get_config")["settings"]["params"]["pitch"] == 1 and phone("status")["edits"] == 3
    # 换模型
    phone.click("模型")
    phone.notice(lambda c: (c["title"], c["text"]) == ("voice", "2/2"))
    phone.click("下个")
    phone.notice(lambda c: c["title"] == "other" and c["text"].startswith("1/2"))
    phone.wait(lambda st: st["snapshot"]["model"] == "other.pth" and st["snapshot"]["engine"] == "ready")
    phone.click("完成")
    assert phone.notice(lambda c: c["title"] == "正在变声")["text"].startswith("other · ")
    # 点击通知后打不开模块页面
    (phone.folder / "lost.click").touch()
    phone.notice(lambda c: c["text"] == "无法打开模块页面")
    # 不带 notice 的请求不改变开关
    phone("set_config", config={"apps": ["com.example.chat"], "settings": {"model": "other.pth"}})
    assert phone("get_config")["notice"]
    # 停止后保持静音，退出需要确认
    phone.click("停止")
    phone.notice(lambda c: (c["title"], c["text"], c["since"]) == ("已停止", "麦克风：静音", 0))
    active = phone.bridges()[-1]
    time.sleep(0.8)
    phone.click("退出")
    phone.notice(lambda c: c["text"] == "所选应用将收到原声")
    phone.click("取消")
    phone.notice(lambda c: c["title"] == "已停止")
    assert phone("status")["holding"] and not phone.heard(active, 0.3).any()
    phone.click("开始")
    phone.notice(lambda c: c["title"] == "正在变声")
    # 关闭开关或退出后消失
    shown = phone.folder / "notice.txt"

    def closed():
        end = time.monotonic() + 5
        while not shown.read_text("utf-8").endswith("closed\n"):
            assert time.monotonic() < end
        shown.unlink()

    configure(notice=False)
    closed()
    configure()
    phone.click("停止")
    phone.click("退出")
    phone.click("恢复")
    closed()
    assert not phone("status")["holding"]


def test_leaves_when_idle(server, phone):
    """没有运行时，后台程序自行退出。"""
    phone.env["CLOUD_RVC_IDLE"] = "2"
    worker = phone.data / "worker.pid"

    def gone(seconds):
        pid, end = int(worker.read_text()), time.monotonic() + seconds
        while alive(pid):
            if time.monotonic() > end:
                return False
            time.sleep(0.1)
        return True

    phone.connect(server())
    phone("set_config", config={"apps": ["com.example.chat"], "settings": {}, "notice": True})
    page, _ = phone.watch("watch.txt")
    assert not gone(4)  # 页面打开期间保留
    page.kill()
    assert gone(8)
    assert phone("start") is None  # 再次使用时重新启动
    phone.ready()
    assert not gone(4)
    phone("stop")
    assert not gone(4) and phone("status")["holding"]  # 停止后保持静音
    phone.click("退出")
    phone.click("恢复")
    assert gone(8)
    phone.description("未开始")


def test_notice_refused(server, phone):
    phone.login(server())
    (phone.folder / "refuse-notice").touch()
    phone("set_config", config={"apps": ["com.example.chat"], "settings": {}, "notice": True})
    assert phone("start") is None
    phone.wait(lambda s: s["notice_error"] == "通知无法显示：系统拒绝显示")
    phone.ready()  # 不影响变声
