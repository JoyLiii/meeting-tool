"""python -m meeting_tool.server --remote：多綁一個本機連接埠給手機、平板。

不開真的伺服器、不執行真的 tailscale：uvicorn.Server、uvicorn.Config 換成假的（只記下收到的連接埠），
tailscale 指令換成假的。連接埠一律用系統配的臨時連接埠，不碰程式預設用的 8765、8766、8780。
"""
import socket
import time

import pytest
import uvicorn

from meeting_tool import remote as remote_mod
from meeting_tool import server as server_mod
from meeting_tool.remote import RemoteConfig, save
from test_live import data_dir  # noqa: F401  （會議資料寫到暫存資料夾）
from test_remote_config import FakeTailscale, serve_json

HOST, OWNER = "pc.example.ts.net", "owner@example.com"
FORBIDDEN = (8765, 8766, 8780)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert port not in FORBIDDEN
    return port


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """設定檔寫在暫存資料夾；tailscale 指令預設一律拒絕；只准綁臨時連接埠。"""
    monkeypatch.setenv("MEETING_TOOL_REMOTE", str(tmp_path / "cfg" / "remote.json"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))

    def refuse(cmd, timeout):
        raise AssertionError("測試不可以執行真的 tailscale")
    monkeypatch.setattr(remote_mod, "_run", refuse)
    real_bind = server_mod.bind_port

    def bind_port(port):
        assert port not in FORBIDDEN, port
        return real_bind(port)
    monkeypatch.setattr(server_mod, "bind_port", bind_port)
    return tmp_path


@pytest.fixture
def fake_uvicorn(monkeypatch):
    """記下 main() 交給 uvicorn 的 app 和連接埠。run 等第一次 Tailscale 檢查做完才回來（主控台才印得出檢查結果）。"""
    got = {}

    class Config:
        def __init__(self, app, **kw):
            got["app"], got["config"] = app, kw

    class Server:
        def __init__(self, config):
            got["server"] = config

        def run(self, sockets=None):
            got["sockets"] = [s.getsockname() for s in sockets]
            state = got["app"].state.app
            end = time.time() + 10
            while state.remote is not None and state.remote_health[2] is None and time.time() < end:
                time.sleep(0.01)
    monkeypatch.setattr(uvicorn, "Config", Config)
    monkeypatch.setattr(uvicorn, "Server", Server)
    return got


def ts(monkeypatch, **kw):
    fake = FakeTailscale(**kw)
    monkeypatch.setattr(remote_mod, "_run", fake)
    return fake


def run_main(args, got, capsys):
    server_mod.main(args)
    state = got["app"].state.app
    if state.health_thread is not None:   # main 收尾時叫它停；等它印完再看主控台
        state.health_thread.join(5)
        assert not state.health_thread.is_alive()
    out, err = capsys.readouterr()
    return state, out, err


def test_remote_passes_both_sockets_and_prints_the_phone_line_without_a_token(monkeypatch, capsys, fake_uvicorn):
    p, rp = free_port(), free_port()
    save(RemoteConfig(host=HOST, owner=OWNER, port=rp))
    fake = ts(monkeypatch, serve=serve_json(proxy=f"http://127.0.0.1:{rp}"))
    state, out, err = run_main(["--port", str(p), "--remote"], fake_uvicorn, capsys)
    assert fake_uvicorn["sockets"] == [("127.0.0.1", p), ("127.0.0.1", rp)]   # 兩個都只綁本機
    assert state.remote.port == state.remote_port == rp and state.remote.owner == OWNER
    lines = out.splitlines()
    assert lines[:3] == [f"面板：http://127.0.0.1:{p}/#token={state.token}",
                         "這個網址含通行碼，只在這台電腦上有效，每次啟動都會換。",
                         f"手機／平板：https://{HOST}/（只接受 Tailscale 帳號 {OWNER}）"]
    # 檢查結果由背景執行緒印（真的執行時早就印了；這裡假的伺服器馬上結束，順序不一定）
    assert sorted(lines[3:]) == sorted(["手機／平板連線檢查：正常", "面板已關閉。"])
    assert state.remote_token not in out + err and "#token" not in lines[2]
    assert [c[0] for c in fake.calls] == [remote_mod.STATUS_CMD, remote_mod.SERVE_CMD]   # 只讀狀態
    assert state.health_stop.is_set()
    for port in (p, rp):   # 收尾時兩個連接埠都放掉了
        server_mod.bind_port(port).close()


