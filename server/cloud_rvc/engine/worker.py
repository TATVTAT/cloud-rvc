"""推理进程。独立运行，崩溃或显卡出错时不影响服务。"""

from __future__ import annotations

import copy
import functools
import gc
import json
import os
import sys
import time
from pathlib import Path

import numpy as np

from . import ipc
from ..models import index_version


def index_problem(path: str, version: str) -> str:
    """检查索引与模型的版本是否一致，返回问题说明。"""
    found = index_version(path)
    if found == version:
        return ""
    if not found:
        return "无法识别 .index文件，已停用"
    return f".index文件是 {found} 格式，与 {version} 模型不匹配，已停用"


def fade(size: int) -> np.ndarray:
    return np.sin(0.5 * np.pi * np.linspace(0, 1, size, dtype=np.float32)) ** 2


@functools.cache
def load_dpdfnet(path: Path, device):
    """更换模型时不必重新加载。"""
    from .dpdfnet import DPDFNet

    return DPDFNet(str(path), device)


class NoiseGate:
    """响应阈值，-60 dB 为关闭。

    RVC 自带的实现会返回长度错误的数据并崩溃（18fe9fc8e8），因此在这里处理。
    """

    STEP = 480  # 10 ms
    HOLD = 20  # 保持 200 ms，避免切掉尾音

    def __init__(self):
        self.reset()

    def reset(self):
        self.gain, self.left = 0.0, 0

    def process(self, pcm, threshold):
        if threshold <= -60:
            self.gain = 1.0
            return pcm
        frames = pcm.reshape(-1, self.STEP)
        loud = np.sqrt((frames**2).mean(1)) >= 10 ** (threshold / 20)
        gains = [self.gain]
        for i in range(len(frames)):
            if loud[i : i + 2].any():  # 提前 10 ms 打开，保留起音
                self.left = self.HOLD
            gains.append(1.0 if self.left else 0.0)
            self.left = max(0, self.left - 1)
        self.gain = gains[-1]
        curve = np.interp(np.arange(len(pcm)), np.arange(len(gains)) * self.STEP, gains)
        return (pcm * curve).astype(np.float32)


class Overlap:
    """TorchGate 降噪，与官方界面的处理方式相同。

    每块与上一块重叠 overlap 个采样，淡入淡出衔接，因此增加相同长度的延迟。
    gate(音频, 参考) 从参考中估计噪声，返回降噪后的音频。
    """

    def __init__(self, gate, block: int, overlap: int):
        self.gate, self.block, self.overlap = gate, block, overlap
        self.reset()

    def reset(self):
        self.tail = np.zeros(self.overlap, np.float32)

    def process(self, history, size):
        out = self.gate(history[-self.block - self.overlap:], history).copy()
        n = min(self.overlap, self.block)  # 分块可以比重叠部分短
        rise = fade(n)
        out[:n] = out[:n] * rise + self.tail[:n] * (1 - rise)
        self.tail = out[self.block:].copy()
        return out[: self.block]


class Stream:
    """逐块处理、自行保存状态的降噪。每个实例的状态独立，共用 model 的权重。"""

    def __init__(self, model):
        model = copy.copy(model)
        self.reset, self.run = model.reset, model.process
        self.reset()

    def process(self, history, size):
        return self.run(history[-size:])


class Denoiser:
    """对连续的声音降噪。filters 为各算法，名称为空时关闭。"""

    FADE = 1920  # 40 ms
    WARM = 24000

    def __init__(self, filters: dict, history: int):
        self.filters, self.name = filters, ""
        self.history = np.zeros(history, np.float32)

    def reset(self):
        self.history.fill(0)
        for item in self.filters.values():
            item.reset()

    def _run(self, name, size):
        return self.filters[name].process(self.history, size) if name else self.history[-size:]

    def process(self, pcm, name):
        old, self.name = self.name, name
        if name and name != old:  # 先处理之前的声音，切换后立即有输出
            self.filters[name].reset()
            self._run(name, min(self.WARM, len(self.history)))
        self.history = np.concatenate([self.history[len(pcm):], pcm])
        out = self._run(name, len(pcm))
        if name != old:  # 淡入淡出，避免爆音
            before, out = self._run(old, len(pcm)), out.copy()
            n = min(self.FADE, len(pcm))
            out[:n] = out[:n] * fade(n) + before[:n] * (1 - fade(n))
        return out


