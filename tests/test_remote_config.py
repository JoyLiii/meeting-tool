"""遠端設定與 Tailscale 狀態檢查（remote.py）。

不執行真的 tailscale 指令：假的指令回傳照 `tailscale status --json`（ipnstate.Status）和
`tailscale serve status --json`（ipn.ServeConfig）的格式造的 JSON，名稱和帳號都是虛構的。
設定檔一律寫在 tmp_path，不碰真的 %LOCALAPPDATA%。
"""
import json
import subprocess
import types

import pytest

from meeting_tool import remote
from meeting_tool.remote import CERT_HINT, ConfigError, RemoteConfig

HOST, OWNER = "pc.example.ts.net", "owner@example.com"
REAL_RUN = remote._run
SERVE = "tailscale serve --bg --https=443 http://127.0.0.1:8766"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("MEETING_TOOL_REMOTE", str(tmp_path / "cfg" / "remote.json"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))

    def refuse(cmd, timeout):
        raise AssertionError("測試不可以執行真的 tailscale")
    monkeypatch.setattr(remote, "_run", refuse)
    return tmp_path


def status_json(*, dns=HOST + ".", login=OWNER, tags=None, certs=(HOST,), state="Running", self_certs=None):
    me = {"ID": "n1", "HostName": "pc", "DNSName": dns, "OS": "windows", "UserID": 1234567,
          "TailscaleIPs": ["100.64.0.1"], "Online": True}
    if tags:
        me["Tags"], me["UserID"] = list(tags), 7654321
    if self_certs is not None:
        me["CertDomains"] = list(self_certs)
    d = {"Version": "1.90.0", "BackendState": state, "Self": me, "MagicDNSSuffix": "example.ts.net",
         "CurrentTailnet": {"Name": "example.ts.net", "MagicDNSSuffix": "example.ts.net", "MagicDNSEnabled": True},
         "User": {"1234567": {"ID": 1234567, "LoginName": login, "DisplayName": "Owner"},
                  "7654321": {"ID": 7654321, "LoginName": "tagged-devices", "DisplayName": "tagged-devices"}},
         "Peer": {"nodekey:abc": {"DNSName": "phone.example.ts.net.", "UserID": 1234567}}}
    if certs is not None:
        d["CertDomains"] = list(certs)
    return json.dumps(d)


def serve_json(*, host=HOST, port=443, proxy="http://127.0.0.1:8766", funnel=None):
    d = {"TCP": {str(port): {"HTTPS": True}},
         "Web": {f"{host}:{port}": {"Handlers": {"/": {"Proxy": proxy}}}}}
    if funnel:
        d["AllowFunnel"] = funnel
    return json.dumps(d)


class FakeTailscale:
    """假的 tailscale：只准讀狀態的兩個指令。值可以是字串（標準輸出）或例外。"""

    def __init__(self, status=None, serve=None):
        self.out = {"status": status if status is not None else status_json(),
                    "serve": serve if serve is not None else serve_json()}
        self.calls = []

    def __call__(self, cmd, timeout):
        assert cmd in (remote.STATUS_CMD, remote.SERVE_CMD), cmd
        self.calls.append((cmd, timeout))
        v = self.out["status" if cmd == remote.STATUS_CMD else "serve"]
        if isinstance(v, BaseException):
            raise v
        return v


def cfg(**kw):
    return RemoteConfig(**{"host": HOST, "owner": OWNER, **kw})


# ---- 讀 Tailscale ----
def test_ts_status_parses_the_status_json():
    ts = FakeTailscale()
    st = remote.ts_status(ts)
    assert (st.dns_name, st.login, st.tagged, st.cert_domains, st.backend_state, st.error) == \
        (HOST, OWNER, False, [HOST], "Running", "")
    assert ts.calls == [(["tailscale", "status", "--json"], 3.0)]


