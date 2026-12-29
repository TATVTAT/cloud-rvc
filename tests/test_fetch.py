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
    with pytest.raises(SystemExit, match="校验值不一致"):
        fetch.download([missing, bad.as_uri()], sha256, rounds=1)
