# 构建与发布

## 服务端镜像

```sh
docker build -t cloud-rvc ./server
```

国内网络可加上 `--build-arg HF_ENDPOINT=https://hf-mirror.com`。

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

产物在 `dist` 目录。

## 测试

使用模拟推理，不需要显卡。

```sh
pip install -e "./server[test]"
cd clients && cargo test --release && cargo build --release
cd ../server && python -m pytest
```

## 发布

修改 `server/pyproject.toml`、`server/cloud_rvc/__init__.py` 和 `clients/Cargo.toml` 中的版本号，推送对应标签（如 `v0.0.1`）。GitHub Actions 会构建镜像和客户端，并创建 Release 草稿。
