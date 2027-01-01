"""登录、权限和模型管理。"""

import asyncio
import subprocess
import sys

import aiohttp
import pytest

from cloud_rvc import protocol as P
from cloud_rvc.login import client_side, confirmation

from conftest import ROOT


def visit(s, body, key=""):
    """key：空表示使用正确的密钥，None 表示不带密钥。"""
    async def go():
        headers = {} if key is None else {"Authorization": f"Bearer {key or s.key}"}
        tls = aiohttp.TCPConnector(ssl=aiohttp.Fingerprint(bytes.fromhex(s.fingerprint)))
        async with aiohttp.ClientSession(f"https://127.0.0.1:{s.port}", connector=tls, headers=headers) as http:
            await body(http)
    asyncio.run(go())


async def login(http, password, fingerprint):
    side = client_side(password)
    async with http.post("/v1/login", json={"message": side.start().hex()}) as r:
        if r.status != 200:
            return r.status, None
        answer = await r.json()
    key = side.finish(bytes.fromhex(answer["message"]))
    proof = {"id": answer["id"], "proof": confirmation(key, "client", fingerprint)}
    async with http.post("/v1/login/confirm", json=proof) as r:
        data = await r.json()
        if r.status == 200:
            assert data["proof"] == confirmation(key, "server", fingerprint)
        return r.status, data.get("key")


def test_login(server):
    s = server()

    async def body(http):
        async with http.get("/v1/hello") as r:
            assert await r.json() == {"app": "cloud-rvc", "v": P.VERSION}
        assert await login(http, s.password.upper(), s.fingerprint) == (200, s.key)
        # 中间人使用另一张证书
        assert await login(http, s.password, "00" * 32) == (403, None)
        for bad in ({}, {"message": "zz"}, {"message": 5}, {"message": ""}, {"message": "41" + "ff" * 32}, []):
            async with http.post("/v1/login", json=bad) as r:
                assert r.status == 400, bad
        async with http.post("/v1/login/confirm", json={"id": "x"}) as r:
            assert r.status == 403

    visit(s, body, None)


def test_guessing_is_limited(server):
    s = server(PASSWORD="my own password")

    async def body(http):
        for _ in range(12):  # 正确的不计入次数
            assert await login(http, "my own password", s.fingerprint) == (200, s.key)
        results = [(await login(http, f"wrong {i}", s.fingerprint))[0] for i in range(12)]
        assert results == [403] * 10 + [429] * 2
        assert (await login(http, "my own password", s.fingerprint))[0] == 429

    visit(s, body, None)

    async def known(http):  # 已登录的客户端不受影响
        async with http.get("/v1/state") as r:
            assert r.status == 200

    visit(s, known)


@pytest.mark.parametrize("key", [None, "wrong"])
def test_everything_needs_the_key(server, key):
    s = server()

    async def body(http):
        for method, path in [
            ("GET", "/v1/state"), ("POST", "/v1/files?name=a.pth"), ("DELETE", "/v1/files?name=voice.pth"),
            ("GET", P.STREAM_PATH), ("GET", "/"), ("GET", "/secrets.json"), ("GET", "/%2e%2e/secrets.json"),
        ]:
            async with http.request(method, path) as r:
                assert r.status == 401, path

    visit(s, body, key)
    assert (s.models / "voice.pth").exists()