def test_cert_domains_come_from_the_top_level_not_self():
    st = remote.ts_status(FakeTailscale(status=status_json(certs=None, self_certs=[HOST])))
    assert st.cert_domains == [] and st.error == ""
    ok, reasons = remote.check(cfg(), FakeTailscale(status=status_json(certs=None, self_certs=[HOST])))
    assert ok is None and any(CERT_HINT in r for r in reasons)
    ok, reasons = remote.check(cfg(), FakeTailscale(status=status_json(certs=[])))
    assert ok is None and reasons == [CERT_HINT + "，手機還連不到"]


def test_missing_keys_are_tolerated():
    st = remote.ts_status(FakeTailscale(status="{}"))
    assert (st.dns_name, st.login, st.tagged, st.cert_domains, st.backend_state, st.error) == ("", "", False, [], "", "")
    st = remote.ts_status(FakeTailscale(status=json.dumps({"BackendState": "Running", "Self": {"UserID": 5}, "User": None})))
    assert st.login == "" and st.error == ""


def test_everything_matches():
    ts = FakeTailscale()
    assert remote.check(cfg(), ts) == (True, [])
    assert [c for c, _ in ts.calls] == [remote.STATUS_CMD, remote.SERVE_CMD]


def test_tagged_node_is_refused():
    st = remote.ts_status(FakeTailscale(status=status_json(tags=["tag:server"])))
    assert st.tagged and st.tags == ["tag:server"] and st.login == "tagged-devices"
    ok, reasons = remote.check(cfg(), FakeTailscale(status=status_json(tags=["tag:server"])))
    assert ok is False and len(reasons) == 1 and "tag:server" in reasons[0]   # 帳號當然也不同，不重複說


def test_owner_or_host_mismatch_is_refused():
    ok, reasons = remote.check(cfg(), FakeTailscale(status=status_json(login="someone@example.com")))
    assert ok is False and "someone@example.com" in reasons[0] and OWNER in reasons[0]
    # 大小寫不同也算不同：每個請求的檢查（RemoteGate）是一字不差地比，這裡說「正常」的話手機卻一律被擋
    ok, reasons = remote.check(cfg(owner="OWNER@example.com"), FakeTailscale())
    assert ok is False and OWNER in reasons[0] and "OWNER@example.com" in reasons[0] and "大小寫" in reasons[0]
    ok, reasons = remote.check(cfg(), FakeTailscale(status=status_json(dns="laptop.example.ts.net.")))
    assert ok is False and "laptop.example.ts.net" in reasons[0] and remote.SETUP_CMD in reasons[0]


def test_funnel_is_refused():
    on = {f"{HOST}:443": True}
    sv = remote.serve_status(HOST, FakeTailscale(serve=serve_json(funnel=on)))
    assert sv.funnel == [f"{HOST}:443"] and sv.proxied
    ok, reasons = remote.check(cfg(), FakeTailscale(serve=serve_json(funnel=on)))
    assert ok is False and "Funnel" in reasons[0] and "tailscale funnel --https=443 off" in reasons[0]
    # 同一個名稱的其他連接埠、前景執行的 serve 開著 Funnel 也算
    other = json.loads(serve_json())
    other["Foreground"] = {"session1": {"AllowFunnel": {f"{HOST}:8443": True}}}
    assert remote.serve_status(HOST, FakeTailscale(serve=json.dumps(other))).funnel == [f"{HOST}:8443"]
    # 別的名稱、或值是 false：不算
    assert remote.serve_status(HOST, FakeTailscale(serve=serve_json(
        funnel={"other.example.ts.net:443": True, f"{HOST}:10000": False}))).funnel == []


def test_funnel_still_refused_when_status_is_unknown():
    ts = FakeTailscale(status=subprocess.TimeoutExpired("tailscale", 3), serve=serve_json(funnel={f"{HOST}:443": True}))
    ok, reasons = remote.check(cfg(), ts)
    assert ok is False and any("Funnel" in r for r in reasons) and any("沒有回應" in r for r in reasons)


def with_tcp(base: str | None, where: str, port: str, handler: dict) -> str:
    """在 serve 的設定（JSON）裡加一個 TCP 的處理：最上層、前景執行的、或某個 Service 底下。"""
    d = json.loads(base) if base else {}
    if where == "top":
        d.setdefault("TCP", {})[port] = handler
    elif where == "foreground":
        d["Foreground"] = {"session1": {"TCP": {port: handler}}}
    else:
        d["Services"] = {"svc:meeting": {"TCP": {port: handler}}}
    return json.dumps(d)