def test_flags_override_the_ports_in_the_config(monkeypatch, capsys, fake_uvicorn):
    p, rp, rp2 = free_port(), free_port(), free_port()
    save(RemoteConfig(host=HOST, owner=OWNER, port=rp))
    ts(monkeypatch, serve=serve_json(port=8443, proxy=f"http://127.0.0.1:{rp2}"))
    state, out, err = run_main(["--port", str(p), "--remote", "--remote-port", str(rp2), "--remote-public-port", "8443"],
                               fake_uvicorn, capsys)
    assert fake_uvicorn["sockets"] == [("127.0.0.1", p), ("127.0.0.1", rp2)]
    assert (state.remote.port, state.remote.public_port) == (rp2, 8443)
    assert f"手機／平板：https://{HOST}:8443/（只接受 Tailscale 帳號 {OWNER}）" in out.splitlines()
    assert "手機／平板連線檢查：正常" in out


def test_busy_remote_port_still_starts_the_pc_panel(monkeypatch, capsys, fake_uvicorn):
    p, rp = free_port(), free_port()
    save(RemoteConfig(host=HOST, owner=OWNER, port=rp))
    fake = ts(monkeypatch)
    hold = server_mod.bind_port(rp)   # 別的程式占著遠端的連接埠
    try:
        state, out, err = run_main(["--port", str(p), "--remote"], fake_uvicorn, capsys)
    finally:
        hold.close()
    assert fake_uvicorn["sockets"] == [("127.0.0.1", p)]
    assert f"手機／平板沒有開：連接埠 {rp} 已經被別的程式占用" in err and "電腦面板照常啟動" in err
    assert f"netstat -ano | findstr :{rp}" in err
    assert state.remote is None and state.remote_port is None and state.remote_token is None
    assert out.splitlines() == [f"面板：http://127.0.0.1:{p}/#token={state.token}",
                                "這個網址含通行碼，只在這台電腦上有效，每次啟動都會換。", "面板已關閉。"]
    assert fake.calls == []   # 遠端沒開就不查 Tailscale


def test_health_problems_are_printed(monkeypatch, capsys, fake_uvicorn):
    p, rp = free_port(), free_port()
    save(RemoteConfig(host=HOST, owner=OWNER, port=rp))
    ts(monkeypatch, serve=serve_json(funnel={f"{HOST}:443": True}))
    state, out, err = run_main(["--port", str(p), "--remote"], fake_uvicorn, capsys)
    assert "手機／平板連線檢查：設定對不上，手機／平板一律回 503（電腦面板照常）" in out
    assert any(line.startswith("  - ") and "Funnel" in line for line in out.splitlines())
    assert state.remote_health[0] is False


def test_missing_config_exits_with_the_setup_command(capsys, fake_uvicorn):
    p = free_port()
    with pytest.raises(SystemExit) as e:
        server_mod.main(["--port", str(p), "--remote"])
    assert e.value.code == 1
    out, err = capsys.readouterr()
    assert "無法開啟手機／平板連線" in err and "python -m meeting_tool.remote setup" in err and "還沒有遠端設定" in err
    assert out == "" and fake_uvicorn == {}   # 什麼都沒啟動
    server_mod.bind_port(p).close()            # 也沒有占住面板的連接埠


def test_bad_remote_ports_exit(monkeypatch, capsys, fake_uvicorn):
    p, rp = free_port(), free_port()
    save(RemoteConfig(host=HOST, owner=OWNER, port=rp))
    for args, words in ((["--remote-port", str(p)], "不能和面板的連接埠一樣"),
                        (["--remote-port", "70000"], "1 到 65535"),
                        (["--remote-public-port", "0"], "1 到 65535")):
        with pytest.raises(SystemExit) as e:
            server_mod.main(["--port", str(p), "--remote", *args])
        assert e.value.code == 1
        err = capsys.readouterr().err
        assert words in err, (args, err)
    save(RemoteConfig(host=HOST, owner=OWNER, port=p))   # 設定檔的連接埠和面板的一樣
    with pytest.raises(SystemExit):
        server_mod.main(["--port", str(p), "--remote"])
    assert "不能和面板的連接埠一樣" in capsys.readouterr().err
    assert fake_uvicorn == {}


def test_without_remote_nothing_changes(monkeypatch, capsys, fake_uvicorn):
    p, rp = free_port(), free_port()
    save(RemoteConfig(host=HOST, owner=OWNER, port=rp))   # 有設定檔也不會用
    fake = ts(monkeypatch)
    state, out, err = run_main(["--port", str(p)], fake_uvicorn, capsys)
    assert fake_uvicorn["sockets"] == [("127.0.0.1", p)]
    assert out.splitlines() == [f"面板：http://127.0.0.1:{p}/#token={state.token}",
                                "這個網址含通行碼，只在這台電腦上有效，每次啟動都會換。", "面板已關閉。"]
    assert err == "" and fake.calls == [] and state.remote is None and state.health_thread is None
    assert fake_uvicorn["config"] == {"log_level": "warning"}
