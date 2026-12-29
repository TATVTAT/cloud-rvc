from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from aiohttp import web

from .app import Service, build_app
from .engine.supervisor import Engine
from .models import ModelStore
from .settings import Secrets, Settings


def main() -> None:
    for out in (sys.stdout, sys.stderr):
        out.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="cloud-rvc")
    parser.add_argument("command", nargs="?", default="serve", choices=["serve", "password"])
    parser.add_argument("--reset", action="store_true", help="重新生成密码")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--data", default=os.environ.get("CLOUD_RVC_DATA", "data"))
    parser.add_argument("--models", default=os.environ.get("CLOUD_RVC_MODELS", "models"))
    parser.add_argument("--fake", action="store_true", help="模拟推理，仅用于开发测试")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)

    settings = Settings(Path(args.data))
    try:
        secret = Secrets(settings.dir, os.environ.get("PASSWORD", ""))
    except ValueError as exc:
        raise SystemExit(str(exc)) from None

    if args.command == "password":
        if args.reset and secret.chosen:
            raise SystemExit("密码由 docker-compose.yml 的 PASSWORD 指定，修改后请运行 docker compose up -d")
        print(secret.reset() if args.reset else secret.password)
        return

    context, fingerprint = settings.tls()
    service = Service(settings, secret, ModelStore(Path(args.models)), Engine(fake=args.fake), fingerprint)
    password = "docker-compose.yml 中的 PASSWORD" if secret.chosen else secret.password
    print(f"密码：{password}\n已启动。在客户端填写“服务器地址:端口”（默认 8443）和密码", flush=True)
    web.run_app(build_app(service), host=args.host, port=args.port, ssl_context=context, print=None)


if __name__ == "__main__":
    main()