def test_files(server):
    s = server()

    async def body(http):
        async def call(method, path, status=200, data=None):
            async with http.request(method, path, data=data) as r:
                assert r.status == status, await r.text()
                return await r.json()

        await call("POST", "/v1/files?name=new.pth", data=b"PK" + b"0" * 3_000_000)
        await call("POST", "/v1/files?name=new.pth", 400, b"PK")
        await call("POST", "/v1/files?name=bad.pth", 400, b"<html>")
        await call("POST", "/v1/files?name=empty.pth", 400, b"")
        async with http.ws_connect(P.STREAM_PATH) as ws:
            await ws.send_json({"type": "hello", "v": P.VERSION, "codec": "pcm"})
            assert (await ws.receive_json())["type"] == "ready"

            async def change(**values):
                await ws.send_json({"type": "set", **values})
                while (m := await ws.receive_json())["type"] == "status":
                    pass
                return m

            assert (await change(params={"pitch": 300}))["type"] == "error"
            m = await change(params={"crossfade_ms": 150, "input_denoise": True})
            assert m["params"]["crossfade_ms"] == 150 and m["lag_ms"] == 150 + 50 + 5 + 10
            assert (await change(params={"input_denoiser": "torchgate"}))["lag_ms"] == 150 + 40 + 5 + 10
            assert (await change(params={"output_denoise": True}))["lag_ms"] == 150 + 40 + 5 + 10
            assert (await change(params={"output_denoiser": "dpdfnet"}))["lag_ms"] == 150 + 40 + 50 + 5 + 10
            assert (await change(model="../x.pth"))["type"] == "error"
            await call("DELETE", "/v1/files?name=voice.pth", 400)  # 使用中
            m = await change(params={"pitch": 3, "block_ms": 200}, model="new.pth")
            assert m["type"] == "set_ok" and m["model"] == "new.pth"
            while (m := await ws.receive_json())["engine"] != "ready":
                assert m["engine"] == "loading"
            assert m["restarts"] == 0
        await call("DELETE", "/v1/files?name=../data/key.pem", 400)
        await call("DELETE", "/v1/files?name=voice.pth")
        st = await call("GET", "/v1/state")
        assert st["files"] == [{"name": "new.pth", "size": 3_000_002, "version": "", "match": "", "unfit": "", "used": False}]
        assert st["model"] == "new.pth" and st["clients"] == {"used": 0, "limit": 4, "full": False}
        assert st["params"]["pitch"] == 3 and st["gpu"] == "fake"
        assert sorted(p.name for p in s.models.iterdir()) == ["new.pth"]
        # 没有连接时可以删除当前模型
        await call("DELETE", "/v1/files?name=new.pth")
        assert (await call("GET", "/v1/state"))["model"] == ""
        s.models.rmdir()  # 无法写入
        assert "服务器无法保存文件" in (await call("POST", "/v1/files?name=x.pth", 400, b"PK"))["error"]

    visit(s, body)


def test_bad_stream_messages_close_the_connection(server):
    s = server()

    async def body(http):
        hello = {"type": "hello", "v": P.VERSION, "codec": "pcm"}
        for messages in (
            ["{}"], ["nonsense"], ["[]"], [{**hello, "v": P.VERSION + 1}],
            [hello, b"x"], [hello, b"\x01" + b"0" * 40], [hello, "[1]"],
        ):
            async with http.ws_connect(P.STREAM_PATH) as ws:
                for m in messages:
                    send = {bytes: ws.send_bytes, str: ws.send_str}.get(type(m), ws.send_json)
                    await send(m)
                async for _ in ws:
                    pass
                assert ws.close_code == P.CLOSE_BAD_MESSAGE, messages
        async with http.ws_connect(P.STREAM_PATH) as ws:
            await ws.send_json(hello)
            assert (await ws.receive_json())["type"] == "ready"
            await ws.send_json({"type": "future"})  # 未知类型应忽略
            await ws.send_json({"type": "set", "params": {"pitch": 99}})
            while (m := await ws.receive_json())["type"] == "status":
                pass
            assert m["type"] == "error"

    visit(s, body)


def test_password_command(server):
    def password(*args, env=None):
        done = subprocess.run([sys.executable, "-m", "cloud_rvc", "password", *args, "--data", str(s.data)],
                              env={**s.env, **(env or {})}, capture_output=True, text=True, encoding="utf-8", cwd=ROOT)
        return done.returncode, done.stdout.strip(), done.stderr

    s = server()
    assert password()[1] == s.password
    new = password("--reset")[1]
    assert new != s.password

    async def body(http):
        async with http.get("/v1/state") as r:
            assert r.status == 401  # 旧密钥失效
        assert (await login(http, new, s.fingerprint))[0] == 200  # 无需重启

    visit(s, body)
    code, _, error = password("--reset", env={"PASSWORD": "my own password"})
    assert code == 1 and "PASSWORD" in error
    assert password(env={"PASSWORD": "short"})[0] == 1


@pytest.mark.skipif(sys.platform == "win32", reason="no file locks")
def test_first_start_with_password_command(tmp_path):
    command = [sys.executable, "-m", "cloud_rvc", "password", "--data", str(tmp_path / "data")]
    runs = [subprocess.Popen(command, stdout=subprocess.PIPE, text=True, cwd=ROOT) for _ in range(8)]
    answers = {run.communicate()[0].strip() for run in runs}
    assert len(answers) == 1 and all(run.returncode == 0 for run in runs)
