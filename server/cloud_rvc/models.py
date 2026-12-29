"""模型文件，支持 models/x.pth 和 models/<文件夹>/x.pth。"""

from __future__ import annotations

import re
from pathlib import Path

SUFFIXES = {".pth", ".index"}


def _norm(text: str) -> str:
    return re.sub(r"[\W_]+", "", text.lower())


class ModelStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _files(self, suffix: str) -> list[str]:
        found = [*self.root.glob(f"*{suffix}"), *self.root.glob(f"*/*{suffix}")]
        return sorted(
            p.relative_to(self.root).as_posix()
            for p in found
            if p.is_file() and not p.name.startswith(".")
        )

    def models(self) -> list[str]:
        return self._files(".pth")

    def listing(self) -> list[dict]:
        return [{"name": n, "size": (self.root / n).stat().st_size} for n in [*self.models(), *self.indexes()]]

    def indexes(self) -> list[str]:
        # trained_*.index 是训练中间文件，不能用于检索
        return [n for n in self._files(".index") if not Path(n).name.startswith("trained_")]

    def match_index(self, model: str) -> str:
        """查找模型对应的索引，不确定时返回空。"""
        folder, stem = Path(model).parent, _norm(Path(model).stem)
        near = [n for n in self.indexes() if Path(n).parent == folder]
        named = [n for n in near if stem and stem in _norm(Path(n).stem)]
        if named:
            return min(named, key=len)
        alone = sum(Path(n).parent == folder for n in self._files(".pth")) == 1
        return near[0] if folder != Path(".") and alone and len(near) == 1 else ""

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
