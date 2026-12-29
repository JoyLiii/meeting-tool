"""python -m meeting_tool.server 在公司模式（有 server.json）怎麼啟動，以及沒有設定檔時和以前一模一樣。

不開真的伺服器：uvicorn.Server、uvicorn.Config 換成假的（只記下收到的連接埠和參數）。設定檔、資料夾、通行碼都在 tmp_path，
權限用假的後端。連接埠一律用系統配的臨時連接埠，不碰程式預設用的 8765、8766、8780；預設的 8765 只用假的 bind_port 看，不會真的去綁。
"""
import errno
import json
import logging
import os
import socket

import pytest
import uvicorn

from helpers.company import TOKEN, company_dict, put_token, use_fake_acl, write_config
from meeting_tool import remote as remote_mod
from meeting_tool import server as server_mod
from meeting_tool import server_config as sc

FORBIDDEN = (8765, 8766, 8780)
STOP = "程式不會改用家用的設定。請修好這個檔再啟動。"
URL_CMD = "python -m meeting_tool.server_config url"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert port not in FORBIDDEN and port >= 1024
    return port


def has_ipv6() -> bool:
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
            s.bind(("::1", 0))
        return True
    except OSError:
        return False


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """權限用假的；tailscale 一律拒絕；只准綁臨時連接埠；記下 bind_port、bind_port6、create_app 有沒有被呼叫。"""
    monkeypatch.setenv("MEETING_TOOL_REMOTE", str(tmp_path / "cfg" / "remote.json"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))

    def refuse(cmd, timeout):
        raise AssertionError("測試不可以執行真的 tailscale")
    monkeypatch.setattr(remote_mod, "_run", refuse)
    calls = {"bind": [], "bind6": [], "app": []}
    real4, real6, real_app = server_mod.bind_port, server_mod.bind_port6, server_mod.create_app

    def bind_port(port):
        assert port not in FORBIDDEN, port
        calls["bind"].append(port)
        return real4(port)

    def bind_port6(port):
        assert port not in FORBIDDEN, port
        calls["bind6"].append(port)
        return real6(port)

    def create_app(*a, **kw):
        calls["app"].append((a, kw))
        return real_app(*a, **kw)
    monkeypatch.setattr(server_mod, "bind_port", bind_port)
    monkeypatch.setattr(server_mod, "bind_port6", bind_port6)
    monkeypatch.setattr(server_mod, "create_app", create_app)
    calls["acl"] = use_fake_acl(monkeypatch)
    return calls


@pytest.fixture
def fake_uvicorn(monkeypatch):
    got = {}

    class Config:
        def __init__(self, app, **kw):
            got["app"], got["config"] = app, kw

    class Server:
        def __init__(self, config):
            got["server"] = config

        def run(self, sockets=None):
            got["sockets"] = [s.getsockname()[:2] for s in sockets]
            got["families"] = [s.family for s in sockets]
            got["env"] = {k: os.environ.get(k) for k in ("MEETING_TOOL_DATA", "HF_HUB_OFFLINE")}
    monkeypatch.setattr(uvicorn, "Config", Config)
    monkeypatch.setattr(uvicorn, "Server", Server)
    return got


@pytest.fixture
def program(tmp_path, monkeypatch):
    """假的程式資料夾：DEFAULT_PATH 指到裡面的 server.json（預設沒有這個檔）。"""
    root = tmp_path / "program"
    (root / "meeting_tool").mkdir(parents=True)
    monkeypatch.setattr(sc, "DEFAULT_PATH", root / "server.json")
    sc.reset()
    return root


def company(program, tmp_path, port=None, token=True, **over):
    """在假的程式資料夾放一份可以用的 server.json（和通行碼檔）。回傳設定。"""
    port = port or free_port()
    (program / "server.json").write_text(json.dumps(company_dict(tmp_path, port, **over)), encoding="utf-8")
    sc.reset()
    cfg = sc.load(program / "server.json")
    if token:
        put_token(cfg)
    return cfg


def exits(args, capsys):
    with pytest.raises(SystemExit) as e:
        server_mod.main(args)
    out, err = capsys.readouterr()
    return e.value.code, out, err


def nothing_started(calls, fake_uvicorn):
    return calls["bind"] == [] and calls["bind6"] == [] and calls["app"] == [] and fake_uvicorn == {}


