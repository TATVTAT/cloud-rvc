"""管理推理进程：启动、加载模型、出错后重启。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import sys
import time
from collections import deque
from pathlib import Path

import numpy as np

from ..protocol import RATE
from ..settings import RELOAD_PARAMS
from . import ipc

log = logging.getLogger(__name__)
LOAD_TIMEOUT = 300


class Engine:
    def __init__(self, errors: deque[tuple[float, str]], fake: bool = False):
        self.errors, self.fake = errors, fake  # errors：最近的错误，各进程共用
        self.state = "idle"  # idle | loading | ready | failed
        self.error = ""
        self.device = ""
        self.notice = ""  # 不影响变声的提示
        self.infer_ms = 0.0
        self.restarts = 0
        self._load_id = 0
        self.config: dict | None = None
        self.params: dict = {}
        self._proc: asyncio.subprocess.Process | None = None
        self._pending: tuple[int, asyncio.Future] | None = None
        self._next_id = 0
        self._changed = asyncio.Event()
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._stderr: deque[str] = deque(maxlen=30)

    def start(self) -> None:
        self._task = asyncio.create_task(self._supervise())

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def configure(self, model: Path | None, index: Path | None, params: dict) -> None:
        """加载模型，已加载时只更新参数。model 为 None 时卸载。"""
        config = model and {
            "model_path": str(model.resolve()),
            "index_path": str(index.resolve()) if index else "",
            "sample_rate": RATE,
            **{k: params[k] for k in RELOAD_PARAMS},
        }
        if config == self.config:
            self.set_params(params)
            return
        self.params, self.config = dict(params), config
        self.state = "loading" if self.config else "idle"
        self.notice = ""
        self.error = ""
        self._changed.set()

    def set_params(self, params: dict) -> None:
        self.params = dict(params)
        self._tell({"op": "params", "params": self.params})

    def reset(self) -> None:
        self._tell({"op": "reset"})

    def _tell(self, message: dict) -> None:
        # 进程刚退出时会写入失败，重启后使用新的参数
        if self.state == "ready":
            with contextlib.suppress(ConnectionError):
                self._send(ipc.pack_json(message))

    async def process(self, pcm: np.ndarray) -> np.ndarray | None:
        async with self._lock:
            if self.state != "ready":
                return None
            self._next_id = (self._next_id + 1) & 0xFFFFFFFF
            future = asyncio.get_running_loop().create_future()
            self._pending = (self._next_id, future)
            timeout = max(1.5, 5 * len(pcm) / RATE)
            try:
                self._send(ipc.pack_audio(self._next_id, pcm))
                return await asyncio.wait_for(future, timeout)
            except asyncio.TimeoutError:
                self._fail("推理超时")
                self._kill()
                return None
            except ConnectionError:
                return None
            finally:
                self._pending = None

    def _send(self, data: bytes) -> None:
        if self._proc is None or self._proc.stdin.is_closing():
            raise ConnectionResetError("engine is not running")
        self._proc.stdin.write(data)

    def _kill(self) -> None:
        if self._proc and self._proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._proc.kill()

    def _fail(self, message: str) -> None:
        self.state, self.error = "failed", message
        self.errors.append((time.time(), message))
        log.error("inference engine: %s", message)
        if self._pending and not self._pending[1].done():
            self._pending[1].set_result(None)

    async def _supervise(self) -> None:
        failures = 0
        while True:
            self._changed.clear()
            if self.config is None:
                failures = 0
                await self._changed.wait()
                continue
            started = time.monotonic()
            changed = await self._run_once()
            if changed:
                failures = 0
                continue
            failures = 1 if time.monotonic() - started > 60 else failures + 1
            self.restarts += 1
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._changed.wait(), min(30, 2 ** (failures - 1)))

    async def _run_once(self) -> bool:
        """运行到进程退出（False）或不再需要模型（True）。"""
        self._stderr.clear()
        package_root = str(Path(__file__).resolve().parents[2])
        python_path = os.pathsep.join(filter(None, [package_root, os.environ.get("PYTHONPATH")]))
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": python_path}
        # 禁止执行 .pth 中的代码
        env["TORCH_FORCE_WEIGHTS_ONLY_LOAD"] = "1"
        proc = self._proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "cloud_rvc.engine.worker",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        ready = asyncio.Event()
        reader = asyncio.create_task(self._read(proc, ready))
        errors = asyncio.create_task(self._read_stderr(proc))
        changed = deadline = None
        try:
            while True:
                # 换模型时不重启进程，省去重新导入 PyTorch 的时间
                self._changed.clear()
                self.state = "loading"
                self._load_id += 1
                ready.clear()
                self._send(ipc.pack_json({
                    "op": "init", "id": self._load_id, "fake": self.fake, "config": self.config, "params": self.params,
                }))
                changed = asyncio.create_task(self._changed.wait())
                deadline = asyncio.create_task(self._load_deadline(ready))
                await asyncio.wait({reader, changed, deadline}, return_when=asyncio.FIRST_COMPLETED)
                if not changed.done() or reader.done() or deadline.done():
                    break
                deadline.cancel()
                if self._pending and not self._pending[1].done():
                    self._pending[1].set_result(None)
                if self.config is None:
                    return True
            if deadline.done() and not reader.done():
                self._fail("模型加载超时")
            else:
                await asyncio.wait({errors}, timeout=2)
                if self.state != "failed":  # 保留更具体的原因
                    self._fail(self._exit_reason())
            return False
        finally:
            self._kill()
            tasks = [t for t in (reader, changed, deadline, errors) if t]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await proc.wait()
            self._proc = None

    def _exit_reason(self) -> str:
        last = self._stderr[-1] if self._stderr else ""
        if "OutOfMemoryError" in last:
            return "显存不足"
        return last if re.match(r"[\w.]*(Error|Exception)\b", last) else "推理进程意外退出"

    @staticmethod
    async def _load_deadline(ready: asyncio.Event) -> None:
        try:
            await asyncio.wait_for(ready.wait(), LOAD_TIMEOUT)
        except asyncio.TimeoutError:
            return
        await asyncio.Event().wait()  # 已加载，不再触发

    async def _read(self, proc, ready: asyncio.Event) -> None:
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            while True:
                length, kind = ipc.HEADER.unpack(await proc.stdout.readexactly(ipc.HEADER.size))
                if length > ipc.MAX_BODY:
                    return
                body = await proc.stdout.readexactly(length)
                if kind == ipc.JSON_MSG:
                    message = json.loads(body)
                    if message["event"] == "ready" and message["id"] == self._load_id and not self._changed.is_set():
                        self.device, self.error = message["device"], ""
                        self.notice = message["notice"]
                        # 加载期间参数可能有变化
                        self._send(ipc.pack_json({"op": "params", "params": self.params}))
                        self.state = "ready"
                        ready.set()
                        log.info("inference engine ready on %s", self.device)
                    continue
                block_id, ms = ipc.AUDIO.unpack_from(body)
                if self._pending and self._pending[0] == block_id and not self._pending[1].done():
                    self.infer_ms = ms
                    self._pending[1].set_result(np.frombuffer(body, "<f4", offset=ipc.AUDIO.size).copy())

    async def _read_stderr(self, proc) -> None:
        # 按块读取：进度条没有换行，管道写满会卡住推理进程
        rest = ""
        while chunk := await proc.stderr.read(4096):
            *lines, rest = (rest + chunk.decode("utf-8", "replace")).replace("\r", "\n").split("\n")
            rest = rest[-2000:]
            for text in filter(None, map(str.strip, lines)):
                self._stderr.append(text[:300])
                log.info("[engine] %s", text)
