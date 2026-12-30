until [ "$(getprop sys.boot_completed)" = 1 ]; do sleep 2; done
"${0%/*}/bin/cloud-rvcd" boot
