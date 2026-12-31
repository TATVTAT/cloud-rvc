# 安装后无需重启时，由 KernelSU 运行
. "${0%/*}/say.sh"
"${0%/*}/bin/cloud-rvcd" stop
"${0%/*}/bin/cloud-rvcd" boot
echo "- $(say '无需重启，在模块页打开 cloud-rvc' 'No reboot needed, open cloud-rvc from the module page')"
