import asyncio
import pickle
import zipfile

import numpy as np
import pytest

from cloud_rvc import protocol as P
from cloud_rvc.__main__ import client_limit
from cloud_rvc.codec import Decoder, Encoder
from cloud_rvc.login import canonical
from cloud_rvc.models import ModelStore, model_version
from cloud_rvc.seats import Seats
from cloud_rvc.settings import Secrets, Settings, validate_params


@pytest.mark.parametrize("codec,limit", [("pcm", 0.001), ("opus", 0.2)])
def test_codec_keeps_signal(codec, limit):
    t = np.arange(P.FRAME * 50) / P.RATE
    tone = (0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
    enc, dec = Encoder(codec), Decoder(codec)
    out = np.concatenate([dec.decode(enc.encode(f)) for f in tone.reshape(-1, P.FRAME)])
    assert len(out) == len(tone)
    a, b = np.abs(np.fft.rfft(tone)), np.abs(np.fft.rfft(out))
    assert a.argmax() == b.argmax()
    assert abs(b.max() / a.max() - 1) < limit


def test_decoder_rejects_garbage():
    with pytest.raises(P.ProtocolError):
        Decoder("pcm").decode(b"123")
    with pytest.raises(P.ProtocolError):
        Decoder("opus").decode(b"\xff" * 30)


def test_params():
    values = {"block_ms": 254, "crossfade_ms": 150, "extra_ms": 51, "pitch": 12, "input_denoise": True}
    assert validate_params(values) == {**values, "block_ms": 250, "extra_ms": 50}
    for bad in ({"x": 1}, {"pitch": 99}, {"pitch": "1"}, {"pitch": True}, {"pitch": float("nan")},
                {"input_denoise": 1}, {"input_denoiser": "x"}, {"output_denoiser": 1}, []):
        with pytest.raises(ValueError):
            validate_params(bad)


def test_certificate_persists(tmp_path):
    assert Settings(tmp_path).tls()[1] == Settings(tmp_path).tls()[1]


def test_password(tmp_path):
    a = Secrets(tmp_path)
    assert canonical(a.password.upper().replace("-", " ")) == canonical(a.password)
    assert canonical(" My-Pass word ") == b"My-Pass word"
    b = Secrets(tmp_path)
    assert (b.password, b.key) == (a.password, a.key) and not b.chosen
    first = a.password, a.key
    b.reset()
    assert (a.password, a.key) == (b.password, b.key) and a.password != first[0] and a.key != first[1]
    # 优先使用 PASSWORD 指定的密码
    before = b.key
    c = Secrets(tmp_path, "correct horse")
    assert c.chosen and c.password == "correct horse" and c.key != before
    assert Secrets(tmp_path, "correct horse").key == c.key
    # 去掉后重新生成
    assert Secrets(tmp_path).password != "correct horse"
    with pytest.raises(ValueError):
        Secrets(tmp_path, "short")


def test_damaged_files(tmp_path):
    (tmp_path / "secrets.json").write_bytes(b"")
    (tmp_path / "settings.json").write_bytes(b"{")
    assert len(Secrets(tmp_path).password) == 14
    assert Settings(tmp_path).last.model == ""


def test_client_limit():
    assert [client_limit(x) for x in ("", " 6 ")] == [None, 6]
    for bad in ("0", "33", "-1", "two", "２"):
        with pytest.raises(ValueError):
            client_limit(bad)


def test_model_matching(tmp_path):
    store = ModelStore(tmp_path)
    for name in ("alice.pth", "bob.pth", "added_IVF1_Flat_alice_v2.index", "trained_alice.index",
                 "folder/x.pth", "folder/added_other.index"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_bytes(b"x")
    found = {name: store.match_index(name) for name in store.models()}
    assert found == {"alice.pth": ("added_IVF1_Flat_alice_v2.index", ""), "bob.pth": ("", ""),
                     "folder/x.pth": ("folder/added_other.index", "")}
    for bad in ("../secret.pth", "nope.pth", str(tmp_path / "alice.pth")):
        with pytest.raises(ValueError):
            store.path(bad)


def test_similar_names_are_not_mixed_up(tmp_path):
    store = ModelStore(tmp_path)
    prefix = "added_IVF256_Flat_nprobe_1_"
    for name in ("1", "v2", "flat", "girl", "girl2", "my-voice", "boy_v2", "甲", "dog"):
        (tmp_path / f"{name}.pth").write_bytes(b"x")
    for name in ("girl2_v2", "my_voice_v2", "boy_v2", "甲乙_v2", "old_dog_v2", "dog_v1"):
        (tmp_path / f"{prefix}{name}.index").write_bytes(b"x")
    found = {name.removesuffix(".pth"): store.match_index(name)[0] for name in store.models()}
    assert {name: index.removeprefix(prefix) for name, index in found.items() if index} == {
        "girl2": "girl2_v2.index", "my-voice": "my_voice_v2.index", "boy_v2": "boy_v2.index", "dog": "dog_v1.index"}


def test_unreadable_index_does_not_break_the_list(tmp_path, monkeypatch):
    def refuse(path, *args):
        raise PermissionError(13, "Permission denied")

    (tmp_path / "x.index").write_bytes(index(256))
    monkeypatch.setattr("cloud_rvc.models.open", refuse, raising=False)
    assert ModelStore(tmp_path).listing() == [{"name": "x.index", "size": 12, "version": ""}]


def test_entering_while_the_engine_exits(tmp_path):
    async def go():
        seats = Seats(Settings(tmp_path), ModelStore(tmp_path / "models"), 1, fake=True)
        seat = seats.enter("a")
        seat.engine.state = "ready"  # 进程已经退出，状态还没有更新
        seats.leave(seat, keep=True)
        assert seats.enter("a") is seat
        seat.engine.set_params({})
        await seats.close()

    asyncio.run(go())


@pytest.mark.parametrize("name", ["", ".pth", "trained_a.index", "a.exe", "a:b.pth", "a\0.pth", "alice.pth"])
def test_upload_names(tmp_path, name):
    (tmp_path / "alice.pth").write_bytes(b"x")
    with pytest.raises(ValueError):
        ModelStore(tmp_path).upload_path(name)
    assert ModelStore(tmp_path).upload_path("../../ok.pth") == tmp_path / "ok.pth"


def index(size):
    return b"IwFl" + size.to_bytes(4, "little") + b"rest"


def model(path, version, zipped=True):
    """与 torch.save 的结构相同。"""
    body = {"weight": {"a": "v1"}, "config": [1, 2], "sr": "48k", **({"version": version} if version else {})}
    if zipped:
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("name/data.pkl", pickle.dumps(body, 2))
    else:
        path.write_bytes(b"".join(pickle.dumps(part, 2) for part in (0x1950A86A20F9469CFC6C, 1001, {}, body)))


def test_limit_follows_free_memory(tmp_path):
    def limit(free, fixed=None):
        seats = Seats(Settings(tmp_path), ModelStore(tmp_path), fixed)
        seats.fit(int(free))
        return seats.limit

    assert [limit(free) for free in (22e9, 5e9, 3e9, 0.5e9)] == [4, 4, 2, 1]
    assert limit(3e9, 6) == 6


def test_versions(tmp_path):
    for zipped in (True, False):
        for version, expected in (("v2", "v2"), ("v1", "v1"), (None, "v1")):
            model(tmp_path / "x.pth", version, zipped)
            assert model_version(tmp_path / "x.pth") == expected
    (tmp_path / "x.pth").write_bytes(b"PK-fake")
    assert model_version(tmp_path / "x.pth") == ""
    # 只匹配格式相同的索引
    store = ModelStore(tmp_path)
    model(tmp_path / "x.pth", "v2")
    (tmp_path / "x.index").write_bytes(index(256))
    assert store.match_index("x.pth") == ("", "x.index")
    (tmp_path / "x_v2_long.index").write_bytes(index(768))
    assert store.match_index("x.pth") == ("x_v2_long.index", "")
    listed = {f["name"]: (f["version"], f.get("match")) for f in store.listing()}
    assert listed == {"x.pth": ("v2", "x_v2_long.index"), "x.index": ("v1", None), "x_v2_long.index": ("v2", None)}


def test_index_of_other_rvc_version_is_reported(tmp_path):
    from cloud_rvc.engine.worker import index_problem

    path = tmp_path / "x.index"
    path.write_bytes(index(256))
    assert index_problem(str(path), "v1") == ""
    assert "v1 格式" in index_problem(str(path), "v2")
    path.write_bytes(b"x")
    assert "无法识别" in index_problem(str(path), "v2")


def test_noise_gate():
    from cloud_rvc.engine.worker import NoiseGate

    noise = np.random.default_rng(0).normal(0, 0.002, 48000).astype(np.float32)  # 约 -54 dB
    voice = noise.copy()
    voice[14400:24000] += 0.2 * np.sin(np.arange(9600) * 0.03).astype(np.float32)
    gate = NoiseGate()
    out = np.concatenate([gate.process(b, -45.0) for b in voice.reshape(-1, 4800)])
    assert len(out) == len(voice)
    assert not out[:13000].any() and not out[-12000:].any()
    # 起音有 10 ms 淡入
    np.testing.assert_allclose(out[14880:24000], voice[14880:24000], atol=1e-6)
    assert np.abs(np.diff(out[24000:])).max() < 0.02  # 关闭时没有爆音
    np.testing.assert_array_equal(NoiseGate().process(noise, -60.0), noise)


@pytest.mark.parametrize("size", [960, 4800])
def test_denoise_joins_blocks(size):
    from cloud_rvc.engine.worker import Denoiser, Overlap

    t = np.arange(48000, dtype=np.float32)
    voice = 0.3 * np.sin(t * 0.03, dtype=np.float32)
    seen = []

    def gate(pcm, history):
        seen.append(len(history))
        return pcm

    denoiser = Denoiser({"torchgate": Overlap(gate, size, 1920)}, 24000)
    out = np.concatenate([
        denoiser.process(b, "torchgate" if 9600 <= i * size < 33600 else "")
        for i, b in enumerate(voice.reshape(-1, size))])
    # 开启时先处理一次之前的声音，关闭时多处理一块用于淡出
    assert len(out) == len(voice) and set(seen) == {24000} and len(seen) == 24000 // size + 2
    fade = min(size, 1920)
    np.testing.assert_array_equal(out[:9600], voice[:9600])
    # 开启期间只延后 40 ms，衔接处没有变化
    np.testing.assert_allclose(out[9600 + fade : 33600], voice[7680 + fade : 31680], atol=1e-5)
    np.testing.assert_array_equal(out[33600 + fade :], voice[33600 + fade :])
    assert np.abs(np.diff(out)).max() < 0.02  # 开关时没有爆音


def test_denoise_switches_algorithm():
    from cloud_rvc.engine.worker import Denoiser, Stream

    class Delay:
        """只延后，不改变声音。"""

        def __init__(self, count):
            self.count = count
            self.reset()

        def reset(self):
            self.left = np.zeros(self.count, np.float32)

        def process(self, pcm):
            joined = np.concatenate([self.left, pcm])
            self.left = joined[len(pcm):]
            return joined[: len(pcm)]

    voice = 0.3 * np.sin(np.arange(48000, dtype=np.float32) * 0.03, dtype=np.float32)
    denoiser = Denoiser({"a": Stream(Delay(2400)), "b": Stream(Delay(960))}, 24000)
    names = [""] * 2 + ["a"] * 3 + ["b"] * 3 + ["a"] * 2
    out = np.concatenate([denoiser.process(b, name) for b, name in zip(voice.reshape(-1, 4800), names)])
    # 切换后立即有声音，不受上次使用时的状态影响
    for start, end, delay in ((9600, 24000, 2400), (24000, 38400, 960), (38400, 48000, 2400)):
        np.testing.assert_allclose(out[start + 1920 : end], voice[start + 1920 - delay : end - delay], atol=1e-6)
    assert np.abs(np.diff(out)).max() < 0.02
    denoiser.reset()
    assert not denoiser.process(np.zeros(4800, np.float32), "a").any()


def test_denoise_streams_are_independent():
    from cloud_rvc.engine.worker import Stream

    class Sum:
        def reset(self):
            self.state = 0

        def process(self, pcm):
            self.state = self.state + pcm.sum()
            return self.state

    model = Sum()
    first, second = Stream(model), Stream(model)
    one = np.ones(480, np.float32)
    assert (first.process(one, 480), first.process(one, 480), second.process(one, 480)) == (480, 960, 480)
    second.reset()
    assert first.process(one, 480) == 1440