# ---- 沒有設定檔：和以前一模一樣 ----
def test_without_a_config_the_home_start_is_unchanged(program, isolated, fake_uvicorn, capsys):
    (program / "server.example.json").write_text("{}")   # 範例檔不算
    p = free_port()
    server_mod.main(["--port", str(p)])
    out, err = capsys.readouterr()
    state = fake_uvicorn["app"].state.app
    assert out.splitlines() == [f"面板：http://127.0.0.1:{p}/#token={state.token}",
                                "這個網址含通行碼，只在這台電腦上有效，每次啟動都會換。", "面板已關閉。"]
    assert err == "" and fake_uvicorn["sockets"] == [("127.0.0.1", p)]       # 只有一個，沒有 ::1
    assert fake_uvicorn["config"] == {"log_level": "warning"}                 # 沒有 access_log
    assert isolated["bind"] == [p] and isolated["bind6"] == []
    assert state.company is None and isolated["app"] == [((p,), {"remote": None})]
    assert "/pc-capture.js" not in {r.path for r in fake_uvicorn["app"].routes}
    server_mod.bind_port(p).close()   # 收尾時放掉了


def test_copies_of_the_example_file_do_not_stop_the_home_start(program, isolated, fake_uvicorn, capsys):
    """範例檔的複本、備份（檔案總管複製、編輯器留下的）放在程式資料夾：家用照常啟動，印的和沒有這些檔時一樣。"""
    for name in ("server.example.json", "server.example - 複製.json", "server.example (1).json", "server.example.json.bak",
                 "server.example.json~", "server.example.json.txt"):
        (program / name).write_text("{}")
    p = free_port()
    server_mod.main(["--port", str(p)])
    out, err = capsys.readouterr()
    state = fake_uvicorn["app"].state.app
    assert out.splitlines() == [f"面板：http://127.0.0.1:{p}/#token={state.token}",
                                "這個網址含通行碼，只在這台電腦上有效，每次啟動都會換。", "面板已關閉。"]
    assert err == "" and fake_uvicorn["sockets"] == [("127.0.0.1", p)]
    assert fake_uvicorn["config"] == {"log_level": "warning"}
    assert isolated["bind"] == [p] and isolated["bind6"] == []
    assert state.company is None and isolated["app"] == [((p,), {"remote": None})]
    assert sc.company_mode() is False   # run_live、remote、claude.key_status 看的都是這個


def test_home_default_port_is_still_8765(program, isolated, fake_uvicorn, capsys, monkeypatch):
    """--port 的預設值改成「沒給」只是為了讓公司模式看得出有沒有給；家用沒給時還是 8765（用假的 bind_port 看，不真的綁）。"""
    seen = []

    def busy(port):
        seen.append(port)
        raise OSError(errno.EADDRINUSE, "位址已經在使用中。")
    monkeypatch.setattr(server_mod, "bind_port", busy)
    code, out, err = exits([], capsys)
    assert code == 1 and seen == [8765] and out == ""
    assert err.splitlines() == ["無法啟動：連接埠 8765 已經被別的程式占用（位址已經在使用中）。",
                                "可能是面板已經開著：找到那個視窗按 Ctrl+C 關掉，或加上 --port 換一個連接埠。",
                                "查是哪個程式占用：netstat -ano | findstr :8765（最後一欄是程式編號）"]
    assert isolated["app"] == [] and fake_uvicorn == {}


# ---- 設定有問題：78，什麼都不啟動 ----
def test_company_flag_without_a_config_exits_78(program, isolated, fake_uvicorn, capsys):
    code, out, err = exits(["--company"], capsys)
    assert code == 78 and out == ""
    assert err.splitlines() == [f"無法啟動：找不到公司設定檔 {program / 'server.json'}（加了 --company 就一定要有這個檔）", STOP]
    assert nothing_started(isolated, fake_uvicorn)


@pytest.mark.parametrize("name", ["server.json.txt", "server (1).json", "meeting_tool/server.json"])
def test_a_near_miss_file_stops_even_the_home_start(program, isolated, fake_uvicorn, capsys, name):
    (program / name).write_text("{}")
    for args in ([], ["--port", str(free_port())], ["--company"]):
        code, out, err = exits(args, capsys)
        assert code == 78 and out == ""
        assert err.splitlines() == [f"無法啟動：找到 {program / name}，但公司設定檔的檔名要剛好是 server.json，而且放在 {program}。"
                                    "請改好檔名；如果它不是設定檔，請改成別的名字", STOP]
    assert nothing_started(isolated, fake_uvicorn)


