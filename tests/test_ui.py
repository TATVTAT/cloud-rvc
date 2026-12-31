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


CHINESE = re.compile("[\u4e00-\u9fff]")
# 不直接显示，或拼接后才显示
INTERNAL = {"静音", "错误：", "错误", "错误：启动失败", "请输入{}{}", "未找到{}", "{}不可用（{}）{}", "。请检查设备连接和麦克风权限"}
JOINED = ["请输入密码", "请输入 SSH 密码", "未找到输入设备", "未找到输出设备", "输出设备不可用（0x1）",
          "输入设备不可用（0x1）。请检查设备连接和麦克风权限"]


def literals():
    """客户端各处的中文字符串，可变部分写作 {}。"""
    clients = ROOT / "clients"
    for file in [clients / "ui" / "app.js", *clients.glob("*/src/*.rs"), *clients.glob("android/java/**/*.java")]:
        source = file.read_text("utf-8").split("#[cfg(test)]")[0]
        source = re.sub(r"^\s*(//|/?\*).*|\s//\s.*", "", source, flags=re.M)
        source = re.sub(r'" \+ [^"\n]+ \+ "', "{}", source) if file.suffix == ".java" else source
        for line in source.splitlines():
            line = re.sub(r'\$\{(?:[^{}`]|`[^`]*`)*\}', "{}", line) if file.suffix == ".js" else line
            for text in re.findall(r'"((?:[^"\\]|\\.)*)"' + (r"|`([^`]*)`" if file.suffix == ".js" else "|(\0)"), line):
                yield file.name, re.sub(r"\{[^{}]*\}", "{}", "".join(text))
    page = (clients / "ui" / "index.html").read_text("utf-8")
    for text in re.findall(r'>([^<>]+)<|(?:placeholder|aria-label|data-empty)="([^"]+)"', page):
        yield "index.html", "".join(text).strip()


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_everything_has_english():
    ui = ROOT / "clients" / "ui"
    source = (ui / "app.js").read_text("utf-8")
    code = source[source.index("const english ="):source.index("if (english) {")].replace("navigator.language", '"en-US"')
    texts = sorted({(file, text) for file, text in literals() if CHINESE.search(text) and text not in INTERNAL}) + [("", text) for text in JOINED]
    assert len(texts) > 200
    script = f"{(ui / 'en.js').read_text('utf-8')}\n{code}\nconsole.log(JSON.stringify({json.dumps([text for _, text in texts])}.map(t)))"
    out = subprocess.run(["node", "-"], input=script.encode(), capture_output=True, timeout=30, check=True).stdout
    missing = [(file, text) for (file, text), english in zip(texts, json.loads(out)) if CHINESE.search(english)]
    assert missing == []
