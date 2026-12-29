"""HTTPS 服务：登录、音频流、模型管理。协议见 docs/protocol.md。"""

from __future__ import annotations

import asyncio
import contextlib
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

from . import __version__
from . import protocol as P
from .engine.supervisor import Engine
from .login import confirmation, server_side
from .models import ModelStore
from .session import Session
from .settings import RELOAD_PARAMS, Secrets, Settings, validate_params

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
    def __init__(self, settings: Settings, secret: Secrets, store: ModelStore, engine: Engine, fingerprint: str):
        self.settings, self.secrets, self.store, self.engine = settings, secret, store, engine
        self.fingerprint = fingerprint
        self.gpu: str | None = "fake" if engine.fake else None  # None 检测中，"" 未检测到
        self.session: Session | None = None
        self.throttle = Throttle()
        self.logins: dict[str, tuple[float, bytes, tuple]] = {}
        self._activity = settings.dir / "last_active"
        self._touched = 0.0
        self.touch()

    @property
    def block_frames(self) -> int:
        return self.settings.params["block_ms"] * P.RATE // 1000

    def touch(self) -> None:
        """记录最近使用时间，供外部的空闲关机脚本读取。"""
        if time.time() - self._touched > 10:
            self._touched = time.time()
            self._activity.touch()

    async def check_gpu(self) -> None:
        code = "import torch; print(torch.cuda.get_device_name(0) if torch.cuda.is_available() else '')"
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", code, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), 180)
            self.gpu = out.decode("utf-8", "replace").strip()
        except asyncio.TimeoutError:
            proc.kill()
            self.gpu = ""
        print(f"显卡：{self.gpu}" if self.gpu
              else "显卡：未检测到，请检查 NVIDIA 驱动，使用 Docker 时还要检查 NVIDIA Container Toolkit", flush=True)

    def status(self) -> dict:
        e = self.engine
        return {
            "engine": e.state,
            "error": e.error,
            "notice": e.notice,
            "infer_ms": round(e.infer_ms, 1),
            "restarts": e.restarts,
            "model": self.settings.model,
            "index": self.settings.index,
            "params": self.settings.params,
        }

    def load_selected(self) -> None:
        s = self.settings
        if s.model not in self.store.models():
            s.model, s.index = "", "auto"
            s.save()
        if not s.model:
            self.engine.configure(None, None, s.params)
            return
        index = self.store.match_index(s.model) if s.index == "auto" else s.index
        if index and index not in self.store.indexes():
            index = ""
        self.engine.configure(
            self.store.path(s.model), self.store.path(index) if index else None, s.params
        )

    def update(self, params: dict, model=None, index=None) -> None:
        params = validate_params(params)
        s = self.settings
        if model is not None and model != "" and model not in self.store.models():
            raise ValueError("模型不存在")
        if index is not None and index not in ("auto", "", *self.store.indexes()):
            raise ValueError(".index文件不存在")
        before = (s.model, s.index, {k: s.params[k] for k in RELOAD_PARAMS})
        if model is not None and model != s.model:
            s.model, s.index = model, "auto"
        if index is not None:
            s.index = index
        s.params.update(params)
        s.save()
        if before != (s.model, s.index, {k: s.params[k] for k in RELOAD_PARAMS}):
            self.load_selected()
        else:
            self.engine.set_params(s.params)


SERVICE = web.AppKey("service", Service)


def peer_of(request: web.Request) -> str:
    """客户端地址，IPv6 按 /64 归并。"""
    peer = request.remote or "?"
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
    service = request.app[SERVICE]
    return web.json_response({
        **{k: v for k, v in service.status().items() if k != "error"},
        "version": __version__,
        "gpu": service.gpu,
        "engine_error": service.engine.error,
        "errors": [{"time": t, "text": text} for t, text in reversed(service.engine.recent_errors)],
        "files": service.store.listing(),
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
        s = service.settings
        if s.model and s.index == "auto" and service.store.match_index(s.model) == target.name:
            service.load_selected()  # 刚上传的可能是当前模型的索引
    finally:
        partial.unlink(missing_ok=True)
    return web.json_response({"ok": True, "name": target.name})


async def delete_file(request: web.Request) -> web.Response:
    service = request.app[SERVICE]
    name = request.query.get("name", "")
    path = service.store.path(name)
    used = name in (service.settings.model, service.settings.index)
    if used and service.session:
        raise ValueError("文件使用中")
    path.unlink()
    service.touch()
    if used or path.suffix == ".index":
        service.load_selected()
    return web.json_response({"ok": True})


async def stream(request: web.Request) -> web.StreamResponse:
    service = request.app[SERVICE]
    ws = web.WebSocketResponse(heartbeat=10, max_msg_size=P.MAX_MESSAGE, compress=False)
    await ws.prepare(request)
    session = Session(service, ws, peer_of(request))
    old, service.session = service.session, session
    if old:
        # 后连接的顶替先连接的，切换网络时能立即重连
        await old.kick(P.CLOSE_REPLACED, "已在其他设备上连接")
    log.info("client connected from %s", session.peer)
    try:
        await session.run()
    finally:
        if service.session is session:
            service.session = None
        log.info("client disconnected, %d blocks (%d muted)", session.blocks, session.muted_blocks)
    return ws


def build_app(service: Service) -> web.Application:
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
    tasks = []

    async def started(_):
        for leftover in service.store.root.glob(".upload-*"):  # 上次异常退出的残留
            leftover.unlink(missing_ok=True)
        service.engine.start()
        service.load_selected()
        if service.gpu is None:
            tasks.append(asyncio.create_task(service.check_gpu()))

    async def closing(_):
        if service.session:
            await service.session.kick(WSCloseCode.GOING_AWAY, "服务正在重启")

    async def cleanup(_):
        for task in tasks:
            task.cancel()
        await service.engine.close()

    app.on_startup.append(started)
    app.on_shutdown.append(closing)
    app.on_cleanup.append(cleanup)
    return app
