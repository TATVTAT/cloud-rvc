"""客户端的名额。每个客户端使用独立的推理进程、模型和参数，互不影响。"""

from __future__ import annotations

import asyncio
import copy
import os
from collections import deque

from .engine.supervisor import Engine
from .models import ModelStore
from .settings import RELOAD_PARAMS, Choice, Settings, validate_params

HOLD = float(os.environ.get("CLOUD_RVC_HOLD", 60))  # 断线后保留名额的秒数
LIMIT = 4  # 默认的人数上限
MEMORY = 1.2e9  # 每人占用的显存，按较大的模型估计


class Seat:
    def __init__(self, seats: Seats, client: str, choice: Choice, engine: Engine):
        self.seats, self.client, self.choice, self.engine = seats, client, choice, engine
        self.session = None
        self.files: set[str] = set()  # 正在使用的模型和索引
        self.loaded = False
        self.expiry: asyncio.TimerHandle | None = None

    def load(self) -> None:
        choice, store = self.choice, self.seats.store
        self.loaded = True
        if choice.model not in store.models():
            choice.model, choice.index = "", "auto"
        if not choice.model:
            self.files = set()
            self.engine.configure(None, None, choice.params)
            return
        index = store.match_index(choice.model)[0] if choice.index == "auto" else choice.index
        if index not in store.indexes():
            index = ""
        self.files = {choice.model, index} - {""}
        self.engine.configure(
            store.path(choice.model), store.path(index) if index else None, choice.params)

    def update(self, params: dict, model=None, index=None) -> None:
        params, choice, store = validate_params(params), self.choice, self.seats.store
        if model is not None and model != "" and model not in store.models():
            raise ValueError("模型不存在")
        if index is not None and index not in ("auto", "", *store.indexes()):
            raise ValueError(".index文件不存在")

        def needs():
            return choice.model, choice.index, [choice.params[name] for name in RELOAD_PARAMS]

        before = needs()
        if model is not None and model != choice.model:
            choice.model, choice.index = model, "auto"
        if index is not None:
            choice.index = index
        choice.params.update(params)
        self.seats.settings.remember(choice)
        if self.loaded and before == needs():
            self.engine.set_params(choice.params)
        else:
            self.load()

    @property
    def block_ms(self) -> int:
        return self.choice.params["block_ms"]

    def status(self) -> dict:
        engine, choice = self.engine, self.choice
        overlap = choice.params["crossfade_ms"]
        if choice.params["input_denoise"]:
            overlap += 50 if choice.params["input_denoiser"] == "dpdfnet" else min(overlap, 40)
        if choice.params["output_denoise"] and choice.params["output_denoiser"] == "dpdfnet":
            overlap += 50
        return {
            "engine": engine.state if self.loaded or not choice.model else "loading",
            "error": engine.error,
            "notice": engine.notice,
            "infer_ms": round(engine.infer_ms, 1),
            # 衔接处需要等待后面的声音，对齐波形平均再加 5 ms；分块不是整数包时，剩余部分随下一块发送
            "lag_ms": overlap + 5 + self.block_ms % 20,
            "restarts": engine.restarts,
            "model": choice.model,
            "index": choice.index,
            "params": choice.params,
        }


class Seats:
    def __init__(self, settings: Settings, store: ModelStore, limit: int | None = None, fake: bool = False):
        self.settings, self.store, self.fake = settings, store, fake
        self.fixed, self.limit = limit is not None, limit or LIMIT
        self.errors: deque[tuple[float, str]] = deque(maxlen=20)
        self._seats: dict[str, Seat] = {}
        self._spare: Seat | None = None  # 空闲时保留一个，下次开始不必重新加载模型
        self._closing: set[asyncio.Task] = set()

    @property
    def used(self) -> int:
        return len(self._seats)

    def full(self, client: str) -> bool:
        return client not in self._seats and self.used >= self.limit

    def files(self, client: str = "") -> set[str]:
        """其他客户端正在使用的文件。"""
        return set().union(*(seat.files for name, seat in self._seats.items() if name != client))

    def sessions(self) -> list:
        return [seat.session for seat in self._seats.values() if seat.session]

    def fit(self, free: int) -> None:
        """按可用显存调整上限。"""
        if not self.fixed:
            self.limit = max(1, min(LIMIT, int(free / MEMORY)))

    def _engine(self) -> Engine:
        engine = Engine(self.errors, self.fake)
        engine.start()
        return engine

    def preload(self) -> None:
        """提前加载上次使用的模型。"""
        if not self._seats and not self._spare:
            self._spare = Seat(self, "", copy.deepcopy(self.settings.last), self._engine())
            self._spare.load()

    def enter(self, client: str) -> Seat | None:
        """取得名额，同一客户端接回原来的。人数已满时返回 None。"""
        seat = self._seats.get(client)
        if seat is None:
            if self.full(client):
                return None
            spare, self._spare = self._spare, None
            last = self.settings.last
            seat = self._seats[client] = Seat(
                self, client, Choice(last.model, last.index), spare.engine if spare else self._engine())
        if seat.expiry:
            seat.expiry.cancel()
            seat.expiry = None
        seat.engine.reset()
        return seat

    def leave(self, seat: Seat, keep: bool) -> None:
        seat.session = None
        if keep:
            seat.expiry = asyncio.get_running_loop().call_later(HOLD, self._release, seat)
        else:
            self._release(seat)

    def _release(self, seat: Seat) -> None:
        del self._seats[seat.client]
        if seat.engine.state in ("ready", "loading"):
            seat, self._spare = self._spare, seat
        if seat:
            task = asyncio.create_task(seat.engine.close())
            self._closing.add(task)
            task.add_done_callback(self._closing.discard)

    def deleted(self, name: str) -> None:
        last = self.settings.last
        if name in (last.model, last.index):
            self.settings.remember(Choice(
                "" if name == last.model else last.model, "auto", last.params))
        if self._spare and name in self._spare.files:
            self._spare.load()

    async def close(self) -> None:
        engines = [seat.engine for seat in (*self._seats.values(), self._spare) if seat]
        await asyncio.gather(*self._closing, *(engine.close() for engine in engines))