@pytest.mark.parametrize("text,why", [
    ("{", "不是正確的 JSON（第 1 行第 2 欄）。路徑請用 / 不要用 \\，文字要用雙引號"),
    ('{"version": 2, "port": 9000, "data_dir": "D:/x", "asr": {"model_dir": "D:/m"}}', "version 要是 1，現在是 2"),
    ('{"version": 1}', "缺少必填的「port」"),
    ("[]", "最外層要是 { } 包起來的設定"),
])
def test_a_bad_config_exits_78_and_nothing_starts(program, isolated, fake_uvicorn, capsys, text, why):
    (program / "server.json").write_text(text, encoding="utf-8")
    for args in ([], ["--company"]):
        code, out, err = exits(args, capsys)
        assert code == 78 and out == ""
        assert err.splitlines() == [f"無法啟動：公司設定檔 {program / 'server.json'} 有問題：{why}", STOP]
    assert nothing_started(isolated, fake_uvicorn)


def test_env_var_pointing_to_a_missing_file_exits_78(program, tmp_path, isolated, fake_uvicorn, capsys, monkeypatch):
    missing = tmp_path / "nope.json"
    monkeypatch.setenv(sc.ENV, str(missing))
    code, out, err = exits(["--port", str(free_port())], capsys)
    assert code == 78 and err.splitlines() == [
        f"無法啟動：公司設定檔 {missing} 有問題：找不到這個檔（環境變數 MEETING_TOOL_SERVER 指到它）", STOP]
    assert nothing_started(isolated, fake_uvicorn)


def test_data_dir_others_can_read_exits_78(program, tmp_path, isolated, fake_uvicorn, capsys):
    cfg = company(program, tmp_path)
    isolated["acl"].set(cfg.data_dir, extra=[(0, 3, 0x1200A9, "S-1-5-32-545")])
    sc.reset()
    code, out, err = exits(["--company"], capsys)
    assert code == 78 and "data_dir 不是只有你能讀" in err and "server_config protect" in err and STOP in err
    assert nothing_started(isolated, fake_uvicorn)


@pytest.mark.parametrize("flags,line", [
    (["--port", "9001"], "公司模式不能用 --port：請改 {path} 裡的設定"),
    (["--data", "somewhere"], "公司模式不能用 --data：請改 {path} 裡的設定"),
    (["--remote"], "公司模式不開手機／平板連線（--remote）"),
    (["--remote-port", "9002"], "公司模式不開手機／平板連線（--remote-port）"),
    (["--remote-public-port", "443"], "公司模式不開手機／平板連線（--remote-public-port）"),
])
def test_flags_that_conflict_with_the_config_exit_78(program, tmp_path, isolated, fake_uvicorn, capsys, flags, line):
    cfg = company(program, tmp_path)
    before = dict(os.environ)
    for args in (flags, ["--company", *flags]):
        code, out, err = exits(args, capsys)
        assert code == 78 and out == "" and err.splitlines() == [line.format(path=cfg.path)]
    assert nothing_started(isolated, fake_uvicorn) and dict(os.environ) == before   # 也還沒改環境變數


def test_missing_or_bad_token_exits_78(program, tmp_path, isolated, fake_uvicorn, capsys):
    cfg = company(program, tmp_path, token=False)
    code, out, err = exits(["--company"], capsys)
    assert code == 78 and out == ""
    assert err.splitlines() == [f"無法啟動：還沒有通行碼。請用你自己的 Windows 帳號在這台伺服器執行：{URL_CMD}"]
    cfg.token_file.write_text("x")
    code, out, err = exits([], capsys)
    assert code == 78 and err.splitlines() == [
        f"無法啟動：通行碼檔 {cfg.token_file} 的內容不對。請執行 python -m meeting_tool.server_config rotate 重新產生"]
    put_token(cfg)
    isolated["acl"].set(cfg.token_file, owner="S-1-5-21-9-9-9-1002")   # 別的帳號先放好的
    code, out, err = exits([], capsys)
    assert code == 78 and "不是只有你能讀（擁有者是 " in err and TOKEN not in out + err
    assert nothing_started(isolated, fake_uvicorn)
    assert not any(p.name.startswith("panel-token") and p != cfg.token_file for p in cfg.token_file.parent.iterdir())   # 不會自己產生


