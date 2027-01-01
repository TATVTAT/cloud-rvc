<div align="center">

<img src="docs/images/logo.png" width="96" alt="cloud-rvc">

# cloud-rvc

自建服务端的 RVC 实时变声

[![Release](https://img.shields.io/github/v/release/TATVTAT/cloud-rvc?include_prereleases)](https://github.com/TATVTAT/cloud-rvc/releases)
[![CI](https://img.shields.io/github/actions/workflow/status/TATVTAT/cloud-rvc/ci.yml?label=CI)](https://github.com/TATVTAT/cloud-rvc/actions)
[![License](https://img.shields.io/github/license/TATVTAT/cloud-rvc)](LICENSE)

简体中文 | [English](README.en.md)

[下载](https://github.com/TATVTAT/cloud-rvc/releases) · [部署服务端](#部署服务端) · [使用客户端](#使用客户端) · [文档](#文档)

<img src="docs/images/windows.png" height="400" alt="Windows 客户端">
<img src="docs/images/android.png" height="400" alt="安卓模块">

</div>

cloud-rvc 在自备的 NVIDIA 显卡服务器上运行 [RVC](https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI) 实时变声。客户端采集麦克风音频并发送至服务端，再接收变声后的音频。音频优先使用 QUIC 传输，UDP 不可用时改用 WebSocket。连接中断或推理出错时输出静音，不输出原声。

`.pth` 和 `.index` 模型通过客户端上传和切换。多个客户端可同时使用同一台服务器，模型和参数各自独立。

## 延迟

| 运行方式 | 网络延迟 | 协议延迟 | 总延迟 |
|:---:|:---:|:---:|:---:|
| 本地 RVC | – | – | x ms |
| cloud-rvc<br>（局域网，QUIC） | 1 ms | 60 ms | x + 61 ms |
| cloud-rvc<br>（局域网，WebSocket） | 1 ms | 90 ms | x + 91 ms |
| cloud-rvc<br>（远程，QUIC） | 30 ms | 60 ms | x + 90 ms |
| cloud-rvc<br>（远程，WebSocket） | 30 ms | 90 ms | x + 120 ms |

- 总延迟 = x + 网络延迟 + 协议延迟，不含声卡延迟。
- x：本地 RVC 的算法延迟与推理时间之和，假设本地与服务端的推理时间相同。
- 网络延迟：音频在客户端与服务端之间往返的时间，取决于网络线路。
- 协议延迟：音频打包、编解码、收发和播放缓冲所需的时间，以防止断音的缓冲为主。QUIC 丢包时不等待重传，延迟低于 WebSocket。
- 以上为默认设置下的最佳值，按无丢包的模拟网络估算，实际延迟因显卡和网络而异。
- 减小“采样长度”可降低延迟，但会影响音质。

## 降噪

输入降噪和输出降噪可分别选择 TorchGate（RVC 官方界面使用的算法）或 [DPDFNet](https://github.com/ceva-ip/DPDFNet)，默认关闭，在服务端运行。

| 降噪 | 增加延迟 | 安静 | 风扇声 | 键盘声 | 旁人说话 | 停顿噪声 |
|:---:|:---:|:---:|:---:|:---:|:---:|:---:|
| 关闭 | – | 95 | 48 | 67 | 66 | -18 dB |
| 输入 TorchGate | 约 50 ms | 84 | 56 | 60 | 64 | -28 dB |
| 输入 DPDFNet | 约 90 ms | 84 | 76 | 80 | 69 | -68 dB |
| 输出 TorchGate | 约 10 ms | 92 | 49 | 67 | 66 | -19 dB |
| 输出 DPDFNet | 约 80 ms | 89 | 47 | 64 | 66 | -30 dB |

- 中间四列为变声结果与无噪声时的内容相似度，满分 100。
- 停顿噪声在风扇声下测得，数值越低越安静。
- 测试所用的噪声为后期混入。

有风扇声或键盘声时，建议输入降噪使用 DPDFNet。输出降噪只降低停顿处的噪声，不提高清晰度。DPDFNet 会减弱气声和耳语，环境安静时建议关闭。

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
|:---:|:---:|:---:|
| 配置文件 | `/etc/cloud-rvc.conf` | `docker-compose.yml` |
| 应用修改 | `cloud-rvc restart` | `docker compose up -d` |
| 模型目录 | `/var/lib/cloud-rvc/models` | `models` |

- 端口：默认 8443，放行要求见[登录方式](#登录方式)。
- 密码（`PASSWORD`）：至少 8 位，留空时自动生成。
- 人数上限（`MAX_CLIENTS`）：1–32，留空时为 4，显存不足 5 GB 时自动降低。

## 使用客户端

### 登录方式

| | 密码登录 | SSH 登录 |
|:---:|:---:|:---:|
| 登录信息 | 服务器地址、服务端密码 | SSH 地址、端口、用户名、密码 |
| 必须开放的端口 | TCP 8443 | – |
| 可选开放的端口 | UDP 8443，用于 QUIC | UDP 8443，用于 QUIC |
| 启动、重启和停止服务 | 在服务器上操作 | 在客户端操作 |
| 服务端部署方式 | 安装脚本、Docker | 安装脚本 |
| 服务器用户权限 | – | root 或免密 sudo |

建议开放 UDP 8443：QUIC 的延迟低于 WebSocket，网络延迟较高或丢包时差距更大。

### Windows

支持 64 位 Windows 10/11。从 [Releases](https://github.com/TATVTAT/cloud-rvc/releases) 下载 `cloud-rvc-v版本号.exe` 并运行。

登录后上传模型，选择输入和输出设备，然后点击“开始音频转换”。

### 安卓

KernelSU / APatch 模块，支持 Android 13 及以上版本的 arm64 设备，不依赖 Zygisk 或 LSPosed。

1. 从 [Releases](https://github.com/TATVTAT/cloud-rvc/releases) 下载 `cloud-rvc-kernelsu-v版本号.zip`，安装模块后重启设备。
2. 打开模块界面，登录后上传模型。管理器版本较旧、不支持选择文件时，仅可上传“下载”文件夹中的模型。
3. 选择录音应用，点击“开始音频转换”，然后再打开通话或录音。
4. 在设置中打开“常驻通知”后，运行期间可在通知栏开始和停止、切换模型和调节音调。
5. 外放时，将性能设置中的“录音方式”改为“通话录音”，由系统消除回声，效果取决于设备。

> [!NOTE]
> 停止转换后，所选应用将收到静音；点击“退出”后恢复真实麦克风。

已测试基本功能的设备：

| 设备 | 型号 | 系统 | Android 版本 |
|:---:|:---:|:---:|:---:|
| Redmi K40S | 22021211RC | HyperOS 1.0 | 14 |
| OnePlus Ace 7 Pro | PMS110 | ColorOS 17 | 17 |

## 反馈

问题请提交至 [Issues](https://github.com/TATVTAT/cloud-rvc/issues)。安卓端请附上在设置页导出的日志，日志不包含密码，但包含服务器地址、手机型号和应用名称。

## 文档

- [构建与发布](docs/build.md)
- [通信协议](docs/protocol.md)

## 致谢

- [Retrieval-based-Voice-Conversion-WebUI](https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI)
- [DPDFNet](https://github.com/ceva-ip/DPDFNet)
- [MicMask](https://github.com/Taocrypt/MicMask)
- [scrcpy](https://github.com/Genymobile/scrcpy)
- [Basecoat](https://github.com/hunvreus/basecoat)

## 许可

本项目基于 [GPL-3.0](LICENSE) 许可证发布，0.0.4 及更早版本为 MIT。请勿用于冒充他人。