@pytest.mark.parametrize("base", [None, serve_json()], ids=["only-tcp", "with-https-proxy"])
@pytest.mark.parametrize("where, port, handler, flag", [
    ("top", "443", {"TCPForward": "127.0.0.1:8766"}, "--tcp=443"),                                    # 公開的連接埠直接轉
    ("top", "443", {"TCPForward": "localhost:8766", "TerminateTLS": HOST}, "--tls-terminated-tcp=443"),   # 先解開 TLS 再轉
    ("top", "8443", {"TCPForward": "127.0.0.1:8766"}, "--tcp=8443"),                                  # 另一個連接埠
    ("top", "10000", {"TCPForward": "[::1]:8766", "TerminateTLS": HOST}, "--tls-terminated-tcp=10000"),
    ("top", "2222", {"TCPForward": "tcp://127.0.0.1:8766"}, "--tcp=2222"),
    ("top", "2223", {"TCPForward": "8766"}, "--tcp=2223"),                                            # 只寫連接埠
    ("top", "8443", {"TCPForward": "100.64.0.1:8766"}, "--tcp=8443"),                                 # 不管轉到哪個位址
    ("foreground", "8443", {"TCPForward": "127.0.0.1:8766"}, "--tcp=8443"),
    ("services", "443", {"TCPForward": "127.0.0.1:8766"}, "--tcp=443"),
])
def test_tcp_forward_to_the_remote_port_is_refused(base, where, port, handler, flag):
    """TCP 直接轉進來的連線不經過 Tailscale 的 HTTP 轉發：不會刪掉、也不會填上身分標頭，連得到的人（別的帳號、
    分享給的人、帶 tag 的裝置、TCP 的 Funnel）都能自己寫擁有者的帳號、Host、Origin。不管有沒有正常的 HTTPS 轉發都擋。"""
    serve = with_tcp(base, where, port, handler)
    sv = remote.serve_status(HOST, FakeTailscale(serve=serve))
    assert sv.tcp_forward == [(port, handler["TCPForward"], "TerminateTLS" in handler)]
    ok, reasons = remote.check(cfg(), FakeTailscale(serve=serve))
    assert ok is False
    (why,) = [r for r in reasons if "TCP 直接轉" in r]
    assert f"tailscale serve {flag} off" in why and "冒充" in why and SERVE in why
    assert reasons[0] == why   # 擋下來的原因排在警告前面


def test_tcp_forward_elsewhere_is_fine():
    """轉到別的連接埠（例如 SSH）不關這個程式的事；正常的 HTTPS 轉發照樣是正常。"""
    for target in ("127.0.0.1:22", "127.0.0.1:18766", "127.0.0.1:876", "garbage", "127.0.0.1:notaport", ""):
        serve = with_tcp(serve_json(), "top", "2222", {"TCPForward": target})
        assert remote.serve_status(HOST, FakeTailscale(serve=serve)).tcp_forward == [], target
        assert remote.check(cfg(), FakeTailscale(serve=serve)) == (True, []), target
    assert remote.serve_status(HOST, FakeTailscale()).tcp_forward == []
    # 遠端連接埠換成別的：看的是設定的那一個
    serve = with_tcp(serve_json(port=443, proxy="http://127.0.0.1:9000"), "top", "8443", {"TCPForward": "127.0.0.1:8766"})
    assert remote.check(cfg(port=9000), FakeTailscale(serve=serve)) == (True, [])
    serve = with_tcp(serve_json(port=443, proxy="http://127.0.0.1:9000"), "top", "8443", {"TCPForward": "127.0.0.1:9000"})
    assert remote.check(cfg(port=9000), FakeTailscale(serve=serve))[0] is False


