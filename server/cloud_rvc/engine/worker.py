"""推理进程。独立运行，崩溃或显卡出错时不影响服务。"""

from __future__ import annotations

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


class InputDenoiser:
    """输入降噪，与官方界面的处理方式相同。

    每块与上一块重叠 overlap 个采样，淡入淡出衔接，因此增加相同长度的延迟。
    gate(音频, 参考) 从参考中估计噪声，返回降噪后的音频。
    """

    def __init__(self, gate, block: int, overlap: int, history: int):
        self.gate, self.block, self.overlap = gate, block, overlap
        self.history = np.zeros(max(history, block + overlap), np.float32)
        self.tail = None  # 上一块末尾尚未输出的部分，None 表示没有开启

    def reset(self):
        self.history.fill(0)
        self.tail = None

    def process(self, pcm, on: bool):
        self.history = np.concatenate([self.history[len(pcm):], pcm])
        if not on and self.tail is None:
            return pcm
        out = self.gate(self.history[-self.block - self.overlap:], self.history) if on else pcm
        out, tail = out.copy(), pcm if self.tail is None else self.tail  # 刚开启时从原信号过渡，避免爆音
        n = min(self.overlap, len(out), len(tail))  # 分块可以比重叠部分短
        rise = np.sin(0.5 * np.pi * np.linspace(0, 1, n, dtype=np.float32)) ** 2
        out[:n] = out[:n] * rise + tail[:n] * (1 - rise)
        self.tail = out[self.block:].copy() if on else None
        return out[: self.block]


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
        self._add_denoise()
        self.engine.prewarm()
        for on in (True, False):  # 首次降噪较慢
            self.output_denoise = on
            self.engine.process(self.input_denoise.process(np.zeros(self.block_frame, np.float32), on), 0, 0, 0, 1, -60.0)
        self.reset()
        self.device = str(self.engine.config.device)
        if self.device.startswith("cuda"):
            self.device = self.engine.config.gpu_name or self.device
        elif os.environ.get("CLOUD_RVC_ALLOW_CPU") != "1":
            raise RuntimeError("没有检测到可用的 NVIDIA 显卡")

    def _add_denoise(self):
        """RVC 的流式推理没有降噪，这里加上官方界面中的两种。"""
        import torch
        from tools.torchgate import TorchGate

        e = self.engine
        device = e.config.device
        clean = TorchGate(sr=e.sample_rate, n_fft=4 * e.zc, prop_decrease=0.9).to(device)

        def gate(pcm, history):
            pcm, history = (torch.from_numpy(x).to(device).unsqueeze(0) for x in (pcm, history))
            return clean(pcm, history).squeeze(0).cpu().numpy()

        self.input_denoise = InputDenoiser(gate, e.block_frame, e.sola_buffer_frame, len(e.input_wav))
        self.output_denoise = False
        self.output_history = torch.zeros_like(e.input_wav)
        infer, resampler, e.resampler2 = e.rvc.infer, e.resampler2, None

        def convert(*args):
            """输出降噪在重采样之后、响度混合之前。"""
            wav = infer(*args)
            if resampler is not None:
                wav = e.run_cuda_graph(resampler, "vst-output-resample", lambda x: resampler(x), wav)
            self.output_history = torch.cat([self.output_history[e.block_frame:], wav[-e.block_frame:]])
            if self.output_denoise:
                wav = clean(wav.unsqueeze(0), self.output_history.unsqueeze(0)).squeeze(0)
            return wav

        e.rvc.infer = convert

    def reset(self):
        """清空上一次会话的音频。"""
        e = self.engine
        self.gate.reset()
        self.input_denoise.reset()
        self.output_history.zero_()
        for buffer in (e.input_wav, e.input_wav_res, e.sola_buffer, e.rvc.cache_pitch, e.rvc.cache_pitchf):
            buffer.zero_()
        e.rms_buffer.fill(0.0)

    def process(self, pcm, p):
        index_rate = p["index_rate"] if self.has_index else 0.0
        pcm = self.gate.process(pcm, p["threshold"])
        pcm = self.input_denoise.process(pcm, p["input_denoise"])
        self.output_denoise = p["output_denoise"]
        return self.engine.process(pcm, p["pitch"], p["formant"], index_rate, p["rms_mix"], -60.0)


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
