#!/bin/bash
# 安装或更新 cloud-rvc 服务端。中断后重新运行可继续安装，不影响密码和模型。
set -euo pipefail

VERSION=0.1.3
REPO=TATVTAT/cloud-rvc
PYTHON=cpython-3.12.16%2B20261211-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz
PYTHON_SHA256=cd332a11067f6b347839bc5f88a350b0bc00437a1e1db7629d66e03a7d4fba56
TORCH="torch-2.7.1%2Bcu128-cp312-cp312-manylinux_2_28_x86_64.whl"

LIB=/usr/local/lib/cloud-rvc
TMP=$LIB/tmp
CONF=/etc/cloud-rvc.conf
COMMAND=/usr/local/bin/cloud-rvc
UNIT=/etc/systemd/system/cloud-rvc.service
abandon=""

# 系统语言是中文时显示中文。服务器的语言常保持默认的英文，这时再看是否为东八区
language=${LANGUAGE:-${LC_ALL:-${LC_MESSAGES:-${LANG:-}}}}
case "$language" in
  zh*) LANGUAGE=zh ;;
  "" | C | C.* | POSIX | en_US*) [ "$(date +%z)" = +0800 ] && LANGUAGE=zh || LANGUAGE=en ;;
  *) LANGUAGE=en ;;
esac
export LANGUAGE

# 以下各函数的参数依次为中文和英文
say() { if [ "$LANGUAGE" = zh ]; then echo "$1"; else echo "$2"; fi; }
step() { printf '\n==> %s\n' "$(say "$@")"; }
die() { printf '\n%s\n' "$(say "错误：$1" "Error: $2")" >&2; exit 1; }
# 测试版（如 1.0.0-beta.1）低于正式版
at_least() { [ "$(printf '%s\n' "$1" "$2" | tr - '~' | sort -V | head -n 1)" = "$(tr - '~' <<< "$2")" ]; }
free_space() { df -Pk "$LIB" | awk 'NR == 2 { print int($4 / 1048576) }'; }

