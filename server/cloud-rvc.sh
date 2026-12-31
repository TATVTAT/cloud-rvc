#!/bin/bash
# cloud-rvc 管理命令，由 install.sh 安装。服务由 systemd 管理，没有 systemd 时（如容器内）由本脚本在后台运行。
set -euo pipefail

COMMAND=/usr/local/bin/cloud-rvc
LIB=/usr/local/lib/cloud-rvc
DATA=/var/lib/cloud-rvc
CONF=/etc/cloud-rvc.conf
UNIT=/etc/systemd/system/cloud-rvc.service
LOG=/var/log/cloud-rvc.log
LOCK=/run/cloud-rvc.lock
PID=/run/cloud-rvc.pid

# 系统语言是中文时显示中文。服务器的语言常保持默认的英文，这时再看是否为东八区
language=${LANGUAGE:-${LC_ALL:-${LC_MESSAGES:-${LANG:-}}}}
case "$language" in
  zh*) LANGUAGE=zh ;;
  "" | C | C.* | POSIX | en_US*) [ "$(date +%z)" = +0800 ] && LANGUAGE=zh || LANGUAGE=en ;;
  *) LANGUAGE=en ;;
esac
export LANGUAGE

# say 中文 英文
say() { if [ "$LANGUAGE" = zh ]; then echo "$1"; else echo "$2"; fi; }
die() { say "错误：$1" "Error: $2" >&2; exit 1; }

usage() {
  [ "$LANGUAGE" = zh ] || { usage_en; return; }
  cat << EOF
用法：cloud-rvc <命令>

  start             启动
  stop              停止
  restart           重启
  status            查看状态
  logs [-f]         查看日志，-f 持续显示
  password          查看密码
  password --reset  重新生成密码
  update            更新
  uninstall         卸载，同时删除配置、密码和模型

配置文件：$CONF
EOF
}

usage_en() {
  cat << EOF
Usage: cloud-rvc <command>

  start             Start
  stop              Stop
  restart           Restart
  status            Show the status
  logs [-f]         Show the log, -f to follow
  password          Show the password
  password --reset  Generate a new password
  update            Update
  uninstall         Uninstall, including the configuration, password and models

Configuration file: $CONF
EOF
}

systemd() { [ -d /run/systemd/system ]; }
version() { basename "$(readlink "$LIB/current")" | cut -d - -f 2-; }

# 等号两边可以有空格，值可以带引号
conf() {
  [ -f "$CONF" ] || return 0
  sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$CONF" | tail -n 1 |
    sed "s/[[:space:]]*\$//; s/^\"\(.*\)\"\$/\1/; s/^'\(.*\)'\$/\1/"
}

port() {
  local port
  port=$(conf PORT)
  port=${port:-8443}
  [[ $port =~ ^[0-9]{1,5}$ ]] && [ "$port" -ge 1 ] && [ "$port" -le 65535 ] || die "$CONF 中的 PORT 不正确" "Invalid PORT in $CONF"
  echo "$port"
}

# 以普通用户运行服务端程序
run() {
  mkdir -p "$DATA/cache/tmp"
  chown -R cloud-rvc:cloud-rvc "$DATA"
  PASSWORD=$(conf PASSWORD)
  MAX_CLIENTS=$(conf MAX_CLIENTS)
  export PASSWORD MAX_CLIENTS HOME=$DATA/cache TMPDIR=$DATA/cache/tmp NUMBA_CACHE_DIR=$DATA/cache/numba PYTHONPATH=$LIB/current PYTHONUNBUFFERED=1
  export CLOUD_RVC_DATA=$DATA/data CLOUD_RVC_MODELS=$DATA/models CLOUD_RVC_RVC_ROOT=$LIB/current/rvc
  unset PYTHONHOME LD_LIBRARY_PATH
  cd /
  exec setpriv --reuid=cloud-rvc --regid=cloud-rvc --init-groups \
    "$LIB/current/env/bin/python3" -m cloud_rvc "$@"
}

healthy() { curl -fsk --noproxy '*' -m 3 -o /dev/null "https://127.0.0.1:$(port)/healthz"; }

running() {
  if systemd; then systemctl is-active --quiet cloud-rvc; else ! flock -n "$LOCK" true; fi
}

# 没有 systemd 时在后台管理服务，异常退出后重启
supervise() {
  exec 8> "$LOCK"
  flock -n 8 || exit 0
  echo $$ > "$PID"
  local child="" stopping=""
  trap 'stopping=1; [ -z "$child" ] || kill "$child" 2> /dev/null' TERM INT
  while [ -z "$stopping" ]; do
    [ "$(stat -c %s "$LOG")" -lt 10000000 ] || : > "$LOG"
    "$COMMAND" serve &
    child=$!
    while kill -0 "$child" 2> /dev/null; do wait "$child" || true; done
    [ -n "$stopping" ] || { say "服务异常退出，3 秒后重启" "The service exited unexpectedly, restarting in 3 seconds"; sleep 3; }
  done
}

