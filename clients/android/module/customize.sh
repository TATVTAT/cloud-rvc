. "$MODPATH/say.sh"
[ "$ARCH" = arm64 ] || abort "! $(say '仅支持 arm64' 'Only arm64 is supported')"
[ "$API" -ge 33 ] || abort "! $(say '需要 Android 13 或更高版本' 'Android 13 or later is required')"
set_perm_recursive "$MODPATH" 0 0 0755 0644
set_perm "$MODPATH/bin/cloud-rvcd" 0 0 0755
if "$MODPATH/bin/cloud-rvcd" stop; then
  ui_print "- $(say '已停止旧版本，应用恢复真实麦克风' 'Stopped the old version, apps use the real microphone again')"
fi
# 按系统语言写入模块说明
CLOUD_RVC_MODULE="$MODPATH" "$MODPATH/bin/cloud-rvcd" boot
if [ "$KSU_HAS_HOT_INSTALL" = true ]; then
  export MODULE_HOT_INSTALL_REQUEST=true
  export MODULE_HOT_RUN_SCRIPT=hotinstall.sh
else
  ui_print "- $(say '重启手机后，在模块页打开 cloud-rvc' 'Reboot, then open cloud-rvc from the module page')"
fi
