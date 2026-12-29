import os
import socket
import ssl
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from cloud_rvc.protocol import Server as Login
from cloud_rvc.settings import Secrets, Settings

ROOT = Path(__file__).resolve().parents[1]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    """使用模拟推理的真实服务进程。"""

    def __init__(self, tmp: Path, model=True, params=None, **env):
        self.data, self.models = tmp / "data", tmp / "models"
        self.models.mkdir(parents=True)
        if model:
            (self.models / "voice.pth").write_bytes(b"PK-fake")
        settings = Settings(self.data)
        settings.model = "voice.pth" if model else ""
        settings.params.update({"block_ms": 100, **(params or {})})
        settings.save()
        self.fingerprint = settings.tls()[1]
        self.secrets = Secrets(self.data, env.get("PASSWORD", ""))
        self.password, self.key = self.secrets.password, self.secrets.key
        self.port = free_port()
        self.env = {**os.environ, "PYTHONPATH": str(ROOT / "server"), **env}
        self.log = (tmp / "server.log").open("ab")
        self.start()

    def start(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "cloud_rvc", "--fake", "--host", "127.0.0.1", "--port", str(self.port),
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
