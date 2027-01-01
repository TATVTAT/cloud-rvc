"""构建安卓模块 dist/cloud-rvc-kernelsu-v版本号.zip，所需工具见 docs/build.md。"""

import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ANDROID = ROOT / "clients" / "android"
API = 33
WINDOWS = sys.platform == "win32"


def newest(folder: Path) -> Path:
    found = [p for p in folder.iterdir() if re.fullmatch(r"[\d.]+", p.name)]
    return max(found, key=lambda p: [int(n) for n in p.name.split(".")])


def main():
    sdk = Path(os.environ.get("ANDROID_HOME") or "C:/Android/Sdk")
    ndk = newest(sdk / "ndk")
    jar = sdk / "platforms" / "android-35" / "android.jar"
    d8 = newest(sdk / "build-tools") / "lib" / "d8.jar"
    host = {"win32": "windows", "darwin": "darwin"}.get(sys.platform, "linux")
    tools = ndk / "toolchains" / "llvm" / "prebuilt" / f"{host}-x86_64" / "bin"
    exe = ".exe" if WINDOWS else ""
    version = re.search(r'^version = "(.+)"', (ROOT / "clients" / "Cargo.toml").read_text("utf-8"), re.M)[1]

    cargo = os.environ.get("CARGO_HOME") or Path.home() / ".cargo"
    env = {
        **os.environ,
        "ANDROID_NDK": str(ndk), "ANDROID_NDK_HOME": str(ndk), "ANDROID_NDK_ROOT": str(ndk),
        "CC_aarch64_linux_android": str(tools / f"clang{exe}"),
        "CFLAGS_aarch64_linux_android": f"--target=aarch64-linux-android{API}"
            f" -ffile-prefix-map={cargo}=cargo -ffile-prefix-map={Path(cargo).as_posix()}=cargo",
        "AR_aarch64_linux_android": str(tools / f"llvm-ar{exe}"),
        "CARGO_TARGET_AARCH64_LINUX_ANDROID_LINKER": str(tools / f"clang{exe}"),
        # 兼容使用 16 KB 内存页的手机
        "CARGO_TARGET_AARCH64_LINUX_ANDROID_RUSTFLAGS":
            f"-Clink-arg=--target=aarch64-linux-android{API} -Clink-arg=-Wl,-z,max-page-size=16384 -Cstrip=symbols"
            # 去掉程序里的本机路径
            f" --remap-path-prefix={cargo}=cargo --remap-path-prefix={ROOT}=cloud-rvc",
        "CMAKE_GENERATOR": "Ninja",
    }
    subprocess.run(["cargo", "build", "--locked", "--release", "--target", "aarch64-linux-android", "-p", "cloud-rvcd"],
                   cwd=ROOT / "clients", env=env, check=True)

    with tempfile.TemporaryDirectory() as temp:
        classes, dex = Path(temp, "classes"), Path(temp, "bridge.jar")
        subprocess.run(["javac", "--release", "17", "-Xlint:-options", "-nowarn", "-encoding", "UTF-8", "-cp", str(jar),
                        "-d", str(classes), *map(str, ANDROID.glob("java/**/*.java"))], check=True)
        subprocess.run(["java", "-cp", str(d8), "com.android.tools.r8.D8", "--release", "--min-api", str(API),
                        "--lib", str(jar), "--output", str(dex), *map(str, classes.glob("**/*.class"))], check=True)

        out = ROOT / "dist" / f"cloud-rvc-kernelsu-v{version}.zip"
        out.parent.mkdir(exist_ok=True)
        code = sum(int(n) * m for n, m in zip(version.split("-")[0].split("."), (10000, 100, 1)))
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for file in sorted((ANDROID / "module").rglob("*")):
                if file.is_file():
                    data = file.read_bytes().replace(b"\r\n", b"\n")
                    if file.name == "module.prop":
                        data = data.replace(b"@VERSION@", version.encode()).replace(b"@CODE@", str(code).encode())
                    z.writestr(file.relative_to(ANDROID / "module").as_posix(), data)
            for file in sorted((ROOT / "clients" / "ui").rglob("*")):
                if file.is_file():
                    z.write(file, "webroot/" + file.relative_to(ROOT / "clients" / "ui").as_posix())
            z.write(ROOT / "docs" / "images" / "logo.png", "icon.png")
            z.write(dex, "bridge.jar")
            z.write(ROOT / "clients/target/aarch64-linux-android/release/cloud-rvcd", "bin/cloud-rvcd")
            z.write(ROOT / "LICENSE", "LICENSE")
            licenses = ROOT / "dist" / "THIRD-PARTY-LICENSES.txt"
            if licenses.exists():
                z.write(licenses, licenses.name)
    print(out, out.stat().st_size)

    # 随 Release 发布，供管理器检查更新
    release = f"https://github.com/TATVTAT/cloud-rvc/releases/download/v{version}"
    update = {"version": version, "versionCode": code, "zipUrl": f"{release}/{out.name}", "changelog": f"{release}/changelog.md"}
    (out.parent / "update.json").write_text(json.dumps(update, indent=2) + "\n", "utf-8")


if __name__ == "__main__":
    main()