class FakeEngine:
    """测试用的模拟推理（环形调制）。"""

    device = "fake"
    notice = ""

    def __init__(self, cfg: dict):
        fault = os.environ.get("CLOUD_RVC_FAKE_FAULT", "")
        self.fault, _, count = fault.partition(":")
        self.count = int(count or 0)
        self.delay = float(os.environ.get("CLOUD_RVC_FAKE_DELAY_MS", "20")) / 1000
        self.blocks = self.pos = 0
        self.block_frame = cfg["sample_rate"] * cfg["block_ms"] // 1000
        if self.fault == "load":
            raise RuntimeError("simulated load failure")

    def reset(self):
        self.pos = 0

    def process(self, pcm, p):
        self.blocks += 1
        if self.fault == "crash" and self.blocks > self.count:
            os._exit(3)
        if self.fault == "hang" and self.blocks > self.count:
            time.sleep(3600)
        time.sleep(self.delay)
        t = (self.pos + np.arange(len(pcm))) / 48000
        self.pos += len(pcm)
        return pcm * np.sin(2 * np.pi * (120 + 10 * p["pitch"]) * t).astype(np.float32)


class RvcEngine:
    """RVC 官方的流式推理。"""

    def __init__(self, cfg: dict):
        root = Path(os.environ.get("CLOUD_RVC_RVC_ROOT", "/opt/rvc")).resolve()
        if str(root) not in sys.path:
            sys.path[:0] = [str(root), str(root / "RVCRealtimeVST" / "worker")]
        sys.argv = [sys.argv[0]]  # RVC 会读取命令行参数
        from rvc_worker import RVCStreamEngine

        self.engine = RVCStreamEngine({**cfg, "rvc_root": str(root)})
        self.notice = index_problem(cfg["index_path"], self.engine.rvc.version) if cfg["index_path"] else ""
        self.has_index = bool(cfg["index_path"]) and not self.notice
        self.gate = NoiseGate()
        self.block_frame = self.engine.block_frame
        self._add_denoise(root)
        self.engine.prewarm()
        for name in ("dpdfnet", "torchgate", ""):  # 首次降噪较慢
            self._convert(np.zeros(self.block_frame, np.float32), name, name, 0, 0, 0, 1)
        self.reset()
        self.device = str(self.engine.config.device)
        if self.device.startswith("cuda"):
            self.device = self.engine.config.gpu_name or self.device
        elif os.environ.get("CLOUD_RVC_ALLOW_CPU") != "1":
            raise RuntimeError("没有检测到可用的 NVIDIA 显卡")

    def _add_denoise(self, root: Path):
        """RVC 的流式推理没有降噪，这里加上官方界面中的输入和输出降噪，并可换用 DPDFNet。"""
        import torch
        from tools.torchgate import TorchGate

        e = self.engine
        device = e.config.device
        clean = TorchGate(sr=e.sample_rate, n_fft=4 * e.zc, prop_decrease=0.9).to(device)

        def gate(pcm, history):
            pcm, history = (torch.from_numpy(x).to(device).unsqueeze(0) for x in (pcm, history))
            return clean(pcm, history).squeeze(0).cpu().numpy()

        dpdfnet = load_dpdfnet(root / "assets/dpdfnet8_48khz_hr.pth", device)
        self.input_denoise = Denoiser({
            "dpdfnet": Stream(dpdfnet),
            "torchgate": Overlap(gate, e.block_frame, e.sola_buffer_frame),
        }, max(len(e.input_wav), e.block_frame + e.sola_buffer_frame))
        # 每次推理的结果有一段与上一块重叠，DPDFNet 需要连续的声音，因此放在衔接之后
        self.output_denoise = Denoiser({"dpdfnet": Stream(dpdfnet)}, max(Denoiser.WARM, e.block_frame))
        self.output_gate = False
        self.output_history = torch.zeros_like(e.input_wav)
        infer, resampler, e.resampler2 = e.rvc.infer, e.resampler2, None

        def convert(*args):
            """TorchGate 的输出降噪在重采样之后、响度混合之前。"""
            wav = infer(*args)
            if resampler is not None:
                wav = e.run_cuda_graph(resampler, "vst-output-resample", lambda x: resampler(x), wav)
            self.output_history = torch.cat([self.output_history[e.block_frame:], wav[-e.block_frame:]])
            if self.output_gate:
                wav = clean(wav.unsqueeze(0), self.output_history.unsqueeze(0)).squeeze(0)
            return wav

        e.rvc.infer = convert

    def reset(self):
        """清空上一次会话的音频。"""
        e = self.engine
        self.gate.reset()
        self.input_denoise.reset()
        self.output_denoise.reset()
        self.output_history.zero_()
        for buffer in (e.input_wav, e.input_wav_res, e.sola_buffer, e.rvc.cache_pitch, e.rvc.cache_pitchf):
            buffer.zero_()
        e.rms_buffer.fill(0.0)

    def process(self, pcm, p):
        index_rate = p["index_rate"] if self.has_index else 0.0
        return self._convert(
            self.gate.process(pcm, p["threshold"]),
            p["input_denoiser"] if p["input_denoise"] else "",
            p["output_denoiser"] if p["output_denoise"] else "",
            p["pitch"], p["formant"], index_rate, p["rms_mix"])

    def _convert(self, pcm, before, after, *values):
        """before 和 after 为输入、输出降噪的算法，名称为空时关闭。"""
        self.output_gate = after == "torchgate"
        pcm = self.engine.process(self.input_denoise.process(pcm, before), *values, -60.0)
        return self.output_denoise.process(pcm, after if after == "dpdfnet" else "")


