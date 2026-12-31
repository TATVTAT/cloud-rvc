# 软重启时后台程序仍在运行
"${0%/*}/bin/cloud-rvcd" stop
rm -rf /data/adb/cloud_rvc /data/local/tmp/cloud-rvc-bridge.jar

# 此时系统尚未启动，由一次性脚本在解锁后删除导出的日志和通知渠道
cp "${0%/*}/bridge.jar" /data/adb/cloud_rvc.jar
mkdir -p /data/adb/service.d
cat > /data/adb/service.d/cloud_rvc.sh << 'EOF'
#!/system/bin/sh
(
  until [ "$(getprop sys.boot_completed)" = 1 ] && [ -d /sdcard/Download ]; do sleep 5; done
  rm -f /sdcard/Download/cloud-rvc-log.txt
  CLASSPATH=/data/adb/cloud_rvc.jar /system/bin/app_process /system/bin com.cloudrvc.Bridge forget
  rm -f /data/adb/cloud_rvc.jar /data/adb/service.d/cloud_rvc.sh
) > /dev/null 2>&1 &
EOF
chmod 755 /data/adb/service.d/cloud_rvc.sh
