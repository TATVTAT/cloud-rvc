"""安装时的下载程序。"""

import hashlib

import fetch
import pytest


def test_download_falls_back(tmp_path):
    good, bad = tmp_path / "good", tmp_path / "bad"
    good.write_bytes(b"right")
    bad.write_bytes(b"wrong")
    sha256 = hashlib.sha256(b"right").hexdigest()
    missing = (tmp_path / "missing").as_uri()
    assert fetch.download([missing, bad.as_uri(), good.as_uri()], sha256, rounds=1) == b"right"
    with pytest.raises(fetch.DownloadError, match="校验值不一致"):
        fetch.download([missing, bad.as_uri()], sha256, rounds=1)


def test_code_falls_back(monkeypatch):
    pages = {
        "a/b@1.0/server/": ["", "server/x.py", "server/sub/", "server/README.md"],
        "a/b@1.0/server/sub/": ["", "server/", "server/sub/y.py", "server/sub/empty.py/"],
        "a/b@1.0/server/sub/empty.py/": ["", "server/", "server/sub/"],
    }
    asked = []

    def get(url, attempt=0):
        asked.append(url)
        site, _, path = url.partition("/gh/")
        if site != "https://cdn.jsdelivr.net":
            raise fetch.DownloadError(url)
        if path.endswith("/"):
            return "".join(f'<a href="/gh/a/b@1.0/{link}">' for link in pages[path]).encode()
        return path.encode()

    monkeypatch.setattr(fetch, "get", get)
    monkeypatch.setattr(fetch.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(fetch, "unreachable", set())
    files = fetch.code("a/b", "1.0", ("LICENSE", "server/"))
    names = "LICENSE", "server/x.py", "server/sub/y.py", "server/sub/empty.py"
    assert files == {name: f"a/b@1.0/{name}".encode() for name in names}
    assert asked[0].startswith("https://codeload.github.com/")
    pages["a/b@1.0/server/"] = []
    with pytest.raises(fetch.DownloadError, match="文件列表"):
        fetch.code("a/b", "1.0", ("LICENSE", "server/"))
    assert sum("codeload" in url for url in asked) == 4  # 每一轮都重新尝试 GitHub
