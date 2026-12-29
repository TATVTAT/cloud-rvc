import numpy as np
import pytest

from cloud_rvc import protocol as P
from cloud_rvc.codec import Decoder, Encoder
from cloud_rvc.login import canonical
from cloud_rvc.models import ModelStore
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
    assert validate_params({"block_ms": 111, "pitch": 12}) == {"block_ms": 120, "pitch": 12.0}
    for bad in ({"x": 1}, {"pitch": 99}, {"pitch": "1"}, {"pitch": True}, {"pitch": float("nan")}, []):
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
    assert Settings(tmp_path).model == ""


def test_model_matching(tmp_path):
    store = ModelStore(tmp_path)
    for name in ("alice.pth", "bob.pth", "added_IVF1_Flat_alice_v2.index", "trained_alice.index",
                 "folder/x.pth", "folder/added_other.index"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_bytes(b"x")
    found = {name: store.match_index(name) for name in store.models()}
    assert found == {"alice.pth": "added_IVF1_Flat_alice_v2.index", "bob.pth": "", "folder/x.pth": "folder/added_other.index"}
    for bad in ("../secret.pth", "nope.pth", str(tmp_path / "alice.pth")):
        with pytest.raises(ValueError):
            store.path(bad)


@pytest.mark.parametrize("name", ["", ".pth", "trained_a.index", "a.exe", "a:b.pth", "a\0.pth", "alice.pth"])
def test_upload_names(tmp_path, name):
    (tmp_path / "alice.pth").write_bytes(b"x")
    with pytest.raises(ValueError):
        ModelStore(tmp_path).upload_path(name)
    assert ModelStore(tmp_path).upload_path("../../ok.pth") == tmp_path / "ok.pth"


def test_index_of_other_rvc_version_is_reported(tmp_path):
    from cloud_rvc.engine.worker import index_problem

    path = tmp_path / "x.index"
    path.write_bytes(b"IwFl" + (256).to_bytes(4, "little") + b"rest")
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