def main() -> None:
    source = sys.stdin.buffer
    # RVC 会向 stdout 打印，消息改用复制出来的句柄
    sink = os.fdopen(os.dup(1), "wb", buffering=0)
    os.dup2(2, 1)

    def read(size: int) -> bytes:
        data = source.read(size)
        if len(data) != size:
            raise EOFError
        return data

    def send(data: bytes) -> None:
        view = memoryview(data)
        while view:
            view = view[sink.write(view) :]

    engine, params = None, {}
    while True:
        try:
            length, kind = ipc.HEADER.unpack(read(ipc.HEADER.size))
            body = read(length)
        except EOFError:
            return
        if kind == ipc.JSON_MSG:
            message = json.loads(body)
            op = message["op"]
            if op == "init":
                params = message["params"]
                engine = None  # 先释放上一个模型
                gc.collect()
                if "torch" in sys.modules:
                    sys.modules["torch"].cuda.empty_cache()
                engine = (FakeEngine if message["fake"] else RvcEngine)(message["config"])
                send(ipc.pack_json({
                    "event": "ready", "id": message["id"], "device": engine.device,
                    "notice": engine.notice, "frames": engine.block_frame,
                }))
            elif op == "params":
                params = message["params"]
            elif op == "reset":
                engine.reset()
        else:
            block_id, _ = ipc.AUDIO.unpack_from(body)
            pcm = np.frombuffer(body, "<f4", offset=ipc.AUDIO.size).copy()
            started = time.perf_counter()
            out = np.asarray(engine.process(pcm, params), dtype=np.float32)
            if len(out) != len(pcm) or not np.isfinite(out).all():
                raise RuntimeError("engine returned invalid audio")
            send(ipc.pack_audio(block_id, out, (time.perf_counter() - started) * 1000))


if __name__ == "__main__":
    main()