# 客户端可填写的地址，每行一个：外网地址在前，查不到时省略
addresses() {
  local port=$1 inner="" public="" outer="" url
  read -r inner public < <("$LIB/current/env/bin/python3" -c '
import ipaddress, socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.connect(("1.1.1.1", 53))  # 仅用于选择网卡，不发送数据
ip = s.getsockname()[0]
print(ip, ipaddress.ip_address(ip).is_global)' 2> /dev/null) || true
  if [ "$public" = True ]; then
    echo "$inner:$port"
    return
  fi
  for url in https://api.ipify.org https://ip.3322.net; do
    outer=$(curl -4fsS --noproxy '*' -m 4 "$url" 2> /dev/null | tr -d '[:space:]') || true
    [[ ! $outer =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || { echo "$outer:$port"; break; }
  done
  [ -z "$inner" ] || echo "$inner:$port$(say "（局域网）" " (LAN)")"
}

check_system() {
  [ "$(id -u)" = 0 ] || die "需要 root 权限，请改用 sudo bash 运行" "Root required, run it with sudo bash"
  [ "$(uname -s) $(uname -m)" = "Linux x86_64" ] || die "仅支持 x86_64 架构的 Linux" "Only x86_64 Linux is supported"
  at_least "$(getconf GNU_LIBC_VERSION 2>/dev/null | cut -d ' ' -f 2)" 2.28 ||
    die "系统版本过低，需要 Ubuntu 20.04、Debian 10 或更高版本" "The system is too old, Ubuntu 20.04, Debian 10 or later is required"
  local tool
  for tool in curl tar flock setpriv setsid useradd; do
    command -v "$tool" > /dev/null || die "缺少 $tool 命令，请先安装" "$tool is missing, install it first"
  done
}

check_gpu() {
  local driver gpu
  driver=$(nvidia-smi --query-gpu=driver_version --format=csv,noheader 2>/dev/null | sed -n 1p) || driver=""
  [ -n "$driver" ] || die "未检测到 NVIDIA 显卡，请安装驱动，并确认 nvidia-smi 可以正常运行" \
    "No NVIDIA GPU detected, install the driver and make sure nvidia-smi works"
  at_least "$driver" 525.60 || die "NVIDIA 驱动版本 $driver 过低，请更新到 525.60 或更高版本" \
    "NVIDIA driver $driver is too old, update it to 525.60 or later"
  gpu=$(nvidia-smi --query-gpu=name,compute_cap --format=csv,noheader | sed -n 1p)
  at_least "${gpu##*, }" 7.5 || die "不支持 ${gpu%,*}，需要 GTX 16、RTX 20 系列或更新的显卡" \
    "${gpu%,*} is not supported, a GTX 16, RTX 20 or newer GPU is required"
}

# 依次尝试多个地址，逐轮放宽对速度的要求。sha256 留空时不校验
fetch() {
  local target=$1 sha256=$2 round url
  shift 2
  for round in 1 2 3 4; do
    for url in "$@"; do
      if curl -fsSL --connect-timeout 10 --speed-limit "$((100000 / round / round))" --speed-time 15 -o "$target" "$url"; then
        [ -n "$sha256" ] || return 0
        ! echo "$sha256  $target" | sha256sum -c --quiet > /dev/null 2>&1 || return 0
      fi
    done
    sleep "$((round * 3))"
  done
  die "下载失败，请检查网络：$url" "Download failed, check the network: $url"
}

speed() {
  curl -sL -r 0-99999999 -m 3 -o /dev/null -w '%{speed_download}' "$1" 2> /dev/null | cut -d . -f 1 || true
}

# 官方源和国内镜像各测速 3 秒，优先使用较快的。继续安装时沿用上次的选择，以便复用已下载的包
choose_sources() {
  local official mirror
  if [ ! -s "$TMP/sources" ]; then
    official=$(speed "https://download.pytorch.org/whl/cu128/$TORCH")
    mirror=$(speed "https://mirrors.nju.edu.cn/pytorch/whl/cu128/$TORCH")
    if [ "${mirror:-0}" -gt "${official:-0}" ]; then
      echo mirror official > "$TMP/sources"
    else
      echo official mirror > "$TMP/sources"
    fi
  fi
  read -ra sources < "$TMP/sources"
}

use_official() {
  python_url=https://github.com/astral-sh/python-build-standalone/releases/download/20261211/$PYTHON
  export UV_DEFAULT_INDEX=https://pypi.org/simple UV_TORCH_BACKEND=cu128
  unset UV_FIND_LINKS
}

use_mirror() {
  local torch=https://mirrors.nju.edu.cn/pytorch/whl/cu128
  python_url=https://registry.npmmirror.com/-/binary/python-build-standalone/20261211/$PYTHON
  export UV_DEFAULT_INDEX=https://mirrors.huaweicloud.com/repository/pypi/simple
  export UV_FIND_LINKS=$torch/torch/,$torch/torchaudio/
  unset UV_TORCH_BACKEND
}

# 独立的 Python，不影响系统和 conda
unpack_python() {
  local source urls=()
  if [ ! -f "$TMP/python.tar.gz" ]; then
    for source in "${sources[@]}"; do
      "use_$source"
      urls+=("$python_url")
    done
    fetch "$TMP/python.part" "$PYTHON_SHA256" "${urls[@]}"
    mv "$TMP/python.part" "$TMP/python.tar.gz"
  fi
  rm -rf "$1"
  mkdir -p "$1"
  tar -xzf "$TMP/python.tar.gz" -C "$1" --strip-components=1
}

# fetch.py 只输出中文，且内容改变后需重新下载 RVC，因此在这里转换
translated() {
  if [ "$LANGUAGE" = zh ]; then
    cat
  else
    sed -u 's/^下载失败，请检查网络。/Download failed, check the network. /; s/^下载 /Downloading /
      s/：校验值不一致/: checksum mismatch/; s/：无法读取 \(.*\) 的文件列表/: failed to list \1/'
  fi
}

install_server() {
  local source python ref=v$VERSION
  server=$LIB/server-$VERSION
  source=${BASH_SOURCE[0]:-}
  # 在仓库中运行时安装本地的代码
  if [[ $source == *install.sh ]] && source=$(dirname "$source")/server && [ -f "$source/pyproject.toml" ]; then
    rm -rf "$server"
    cp -R "$source" "$server"
  elif [ ! -f "$server/.ready" ]; then
    step "下载 cloud-rvc $VERSION" "Downloading cloud-rvc $VERSION"
    python=$LIB/current/env/bin/python3
    if [ ! -x "$python" ]; then
      python=$TMP/python/bin/python3
      choose_sources
      unpack_python "$TMP/python"
    fi
    fetch "$TMP/fetch.py" "" "https://cdn.jsdelivr.net/gh/$REPO@$ref/server/fetch.py" \
      "https://raw.githubusercontent.com/$REPO/$ref/server/fetch.py"
    "$python" "$TMP/fetch.py" server "$REPO" "$ref" "$server" 2>&1 | translated
  fi
}

install_env() {
  local space source
  env=$LIB/env-$(cat "$server/requirements.txt" <(echo "$PYTHON_SHA256") | sha256sum | cut -c 1-12)
  if ! { [ -f "$env/.ready" ] && HOME=$TMP "$env/bin/python3" -c 'import aiohttp, av, faiss, torch, transformers'; } 2> /dev/null; then
    step "安装 Python 和依赖，约 4 GB" "Installing Python and dependencies, about 4 GB"
    space=$(free_space)
    [ -d "$TMP/cache" ] || [ "$space" -ge 9 ] ||
      die "磁盘空间不足，$LIB 所在磁盘需要 9 GB 可用空间，当前为 $space GB" \
        "Not enough disk space, $LIB needs 9 GB, $space GB available"
    [ -n "${sources:-}" ] || choose_sources
    unpack_python "$env"
    for source in "${sources[@]}"; do
      "use_$source"
      ! install_packages || break
    done
    if [ ! -f "$env/.ready" ]; then
      [ "$(free_space)" -ge 1 ] || die "磁盘空间不足，请清理 $LIB 所在磁盘" "Not enough disk space for $LIB"
      die "依赖下载失败，请检查网络" "Failed to download the dependencies, check the network"
    fi
  fi
  ln -sfn "$env" "$server/env"
}

install_packages() {
  export UV_NO_CONFIG=1 UV_HTTP_RETRIES=10 UV_CACHE_DIR=$TMP/cache
  { [ -x "$TMP/uv/bin/uv" ] ||
    "$env/bin/python3" -m pip install --quiet --isolated --no-cache-dir --root-user-action ignore \
      --index-url "$UV_DEFAULT_INDEX" --target "$TMP/uv" uv==0.14.0; } &&
    "$TMP/uv/bin/uv" pip install --no-deps --compile-bytecode --python "$env/bin/python3" \
      -r "$server/requirements.txt" &&
    touch "$env/.ready"
}

install_rvc() {
  rvc=$LIB/rvc-$(sha256sum "$server/fetch.py" | cut -c 1-12)
  [ -f "$rvc/assets/hubert_base/pytorch_model.bin" ] || step "下载 RVC 和基础模型，约 200 MB" "Downloading RVC and the base models, about 200 MB"
  "$server/env/bin/python3" "$server/fetch.py" rvc "$rvc" 2>&1 | translated
  "$server/env/bin/python3" -m compileall -q "$rvc" "$server/cloud_rvc" || true
  ln -sfn "$rvc" "$server/rvc"
  touch "$server/.ready"
}

check_cuda() {
  local error
  error=$(HOME=$TMP "$server/env/bin/python3" -c 'import torch; torch.zeros(1, device="cuda")' 2>&1 | tail -n 1) ||
    die "显卡无法使用，请更新 NVIDIA 驱动。$error" "The GPU is not usable, update the NVIDIA driver. $error"
}

configure() {
  local group
  getent group cloud-rvc > /dev/null || groupadd --system cloud-rvc
  id cloud-rvc > /dev/null 2>&1 ||
    useradd --system --gid cloud-rvc --no-create-home --home-dir /var/lib/cloud-rvc --shell /usr/sbin/nologin cloud-rvc
  for group in video render; do
    ! getent group "$group" > /dev/null || usermod --append --groups "$group" cloud-rvc
  done
  if [ ! -f "$CONF" ]; then
    (umask 077; cat > "$CONF") << EOF
# $(say "修改后运行 cloud-rvc restart" "Run cloud-rvc restart to apply changes")
PORT=8443
# $(say "至少 8 位，留空自动生成" "At least 8 characters, leave empty to generate one")
PASSWORD=
# $(say "同时使用的人数上限，留空自动" "Maximum number of clients, leave empty for automatic")
MAX_CLIENTS=
EOF
  fi
  [ -d /run/systemd/system ] || return 0
  cat > "$UNIT" << EOF
[Unit]
Description=cloud-rvc
After=network.target

[Service]
ExecStart=$COMMAND serve
Restart=always
RestartSec=3
KillMode=mixed

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable --quiet cloud-rvc
}

use() {
  ln -sfn "$1" "$LIB/current"
  install -m 755 "$1/cloud-rvc.sh" "$COMMAND"
  # 关闭安装锁的描述符，避免后台服务持续占用
  "$COMMAND" restart 9>&-
}

main() {
  umask 022
  unset PYTHONHOME PYTHONPATH LD_LIBRARY_PATH
  export PYTHONNOUSERSITE=1 PYTHONUTF8=1
  check_system
  check_gpu
  mkdir -p "$TMP"
  exec 9> "$LIB/.lock"
  flock -n 9 || die "另一个安装程序正在运行" "Another installer is running"
  local server env rvc previous
  previous=$(readlink "$LIB/current" || true)
  [ -n "$previous" ] || abandon=$(say "放弃安装时请删除 $LIB" " To give up, delete $LIB")
  [ -z "$previous" ] || at_least "$VERSION" "${previous##*/server-}" ||
    die "已安装更高版本 ${previous##*/server-}，不能安装 $VERSION" \
      "A newer version ${previous##*/server-} is installed, cannot install $VERSION"
  trap '[ $? = 0 ] || say "安装未完成，处理后重新运行可继续安装。$abandon" "Not finished. Fix the problem and run it again to continue.$abandon" >&2' EXIT

  # 临时文件不写入 /tmp 和用户目录
  export TMPDIR=$TMP
  install_server
  install_env
  install_rvc
  check_cuda
  configure
  unset TMPDIR
  rm -rf "$TMP"
  trap - EXIT

  step "启动服务" "Starting the service"
  if ! use "$server"; then
    if [ -n "$previous" ] && [ "$previous" != "$server" ]; then
      use "$previous" && die "$VERSION 启动失败，已恢复到 ${previous##*/server-}" "$VERSION failed to start, went back to ${previous##*/server-}"
    fi
    die "已安装，但服务启动失败。请根据以上信息处理，再运行 cloud-rvc start" \
      "Installed, but the service failed to start. Fix the problem above, then run cloud-rvc start"
  fi

  # 只保留当前版本使用的文件
  local dir
  for dir in "$LIB"/server-* "$LIB"/env-* "$LIB"/rvc-*; do
    case "$dir" in
      "$server" | "$env" | "$rvc") ;;
      *) rm -rf "$dir" ;;
    esac
  done

  # AutoDL 的实例没有公网 IP
  if [ -d /root/autodl-tmp ]; then
    say "
安装完成。AutoDL 实例没有公网 IP，请在客户端使用 SSH 登录：
  地址  粘贴控制台中的登录指令
  密码  控制台中的登录密码

管理命令见 cloud-rvc help" "
Installed. AutoDL instances have no public IP. Sign in over SSH in the client:
  Address   paste the login command from the console
  Password  the login password from the console

Run cloud-rvc help for the commands"
    return
  fi

  local port password address
  port=$("$COMMAND" port)
  password=$("$COMMAND" password)
  address=$(addresses "$port")
  address=${address:-$(say "服务器地址" "server address"):$port}
  say "
安装完成。在客户端填写：
  地址  ${address//$'\n'/$'\n        '}
  密码  $password
服务器无法开放端口时，请使用 SSH 登录。

管理命令见 cloud-rvc help" "
Installed. Enter in the client:
  Address   ${address//$'\n'/$'\n            '}
  Password  $password
If the port cannot be opened, sign in over SSH.

Run cloud-rvc help for the commands"
}

main "$@"
