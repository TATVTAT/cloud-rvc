<div align="center">

<img src="docs/images/logo.png" width="96" alt="cloud-rvc">

# cloud-rvc

自建服务端的 RVC 实时变声

[![Release](https://img.shields.io/github/v/release/TATVTAT/cloud-rvc?include_prereleases)](https://github.com/TATVTAT/cloud-rvc/releases)
[![CI](https://img.shields.io/github/actions/workflow/status/TATVTAT/cloud-rvc/ci.yml?label=CI)](https://github.com/TATVTAT/cloud-rvc/actions)
[![License](https://img.shields.io/github/license/TATVTAT/cloud-rvc)](LICENSE)

<img src="docs/images/windows.png" height="400" alt="Windows 客户端">
<img src="docs/images/android.png" height="400" alt="安卓模块">

</div>

把 [RVC](https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI) 实时变声放到自己的 NVIDIA 显卡服务器上跑，客户端采集麦克风音频发过去，再接收变声后的声音。`.pth` 和 `.index` 模型在客户端上传和切换。断线或出错时输出静音，不会漏出原声。

实测 NVIDIA L4 上 100 ms 音频推理约 16 ms，网络往返 175 ms 时总延迟约 340 ms（不含声卡延迟）。

目前是测试版，一台服务器同一时间只能给一个客户端用。

## 服务端

需要 x86_64 Linux（Ubuntu 20.04、Debian 10 或更新）、GTX 16 / RTX 20 系列或更新的 NVIDIA 显卡、525.60 以上的驱动和 9 GB 硬盘空间。

```sh
curl -fsSL https://cdn.jsdelivr.net/gh/TATVTAT/cloud-rvc@main/install.sh | sudo bash
```

root 用户去掉 `sudo`。约下载 4 GB，中断后重新运行会接着装。装完会显示密码，默认端口 8443（TCP）。

```sh
cloud-rvc status            # 查看状态
cloud-rvc start             # 启动，另有 stop 和 restart
cloud-rvc logs -f           # 查看日志
cloud-rvc password          # 查看密码，加 --reset 重新生成
cloud-rvc update            # 更新
cloud-rvc uninstall         # 卸载，保留密码和模型
```

端口和密码在 `/etc/cloud-rvc.conf` 里改，改完运行 `cloud-rvc restart`。模型放在 `/var/lib/cloud-rvc/models`。

### AutoDL

安装方法相同，每次开机后要运行一次 `cloud-rvc start`。

个人用户的实例不能开放端口，需要在电脑上用 SSH 转发。端口和地址换成控制台里“登录指令”的内容，运行后保持窗口打开，客户端的服务器地址填 `127.0.0.1`：

```sh
ssh -N -L 8443:127.0.0.1:8443 -p 12345 root@connect.example.seetacloud.com
```

### Docker

需要 [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)。

```sh
mkdir cloud-rvc && cd cloud-rvc
curl -O https://raw.githubusercontent.com/TATVTAT/cloud-rvc/main/docker-compose.yml
docker compose up -d
docker compose logs
```

首次启动会生成密码，打印在日志里。

```sh
# 查看密码，加 --reset 重新生成
docker compose exec cloud-rvc password
# 更新
docker compose pull && docker compose up -d
```

端口和密码在 `docker-compose.yml` 里改，改完运行 `docker compose up -d`。模型放在 `models` 文件夹。

## Windows

需要 64 位 Windows 10/11。从 [Releases](https://github.com/TATVTAT/cloud-rvc/releases) 下载 `cloud-rvc.exe`。程序没有签名，SmartScreen 会拦，点“更多信息 → 仍要运行”。

填服务器地址和密码，上传模型，选好输入和输出设备，点“开始音频转换”。

## 安卓

KernelSU / APatch 模块，需要 arm64、Android 13 及以上，不用装 Zygisk 或 LSPosed。

1. 从 [Releases](https://github.com/TATVTAT/cloud-rvc/releases) 下载 `cloud-rvc-kernelsu.zip`，安装后重启。
2. 打开模块页面，填服务器地址和密码。要上传的模型先放到“下载”文件夹。
3. 选择要变声的应用，点“开始音频转换”，再打开通话或录音。

停止后，选中的应用收到的是静音，点“退出”才会恢复真实麦克风。

反馈问题请提 [Issue](https://github.com/TATVTAT/cloud-rvc/issues)，附上设置页导出的日志。日志不含密码，但有服务器地址、手机型号和应用名。

## 文档

- [构建与发布](docs/build.md)
- [通信协议](docs/protocol.md)

## 致谢

- [Retrieval-based-Voice-Conversion-WebUI](https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI)
- [MicMask](https://github.com/Taocrypt/MicMask)
- [scrcpy](https://github.com/Genymobile/scrcpy)
- [Basecoat](https://github.com/hunvreus/basecoat)

## 许可

[MIT](LICENSE)，请勿用于冒充他人。