# ---- 正常啟動 ----
def start_ok(program, tmp_path, fake_uvicorn, capsys, caplog, args=("--company",), **over):
    cfg = company(program, tmp_path, **over)
    with caplog.at_level(logging.DEBUG):
        server_mod.main(list(args))
    out, err = capsys.readouterr()
    return cfg, out, err


def test_company_start_binds_both_loopbacks_and_never_prints_the_token(program, tmp_path, isolated, fake_uvicorn, capsys,
                                                                      caplog, monkeypatch):
    if not has_ipv6():
        pytest.skip("這台電腦沒有 IPv6 的本機位址")
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")   # 就算原本關掉也會被設回 1
    cfg, out, err = start_ok(program, tmp_path, fake_uvicorn, capsys, caplog, tunnel_port=free_port())
    p = cfg.port
    assert fake_uvicorn["sockets"] == [("127.0.0.1", p), ("::1", p)]
    assert fake_uvicorn["families"] == [socket.AF_INET, socket.AF_INET6]
    assert isolated["bind"] == [p] and isolated["bind6"] == [p]
    assert fake_uvicorn["config"] == {"log_level": "warning", "access_log": False}
    assert fake_uvicorn["env"] == {"MEETING_TOOL_DATA": str(cfg.data_dir), "HF_HUB_OFFLINE": "1"}
    (args, kw), = isolated["app"]
    assert args == (p, TOKEN) and kw == {"company": cfg}          # 通行碼是檔裡的那一組，不是隨機產生的
    state = fake_uvicorn["app"].state.app
    assert state.company == cfg and state.token == TOKEN and state.remote is None and state.health_thread is None
    assert out.splitlines() == [
        f"公司模式：設定檔 {cfg.path}",
        f"面板：http://localhost:{cfg.tunnel_port}/（通行碼不顯示；要看請執行 {URL_CMD}）",
        f"只做逐字稿，不會連到公司以外。會議資料：{cfg.data_dir}",
        "面板已關閉。"]
    assert err == ""
    logged = "\n".join(r.getMessage() for r in caplog.records) + caplog.text
    assert TOKEN not in out + err + logged and "#token" not in out + err + logged and "token=" not in out + err + logged
    for bind in (server_mod.bind_port, server_mod.bind_port6):    # 收尾時兩個都放掉了
        bind(p).close()


def test_company_start_without_the_flag_is_the_same(program, tmp_path, isolated, fake_uvicorn, capsys, caplog, monkeypatch):
    """有 server.json 就是公司模式，不用加 --company（--company 只是「一定要有」的保證）。"""
    class Sock6:   # 不靠這台電腦有沒有 IPv6
        family = socket.AF_INET6

        def __init__(self, port):
            self.port, self.closed = port, False

        def getsockname(self):
            return ("::1", self.port, 0, 0)

        def close(self):
            self.closed = True
    made = []
    monkeypatch.setattr(server_mod, "bind_port6", lambda port: (made.append(Sock6(port)), made[-1])[1])
    cfg, out, err = start_ok(program, tmp_path, fake_uvicorn, capsys, caplog, args=())
    assert fake_uvicorn["sockets"] == [("127.0.0.1", cfg.port), ("::1", cfg.port)]
    assert out.splitlines()[1] == f"面板：http://localhost:{cfg.port}/（通行碼不顯示；要看請執行 {URL_CMD}）"   # 沒寫 tunnel_port
    assert made[0].closed and fake_uvicorn["app"].state.app.company == cfg
    assert TOKEN not in out + err


def test_env_vars_set_by_main_do_not_leak_into_the_next_test(tmp_path):
    """上面的測試讓 main() 改了 MEETING_TOOL_DATA：conftest 先登記過，測試結束就還原了。"""
    assert tmp_path in __import__("pathlib").Path(os.environ["MEETING_TOOL_DATA"]).parents
    assert os.environ["HF_HUB_OFFLINE"] == "1" and sc.current() is None


# ---- 連接埠 ----
def busy_lines(cfg, why):
    p = cfg.port
    return [f"無法啟動：連接埠 {p} 被別的程式占用（{why}）。",
            "如果不是你自己開的會議程式，先不要用瀏覽器開面板（那個程式會收到通行碼和聲音），請找 IT。",
            f"要換連接埠：改 {cfg.path} 裡的 port（通道的指令也要跟著改）。",
            f"查是哪個程式占用：netstat -ano | findstr :{p}（最後一欄是程式編號）"]