def test_serve_status_proxy_target():
    sv = remote.serve_status(HOST, FakeTailscale())
    assert (sv.https, sv.proxy, sv.proxied, sv.funnel, sv.error) == (True, "http://127.0.0.1:8766", True, [], "")
    assert remote.serve_status(HOST, FakeTailscale(serve=serve_json(proxy="http://localhost:8766"))).proxied
    for wrong in ("http://127.0.0.1:8765", "https+insecure://127.0.0.1:8766", "http://127.0.0.1:8766/sub", "http://[::1:8766"):
        assert not remote.serve_status(HOST, FakeTailscale(serve=serve_json(proxy=wrong))).proxied, wrong
    ok, reasons = remote.check(cfg(), FakeTailscale(serve=serve_json(proxy="http://127.0.0.1:8765")))
    assert ok is None and "http://127.0.0.1:8765" in reasons[0] and SERVE in reasons[0]
    # 沒有任何 serve 設定時印出 null：不是錯誤，只是還沒設定
    sv = remote.serve_status(HOST, FakeTailscale(serve="null\n"))
    assert (sv.https, sv.proxied, sv.error) == (False, False, "")
    ok, reasons = remote.check(cfg(), FakeTailscale(serve="null\n"))
    assert ok is None and "現在沒有設定" in reasons[0]
    # 別的名稱的設定不算
    assert not remote.serve_status(HOST, FakeTailscale(serve=serve_json(host="other.example.ts.net"))).proxied


def test_serve_on_another_public_port():
    c = cfg(public_port=8443, port=9000)
    assert c.public_host() == f"{HOST}:8443" and c.public_origin() == f"https://{HOST}:8443"
    assert cfg().public_host() == HOST and cfg().public_origin() == f"https://{HOST}"
    ts = FakeTailscale(serve=serve_json(port=8443, proxy="http://127.0.0.1:9000"))
    assert remote.check(c, ts) == (True, [])
    assert remote.check(cfg(), ts)[0] is None   # 443 沒有設定
    assert remote.serve_command(c) == "tailscale serve --bg --https=8443 http://127.0.0.1:9000"


@pytest.mark.parametrize("problem, words", [
    (subprocess.TimeoutExpired("tailscale", 3), "超過 3 秒沒有回應"),
    (TimeoutError(), "超過 3 秒沒有回應"),
    (FileNotFoundError("tailscale"), "找不到 tailscale 指令"),
    (RuntimeError("failed to connect to local tailscaled"), "failed to connect"),
    ("not json at all", "不是 JSON"),
    ("", "不是 JSON"),
    ("[1, 2]", "看不懂"),
])
def test_unknown_when_the_cli_does_not_answer(problem, words):
    st = remote.ts_status(FakeTailscale(status=problem))
    assert words in st.error
    ok, reasons = remote.check(cfg(), FakeTailscale(status=problem, serve=problem))
    assert ok is None and all(words in r for r in reasons) and len(reasons) == 2


def test_not_running_is_unknown():
    ok, reasons = remote.check(cfg(), FakeTailscale(status=status_json(state="Stopped", dns="", certs=[])))
    assert ok is None and "Stopped" in reasons[0] and not any("不同" in r for r in reasons)


# ---- 設定檔 ----
def test_config_path(tmp_path, monkeypatch):
    assert remote.config_path() == tmp_path / "cfg" / "remote.json"
    monkeypatch.delenv("MEETING_TOOL_REMOTE")
    assert remote.config_path() == tmp_path / "local" / "meeting_tool" / "remote.json"   # 測試裡也是假的 LOCALAPPDATA


def test_save_and_load(tmp_path):
    p = remote.save(cfg(host="PC.Example.ts.net.", allow_screen=True))
    assert p == tmp_path / "cfg" / "remote.json"
    assert json.loads(p.read_text(encoding="utf-8")) == {"host": HOST, "owner": OWNER, "port": 8766, "public_port": 443,
                                                         "allow_pc_capture": False, "allow_screen": True}
    assert remote.load() == cfg(allow_screen=True)
    p.write_text(json.dumps({"host": HOST, "owner": OWNER}), encoding="utf-8-sig")   # 記事本存的 BOM、只寫必要欄位
    assert remote.load(p) == cfg()


