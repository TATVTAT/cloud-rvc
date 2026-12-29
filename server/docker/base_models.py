"""构建镜像时下载 RVC 的基础模型，并核对 SHA-256。"""

from __future__ import annotations

import hashlib
import logging
import os
import sys
import time
import urllib.request
from pathlib import Path

log = logging.getLogger(__name__)
HF = os.environ.get("HF_ENDPOINT", "https://huggingface.co").rstrip("/")
HUBERT = f"{HF}/lj1995/VoiceConversionWebUI/resolve/e6d0c1a17da07c33557852f9dfa2bd44cc75737d/hubert_base"
ASTRA = "https://raw.githubusercontent.com/KdaiP/AstraF0/f1b4d62dc9e71cae825133b83aad1dfa58d81478"

FILES = {
    "astraf0.pt": (f"{ASTRA}/astraf0/astraf0.pt", "439ea8a8d2b98ae8b58ac2ea72cbe0ece6b260b7a388293943bd68bd4edbf3c1"),
    "astraf0-LICENSE": (f"{ASTRA}/LICENSE", "dd11ee9d7ccb6b06f013897d10f942ec276a08b430b4e610deaad1b2ed2135dc"),
    "hubert_base/config.json": (
        f"{HUBERT}/config.json", "0346950779dfb7f9316fa74ed846e2b8a22a08eedfdc5387b73f327cb1a4a7cf"),
    "hubert_base/preprocessor_config.json": (
        f"{HUBERT}/preprocessor_config.json", "7c1976a680fb7acc757cd36fb08eef878fa36c70b4c9d2d595df9c608bbbbf0e"),
    "hubert_base/pytorch_model.bin": (
        f"{HUBERT}/pytorch_model.bin", "cc8c20f4b90a520757260197a3ff2505705a7adbd20ad9eeaa4e1a9b38442ef5"),
}


def ensure(root: Path, attempts: int = 3) -> None:
    for name, (url, expected) in FILES.items():
        target = root / name
        if target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".part")
        for attempt in range(1, attempts + 1):
            log.info("正在下载基础模型 %s", name)
            try:
                digest = hashlib.sha256()
                with urllib.request.urlopen(url, timeout=60) as source, partial.open("wb") as sink:
                    while chunk := source.read(1 << 20):
                        digest.update(chunk)
                        sink.write(chunk)
                if digest.hexdigest() != expected:
                    raise OSError("校验值不一致")
                os.replace(partial, target)
                break
            except OSError as exc:
                log.warning("下载 %s 失败（第 %d 次）：%s", name, attempt, exc)
                if attempt == attempts:
                    raise SystemExit(f"无法下载基础模型 {name}：{exc}") from exc
                time.sleep(3 * attempt)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    ensure(Path(sys.argv[1]))
