"""下载代码和基础模型，供 install.sh 和 Dockerfile 使用。

GitHub 或 Hugging Face 连不上时换用镜像。用法：

    fetch.py server <仓库> <版本> <保存到>
    fetch.py rvc <保存到>
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote, urlsplit

RVC = ("RVC-Project/Retrieval-based-Voice-Conversion-WebUI", "18fe9fc8e8")
ASTRA = "KdaiP/AstraF0", "f1b4d62dc9e71cae825133b83aad1dfa58d81478"
HUBERT = "lj1995/VoiceConversionWebUI/resolve/e6d0c1a17da07c33557852f9dfa2bd44cc75737d/hubert_base"
HUBERT_SOURCES = (
    f"https://huggingface.co/{HUBERT}",
    "https://modelscope.cn/models/YinLai/yinlai-rvc/resolve/master/hubert_base",
    f"https://hf-mirror.com/{HUBERT}",
)

unreachable = set()


def get(url: str) -> bytes:
    """连不上，或者连续 15 秒低于 100 KB/s 时抛出 OSError。"""
    limits = ["--connect-timeout", "10", "--speed-limit", "100000", "--speed-time", "15"]
    result = subprocess.run(["curl", "-fsSL", *limits, url], capture_output=True)
    if result.returncode:
        raise OSError(result.stderr.decode(errors="replace").strip())
    return result.stdout


def download(urls: list[str], sha256: str = "", rounds: int = 4) -> bytes:
    """依次尝试各个地址，连不上的主机之后排到最后。"""
    error = None
    for attempt in range(rounds):
        time.sleep(3 * attempt)
        for url in sorted(urls, key=lambda u: urlsplit(u).netloc in unreachable):
            try:
                data = get(url)
                if sha256 and hashlib.sha256(data).hexdigest() != sha256:
                    raise OSError("校验值不一致")
                return data
            except OSError as exc:
                unreachable.add(urlsplit(url).netloc)
                error = f"{url}：{exc}"
    raise SystemExit(f"下载失败，请检查网络。{error}")


def on_github(repo: str, ref: str, path: str) -> list[str]:
    return [
        f"https://raw.githubusercontent.com/{repo}/{ref}/{quote(path)}",
        f"https://cdn.jsdelivr.net/gh/{repo}@{ref}/{quote(path)}",
    ]


def save(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".part")
    partial.write_bytes(data)
    os.replace(partial, path)


def code(repo: str, ref: str, needed: Callable[[str], bool]) -> dict[str, bytes]:
    """下载仓库里需要的文件。"""
    try:
        archive = tarfile.open(fileobj=io.BytesIO(get(f"https://github.com/{repo}/archive/{ref}.tar.gz")))
        files = {m.name.partition("/")[2]: archive.extractfile(m) for m in archive if m.isfile()}
        return {name: file.read() for name, file in files.items() if needed(name)}
    except (OSError, EOFError, tarfile.TarError):
        unreachable.add("raw.githubusercontent.com")
        listing = json.loads(download([f"https://data.jsdelivr.com/v1/packages/gh/{repo}@{ref}?structure=flat"]))
        wanted = {f["name"][1:]: base64.b64decode(f["hash"]).hex() for f in listing["files"]}
        wanted = {name: sha256 for name, sha256 in wanted.items() if needed(name)}
        with ThreadPoolExecutor(16) as pool:
            return dict(zip(wanted, pool.map(lambda name: download(on_github(repo, ref, name), wanted[name]), wanted)))


def save_all(files: dict[str, bytes], target: Path) -> None:
    """全部写完再改名，中断后不会留下不完整的目录。"""
    unfinished = target.with_name(target.name + ".tmp")
    shutil.rmtree(unfinished, ignore_errors=True)
    for name, data in files.items():
        save(unfinished / name, data)
    shutil.rmtree(target, ignore_errors=True)
    unfinished.rename(target)


def server(repo: str, ref: str, target: Path) -> None:
    files = code(repo, ref, lambda name: name.startswith("server/"))
    save_all({name.removeprefix("server/"): data for name, data in files.items()}, target)


def used_in_rvc(name: str) -> bool:
    """推理用到的文件和许可证。jsDelivr 不提供 .html、.bat 和部分 .md，因此不能全部下载。"""
    if "/" not in name:
        return name in ("LICENSE", "MIT协议暨相关引用库协议")
    folders = "RVCRealtimeVST/worker/", "configs/", "i18n/", "infer/", "tools/"
    return name.startswith(folders) and name.endswith((".py", ".json", "LICENSE"))


def rvc(target: Path) -> None:
    """下载固定版本的 RVC 和基础模型，已有的文件会跳过。"""
    if not target.exists():
        print("下载 RVC", flush=True)
        save_all(code(*RVC, used_in_rvc), target)
    models = {
        "astraf0.pt": (
            on_github(*ASTRA, "astraf0/astraf0.pt"),
            "439ea8a8d2b98ae8b58ac2ea72cbe0ece6b260b7a388293943bd68bd4edbf3c1"),
        "astraf0-LICENSE": (
            on_github(*ASTRA, "LICENSE"),
            "dd11ee9d7ccb6b06f013897d10f942ec276a08b430b4e610deaad1b2ed2135dc"),
        "hubert_base/config.json": (
            [f"{source}/config.json" for source in HUBERT_SOURCES],
            "0346950779dfb7f9316fa74ed846e2b8a22a08eedfdc5387b73f327cb1a4a7cf"),
        "hubert_base/preprocessor_config.json": (
            [f"{source}/preprocessor_config.json" for source in HUBERT_SOURCES],
            "7c1976a680fb7acc757cd36fb08eef878fa36c70b4c9d2d595df9c608bbbbf0e"),
        "hubert_base/pytorch_model.bin": (
            [f"{source}/pytorch_model.bin" for source in HUBERT_SOURCES],
            "cc8c20f4b90a520757260197a3ff2505705a7adbd20ad9eeaa4e1a9b38442ef5"),
    }
    for name, (urls, sha256) in models.items():
        path = target / "assets" / name
        if not path.exists():
            print(f"下载 {name}", flush=True)
            save(path, download(urls, sha256))


if __name__ == "__main__":
    action, *args = sys.argv[1:]
    {"server": server, "rvc": rvc}[action](*args[:-1], Path(args[-1]))