def test_ipv4_port_busy_exits_1_with_the_company_message(program, tmp_path, isolated, fake_uvicorn, capsys):
    cfg = company(program, tmp_path)
    hold = server_mod.bind_port(cfg.port)   # 別的程式占著
    isolated["bind"].clear()
    try:
        code, out, err = exits(["--company"], capsys)
    finally:
        hold.close()
    assert code == 1 and out == ""
    lines = err.splitlines()
    assert lines[0].startswith(f"無法啟動：連接埠 {cfg.port} 被別的程式占用（") and lines[1:] == busy_lines(cfg, "")[1:]
    assert "--port" not in err and TOKEN not in err          # 公司模式不能用 --port，不建議它
    assert isolated["bind6"] == [] and isolated["app"] == [] and fake_uvicorn == {}


@pytest.mark.parametrize("error", [OSError(errno.EADDRINUSE, "位址已經在使用中。"), OSError(errno.EACCES, "拒絕存取。"),
                                   OSError(10048, "通常每個通訊端位址只允許使用一次。"), OSError(10013, "嘗試存取通訊端被拒絕。")])
def test_ipv6_loopback_taken_exits_1_and_releases_ipv4(program, tmp_path, isolated, fake_uvicorn, capsys, monkeypatch, error):
    if error.errno in (10048, 10013):
        error.winerror = error.errno   # Windows 的錯誤碼
        error.errno = None

    def taken(port):
        isolated["bind6"].append(port)
        raise error
    monkeypatch.setattr(server_mod, "bind_port6", taken)
    cfg = company(program, tmp_path)
    code, out, err = exits(["--company"], capsys)
    assert code == 1 and out == "" and err.splitlines() == busy_lines(cfg, error.strerror.rstrip("。"))
    assert isolated["bind6"] == [cfg.port] and isolated["app"] == [] and fake_uvicorn == {}
    server_mod.bind_port(cfg.port).close()   # 127.0.0.1 的那個放掉了


def test_real_ipv6_loopback_taken_by_another_program(program, tmp_path, isolated, fake_uvicorn, capsys):
    if not has_ipv6():
        pytest.skip("這台電腦沒有 IPv6 的本機位址")
    cfg = company(program, tmp_path)
    hold = server_mod.bind_port6(cfg.port)   # 別的程式在 [::1] 的同一個連接埠上
    try:
        code, out, err = exits(["--company"], capsys)
    finally:
        hold.close()
    assert code == 1 and err.splitlines()[1:] == busy_lines(cfg, "")[1:]
    assert isolated["app"] == [] and fake_uvicorn == {}
    server_mod.bind_port(cfg.port).close()


@pytest.mark.parametrize("error", [OSError(errno.EADDRNOTAVAIL, "要求的位址在本機無效。"),
                                   OSError(errno.EAFNOSUPPORT, "不支援這種位址。"), OSError(10049, "x"), OSError("x")])
def test_no_ipv6_on_the_machine_starts_with_one_socket(program, tmp_path, isolated, fake_uvicorn, capsys, caplog,
                                                       monkeypatch, error):
    if error.errno == 10049:
        error.winerror, error.errno = 10049, None

    def none(port):
        raise error
    monkeypatch.setattr(server_mod, "bind_port6", none)
    cfg, out, err = start_ok(program, tmp_path, fake_uvicorn, capsys, caplog)
    assert fake_uvicorn["sockets"] == [("127.0.0.1", cfg.port)]
    assert out.splitlines() == ["這台伺服器沒有 IPv6 的本機位址，只聽 127.0.0.1", f"公司模式：設定檔 {cfg.path}",
                                f"面板：http://localhost:{cfg.port}/（通行碼不顯示；要看請執行 {URL_CMD}）",
                                f"只做逐字稿，不會連到公司以外。會議資料：{cfg.data_dir}", "面板已關閉。"]
    assert err == "" and fake_uvicorn["app"].state.app.company == cfg


def test_bind_port6_is_loopback_only_and_exclusive():
    if not has_ipv6():
        pytest.skip("這台電腦沒有 IPv6 的本機位址")
    p = free_port()
    s = server_mod.bind_port6(p)
    try:
        assert s.family == socket.AF_INET6 and s.getsockname()[:2] == ("::1", p)
        assert s.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 1
        with pytest.raises(OSError) as e:
            server_mod.bind_port6(p)
        assert server_mod.port_taken(e.value)
        server_mod.bind_port(p).close()   # 127.0.0.1 的同一個連接埠是另一回事
    finally:
        s.close()