@pytest.mark.parametrize("content, words", [
    (None, "還沒有遠端設定"),
    ("{not json", "不是正確的 JSON"),
    ("[]", "JSON 物件"),
    (json.dumps({"host": HOST}), "少了 owner"),
    (json.dumps({"host": HOST, "owner": OWNER, "allow_screen": "false"}), "allow_screen 要是 true 或 false"),
    (json.dumps({"host": HOST, "owner": OWNER, "allow_pc_capture": 1}), "allow_pc_capture 要是 true 或 false"),
    (json.dumps({"host": HOST, "owner": OWNER, "port": 70000}), "port 要是 1 到 65535"),
    (json.dumps({"host": HOST, "owner": OWNER, "public_port": "443"}), "public_port 要是 1 到 65535"),
    (json.dumps({"host": HOST, "owner": OWNER, "port": True}), "port 要是 1 到 65535"),
    (json.dumps({"host": "https://pc.example.ts.net/", "owner": OWNER}), "host 要是"),
    (json.dumps({"host": "100.64.0.1", "owner": OWNER}), "host 要是"),
    (json.dumps({"host": "pc", "owner": OWNER}), "host 要是"),
    (json.dumps({"host": "*.example.ts.net", "owner": OWNER}), "host 要是"),
    (json.dumps({"host": HOST + ":443", "owner": OWNER}), "host 要是"),
    (json.dumps({"host": HOST, "owner": "owner @example.com"}), "owner 要是"),
    (json.dumps({"host": HOST, "owner": ""}), "owner 要是"),
    (json.dumps({"host": HOST, "owner": OWNER, "alow_screen": True}), "不認得的欄位：alow_screen"),
])
def test_invalid_config_gives_a_clear_error(content, words):
    p = remote.config_path()
    if content is not None:
        p.parent.mkdir(parents=True)
        p.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError) as e:
        remote.load()
    assert words in str(e.value) and str(p) in str(e.value)
    if content is not None:
        assert remote.SETUP_CMD in str(e.value)


def test_save_refuses_an_invalid_config():
    with pytest.raises(ConfigError):
        remote.save(cfg(host="not a host"))
    assert not remote.config_path().exists()


@pytest.mark.parametrize("breaks", ["fsync", "replace"])
def test_failed_save_leaves_the_old_file(monkeypatch, breaks):
    p = remote.save(cfg())
    before = p.read_bytes()

    def boom(*a):
        raise OSError("磁碟滿了")
    with monkeypatch.context() as m:
        m.setattr(remote.os, breaks, boom)      # 暫存檔寫到一半（或寫完還沒換上）就失敗
        with pytest.raises(OSError, match="磁碟滿了"):
            remote.save(cfg(owner="someone@example.com", allow_pc_capture=True))
    assert p.read_bytes() == before and remote.load(p) == cfg()
    assert [x.name for x in p.parent.iterdir()] == ["remote.json"]   # 暫存檔清掉了


# ---- 指令 ----
def run_setup(answer, ts=None):
    lines, asked = [], []

    def ask(prompt):
        asked.append(prompt)
        if isinstance(answer, BaseException):
            raise answer
        return answer
    code = remote.main(["setup"], run=ts or FakeTailscale(), ask=ask, out=lines.append)
    return code, "\n".join(lines), asked


@pytest.mark.parametrize("answer", ["n", "", "  no ", EOFError()])
def test_setup_writes_nothing_unless_yes(answer):
    code, text, asked = run_setup(answer)
    assert code == 1 and len(asked) == 1 and str(remote.config_path()) in asked[0]
    assert HOST in text and OWNER in text and "沒有寫入" in text
    assert SERVE not in text
    assert not remote.config_path().exists() and not remote.config_path().parent.exists()


def test_setup_yes_writes_and_prints_the_serve_command():
    ts = FakeTailscale()
    code, text, _ = run_setup(" Y ", ts)
    assert code == 0 and remote.load() == cfg()
    assert f"    {SERVE}" in text.splitlines()
    assert "(tailnet only)" in text and "絕對不要執行 tailscale funnel" in text and f"https://{HOST}/" in text
    assert {tuple(c) for c, _ in ts.calls} == {tuple(remote.STATUS_CMD)}   # 只讀狀態，沒有執行別的


