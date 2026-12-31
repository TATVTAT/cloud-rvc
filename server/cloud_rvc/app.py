"""HTTPS 服务：登录、音频流、模型管理。协议见 docs/protocol.md。"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hmac
import ipaddress
import json
import logging
import secrets
import sys
import time
from collections import deque

from aiohttp import WSCloseCode, web
from spake2 import SPAKEError

from . import __version__, tr
from . import protocol as P
from . import quic
from .login import confirmation, server_side
from .models import ModelStore
from .seats import Seats
from .session import Session
from .settings import Secrets, Settings

log = logging.getLogger(__name__)
MAX_UPLOAD = 2 * 1024**3
PUBLIC = {"/healthz", "/v1/hello", "/v1/login", "/v1/login/confirm"}
LOGIN_TIME = 0.15  # 固定响应时间，避免计时攻击


class Throttle:
    """限制猜密码的次数，验证成功前都算一次失败。"""

    WINDOW, EACH, TOTAL = 300, 10, 100

    def __init__(self):
        self._tries: deque[tuple[float, str]] = deque()

    def start(self, peer: str) -> tuple[float, str] | None:
        now = time.monotonic()
        while self._tries and now - self._tries[0][0] > self.WINDOW:
            self._tries.popleft()
        if len(self._tries) >= self.TOTAL or sum(p == peer for _, p in self._tries) >= self.EACH:
            return None
        self._tries.append((now, peer))
        return self._tries[-1]

    def succeeded(self, entry: tuple[float, str]) -> None:
        with contextlib.suppress(ValueError):
            self._tries.remove(entry)


class Service:
    def __init__(self, settings: Settings, secret: Secrets, store: ModelStore, seats: Seats, fingerprint: str):
        self.settings, self.secrets, self.store, self.seats = settings, secret, store, seats
        self.fingerprint = fingerprint
        self.gpu: str | None = "fake" if seats.fake else None  # None 检测中，"" 未检测到
        self.throttle = Throttle()
        self.logins: dict[str, tuple[float, bytes, tuple]] = {}
        self._activity = settings.dir / "last_active"
        self._touched = 0.0
        self.touch()

    def touch(self) -> None:
        """记录最近使用时间，供外部的空闲关机脚本读取。"""
        if time.time() - self._touched > 10:
            self._touched = time.time()
            self._activity.touch()

    async def check_gpu(self) -> None:
        code = ("import torch; ok = torch.cuda.is_available(); "
                "print(torch.cuda.mem_get_info()[0] if ok else 0, torch.cuda.get_device_name(0) if ok else '')")
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", code, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), 180)
        except asyncio.TimeoutError:
            proc.kill()
            out = b""
        free, _, self.gpu = out.decode("utf-8", "replace").strip().partition(" ")
        if self.gpu:
            self.seats.fit(int(free))
        print(tr(f"显卡：{self.gpu}，最多 {self.seats.limit} 人同时使用",
                 f"GPU: {self.gpu}, up to {self.seats.limit} clients") if self.gpu
              else tr("显卡：未检测到，请检查 NVIDIA 驱动，使用 Docker 时还需检查 NVIDIA Container Toolkit",
                      "GPU: not detected, check the NVIDIA driver, and the NVIDIA Container Toolkit when using Docker"),
              flush=True)

    async def prepare(self) -> None:
        if self.gpu is None:
            await self.check_gpu()  # 先检测，此时显存还没有被占用
        self.seats.preload()


SERVICE = web.AppKey("service", Service)


def peer_of(request: web.Request) -> str:
    return address(request.remote or "?")


def address(peer: str) -> str:
    """客户端地址，IPv6 按 /64 归并。"""
    with contextlib.suppress(ValueError):
        if ipaddress.ip_address(peer).version == 6:
            return str(ipaddress.ip_network(f"{peer}/64", strict=False))
    return peer


def refuse(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status)


@web.middleware
async def guard(request: web.Request, handler):
    service = request.app[SERVICE]
    if request.path not in PUBLIC:
        scheme, _, key = request.headers.get("Authorization", "").partition(" ")
        if scheme != "Bearer" or not service.secrets.check_key(key):
            return refuse(401, "请重新登录")
    try:
        return await handler(request)
    except ValueError as exc:
        return refuse(400, str(exc) if not isinstance(exc, json.JSONDecodeError) else "请求格式不正确")


async def body(request: web.Request) -> dict:
    data = await request.json()
    if not isinstance(data, dict):
        raise ValueError("请求格式不正确")
    return data


async def health(request: web.Request) -> web.Response:
    return web.json_response({"ok": True})


async def hello(request: web.Request) -> web.Response:
    return web.json_response({"app": "cloud-rvc", "v": P.VERSION})


async def login(request: web.Request) -> web.Response:
    service, began = request.app[SERVICE], time.monotonic()
    entry = service.throttle.start(peer_of(request))
    if entry is None:
        return refuse(429, "尝试次数过多，请 5 分钟后重试")
    try:
        message = bytes.fromhex((await body(request)).get("message", ""))
    except TypeError:
        raise ValueError("请求格式不正确") from None
    side = server_side(service.secrets.password)

    def compute():
        answer = side.start()
        return answer, side.finish(message)

    try:
        answer, key = await asyncio.to_thread(compute)
    except (SPAKEError, ValueError, AssertionError):
        raise ValueError("请求格式不正确") from None
    now = time.monotonic()
    service.logins = {k: v for k, v in service.logins.items() if now - v[0] < 30}
    name = secrets.token_hex(16)
    service.logins[name] = (now, key, entry)
    await asyncio.sleep(max(0, began + LOGIN_TIME - time.monotonic()))
    return web.json_response({"id": name, "message": answer.hex()})


async def login_confirm(request: web.Request) -> web.Response:
    """先验证客户端，再返回服务端的证明。"""
    service, data = request.app[SERVICE], await body(request)
    known = service.logins.pop(str(data.get("id")), None)
    proof = str(data.get("proof")).encode()
    if known is None or not hmac.compare_digest(
            proof, confirmation(known[1], "client", service.fingerprint).encode()):
        return refuse(403, "密码错误")
    service.throttle.succeeded(known[2])
    service.touch()
    log.info("login from %s", peer_of(request))
    return web.json_response({
        "proof": confirmation(known[1], "server", service.fingerprint), "key": service.secrets.key})


async def state(request: web.Request) -> web.Response:
    """参数 id 为客户端编号，不把自己算作其他客户端。"""
    service, client = request.app[SERVICE], request.query.get("id", "")
    seats, last = service.seats, service.settings.last
    files = await asyncio.to_thread(service.store.listing)  # 首次读取模型格式较慢
    names, used = {f["name"] for f in files}, seats.files(client)
    model = last.model if last.model in names else ""
    return web.json_response({
        "version": __version__,
        "gpu": service.gpu,
        "clients": {"used": seats.used, "limit": seats.limit, "full": seats.full(client)},
        "errors": [{"time": t, "text": text} for t, text in reversed(seats.errors)],
        "files": [{**f, "used": f["name"] in used} for f in files],
        "model": model,
        "index": last.index if model else "auto",
        "params": last.params,
    })


async def upload(request: web.Request) -> web.Response:
    service = request.app[SERVICE]
    target = service.store.upload_path(request.query.get("name", ""))
    if (request.content_length or 0) > MAX_UPLOAD:
        raise ValueError("文件超过 2 GB")
    partial = service.store.root / f".upload-{secrets.token_hex(8)}"
    size = 0
    try:
        with partial.open("wb") as handle:
            async for chunk in request.content.iter_chunked(1 << 20):
                size += len(chunk)
                if size > MAX_UPLOAD:
                    raise ValueError("文件超过 2 GB")
                if size == len(chunk) and target.suffix == ".pth" and chunk[:1] not in (b"P", b"\x80"):
                    raise ValueError("无效的 .pth文件")
                await asyncio.to_thread(handle.write, chunk)
                service.touch()
        if size == 0:
            raise ValueError("文件为空")
        if target.exists():
            raise ValueError("同名文件已存在")
        partial.rename(target)
    except OSError as exc:
        log.error("upload failed: %s", exc)
        raise ValueError("服务器磁盘空间不足" if exc.errno in (errno.ENOSPC, errno.EDQUOT)
                         else f"服务器无法保存文件：{exc.strerror}") from exc
    finally:
        with contextlib.suppress(OSError):
            partial.unlink(missing_ok=True)
    return web.json_response({"ok": True, "name": target.name})


async def delete_file(request: web.Request) -> web.Response:
    service = request.app[SERVICE]
    name = request.query.get("name", "")
    path = service.store.path(name)
    if name in service.seats.files():
        raise ValueError("文件使用中")
    path.unlink()
    service.seats.deleted(name)
    service.touch()
    return web.json_response({"ok": True})


async def stream(request: web.Request) -> web.StreamResponse:
    service = request.app[SERVICE]
    ws = web.WebSocketResponse(heartbeat=10, max_msg_size=P.MAX_MESSAGE, compress=False)
    await ws.prepare(request)
    await Session(service, ws, peer_of(request)).run()
    return ws


def build_app(service: Service, host: str = "", port: int = 0) -> web.Application:
    """`port` 同时用于 QUIC（UDP），0 为不使用。"""
    app = web.Application(middlewares=[guard], client_max_size=64 * 1024)
    app[SERVICE] = service
    app.add_routes([
        web.get("/healthz", health),
        web.get("/v1/hello", hello),
        web.post("/v1/login", login),
        web.post("/v1/login/confirm", login_confirm),
        web.get(P.STREAM_PATH, stream),
        web.get("/v1/state", state),
        web.post("/v1/files", upload),
        web.delete("/v1/files", delete_file),
    ])
    tasks, listeners = [], []

    async def started(_):
        for leftover in service.store.root.glob(".upload-*"):  # 上次异常退出的残留
            leftover.unlink(missing_ok=True)
        tasks.append(asyncio.create_task(service.prepare()))
        if port:
            try:
                listeners.append(await quic.listen(
                    host, port, service.settings.cert, service.settings.cert_key,
                    lambda socket, peer: Session(service, socket, address(peer)).run()))
            except OSError as exc:  # 客户端会改用 WebSocket
                log.warning("UDP 端口 %d 不可用：%s", port, exc)

    async def closing(_):
        await asyncio.gather(*(s.kick(WSCloseCode.GOING_AWAY, "服务正在重启") for s in service.seats.sessions()))

    async def cleanup(_):
        for task in tasks:
            task.cancel()
        for listener in listeners:
            listener.close()
        await service.seats.close()

    app.on_startup.append(started)
    app.on_shutdown.append(closing)
    app.on_cleanup.append(cleanup)
    return app
