# 构建与发布

## 服务端

```sh
# 安装当前代码
sudo bash install.sh
# 构建镜像
docker build -t cloud-rvc ./server
# 修改 requirements.in 后更新 requirements.txt
cd server && uv pip compile requirements.in -o requirements.txt --no-annotate \
  --python-version 3.12 --python-platform x86_64-manylinux_2_28 --torch-backend cu128
```

## Windows 客户端

需要 Rust、Visual Studio C++ 生成工具、CMake 和 Python 3.12。

```sh
python scripts/build_windows.py
```

## 安卓模块

需要 Rust、JDK 17、CMake、Ninja、Python 3.12，以及 Android SDK（`platforms/android-35`、build-tools 和 NDK）。

```sh
rustup target add aarch64-linux-android
export ANDROID_HOME=/path/to/sdk
python scripts/build_android.py
```

构建结果位于 `dist` 目录，文件名包含 `clients/Cargo.toml` 中的版本号。测试版使用 `0.0.4-beta.1` 形式的版本号。

## 测试

测试使用模拟推理，无需显卡。新增界面文字时，需在 `clients/ui/en.js` 中补充英文。

```sh
pip install -e "./server[test]"
cd clients && cargo test --release && cargo build --release
cd ../server && python -m pytest
```

## 发布

修改 `install.sh`、`server/pyproject.toml`、`server/cloud_rvc/__init__.py` 和 `clients/Cargo.toml` 中的版本号，同时推送 `main` 和对应标签（如 `v0.0.1`）。GitHub Actions 会构建镜像和客户端，并创建 Release 草稿。

管理器通过 Release 中的 `update.json` 检查模块更新。发布草稿前，填写版本说明，并将更新内容上传为 `changelog.md`，供管理器显示。

`module.yaml` 是 KernelSU 模块仓库使用的展示信息。模块仓库只收录不可修改的正式版，发布前需在仓库设置中开启 Release immutability。
