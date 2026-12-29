"""测试界面脚本，需要安装 Node.js。"""

import json
import re
import shutil
import subprocess

import pytest

from conftest import ROOT

# 只列出能从文字中取出的项
COMMANDS = {
    "ssh -p 12345 root@connect.example.com": {"address": "connect.example.com", "port": "12345", "user": "root"},
    " ssh  root@1.2.3.4  -p 22022 ": {"address": "1.2.3.4", "port": "22022", "user": "root"},
    "ssh -CNgL 6006:127.0.0.1:6006 root@a.example.com -p12345": {
        "address": "a.example.com", "port": "12345", "user": "root"},
    "ssh -o StrictHostKeyChecking=no -i ~/.ssh/id -l ubuntu a.example.com uptime": {
        "address": "a.example.com", "user": "ubuntu"},
    "ssh://root@a.example.com:2222/": {"address": "a.example.com", "port": "2222", "user": "root"},
    "root@[2001:db8::1]:2222": {"address": "[2001:db8::1]", "port": "2222", "user": "root"},
    "ssh root@2001:db8::1": {"address": "2001:db8::1", "user": "root"},
    "me@example.com@1.2.3.4": {"address": "1.2.3.4", "user": "me@example.com"},
    "1.2.3.4:2222": {"address": "1.2.3.4", "port": "2222"},
    "1.2.3.4": {"address": "1.2.3.4"},
    "ssh": {"address": "ssh"},
    "ssh -p": {"address": "", "port": ""},
    "": {"address": ""},
}


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_split():
    source = (ROOT / "clients" / "ui" / "app.js").read_text("utf-8")
    split = re.search(r"^function split\(.*?^}", source, re.M | re.S)[0]
    script = f"{split}\nconsole.log(JSON.stringify({json.dumps(list(COMMANDS))}.map(split)))"
    out = subprocess.run(["node", "-e", script], capture_output=True, timeout=30, check=True).stdout
    assert dict(zip(COMMANDS, json.loads(out))) == COMMANDS
