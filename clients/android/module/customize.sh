[ "$ARCH" = arm64 ] || abort "! 仅支持 arm64"
[ "$API" -ge 33 ] || abort "! 需要 Android 13 或更高版本"
old=/data/adb/modules/cloud_rvc/bin/cloud-rvcd
if [ -S /data/adb/cloud_rvc/control.sock ] && [ -x "$old" ]; then
  ui_print "- 正在停止旧版本，应用将恢复真实麦克风"
  "$old" ctl eyJjbWQiOiJxdWl0In0= >/dev/null 2>&1
fi
set_perm_recursive "$MODPATH" 0 0 0755 0644
set_perm "$MODPATH/bin/cloud-rvcd" 0 0 0755
ui_print "- 重启手机后，在模块页打开 cloud-rvc"
