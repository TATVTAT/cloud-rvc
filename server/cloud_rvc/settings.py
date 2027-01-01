"""数据目录中的密码、证书和变声参数。"""

from __future__ import annotations

import copy
import datetime as dt
import hmac
import json
import os
import secrets
import ssl
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from . import tr
from .login import LETTERS

try:
    import fcntl
except ImportError:  # Windows，仅用于开发
    fcntl = None

DENOISERS = ("torchgate", "dpdfnet")

# 名称: (默认值, 最小值, 最大值, 类型)，与官方实时界面相同
PARAMS = {
    "pitch": (0.0, -16.0, 16.0, float),
    "formant": (0.0, -2.0, 2.0, float),
    "index_rate": (0.0, 0.0, 1.0, float),
    "rms_mix": (0.0, 0.0, 1.0, float),
    "threshold": (-60.0, -60.0, 0.0, float),
    "block_ms": (250, 20, 1500, int),
    "crossfade_ms": (50, 10, 150, int),
    "extra_ms": (2500, 50, 5000, int),
    "input_denoise": (False, False, True, bool),
    "output_denoise": (False, False, True, bool),
    # 降噪的算法，与开关分开，兼容只有开关的旧版本
    "input_denoiser": ("dpdfnet", None, None, DENOISERS),
    "output_denoiser": ("torchgate", None, None, DENOISERS),
}
# 修改后需要重新加载模型
RELOAD_PARAMS = ("block_ms", "crossfade_ms", "extra_ms")


def validate_params(values: dict) -> dict:
    if not isinstance(values, dict):
        raise ValueError("参数格式不正确")
    out = {}
    for name, value in values.items():
        if name not in PARAMS:
            raise ValueError(f"未知参数：{name}")
        _, low, high, kind = PARAMS[name]
        if isinstance(kind, tuple):
            if value not in kind:
                raise ValueError(f"{name} 必须是 {'、'.join(kind)}")
            out[name] = value
            continue
        if isinstance(value, bool) != (kind is bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{name} 必须是{'布尔值' if kind is bool else '数字'}")
        if not low <= value <= high:  # NaN 也会被拒绝
            raise ValueError(f"{name} 必须在 {low} 到 {high} 之间")
        value = kind(value)
        if name in RELOAD_PARAMS:
            value = round(value / 10) * 10  # RVC 以 10 ms 为单位
        out[name] = value
    return out


@contextmanager
def exclusive(folder: Path):
    """首次启动时 password 命令可能同时运行，轮流读写目录中的文件。"""
    folder.mkdir(parents=True, exist_ok=True)
    if fcntl is None:
        yield
        return
    handle = os.open(folder, os.O_RDONLY)
    try:
        with suppress(OSError):  # 部分网络文件系统不支持
            fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        os.close(handle)


def _write_private(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())  # 防止断电后留下空文件
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        # docker exec 以 root 运行，服务以普通用户运行
        owner = path.parent.stat()
        os.chown(tmp, owner.st_uid, owner.st_gid)
    os.replace(tmp, path)


def _new_password() -> str:
    return "-".join("".join(secrets.choice(LETTERS) for _ in range(4)) for _ in range(3))


class Secrets:
    """密码，以及登录后代替密码使用的密钥。更改密码时同时更换密钥，所有客户端需重新登录。"""

    MINIMUM = 8

    def __init__(self, data_dir: Path, chosen: str = ""):
        self._file = Path(data_dir) / "secrets.json"
        self._seen = None
        self._values: dict = {}
        chosen = chosen.strip()
        if chosen and len(chosen) < self.MINIMUM:
            raise ValueError(tr(f"PASSWORD 至少需要 {self.MINIMUM} 位",
                                f"PASSWORD must have at least {self.MINIMUM} characters"))
        self._refresh()
        if chosen and self._values.get("password") != chosen:
            self._replace(chosen, True)
        elif not chosen and (not self._values or self._values["chosen"]):
            self.reset()

    def _refresh(self) -> None:
        try:
            stat = self._file.stat()
            if (stat.st_mtime_ns, stat.st_ino) != self._seen:
                self._values = json.loads(self._file.read_text("utf-8"))
                self._seen = (stat.st_mtime_ns, stat.st_ino)
        except (FileNotFoundError, json.JSONDecodeError):  # 文件损坏时重新生成密码
            return

    def _replace(self, password: str, chosen: bool) -> None:
        self._values = {"password": password, "chosen": chosen, "key": secrets.token_urlsafe(32)}
        _write_private(self._file, json.dumps(self._values, ensure_ascii=False).encode())
        self._seen = None

    def reset(self) -> str:
        self._replace(_new_password(), False)
        return self.password

    @property
    def password(self) -> str:
        self._refresh()
        return self._values["password"]

    @property
    def chosen(self) -> bool:
        return self._values["chosen"]

    @property
    def key(self) -> str:
        self._refresh()
        return self._values["key"]

    def check_key(self, key: str) -> bool:
        return hmac.compare_digest(key.encode(), self.key.encode())


@dataclass
class Choice:
    """客户端选择的模型、索引和参数。"""

    model: str = ""
    index: str = "auto"
    params: dict = field(default_factory=lambda: {name: spec[0] for name, spec in PARAMS.items()})


class Settings:
    def __init__(self, data_dir: Path):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._file = self.dir / "settings.json"
        self.cert, self.cert_key = self.dir / "cert.pem", self.dir / "key.pem"
        try:
            saved = json.loads(self._file.read_text("utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            saved = {}
        last = Choice(saved.get("model", ""), saved.get("index", "auto"))
        for name, value in saved.get("params", {}).items():
            try:
                last.params.update(validate_params({name: value}))
            except ValueError:
                pass
        self.remember(last)

    def remember(self, choice: Choice) -> None:
        """保存最近一次的选择，用于提前加载模型。"""
        self.last = copy.deepcopy(choice)
        body = json.dumps(asdict(choice), ensure_ascii=False, indent=2)
        _write_private(self._file, body.encode())

    def tls(self) -> tuple[ssl.SSLContext, str]:
        cert, key = self.cert, self.cert_key
        if not (cert.exists() and key.exists()):
            self._create_certificate(cert, key)
        fingerprint = x509.load_pem_x509_certificate(cert.read_bytes()).fingerprint(hashes.SHA256()).hex()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cert, key)
        return context, fingerprint

    @staticmethod
    def _create_certificate(cert_path: Path, key_path: Path) -> None:
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "cloud-rvc")])
        now = dt.datetime.now(dt.timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=3650))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("cloud-rvc")]), False)
            .sign(key, hashes.SHA256())
        )
        _write_private(
            key_path,
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ),
        )
        _write_private(cert_path, cert.public_bytes(serialization.Encoding.PEM))
