"""构建 Windows 客户端 dist/cloud-rvc-v版本号.exe，所需工具见 docs/build.md。"""

import os
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
cargo = os.environ.get("CARGO_HOME") or Path.home() / ".cargo"
# 去掉程序里的本机路径
flags = f"--remap-path-prefix={cargo}=cargo --remap-path-prefix={ROOT}=cloud-rvc"
subprocess.run(["cargo", "build", "--locked", "--release", "-p", "cloud-rvc", "--target", "x86_64-pc-windows-msvc"],
               cwd=ROOT / "clients", env={**os.environ, "RUSTFLAGS": flags, "CFLAGS": f"/d1trimfile:{cargo}\\"}, check=True)
version = re.search(r'^version = "(.+)"', (ROOT / "clients" / "Cargo.toml").read_text("utf-8"), re.M)[1]
out = ROOT / "dist" / f"cloud-rvc-v{version}.exe"
out.parent.mkdir(exist_ok=True)
shutil.copy2(ROOT / "clients/target/x86_64-pc-windows-msvc/release/cloud-rvc.exe", out)
print(out, out.stat().st_size)