def test_setup_keeps_the_switches_and_warns_about_https():
    remote.save(cfg(owner="old@example.com", allow_pc_capture=True, allow_screen=True))
    code, text, _ = run_setup("y", FakeTailscale(status=status_json(certs=[])))
    assert code == 0 and remote.load() == cfg(allow_pc_capture=True, allow_screen=True)   # 只換名稱和帳號
    assert "old@example.com" in text and CERT_HINT in text


def test_setup_replaces_a_broken_file_only_after_yes():
    p = remote.config_path()
    p.parent.mkdir(parents=True)
    p.write_text("{broken", encoding="utf-8")
    code, text, _ = run_setup("n")
    assert code == 1 and "會整個重寫" in text and p.read_text(encoding="utf-8") == "{broken"
    assert run_setup("y")[0] == 0 and remote.load() == cfg()


@pytest.mark.parametrize("ts, words", [
    (FakeTailscale(status=status_json(tags=["tag:server"])), "tag:server"),
    (FakeTailscale(status=FileNotFoundError("tailscale")), "找不到 tailscale 指令"),
    (FakeTailscale(status=status_json(state="NeedsLogin")), "NeedsLogin"),
    (FakeTailscale(status=status_json(dns="")), "MagicDNS"),
])
def test_setup_refuses_without_asking(ts, words):
    code, text, asked = run_setup("y", ts)
    assert code == 1 and asked == [] and words in text and not remote.config_path().exists()


def test_status_command():
    lines = []
    assert remote.main(["status"], run=FakeTailscale(), out=lines.append) == 1   # 還沒設定
    assert remote.SETUP_CMD in lines[0]
    remote.save(cfg())
    lines = []
    assert remote.main(["status"], run=FakeTailscale(), out=lines.append) == 0
    assert "結果：正常" in lines and any(HOST in x for x in lines)
    lines = []
    ts = FakeTailscale(serve=serve_json(funnel={f"{HOST}:443": True}))
    assert remote.main(["status"], run=ts, out=lines.append) == 1
    assert any("503" in x for x in lines) and any("Funnel" in x for x in lines)
    lines = []
    assert remote.main(["status"], run=FakeTailscale(status=TimeoutError()), out=lines.append) == 2


# ---- 真的執行指令的那一層（subprocess 換成假的） ----
def test_real_runner_only_runs_the_two_read_only_commands(tmp_path, monkeypatch):
    ran = []

    def fake_run(args, **kw):
        ran.append((args, kw))
        return types.SimpleNamespace(returncode=0 if args[1] == "status" else 1, stdout="{}", stderr="boom\nmore")

    monkeypatch.setattr(remote, "subprocess", types.SimpleNamespace(
        run=fake_run, DEVNULL=subprocess.DEVNULL, TimeoutExpired=subprocess.TimeoutExpired, CREATE_NO_WINDOW=0))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "nowhere"))   # 預設的安裝位置沒有：照 PATH 找
    monkeypatch.setattr(remote, "shutil", types.SimpleNamespace(which=lambda name: "C:/fake/tailscale.exe"))
    for bad in (["tailscale", "serve", "--bg", "--https=443", "http://127.0.0.1:8766"],
                ["tailscale", "funnel", "443"], ["tailscale", "set", "--shields-up"], ["cmd", "/c", "dir"]):
        with pytest.raises(ValueError, match="只能執行讀狀態"):
            REAL_RUN(bad, 3)
    assert ran == []
    assert REAL_RUN(["tailscale", "status", "--json"], 3) == "{}"
    assert ran[0][0] == ["C:/fake/tailscale.exe", "status", "--json"] and ran[0][1]["timeout"] == 3
    with pytest.raises(RuntimeError, match="^boom$"):
        REAL_RUN(["tailscale", "serve", "status", "--json"], 3)
    monkeypatch.setattr(remote, "shutil", types.SimpleNamespace(which=lambda name: None))
    with pytest.raises(FileNotFoundError):
        REAL_RUN(["tailscale", "status", "--json"], 3)
    assert len(ran) == 2