check_conf() {
  port > /dev/null
  (run password) > /dev/null
}

start() {
  if running; then
    status
    return
  fi
  check_conf
  local port
  port=$(port)
  if (exec 3<> "/dev/tcp/127.0.0.1/$port") 2> /dev/null; then
    die "端口 $port 已被占用，请修改 $CONF 中的 PORT" "Port $port is in use, change PORT in $CONF"
  fi
  if systemd; then
    systemctl start cloud-rvc
  else
    (umask 077; touch "$LOG")
    setsid "$COMMAND" supervise < /dev/null >> "$LOG" 2>&1 &
  fi
  for _ in $(seq 60); do
    ! healthy || { status; return; }
    sleep 1
  done
  logs -n 20
  stop
  die "启动失败，以上是最近的日志" "Failed to start, see the recent log above"
}

stop() {
  if systemd; then
    systemctl stop cloud-rvc
    return
  fi
  running || return 0
  local pid
  pid=$(cat "$PID")
  kill "$pid" 2> /dev/null || kill -- "-$pid" 2> /dev/null || true
  flock -w 15 "$LOCK" true || kill -KILL -- "-$pid" 2> /dev/null || true
}

status() {
  if ! running; then
    say "cloud-rvc $(version) 未运行" "cloud-rvc $(version) is not running"
    return 3
  elif healthy; then
    say "cloud-rvc $(version) 运行中，端口 $(port)" "cloud-rvc $(version) is running on port $(port)"
  else
    say "cloud-rvc $(version) 没有响应，请查看 cloud-rvc logs" "cloud-rvc $(version) is not responding, see cloud-rvc logs"
    return 1
  fi
}

logs() {
  if systemd; then journalctl -u cloud-rvc -o cat "$@"; else tail "$@" "$LOG"; fi
}

# 测试版（如 1.0.0-beta.1）低于正式版
newer() { [ "$(printf '%s\n' "$1" "$2" | tr - '~' | sort -V | tail -n 1)" != "$(tr - '~' <<< "$2")" ]; }

update() {
  local script latest
  script=$(curl -fsSL -m 15 https://raw.githubusercontent.com/TATVTAT/cloud-rvc/main/install.sh ||
    curl -fsSL -m 30 https://cdn.jsdelivr.net/gh/TATVTAT/cloud-rvc@main/install.sh) ||
    die "下载失败，请检查网络" "Download failed, check the network"
  latest=$(sed -n 's/^VERSION=//p' <<< "$script")
  # 镜像的缓存可能早于已安装的版本
  if newer "$latest" "$(version)"; then
    bash -c "$script"
  else
    say "已是最新版本 $(version)" "Already up to date: $(version)"
  fi
}

uninstall() {
  local answer=${1:-}
  if [ "$answer" != -y ]; then
    say "将删除 cloud-rvc 及其配置、密码和 $DATA/models 中的全部模型，无法恢复。" \
      "This deletes cloud-rvc, its configuration, the password and all models in $DATA/models. It cannot be undone."
    read -rp "$(say "是否继续？" "Continue?") [y/N] " answer ||
      die "无法读取输入，请运行 cloud-rvc uninstall -y" "Cannot read the input, run cloud-rvc uninstall -y"
    [[ $answer == [yY]* ]] || { say "已取消" "Canceled"; return 1; }
  fi
  mkdir -p "$LIB"
  exec 9> "$LIB/.lock"
  flock -n 9 || die "安装程序正在运行" "The installer is running"
  stop || true
  if systemd; then
    systemctl disable --quiet cloud-rvc || true
    rm -f "$UNIT"
    systemctl daemon-reload
    systemctl reset-failed cloud-rvc 2> /dev/null || true
  fi
  rm -rf "$LIB" "$DATA" "$CONF" "$LOG" "$LOCK" "$PID" "$COMMAND"
  userdel cloud-rvc 2> /dev/null || true
  groupdel cloud-rvc 2> /dev/null || true
  say "已卸载" "Uninstalled"
}

main() {
  local command=${1:-help}
  [ $# -eq 0 ] || shift
  case "$command" in
    help | -h | --help) usage; return ;;
    start | stop | restart | status | logs | password | update | uninstall | serve | supervise | port) ;;
    *) usage >&2; return 2 ;;
  esac
  [ "$(id -u)" = 0 ] || exec sudo "$COMMAND" "$command" "$@"
  case "$command" in
    restart) check_conf; stop; start ;;
    logs) [ $# -gt 0 ] || set -- -n 100; logs "$@" ;;
    password) run password "$@" ;;
    serve) rm -rf "$DATA/cache/tmp"; run serve --port "$(port)" ;;
    *) "$command" "$@" ;;
  esac
}

main "$@"; exit
