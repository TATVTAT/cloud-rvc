"""DPDFNet 48 kHz 降噪。

网络结构和权重来自 https://github.com/ceva-ip/DPDFNet（Apache-2.0）。
官方的流式版本逐帧运行，只能使用 CPU。这里一次处理整个分块，在显卡上运行，结果相同。
"""

from __future__ import annotations

import re

import numpy as np
import torch
import torch.nn.functional as F

WINDOW, HOP = 960, 480  # 20 ms 和 10 ms
LOW = 96  # 4.8 kHz 以下逐频点滤波
SMOOTH = 0.98


class DPDFNet:
    """处理后的声音延后 50 ms：等待后面 4 帧，加上半个窗口。

    状态只存放在 state 中，用 copy.copy 复制后可处理另一路声音，权重共用。
    """

    DELAY = 4 * HOP + WINDOW - HOP

    def __init__(self, path: str, device):
        self.device = device
        weights = torch.load(path, map_location=device, weights_only=True)
        self.weights = _merge(weights)
        self.convs = _fuse(self.weights)
        self.grus = {}
        for name in sorted({key.rpartition(".")[0] for key in weights if ".weight_ih_l" in key}):
            part = {key[len(name) + 1:]: value for key, value in weights.items() if key.startswith(name + ".")}
            hidden, size = part["weight_ih_l0"].shape
            gru = torch.nn.GRU(
                size, hidden // 3, sum(key.startswith("weight_ih") and "reverse" not in key for key in part),
                batch_first=True, bidirectional="weight_ih_l0_reverse" in part)
            gru.load_state_dict(part)
            self.grus[name] = gru.to(device).eval()
        self.blocks = 1 + max(int(key.split(".")[3]) for key in self.grus if key.startswith("enc.dprnn_erb"))
        ramp = np.sin(np.pi * (np.arange(WINDOW) + 0.5) / WINDOW) ** 2
        self.window = torch.tensor(np.sin(0.5 * np.pi * ramp), dtype=torch.float32, device=device)
        self.reset()

    def reset(self) -> None:
        self.state = {
            "level": torch.linspace(-60, -90, WINDOW // 2 + 1, device=self.device),
            "low": torch.linspace(1e-3, 1e-4, LOW, device=self.device),
        }

    @torch.inference_mode()
    def process(self, pcm: np.ndarray) -> np.ndarray:
        """长度为 10 ms 的整数倍，返回相同长度。"""
        wave = self._past("wave", torch.from_numpy(pcm).to(self.device)[None, None], HOP)[0, 0]
        spec = torch.fft.rfft(wave.unfold(0, WINDOW, HOP) * self.window) / WINDOW
        mask, coefs = self._network(spec)

        # 遮罩和滤波系数对应 2 帧之前，滤波又需要后面 2 帧
        spec = self._past("spec", spec[None, None], 2)[0, 0, :-2] * mask
        near = self._past("masked", spec[None, None], 4)[0, 0]
        coefs = self._past("coefs", coefs[None, None], 2)[0, 0, :-2]
        spec = near[2:-2].clone()
        spec[:, :LOW] = (near[:, :LOW].unfold(0, 5, 1) * coefs).sum(-1)

        frames = torch.fft.irfft(spec * WINDOW, WINDOW) * self.window
        tails = self._past("tail", frames[None, None, :, HOP:], 1)[0, 0, :-1]
        return (frames[:, :HOP] + tails).flatten().cpu().numpy()

    def _network(self, spec):
        level = 10 * torch.log10(spec.abs() + 1e-10)
        level = (level - self._average("level", level)) / 40
        low = spec[:, :LOW]
        low = low / torch.sqrt(self._average("low", low.abs()) + 1e-12)

        e0 = self._conv("enc.erb_conv0", level[None, None, :, :-1])
        e1 = self._conv("enc.erb_conv1", e0, stride=3)
        e2 = self._conv("enc.erb_conv2", e1, stride=2)
        e3 = self._conv("enc.erb_conv3", e2, stride=2)
        c0 = self._conv("enc.df_conv0", torch.view_as_real(low).permute(2, 0, 1)[None])
        c1 = self._conv("enc.df_conv1", c0, stride=2)
        emb = torch.cat([
            self._linear("enc.erb_fc_emb.0", self._dual_path("enc.dprnn_erb", e3)).relu(),
            self._linear("enc.df_fc_emb.0", self._dual_path("enc.dprnn_df", c1)).relu(),
        ], -1)
        emb = self._squeezed("enc.emb_gru", emb)

        x = self._linear("erb_dec.erb_fc_emb.0", self._squeezed("erb_dec.emb_gru", emb)).relu()
        x = x.unflatten(1, (e3.shape[3], -1)).permute(2, 0, 1)[None]
        x = self._conv("erb_dec.convt3", self._conv("erb_dec.conv3p", e3) + x, up=2)
        x = self._conv("erb_dec.convt2", self._conv("erb_dec.conv2p", e2) + x, up=2)
        x = self._conv("erb_dec.convt1", self._conv("erb_dec.conv1p", e1) + x, up=3)
        mask = self._conv("erb_dec.conv0_out", self._conv("erb_dec.conv0p", e0) + x, act=torch.sigmoid)
        mask = F.pad(mask, (0, 1, 0, 0), mode="reflect")[0, 0]

        x = self._squeezed("df_dec.df_gru", emb) + self._linear("df_dec.df_skip", emb)
        x = self._linear("df_dec.df_out.0", x).tanh().unflatten(1, (LOW, -1))
        x = x + self._conv("df_dec.df_convp", c0)[0].permute(1, 2, 0)
        return mask, torch.view_as_complex(x.unflatten(2, (-1, 2)).contiguous())

    def _past(self, name, x, count):
        """在第 2 维接上之前的 count 个。"""
        before = self.state.get(name)
        if before is None:
            before = x.new_zeros(*x.shape[:2], count, *x.shape[3:])
        x = torch.cat([before, x], 2)
        self.state[name] = x[:, :, -count:].clone()
        return x

    def _average(self, name, x):
        """逐帧的指数滑动平均，合并成一次矩阵乘法。"""
        steps = torch.arange(len(x), device=x.device)
        weights = torch.tril((1 - SMOOTH) * SMOOTH ** (steps[:, None] - steps))
        mean = weights @ x + SMOOTH ** (steps[:, None] + 1) * self.state[name]
        self.state[name] = mean[-1].clone()
        return mean

    def _conv(self, name, x, stride=1, up=0, act=torch.relu):
        for weight, bias in self.convs[name]:
            if weight.shape[2] > 1:
                x = self._past(name, x, weight.shape[2] - 1)
            x = F.conv2d(
                x, weight, bias, (1, stride), (0, weight.shape[3] // 2), groups=x.shape[1] // weight.shape[1])
            if up:
                x = x.unflatten(1, (-1, up)).permute(0, 1, 3, 4, 2).flatten(3)
            stride, up = 1, 0
        return act(x)

    def _linear(self, name, x):
        weight, bias = self.weights[name + ".weight"], self.weights[name + ".bias"]
        if weight.dim() == 2:
            return F.linear(x, weight, bias)
        return (torch.einsum("tgi,goi->tgo", x.unflatten(1, (len(weight), -1)), weight) + bias).flatten(1)

    def _squeezed(self, name, x):
        x = self._linear(name + ".linear_in.0", x).relu()
        x, self.state[name] = self.grus[name + ".gru"](x[None], self.state.get(name))
        if name + ".linear_out.0.weight" in self.weights:
            return self._linear(name + ".linear_out.0", x[0]).relu()
        return x[0]

    def _dual_path(self, name, x):
        """依次沿频率和时间方向处理，返回每帧一行。"""
        x = x[0].permute(1, 2, 0)
        for i in range(self.blocks):
            block = f"{name}.blocks.{i}."
            y, _ = self.grus[block + "intra_gru"](x)
            x = x + self._norm(block + "ln_intra", self._linear(block + "fc_intra", y))
            y, self.state[block] = self.grus[block + "inter_gru"](x.transpose(0, 1), self.state.get(block))
            x = x + self._norm(block + "ln_inter", self._linear(block + "fc_inter", y)).transpose(0, 1)
        return x.flatten(1)

    def _norm(self, name, x):
        weight = self.weights[name + ".weight"]
        return F.layer_norm(x, weight.shape, weight, self.weights[name + ".bias"])


def _merge(weights: dict) -> dict:
    """把分组保存的层合并，一次算完。"""
    merged, groups = {}, {}
    for key, value in weights.items():
        found = re.fullmatch(r"(.+)\.(layers|convs)\.(\d+)\.(weight|bias)", key)
        if found:
            groups.setdefault((found[1] + "." + found[4], found[2]), []).append(value)
        else:
            merged[key] = value
    for (key, kind), parts in groups.items():
        if kind == "layers":
            merged[key] = torch.stack(parts)
        elif ".convt" in key:  # 上采样：每个通道依次输出相邻的频点
            merged[key] = torch.stack(parts, 1).flatten(0, 1)
        else:
            merged[key] = torch.cat(parts)
    return merged


def _fuse(weights: dict) -> dict:
    """列出各卷积块的权重，并把批归一化并入前面的卷积。"""
    convs = {}
    for key in [key for key in weights if key.endswith(".running_mean")]:
        norm = key.rpartition(".")[0]
        name, _, last = norm.rpartition(".")
        layers = [weights[f"{name}.{i}.weight"] for i in range(int(last)) if f"{name}.{i}.weight" in weights]
        scale = weights[norm + ".weight"] / torch.sqrt(weights[norm + ".running_var"] + 1e-5)
        layers[-1] = layers[-1] * scale[:, None, None, None]
        bias = weights[norm + ".bias"] - weights[key] * scale
        convs[name] = [(weight, None) for weight in layers[:-1]] + [(layers[-1], bias)]
    return convs
