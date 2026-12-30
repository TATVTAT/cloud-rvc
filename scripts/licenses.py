"""汇总客户端各组件的许可证，写入 dist/THIRD-PARTY-LICENSES.txt。"""

import json
import subprocess
from pathlib import Path

NAMES = ("license", "licence", "copying", "notice", "unlicense")
SUFFIXES = ("", ".md", ".txt")
LUCIDE = """Copyright (c) Lucide Icons and Contributors

Permission to use, copy, modify, and/or distribute this software for any
purpose with or without fee is hereby granted, provided that the above
copyright notice and this permission notice appear in all copies.

THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES
WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR
ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF
OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE."""

ROOT = Path(__file__).resolve().parents[1]
metadata = json.loads(subprocess.check_output(
    ["cargo", "metadata", "--locked", "--format-version", "1", "--filter-platform", "x86_64-pc-windows-msvc",
     "--filter-platform", "aarch64-linux-android"], cwd=ROOT / "clients"))
used = {node["id"] for node in metadata["resolve"]["nodes"]}
packages = [p for p in metadata["packages"] if p["id"] in used and p["source"]]

texts: dict[str, list[str]] = {LUCIDE: ["Lucide icons (https://lucide.dev)"]}
lines = []
BASECOAT = ROOT / "clients" / "ui" / "vendor" / "LICENSE-basecoat.md"
texts[BASECOAT.read_text("utf-8").strip()] = ["Basecoat (https://basecoatui.com)"]
for p in sorted(packages, key=lambda p: (p["name"], p["version"])):
    title = f"{p['name']} {p['version']}"
    address = p["repository"] or f"https://crates.io/crates/{p['name']}"
    lines.append(f"{title}  |  {p['license'] or 'see text'}  |  {address}")
    for file in sorted(Path(p["manifest_path"]).parent.rglob("*")):
        if file.is_file() and file.name.lower().startswith(NAMES) and file.suffix.lower() in SUFFIXES:
            text = file.read_text("utf-8", "replace").replace("\r\n", "\n").strip()
            owners = texts.setdefault(text, [])
            if title not in owners:
                owners.append(title)

OUT = ROOT / "dist" / "THIRD-PARTY-LICENSES.txt"
OUT.parent.mkdir(exist_ok=True)
with OUT.open("w", encoding="utf-8", newline="\n") as out:
    out.write("cloud-rvc itself is under the GPL-3.0 license. It contains these components;\n"
              "their source code is available at the addresses below.\n\n" + "\n".join(lines) + "\n")
    for text, owners in texts.items():
        out.write(f"\n{'=' * 78}\n{', '.join(owners)}\n{'-' * 78}\n{text}\n")
print(len(packages), "packages,", len(texts), "license texts")
