#!/bin/sh
# 修正挂载目录的属主，再切换到普通用户
set -e
mkdir -p /data /models
chown rvc:rvc /data /models
exec setpriv --reuid=rvc --regid=rvc --init-groups env HOME=/home/rvc python -m cloud_rvc "$@"
