"""模型文件，支持 models/x.pth 和 models/<文件夹>/x.pth。"""

from __future__ import annotations

import pickletools
import re
import zipfile
from pathlib import Path

SUFFIXES = {".pth", ".index"}


def index_version(path: Path) -> str:
    """索引适用的模型格式，无法识别时返回空。"""
    try:
        with open(path, "rb") as handle:
            header = handle.read(8)  # faiss 文件头：4 字节类型，4 字节维度
    except OSError:
        return ""
    size = int.from_bytes(header[4:8], "little") if len(header) == 8 else 0
    return {256: "v1", 768: "v2"}.get(size, "")


def model_version(path: Path) -> str:
    """模型格式，无法识别时返回空。只解析结构，不执行文件中的代码。"""
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as archive:
                name = next(n for n in archive.namelist() if n.endswith("data.pkl"))
                with archive.open(name) as handle:
                    return _saved_version(handle)
        with open(path, "rb") as handle:  # 旧格式：依次为标记、版本、系统信息和内容
            for _ in range(3):
                for _ in pickletools.genops(handle):
                    pass
            return _saved_version(handle)
    except (OSError, ValueError, StopIteration, RuntimeError, zipfile.BadZipFile):
        return ""


def _saved_version(handle) -> str:
    """字典中 version 的值，没有时为 v1，与 RVC 一致。"""
    known, last, key = {}, None, False
    for op, value, _ in pickletools.genops(handle):
        if op.name in ("BINPUT", "LONG_BINPUT", "MEMOIZE"):
            known[len(known) if value is None else value] = last
            continue
        if op.name in ("BINGET", "LONG_BINGET"):
            value = known.get(value)
        elif "UNICODE" not in op.name:
            value = None
        if key and value in ("v1", "v2"):
            return value
        last, key = value, value == "version"
    return "v1"


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.lower())


def _likeness(model: str, index: str) -> int:
    """2 为名称相同，1 为索引的名称包含模型的名称，0 为不对应。"""
    # RVC 训练出的索引名为 added_IVF256_Flat_nprobe_1_名称_v2
    name = re.sub(r"^added_IVF\d+_Flat_nprobe_\d+_", "", Path(index).stem, flags=re.IGNORECASE)
    wanted, full = _words(Path(model).stem), _words(name)
    bare = full[:-1] if full[1:] and full[-1] in ("v1", "v2") else full
    if not wanted:
        return 0
    if "".join(wanted) in ("".join(full), "".join(bare)):
        return 2
    return int(f" {' '.join(wanted)} " in f" {' '.join(bare)} ")


class ModelStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._versions: dict[str, tuple[tuple, str]] = {}

    def _files(self, suffix: str) -> list[str]:
        found = [*self.root.glob(f"*{suffix}"), *self.root.glob(f"*/*{suffix}")]
        return sorted(
            p.relative_to(self.root).as_posix()
            for p in found
            if p.is_file() and not p.name.startswith(".")
        )

    def models(self) -> list[str]:
        return self._files(".pth")

    def version(self, name: str) -> str:
        path = self.root / name
        stat = path.stat()
        mark = stat.st_mtime_ns, stat.st_size
        if self._versions.get(name, ("",))[0] != mark:
            read = index_version if path.suffix == ".index" else model_version
            self._versions[name] = mark, read(path)
        return self._versions[name][1]

    def listing(self) -> list[dict]:
        files = []
        for name in [*self.models(), *self.indexes()]:
            entry = {"name": name, "size": (self.root / name).stat().st_size, "version": self.version(name)}
            if name.endswith(".pth"):
                entry["match"], entry["unfit"] = self.match_index(name)
            files.append(entry)
        return files

    def indexes(self) -> list[str]:
        # trained_*.index 是训练中间文件，不能用于检索
        return [n for n in self._files(".index") if not Path(n).name.startswith("trained_")]

    def match_index(self, model: str) -> tuple[str, str]:
        """查找模型对应的索引，返回可用的，以及名称对应但格式不符的，没有时为空。"""
        folder = Path(model).parent
        near = {n: _likeness(model, n) for n in self.indexes() if Path(n).parent == folder}
        named = [n for n, likeness in near.items() if likeness]
        if not named and folder != Path(".") and len(near) == 1:
            named = list(near) if sum(Path(n).parent == folder for n in self.models()) == 1 else []
        version = self.version(model)
        usable = [n for n in named if not version or self.version(n) in ("", version)]

        def best(names):
            return max(names, key=lambda n: (near[n], -len(n)), default="")

        return best(usable), "" if usable else best(named)

    def path(self, name: str) -> Path:
        if name not in self._files(".pth") and name not in self._files(".index"):
            raise ValueError("文件不存在")
        return self.root / name

    def upload_path(self, filename: str) -> Path:
        name = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
        if (
            not name
            or name.startswith(".")
            or len(name.encode()) > 200
            or re.search(r'[\x00-\x1f<>:"|?*]', name)
            or Path(name).suffix.lower() not in SUFFIXES
        ):
            raise ValueError("仅支持 .pth 和 .index，文件名不能含特殊字符")
        if name.startswith("trained_") and name.lower().endswith(".index"):
            raise ValueError("trained_ 是训练中间文件，请上传 added_ 开头的 .index文件")
        path = self.root / (Path(name).stem + Path(name).suffix.lower())
        if path.exists():
            raise ValueError("同名文件已存在")
        return path
