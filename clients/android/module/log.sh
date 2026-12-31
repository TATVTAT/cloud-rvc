#!/system/bin/sh
# 导出日志。不含密码和密钥，但有服务器地址、手机型号和应用名
. "${0%/*}/say.sh"
[ "$(id -u)" = 0 ] || { say "需要 root" "Root required"; exit 1; }
out=/sdcard/Download/cloud-rvc-log.txt
module=/data/adb/modules/cloud_rvc
data=/data/adb/cloud_rvc

part() {
  echo
  echo "===== $1"
  shift
  "$@" 2>&1
}
system() {
  for name in ro.product.model ro.build.version.release ro.build.version.sdk ro.build.display.id ro.build.version.security_patch; do
    echo "$name $(getprop $name)"
  done
  cat /proc/version
  getenforce
  uptime
}
root() {
  id
  su -v
  ls /data/adb /data/adb/modules
}
files() { cat "$data/log.old.txt" "$data/log.txt"; }
state() {
  cat "$module/module.prop" "$data/session.json"
  echo
  ps -A -o PID,PPID,USER,STIME,NAME | grep cloud-rvc
}
notices() { dumpsys notification | grep -E 'cloud_rvc|id=5396035'; }
records() { dumpsys media.metrics | grep -iE 'audio\.?record' | tail -n 150; }
messages() { logcat -d -b main,system,crash -v time | grep -iE 'audio|submix|cloud.?rvc|RECORD_AUDIO' | tail -n 6000; }

{
  echo "cloud-rvc log, $(date '+%F %T %z'), UTC $(date -u '+%T')"
  part system system
  part root root
  part module state
  part "module log (UTC)" files
  part "dumpsys audio" dumpsys audio
  part "dumpsys media.audio_policy" dumpsys media.audio_policy
  part "dumpsys media.audio_flinger" dumpsys media.audio_flinger
  part "media.metrics" records
  part "dumpsys notification" notices
  part logcat messages
} | sed -E 's/([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}/(MAC)/g' > "$out"
size="$(($(wc -c < "$out") / 1024)) KB"
say "已保存：$out（$size）" "Saved: $out ($size)"
