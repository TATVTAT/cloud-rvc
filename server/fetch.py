"""下载代码和基础模型，供 install.sh 和 Dockerfile 使用。

GitHub 或 Hugging Face 无法访问时使用镜像。用法：

    fetch.py server <仓库> <版本> <保存到>
    fetch.py rvc <保存到>
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

RVC = "RVC-Project/Retrieval-based-Voice-Conversion-WebUI", "18fe9fc8e8"
RVC_PATHS = (
    "LICENSE", "MIT协议暨相关引用库协议",
    "RVCRealtimeVST/worker/", "configs/", "i18n/", "infer/", "tools/",
)
ASTRA = "KdaiP/AstraF0", "f1b4d62dc9e71cae825133b83aad1dfa58d81478"
# 本仓库 assets 分支中的副本，来自 https://huggingface.co/Ceva-IP/DPDFNet
DPDFNET = "TATVTAT/cloud-rvc", "a7cbbd744211ee55aabaff991caa745c4748f4ce"
DPDFNET_FILE = "Ceva-IP/DPDFNet/resolve/dd6818d00f50c836fed43a6243ebe49116de5964/checkpoints/dpdfnet8_48khz_hr.pth"
HUBERT = "lj1995/VoiceConversionWebUI/resolve/e6d0c1a17da07c33557852f9dfa2bd44cc75737d/hubert_base"
HUBERT_SOURCES = (
    f"https://huggingface.co/{HUBERT}",
    "https://modelscope.cn/models/YinLai/yinlai-rvc/resolve/master/hubert_base",
    f"https://hf-mirror.com/{HUBERT}",
)

# 用不到，国内的 jsDelivr 也不提供
SKIPPED = ".bat", ".html", ".md"

unreachable = set()


class DownloadError(Exception):
    pass


def get(url: str, attempt: int = 0) -> bytes:
    """无法连接，或连续 15 秒低于 100 KB/s 时抛出 DownloadError，之后逐次放宽。"""
    slowest = 100_000 // (attempt + 1) ** 2
    limits = ["--connect-timeout", "10", "--speed-limit", str(slowest), "--speed-time", "15"]
    result = subprocess.run(["curl", "-fsSL", *limits, url], capture_output=True)
    if result.returncode:
        raise DownloadError(f"{url}：{result.stderr.decode(errors='replace').strip()}")
    return result.stdout


def download(urls: list[str], sha256: str = "", rounds: int = 4) -> bytes:
    """依次尝试各个地址，下载失败的主机之后排到最后。"""
    error = None
    for attempt in range(rounds):
        time.sleep(3 * attempt)
        for url in sorted(urls, key=lambda u: urlsplit(u).netloc in unreachable):
            try:
                data = get(url, attempt)
                if sha256 and hashlib.sha256(data).hexdigest() != sha256:
                    raise DownloadError(f"{url}：校验值不一致")
                return data
            except DownloadError as exc:
                unreachable.add(urlsplit(url).netloc)
                error = exc
    raise error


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


def from_github(repo: str, ref: str, paths: tuple[str, ...]) -> dict[str, bytes]:
    data = get(f"https://codeload.github.com/{repo}/tar.gz/{ref}")
    try:
        archive = tarfile.open(fileobj=io.BytesIO(data))
        files = {member.name.partition("/")[2]: member for member in archive if member.isfile()}
        names = [name for name in files if name.startswith(paths) and not name.endswith(SKIPPED)]
        return {name: archive.extractfile(files[name]).read() for name in names}
    except (OSError, EOFError, tarfile.TarError) as exc:
        raise DownloadError(f"{repo}：{exc}") from exc


def from_jsdelivr(repo: str, ref: str, paths: tuple[str, ...]) -> dict[str, bytes]:
    """从目录页得到文件列表，再逐个下载。"""

    def entries(folder: str) -> list[str]:
        page = download([f"https://cdn.jsdelivr.net/gh/{repo}@{ref}/{folder}"], rounds=2).decode()
        found = re.findall(f'href="/gh/{repo}@[^/"]+/({folder}[^"]+)"', page)
        if not found and folder in paths:
            raise DownloadError(f"{repo}：无法读取 {folder} 的文件列表")
        return [unquote(path) for path in found] or [folder[:-1]]  # 空文件也显示为目录

    unreachable.add("raw.githubusercontent.com")
    names, found = [], list(paths)
    with ThreadPoolExecutor(16) as pool:
        while found:
            names += [path for path in found if not path.endswith(("/", *SKIPPED))]
            folders = [path for path in found if path.endswith("/")]
            found = [path for group in pool.map(entries, folders) for path in group]
        return dict(zip(names, pool.map(lambda name: download(on_github(repo, ref, name), rounds=2), names)))


def code(repo: str, ref: str, paths: tuple[str, ...]) -> dict[str, bytes]:
    """下载仓库里的部分文件和目录，目录以 / 结尾。"""
    error = None
    for attempt in range(3):
        time.sleep(3 * attempt)
        for source in from_github, from_jsdelivr:
            try:
                return source(repo, ref, paths)
            except DownloadError as exc:
                error = exc
    raise error


def save_all(files: dict[str, bytes], target: Path) -> None:
    """全部写完再改名，中断后不会留下不完整的目录。"""
    unfinished = target.with_name(target.name + ".tmp")
    shutil.rmtree(unfinished, ignore_errors=True)
    for name, data in files.items():
        save(unfinished / name, data)
    shutil.rmtree(target, ignore_errors=True)
    unfinished.rename(target)


def server(repo: str, ref: str, target: Path) -> None:
    files = code(repo, ref, ("server/",))
    save_all({name.removeprefix("server/"): data for name, data in files.items()}, target)


def rvc(target: Path) -> None:
    """下载固定版本的 RVC 和基础模型，已有的文件会跳过。"""
    if not target.exists():
        print("下载 RVC", flush=True)
        save_all(code(*RVC, RVC_PATHS), target)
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
        "dpdfnet8_48khz_hr.pth": (
            [*on_github(*DPDFNET, "dpdfnet8_48khz_hr.pth"),
             f"https://huggingface.co/{DPDFNET_FILE}", f"https://hf-mirror.com/{DPDFNET_FILE}"],
            "7ade8f393e6b845a7f7e8e42b6c7cf169f6821e8489faf8f7fe0792b30482abe"),
        "dpdfnet-LICENSE": (
            on_github(*DPDFNET, "LICENSE"),
            "c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4"),
    }
    for name, (urls, sha256) in models.items():
        path = target / "assets" / name
        if not path.exists():
            print(f"下载 {name}", flush=True)
            save(path, download(urls, sha256))


if __name__ == "__main__":
    action, *args = sys.argv[1:]
    try:
        {"server": server, "rvc": rvc}[action](*args[:-1], Path(args[-1]))
    except DownloadError as exc:
        raise SystemExit(f"下载失败，请检查网络。{exc}") from None
