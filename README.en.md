<div align="center">

<img src="docs/images/logo.png" width="96" alt="cloud-rvc">

# cloud-rvc

Real-time RVC voice conversion on your own server

[![Release](https://img.shields.io/github/v/release/TATVTAT/cloud-rvc?include_prereleases)](https://github.com/TATVTAT/cloud-rvc/releases)
[![CI](https://img.shields.io/github/actions/workflow/status/TATVTAT/cloud-rvc/ci.yml?label=CI)](https://github.com/TATVTAT/cloud-rvc/actions)
[![License](https://img.shields.io/github/license/TATVTAT/cloud-rvc)](LICENSE)

[简体中文](README.md) | English

[Download](https://github.com/TATVTAT/cloud-rvc/releases) · [Server](#server) · [Client](#client) · [Documentation](#documentation)

<img src="docs/images/windows-en.png" height="400" alt="Windows client">
<img src="docs/images/android-en.png" height="400" alt="Android module">

</div>

cloud-rvc runs [RVC](https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI) real-time voice conversion on a server with an NVIDIA GPU. The client captures the microphone, sends the audio to the server and receives the converted voice. Audio is sent over QUIC, or over WebSocket when UDP is not available. If the connection drops or inference fails, the output is silent and never the original voice.

`.pth` and `.index` models are uploaded and switched in the client. Several clients can use one server at the same time, each with its own model and settings.

## Latency

| Setup | Network latency | Protocol latency | Total latency |
|:---:|:---:|:---:|:---:|
| Local RVC | – | – | x ms |
| cloud-rvc<br>(LAN, QUIC) | 1 ms | 60 ms | x + 61 ms |
| cloud-rvc<br>(LAN, WebSocket) | 1 ms | 90 ms | x + 91 ms |
| cloud-rvc<br>(remote, QUIC) | 30 ms | 60 ms | x + 90 ms |
| cloud-rvc<br>(remote, WebSocket) | 30 ms | 90 ms | x + 120 ms |

- Total latency = x + network latency + protocol latency, without sound card latency.
- x: the algorithm latency plus the inference time of local RVC, assuming the same inference time on the server.
- Network latency: the time audio takes to travel from the client to the server and back. It depends on the connection.
- Protocol latency: the time taken to pack, encode, send and buffer the audio, mostly the buffer that prevents dropouts. QUIC does not wait for retransmission after packet loss, so its latency is lower than with WebSocket.
- These are best-case figures with default settings, estimated on a simulated network without packet loss. Actual latency depends on the GPU and the network.
- A shorter sample length lowers the latency and affects the quality.

## Noise reduction

Input and output noise reduction can each use TorchGate, the algorithm of the official RVC GUI, or [DPDFNet](https://github.com/ceva-ip/DPDFNet). Both run on the server and are off by default.

| Noise reduction | Added latency | Quiet | Fan | Keyboard | Other speaker | Noise in pauses |
|:---:|:---:|:---:|:---:|:---:|:---:|:---:|
| Off | – | 95 | 48 | 67 | 66 | -18 dB |
| Input TorchGate | about 50 ms | 84 | 56 | 60 | 64 | -28 dB |
| Input DPDFNet | about 90 ms | 84 | 76 | 80 | 69 | -68 dB |
| Output TorchGate | about 10 ms | 92 | 49 | 67 | 66 | -19 dB |
| Output DPDFNet | about 80 ms | 89 | 47 | 64 | 66 | -30 dB |

- The four middle columns show how closely the content of the converted voice matches the result without noise, out of 100.
- Noise in pauses was measured with the fan, lower is quieter.
- The noise was mixed into the recordings afterwards.

Use DPDFNet for input noise reduction with fan or keyboard noise. Output noise reduction only lowers the noise in pauses and does not improve clarity. DPDFNet weakens breathy voices and whispers, so leave it off in a quiet room.

## Server

Requirements:

- x86_64 Linux: Ubuntu 20.04, Debian 10 or later
- NVIDIA GPU: GTX 16, RTX 20 series or newer, driver 525.60 or later
- Disk space: 9 GB

### Install script

```sh
curl -fsSL https://cdn.jsdelivr.net/gh/TATVTAT/cloud-rvc@main/install.sh | sudo bash
```

Omit `sudo` when installing as root. About 4 GB is downloaded. If the installation is interrupted, run the command again to continue. The password is shown at the end.

```sh
cloud-rvc status            # Show the status
cloud-rvc start             # Start, also stop and restart
cloud-rvc logs -f           # Follow the log
cloud-rvc password          # Show the password, add --reset to generate a new one
cloud-rvc update            # Update
cloud-rvc uninstall         # Uninstall, including the configuration, password and models
```

Messages follow the system language. Set `LANGUAGE=en` to force English.

### Docker

The [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html) is required.

```sh
mkdir cloud-rvc && cd cloud-rvc
curl -O https://raw.githubusercontent.com/TATVTAT/cloud-rvc/main/docker-compose.yml
docker compose up -d
docker compose logs
```

A password is generated on the first start and written to the log.

```sh
# Show the password, add --reset to generate a new one
docker compose exec cloud-rvc password
# Update
docker compose pull && docker compose up -d
# Uninstall, including the password. Delete the models manually
docker compose down -v --rmi all
```

### Configuration

| | Install script | Docker |
|:---:|:---:|:---:|
| File | `/etc/cloud-rvc.conf` | `docker-compose.yml` |
| Apply changes | `cloud-rvc restart` | `docker compose up -d` |
| Models | `/var/lib/cloud-rvc/models` | `models` |

- Port: 8443 by default. See [Sign-in](#sign-in) for the ports to open.
- Password (`PASSWORD`): at least 8 characters, generated when empty.
- Maximum number of clients (`MAX_CLIENTS`): 1–32. When empty it is 4, or lower with less than 5 GB of GPU memory.

## Client

The interface is in Chinese when the system language is Chinese, and in English otherwise.

### Sign-in

| | Password | SSH |
|:---:|:---:|:---:|
| Credentials | Server address, server password | SSH address, port, username, password |
| Required port | TCP 8443 | – |
| Optional port | UDP 8443 for QUIC | UDP 8443 for QUIC |
| Service control | On the server | In the client |
| Deployment | Install script, Docker | Install script |
| Server user | – | root or passwordless sudo |

Opening UDP 8443 is recommended. QUIC has lower latency than WebSocket, and the gap grows with network latency and packet loss.

### Windows

64-bit Windows 10 and 11 are supported. Download `cloud-rvc-v<version>.exe` from [Releases](https://github.com/TATVTAT/cloud-rvc/releases) and run it.

Sign in, upload a model, select the input and output devices, then click "Start audio conversion".

### Android

A KernelSU / APatch module for arm64 devices with Android 13 or later. Zygisk and LSPosed are not required.

1. Download `cloud-rvc-kernelsu-v<version>.zip` from [Releases](https://github.com/TATVTAT/cloud-rvc/releases), install the module and reboot.
2. Open the module page, sign in and upload a model. Older managers cannot select files, in which case only models in the Downloads folder can be uploaded.
3. Select the recording apps, tap "Start audio conversion", then open the call or recorder.
4. With "Ongoing notification" turned on in the settings, conversion, model and pitch can be controlled from the notification while the module is running.
5. When using the speaker, set "Recording mode" to "Voice call" in the performance settings. The system then cancels the echo, and the result depends on the device.

> [!NOTE]
> After conversion stops, the selected apps receive silence. Tap "Quit" to restore the real microphone.

Devices with basic functions tested:

| Device | Model | System | Android version |
|:---:|:---:|:---:|:---:|
| Redmi K40S | 22021211RC | HyperOS 1.0 | 14 |
| OnePlus Ace 7 Pro | PMS110 | ColorOS 17 | 17 |

## Feedback

Report problems in [Issues](https://github.com/TATVTAT/cloud-rvc/issues). For Android, attach the log exported from the settings page. It contains no passwords, but includes the server address, phone model and app names.

## Documentation

- [Building and releasing](docs/build.md) (Chinese)
- [Protocol](docs/protocol.md) (Chinese)

## Acknowledgements

- [Retrieval-based-Voice-Conversion-WebUI](https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI)
- [DPDFNet](https://github.com/ceva-ip/DPDFNet)
- [MicMask](https://github.com/Taocrypt/MicMask)
- [scrcpy](https://github.com/Genymobile/scrcpy)
- [Basecoat](https://github.com/hunvreus/basecoat)

## License

Released under [GPL-3.0](LICENSE). Version 0.0.4 and earlier are under MIT. Do not use it to impersonate others.
