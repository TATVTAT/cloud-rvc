<div align="center">

<img src="docs/images/logo.png" width="96" alt="cloud-rvc">

# cloud-rvc

自建服务端的 RVC 实时变声

[![Release](https://img.shields.io/github/v/release/TATVTAT/cloud-rvc?include_prereleases)](https://github.com/TATVTAT/cloud-rvc/releases)
[![CI](https://img.shields.io/github/actions/workflow/status/TATVTAT/cloud-rvc/ci.yml?label=CI)](https://github.com/TATVTAT/cloud-rvc/actions)
[![License](https://img.shields.io/github/license/TATVTAT/cloud-rvc)](LICENSE)

[下载](https://github.com/TATVTAT/cloud-rvc/releases) · [部署服务端](#部署服务端) · [使用客户端](#使用客户端) · [文档](#文档)

<img src="docs/images/windows.png" height="400" alt="Windows 客户端">
<img src="docs/images/android.png" height="400" alt="安卓模块">

</div>

cloud-rvc 在自备的 NVIDIA 显卡服务器上运行 [RVC](https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI) 实时变声。客户端采集麦克风音频并发送至服务端，再接收变声后的音频。音频优先使用 QUIC 传输，UDP 不可用时改用 WebSocket。连接中断或推理出错时输出静音，不输出原声。

`.pth` 和 `.index` 模型通过客户端上传和切换。多个客户端可同时使用同一台服务器，模型和参数各自独立。

## 延迟

| 环境 | 网络往返时延 | 总延迟 |
|---|---|---|
| RVC 官方实时界面（本地） | – | 约 310 ms |
| cloud-rvc（局域网） | 1 ms | 约 400 ms |
| cloud-rvc（国内网络） | 30 ms | 约 435 ms |

均为默认设置，不含声卡延迟。官方数值按算法延迟公式计算，不含推理时间；cloud-rvc 在 NVIDIA L4 上测得，30 ms 为模拟网络。减小“采样长度”可降低延迟，但会影响音质。

## 部署服务端

环境要求：

- x86_64 Linux：Ubuntu 20.04、Debian 10 或更高版本
- NVIDIA 显卡：GTX 16、RTX 20 系列或更新型号，驱动版本 525.60 或更高
- 磁盘空间：9 GB

### 安装脚本

```sh
curl -fsSL https://cdn.jsdelivr.net/gh/TATVTAT/cloud-rvc@main/install.sh | sudo bash
```

以 root 用户安装时省略 `sudo`。安装过程约下载 4 GB，中断后重新运行可继续安装。安装完成后显示登录密码。

```sh
cloud-rvc status            # 查看状态
cloud-rvc start             # 启动，停止和重启为 stop、restart
cloud-rvc logs -f           # 查看日志
cloud-rvc password          # 查看密码，添加 --reset 重新生成
cloud-rvc update            # 更新
cloud-rvc uninstall         # 卸载，同时删除配置、密码和模型
```

### AutoDL

使用安装脚本部署。个人用户的实例不支持开放端口，需在客户端选择“SSH 登录”，将控制台中的登录指令粘贴到地址框，并填写密码。实例每次开机后，在客户端点击“启动服务”，或运行 `cloud-rvc start`。

### Docker

需安装 [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)。

```sh
mkdir cloud-rvc && cd cloud-rvc
curl -O https://raw.githubusercontent.com/TATVTAT/cloud-rvc/main/docker-compose.yml
docker compose up -d
docker compose logs
```

首次启动时自动生成密码，并输出至日志。

```sh
# 查看密码，添加 --reset 重新生成
docker compose exec cloud-rvc password
# 更新
docker compose pull && docker compose up -d
# 卸载，同时删除密码，模型需手动删除
docker compose down -v --rmi all
```

### 配置

| | 安装脚本 | Docker |
|---|---|---|
| 配置文件 | `/etc/cloud-rvc.conf` | `docker-compose.yml` |
| 应用修改 | `cloud-rvc restart` | `docker compose up -d` |
| 模型目录 | `/var/lib/cloud-rvc/models` | `models` |

- 端口：默认 8443。使用密码登录时需放行 TCP；UDP 用于 QUIC，可减少丢包时的延迟。
- 密码（`PASSWORD`）：至少 8 位，留空时自动生成。
- 人数上限（`MAX_CLIENTS`）：1–32，留空时为 4，显存不足 5 GB 时自动降低。

## 使用客户端

客户端支持两种登录方式：

- 密码登录：填写服务器地址和服务端密码，服务端口应允许外部访问。
- SSH 登录：填写服务器的 SSH 地址、端口、用户名和密码，无需开放端口，并可在客户端启动、重启和停止服务。仅适用于通过安装脚本部署的服务端，用户应为 root 或具有免密 sudo 权限。

### Windows

支持 64 位 Windows 10/11。从 [Releases](https://github.com/TATVTAT/cloud-rvc/releases) 下载 `cloud-rvc-v版本号.exe` 并运行。

登录后上传模型，选择输入和输出设备，然后点击“开始音频转换”。

### 安卓

KernelSU / APatch 模块，支持 Android 13 及以上版本的 arm64 设备，不依赖 Zygisk 或 LSPosed。

1. 从 [Releases](https://github.com/TATVTAT/cloud-rvc/releases) 下载 `cloud-rvc-kernelsu-v版本号.zip`，安装模块后重启设备。
2. 打开模块界面，登录后上传模型。管理器版本较旧、不支持选择文件时，仅可上传“下载”文件夹中的模型。
3. 选择录音应用，点击“开始音频转换”，然后再打开通话或录音。
4. 在设置中打开“常驻通知”后，运行期间可在通知栏开始和停止、切换模型和调节音调。

> [!NOTE]
> 停止转换后，所选应用将收到静音；点击“退出”后恢复真实麦克风。

已测试基本功能的设备：

| 设备 | 型号 | 系统 | Android 版本 |
|---|---|---|---|
| Redmi K40S | 22021211RC | HyperOS 1.0 | 14 |
| OnePlus Ace 7 Pro | PMS110 | ColorOS 17 | 17 |

## 反馈

问题请提交至 [Issues](https://github.com/TATVTAT/cloud-rvc/issues)。安卓端请附上在设置页导出的日志，日志不包含密码，但包含服务器地址、手机型号和应用名称。

## 文档

- [构建与发布](docs/build.md)
- [通信协议](docs/protocol.md)

## 致谢

- [Retrieval-based-Voice-Conversion-WebUI](https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI)
- [MicMask](https://github.com/Taocrypt/MicMask)
- [scrcpy](https://github.com/Genymobile/scrcpy)
- [Basecoat](https://github.com/hunvreus/basecoat)

## 许可

本项目基于 [GPL-3.0](LICENSE) 许可证发布，0.0.4 及更早版本为 MIT。请勿用于冒充他人。
