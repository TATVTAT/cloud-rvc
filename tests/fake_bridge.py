"""模拟 Bridge.java：用测试音代替麦克风，把应用收到的声音写入文件。"""

import json
import math
import os
import struct
import sys
import threading
import time
from pathlib import Path

folder = Path(os.environ["CLOUD_RVC_DATA"]) / "phone"
folder.mkdir(exist_ok=True)
out, lock = sys.stdout.buffer, threading.Lock()
recording, answers, wake = threading.Event(), [], threading.Condition()
loudness = 9000
effects = [{"kind": "aec", "by": "Example"}, {"kind": "ns", "by": "Example"}]


def send(data):
    with lock:
        try:
            out.write(data)
            out.flush()
        except OSError:
            pass


def text(kind, message):
    data = message.encode()
    send(kind + struct.pack(">H", len(data)) + data)


def commands():
    global loudness
    while True:
        kind = sys.stdin.buffer.read(1)
        if kind == b"F":
            frame = sys.stdin.buffer.read(1920)
            with wake:
                answers.append(frame)
                wake.notify()
        elif kind == b"A":
            source = sys.stdin.buffer.read(1)[0]
            loudness = 9000 if source == 1 else 30  # 其他音源的音量较低
            (folder / "mic").write_text(str(source))
            recording.set()
        elif kind == b"I":
            recording.clear()
        elif kind == b"Q":
            (folder / f"{os.getpid()}.quit").touch()
            os._exit(0)
        else:  # 后台程序已退出，保持静音
            recording.clear()
            return


def reinstalled():
    """应用重新安装后，规则对它不再有效。"""
    began = time.time()
    while not (file := folder / "reinstalled").exists() or file.stat().st_mtime < began:
        time.sleep(0.05)
    send(b"U")


def notice():
    """把通知内容写入文件，从文件读取要点击的按钮。"""
    if (folder / "refuse-notice").exists():
        print("error 系统拒绝显示", flush=True)
        sys.exit(2)

    def clicks():
        while True:
            for file in folder.glob("*.click"):
                file.unlink()
                print(file.stem, flush=True)
            time.sleep(0.02)

    print("ready", flush=True)
    threading.Thread(target=clicks, daemon=True).start()
    with open(folder / "notice.txt", "a", encoding="utf-8", buffering=1) as shown:
        for line in sys.stdin.buffer:
            shown.write(line.decode())
        shown.write("closed\n")


def main():
    if sys.argv[1] == "apps":
        print("com.example.chat\t聊天\t0")
        return
    if sys.argv[1] == "effects":
        print("" if (folder / "refuse-effects").exists() else json.dumps(effects))
        return
    if sys.argv[1] == "mute":
        (folder / "mute").write_text(sys.argv[2])
        return
    if sys.argv[1] == "notice":
        return notice()
    if (folder / "refuse").exists() or (folder / "refuse-shell").exists() and sys.argv[2] != "0":
        text(b"E", "系统拒绝替换麦克风")
        sys.exit(2)
    (folder / f"{os.getpid()}.args").write_text(" ".join(sys.argv[1:]))
    text(b"S", "registered")
    threading.Thread(target=commands, daemon=True).start()
    threading.Thread(target=reinstalled, daemon=True).start()
    start, n = time.monotonic(), 0
    with open(folder / f"{os.getpid()}.pcm", "ab", buffering=0) as heard:
        while True:
            if recording.is_set():
                send(b"M" + struct.pack("<960h", *(int(loudness * math.sin((n * 960 + i) * 0.05)) for i in range(960))))
            # 应用打开虚拟麦克风但没有开始录音时，系统不再取走声音
            if not (folder / "stuck").exists():
                with wake:
                    answers.clear()
                send(b"P")
                with wake:
                    wake.wait_for(lambda: answers, 0.06)
                    heard.write(answers[0] if answers else bytes(1920))
            n += 1
            time.sleep(max(0, start + n * 0.02 - time.monotonic()))


main()
