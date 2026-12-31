import json
import os
import socket
import socketserver
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from cloud_rvc.protocol import Server as Login
from cloud_rvc.settings import Choice, Secrets, Settings

ROOT = Path(__file__).resolve().parents[1]
SSH = ROOT / "clients" / "target" / "release" / ("fake-ssh" + (".exe" if sys.platform == "win32" else ""))
COMMAND = "env LANGUAGE=zh /usr/local/bin/cloud-rvc "


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# Windows 上，对方关闭 UDP 端口后 asyncio 会停止接收，需要重新开始。Linux 没有这个问题。
ON_WINDOWS = """
import asyncio
from aioquic.asyncio.server import QuicServer
from cloud_rvc.__main__ import main
QuicServer.error_received = lambda self, exc: asyncio.get_running_loop().call_soon(self._transport._loop_reading)
main()
"""


class Server:
    """使用模拟推理的真实服务进程。"""

    def __init__(self, tmp: Path, model=True, **env):
        self.data, self.models = tmp / "data", tmp / "models"
        self.models.mkdir(parents=True)
        if model:
            (self.models / "voice.pth").write_bytes(b"PK-fake")
        settings = Settings(self.data)
        settings.remember(Choice("voice.pth" if model else ""))
        self.fingerprint = settings.tls()[1]
        self.secrets = Secrets(self.data, env.get("PASSWORD", ""))
        self.password, self.key = self.secrets.password, self.secrets.key
        self.port = free_port()
        self.env = {**os.environ, "PYTHONPATH": str(ROOT / "server"), **env}
        self.log = (tmp / "server.log").open("ab")
        self.start()

    def start(self):
        self.proc = subprocess.Popen(
            [sys.executable, *(["-c", ON_WINDOWS] if os.name == "nt" else ["-m", "cloud_rvc"]), "--fake", "--host", "127.0.0.1", "--port", str(self.port),
             "--data", str(self.data), "--models", str(self.models)],
            env=self.env, stdout=self.log, stderr=self.log,
        )
        context = ssl._create_unverified_context()
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context))
        for _ in range(150):
            assert self.proc.poll() is None, "server exited"
            try:
                opener.open(f"https://127.0.0.1:{self.port}/healthz", timeout=1)
                return
            except OSError:
                time.sleep(0.1)
        raise AssertionError("server did not start")

    def stop(self):
        self.proc.kill()
        self.proc.wait()

    def login(self, **changes) -> Login:
        return Login(**{"host": "127.0.0.1", "port": self.port, "key": self.key,
                        "fingerprint": self.fingerprint, **changes})


class Ssh:
    """运行 cloud-rvc 的服务器，只能经 SSH 访问。"""

    def __init__(self, service: Server):
        self.service, self.password, self.running, self.broken = service, "ssh password", True, ""
        self.refused = 1  # 2 表示不允许密码登录
        self.user, self.sudo = "root", (0, "")  # 非 root 用户经 sudo 执行时的退出码和提示
        self.asked, self.installed, self.port, self.seed = [], True, free_port(), 1
        test = self

        class Answer(socketserver.StreamRequestHandler):
            def handle(self):
                code, out, err = test.answer(self.rfile.readline().decode().rstrip("\n"))
                self.wfile.write(json.dumps({"code": code, "out": out, "err": err}).encode())

        self.answers = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Answer)
        threading.Thread(target=self.answers.serve_forever, daemon=True).start()
        self.connect()

    def connect(self):
        self.proc = subprocess.Popen([str(SSH), str(self.port), str(self.seed), str(self.answers.server_address[1])],
                                     stdout=subprocess.PIPE)
        assert self.proc.stdout.readline().strip() == b"ready"

    def disconnect(self):
        self.proc.kill()
        self.proc.wait()
        self.proc.stdout.close()

    def answer(self, question: str) -> tuple[int, str, str]:
        self.asked.append(question)
        if question.startswith("password "):
            return (0 if question == f"password {self.user} {self.password}" else self.refused), "", ""
        assert question.startswith(f"exec {COMMAND}")
        action = question.removeprefix(f"exec {COMMAND}")
        if not self.installed:
            return 127, "", f"bash: {COMMAND}: No such file or directory\n"
        # 登录脚本打印的内容不应影响读取
        banner = "欢迎使用\n"
        code, warning = self.sudo
        if code:
            return code, banner, warning
        if action == "status":
            return (0 if self.running else 3), f"{banner}cloud-rvc 0.0.3\n", warning
        if action in ("port", "password"):
            return 0, f"{banner}{getattr(self.service, action)}\n", ""
        if action in ("stop", "restart") and self.running:
            self.service.stop()
            self.running = False
        if action in ("start", "restart") and not self.running:
            if self.broken:
                return 1, "Traceback\n" + self.broken + "\n", "错误：启动失败，以上是最近的日志\n"
            self.service.start()
            self.running = True
        return 0, banner, ""

    def close(self):
        self.disconnect()
        self.answers.shutdown()
        self.answers.server_close()


@pytest.fixture
def ssh(server):
    if not SSH.exists():
        pytest.skip("client not built")
    running = Ssh(server())
    yield running
    running.close()


@pytest.fixture
def server(tmp_path):
    running = []

    def make(**kwargs):
        running.append(Server(tmp_path / f"s{len(running)}", **kwargs))
        return running[-1]

    yield make
    for s in running:
        s.stop()
        s.log.close()
