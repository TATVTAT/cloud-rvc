from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from aiohttp import web

from . import tr
from .app import Service, build_app
from .models import ModelStore
from .seats import Seats
from .settings import Secrets, Settings, exclusive


def client_limit(text: str) -> int | None:
    text = text.strip()
    if not text:
        return None
    if not (text.isascii() and text.isdigit() and 1 <= int(text) <= 32):
        raise ValueError(tr("MAX_CLIENTS 应为 1 到 32 的整数，留空自动",
                            "MAX_CLIENTS must be an integer from 1 to 32, or empty for automatic"))
    return int(text)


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
    for name in ("aiohttp.access", "quic"):
        logging.getLogger(name).setLevel(logging.WARNING)

    data = Path(args.data)
    try:
        limit = client_limit(os.environ.get("MAX_CLIENTS", ""))
        with exclusive(data):
            secret = Secrets(data, os.environ.get("PASSWORD", ""))
    except ValueError as exc:
        raise SystemExit(str(exc)) from None

    if args.command == "password":
        if args.reset and secret.chosen:
            raise SystemExit(tr("密码已在配置文件中指定，请修改其中的 PASSWORD 后重启服务",
                                "The password is set in the configuration file, change PASSWORD there and restart the service"))
        print(secret.reset() if args.reset else secret.password)
        return

    settings = Settings(data)
    context, fingerprint = settings.tls()
    store = ModelStore(Path(args.models))
    service = Service(settings, secret, store, Seats(settings, store, limit, args.fake), fingerprint)
    chosen, password = secret.chosen, secret.password
    print(tr(f"密码：{'配置文件中的 PASSWORD' if chosen else password}",
             f"Password: {'PASSWORD in the configuration file' if chosen else password}"))
    print(tr("已启动。在客户端填写“服务器地址:端口”（默认 8443）和密码",
             "Started. Enter server address:port (8443 by default) and the password in the client"), flush=True)
    web.run_app(build_app(service, args.host, args.port), host=args.host, port=args.port, ssl_context=context, print=None)


if __name__ == "__main__":
    main()
